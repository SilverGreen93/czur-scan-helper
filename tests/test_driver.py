#!/usr/bin/env python3
"""
Driver-diagnostic tests - no hardware, no window, no second platform needed.

czur.driver asks Windows which driver owns the scanner, which is the difference
between "not plugged in" and "plugged in but yours to not use". Only the answer
needs a machine with the scanner attached; every *decision* made from it is pure,
so it is tested here on any platform:

test_hardware_id_matching
    The scanner is several device nodes (parent + one per interface, some with a
    REV suffix), all of which have to count as "the scanner", while other USB
    devices must not.

test_usability
    A node on WinUSB/libusbK/libusb0 means libusb can open the device; usbvideo,
    HidUsb, usbccgp or no driver at all means it cannot. Matching is
    case-insensitive because SetupAPI capitalises differently per driver.

test_advice_text
    The text is the whole feature for the user: it has to name the drivers in
    the way, the tool that fixes it, and the settings to tick when the scanner
    is hidden.

test_scan_on_this_machine
    scan() must never raise, must say nothing off Windows, and must not claim a
    VID:PID that does not exist is attached.

test_not_found_message
    The "not found" error tells each OS how to look for the scanner itself, and
    says nothing extra on Windows, where the real reason is a driver.

test_worker_asks_once
    The worker reports the driver problem exactly once per run - after the
    failed startup open - and only when a present scanner is on a driver libusb
    cannot use. A usable scanner, an absent scanner and a non-Windows platform
    must all stay silent.

test_dialog_offers_zadig
    What the user is told has to survive the status bar: the dialog carries the
    advice and its button goes to Zadig.

Run:

    python3 tests/test_driver.py

    # or via pytest
    pytest tests/test_driver.py
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Headless: no window is ever shown. Respect an explicit override.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEventLoop                             # noqa: E402
from PyQt6.QtWidgets import QApplication                        # noqa: E402

from czur import device as device_mod                              # noqa: E402
from czur import driver, worker as worker_mod                    # noqa: E402
from czur.driver import DevNode, ScannerDevice                   # noqa: E402
from czur.device import Scanner                                  # noqa: E402
from czur.worker import ScannerWorker                            # noqa: E402
import gui.main_window as mw                                     # noqa: E402

NODE = DevNode("USB\\VID_04FC&PID_1101\\7&1e2f3a4b&0&2", "USB Composite Device", "usbccgp")
NODE_UVC = DevNode("USB\\VID_04FC&PID_1101&MI_01\\7&1e2f3a4b&0&1", "USB Video Device", "usbvideo")
NODE_WINUSB = DevNode("USB\\VID_04FC&PID_1101&MI_00\\7&1e2f3a4b&0&0", "CZUR (Interface 0)", "WinUsb")
NODE_K = DevNode("USB\\VID_04FC&PID_1101&MI_00\\7&1e2f3a4b&0&0", "libusbK device", "libusbK")


def device(*nodes):
    return ScannerDevice(vid=0x04FC, pid=0x1101, nodes=nodes)


def test_hardware_id_matching():
    vid, pid = 0x04FC, 0x1101
    assert driver._matches("USB\\VID_04FC&PID_1101", vid, pid), "parent node must match"
    assert driver._matches("USB\\VID_04FC&PID_1101&REV_0315", vid, pid), "REV variant must match"
    assert driver._matches("USB\\VID_04FC&PID_1101&MI_01", vid, pid), "interface node must match"
    assert driver._matches("usb\\vid_04fc&pid_1101", vid, pid), "must not care about case"
    assert driver._matches("  USB\\VID_04FC&PID_1101&MI_00  ", vid, pid), "must ignore padding"

    assert not driver._matches("USB\\VID_04FC&PID_1102", vid, pid), "another product is not ours"
    assert not driver._matches("USB\\VID_04FD&PID_1101", vid, pid), "another vendor is not ours"
    assert not driver._matches("USB\\VID_04FC&PID_11", vid, pid), "a prefix of the id is not a match"
    assert not driver._matches("USB\\VID_04FC&PID_11010", vid, pid), "nor a longer product id"
    assert not driver._matches("USB\\VID_1038&PID_2232&MI_04", vid, pid)
    assert not driver._matches("PCI\\VEN_8086&DEV_7EC0", vid, pid), "not even a USB device"
    print("ok  every node of the scanner matches, and nothing else does")


def test_usability():
    assert not device().present, "no nodes means the scanner is not there"
    assert not device().usable, "an absent scanner is not a usable one"

    stock = device(NODE, NODE_UVC)
    assert stock.present and not stock.usable, "usbccgp + usbvideo is the problem being reported"
    assert not device(NODE).usable, "a composite parent alone (usbccgp) is not libusb"
    assert not device(DevNode("x", "Unknown USB Device", "")).usable, "no driver at all is not libusb"

    assert device(NODE, NODE_WINUSB).usable, "WinUSB on an interface is enough"
    assert device(NODE_K).usable, "libusbK on the parent is enough (it owns the interfaces)"
    assert device(DevNode("x", "libusb0 device", "libusb0")).usable, "the old driver counts too"
    assert device(DevNode("x", "Whatever", "WINUSB")).usable, "SetupAPI capitalisation varies"
    print("ok  libusb drivers accepted, stock vendor drivers not")


def test_advice_text():
    advice = device(NODE, NODE_UVC).advice()
    assert "zadig" in advice.lower(), "the message must name the tool that fixes this"
    assert driver.ZADIG_URL in advice, "and where to get it"
    assert "libusbK" in advice, "and which driver to pick in it"
    assert "List All Devices" in advice, "a composite scanner is hidden by default"
    assert "USB Video Device (usbvideo)" in advice, "the driver in the way has to be named"
    assert "USB Composite Device (usbccgp)" in advice
    assert advice.count("\n\n") >= 2, "it has to read as steps, not as one sentence"

    # A device with no description and no service still has to be describable.
    bare = device(DevNode("USB\\VID_04FC&PID_1101\\4&2a&0&3", "", "")).advice()
    assert "USB\\VID_04FC&PID_1101\\4&2a&0&3" in bare, "falls back to the instance id"

    assert device(NODE, NODE_WINUSB).usable      # the case the text is not shown for
    assert device().driver_names() == "nothing", "used in a log line; must never be empty"
    assert "usbvideo" in device(NODE, NODE_UVC).driver_names()
    print("ok  the advice names the drivers, the tool and the trick to find the device")


def test_scan_on_this_machine():
    absent = driver.scan(0xFFFF, 0xFFFF)
    if sys.platform != "win32":
        assert absent is None, "off Windows there is nothing to report, so report nothing"
        print("ok  scan() is silent on %s" % sys.platform)
        return

    assert absent is not None, "on Windows the probe must answer, not fail"
    assert not absent.present, "a VID:PID nobody has made is not attached"
    assert not absent.usable

    # Whatever this machine has, the probe must return it without raising and
    # with the two questions the worker asks already answered.
    ours = driver.scan()
    assert ours is not None and isinstance(ours.nodes, tuple)
    assert ours.usable in (True, False)
    for node in ours.nodes:
        assert isinstance(node.service, str) and isinstance(node.instance_id, str)
    print("ok  scan() answered: present=%s usable=%s (%s)"
          % (ours.present, ours.usable, ours.driver_names()))
    if ours.present and not ours.usable:
        print("    this machine would be told: %s"
              % ours.advice().splitlines()[0])


class _FakeSys:
    """A stand-in for the sys module, so a platform check can be tested on any
    runner without touching the real sys.platform."""

    def __init__(self, platform):
        self.platform = platform


def test_not_found_message():
    """What "not found" tells the user to check differs per OS, and a command
    they do not have is worse than no command at all."""
    for platform, wanted in (("linux", "lsusb"),
                             ("darwin", "ioreg"),
                             ("win32", "")):
        real = device_mod.sys
        device_mod.sys = _FakeSys(platform)
        try:
            hint = device_mod._bus_check_hint()
        finally:
            device_mod.sys = real
        assert wanted in hint, "%s: expected %r in %r" % (platform, wanted, hint)
        if platform == "win32":
            assert hint == "", "Windows gets the driver dialog, not a shell command"
    print("ok  lsusb on Linux, ioreg on macOS, nothing on Windows")

    # The hint is only useful if it reaches the message: the same VID:PID, and
    # the ids spelled out for the command the user is about to run.
    real_usb1, real_sys = device_mod.usb1, device_mod.sys
    closed = []

    class FakeContext:
        def openByVendorIDAndProductID(self, vid, pid):
            return None              # nothing on the bus

        def close(self):
            closed.append(True)

    device_mod.usb1 = type("usb1", (), {"USBContext": FakeContext})
    device_mod.sys = _FakeSys("darwin")
    try:
        try:
            Scanner(0x04FC, 0x1101).open()
        except RuntimeError as e:
            msg = str(e)
        else:
            raise AssertionError("open() must fail when the device is not there")
    finally:
        device_mod.usb1, device_mod.sys = real_usb1, real_sys
    assert "04fc:1101 found" in msg, msg
    assert "04fc:1101" in msg.split("Check")[-1], "the id in the command must match"
    assert closed, "the context must not be leaked by a failed open"
    print("ok  the message carries the ids and this platform's check")


class AlwaysFails:
    """The Scanner contract, and every attempt to open it fails: the state of a
    machine whose scanner is there but belongs to another driver."""

    def __init__(self):
        self.h = None
        self.streaming = False
        self.frame_callback = self.stats_callback = self.log_callback = None

    def open(self):
        raise RuntimeError("no 04fc:1101 found. Is the scanner powered on?")

    def close(self):
        pass

    def pump(self, seconds):
        return False


def spin(app, ms):
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        time.sleep(0.002)


def test_worker_asks_once():
    """One hint, on the failed startup open, and only for a driver we cannot use."""
    app = QApplication.instance() or QApplication([])
    saved = (worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY)
    real_scan = driver.scan
    worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY = 2, 0.0
    try:
        for label, answer, expected in (
            ("present on usbvideo", device(NODE, NODE_UVC), True),
            ("present on WinUSB", device(NODE, NODE_WINUSB), False),
            ("not plugged in", device(), False),
            ("not Windows", None, False),
            ("probe failed", None, False),
        ):
            driver.scan = lambda *a, result=answer: result
            hints, states = [], []
            worker = ScannerWorker(scanner=AlwaysFails())
            worker.driver_hint.connect(hints.append)
            worker.state_changed.connect(states.append)
            worker.start()
            try:
                deadline = time.monotonic() + 5.0
                while "error" not in states and time.monotonic() < deadline:
                    spin(app, 20)
                assert "error" in states, "%s: the failure never surfaced" % label
                spin(app, 400)      # a hint that will not come needs the same wait
                assert bool(hints) == expected, (
                    "%s: expected a hint=%s, got %d (%r)"
                    % (label, expected, len(hints), hints[:1]))
                if hints:
                    assert "zadig" in hints[0].lower(), "the hint must name the fix"
            finally:
                worker.stop()
                assert not worker.isRunning(), "worker thread survived stop()"
        print("ok  the hint fires once, only for a driver libusb cannot use")
    finally:
        driver.scan = real_scan
        worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY = saved


def test_dialog_offers_zadig():
    """The advice has to reach the user somewhere they can act on."""
    shown = {}
    opened = []

    class FakeBox:
        # The handler names these through the class, so the stand-in has to carry
        # them. Their values are never inspected: which one was used is visible
        # in the recorded constructor arguments, and that it is a warning dialog
        # is the kind of thing worth pinning down without a real window server.
        class Icon:
            Warning = "warning"

        class StandardButton:
            Ok = "ok"

        class ButtonRole:
            ActionRole = "action"

        def __init__(self, icon, title, text, standard, parent):
            shown.update(icon=icon, title=title, text=text, parent=parent)
            self._button = None

        def addButton(self, label, role):
            self._button = label
            return label

        def exec(self):
            return 0

        def clickedButton(self):
            return self._button

    real_box, real_services = mw.QMessageBox, mw.QDesktopServices
    mw.QMessageBox, mw.QDesktopServices = FakeBox, type(
        "QDesktopServices", (), {"openUrl": staticmethod(lambda url: opened.append(url))})
    try:
        advice = device(NODE, NODE_UVC).advice()
        owner = object()
        mw.MainWindow._on_driver_hint(owner, advice)
        assert shown.get("text") == advice, "the dialog must carry the whole advice"
        assert "driver" in shown["title"].lower(), "and say what it is about"
        assert shown["parent"] is owner, "and be parented to the window"
        assert opened, "the Zadig button was not offered as an action"
        assert driver.ZADIG_URL in opened[0].toString(), "and it must go to Zadig"
    finally:
        mw.QMessageBox, mw.QDesktopServices = real_box, real_services
    print("ok  the dialog carries the advice and offers the download")


def main():
    failed = False
    for test in (test_hardware_id_matching, test_usability,
                 test_advice_text, test_scan_on_this_machine,
                 test_not_found_message,
                 test_worker_asks_once, test_dialog_offers_zadig):
        print("== %s" % test.__name__)
        try:
            test()
        except AssertionError as e:
            print("FAIL %s: %s" % (test.__name__, e))
            failed = True
        except Exception as e:      # noqa: BLE001 - a crash is a failure, not a trace
            print("FAIL %s: %r" % (test.__name__, e))
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
