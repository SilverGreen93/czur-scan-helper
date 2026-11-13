# CZUR Scan Helper — GUI App Plan

A full-featured cross-platform GUI for the CZUR Aura Pro book scanner, built on top of the
existing `czur.py` raw-USB (libusb) driver.

- **Date:** 2026-10-15
- **Target platforms:** Windows + Linux (macOS out of scope for now)
- **Toolkit:** PyQt6 (Python bindings for Qt 6)
- **Features in scope:** live preview, scan + save stills, foot-pedal mode, settings panel
- **Out of scope (v1):** multi-scan / batch (trivial to add later), macOS

---

## 1. Why PyQt6

> Originally planned on PySide6; the app was later ported to PyQt6 (same Qt 6 API, signals are
> `pyqtSignal` and all enum members are fully scoped, e.g. `Qt.ItemDataRole.UserRole`).

PyQt6 is the best-fit Python GUI toolkit for a **full-featured native** desktop app that
must run on Windows and Linux (and could extend to macOS later): a real modern cross-platform
widget toolkit, native file dialogs, and solid theming/DPI handling. Tkinter would work but is
dated and a poor fit for "full-featured"; a web-based UI adds a bridge layer without solving any
of the project's actual problems.

**Key point:** the GUI toolkit is the *low-risk* part. The real cross-platform risk lives in
(a) libusb + per-OS driver access and (b) the threading/event-loop model. Most effort goes there.

---

## 2. Core architecture: one worker thread owns the USB

The single most important decision, and what makes the app correct on both OSes.

- A **dedicated worker thread owns the libusb `USBContext`** and pumps the event loop
  (`ctx.handleEventsTimeout`). **All** libusb calls — control transfers, submit/cancel,
  `start_stream` / `stop_stream` — happen there. The Qt GUI thread **never** touches libusb.
- **Why:** the current `Scanner` drives libusb via a blocking `pump()` and a ctypes callback
  (`_on_transfer`) that runs on whichever thread pumps. That cannot run on the Qt main thread
  (the UI would freeze). The ctypes callback must be **buffer-only** (no blocking, no Qt widget
  access, no libusb re-entry).

### Data flow

```
              GUI thread (Qt)                           worker thread
  ┌─────────────────────────────┐   command queue    ┌──────────────────────────────┐
  │ buttons: Scan / Pedal /     │ ────────────────▶ │ run(): open → start_stream   │
  │ Start-Stop / Set-clock      │   ("trigger",…)    │   loop { handleEventsTimeout │
  │                             │                    │         drain commands       │
  │ QLabel preview, thumbs,     │ ◀──────────────── │         flush stills         │
  │ status bar, settings        │   Qt signals       │         emit stats }         │
  └─────────────────────────────┘  (queued)          │ _on_transfer (callback):     │
                                                     │   buffer frame only          │
                                                     └──────────────────────────────┘
```

- **GUI → worker:** a `queue.Queue` of commands drained each pump iteration (no cross-thread
  method calls, no second Qt event loop required).
- **worker → GUI:** Qt signals delivered via queued connections to the GUI thread (works even
  though the worker runs a raw pump loop).

### Signals (worker → GUI)

| Signal | Payload | Meaning |
|---|---|---|
| `preview_ready` | `Frame` | A new preview (non-STI) frame is available |
| `stills_ready` | `list[Frame]` | A batch of stills arrived and the stream went quiet |
| `stats` | `dict` | Stream counters (packets, bytes, sti_packets, errors) |
| `state_changed` | `str` | `stopped` / `previewing` / `scanning` / `error` |
| `identity` | `dict` | `{model, firmware, serial}` |
| `log` | `str` | Informational line |
| `error` | `str` | Error line (device not found, access denied, …) |

### Commands (GUI → worker queue)

`("trigger",)` · `("set_clock",)` · `("start_stream",)` · `("stop_stream",)` · `("stop",)`

---

## 3. Code layout (USB logic stays Qt-agnostic and testable)

```
czur-scan-helper/
  czur/
    __init__.py
    device.py      # Scanner, Frame, constants — NO Qt, NO printing.
                   #   Adds frame_callback(frame) + stats_callback(stats) hooks.
    worker.py      # ScannerWorker(QThread): owns device, pump loop, stills
                   #   state machine, command queue, emits the signals above.
    output.py      # save(frames, outdir, prefix) — moved out of the CLI.
  gui/
    __init__.py
    main_window.py # controls, status bar, thumbnails, settings entry
    preview.py     # preview pane (QLabel scaled for v1; QGraphicsView upgrade)
    settings.py    # SettingsDialog + QSettings persistence
  main.py          # QApplication entry; shows MainWindow
  requirements.txt # PyQt6, libusb1
```

