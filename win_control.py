#!/usr/bin/env python3
"""
Windows 10/11 Desktop Automation Driver (win_control.py)
Provides the same interface as mac_control.py using Windows UI Automation (pywinauto),
Win32 ctypes (sleep/wake/window focus), and pyautogui/pyperclip (zero paid APIs).
"""

import ctypes
import subprocess
import time
from pathlib import Path
from typing import Any

import pyperclip

try:
    import pyautogui
    pyautogui.FAILSAFE = False
except Exception:
    pyautogui = None

try:
    from pywinauto import Desktop
except Exception:
    Desktop = None

from safety import get_allowed_chrome_domains

_LAST_ELEMENTS: dict[str, dict[int, Any]] = {}


def is_accessibility_trusted() -> bool:
    return True


def _find_windows(app_name: str):
    if Desktop is None:
        return []
    needle = (app_name or "").strip().lower()
    if not needle:
        return []
    matches = []
    try:
        for w in Desktop(backend="uia").windows():
            try:
                title = (w.window_text() or "").strip()
                if not title:
                    continue
                if needle in title.lower():
                    matches.append(w)
            except Exception:
                continue
    except Exception:
        pass
    return matches


def get_running_app(app_name: str):
    wins = _find_windows(app_name)
    return wins[0] if wins else None


def get_frontmost_app() -> tuple[str, int]:
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
        pid = ctypes.c_ulong()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return buf.value or "Unknown", int(pid.value)
    except Exception:
        return "Unknown", 0


def switch_app(app_name: str, wait_sec: float = 0.6) -> bool:
    win = get_running_app(app_name)
    if win is None:
        return False
    try:
        if hasattr(win, "restore"):
            win.restore()
        win.set_focus()
        time.sleep(min(wait_sec, 0.35))
        return True
    except Exception:
        return False


def minimize_window(app_name: str) -> bool:
    win = get_running_app(app_name)
    if win is None:
        return False
    try:
        win.minimize()
        return True
    except Exception:
        return False


def list_app_windows(app_name: str) -> list[dict[str, Any]]:
    wins = _find_windows(app_name)
    out = []
    for idx, w in enumerate(wins):
        try:
            r = w.rectangle()
            bounds = [float(r.left), float(r.top), float(r.width()), float(r.height())]
            out.append({
                "ax_index": idx,
                "window_id": int(getattr(w, "handle", 0) or 0),
                "title": (w.window_text() or f"Window #{idx + 1}").strip(),
                "onscreen": bool(w.is_visible()),
                "bounds": bounds,
            })
        except Exception:
            continue
    return out


