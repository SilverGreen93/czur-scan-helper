"""czur.cots — find the finger cots holding a book open and trim them off.

Qt-free image processing, like :mod:`czur.crop`.

When a book is scanned open, a finger cot sits on each outer page margin. Each
cot carries a printed marking: a black rectangle holding a zig-zag of white
circles next to a block of thin white stripes. The cots point at the page, so
everything outside the markings (the cots' arms and the desk beyond) is not
part of the scan, and the cot tips would otherwise fool the page detector.

Detection (:func:`find_cot_span`) looks for the circles pattern, not for the
cot colour:
    1. Threshold the bright pixels and keep the blobs that are round, filled,
       of plausible size, and surrounded by black.
    2. Link blobs of the same size that sit close together; a cluster of at
       least :data:`MIN_DOTS` of them stacked into a column is a marking
       candidate (this rejects letter counters, halftone dots and the like).
    3. Grow the candidate to its black rectangle (morphological closing fills
       the circles and stripes) and check its size and proportions against the
       circle diameter. A cot propped on a finger is often tilted, so this is
       tried at a range of angles around the candidate and the angle that gives
       the largest valid rectangle wins.
    4. The left-most marking in the left half and the right-most in the right
       half are the two cots. Their inner edges are where the page begins.

The cut is made at the marking's inner edge, then pushed further toward the page
while the cot's coloured tip continues (strongly saturated pixels in the
marking's rows, measured along the cot's own axis), so no cap is left in the
crop. The cut line is vertical, so for a tilted cot it clears the outermost
corner of the marking + tip outline. The tip search is bounded, so a
coloured picture on the page cannot drag the cut far. If the tip cannot be
recognised (e.g. a grayscale input), the marking edge is used.

If no cot is found the image is returned unchanged — a scan is never lost.
"""

from __future__ import annotations

from typing import Optional, Tuple

import cv2
import numpy as np
from PIL import Image

# Detection runs on a copy this many pixels wide (never upscaled).
WORK_WIDTH = 1600

# A white circle's diameter, as a fraction of the image width, and how round
# and how filled its blob must be (|w-h| <= ROUND_TOL*d, area >= FILL_MIN*w*h).
DOT_DIAMETER_FRAC = (0.004, 0.016)
ROUND_TOL = 0.35
FILL_MIN = 0.65

# Gray levels: the circles are brighter than WHITE_MIN, the marking around them
# darker than BLACK_MAX (at least RING_DARK_FRAC of a ring at 1.5 radii).
WHITE_MIN = 170
BLACK_MAX = 90
RING_DARK_FRAC = 0.6

# Circles of one marking differ in diameter by at most this fraction, and are
# linked when their centres are within NEIGHBOUR_DIST diameters.
SIZE_TOL = 0.2
NEIGHBOUR_DIST = 2.2

# A marking has at least MIN_DOTS circles stacked along its axis over at least
# MIN_COLUMN_D diameters, no wider than MAX_COLUMN_W diameters across it (they
# zig-zag in two columns). Measured along the cluster's principal axes, so the
# marking may be tilted.
MIN_DOTS = 3
MIN_COLUMN_D = 1.2
MAX_COLUMN_W = 1.3

# Black rectangle around the circles, in circle diameters (the real marking is
# ~4.0 x 5.9; the bounds leave room for perspective and detection noise). It grows while each
# new column / row is at least RECT_DARK_MIN dark (circles and stripes filled
# in), and the finished box must be at least RECT_FILL_MIN dark overall.
RECT_W = (3.3, 5.2)
RECT_H = (4.6, 7.5)
RECT_DARK_MIN = 0.8
RECT_FILL_MIN = 0.85

# Tilt: the marking is looked for at angles within +-ANGLE_MAX degrees, first
# every ANGLE_COARSE degrees, then refined around the best by ANGLE_FINE steps.
# RECT_REACH (circle diameters) is how far around the circles the search window
# reaches (marking + tip, whatever the tilt).
ANGLE_MAX = 45
ANGLE_COARSE = 6.0
ANGLE_FINE = 1.5
RECT_REACH = 14

# Pushing the cut past the marking to the end of the cot's coloured tip.
TIP_MAX_MARKING_W = 1.3     # search at most this many marking widths
TIP_MIN_COVER = 0.3         # a column counts as "tip" above this coloured fraction
TIP_GAP_PX = 4              # tolerated run of non-tip columns (work pixels)
TIP_SAT_MIN = 110
TIP_VAL_MIN = 110