**What moves where:**

- **Stays in `device.py`:** `open`, `close`, `start_stream`, `stop_stream`, `_on_transfer`,
  `pump`, `trigger`, `set_clock`, `identity`, `xu_write`, `xu_read`, `Frame`, `jpeg_size`, and
  all the protocol constants.
- **Removed from `device.py` / reimplemented in `worker.py`:** the blocking
  `scan`, `collect_stills`, and `wait_for_pedal` become the worker's event-driven stills state
  machine (below).
- **Removed:** the CLI (`argparse`, `main`) and all `print`-based logging — replaced by signals.

`device.py` exposes completed frames via a **callback** it invokes on the worker thread, so the
module stays Qt-free and unit-testable. `worker.py` implements that callback to emit signals.

---

## 4. Worker lifecycle & the stills state machine

- **Start:** open device → read `identity()` (emit) → optional `set_clock` → `start_stream()` →
  enter the pump loop.
- **Pump loop (worker thread), each iteration:**
  1. Drain the command queue (handle `trigger` / `set_clock` / `start_stream` / `stop_stream` /
     `stop`).
  2. `ctx.handleEventsTimeout(~20 ms)`.
  3. If stills are buffered and the stream has been quiet for `quiet_for`, flush them → emit
     `stills_ready`, then clear the buffer.
  4. Emit `stats` roughly every 500 ms.
- **Callback (worker thread, buffer-only):** on each completed frame — if `is_still`, append to
  the stills buffer and record a timestamp; otherwise set `latest_preview`. No libusb calls, no
  Qt, no blocking, no exceptions escaping.
- **Scan:** GUI sends `trigger` → worker does `xu_write` (on the worker thread) → firmware pushes
  2 stills (laser + document) → callback buffers them → pump loop flushes when quiet →
  `stills_ready([laser, doc])`.
- **Pedal mode:** no trigger; the *same* "stills arrived → quiet → flush" path fires whenever the
  pedal sends stills. **One code path covers both scan and pedal** — the GUI only decides whether
  to trigger.
- **Stop / window close:** send `stop` → loop exits → `finally: scanner.close()` on the worker
  thread → `worker.wait()`.

**Invariant (enforced in review):** every `self.h.*` / `self.ctx.*` call is on the worker thread;
the ctypes callback is buffer-only; the GUI reads only via signals.

---

## 5. GUI spec

- **Control row:** Start/Stop preview · Scan · Pedal (toggle) · Set clock · Open folder.
- **Preview pane:** `QLabel` + `setScaledContents` for v1 (upgrade to `QGraphicsView` for
  zoom/fit later). A 33 ms `QTimer` on the GUI thread coalesces `preview_ready` into a single
  repaint (dropping stale frames) → no 30 fps repaint storm.
- **Thumbnails:** `QListWidget` (icons) of the current session's stills; double-click opens in the
  system image viewer; context menu "open folder".
- **Status bar:** device identity (model / firmware / serial), stream stats (packets/s, MB/s, STI,
  errors), state (Previewing / Scanning / Idle), and the last action.
- **Settings dialog** (persisted via `QSettings`): output directory, clock-on-start, pedal default,
  filename pattern, save-preview toggle.
  - *Resolution is device-fixed — MJPEG 1536×1152 preview, 4320×3240 stills — so it is not a
    setting.*
- **Dependency rule:** Scan and Pedal require the stream to be running → those controls are
  disabled while preview is stopped.

---

## 6. Cross-platform specifics (Windows + Linux)

- **Windows driver first-run:** detect "no device / `LIBUSB_ERROR_NOT_FOUND`" → show a dialog with
  guidance to bind **WinUSB / libusb-kwin** for `04FC:1101` (via Zadig), plus a **Retry** button.
  Consider bundling Zadig. This is the one thing the app cannot do silently.
- **Linux permissions:** detect `LIBUSB_ERROR_ACCESS` → guide on the `video` / `plugdev` group or a
  udev rule. Keep the existing `setAutoDetachKernelDriver` no-op for Windows (it is a real op on
  Linux).
- **Device held by the vendor app:** the existing "streaming started but no video arrived" check →
  surface a clear "another process holds the scanner" error.
- **Packaging:** PyInstaller per OS, `--windowed` on Windows, bundle the libusb native lib
  (`--collect-all libusb1` / add-binary), app icon. Expect a large Qt payload.

---

## 7. Task plan (phased, with acceptance checks)

### Phase 0 — De-risk threading before building UI
1. Package layout + `requirements.txt`.
2. `czur/device.py`: extract `Scanner` (Qt-free), add frame/stats callbacks, drop the CLI/print and
   the blocking `scan` / `collect_stills` / `wait_for_pedal`.
