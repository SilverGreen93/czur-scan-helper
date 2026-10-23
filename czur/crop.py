"""czur.crop — detect a scanned page and crop it to a rectangle.

Qt-free image processing: usable from ``czur.output``, from tests, and from
any future batch tooling.

The scanner shoots straight down at a page resting on a desk, so the page
appears as a (possibly rotated) white/bright rectangle on a darker desk
background. The algorithm finds that page rectangle and returns a perspective
transform that maps it to a clean axis-aligned image with the desk margin
discarded.

Detection (:func:`detect_page_quad`) works on a downscaled copy and finds the
page *outline* rather than relying on brightness alone, so dark covers on a
dark desk are found too:
    1. Median + Gaussian blur to wipe out fine desk texture (leather grain,
       wood grain, sensor noise) while keeping the long page boundary.
    2. Canny edges, closed with a small kernel to bridge tiny gaps.
    3. Start from the edge component with the largest convex hull (the page
       outline plus everything printed on it), then repeatedly absorb any
       sizeable edge component that touches or lies near the hull. This rebuilds
       an outline Canny broke into pieces (low-contrast stretches of the edge)
       without pulling in desk specks or unrelated objects further away.
    4. If edges find nothing plausible, fall back to Otsu thresholding (page =
       the bright class) and its largest connected component.

Quad fitting (:func:`_enclosing_quad`): fit a quadrilateral to the region's
convex hull, then push every side outward until *all* hull points are inside it
(plus a small safety margin). Pages that bulge or curve (an open book's spread)
are therefore never clipped. The crop may keep a sliver of desk instead, which
is the preferred trade-off: losing page content is worse than extra margin.

Warping (:func:`perspective_warp`): a homography maps the detected quad to a
rectangular output whose width/height are the quad's side lengths, so the
result keeps the page's true aspect ratio.

If no plausible page is found (a blank/dark frame, or a page that fills the
whole frame), the detector returns ``None`` and the caller falls back to the
un-cropped image.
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
# Kept low enough for small items such as business cards (~3% of the frame).
MIN_PAGE_FRAC = 0.01

# And at most this fraction: a "page" that fills (almost) the whole frame is a
# degenerate threshold (e.g. a blank / uniform frame where Otsu is undefined)
# and there is no desk margin to remove anyway — leave it un-cropped.
MAX_PAGE_FRAC = 0.98

# Detection runs on a copy whose long side is this many pixels: fast, and the
# downscale itself averages away most of the desk texture.
WORK_SIZE = 1000

# Edge components shorter than this fraction of the frame diagonal are desk
# texture / specks and are ignored when assembling the page outline.
MIN_EDGE_FRAC = 0.03

# An edge component is merged into the page when it comes within this fraction
# of the frame diagonal of the page hull built so far.
MERGE_DIST_FRAC = 0.02

# Extra outward margin (fraction of the frame diagonal) added to every side of
# the final quad, so the page edge itself is never shaved off.
SAFETY_MARGIN_FRAC = 0.003

# A candidate page outline must be brighter just inside than just outside by at
# least this many gray levels (0-255, work scale). Real pages measure 50+, an
# empty desk with glare ~0-3.
MIN_BOUNDARY_STEP = 12.0

# An edge hull is taken for a fragment of the (larger, sharper) Otsu hull when at
# least this fraction of its area lies inside that hull.
FRAGMENT_INSIDE = 0.95

# Full-resolution refinement of the coarse quad (see _refine_quad): the window
# searched around the quad, the smallest area (vs. the coarse quad) a refined
# result may have, and the final outward margin in full-resolution pixels.
REFINE_PAD_FRAC = 0.01
REFINE_MIN_AREA_RATIO = 0.8
REFINE_MARGIN_PX = 2.0


def detect_page_quad(img, min_frac: float = MIN_PAGE_FRAC) -> Optional[np.ndarray]:
    """Return the page's four corners (``(4, 2)`` int32, TL TR BR BL order) or ``None``.

    *img* is a Pillow image (any mode) or an OpenCV BGR/gray array. Returns
    ``None`` when no page occupies at least *min_frac* of the frame.
    """
    gray = _to_gray(img)
    if gray is None:
        return None
    h, w = gray.shape[:2]
    scale = min(1.0, WORK_SIZE / max(h, w))
    small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else gray
    sh, sw = small.shape[:2]
    frame = float(sh * sw)

    edges = _candidate(small, _page_hull_edges, min_frac)
    otsu = _candidate(small, _page_hull_otsu, min_frac)
    if edges is None:
        best = otsu
    elif otsu is not None and _is_fragment(edges, otsu):
        best = otsu     # the edges found only part of the bright page
    else:
        best = edges
    if best is None:
        return None
    hull = best[0]

    margin = SAFETY_MARGIN_FRAC * float(np.hypot(sh, sw))
    quad = _enclosing_quad(hull.reshape(-1, 2).astype(np.float64), margin)
    quad = quad / scale
    if scale < 1:
        quad = _refine_quad(gray, quad)
    quad[:, 0] = np.clip(quad[:, 0], 0, w - 1)
    quad[:, 1] = np.clip(quad[:, 1], 0, h - 1)
    return _order_corners(np.round(quad).astype(np.int32))


def _refine_quad(gray: np.ndarray, quad: np.ndarray) -> np.ndarray:
    """Tighten a coarse full-resolution *quad* using the full-resolution image.

    The coarse quad carries the downscale / blur / edge-closing slop (tens of
    pixels). Here the page is re-segmented inside a padded window around the
    quad (Otsu on that window, where page and desk are the two dominant
    classes), and the quad is refitted with only a ~1 px margin. If the result
    is not a plausible shrink of the coarse quad (e.g. a dark page on a dark
    desk, where brightness does not separate them) the coarse quad is kept.
    """
    h, w = gray.shape[:2]
    pad = int(REFINE_PAD_FRAC * np.hypot(h, w))
    x0, y0 = np.maximum(quad.min(axis=0).astype(int) - pad, 0)
    x1, y1 = np.minimum(quad.max(axis=0).astype(int) + pad, [w, h])
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return quad
    blur = cv2.GaussianBlur(roi, (5, 5), 0)
    _, mask = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k, iterations=1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return quad
    hull = cv2.convexHull(max(contours, key=cv2.contourArea))
    coarse_area = cv2.contourArea((quad - [x0, y0]).astype(np.float32))
    hull_area = cv2.contourArea(hull)
    if not (REFINE_MIN_AREA_RATIO * coarse_area <= hull_area <= 1.02 * coarse_area):
        return quad
    refined = _enclosing_quad(hull.reshape(-1, 2).astype(np.float64), REFINE_MARGIN_PX)
    return refined + [x0, y0]


def _candidate(small: np.ndarray, finder, min_frac: float):
    """Run one hull *finder*; return ``(hull, boundary_step)`` if it is a plausible page, else ``None``."""
    hull = finder(small)
    if hull is None:
        return None
    frame = float(small.shape[0] * small.shape[1])
    if not (min_frac * frame <= cv2.contourArea(hull) <= MAX_PAGE_FRAC * frame):
        return None
    step = _boundary_step(small, hull)
    if step is not None and step < MIN_BOUNDARY_STEP:
        return None     # soft glare / lighting gradient, not a page edge
    return hull, step


def _is_fragment(part, whole) -> bool:
    """True if candidate *part* is a piece of candidate *whole*: it lies (almost)
    entirely inside it and *whole* has the sharper boundary.

    The edge finder can latch onto a fragment of the page outline (e.g. when the
    page spans the full frame width, so only its top and bottom edges exist);
    its hull then sits inside the true page, with a weak boundary step.
    """
    (hull_p, step_p), (hull_w, step_w) = part, whole
    if step_p is None or step_w is None or step_w <= step_p:
        return False
    area_p = cv2.contourArea(hull_p)
    inter, _ = cv2.intersectConvexConvex(hull_p.astype(np.float32), hull_w.astype(np.float32))
    return area_p > 0 and inter >= FRAGMENT_INSIDE * area_p


def _boundary_step(gray: np.ndarray, hull: np.ndarray, band: int = 5) -> Optional[float]:
    """Mean brightness just inside the *hull* minus just outside it.

    A real page edge is a sharp step (tens of gray levels); an empty desk with
    a glare gradient, which Otsu happily splits into a "bright blob", has
    almost none. Parts of the boundary on the frame border have no outside and
    are ignored; ``None`` is returned when too little boundary remains to judge.
    """
    h, w = gray.shape[:2]
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [hull.reshape(-1, 2).astype(np.int32)], 255)
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * band + 1, 2 * band + 1))
    ring_in = cv2.subtract(mask, cv2.erode(mask, k)) > 0
    ring_out = cv2.subtract(cv2.dilate(mask, k), mask) > 0
    border = np.zeros((h, w), bool)
    border[:band + 1] = border[-band - 1:] = True
    border[:, :band + 1] = border[:, -band - 1:] = True
    ring_in &= ~border
    ring_out &= ~border
    if ring_in.sum() < 50 or ring_out.sum() < 50:
        return None
    return float(blur[ring_in].mean() - blur[ring_out].mean())


def _page_hull_edges(gray: np.ndarray) -> Optional[np.ndarray]:
    """Convex hull of the page outline assembled from Canny edge components."""
    h, w = gray.shape[:2]
    diag = float(np.hypot(h, w))
    blur = cv2.GaussianBlur(cv2.medianBlur(gray, 7), (5, 5), 0)
    edges = cv2.Canny(blur, 15, 45)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    contours = [c for c in contours if cv2.arcLength(c, True) >= MIN_EDGE_FRAC * diag]
    if not contours:
        return None

    # Seed with the component spanning the largest area (the page outline).
    seed = max(range(len(contours)), key=lambda i: cv2.contourArea(cv2.convexHull(contours[i])))
    pts = contours[seed].reshape(-1, 2)
    pending = [c.reshape(-1, 2) for i, c in enumerate(contours) if i != seed]
    near = MERGE_DIST_FRAC * diag
    merged = True
    while merged and pending:
        merged = False
        hull = cv2.convexHull(pts)
        rest = []
        for p in pending:
            sample = p[::max(1, len(p) // 50)]
            closest = max(cv2.pointPolygonTest(hull, (float(x), float(y)), True) for x, y in sample)
            if closest >= -near:
                pts = np.vstack([pts, p])
                merged = True
            else:
                rest.append(p)
        pending = rest
    return cv2.convexHull(pts)


def _page_hull_otsu(gray: np.ndarray) -> Optional[np.ndarray]:
    """Convex hull of the largest bright (Otsu) blob — the fallback detector."""
    blur = cv2.GaussianBlur(gray, (9, 9), 0)
    _, mask = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=3)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k, iterations=2)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    return cv2.convexHull(max(contours, key=cv2.contourArea))


def _enclosing_quad(hull: np.ndarray, margin: float = 0.0) -> np.ndarray:
    """Return a quad (float ``(4, 2)``) that contains every point of the convex *hull*.

    A first quad is fitted to the hull's shape (polygon simplification, or the
    minimum-area rectangle if that does not yield four corners). Each side is
    then shifted outward, parallel to itself, to the farthest hull point beyond
    it plus *margin*, and the corners are recomputed from the shifted sides.
    """
    hull32 = hull.astype(np.float32)
    candidates = [cv2.boxPoints(cv2.minAreaRect(hull32)).astype(np.float64)]
    peri = cv2.arcLength(hull32, True)
    for eps in (0.02, 0.03, 0.05, 0.08, 0.12):
        approx = cv2.approxPolyDP(hull32, eps * peri, True).reshape(-1, 2)
        if len(approx) == 4:
            candidates.append(approx.astype(np.float64))
            break
        if len(approx) < 4:
            break
    # Keep whichever fit, once grown to contain the hull, encloses the least
    # area: a polygon approximation of an irregular hull can be a diamond whose
    # grown sides balloon far beyond the page.
    fitted = [_grow_quad(q, hull, margin) for q in candidates]
    return min(fitted, key=lambda q: cv2.contourArea(q.astype(np.float32)))


def _grow_quad(quad: np.ndarray, hull: np.ndarray, margin: float) -> np.ndarray:
    """Shift each side of *quad* outward until the *hull* is inside it (plus *margin*)."""
    # Make the winding consistent so "outward" is well defined.
    center = quad.mean(axis=0)
    order = np.argsort(np.arctan2(quad[:, 1] - center[1], quad[:, 0] - center[0]))
    quad = quad[order]

    lines = []  # each as (n, c) with n.x = c, n pointing outward
    for i in range(4):
        a, b = quad[i], quad[(i + 1) % 4]
        d = b - a
        n = np.array([d[1], -d[0]])
        n /= max(np.linalg.norm(n), 1e-9)
        if np.dot(n, center - a) > 0:
            n = -n
        c = max(float(np.dot(n, a)), float(np.max(hull @ n))) + margin
        lines.append((n, c))

    corners = []
    for i in range(4):
        (n1, c1), (n2, c2) = lines[i - 1], lines[i]
        m = np.array([n1, n2])
        if abs(np.linalg.det(m)) < 1e-9:
            corners.append(quad[i])
        else:
            corners.append(np.linalg.solve(m, np.array([c1, c2])))
    return np.array(corners)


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
