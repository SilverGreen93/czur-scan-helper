"""tests.test_cots — validate the finger-cot detector and its place in the pipeline.

Run directly (like the other smoke tests) against ``tests/cots_test_1.jpg``: an
open book held by two yellow finger cots whose printed markings (white circles
on a black rectangle) sit on the page margins. Verifies:

* both cots are found and the cuts fall just inside them (the markings and the
  coloured cot tips are removed, the printed page is kept);
* the cots are still found and removed when the frame (and so the cots) is
  tilted, as when a cot is propped on a finger;
* with only one cot in view, the page split falls on the frame centre, not
  in the middle of what is left (which would cut a page in two);
* images without cots (the crop samples, a blank frame) report nothing and pass
  through unchanged;
* in ``output.save`` the trim happens before split and crop: the two split
  pages are about equally wide (the split lands on the gutter) and no cot
  colour is left in either.

Usage::

    python tests/test_cots.py          # prints PASS/FAIL per check
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile

import numpy as np
from PIL import Image

# Allow running as ``python tests/test_cots.py`` from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from czur.cots import find_cot_span, trim_cots, trim_cots_split
from czur.output import save

HERE = os.path.dirname(os.path.abspath(__file__))
BOOK = os.path.join(HERE, "cots_test_1.jpg")
NO_COTS = [os.path.join(HERE, "crop_test_%d.jpg" % i) for i in (1, 2, 3, 4)]


class _Frame:
    def __init__(self, data):
        self.data = data
        self.size = Image.open(io.BytesIO(data)).size


def _cot_pixels(img):
    """Count strongly saturated yellow-green pixels (the cot colour)."""
    hsv = np.asarray(img.convert("HSV")).astype(int)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    return int(np.count_nonzero((h > 35) & (h < 60) & (s > 150) & (v > 150)))


def _check_book():
    img = Image.open(BOOK).convert("RGB")
    w, h = img.size
    left, right = find_cot_span(img)
    assert left is not None and right is not None, "both cots must be found: %r" % ((left, right),)
    # Cots sit in the outer margins: cuts well inside the frame, symmetric about
    # the middle, and leave the page (about half the frame) intact.
    assert 0.2 * w < left < 0.35 * w, "left cut at %d (frame %d) is implausible" % (left, w)
    assert 0.65 * w < right < 0.8 * w, "right cut at %d (frame %d) is implausible" % (right, w)
    assert 0.4 * w < right - left < 0.6 * w, "kept width %d is implausible" % (right - left)
    assert abs((left + right) / 2.0 - w / 2.0) < 0.05 * w, "cuts not centred on the frame"

    trimmed = trim_cots(img)
    assert trimmed.size == (right - left, h), "trim size %s" % (trimmed.size,)
    assert _cot_pixels(img) > 2000, "test image should contain visible cots"
    assert _cot_pixels(trimmed) < 200, "cot colour left in the trim (%d px)" % _cot_pixels(trimmed)
    print("ok  book: cuts at %d and %d of %d, kept %d px" % (left, right, w, right - left))


def _check_tilted():
    img = Image.open(BOOK).convert("RGB")
    for angle in (-25, -15, 15, 25):
        tilted = img.rotate(angle, resample=Image.BILINEAR, fillcolor=(22, 22, 22))
        left, right = find_cot_span(tilted)
        assert left is not None and right is not None, "tilt %d: cots not both found %r" % (angle, (left, right))
        assert left < right, "tilt %d: cuts crossed %r" % (angle, (left, right))
        kept = trim_cots(tilted)
        assert _cot_pixels(kept) < 200, "tilt %d: cot colour left (%d px)" % (angle, _cot_pixels(kept))
    print("ok  tilted cots (+-15, +-25 deg) found and removed")


def _check_one_cot_split():
    img = Image.open(BOOK).convert("RGB")
    # Keep the left cot and the book, drop the right cot from the frame.
    one = img.crop((0, 0, int(0.7 * img.width), img.height))
    left, right = find_cot_span(one)
    assert left is not None and right is None, "expected only the left cot: %r" % ((left, right),)
    trimmed, mid = trim_cots_split(one)
    assert trimmed.width == one.width - left, "left cut not applied"
    assert mid == one.width // 2 - left, "split %d should be the frame centre %d shifted by the cut" % (
        mid, one.width // 2 - left)
    # With both cots the split is the middle between them instead.
    both, mid_both = trim_cots_split(img)
    assert mid_both == both.width // 2, "both cots: split should be the middle of the kept area"
    print("ok  one cot: split on the frame centre (%d of %d); both cots: on the middle" % (mid, trimmed.width))


def _check_no_cots():
    for path in NO_COTS:
        img = Image.open(path).convert("RGB")
        assert find_cot_span(img) == (None, None), "%s: false cot detection" % os.path.basename(path)
        assert trim_cots(img).size == img.size, "%s: image changed" % os.path.basename(path)
    blank = Image.new("RGB", (400, 300), (40, 40, 40))
    assert find_cot_span(blank) == (None, None), "blank frame: false cot detection"
    assert trim_cots(blank).size == blank.size
    print("ok  no false detections on %d page images + blank frame" % len(NO_COTS))


def _check_pipeline():
    with open(BOOK, "rb") as fh:
        data = fh.read()
    out = tempfile.mkdtemp(prefix="cots_test_")
    try:
        paths = save([_Frame(data)], out, cots=True, crop=True, split=True)
        assert len(paths) == 2, "split must give two pages"
        left, right = (Image.open(p).convert("RGB") for p in paths)
        assert abs(left.width - right.width) < 0.1 * max(left.width, right.width), (
            "pages not equally wide (%d vs %d): split not on the gutter" % (left.width, right.width))
        for name, page in (("left", left), ("right", right)):
            assert _cot_pixels(page) < 200, "%s page still shows a cot" % name
            assert page.height > 0.4 * page.width, "%s page crop is implausible %s" % (name, page.size)
        print("ok  pipeline cots+split+crop: pages %s and %s" % (left.size, right.size))

        # Cots off: the cots stay (the option really is optional).
        plain = save([_Frame(data)], os.path.join(out, "plain"), cots=False, crop=False)
        assert _cot_pixels(Image.open(plain[0]).convert("RGB")) > 2000, "cots must stay when the option is off"
        print("ok  option off leaves the image alone")
    finally:
        shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    _check_book()
    _check_tilted()
    _check_one_cot_split()
    _check_no_cots()
    _check_pipeline()
    print("PASS test_cots")
