"""Quest APK Renamer."""

import sys
from pathlib import Path

__version__ = "1.6.1"

if getattr(sys, "frozen", False):
    _preview = Path(__file__).with_name("preview-version.txt")
    if _preview.is_file():
        _tag = _preview.read_text(encoding="ascii").strip()
        if _tag.startswith(__version__ + "-"):
            __version__ = _tag
