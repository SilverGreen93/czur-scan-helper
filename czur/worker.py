"""
czur.worker — the single thread that owns the scanner.

``ScannerWorker`` is a QThread. It opens the device, pumps the libusb event
loop, runs the stills state machine, and exposes everything through Qt
signals. The GUI thread never touches libusb: it sends command tuples on a
``queue.Queue`` and listens to the signals below (delivered to the GUI
thread via queued connections, even though the worker runs a raw pump loop
rather than a Qt event loop).

Commands (tuples put on the queue via :meth:`send` / the convenience methods):

    ("start_stream",)   open if needed, negotiate, start the iso pipe
    ("stop_stream",)    tear the pipe down, keep the device open
    ("trigger",)        fire one scan (needs the stream running)
    ("set_clock",)      sync the scanner RTC (needs the device open)
    ("stop",)           exit the loop; the device is closed in run()'s
                        finally block, on the worker thread

Unplugging the scanner
----------------------
Pulling the USB cable is not fatal and does not end the thread. ``pump``
reports the loss, the worker drops the device, goes to the ``disconnected``
state and keeps looking for the scanner; when it comes back the stream is
re-started automatically (the user asked for a preview by pressing play, and
pressing stop is what cancels that). The same watch loop picks up a scanner
that was plugged in after the app started.

States (state_changed signal payload): ``stopped``, ``previewing``,
``scanning``, ``disconnected``, ``error``.

Stills state machine
--------------------
Both "Scan" and "pedal mode" produce unsolicited STI frames on the video
pipe, so there is one code path for both:

    frame_callback (buffer-only, from the ctypes callback context)
        still  -> append to self._stills, note the arrival time
        preview -> remember as self._latest_preview

    pump loop (worker thread, every ~20 ms)
        emit the latest preview (any newer one already replaced it,
        i.e. stale frames are dropped here)
        if stills are buffered and the stream has been quiet for
        QUIET_FOR seconds: emit stills_ready, clear the buffer,
        return to the "previewing" state

The ctypes callback never blocks, never touches Qt, and never re-enters
libusb; all libusb calls happen on the worker thread.
"""

from __future__ import annotations

import queue
import time

from PyQt6.QtCore import QThread, pyqtSignal

from . import access, driver
from .device import PID, VID, Scanner

QUIET_FOR = 1.0    # s of stream silence before a buffered still batch is flushed

# Opening can fail with LIBUSB_ERROR_IO while the device is mid-reset or the
# kernel driver (uvcvideo) is still settling; retry a few times before giving
# up. (The device may also simply not be attached yet on first launch.)
OPEN_RETRIES = 3
OPEN_RETRY_DELAY = 2.0    # s between open attempts

# Looking for the scanner after it has been unplugged / was missing at startup.
RECONNECT_DELAY = 2.0     # s between attempts while a preview is wanted
WATCH_DELAY = 5.0         # s between attempts when nobody asked for a stream
RECONNECT_LOG_EVERY = 5   # say "still waiting" once per this many attempts
IDLE_SLEEP = 0.05         # s the pump loop sleeps when there is nothing to do

# Worker states (state_changed signal payload).
STOPPED = "stopped"
PREVIEWING = "previewing"
SCANNING = "scanning"
DISCONNECTED = "disconnected"
ERROR = "error"


