"""
gui.preview — the live-preview pane.

v1 is a ``QLabel`` that scales each frame to fit (preserving aspect ratio;
a ``QGraphicsView`` with zoom/fit is the planned upgrade). Frames are
decoded and repainted at most
every 33 ms: incoming frames are parked as "pending" and a single-shot
``QTimer`` coalesces bursts into one repaint, dropping any stale frame that
arrived in between.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QLabel

REPAINT_INTERVAL_MS = 33    # ~30 fps cap; the device sends ~2.5 fps in practice


class PreviewPane(QLabel):
    """Shows the latest preview frame, coalesced to at most one repaint per
    :data:`REPAINT_INTERVAL_MS`."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(480, 360)
        self.setStyleSheet(
            "QLabel { background: #181a1e; color: #969ba5; font-size: 14px; }"
        )
        self._pending = None    # latest Frame, not yet painted
        self._split_line = False    # draw the page-split guide down the centre
        self._timer = QTimer(self)
        self._timer.setInterval(REPAINT_INTERVAL_MS)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._paint_latest)
        self._show_placeholder("Preview is off — press “Start preview”")

    # -- API -------------------------------------------------------------------

    def on_frame(self, frame):
        """Called for each ``preview_ready`` signal (GUI thread). Buffer-only:
        remember the latest frame and (re)arm the coalescing timer."""
        self._pending = frame
        self._timer.start()

    def set_split_line(self, on: bool):
        """Show / hide the vertical guide at the exact centre of the frame."""
        self._split_line = bool(on)

    def clear(self):
        """Drop any pending frame and return to the off placeholder."""
        self._show_placeholder("Preview is off — press “Start preview”")

    # -- internals ---------------------------------------------------------------

    def _show_placeholder(self, text):
        self._pending = None
        self._timer.stop()
        self.setPixmap(QPixmap())
        self.setText(text)

    # -- internals ---------------------------------------------------------------

    def _fit_pixmap(self, pixmap: QPixmap) -> QPixmap:
        """Scale *pixmap* down to fit the label, keeping its aspect ratio.

        The pixmap is never enlarged; it is only shrunk to fit the available
        space (the label is centred), so the frame is never stretched.
        """
        target = self.size()
        if target.width() <= 0 or target.height() <= 0:
            return pixmap
        return pixmap.scaled(
            target, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )

    def _paint_latest(self):
        frame, self._pending = self._pending, None
        if frame is None:
            return
        image = QImage.fromData(frame.data)
        if image.isNull():
            self._show_placeholder("Preview frame was not a decodable JPEG")
            return
        self.setText("")
        pixmap = self._fit_pixmap(QPixmap.fromImage(image))
        if self._split_line:
            painter = QPainter(pixmap)
            pen = QPen(QColor(255, 64, 64), 2)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            x = pixmap.width() // 2
            painter.drawLine(x, 0, x, pixmap.height())
            painter.end()
        self.setPixmap(pixmap)
