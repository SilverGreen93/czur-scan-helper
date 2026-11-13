#!/usr/bin/env python3
"""
Headless smoke test for czur.worker — the riskiest part of the app,
validated before any UI is built (GUI_PLAN.md, Phase 0).

It drives a real ScannerWorker exactly the way the GUI will: the Qt event
loop runs on the main thread, the worker owns the USB in its own thread,
and all signals must arrive on the main thread via queued connections.

test_worker_smoke (needs the scanner attached)
    1. worker starts      -> identity signal arrives
    2. start_stream       -> state becomes "previewing"
    3. ~5 s of pumping    -> preview frames AND stats arrive on the main
                             thread, and the preview is a complete JPEG
    4. trigger            -> stills_ready fires ON THE MAIN THREAD with
                             complete still JPEGs
    5. stop_stream / stop -> state "stopped", worker thread exits cleanly

test_worker_error_path (no hardware needed)
    With a bogus VID:PID the worker must surface the failure through the
    error signal, stay alive for a retry, and still shut down cleanly.

Run:

    python3 tests/test_worker_smoke.py            # everything runnable here
    python3 tests/test_worker_smoke.py --smoke    # only the hardware test

    # or via pytest (skips the hardware test when no scanner is attached)
    pytest tests/test_worker_smoke.py
"""

from __future__ import annotations

import os
import sys
import time

# Headless: the test never shows a window. Respect an explicit override.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import QEventLoop, QObject, QThread  # noqa: E402
from PyQt6.QtWidgets import QApplication                # noqa: E402

import usb1                                          # noqa: E402

from czur.device import PID, VID                     # noqa: E402
from czur.worker import ScannerWorker                # noqa: E402


def device_present(vid=VID, pid=PID):
    """True if the scanner is attached (regardless of permissions)."""
    try:
        ctx = usb1.USBContext()
    except usb1.USBError:
        return False
    with ctx:
        return any(d.getVendorID() == vid and d.getProductID() == pid
                   for d in ctx.getDeviceList())


class Collector(QObject):
    """Lives on the main (GUI) thread; records what the worker signals."""

    def __init__(self):
        super().__init__()
        self.identity = None
        self.state = "stopped"
        self.preview_count = 0
        self.last_preview = None
        self.stills = None
        self.stills_thread = None
        self.stats = None
        self.logs = []
        self.errors = []

    # -- slots: queued connections, so these run on the main thread --

    def on_identity(self, ident):
        self.identity = ident

    def on_state(self, state):
        self.state = state

    def on_preview(self, frame):
        self.preview_count += 1
        self.last_preview = frame

    def on_stills(self, frames):
        self.stills = frames
        self.stills_thread = QThread.currentThread()

    def on_stats(self, stats):
        self.stats = stats

    def on_log(self, line):
        self.logs.append(line)

    def on_error(self, line):
        self.errors.append(line)


def wire(worker, c):
    worker.identity.connect(c.on_identity)
    worker.state_changed.connect(c.on_state)
    worker.preview_ready.connect(c.on_preview)
    worker.stills_ready.connect(c.on_stills)
    worker.stats.connect(c.on_stats)
    worker.log.connect(c.on_log)
    worker.error.connect(c.on_error)


def spin(app, ms=50):
    app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, ms)


