"""czur.crop — detect a scanned page and crop it to a rectangle.

Qt-free image processing: usable from ``czur.output``, from tests, and from
any future batch tooling.

The scanner shoots straight down at a page resting on a desk, so the page
appears as a (possibly rotated) white/bright rectangle on a darker desk
background. The algorithm finds that page rectangle and returns a perspective
transform that maps it to a clean axis-aligned image with the desk margin
discarded.

Detection (:func:`detect_page_quad`):
    1. Blur to suppress sensor noise and fine background texture (wood grain,
       paper tooth) that would otherwise leak into the threshold.
    2. Otsu's method on the blurred grayscale image. This *adapts* the
       threshold to each image, so it separates a bright page from a dark desk
       regardless of the absolute desk brightness (dark desk, tan desk, or a
       low-contrast light-wood desk).
    3. Keep the largest connected component — that is the page.
    4. Approximate its boundary to a quadrilateral and order the corners
       (top-left, top-right, bottom-right, bottom-left).

Warping (:func:`perspective_warp`): a homography maps the detected quad to a
rectangular output whose width/height are the quad's side lengths, so the
result keeps the page's true aspect ratio with no desk margin.

The page is *always brighter* than the desk in these scans, so "page = the
bright Otsu class" is a stable assumption. If no plausible page is found (a
blank/dark frame, or a page that fills the whole frame), the detector returns
``None`` and the caller falls back to the un-cropped image.
"""

from __future__ import annotations

import io
from typing import Optional, Sequence

import cv2
import numpy as np
from PIL import Image

# A "page" must cover at least this fraction of the frame. Below this the
# bright blob is almost certainly noise (or a page so small / so low-contrast
# that a crop would be unreliable) — better to leave the frame un-cropped.
MIN_PAGE_FRAC = 0.05

# And at most this fraction: a "page" that fills (almost) the whole frame is a
# degenerate threshold (e.g. a blank / uniform frame where Otsu is undefined)
# and there is no desk margin to remove anyway — leave it un-cropped.
MAX_PAGE_FRAC = 0.98


def detect_page_quad(img, min_frac: float = MIN_PAGE_FRAC) -> Optional[np.ndarray]:
    """Return the page's four corners (``(4, 2)`` int32, TL TR BR BL order) or ``None``.

    *img* is a Pillow image (any mode) or an OpenCV BGR/gray array. Returns
    ``None`` when no page occupies at least *min_frac* of the frame.
    """
    gray = _to_gray(img)
    if gray is None:
        return None
    h, w = gray.shape[:2]
    blur = cv2.GaussianBlur(gray, (9, 9), 0)
    _, mask = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # The page is the *brighter* class (a white page on a darker desk), which is
    # exactly the bright (255) class Otsu produces. On a very light desk the page
    # is still the larger bright blob, so no polarity flip is needed.

    # Clean the boundary: close small gaps in the page, open speckle in the desk.
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=3)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k, iterations=2)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    area = cv2.contourArea(contour)
    if area < min_frac * w * h or area > MAX_PAGE_FRAC * w * h:
        return None

    peri = cv2.arcLength(contour, True)
    approx = cv2.approxPolyDP(contour, 0.02 * peri, True).reshape(-1, 2).astype(np.int32)
    return _order_corners(approx)


def _order_corners(pts: np.ndarray) -> np.ndarray:
    """Order an unordered point cloud as TL, TR, BR, BL (the classic page quad)."""
    # tl = min x+y, br = max x+y, tr = min x-y, bl = max x-y
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    tl = pts[int(np.argmin(s))]
    br = pts[int(np.argmax(s))]
    tr = pts[int(np.argmin(d))]
    bl = pts[int(np.argmax(d))]
    return np.array([tl, tr, br, bl], dtype=np.int32)


def perspective_warp(img, quad: np.ndarray) -> Image.Image:
    """Warp *img* so the quadrilateral *quad* (TL TR BR BL) maps to a clean rectangle.

    The output width/height are the quad's side lengths, so the cropped page
    keeps its true aspect ratio. Returns a Pillow image (RGB or L matching the
    input).
    """
    src = np.asarray(img)
    h, w = src.shape[:2]
    src = src.reshape(h, w, -1) if src.ndim == 2 else src
    dst_w = int(round(max(np.linalg.norm(quad[0] - quad[1]), np.linalg.norm(quad[3] - quad[2]))))
    dst_h = int(round(max(np.linalg.norm(quad[1] - quad[2]), np.linalg.norm(quad[0] - quad[3]))))
    dst_w = max(2, dst_w)
    dst_h = max(2, dst_h)
    dst = np.array([[0, 0], [dst_w - 1, 0], [dst_w - 1, dst_h - 1], [0, dst_h - 1]], dtype=np.float32)
    m = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
    warped = cv2.warpPerspective(src, m, (dst_w, dst_h), flags=cv2.INTER_LANCZOS4)
    pil = _to_pil(warped)
    if pil.mode not in ("RGB", "L"):
        pil = pil.convert("RGB")
    return pil


def crop_image(img, min_frac: float = MIN_PAGE_FRAC) -> Image.Image:
    """Detect and crop the page in *img*; return a Pillow image.

    If no page is found, returns *img* unchanged (converted to Pillow), so the
    caller always gets an image and the scan is never lost.
    """
    quad = detect_page_quad(img, min_frac=min_frac)
    if quad is None:
        return _to_pil(img) if not isinstance(img, Image.Image) else img
    return perspective_warp(img, quad)


def crop_bytes(data: bytes, min_frac: float = MIN_PAGE_FRAC) -> bytes:
    """Crop the page out of an in-memory image *data* (any Pillow format).

    Returns the cropped image re-encoded as JPEG (the device's native format),
    or the original bytes unchanged if no page is found.
    """
    pil = Image.open(io.BytesIO(data))
    result = crop_image(pil, min_frac=min_frac)
    buf = io.BytesIO()
    result.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


# -- small conversions ---------------------------------------------------------

def _to_gray(img) -> Optional[np.ndarray]:
    """Return a grayscale uint8 array from a Pillow image or an ndarray."""
    if isinstance(img, Image.Image):
        arr = np.asarray(img)
    elif isinstance(img, (np.ndarray,)):
        arr = img
    else:
        return None
    if arr.ndim == 2:
        return arr.astype(np.uint8)
    if arr.shape[2] == 4:
        arr = arr[:, :, :3]
    if arr.shape[2] == 1:
        return arr[:, :, 0].astype(np.uint8)
    return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY).astype(np.uint8)


def _to_pil(arr) -> Image.Image:
    """Convert an OpenCV BGR / gray ndarray to a Pillow image."""
    if isinstance(arr, Image.Image):
        return arr
    if arr.ndim == 2:
        return Image.fromarray(arr, mode="L")
    if arr.shape[2] == 4:
        return Image.fromarray(arr[:, :, :3], mode="RGB")
    return Image.fromarray(arr, mode="RGB")
