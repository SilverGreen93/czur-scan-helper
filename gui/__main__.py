"""``python3 -m gui`` — how the packaged app starts.

The Linux packages install the two packages under ``/usr/share`` and start the
window with ``python3 -m gui``; a bare script file is not importable there, so
the startup lives in the package. ``main.py`` stays a shim over this for
``python main.py`` in a checkout and as the PyInstaller entry point.
"""

from __future__ import annotations

import sys

from PyQt6.QtWidgets import QApplication

from .main_window import MainWindow, app_icon


def main(argv: list | None = None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("CZUR Scan Helper")
    # App-level so a top-level window that is not parented to the main one still
    # wears the icon: a dialog parented to the main window already inherits that
    # window's icon, a parentless one only picks the icon up from the app.
    app.setWindowIcon(app_icon())
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
