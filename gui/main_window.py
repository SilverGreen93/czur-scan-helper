"""
gui.main_window — the CZUR Scan Helper main window.

Layout (per GUI_PLAN.md §5):

    ┌──────────────────────────────────────────────────────────────┐
    │ [Start/Stop preview] [Scan] [Pedal mode]  [Set clock] [Open folder] │
    ├───────────────────────────────────────────────┬──────────────┤
    │                                               │  session     │
    │                   preview pane                │  stills      │
    │                                               │  (thumbs)    │
    ├───────────────────────────────────────────────┴──────────────┤
    │ device · state · stats                          last message │
    └──────────────────────────────────────────────────────────────┘

Threading: this class lives on the GUI thread and talks to the scanner only
through ``ScannerWorker`` — commands out (buttons), signals in (status bar,
preview pane, thumbnails). It never touches libusb.
"""

from __future__ import annotations

import os
import time

from PyQt6.QtCore import QBuffer, QIODevice, QSize, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtGui import QAction, QIcon, QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from czur.device import PID, VID
from czur.output import new_session_dir, rotate_image, save
from czur.output import DEFAULT_MODE
from czur.worker import ERROR, PREVIEWING, SCANNING, STOPPED, ScannerWorker
from .preview import PreviewPane
from .settings import Settings, SettingsDialog

THUMB_W = 140     # px, thumbnail box width (panel = 140+48 = 188; minus the
THUMB_H = 105     # frame and vertical scrollbar the icon fits — no scrollbar)

# Default output folder: the repo's scans/ directory (stable regardless of
# the current working directory).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUTDIR = os.path.join(_REPO_ROOT, "scans")

_STATE_TEXT = {
    STOPPED: "Idle",
    PREVIEWING: "Previewing",
    SCANNING: "Scanning…",
    ERROR: "Error",
}


