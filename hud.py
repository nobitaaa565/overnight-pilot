#!/usr/bin/env python3
"""
Notch-Flush Flagship Dynamic Island HUD (hud.py)
Native macOS AppKit NSPanel + transparent WKWebView (~30 MB RAM, zero Electron bloat):
  - Anchored flush at y=0 directly on the MacBook hardware notch (NSScreenSaverWindowLevel + 1)
  - Visible across ALL Spaces and full-screen apps
  - Full scrollable conversation history (user can scroll up/down freely while talking)
  - Supports both Live Voice (Mic) AND typing directly into the island input bar
  - Vision toggle pill + live Groq daily quota progress bar
"""

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import AppKit
import Foundation
import objc
import WebKit

PROJECT_DIR = Path(__file__).resolve().parent
HUD_HTML = PROJECT_DIR / "hud_ui.html"


@dataclass
class HUDState:
    status_text: str = "Ready"
    status_color: str = "green"  # green | amber | cyan | red
    brain_mode: str = "groq_first"
    quota_text: str = "Groq 0/700 · Local 0"
    groq_used: int = 0
    groq_budget: int = 700
    dry_run: bool = True
    sleep_mode: bool = False  # False = Awake (standby), True = Asleep (continuous overnight auto-work)
    paused: bool = False
    stop_requested: bool = False
    voice_state: str = "off"  # off | listening | thinking | speaking
    voice_lang: str = "auto"  # auto | en | bn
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
            self.quota_text = f"Groq {groq_used}/{groq_budget} · Local {local_used}"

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


class _NotchPanel(AppKit.NSPanel):
    """Allow keyboard input when user clicks into the chat box, without stealing focus otherwise."""

    def canBecomeKeyWindow(self):
        return True


class _ClickThroughWebView(WebKit.WKWebView):
    """Ensure the very first mouse click triggers buttons immediately without needing a focus click."""

    def acceptsFirstMouse_(self, event):
        return True


