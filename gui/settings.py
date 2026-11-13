"""
gui.settings — the settings dialog + QSettings persistence.

Two pieces:

* :class:`Settings` — a thin, Qt-free-friendly wrapper over ``QSettings`` that
  holds the two user-configurable values (scan base directory and the base
  filename prefix). It is the single source of truth so the main window, the
  output naming and the dialog all agree.
* :class:`SettingsDialog` — the modal dialog (scan directory text box + Browse
  button, base-filename text box with an example) with OK / Cancel.

Persistence uses ``QSettings`` (org "czur-scan-helper", app "CZUR Scan
Helper"), so values survive across runs. Resolution is *not* a setting — the
device fixes MJPEG 1536x1152 preview / 4320x3240 stills (see GUI_PLAN.md §5).
"""

from __future__ import annotations

import os

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QComboBox,
    QRadioButton,
    QVBoxLayout,
)

from czur.output import (
    DEFAULT_BASE,
    DEFAULT_COTS,
    DEFAULT_CROP,
    DEFAULT_DEBUG,
    DEFAULT_DPI,
    DEFAULT_FLATTEN,
    DEFAULT_FORMAT,
    DEFAULT_MODE,
    DEFAULT_WIDTH,
)

# Default scan directory: the repo's scans/ folder (stable regardless of the
# current working directory).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUTDIR = os.path.join(_REPO_ROOT, "scans")


def _as_bool(v) -> bool:
    """QSettings may hand booleans back as the strings "true"/"false"."""
    return v if isinstance(v, bool) else str(v).lower() in ("true", "1")


class Settings:
    """The user-configurable settings, backed by :class:`QSettings`.

    Attributes:
        outdir (str): base directory where scan-session folders are created.
        base (str): base filename; files are ``<base>_<n>.jpg`` / ``<base>_<n>L.jpg``.
    """

    def __init__(self, settings: QSettings | None = None, outdir: str | None = None):
        self._s = settings or QSettings()
        # An explicit outdir (e.g. passed by the main window for testability)
        # takes precedence over the persisted value.
        self.outdir = outdir or self._s.value("outdir", DEFAULT_OUTDIR)
        self.base = self._s.value("base", DEFAULT_BASE)
        self.width = self._s.value("width", DEFAULT_WIDTH)
        self.format = self._s.value("format", DEFAULT_FORMAT)
        self.mode = self._s.value("mode", DEFAULT_MODE)
        self.crop = _as_bool(self._s.value("crop", DEFAULT_CROP))
        self.flatten = _as_bool(self._s.value("flatten", DEFAULT_FLATTEN))
        self.split = _as_bool(self._s.value("split", False))
        self.cots = _as_bool(self._s.value("cots", DEFAULT_COTS))
        self.dpi = self._s.value("dpi", DEFAULT_DPI)
        self.debug = _as_bool(self._s.value("debug", DEFAULT_DEBUG))

    def save(self):
        """Persist the current values."""
        self._s.setValue("outdir", self.outdir)
        self._s.setValue("base", self.base)
        self._s.setValue("width", self.width)
        self._s.setValue("format", self.format)
        self._s.setValue("mode", self.mode)
        self._s.setValue("crop", self.crop)
        self._s.setValue("flatten", self.flatten)
        self._s.setValue("split", self.split)
        self._s.setValue("cots", self.cots)
        self._s.setValue("dpi", self.dpi)
        self._s.setValue("debug", self.debug)


