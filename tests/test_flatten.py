"""tests.test_flatten — validate the laser-line flatten algorithm on real stills.

Run directly (like the other smoke tests) against the four reference laser
stills in ``tests/flatten_test_*.jpg``. Each image has three red laser lines
projected across the page; where the page is raised the lines bend, and the
flattener uses that bend to undo the page's perspective distortion.

Verifies:

* the three laser lines are detected in every sample;
* flattening straightens the page itself, measured on its top and bottom
  edges (physically straight lines of the paper): the edge bend must never
  grow, and a visibly bent page (> 8 px) must at least be halved. The laser
  lines are *not* expected to become straight — the laser arrives at a steep
  angle and moves much more than the page content does;
* the flatten keeps the image size and never drops the image;
* with an ``x_range`` (the clean paper between two finger cots) a raised cot or
  hand, which lifts the laser lines far above any page curl, does not bend the
  paper: the correction over the paper stays flat (it does not without a range).

Usage::

    python tests/test_flatten.py                        # prints PASS/FAIL per image
    python tests/test_flatten.py --save results_flatten # also writes before/after
"""

from __future__ import annotations

import io
import os
import sys

import cv2
import numpy as np
from PIL import Image

# Allow running as ``python tests/test_flatten.py`` from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from czur.crop import detect_page_quad
from czur.flatten import detect_lines, flatten, flatten_bytes, flatten_scale

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = [
    os.path.join(HERE, "flatten_test_1.jpg"),
    os.path.join(HERE, "flatten_test_2.jpg"),
    os.path.join(HERE, "flatten_test_3.jpg"),
    os.path.join(HERE, "flatten_test_4.jpg"),
]


def _edge_bends(arr, quad) -> list:
    """Bend (px) of the page's top and bottom edges: deviation from a straight line.

    Each edge is traced column by column as the outermost strong vertical
    brightness step (desk -> page going down for the top edge, page -> desk for
    the bottom) near the detected page quad. Only the columns with the clearest
    edge are used, isolated outliers are trimmed, and the residual from a
    straight-line fit is taken (95th percentile).
    """
    gray = cv2.GaussianBlur(cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY), (5, 5), 0).astype(np.float32)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=5)
    tl, tr, br, bl = quad.astype(float)
    xs = np.arange(int(max(tl[0], bl[0])) + 30, int(min(tr[0], br[0])) - 30, 4)
    out = []
    for (a, b), sign in (((tl, tr), 1.0), ((bl, br), -1.0)):
        ys, strength = [], []
        for x in xs:
            yc = a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])
            lo, hi = int(max(0, yc - 60)), int(min(gray.shape[0], yc + 60))
            col = sign * gy[lo:hi, x]
            # The edge is the *outermost* strong step (printed content inside
            # the page can have stronger steps than a dark-on-dark page edge).
            strong = np.where(col >= 0.4 * float(col.max()))[0]
            j = int(strong.min() if sign > 0 else strong.max())
            y = lo + j
            # Only trust columns where the paper just inside the edge is clearly
            # brighter than the desk just outside it (not dark-on-dark).
            inner = gray[y + 3:y + 9, x] if sign > 0 else gray[max(0, y - 8):y - 2, x]
            outer = gray[max(0, y - 8):y - 2, x] if sign > 0 else gray[y + 3:y + 9, x]
            contrast = float(inner.mean() - outer.mean()) if inner.size and outer.size else 0.0
            ys.append(y)
            strength.append(float(col[j]) if contrast >= 40.0 else 0.0)
        ys = np.array(ys, dtype=float)
        strength = np.array(strength)
        keep = (strength > 0) & (strength >= float(np.percentile(strength[strength > 0], 40)))
        assert keep.sum() >= 15, "too few measurable columns along the page edge"
        x, y = xs[keep].astype(float), ys[keep]
        for _ in range(5):
            resid = y - np.polyval(np.polyfit(x, y, 1), x)
            ok = np.abs(resid) <= max(4.0, 3.0 * float(np.median(np.abs(resid))))
            if ok.all() or ok.sum() < 10:
                break
            x, y = x[ok], y[ok]
        resid = y - np.polyval(np.polyfit(x, y, 1), x)
        out.append(float(np.percentile(np.abs(resid), 95)))
    return out


