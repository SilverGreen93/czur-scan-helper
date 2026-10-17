"""CZUR Scan Helper.

Raw-USB driver for the CZUR Aura Pro book scanner, split so the USB
layer stays Qt-free and testable:

    czur.device    Scanner, Frame, protocol constants (no Qt, no printing)
    czur.worker    ScannerWorker (QThread): owns the device and pumps it
    czur.output    still-saving helpers

``czur.device`` imports no Qt at all; ``czur.worker`` requires PySide6.
"""

from .device import Frame, PID, Scanner, VID

__all__ = ["Frame", "Scanner", "PID", "VID"]
