#!/usr/bin/env python3
"""
Unplug / reconnect tests — no hardware and no window needed.

They cover the two ways pulling the USB cable used to hurt:

test_transfer_status_guard (czur.device)
    When the scanner vanishes, libusb hands *every* queued isochronous transfer
    back at once with a "no device" status. Reading such a transfer's buffer
    makes usb1 build ctypes views of memory libusb owns again, which aborted the
    interpreter ("Fatal Python error: _PyThreadState_Attach: non-NULL old thread
    state"). The callback must therefore check the status before touching the
    buffer, must not resubmit, and must stop touching the other transfers too.
    Healthy transfers must keep delivering frames as before.

test_frame_reassembly (czur.device)
    Isochronous video is packet soup -- short, empty and driver-rejected packets
    sit between the good ones, and a frame can even sit in a transfer the driver
    is unhappy about. Only a device-reported error flag may reject a frame:
    treating anything else as broken means the preview never paints.

test_worker_reconnect (czur.worker)
    Losing the device must not end the worker thread: the state goes to
    "disconnected", and plugging the scanner back in brings the preview back by
    itself. Pressing stop cancels that, and closing the window still works while
    the worker is waiting for a device that never comes back.

Run:

    python3 tests/test_disconnect.py

    # or via pytest
    pytest tests/test_disconnect.py
"""

from __future__ import annotations

import os
import sys
import time

# Headless: the test never shows a window. Respect an explicit override.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import QEventLoop                    # noqa: E402
from PyQt6.QtWidgets import QApplication               # noqa: E402

import usb1                                            # noqa: E402

from czur import device as device_mod                  # noqa: E402
from czur import worker as worker_mod                  # noqa: E402
from czur.device import FLAG_EOF, FLAG_ERR, ISO_PACKET, Scanner  # noqa: E402
from czur.worker import ScannerWorker                  # noqa: E402


# -- device layer --------------------------------------------------------------

class FakeTransfer:
    """Stands in for a usb1.Transfer: records what the callback dares to do."""

    def __init__(self, status, packets=(), actual=None, submit_error=None):
        self.status = status
        self.packets = packets
        # No payload unless the packets say otherwise.
        self.actual = sum(len(buf) for _s, buf in packets) if actual is None else actual
        self.submit_error = submit_error
        self.iter_calls = 0
        self.submits = 0

    def getStatus(self):
        return self.status

    def getActualLength(self):
        # Like real libusb: an isochronous transfer's own actual_length stays 0,
        # what arrived is only reported per packet (getISOSetupList / iterISO).
        return 0

    def getISOSetupList(self):
        # Descriptor reads only -- never counted as touching the buffer.
        if not self.packets:
            return [{"length": ISO_PACKET, "actual_length": self.actual, "status": self.status}]
        return [{"length": ISO_PACKET, "actual_length": len(buf), "status": s}
                for s, buf in self.packets]

    def iterISO(self):
        self.iter_calls += 1
        yield from self.packets

    def submit(self):
        self.submits += 1
        if self.submit_error is not None:
            raise self.submit_error


def _running_scanner(frame_sink=None):
    s = Scanner()
    s.frame_callback = frame_sink or (lambda frame: None)
    s._running = True          # start_stream() is not possible without hardware
    return s


def _packet(flags, payload, status=usb1.TRANSFER_COMPLETED, hlen=12):
    """A UVC video packet: a *hlen*-byte header (only the first two bytes carry
    what the driver reads) followed by the payload."""
    header = bytes([hlen, flags]) + bytes(hlen - 2)
    return (status, header + payload)


def _jpeg(length=6000):
    return b"\xff\xd8" + b"x" * length + b"\xff\xd9"


