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
from PyQt6.QtCore import QPointF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import QLabel

from czur.cots import find_cot_span
from czur.crop import detect_page_quad

REPAINT_INTERVAL_MS = 33    # ~30 fps cap; the device sends ~2.5 fps in practice

CROP_OUTLINE_COLOR = QColor(255, 140, 0)    # orange
COT_CUT_COLOR = QColor(80, 220, 120)        # green: where the finger cots are cut off
CROP_SMOOTHING = 0.5        # EMA weight of the newest detection (1 = no smoothing)
CROP_MAX_MISSES = 3         # keep the last outline this many failed detections
CROP_STABLE_TOL = 0.03      # corners may move this fraction of the diagonal and still "agree"
CROP_STABLE_FRAMES = 2      # agreeing detections required before the outline is shown


class PreviewPane(QLabel):
    """Shows the latest preview frame, coalesced to at most one repaint per
    :data:`REPAINT_INTERVAL_MS`."""

    _quad_done = pyqtSignal(object)     # (quad | None, (w, h), cot span) from the detector thread

    def __init__(self, parent=None):
        super().__init__(parent)
        self._crop_outline = False  # draw the detected crop quad
        self._cots = False          # trim the finger cots first (and show the cut lines)
        self._span = None           # (left, right) cot cut x in source pixels, either may be None
        self._span_size = None
        self._span_misses = 0
        self._quad = None           # smoothed (4, 2) float quad in source pixels
        self._quad_size = None      # (w, h) of the image the quad refers to
        self._quad_misses = 0
        self._quad_stable = 0       # consecutive detections that agreed with the last
        self._detect_busy = False
        self._executor = None
        self._quad_done.connect(self._on_quad)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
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
        self._show_placeholder("Preview is off — press the play button")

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

    def set_cots(self, on: bool):
        """Detect the finger cots: draw their cut lines and outline only what is between them."""
        self._cots = bool(on)
        self._span = None
        self._quad = None

    def clear(self):
        """Drop any pending frame and return to the off placeholder."""
        self._quad = None
        self._span = None
        self._show_placeholder("Preview is off — press the play button")

    # -- crop outline ------------------------------------------------------------

    def _start_detect(self, data: bytes):
        """Run page detection on a background thread (skipped while one is busy)."""
        if self._detect_busy:
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1)
        self._detect_busy = True
        self._executor.submit(self._detect, data, self._cots)

    def _detect(self, data: bytes, cots: bool):
        """Same order as saving: cot trim first, then page detection on what is left."""
        quad, size, span = None, None, None
        try:
            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                size = (img.shape[1], img.shape[0])
                x0 = 0
                if cots:
                    left, right = find_cot_span(img)
                    if left is not None or right is not None:
                        span = (left, right)
                        x0 = left or 0
                        img = img[:, x0:(size[0] if right is None else right)]
                if self._crop_outline and img.shape[1] > 0:
                    quad = detect_page_quad(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
                    if quad is not None:
                        quad = quad + [x0, 0]
        except Exception:    # noqa: BLE001 - a bad frame must not kill the thread
            quad = None
        self._quad_done.emit((quad, size, span))

    def _on_quad(self, result):
        self._detect_busy = False
        quad, size, span = result
        if span is not None:
            self._span, self._span_size, self._span_misses = span, size, 0
        else:
            self._span_misses += 1
            if self._span_misses > CROP_MAX_MISSES:
                self._span = None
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
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPolygon(poly)

    def _split_x(self, pixmap):
        """x of the split guide on *pixmap*: between the cuts when *both* finger
        cots are detected (the gutter), else the frame centre, as when saving."""
        if self._cots and self._span is not None and self._span_size:
            left, right = self._span
            if left is not None and right is not None:
                return int(round((left + right) / 2.0 * pixmap.width() / float(self._span_size[0])))
        return pixmap.width() // 2

    def _draw_cot_cuts(self, painter, pixmap):
        if self._span is None or not self._span_size:
            return
        pen = QPen(COT_CUT_COLOR, 2)
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        for x in self._span:
            if x is not None:
                px = int(round(x * pixmap.width() / float(self._span_size[0])))
                painter.drawLine(px, 0, px, pixmap.height())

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
            target, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation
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
        if self._crop_outline or self._cots:
            self._start_detect(frame.data)
        if (self._split_line or (self._crop_outline and self._quad is not None)
                or (self._cots and self._span is not None)):
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self._cots:
                self._draw_cot_cuts(painter, pixmap)
            if self._crop_outline:
                self._draw_outline(painter, pixmap, image.size())
            if self._split_line:
                pen = QPen(QColor(255, 64, 64), 2)
                pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                x = self._split_x(pixmap)
                painter.drawLine(x, 0, x, pixmap.height())
            painter.end()
        self.setPixmap(pixmap)
