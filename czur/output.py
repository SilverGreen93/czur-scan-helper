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

from . import cots as _cots
from . import crop as _crop
from . import flatten as _flatten

DEFAULT_BASE = "scan"     # base filename: <base>_1.jpg, <base>_1L.jpg, ...
DEFAULT_WIDTH = 3         # zero-pad width of the scan number (3 -> scan_001)
DEFAULT_FORMAT = "jpg"    # format of the main image (the laser image is dropped after flattening)
DEFAULT_MODE = "color"    # color mode of the main image (laser image is always color)
DEFAULT_FLATTEN = False   # flatten the page using the laser image
DEFAULT_CROP = True       # auto-crop the page (detect the sheet, drop the desk margin)
DEFAULT_COTS = False      # trim off the finger cots holding a book open
DEFAULT_DPI = 240         # resolution metadata written into the main image
DEFAULT_DEBUG = False     # keep the original capture + original laser image on disk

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
        stem, ext = os.path.splitext(name[len(prefix):])   # e.g. "1", "2L", "007"
        if not name.startswith(prefix) or ext.lower() not in (".jpg", ".png", ".tif", ".tiff"):
            continue
        # Read the whole numeric part (ignore a trailing "L"). Zero-padded
        # multi-digit numbers (e.g. "007") must be parsed in full.
        num = stem[:-1] if stem.endswith("L") else stem
        if num.isdigit():
            highest = max(highest, int(num))
    return highest + 1


def save(frames, outdir, base=None, width=DEFAULT_WIDTH, format=DEFAULT_FORMAT,
         mode=DEFAULT_MODE, crop=DEFAULT_CROP, dpi=DEFAULT_DPI, flatten=False,
         split=False, cots=DEFAULT_COTS, debug=DEFAULT_DEBUG):
    """Process each capture and write ``<base>_<n>.<ext>`` (the main image only).

    ``outdir`` is the session directory (already created — see
    :func:`new_session_dir`). ``n`` is the scan number within the session and
    continues from whatever is already in the directory, so successive scans
    increment instead of overwriting (see :func:`_next_number`). ``width`` is the
    number of digits the scan number is zero-padded to (3 -> ``scan_001``).

    Pipeline per capture (a main 12 MP still, usually paired with a small laser
    image — the pair is matched by size, order independent):

    1. If *flatten* is true and a laser image is present, the page curvature is
       measured on the laser image and applied to the 12 MP image (no
       re-detection on the large image). The laser image is then dropped. With
       *cots*, only the paper between the cots is measured (see below).
    2. If *cots* is true, the finger cots holding the book open are found by
       their printed markings and everything outside them (left of the left
       cot, right of the right cot) is cut away. This comes after flatten (which
       moves pixels sideways, so positions are measured on its result) and
       before everything else: the split then uses the centre between the cots
       instead of the frame centre, and the page detector never sees the cots.
    3. If *split* is true, the (flattened, trimmed) image is cut down its
       vertical centre into a left and a right page, which are treated as
       separate scans from here on (each gets its own number: left first).
    4. If *crop* is true, the page is auto-detected on the 12 MP image (or on
       each half) and cropped.
    5. The color *mode* (``color`` / ``grayscale`` / ``bw``) is applied and the
       result is written as *format* (``jpg`` / ``png`` / ``tiff``) with *dpi*
       metadata.

    Debug mode: when *debug* is true, the unprocessed originals are also kept on
    disk alongside the processed result — the original main capture as
    ``<base>_<n>_original.<ext>`` and the original laser image (if present) as
    ``<base>_<n>_laser.jpg``. These are written exactly as captured, before any
    flatten / crop / color processing, so they are useful for debugging the
    pipeline. They are not returned in the result list (the processed result is
    the one shown in the panel).

    A failing step is skipped (a scan is never lost). Returns the paths written
    (one per page, in capture order; two per main image when *split* is on).
    """
    os.makedirs(outdir, exist_ok=True)
    base = base or DEFAULT_BASE
    width = max(1, int(width))
    ext = (format or DEFAULT_FORMAT).lower().lstrip(".")
    mode = (mode or DEFAULT_MODE).lower()
    dpi = _norm_dpi(dpi)
    paths = []
    n = _next_number(outdir, base) - 1
    i = 0
    total = len(frames)
    while i < total:
        laser_f = None
        if (i + 1 < total
                and is_main_frame(frames[i]) != is_main_frame(frames[i + 1])):
            # A main + laser pair (one large, one small — order independent).
            if is_main_frame(frames[i]):
                main_f, laser_f = frames[i], frames[i + 1]
            else:
                main_f, laser_f = frames[i + 1], frames[i]
            i += 2
        else:
            main_f = frames[i]
            i += 1
        if not is_main_frame(main_f):
            continue            # a lone laser image: nothing to save
        pages = []
        for _ in range(2 if split else 1):
            n += 1
            pages.append(os.path.join(outdir, "%s_%0*d.%s" % (base, width, n, ext)))
        # Debug: keep the unprocessed originals alongside the processed result.
        # Written here (before _process) so they are exactly as captured.
        if debug:
            _keep_originals(main_f, laser_f, outdir, base, width, ext, pages[0])
        _process(main_f, laser_f, pages, mode, crop, dpi, flatten, cots)
        paths.extend(pages)
    return paths