def test_transfer_status_guard():
    """A dead transfer must not be read, resubmitted, nor followed by others."""
    s = _running_scanner()
    t = FakeTransfer(usb1.TRANSFER_NO_DEVICE)
    s._on_transfer(t)
    assert t.iter_calls == 0, "iterISO() called on a transfer that got NO_DEVICE"
    assert t.submits == 0, "resubmitted after losing the device"
    assert s.lost, "device not flagged lost"
    print("ok  NO_DEVICE: buffer untouched, no resubmit, scanner marked lost")

    # The removal is reported for all 8 transfers at once: after the first one,
    # the rest must short-circuit instead of each reading 128 packet buffers.
    follow_up = FakeTransfer(usb1.TRANSFER_COMPLETED, packets=[_packet(FLAG_EOF, _jpeg())])
    s._on_transfer(follow_up)
    assert follow_up.iter_calls == 0 and follow_up.submits == 0, \
        "transfers after the loss are still processed"
    print("ok  the other transfers of the same unplug are skipped")

    # A transfer that came back empty *and* says the device is in trouble is not
    # read either; only a whole pool of them is taken as a removal (a single gap
    # in the video is normal).
    s = _running_scanner()
    for i in range(device_mod.LOST_STREAK):
        empty = FakeTransfer(usb1.TRANSFER_ERROR)
        s._on_transfer(empty)
        assert empty.iter_calls == 0, "iterISO() called on an empty errored transfer"
        assert empty.submits == (0 if s.lost else 1)
        assert s.lost == (i == device_mod.LOST_STREAK - 1), "lost too early/late at %d" % i
    print("ok  empty errored transfers: never read, only a whole pool means gone")

    # A transfer that cannot go back to the device ends the stream for good:
    # nothing would ever be delivered again.
    for error in (usb1.USBErrorNoDevice("gone"), RuntimeError("boom")):
        s = _running_scanner()
        logs = []
        s.log_callback = logs.append
        s._on_transfer(FakeTransfer(usb1.TRANSFER_COMPLETED, packets=[_packet(0, _jpeg())],
                                    submit_error=error))
        assert s.lost and logs and "resubmit failed" in logs[0], (s.lost, logs)
    print("ok  a failed resubmit is reported, never raised out of the callback")

    # Parsing is the callback's only job, so a failure there must cost at most
    # one transfer: the exception stays in, the transfer goes back out.
    class ExplodingTransfer(FakeTransfer):
        def iterISO(self):
            self.iter_calls += 1
            raise RuntimeError("buffer is gone")

    s = _running_scanner()
    logs = []
    s.log_callback = logs.append
    t = ExplodingTransfer(usb1.TRANSFER_COMPLETED, actual=100)
    s._on_transfer(t)
    assert not s.lost and t.submits == 1 and logs and "callback error" in logs[0], \
        (s.lost, t.submits, logs)
    print("ok  a callback failure costs one transfer, not the stream")


def test_frame_reassembly():
    """Isochronous video is packet soup; frames must survive it.

    The camera never fills every packet: short, empty and even driver-rejected
    packets sit between the good ones. Skipping those silently is the only thing
    that keeps the preview alive -- treating them as a broken frame means not one
    frame is ever delivered.
    """
    jpeg = _jpeg()
    chunks = [jpeg[i:i + 1000] for i in range(0, len(jpeg), 1000)]
    packets = []
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        packets.append(_packet(0, chunk))
        packets.append((usb1.TRANSFER_COMPLETED, b""))                  # empty packet
        packets.append((usb1.TRANSFER_ERROR, b""))                      # lost packet
        packets.append(_packet(FLAG_EOF if last else 0, b""))       # header-only packet
    frames = []
    s = _running_scanner(frames.append)
    t = FakeTransfer(usb1.TRANSFER_COMPLETED, packets=packets)
    s._on_transfer(t)
    assert len(frames) == 1, "expected exactly one frame, got %d" % len(frames)
    assert frames[0].data == jpeg, "reassembled frame does not match the payload"
    assert frames[0].valid and not s.lost and t.submits == 1
    print("ok  a frame split over short/empty/errored packets is delivered")

    # A whole frame of it can also sit in a transfer the driver is unhappy about
    # (TIMED_OUT on the last 16 ms): the payload is still real video.
    frames = []
    s = _running_scanner(frames.append)
    s._on_transfer(FakeTransfer(usb1.TRANSFER_TIMED_OUT,
                                packets=[_packet(FLAG_EOF, jpeg)]))
    assert len(frames) == 1 and frames[0].data == jpeg, frames
    print("ok  video in a transfer the driver dislikes is still used")

    # A device-reported error flag is the one case that must reject the frame.
    frames = []
    s = _running_scanner(frames.append)
    s._on_transfer(FakeTransfer(usb1.TRANSFER_COMPLETED,
                                packets=[_packet(FLAG_ERR, jpeg[:5000]),
                                         _packet(FLAG_EOF, jpeg[5000:])]))
    assert not frames, "a frame the device flagged as errored was delivered"
    assert s.stats["errors"] == 1
    print("ok  a frame flagged in error by the device is rejected")


# -- worker layer ---------------------------------------------------------------

class FakeScanner:
    """The Scanner contract, scripted: pump() goes False at the unplug and
    open() keeps failing until the fake device is plugged back in."""

    def __init__(self, present=True):
        self.h = None
        self.streaming = False
        self.frame_callback = None
        self.stats_callback = None
        self.log_callback = None
        self.present = present
        self.open_calls = 0
        self.closes = 0

    # -- lifecycle
    def open(self):
        self.open_calls += 1
        if not self.present:
            raise RuntimeError("no 04fc:1101 found. Is the scanner plugged in?")
        self.h = object()

    def close(self):
        self.closes += 1
        self.h = None
        self.streaming = False

    def identity(self):
        return {"model": "FAKE", "firmware": "0", "serial": "0"}

    # -- streaming
    def start_stream(self, settle=0.0):
        if self.h is None:
            self.open()
        self.streaming = True

    def stop_stream(self):
        self.streaming = False

    def pump(self, seconds):
        return self.present and self.streaming

    def trigger(self):
        pass