class SettingsDialog(QDialog):
    """Modal dialog for the two settings (scan directory + base filename)."""

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.setWindowTitle("Settings")

        # -- scan directory ---------------------------------------------------
        self.edt_outdir = QLineEdit(settings.outdir)
        self.btn_browse = QPushButton("Browse…")
        self.btn_browse.clicked.connect(self._browse)

        # -- base filename ----------------------------------------------------
        self.edt_base = QLineEdit(settings.base)
        self.lbl_example = QLabel("Example: %s_1.jpg" % (settings.base))
        self.lbl_example.setWordWrap(True)
        self.lbl_session = QLabel(
            "Each scan session stores its files in a new subfolder under the "
            "scan directory, named from the time the session started "
            "(e.g. %s_20261019_143000)." % (settings.base)
        )
        self.lbl_session.setWordWrap(True)

        # -- number of digits -------------------------------------------------
        self.cmb_width = QComboBox()
        self.cmb_width.addItems([str(i) for i in range(1, 10)])   # 1..9
        self.cmb_width.setCurrentText(str(max(1, min(9, settings.width))))
        self.lbl_digits = QLabel("Digits to use for the scan number (0-padded).")
        self.lbl_digits.setWordWrap(True)

        # -- resolution metadata (main image only) -------------------------------
        self.edt_dpi = QLineEdit(str(settings.dpi))
        self.lbl_dpi = QLabel(
            "Resolution (DPI) written into the main (12 MP) image metadata. "
            "The laser image is a byproduct and carries no DPI."
        )
        self.lbl_dpi.setWordWrap(True)

        # -- save file type (main image only; the laser image is always JPG) --
        self.rb_jpg = QRadioButton("JPG")
        self.rb_png = QRadioButton("PNG")
        self.rb_tiff = QRadioButton("TIFF")
        for rb, fmt in ((self.rb_jpg, "jpg"), (self.rb_png, "png"), (self.rb_tiff, "tiff")):
            rb.setChecked((settings.format or DEFAULT_FORMAT) == fmt)
        self.lbl_format = QLabel(
            "File type of the main (12 MP) image. The laser image is dropped after processing."
        )
        self.lbl_format.setWordWrap(True)

        # -- debug: keep unprocessed originals on disk -------------------------
        self.chk_debug = QCheckBox(
            "Keep original capture && laser image"
        )
        self.chk_debug.setChecked(bool(settings.debug))
        self.lbl_debug = QLabel(
            "When enabled, the unprocessed originals are also written to the session "
            "folder alongside the processed result: the original capture as "
            "<base>_<n>_original.<ext> and the original laser image as "
            "<base>_<n>_laser.jpg. Useful for debugging the scan pipeline."
        )
        self.lbl_debug.setWordWrap(True)

        # -- layout -----------------------------------------------------------
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.edt_outdir)
        dir_row.addWidget(self.btn_browse)

        form = QFormLayout()
        form.addRow("Scan directory:", dir_row)
        form.addRow("Base filename:", self.edt_base)
        form.addRow("", self.lbl_example)
        form.addRow("", self.lbl_session)
        form.addRow("Number of digits:", self.cmb_width)
        form.addRow("", self.lbl_digits)
        form.addRow("Resolution (DPI):", self.edt_dpi)
        form.addRow("", self.lbl_dpi)
        form.addRow("Save file type:", self.rb_jpg)
        form.addRow("", self.rb_png)
        form.addRow("", self.rb_tiff)
        form.addRow("", self.lbl_format)
        form.addRow("Debug:", self.chk_debug)
        form.addRow("", self.lbl_debug)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout()
        layout.addLayout(form)
        layout.addWidget(buttons)
        self.setLayout(layout)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(
            self, "Choose scan directory", self.edt_outdir.text()
        )
        if d:
            self.edt_outdir.setText(d)

    def _accept(self):
        base = self.edt_base.text().strip()
        if not base:
            base = DEFAULT_BASE
        outdir = self.edt_outdir.text().strip() or DEFAULT_OUTDIR
        width = max(1, min(9, int(self.cmb_width.currentText())))
        if self.rb_png.isChecked():
            fmt = "png"
        elif self.rb_tiff.isChecked():
            fmt = "tiff"
        else:
            fmt = "jpg"
        try:
            dpi = int(float(self.edt_dpi.text().strip()))
            if dpi <= 0:
                dpi = DEFAULT_DPI
        except ValueError:
            dpi = DEFAULT_DPI
        self._settings.outdir = outdir
        self._settings.base = base
        self._settings.width = width
        self._settings.format = fmt
        self._settings.dpi = dpi
        self._settings.debug = bool(self.chk_debug.isChecked())
        self._settings.save()
        self.accept()
