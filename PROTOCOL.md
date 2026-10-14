# CZUR Aura Pro — USB protocol notes

Reverse engineered from three captures: two USBPcap traces of the Windows CZUR
software (`win1.pcapng`, `win2.pcapng`) and one usbmon trace of a working
Linux client (`linux1.txt`). Confirmed working on Linux via libusb.

Everything here is observation, not vendor documentation. Selectors marked
*unknown* were seen being written but their meaning is inferred at best.

---

## 1. Device

```
idVendor  0x04FC   (Sunplus Innovation Technology)
idProduct 0x1101
bcdDevice 0x0315
class     0xEF/0x02/0x01  (misc, interface-association)
model     ETR14                      <- XU1 CS 0x1F
firmware  GX1400B_2024.12.05A_V315   <- XU1 CS 0x1D
```

A standard UVC 1.1 camera with two vendor Extension Units, plus an audio
function for the built-in microphone.

| Interface | Class | Purpose |
|---|---|---|
| 0 | 0x0E / 0x01 | VideoControl. Interrupt IN EP 0x81 (status, mps 128) |
| 1 alt 0 | 0x0E / 0x02 | VideoStreaming, idle |
| 1 alt 1 | 0x0E / 0x02 | VideoStreaming, **iso IN EP 0x82**, wMaxPacketSize 0x1400 |
| 2, 3 | 0x01 | Audio (microphone) |

`wMaxPacketSize 0x1400` decodes as 1024 bytes × 3 transactions per microframe =
**3072 bytes per isochronous packet**, which matches `dwMaxPayloadTransferSize`
in the commit block.

### Video topology

```
Camera Terminal (10) -> Processing Unit (3) -> Output Terminal (4)   [image path]
Camera Terminal (10) -> Extension Unit 2 -> Extension Unit 1         [control only]
```

Both extension units sit off to the side of the streaming path. They are pure
vendor control channels.

| Unit | ID | GUID |
|---|---|---|
| XU1 | 1 | `{63610682-5070-49AB-B8CC-B3855E8D221D}` |
| XU2 | 2 | `{46394292-0CD0-4AE3-8783-3133F9EAAA3B}` |

XU1 carries everything interesting. **XU2 was never touched once** across all
captures, in 36 seconds of vendor-software activity.

### Still image capability

From the VideoStreaming input header (`0e 24 01 01 5601 82 00 04 02 01 01 01 00`):

```
bStillCaptureMethod = 2   still images arrive on the same iso pipe, STI bit set
bTriggerSupport     = 1   hardware trigger present (the foot pedal)
bTriggerUsage       = 1   button is a general-purpose event, not auto-capture
```

---

## 2. Vendor control channel (XU1)

All vendor traffic is UVC `SET_CUR` / `GET_CUR` on Extension Unit 1:

```
SET:  bmRequestType 0x21  bRequest 0x01  wValue (CS << 8)  wIndex 0x0100
GET:  bmRequestType 0xA1  bRequest 0x81  wValue (CS << 8)  wIndex 0x0100
```

`wIndex 0x0100` = entity ID 1 in the high byte, interface 0 in the low byte.
`GET_LEN` (`bRequest 0x85`, 2-byte reply) gives each selector's size; the
vendor app calls it before nearly every read.

### Frame format

Payloads are framed as:

```
7a <type> <cmd> [args...] a7
```

`0x7A` opens, `0xA7` closes. The second byte is `0x10`, `0x30` or `0x90` — it
tracks roughly with payload size but the exact rule is not established.

Reads work as **write-then-read on the same selector**: write the command
frame, then `GET_CUR` the selector to collect the reply. Some selectors return
the command frame echoed back followed by the data.

### Selector map