class NotchIslandController(AppKit.NSObject):
    def initWithState_onModeChange_onVoiceToggle_onTextSend_onStopState_(
        self,
        state: HUDState,
        on_mode_change: Callable[[str], None] | None,
        on_voice_toggle: Callable[[], bool] | None,
        on_text_send: Callable[[str], None] | None,
        on_stop_state: Callable[[], None] | None,
    ):
        self = objc.super(NotchIslandController, self).init()
        if self is None:
            return None
        self.state = state
        self.on_mode_change = on_mode_change
        self.on_voice_toggle = on_voice_toggle
        self.on_text_send = on_text_send
        self.on_stop_state = on_stop_state
        self.expanded = False
        self.collapsed_live = False
        self.compact_w, self.compact_h = 548, 36
        self.compact_live_w, self.compact_live_h = 564, 148
        self.expand_w, self.expand_h = 800, 252
        # Fixed transparent NSPanel canvas — NEVER resized during expand/collapse (eliminates WKWebView flicker!)
        self.canvas_w, self.canvas_h = 808, 260
        self._ignoring_mouse = False
        self._opt_was_down = False
        self._last_opt_press_ts = 0.0
        self._last_app_check = 0.0
        self._last_net_check = 0.0
        self._build_panel()
        self._install_mouse_monitors()
        self._timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.09, self, "refreshTick:", None, True
        )
        return self

    def _visible_pill_rect(self):
        """Exact screen-coordinate rect of the currently visible island pill."""
        if self.expanded:
            w, h = self.expand_w, self.expand_h
        elif self.collapsed_live:
            w, h = self.compact_live_w, self.compact_live_h
        else:
            w, h = self.compact_w, self.compact_h
        return self._notch_frame(w, h)

    def _sync_mouse_hit_test(self):
        """Pass clicks through transparent area outside the visible pill while keeping the pill 100% clickable."""
        pt = AppKit.NSEvent.mouseLocation()
        inside = bool(Foundation.NSPointInRect(pt, self._visible_pill_rect()))
        want_ignore = not inside
        if want_ignore != self._ignoring_mouse:
            self._ignoring_mouse = want_ignore
            self.panel.setIgnoresMouseEvents_(want_ignore)

    def _install_mouse_monitors(self):
        """Track cursor for transparent click-through AND collapse on outside click."""
        click_mask = AppKit.NSEventMaskLeftMouseDown | AppKit.NSEventMaskRightMouseDown

        def _on_global_click(_event):
            if not self.expanded and not self.collapsed_live:
                return
            pt = AppKit.NSEvent.mouseLocation()
            if not Foundation.NSPointInRect(pt, self._visible_pill_rect()):
                self.expanded = False
                self.collapsed_live = False
                self._resize_panel()

        self._global_click_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            click_mask, _on_global_click
        )

        move_mask = AppKit.NSEventMaskMouseMoved | AppKit.NSEventMaskLeftMouseDragged
        self._global_move_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            move_mask, lambda _e: self._sync_mouse_hit_test()
        )
        self._local_move_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            move_mask, lambda e: (self._sync_mouse_hit_test(), e)[1]
        )

        # Global double-tap Option (⌥ ⌥) shortcut to toggle agent mic from ANY app
        def _on_flags_changed(event):
            flags = int(event.modifierFlags())
            opt_down = bool(flags & AppKit.NSEventModifierFlagOption)
            other_mods = bool(
                flags & (
                    AppKit.NSEventModifierFlagCommand
                    | AppKit.NSEventModifierFlagControl
                    | AppKit.NSEventModifierFlagShift
                )
            )
            if other_mods:
                self._opt_was_down = opt_down
                self._last_opt_press_ts = 0.0
                return
            if opt_down and not self._opt_was_down:
                now = time.time()
                if 0.04 < (now - self._last_opt_press_ts) <= 0.42:
                    self._last_opt_press_ts = 0.0
                    self._trigger_voice_hotkey()
                else:
                    self._last_opt_press_ts = now
            self._opt_was_down = opt_down

        def _on_any_keydown(_event):
            # Cancel double-Option if user pressed Option + another key
            self._last_opt_press_ts = 0.0

        self._global_flags_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, _on_flags_changed
        )
        self._local_flags_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, lambda e: (_on_flags_changed(e), e)[1]
        )
        self._global_key_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskKeyDown, _on_any_keydown
        )

    def _trigger_voice_hotkey(self):
        """Toggle agent mic cleanly via double-tap Option (⌥ ⌥) without stealing active app focus."""
        self.state.note_user_interaction()
        if not self.on_voice_toggle:
            return
        active = bool(self.on_voice_toggle())
        if active:
            if not self.expanded:
                self.collapsed_live = True
                self._resize_panel()
        else:
            self.collapsed_live = False
            self._resize_panel()

    def _notch_frame(self, w: float, h: float):
        screen = AppKit.NSScreen.mainScreen()
        sf = screen.frame()
        x = sf.origin.x + (sf.size.width - w) / 2.0
        y = sf.origin.y + sf.size.height - h
        return Foundation.NSMakeRect(x, y, w, h)

    def _build_panel(self):
        rect = self._notch_frame(self.canvas_w, self.canvas_h)
        mask = AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel
        panel = _NotchPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, mask, AppKit.NSBackingStoreBuffered, False
        )
        panel.setLevel_(AppKit.NSScreenSaverWindowLevel + 1)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(False)
        panel.setHidesOnDeactivate_(False)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
        )
        self.panel = panel

        config = WebKit.WKWebViewConfiguration.alloc().init()
        ucc = config.userContentController()
        ucc.addScriptMessageHandler_name_(self, "island")

        wv = _ClickThroughWebView.alloc().initWithFrame_configuration_(
            Foundation.NSMakeRect(0, 0, self.canvas_w, self.canvas_h), config
        )
        wv.setValue_forKey_(False, "drawsBackground")
        wv.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        self.webview = wv

        panel.setContentView_(wv)
        html = HUD_HTML.read_text(encoding="utf-8")
        wv.loadHTMLString_baseURL_(html, Foundation.NSURL.fileURLWithPath_(str(PROJECT_DIR)))
        panel.orderFrontRegardless()
        self._sync_mouse_hit_test()

    def _push_state_now(self):
        snap = self.state.snapshot()
        snap["expanded"] = self.expanded
        snap["collapsed_live"] = self.collapsed_live
        self.webview.evaluateJavaScript_completionHandler_(
            f"window.updateIsland && window.updateIsland({json.dumps(snap)});", None
        )

    def _resize_panel(self):
        # Never resize NSPanel — just push expanded/collapsed state immediately for locked 60/120fps CSS spring!
        self._push_state_now()
        self._sync_mouse_hit_test()

    def userContentController_didReceiveScriptMessage_(self, _ucc, message):
        body = message.body()
        action = body.get("action") if hasattr(body, "get") else None
        if action == "toggle_expand":
            self.expanded = not self.expanded
            if self.expanded:
                self.collapsed_live = False
            self._resize_panel()
        elif action == "toggle_voice":
            self.state.note_user_interaction()
            AppKit.NSApp.deactivate()
            if self.on_voice_toggle:
                active = bool(self.on_voice_toggle())
                if active and not self.expanded:
                    self.expanded = True
                    self.collapsed_live = False
                    self._resize_panel()
        elif action == "toggle_voice_compact":
            self.state.note_user_interaction()
            AppKit.NSApp.deactivate()
            if self.on_voice_toggle:
                active = bool(self.on_voice_toggle())
                if active and not self.expanded:
                    self.collapsed_live = True
                    self._resize_panel()
        elif action == "tuck_collapsed":
            if self.on_stop_state:
                self.on_stop_state()
            self.collapsed_live = False
            self._resize_panel()
        elif action == "toggle_sleep_mode":
            cur_asleep = self.state.snapshot()["sleep_mode"]
            new_asleep = not cur_asleep
            self.state.set_sleep_mode(new_asleep)
            self.state.add_log(
                "Mode -> ASLEEP (Continuous autonomous producer ON)"
                if new_asleep
                else "Mode -> AWAKE (Standby — autonomous loop paused)"
            )
            snap_now = self.state.snapshot()
            snap_now["expanded"] = self.expanded
            snap_now["collapsed_live"] = self.collapsed_live
            self.webview.evaluateJavaScript_completionHandler_(
                f"window.updateIsland && window.updateIsland({json.dumps(snap_now)});", None
            )
            AppKit.NSApp.deactivate()
        elif action == "toggle_lang":
            order = ("auto", "en", "bn")
            with self.state._lock:
                cur = self.state.voice_lang
                nl = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
                self.state.voice_lang = nl
            self.state.add_log(f"Voice lang -> {nl.upper()}")
            snap_now = self.state.snapshot()
            snap_now["expanded"] = self.expanded
            snap_now["collapsed_live"] = self.collapsed_live
            self.webview.evaluateJavaScript_completionHandler_(
                f"window.updateIsland && window.updateIsland({json.dumps(snap_now)});", None
            )
            AppKit.NSApp.deactivate()
        elif action == "set_mode":
            m = body.get("mode", "") if hasattr(body, "get") else ""
            if m in ("groq_first", "hybrid", "local_only"):
                with self.state._lock:
                    self.state.brain_mode = m
                if self.on_mode_change:
                    self.on_mode_change(m)
        elif action == "toggle_vision":
            with self.state._lock:
                self.state.vision_enabled = not self.state.vision_enabled
                v = self.state.vision_enabled
            self.state.add_log(f"Always-on Screen Vision -> {'ON' if v else 'AUTO'}")
        elif action == "send_text":
            self.state.note_user_interaction()
            AppKit.NSApp.deactivate()
            txt = body.get("text", "") if hasattr(body, "get") else ""
            if txt and self.on_text_send:
                self.on_text_send(str(txt))
        elif action == "focus_input":
            self.panel.makeKeyWindow()
        elif action == "toggle_pause":
            with self.state._lock:
                self.state.paused = not self.state.paused
                paused = self.state.paused
            self.state.add_log("Paused by user" if paused else "Resumed by user")
        elif action == "cycle_mode":
            order = ["groq_first", "hybrid", "local_only"]
            with self.state._lock:
                cur = self.state.brain_mode
                nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "groq_first"
                self.state.brain_mode = nxt
            self.state.add_log(f"Brain mode -> {nxt}")
            if self.on_mode_change:
                self.on_mode_change(nxt)
        elif action == "copy_text":
            txt = body.get("text", "") if hasattr(body, "get") else ""
            if txt:
                pb = AppKit.NSPasteboard.generalPasteboard()
                pb.clearContents()
                pb.setString_forType_(str(txt), AppKit.NSPasteboardTypeString)
                self.state.add_log("Copied selection to clipboard")
        elif action == "cancel_thinking":
            cb = getattr(self, "on_cancel_thinking", None)
            if cb:
                cb()
            self._push_state_now()
        elif action == "edit_last_input":
            cb = getattr(self, "on_edit_last_input", None)
            if cb:
                cb()
            if self.expanded:
                self.panel.makeKeyWindow()
            self._push_state_now()
        elif action == "stop_state":
            # Stop current voice/thinking/speaking state WITHOUT closing the Dynamic Island!
            was_voice = self.state.snapshot()["voice_state"] != "off"
            if self.on_stop_state:
                self.on_stop_state()
            with self.state._lock:
                self.state.paused = False
                self.state.voice_state = "off"
                if not was_voice and self.state.sleep_mode:
                    self.state.sleep_mode = False
                    self.state.status_text = "Awake · Standby"
                    self.state.status_color = "cyan"
                else:
                    self.state.status_text = "Asleep · Auto-Run" if self.state.sleep_mode else "Ready"
                    self.state.status_color = "green"
        elif action == "quit_app":
            with self.state._lock:
                self.state.stop_requested = True
            AppKit.NSApp.terminate_(None)

    def refreshTick_(self, _timer):
        now = time.time()
        self._sync_mouse_hit_test()
        # Hover-to-expand intentionally disabled (click notch to expand, click outside to collapse)

        # Lightweight offline check every 6s (auto-flags offline -> Local 4B)
        if now - self._last_net_check >= 6.0:
            self._last_net_check = now
            import socket
            def _probe():
                try:
                    socket.create_connection(("api.groq.com", 443), timeout=1.0).close()
                    off = False
                except OSError:
                    off = True
                with self.state._lock:
                    self.state.offline = off
            threading.Thread(target=_probe, daemon=True).start()

        # Live exact quota sync from logs/quota_state.json (skipped in pure Antigravity mode)
        if now - self._last_app_check >= 2.0:
            self._last_app_check = now
            try:
                cur_s = self.state.snapshot()
                if cur_s.get("brain_mode") != "antigravity":
                    qf = PROJECT_DIR / "logs" / "quota_state.json"
                    if qf.exists():
                        qd = json.loads(qf.read_text(encoding="utf-8"))
                        self.state.set_quota(int(qd.get("groq", 0)), cur_s["groq_budget"], int(qd.get("local", 0)))
            except Exception:
                pass
            snap0 = self.state.snapshot()
            if snap0["voice_state"] == "off" and not snap0["paused"] and not snap0["sleep_mode"]:
                cur = snap0["status_text"]
                if cur in ("Ready", "Idle — Ready", "Awake · Standby", "Queue empty — standing by") or cur.endswith("· Active"):
                    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                    if front and front.localizedName():
                        fname = str(front.localizedName()).replace(" IDE", "")
                        self.state.set_status(f"{fname} · Active", "green")

        snap = self.state.snapshot()
        snap["expanded"] = self.expanded
        snap["collapsed_live"] = self.collapsed_live
        js = f"window.updateIsland && window.updateIsland({json.dumps(snap)});"
        self.webview.evaluateJavaScript_completionHandler_(js, None)
        if snap["stop_requested"]:
            AppKit.NSApp.terminate_(None)