# Extra cut into the page beyond the tip, as a fraction of the image width.
PAD_FRAC = 0.002

# The two cuts must leave at least this fraction of the width.
MIN_KEEP_FRAC = 0.2


def find_cot_span(img) -> Tuple[Optional[int], Optional[int]]:
    """Return ``(left, right)``: the x range ``[left, right)`` to keep.

    Either may be ``None`` when that side's cot was not found (keep from the
    image edge). *img* is a Pillow image or an OpenCV BGR/gray array; the
    returned pixel positions refer to *img*'s own resolution.
    """
    bgr = _to_bgr(img)
    if bgr is None:
        return None, None
    h, w = bgr.shape[:2]
    scale = min(1.0, WORK_WIDTH / float(w))
    small = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else bgr
    sw = small.shape[1]

    markings = _find_markings(small)
    left = right = None
    best_left = best_right = 0
    for cx, ndots, cut_if_left, cut_if_right in markings:
        if cx < sw / 2.0:
            if ndots > best_left:
                best_left, left = ndots, cut_if_left
        elif ndots > best_right:
            best_right, right = ndots, cut_if_right

    pad = PAD_FRAC * sw
    left = None if left is None else left + pad
    right = None if right is None else right - pad
    lo = 0.0 if left is None else left
    hi = float(sw) if right is None else right
    if hi - lo < MIN_KEEP_FRAC * sw:
        return None, None
    return (None if left is None else int(round(left / scale)),
            None if right is None else int(round(right / scale)))


def trim_cots(img) -> Image.Image:
    """Return *img* with everything outside the finger cots' markings cut off.

    Returns *img* unchanged (as a Pillow image) when no cot is found.
    """
    return trim_cots_split(img)[0]


def trim_cots_split(img) -> Tuple[Image.Image, int]:
    """Trim like :func:`trim_cots` and also return where to split the result in two pages.

    The split position is the middle between the cuts when *both* cots were
    found: the cots sit on the outer margins, so that is the gutter. With one
    cot (or none) the middle of what is left says nothing about the gutter (the
    missing side may still hold the desk or a hand), so the original frame
    centre is used instead, shifted by whatever was cut from the left.
    """
    pil = img if isinstance(img, Image.Image) else _to_pil(img)
    left, right = find_cot_span(pil)
    x0 = 0 if left is None else max(0, left)
    x1 = pil.width if right is None else min(pil.width, right)
    trimmed = pil if (left is None and right is None) else pil.crop((x0, 0, x1, pil.height))
    if left is not None and right is not None:
        mid = (x1 - x0) // 2
    else:
        mid = pil.width // 2 - x0
    return trimmed, min(max(mid, 1), max(trimmed.width - 1, 1))


