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

import os
from datetime import datetime

DEFAULT_BASE = "scan"     # base filename: <base>_1.jpg, <base>_1L.jpg, ...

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


def save(frames, outdir, base=None):
    """Write each frame as ``<base>_<n>.jpg`` (main) / ``<base>_<n>L.jpg`` (laser).

    ``outdir`` is the session directory (already created — see
    :func:`new_session_dir`). ``n`` is the scan number within the session, so
    the *n*-th trigger produces ``<base>_<n>.jpg`` and, if it carries a laser
    frame, ``<base>_<n>L.jpg``.

    Returns the list of paths written (in frame order).
    """
    os.makedirs(outdir, exist_ok=True)
    base = base or DEFAULT_BASE
    paths = []
    n = 0
    i = 0
    total = len(frames)
    while i < total:
        n += 1
        if (i + 1 < total
                and is_main_frame(frames[i]) != is_main_frame(frames[i + 1])):
            # A main + laser pair (one large, one small — order independent).
            if is_main_frame(frames[i]):
                main_f, laser_f = frames[i], frames[i + 1]
            else:
                main_f, laser_f = frames[i + 1], frames[i]
            main = os.path.join(outdir, "%s_%d.jpg" % (base, n))
            laser = os.path.join(outdir, "%s_%dL.jpg" % (base, n))
            _write(main_f, main)
            _write(laser_f, laser)
            paths.extend((main, laser))
            i += 2
        else:
            path = os.path.join(outdir, "%s_%d.jpg" % (base, n))
            _write(frames[i], path)
            paths.append(path)
            i += 1
    return paths


def _write(frame, path):
    with open(path, "wb") as fh:
        fh.write(frame.data)
