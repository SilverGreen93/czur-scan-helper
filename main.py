#!/usr/bin/env python3
"""
main.py — CZUR Scan Helper, GUI entry point.

    python3 main.py

A shim over :mod:`gui.__main__`, which is where the startup really lives (the
Linux packages and the installed console entry point call that, not this file).
Kept as the PyInstaller entry point so ``python main.py`` keeps working.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gui.__main__ import main            # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
