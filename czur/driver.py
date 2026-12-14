"""
czur.driver - which driver Windows gave the scanner to, and what to do about it.

Windows picks a driver the moment a device is plugged in, from the hardware IDs
the device reports, and for the Aura Pro it usually picks the stock UVC driver
(usbvideo) or CZUR's own. Neither is any use to this app: libusb opens a device
through WinUSB, libusbK or libusb0 only, and on Windows that choice is made by
the installed driver, not by the application - there is no detach at runtime the
way Linux has one (see czur.device.Scanner.open). So when the scanner is there
but the driver is wrong, the only fix is to install the right driver, and the
standard tool for that is Zadig <https://zadig.akeo.ie>.

The point of this module is to say so *before* the user starts hunting for a
broken cable: "no 04fc:1101 found" is a misleading message for a scanner that is
perfectly visible to Windows, just on a driver libusb will not touch.

Everything here is Windows-only and advisory: :func:`scan` returns ``None`` on
other platforms and whenever the system refuses to answer, so a caller that has
nothing to say can simply say nothing. No third-party dependency - SetupAPI
through ctypes, and only inside functions, because ``ctypes.windll`` does not
exist off Windows.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass

from .device import PID, VID

#: The drivers libusb's Windows backend can open a device through. Zadig installs
#: libusbK or WinUSB; libusb0 is the obsolete one it still offers.
LIBUSB_SERVICES = frozenset({"winusb", "libusbk", "libusb0"})

#: Zadig's home page. Named once so the dialog, the text and the tests agree.
ZADIG_URL = "https://zadig.akeo.ie"

# --- SetupAPI constants (winbase.h / setupapi.h) -----------------------------

DIGCF_PRESENT = 0x00000002          # only devices currently on the bus
DIGCF_ALLCLASSES = 0x00000004       # every class, which is what ClassGuid=NULL means

SPDRP_DEVICEDESC = 0x00000000       # "USB Video Device"
SPDRP_HARDWAREID = 0x00000001       # REG_MULTI_SZ of "USB\VID_04FC&PID_1101..."
SPDRP_SERVICE = 0x00000004          # "usbvideo": the driver that owns the node

REG_MULTI_SZ = 7

ERROR_NO_MORE_ITEMS = 259
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_INVALID_DATA = 13

MAX_DEVICE_ID_LEN = 200             # cm_error.h; retry once if it comes back small


@dataclass(frozen=True)
class DevNode:
    """One Windows device node belonging to the scanner.

    A composite device is *several* nodes: a parent ("USB Composite Device") and
    one per interface. libusb claims the interfaces, so the parent's driver alone
    tells us nothing useful - which is why :func:`scan` returns every node that
    matches the VID:PID rather than the first one.
    """

    instance_id: str
    description: str
    service: str

    def __str__(self):
        """One line in the Zadig message: ``USB Video Device (usbvideo)``."""
        if self.description and self.service:
            return "%s (%s)" % (self.description, self.service)
        return self.description or self.service or self.instance_id


@dataclass(frozen=True)
class ScannerDevice:
    """Everything Windows knows about the scanner's device nodes."""

    vid: int
    pid: int
    nodes: tuple[DevNode, ...]

    @property
    def present(self) -> bool:
        """True when Windows sees the scanner at all (driver or not)."""
        return bool(self.nodes)

    @property
    def usable(self) -> bool:
        """True when at least one node is bound to a driver libusb can use.

        Deliberately lenient. A libusbK install replaces the composite parent and
        makes the interface nodes disappear, while a per-interface WinUSB install
        leaves "USB Composite Device" (usbccgp) as the parent - both are fine, and
        the parent's driver is usbccgp in one and libusbK in the other, so the
        only question that means anything is whether *anything* here is libusb's.
        The price is a device Zadig only half-toolk (one interface converted)
        counting as usable; that case fails to open later and gets the ordinary
        error message.
        """
        return any(node.service.lower() in LIBUSB_SERVICES for node in self.nodes)

    def driver_names(self) -> str:
        """The drivers Windows has the scanner on, for logs and messages."""
        return ", ".join(str(node) for node in self.nodes) or "nothing"

    def advice(self) -> str:
        """The text to show the user: what is in the way, and how to move it."""
        return (
            "The scanner is connected, but Windows has it on a driver this "
            "app cannot use:\n\n"
            "%s\n\n"
            "Run Zadig (%s), pick the scanner, and replace its driver with "
            "libusbK.\nIf the scanner is not in Zadig's list, turn on "
            "\"Options -> List All Devices\" first.\n\n"
            "Then unplug the scanner and plug it back in. This app looks for it "
            "every few seconds and picks it up by itself; press Play once the "
            "state reads Idle."
            % ("\n".join("    %s" % node for node in self.nodes), ZADIG_URL)
        )


def scan(vid: int = VID, pid: int = PID) -> ScannerDevice | None:
    """Ask Windows which driver owns the scanner's device nodes.

    Returns ``None`` when there is nothing to report - another platform, or a
    system that will not answer. Callers must treat that as "say nothing": a
    driver probe must never be the reason the app fails to start.
    """
    if sys.platform != "win32":
        return None
    try:
        nodes = _nodes_for(vid, pid)
    except Exception:    # noqa: BLE001 - advisory only, nothing sensible to do
        return None
    return ScannerDevice(vid=vid, pid=pid, nodes=nodes)


def _matches(hardware_id: str, vid: int, pid: int) -> bool:
    """Is this SetupAPI hardware ID the scanner?

    Accepts every level of a composite device, because that is what SetupAPI
    reports: the parent (``USB\\VID_04FC&PID_1101``, usually also with a ``&REV_``
    variant), and each interface (``USB\\VID_04FC&PID_1101&MI_00``).
    """
    wanted = "USB\\VID_%04X&PID_%04X" % (vid, pid)
    found = hardware_id.strip().upper()
    return found == wanted or found.startswith(wanted + "&")


