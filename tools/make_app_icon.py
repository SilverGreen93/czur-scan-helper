#!/usr/bin/env python
"""Build the launcher app icon from the scan glyph.

Takes the scan button's glyph (:func:`gui.main_window._make_scan_icon`) and
engraves it into a brushed-metal tile, then rasterises the result:

    assets/app_icon.png            master, transparent corners
    assets/app_icon.ico            16..256 px, for Windows / PyInstaller
    assets/icons/appicon-<px>.png  16 24 32 48 64 128 256 512, for macOS
                                   ``iconutil`` and the hicolor icon theme

The glyph itself is never redrawn here — it comes straight from the same
helper the scan button uses, so launcher icon and button cannot drift apart.
Everything else (tile, metal, bevel) is drawn here.

Every output is scaled off a 1024 px render rather than re-drawn at its own
size, which is what keeps the brushed grain from aliasing into moire. Below
32 px the glyph is boxed slightly larger inside the tile -- see SMALL_GLYPH_BOX
for why -- so there are two masters, and each slot takes the one it needs.

    python tools/make_app_icon.py [--size 1024] [--out assets]
"""

from __future__ import annotations

import argparse
import os
import random
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # headless-safe

from PyQt6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath
from PyQt6.QtGui import QPen, QPixmap, QRadialGradient
from PyQt6.QtWidgets import QApplication

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gui.main_window import _make_scan_icon              # noqa: E402

SEED = 20261214            # fixed: the brushed grain must render the same twice
PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

# Tile and glyph, as a share of the canvas. _make_scan_icon leaves a border of
# its own, so the box is larger than the glyph looks: its ink covers ~81% of it.
TILE_MARGIN = 0.039        # transparent border, keeps the bevel off the canvas edge
TILE_RADIUS = 0.22         # corner radius of the tile
GLYPH_BOX = 0.72           # glyph pixmap as a share of the tile side

# Below this the glyph is fighting the tile's own pixels: at 16 px the frame and
# the camera are only ~9 px wide and go to mush. Scaling the same glyph up
# inside the tile (no redesign, no redraw) gives it the pixels it needs, and it
# loses nothing because there is no room for breathing space to read at 16 px
# anyway. Measured: 0.72 wins from 48 px up, 0.82 wins at 32 px and below.
SMALL_PX = 32
SMALL_GLYPH_BOX = 0.82

INK = "#32383e"            # the engraved glyph
GROOVE_TOP = "#171B1F"     # shadow along the groove's upper edge
GROOVE_BOTTOM = "#FFFFFF"  # light on the groove's lower edge
GROOVE_LIGHT = 0.70        # how much of that light shows (see render())
ENGRAVE_OFFSET = 0.0035    # groove depth, as a share of the canvas

# The bevel strokes: (gradient stops, width as a share of 1024). Stops are
# (position, rgb, alpha), light ramp first so it sits under the shadow ramp.
BEVEL = (
    (((0.00, (255, 255, 255), 175), (0.30, (255, 255, 255), 55),
      (0.60, (255, 255, 255), 0), (1.00, (255, 255, 255), 0)), 3.0),
    (((0.00, (24, 28, 32), 0), (0.45, (24, 28, 32), 0),
      (0.78, (24, 28, 32), 70), (1.00, (24, 28, 32), 150)), 3.6),
)

# Vertical metal gradient: a bright top face easing into a darker lower face,
# with a little bounce light along the bottom edge. Deliberately stop-sparse —
# a crisp step here reads as two plates bolted together, not one machined one.
METAL = ((0.00, 0xEE, 0xF0, 0xF2), (0.16, 0xD8, 0xDC, 0xE0),
         (0.42, 0xC4, 0xC9, 0xCE), (0.58, 0xB6, 0xBC, 0xC2),
         (0.78, 0xA7, 0xAD, 0xB4), (0.94, 0x9A, 0xA0, 0xA7),
         (1.00, 0xAA, 0xB0, 0xB6))


