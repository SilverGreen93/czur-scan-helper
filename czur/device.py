"""
czur.device - raw-USB driver for the CZUR Aura Pro book scanner.

The Qt-free core of the app: no Qt imports, no printing, no blocking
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

Device removal
--------------
Pulling the USB cable is a normal event, not a fatal one. The first transfer
that comes back with a "the device is gone" status sets :data:`Scanner.lost`;
:data:`Scanner.pump` then returns ``False`` and stops re-entering libusb, and
``stop_stream`` / ``close`` become best-effort (every call on a dead handle is
swallowed). The owner is expected to drop the device and call :meth:`open`
again later -- see czur.worker, which does exactly that and resumes the stream.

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

# Transfer statuses that mean "this device is not there any more" (cable pulled,
# device reset, taken over by the OS). Their buffer is owned by libusb again and
# must never be read -- see Scanner._on_transfer.
LOST_STATUSES = frozenset((usb1.TRANSFER_NO_DEVICE, usb1.TRANSFER_ERROR))

# Empty transfers in a row that carry one of those statuses before we call it:
# one is a normal gap in the video, a whole pool of them is a missing scanner.
LOST_STREAK = ISO_TRANSFERS


def _bus_check_hint(vid: int = VID, pid: int = PID) -> str:
    """How to check on this OS whether the scanner is on the bus at all.

    Appended to :meth:`Scanner.open`'s "not found" error, where a command the
    user does not have is worse than no command: ``lsusb`` is Linux-only, macOS
    lists USB devices with ``ioreg``, and Windows has neither - and on Windows
    "not found" usually means "found, but on a driver libusb cannot open", which
    is what czur.driver reports (the worker runs it as soon as the open fails),
    so adding a shell command there would be wrong twice over.
    """
    if sys.platform == "win32":
        return ""
    if sys.platform == "darwin":
        return " Check 'ioreg -p IOUSB' for %04x:%04x." % (vid, pid)
    return " Check lsusb."


def _received_bytes(transfer):
    """Bytes an isochronous transfer brought back, from its packet descriptors.

    Not ``transfer.getActualLength()``: libusb leaves a transfer's actual_length
    at 0 for isochronous transfers and reports what arrived per packet only, so
    that would make every transfer look empty and no video would ever be parsed.
    The descriptors are plain structs inside the transfer; reading them never
    touches the data buffer, so this is safe after the device has gone too.
    """
    return sum(p["actual_length"] for p in transfer.getISOSetupList())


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
        self._lost = False
        self._empty_streak = 0
        self._pool = []
        self._cur = bytearray()
        self._cur_sti = False
        self._saw_err = False
        self._last_stats = 0.0
        self.stats = {"packets": 0, "bytes": 0, "sti_packets": 0, "errors": 0}

    # -- state ----------------------------------------------------------------

    @property
    def lost(self) -> bool:
        """True once the device has been reported gone by libusb.

        Set from the transfer callback (or by a failing event loop); the owner
        notices it when :meth:`pump` returns ``False`` and is then expected to
        :meth:`close` and re-:meth:`open` the device. Cleared by :meth:`open`.
        """
        return self._lost

    # -- lifecycle ----------------------------------------------------------

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self):
        """Open the device and claim both interfaces. Raises on failure.

        Also clears :attr:`lost`, so this is the call the owner uses to recover
        from a removal (the device has to reappear on the bus first).
        """
        self._lost = False
        self._empty_streak = 0
        ctx = usb1.USBContext()
        try:
            h = ctx.openByVendorIDAndProductID(self.vid, self.pid)
        except Exception:
            ctx.close()
            raise
        if h is None:
            ctx.close()
            raise RuntimeError(
                "no %04x:%04x found. Is the scanner powered on and plugged in?%s"
                % (self.vid, self.pid, _bus_check_hint(self.vid, self.pid))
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
        try:
            self.h.claimInterface(IFACE_VC)
            self.h.claimInterface(IFACE_VS)
        except usb1.USBError:
            # Half-claimed: drop it so the next attempt starts from scratch and
            # nothing is left to be closed from the garbage collector.
            self._release_and_close()
            raise

    def close(self):
        """Stop streaming (best effort) and release the device. Idempotent."""
        if self.h is not None:
            try:
                self.stop_stream()
            except Exception as e:
                self._log("warning: stop_stream failed: %s" % e)
        self._release_and_close()
        self._lost = False
        self._empty_streak = 0

    def _release_and_close(self):
        """Release the claimed interfaces and drop the handle. Idempotent.

        This is also the unplugged-scanner path, so no call here may propagate:
        once the device is gone every libusb call can fail, and ``self.h`` /
        ``self.ctx`` are cleared *first* so that a later garbage collection
        cannot free them again (or on the wrong thread).
        """
        h, self.h = self.h, None
        if h is not None:
            for iface in (IFACE_VS, IFACE_VC):
                try:
                    h.releaseInterface(iface)
                except Exception as e:    # noqa: BLE001 - teardown must not raise
                    if not self._lost:
                        self._log("warning: could not release interface %d: %s" % (iface, e))
            try:
                h.close()
            except Exception as e:    # noqa: BLE001 - teardown must not raise
                if not self._lost:
                    self._log("warning: could not close the device handle: %s" % e)
        ctx, self.ctx = self.ctx, None
        if ctx is not None:
            try:
                ctx.close()
            except Exception as e:    # noqa: BLE001 - nothing sensible to do
                self._log("warning: could not close the USB context: %s" % e)
        # Only drop the iso pool now: closing the context already ran the
        # transfers' finalizers. Reaching them through the garbage collector
        # instead could land in usb1's uninterruptible
        # "while isSubmitted: handleEvents()" loop, which never ends once the
        # context is gone.
        self._pool = []
        self._cur = bytearray()

    def _log(self, msg):
        if self.log_callback is not None:
            self.log_callback(msg)

    # -- vendor control channel ---------------------------------------------

    def xu_write(self, cs, data):
        if self.h is None:
            raise RuntimeError("the scanner is closed (was it unplugged?)")
        self.h.controlWrite(RT_SET, SET_CUR, cs << 8, XU1, data, timeout=2000)

    def xu_read(self, cs, length):
        if self.h is None:
            raise RuntimeError("the scanner is closed (was it unplugged?)")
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
        self._lost = False
        self._empty_streak = 0
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_PROBE << 8, 0x0001, PROBE, timeout=2000)
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_STILL_PROBE << 8, 0x0001, STILL_PROBE, timeout=2000)
        self.h.controlWrite(RT_SET, SET_CUR, CS_VS_COMMIT << 8, 0x0001, COMMIT, timeout=2000)
        self.h.setInterfaceAltSetting(IFACE_VS, ALT_STREAMING)
        self.streaming = True

        self._running = True
        self._pool = []
        self._cur = bytearray()          # never prepend a dead stream's leftovers
        self._cur_sti = False
        self._saw_err = False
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

        # Count only what *this* stream delivers: the counters keep growing
        # across stop/start (the GUI derives rates from their deltas), so a
        # "did any video arrive at all" check needs a per-stream baseline.
        base_packets, base_bytes = self.stats["packets"], self.stats["bytes"]
        self.pump(settle)
        got = self.stats["bytes"] - base_bytes
        if got == 0:
            raise RuntimeError(
                "the scanner accepted the video format but sent no data "
                "(0 bytes in %.1f s). Try powering the scanner off and on "
                "again, or plugging it into a different USB port. If that "
                "does not help, the scanner may have been unplugged or "
                "another process may hold the device." % settle
            )
        self._log("stream up: %d packets, %.1f MB in %.1f s"
                  % (self.stats["packets"] - base_packets, got / 1e6, settle))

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

        After a removal (:attr:`lost`) the same sequence runs, only quieter:
        every call on the dead handle is expected to fail, and the endpoint
        reset is skipped because there is no endpoint left to reset.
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

        # Let the cancellations (and, after a removal, libusb handing back every
        # queued transfer) complete, so nothing is still submitted when the
        # context is closed. The callback returns immediately while _running is
        # False, so this can only be as slow as libusb noticing it has nothing.
        deadline = time.time() + 1.0
        while self.ctx is not None and time.time() < deadline:
            if not any(t.isSubmitted() for t in self._pool):
                break
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break

        # Reset the endpoint, then drop the pool.
        if self.h is not None and not self._lost:
            try:
                self.h.setInterfaceAltSetting(IFACE_VS, 0)
            except usb1.USBError as e:
                # Benign on Windows (the endpoint is reset when the handle closes);
                # on other platforms a failure here is a real problem, so keep it.
                if _IS_WINDOWS and isinstance(e, usb1.USBErrorIO):
                    pass
                else:
                    self._log("warning: could not restore alt 0: %s" % e)

        # Fully release the device handle (the restart/replug recovery path). It
        # is re-opened on the next start_stream / set_clock.
        self._release_and_close()
        self.streaming = False

    def _on_transfer(self, transfer):
        """libusb completion callback (a ctypes callback on the pumping thread).

        Never lets an exception escape and never resubmits once we have decided
        to shut down. Most importantly it must not touch the buffer of a transfer
        that delivered nothing: when the cable is pulled, libusb hands *every*
        queued transfer back at once (8 here, 128 packets each) with a "no
        device" status, and reading such a buffer makes usb1 build ctypes views
        of memory libusb already owns again. That used to abort the whole
        interpreter (``Fatal Python error: _PyThreadState_Attach: non-NULL old
        thread state``). Reading the transfer's status and its packet
        descriptors (see _received_bytes) is enough to keep out of it.

        Everything else is deliberately left as permissive as possible: isochronous
        video arrives in whatever-sized chunks the camera felt like sending, so a
        transfer or packet the driver does not like still gets parsed and its
        packets are filtered one by one (see _consume).
        """
        if not self._running or self._lost:
            return                     # tearing down, or the device already went
        try:
            status = transfer.getStatus()
            if status == usb1.TRANSFER_NO_DEVICE:
                self._lost = True
                return
            if not _received_bytes(transfer):
                # An empty round trip: nothing to parse -- and, after a removal,
                # nothing whose buffer we are allowed to touch either. Empty
                # transfers are normal (the camera does not always fill a whole
                # 16 ms window), so they go straight back in the queue; only a
                # whole pool of them, reported as gone, means the scanner left.
                self._empty_streak += 1
                if status in LOST_STATUSES and self._empty_streak >= LOST_STREAK:
                    self._lost = True
                    return
            else:
                self._empty_streak = 0
                self._consume(transfer)
        except Exception as e:                     # noqa: BLE001
            self._log("callback error: %r" % e)

        if not self._running or self._lost:
            return
        try:
            transfer.submit()
        except Exception as e:                     # noqa: BLE001
            # A transfer we cannot hand back to the device means the stream stops
            # by itself, so report the loss now instead of pumping an event loop
            # that has nothing left to deliver.
            self._lost = True
            self._log("resubmit failed: %s" % e)

    def _consume(self, transfer):
        """Append one transfer's payload to the frame being built and deliver it
        on its EOF packet. Only ever called from _on_transfer."""
        for status, buf in transfer.iterISO():
            # Short and even empty packets are normal here: the camera sends what
            # it has. Only a device-reported error marks the frame unusable.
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

    def pump(self, seconds):
        """Pump the libusb event loop for `seconds` (~20 ms slices).

        Returns True on success, False if the device went away or the event loop
        raised (unplugged, bus error) — in both cases :attr:`lost` is set and no
        further libusb call is made from here, so the owner can safely close and
        re-open the device. While pumping, ``stats_callback`` is invoked about
        every :data:`STATS_INTERVAL` seconds with a copy of the counters.
        """
        if self.ctx is None:
            self._lost = True
            self._log("event loop error: device is closed")
            return False
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._lost:
                self._log("device disconnected")
                return False
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError as e:
                self._log("event loop error: %s" % e)
                self._lost = True
                return False
            if self._lost:
                # A callback in this slice reported the removal: stop re-entering
                # libusb and let the owner deal with it.
                self._log("device disconnected")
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
