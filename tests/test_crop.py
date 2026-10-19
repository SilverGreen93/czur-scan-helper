"""tests.test_crop — validate the auto-crop page detector on sample scans.

Run directly (like the other smoke tests) against the three reference images in
``tests/crop_test_*.jpg`` (a white page on a desk at different rotations /
backgrounds). Verifies:

* a page quad is detected in every sample (it is a real page, so it must be);
* the detected quad is a sane, near-rectangular page (not the whole frame, not
  a sliver);
* the perspective warp produces a clean, non-empty image at the page's aspect
  ratio and that it is smaller than the original (desk margin removed);
* a no-page fallback returns the image unchanged.

Usage::

    python tests/test_crop.py          # prints PASS/FAIL per image
"""

from __future__ import annotations

import io
import os
import sys

import numpy as np
from PIL import Image

# Allow running as ``python tests/test_crop.py`` from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from czur.crop import crop_bytes, crop_image, detect_page_quad, perspective_warp

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = [
    os.path.join(HERE, "crop_test_1.jpg"),
    os.path.join(HERE, "crop_test_2.jpg"),
    os.path.join(HERE, "crop_test_3.jpg"),
    os.path.join(HERE, "crop_test_4.jpg"),
]


def _quad_area(quad) -> float:
    """Shoelace area of the quad (sanity: it must be a real page, not a sliver)."""
    x = quad[:, 0].astype(float)
    y = quad[:, 1].astype(float)
    return 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _quad_overlay(img, quad):
    """Draw the detected page quad on a copy of *img* (green outline, red corners)."""
    import cv2
    arr = np.array(img)
    pts = quad.reshape(-1, 1, 2)
    cv2.polylines(arr, [pts], isClosed=True, color=(0, 255, 0), thickness=6)
    for p in quad:
        cv2.circle(arr, tuple(int(v) for v in p), 10, (0, 0, 255), -1)
    return Image.fromarray(arr)


def _check(name, path, outdir=None):
    img = Image.open(path).convert("RGB")
    w, h = img.size
    full = w * h

    quad = detect_page_quad(img)
    assert quad is not None, "%s: no page detected" % name
    assert quad.shape == (4, 2), "%s: quad has wrong shape %s" % (name, quad.shape)
    assert np.all(quad >= 0), "%s: quad has a negative corner" % name

    area = _quad_area(quad)
    # The page must be a substantial fraction of the frame (a real sheet) but
    # not be the entire frame (then we would have cropped nothing).
    frac = area / full
    assert 0.05 <= frac <= 0.98, (
        "%s: page area fraction %.3f is implausible (not a page?)" % (name, frac)
    )

    # Corners must be *inside* the image.
    assert quad[:, 0].max() < w and quad[:, 1].max() < h, "%s: corner out of bounds" % name

    # The warp must yield a clean, smaller-than-original image. The crop's
    # bounding box (its extent) must be smaller than the full frame on at
    # least one axis — that is the desk margin being removed. (For a rotated
    # page the warped area can exceed the page's shoelace area, so compare the
    # crop's bounding box, not the page area.)
    cropped = crop_image(img)
    assert cropped is not None, "%s: crop_image returned None" % name
    cw, ch = cropped.size
    assert cw >= 2 and ch >= 2, "%s: cropped image is empty" % name
    bbox_w = int(quad[:, 0].max() - quad[:, 0].min()) + 1
    bbox_h = int(quad[:, 1].max() - quad[:, 1].min()) + 1
    assert (cw <= bbox_w + 2 and ch <= bbox_h + 2) or (cw * ch) < full, (
        "%s: crop did not remove the desk margin (crop %dx%d vs frame %dx%d)"
        % (name, cw, ch, w, h)
    )
    # Aspect ratio of the crop should be reasonable (not degenerate).
    ar = max(cw, ch) / max(1, min(cw, ch))
    assert 0.3 <= ar <= 3.0, "%s: cropped aspect ratio %.2f is degenerate" % (name, ar)

    # The in-memory crop_bytes path must also work (this is what live scans use).
    with open(path, "rb") as fh:
        data = fh.read()
    out = crop_bytes(data)
    pil = Image.open(io.BytesIO(out))
    assert pil.size[0] >= 2 and pil.size[1] >= 2, "%s: crop_bytes produced empty image" % name

    print("ok  %-16s page=%4.1f%%  crop=%dx%d (from %dx%d)"
          % (name, 100 * frac, cw, ch, w, h))

    # Optionally write the actual result files so you can open and judge them.
    if outdir:
        base = os.path.splitext(name)[0]
        img.save(os.path.join(outdir, base + "_before.jpg"), quality=92)
        cropped.save(os.path.join(outdir, base + "_after.jpg"), quality=92)
        _quad_overlay(img, quad).save(os.path.join(outdir, base + "_detected.jpg"), quality=92)
        print("      wrote %s_before.jpg / %s_after.jpg / %s_detected.jpg" % (base, base, base))


def _check_no_page():
    """A blank, uniform frame has no page: the detector must return None and the
    image must pass through unchanged (never lost)."""
    blank = Image.new("RGB", (200, 150), (60, 60, 60))
    assert detect_page_quad(blank) is None, "uniform frame should not report a page"
    out = crop_image(blank)
    assert out.size == (200, 150), "no-page image must pass through unchanged"
    print("ok  no-page fallback  (blank frame passes through unchanged)")


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Validate the auto-crop page detector.")
    ap.add_argument("--save", metavar="DIR",
                    help="also write before/after/detected result images into DIR")
    args = ap.parse_args()
    outdir = args.save
    if outdir:
        os.makedirs(outdir, exist_ok=True)
    for path in SAMPLES:
        assert os.path.exists(path), "missing sample: %s" % path
        _check(os.path.basename(path), path, outdir)
    _check_no_page()
    print("PASS test_crop")


if __name__ == "__main__":
    main()
