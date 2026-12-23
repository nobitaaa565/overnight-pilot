#!/usr/bin/env python3
"""
macOS Hands & Eyes Control Layer (mac_control.py)
Uses native AppKit, Quartz, Accessibility API (AXUIElement), and AppleScript:
  - Switch apps cleanly (Gemini / Antigravity)
  - Inspect Accessibility UI tree (buttons, alerts, text fields, status)
  - Click exact named buttons via AXPress (no fragile pixel guessing)
  - Paste English/Bengali Unicode prompts safely via clipboard (restores clipboard)
  - Capture ONLY the single target app window (never the entire desktop)
"""

import subprocess
import time
from pathlib import Path
from typing import Any

import AppKit
import ApplicationServices as AS
import Quartz
from PIL import Image


def is_accessibility_trusted() -> bool:
    return bool(AS.AXIsProcessTrusted())


def is_screen_recording_granted() -> bool:
    try:
        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def get_running_app(app_name: str):
    """
    Find the main GUI NSRunningApplication matching app_name (case-insensitive).
    Always prefers NSApplicationActivationPolicyRegular (0) so Electron/WebKit
    background helper processes are never selected by mistake.
    """
    target = app_name.strip().lower()
    ws = AppKit.NSWorkspace.sharedWorkspace()
    exact_regular = None
    partial_regular = None
    fallback = None
    for app in ws.runningApplications():
        name = (app.localizedName() or "").strip().lower()
        is_regular = app.activationPolicy() == AppKit.NSApplicationActivationPolicyRegular
        if name == target:
            if is_regular:
                exact_regular = app
                break
            if fallback is None:
                fallback = app
        elif target in name and "autofill" not in name and "helper" not in name:
            if is_regular and partial_regular is None:
                partial_regular = app
            elif fallback is None:
                fallback = app
    return exact_regular or partial_regular or fallback


def get_frontmost_app() -> tuple[str, str]:
    """Return (app_name, front_window_title) of the currently active macOS app."""
    ws = AppKit.NSWorkspace.sharedWorkspace()
    app = ws.frontmostApplication()
    if not app:
        return "", ""
    app_name = str(app.localizedName() or "")
    win_title = get_window_title(app_name)
    return app_name, win_title


def get_window_title(app_name: str) -> str:
    """Return the main/focused window title for app_name via Quartz window list."""
    app = get_running_app(app_name)
    if not app:
        return ""
    pid = app.processIdentifier()
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    for w in wins or []:
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer", 0) == 0:
            title = w.get("kCGWindowName") or ""
            if title:
                return str(title)
    return ""


def _press_window_menu_item(ax_app, title_needle: str) -> bool:
    """Click the exact window title inside the app's macOS Window menu (jumps Spaces & unminimizes!)."""
    needle = (title_needle or "").strip().lower()
    if not needle:
        return False
    mb = _ax_attr(ax_app, AS.kAXMenuBarAttribute)
    if mb is None:
        return False
    for item in (_ax_attr(mb, AS.kAXChildrenAttribute) or []):
        if str(_ax_attr(item, AS.kAXTitleAttribute) or "").strip() != "Window":
            continue
        sub = (_ax_attr(item, AS.kAXChildrenAttribute) or [None])[0]
        if sub is None:
            return False
        for mi in (_ax_attr(sub, AS.kAXChildrenAttribute) or []):
            mt = str(_ax_attr(mi, AS.kAXTitleAttribute) or "").strip()
            if mt and (needle == mt.lower() or needle in mt.lower() or mt.lower() in needle):
                AS.AXUIElementPerformAction(mi, AS.kAXPressAction)
                return True
    return False


def list_app_windows(app_name: str) -> list[dict[str, Any]]:
    """
    Enumerate ALL open windows of app_name across ALL macOS Spaces (including minimized/other Spaces)
    using Quartz + AX, skipping tiny phantom titlebar/overlay windows (<120px height).
    """
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return []
    pid = app.processIdentifier()
    cg_wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    ) or []

    results: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for w in cg_wins:
        if w.get("kCGWindowOwnerPID") != pid or w.get("kCGWindowLayer", 0) != 0:
            continue
        b = w.get("kCGWindowBounds") or {}
        h = float(b.get("Height", 0) or 0)
        wid = int(w.get("kCGWindowNumber") or 0)
        if h < 120 or not wid or wid in seen_ids:
            continue
        seen_ids.add(wid)
        title = str(w.get("kCGWindowName") or "").strip()
        results.append({
            "ax_index": len(results),
            "window_id": wid,
            "title": title or f"Window #{len(results) + 1}",
            "onscreen": bool(w.get("kCGWindowIsOnscreen")),
            "bounds": [
                round(float(b.get("X", 0)), 1),
                round(float(b.get("Y", 0)), 1),
                round(float(b.get("Width", 0)), 1),
                round(h, 1),
            ],
        })

    if results:
        return results

    # Fallback to AX windows if Quartz had no named layer-0 windows
    ax_app = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    for idx, win in enumerate(_ax_attr(ax_app, AS.kAXWindowsAttribute) or []):
        title = str(_ax_attr(win, AS.kAXTitleAttribute) or "").strip()
        results.append({
            "ax_index": idx,
            "window_id": 0,
            "title": title or f"Window #{idx + 1}",
            "onscreen": True,
            "bounds": None,
        })
    return results