def _check(name, path, outdir=None):
    img = Image.open(path).convert("RGB")
    w, h = img.size
    arr = np.array(img)

    # The laser lines must be detected (these are real laser stills).
    lines = detect_lines(arr)
    assert len(lines) == 3, "%s: expected 3 laser lines, found %d" % (name, len(lines))
    for L in lines:
        assert L.xs[-1] - L.xs[0] >= 0.5 * w, "%s: laser line traced over too short a span" % name

    quad = detect_page_quad(arr)
    assert quad is not None, "%s: no page detected" % name

    flat = flatten(img)
    assert flat.size == (w, h), "%s: flatten changed the image size" % name

    before = _edge_bends(arr, quad)
    after = _edge_bends(np.array(flat), quad)
    for side, b, a in zip(("top", "bottom"), before, after):
        assert a <= b + 1.5, (
            "%s: %s edge got more bent (before %.1f, after %.1f px)" % (name, side, b, a))
        if b > 8.0:
            assert a <= 0.5 * b, (
                "%s: %s edge not flattened enough (before %.1f, after %.1f px)"
                % (name, side, b, a))
    print("ok  %-18s lines=%d  edge bend top %.1f -> %.1f px, bottom %.1f -> %.1f px"
          % (name, len(lines), before[0], after[0], before[1], after[1]))

    # Optionally write the actual result files so you can open and judge them.
    if outdir:
        base = os.path.splitext(name)[0]
        img.save(os.path.join(outdir, base + "_before.jpg"), quality=92)
        flat.save(os.path.join(outdir, base + "_after.jpg"), quality=92)
        print("      wrote %s_before.jpg / %s_after.jpg" % (base, base))

    # The in-memory path (what live scans use) must also work.
    with open(path, "rb") as fh:
        data = fh.read()
    out = flatten_bytes(data)
    pil = Image.open(io.BytesIO(out))
    assert pil.size == (w, h), "%s: flatten_bytes changed the image size" % name


def _check_no_lines():
    """A frame without laser lines must pass through unchanged."""
    blank = Image.new("RGB", (320, 240), (200, 200, 200))
    out = flatten(blank)
    assert out.size == blank.size and np.array_equal(np.array(out), np.array(blank)), (
        "no-laser image must pass through unchanged")
    print("ok  no-laser fallback  (frame passes through unchanged)")


def _synthetic_laser(lift=0, lift_x=(100, 360), ramp=40, w=1536, h=1152):
    """A flat page on a dark desk with three red laser lines; the lines are
    raised by *lift* px over *lift_x* (a finger cot and hand on the left)."""
    img = np.full((h, w, 3), 28, np.uint8)
    img[150:1000, 200:1350] = (225, 222, 215)
    noise = np.random.RandomState(1).randint(-6, 7, img.shape)
    img = np.clip(img.astype(int) + noise, 0, 255).astype(np.uint8)
    for y0 in (350, 600, 850):
        for x in range(100, 1451):
            t = 0.0
            if lift_x[0] <= x <= lift_x[1]:
                t = 1.0
            elif lift_x[1] < x < lift_x[1] + ramp:
                t = 1.0 - (x - lift_x[1]) / float(ramp)
            y = int(round(y0 - lift * t))
            img[y - 1:y + 2, x] = (255, 20, 20)
    return img


def _check_cot_lift():
    """A raised cot must not bend the paper once flatten is told where the paper is."""
    w = 1536
    paper = slice(int(0.36 * w), int(0.88 * w))          # clear of the cot region
    flat = flatten_scale(_synthetic_laser(0))
    assert flat is not None and abs(flat[:, paper] - 1.0).max() < 1e-3, "flat frame must not be corrected"
    lifted = _synthetic_laser(40)
    plain = flatten_scale(lifted)
    ranged = flatten_scale(lifted, x_range=(0.30, 1.0))
    bent = float(abs(plain[:, paper] - 1.0).max())
    kept = float(abs(ranged[:, paper] - 1.0).max())
    assert bent > 0.02, "test setup: the lift should distort the paper without a range (%.4f)" % bent
    assert kept < 0.003, "x_range must keep the cot lift out of the correction (%.4f)" % kept
    print("ok  cot lift of 40 px: paper distortion %.1f%% without a range, %.2f%% with" % (100 * bent, 100 * kept))


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Validate the laser-line flatten algorithm.")
    ap.add_argument("--save", metavar="DIR",
                    help="also write before/after result images into DIR")
    args = ap.parse_args()
    outdir = args.save
    if outdir:
        os.makedirs(outdir, exist_ok=True)
    for path in SAMPLES:
        assert os.path.exists(path), "missing sample: %s" % path
        _check(os.path.basename(path), path, outdir)
    _check_no_lines()
    _check_cot_lift()
    print("PASS test_flatten")


if __name__ == "__main__":
    main()
