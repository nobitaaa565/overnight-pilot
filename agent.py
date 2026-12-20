#!/usr/bin/env python3
"""
Overnight Autonomous Producer Loop (agent.py)

Connects ProducerEngine (Antigravity 4-Gate Math Reels + Gemini 2-Gate Stickman Shorts)
with mac_control.py, safety.py, memory.py (render.lock), and the Top-Notch Dynamic Island HUD:
  - Polls locally every ~8s (0 Groq tokens while Antigravity/Gemini is busy!)
  - Auto-approves safe permission cards within seconds; hard-blocks unsafe actions
  - Enforces max 3 refinement rounds per gate + 10-min stall guard
  - Serializes heavy MP4 renders across both apps via global render.lock (16 GB RAM safe)
  - Keeps Mac awake via `caffeinate -d` in --live mode and writes logs/morning_report.md
"""

import hashlib
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from brain import Brain
from hud import HUDState
from mac_control import (
    capture_app_window,
    click_approval_button,
    click_button,
    focus_chat_input,
    get_frontmost_app,
    get_running_app,
    get_ui_snapshot,
    paste_and_send,
    switch_app,
    verify_send_started,
)
from memory import (
    RecentVideosMemory,
    active_render_processes,
    pick_next_stickman_stories,
    release_render_lock,
)
from producer import (
    ProducerEngine,
    _resolve_stickman_out_dir,
    detect_gemini_state,
    inspect_latest_antigravity_transcript,
)
from safety import StallGuard, evaluate_popup, is_app_allowed

PROJECT_DIR = Path(__file__).resolve().parent
LOGS_DIR = PROJECT_DIR / "logs"
SCREENSHOTS_DIR = PROJECT_DIR / "screenshots"
STATE_FILE = PROJECT_DIR / "state.json"
STOP_FILE = PROJECT_DIR / "STOP"
REPORT_FILE = LOGS_DIR / "morning_report.md"


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"tasks": []}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def set_user_override(instruction: str = "", app: str = "auto", clear: bool = False) -> dict[str, Any] | None:
    """
    Tier-1 Priority Override: User's direct voice/typed instruction ALWAYS overwrites the default playbook.
    Inserts a `user_override` task at index 0 of state.json so it runs before handoff & roadmap.
    """
    state = load_state()
    if clear:
        state.pop("user_override", None)
        state["tasks"] = [t for t in state.get("tasks", []) if not (t.get("type") == "user_override" and t.get("status") != "done")]
        save_state(state)
        append_report("Cleared user override — returned to default playbook/roadmap.")
        return None

    clean = (instruction or "").strip()
    if not clean:
        return None

    low = clean.lower()
    if app == "auto" or not app:
        if "antigravity" in low or "anti-gravity" in low or "math" in low or "bengali" in low or "reel" in low:
            target_app = "Antigravity"
        elif "gemini" in low or "stickman" in low or "story" in low:
            target_app = "Gemini"
        else:
            front, _ = get_frontmost_app()
            target_app = "Antigravity" if "antigravity" in (front or "").lower() else "Gemini"
    else:
        target_app = "Antigravity" if "antigravity" in app.lower() else "Gemini"

    override_rec = {
        "instruction": clean,
        "app": target_app,
        "created_ts": time.time(),
    }
    state["user_override"] = override_rec

    # Insert high-priority override task at index 0 (ahead of any roadmap/handoff task)
    task = {
        "id": f"override-{target_app.lower()}-{int(time.time())}",
        "app": target_app,
        "type": "user_override",
        "allow_all_safe": True,
        "title": clean[:72],
        "instruction": clean,
        "gate": "OVERRIDE_START",
        "round": 0,
        "handoff_turns": 0,
        "status": "pending",
        "started_ts": time.time(),
        "last_sent_ts": 0.0,
    }
    state.setdefault("tasks", []).insert(0, task)
    save_state(state)
    append_report(f"USER OVERRIDE ({target_app}): {clean}")
    return task


def _speak_out_loud(text: str) -> None:
    """Speak a clear audio notification out loud (edge-tts Ava neural voice, offline macOS `say` fallback)."""
    clean = (text or "").strip()
    if not clean:
        return
    try:
        from voice import DEFAULT_VOICE, _synthesize_mp3
        mp3 = _synthesize_mp3(clean, DEFAULT_VOICE)
        if mp3 and mp3.exists():
            subprocess.run(["afplay", str(mp3)], check=False)
            mp3.unlink(missing_ok=True)
            return
    except Exception:
        pass
    subprocess.run(["say", clean], check=False)