class ScannerWorker(QThread):
    # -- signals (worker -> GUI, queued to the GUI thread) -----------------
    preview_ready = pyqtSignal(object)   # Frame: a new preview frame
    stills_ready = pyqtSignal(list)      # list[Frame]: a batch of stills arrived
    stats = pyqtSignal(dict)             # {"packets", "bytes", "sti_packets", "errors"}
    state_changed = pyqtSignal(str)      # stopped | previewing | scanning | error
    identity = pyqtSignal(dict)          # {"model", "firmware", "serial"}
    log = pyqtSignal(str)                # informational line
    error = pyqtSignal(str)              # error line (device not found, ...)
    # Windows only: the scanner is on the bus but Windows has it on a driver
    # libusb cannot open, so "not found" is not the whole story (czur.driver).
    driver_hint = pyqtSignal(str)
    # Linux only: the scanner is on the bus but may not be opened (no udev rule
    # yet) or is in use. Payload: dialog title, text, shell commands to copy
    # ("" when there are none). Once per kind of problem per run (czur.access).
    access_hint = pyqtSignal(str, str, str)

    def __init__(self, parent=None, vid=VID, pid=PID, scanner=None):
        super().__init__(parent)
        # Kept for the driver probe (see _hint_driver), which has to ask Windows
        # about the device by id: the scanner object itself may be an injected
        # fake, and a device that cannot be opened has nothing to be asked.
        self.vid, self.pid = vid, pid
        # scanner is injectable so the recovery logic can be tested without
        # hardware (see tests/test_disconnect.py).
        self.scanner = scanner if scanner is not None else Scanner(vid, pid)
        # Wire the device hooks straight onto the signals. All invocations
        # happen on the worker thread; Qt delivers them queued to the GUI.
        self.scanner.frame_callback = self._on_frame
        self.scanner.stats_callback = self.stats.emit
        self.scanner.log_callback = self.log.emit

        self._commands: "queue.Queue[tuple]" = queue.Queue()
        self._stills: list = []
        self._last_still_t: "float | None" = None
        self._latest_preview = None
        self._state = STOPPED
        self._stopping = False
        self._open_error: "Exception | None" = None
        self._want_stream = False       # the user pressed play and not (yet) stop
        self._retry_at: "float | None" = None    # when to look for the device again
        self._retries = 0               # failed lookups since the last success
        self._access_hinted: "set[str]" = set()   # access_hint titles already shown

    # -- public API (call from the GUI thread) ------------------------------

    def send(self, command):
        """Enqueue a command tuple, e.g. worker.send(("trigger",))."""
        self._commands.put(command)

    def start_stream(self):
        self.send(("start_stream",))

    def stop_stream(self):
        self.send(("stop_stream",))

    def trigger(self):
        self.send(("trigger",))

    def set_clock(self):
        self.send(("set_clock",))

    def stop(self, timeout_ms=8000):
        """Ask the worker to shut down and block until it has finished.

        The device is closed on the worker thread before this returns, so no
        libusb call is ever made from the GUI thread.
        """
        # Setting the flag here as well (and not only through the queue) lets a
        # backoff sleep return at once, so closing the window never has to wait
        # for a reconnect attempt that is in flight.
        self._stopping = True
        self._commands.put(("stop",))
        if not self.wait(timeout_ms):
            # Still running: rather than letting Qt destroy a live QThread (and
            # the device with it), give the pump loop another chance to finish.
            self.wait(timeout_ms)

    # -- worker thread --------------------------------------------------------

    def run(self):
        # Opening may fail (device absent, access denied). Surface it and stay
        # alive: the scanner can be plugged in later, and the GUI can retry.
        self._open_initial()

        while not self._stopping:
            self._drain_commands()
            if self._stopping:
                break
            if self.scanner.streaming:
                if self.scanner.pump(0.02):
                    self._flush_ready()
                else:
                    self._handle_lost()
            elif self._retry_at is not None:
                self._retry_tick()
            else:
                time.sleep(IDLE_SLEEP)

        # Shutdown: always on the worker thread.
        try:
            self.scanner.close()
        except Exception as e:    # noqa: BLE001
            self.log.emit("warning: close failed: %s" % e)
        self._set_state(STOPPED)

    def _open(self):
        """Try to open the device once (worker thread); True on success.

        The failure is kept in :attr:`_open_error` and the callers decide how
        loud to be: start-up complains, the reconnect loop just waits.
        """
        try:
            self.scanner.open()
        except Exception as e:    # noqa: BLE001
            self._open_error = e
            return False
        self._open_error = None
        try:
            self.identity.emit(self.scanner.identity())
        except Exception as e:    # noqa: BLE001
            self.log.emit("warning: identity read failed: %s" % e)
        return True

    def _open_initial(self):
        """First open of the session, with a couple of retries (the scanner may
        still be enumerating when the app starts)."""
        for attempt in range(1, OPEN_RETRIES + 1):
            if self._open():
                return True
            if attempt < OPEN_RETRIES:
                self.log.emit(
                    "open failed (%s); retrying in %.0f s (%d/%d)"
                    % (self._open_error, OPEN_RETRY_DELAY, attempt, OPEN_RETRIES))
                if self._sleep(OPEN_RETRY_DELAY):
                    return False               # stop requested
        self._set_state(ERROR)
        self.error.emit(str(self._open_error))
        self._hint_driver()                    # and name the fix, when there is one
        self._hint_access()
        self._schedule_retry()                 # it may be plugged in later
        return False

    def _hint_access(self):
        """Linux only: explain a first-connection failure that is not "unplugged"
        (worker thread). See czur.access.

        Unlike the Windows driver hint this also runs from the look-up loop,
        because the usual first-run story is "start the app, *then* plug the
        scanner in" and the denied open happens in that loop. Each kind of problem
        is reported once per run, so it cannot turn into a nag.
        """
        hint = access.diagnose(self._open_error, self.vid, self.pid)
        if hint is None or hint.title in self._access_hinted:
            return
        self._access_hinted.add(hint.title)
        self.access_hint.emit(hint.title, hint.text, hint.commands)

    def _hint_driver(self):
        """Windows only: say so when the scanner is on the bus but Windows has it
        on a driver libusb cannot open (worker thread, once per app run).

        ``Scanner.open`` can only report "no 04fc:1101 found", which on Windows
        is frequently not the truth: the scanner is there, it just belongs to
        usbvideo / CZUR's own driver, and unlike Linux there is no way to take it
        over at runtime - the driver has to be installed. SetupAPI sees the
        device either way, so the difference can be checked; see czur.driver.

        Only the startup open calls this. The look-up loop that runs afterwards
        does not, because re-checking every few seconds would turn one useful
        dialog into a nag.
        """
        device = driver.scan(self.vid, self.pid)
        if device is None or not device.present or device.usable:
            return                        # nothing to report, or nothing to fix
        self.log.emit("scanner is on driver(s): %s" % device.driver_names())
        self.driver_hint.emit(device.advice())

    def _sleep(self, seconds):
        """Interruptible sleep (worker thread). True if a stop came in."""
        end = time.monotonic() + seconds
        while not self._stopping:
            left = end - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(IDLE_SLEEP, left))
        return self._stopping

    # -- coming back after a removal ------------------------------------------

    def _handle_lost(self):
        """The scanner vanished mid-stream (worker thread).

        Drop the device and everything that was in flight, then wait for it to
        come back: a live thread and an open look-up loop are what make replug
        work, so nothing here may exit the pump loop.
        """
        self._stills = []
        self._latest_preview = None
        self._last_still_t = None
        try:
            self.scanner.close()
        except Exception as e:    # noqa: BLE001
            self.log.emit("warning: close after disconnect failed: %s" % e)
        self._retries = 0
        self._schedule_retry()
        self._set_state(DISCONNECTED)
        self.error.emit("scanner disconnected")

    def _schedule_retry(self):
        """When to look for the scanner next: quickly while a preview is wanted,
        slowly when nobody is waiting for the device."""
        delay = RECONNECT_DELAY if self._want_stream else WATCH_DELAY
        self._retry_at = time.monotonic() + delay

    def _retry_tick(self):
        """Look for the scanner again (worker thread, every RECONNECT_DELAY /
        WATCH_DELAY seconds) and resume the stream if it is still wanted."""
        now = time.monotonic()
        if now < self._retry_at:
            # Sleep in small steps so a queued "start preview" click is picked
            # up at once instead of after the whole backoff.
            self._sleep(min(0.2, self._retry_at - now))
            return
        if self._open():
            self._retries = 0
            if self._want_stream:
                self.log.emit("scanner back, resuming preview")
                self._open_stream()
            else:
                self._retry_at = None
                self.log.emit("scanner found")
                self._set_state(STOPPED)
            return
        self._retries += 1
        if self._retries == 1 or not self._retries % RECONNECT_LOG_EVERY:
            self.log.emit("waiting for the scanner (%d): %s" % (self._retries, self._open_error))
        self._hint_access()
        self._schedule_retry()

    # -- command queue --------------------------------------------------------

    def _drain_commands(self):
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                return
            name = command[0]
            if name == "start_stream":
                self._cmd_start_stream()
            elif name == "stop_stream":
                self._cmd_stop_stream()
            elif name == "trigger":
                self._cmd_trigger()
            elif name == "set_clock":
                self._cmd_set_clock()
            elif name == "stop":
                self._stopping = True
            else:
                self.log.emit("unknown command: %r" % (command,))

    # -- command handlers (worker thread) ------------------------------------

    def _cmd_start_stream(self):
        if self.scanner.streaming:
            return
        # Remember that a live stream is wanted: after a removal the worker then
        # brings it back on its own, which is what makes replug work without the
        # user touching anything.
        self._want_stream = True
        self._open_stream()              # clears the backoff: try right now

    def _open_stream(self):
        """Bring the stream up (worker thread) and keep looking for the device.

        Any failure leaves the worker alive, waiting to try again, rather than
        in the dead-thread state the old code ended up in after an unplug.
        """
        self._retry_at = None
        if self.scanner.h is None and not self._open():
            self._schedule_retry()
            self._fail("could not open the scanner: %s" % self._open_error)
            self._hint_access()
            return
        try:
            self.scanner.start_stream()
        except Exception as e:           # noqa: BLE001
            try:
                self.scanner.close()     # never leave a half-negotiated device
            except Exception as e2:      # noqa: BLE001
                self.log.emit("warning: close after a failed start failed: %s" % e2)
            self._schedule_retry()
            self._fail("start_stream failed: %s" % e)
            return
        self._stills = []
        self._last_still_t = None
        self._set_state(PREVIEWING)

    def _fail(self, message):
        """Report a failure and pick the state that matches what happens next:
        DISCONNECTED while a look-up is pending for a wanted stream, ERROR
        otherwise."""
        self._set_state(DISCONNECTED if self._want_stream else ERROR)
        self.error.emit(message)

    def _cmd_stop_stream(self):
        # Stopping is explicit and final: stop wanting the stream (and so stop
        # reconnecting to a scanner that is not there), then tear the pipe down.
        self._want_stream = False
        self._retry_at = None
        if not self.scanner.streaming:
            self._set_state(STOPPED)
            return
        try:
            self.scanner.stop_stream()
        except Exception as e:           # noqa: BLE001
            self.log.emit("warning: stop_stream failed: %s" % e)
        self.log.emit("stream stopped")
        self._set_state(STOPPED)

    def _cmd_trigger(self):
        if not self.scanner.streaming:
            self.error.emit("trigger ignored: stream not running")
            return
        try:
            self.scanner.trigger()
        except Exception as e:           # noqa: BLE001
            self.error.emit("trigger failed: %s" % e)
            return
        self._set_state(SCANNING)
        self.log.emit("scan triggered")

    def _cmd_set_clock(self):
        if self.scanner.h is None and not self._open():
            self.error.emit("set_clock ignored: device not open (%s)" % self._open_error)
            return
        try:
            self.scanner.set_clock()
        except Exception as e:           # noqa: BLE001
            self.error.emit("set_clock failed: %s" % e)
            return
        self.log.emit("scanner clock set")

    # -- frame handling (worker thread) ---------------------------------------

    def _on_frame(self, frame):
        """Buffer-only: invoked from inside Scanner._on_transfer (the ctypes
        callback). No Qt, no blocking, no exceptions."""
        if frame.is_still:
            self._stills.append(frame)
            self._last_still_t = time.monotonic()
        else:
            self._latest_preview = frame

    def _flush_ready(self):
        """Called from the pump loop: emit a preview frame if one is pending,
        and flush the still buffer once the stream has gone quiet."""
        if self._latest_preview is not None:
            frame, self._latest_preview = self._latest_preview, None
            self.preview_ready.emit(frame)

        if self._stills and self._last_still_t is not None:
            if time.monotonic() - self._last_still_t >= QUIET_FOR:
                stills, self._stills = self._stills, []
                self._last_still_t = None
                self._set_state(PREVIEWING)
                self.log.emit("flushing %d still(s)" % len(stills))
                self.stills_ready.emit(stills)

    # -- helpers ---------------------------------------------------------------

    def _set_state(self, state):
        if state == self._state:
            return
        self._state = state
        self.state_changed.emit(state)