def _rounded(tile: QRectF, inset: float = 0.0, radius: float = 0.0) -> QPainterPath:
    """The tile path, shrunk inward by *inset* (so strokes sit inside the edge)."""
    path = QPainterPath()
    side = tile.width() - 2 * inset
    path.addRoundedRect(QRectF(tile.x() + inset, tile.y() + inset, side, side),
                        max(0.0, radius - inset), max(0.0, radius - inset))
    return path


def _stroke_ramp(tile: QRectF, stops) -> QLinearGradient:
    """A vertical white/dark ramp for one bevel stroke."""
    ramp = QLinearGradient(tile.topLeft(), tile.bottomLeft())
    for stop, rgb, alpha in stops:
        ramp.setColorAt(stop, QColor(*rgb, alpha))
    return ramp


def _draw_tile(p: QPainter, tile: QRectF, radius: float, u: float):
    """The brushed-metal plate: base gradient, grain, sheen, bevel, rim."""
    p.setClipPath(_rounded(tile, 0.0, radius))

    base = QLinearGradient(tile.topLeft(), tile.bottomLeft())
    for stop, r, g, b in METAL:
        base.setColorAt(stop, QColor(r, g, b))
    p.fillRect(tile, base)

    # Brushed grain: horizontal hairlines, deterministic from SEED so two runs
    # produce identical pixels (the icon is checked in, diffs must be real).
    rng = random.Random(SEED)
    step = max(1.0, 5.0 * u)
    y = tile.top()
    while y < tile.bottom():
        if rng.random() < 0.55:
            light = rng.random() < 0.5
            alpha = rng.randint(6, 18) if light else rng.randint(3, 9)
            p.setPen(QPen(QColor(255, 255, 255, alpha) if light
                          else QColor(20, 24, 28, alpha), max(1.0, u)))
            p.drawLine(QPointF(tile.left(), y), QPointF(tile.right(), y))
        y += step

    # One specular sweep from the upper-left, plus a broad hotspot.
    sweep = QLinearGradient(tile.topLeft(), QPointF(tile.right(), tile.bottom()))
    for stop, alpha in ((0.00, 0), (0.30, 0), (0.45, 72), (0.58, 16), (0.74, 0), (1.00, 0)):
        sweep.setColorAt(stop, QColor(255, 255, 255, alpha))
    p.fillRect(tile, sweep)

    spot = QRadialGradient(QPointF(tile.left() + tile.width() * 0.30,
                                   tile.top() + tile.height() * 0.20),
                           tile.width() * 0.85)
    spot.setColorAt(0.0, QColor(255, 255, 255, 48))
    spot.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillRect(tile, spot)

    # Bevel: light along the top inside edge, shadow along the bottom, so the
    # plate reads as a solid object instead of a flat rounded rectangle.
    for stops, width in BEVEL:
        pen = QPen()              # PyQt6 has no QPen(QBrush); set it afterwards
        pen.setBrush(_stroke_ramp(tile, stops))
        pen.setWidthF(width * u)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(_rounded(tile, width * u * 0.5, radius))

    # Dark rim: keeps the silhouette readable on a light desktop wallpaper.
    rim = QPen(QColor(52, 58, 64, 115))
    rim.setWidthF(1.6 * u)
    p.setPen(rim)
    p.drawPath(_rounded(tile, 0.0, radius))


def render(master: int, glyph_box: float = GLYPH_BOX) -> QPixmap:
    """Draw one *master* px app icon: the scan glyph engraved in a metal tile."""
    pm = QPixmap(master, master)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    u = master / 1024.0
    margin = TILE_MARGIN * master
    side = master - 2 * margin
    tile = QRectF(margin, margin, side, side)

    _draw_tile(p, tile, side * TILE_RADIUS, u)

    # Engraving: a dark copy shifted up and a light copy shifted down peek out
    # from behind the main glyph, which is how a groove lit from above reads.
    box = round(side * glyph_box)
    cx = round(tile.center().x() - box / 2.0)
    cy = round(tile.center().y() - box / 2.0)
    off = max(1, round(master * ENGRAVE_OFFSET))
    for dy, color, opacity in ((-off, GROOVE_TOP, 1.0),
                               (off, GROOVE_BOTTOM, GROOVE_LIGHT),
                               (0, INK, 1.0)):
        p.setOpacity(opacity)
        p.drawPixmap(cx, cy + dy, _make_scan_icon(box, color).pixmap(box, box))
    p.setOpacity(1.0)
    p.end()
    return pm