def start_dynamic_go_along(
    app: str = "auto",
    note: str = "Go along dynamically & allow all safe permissions",
    stop_after_done: bool = False,
    notify_audio: bool = False,
) -> dict[str, Any]:
    """
    Start an immediate Dynamic Go-Along session on Gemini or Antigravity:
    continuously clicks all non-denied Allow/Run permissions and replies positively
    ('Yes, do that') to every checkpoint until the app confirms all tasks are done.
    If stop_after_done=True, skips the playbook, speaks an audio notification, and waits for the user.
    """
    state = load_state()
    if app == "auto" or not app:
        front, _ = get_frontmost_app()
        target_app = "Antigravity" if "antigravity" in (front or "").lower() else "Gemini"
    else:
        target_app = "Antigravity" if "antigravity" in app.lower() else "Gemini"

    # Update existing active handoff/dynamic task for this app if already running (preserve stop_after_done/notify_audio if already True!)
    for t in state.get("tasks", []):
        if t.get("app") == target_app and t.get("type") in ("handoff", "user_override") and t.get("status") in ("pending", "in_progress"):
            t["allow_all_safe"] = True
            if stop_after_done:
                t["stop_after_done"] = True
            if notify_audio:
                t["notify_audio"] = True
            save_state(state)
            append_report(f"Updated active {target_app} session (stop_after_done={t.get('stop_after_done')}, notify_audio={t.get('notify_audio')})")
            return t

    task = {
        "id": f"dynamic-{target_app.lower()}-{int(time.time())}",
        "app": target_app,
        "type": "handoff",
        "allow_all_safe": True,
        "stop_after_done": bool(stop_after_done),
        "notify_audio": bool(notify_audio),
        "title": note[:72],
        "gate": "HANDOFF_FOLLOW",
        "round": 0,
        "handoff_turns": 0,
        "status": "in_progress",
        "started_ts": time.time(),
        "last_sent_ts": 0.0,
    }
    state.setdefault("tasks", []).insert(0, task)
    save_state(state)
    append_report(f"Started DYNAMIC GO-ALONG mode on {target_app} (stop_after_done={stop_after_done}, notify_audio={notify_audio}): {note}")
    return task


