"""
czur.device - raw-USB driver for the CZUR Aura Pro book scanner.

The Qt-free core of the app: no PySide imports, no printing, no blocking
scan logic. It owns the libusb context, the UVC / vendor protocol, and
isochronous frame reassembly. Completed frames and stream counters are
delivered through callbacks, so this module stays unit-testable on its own.

Threading contract
------------------
* One thread (the one that calls :meth:`Scanner.pump`) owns the
  ``USBContext``. **All** libusb calls must happen on that thread.
* :meth:`Scanner._on_transfer` runs inside a ctypes callback on that same
  thread. It must stay buffer-only: no blocking, no Qt, no re-entrant
  libusb calls, no exceptions escaping. Completed frames are handed to
  ``frame_callback`` (which the owner must likewise keep lightweight).
* ``stats_callback`` is invoked from :meth:`Scanner.pump`, about twice a
  second, with a copy of the counters.
* ``log_callback`` receives informational lines (teardown warnings, ...).

Typical use (everything on the owner thread, e.g. czur.worker):

    scanner = Scanner()
    scanner.frame_callback = on_frame     # buffer-only
    scanner.stats_callback = on_stats
    scanner.open()
    scanner.start_stream()
    while running and scanner.pump(0.02):
        ...
    scanner.close()
"""

from __future__ import annotations

import sys
import time
from datetime import datetime
from typing import Callable, Optional

import usb1

# On Windows, restoring alt 0 after isochronous teardown fails with a benign
# LIBUSB_ERROR_IO (the endpoint is reset when the handle closes). We suppress
# just that warning on this platform; on Linux it would signal a real problem.
_IS_WINDOWS = sys.platform == "win32"

# ----------------------------------------------------------------------------
# Device constants (see PROTOCOL.md)
# ----------------------------------------------------------------------------

VID, PID = 0x04FC, 0x1101

IFACE_VC = 0          # VideoControl
IFACE_VS = 1          # VideoStreaming
ALT_STREAMING = 1
EP_VIDEO = 0x82

XU1 = 0x0100          # wIndex: entity 1 (Extension Unit 1), interface 0

# UVC class requests
SET_CUR, GET_CUR = 0x01, 0x81
RT_SET, RT_GET = 0x21, 0xA1

# XU1 control selectors
CS_TRIGGER = 0x0A     # scan trigger        (5 B)
CS_SERIAL = 0x0E      # serial number      (21 B)
CS_UNK_0F = 0x0F      # cmd b9, arg 2000    (6 B)
CS_UNK_14 = 0x14      # cmd 9e, arg 01      (5 B)
CS_FIRMWARE = 0x1D    # firmware version   (29 B)
CS_UNK_1E = 0x1E      # cmd a8              (4 B)
CS_MODEL = 0x1F       # model string        (5 B)

# VideoStreaming interface controls (wIndex = 0x0001)
CS_VS_PROBE, CS_VS_COMMIT, CS_VS_STILL_PROBE = 0x01, 0x02, 0x03

# Exact bytes the CZUR software sends (from win2.pcapng).
# Video: MJPEG 1536x1152 @ 30 fps. Still: 4320x3240.
PROBE = bytes([
    0x00, 0x00, 0x01, 0x06, 0x15, 0x16, 0x05, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x01, 0x00, 0x00, 0x00, 0x80, 0x00, 0x00, 0x00, 0x00, 0x00,
])
COMMIT = bytes([
    0x00, 0x00, 0x01, 0x06, 0x15, 0x16, 0x05, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x01, 0x00, 0x00, 0x00, 0x80, 0x00, 0x00, 0x0C, 0x00, 0x00,
])
STILL_PROBE = bytes([
    0x01,                      # bFormatIndex
    0x01,                      # bFrameIndex -> 4320x3240
    0x00,                      # bCompressionIndex
    0x00, 0x00, 0x80, 0x00,    # dwMaxVideoFrameSize   = 0x00800000
    0x00, 0x0C, 0x00, 0x00,    # dwMaxPayloadTransferSize = 3072
])