def focus_window(app_name: str, title_contains: str = "", ax_index: int | None = None) -> dict[str, Any]:
    """
    Bring the EXACT window of app_name to front — works across ALL macOS Spaces & minimized windows!
    Uses macOS Window menu AXPress (jumps Spaces cleanly) + AXRaise/kAXMainAttribute fallback.
    Pass `title_contains='next'` or `'other'` to switch to the other/second window automatically.
    """
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return {"ok": False, "error": f"{app_name} not running or Accessibility denied"}

    wins = list_app_windows(app_name)
    if not wins:
        return {"ok": False, "error": f"No windows found for {app_name}"}

    target_entry: dict[str, Any] | None = None
    needle = (title_contains or "").strip().lower()
    if needle in ("next", "other", "second", "2nd", "another"):
        offscreen = [w for w in wins if not w.get("onscreen")]
        target_entry = offscreen[0] if offscreen else (wins[1] if len(wins) > 1 else wins[0])
    elif needle:
        for w in wins:
            if needle in w["title"].lower():
                target_entry = w
                break
    elif ax_index is not None and 0 <= ax_index < len(wins):
        target_entry = wins[ax_index]
    elif len(wins) > 1:
        offscreen = [w for w in wins if not w.get("onscreen")]
        target_entry = offscreen[0] if offscreen else wins[0]
    else:
        target_entry = wins[0]

    if target_entry is None:
        return {"ok": False, "error": f"No window matched '{title_contains or ax_index}'", "available": [w["title"] for w in wins]}

    matched_title = target_entry["title"]
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)

    switch_app(app_name, wait_sec=0.45)

    # 1. Best cross-Space & unminimize method: press the exact window in the app's Window menu
    switched = _press_window_menu_item(ax_app, matched_title)

    # 2. Also raise via AX if the window is on the current Space
    for win in (_ax_attr(ax_app, AS.kAXWindowsAttribute) or []):
        wt = str(_ax_attr(win, AS.kAXTitleAttribute) or "").strip()
        if wt and (wt.lower() == matched_title.lower() or matched_title.lower() in wt.lower()):
            AS.AXUIElementSetAttributeValue(win, AS.kAXMinimizedAttribute, False)
            AS.AXUIElementSetAttributeValue(win, AS.kAXMainAttribute, True)
            AS.AXUIElementPerformAction(win, AS.kAXRaiseAction)
            switched = True
            break

    time.sleep(0.25)
    return {"ok": switched, "app": app_name, "title": matched_title, "available": [w["title"] for w in wins]}


def _allowed_chrome_domains() -> tuple[str, ...]:
    try:
        from safety import get_allowed_chrome_domains
        return get_allowed_chrome_domains()
    except Exception:
        return ("aistudio.google.com", "gemini.google.com", "localhost", "127.0.0.1")


CHROME_ALLOWED_DOMAINS = _allowed_chrome_domains()


