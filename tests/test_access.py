"""
First-connection help on Linux - no hardware needed.

czur.access turns the two ways a fresh Linux machine fails to open the scanner
(no udev rule: LIBUSB_ERROR_ACCESS; something else has it: LIBUSB_ERROR_BUSY)
into a message that says what to do. The text is the whole feature, so it is
checked for the things a person needs: the rule itself, the commands, and that
it stays silent for everything else ("not found" has its own message).

test_diagnose
    Which errors get a hint and which do not, and nothing off Linux.

test_rule_matches_docs
    The rule we tell people to create is the one PROTOCOL.md documents.

test_package_ships_the_rule
    The Linux packages install udev/70-czur.rules - the same rule the dialog
    shows - and run the script that makes udev notice it.

test_worker_hints_once
    The hint reaches the GUI once per kind of problem, from the startup open and
    from the look-up loop (the usual story is "start the app, then plug the
    scanner in"), never for a plain "not found".

test_dialog_offers_commands
    The dialog carries the text and the button puts the commands on the clipboard.

Run:
    python3 tests/test_access.py
or
    pytest tests/test_access.py
"""

from __future__ import annotations

import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Headless: no window is ever shown. Respect an explicit override.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import usb1                                                     # noqa: E402
from PyQt6.QtCore import QEventLoop                             # noqa: E402
from PyQt6.QtWidgets import QApplication                        # noqa: E402

from czur import access, worker as worker_mod                   # noqa: E402
from czur.worker import ScannerWorker                           # noqa: E402
import gui.main_window as mw                                    # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def on_linux(fn):
    """Run *fn* as if on Linux, so the tests mean the same on every CI runner."""
    def wrapper(*args, **kwargs):
        real = access.sys.platform
        access.sys.platform = "linux"
        try:
            return fn(*args, **kwargs)
        finally:
            access.sys.platform = real
    wrapper.__name__ = fn.__name__
    return wrapper


@on_linux
def test_diagnose():
    denied = access.diagnose(usb1.USBErrorAccess("denied"))
    assert denied is not None, "a permission failure must get a hint"
    assert "udev" in denied.text and "70-czur.rules" in denied.text, denied.text
    assert access.udev_rule() in denied.text, "the rule itself has to be in the text"
    assert "04fc:1101" in denied.text, "and which device it is about"
    assert "sudo udevadm" in denied.commands, "the commands must be ready to paste"
    assert denied.commands.startswith("echo '"), denied.commands
    assert "denied" in denied.title.lower()
    print("ok  permission denied -> udev rule and the commands to install it")

    busy = access.diagnose(usb1.USBErrorBusy("busy"))
    assert busy is not None and "another program" in busy.text, busy
    assert not busy.commands, "nothing to paste for a busy device"
    print("ok  busy -> close the other program")

    for silent in (None,
                   RuntimeError("no 04fc:1101 found. Is the scanner powered on?"),
                   usb1.USBErrorNoDevice("gone"),
                   usb1.USBErrorIO("io")):
        assert access.diagnose(silent) is None, "should say nothing about %r" % (silent,)
    print("ok  not found / unplugged / other errors -> no hint (they have their own message)")

    access.sys.platform = "win32"
    assert access.diagnose(usb1.USBErrorAccess("denied")) is None, "Linux advice on Windows"
    access.sys.platform = "darwin"
    assert access.diagnose(usb1.USBErrorAccess("denied")) is None, "Linux advice on macOS"
    print("ok  nothing is said off Linux")