# Framed vendor commands: 7a <type> <cmd> [args] a7
CMD_TRIGGER = bytes([0x7A, 0x10, 0xA9, 0x00, 0xA7])
CMD_1E_A8 = bytes([0x7A, 0x10, 0xA8, 0xA7])
CMD_14_9E = bytes([0x7A, 0x10, 0x9E, 0x01, 0xA7])
CMD_0F_B9 = bytes([0x7A, 0x30, 0xB9, 0xD0, 0x07, 0xA7])

# Isochronous streaming geometry (from the endpoint descriptor:
# wMaxPacketSize 0x1400 = 1024 x 3 transactions = 3072 B per packet)
ISO_PACKET = 3072
ISO_PACKETS_PER_TRANSFER = 128     # 16 ms of microframes, same as the vendor app
ISO_TRANSFERS = 8

# UVC payload header flags (bmHeaderInfo, byte 1)
FLAG_FID = 0x01
FLAG_EOF = 0x02
FLAG_STI = 0x20
FLAG_ERR = 0x40

MIN_FRAME_BYTES = 5000

STATS_INTERVAL = 0.5               # s between stats_callback invocations in pump()


def jpeg_size(data):
    """Return (width, height) from the first SOFn marker, or None."""
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if i + 3 >= n:
            break
        seg = (data[i + 2] << 8) | data[i + 3]
        if seg < 2:
            break
        i += 2 + seg
    return None


class Frame:
    __slots__ = ("data", "is_still", "t")

    def __init__(self, data, is_still, t):
        self.data = data
        self.is_still = is_still
        self.t = t

    @property
    def size(self):
        return jpeg_size(self.data)

    @property
    def valid(self):
        return self.data[:2] == b"\xff\xd8" and self.data[-2:] == b"\xff\xd9"

    def label(self):
        wh = self.size
        dim = "%dx%d" % wh if wh else "unknown"
        return "%s %s %d B%s" % (
            "still" if self.is_still else "preview",
            dim, len(self.data), "" if self.valid else " (INCOMPLETE)",
        )


