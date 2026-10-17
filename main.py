#!/usr/bin/env python3
"""
main.py — CZUR Scan Helper, GUI entry point.

    python3 main.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtWidgets import QApplication        # noqa: E402

from gui.main_window import MainWindow            # noqa: E402


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("CZUR Scan Helper")
    app.setOrganizationName("czur-scan-helper")   # QSettings scope (Phase 2)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