def _keep_originals(main_f, laser_f, outdir, base, width, ext, first_page_path):
    """Write the unprocessed original capture + laser image next to the result.

    The main capture is saved verbatim as ``<base>_<n>_original.<ext>`` and the
    laser image (when present) as ``<base>_<n>_laser.jpg``. The scan number *n*
    is taken from *first_page_path* (the first page of this capture), so the
    originals line up with the processed result even when *split* produces two
    pages (both share the same original pair). Failures are swallowed — a debug
    artifact must never cause the scan itself to be lost.
    """
    try:
        num = os.path.basename(first_page_path)
        # Strip the extension, then the trailing digits to recover the number.
        stem = os.path.splitext(num)[0]
        digits = stem.rsplit("_", 1)[-1]
        if not digits.isdigit():
            return
        n = int(digits)
        pad = width
        # Original main capture (byte-for-byte, no processing).
        orig_main = os.path.join(outdir, "%s_%0*d_original.%s" % (base, pad, n, ext))
        with open(orig_main, "wb") as fh:
            fh.write(main_f.data)
        # Original laser image (always JPG, as captured).
        if laser_f is not None:
            orig_laser = os.path.join(outdir, "%s_%0*d_laser.jpg" % (base, pad, n))
            with open(orig_laser, "wb") as fh:
                fh.write(laser_f.data)
    except Exception:
        pass


def rotate_image(path, clockwise=True):
    """Rotate the image at *path* 90 degrees in place.

    *clockwise* selects the direction. The file is rewritten in its own format
    (JPG / PNG / TIFF) with its DPI metadata preserved, so the on-disk file and
    any viewer of it see the rotated result.
    """
    img = Image.open(path)
    img.load()
    # EXIF orientation is baked in so the rotation is what the file actually is.
    if img.mode not in ("L", "1"):
        exif = img.getexif()
        if exif:
            try:
                from PIL import ImageOps
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
    img = img.transpose(Image.Transpose.ROTATE_270) if clockwise else img.transpose(Image.Transpose.ROTATE_90)

    fmt = os.path.splitext(path)[1].lower().lstrip(".") or "jpg"
    pil_fmt = "JPEG" if fmt in ("jpg", "jpeg") else fmt.upper()
    # JPEG has no alpha channel: flatten P/L/1 modes into RGB before saving.
    if pil_fmt == "JPEG" and img.mode not in ("RGB",):
        img = img.convert("RGB")
    save_kwargs = {"format": pil_fmt}
    if pil_fmt == "JPEG":
        save_kwargs["quality"] = 95
    try:
        dpi = img.info.get("dpi")
        if dpi:
            save_kwargs["dpi"] = tuple(int(round(x)) for x in dpi)
    except (TypeError, ValueError):
        pass
    img.save(path, **save_kwargs)
    return path


