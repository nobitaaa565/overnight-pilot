#!/usr/bin/env python3
"""
Cross-Platform HUD Router (hud_router.py)
Loads native macOS AppKit NSPanel (hud.py) on macOS and pywebview Edge WebView2 (win_hud.py) on Windows.
"""

import sys

if sys.platform == "win32":
    import win_hud as _impl
else:
    import hud as _impl

HUDState = _impl.HUDState
run_hud = _impl.run_hud


def set_hud_html(path) -> None:
    _impl.HUD_HTML = path
