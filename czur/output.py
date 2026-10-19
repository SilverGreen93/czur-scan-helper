"""czur.output — write captured frames to disk.

Qt-free pure file I/O: usable from the GUI, from tests, and from any future
batch tooling.

Naming model (Phase 2): a *scan session* is one preview run. The GUI creates
one session directory (named from the time the session started, under the user
chosen base directory) and passes it to :func:`save` for every scan in that
session. Still files get simple names relative to the scan within the session:

    ``<base>_1.jpg``   main / full-resolution image (12 MP)
    ``<base>_1L.jpg``  laser image (smaller, the laser-line frame)

The two frames from one trigger are paired by JPEG size (the main image is the
larger one); the ``L`` suffix marks the laser image. See ``GUI_PLAN.md`` Phase 2
(step 8) and ``PROTOCOL.md`` §3 ("What comes back") for the frame roles.
"""

import io
import os
from datetime import datetime

from PIL import Image

DEFAULT_BASE = "scan"     # base filename: <base>_1.jpg, <base>_1L.jpg, ...
DEFAULT_WIDTH = 3         # zero-pad width of the scan number (3 -> scan_001)
DEFAULT_FORMAT = "jpg"    # format of the main image (laser image is always JPG)
DEFAULT_MODE = "color"    # color mode of the main image (laser image is always color)

# A frame with at least this many pixels (W*H) is the "main" image; anything
# smaller paired with it is the laser image. 4320x3240 (main) = ~14 Mpx,
# 1536x1152 (laser) = ~1.8 Mpx, so this threshold sits far between the two.
MAIN_MIN_PX = 4_000_000


def is_main_frame(frame):
    """True if *frame* is the main (full-resolution) image, not the laser one.

    A frame is "main" when it is large (>= :data:`MAIN_MIN_PX` pixels) or when
    it has no paired smaller frame (a lone still, e.g. a single pedal still).
    """
    wh = frame.size
    if wh is None:
        return True
    return wh[0] * wh[1] >= MAIN_MIN_PX


def new_session_dir(base_dir, base=None, when=None):
    """Create and return a fresh session directory under *base_dir*.

    The directory is named from the time the scan session started, e.g.
    ``scan_20261019_143000`` (default base "scan"). *base* overrides the
    directory-name base so the session folder matches the configured file
    prefix.
    """
    base = base or DEFAULT_BASE
    stamp = (when or datetime.now()).strftime("%Y%m%d_%H%M%S")
    outdir = os.path.join(base_dir, "%s_%s" % (base, stamp))
    os.makedirs(outdir, exist_ok=True)
    return outdir


def _next_number(outdir, base):
    """1 + the highest existing scan number in *outdir*.

    Scans in a session arrive in separate batches (one per trigger), so the
    counter must persist across :func:`save` calls. Deriving it from the files
    already on disk keeps each call independent and avoids overwriting earlier
    scans (``scan_1.jpg``, then ``scan_2.jpg``, …).
    """
    try:
        names = os.listdir(outdir)
    except OSError:
        return 1
    highest = 0
    prefix = "%s_" % base
    for name in names:
        if not name.startswith(prefix) or not name.endswith(".jpg"):
            continue
        stem = name[len(prefix):-4]          # e.g. "1", "2L", "007"
        # Read the whole numeric part (ignore a trailing "L"). Zero-padded
        # multi-digit numbers (e.g. "007") must be parsed in full.
        num = stem[:-1] if stem.endswith("L") else stem
        if num.isdigit():
            highest = max(highest, int(num))
    return highest + 1


def save(frames, outdir, base=None, width=DEFAULT_WIDTH, format=DEFAULT_FORMAT,
         mode=DEFAULT_MODE):
    """Write each frame as ``<base>_<n>.<ext>`` (main) / ``<base>_<n>L.jpg`` (laser).

    ``outdir`` is the session directory (already created — see
    :func:`new_session_dir`). ``n`` is the scan number within the session, so
    the *n*-th trigger produces ``<base>_<n>.<ext>`` and, if it carries a laser
    frame, ``<base>_<n>L.jpg``. The number continues from whatever is already
    in the session directory, so successive scans increment instead of
    overwriting (see :func:`_next_number`). ``width`` is the number of digits
    the scan number is zero-padded to (3 -> ``scan_001``). ``format`` is the
    file type of the **main** image (``jpg`` / ``png`` / ``tiff``); the laser
    image is always saved as JPEG (``L``). ``mode`` is the color mode applied
    to the **main** image (``color`` / ``grayscale`` / ``bw``); the laser image
    is always saved in color.

    Returns the list of paths written (in frame order).
    """
    os.makedirs(outdir, exist_ok=True)
    base = base or DEFAULT_BASE
    width = max(1, int(width))
    ext = (format or DEFAULT_FORMAT).lower().lstrip(".")
    mode = (mode or DEFAULT_MODE).lower()
    paths = []
    n = _next_number(outdir, base) - 1
    i = 0
    total = len(frames)
    while i < total:
        n += 1
        num = "%0*d" % (width, n)
        if (i + 1 < total
                and is_main_frame(frames[i]) != is_main_frame(frames[i + 1])):
            # A main + laser pair (one large, one small — order independent).
            if is_main_frame(frames[i]):
                main_f, laser_f = frames[i], frames[i + 1]
            else:
                main_f, laser_f = frames[i + 1], frames[i]
            main = os.path.join(outdir, "%s_%s.%s" % (base, num, ext))
            laser = os.path.join(outdir, "%s_%sL.jpg" % (base, num))
            _write(main_f, main, mode)
            _write(laser_f, laser, "color")
            paths.extend((main, laser))
            i += 2
        else:
            path = os.path.join(outdir, "%s_%s.%s" % (base, num, ext))
            _write(frames[i], path, mode)
            paths.append(path)
            i += 1
    return paths


def _write(frame, path, mode=DEFAULT_MODE):
    """Write *frame* to *path*, converting to the format implied by *path*'s
    extension and applying *mode* (``color`` / ``grayscale`` / ``bw``) to the
    image. JPEG + color passes the device's bytes through untouched; any
    grayscale conversion or PNG/TIFF format decodes the JPEG and re-encodes it
    with Pillow."""
    fmt = os.path.splitext(path)[1].lower().lstrip(".") or "jpg"
    pil_fmt = "JPEG" if fmt in ("jpg", "jpeg") else fmt.upper()
    if pil_fmt == "JPEG" and (mode or DEFAULT_MODE).lower() == DEFAULT_MODE:
        with open(path, "wb") as fh:
            fh.write(frame.data)
        return
    img = Image.open(io.BytesIO(frame.data))
    mode = (mode or DEFAULT_MODE).lower()
    if mode == "grayscale":
        img = img.convert("L")
    elif mode == "bw":
        img = img.convert("L").convert("1")
    img.save(path, format=pil_fmt)
