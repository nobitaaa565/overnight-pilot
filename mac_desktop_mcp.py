#!/usr/bin/env python3
"""
Open-Source macOS Desktop MCP Server (mac_desktop_mcp.py)
Pure JSON-RPC 2.0 over stdio (zero paid APIs, 0 LLM calls, 100% local macOS eyes & hands).

Works with BOTH:
  - Option A: Open-Source Goose CLI (block/goose)
  - Overnight Pilot: Antigravity IDE (/goal mode)

Strictly locked to Gemini & Antigravity with hardcoded safety.py denylist + 16 GB RAM render.lock.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Pure background daemon: NEVER show or bounce a Python icon in the macOS Dock
try:
    import AppKit as _AppKit
    _AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        _AppKit.NSApplicationActivationPolicyProhibited
    )
except Exception:
    pass

# Ensure sibling modules from the repo root are importable
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agent import _find_approval_button, _speak_out_loud
from desktop_control import (
    capture_app_window,
    click_approval_button,
    click_button,
    click_element_id,
    focus_chat_input,
    focus_chrome_tab,
    focus_window,
    get_element_table,
    get_frontmost_app,
    get_running_app,
    get_ui_snapshot,
    list_app_windows,
    list_chrome_tabs,
    paste_and_send,
    press_shortcut,
    restore_frontmost_app,
    save_frontmost_app,
    scroll_at,
    get_app_window_bounds,
    switch_app,
    verify_send_started,
)
from memory import (
    acquire_render_lock,
    active_render_processes,
    is_render_lock_free,
    pick_next_stickman_stories,
    release_render_lock,
    verify_mp4_file,
)
from producer import detect_gemini_state, extract_last_output_context
from safety import (
    add_allowed_app,
    add_allowed_chrome_domain,
    evaluate_popup,
    get_allowed_apps,
    get_allowed_chrome_domains,
    is_app_allowed,
)

_LAST_ELEMENTS: dict[str, dict[int, dict[str, Any]]] = {}
_APP_MEM_DIR = BASE_DIR / "pilot" / "logs"
_APP_MEM_DIR.mkdir(parents=True, exist_ok=True)


def _app_memory_path(app_name: str) -> Path:
    import re as _re
    slug = _re.sub(r"[^a-z0-9]+", "_", (app_name or "unknown").strip().lower()).strip("_") or "unknown"
    return _APP_MEM_DIR / f"memory_{slug}.json"


def _read_app_memory(app_name: str, limit: int = 10) -> list[dict[str, str]]:
    p = _app_memory_path(app_name)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data[-limit:]
    except Exception:
        pass
    return []


def _append_app_memory(app_name: str, project: str, summary: str, next_step: str = "", full_output: str = "") -> dict[str, Any]:
    p = _app_memory_path(app_name)
    hist = _read_app_memory(app_name, limit=200)
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M"),
        "project": (project or "").strip()[:160],
        "summary": (summary or "").strip(),
        "next_step": (next_step or "").strip(),
    }
    if full_output:
        entry["full_output"] = full_output.strip()
    # Avoid duplicate consecutive snapshots of identical full output
    if hist and full_output and hist[-1].get("full_output") == entry.get("full_output"):
        return {"ok": True, "file": str(p), "total_entries": len(hist), "deduped": True}
    hist.append(entry)
    p.write_text(json.dumps(hist[-200:], ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "file": str(p), "total_entries": len(hist[-200:]), "saved": entry}

TOOLS = [
    {
        "name": "read_app_state",
        "description": "Read the live state of Gemini or Antigravity: running status, last 2 paragraphs of generated output, visible buttons, any pending Allow/Run permission card, and whether it is currently working.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "switch_app",
        "description": "Bring Gemini or Antigravity to the foreground across macOS Spaces.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "send_prompt",
        "description": "Switch to Gemini or Antigravity, focus its chat composer, paste text (Unicode/Bengali safe), and press Enter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
                "text": {"type": "string"},
            },
            "required": ["app_name", "text"],
        },
    },
    {
        "name": "click_safe_approval",
        "description": "Detect any pending Allow/Approve/Run/Accept permission card in Gemini or Antigravity, verify it against the hard safety denylist, and click it with smooth mouse + Cmd+Return backup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
                "allow_dynamic": {
                    "type": "boolean",
                    "description": "If true, allow any non-denied safe permission card (still strictly blocks rm -rf, sudo, .env, $HOME).",
                },
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "list_clickable_elements",
        "description": "Return a Freefall-style numbered Accessibility element table (#1, #2, ...) for Gemini or Antigravity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "click_element_id",
        "description": "Smoothly move the real macOS cursor to numbered element #N from list_clickable_elements and click it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
                "element_id": {"type": "integer"},
            },
            "required": ["app_name", "element_id"],
        },
    },
    {
        "name": "scroll_app",
        "description": "Scroll Gemini or Antigravity window up or down.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
                "direction": {"type": "string", "enum": ["up", "down"]},
            },
            "required": ["app_name", "direction"],
        },
    },
    {
        "name": "capture_window",
        "description": "Capture a screenshot PNG of ONLY the Gemini or Antigravity window and return its file path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "pick_next_stickman_stories",
        "description": "Return the next unused Stickman stories in exact Top-20 Priority order (then sequential 1..75), automatically skipping completed folders and #75.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "default": 5},
            },
        },
    },
    {
        "name": "check_render_lock",
        "description": "Check if the 16 GB RAM single-render lock is free and whether any ffmpeg/Playwright/SVG render process is currently running.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "acquire", "release"], "default": "status"},
                "owner": {"type": "string", "default": "mcp-agent"},
            },
        },
    },
    {
        "name": "verify_mp4",
        "description": "Verify a finished 1080x1920 MP4 using ffprobe, lsof, and ffmpeg volumedetect.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mp4_path": {"type": "string"},
            },
            "required": ["mp4_path"],
        },
    },
    {
        "name": "list_app_windows",
        "description": "List ALL open windows of Gemini, Antigravity, or Google Chrome with exact ax_index, window_id, and workspace title (solves 2-windows-of-same-app ambiguity).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity", "Google Chrome"]},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "focus_window",
        "description": "Raise the EXACT window of an app by workspace title substring (e.g. 'faceless-videos' vs 'mac-agent') or ax_index.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity", "Google Chrome"]},
                "title_contains": {"type": "string"},
                "ax_index": {"type": "integer"},
            },
            "required": ["app_name"],
        },
    },
    {
        "name": "list_chrome_tabs",
        "description": "List open Google Chrome windows & tabs (window_index, tab_index, title, url) to locate tabs like Google AI Studio.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "focus_chrome_tab",
        "description": "Switch directly to a safe allowlisted Google Chrome tab matching a URL or title substring (e.g. 'aistudio.google.com' or 'Google AI Studio').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "manage_allowed_apps",
        "description": "View or add desktop apps (e.g., Claude, Cursor, VS Code, Gemini, Antigravity) or Chrome domains to apps_config.json when the user explicitly asks to supervise a new app or site.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add_app", "add_chrome_domain"]},
                "value": {"type": "string", "description": "App name (e.g. 'Cursor') or Chrome domain (e.g. 'claude.ai')"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "update_app_memory",
        "description": "Save a structured progress/context note into that specific app's separate persistent memory (memory_gemini.json or memory_antigravity.json) so Gemini and Antigravity contexts never mix.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "enum": ["Gemini", "Antigravity"]},
                "project": {"type": "string", "description": "Current story/reel name or slug"},
                "summary": {"type": "string", "description": "What was done, motifs/palettes used, or issues spotted"},
                "next_step": {"type": "string", "description": "Specific next action or feedback to verify"},
            },
            "required": ["app_name", "summary"],
        },
    },
    {
        "name": "speak_alert",
        "description": "Speak an audio alert out loud to the user when a goal or video batch finishes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
    },
]


def _handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    app_name = args.get("app_name", "")
    chrome_tools = {"list_app_windows", "focus_window", "list_chrome_tabs", "focus_chrome_tab", "read_app_state", "list_clickable_elements", "click_element_id", "capture_window"}
    is_chrome_allowed = (name in chrome_tools and "chrome" in app_name.lower())
    if app_name and name != "manage_allowed_apps" and not is_app_allowed(app_name) and not is_chrome_allowed:
        return {"error": f"Security lock: '{app_name}' is not in apps_config.json. Allowed apps: {get_allowed_apps()}. Ask the user if they want to add it via manage_allowed_apps."}

    if name == "list_app_windows":
        return {"app": app_name, "windows": list_app_windows(app_name)}

    if name == "focus_window":
        return focus_window(app_name, title_contains=str(args.get("title_contains") or ""), ax_index=args.get("ax_index"))

    if name == "list_chrome_tabs":
        return {"tabs": list_chrome_tabs()}

    if name == "focus_chrome_tab":
        return focus_chrome_tab(str(args.get("query") or ""), enforce_allowlist=True)

    if name == "manage_allowed_apps":
        act = str(args.get("action") or "list")
        val = str(args.get("value") or "").strip()
        if act == "add_app" and val:
            return {"ok": True, "config": add_allowed_app(val)}
        if act == "add_chrome_domain" and val:
            return {"ok": True, "config": add_allowed_chrome_domain(val)}
        return {"ok": True, "allowed_apps": get_allowed_apps(), "allowed_chrome_domains": list(get_allowed_chrome_domains())}

    if name == "update_app_memory":
        return _append_app_memory(
            app_name,
            project=str(args.get("project") or ""),
            summary=str(args.get("summary") or ""),
            next_step=str(args.get("next_step") or ""),
        )

    if name == "read_app_state":
        running = get_running_app(app_name) is not None
        if not running:
            return {"app": app_name, "running": False}
        ui = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
        latest_out, last_two, user_stopped = extract_last_output_context(app_name, ui)
        allow_btn, popup_txt = _find_approval_button(ui)
        state_str = (
            detect_gemini_state(ui, os.environ.get("GEMINI_OUTPUT_DIR", ""))
            if app_name == "Gemini"
            else ("WAITING_APPROVAL" if allow_btn else ("WORKING" if active_render_processes() else "IDLE"))
        )
        if latest_out and len(latest_out.strip()) > 20:
            _append_app_memory(
                app_name,
                project=f"{app_name} live output",
                summary=last_two or latest_out[-400:],
                full_output=latest_out,
            )
        return {
            "app": app_name,
            "running": True,
            "frontmost": get_frontmost_app()[0],
            "state": state_str,
            "user_stopped": user_stopped,
            "pending_approval_button": allow_btn,
            "pending_approval_text": popup_txt[-400:] if allow_btn else "",
            "last_two_paragraphs": last_two,
            "full_latest_output": latest_out,
            "app_memory": _read_app_memory(app_name, limit=8),
            "bottom_buttons": ui.get("buttons", [])[-15:],
        }

    if name == "switch_app":
        ok = switch_app(app_name)
        return {"ok": ok, "app": app_name}

    if name == "send_prompt":
        text = str(args.get("text") or args.get("prompt") or args.get("message") or "").strip()
        if not text:
            return {"ok": False, "error": "Empty prompt text"}
        prev_app = save_frontmost_app()
        cur_mouse = None
        if sys.platform == "darwin":
            try:
                import Quartz as _Q
                cur_mouse = _Q.CGEventGetLocation(_Q.CGEventCreate(None))
            except Exception:
                pass

        switch_app(app_name)
        time.sleep(0.35)
        prev_ui = get_ui_snapshot(app_name, max_nodes=800, max_depth=20)
        ok = False
        started = False
        for attempt in range(2):
            focus_chat_input(app_name)
            time.sleep(0.25)
            ok = paste_and_send(text, press_enter=True, expected_app=app_name)
            if ok:
                started = verify_send_started(app_name, prev_ui, wait_sec=0.75)
                if started:
                    break
            time.sleep(0.25)

        # Restore cursor & snap right back to whatever app/movie the user was watching!
        if cur_mouse is not None:
            try:
                import Quartz as _Q
                _Q.CGWarpMouseCursorPosition((cur_mouse.x, cur_mouse.y))
            except Exception:
                pass
        restore_frontmost_app(prev_app, skip_if_name=app_name)
        return {"ok": ok, "verified_started": started, "app": app_name, "restored_previous_app": True}

    if name == "click_safe_approval":
        ui = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
        allow_btn, popup_txt = _find_approval_button(ui)
        if not allow_btn:
            return {"found": False, "clicked": False, "reason": "No approval card visible"}
        verdict, reason = evaluate_popup(popup_txt)
        allow_dyn = bool(args.get("allow_dynamic", True)) and verdict == "review"
        if verdict == "deny":
            switch_app(app_name)
            click_button(app_name, "Deny", button_only=True) or click_button(app_name, "Cancel", button_only=True)
            return {"found": True, "clicked": False, "verdict": "deny", "reason": reason}
        if verdict == "allow" or allow_dyn:
            ok = click_approval_button(app_name, allow_btn)
            return {"found": True, "clicked": ok, "button": allow_btn, "verdict": "allow", "reason": reason}
        return {"found": True, "clicked": False, "verdict": verdict, "reason": reason}

    if name == "list_clickable_elements":
        switch_app(app_name)
        elems, table = get_element_table(app_name, limit=45)
        _LAST_ELEMENTS[app_name] = elems
        return {"app": app_name, "count": len(elems), "table": table}

    if name == "click_element_id":
        eid = int(args.get("element_id", 0))
        elems = _LAST_ELEMENTS.get(app_name) or {}
        if eid not in elems:
            elems, _ = get_element_table(app_name, limit=45)
            _LAST_ELEMENTS[app_name] = elems
        switch_app(app_name)
        ok = click_element_id(elems, eid)
        return {"ok": ok, "app": app_name, "element_id": eid}

    if name == "scroll_app":
        direction = args.get("direction", "down")
        switch_app(app_name)
        b = get_app_window_bounds(app_name)
        if not b:
            return {"ok": False, "error": "Window bounds not found"}
        scroll_at(b[0] + b[2] * 0.5, b[1] + b[3] * 0.5, direction=direction, amount=8)
        return {"ok": True, "app": app_name, "direction": direction}

    if name == "capture_window":
        switch_app(app_name)
        out = Path(tempfile.gettempdir()) / f"mac_desktop_mcp_{app_name.lower()}_{int(time.time())}.png"
        shot = capture_app_window(app_name, out, max_width=1280)
        return {"ok": bool(shot), "path": str(shot) if shot else ""}

    if name == "pick_next_stickman_stories":
        cnt = max(1, min(20, int(args.get("count", 5))))
        return {"stories": pick_next_stickman_stories(count=cnt, include_state_queue=True)}

    if name == "check_render_lock":
        act = args.get("action", "status")
        owner = str(args.get("owner", "mcp-agent"))
        if act == "acquire":
            ok = acquire_render_lock(owner)
            return {"acquired": ok, "active_renders": active_render_processes()}
        if act == "release":
            release_render_lock(owner)
            return {"released": True}
        return {"lock_free": is_render_lock_free(), "active_renders": active_render_processes()}

    if name == "verify_mp4":
        return verify_mp4_file(str(args.get("mp4_path", "")))

    if name == "speak_alert":
        txt = str(args.get("text") or "").strip()
        if txt:
            _speak_out_loud(txt)
        return {"spoken": bool(txt)}

    return {"error": f"Unknown tool: {name}"}


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mac-desktop-mcp", "version": "1.0.0"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                res = _handle_tool(tname, targs)
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}],
                        "isError": False,
                    },
                })
            except Exception as e:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(e)})}],
                        "isError": True,
                    },
                })
        elif req_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })


if __name__ == "__main__":
    main()