def wait_for(app, c, what, timeout, predicate):
    """Spin the Qt event loop until `predicate` holds or we time out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        spin(app)
    raise AssertionError(
        "timed out after %.0f s waiting for %s (state=%s, errors=%r)"
        % (timeout, what, c.state, c.errors))


def test_worker_smoke():
    """Full hardware round trip: identity -> preview -> trigger -> stills."""
    if not device_present():
        _skip("scanner %04x:%04x not attached" % (VID, PID))

    app = QApplication.instance() or QApplication(sys.argv)
    c = Collector()
    w = ScannerWorker()
    wire(w, c)

    w.start()
    try:
        # 1. identity (worker retries open up to 3x with 2 s backoff, so
        # allow for that)
        wait_for(app, c, "identity", 20.0, lambda: c.identity is not None)
        print("ok  identity: %s" % c.identity)

        # 2. stream up
        w.start_stream()
        wait_for(app, c, "state=previewing", 8.0, lambda: c.state == "previewing")
        print("ok  stream up (state=%s)" % c.state)

        # 3. ~5 s of pumping: preview frames + stats on the main thread
        wait_for(app, c, "preview frame", 5.0, lambda: c.preview_count >= 1)
        wait_for(app, c, "stats", 5.0, lambda: c.stats is not None)
        f = c.last_preview
        assert f is not None and not f.is_still, "expected a preview frame"
        assert f.valid, "preview frame is not a complete JPEG: %s" % f.label()
        print("ok  %d preview frame(s): %s" % (c.preview_count, f.label()))
        print("ok  stats: %s" % c.stats)

        # 4. trigger -> stills_ready on the main thread
        w.trigger()
        wait_for(app, c, "state=scanning", 3.0, lambda: c.state == "scanning")
        wait_for(app, c, "stills_ready", 10.0, lambda: c.stills is not None)
        assert c.stills, "stills_ready fired with an empty list"
        for sf in c.stills:
            assert sf.is_still and sf.valid, "still is not a complete JPEG: %s" % sf.label()
        print("ok  %d still(s): %s" % (len(c.stills), [sf.label() for sf in c.stills]))
        assert c.stills_thread is app.thread(), \
            "stills_ready was not delivered on the GUI (main) thread"
        print("ok  stills delivered on the main (GUI) thread")

        # 5. clean teardown
        w.stop_stream()
        wait_for(app, c, "state=stopped", 5.0, lambda: c.state == "stopped")
        print("ok  stream stopped")
    finally:
        w.stop()
        assert not w.isRunning(), "worker thread did not exit"
        spin(app, 200)               # drain any final queued signals

    assert not c.errors, "worker reported errors: %r" % c.errors
    print("ok  clean shutdown (no worker errors; %d log lines)" % len(c.logs))
    print("PASS test_worker_smoke")


def test_worker_error_path():
    """No hardware needed: a bogus VID:PID must fail via the error signal,
    allow a retry, and still shut down cleanly."""
    app = QApplication.instance() or QApplication(sys.argv)
    c = Collector()
    w = ScannerWorker(vid=0x1234, pid=0x5678)
    wire(w, c)

    # Each open attempt retries 3x with 2 s backoff -> budget ~15 s.
    w.start()
    try:
        wait_for(app, c, "error", 15.0, lambda: c.errors)
        assert c.state == "error", "state is %r, expected 'error'" % c.state
        print("ok  open failure surfaced: %s" % c.errors[0])

        # A retry command must not crash the worker; it just fails again.
        w.start_stream()
        wait_for(app, c, "second error", 15.0, lambda: len(c.errors) >= 2)
        print("ok  retry handled: %s" % c.errors[1])

        # Commands that need the stream must be rejected, not crash.
        w.trigger()
        w.stop_stream()
        wait_for(app, c, "state=stopped", 15.0, lambda: c.state == "stopped")
        print("ok  rejected trigger + stop_stream -> state=%s" % c.state)
    finally:
        w.stop()
        assert not w.isRunning(), "worker thread did not exit"
        spin(app, 200)               # drain any final queued signals

    print("PASS test_worker_error_path")


def _skip(reason):
    try:
        import pytest
        pytest.skip(reason, allow_module_level=False)
    except ImportError:
        print("SKIP: %s" % reason)
        raise SystemExit(0)


def main(argv):
    smoke_only = "--smoke" in argv
    if smoke_only:
        if not device_present():
            print("scanner %04x:%04x not attached - plug it in and re-run" % (VID, PID))
            return 1
        test_worker_smoke()
        return 0

    failed = False
    for test in (test_worker_smoke, test_worker_error_path):
        name = test.__name__
        print("== %s" % name)
        try:
            test()
        except SystemExit:
            pass  # _skip()
        except AssertionError as e:
            print("FAIL %s: %s" % (name, e))
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
