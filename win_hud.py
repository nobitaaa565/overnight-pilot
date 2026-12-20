#!/usr/bin/env python3
"""
Windows 10/11 Frameless Dynamic Island HUD (win_hud.py)
Uses pywebview (Edge WebView2) + pynput global double-tap Alt (Alt + Alt) voice hotkey.
Matches hud.py's exact HUDState and run_hud() contract so app.py runs identically on Windows!
"""

import ctypes
import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pyperclip

PROJECT_DIR = Path(__file__).resolve().parent
HUD_HTML = PROJECT_DIR / "pilot" / "hud_ui.html"


@dataclass
class HUDState:
    status_text: str = "Ready"
    status_color: str = "green"
    brain_mode: str = "antigravity"
    quota_text: str = "AGY 0 · 0 Groq"
    groq_used: int = 0
    groq_budget: int = 999
    dry_run: bool = False
    sleep_mode: bool = False
    paused: bool = False
    stop_requested: bool = False
    voice_state: str = "off"
    voice_lang: str = "auto"
    live_transcript: str = ""
    stopped_editable_text: str = ""
    live_activity: str = ""
    asleep_started_ts: float = 0.0
    asleep_total_sec: float = 0.0
    tasks_completed: int = 0
    active_target_app: str = "Standby"
    vision_enabled: bool = False
    audio_level: float = 0.0
    speed_text: str = ""
    offline: bool = False
    last_user_interaction_ts: float = 0.0
    chat_messages: list = field(default_factory=list)
    logs: deque = field(default_factory=lambda: deque(maxlen=40))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_status(self, text: str, color: str = "green") -> None:
        with self._lock:
            self.status_text = text
            self.status_color = color

    def set_quota(self, groq_used: int, groq_budget: int, local_used: int) -> None:
        with self._lock:
            self.groq_used = groq_used
            self.groq_budget = groq_budget
            self.quota_text = f"AGY {groq_used} · 0 Groq"

    def set_voice_state(self, state: str) -> None:
        with self._lock:
            self.voice_state = state

    def set_live_transcript(self, text: str) -> None:
        with self._lock:
            self.live_transcript = text

    def set_stopped_editable(self, text: str) -> None:
        with self._lock:
            self.stopped_editable_text = text

    def set_live_activity(self, text: str, target_app: str | None = None) -> None:
        with self._lock:
            self.live_activity = text
            if target_app:
                self.active_target_app = target_app

    def increment_tasks(self, target_app: str | None = None) -> None:
        with self._lock:
            self.tasks_completed += 1
            if target_app:
                self.active_target_app = target_app

    def set_audio_level(self, level: float) -> None:
        with self._lock:
            self.audio_level = round(float(level), 3)

    def set_speed_text(self, text: str) -> None:
        with self._lock:
            self.speed_text = text

    def note_user_interaction(self) -> None:
        with self._lock:
            self.last_user_interaction_ts = time.time()

    def set_sleep_mode(self, asleep: bool) -> None:
        with self._lock:
            was = self.sleep_mode
            self.sleep_mode = bool(asleep)
            now = time.time()
            if self.sleep_mode and not was:
                self.asleep_started_ts = now
                self.paused = False
                self.status_text = "Asleep · Working"
                self.status_color = "green"
            elif not self.sleep_mode and was:
                if self.asleep_started_ts > 0:
                    self.asleep_total_sec += max(0.0, now - self.asleep_started_ts)
                    self.asleep_started_ts = 0.0
                self.live_activity = ""
                self.status_text = "Standby"
                self.status_color = "green"

    def add_chat_message(self, role: str, text: str, meta: str = "") -> None:
        ts = time.strftime("%H:%M")
        with self._lock:
            self.chat_messages.append({"role": role, "text": text, "ts": ts, "meta": meta})
            if len(self.chat_messages) > 60:
                self.chat_messages = self.chat_messages[-60:]

    def update_last_user_message(self, text: str) -> None:
        with self._lock:
            for m in reversed(self.chat_messages):
                if m["role"] == "user":
                    m["text"] = text
                    return
            self.chat_messages.append({"role": "user", "text": text, "ts": time.strftime("%H:%M"), "meta": ""})

    def remove_trailing_thinking_placeholder(self) -> None:
        with self._lock:
            if self.chat_messages and self.chat_messages[-1]["role"] == "ai" and self.chat_messages[-1]["text"] == "...":
                self.chat_messages.pop()

    def update_last_ai_message(self, text: str, meta: str = "") -> None:
        with self._lock:
            if self.chat_messages and self.chat_messages[-1]["role"] == "ai":
                self.chat_messages[-1]["text"] = text
                if meta:
                    self.chat_messages[-1]["meta"] = meta
            else:
                self.chat_messages.append({"role": "ai", "text": text, "ts": time.strftime("%H:%M"), "meta": meta})

    def add_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "status_text": self.status_text,
                "status_color": self.status_color,
                "brain_mode": self.brain_mode,
                "quota_text": self.quota_text,
                "groq_used": self.groq_used,
                "groq_budget": self.groq_budget,
                "dry_run": self.dry_run,
                "sleep_mode": self.sleep_mode,
                "paused": self.paused,
                "stop_requested": self.stop_requested,
                "voice_state": self.voice_state,
                "voice_lang": self.voice_lang,
                "live_transcript": self.live_transcript,
                "stopped_editable_text": self.stopped_editable_text,
                "live_activity": self.live_activity,
                "asleep_elapsed_sec": round(
                    self.asleep_total_sec + (max(0.0, time.time() - self.asleep_started_ts) if self.asleep_started_ts > 0 else 0.0),
                    1,
                ),
                "tasks_completed": self.tasks_completed,
                "active_target_app": self.active_target_app,
                "vision_enabled": self.vision_enabled,
                "audio_level": self.audio_level,
                "speed_text": self.speed_text,
                "offline": self.offline,
                "last_user_interaction_ts": self.last_user_interaction_ts,
                "chat_messages": list(self.chat_messages),
                "logs": list(self.logs),
            }