| CS | Len | Command written | Meaning | Confidence |
|---|---|---|---|---|
| 0x03 | ? | — | never touched | unknown |
| **0x0A** | 5 | `7a 10 a9 00 a7` | **scan trigger** | confirmed |
| 0x0E | 21 | — | serial number | confirmed |
| 0x0F | 6 | `7a 30 b9 d0 07 a7` | cmd `b9`, arg 2000 | unknown |
| 0x10, 0x11 | ? | — | never touched | unknown |
| 0x12 | 6 | `7a 90 00 00 a7` | cmd `90` | unknown |
| 0x13 | ? | — | never touched | unknown |
| 0x14 | 5 | `7a 10 9e 01 a7` | cmd `9e`, arg `01` — likely a mode flag | suspected |
| 0x15 | ? | — | never touched | unknown |
| 0x18 | 1024 | address, e.g. `00 10 00 00` | flash/calibration window | confirmed |
| 0x19 | 11 | `7a 30 c3 YYYY MM DD hh mm ss a7` | set RTC | confirmed |
| 0x1D | 29 | `7a 10 00 …` | firmware version | confirmed |
| 0x1E | 4 | `7a 10 a8 a7` | cmd `a8` | unknown |
| 0x1F | 5 | — | model string | confirmed |

`bmControls` for XU1 is `04 e2 9f 71`, advertising selectors 0x03, 0x0A, 0x0E,
0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x18, 0x19, 0x1D, 0x1E, 0x1F.

### Reply encodings

**CS 0x1F — model.** Raw ASCII, no framing:
```
45 54 52 31 34                       ->  "ETR14"
```

**CS 0x1D — firmware.** `0x22` is a literal ASCII double-quote on both sides:
```
7a 10 22 "GX1400B_2024.12.05A_V315" 22 00
```

**CS 0x0E — serial.** Echoed command frame, then 16 ASCII chars:
```
7a 30 00 10 a7 "CETR142505009034"
```

**CS 0x19 — RTC.** Year is big-endian across two bytes, the rest are plain
BCD-free binary. `7a 30 c3 07ea 09 08 15 24 1f a7` = 2026-09-08 21:36:31, which
matched the capture's wall clock to the second.

**CS 0x18 — flash window.** Write a 4-byte little-endian address (`00 10 00 00`
= 0x1000, then `00 20 00 00`, …) then `GET_CUR` 1024 bytes. The vendor app dumps
roughly 60 blocks at startup. Block 2 contains IEEE-754 floats
(`cd cc cc 3d` = 0.1, etc.) — almost certainly dewarp/lens calibration.

> Do not write to CS 0x18 or CS 0x19 speculatively. One is flash, the other is
> the clock.

---

## 3. Scanning

### The trigger

```
bmRequestType 0x21
bRequest      0x01        SET_CUR
wValue        0x0A00      CS 0x0A
wIndex        0x0100      XU1, interface 0
wLength       5
data          7a 10 a9 00 a7
```

This is the entire scan command. **The host never touches the laser.** There is
no laser-on write and no laser-off write anywhere in any capture. The firmware
receives `a9` and autonomously runs:

```
laser on -> laser exposure -> laser off -> document exposure -> resume preview
```

Both resulting frames come up EP 0x82 with the STI bit set.

Two hard prerequisites, both learned the hard way:

1. **The stream must be running.** `SET_INTERFACE 1, alt 1` after a successful
   probe/commit. The scan is a streaming operation; with no stream the command
   is silently ignored.
2. **Isochronous transfers must be in flight.** Selecting the altsetting opens
   the pipe but moves no data. The firmware needs somewhere to put ~1–2.4 MB.
   Queue several URBs before triggering.

`GET_CUR` on CS 0x0A is **not** a success check. It returns `7a 10 a9 00 a7`
regardless — the same bytes were read in capture 1 before anything had ever
written to that selector. Detect success by watching for STI frames.

### Timing

From `linux1.txt` (usbmon, microsecond timestamps):

| Δ from trigger | Event |
|---|---|
| 0 ms | `SET_CUR` CS 0x0A completes |
| +511 ms | first STI-flagged iso packet |
| ~+527 ms | second still begins |
| ~+1.6 s | preview resumes |

