#!/usr/bin/env python3
"""
Verify macOS permissions required by mac-agent:
  1. Accessibility (reading buttons/popups, clicking Allow, pasting prompts)
  2. Screen Recording (capturing Gemini / Antigravity windows only)
"""

import argparse
import subprocess
import sys

from mac_control import (
    get_running_app,
    is_accessibility_trusted,
    is_screen_recording_granted,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check macOS permissions for mac-agent")
    parser.add_argument(
        "--open-settings",
        action="store_true",
        help="Open macOS Privacy settings panes if any permission is missing",
    )
    args = parser.parse_args()

    ax_ok = is_accessibility_trusted()
    sr_ok = is_screen_recording_granted()

    print("=== mac-agent Permission Check ===")
    print(f"  Accessibility    : {'OK' if ax_ok else 'MISSING (needed to read/click buttons & paste)'}")
    print(f"  Screen Recording : {'OK' if sr_ok else 'MISSING (needed to capture Gemini/Antigravity windows)'}")

    print("\n=== Target Apps ===")
    for app_name in ("Antigravity", "Gemini"):
        running = get_running_app(app_name) is not None
        print(f"  {app_name:<16} : {'Running' if running else 'Not running'}")

    if not ax_ok or not sr_ok:
        print("\nTo grant permissions on macOS:")
        print("  System Settings -> Privacy & Security -> Accessibility (enable Terminal / Antigravity / Python)")
        print("  System Settings -> Privacy & Security -> Screen & System Audio Recording")
        if args.open_settings:
            if not ax_ok:
                subprocess.run(
                    ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"]
                )
            if not sr_ok:
                subprocess.run(
                    ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"]
                )
        sys.exit(1)

    print("\nAll required macOS permissions are granted!")


if __name__ == "__main__":
    main()