class MainWindow(QMainWindow):
    def __init__(self, outdir: str = DEFAULT_OUTDIR, parent=None,
                 vid: int = VID, pid: int = PID):
        super().__init__(parent)
        self.outdir = outdir
        self._state = STOPPED
        self._closing = False
        self._last_stats = None
        self._last_stats_t = None
        self._session_dir = None    # current scan-session directory (None until the first scan)
        self.settings = Settings(outdir=outdir)
        self.setWindowTitle("CZUR Scan Helper")
        self.resize(1100, 720)

        self.worker = ScannerWorker(vid=vid, pid=pid)

        # -- widgets ------------------------------------------------------------
        self.btn_preview = QPushButton("Start preview")
        self.btn_scan = QPushButton("Scan")
        self.btn_folder = QPushButton("Open folder")

        self.preview = PreviewPane()

        # -- left panel: color mode (applies to the main 12 MP image) --------
        self.rb_color = QRadioButton("Color")
        self.rb_gray = QRadioButton("Grayscale")
        self.rb_bw = QRadioButton("Black && white")
        for rb, m in ((self.rb_color, "color"), (self.rb_gray, "grayscale"), (self.rb_bw, "bw")):
            rb.setChecked((self.settings.mode or DEFAULT_MODE) == m)
        self._color_mode = "color"
        for rb in (self.rb_color, self.rb_gray, self.rb_bw):
            rb.toggled.connect(self._on_mode_toggled)

        # Flatten: straighten the page using the laser lines (measured on the
        # laser image, applied to the 12 MP image).
        self.chk_flatten = QCheckBox("Flatten")
        self.chk_flatten.setChecked(bool(self.settings.flatten))
        self.chk_flatten.toggled.connect(self._on_flatten_toggled)

        # Auto-crop: detect the page and drop the desk margin (applies to the
        # 12 MP image, after flattening).
        self.chk_crop = QCheckBox("Auto-crop")
        self.chk_crop.setChecked(bool(self.settings.crop))
        self.chk_crop.toggled.connect(self._on_crop_toggled)
        self.preview.set_crop_outline(self.chk_crop.isChecked())

        # Finger cots: find the cots holding a book open (by the printed circles
        # on them) and cut away everything outside them, before split / crop.
        self.chk_cots = QCheckBox("Finger cots")
        self.chk_cots.setToolTip("Detect the finger cots holding the book open and cut off "
                                 "everything outside them (before splitting and cropping)")
        self.chk_cots.setChecked(bool(self.settings.cots))
        self.chk_cots.toggled.connect(self._on_cots_toggled)
        self.preview.set_cots(self.chk_cots.isChecked())

        # Split pages: a guide down the centre of the preview; each half of the
        # scan is then flattened/cropped/saved as its own page.
        self.chk_split = QCheckBox("Split pages")
        self.chk_split.setChecked(bool(self.settings.split))
        self.chk_split.toggled.connect(self._on_split_toggled)
        self.preview.set_split_line(self.chk_split.isChecked())

        # Thumbnail panel: one still per row, each thumbnail centered in the
        # panel width, scaled proportionally (never stretched). We use ListMode
        # with a custom delegate (see _ThumbnailDelegate) rather than IconMode —
        # IconMode's flow layout mis-positions icons when the item width is
        # stylesheet-forced, pushing the thumbnail outside the visible band.
        self.thumbs = QListWidget()
        self.thumbs.setViewMode(QListWidget.ViewMode.ListMode)
        self.thumbs.setToolTip("Double-click: open in image viewer")
        self.thumbs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumbs.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.thumbs.setStyleSheet("QListWidget { font-size: 12px; }")
        self.thumbs.setItemDelegate(_ThumbnailDelegate(self.thumbs))
        self.thumbs.itemDoubleClicked.connect(self._on_thumb_activated)
        self.thumbs.customContextMenuRequested.connect(self._on_thumb_menu)

        # -- layout -------------------------------------------------------------
        controls = QHBoxLayout()
        controls.addWidget(self.btn_preview)
        controls.addWidget(self.btn_scan)
        controls.addSpacing(16)
        controls.addWidget(self.btn_folder)
        controls.addStretch(1)

        mode_widget = QWidget()
        mode = QVBoxLayout(mode_widget)
        mode.setContentsMargins(8, 8, 8, 8)
        mode.addWidget(QLabel("Color mode"))
        mode.addWidget(self.rb_color)
        mode.addWidget(self.rb_gray)
        mode.addWidget(self.rb_bw)
        mode.addSpacing(8)
        mode.addWidget(QLabel("Page"))
        mode.addWidget(self.chk_flatten)
        mode.addWidget(self.chk_cots)
        mode.addWidget(self.chk_crop)
        mode.addWidget(self.chk_split)
        mode.addSpacing(8)
        mode.addStretch(1)
        mode_widget.setFixedWidth(180)

        center = QHBoxLayout()
        center.addWidget(mode_widget)
        center.addWidget(self.preview, stretch=1)

        side_widget = QWidget()
        side = QVBoxLayout(side_widget)
        side.addWidget(QLabel("Session stills"))
        side.addWidget(self.thumbs, stretch=1)
        side_widget.setFixedWidth(THUMB_W + 48)
        center.addWidget(side_widget)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addLayout(controls)
        layout.addLayout(center, stretch=1)
        self.setCentralWidget(central)

        # -- menu bar -----------------------------------------------------------
        file_menu = self.menuBar().addMenu("&File")
        self.act_settings = QAction("Settings…", self)
        self.act_settings.triggered.connect(self._on_settings)
        file_menu.addAction(self.act_settings)
        file_menu.addSeparator()
        file_menu.addAction("Quit", self.close)

        # -- status bar ---------------------------------------------------------
        self.lbl_identity = QLabel("device: —")
        self.lbl_state = QLabel(_STATE_TEXT[STOPPED])
        self.lbl_state.setMinimumWidth(90)
        self.lbl_stats = QLabel("")
        sb = self.statusBar()
        sb.addWidget(self.lbl_identity)
        sb.addWidget(self.lbl_state)
        sb.addWidget(self.lbl_stats)
        sb.showMessage("starting…")

        # -- wiring ---------------------------------------------------------------
        self.worker.identity.connect(self._on_identity)
        self.worker.state_changed.connect(self._on_state)
        self.worker.preview_ready.connect(self.preview.on_frame)
        self.worker.stills_ready.connect(self._on_stills)
        self.worker.stats.connect(self._on_stats)
        self.worker.log.connect(self._on_log)
        self.worker.error.connect(self._on_error)

        # Space = Scan. Only fires while the Scan button is enabled (previewing).
        self.scn_scan = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        self.scn_scan.setContext(Qt.ShortcutContext.WindowShortcut)
        self.scn_scan.activated.connect(self._on_scan_shortcut)

        self.btn_preview.clicked.connect(self._on_preview_clicked)
        self.btn_scan.clicked.connect(self._on_scan_clicked)
        self.btn_folder.clicked.connect(self._on_folder_clicked)

        self._apply_state(STOPPED)
        self.worker.start()

    # -- control actions (GUI thread) ------------------------------------------

    def _on_preview_clicked(self):
        if self.worker.scanner.streaming:
            self.preview.clear()
            self.worker.stop_stream()
        else:
            self.worker.start_stream()

    def _on_scan_clicked(self):
        self.worker.trigger()

    def _on_scan_shortcut(self):
        """Space bar triggers Scan (only while the button is enabled)."""
        if self.btn_scan.isEnabled():
            self._on_scan_clicked()

    def _on_folder_clicked(self):
        self._open_path(self._session_dir or self.settings.outdir)

    def _on_settings(self):
        dlg = SettingsDialog(self.settings, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._sync_mode_radio()
            # A session in progress keeps its original directory; only the next
            # session (and the "Open folder" target) reflect the new settings.
            self.statusBar().showMessage(
                "Settings saved. New scan sessions use %s" % self.settings.outdir, 8000
            )

    def _sync_mode_radio(self):
        """Match the left-panel radio buttons to the persisted color mode."""
        m = (self.settings.mode or DEFAULT_MODE).lower()
        self.rb_color.setChecked(m == "color")
        self.rb_gray.setChecked(m == "grayscale")
        self.rb_bw.setChecked(m == "bw")
        self._color_mode = m

    def _on_mode_toggled(self):
        """Left-panel color mode changed: update the setting (used on next save)."""
        if self.rb_gray.isChecked():
            self._color_mode = "grayscale"
        elif self.rb_bw.isChecked():
            self._color_mode = "bw"
        else:
            self._color_mode = "color"
        self.settings.mode = self._color_mode
        self.settings.save()

    def _on_flatten_toggled(self):
        """Left-panel flatten changed: persist the setting (used on next save)."""
        self.settings.flatten = bool(self.chk_flatten.isChecked())
        self.settings.save()

    def _on_split_toggled(self):
        """Left-panel split changed: show/hide the centre guide and persist."""
        self.settings.split = bool(self.chk_split.isChecked())
        self.preview.set_split_line(self.settings.split)
        self.settings.save()

    def _on_cots_toggled(self):
        """Left-panel finger-cot trim changed: persist and update the preview guides."""
        self.settings.cots = bool(self.chk_cots.isChecked())
        self.preview.set_cots(self.settings.cots)
        self.settings.save()

    def _on_crop_toggled(self):
        """Left-panel auto-crop changed: persist the setting (used on next save)."""
        self.settings.crop = bool(self.chk_crop.isChecked())
        self.preview.set_crop_outline(self.settings.crop)
        self.settings.save()

    def _open_path(self, path: str):
        if not os.path.exists(path):
            os.makedirs(path, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(path)))

    # -- thumbnails ---------------------------------------------------------------

    def _on_thumb_activated(self, item: QListWidgetItem):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _on_thumb_menu(self, pos):
        item = self.thumbs.itemAt(pos)
        if item is None:
            return
        menu = QMenu(self)
        menu.addAction("Open image", lambda: self._on_thumb_activated(item))
        menu.addSeparator()
        menu.addAction("Rotate clockwise", lambda: self._rotate_thumbnail(item, True))
        menu.addAction("Rotate counter-clockwise", lambda: self._rotate_thumbnail(item, False))
        menu.addSeparator()
        menu.addAction("Delete", lambda: self._delete_thumbnail(item))
        menu.addAction("Open folder", lambda: self._open_path(self.outdir))
        menu.exec(self.thumbs.mapToGlobal(pos))

    def _delete_thumbnail(self, item: QListWidgetItem):
        """Delete a captured still: remove the main file + its paired laser file
        from disk, then drop the list entry."""
        path = item.data(Qt.ItemDataRole.UserRole)
        name = os.path.basename(path or item.text())
        laser = _paired_laser_path(path)
        note = " (plus its laser image, %s)" % os.path.basename(laser) if laser else ""
        files = "files" if laser else "file"
        reply = QMessageBox.question(
            self, "Delete scan",
            "Delete %s%s?\nThe %s will be permanently removed." % (name, note, files),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        for p in (path, laser):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError as e:
                    self._on_error("could not delete %s: %s" % (os.path.basename(p), e))
                    return
        self.thumbs.takeItem(self.thumbs.row(item))
        self.statusBar().showMessage("Deleted %s" % name, 8000)

    def _rotate_thumbnail(self, item: QListWidgetItem, clockwise: bool):
        """Rotate a captured still 90 degrees in place (CW or CCW).

        Rewrites the file on disk and refreshes the panel thumbnail so the
        preview matches the saved image.
        """
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        direction = "clockwise" if clockwise else "counter-clockwise"
        try:
            rotate_image(path, clockwise)
        except Exception as e:
            self._on_error("could not rotate %s: %s" % (os.path.basename(path), e))
            return
        # The delegate redraws the icon from the (now rotated) file on disk.
        self.thumbs.viewport().update(self.thumbs.visualRect(
            self.thumbs.model().index(self.thumbs.row(item), 0)
        ))
        self.statusBar().showMessage(
            "Rotated %s %s" % (os.path.basename(path), direction), 8000
        )

    def _add_thumbnail(self, frame, path: str):
        item = QListWidgetItem(os.path.basename(path))
        # The delegate reads the path from Qt.ItemDataRole.UserRole and draws
        # the thumbnail itself (proportionally scaled, centered), so no
        # explicit QIcon is needed.
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setToolTip(path)
        self.thumbs.addItem(item)
        # Ensure the freshly added item is visible.
        self.thumbs.scrollToBottom()

    # -- worker signal handlers (GUI thread) ------------------------------------

    def _on_identity(self, ident: dict):
        self.lbl_identity.setText(
            "%s  ·  fw %s  ·  SN %s"
            % (ident.get("model", "?"), ident.get("firmware", "?"), ident.get("serial", "?"))
        )

    def _on_state(self, state: str):
        self._state = state
        self.lbl_state.setText(_STATE_TEXT.get(state, state))
        self._apply_state(state)
        if state == STOPPED:
            self.preview.clear()

    def _apply_state(self, state: str):
        if state == STOPPED:
            self.btn_preview.setText("Start preview")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(False)
        elif state in (PREVIEWING, SCANNING):
            self.btn_preview.setText("Stop preview")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(state == PREVIEWING)
        elif state == ERROR:
            self.btn_preview.setText("Retry")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(False)

    def _on_stills(self, frames: list):
        # One scan session per app launch: the folder is created on the first
        # scan and reused for every subsequent scan (even across preview
        # start/stop). It is never re-created, so the scan number just
        # increments within the same folder.
        if self._session_dir is None:
            try:
                self._session_dir = new_session_dir(self.settings.outdir, self.settings.base)
                self.statusBar().showMessage("Session: %s" % os.path.basename(self._session_dir), 6000)
            except OSError as e:
                self._on_error("could not create session folder: %s" % e)
                return
        try:
            paths = save(frames, self._session_dir, self.settings.base, self.settings.width,
                         self.settings.format, self._color_mode, self.settings.crop,
                         self.settings.dpi, self.settings.flatten, self.settings.split,
                         self.settings.cots, self.settings.debug)
        except OSError as e:
            self._on_error("could not save stills: %s" % e)
            return
        # save() writes only the processed 12 MP image (the laser image is dropped).
        for path in paths:
            self._add_thumbnail(None, path)
        self.statusBar().showMessage(
            "Saved %d still(s) to %s" % (len(paths), os.path.basename(self._session_dir)), 10000
        )

    def _on_stats(self, stats: dict):
        now = time.monotonic()
        prev, prev_t = self._last_stats, self._last_stats_t
        self._last_stats, self._last_stats_t = stats, now
        if prev is None or prev_t is None:
            self.lbl_stats.setText("STI %d · err %d" % (stats["sti_packets"], stats["errors"]))
            return
        dt = now - prev_t
        if dt <= 0:
            return
        pps = (stats["packets"] - prev["packets"]) / dt
        mbs = (stats["bytes"] - prev["bytes"]) / dt / 1e6
        self.lbl_stats.setText(
            "%.1f pkt/s · %.2f MB/s · STI %d · err %d"
            % (pps, mbs, stats["sti_packets"], stats["errors"])
        )

    def _on_log(self, msg: str):
        self.statusBar().showMessage(msg, 8000)

    def _on_error(self, msg: str):
        self.statusBar().showMessage("ERROR: %s" % msg, 20000)

    # -- shutdown ------------------------------------------------------------------

    def closeEvent(self, event):
        if self._closing:
            event.accept()
            return
        self._closing = True
        self.worker.stop()          # closes the device on the worker thread
        event.accept()


def _paired_laser_path(path: str) -> str:
    """Return the laser-image path paired with a main image path, or ``""``.

    A main image is ``<base>_<num>.<ext>`` and its laser twin is
    ``<base>_<num>L.jpg`` in the same directory (see ``czur.output.save``).
    Only the main image appears in the panel, but deleting it should also drop
    the laser byproduct. Returns ``""`` if *path* is missing, empty, or is
    itself a laser file (no twin to remove).
    """
    if not path:
        return ""
    directory, fname = os.path.split(path)
    stem, ext = os.path.splitext(fname)
    if not ext.lower() or stem.endswith("L"):
        return ""
    return os.path.join(directory, "%sL.jpg" % stem)


def _wrap(text: str, fm, width: int, max_lines: int = 2) -> list:
    """Break *text* into at most *max_lines* lines no wider than *width* px.

    A filename has no spaces, so it is split at the character where a line would
    overflow; whatever still does not fit on the last line is elided with "…".
    """
    lines = []
    rest = text
    while rest and len(lines) < max_lines:
        if fm.horizontalAdvance(rest) <= width:
            lines.append(rest)
            rest = ""
            break
        n = len(rest)
        while n > 1 and fm.horizontalAdvance(rest[:n]) > width:
            n -= 1
        lines.append(rest[:n])
        rest = rest[n:]
    if rest:
        lines[-1] = fm.elidedText(lines[-1] + rest, Qt.TextElideMode.ElideMiddle, width)
    return lines or [""]


def _decode_image(path: str, target: QSize) -> QImage:
    """Decode the image at *path* into a QImage no larger than *target*.

    Reads from disk (any format the file is saved in — JPG / PNG / TIFF) so the
    thumbnail reflects the saved, color-processed image.
    """
    reader = QImageReader(path)
    reader.setScaledSize(target)
    image = reader.read()
    if not image.isNull():
        return image
    return QImage(path).scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)