def append_report(line: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not REPORT_FILE.exists():
        REPORT_FILE.write_text("# Overnight Producer Morning Report\n\n", encoding="utf-8")
    with REPORT_FILE.open("a", encoding="utf-8") as f:
        f.write(f"- **[{ts}]** {line}\n")


def _texts_signature(ui: dict[str, Any]) -> str:
    tail = "\n".join(ui.get("texts", [])[-10:])
    return hashlib.sha256(tail.encode("utf-8", errors="replace")).hexdigest()[:16]


def _find_approval_button(ui: dict[str, Any]) -> tuple[str | None, str]:
    """Detect interactive Allow/Approve/Run/Accept/Connect Folder cards (prefer exact bottommost buttons)."""
    btns = ui.get("buttons", [])
    tail_btns = btns[-18:] if len(btns) > 18 else btns
    exact_allow = (
        "allow",
        "allow once",
        "always allow",
        "allow always",
        "allow this conversation",
        "approve",
        "accept",
        "run",
        "run command",
        "connect folder",
        "allow network",
        "allow python packages",
    )
    deny_candidates = ("deny", "reject", "cancel", "decline")
    found_allow = None
    has_deny = False
    for b in reversed(tail_btns):
        bl = b.lower().strip()
        if found_allow is None and (bl in exact_allow or any(bl.startswith(k) for k in ("allow ", "approve", "connect folder", "run command"))):
            found_allow = b
        if bl in deny_candidates or any(bl.startswith(k) for k in deny_candidates):
            has_deny = True
    tail_texts = " | ".join(ui.get("texts", [])[-15:])
    if found_allow and (has_deny or "waiting for input" in tail_texts.lower()):
        return found_allow, tail_texts
    return None, ""


def _is_antigravity_busy(ui: dict[str, Any], tr: dict[str, Any]) -> bool:
    btns = [b.lower() for b in ui.get("buttons", [])]
    if any(k in b for b in btns for k in ("stop generating", "cancel generation", "stop")):
        return True
    if active_render_processes():
        return True
    if tr.get("found") and float(tr.get("mtime_age_s", 999)) < 6.0:
        return True
    return False


class OvernightAgent:
    def __init__(
        self,
        hud_state: HUDState,
        brain: Brain,
        dry_run: bool = True,
        poll_interval: int = 8,
        max_tasks: int = 20,
        auto_refill_stickman: bool = True,
        post_video_wait_sec: int = 300,
    ):
        self.hud = hud_state
        self.brain = brain
        self.memory = RecentVideosMemory()
        self.producer = ProducerEngine(brain=brain, memory=self.memory)
        self.dry_run = dry_run
        self.poll_interval = poll_interval
        self.max_tasks = max_tasks
        self.auto_refill_stickman = auto_refill_stickman
        self.post_video_wait_sec = max(0, int(post_video_wait_sec))
        self.stall_guard = StallGuard(max_identical_actions=4, stall_timeout_sec=600)
        self._caffeinate_proc: subprocess.Popen | None = None
        self._stable_sig: str = ""
        self._stable_hits: int = 0
        self._was_asleep: bool = False

    def _update_quota_hud(self) -> None:
        q = self.brain.quota.status()
        self.hud.set_quota(q["groq_used"], q["groq_budget"], q["local_used"])

    def _should_stop(self) -> bool:
        if STOP_FILE.exists():
            self.hud.add_log("STOP file detected — halting cleanly")
            return True
        return self.hud.snapshot()["stop_requested"]

    def _start_caffeinate(self) -> None:
        if not self.dry_run and self._caffeinate_proc is None:
            self._caffeinate_proc = subprocess.Popen(["caffeinate", "-d"])

    def _stop_caffeinate(self) -> None:
        if self._caffeinate_proc is not None:
            self._caffeinate_proc.terminate()
            self._caffeinate_proc = None

    def _send_to_app(self, app_name: str, text: str, fresh_chat: bool = False, task: dict[str, Any] | None = None) -> bool:
        if self.dry_run:
            self.hud.add_log(f"[DRY-RUN] Would send to {app_name}: {text[:55]}...")
            if task is not None:
                task["last_sent_ts"] = time.time()
            return True
        switch_app(app_name)
        if fresh_chat and app_name.lower() == "gemini":
            # Only open a New chat if the current chat does NOT already have the local workspace attached!
            # (Clicking New chat in Gemini desktop detaches `gemini-works +1` connected folders.)
            cur_ui = get_ui_snapshot("Gemini", max_nodes=2500, max_depth=28)
            has_workspace = any("gemini-works" in b.lower() for b in cur_ui.get("buttons", []))
            if not has_workspace:
                if click_button("Gemini", "New chat"):
                    time.sleep(1.1)
        prev_ui = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
        if task is not None:
            task["pre_send_sig"] = _texts_signature(prev_ui)
            task["last_sent_ts"] = time.time()
        self._stable_sig = ""
        self._stable_hits = 0
        focus_chat_input(app_name)
        ok = paste_and_send(text, press_enter=True, expected_app=app_name)
        if ok:
            verify_send_started(app_name, prev_ui, wait_sec=1.5)
        return ok

    def _check_live_handoff(self, state: dict[str, Any]) -> bool:
        """
        Before following the roadmap, inspect the last paragraph of the active Gemini / Antigravity
        output to see if the user is manually mid-task. If so, adopt & continue THAT live thread first!
        """
        # Tier 1: Never bury an active user_override or handoff task!
        for t in state.get("tasks", []):
            if t.get("type") in ("user_override", "handoff") and t.get("status") in ("pending", "in_progress"):
                return True

        front_app, _ = get_frontmost_app()
        front_l = (front_app or "").lower()
        order = ["Antigravity", "Gemini"] if "antigravity" in front_l else ["Gemini", "Antigravity"]

        for app_name in order:
            if get_running_app(app_name) is None:
                continue
            self.hud.set_status(f"Reading {app_name} output...", "amber")
            ui = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)
            has_popup = _find_approval_button(ui)[0] is not None
            if app_name == "Gemini":
                is_busy = has_popup or detect_gemini_state(ui, f"{Path.home()}/work/faceless-videos/stickman-shorts") == "WORKING"
            else:
                tr = inspect_latest_antigravity_transcript()
                is_busy = has_popup or _is_antigravity_busy(ui, tr)

            info = self.producer.detect_active_handoff(app_name, ui, is_busy=is_busy)
            if info.get("has_active_task"):
                summary = info.get("task_summary") or f"Live {app_name} session"
                waiting_for = info.get("waiting_for") or ""
                handoff_task = {
                    "id": f"handoff-{app_name.lower()}-{int(time.time())}",
                    "app": app_name,
                    "type": "handoff",
                    "allow_all_safe": True,
                    "title": summary,
                    "waiting_for": waiting_for,
                    "gate": "HANDOFF_FOLLOW",
                    "round": 0,
                    "handoff_turns": 0,
                    "status": "in_progress",
                    "started_ts": time.time(),
                    "last_sent_ts": 0.0,
                }
                state.setdefault("tasks", []).insert(0, handoff_task)
                save_state(state)
                msg = f"Adopted live {app_name} session from last output: {summary}"
                if waiting_for:
                    msg += f" ({waiting_for[:80]})"
                self.hud.add_log(msg)
                append_report(msg)
                self.hud.add_chat_message("ai", msg, meta=f"handoff · {app_name.lower()}")
                return True
        return False

    def _enqueue_next_stickman(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Auto-pick next Stickman story (Top-20 priority first, then sequential 1..75)."""
        stories = pick_next_stickman_stories(count=1, include_state_queue=True)
        if not stories:
            return None
        st = stories[0]
        task = {
            "id": st["slug"],
            "app": "Gemini",
            "type": "stickman",
            "story_number": st["story_number"],
            "title": st["title"],
            "slug": st["slug"],
            "priority_tier": st.get("priority_tier", "Top-20 Priority"),
            "out_dir": st["out_dir"],
            "gate": "START",
            "round": 0,
            "status": "pending",
        }
        state.setdefault("tasks", []).append(task)
        save_state(state)
        msg = f"Auto-queued [{task['priority_tier']}] Story #{st['story_number']}: {st['title']}"
        self.hud.add_log(msg)
        append_report(msg)
        return task

    def _step_task(self, task: dict[str, Any]) -> bool:
        """Execute one event-driven producer cycle. Returns True when task is done or skipped."""
        app_name = "Gemini" if "gemini" in str(task.get("app", "")).lower() else "Antigravity"
        task.setdefault("gate", "START")
        task.setdefault("round", 0)
        task.setdefault("started_ts", time.time())
        tid = task.get("id", task.get("slug", "task"))
        short_label = f"#{task.get('story_number')}" if task.get("story_number") else tid[:18]

        if not is_app_allowed(app_name):
            append_report(f"Blocked disallowed app '{app_name}' for `{tid}`")
            task["status"] = "needs_review"
            return True

        if get_running_app(app_name) is None:
            self.hud.set_status(f"Waiting: {app_name} closed", "amber")
            return False

        ui = get_ui_snapshot(app_name, max_nodes=2500, max_depth=28)

        # 1. Instant Permission Card Handler (0 LLM calls, safety.py hard DENY always enforced!)
        allow_btn, popup_txt = _find_approval_button(ui)
        if allow_btn:
            verdict, reason = evaluate_popup(popup_txt)
            # In Dynamic Go-Along / Override mode, allow any non-denied safe permission card
            allow_dynamic = bool(task.get("allow_all_safe")) and verdict == "review"
            self.hud.add_log(f"Popup [{app_name}] ({'allow-dynamic' if allow_dynamic else verdict}): {reason[:50]}")
            if verdict == "allow" or allow_dynamic:
                if not self.dry_run:
                    ok_click = click_approval_button(app_name, allow_btn)
                    append_report(f"Auto-approved `{allow_btn}` in {app_name} (clicked={ok_click}): {reason}")
                return False
            elif verdict == "deny":
                if not self.dry_run:
                    switch_app(app_name)
                    click_button(app_name, "Deny", button_only=True) or click_button(app_name, "Reject", button_only=True) or click_button(app_name, "Cancel", button_only=True)
                    append_report(f"BLOCKED unsafe popup in {app_name}: {reason}")
                task["status"] = "needs_review"
                release_render_lock(tid)
                return True

        # 2. Post-send cooldown + live generation check (0 LLM calls while generating/rendering!)
        is_handoff = task.get("type") in ("handoff", "user_override")
        is_override = task.get("type") == "user_override"
        last_sent = float(task.get("last_sent_ts", 0))
        since_send = (time.time() - last_sent) if last_sent > 0 else 9999.0
        if task["gate"] not in ("START", "OVERRIDE_START") and last_sent > 0 and since_send < 14.0:
            self.hud.set_status(f"{app_name} {short_label} · waiting", "amber")
            return False

        if app_name == "Gemini":
            out_dir = _resolve_stickman_out_dir(task)
            if not is_handoff and out_dir.exists():
                task["out_dir"] = str(out_dir)
            gstate = detect_gemini_state(ui, out_dir if not is_handoff else f"{Path.home()}/work/faceless-videos/stickman-shorts")
            if gstate == "WORKING" and task["gate"] not in ("START", "OVERRIDE_START"):
                self._stable_sig = ""
                self._stable_hits = 0
                self.hud.set_status(f"Gemini {short_label} · {'override' if is_override else ('live' if is_handoff else task['gate'])}", "amber")
                return False
        else:
            tr = inspect_latest_antigravity_transcript()
            if _is_antigravity_busy(ui, tr) and task["gate"] not in ("START", "OVERRIDE_START"):
                self._stable_sig = ""
                self._stable_hits = 0
                self.hud.set_status(f"Antigravity · {'override' if is_override else ('live' if is_handoff else task['gate'])}", "amber")
                return False

        # 3. Response arrival & stream-stability guard (prevents auditing stale or half-streamed replies!)
        # Note: On the very first handoff/override turn (last_sent == 0), proceed immediately!
        if task["gate"] not in ("START", "OVERRIDE_START", "GATE_3_RENDER", "GATE_4_RENDER") and (not is_handoff or last_sent > 0):
            cur_sig = _texts_signature(ui)
            pre_sig = task.get("pre_send_sig", "")
            # For Gate 2, disk preview PNGs also count as new progress
            has_disk_samples = False
            if app_name == "Gemini" and task["gate"] == "GATE_2_QC":
                pdir = _resolve_stickman_out_dir(task)
                has_disk_samples = pdir.exists() and len(list(pdir.glob("preview_sample_*.png"))) >= 4
            if pre_sig and cur_sig == pre_sig and not has_disk_samples and since_send < 240.0:
                self.hud.set_status(f"{app_name} {short_label} · thinking", "amber")
                return False
            if cur_sig != self._stable_sig:
                self._stable_sig = cur_sig
                self._stable_hits = 1
                self.hud.set_status(f"{app_name} {short_label} · streaming", "amber")
                return False
            self._stable_hits += 1
            if self._stable_hits < 2 and not has_disk_samples:
                return False

        # 4. Stall guard check
        ui_sig = f"{task['gate']}:{json.dumps(ui.get('buttons', []))}:{_texts_signature(ui)}"
        stalled, stall_reason = self.stall_guard.check_ui(ui_sig)
        if stalled and task["gate"] not in ("START", "GATE_3_RENDER", "GATE_4_RENDER"):
            append_report(f"Stall detected on `{tid}` ({app_name}, {task['gate']}): {stall_reason}")
            task["status"] = "needs_review"
            release_render_lock(tid)
            return True

        # 5. Capture fallback window screenshot only if text is sparse & call Trained ProducerEngine
        shot_str = None
        if task["gate"] != "START" and len(" ".join(ui.get("texts", []))) < 140:
            SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            shot = capture_app_window(app_name, SCREENSHOTS_DIR / f"{app_name.lower()}_{task['gate'].lower()}.png")
            shot_str = str(shot) if shot else None

        self.hud.set_status(f"Auditing {app_name} {short_label}", "amber")
        if is_override:
            result = self.producer.evaluate_user_override_turn(task, ui, window_screenshot=shot_str)
        elif is_handoff:
            result = self.producer.evaluate_handoff_turn(task, ui, window_screenshot=shot_str)
        elif app_name == "Gemini":
            result = self.producer.evaluate_gemini_gate(task, ui, window_screenshot=shot_str)
        else:
            result = self.producer.evaluate_antigravity_gate(task, ui, window_screenshot=shot_str)
        self._update_quota_hud()

        decision = result.get("decision", "wait")
        next_gate = result.get("next_gate", task["gate"])
        prompt_to_send = (result.get("prompt_to_send") or "").strip()
        reason = result.get("reason", "")

        if result.get("fingerprint"):
            fp = dict(task.get("fingerprint") or {})
            fp.update(result["fingerprint"])
            task["fingerprint"] = fp

        self.hud.add_log(f"[{app_name}/{task['gate']}] {decision}: {reason[:60]}")

        if decision == "wait":
            self.hud.set_status(f"{app_name} {short_label} · {task['gate']}", "cyan" if self.dry_run else "green")
            return False

        if decision == "mark_done":
            task["gate"] = "DONE"
            task["status"] = "done"
            release_render_lock(tid)
            append_report(f"COMPLETED `{tid}` ({app_name}): {reason}")
            self.hud.set_status(f"Done {short_label}", "green")
            self.hud.add_chat_message("ai", f"Completed {app_name} {short_label}: {reason}", meta="overnight · done")
            return True

        if decision == "push_back":
            task["round"] = int(task.get("round", 0)) + 1
            if task["round"] > 3:
                task["status"] = "needs_review"
                release_render_lock(tid)
                append_report(f"SKIPPED `{tid}` ({app_name} at {task['gate']}): exceeded 3 revision rounds ({reason})")
                return True
            if prompt_to_send:
                self._send_to_app(app_name, prompt_to_send, fresh_chat=False, task=task)
                append_report(f"Pushed back on `{tid}` ({app_name}, {task['gate']} r{task['round']}): {reason}")
            return False

        if decision in ("advance_gate", "answer_question"):
            is_fresh = (task["gate"] == "START") and (not is_handoff)
            if is_handoff:
                task["handoff_turns"] = int(task.get("handoff_turns", 0)) + 1
                if task["handoff_turns"] > 30:
                    task["status"] = "needs_review"
                    release_render_lock(tid)
                    append_report(f"Handoff `{tid}` reached 30-turn safety cap — flagged for review.")
                    return True
            sent_ok = True
            if prompt_to_send:
                sent_ok = self._send_to_app(app_name, prompt_to_send, fresh_chat=is_fresh, task=task)
                if not sent_ok:
                    self.hud.add_log(f"Send skipped/blocked for {app_name} — retrying next poll")
                    return False
            if decision == "advance_gate" and sent_ok:
                task["gate"] = next_gate
                task["round"] = 0
                self.stall_guard.reset()
                append_report(f"Advanced `{tid}` ({app_name}) -> `{next_gate}`: {reason}")
                self.hud.add_chat_message(
                    "ai",
                    f"{app_name} {short_label} -> {next_gate}: {reason}",
                    meta=f"auto · {next_gate.lower()}",
                )
            return False

        if decision == "needs_review":
            task["status"] = "needs_review"
            release_render_lock(tid)
            append_report(f"FLAGGED `{tid}` ({app_name}) for morning review: {reason}")
            return True

        return False

    def _wait_post_video_review(self, finished_task: dict[str, Any]) -> bool:
        """
        After a video finishes generating, wait `post_video_wait_sec` (default 5 min) for user review.
        If the user responds (talks/types in Dynamic Island, switches to Awake, or pauses), stop and
        stay in Awake standby. If there is no response after 5 minutes, return True to continue!
        """
        wait_s = self.post_video_wait_sec
        if wait_s <= 0:
            return True

        wait_start = time.time()
        label = f"#{finished_task.get('story_number')}" if finished_task.get("story_number") else finished_task.get("id", "video")
        mins = wait_s // 60
        append_report(f"Waiting {mins}m ({wait_s}s) for your review after finishing `{finished_task.get('id')}` before starting the next video.")
        self.hud.add_log(f"Finished {label} — waiting {mins}m for your response...")
        self.hud.add_chat_message(
            "ai",
            f"Finished {label}! Waiting {mins}:00 for your review — reply here, speak, or click Awake to pause, or I'll start the next video automatically.",
            meta="review window · 5m",
        )

        deadline = wait_start + wait_s
        while time.time() < deadline:
            if self._should_stop():
                return False
            snap = self.hud.snapshot()
            if not snap.get("sleep_mode") or snap.get("paused"):
                append_report("User paused or switched to Awake during 5-min review wait — holding next video.")
                return False
            if snap.get("voice_state") != "off" or float(snap.get("last_user_interaction_ts", 0)) > wait_start:
                self.hud.set_sleep_mode(False)
                self._stop_caffeinate()
                self._was_asleep = False
                append_report("User responded during 5-min review window — switched to Awake standby.")
                self.hud.add_log("Response detected — holding next video (Awake)")
                return False

            rem = max(0, int(deadline - time.time()))
            mm, ss = divmod(rem, 60)
            self.hud.set_status(f"Review wait {mm}:{ss:02d}", "cyan")
            time.sleep(1.0)

        append_report(f"No response after {mins}m review wait — continuing to the next video.")
        self.hud.add_log(f"No response after {mins}m — starting next video")
        return True

    def run(self) -> None:
        self._update_quota_hud()
        self.hud.add_log(f"Autonomous Producer ready ({'DRY-RUN' if self.dry_run else 'LIVE'} · {self.brain.mode})")
        completed = 0

        try:
            while not self._should_stop():
                snap = self.hud.snapshot()
                is_asleep = bool(snap.get("sleep_mode"))
                is_paused = bool(snap.get("paused"))

                if not is_asleep or is_paused:
                    if self._was_asleep:
                        self._stop_caffeinate()
                        self._was_asleep = False
                        append_report("Switched to AWAKE (standby) — paused continuous autonomous loop.")
                    time.sleep(1.0)
                    continue

                if not self._was_asleep:
                    self._start_caffeinate()
                    self._was_asleep = True
                    append_report("Switched to ASLEEP — continuous autonomous producer active.")
                    # Context-First Handoff: read the last paragraph of Gemini / Antigravity FIRST
                    # so if the user was generating manually, we continue along THEIR thread!
                    init_state = load_state()
                    self._check_live_handoff(init_state)

                state = load_state()
                pending = [t for t in state.get("tasks", []) if t.get("status") in ("pending", "in_progress")]

                if not pending:
                    if self.auto_refill_stickman and completed < self.max_tasks:
                        new_task = self._enqueue_next_stickman(state)
                        if new_task:
                            pending = [new_task]
                    if not pending:
                        self.hud.set_status("Asleep · All done", "green")
                        time.sleep(self.poll_interval)
                        continue

                if completed >= self.max_tasks:
                    self.hud.set_status(f"Finished {completed} tasks", "green")
                    append_report(f"Reached max_tasks ({self.max_tasks}) cleanly.")
                    self.hud.set_sleep_mode(False)
                    self._stop_caffeinate()
                    self._was_asleep = False
                    continue

                task = pending[0]
                task["status"] = "in_progress"
                save_state(state)

                done = self._step_task(task)
                save_state(state)
                if done:
                    completed += 1
                    self.stall_guard.reset()
                    if task.get("status") == "done":
                        app_label = task.get("app", "the app")
                        if task.get("notify_audio") or task.get("stop_after_done"):
                            alert_msg = f"I have finished everything with {app_label}. What else would you like me to do?"
                            self.hud.add_chat_message("ai", alert_msg, meta="audio alert · done")
                            self.hud.add_log(f"Spoken alert: finished with {app_label}")
                            append_report(f"Spoke audio alert & stopped after {app_label} finished (no playbook follow-up).")
                            _speak_out_loud(alert_msg)
                        if task.get("stop_after_done"):
                            self.hud.set_sleep_mode(False)
                            self._stop_caffeinate()
                            self._was_asleep = False
                            continue
                        if completed < self.max_tasks:
                            self._wait_post_video_review(task)
                            continue

                # Longer calm poll while actively rendering MP4, fast 8s poll otherwise (0 LLM tokens!)
                wait_s = 20 if task.get("gate") in ("GATE_3_RENDER", "GATE_4_RENDER") else self.poll_interval
                for _ in range(wait_s):
                    snap_w = self.hud.snapshot()
                    if self._should_stop() or snap_w["paused"] or not snap_w["sleep_mode"]:
                        break
                    time.sleep(1.0)
        except Exception as e:
            self.hud.set_status(f"Error: {str(e)[:36]}", "red")
            self.hud.add_log(f"Error: {e}")
            append_report(f"Overnight loop error: {e}")
        finally:
            self._stop_caffeinate()
            release_render_lock()
            self.hud.add_log("Producer stopped cleanly")
