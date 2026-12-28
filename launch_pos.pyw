"""Windowless auto-launcher for Buffet POS Desktop application."""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
os.chdir(PROJECT_DIR)
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from main_pos import BuffetPOSApp  # noqa: E402

if __name__ == "__main__":
    BuffetPOSApp().run()