class Scanner:
    """Raw-USB driver for the CZUR Aura Pro.

    Not thread-safe: the thread that calls :meth:`pump` owns everything.
    Frame delivery is callback-based so this module has no opinion about who
    consumes frames (the GUI worker, a test harness, ...).
    """

    def __init__(self, vid=VID, pid=PID):
        self.vid, self.pid = vid, pid
        self.ctx: Optional[usb1.USBContext] = None
        self.h: Optional[usb1.DeviceHandle] = None
        self.streaming = False

        # Hooks, set by the owner. All are invoked on the pumping thread.
        # frame_callback / stats_callback must be lightweight (no blocking).
        self.frame_callback: Optional[Callable[[Frame], None]] = None
        self.stats_callback: Optional[Callable[[dict], None]] = None
        self.log_callback: Optional[Callable[[str], None]] = None

        self._running = False
        self._pool = []
        self._cur = bytearray()
        self._cur_sti = False
        self._saw_err = False
        self._last_stats = 0.0
        self.stats = {"packets": 0, "bytes": 0, "sti_packets": 0, "errors": 0}

    # -- lifecycle ----------------------------------------------------------

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self):
        ctx = usb1.USBContext()
        try:
            h = ctx.openByVendorIDAndProductID(self.vid, self.pid)
        except Exception:
            ctx.close()
            raise
        if h is None:
            ctx.close()
            raise RuntimeError(
                "no %04x:%04x found. Is the scanner powered on and plugged in? "
                "Check lsusb." % (self.vid, self.pid)
            )
        self.ctx = ctx
        self.h = h
        # Detaching the kernel driver is a Linux-only concept (drop uvcvideo at
        # runtime). The Windows backend has no runtime kernel-driver detach and
        # raises LIBUSB_ERROR_NOT_SUPPORTED; on Windows the driver is chosen at
        # install time (WinUSB / libusb-kwin), so this is simply a no-op there.
        try:
            self.h.setAutoDetachKernelDriver(True)
        except usb1.USBErrorNotSupported:
            pass
        self.h.claimInterface(IFACE_VC)
        self.h.claimInterface(IFACE_VS)

    def close(self):
        if self.h is not None:
            try:
                self.stop_stream()
            except Exception as e:
                self._log("warning: stop_stream failed: %s" % e)
        self._release_and_close()

    def _release_and_close(self):
        """Release the claimed interfaces and drop the handle. Idempotent."""
        if self.h is not None:
            for iface in (IFACE_VS, IFACE_VC):
                try:
                    self.h.releaseInterface(iface)
                except usb1.USBError:
                    pass
            self.h.close()
            self.h = None
        if self.ctx is not None:
            self.ctx.close()
            self.ctx = None

    def _log(self, msg):
        if self.log_callback is not None:
            self.log_callback(msg)

    # -- vendor control channel ---------------------------------------------

    def xu_write(self, cs, data):
        self.h.controlWrite(RT_SET, SET_CUR, cs << 8, XU1, data, timeout=2000)

    def xu_read(self, cs, length):
        return self.h.controlRead(RT_GET, GET_CUR, cs << 8, XU1, length, timeout=2000)

    def identity(self):
        model = self.xu_read(CS_MODEL, 5).decode("ascii", "replace")
        # 29 B: 7a 10 22 <24 ASCII chars> 22 00   (0x22 is a literal quote)
        fw = self.xu_read(CS_FIRMWARE, 29)[3:27].decode("ascii", "replace")
        serial = self.xu_read(CS_SERIAL, 21)[5:].decode("ascii", "replace")
        return {"model": model, "firmware": fw, "serial": serial}

    def set_clock(self, when=None):
        """Set the scanner's RTC (XU1 CS 0x19). The vendor app does this at startup."""
        t = when or datetime.now()
        self.xu_write(0x19, bytes([
            0x7A, 0x30, 0xC3,
            (t.year >> 8) & 0xFF, t.year & 0xFF,
            t.month, t.day, t.hour, t.minute, t.second,
            0xA7,
        ]))

    # -- streaming ----------------------------------------------------------

    def start_stream(self, settle=1.0):
        # After a stop the device handle is released (see stop_stream).
        # Re-open it before negotiating — closing + re-opening the handle is
        # what resets the video endpoint on Windows.
        if self.h is None:
            self.open()
        if self.streaming:
            return
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_PROBE << 8, 0x0001, PROBE, timeout=2000)
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_STILL_PROBE << 8, 0x0001, STILL_PROBE, timeout=2000)
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_COMMIT << 8, 0x0001, COMMIT, timeout=2000)
        self.h.setInterfaceAltSetting(IFACE_VS, ALT_STREAMING)
        self.streaming = True

        self._running = True
        self._pool = []
        for _ in range(ISO_TRANSFERS):
            t = self.h.getTransfer(iso_packets=ISO_PACKETS_PER_TRANSFER)
            t.setIsochronous(
                EP_VIDEO,
                ISO_PACKET * ISO_PACKETS_PER_TRANSFER,
                callback=self._on_transfer,
            )
            t.submit()
            self._pool.append(t)

        # The vendor app issues these three right after streaming begins.
        self.xu_write(CS_UNK_1E, CMD_1E_A8)
        self.xu_write(CS_UNK_14, CMD_14_9E)
        self.xu_write(CS_UNK_0F, CMD_0F_B9)

        self.pump(settle)
        if self.stats["bytes"] == 0:
            raise RuntimeError(
                "streaming started but no video arrived. Another process may hold "
                "the device, or the format negotiation was rejected."
            )
        self._log("stream up: %d packets, %.1f MB in %.1f s"
                  % (self.stats["packets"], self.stats["bytes"] / 1e6, settle))

    def stop_stream(self):
        """Tear down the stream and fully release the device handle.

        On Windows the video endpoint is only reliably reset when the device
        handle is closed and re-opened (a process restart does exactly this),
        not by tearing down the isochronous pipe in place. So we:
          1. stop resubmitting, cancel, and drain the in-flight transfers
             (never calling ``transfer.close()`` on a still-submitted transfer —
             pyusb1 does that in an uninterruptible ``handleEvents()`` loop),
          2. reset alt 0, then
          3. release the interfaces and close the handle.
        The device is re-opened lazily on the next :meth:`start_stream` /
        :meth:`set_clock`. This makes Stop -> Start work without a restart.
        """
        if not self.streaming:
            return
        self._running = False                      # <-- stops the resubmit race

        for t in self._pool:
            try:
                if t.isSubmitted():
                    t.cancel()
            except usb1.USBError:
                pass

        deadline = time.time() + 1.0
        while time.time() < deadline:
            if not any(t.isSubmitted() for t in self._pool):
                break
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break

        # Reset the endpoint, then drop the pool.
        try:
            self.h.setInterfaceAltSetting(IFACE_VS, 0)
        except usb1.USBError as e:
            # Benign on Windows (the endpoint is reset when the handle closes);
            # on other platforms a failure here is a real problem, so keep it.
            if _IS_WINDOWS and isinstance(e, usb1.USBErrorIO):
                pass
            else:
                self._log("warning: could not restore alt 0: %s" % e)
        self._pool = []

        # Fully release the device handle (the restart-recovery path). The
        # handle is re-opened on the next start_stream / set_clock.
        self._release_and_close()
        self.streaming = False

    def _on_transfer(self, transfer):
        # Runs inside a ctypes callback: never let an exception escape, and
        # never resubmit once we have decided to shut down.
        try:
            for status, buf in transfer.iterISO():
                if status != usb1.TRANSFER_COMPLETED or len(buf) < 2:
                    continue
                hlen, flags = buf[0], buf[1]
                if hlen < 2 or hlen > len(buf):
                    continue

                self.stats["packets"] += 1
                self.stats["bytes"] += len(buf) - hlen
                if flags & FLAG_STI:
                    self.stats["sti_packets"] += 1
                    self._cur_sti = True
                if flags & FLAG_ERR:
                    self.stats["errors"] += 1
                    self._saw_err = True

                self._cur += buf[hlen:]

                if flags & FLAG_EOF:
                    if len(self._cur) >= MIN_FRAME_BYTES and not self._saw_err:
                        frame = Frame(bytes(self._cur), self._cur_sti, time.time())
                        if self.frame_callback is not None:
                            try:
                                self.frame_callback(frame)
                            except Exception as e:    # noqa: BLE001
                                self._log("frame_callback error: %r" % e)
                    self._cur = bytearray()
                    self._cur_sti = False
                    self._saw_err = False
        except Exception as e:                     # noqa: BLE001
            self._log("callback error: %r" % e)

        if self._running:
            try:
                transfer.submit()
            except usb1.USBError:
                pass                               # shutting down or unplugged

    def pump(self, seconds):
        """Pump the libusb event loop for `seconds` (~20 ms slices).

        Returns True on success, False if the event loop raised (device
        unplugged, bus error). While pumping, ``stats_callback`` is invoked
        about every :data:`STATS_INTERVAL` seconds with a copy of the
        counters.
        """
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError as e:
                self._log("event loop error: %s" % e)
                return False
            now = time.monotonic()
            if self.stats_callback is not None and now - self._last_stats >= STATS_INTERVAL:
                self._last_stats = now
                try:
                    self.stats_callback(dict(self.stats))
                except Exception as e:    # noqa: BLE001
                    self._log("stats_callback error: %r" % e)
        return True

    # -- scanning -----------------------------------------------------------

    def trigger(self):
        """Fire a scan. The firmware runs laser on -> laser shot -> laser off
        -> document shot, and pushes both frames up the video pipe.

        The resulting stills arrive as STI-flagged frames delivered through
        ``frame_callback``; there is nothing to wait for here (the owner
        decides what "enough stills" means).
        """
        self.xu_write(CS_TRIGGER, CMD_TRIGGER)