Both Windows captures showed the same shape: a ~370 ms silent gap, still #1, a
~350 ms gap, still #2, an ~830 ms gap, then preview.

### What comes back

Two frames per scan, one exposed for the laser lines and one for the document:

| Frame | Resolution |
|---|---|
| 1 | 4320 × 3240 (full sensor) |
| 2 | 1536 × 1152 (preview resolution) |

The laser frame is dark, since it is exposed for visible laser lines rather than
the page. Use the JPEG SOF dimensions to tell them apart rather than relying on
arrival order.

---

## 4. The foot pedal

**There is no USB event for the pedal.** This took three captures to establish:

- Capture 1 (pedal pressed): zero host writes, zero interrupt URBs, and STI
  frames arrived anyway.
- Capture 2 (software button, no pedal): the status pipe EP 0x81 was open and
  armed — a URB was submitted at t=17.845 and was still pending when the capture
  ended — and it never delivered a single byte.

The pedal is wired to the scanner body, not to the PC. The firmware handles the
press and runs the identical capture routine. The only host-visible signature is
STI-flagged frames arriving unsolicited.

So detection is: watch for `payload[1] & 0x20` on frames you did not request.
That is the same code path that reassembles frames, so pedal support is
essentially free once streaming works.

The descriptor does advertise `bTriggerSupport = 1` with `bTriggerUsage = 1`,
which per UVC would mean button events on the status endpoint. That mechanism
appears to be advertised but unused.

---

## 5. Video stream format

MJPEG on iso EP 0x82. Each isochronous packet begins with a 2-byte UVC payload
header:

```
byte 0   bHeaderLength   always 0x02 on this device
byte 1   bmHeaderInfo
           0x01  FID          frame ID toggle
           0x02  EOF          end of frame
           0x20  STI          still image (this is the scan/pedal signal)
           0x40  ERR          error
           0x80  EOH          end of header
```

Reassembly notes:

- **Split frames on EOF only.** This device toggles FID *mid-frame* — five FID
  runs per preview frame were observed — so FID-based framing produces garbage.
- Preview runs at 2.5 fps in practice (EOF every ~400 ms) despite the descriptor
  advertising 30 fps.
- Many URBs complete with all packet lengths zero. That is normal: the device
  simply has nothing to send between frames.
- Sanity-check reassembly with `FF D8` at the start and `FF D9` at the end.

### Negotiation

Exact bytes from `win2.pcapng`, replayed verbatim by the working client:

```
VS_PROBE        (CS 0x01, wIndex 0x0001, 26 B)
  00 00 01 06 15 16 05 00 00 00 00 00 00 00 00 00
  01 00 00 00 80 00 00 00 00 00

VS_STILL_PROBE  (CS 0x03, wIndex 0x0001, 11 B)
  01 01 00 00 00 80 00 00 0c 00 00
   |  |  |  '-----------' '--------- dwMaxPayloadTransferSize = 3072
   |  |  '- bCompressionIndex        dwMaxVideoFrameSize = 0x00800000
   |  '---- bFrameIndex 1 -> 4320x3240
   '------- bFormatIndex 1

VS_COMMIT       (CS 0x02, wIndex 0x0001, 26 B)
  00 00 01 06 15 16 05 00 00 00 00 00 00 00 00 00
  01 00 00 00 80 00 00 0c 00 00
```

Note that COMMIT differs from PROBE only in `dwMaxPayloadTransferSize`
(`00 00 00 00` → `00 0c 00 00`).

**Zeroing the two size fields in STILL_PROBE makes the scan fail silently.**
The trigger is accepted, no error is returned, and no stills ever arrive.

---

## 6. Startup sequence

What the Windows software does, in order (times from `win2.pcapng`):

