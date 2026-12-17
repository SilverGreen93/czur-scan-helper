"""
gui.main_window — the CZUR Scan Helper main window.

Layout (per GUI_PLAN.md §5):

    ┌───────────────────────────────────────────────┬──────────────┐
    │  color mode · page              │  session   │
    │                    preview pane │  stills    │
    │                                  │  (thumbs)  │
    │  [▶ / ✕ / ↻]       [ scan ]     │ [ folder ] │
    ├──────────────────────────────────┴───────────┤
    │ device · state · stats          last message │
    └──────────────────────────────────────────────┘

Threading: this class lives on the GUI thread and talks to the scanner only
through ``ScannerWorker`` — commands out (buttons), signals in (status bar,
preview pane, thumbnails). It never touches libusb.
"""

from __future__ import annotations

import math
import os
import sys
import time

from PyQt6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QPointF, QRectF, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QBrush, QColor, QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtGui import QAction, QIcon, QImage, QImageReader, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PyQt6.QtGui import QPolygonF
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QGridLayout,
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
from czur.driver import ZADIG_URL
from czur.output import new_session_dir, rotate_image, save
from czur.output import DEFAULT_MODE
from czur.worker import DISCONNECTED, ERROR, PREVIEWING, SCANNING, STOPPED, ScannerWorker
from .preview import PreviewPane
from .settings import Settings, SettingsDialog

THUMB_W = 140     # px, thumbnail box width (panel = 140+48 = 188; minus the
THUMB_H = 105     # frame and vertical scrollbar the icon fits — no scrollbar)

# Default output folder: the repo's scans/ directory (stable regardless of
# the current working directory).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUTDIR = os.path.join(_REPO_ROOT, "scans")

# Title-bar / taskbar icon: the launcher icon rasterised from the scan glyph by
# tools/make_app_icon.py. Every generated size is registered on its own so the
# 16 px title bar gets a pixmap that was drawn for 16 px rather than the 1024 px
# master shrunk down; the master itself is deliberately left out — nothing on
# screen is that big, and it is the one file not worth reading at startup.
_ICON_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)


def _asset_root() -> str:
    """Where the generated assets live.

    Next to the sources in a checkout; inside the bundle when frozen, because a
    one-file exe has no "next to the sources" - build.py ships assets/ into
    sys._MEIPASS and PyInstaller sets both of those attributes.
    """
    if getattr(sys, "frozen", False):
        return os.path.join(getattr(sys, "_MEIPASS", ""), "assets")
    return os.path.join(_REPO_ROOT, "assets")


def app_icon() -> QIcon:
    """The generated app icon, or the bare scan glyph if the assets are missing.

    The fallback covers a source checkout whose icons were never generated
    (tools/make_app_icon.py); without it the window would sit there with Qt's
    default icon. The glyph is drawn in the icon's own ink colour because a
    title bar is light, unlike the accent-coloured buttons the white glyph is
    meant for.
    """
    icons = os.path.join(_asset_root(), "icons")
    icon = QIcon()
    for px in _ICON_SIZES:
        path = os.path.join(icons, "appicon-%d.png" % px)
        if os.path.exists(path):
            icon.addFile(path)
    return icon if icon.availableSizes() else _make_scan_icon(64, "#32383e")


_STATE_TEXT = {
    STOPPED: "Idle",
    PREVIEWING: "Previewing",
    SCANNING: "Scanning…",
    DISCONNECTED: "Disconnected",
    ERROR: "Error",
}

# Shared stylesheet for the square icon buttons (preview, scan, folder). The
# accent is taken from the active palette (Highlight — the colour the native
# style uses for buttons/checkmarks, e.g. the Windows accent green), so the
# buttons follow the system theme automatically.
def _icon_button_qss(accent: QColor, disabled: QColor) -> str:
    return """
        QPushButton {
            border: none;
            border-radius: 14px;
            background: %(accent)s;
        }
        QPushButton:hover { background: %(hover)s; }
        QPushButton:pressed { background: %(pressed)s; }
        QPushButton:disabled { background: %(disabled)s; }
    """ % {
        "accent": accent.name(),
        "hover": accent.lighter(115).name(),
        "pressed": accent.darker(115).name(),
        "disabled": disabled.name(),
    }