def focus_window(app_name: str, title_contains: str = "", ax_index: int | None = None) -> dict[str, Any]:
    wins = _find_windows(app_name)
    if not wins:
        return {"ok": False, "error": f"No windows found for {app_name}"}
    target = None
    needle = (title_contains or "").strip().lower()
    if needle in ("next", "other", "second", "2nd", "another"):
        fg_title, _ = get_frontmost_app()
        others = [w for w in wins if (w.window_text() or "") != fg_title]
        target = others[0] if others else (wins[1] if len(wins) > 1 else wins[0])
    elif needle:
        for w in wins:
            if needle in (w.window_text() or "").lower():
                target = w
                break
    elif ax_index is not None and 0 <= ax_index < len(wins):
        target = wins[ax_index]
    else:
        target = wins[0]
    if target is None:
        return {"ok": False, "error": f"No window matched '{title_contains or ax_index}'"}
    try:
        target.restore()
        target.set_focus()
        time.sleep(0.25)
        return {"ok": True, "app": app_name, "title": target.window_text()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def list_chrome_tabs(browser_app: str = "Google Chrome") -> list[dict[str, Any]]:
    wins = _find_windows("Chrome")
    tabs = []
    for w_idx, w in enumerate(wins, 1):
        try:
            for t_idx, ctrl in enumerate(w.descendants(control_type="TabItem"), 1):
                title = (ctrl.window_text() or "").strip()
                if title:
                    tabs.append({"window": w_idx, "tab": t_idx, "title": title, "url": title})
        except Exception:
            continue
    return tabs


def focus_chrome_tab(query: str, enforce_allowlist: bool = True, browser_app: str = "Google Chrome") -> dict[str, Any]:
    q = (query or "").strip().lower()
    allowed = get_allowed_chrome_domains()
    wins = _find_windows("Chrome")
    for w in wins:
        try:
            for ctrl in w.descendants(control_type="TabItem"):
                title = (ctrl.window_text() or "").strip()
                low = title.lower()
                if q in low:
                    if enforce_allowlist and not any(d.split(".")[0] in low or d in low for d in allowed):
                        return {"ok": False, "error": f"Safety guard: tab '{title[:60]}' not in allowed domains {allowed}"}
                    w.restore()
                    w.set_focus()
                    ctrl.click_input()
                    return {"ok": True, "title": title, "url": title}
        except Exception:
            continue
    return {"ok": False, "error": f"No Chrome tab matched '{query}'"}


def get_app_window_bounds(app_name: str) -> tuple[float, float, float, float] | None:
    win = get_running_app(app_name)
    if win is None:
        return None
    try:
        r = win.rectangle()
        return (float(r.left), float(r.top), float(r.width()), float(r.height()))
    except Exception:
        return None


def get_ui_snapshot(app_name: str, max_nodes: int = 1200, max_depth: int = 20) -> dict[str, Any]:
    win = get_running_app(app_name)
    if win is None:
        return {"app": app_name, "texts": [], "buttons": []}
    texts, buttons = [], []
    try:
        for idx, ctrl in enumerate(win.descendants()):
            if idx >= max_nodes:
                break
            try:
                ctype = ctrl.element_info.control_type or ""
                txt = (ctrl.window_text() or "").strip()
                if not txt:
                    continue
                if ctype == "Button":
                    buttons.append(txt)
                else:
                    texts.append(txt)
            except Exception:
                continue
    except Exception:
        pass
    return {"app": app_name, "texts": texts, "buttons": buttons}


def get_element_table(app_name: str, max_elements: int = 80) -> list[dict[str, Any]]:
    win = get_running_app(app_name)
    if win is None:
        return []
    table = []
    cache = {}
    try:
        for ctrl in win.descendants():
            if len(table) >= max_elements:
                break
            try:
                ctype = ctrl.element_info.control_type or ""
                if ctype not in ("Button", "MenuItem", "TabItem", "Edit", "Hyperlink", "ListItem", "TreeItem"):
                    continue
                label = (ctrl.window_text() or "").strip()
                if not label:
                    continue
                r = ctrl.rectangle()
                eid = len(table) + 1
                cache[eid] = ctrl
                table.append({
                    "id": eid,
                    "role": ctype,
                    "label": label[:80],
                    "x": round((r.left + r.right) / 2.0, 1),
                    "y": round((r.top + r.bottom) / 2.0, 1),
                })
            except Exception:
                continue
    except Exception:
        pass
    _LAST_ELEMENTS[app_name] = cache
    return table


def click_element_id(app_name: str, element_id: int) -> bool:
    ctrl = _LAST_ELEMENTS.get(app_name, {}).get(int(element_id))
    if ctrl is None:
        return False
    try:
        ctrl.click_input()
        return True
    except Exception:
        return False


def click_button(app_name: str, label: str, button_only: bool = True) -> bool:
    win = get_running_app(app_name)
    if win is None:
        return False
    needle = (label or "").strip().lower()
    try:
        for ctrl in reversed(win.descendants(control_type="Button") if button_only else win.descendants()):
            txt = (ctrl.window_text() or "").strip().lower()
            if needle and needle in txt:
                ctrl.click_input()
                return True
    except Exception:
        pass
    return False


def click_approval_button(app_name: str, label: str = "Allow") -> bool:
    switch_app(app_name, wait_sec=0.4)
    return click_button(app_name, label, button_only=True)


def focus_chat_input(app_name: str) -> bool:
    win = get_running_app(app_name)
    if win is None:
        return False
    switch_app(app_name, wait_sec=0.4)
    try:
        edits = win.descendants(control_type="Edit")
        if edits:
            edits[-1].click_input()
            return True
    except Exception:
        pass
    return False


def paste_and_send(app_name: str, text: str, press_enter: bool = True) -> bool:
    if not switch_app(app_name, wait_sec=0.4):
        return False
    focus_chat_input(app_name)
    pyperclip.copy(text)
    if pyautogui:
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.15)
        if press_enter:
            pyautogui.press("enter")
        return True
    return False


def press_shortcut(app_name: str, key: str, modifiers: list[str] | None = None) -> bool:
    switch_app(app_name, wait_sec=0.3)
    if not pyautogui:
        return False
    mods = [("ctrl" if m == "command" else m) for m in (modifiers or [])]
    pyautogui.hotkey(*mods, key)
    return True


def scroll_at(x: float, y: float, delta_y: int = -5) -> bool:
    if not pyautogui:
        return False
    pyautogui.moveTo(int(x), int(y))
    pyautogui.scroll(int(delta_y) * 120)
    return True


def capture_app_window(app_name: str, out_path: Path) -> bool:
    bounds = get_app_window_bounds(app_name)
    if not pyautogui or not bounds:
        return False
    x, y, w, h = [int(v) for v in bounds]
    img = pyautogui.screenshot(region=(max(0, x), max(0, y), max(10, w), max(10, h)))
    img.save(str(out_path))
    return out_path.exists()


def verify_send_started(app_name: str, sent_text: str, before_snapshot: dict | None = None) -> bool:
    time.sleep(0.4)
    snap = get_ui_snapshot(app_name, max_nodes=400)
    blob = " ".join(snap.get("texts", []))
    return (sent_text[:20] in blob) if sent_text else True


def save_frontmost_app():
    try:
        return ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        return None


def restore_frontmost_app(prev_hwnd, skip_if_name: str = "") -> bool:
    if not prev_hwnd:
        return False
    try:
        ctypes.windll.user32.SetForegroundWindow(prev_hwnd)
        return True
    except Exception:
        return False


# Cross-platform sleep/wake helpers (Windows Win32 API)
def prevent_sleep():
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_DISPLAY_REQUIRED = 0x00000002
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
    except Exception:
        pass
    return None


def allow_sleep(_handle=None) -> None:
    ES_CONTINUOUS = 0x80000000
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass


def sleep_machine() -> None:
    try:
        ctypes.windll.powrprof.SetSuspendState(False, True, False)
    except Exception:
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