def test_rule_matches_docs():
    """One rule, documented in one place: PROTOCOL.md's section 7."""
    with open(os.path.join(ROOT, "PROTOCOL.md"), encoding="utf-8") as f:
        doc = f.read()
    match = re.search(r"^(SUBSYSTEM==.*)$", doc, re.M)
    assert match, "PROTOCOL.md no longer shows the udev rule"
    assert match.group(1).strip() == access.udev_rule(), (
        "PROTOCOL.md says %r, czur.access says %r" % (match.group(1), access.udev_rule()))
    assert access.udev_rule(0x1234, 0xABCD) == (
        'SUBSYSTEM=="usb", ATTR{idVendor}=="1234", ATTR{idProduct}=="abcd", MODE="0666"'), \
        "ids must be lower-case hex, as udev matches them"
    print("ok  the rule in the dialog is the rule in PROTOCOL.md")


def _load_build():
    """build.py is a script, not a package: import it by path (it does nothing
    at import time - everything happens in main())."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("czur_build", os.path.join(ROOT, "build.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_package_ships_the_rule():
    """The .deb / .pkg.tar.zst install the rule the dialog tells people to create."""
    import subprocess
    import tempfile
    from pathlib import Path

    build = _load_build()
    shipped = build.UDEV_RULE.read_text(encoding="utf-8")
    assert shipped.strip() == access.udev_rule(), (
        "udev/70-czur.rules says %r, czur.access says %r" % (shipped.strip(), access.udev_rule()))
    assert shipped.endswith("\n") and shipped.count("\n") == 1, "one rule, one line"
    print("ok  udev/70-czur.rules is the rule the dialog and PROTOCOL.md show")

    with tempfile.TemporaryDirectory() as tmp:
        build._install_udev_rule(Path(tmp) / "usr")
        staged = Path(tmp) / "usr" / "lib" / "udev" / "rules.d" / "70-czur.rules"
        assert staged.read_text(encoding="utf-8") == shipped, "the staged rule differs"
        assert staged.stat().st_mode & 0o777 == 0o644, oct(staged.stat().st_mode)
    print("ok  staged at usr/lib/udev/rules.d/70-czur.rules, mode 644")

    for target in ("deb", "pacman"):
        args = build._fpm_common(target, "amd64", Path("out"))
        assert args[args.index("--after-install") + 1] == str(build.UDEV_AFTER_INSTALL), args
    script = build.UDEV_AFTER_INSTALL.read_text(encoding="utf-8")
    assert "idVendor=04fc" in script and "idProduct=1101" in script, \
        "the install script must trigger for this scanner only"
    assert script.rstrip().endswith("exit 0"), "an install script must never fail the install"
    if os.name == "posix":
        check = subprocess.run(["sh", "-n", str(build.UDEV_AFTER_INSTALL)], capture_output=True)
        assert check.returncode == 0, check.stderr.decode()
    print("ok  both packages run the install script, which is valid sh and cannot fail")


class FailsWith:
    """The Scanner contract, with scripted open() failures: one exception per
    attempt, the last one repeating."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.h = None
        self.streaming = False
        self.frame_callback = self.stats_callback = self.log_callback = None

    def open(self):
        raise self.errors.pop(0) if len(self.errors) > 1 else self.errors[0]

    def close(self):
        pass

    def pump(self, seconds):
        return False


def spin(app, ms):
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        time.sleep(0.002)