def _screen_width() -> int:
    try:
        return int(ctypes.windll.user32.GetSystemMetrics(0))
    except Exception:
        return 1920


def run_hud(
    state: HUDState,
    on_mode_change: Callable[[str], None] | None = None,
    on_voice_toggle: Callable[[], bool] | None = None,
    on_text_send: Callable[[str], None] | None = None,
    on_stop_state: Callable[[], None] | None = None,
    on_cancel_thinking: Callable[[], None] | None = None,
    on_edit_last_input: Callable[[], None] | None = None,
    auto_close_sec: float | None = None,
) -> None:
    import webview

    expanded = [False]
    collapsed_live = [False]
    win_ref = [None]

    def _resize():
        w = win_ref[0]
        if w is None:
            return
        if expanded[0]:
            tw, th = 804, 256
        elif collapsed_live[0]:
            tw, th = 568, 152
        else:
            tw, th = 552, 40
        sw = _screen_width()
        x = max(0, (sw - tw) // 2)
        try:
            w.resize(tw, th)
            w.move(x, 0)
        except Exception:
            pass

    class _Api:
        def dispatch(self, body: dict):
            action = (body or {}).get("action")
            if action == "toggle_expand":
                expanded[0] = not expanded[0]
                if expanded[0]:
                    collapsed_live[0] = False
                _resize()
            elif action in ("toggle_voice", "toggle_voice_compact"):
                state.note_user_interaction()
                if on_voice_toggle:
                    active = bool(on_voice_toggle())
                    if active and not expanded[0]:
                        if action == "toggle_voice":
                            expanded[0] = True
                        else:
                            collapsed_live[0] = True
                        _resize()
            elif action == "tuck_collapsed":
                if on_stop_state:
                    on_stop_state()
                collapsed_live[0] = False
                _resize()
            elif action == "toggle_sleep_mode":
                state.set_sleep_mode(not state.snapshot()["sleep_mode"])
            elif action == "toggle_lang":
                order = ("auto", "en", "bn")
                with state._lock:
                    cur = state.voice_lang
                    state.voice_lang = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
            elif action == "toggle_vision":
                with state._lock:
                    state.vision_enabled = not state.vision_enabled
            elif action == "toggle_pause":
                with state._lock:
                    state.paused = not state.paused
            elif action == "send_text":
                state.note_user_interaction()
                txt = str((body or {}).get("text") or "").strip()
                if txt and on_text_send:
                    on_text_send(txt)
            elif action == "copy_text":
                txt = str((body or {}).get("text") or "")
                if txt:
                    pyperclip.copy(txt)
            elif action == "cancel_thinking":
                if on_cancel_thinking:
                    on_cancel_thinking()
            elif action == "edit_last_input":
                if on_edit_last_input:
                    on_edit_last_input()
            elif action == "stop_state":
                if on_stop_state:
                    on_stop_state()
                with state._lock:
                    state.paused = False
                    state.voice_state = "off"
            elif action == "quit_app":
                with state._lock:
                    state.stop_requested = True
                if win_ref[0]:
                    win_ref[0].destroy()

    # Global double-tap Alt (Alt + Alt) voice hotkey on Windows
    def _start_hotkey():
        try:
            from pynput import keyboard
        except Exception:
            return
        last_alt = [0.0]
        alt_down = [False]

        def _on_press(key):
            if key in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r):
                if not alt_down[0]:
                    alt_down[0] = True
                    now = time.time()
                    if 0.04 < (now - last_alt[0]) <= 0.42:
                        last_alt[0] = 0.0
                        if on_voice_toggle:
                            active = bool(on_voice_toggle())
                            collapsed_live[0] = active and not expanded[0]
                            _resize()
                    else:
                        last_alt[0] = now
            else:
                last_alt[0] = 0.0

        def _on_release(key):
            if key in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r):
                alt_down[0] = False

        listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
        listener.daemon = True
        listener.start()

    _start_hotkey()

    sw = _screen_width()
    html = HUD_HTML.read_text(encoding="utf-8")
    window = webview.create_window(
        "Notch Agent",
        html=html,
        width=552,
        height=40,
        x=max(0, (sw - 552) // 2),
        y=0,
        frameless=True,
        on_top=True,
        transparent=True,
        js_api=_Api(),
    )
    win_ref[0] = window

    def _poll_loop():
        while not state.snapshot()["stop_requested"]:
            snap = state.snapshot()
            snap["expanded"] = expanded[0]
            snap["collapsed_live"] = collapsed_live[0]
            try:
                window.evaluate_js(f"window.updateIsland && window.updateIsland({json.dumps(snap)});")
            except Exception:
                break
            time.sleep(0.09)

    def _on_loaded():
        threading.Thread(target=_poll_loop, daemon=True).start()

    webview.start(_on_loaded, gui="edgechromium")
