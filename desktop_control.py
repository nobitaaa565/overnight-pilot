#!/usr/bin/env python3
"""
Cross-Platform Desktop Control Router (desktop_control.py)
Automatically loads mac_control on macOS and win_control on Windows.
"""

import subprocess
import sys

if sys.platform == "win32":
    from win_control import *  # noqa: F401, F403
else:
    from mac_control import *  # noqa: F401, F403

    def prevent_sleep():
        return subprocess.Popen(["caffeinate", "-d"])

    def allow_sleep(handle=None) -> None:
        if handle is not None:
            try:
                handle.terminate()
            except Exception:
                pass

    def sleep_machine() -> None:
        subprocess.Popen(["pmset", "sleepnow"])