3. `czur/worker.py` + a **headless smoke test**: run the worker for ~5 s, assert preview frames +
   stats arrive; then send `trigger` and assert `stills_ready` fires on the GUI thread.
   *(Validates the entire risky part before any UI work.)*

**Done (2026-10-17).** `czur/` package + `tests/test_worker_smoke.py`, both tests PASS against the
physical scanner: identity → stream up → preview (1536×1152 JPEG) + stats on the main thread →
trigger → `stills_ready` on the main thread with both stills (4320×3240 laser + 1536×1152 doc) →
clean shutdown, no leaked handles; error path (bogus VID:PID) surfaces via signals and shuts down
cleanly. Two implementation notes:
- The worker retries `open()` 3× with 2 s backoff: on this box `uvcvideo` re-binds after every
  release and the device re-enumerates (USB reset) roughly every ~10 min, and `open()` fails with
  `LIBUSB_ERROR_IO` inside that window. The Phase 2 first-run dialog should therefore distinguish
  "no device" (retry helps) from "open failed while present" (suggest unbinding `uvcvideo`).
- `czur.device` imports zero Qt (verified); the ctypes callback stays buffer-only — frames/stats/
  logs flow through the worker's signals, emitted from the pump loop, never from inside the
  callback.

### Phase 1 — Core GUI
4. `gui/main_window.py`: control row + status bar, wired to the worker signals.
5. `gui/preview.py`: preview pane (`QLabel` + coalescing `QTimer`).
6. Save stills on `stills_ready` (via `czur/output.py`) + thumbnails + status update.
7. Pedal mode (same `stills_ready` path, no trigger).

**Done (2026-10-17).** `gui/preview.py`, `gui/main_window.py`, `main.py`,
`tests/test_gui_smoke.py` — GUI smoke test PASSES end-to-end against the physical
scanner: identity in status bar → "Start preview" → real 1536×1152 frame painted via
the 33 ms coalescing timer → pedal toggle enforces the Scan/Pedal dependency rule →
"Scan" saves both stills to disk + two working thumbnails (double-click path stored
per item, context menu Open image/folder) → "Stop preview" re-wires controls and
clears the pane → close exits the worker cleanly.
- Pedal mode: the GUI only retires the Scan button and shows a hint; capture rides
  the *same* worker `stills_ready` path (validated by the scan flow + Phase 0).
  Pressing the physical pedal itself is the one step the automated test cannot do.
- Pedal/Scan dependency: `btn_scan` is enabled only while previewing and pedal mode
  is off; pedal mode is only available while the stream runs (per §5 dependency rule).
- Qt6 notes: `QDesktopServices` lives in `QtGui`; `QImageReader` needs a `QBuffer`
  for in-memory JPEGs (used for downscaled thumbnail decode).
- Output dir defaults to the repo `scans/`; `MainWindow(outdir=…)` makes it
  testable. Settings entry is present but disabled until Phase 2.

### Phase 2 — Settings & UX
8. `gui/settings.py` + `QSettings` persistence.
9. First-run / device-not-found dialog (platform-specific guidance + Retry).
10. Error/log surfacing in the status bar (+ optional log panel).

### Phase 3 — Packaging & hardening
11. PyInstaller spec for Windows + Linux; bundle libusb; icon; app name.
12. Test matrix on **both** OSes: launch → preview → scan → pedal → settings persist →
    driver-not-found path → clean shutdown (no leaked handles).
13. Polish: window-size persistence, DPI, keyboard shortcuts, context menus.

---

## 8. Risks → mitigations

| Risk | Mitigation |
|---|---|
| Threading / callback safety (the big one) | Phase 0 spike validates the worker headless before UI work |
| 30 fps preview signal storm | GUI 33 ms `QTimer` coalescing + drop-stale |
| ctypes callback blocking / re-entry | callback is buffer-only; all libusb calls on the worker thread |
| Windows driver first-run UX | detect + guided dialog (+ optionally bundled Zadig) |
| Device held / permission errors | explicit detection + clear per-OS guidance |

---

## 9. Assumptions / defaults (veto anytime)

- App name **"CZUR Scan Helper"**, matching window title.
- Preview pane = `QLabel` for v1 (`QGraphicsView` upgrade later).
- No multi-scan / batch (trivial to add later as a looping `trigger`).
- English UI only.

---

## 10. Open items to decide before/while building

- Should we bundle **Zadig** for the Windows first-run flow, or link out to it?
- App **icon** asset — do we have one, or use a placeholder?
- Do we want an **optional log panel** in the main window, or status-bar-only?
