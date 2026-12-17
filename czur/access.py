"""
czur.access - why the scanner cannot be opened on Linux, and what to do about it.

The Windows counterpart is :mod:`czur.driver`. On Linux nothing has to be
installed (libusb detaches ``uvcvideo`` by itself, see ``Scanner.open``), but a
fresh machine fails the first connection in one of two ways, and both look like
a broken scanner to someone who has never heard of udev:

* **Permission denied.** The device node ``/dev/bus/usb/BBB/DDD`` is owned by
  root and a normal user may not open it. libusb can still *see* the scanner
  (it reads sysfs), so the failure is ``LIBUSB_ERROR_ACCESS`` rather than "not
  found". The fix is a udev rule that makes the node accessible.
* **Busy.** Another process holds the interface: a second copy of this app, or
  something that grabbed the device before libusb could detach the kernel driver.

Everything here is advisory, in the same way as :mod:`czur.driver`: it returns
``None`` on other platforms and for any error it has nothing useful to say about
(notably "not found", where ``Scanner.open``'s own message already says to check
power and cable), so a caller can simply say nothing.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

import usb1

from .device import PID, VID

#: Where the rule goes. ``70-`` sorts before the rules that act on the result.
UDEV_RULE_FILE = "/etc/udev/rules.d/70-czur.rules"


@dataclass(frozen=True)
class AccessHint:
    """What to tell the user about a failed open."""

    title: str
    text: str
    #: Shell commands that fix it, ready to paste into a terminal ("" when there
    #: is nothing to paste). The GUI offers them on a "Copy commands" button.
    commands: str = ""


def udev_rule(vid: int = VID, pid: int = PID) -> str:
    """The one-line rule that lets any local user open the scanner."""
    return ('SUBSYSTEM=="usb", ATTR{idVendor}=="%04x", ATTR{idProduct}=="%04x", '
            'MODE="0666"' % (vid, pid))


def setup_commands(vid: int = VID, pid: int = PID) -> str:
    """Install the rule and apply it to the scanner that is already plugged in."""
    return (
        "echo '%s' | sudo tee %s\n"
        "sudo udevadm control --reload-rules\n"
        "sudo udevadm trigger"
        % (udev_rule(vid, pid), UDEV_RULE_FILE)
    )


def diagnose(error: BaseException | None, vid: int = VID, pid: int = PID) -> AccessHint | None:
    """Explain a failed ``Scanner.open()``, or ``None`` when there is nothing to add.

    Decided by the exception type, not by its message: libusb reports the cause
    precisely (``USBErrorAccess``, ``USBErrorBusy``), and a message is free to
    change wording between libusb versions.
    """
    if not sys.platform.startswith("linux") or error is None:
        return None
    if isinstance(error, usb1.USBErrorAccess):
        return AccessHint(
            title="Scanner access denied",
            text=(
                "The scanner (%04x:%04x) is connected, but this user is not allowed "
                "to open it. This is normal on a first connection: Linux keeps USB "
                "devices to root unless a udev rule says otherwise.\n\n"
                "Create the rule by running this in a terminal:\n\n"
                "%s\n\n"
                "Then unplug the scanner and plug it back in if it still does not "
                "work. This app looks for the scanner every few seconds and picks "
                "it up by itself; press Play once the state reads Idle.\n\n"
                "(If it still fails, check that no other program is using the "
                "scanner and that 'lsusb' lists %04x:%04x.)"
                % (vid, pid, "\n".join("    %s" % line for line in setup_commands(vid, pid).splitlines()),
                   vid, pid)
            ),
            commands=setup_commands(vid, pid),
        )
    if isinstance(error, usb1.USBErrorBusy):
        return AccessHint(
            title="Scanner is in use",
            text=(
                "The scanner (%04x:%04x) is connected, but another program is "
                "using it.\n\n"
                "Close other copies of this app and anything that shows the scanner "
                "as a webcam (video-call apps, OBS, a browser tab using the camera), "
                "then try again. If nothing seems to be using it, unplug the scanner "
                "and plug it back in." % (vid, pid)
            ),
        )
    return None