@on_linux
def test_worker_hints_once():
    app = QApplication.instance() or QApplication([])
    saved = (worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY, worker_mod.WATCH_DELAY)
    worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY, worker_mod.WATCH_DELAY = 2, 0.0, 0.05
    not_found = RuntimeError("no 04fc:1101 found. Is the scanner powered on?")
    denied = usb1.USBErrorAccess("denied")
    try:
        for label, errors, expected in (
            ("denied at start-up", [denied], ["Scanner access denied"]),
            ("busy at start-up", [usb1.USBErrorBusy("busy")], ["Scanner is in use"]),
            ("not plugged in", [not_found], []),
            # The first-run story: the app is running, then the scanner is plugged
            # in, and the *look-up loop* is what meets the permission error.
            ("plugged in later, denied", [not_found, not_found, denied],
             ["Scanner access denied"]),
            # Both problems over a run: one hint each, never a repeat. (Start-up
            # makes OPEN_RETRIES attempts before it reports, hence two busy.)
            ("busy, then denied", [usb1.USBErrorBusy("busy"), usb1.USBErrorBusy("busy"), denied],
             ["Scanner is in use", "Scanner access denied"]),
        ):
            hints, states = [], []
            worker = ScannerWorker(scanner=FailsWith(*errors))
            worker.access_hint.connect(lambda title, text, commands: hints.append((title, text, commands)))
            worker.state_changed.connect(states.append)
            worker.start()
            try:
                deadline = time.monotonic() + 5.0
                while "error" not in states and time.monotonic() < deadline:
                    spin(app, 20)
                assert "error" in states, "%s: the failure never surfaced" % label
                spin(app, 600)       # the look-up loop runs ~12 more times in this
                titles = [h[0] for h in hints]
                assert titles == expected, "%s: expected %r, got %r" % (label, expected, titles)
                for title, text, commands in hints:
                    assert text, "%s: empty text" % label
                    assert bool(commands) == (title == "Scanner access denied"), \
                        "%s: commands only belong to the permission hint" % label
            finally:
                worker.stop()
                assert not worker.isRunning(), "worker thread survived stop()"
        print("ok  one hint per kind of problem, also from the look-up loop, none for 'not found'")
    finally:
        worker_mod.OPEN_RETRIES, worker_mod.OPEN_RETRY_DELAY, worker_mod.WATCH_DELAY = saved


def test_dialog_offers_commands():
    shown, clipboard, messages = {}, [], []

    class FakeBox:
        class Icon:
            Warning = "warning"

        class StandardButton:
            Ok = "ok"

        class ButtonRole:
            ActionRole = "action"

        pressed = True          # whether the user clicks "Copy commands"

        def __init__(self, icon, title, text, standard, parent):
            shown.update(icon=icon, title=title, text=text, parent=parent, buttons=[])
            self._added = None

        def addButton(self, label, role):
            shown["buttons"].append(label)
            self._added = object()      # the handler compares buttons by identity
            return self._added

        def exec(self):
            return 0

        def clickedButton(self):
            return self._added if FakeBox.pressed else None

    class FakeClipboard:
        def setText(self, text):
            clipboard.append(text)

    class Owner:
        def _show_message(self, msg, ms):
            messages.append(msg)

    real_box, real_app = mw.QMessageBox, mw.QApplication
    mw.QMessageBox = FakeBox
    mw.QApplication = type("QApplication", (), {"clipboard": staticmethod(lambda: FakeClipboard())})
    try:
        owner = Owner()
        mw.MainWindow._on_access_hint(owner, "Scanner access denied", "the text", "sudo thing")
        assert shown["title"] == "Scanner access denied" and shown["text"] == "the text"
        assert shown["parent"] is owner, "the dialog must be parented to the window"
        assert shown["buttons"] == ["Copy commands"], shown["buttons"]
        assert clipboard == ["sudo thing"], "the button must copy the commands"
        assert messages, "and say that it did"

        # No commands, no button: nothing to offer, nothing copied.
        shown.clear()
        clipboard.clear()
        mw.MainWindow._on_access_hint(owner, "Scanner is in use", "close it", "")
        assert shown["buttons"] == [] and not clipboard, (shown["buttons"], clipboard)

        # Dismissing the dialog without the button must not touch the clipboard.
        FakeBox.pressed = False
        mw.MainWindow._on_access_hint(owner, "Scanner access denied", "the text", "sudo thing")
        assert not clipboard, "the clipboard changed without a click"
    finally:
        mw.QMessageBox, mw.QApplication = real_box, real_app
    print("ok  the dialog carries the text; the button copies the commands")


def main():
    failed = False
    for test in (test_diagnose, test_rule_matches_docs, test_package_ships_the_rule,
                 test_worker_hints_once, test_dialog_offers_commands):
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