def _fit_icon(path: str, box: QSize) -> QPixmap | None:
    """Decode *path* scaled proportionally to fit *box* (never stretched).

    A landscape 4:3 image fills the box width, a portrait one its height. The
    decode is downscaled by the reader, so the full-resolution image is never
    held in memory. Returns ``None`` if the image can't be decoded.
    """
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and not size.isEmpty():
        reader.setScaledSize(size.scaled(box, Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        return None
    return QPixmap.fromImage(image.scaled(box, Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation))


class _ThumbnailDelegate(QStyledItemDelegate):
    """Draw each still as a row: thumbnail centered on top, filename below.

    The row height follows the thumbnail (portrait pages are taller than
    landscape ones) and the filename is placed *below* the thumbnail's bottom
    edge, so the two never overlap. Everything is sized to fit within
    ``THUMB_W`` px, so the list never needs a horizontal scrollbar.
    """

    PAD = 6          # px of vertical padding around the content
    _cache: dict = {}    # (path, mtime) -> QPixmap | None

    def _pixmap(self, path):
        if not path:
            return None
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return None
        if key not in self._cache:
            self._cache[key] = _fit_icon(path, QSize(THUMB_W, THUMB_W))
        return self._cache[key]

    def _layout(self, option, index):
        """Return ``(pixmap, text_lines, line_height)`` for *index*."""
        fm = option.fontMetrics
        lines = _wrap(str(index.data(Qt.ItemDataRole.DisplayRole) or ""), fm, THUMB_W)
        return self._pixmap(index.data(Qt.ItemDataRole.UserRole)), lines, fm.lineSpacing()

    def sizeHint(self, option, index):
        pm, lines, lh = self._layout(option, index)
        icon_h = pm.height() if pm is not None else THUMB_H
        return QSize(THUMB_W, self.PAD + icon_h + 2 + len(lines) * lh + self.PAD)

    def paint(self, painter, option, index):
        from PyQt6.QtWidgets import QStyle
        painter.save()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected:
            painter.fillRect(option.rect, option.palette.highlight())
            painter.setPen(option.palette.highlightedText().color())
        else:
            painter.fillRect(option.rect, option.palette.base().color())
            painter.setPen(option.palette.text().color())

        pm, lines, lh = self._layout(option, index)
        r = option.rect
        y = r.top() + self.PAD
        if pm is not None:
            painter.drawPixmap(r.left() + (r.width() - pm.width()) // 2, y, pm)
            icon_h = pm.height()
        else:
            icon_h = THUMB_H     # undecodable image: leave an empty frame
            painter.drawRect(r.left() + (r.width() - THUMB_W) // 2, y, THUMB_W, icon_h)

        # drawText wants a rect: top-anchored, centered, one line per row.
        y += icon_h + 2
        for line in lines:
            painter.drawText(r.left(), y, r.width(), lh,
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, line)
            y += lh
        painter.restore()


def _decode_jpeg(data: bytes, target: QSize) -> QImage:
    """Decode JPEG bytes into a QImage no larger than `target`.

    Prefers a downscaled decode via QImageReader (avoids holding the full
    4320x3240 raster); falls back to a full decode + scale if the reader
    can't handle the data.
    """
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setScaledSize(target)
    image = reader.read()
    if not image.isNull():
        return image
    return QImage.fromData(data).scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation)
