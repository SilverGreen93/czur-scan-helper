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

from .device import PID, VID, Scanner

QUIET_FOR = 1.0    # s of stream silence before a buffered still batch is flushed

# Opening can fail with LIBUSB_ERROR_IO while the device is mid-reset or the
# kernel driver (uvcvideo) is still settling; retry a few times before giving
# up. (The device may also simply not be attached yet on first launch.)
OPEN_RETRIES = 3
OPEN_RETRY_DELAY = 2.0    # s between open attempts

# Worker states (state_changed signal payload).
STOPPED = "stopped"
PREVIEWING = "previewing"
SCANNING = "scanning"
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

    def __init__(self, parent=None, vid=VID, pid=PID):
        super().__init__(parent)
        self.scanner = Scanner(vid, pid)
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

    def stop(self, timeout_ms=5000):
        """Ask the worker to shut down and block until it has finished.

        The device is closed on the worker thread before this returns, so no
        libusb call is ever made from the GUI thread.
        """
        self._commands.put(("stop",))
        self.wait(timeout_ms)

    # -- worker thread --------------------------------------------------------

    def run(self):
        # Opening may fail (device absent, access denied). Emit the error and
        # keep the worker alive so the GUI can show it and retry via
        # start_stream.
        self._open()

        while not self._stopping:
            self._drain_commands()
            if self._stopping:
                break
            if self.scanner.streaming:
                if not self.scanner.pump(0.02):
                    self.error.emit("device event loop failed (unplugged?)")
                    self._set_state(ERROR)
                    break
                self._flush_ready()
            else:
                time.sleep(0.05)

        # Shutdown: always on the worker thread.
        try:
            self.scanner.close()
        except Exception as e:    # noqa: BLE001
            self.log.emit("warning: close failed: %s" % e)
        self._set_state(STOPPED)

    def _open(self):
        for attempt in range(1, OPEN_RETRIES + 1):
            try:
                self.scanner.open()
                break
            except Exception as e:    # noqa: BLE001
                if attempt < OPEN_RETRIES:
                    self.log.emit(
                        "open failed (%s); retrying in %.0f s (%d/%d)"
                        % (e, OPEN_RETRY_DELAY, attempt, OPEN_RETRIES))
                    time.sleep(OPEN_RETRY_DELAY)
                    continue
                self._set_state(ERROR)
                self.error.emit(str(e))
                return False
        try:
            self.identity.emit(self.scanner.identity())
        except Exception as e:    # noqa: BLE001
            self.log.emit("warning: identity read failed: %s" % e)
        return True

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
        if self.scanner.h is None and not self._open():
            return                       # error already emitted; wait for retry
        try:
            self.scanner.start_stream()
        except Exception as e:           # noqa: BLE001
            self._set_state(ERROR)
            self.error.emit("start_stream failed: %s" % e)
            return
        self._stills = []
        self._last_still_t = None
        self._set_state(PREVIEWING)

    def _cmd_stop_stream(self):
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
        if self.scanner.h is None:
            self.error.emit("set_clock ignored: device not open")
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
