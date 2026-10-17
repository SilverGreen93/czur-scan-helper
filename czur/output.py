"""czur.output — write captured frames to disk.

Qt-free pure file I/O: usable from the GUI, from tests, and from any future
batch tooling.
"""

import os
from datetime import datetime


def save(frames, outdir, prefix=None):
    """Write each frame as a JPEG named ``<prefix>_<n>_<WxH>.jpg``.

    Returns the list of paths written (in frame order).
    """
    os.makedirs(outdir, exist_ok=True)
    prefix = prefix or datetime.now().strftime("scan_%Y%m%d_%H%M%S")
    paths = []
    for i, f in enumerate(frames, 1):
        wh = f.size
        dim = "%dx%d" % wh if wh else "unknown"
        path = os.path.join(outdir, "%s_%d_%s.jpg" % (prefix, i, dim))
        with open(path, "wb") as fh:
            fh.write(f.data)
        paths.append(path)
    return paths
