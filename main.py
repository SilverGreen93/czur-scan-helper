#!/usr/bin/env python3
"""
main.py — CZUR Scan Helper, GUI entry point.

    python3 main.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt6.QtWidgets import QApplication        # noqa: E402

from gui.main_window import MainWindow, app_icon   # noqa: E402


def main():
    app = QApplication(sys.argv)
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