_ACTIVE_CONTROLLER = None


def _install_edit_menu(app) -> None:
    """Enable native Cmd+C / Cmd+V / Cmd+X / Cmd+A inside accessory WKWebView."""
    main_menu = AppKit.NSMenu.alloc().init()
    edit_item = AppKit.NSMenuItem.alloc().init()
    edit_menu = AppKit.NSMenu.alloc().initWithTitle_("Edit")
    for title, sel, key in [
        ("Cut", "cut:", "x"),
        ("Copy", "copy:", "c"),
        ("Paste", "paste:", "v"),
        ("Select All", "selectAll:", "a"),
    ]:
        mi = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, key)
        edit_menu.addItem_(mi)
    edit_item.setSubmenu_(edit_menu)
    main_menu.addItem_(edit_item)
    app.setMainMenu_(main_menu)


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
    global _ACTIVE_CONTROLLER
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    _install_edit_menu(app)
    controller = NotchIslandController.alloc().initWithState_onModeChange_onVoiceToggle_onTextSend_onStopState_(
        state, on_mode_change, on_voice_toggle, on_text_send, on_stop_state
    )
    controller.on_cancel_thinking = on_cancel_thinking
    controller.on_edit_last_input = on_edit_last_input
    _ACTIVE_CONTROLLER = controller

    if auto_close_sec is not None:
        def _auto_exit():
            time.sleep(auto_close_sec)
            with state._lock:
                state.stop_requested = True
        threading.Thread(target=_auto_exit, daemon=True).start()

    app.run()


if __name__ == "__main__":
    st = HUDState(status_text="Ready", status_color="green", dry_run=True)
    st.add_log("Notch Dynamic Island initialized")
    run_hud(st)
