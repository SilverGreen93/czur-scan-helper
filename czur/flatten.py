"""czur.flatten — straighten a page using the scanner's red laser lines.

Qt-free image processing: usable from tests and from any future pipeline step.

How it works
------------
The scanner projects three *red laser lines* across the paper (see the laser
stills). On a flat surface each line is perfectly straight; where the paper
curls or bows (an open book's spine, a curled sheet) the surface rises and the
line is displaced in the image. The displacement of each line from its ideal
straight position, measured column by column, is therefore a direct map of how
far the page content in that column has been pushed out of place.

The algorithm:

1. **Laser ridge map.** The laser is a thin (2-5 px), bright, strongly red
   streak: red far above green, on the dark desk and on white paper alike.
   Large red/pink artwork is also "red", but it is *wide*. A vertical top-hat
   (the red score minus its vertical morphological opening) keeps only thin
   structures, and a horizontal blur favours horizontal streaks, so the laser
   stands out while artwork, text and desk texture are suppressed.
2. **Tracking.** Seeds are taken from ridge-profile peaks in several vertical
   strips across the image. From each seed the line is followed column by
   column in both directions, predicting the next ``y`` from the local slope
   and accepting the strongest ridge response inside a small window. This
   follows sharp bends (e.g. the kink at a book spine) without jumping to other
   features, and bridges short gaps where the laser is faint. Duplicate tracks
   of the same physical line are merged, short tracks are discarded, and the
   (up to) three strongest long tracks are kept.
3. **Reference line.** For each laser line, the ideal straight line is the
   chord through the points where the line enters and leaves the *page* (found
   with :func:`czur.crop.detect_page_quad`), just inside the page edge. The
   desk is deliberately ignored: the laser is not straight on the desk either
   (scanner optics) and steps where the page's thickness lifts it, but the page
   edges rest on the desk, so the chord between them is where the line would
   run if the page were flat. A merely tilted line has zero displacement.
4. **Lift map.** Each line gives a vertical laser displacement
   ``d(x) = y_line(x) - y_chord(x)``; a raised surface moves the laser *up*, so
   ``lift = -d`` is proportional to the page's height above flat. Between lines
   it is interpolated linearly in ``y`` (per column), and above the top / below
   the bottom line it is held constant, which matches how a curled page bends
   (the curl runs across the page, so neighbouring rows share nearly the same
   height).
5. **Perspective warp.** The laser arrives at a steep angle, so it moves far
   more than the page content does: straightening the laser lines themselves
   would badly over-correct the page. What actually distorts the content is
   perspective: a raised point is closer to the camera, so it is magnified
   *radially* about the optical centre by ``1 + z/H``. With ``z/H`` proportional
   to the lift, each output pixel ``p`` samples the source at
   ``c + (p - c) * (1 + gain * lift(p))``. The gain and optical centre were
   calibrated on the sample book spread, whose page edges (physically straight)
   follow that model to within 1-2 px.

If the lines cannot be detected (no laser still, or too few lines),
:func:`flatten` returns the image unchanged — a scan is never lost.
"""

from __future__ import annotations

import io
from typing import List, Optional

import cv2
import numpy as np
from PIL import Image

from czur.crop import detect_page_quad


# -- public API ----------------------------------------------------------------

# Scale of the measured correction. 1.0 is the calibrated, physically faithful
# amount.
DEFAULT_AGGRESSION = 1.0

# Perspective gain: a laser lift of ``l`` px magnifies the page content about
# the optical centre by ``1 + PERSPECTIVE_GAIN * l / width``. Resolution
# independent (lift and width scale together). Calibrated on the sample stills.
PERSPECTIVE_GAIN = 2.42

# Optical centre of the camera as fractions of the image width / height.
# Calibrated on the sample stills (the lens sits slightly above frame centre).
OPTICAL_CENTER = (0.5, 0.454)

# Number of laser lines the scanner projects.
MAX_LINES = 3

# The chord anchors stay this fraction of the image width inside the page edge,
# clear of the step the laser makes where the page lifts off the desk.
PAGE_EDGE_INSET = 0.012

# Smoothing of the correction (Gaussian sigma), as fractions of the image width
# along each laser line and of the image height across the lines. Large enough
# to remove trace noise; small enough to keep the curve of a book spine.
SMOOTH_X = 0.012
SMOOTH_Y = 0.04