def spin(app, ms=50):
    app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, ms)


def wait_for(app, what, timeout, predicate):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        spin(app)
    raise AssertionError("timed out after %.0f s waiting for %s" % (timeout, what))


def wait_for_state(app, states, worker, what, timeout, expected):
    """wait_for with the worker's own view of things in the failure message."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if states and states[-1] == expected:
            return
        spin(app)
    raise AssertionError(
        "timed out after %.0f s waiting for %s (states=%s, running=%s, finished=%s)"
        % (timeout, what, states, worker.isRunning(), worker.isFinished()))


def test_worker_reconnect():
    """Unplug -> disconnected (thread alive) -> replug -> preview resumes."""
    saved = worker_mod.RECONNECT_DELAY, worker_mod.WATCH_DELAY, worker_mod.OPEN_RETRY_DELAY
    worker_mod.RECONNECT_DELAY = worker_mod.WATCH_DELAY = worker_mod.OPEN_RETRY_DELAY = 0.05
    app = QApplication.instance() or QApplication(sys.argv)
    fake, states, errors = FakeScanner(), [], []
    w = ScannerWorker(scanner=fake)
    w.state_changed.connect(states.append)
    w.error.connect(errors.append)
    w.start()
    try:
        w.start_stream()
        wait_for_state(app, states, w, "state=previewing", 5.0, "previewing")
        assert w.isRunning(), "worker thread is not running"
        print("ok  previewing")

        fake.present = False                        # <-- the cable comes out
        wait_for_state(app, states, w, "state=disconnected", 5.0, "disconnected")
        assert w.isRunning(), "worker thread died when the scanner was unplugged"
        # Separate signal, so no ordering guarantee against state_changed.
        wait_for(app, "a disconnect error line", 2.0,
                 lambda: any("disconnected" in e for e in errors))
        print("ok  unplug -> disconnected, worker thread still alive")

        fake.present = True                         # <-- plugged back in
        attempts = fake.open_calls
        wait_for(app, "state=previewing again", 5.0,
                 lambda: states.count("previewing") == 2)
        assert fake.open_calls > attempts, "no attempt to re-open the scanner"
        assert w.isRunning()
        print("ok  replug -> preview resumed on its own (states=%s)" % states)

        w.stop_stream()                             # stop means: stop looking too
        wait_for_state(app, states, w, "state=stopped", 5.0, "stopped")
        fake.present = False
        spin(app, 400)
        assert states[-1] == "stopped", "the worker went back to looking: %s" % states
        print("ok  stop cancels the reconnect loop")
    finally:
        w.stop()
        assert not w.isRunning(), "worker thread did not exit"
        spin(app, 200)
        (worker_mod.RECONNECT_DELAY, worker_mod.WATCH_DELAY,
         worker_mod.OPEN_RETRY_DELAY) = saved
    print("ok  clean shutdown")


def test_worker_late_plug():
    """No scanner at start-up: report it, then pick it up when it appears."""
    saved = worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY, worker_mod.WATCH_DELAY
    worker_mod.OPEN_RETRIES = 2
    worker_mod.OPEN_RETRY_DELAY = worker_mod.WATCH_DELAY = 0.05
    app = QApplication.instance() or QApplication(sys.argv)
    fake, states = FakeScanner(present=False), []
    w = ScannerWorker(scanner=fake)
    w.state_changed.connect(states.append)
    w.start()
    try:
        wait_for_state(app, states, w, "state=error", 5.0, "error")
        assert w.isRunning()
        print("ok  missing scanner surfaced as an error, worker stays alive")

        fake.present = True                         # user plugs it in now
        wait_for_state(app, states, w, "state=stopped", 5.0, "stopped")
        assert w.isRunning(), "worker thread died while waiting for the scanner"
        print("ok  scanner plugged in later is picked up")
    finally:
        started = time.monotonic()
        w.stop()                                    # must not wait for a backoff
        assert not w.isRunning(), "worker thread did not exit"
        spin(app, 200)
        (worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY,
         worker_mod.WATCH_DELAY) = saved
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, "closing the window waited %.1f s for the worker" % elapsed
    print("ok  stop while waiting for the device returned in %.2f s" % elapsed)


def main():
    failed = False
    for test in (test_transfer_status_guard, test_frame_reassembly,
                 test_worker_reconnect, test_worker_late_plug):
        print("== %s" % test.__name__)
        try:
            test()
        except AssertionError as e:
            print("FAIL %s: %s" % (test.__name__, e))
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