class _ElidedLabel(QLabel):
    """A label that always shows as much of its text as fits.

    QStatusBar paints its temporary message *over* its permanent widgets, so two
    texts end up printed on top of each other ("device: ETR14 …" under
    "starting…"). The window therefore never uses showMessage(): the fields that
    can outgrow the bar are one of these, so the texts sit side by side and just
    lose their middle when the window gets narrow instead of overrunning or
    hiding each other. The full text stays available as the tooltip.
    """

    def __init__(self, text="", parent=None):
        super().__init__("", parent)
        self._full = ""
        self.setText(text)

    def setText(self, text):
        self._full = str(text)
        self.setToolTip(self._full)
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        elided = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideMiddle, max(1, self.width()))
        if elided != self.text():       # guarded: re-fitting must not re-enter here
            super().setText(elided)

    # QLabel sizes itself (and demands to be sized) by the text it holds, which
    # after eliding is only what fitted *last* time: the field would stay narrow
    # for good. So report the layout's numbers from the full text instead.

    def sizeHint(self):
        hint = super().sizeHint()
        width = self.fontMetrics().horizontalAdvance(self._full) + 2 * self.margin()
        return QSize(max(hint.width(), width), hint.height())

    def minimumSizeHint(self):
        # No width to demand: this label always makes do with what it is given.
        return QSize(0, super().minimumSizeHint().height())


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
        # Covers this window, its taskbar button and the dialogs parented to it.
        # main.py sets the same icon app-level for anything not parented here.
        self.setWindowIcon(app_icon())
        # Window size / position / maximized state: restored from the last run
        # (saved in closeEvent); the fixed size is only the fallback.
        self.resize(1100, 720)
        if self.settings.win_geom:
            try:
                self.restoreGeometry(QByteArray.fromBase64(self.settings.win_geom.encode("ascii")))
            except Exception:    # noqa: BLE001 - stale/corrupt geometry must not block startup
                pass
        if self.settings.win_max:
            self.showMaximized()

        self.worker = ScannerWorker(vid=vid, pid=pid)

        # -- widgets ------------------------------------------------------------
        # Square icon buttons: preview play/stop/retry (bottom of the options
        # pane), scan (below the preview), open folder (below the session
        # stills). Glyphs are drawn at runtime — see the _make_*_icon helpers,
        # no icon assets needed.
        self._icons = {
            "play": _make_play_icon(),
            "stop": _make_stop_icon(),
            "refresh": _make_refresh_icon(),
        }
        self.btn_preview = QPushButton()
        self.btn_scan = QPushButton()
        self.btn_scan.setIcon(_make_scan_icon())
        self.btn_scan.setToolTip("Scan (Space)")
        self.btn_folder = QPushButton()
        self.btn_folder.setIcon(_make_folder_icon())
        self.btn_folder.setToolTip("Open folder")
        for btn in (self.btn_preview, self.btn_scan, self.btn_folder):
            btn.setIconSize(QSize(32, 32))
            btn.setFixedSize(56, 56)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_icon_button_colors()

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
        # Two grid rows: the three panes on top, and one bottom row holding the
        # three icon buttons (preview / scan / folder) — each centred under its
        # column, so all three always sit on exactly the same line.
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
        mode.addStretch(1)
        mode_widget.setFixedWidth(180)

        side_widget = QWidget()
        side = QVBoxLayout(side_widget)
        side.addWidget(QLabel("Session stills"))
        side.addWidget(self.thumbs, stretch=1)
        side_widget.setFixedWidth(THUMB_W + 48)

        def centered(btn: QWidget) -> QHBoxLayout:
            """A row that centres *btn* horizontally within its column."""
            row = QHBoxLayout()
            row.setContentsMargins(0, 8, 0, 0)
            row.addStretch(1)
            row.addWidget(btn)
            row.addStretch(1)
            return row

        central = QWidget()
        grid = QGridLayout(central)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.addWidget(mode_widget, 0, 0)
        grid.addWidget(self.preview, 0, 1)
        grid.addWidget(side_widget, 0, 2)
        grid.addLayout(centered(self.btn_preview), 1, 0)
        grid.addLayout(centered(self.btn_scan), 1, 1)
        grid.addLayout(centered(self.btn_folder), 1, 2)
        grid.setColumnStretch(1, 1)   # the preview column takes the extra space
        grid.setRowStretch(0, 1)      # the panes row takes the extra height
        self.setCentralWidget(central)

        # -- menu bar -----------------------------------------------------------
        file_menu = self.menuBar().addMenu("&File")
        self.act_settings = QAction("Settings…", self)
        self.act_settings.triggered.connect(self._on_settings)
        file_menu.addAction(self.act_settings)
        file_menu.addSeparator()
        file_menu.addAction("Quit", self.close)

        # -- status bar ---------------------------------------------------------
        # device · state · stats on the left, the last message on the right. Each
        # field is an _ElidedLabel and showMessage() is never called: QStatusBar
        # paints its temporary message straight over these widgets.
        self.lbl_identity = _ElidedLabel("device: —")
        self.lbl_state = QLabel(_STATE_TEXT[STOPPED])
        self.lbl_state.setMinimumWidth(90)
        self.lbl_stats = _ElidedLabel("")
        self.lbl_message = _ElidedLabel()
        self.lbl_message.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        # The identity string (model · firmware · serial) is the longest and least
        # actionable field: it is capped and loses characters first (its whole
        # text is the tooltip), so the state, the rate counters and above all the
        # message stay readable however the window is sized.
        self.lbl_identity.setMinimumWidth(180)
        self.lbl_identity.setMaximumWidth(520)
        self.lbl_message.setMinimumWidth(240)
        sb = self.statusBar()
        sb.addWidget(self.lbl_identity, 2)
        sb.addWidget(self.lbl_state)
        sb.addWidget(self.lbl_stats)
        sb.addPermanentWidget(self.lbl_message, 1)
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.timeout.connect(lambda: self.lbl_message.setText(""))
        self._awaiting_device = True      # cleared by the first identity we get
        self._show_message("Connecting to the scanner…")

        # -- wiring ---------------------------------------------------------------
        self.worker.identity.connect(self._on_identity)
        self.worker.state_changed.connect(self._on_state)
        self.worker.preview_ready.connect(self.preview.on_frame)
        self.worker.stills_ready.connect(self._on_stills)
        self.worker.stats.connect(self._on_stats)
        self.worker.log.connect(self._on_log)
        self.worker.error.connect(self._on_error)
        self.worker.driver_hint.connect(self._on_driver_hint)
        self.worker.access_hint.connect(self._on_access_hint)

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

    def _apply_icon_button_colors(self):
        """Tint the icon buttons from the active palette (Highlight = the
        Windows accent / system theme colour), never a hard-coded one. Re-run
        on palette changes so the buttons follow theme switches live."""
        pal = self.palette()
        qss = _icon_button_qss(pal.color(QPalette.ColorRole.Highlight),
                               pal.color(QPalette.ColorRole.Button))
        for btn in (self.btn_preview, self.btn_scan, self.btn_folder):
            btn.setStyleSheet(qss)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.PaletteChange:
            self._apply_icon_button_colors()
        super().changeEvent(event)

    def _on_preview_clicked(self):
        """Play / stop the preview; while disconnected this retries at once."""
        # Follow our own state rather than asking the worker's Scanner: that
        # object belongs to the worker thread (and goes away on an unplug).
        if self._state in (PREVIEWING, SCANNING):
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
            self._show_message(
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
        self._show_message("Deleted %s" % name, 8000)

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
        self._show_message(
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

    # -- status messages ----------------------------------------------------------

    def _show_message(self, text: str, timeout_ms: int | None = None):
        """Put *text* in the status bar's message field (GUI thread). Without a
        timeout it stays until the next message replaces it."""
        self.lbl_message.setText(text)
        if timeout_ms:
            self._message_timer.start(timeout_ms)
        else:
            self._message_timer.stop()

    # -- worker signal handlers (GUI thread) ------------------------------------

    def _on_identity(self, ident: dict):
        self.lbl_identity.setText(
            "%s  ·  fw %s  ·  SN %s"
            % (ident.get("model", "?"), ident.get("firmware", "?"), ident.get("serial", "?"))
        )
        if self._awaiting_device:
            self._awaiting_device = False
            self._show_message("")      # the startup placeholder has done its job

    def _on_state(self, state: str):
        self._state = state
        self.lbl_state.setText(_STATE_TEXT.get(state, state))
        self._apply_state(state)
        if state in (STOPPED, DISCONNECTED):
            self.preview.clear()
        if state == DISCONNECTED:
            # Restored by the identity signal as soon as the worker finds the
            # scanner again.
            self.lbl_identity.setText("device: disconnected")

    def _apply_state(self, state: str):
        # The preview button is icon-only: the glyph (and tooltip) follows the
        # state — play to start, X to stop, refresh arrow to retry.
        if state == STOPPED:
            self.btn_preview.setIcon(self._icons["play"])
            self.btn_preview.setToolTip("Start preview")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(False)
        elif state in (PREVIEWING, SCANNING):
            self.btn_preview.setIcon(self._icons["stop"])
            self.btn_preview.setToolTip("Stop preview")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(state == PREVIEWING)
        elif state == DISCONNECTED:
            # The worker keeps looking for the scanner and resumes the preview on
            # its own once it is plugged back in; the button only skips the wait.
            self.btn_preview.setIcon(self._icons["refresh"])
            self.btn_preview.setToolTip("Scanner unplugged - waiting for it to come back")
            self.btn_preview.setEnabled(True)
            self.btn_scan.setEnabled(False)
        elif state == ERROR:
            self.btn_preview.setIcon(self._icons["refresh"])
            self.btn_preview.setToolTip("Retry connection")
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
                self._show_message("Session: %s" % os.path.basename(self._session_dir), 6000)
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
        self._show_message(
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
        self._show_message(msg, 8000)

    def _on_error(self, msg: str):
        self._show_message("ERROR: %s" % msg, 20000)

    def _on_driver_hint(self, advice: str):
        """Windows only: the scanner is on the bus but Windows owns it through a
        driver libusb cannot use (``czur.driver``), and a status-bar line that
        disappears in eight seconds is not enough to get a person to install a
        driver. The dialog says what to run; the button saves them typing it.

        Emitted once per run, from the failed startup open only - while the
        worker keeps looking for the scanner, the ordinary error message is what
        repeats, so this never turns into a nag.
        """
        box = QMessageBox(QMessageBox.Icon.Warning, "Scanner needs a different driver",
                          advice, QMessageBox.StandardButton.Ok, self)
        zadig = box.addButton("Get Zadig", QMessageBox.ButtonRole.ActionRole)
        box.exec()
        if box.clickedButton() is zadig:
            QDesktopServices.openUrl(QUrl(ZADIG_URL))

    def _on_access_hint(self, title: str, text: str, commands: str):
        """Linux only: the scanner is on the bus but cannot be opened - usually no
        udev rule yet on a first connection (``czur.access``). The dialog says what
        is wrong; when there are commands that fix it, the button puts them on the
        clipboard so they can be pasted into a terminal as they are.

        Emitted at most once per kind of problem per run, so a scanner that stays
        unreachable does not keep popping this up.
        """
        box = QMessageBox(QMessageBox.Icon.Warning, title, text,
                          QMessageBox.StandardButton.Ok, self)
        copy = box.addButton("Copy commands", QMessageBox.ButtonRole.ActionRole) if commands else None
        box.exec()
        if copy is not None and box.clickedButton() is copy:
            QApplication.clipboard().setText(commands)
            self._show_message("Commands copied: paste them in a terminal", 8000)

    # -- shutdown ------------------------------------------------------------------

    def closeEvent(self, event):
        if self._closing:
            event.accept()
            return
        self._closing = True
        # Remember the window for the next launch (settings.json "window" key).
        # saveGeometry() captures the *restored* size/position even while
        # maximized, so un-maximizing returns to the right spot.
        try:
            self.settings.win_geom = bytes(self.saveGeometry().toBase64()).decode("ascii")
            self.settings.win_max = self.isMaximized()
            self.settings.save()
        except Exception:    # noqa: BLE001 - never block closing on persistence
            pass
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


def _make_scan_icon(size: int = 64, color: str = "white") -> QIcon:
    """Draw the scan glyph as a scan frame with a camera in its centre: four
    right-angled viewfinder brackets marking the page corners, and a camera
    (body, viewfinder bump, lens) sitting in the middle of the frame.

    Everything is stroked with square caps and miter joins so the glyph reads
    as crisp square corners. Rendered at runtime with QPainter so the app
    needs no icon assets; the pixmap is transparent, sized *size* px, and
    drawn in *color*.
    """
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    col = QColor(color)
    u = size / 64.0                      # draw in 64-unit coordinates
    w = max(2.0, size // 16)
    pen = QPen(col)
    pen.setWidthF(w)
    pen.setCapStyle(Qt.PenCapStyle.SquareCap)       # crisp square corners
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    # the scan frame: four right-angled brackets at the page corners
    lo, hi = 8.0, 56.0                  # outer bounds of the frame
    arm = 14.0                          # how far each bracket's legs reach
    frame = QPainterPath()
    for cx, cy, sx, sy in ((lo, lo, 1, 1), (hi, lo, -1, 1),
                           (hi, hi, -1, -1), (lo, hi, 1, -1)):
        frame.moveTo((cx + sx * arm) * u, cy * u)
        frame.lineTo(cx * u, cy * u)
        frame.lineTo(cx * u, (cy + sy * arm) * u)
    p.drawPath(frame)
    # the camera, centred in the frame, drawn as one closed outline so the body
    # and the viewfinder bump share a single unbroken edge
    cam = QPainterPath()
    cam.moveTo(16 * u, 45 * u)
    cam.lineTo(16 * u, 23 * u)                      # up the left edge
    cam.lineTo(25 * u, 23 * u)                      # top-left shoulder
    cam.lineTo(27.5 * u, 19 * u)                    # …up into the bump
    cam.lineTo(36.5 * u, 19 * u)
    cam.lineTo(39 * u, 23 * u)                      # …and back down
    cam.lineTo(48 * u, 23 * u)                      # top-right shoulder
    cam.lineTo(48 * u, 45 * u)                      # down the right edge
    cam.closeSubpath()                              # bottom edge
    p.drawPath(cam)
    p.drawEllipse(QPointF(32 * u, 34 * u), 6 * u, 6 * u)       # lens
    p.end()
    return QIcon(pm)


def _make_folder_icon(size: int = 64, color: str = "white") -> QIcon:
    """Draw a folder glyph (tabbed folder outline) as an icon.

    Same style as :func:`_make_scan_icon`: rendered at runtime with QPainter,
    transparent background, drawn in *color*.
    """
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color))
    pen.setWidth(max(2, size // 12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    m = pen.widthF() * 1.5          # margin from the pixmap edge
    left, right = m, size - m
    top, bottom = size * 0.30, size - m
    tab_h = size * 0.10             # how far the tab rises above the body
    tab_w = (right - left) * 0.45   # width of the tab
    path = QPainterPath()
    path.moveTo(left, bottom)
    path.lineTo(left, top - tab_h)              # up the left edge…
    path.lineTo(left + tab_w, top - tab_h)      # …across the tab…
    path.lineTo(left + tab_w * 1.35, top)       # …down into the body top…
    path.lineTo(right, top)
    path.lineTo(right, bottom)
    path.closeSubpath()                         # bottom edge
    p.drawPath(path)
    p.end()
    return QIcon(pm)


def _make_play_icon(size: int = 64, color: str = "white") -> QIcon:
    """Draw a play glyph (filled triangle) — the "start preview" state icon."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    col = QColor(color)
    pen = QPen(col)
    pen.setWidth(max(2, size // 12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(QBrush(col))   # same-colour pen rounds the triangle corners
    # Centred on its bounding box, which puts the triangle's mass slightly left
    # of the apex — a play glyph reads centred only when it is nudged that way.
    tri = QPolygonF([QPointF(size * 0.27, size * 0.18),
                     QPointF(size * 0.27, size * 0.82),
                     QPointF(size * 0.73, size * 0.50)])
    p.drawPolygon(tri)
    p.end()
    return QIcon(pm)


def _make_stop_icon(size: int = 64, color: str = "white") -> QIcon:
    """Draw a stop glyph (X) — the "stop preview" state icon."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color))
    pen.setWidth(max(2, size // 12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    m = pen.widthF() * 1.5          # margin from the pixmap edge
    lo, hi = m, size - m
    p.drawLine(int(lo), int(lo), int(hi), int(hi))
    p.drawLine(int(hi), int(lo), int(lo), int(hi))
    p.end()
    return QIcon(pm)


def _make_refresh_icon(size: int = 64, color: str = "white") -> QIcon:
    """Draw a refresh glyph (circular arrow) — the "retry" state icon."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    col = QColor(color)
    pen = QPen(col)
    pen.setWidth(max(2, size // 12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    m = pen.widthF() * 1.5          # margin from the pixmap edge
    rect = QRectF(m, m, size - 2 * m, size - 2 * m)
    # Arc with a gap on the right; the arrowhead closes the loop.
    start, span = 40.0, 280.0
    path = QPainterPath()
    path.arcMoveTo(rect, start)
    path.arcTo(rect, start, span)
    p.drawPath(path)
    # Arrowhead at the arc end, pointing along the tangent.
    r = rect.width() / 2.0
    cx, cy = rect.center().x(), rect.center().y()
    a = math.radians(start + span)          # Qt angles: CCW, y-up on screen
    ex = cx + r * math.cos(a)
    ey = cy - r * math.sin(a)
    tx, ty = -math.sin(a), -math.cos(a)     # tangent (direction of travel)
    nx, ny = -ty, tx                        # normal
    tip = (ex + tx * size * 0.16, ey + ty * size * 0.16)
    base1 = (ex + nx * size * 0.10, ey + ny * size * 0.10)
    base2 = (ex - nx * size * 0.10, ey - ny * size * 0.10)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(col))
    p.drawPolygon(QPolygonF([QPointF(*tip), QPointF(*base1), QPointF(*base2)]))
    p.end()
    return QIcon(pm)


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