def _norm_dpi(dpi):
    """Coerce *dpi* to a positive int, or ``None`` when not usable.

    ``None``/blank means "don't write resolution metadata"; a non-positive or
    non-numeric value falls back to the default.
    """
    if dpi in (None, ""):
        return None
    try:
        value = int(float(dpi))
    except (TypeError, ValueError):
        return DEFAULT_DPI
    return value if value > 0 else DEFAULT_DPI


def _process(main_f, laser_f, pages, mode=DEFAULT_MODE, crop=DEFAULT_CROP,
             dpi=None, flatten=False, cots=DEFAULT_COTS):
    """Run flatten -> cot trim -> split -> crop -> color conversion on *main_f* and write the
    result to *pages* (one path, or two — left, right — to split the image).

    *laser_f* (may be ``None``) is only used to measure the flatten and is never
    written. Flatten, cot-trim and crop failures are swallowed so the scan is never lost;
    a JPEG with nothing to do is passed through byte for byte.
    """
    split = len(pages) == 2
    fmt = os.path.splitext(pages[0])[1].lower().lstrip(".") or "jpg"
    pil_fmt = "JPEG" if fmt in ("jpg", "jpeg") else fmt.upper()
    mode = (mode or DEFAULT_MODE).lower()

    # Fast path: JPEG + color + nothing to process + no DPI metadata is a raw
    # byte pass-through, so we never touch Pillow or the detectors.
    do_flatten = bool(flatten and laser_f is not None)
    if (not split and not crop and not cots and not do_flatten and dpi is None and pil_fmt == "JPEG"
            and mode == DEFAULT_MODE):
        with open(pages[0], "wb") as fh:
            fh.write(main_f.data)
        return

    img = Image.open(io.BytesIO(main_f.data))
    img.load()
    if do_flatten:
        try:
            # With finger cots the clean paper lies between them: the laser lines
            # over a cot or the hand holding it are far above the page and must
            # not be measured as page curvature. Their position is read here, on
            # the unflattened frame; the trim itself happens after flattening.
            x_range = None
            if cots:
                left, right = _cots.find_cot_span(img)
                if left is not None or right is not None:
                    x_range = (0.0 if left is None else left / float(img.width),
                               1.0 if right is None else right / float(img.width))
            scale = _flatten.flatten_scale(Image.open(io.BytesIO(laser_f.data)), x_range=x_range)
            if scale is not None:
                img = _flatten.apply_scale(img, scale)
        except Exception:
            pass
    mid = img.width // 2
    if cots:
        try:
            img, mid = _cots.trim_cots_split(img)
        except Exception:
            pass
    if split:
        halves = [img.crop((0, 0, mid, img.height)),
                  img.crop((mid, 0, img.width, img.height))]
    else:
        halves = [img]
    for path, page in zip(pages, halves):
        _finish_page(page, path, pil_fmt, mode, crop, dpi)


def _finish_page(img, path, pil_fmt, mode, crop, dpi):
    """Crop, color-convert and write one page image."""
    if crop:
        try:
            img = _crop.crop_image(img)
        except Exception:
            pass
    if mode == "grayscale":
        img = img.convert("L")
    elif mode == "bw":
        img = img.convert("L").convert("1")
    if pil_fmt == "JPEG":
        img = img.convert("RGB") if img.mode in ("L", "1", "P") else img

    save_kwargs = {"format": pil_fmt}
    if pil_fmt == "JPEG":
        save_kwargs["quality"] = 95
    if dpi is not None:
        save_kwargs["dpi"] = (dpi, dpi)
    img.save(path, **save_kwargs)