def flatten(img, min_lines: int = 2, aggression: float = DEFAULT_AGGRESSION) -> Image.Image:
    """Straighten the page in *img* using its red laser lines.

    Returns a Pillow image (RGB, matching the input). If fewer than *min_lines*
    laser lines are detected, the image is returned unchanged.

    *aggression* scales the correction: 1.0 is the calibrated amount; values
    above 1.0 over-correct and values below 1.0 apply a gentler flatten. It is
    clamped to ``[0, 2]``.
    """
    src = _to_array(img)
    scale = flatten_scale(src, min_lines=min_lines, aggression=aggression)
    if scale is None:
        return _to_pil(src)
    return _to_pil(_warp(src, scale))


def flatten_scale(laser, min_lines: int = 2,
                  aggression: float = DEFAULT_AGGRESSION,
                  x_range: Optional[tuple] = None) -> Optional[np.ndarray]:
    """Per-pixel perspective magnification measured from the laser image *laser*.

    Returns a ``(h, w)`` float32 map (1.0 where the page is flat) at the laser
    image's resolution, or ``None`` if fewer than *min_lines* laser lines are
    detected. The map is dimensionless, so :func:`apply_scale` can resample it to
    a larger image of the same scene (the 12 MP still) without re-detecting.

    *x_range* is an optional ``(left, right)`` pair of fractions of the width
    that bound the clean paper. Anything raised outside it (finger cots, a hand
    holding one) lifts the laser lines far more than any page curl, and would be
    measured as page curvature and bend the whole page. With a range, the page
    outline and the stretch of each laser line that is measured are confined to
    it, so the cots and hand never enter the correction.
    """
    src = _to_array(laser)
    h, w = src.shape[:2]
    lines = detect_lines(src)
    if len(lines) < min_lines:
        return None
    if x_range is None:
        quad = detect_page_quad(src)
    else:
        x0 = int(round(max(0.0, min(1.0, x_range[0])) * w))
        x1 = int(round(max(0.0, min(1.0, x_range[1])) * w))
        if x1 - x0 < 0.2 * w:
            x0, x1 = 0, w
        quad = detect_page_quad(src[:, x0:x1])
        if quad is None:
            quad = np.array([[0, 0], [x1 - x0 - 1, 0], [x1 - x0 - 1, h - 1], [0, h - 1]])
        quad = quad + np.array([x0, 0])
    lift = -_displacement_field(lines, h, w, quad)
    gain = PERSPECTIVE_GAIN / w * max(0.0, min(2.0, float(aggression)))
    return (1.0 + gain * lift).astype(np.float32)


def apply_scale(img, scale: np.ndarray) -> Image.Image:
    """Flatten *img* with a *scale* map from :func:`flatten_scale`.

    *img* need not match the map's size (only its aspect ratio): the map is
    resized to *img* first, so a map measured on the small laser image flattens
    the full-resolution still.
    """
    src = _to_array(img)
    h, w = src.shape[:2]
    if scale.shape[:2] != (h, w):
        scale = cv2.resize(scale, (w, h), interpolation=cv2.INTER_CUBIC)
    return _to_pil(_warp(src, scale))


def flatten_bytes(data: bytes, min_lines: int = 2,
                  aggression: float = DEFAULT_AGGRESSION) -> bytes:
    """Flatten an in-memory image *data* (any Pillow format); returns JPEG bytes.

    Returns the original bytes unchanged when too few laser lines are found.
    """
    img = Image.open(io.BytesIO(data))
    out = flatten(img, min_lines=min_lines, aggression=aggression)
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


# -- line detection ------------------------------------------------------------

