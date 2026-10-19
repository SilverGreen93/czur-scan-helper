#!/usr/bin/env python3
"""
Headless GUI smoke test (GUI_PLAN.md, Phase 1).

Drives the real MainWindow against the physical scanner with the Qt event
loop on the main thread (offscreen platform — no window is shown):

    1. window comes up           -> worker identity lands in the status bar
    2. click "Start preview"     -> state "Previewing", buttons re-wired
    3. preview pane paints       -> the coalescing timer produces a pixmap
    4. pedal toggle logic        -> Scan enabled/disabled per the dependency
                                    rule (stream running; pedal mode)
    5. click "Scan"              -> stills are saved to disk AND added as
                                    thumbnails
    6. "Stop preview"            -> state "Idle", preview placeholder
    7. close window              -> worker thread exits, no leaked handles

Run:

    python3 tests/test_gui_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEventLoop, Qt             # noqa: E402
from PySide6.QtWidgets import QApplication             # noqa: E402

from czur.device import PID, VID                       # noqa: E402
from gui.main_window import MainWindow                 # noqa: E402

import usb1                                            # noqa: E402


def device_present(vid=VID, pid=PID):
    try:
        ctx = usb1.USBContext()
    except usb1.USBError:
        return False
    with ctx:
        return any(d.getVendorID() == vid and d.getProductID() == pid
                   for d in ctx.getDeviceList())


def spin(app, ms=50):
    app.processEvents(QEventLoop.AllEvents, ms)


def wait_for(app, what, timeout, predicate):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        spin(app)
    raise AssertionError("timed out after %.0f s waiting for %s" % (timeout, what))


def _skip(reason):
    try:
        import pytest
        pytest.skip(reason)
    except ImportError:
        print("SKIP: %s" % reason)
        raise SystemExit(0)


def test_gui_smoke():
    if not device_present():
        _skip("scanner %04x:%04x not attached" % (VID, PID))

    app = QApplication.instance() or QApplication(sys.argv)
    outdir = tempfile.mkdtemp(prefix="czur_gui_test_")
    win = MainWindow(outdir=outdir)
    try:
        win.show()
        spin(app, 100)

        # 1. identity in the status bar
        wait_for(app, "identity in status bar", 20.0,
                 lambda: "ETR14" in win.lbl_identity.text())
        print("ok  status bar: %s" % win.lbl_identity.text())

        # 2. start preview
        win.btn_preview.click()
        wait_for(app, "state=Previewing", 15.0, lambda: win._state == "previewing")
        assert win.btn_preview.text() == "Stop preview"
        assert win.btn_scan.isEnabled(), "Scan must be enabled while previewing"
        assert win.btn_pedal.isEnabled(), "Pedal must be enabled while previewing"
        print("ok  preview started; controls re-wired")

        # 3. the preview pane actually paints a real frame (coalesced)
        wait_for(app, "preview pixmap", 8.0,
                 lambda: win.preview.pixmap() is not None and not win.preview.pixmap().isNull())
        pm = win.preview.pixmap()
        assert pm.width() > 100 and pm.height() > 100
        print("ok  preview pane painted %dx%d" % (pm.width(), pm.height()))

        # 4. pedal toggle dependency rule
        win.btn_pedal.click()                      # pedal mode ON
        spin(app)
        assert not win.btn_scan.isEnabled(), "Scan must be disabled in pedal mode"
        win.btn_pedal.click()                      # pedal mode OFF
        spin(app)
        assert win.btn_scan.isEnabled(), "Scan must be re-enabled when pedal mode is off"
        print("ok  pedal mode toggles the Scan button per the dependency rule")

        # 5. scan: files on disk (in a session subdir) + thumbnails in the list
        before = win.thumbs.count()
        win.btn_scan.click()
        wait_for(app, "stills saved", 20.0, lambda: win.thumbs.count() >= before + 1)
        # Still files land in a session folder under outdir (Phase 2 naming).
        sess = win._session_dir
        assert sess and os.path.isdir(sess), "session dir not created: %r" % sess
        saved = [f for f in os.listdir(sess) if f.endswith(".jpg")]
        assert saved, "no still files were written to %s" % sess
        assert win.thumbs.count() == before + len(saved)
        print("ok  session dir: %s" % os.path.basename(sess))
        print("ok  saved %d still(s): %s" % (len(saved), saved))
        item = win.thumbs.item(win.thumbs.count() - 1)
        path = item.data(Qt.UserRole)
        assert path and os.path.exists(path), "thumbnail lacks a valid saved path"
        print("ok  thumbnail carries the saved path: %s" % path)

        # 6. stop preview
        win.btn_preview.click()
        wait_for(app, "state=Idle", 10.0, lambda: win._state == "stopped")
        assert win.btn_preview.text() == "Start preview"
        assert not win.btn_scan.isEnabled()
        assert win.preview.pixmap().isNull(), "preview pane should be cleared"
        print("ok  preview stopped; controls re-wired; pane cleared")

        # 7. clean close
        win.close()
        assert not win.worker.isRunning(), "worker thread did not exit"
        print("ok  window closed; worker thread exited")
    finally:
        if not win.worker.isFinished():
            win.worker.stop()
        spin(app, 200)

    print("PASS test_gui_smoke")


def main():
    if not device_present():
        print("scanner %04x:%04x not attached - plug it in and re-run" % (VID, PID))
        return 1
    try:
        test_gui_smoke()
    except AssertionError as e:
        print("FAIL test_gui_smoke: %s" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