class _SP_DEVINFO_DATA(ctypes.Structure):
    """setupapi.h's device information element. Only ``DevInst`` matters here, and
    ``cbSize`` must be set before every call or SetupAPI refuses to fill it."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("ClassGuid", ctypes.c_ubyte * 16),
        ("DevInst", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


def _setupapi():
    """setupapi.dll with the prototypes this module needs.

    The prototypes are set because the defaults would truncate the handle
    (``restype`` defaults to a 32-bit int) and pass the buffer pointers wrongly
    on x64.
    """
    dll = ctypes.windll.setupapi
    dll.SetupDiGetClassDevsW.restype = ctypes.c_ssize_t      # so INVALID_HANDLE_VALUE is -1
    dll.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                         ctypes.c_void_p, wintypes.DWORD]
    dll.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    dll.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.POINTER(_SP_DEVINFO_DATA)]
    dll.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    dll.SetupDiGetDeviceRegistryPropertyW.argtypes = [ctypes.c_void_p,
                                                      ctypes.POINTER(_SP_DEVINFO_DATA),
                                                      wintypes.DWORD,
                                                      ctypes.POINTER(wintypes.DWORD),
                                                      ctypes.c_void_p, wintypes.DWORD,
                                                      ctypes.POINTER(wintypes.DWORD)]
    dll.SetupDiGetDeviceInstanceIdW.restype = wintypes.BOOL
    dll.SetupDiGetDeviceInstanceIdW.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(_SP_DEVINFO_DATA),
                                                wintypes.LPWSTR, wintypes.DWORD,
                                                ctypes.POINTER(wintypes.DWORD)]
    dll.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
    dll.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    return dll


def _registry_property(setupapi, dev_info, data, prop) -> tuple[str, ...]:
    """One SetupAPI device property, as a tuple of strings.

    A multi-string property (hardware IDs) gives several entries, a string
    property (the driver service) gives one, and a property the node does not
    carry gives an empty tuple - which is not the same as an empty string: a
    device with no driver installed really has no service value at all.
    """
    prop_type = wintypes.DWORD()
    need = wintypes.DWORD()
    setupapi.SetupDiGetDeviceRegistryPropertyW(
        dev_info, ctypes.byref(data), prop, ctypes.byref(prop_type),
        None, 0, ctypes.byref(need))
    if not need.value or ctypes.GetLastError() == ERROR_INVALID_DATA:
        return ()
    buffer = ctypes.create_string_buffer(need.value + 2)
    if not setupapi.SetupDiGetDeviceRegistryPropertyW(
            dev_info, ctypes.byref(data), prop, ctypes.byref(prop_type),
            ctypes.byref(buffer), wintypes.DWORD(len(buffer)), ctypes.byref(need)):
        return ()
    # Always read back as UTF-16 (the W variant) and split on the NULs, so the
    # REG_MULTI_SZ case and the plain string case come out the same shape.
    values = buffer.raw[:need.value].decode("utf-16-le", "replace").split("\x00")
    return tuple(value for value in values if value)


def _instance_id(setupapi, dev_info, data) -> str:
    """``USB\\VID_04FC&PID_1101&MI_00#7&79da...&0&0001`` - the node's unique name."""
    need = wintypes.DWORD()
    chars = MAX_DEVICE_ID_LEN
    for _ in range(2):          # once at the documented size, once more if small
        buffer = ctypes.create_unicode_buffer(chars)
        if setupapi.SetupDiGetDeviceInstanceIdW(
                dev_info, ctypes.byref(data), buffer, wintypes.DWORD(chars),
                ctypes.byref(need)):
            return buffer.value
        if not need.value or need.value <= chars:
            break
        chars = need.value + 1
    return ""


def _nodes_for(vid: int, pid: int) -> tuple[DevNode, ...]:
    """Every present device node whose hardware ID is the scanner's."""
    setupapi = _setupapi()
    # ClassGuid NULL plus the "USB" enumerator is every node the USB bus
    # enumerated, whatever driver it ended up with. That is the set this module
    # exists to look at: filtered by class, the scanner would be missing exactly
    # when its class is the unexpected one. DIGCF_ALLCLASSES is not optional
    # here - SetupAPI answers the call with ERROR_INVALID_PARAMETER (87) when the
    # class is NULL without it, and INVALID_HANDLE_VALUE is not an empty result.
    dev_info = setupapi.SetupDiGetClassDevsW(
        None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if dev_info in (None, 0, -1):       # NULL or INVALID_HANDLE_VALUE
        return ()
    nodes: list[DevNode] = []
    try:
        index = 0
        while True:
            data = _SP_DEVINFO_DATA()
            data.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            if not setupapi.SetupDiEnumDeviceInfo(dev_info, index, ctypes.byref(data)):
                break                    # no more items, or a failure: stop here
            index += 1
            hardware_ids = _registry_property(
                setupapi, dev_info, data, SPDRP_HARDWAREID)
            if not any(_matches(hwid, vid, pid) for hwid in hardware_ids):
                continue
            nodes.append(DevNode(
                instance_id=_instance_id(setupapi, dev_info, data),
                description=(_registry_property(setupapi, dev_info, data,
                                                SPDRP_DEVICEDESC) or ("",))[0],
                service=(_registry_property(setupapi, dev_info, data,
                                            SPDRP_SERVICE) or ("",))[0],
            ))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(dev_info)
    return tuple(nodes)
