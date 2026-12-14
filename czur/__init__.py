"""CZUR Scan Helper.

Raw-USB driver for the CZUR Aura Pro book scanner, split so the USB
layer stays Qt-free and testable:

    czur.device    Scanner, Frame, protocol constants (no Qt, no printing)
    czur.worker    ScannerWorker (QThread): owns the device and pumps it
    czur.output    still-saving helpers

``czur.device`` imports no Qt at all; ``czur.worker`` requires PyQt6.
"""

#: The one place the release number is written. ``pyproject.toml`` repeats it
#: (pip and the Linux packages read it from there) and ``build.py`` compares the
#: two before packaging, because every artifact name and the MSI are built from
#: it. Read as text, not imported, so building needs no USB/Qt installed.
__version__ = "1.0"

from .device import Frame, PID, Scanner, VID

__all__ = ["Frame", "Scanner", "PID", "VID", "__version__"]