def _find_markings(bgr: np.ndarray):
    """Return ``[(centre_x, n_dots, cut_if_left_cot, cut_if_right_cot), ...]`` (work pixels)."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    dots = _find_dots(gray)
    if len(dots) < MIN_DOTS:
        return []
    out = []
    for cluster in _cluster(dots):
        if len(cluster) < MIN_DOTS:
            continue
        pts = np.array([(x, y) for x, y, _ in cluster])
        d = float(np.median([dd for _, _, dd in cluster]))
        centred = pts - pts.mean(axis=0)
        axes = np.linalg.svd(centred)[2]
        major = np.ptp(centred @ axes[0])
        minor = np.ptp(centred @ axes[1])
        if major < MIN_COLUMN_D * d or minor > MAX_COLUMN_W * d:
            continue
        cuts = _fit_marking(gray, bgr, pts, d)
        if cuts is not None:
            out.append((float(pts[:, 0].mean()), len(cluster)) + cuts)
    return out


def _window(img: np.ndarray, cx: int, cy: int, r: int, fill):
    """The ``(2r+1)`` square of *img* centred on pixel (*cx*, *cy*), with *fill*
    outside the image. Returns ``(window, (x_origin, y_origin))``."""
    h, w = img.shape[:2]
    out = np.full((2 * r + 1, 2 * r + 1) + img.shape[2:], fill, dtype=img.dtype)
    x0, y0 = cx - r, cy - r
    sx0, sy0, sx1, sy1 = max(0, x0), max(0, y0), min(w, cx + r + 1), min(h, cy + r + 1)
    if sx1 > sx0 and sy1 > sy0:
        out[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = img[sy0:sy1, sx0:sx1]
    return out, (x0, y0)


def _fit_marking(gray: np.ndarray, bgr: np.ndarray, pts: np.ndarray, d: float):
    """Fit the (possibly tilted) marking around the circles at *pts*.

    The window around the circles is rotated through the candidate angles and
    the dark rectangle grown in each; the angle with the largest valid rectangle
    is the marking's. Returns ``(cut_if_left_cot, cut_if_right_cot)`` as work
    pixel x positions, or ``None`` if no angle gives a marking-shaped rectangle.
    """
    r = int(round(RECT_REACH * d))
    cx, cy = (int(round(v)) for v in pts.mean(axis=0))
    win_g, (ox, oy) = _window(gray, cx, cy, r, 255)
    win_c, _ = _window(bgr, cx, cy, r, (255, 255, 255))
    local = pts - (ox, oy)
    size = (2 * r + 1, 2 * r + 1)

    def attempt(angle):
        m = cv2.getRotationMatrix2D((r, r), angle, 1.0)
        rotated = cv2.warpAffine(win_g, m, size, flags=cv2.INTER_LINEAR, borderValue=255)
        p = local @ m[:, :2].T + m[:, 2]
        span = (p[:, 0].min(), p[:, 0].max(), p[:, 1].min(), p[:, 1].max())
        rect = _marking_rect(rotated, d, span)
        if rect is None:
            return None
        return (rect[2] - rect[0]) * (rect[3] - rect[1]), -abs(angle), angle, rect

    best = None
    for angle in np.arange(-ANGLE_MAX, ANGLE_MAX + 1e-6, ANGLE_COARSE):
        found = attempt(float(angle))
        if found is not None and (best is None or found[:2] > best[:2]):
            best = found
    if best is None:
        return None
    for delta in (-3 * ANGLE_FINE, -2 * ANGLE_FINE, -ANGLE_FINE, ANGLE_FINE, 2 * ANGLE_FINE, 3 * ANGLE_FINE):
        found = attempt(best[2] + delta)
        if found is not None and found[0] > best[0]:
            best = found

    _, _, angle, (x0, y0, x1, y1) = best
    m = cv2.getRotationMatrix2D((r, r), angle, 1.0)
    inverse = cv2.invertAffineTransform(m)
    rotated_c = cv2.warpAffine(win_c, m, size, flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    cuts = []
    for direction in (+1, -1):
        tip = _tip_length(rotated_c, (x0, y0, x1, y1), direction)
        if direction > 0:
            outline = [(x0, y0), (x1 + tip, y0), (x1 + tip, y1), (x0, y1)]
        else:
            outline = [(x0 - tip, y0), (x1, y0), (x1, y1), (x0 - tip, y1)]
        back = np.array(outline, dtype=np.float64) @ inverse[:, :2].T + inverse[:, 2] + (ox, oy)
        cuts.append(float(back[:, 0].max() if direction > 0 else back[:, 0].min()))
    return cuts[0], cuts[1]


def _find_dots(gray: np.ndarray):
    """White, round, filled blobs of plausible size ringed by black: ``[(cx, cy, d)]``."""
    h, w = gray.shape[:2]
    _, white = cv2.threshold(gray, WHITE_MIN, 255, cv2.THRESH_BINARY)
    n, _, stats, cents = cv2.connectedComponentsWithStats(white, connectivity=8)
    lo, hi = DOT_DIAMETER_FRAC[0] * w, DOT_DIAMETER_FRAC[1] * w
    angles = np.linspace(0, 2 * np.pi, 16, endpoint=False)
    dots = []
    for i in range(1, n):
        _, _, bw, bh, area = stats[i]
        d = (bw + bh) / 2.0
        if not lo <= d <= hi or abs(bw - bh) > ROUND_TOL * d or area < FILL_MIN * bw * bh:
            continue
        cx, cy = cents[i]
        px = np.round(cx + 1.5 * d / 2 * np.cos(angles)).astype(int)
        py = np.round(cy + 1.5 * d / 2 * np.sin(angles)).astype(int)
        ok = (px >= 0) & (px < w) & (py >= 0) & (py < h)
        if ok.sum() < 12 or np.mean(gray[py[ok], px[ok]] < BLACK_MAX) < RING_DARK_FRAC:
            continue
        dots.append((float(cx), float(cy), float(d)))
    return dots


def _cluster(dots):
    """Group *dots* of similar size that lie close together (single linkage)."""
    parent = list(range(len(dots)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, (xi, yi, di) in enumerate(dots):
        for j in range(i + 1, len(dots)):
            xj, yj, dj = dots[j]
            if (abs(di - dj) <= SIZE_TOL * max(di, dj)
                    and np.hypot(xi - xj, yi - yj) <= NEIGHBOUR_DIST * max(di, dj)):
                parent[find(i)] = find(j)
    groups = {}
    for i, dot in enumerate(dots):
        groups.setdefault(find(i), []).append(dot)
    return list(groups.values())


def _marking_rect(gray: np.ndarray, d: float, span):
    """Bounding box ``(x0, y0, x1, y1)`` of the black rectangle around the circles, or ``None``.

    *span* is the circles' ``(x_min, x_max, y_min, y_max)``. Starting from it,
    the box grows column by column, then row by row, for as long as the area is
    dark (the circles and stripes are filled in by a closing first). Growing
    stops at the cot's coloured rim, so the black desk touching a corner of the
    marking cannot leak in.
    """
    h, w = gray.shape[:2]
    k = int(round(1.6 * d)) | 1
    dark = (gray < BLACK_MAX + 20).astype(np.uint8) * 255
    dark = cv2.morphologyEx(dark, cv2.MORPH_CLOSE,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))) > 0
    xmin, xmax, ymin, ymax = (int(round(v)) for v in span)
    max_w, max_h = int(RECT_W[1] * d), int(RECT_H[1] * d)

    top, bot = max(0, ymin - int(d / 2)), min(h, ymax + int(d / 2) + 1)
    x0, x1 = xmin, xmax + 1
    while x0 > 0 and x1 - x0 < max_w and dark[top:bot, x0 - 1].mean() >= RECT_DARK_MIN:
        x0 -= 1
    while x1 < w and x1 - x0 < max_w and dark[top:bot, x1].mean() >= RECT_DARK_MIN:
        x1 += 1
    y0, y1 = top, bot
    while y0 > 0 and y1 - y0 < max_h and dark[y0 - 1, x0:x1].mean() >= RECT_DARK_MIN:
        y0 -= 1
    while y1 < h and y1 - y0 < max_h and dark[y1, x0:x1].mean() >= RECT_DARK_MIN:
        y1 += 1

    bw, bh = (x1 - x0) / d, (y1 - y0) / d
    if not (RECT_W[0] <= bw <= RECT_W[1] and RECT_H[0] <= bh <= RECT_H[1]):
        return None
    if dark[y0:y1, x0:x1].mean() < RECT_FILL_MIN:
        return None
    return int(x0), int(y0), int(x1), int(y1)


def _tip_length(bgr: np.ndarray, rect, direction: int) -> int:
    """Length (pixels) of the cot's coloured tip beyond the marking's inner edge.

    *rect* is the marking in an image where the cot lies along the x axis.
    *direction* is ``+1`` for the left cot (the page lies to the right of its
    marking) and ``-1`` for the right cot. Walks from the inner edge while the
    marking's rows stay strongly coloured; 0 when the tip cannot be recognised.
    """
    x0, y0, x1, y1 = rect
    edge = x1 if direction > 0 else x0
    hsv = cv2.cvtColor(bgr[y0:y1], cv2.COLOR_BGR2HSV)
    tip = (hsv[..., 1] >= TIP_SAT_MIN) & (hsv[..., 2] >= TIP_VAL_MIN)
    limit = int(TIP_MAX_MARKING_W * (x1 - x0))
    last, gap = 0, 0
    for step in range(1, limit + 1):
        x = edge + direction * (step - 1)
        if not 0 <= x < bgr.shape[1]:
            break
        if tip[:, x].mean() >= TIP_MIN_COVER:
            last, gap = step, 0
        else:
            gap += 1
            if gap > TIP_GAP_PX:
                break
    return last


def _to_bgr(img) -> Optional[np.ndarray]:
    if isinstance(img, Image.Image):
        arr = np.asarray(img.convert("RGB"))
        return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    arr = np.asarray(img)
    if arr.ndim == 2:
        return cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    if arr.ndim == 3 and arr.shape[2] >= 3:
        return np.ascontiguousarray(arr[..., :3])
    return None


def _to_pil(arr) -> Image.Image:
    arr = np.asarray(arr)
    if arr.ndim == 3:
        return Image.fromarray(cv2.cvtColor(arr[..., :3], cv2.COLOR_BGR2RGB))
    return Image.fromarray(arr)
