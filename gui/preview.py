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

from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QLabel

from czur.crop import detect_page_quad

REPAINT_INTERVAL_MS = 33    # ~30 fps cap; the device sends ~2.5 fps in practice

CROP_OUTLINE_COLOR = QColor(255, 140, 0)    # orange
CROP_SMOOTHING = 0.5        # EMA weight of the newest detection (1 = no smoothing)
CROP_MAX_MISSES = 3         # keep the last outline this many failed detections
CROP_STABLE_TOL = 0.03      # corners may move this fraction of the diagonal and still "agree"
CROP_STABLE_FRAMES = 2      # agreeing detections required before the outline is shown


class PreviewPane(QLabel):
    """Shows the latest preview frame, coalesced to at most one repaint per
    :data:`REPAINT_INTERVAL_MS`."""

    _quad_done = Signal(object)     # (quad | None, (w, h)) from the detector thread

    def __init__(self, parent=None):
        super().__init__(parent)
        self._crop_outline = False  # draw the detected crop quad
        self._quad = None           # smoothed (4, 2) float quad in source pixels
        self._quad_size = None      # (w, h) of the image the quad refers to
        self._quad_misses = 0
        self._quad_stable = 0       # consecutive detections that agreed with the last
        self._detect_busy = False
        self._executor = None
        self._quad_done.connect(self._on_quad)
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

    def set_crop_outline(self, on: bool):
        """Show / hide the orange outline of the area auto-crop would keep."""
        self._crop_outline = bool(on)
        if not on:
            self._quad = None

    def clear(self):
        """Drop any pending frame and return to the off placeholder."""
        self._quad = None
        self._show_placeholder("Preview is off — press “Start preview”")

    # -- crop outline ------------------------------------------------------------

    def _start_detect(self, data: bytes):
        """Run page detection on a background thread (skipped while one is busy)."""
        if self._detect_busy:
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1)
        self._detect_busy = True
        self._executor.submit(self._detect, data)

    def _detect(self, data: bytes):
        quad, size = None, None
        try:
            gray = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
            if gray is not None:
                size = (gray.shape[1], gray.shape[0])
                quad = detect_page_quad(gray)
        except Exception:    # noqa: BLE001 - a bad frame must not kill the thread
            quad = None
        self._quad_done.emit((quad, size))

    def _on_quad(self, result):
        self._detect_busy = False
        quad, size = result
        if quad is None or size is None:
            self._quad_misses += 1
            if self._quad_misses > CROP_MAX_MISSES:
                self._quad = None
                self._quad_stable = 0
            return
        self._quad_misses = 0
        new = quad.astype(np.float64)
        if self._quad is not None and self._quad_size == size:
            # Corners moved more than the tolerance: not the same page, so
            # restart the stability count and skip smoothing toward the old one.
            diag = float(np.hypot(*size))
            if float(np.abs(new - self._quad).max()) > CROP_STABLE_TOL * diag:
                self._quad_stable = 0
            else:
                self._quad_stable += 1
                new = CROP_SMOOTHING * new + (1 - CROP_SMOOTHING) * self._quad
        else:
            self._quad_stable = 0
        self._quad, self._quad_size = new, size

    def _draw_outline(self, painter, pixmap, image_size):
        if self._quad is None or self._quad_size is None:
            return
        if self._quad_stable < CROP_STABLE_FRAMES:
            return      # not yet confirmed by consecutive agreeing detections
        sx = pixmap.width() / float(self._quad_size[0])
        sy = pixmap.height() / float(self._quad_size[1])
        poly = QPolygonF([QPointF(x * sx, y * sy) for x, y in self._quad])
        painter.setPen(QPen(CROP_OUTLINE_COLOR, 2))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolygon(poly)

    def closeEvent(self, event):
        if self._executor is not None:
            self._executor.shutdown(wait=False)
        super().closeEvent(event)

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
        if self._crop_outline:
            self._start_detect(frame.data)
        if self._split_line or (self._crop_outline and self._quad is not None):
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing)
            if self._crop_outline:
                self._draw_outline(painter, pixmap, image.size())
            if self._split_line:
                pen = QPen(QColor(255, 64, 64), 2)
                pen.setStyle(Qt.DashLine)
                painter.setPen(pen)
                x = pixmap.width() // 2
                painter.drawLine(x, 0, x, pixmap.height())
            painter.end()
        self.setPixmap(pixmap)