def list_chrome_tabs(browser_app: str = "Google Chrome") -> list[dict[str, Any]]:
    """List open Chrome windows & tabs via AppleScript (fast, <150ms, zero pixel guessing)."""
    script = f'''
    tell application "{browser_app}"
        if not running then return ""
        set out to ""
        set wIdx to 0
        repeat with w in windows
            set wIdx to wIdx + 1
            set tIdx to 0
            repeat with t in tabs of w
                set tIdx to tIdx + 1
                set out to out & wIdx & "\\t" & tIdx & "\\t" & (title of t) & "\\t" & (URL of t) & linefeed
            end repeat
        end repeat
        return out
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=6)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    tabs = []
    for line in res.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            tabs.append({
                "window_index": int(parts[0]),
                "tab_index": int(parts[1]),
                "title": parts[2].strip(),
                "url": parts[3].strip(),
            })
    return tabs


def focus_chrome_tab(query: str, browser_app: str = "Google Chrome", enforce_allowlist: bool = True) -> dict[str, Any]:
    """
    Switch directly to the Chrome window & tab matching `query` (URL or title substring, e.g. 'aistudio.google.com'
    or 'Google AI Studio'). Enforces safe domain allowlist by default so private tabs are never touched.
    """
    tabs = list_chrome_tabs(browser_app)
    if not tabs:
        return {"ok": False, "error": f"{browser_app} has no open tabs or is not running"}
    needle = (query or "").strip().lower()
    match = None
    for t in tabs:
        if needle in t["url"].lower() or needle in t["title"].lower():
            match = t
            break
    if not match:
        return {"ok": False, "error": f"No tab matched '{query}'", "open_tabs": [{"title": t["title"][:60], "url": t["url"][:80]} for t in tabs[:12]]}
    allowed_doms = _allowed_chrome_domains()
    if enforce_allowlist and not any(dom in match["url"].lower() for dom in allowed_doms):
        return {"ok": False, "error": f"Safety guard: domain '{match['url'][:60]}' is not in allowed browser domains {allowed_doms}"}

    script = f'''
    tell application "{browser_app}"
        activate
        set active tab index of window {match["window_index"]} to {match["tab_index"]}
        set index of window {match["window_index"]} to 1
    end tell
    '''
    subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=6)
    time.sleep(0.35)
    return {"ok": True, **match}


def switch_app(app_name: str, wait_sec: float = 1.2) -> bool:
    """
    Bring app_name to the foreground cleanly—automatically sliding across macOS
    Spaces / full-screen desktops and guaranteeing keyboard focus even when called
    from a background thread while the Dynamic Island HUD is open.
    """
    app = get_running_app(app_name)
    proc_name = str(app.localizedName()) if app and app.localizedName() else app_name

    # Force foreground via System Events (works reliably from any thread & resigns HUD focus)
    subprocess.run(
        [
            "osascript",
            "-e",
            f'tell application "System Events" to set frontmost of first process whose name is "{proc_name}" to true',
        ],
        capture_output=True,
        text=True,
    )
    if app:
        # Also unminimize any minimized window cleanly via `open -a`
        subprocess.run(["open", "-a", proc_name], capture_output=True, text=True)
        app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    else:
        # Launch the app if it isn't running yet
        subprocess.run(["open", "-a", app_name], capture_output=True, text=True)
        subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to activate'],
            capture_output=True,
            text=True,
        )

    # Wait for macOS Space slide animation & confirm frontmost
    deadline = time.time() + wait_sec
    target = app_name.strip().lower()
    while time.time() < deadline:
        front, _ = get_frontmost_app()
        if target in front.lower():
            time.sleep(0.35)
            return True
        time.sleep(0.12)
    return True


def _ax_attr(el, attr: str):
    err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
    return val if err == 0 else None


def get_ui_snapshot(app_name: str, max_nodes: int = 2500, max_depth: int = 28) -> dict[str, Any]:
    """
    Walk the Accessibility tree of app_name and return a compact summary:
      - app, window_title, accessible (bool)
      - buttons: list of visible button titles
      - texts: latest (bottom-of-chat) static/heading/dialog/read-only-textarea texts (up to 6000 chars each)
      - text_fields: count of editable text areas
    """
    app = get_running_app(app_name)
    if not app:
        return {"app": app_name, "running": False, "accessible": False, "buttons": [], "texts": []}

    if not is_accessibility_trusted():
        return {
            "app": app_name,
            "running": True,
            "accessible": False,
            "error": "Accessibility permission not granted",
            "buttons": [],
            "texts": [],
        }

    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    # Enable Accessibility tree on Electron / Chromium apps (Antigravity, Gemini)
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    AS.AXUIElementSetAttributeValue(ax_app, "AXEnhancedUserInterface", True)
    buttons: list[str] = []
    texts: list[str] = []
    text_fields = 0
    visited = 0

    def walk(node, depth: int) -> None:
        nonlocal visited, text_fields
        if visited >= max_nodes or depth > max_depth or node is None:
            return
        visited += 1

        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        title = str(_ax_attr(node, AS.kAXTitleAttribute) or "").strip()
        desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip()
        val = _ax_attr(node, AS.kAXValueAttribute)
        val_str = str(val).strip() if isinstance(val, str) else ""

        if role == "AXButton":
            label = title or desc
            if label and label not in buttons:
                buttons.append(label[:90])
        elif role in ("AXTextArea", "AXTextField", "AXComboBox"):
            text_fields += 1
            # Gemini renders full replies & markdown tables inside read-only AXTextArea nodes
            is_composer = any(k in desc.lower() for k in ("what’s next", "what's next", "ask gemini", "message"))
            if role == "AXTextArea" and not is_composer and len(val_str) > 3:
                chunk = val_str[:6000]
                if chunk not in texts:
                    texts.append(chunk)
        elif role in ("AXStaticText", "AXHeading", "AXSheet", "AXDialog"):
            txt = val_str or title or desc
            if txt and len(txt) > 2:
                chunk = txt[:6000]
                if chunk not in texts:
                    texts.append(chunk)

        children = _ax_attr(node, AS.kAXChildrenAttribute) or []
        for child in children:
            if visited >= max_nodes:
                break
            walk(child, depth + 1)

    focused_win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if focused_win is not None:
        walk(focused_win, 0)
    else:
        windows = _ax_attr(ax_app, AS.kAXWindowsAttribute) or []
        if windows:
            walk(windows[0], 0)

    # Keep both top/sidebar workspace buttons AND newest bottom-of-chat buttons
    if len(buttons) > 90:
        kept_buttons = buttons[:40] + [b for b in buttons[-50:] if b not in buttons[:40]]
    else:
        kept_buttons = buttons

    return {
        "app": str(app.localizedName() or app_name),
        "window_title": get_window_title(app_name),
        "running": True,
        "accessible": True,
        "buttons": kept_buttons,
        "texts": texts[-35:],
        "text_fields": text_fields,
    }


def _get_mouse_pos() -> tuple[float, float]:
    ev = Quartz.CGEventCreate(None)
    pt = Quartz.CGEventGetLocation(ev)
    return float(pt.x), float(pt.y)


def smooth_move_mouse(x: float, y: float, duration: float = 0.26, steps: int = 18) -> None:
    """Glide the real macOS mouse cursor smoothly along a cubic ease-out curve to (x, y)."""
    sx, sy = _get_mouse_pos()
    for i in range(1, steps + 1):
        u = i / steps
        ease = 1.0 - (1.0 - u) ** 3
        cx = sx + (x - sx) * ease
        cy = sy + (y - sy) * ease
        ev = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, Quartz.CGPointMake(cx, cy), Quartz.kCGMouseButtonLeft
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(duration / steps)


def _mouse_click(x: float, y: float, clicks: int = 1, right: bool = False) -> None:
    smooth_move_mouse(x, y)
    pt = Quartz.CGPointMake(x, y)
    btn = Quartz.kCGMouseButtonRight if right else Quartz.kCGMouseButtonLeft
    down_t = Quartz.kCGEventRightMouseDown if right else Quartz.kCGEventLeftMouseDown
    up_t = Quartz.kCGEventRightMouseUp if right else Quartz.kCGEventLeftMouseUp
    for c in range(1, clicks + 1):
        down = Quartz.CGEventCreateMouseEvent(None, down_t, pt, btn)
        up = Quartz.CGEventCreateMouseEvent(None, up_t, pt, btn)
        Quartz.CGEventSetIntegerValueField(down, Quartz.kCGMouseEventClickState, c)
        Quartz.CGEventSetIntegerValueField(up, Quartz.kCGMouseEventClickState, c)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
        time.sleep(0.035)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
        if c < clicks:
            time.sleep(0.06)


def scroll_at(x: float, y: float, direction: str = "down", amount: int = 8) -> None:
    """Smoothly move cursor to (x, y) and scroll up/down."""
    smooth_move_mouse(x, y, duration=0.18, steps=12)
    delta = -abs(amount) if direction.lower() == "down" else abs(amount)
    for _ in range(5):
        ev = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitLine, 1, int(delta)
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.045)


def drag_points(x1: float, y1: float, x2: float, y2: float, duration: float = 0.35, steps: int = 20) -> None:
    """Smoothly drag the real mouse cursor from (x1, y1) to (x2, y2)."""
    smooth_move_mouse(x1, y1, duration=0.18, steps=12)
    down = Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventLeftMouseDown, Quartz.CGPointMake(x1, y1), Quartz.kCGMouseButtonLeft
    )
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    time.sleep(0.05)
    for i in range(1, steps + 1):
        u = i / steps
        ease = 1.0 - (1.0 - u) ** 3
        cx, cy = x1 + (x2 - x1) * ease, y1 + (y2 - y1) * ease
        drag = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventLeftMouseDragged, Quartz.CGPointMake(cx, cy), Quartz.kCGMouseButtonLeft
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, drag)
        time.sleep(duration / steps)
    up = Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventLeftMouseUp, Quartz.CGPointMake(x2, y2), Quartz.kCGMouseButtonLeft
    )
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


def copy_file_to_clipboard(file_path: str) -> bool:
    """Put a real macOS file object onto NSPasteboard so Cmd+V pastes the file in Telegram/WhatsApp/Finder."""
    p = Path(file_path).expanduser().resolve()
    if not p.exists() or not p.is_file():
        return False
    # Never copy sensitive credential files
    low = str(p).lower()
    if any(k in low for k in (".env", ".ssh", "id_rsa", "id_ed25519", "keychain", "secret")):
        return False
    url = AppKit.NSURL.fileURLWithPath_(str(p))
    pb = AppKit.NSPasteboard.generalPasteboard()
    pb.clearContents()
    return bool(pb.writeObjects_([url]))


def move_window(app_name: str, preset: str = "full") -> bool:
    """Move/resize app_name's front window via Accessibility ('left', 'right', 'full', 'center')."""
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return False
    screen = AppKit.NSScreen.mainScreen()
    vf = screen.visibleFrame()
    full_h = screen.frame().size.height
    # Convert AppKit bottom-left visibleFrame to Quartz top-left coordinates
    vx = float(vf.origin.x)
    vy = float(full_h - (vf.origin.y + vf.size.height))
    vw, vh = float(vf.size.width), float(vf.size.height)

    p = preset.strip().lower()
    if p == "left":
        tx, ty, tw, th = vx, vy, vw * 0.5, vh
    elif p == "right":
        tx, ty, tw, th = vx + vw * 0.5, vy, vw * 0.5, vh
    elif p == "center":
        tx, ty, tw, th = vx + vw * 0.12, vy + vh * 0.08, vw * 0.76, vh * 0.84
    else:
        tx, ty, tw, th = vx, vy, vw, vh

    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if win is None:
        wins = _ax_attr(ax_app, AS.kAXWindowsAttribute) or []
        win = wins[0] if wins else None
    if win is None:
        return False

    pos_val = AS.AXValueCreate(AS.kAXValueCGPointType, Quartz.CGPointMake(tx, ty))
    size_val = AS.AXValueCreate(AS.kAXValueCGSizeType, Quartz.CGSizeMake(tw, th))
    AS.AXUIElementSetAttributeValue(win, AS.kAXPositionAttribute, pos_val)
    AS.AXUIElementSetAttributeValue(win, AS.kAXSizeAttribute, size_val)
    return True


def minimize_window(app_name: str) -> bool:
    """Minimize the front window of app_name cleanly via Accessibility or Cmd+M."""
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return False
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if win is None:
        wins = _ax_attr(ax_app, AS.kAXWindowsAttribute) or []
        win = wins[0] if wins else None
    if win is not None:
        min_btn = _ax_attr(win, "AXMinimizeButton")
        if min_btn is not None and AS.AXUIElementPerformAction(min_btn, AS.kAXPressAction) == 0:
            return True
    switch_app(app_name)
    return press_shortcut("cmd+m")


def get_app_window_bounds(app_name: str) -> tuple[float, float, float, float] | None:
    """Return (x, y, w, h) of the main on-screen window of app_name."""
    app = get_running_app(app_name)
    if not app:
        return None
    pid = app.processIdentifier()
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    best = None
    best_area = 0
    for w in wins or []:
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer", 0) == 0:
            b = w.get("kCGWindowBounds") or {}
            ww, hh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if ww * hh > best_area:
                best_area = ww * hh
                best = (float(b.get("X", 0)), float(b.get("Y", 0)), ww, hh)
    return best


def get_element_table(app_name: str, limit: int = 55, max_nodes: int = 1600) -> tuple[dict[int, dict[str, Any]], str]:
    """
    Freefall-style numbered Accessibility element table (#1, #2, #3...) for app_name.
    Skips password/secure fields for privacy. Returns (elements_by_id, formatted_table_text).
    """
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return {}, ""

    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    AS.AXUIElementSetAttributeValue(ax_app, "AXEnhancedUserInterface", True)

    actionable_roles = {
        "AXButton", "AXLink", "AXTextArea", "AXTextField", "AXComboBox",
        "AXMenuItem", "AXMenuButton", "AXTab", "AXCheckBox", "AXRadioButton",
        "AXPopUpButton", "AXRow", "AXOutlineRow", "AXCell",
    }
    elements: dict[int, dict[str, Any]] = {}
    seen_keys: set[tuple[str, int, int]] = set()
    visited = 0

    def walk(node, depth: int) -> None:
        nonlocal visited
        if visited >= max_nodes or len(elements) >= limit or depth > 28 or node is None:
            return
        visited += 1

        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        # Never expose password / secure fields
        if role == "AXSecureTextField":
            return

        if role in actionable_roles:
            title = str(_ax_attr(node, AS.kAXTitleAttribute) or "").strip()
            desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip()
            ph = str(_ax_attr(node, "AXPlaceholderValue") or "").strip()
            label = title or desc or ph
            if label:
                pos_val = _ax_attr(node, AS.kAXPositionAttribute)
                size_val = _ax_attr(node, AS.kAXSizeAttribute)
                if pos_val is not None and size_val is not None:
                    try:
                        ok_p, pt = AS.AXValueGetValue(pos_val, AS.kAXValueCGPointType, None)
                        ok_s, sz = AS.AXValueGetValue(size_val, AS.kAXValueCGSizeType, None)
                        if ok_p and ok_s and sz.width >= 6 and sz.height >= 6:
                            cx = round(float(pt.x + sz.width / 2.0), 1)
                            cy = round(float(pt.y + sz.height / 2.0), 1)
                            dedup = (label[:50].lower(), int(cx // 8), int(cy // 8))
                            if dedup not in seen_keys:
                                seen_keys.add(dedup)
                                idx = len(elements) + 1
                                short_role = role.replace("AX", "")
                                elements[idx] = {
                                    "id": idx,
                                    "role": short_role,
                                    "label": label[:65],
                                    "cx": cx,
                                    "cy": cy,
                                }
                    except Exception:
                        pass

        for child in (_ax_attr(node, AS.kAXChildrenAttribute) or []):
            if visited >= max_nodes or len(elements) >= limit:
                break
            walk(child, depth + 1)

    win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if win is not None:
        walk(win, 0)
    else:
        for w in (_ax_attr(ax_app, AS.kAXWindowsAttribute) or []):
            walk(w, 0)
            if elements:
                break

    lines = [f"#{i} [{e['role']}] \"{e['label']}\"" for i, e in elements.items()]
    return elements, "\n".join(lines)


def click_element_id(elements: dict[int, dict[str, Any]], elem_id: int, clicks: int = 1, move_only: bool = False) -> bool:
    """Glide the real mouse cursor smoothly to numbered element #N and click (or hover)."""
    el = elements.get(elem_id)
    if not el:
        return False
    if move_only:
        smooth_move_mouse(el["cx"], el["cy"])
    else:
        _mouse_click(el["cx"], el["cy"], clicks=clicks)
    return True


def click_normalized(app_name: str, nx: float, ny: float, clicks: int = 1) -> bool:
    """Click normalized (0..1000, 0..1000) coordinates inside app_name's main window."""
    bounds = get_app_window_bounds(app_name)
    if not bounds:
        return False
    wx, wy, ww, wh = bounds
    tx = wx + (max(0.0, min(1000.0, nx)) / 1000.0) * ww
    ty = wy + (max(0.0, min(1000.0, ny)) / 1000.0) * wh
    _mouse_click(tx, ty, clicks=clicks)
    return True


def _click_ax_element(node) -> bool:
    """Try AXPress first; fall back to clicking the element's exact screen center."""
    if AS.AXUIElementPerformAction(node, AS.kAXPressAction) == 0:
        return True
    pos_val = _ax_attr(node, AS.kAXPositionAttribute)
    size_val = _ax_attr(node, AS.kAXSizeAttribute)
    if pos_val is not None and size_val is not None:
        try:
            ok_p, pt = AS.AXValueGetValue(pos_val, AS.kAXValueCGPointType, None)
            ok_s, sz = AS.AXValueGetValue(size_val, AS.kAXValueCGSizeType, None)
            if ok_p and ok_s and sz.width > 0 and sz.height > 0:
                _mouse_click(pt.x + sz.width / 2.0, pt.y + sz.height / 2.0)
                return True
        except Exception:
            pass
    return False


def click_button(app_name: str, label: str, max_nodes: int = 2500, button_only: bool = False) -> bool:
    """
    Find a clickable UI element matching label in app_name and click it.
    Always prefers exact visible AXButton matches (bottommost/newest in chat first)
    and NEVER clicks stale AXStaticText prose when an actual AXButton exists.
    """
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return False

    target = label.strip().lower()
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    AS.AXUIElementSetAttributeValue(ax_app, "AXEnhancedUserInterface", True)
    visited = 0
    exact_buttons: list[tuple[float, float, float, Any]] = []
    partial_buttons: list[tuple[float, float, float, Any]] = []
    other_matches: list[tuple[float, float, float, Any]] = []
    other_roles = {"AXLink", "AXMenuItem", "AXRadioButton", "AXTab"}
    if not button_only:
        other_roles |= {"AXStaticText", "AXGroup"}

    def _node_center(node) -> tuple[float, float] | None:
        pos_val = _ax_attr(node, AS.kAXPositionAttribute)
        size_val = _ax_attr(node, AS.kAXSizeAttribute)
        if pos_val is None or size_val is None:
            return None
        try:
            ok_p, pt = AS.AXValueGetValue(pos_val, AS.kAXValueCGPointType, None)
            ok_s, sz = AS.AXValueGetValue(size_val, AS.kAXValueCGSizeType, None)
            if ok_p and ok_s and sz.width >= 6 and sz.height >= 6 and pt.y > 0:
                return float(pt.x + sz.width / 2.0), float(pt.y + sz.height / 2.0)
        except Exception:
            pass
        return None

    def collect(node, depth: int) -> None:
        nonlocal visited
        if visited >= max_nodes or depth > 28 or node is None:
            return
        visited += 1

        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        if role == "AXButton" or role in other_roles:
            title = str(_ax_attr(node, AS.kAXTitleAttribute) or "").strip().lower()
            desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip().lower()
            val = _ax_attr(node, AS.kAXValueAttribute)
            val_s = str(val).strip().lower() if isinstance(val, str) else ""
            cands = [c for c in (title, desc, val_s) if c]
            is_exact = target in cands
            is_partial = (not is_exact) and len(target) >= 3 and any(target in c for c in cands)
            if is_exact or is_partial:
                ctr = _node_center(node)
                cx, cy = ctr if ctr else (-1.0, -1.0)
                entry = (cy, cx, 1.0 if ctr else 0.0, node)
                if role == "AXButton":
                    if is_exact:
                        exact_buttons.append(entry)
                    else:
                        partial_buttons.append(entry)
                elif not button_only:
                    other_matches.append(entry)

        children = _ax_attr(node, AS.kAXChildrenAttribute) or []
        # When hunting for a live approval button, walk bottom-up (reversed) so huge chats
        # find the newest Allow/Run/Accept card immediately without hitting max_nodes first!
        iter_children = reversed(children) if button_only else children
        for child in iter_children:
            if visited >= max_nodes:
                break
            collect(child, depth + 1)

    focused_win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if focused_win is not None:
        collect(focused_win, 0)
    else:
        for w in (_ax_attr(ax_app, AS.kAXWindowsAttribute) or []):
            collect(w, 0)

    # Prefer exact visible AXButton (bottommost/newest on screen first), then partial AXButton, then fallback
    for pool in (exact_buttons, partial_buttons, other_matches):
        if not pool:
            continue
        # Sort visible elements first, then bottommost (highest y) first
        pool.sort(key=lambda item: (item[2], item[0]), reverse=True)
        for cy, cx, has_pos, node in pool:
            if has_pos > 0 and button_only:
                # Real physical mouse click works reliably on Electron/SwiftUI permission cards!
                _mouse_click(cx, cy)
                time.sleep(0.15)
                return True
            if _click_ax_element(node):
                return True
    return False


def save_frontmost_app():
    """Return the currently frontmost NSRunningApplication (e.g. Chrome/VLC/IINA) so we can snap right back."""
    try:
        return AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    except Exception:
        return None


def restore_frontmost_app(prev_app, skip_if_name: str = "") -> bool:
    """Snap focus immediately back to the user's previous app (e.g. movie player/browser)."""
    if prev_app is None:
        return False
    try:
        pname = str(prev_app.localizedName() or "")
        if skip_if_name and skip_if_name.lower() in pname.lower():
            return False
        if pname in ("Python", "Overnight Pilot"):
            return False
        prev_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        return True
    except Exception:
        return False


def _silent_ax_press_button(app_name: str, label: str, max_nodes: int = 2500) -> bool:
    """Press an AXButton directly inside a background app via kAXPressAction — ZERO mouse move, ZERO focus steal!"""
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return False
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    needle = (label or "").strip().lower()
    if not needle:
        return False

    matches = []
    visited = 0

    def walk(node, depth: int):
        nonlocal visited
        if visited >= max_nodes or depth > 28 or node is None:
            return
        visited += 1
        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        if role in ("AXButton", "AXPopUpButton"):
            title = str(_ax_attr(node, AS.kAXTitleAttribute) or "").strip()
            desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip()
            val = str(_ax_attr(node, AS.kAXValueAttribute) or "").strip()
            combined = f"{title} {desc} {val}".lower()
            if needle in combined:
                matches.append(node)
        children = _ax_attr(node, AS.kAXChildrenAttribute) or []
        for ch in children:
            walk(ch, depth + 1)

    for w in (_ax_attr(ax_app, AS.kAXWindowsAttribute) or []):
        walk(w, 0)

    if not matches:
        return False
    # Press the bottom-most matching button (newest confirmation card) silently in the background!
    err = AS.AXUIElementPerformAction(matches[-1], AS.kAXPressAction)
    return err == 0


def click_approval_button(app_name: str, label: str = "Allow") -> bool:
    """
    Approve a permission card with ZERO disruption first:
      1. Try silent background AXPress (NO mouse move, NO focus switch — movie keeps playing!).
      2. Only if the card stays open, briefly switch -> press Allow / ⌘↩ -> snap right back to your previous app!
    """
    prev_app = save_frontmost_app()

    # Step 1: Try 100% silent background AXPress first (zero cursor movement, zero window switch)
    if _silent_ax_press_button(app_name, label):
        time.sleep(0.35)
        snap = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
        still_waiting = any(b.strip().lower() == label.strip().lower() for b in snap.get("buttons", []))
        if not still_waiting:
            return True

    # Step 2: Brief fallback with automatic snap-back to whatever app/movie you were watching
    try:
        cur_mouse = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    except Exception:
        cur_mouse = None

    switch_app(app_name)
    time.sleep(0.22)
    clicked = click_button(app_name, label, max_nodes=2500, button_only=True)
    time.sleep(0.35)

    if "gemini" in app_name.lower() and label.strip().lower().startswith(("allow", "approve")):
        snap = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
        still_waiting = any(b.strip().lower() in ("allow", "approve") for b in snap.get("buttons", []))
        if still_waiting:
            press_shortcut("cmd+return")
            time.sleep(0.35)
            clicked = True

    # Restore cursor & snap right back to user's previous app/movie!
    if cur_mouse is not None:
        try:
            Quartz.CGWarpMouseCursorPosition((cur_mouse.x, cur_mouse.y))
        except Exception:
            pass
    restore_frontmost_app(prev_app, skip_if_name=app_name)
    return clicked


def _ensure_antigravity_agent_open() -> None:
    """Check if Antigravity's right-side Agent panel is collapsed; open it if needed."""
    app = get_running_app("Antigravity")
    if not app or not is_accessibility_trusted():
        return
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    visited = 0

    def find_toggle(node, depth: int):
        nonlocal visited
        if visited >= 200 or depth > 10 or node is None:
            return None
        visited += 1
        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        if role == "AXCheckBox":
            title = str(_ax_attr(node, AS.kAXTitleAttribute) or "").strip().lower()
            desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip().lower()
            if "toggle agent" in title or "toggle agent" in desc:
                return node
        for child in (_ax_attr(node, AS.kAXChildrenAttribute) or []):
            res = find_toggle(child, depth + 1)
            if res is not None:
                return res
        return None

    win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    btn = find_toggle(win, 0) if win is not None else None
    if btn is not None:
        val = _ax_attr(btn, AS.kAXValueAttribute)
        # AXCheckBox value 0 = closed/unchecked
        if val == 0 or str(val) == "0":
            AS.AXUIElementPerformAction(btn, AS.kAXPressAction)
            time.sleep(0.45)


def focus_chat_input(app_name: str) -> bool:
    """Focus the chat input box in Antigravity (right-side Agent panel) or Gemini."""
    low = app_name.strip().lower()
    if "antigravity" in low:
        _ensure_antigravity_agent_open()
        bounds = get_app_window_bounds("Antigravity")
        if bounds:
            wx, wy, ww, wh = bounds
            cx = wx + ww * 0.86
            cy = wy + wh - 92.0
            _mouse_click(cx, cy)
            time.sleep(0.25)
            return True
        return False

    # For Gemini: locate the main composer AXTextArea ("What's next?" / "Ask Gemini" or lowest visible box)
    app = get_running_app(app_name)
    if not app or not is_accessibility_trusted():
        return False
    ax_app = AS.AXUIElementCreateApplication(app.processIdentifier())
    AS.AXUIElementSetAttributeValue(ax_app, "AXManualAccessibility", True)
    AS.AXUIElementSetAttributeValue(ax_app, "AXEnhancedUserInterface", True)
    named_candidates = []
    candidates = []
    visited = 0

    def walk(node, depth: int) -> None:
        nonlocal visited
        if visited >= 2800 or depth > 30 or node is None:
            return
        visited += 1
        role = str(_ax_attr(node, AS.kAXRoleAttribute) or "")
        if role in ("AXTextArea", "AXTextField"):
            desc = str(_ax_attr(node, AS.kAXDescriptionAttribute) or "").strip().lower()
            ph = str(_ax_attr(node, "AXPlaceholderValue") or "").strip().lower()
            pos_val = _ax_attr(node, AS.kAXPositionAttribute)
            size_val = _ax_attr(node, AS.kAXSizeAttribute)
            if pos_val is not None and size_val is not None:
                try:
                    ok_p, pt = AS.AXValueGetValue(pos_val, AS.kAXValueCGPointType, None)
                    ok_s, sz = AS.AXValueGetValue(size_val, AS.kAXValueCGSizeType, None)
                    if ok_p and ok_s and sz.width > 120 and sz.height > 16 and pt.y > 40:
                        item = (pt.y, pt.x + sz.width / 2.0, pt.y + sz.height / 2.0, node)
                        if any(k in (desc + " " + ph) for k in ("describe", "what’s next", "what's next", "ask", "prompt", "message")):
                            named_candidates.append(item)
                        elif sz.height < 280:
                            candidates.append(item)
                except Exception:
                    pass
        for child in (_ax_attr(node, AS.kAXChildrenAttribute) or []):
            if visited >= 2800:
                break
            walk(child, depth + 1)

    win = _ax_attr(ax_app, AS.kAXFocusedWindowAttribute)
    if win is None:
        wins = _ax_attr(ax_app, AS.kAXWindowsAttribute) or []
        win = wins[0] if wins else None
    if win is not None:
        walk(win, 0)
    chosen = named_candidates or candidates
    if chosen:
        # Pick the lowest (largest y) composer box and force AX focus + click
        chosen.sort(key=lambda c: c[0], reverse=True)
        _, cx, cy, node = chosen[0]
        try:
            AS.AXUIElementSetAttributeValue(node, AS.kAXFocusedAttribute, True)
        except Exception:
            pass
        _mouse_click(cx, cy)
        time.sleep(0.22)
        return True
    # Fallback: click inside Gemini's "Describe a task" text field (above the bottom toolbar)
    bounds = get_app_window_bounds(app_name)
    if bounds:
        wx, wy, ww, wh = bounds
        _mouse_click(wx + ww * 0.58, wy + wh - 148.0)
        time.sleep(0.22)
        return True
    return False


def _send_key(keycode: int, flags: int = 0) -> None:
    down = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
    up = Quartz.CGEventCreateKeyboardEvent(None, keycode, False)
    if flags:
        Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventSetFlags(up, flags)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    time.sleep(0.03)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
    "enter": 36, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46, "tab": 48, "space": 49,
    "esc": 53, "escape": 53, "left": 123, "right": 124, "down": 125, "up": 126,
}

BLOCKED_SHORTCUTS = {"cmd+q", "cmd+opt+esc", "cmd+delete", "cmd+backspace"}


def press_shortcut(combo: str) -> bool:
    """
    Press a macOS keyboard shortcut string like 'cmd+shift+n', 'cmd+n', 'ctrl+right', 'esc'.
    Blocks destructive/quit shortcuts for safety.
    """
    if not is_accessibility_trusted():
        return False
    norm = "+".join(p.strip().lower() for p in combo.split("+") if p.strip())
    if norm in BLOCKED_SHORTCUTS:
        return False
    parts = norm.split("+")
    if not parts:
        return False
    key_name = parts[-1]
    if key_name not in MAC_KEYCODES:
        return False

    flags = 0
    for mod in parts[:-1]:
        if mod in ("cmd", "command", "meta"):
            flags |= Quartz.kCGEventFlagMaskCommand
        elif mod in ("shift",):
            flags |= Quartz.kCGEventFlagMaskShift
        elif mod in ("opt", "option", "alt"):
            flags |= Quartz.kCGEventFlagMaskAlternate
        elif mod in ("ctrl", "control"):
            flags |= Quartz.kCGEventFlagMaskControl

    _send_key(MAC_KEYCODES[key_name], flags)
    time.sleep(0.15)
    return True


def paste_and_send(text: str, press_enter: bool = True, expected_app: str | None = None) -> bool:
    """
    Paste text into the currently focused input box using the clipboard (supports
    Bengali/Unicode reliably), optionally press Enter, and restore prior clipboard.
    Includes a pre-paste focus guard so text NEVER pastes into the wrong app.
    """
    if not is_accessibility_trusted():
        return False

    if expected_app:
        front, _ = get_frontmost_app()
        if expected_app.strip().lower() not in front.lower():
            switch_app(expected_app)
            focus_chat_input(expected_app)
            front2, _ = get_frontmost_app()
            if expected_app.strip().lower() not in front2.lower():
                return False

    prev = subprocess.run(["pbpaste"], capture_output=True).stdout
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
        time.sleep(0.10)
        _send_key(9, Quartz.kCGEventFlagMaskCommand)  # Cmd+V
        time.sleep(0.35)
        if press_enter:
            _send_key(36, 0)  # Return
            time.sleep(0.15)
        return True
    finally:
        time.sleep(0.12)
        subprocess.run(["pbcopy"], input=prev)


def verify_send_started(app_name: str, prev_ui: dict[str, Any] | None = None, wait_sec: float = 1.4) -> bool:
    """Post-send check: confirms the target app remained frontmost and UI updated or started generating."""
    time.sleep(wait_sec)
    front, _ = get_frontmost_app()
    if app_name.strip().lower() not in front.lower():
        return False
    snap = get_ui_snapshot(app_name, max_nodes=120, max_depth=12)
    btns = [b.lower() for b in snap.get("buttons", [])]
    if any(k in b for b in btns for k in ("stop", "cancel", "generating")):
        return True
    if prev_ui is not None:
        return snap.get("texts") != prev_ui.get("texts") or snap.get("buttons") != prev_ui.get("buttons")
    return True


def capture_app_window(app_name: str, out_path: str | Path, max_width: int = 1280) -> Path | None:
    """
    Capture ONLY the main on-screen window of app_name (never the full desktop),
    resized to <= max_width px to minimize token usage and RAM.
    """
    app = get_running_app(app_name)
    if not app:
        return None
    pid = app.processIdentifier()
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    target_wid = None
    best_area = 0
    for w in wins or []:
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer", 0) == 0:
            b = w.get("kCGWindowBounds") or {}
            area = int(b.get("Width", 0)) * int(b.get("Height", 0))
            if area > best_area:
                best_area = area
                target_wid = w.get("kCGWindowNumber")

    if target_wid is None:
        return None

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["screencapture", "-x", "-o", "-l", str(target_wid), str(out)],
        capture_output=True,
    )
    if res.returncode != 0 or not out.exists() or out.stat().st_size < 1000:
        return None

    try:
        im = Image.open(out)
        im.thumbnail((max_width, max_width))
        im.save(out, optimize=True)
    except Exception:
        pass
    return out