| t (s) | Request |
|---|---|
| 14.170 | `SET_CUR` PU(3) CS 0x05 — power line frequency = 1 (50 Hz) |
| 14.182 | XU1 CS 0x1D — firmware version |
| 17.976 | XU1 CS 0x1F — model |
| 18.084 | XU1 CS 0x0E — serial |
| 18.094 | `VS_PROBE`, `VS_STILL_PROBE`, `VS_COMMIT` |
| 18.120 | `SET_INTERFACE 1, alt 1` — streaming starts |
| 18.203 | XU1 CS 0x19 — set RTC |
| 18.205 | XU1 CS 0x1E ← `7a 10 a8 a7` |
| 18.205 | XU1 CS 0x14 ← `7a 10 9e 01 a7` |
| 18.235 | XU1 CS 0x1D — firmware version again |
| 18.420 | XU1 CS 0x12 ← `7a 90 00 00 a7` |
| 18.42+ | XU1 CS 0x18 — ~60 calibration blocks |
| 18.474 | Camera Terminal(10) CS 0x0D, 0x0B — pan/tilt, zoom |
| 18.579 | XU1 CS 0x0F ← `7a 30 b9 d0 07 a7` |
| 21.689 | **XU1 CS 0x0A ← `7a 10 a9 00 a7`** — scan button pressed |

The working Linux client replays only the three post-streaming writes (0x1E,
0x14, 0x0F). Whether any of them are actually required is untested — see open
questions.

---

## 7. Linux access

No driver replacement needed. libusb detaches `uvcvideo` on claim and reattaches
on release:

```python
h.setAutoDetachKernelDriver(True)
h.claimInterface(0)   # VideoControl — needed for the XU control requests
h.claimInterface(1)   # VideoStreaming — needed for the iso pipe
```

While claimed, the scanner disappears from `/dev/video*`. That is a per-process
lock, not a system change; closing the handle restores it. The tail of
`linux1.txt` shows `uvcvideo` coming back and re-probing every control with
`GET_INFO` immediately after release.

For non-root access:

```
# /etc/udev/rules.d/70-czur.rules
SUBSYSTEM=="usb", ATTR{idVendor}=="04fc", ATTR{idProduct}=="1101", MODE="0666"
```

### Teardown

Cancelled isochronous transfers complete with `-ENOENT`
(`LIBUSB_ERROR_NOT_FOUND`). If the completion callback resubmits
unconditionally, the cancelled transfers get requeued, torn down again, and the
second round fails with `-EIO` from inside a ctypes callback. Guard the
resubmit with a `running` flag, then drain until nothing is submitted before
restoring alt 0.

### Windows

libusb needs WinUSB bound (via Zadig), which displaces `usbvideo.sys` and stops
the scanner working as a normal webcam until reverted. Bind the *video function*
specifically, not the composite device, or the microphone interfaces go with it.

There is a no-swap alternative for the trigger only: `usbvideo.sys` exposes the
extension units as KS property sets keyed by the XU GUID, reachable through
`IKsControl::KsProperty` with the GUID as the property set and the control
selector as the property ID. That cannot see the STI bit, so it cannot support
the pedal.

---

## 8. Open questions

- Is there a standalone laser on/off control? None appeared in any capture. The
  argument byte in `7a 10 a9 <arg> a7` is `00` in every observation and is the
  most likely place to look — try `01`, `02`.
- Are the three post-streaming writes (0x1E `a8`, 0x14 `9e 01`, 0x0F `b9 2000`)
  required for a scan, or vendor housekeeping? Drop them one at a time.
  `0x14 ← 9e 01` is the prime suspect for a mode flag gating laser use.
- What are CS 0x03, 0x10, 0x11, 0x13, 0x15? Advertised in `bmControls`, never
  used. `GET_LEN` then `GET_CUR` will map them safely.
- What is XU2 for? Eleven advertised selectors (0x01–0x0B), zero traffic.
- What is the CS 0x18 flash layout? Block 2 holds floats that look like dewarp
  coefficients. Mapping this would allow reimplementing CZUR's page flattening.
- Does `VS_STILL_PROBE` `bFrameIndex` select the still resolution? Ten MJPEG
  frame descriptors exist; only index 1 has been exercised.