class LaserLine:
    """A single traced laser line: its centre ``y`` for each sampled ``x``.

    Attributes:
        xs (np.ndarray): integer x positions the line was traced at (ascending).
        ys (np.ndarray): centre y at each ``xs`` (same length as ``xs``).
        coef (np.ndarray): quadratic fit ``[a2, a1, a0]`` of y over x.
        mid_y (float): mean vertical position (used to order the lines).
    """

    def __init__(self, xs, ys):
        self.xs = np.asarray(xs)
        self.ys = np.asarray(ys, dtype=np.float64)
        self.coef = np.polyfit(self.xs, self.ys, 2)
        self.mid_y = float(np.mean(self.ys))

    def y_at(self, x) -> np.ndarray:
        """Centre y of this line at the given x position(s) (traced, not fitted)."""
        return np.interp(x, self.xs, self.ys)

    def chord_at(self, x, lo: Optional[float] = None, hi: Optional[float] = None) -> np.ndarray:
        """The ideal straight line through this line at ``x = lo`` and ``x = hi``.

        *lo* / *hi* default to the traced line's two ends. The line's ``y`` at
        each anchor is a median over a short neighbourhood, so a single noisy
        sample cannot tilt the chord.
        """
        lo = float(self.xs[0]) if lo is None else float(lo)
        hi = float(self.xs[-1]) if hi is None else float(hi)
        n = max(8.0, 0.02 * (hi - lo))
        yl = float(np.median(self.y_at(np.arange(lo, lo + n))))
        yr = float(np.median(self.y_at(np.arange(hi - n, hi))))
        xl, xr = lo + n / 2.0, hi - n / 2.0
        slope = (yr - yl) / max(xr - xl, 1e-6)
        return yl + slope * (np.asarray(x, dtype=np.float64) - xl)

    def page_span(self, quad: Optional[np.ndarray], inset: float = 0.0):
        """``(lo, hi)``: the x range where this line runs across the page *quad*.

        Points within *inset* px of the page edge are excluded (the line steps
        there where the page's thickness lifts it off the desk). Without a quad,
        or if the line barely crosses it, the whole traced span is returned.
        """
        full = (float(self.xs[0]), float(self.xs[-1]))
        if quad is None:
            return full
        poly = quad.reshape(-1, 1, 2).astype(np.float32)
        inside = [x for x, y in zip(self.xs[::4], self.ys[::4])
                  if cv2.pointPolygonTest(poly, (float(x), float(y)), True) >= inset]
        if len(inside) < 10 or inside[-1] - inside[0] < 0.25 * (full[1] - full[0]):
            return full
        return float(inside[0]), float(inside[-1])


def detect_lines(arr, min_frac_span: float = 0.4, max_lines: int = MAX_LINES) -> List[LaserLine]:
    """Detect the red laser lines in *arr* (RGB array).

    Returns a list of :class:`LaserLine`, sorted top-to-bottom, one per physical
    laser line found (typically three). Lines spanning less than
    *min_frac_span* of the image width are ignored.
    """
    arr = np.asarray(arr)
    h, w = arr.shape[:2]
    ridge = _laser_ridge(arr)
    if not np.any(ridge > 0):
        return []

    tracks = []
    for y0, x0 in _seeds(ridge):
        t = _track(ridge, x0, y0)
        if t is not None:
            tracks.append(t)
    tracks = [t for t in tracks if t[0][-1] - t[0][0] >= min_frac_span * w]
    tracks = _dedupe(tracks)
    tracks.sort(key=lambda t: -t[2])
    lines = [_finish(ridge, xs, ys) for xs, ys, _ in tracks[:max_lines]]
    lines.sort(key=lambda L: L.mid_y)
    return lines


def _laser_ridge(arr) -> np.ndarray:
    """Float map that is high on thin, horizontal, red streaks (the laser)."""
    a = arr.astype(np.int16)
    red = np.clip(a[:, :, 0] - a[:, :, 1], 0, 255).astype(np.float32)
    # Top-hat: remove anything at least ~15 px tall (red artwork, red desk glow).
    tall = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 15))
    ridge = red - cv2.morphologyEx(red, cv2.MORPH_OPEN, tall)
    # Favour horizontal continuity: the laser runs across, artwork strokes don't.
    ridge = cv2.blur(ridge, (21, 1))
    ridge = cv2.GaussianBlur(ridge, (1, 3), 0)
    # Suppress the weak response of text edges / sensor noise.
    ridge[ridge < 6.0] = 0.0
    return ridge