def _png_bytes(pm: QPixmap) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    pm.save(buf, "PNG")
    return bytes(buf.data())


def _dib_bytes(pm: QPixmap) -> bytes:
    """32-bit BGRA DIB, bottom-up, with a zeroed AND mask, for small ICO slots."""
    if sys.byteorder != "little":
        raise RuntimeError("ICO DIB packing assumes a little-endian host")
    img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    size = img.width()
    # ARGB32 is stored B,G,R,A on little-endian hosts — already the ICO order.
    data = bytes(img.constBits().asarray(img.sizeInBytes()))
    stride = size * 4
    body = b"".join(data[y * stride:(y + 1) * stride]
                    for y in range(size - 1, -1, -1))
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    mask_row = (size + 31) // 32 * 4
    return header + body + b"\x00" * (mask_row * size)


class IconSet:
    """The master and its small-size sibling, scaled to any slot on demand.

    Two masters because the glyph is boxed larger below SMALL_PX (see the note
    there); each output size takes the master it was actually drawn for.
    """

    def __init__(self, master_px: int):
        self.master = render(master_px)
        self.small = render(master_px, SMALL_GLYPH_BOX)

    def pixmap(self, size: int) -> QPixmap:
        src = self.small if size <= SMALL_PX else self.master
        if size == src.width():
            return src
        return src.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)


def write_ico(path: str, icons: IconSet, sizes):
    """Pack *sizes*, scaled off *icons*, into a Windows .ico.

    Slots up to 48 px are stored as plain DIBs (the format every shell has ever
    read); the larger ones are PNG-compressed, which Vista and later accept and
    which keeps the file small.
    """
    frames = []
    for size in sizes:
        payload = _dib_bytes(icons.pixmap(size)) if size <= 48 \
            else _png_bytes(icons.pixmap(size))
        frames.append((size, payload))

    out = bytearray(struct.pack("<HHH", 0, 1, len(frames)))
    offset = 6 + 16 * len(frames)
    for size, payload in frames:
        wh = 0 if size >= 256 else size      # 0 is how ICO spells 256
        out += struct.pack("<BBBBHHII", wh, wh, 0, 0, 1, 32, len(payload), offset)
        offset += len(payload)
    for _, payload in frames:
        out += payload
    with open(path, "wb") as fh:
        fh.write(bytes(out))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--size", type=int, default=1024, help="master size (default 1024)")
    ap.add_argument("--out", default=os.path.join(ROOT, "assets"), help="output directory")
    args = ap.parse_args(argv)

    app = QApplication([])          # noqa: F841 - QPixmap needs a QGuiApplication
    icons_dir = os.path.join(args.out, "icons")
    os.makedirs(icons_dir, exist_ok=True)

    icons = IconSet(args.size)
    paths = []

    png = os.path.join(args.out, "app_icon.png")
    icons.pixmap(args.size).save(png, "PNG")
    paths.append(png)

    for size in PNG_SIZES:
        if size == args.size:
            continue
        path = os.path.join(icons_dir, "appicon-%d.png" % size)
        icons.pixmap(size).save(path, "PNG")
        paths.append(path)

    ico = os.path.join(args.out, "app_icon.ico")
    write_ico(ico, icons, ICO_SIZES)
    paths.append(ico)

    for path in paths:
        try:                    # relpath raises across drives, e.g. --out C:\tmp
            shown = os.path.relpath(path, ROOT)
        except ValueError:
            shown = path
        print("%-34s %7.1f KB" % (shown.replace("\\", "/"),
                                 os.path.getsize(path) / 1024.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