def _seeds(ridge, n_strips: int = 9, strip_w: int = 24, min_sep: int = 25) -> list:
    """Candidate ``(y, x)`` points on laser lines: profile peaks in vertical strips."""
    h, w = ridge.shape
    seeds = []
    for x0 in np.linspace(0.1 * w, 0.9 * w, n_strips).astype(int):
        prof = ridge[:, max(0, x0 - strip_w // 2):x0 + strip_w // 2].mean(axis=1)
        thr = max(6.0, 0.25 * float(prof.max()))
        order = np.argsort(prof)[::-1]
        picked = []
        for y in order:
            if prof[y] < thr or len(picked) >= 2 * MAX_LINES:
                break
            if all(abs(int(y) - p) >= min_sep for p in picked):
                picked.append(int(y))
        seeds.extend((y, int(x0)) for y in picked)
    return seeds


def _track(ridge, x0, y0, step: int = 4, win: int = 7, max_gap: int = 120):
    """Follow a laser line from seed ``(x0, y0)`` leftwards and rightwards.

    Returns ``(xs, ys, strength)`` (xs ascending) or ``None``.
    """
    h, w = ridge.shape
    found = {x0: float(y0)}
    for direction in (-1, 1):
        hist = [(x0, float(y0))]
        y = float(y0)
        x = x0
        gap = 0
        while True:
            x += direction * step
            if x < 0 or x >= w:
                break
            # Predict from the local slope over the last few accepted points.
            if len(hist) >= 3:
                (xa, ya), (xb, yb) = hist[-min(len(hist), 6)], hist[-1]
                slope = (yb - ya) / (xb - xa) if xb != xa else 0.0
                pred = yb + slope * (x - xb)
            else:
                pred = hist[-1][1]
            pred = min(max(pred, 0.0), h - 1.0)
            lo = max(0, int(round(pred)) - win - gap // (4 * step))
            hi = min(h, int(round(pred)) + win + gap // (4 * step) + 1)
            col = ridge[lo:hi, x]
            j = int(np.argmax(col)) if col.size else 0
            if col.size and col[j] > 0:
                y = float(lo + j)
                found[x] = y
                hist.append((x, y))
                gap = 0
            else:
                gap += step
                if gap > max_gap:
                    break
    if len(found) < 20:
        return None
    xs = np.array(sorted(found))
    ys = np.array([found[x] for x in xs])
    strength = float(sum(ridge[int(y), x] for x, y in zip(xs, ys)))
    return xs, ys, strength


def _dedupe(tracks, tol: float = 6.0) -> list:
    """Merge tracks that follow the same physical line (keep the strongest)."""
    tracks = sorted(tracks, key=lambda t: -t[2])
    kept = []
    for t in tracks:
        xs, ys, _ = t
        dup = False
        for k in kept:
            lo, hi = max(xs[0], k[0][0]), min(xs[-1], k[0][-1])
            if hi - lo < 40:
                continue
            common = np.arange(lo, hi + 1, 4)
            ya = np.interp(common, xs, ys)
            yb = np.interp(common, k[0], k[1])
            if float(np.median(np.abs(ya - yb))) < tol:
                dup = True
                break
        if not dup:
            kept.append(t)
    return kept


def _finish(ridge, xs, ys) -> LaserLine:
    """Refine a coarse track to a dense, subpixel, outlier-free laser line."""
    h, w = ridge.shape
    # Reject isolated jumps (a stray hit on artwork) with a running median.
    ys = _running_median(ys, 5)
    dense_x = np.arange(int(xs[0]), int(xs[-1]) + 1)
    dense_y = np.interp(dense_x, xs, ys)
    out_y = np.empty(len(dense_x))
    for i, (x, y) in enumerate(zip(dense_x, dense_y)):
        yi = int(round(y))
        lo, hi = max(0, yi - 3), min(h, yi + 4)
        col = ridge[lo:hi, x]
        s = float(col.sum())
        out_y[i] = (float(np.dot(np.arange(lo, hi), col)) / s) if s > 0 else y
    out_y = cv2.GaussianBlur(out_y.reshape(1, -1).astype(np.float32), (0, 0), 2.0).ravel()
    return LaserLine(dense_x.astype(np.int64), out_y.astype(np.float64))


def _running_median(v, k) -> np.ndarray:
    v = np.asarray(v, dtype=np.float64)
    if len(v) < k:
        return v
    pad = k // 2
    p = np.pad(v, pad, mode="edge")
    return np.array([np.median(p[i:i + k]) for i in range(len(v))])


# -- warp ----------------------------------------------------------------------

def _displacement_field(lines, h, w, quad: Optional[np.ndarray] = None,
                        step: int = 8) -> np.ndarray:
    """Laser displacement ``d(x, y)`` from the flat-page position, ``(h, w)`` float32.

    At each laser line the displacement is how far the line sits from its ideal
    straight chord across the page (*quad*); between lines it is interpolated
    in y, and outside the outermost lines it is held constant. Off the page
    (the desk) the displacement at the page edge is held, so the desk is simply
    carried along.

    The field is smoothed so the warp bends the page along gentle curves:
    along each line, a running median removes spikes (where the trace brushed
    against artwork or text) and a Gaussian removes the remaining pixel jitter;
    across lines, a Gaussian in y rounds off the corners that plain linear
    interpolation leaves at each laser row. Without this, measurement noise is
    copied straight into the warp and shows up as jagged page edges, margins
    and picture borders. Computed on a coarse column grid and resized, since
    it varies smoothly.
    """
    full = np.arange(w, dtype=np.float64)
    cols = np.arange(0, w + step, step, dtype=np.float64)
    cols[-1] = w - 1
    inset = PAGE_EDGE_INSET * w
    refs = []   # per line: chord y (output position) at each column
    disps = []  # per line: displacement at each column
    for L in lines:
        lo, hi = L.page_span(quad, inset)
        on_page = (L.xs >= lo) & (L.xs <= hi)
        xs = L.xs[on_page]
        # Beyond the page span, hold the edge displacement (np.interp clamps).
        d = np.interp(full, xs, L.ys[on_page] - L.chord_at(xs, lo, hi))
        d = _smooth_1d(d, SMOOTH_X * w)
        refs.append(L.chord_at(cols, lo, hi))
        disps.append(np.interp(cols, full, d))
    refs = np.array(refs)
    disps = np.array(disps)

    rows = np.arange(h, dtype=np.float64)
    grid = np.empty((h, len(cols)), dtype=np.float32)
    for j in range(len(cols)):
        order = np.argsort(refs[:, j])
        grid[:, j] = np.interp(rows, refs[order, j], disps[order, j])
    sigma_y = SMOOTH_Y * h
    grid = cv2.GaussianBlur(grid, (1, 2 * int(3 * sigma_y) + 1), sigmaX=0, sigmaY=sigma_y,
                            borderType=cv2.BORDER_REPLICATE)
    return cv2.resize(grid, (w, h), interpolation=cv2.INTER_CUBIC)


def _smooth_1d(v: np.ndarray, sigma: float) -> np.ndarray:
    """Spike-free, smooth version of the 1-D profile *v* (running median + Gaussian)."""
    k = max(3, int(sigma) | 1)
    if len(v) > k:
        padded = np.pad(v, k // 2, mode="edge")
        v = np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)
    ksize = 2 * int(3 * sigma) + 1
    out = cv2.GaussianBlur(v.reshape(1, -1).astype(np.float32), (ksize, 1), sigmaX=sigma,
                           borderType=cv2.BORDER_REPLICATE)
    return out.ravel().astype(np.float64)


def _warp(arr, scale) -> np.ndarray:
    """Remap *arr* so output pixel ``p`` reads source ``c + (p - c) * scale[p]``.

    ``c`` is the optical centre; *scale* is the per-pixel perspective
    magnification of the raised page (1.0 where the page is flat).
    """
    h, w = arr.shape[:2]
    cx, cy = OPTICAL_CENTER[0] * (w - 1), OPTICAL_CENTER[1] * (h - 1)
    xs, ys = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    scale = scale.astype(np.float32)
    map_x = cx + (xs - cx) * scale
    map_y = cy + (ys - cy) * scale
    return cv2.remap(arr, map_x, map_y,
                     interpolation=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


# -- conversions ---------------------------------------------------------------

def _to_array(img) -> np.ndarray:
    if isinstance(img, Image.Image):
        img = img.convert("RGB")
        return np.asarray(img)
    if isinstance(img, np.ndarray):
        return img
    raise TypeError("flatten: expected a Pillow image or ndarray")


def _to_pil(arr) -> Image.Image:
    if isinstance(arr, Image.Image):
        return arr
    return Image.fromarray(arr, mode="RGB")
