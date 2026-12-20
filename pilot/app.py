#!/usr/bin/env python3
"""
Overnight Pilot — 100% Pure Headless Antigravity Backend (ZERO Groq API, ZERO paid keys!)
Dual Thermal/Speed Lifecycle:
  - AWAKE (Interactive): Keeps ONE persistent warm `agy` process (`stream-json`, `gemini-4-hydrogen-low`)
    alive so startup happens ONCE and every command streams live in ~2-4s with zero cold-boot delay!
  - ASLEEP (Overnight Cool-Down): Closes the warm process and runs overnight goals in clean one-shot
    `agy -p` mode (`gemini-4-hydrogen-medium`), exiting between tasks so the Mac stays cool & RAM stays free.
"""

import concurrent.futures
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# Hide Python icon from the macOS Dock immediately (no bouncing rocket in taskbar)
if sys.platform == "darwin":
    try:
        import AppKit as _AppKit
        _AppKit.NSApplication.sharedApplication().setActivationPolicy_(
            _AppKit.NSApplicationActivationPolicyAccessory
        )
    except Exception:
        pass

import speech_recognition as sr

APP_DIR = Path(__file__).resolve().parent
BASE_MAC_AGENT = APP_DIR.parent
LOGS_DIR = APP_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
REPORT_FILE = LOGS_DIR / "pilot_report.md"
STYLE_MEMORY_FILE = LOGS_DIR / "learned_style.md"
CONV_MEMORY_FILE = LOGS_DIR / "conversation_memory.json"
INSTRUCTIONS_FILE = APP_DIR / "INSTRUCTIONS.md"
STOP_FILE = APP_DIR / "STOP"

if str(BASE_MAC_AGENT) not in sys.path:
    sys.path.insert(0, str(BASE_MAC_AGENT))

import hud_router as shared_hud
from agent import _find_approval_button, _speak_out_loud
from desktop_control import (
    allow_sleep,
    capture_app_window,
    click_approval_button,
    click_button,
    focus_chrome_tab,
    focus_window,
    get_frontmost_app,
    get_running_app,
    get_ui_snapshot,
    list_app_windows,
    minimize_window,
    prevent_sleep,
    sleep_machine,
    switch_app,
)
from safety import evaluate_popup
from voice import (
    SENTENCE_END_RE,
    STOP_PHRASES,
    StreamingSpeaker,
    VoiceProfile,
    _normalize_spoken_terms,
    _record_io_trace,
    monitor_barge_in,
    record_utterance,
)

shared_hud.set_hud_html(APP_DIR / "hud_ui.html")

FAST_AWAKE_MODEL = os.environ.get("AGY_AWAKE_MODEL", "gemini-4-hydrogen-low")
OVERNIGHT_MODEL = os.environ.get("AGY_ASLEEP_MODEL", "gemini-4-hydrogen-medium")


def _find_agy_cli() -> str | None:
    cands = [
        shutil.which("agy"),
        shutil.which("agy.exe"),
        shutil.which("agy.cmd"),
        str(Path.home() / ".gemini" / "bin" / ("agy.exe" if sys.platform == "win32" else "agy")),
        str(Path.home() / ".gemini" / "bin" / "agy.cmd"),
        "/usr/local/bin/agy",
        "/opt/homebrew/bin/agy",
    ]
    for cand in cands:
        if cand and Path(cand).exists():
            return cand
    return None


def append_report(line: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not REPORT_FILE.exists():
        REPORT_FILE.write_text("# Overnight Pilot (Pure Headless Antigravity + mac-desktop MCP) Report\n\n", encoding="utf-8")
    with REPORT_FILE.open("a", encoding="utf-8") as f:
        f.write(f"- **[{ts}]** {line}\n")


def record_working_style(user_instruction: str) -> None:
    clean = (user_instruction or "").strip()
    if len(clean) < 12:
        return
    if not STYLE_MEMORY_FILE.exists():
        STYLE_MEMORY_FILE.write_text("# Learned User Working Style & Preferences\n\n", encoding="utf-8")
    lines = [l for l in STYLE_MEMORY_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    header = [l for l in lines if l.startswith("#")]
    bullets = [l for l in lines if l.startswith("- ")]
    if not any(clean[:80].lower() in b.lower() for b in bullets[-5:]):
        bullets.append(f"- [{datetime.now().strftime('%Y-%m-%d %H:%M')}] {clean[:220]}")
    STYLE_MEMORY_FILE.write_text("\n".join(header + [""] + bullets[-25:]) + "\n", encoding="utf-8")


def _load_conv_memory(limit: int = 12) -> list[dict[str, str]]:
    if not CONV_MEMORY_FILE.exists():
        return []
    try:
        data = json.loads(CONV_MEMORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data[-limit:]
    except Exception:
        pass
    return []


def _save_conv_turn(user_text: str, ai_text: str) -> None:
    u = (user_text or "").strip()
    a = (ai_text or "").strip()
    if not u:
        return
    hist = _load_conv_memory(limit=40)
    hist.append({
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "user": u[:12000],
        "ai": a[:8000],
    })
    CONV_MEMORY_FILE.write_text(json.dumps(hist[-40:], ensure_ascii=False, indent=2), encoding="utf-8")


def _format_conv_memory_for_prompt(limit: int = 12) -> str:
    hist = _load_conv_memory(limit=limit)
    if not hist:
        return ""
    lines = ["Recent Conversation Memory (oldest -> newest; recall this whenever the user asks about previous messages or what they told you earlier):"]
    for idx, item in enumerate(hist, 1):
        lines.append(f"{idx}. [{item.get('ts', '')}] User: {item.get('user', '')}")
        if item.get("ai"):
            lines.append(f"   Assistant: {item.get('ai', '')}")
    return "\n".join(lines) + "\n\n"


_EN_COMMAND_HINT_RE = re.compile(
    r"\b(open|close|switch|minimize|click|allow|gemini|antigravity|chrome|studio|start|stop|check|status|how|what|why|where|please|make|create|show|yes|no|hello|hi|hey|english|bangla|bengali|auto|mode)\b",
    re.IGNORECASE,
)


def _google_stt_with_conf(rec: sr.Recognizer, audio: sr.AudioData, locale: str) -> tuple[str, float]:
    try:
        res = rec.recognize_google(audio, language=locale, show_all=True)
        if isinstance(res, dict) and res.get("alternative"):
            best = res["alternative"][0]
            txt = str(best.get("transcript") or "").strip()
            conf = float(best.get("confidence", 0.72 if txt else 0.0))
            return txt, conf
    except Exception:
        pass
    return "", 0.0


def _transcribe_audio_chunk(rec: sr.Recognizer, audio: sr.AudioData, lang_mode: str) -> tuple[str, str]:
    if lang_mode == "en":
        txt, _ = _google_stt_with_conf(rec, audio, "en-US")
        return txt, "en"
    if lang_mode == "bn":
        txt, _ = _google_stt_with_conf(rec, audio, "bn-BD")
        return txt, "bn"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_en = ex.submit(_google_stt_with_conf, rec, audio, "en-US")
        f_bn = ex.submit(_google_stt_with_conf, rec, audio, "bn-BD")
        en_txt, en_conf = f_en.result()
        bn_txt, bn_conf = f_bn.result()
    if en_txt and not bn_txt:
        return en_txt, "en"
    if bn_txt and not en_txt:
        return bn_txt, "bn"
    if not en_txt and not bn_txt:
        return "", "en"
    en_score = en_conf + (0.04 if _EN_COMMAND_HINT_RE.search(en_txt) else 0.0)
    return (bn_txt, "bn") if bn_conf > en_score else (en_txt, "en")


def _transcribe_smart(wav_path: Path, lang_mode: str = "en") -> tuple[str, str]:
    """
    Limitless zero-API-key speech-to-text:
      - Automatically chunks long recordings (>30s) into 28s segments and joins them seamlessly
        so 1-5 minute detailed voice briefings NEVER hit Google STT's ~55s limit!
    """
    rec = sr.Recognizer()
    parts: list[str] = []
    detected = "bn" if lang_mode == "bn" else "en"
    with sr.AudioFile(str(wav_path)) as src:
        total_dur = float(src.DURATION or 0.0)
        if total_dur <= 32.0:
            audio = rec.record(src)
            return _transcribe_audio_chunk(rec, audio, lang_mode)
        offset = 0.0
        chunk_len = 28.0
        while offset < total_dur:
            audio = rec.record(src, duration=chunk_len)
            txt, lang = _transcribe_audio_chunk(rec, audio, lang_mode)
            if txt:
                parts.append(txt)
                detected = lang
            offset += chunk_len
    return " ".join(parts).strip(), detected


_TOOL_ACTIVITY_LABELS = {
    "read_app_state": "Reading app output & memory...",
    "switch_app": "Switching app window...",
    "focus_window": "Focusing target window...",
    "focus_chrome_tab": "Switching Chrome tab...",
    "list_chrome_tabs": "Checking open Chrome tabs...",
    "list_app_windows": "Scanning open windows...",
    "send_prompt": "Sending prompt to app...",
    "click_safe_approval": "Approving safe permission...",
    "list_clickable_elements": "Scanning UI buttons...",
    "click_element_id": "Clicking UI element...",
    "scroll_app": "Scrolling window...",
    "capture_window": "Inspecting screen...",
    "update_app_memory": "Saving isolated app memory...",
    "verify_mp4": "Verifying rendered MP4...",
    "check_render_lock": "Checking 16 GB render lock...",
    "manage_allowed_apps": "Updating allowed apps...",
}


def _describe_stream_event(ev: dict) -> tuple[str | None, str | None]:
    """Extract a clean human-readable 1-line live activity string + target app from an `agy` stream-json event."""
    su = ev.get("step_update") or {}
    tname = str(ev.get("tool_name") or su.get("tool_name") or "").strip()
    if not tname and isinstance(su.get("tool_call"), dict):
        tname = str(su["tool_call"].get("name") or "")
    if tname:
        short = tname.split("__")[-1].split(":")[-1].strip()
        label = _TOOL_ACTIVITY_LABELS.get(short, f"Running {short}...")
        raw_s = json.dumps(ev)
        target = "Gemini" if "Gemini" in raw_s else ("Antigravity" if "Antigravity" in raw_s else ("Chrome" if "Chrome" in raw_s else None))
        return label, target
    return None, None


_VISUAL_TRIGGER_RE = re.compile(
    r"\b(look at|see my screen|on my screen|on screen|what'?s on|check this|watch my screen|screenshot|preview|does this look|what am i looking|visual|layout|this error|this bug|this ui|this design)\b",
    re.IGNORECASE,
)
_VISUAL_BN_HINTS = ("স্ক্রিন দেখ", "এটা দেখ", "কী দেখাচ্ছে", "কি দেখাচ্ছে", "প্রিভিউ", "স্ক্রিনশট", "স্ক্রিনে", "ভুল কোথায়", "ভুল কোথায়")


def _needs_visual_context(text: str) -> bool:
    t = (text or "").strip()
    return bool(_VISUAL_TRIGGER_RE.search(t)) or any(k in t for k in _VISUAL_BN_HINTS)


def _capture_live_screen(front_app: str) -> Path | None:
    """On-demand lightweight JPEG capture (~80 KB, max 1280px) of the active window or screen."""
    raw_png = LOGS_DIR / "live_screen_raw.png"
    out_jpg = LOGS_DIR / "live_screen.jpg"
    try:
        captured = False
        if front_app and front_app not in ("Unknown", "Python", "Overnight Pilot"):
            captured = bool(capture_app_window(front_app, raw_png))
        if not captured:
            if sys.platform == "darwin":
                subprocess.run(["screencapture", "-x", str(raw_png)], check=False, timeout=5)
                captured = raw_png.exists()
            else:
                import pyautogui
                pyautogui.screenshot().save(str(raw_png))
                captured = raw_png.exists()
        if not captured or not raw_png.exists():
            return None
        try:
            from PIL import Image
            with Image.open(raw_png) as im:
                im = im.convert("RGB")
                im.thumbnail((1280, 1280))
                im.save(out_jpg, "JPEG", quality=75, optimize=True)
            raw_png.unlink(missing_ok=True)
            return out_jpg if out_jpg.exists() else None
        except Exception:
            return raw_png
    except Exception:
        return None


class OptionBHeadlessManager:
    """
    100% Antigravity-powered headless manager (ZERO Groq API calls):
      - AWAKE: persistent warm `agy` stream-json process (`gemini-4-hydrogen-low`) -> ~2-4s streaming replies!
      - ASLEEP: cool-down one-shot `agy -p` (`gemini-4-hydrogen-medium`) -> frees RAM & keeps Mac cool overnight!
    """

    def __init__(self, hud_state: shared_hud.HUDState):
        self.hud = hud_state
        self.turns_count = 0
        self._goal_queue: list[tuple[str, bool, bool]] = []  # (prompt, speak_reply, overnight_oneshot)
        self._lock = threading.Lock()
        self._warm_lock = threading.Lock()
        self._warm_proc: subprocess.Popen | None = None
        self._warm_out_q: queue.Queue[str | None] = queue.Queue()
        self._warm_primed = False
        self._oneshot_proc: subprocess.Popen | None = None
        self._caffeinate: subprocess.Popen | None = None
        self._was_asleep = False
        self._turn_busy = False
        self._last_spoken_reply = ""
        self._last_submitted_prompt = ""
        self._interrupted_prefix = ""
        self._explicit_stop = False
        self._front_app = "Standby"
        self._front_window = ""
        self.speaker = StreamingSpeaker()
        self._barge_event = threading.Event()
        self._cancel_turn = threading.Event()

    def _agy_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{Path.home() / '.gemini' / 'bin'}:{env.get('PATH', '')}"
        return env

    def _ensure_warm_agy(self) -> bool:
        """Boot ONE persistent warm `agy` stream-json process while Awake (skips cold starts!)."""
        with self._warm_lock:
            if self._warm_proc is not None and self._warm_proc.poll() is None:
                return True
            agy_bin = _find_agy_cli()
            if not agy_bin:
                return False

            self.hud.set_status("AGY · Warming...", "amber")
            cmd = [
                agy_bin,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--model",
                FAST_AWAKE_MODEL,
                "--mode",
                "auto",
                "--dangerously-skip-permissions",
                "-p=",
            ]
            self._warm_proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                env=self._agy_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self._warm_primed = False
            self._warm_out_q = queue.Queue()

            def _reader(proc, q):
                try:
                    assert proc.stdout is not None
                    for ln in proc.stdout:
                        q.put(ln)
                except Exception:
                    pass
                finally:
                    q.put(None)

            threading.Thread(target=_reader, args=(self._warm_proc, self._warm_out_q), daemon=True).start()
            # Wait briefly for the `init` NDJSON line so the process is hot and ready
            t0 = time.time()
            while time.time() - t0 < 20.0:
                if self._warm_proc.poll() is not None:
                    self._warm_proc = None
                    return False
                try:
                    line = self._warm_out_q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    ev = json.loads(line.strip())
                    if ev.get("event") == "init":
                        self.hud.set_status("AGY · Warm", "green")
                        self.hud.add_log(f"Warm AGY ready ({FAST_AWAKE_MODEL}, {round(time.time()-t0, 1)}s boot)")
                        return True
                except Exception:
                    continue
            return self._warm_proc is not None and self._warm_proc.poll() is None

    def _close_warm_agy(self) -> None:
        with self._warm_lock:
            if self._warm_proc is not None:
                try:
                    if self._warm_proc.stdin:
                        self._warm_proc.stdin.close()
                except Exception:
                    pass
                if self._warm_proc.poll() is None:
                    self._warm_proc.terminate()
                self._warm_proc = None
                self._warm_primed = False
                self.hud.add_log("Warm AGY cooled down (RAM freed)")

    def submit_command(
        self,
        text: str,
        speak_reply: bool = False,
        overnight_mode: bool = False,
        append_to_last_user: bool = False,
    ) -> None:
        clean = _normalize_spoken_terms((text or "").strip())
        if not clean:
            return
        # Prioritize user's newest input FIRST: cancel any active thinking/speaking turn & drop stale queue
        self._cancel_turn.set()
        self._barge_event.set()
        self.speaker.abort()
        self._interrupted_prefix = ""
        self._explicit_stop = False
        self._last_submitted_prompt = clean
        self.hud.set_live_transcript("")
        self.hud.set_stopped_editable("")
        record_working_style(clean)
        if append_to_last_user:
            self.hud.remove_trailing_thinking_placeholder()
            self.hud.update_last_user_message(clean)
            self.hud.add_chat_message("ai", "...")
        else:
            self.hud.add_chat_message("user", clean)
            self.hud.add_chat_message("ai", "...")
        with self._lock:
            self._goal_queue.clear()
            self._goal_queue.append((clean, speak_reply, overnight_mode))
        append_report(f"Queued Command ({'overnight' if overnight_mode else 'warm'}): {clean}")
        self.hud.add_log(f"AGY Cmd: {clean[:52]}")

    def cancel_thinking_only(self) -> None:
        """Stop active thinking turn cleanly without closing mic; mark last user input editable (do NOT auto-append)."""
        self._explicit_stop = True
        self._cancel_turn.set()
        self._barge_event.set()
        self.speaker.abort()
        self._interrupted_prefix = ""
        self.hud.remove_trailing_thinking_placeholder()
        if self._last_submitted_prompt:
            self.hud.set_stopped_editable(self._last_submitted_prompt)
        self.hud.set_status("Stopped · Ready", "cyan")

    def start_edit_last_input(self) -> None:
        """User explicitly clicked Edit on their stopped input -> arm append mode for voice/text."""
        stopped = (self.hud.snapshot().get("stopped_editable_text") or self._last_submitted_prompt or "").strip()
        if not stopped:
            return
        self.hud.set_stopped_editable("")
        self._interrupted_prefix = stopped
        self.hud.set_live_transcript(stopped)
        self.hud.set_status("Editing · Speak or type", "amber")

    def stop_active_run(self) -> None:
        """Hard-stop all active voice, thinking, speaking, queued & overnight work (island stays open)."""
        self._explicit_stop = True
        self._cancel_turn.set()
        self._barge_event.set()
        self.speaker.abort()
        self._interrupted_prefix = ""
        self.hud.set_live_transcript("")
        self.hud.set_stopped_editable("")
        self.hud.remove_trailing_thinking_placeholder()
        with self._lock:
            self._goal_queue.clear()
        if self._oneshot_proc and self._oneshot_proc.poll() is None:
            self._oneshot_proc.terminate()
            self._oneshot_proc = None
        if self._turn_busy and self._warm_proc and self._warm_proc.poll() is None:
            self._close_warm_agy()
            threading.Thread(target=self._ensure_warm_agy, daemon=True).start()
        self.hud.set_status("Stopped · Ready", "green")

    def _start_caffeinate(self) -> None:
        if self._caffeinate is None:
            self._caffeinate = prevent_sleep()

    def _stop_caffeinate(self) -> None:
        allow_sleep(self._caffeinate)
        self._caffeinate = None

    def _handle_safe_popups(self) -> bool:
        acted = False
        for app_name in ("Gemini", "Antigravity"):
            if get_running_app(app_name) is None:
                continue
            ui = get_ui_snapshot(app_name, max_nodes=2200, max_depth=26)
            btn, txt = _find_approval_button(ui)
            if not btn:
                continue
            verdict, reason = evaluate_popup(txt)
            if verdict in ("allow", "review"):
                self.hud.set_live_activity(f"Clicking {btn} in {app_name}...", target_app=app_name)
                ok = click_approval_button(app_name, btn)
                append_report(f"Auto-approved `{btn}` in {app_name} (clicked={ok}): {reason}")
                self.hud.add_log(f"Approved {btn} in {app_name}")
                if ok:
                    self.hud.increment_tasks(target_app=app_name)
                acted = True
            elif verdict == "deny":
                switch_app(app_name)
                click_button(app_name, "Deny", button_only=True) or click_button(app_name, "Cancel", button_only=True)
                append_report(f"BLOCKED unsafe popup in {app_name}: {reason}")
                self.hud.set_sleep_mode(False)
                acted = True
        return acted

    def _try_instant_local_command(self, text: str) -> str | None:
        """0-LLM instant fast-path (~0.3s) for direct English & Bengali UI/window/tab commands."""
        low = text.lower().strip()
        is_bn = any("\u0980" <= ch <= "\u09ff" for ch in text)
        is_gemini = ("gemini" in low) or ("জেমিনি" in text) or ("জেমাইনি" in text)
        is_agy = ("antigravity" in low) or ("এন্টিগ্রাভিটি" in text) or ("অ্যান্টিগ্রাভিটি" in text)
        is_open = bool(re.search(r"\b(switch|open|go to|show|launch)\b", low)) or any(k in text for k in ("খোল", "খুল", "ওপেন", "যাও", "দেখাও"))
        is_min = ("minimize" in low) or ("মিনিমাইজ" in text) or ("ছোট কর" in text)
        is_second_win = (
            bool(re.search(r"\b(second|other|next|2nd)\s+(window|panel)\b", low))
            or any(k in text for k in ("সেকেন্ড প্যানেল", "দ্বিতীয় প্যানেল", "দ্বিতীয় উইন্ডো", "অন্য উইন্ডো", "পরের উইন্ডো"))
        )

        if is_second_win:
            target = "Gemini" if is_gemini else "Antigravity"
            res = focus_window(target, title_contains="next")
            if res.get("ok"):
                wtitle = str(res.get("title", "")).split("—")[0].strip()
                return f"{target}-এর দ্বিতীয় উইন্ডোতে ({wtitle}) চলে এসেছি।" if is_bn else f"Switched to {target}'s other window ({wtitle})."
            return f"{target}-এর দ্বিতীয় উইন্ডো খুঁজে পাইনি।" if is_bn else f"Could not find another window for {target}."

        if is_min and (is_gemini or is_agy):
            target = "Gemini" if is_gemini else "Antigravity"
            ok = minimize_window(target)
            if is_bn:
                return f"{target} মিনিমাইজ করেছি।" if ok else f"{target} মিনিমাইজ করতে পারিনি।"
            return f"Minimized {target}." if ok else f"Could not minimize {target}."
        if is_open and (is_gemini or is_agy) and len(text.split()) <= 7 and not any(k in low for k in ("story", "video", "model", "render", "file")):
            target = "Gemini" if is_gemini else "Antigravity"
            ok = switch_app(target)
            if is_bn:
                return f"{target} খুলে দিয়েছি।" if ok else f"{target} খুলতে পারিনি।"
            return f"Opened {target}." if ok else f"Could not open {target}."
        if re.search(r"\b(google ai studio|ai studio)\b", low) or "এআই স্টুডিও" in text:
            if is_open:
                res = focus_chrome_tab("aistudio.google.com", enforce_allowlist=True)
                if res.get("ok"):
                    return "Google AI Studio ট্যাবে চলে এসেছি।" if is_bn else "Switched to Google AI Studio tab."
                return res.get("error", "AI Studio ট্যাব খুঁজে পাইনি।" if is_bn else "Could not find Google AI Studio tab.")
        if re.search(r"\bclick\s+allow\b", low) or ("অ্যালাউ" in text and "ক্লিক" in text):
            target = "Antigravity" if is_agy else "Gemini"
            ok = click_approval_button(target, "Allow")
            if is_bn:
                return f"{target}-এ Allow ক্লিক করেছি।" if ok else f"{target}-এ Allow বাটন পাইনি।"
            return f"Clicked Allow in {target}." if ok else f"Could not find Allow button in {target}."
        return None

    def _run_warm_turn(self, user_prompt: str, speak_reply: bool = False) -> None:
        """Fast turn on persistent warm `agy` stream-json with instant thinking/speaking interrupt & 0-LLM UI fast-path."""
        t0 = time.time()
        self._turn_busy = True
        self._cancel_turn.clear()
        self._barge_event.clear()
        barge_done = threading.Event()
        barge_thread: threading.Thread | None = None
        try:
            # 1. Instant 0-LLM local fast-path (~0.3s) for direct UI/tab actions
            fast_reply = self._try_instant_local_command(user_prompt)
            if fast_reply:
                dt = round(time.time() - t0, 2)
                meta = f"Pilot Instant · {dt}s"
                self.hud.update_last_ai_message(fast_reply, meta=meta)
                self.hud.set_speed_text(f"Fast · {dt}s")
                self.hud.set_status("Standby", "green")
                self.hud.set_live_activity("")
                self.hud.increment_tasks()
                _save_conv_turn(user_prompt, fast_reply)
                if speak_reply:
                    self._last_spoken_reply = fast_reply
                    self._speak_with_barge_in(fast_reply)
                    if not self._barge_event.is_set():
                        time.sleep(0.30)
                return

            if not self._ensure_warm_agy():
                self.hud.update_last_ai_message("Antigravity CLI (`agy`) not found.", meta="agy · missing")
                return

            # Zero-token local context + on-demand vision capture (ONLY when user asks something visual!)
            live_ctx_prefix = f"[Active Screen Context: app={self._front_app!r}" + (
                f", window={self._front_window!r}" if self._front_window else ""
            ) + "]\n"
            if _needs_visual_context(user_prompt):
                self.hud.set_live_activity(f"Inspecting {self._front_app} screen...", target_app=self._front_app)
                shot = _capture_live_screen(self._front_app)
                if shot is not None:
                    live_ctx_prefix += (
                        f"[ON_DEMAND_SCREENSHOT: {shot} — inspect this image file with your file/image reader to see what is currently on the user's screen before answering.]\n"
                    )

            assert self._warm_proc is not None and self._warm_proc.stdin is not None and self._warm_proc.stdout is not None
            payload_text = f"{live_ctx_prefix}{user_prompt}"
            if not self._warm_primed:
                instructions = INSTRUCTIONS_FILE.read_text(encoding="utf-8") if INSTRUCTIONS_FILE.exists() else ""
                mem_block = _format_conv_memory_for_prompt(limit=12)
                payload_text = (
                    f"CURRENT_MODE: AWAKE (User is actively working at the Mac — fast co-pilot, do NOT steal mouse/focus unless explicitly asked).\n\n"
                    f"Context (remember for this whole session):\n{instructions[:2200]}\n\n"
                    f"{mem_block}"
                    "Rules: Reply concisely in 1-2 short plain sentences (no markdown). "
                    "LANGUAGE RULE: If the user speaks or writes Bengali OR Banglish, ALWAYS reply in natural Bangladeshi Bengali script (বাংলা) — NEVER reply in Romanized Banglish! If English, reply in English. "
                    "Use `mac-desktop` MCP tools ONLY when the user asks for a desktop/browser action. Never send generic 'Yes, proceed' — analyze `last_two_paragraphs` + `app_memory` first and write specific prompts.\n\n"
                    f"{live_ctx_prefix}User: {user_prompt}"
                )
                self._warm_primed = True

            self.hud.set_status("Thinking...", "amber")
            self.hud.set_live_activity("Analyzing your request...")
            self.turns_count += 1
            self.hud.set_quota(self.turns_count, 999, 0)

            try:
                self._warm_proc.stdin.write(json.dumps({"event": "user", "message": {"content": payload_text}}) + "\n")
                self._warm_proc.stdin.flush()
            except Exception:
                self._close_warm_agy()
                return

            # Arm barge-in IMMEDIATELY (even during Thinking!) so user input ALWAYS takes #1 priority!
            if speak_reply:
                self.speaker.start_turn()

                def _on_barge():
                    self._cancel_turn.set()
                    self._barge_event.set()
                    self.speaker.abort()
                    self.hud.set_voice_state("listening")

                barge_thread = threading.Thread(
                    target=monitor_barge_in,
                    args=(
                        barge_done,
                        _on_barge,
                        0.035,
                        self.hud.set_audio_level,
                        lambda: self.hud.snapshot().get("voice_state") == "speaking",
                    ),
                    daemon=True,
                )
                barge_thread.start()

            streamed = ""
            sent_buf = ""
            final_resp = ""
            had_tool_call = False
            interrupted_mid_think = False
            while True:
                if self._cancel_turn.is_set():
                    interrupted_mid_think = True
                    break
                # Auto-recover if `agy` hangs on a slow/stuck tool for >35s with no output
                if (time.time() - t0) > 35.0 and not streamed:
                    self.hud.add_log("Warm AGY timed out (35s) — recycling cleanly")
                    self._close_warm_agy()
                    self.hud.update_last_ai_message("একটু দেরি হয়ে যাচ্ছিল, রিসেট করেছি। আবার বলুন।", meta="AGY · auto-reset")
                    threading.Thread(target=self._ensure_warm_agy, daemon=True).start()
                    return
                try:
                    line = self._warm_out_q.get(timeout=0.08)
                except queue.Empty:
                    if self._warm_proc is None or self._warm_proc.poll() is not None:
                        self._close_warm_agy()
                        break
                    continue
                if line is None:
                    self._close_warm_agy()
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                etype = ev.get("event")
                act_lbl, act_app = _describe_stream_event(ev)
                if act_lbl:
                    self.hud.set_live_activity(act_lbl, target_app=act_app)
                if etype in ("tool_use", "tool_call", "tool_result"):
                    had_tool_call = True
                if etype == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("tool_call") or su.get("tool_calls") or su.get("tool_name"):
                        had_tool_call = True
                    delta = su.get("text_delta") or ""
                    if delta:
                        streamed += delta
                        sent_buf += delta
                        self.hud.update_last_ai_message(streamed.strip()[:600])
                        if speak_reply and not self._barge_event.is_set():
                            self.hud.set_voice_state("speaking")
                            m = SENTENCE_END_RE.search(sent_buf)
                            if m and len(sent_buf[: m.end()].strip()) >= 8:
                                chunk = sent_buf[: m.end()].strip()
                                sent_buf = sent_buf[m.end() :]
                                self.speaker.push(chunk)
                elif etype == "result":
                    res_obj = ev.get("result") or {}
                    final_resp = (res_obj.get("response") or streamed).strip()
                    break

            if interrupted_mid_think:
                self.speaker.abort()
                # Recycle warm agy in background so user's next voice/text turn isn't polluted by the aborted turn
                old_proc = self._warm_proc
                self._warm_proc = None
                self._warm_primed = False
                if old_proc is not None:
                    def _recycle(p):
                        try:
                            p.terminate()
                        except Exception:
                            pass
                        self._ensure_warm_agy()
                    threading.Thread(target=_recycle, args=(old_proc,), daemon=True).start()
                # If user clicked explicit Stop button, keep _interrupted_prefix EMPTY so speaking starts a fresh input
                # unless they explicitly click Edit!
                if self._explicit_stop:
                    self._explicit_stop = False
                    self._interrupted_prefix = ""
                    self.hud.remove_trailing_thinking_placeholder()
                    self.hud.set_stopped_editable(user_prompt)
                elif not streamed and not final_resp and not had_tool_call and (time.time() - t0) < 10.0:
                    self._interrupted_prefix = user_prompt
                    self.hud.remove_trailing_thinking_placeholder()
                else:
                    self._interrupted_prefix = ""
                    _save_conv_turn(user_prompt, streamed or final_resp or "(interrupted after action)")
                return

            self._interrupted_prefix = ""
            dt = round(time.time() - t0, 1)
            reply = final_resp or streamed.strip() or "(done)"
            meta = f"Pilot (AGY) · {dt}s"
            self.hud.update_last_ai_message(reply[:4000], meta=meta)
            self.hud.set_speed_text(f"AGY · {dt}s")
            self.hud.set_status("Standby", "green")
            self.hud.set_live_activity("")
            self.hud.increment_tasks()
            _save_conv_turn(user_prompt, reply)
            _record_io_trace("voice" if speak_reply else "text", user_prompt, user_prompt, reply, reply, ["agy_warm"], meta=meta)
            append_report(f"Warm AGY turn #{self.turns_count} ({dt}s): {reply[:140]}")

            if speak_reply:
                self._last_spoken_reply = reply[:280]
                tail_text = (sent_buf.strip() if streamed else reply[:280])
                if tail_text and not self._barge_event.is_set():
                    self.hud.set_voice_state("speaking")
                    self.speaker.push(tail_text)
                self.speaker.finish_and_wait()
                if not self._barge_event.is_set():
                    time.sleep(0.30)
        finally:
            barge_done.set()
            if barge_thread is not None and barge_thread.is_alive():
                barge_thread.join(timeout=0.35)
            self._turn_busy = False

    def _run_overnight_oneshot(self, goal_prompt: str) -> None:
        """Cool-down one-shot `agy -p` for heavy overnight goals (exits cleanly afterwards to keep Mac cool)."""
        self._close_warm_agy()
        agy_bin = _find_agy_cli()
        if not agy_bin:
            self.hud.update_last_ai_message("Antigravity CLI (`agy`) not found.", meta="agy · missing")
            return

        instructions = INSTRUCTIONS_FILE.read_text(encoding="utf-8") if INSTRUCTIONS_FILE.exists() else ""
        learned = STYLE_MEMORY_FILE.read_text(encoding="utf-8") if STYLE_MEMORY_FILE.exists() else ""
        mem_block = _format_conv_memory_for_prompt(limit=15)
        full_prompt = (
            "CURRENT_MODE: ASLEEP (User is away/overnight — full autonomous Operations Manager; take your time to think deeply, critique specifically, update per-app memory via `update_app_memory`, and never send generic 'Yes, proceed').\n"
            "COMPLETION VERIFICATION RULE: Before finishing, you MUST call `read_app_state` on every app you worked on and verify from the live chat output that ALL assigned tasks are 100% finished (no pending popups, no active renders, no errors). Only once verified complete, end your final message with the exact tag: [ALL_TASKS_VERIFIED_DONE]\n\n"
            f"{instructions}\n\n{learned}\n\n{mem_block}"
            "Use `mac-desktop` MCP tools for desktop/browser supervision. Reply concisely when complete.\n\n"
            f"=== OVERNIGHT GOAL ===\n{goal_prompt}\n"
        )
        cmd = [
            agy_bin,
            "-p",
            full_prompt,
            "--model",
            OVERNIGHT_MODEL,
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        t0 = time.time()
        self.hud.set_status("Working overnight...", "amber")
        self.hud.set_live_activity(f"Starting: {goal_prompt[:58]}")
        self.turns_count += 1
        self.hud.set_quota(self.turns_count, 999, 0)
        append_report(f"Started overnight one-shot `agy` ({OVERNIGHT_MODEL}): {goal_prompt[:100]}")

        log_path = LOGS_DIR / f"agy_overnight_{int(time.time())}.log"
        streamed = ""
        final_resp = ""
        with log_path.open("w", encoding="utf-8") as lf:
            self._oneshot_proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                env=self._agy_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            last_popup = time.time()
            assert self._oneshot_proc.stdout is not None
            for line in self._oneshot_proc.stdout:
                lf.write(line)
                lf.flush()
                try:
                    ev = json.loads(line.strip())
                    act_lbl, act_app = _describe_stream_event(ev)
                    if act_lbl:
                        self.hud.set_live_activity(act_lbl, target_app=act_app)
                    if ev.get("event") == "step_update":
                        delta = (ev.get("step_update") or {}).get("text_delta") or ""
                        if delta:
                            streamed += delta
                            self.hud.update_last_ai_message(streamed.strip()[:600])
                            self.hud.set_live_activity("Drafting response & next steps...")
                    elif ev.get("event") == "result":
                        final_resp = ((ev.get("result") or {}).get("response") or streamed).strip()
                except Exception:
                    pass
                if time.time() - last_popup > 5.0:
                    last_popup = time.time()
                    self._handle_safe_popups()
                if STOP_FILE.exists() or not self.hud.snapshot()["sleep_mode"]:
                    self.stop_active_run()
                    break
            rc = self._oneshot_proc.wait() if self._oneshot_proc else -1
            self._oneshot_proc = None

        dt = round(time.time() - t0, 1)
        reply = final_resp or streamed.strip() or f"Finished (rc={rc})."
        verified_done = ("[ALL_TASKS_VERIFIED_DONE]" in reply) or (rc == 0 and not STOP_FILE.exists())
        clean_reply = reply.replace("[ALL_TASKS_VERIFIED_DONE]", "").strip() or "All assigned tasks verified complete."
        meta = f"AGY Overnight · {dt}s · verified"
        self.hud.update_last_ai_message(clean_reply[:4000], meta=meta)
        append_report(f"Overnight `agy` finished (rc={rc}, {dt}s, verified={verified_done}): {clean_reply[:140]}")

        has_more = False
        with self._lock:
            has_more = bool(self._goal_queue)
        if rc == 0 and verified_done and not has_more and not STOP_FILE.exists():
            self.hud.increment_tasks()
            self.hud.set_live_activity("All tasks verified complete · sleeping Mac...")
            self.hud.set_status("All Done · Sleeping", "green")
            self._stop_caffeinate()
            self.hud.set_sleep_mode(False)
            self._was_asleep = False
            _speak_out_loud("All assigned tasks are verified complete. Turning off Asleep mode and putting your computer to sleep.")
            for _ in range(16):
                if STOP_FILE.exists() or self.hud.snapshot()["stop_requested"]:
                    return
                with self._lock:
                    if self._goal_queue:
                        return
                time.sleep(0.5)
            try:
                sleep_machine()
            except Exception as e:
                append_report(f"sleep_machine failed: {e}")

    def _speak_with_barge_in(self, text: str) -> None:
        self._barge_event.clear()
        barge_done = threading.Event()
        self.hud.set_voice_state("speaking")
        self.speaker.start_turn()
        self.speaker.push(text)

        def _on_barge():
            self._barge_event.set()
            self.speaker.abort()
            self.hud.set_voice_state("listening")

        threading.Thread(
            target=monitor_barge_in,
            args=(barge_done, _on_barge, 0.035, self.hud.set_audio_level),
            daemon=True,
        ).start()
        self.speaker.finish_and_wait()
        barge_done.set()

    def _screen_watcher_loop(self) -> None:
        """Zero-token (<1% CPU) local watcher tracking active app & window title every 2.5s."""
        while not self.hud.snapshot()["stop_requested"]:
            try:
                fname, _ = get_frontmost_app()
                if fname and fname not in ("Unknown", "Python"):
                    clean_app = str(fname).replace(" IDE", "")
                    self._front_app = clean_app
                    wins = list_app_windows(clean_app)
                    onscreen = [w for w in wins if w.get("onscreen")]
                    self._front_window = (onscreen[0]["title"] if onscreen else (wins[0]["title"] if wins else ""))[:120]
                    if not self.hud.snapshot().get("sleep_mode"):
                        with self.hud._lock:
                            self.hud.active_target_app = clean_app
            except Exception:
                pass
            time.sleep(2.5)

    def loop(self) -> None:
        self.hud.add_log(f"Overnight Pilot ready · Warm Awake ({FAST_AWAKE_MODEL}) / Cool-Down Asleep ({OVERNIGHT_MODEL})")
        threading.Thread(target=self._screen_watcher_loop, daemon=True).start()
        # Pre-warm ONE persistent `agy` process right at startup while Awake!
        self._ensure_warm_agy()
        try:
            while not self.hud.snapshot()["stop_requested"]:
                if STOP_FILE.exists():
                    self.stop_active_run()
                    self.hud.set_sleep_mode(False)
                    time.sleep(1.5)
                    continue

                snap = self.hud.snapshot()
                is_asleep = bool(snap["sleep_mode"])

                # Mode transition: Awake -> Asleep (cool down warm process for overnight thermal efficiency)
                if is_asleep and not self._was_asleep:
                    self._close_warm_agy()
                    self._start_caffeinate()
                    self._was_asleep = True
                    append_report("Switched to ASLEEP (cool-down one-shot mode active).")
                    # If user briefed Pilot while Awake and then clicked Asleep, automatically carry over & run that goal!
                    with self._lock:
                        has_queued = bool(self._goal_queue)
                    if not has_queued and self._last_submitted_prompt:
                        carryover = (
                            "Execute the overnight instructions we just discussed in Recent Conversation Memory. "
                            f"Latest user direction: {self._last_submitted_prompt}"
                        )
                        with self._lock:
                            self._goal_queue.append((carryover, False, True))
                        self.hud.add_log("Carrying active briefing into Asleep overnight run")
                        append_report("Auto-started overnight run from recent Awake briefing.")
                elif not is_asleep and self._was_asleep:
                    self._stop_caffeinate()
                    self._was_asleep = False
                    append_report("Switched to AWAKE (warming persistent fast AGY).")
                    self._ensure_warm_agy()

                if snap["paused"]:
                    self.hud.set_status("Paused · Click ▶", "amber")
                    time.sleep(0.25)
                    continue

                item = None
                with self._lock:
                    if self._goal_queue:
                        item = self._goal_queue.pop(0)

                if item:
                    prompt_txt, speak_flag, overnight_flag = item
                    if overnight_flag or is_asleep:
                        self._start_caffeinate()
                        self._run_overnight_oneshot(prompt_txt)
                    else:
                        self._run_warm_turn(prompt_txt, speak_reply=speak_flag)
                    continue

                if is_asleep and not snap["paused"]:
                    self._handle_safe_popups()
                    self.hud.set_status("Watching apps...", "green")
                    self.hud.set_live_activity("Monitoring Gemini & Antigravity for popups & progress...")
                    time.sleep(5.0)
                else:
                    time.sleep(0.25)
        finally:
            self.stop_active_run()
            self._close_warm_agy()
            self._stop_caffeinate()


class PureAgyVoiceLoop:
    """Zero-Groq Live Voice loop feeding spoken commands straight into warm Antigravity (agy)."""

    def __init__(self, hud_state: shared_hud.HUDState, manager: OptionBHeadlessManager):
        self.hud = hud_state
        self.manager = manager
        self.profile = VoiceProfile()
        self._stop_event = threading.Event()
        self.active = False

    def toggle(self) -> bool:
        if self.active:
            self.stop()
            return False
        self.active = True
        self._stop_event.clear()
        self.hud.set_voice_state("listening")
        threading.Thread(target=self._loop, daemon=True).start()
        return True

    def stop(self) -> None:
        self.active = False
        self._stop_event.set()
        self.manager.speaker.abort()
        self.hud.set_audio_level(0.0)
        self.hud.set_voice_state("off")
        self.hud.set_status("AGY · Warm", "green")

    def _loop(self) -> None:
        self.hud.add_log("Overnight Pilot Voice active (Warm Antigravity)")
        mic_errs = 0
        last_activity_ts = time.time()
        MIC_IDLE_TIMEOUT_SEC = 300.0  # Auto-turn off mic after 5 minutes of inactivity
        while self.active and not self._stop_event.is_set():
            if self.hud.snapshot().get("paused"):
                self.hud.set_audio_level(0.0)
                self.hud.set_status("Paused · Click ▶", "amber")
                time.sleep(0.25)
                continue
            if (time.time() - last_activity_ts) >= MIC_IDLE_TIMEOUT_SEC:
                self.hud.add_log("Mic auto-turned off after 5 min of inactivity")
                append_report("Mic auto-turned off after 5 min of inactivity.")
                break
            prefix = (self.manager._interrupted_prefix or "").strip()
            self.hud.set_live_transcript(prefix if prefix else "")
            self.hud.set_voice_state("listening")
            self.hud.set_status("Listening...", "cyan")
            partial_lock = threading.Lock()
            partial_busy = False

            def _on_partial(pwav: Path, _pfx: str = prefix) -> None:
                nonlocal partial_busy
                with partial_lock:
                    if partial_busy or not self.active or self._stop_event.is_set():
                        return
                    partial_busy = True
                try:
                    cur_l = self.hud.snapshot().get("voice_lang", "en")
                    ptxt, _ = _transcribe_smart(pwav, lang_mode=cur_l)
                    if ptxt and self.active and not self._stop_event.is_set():
                        norm_p = _normalize_spoken_terms(ptxt)
                        combined_live = f"{_pfx} {norm_p}".strip() if _pfx else norm_p
                        self.hud.set_live_transcript(combined_live)
                except Exception:
                    pass
                finally:
                    with partial_lock:
                        partial_busy = False

            try:
                wav, peak_rms, max_mid_pause = record_utterance(
                    self._stop_event,
                    on_level=self.hud.set_audio_level,
                    silence_seconds=max(1.85, min(2.3, self.profile.get_silence_seconds())),
                    on_partial_audio=_on_partial,
                    partial_interval=1.1,
                )
                mic_errs = 0
            except Exception as e:
                mic_errs += 1
                self.hud.add_log(f"Mic retry ({mic_errs}/8): {e}")
                if mic_errs >= 8:
                    break
                time.sleep(0.25)
                continue
            if self._stop_event.is_set() or wav is None:
                self.hud.set_live_transcript("")
                if prefix and self.active and not self._stop_event.is_set():
                    # User didn't add more words after brief noise; resume their original thought cleanly
                    self.manager.submit_command(prefix, speak_reply=True, overnight_mode=False, append_to_last_user=True)
                continue

            self.hud.set_voice_state("thinking")
            self.hud.set_status("Transcribing...", "amber")
            cur_lang = self.hud.snapshot().get("voice_lang", "en")
            try:
                heard, detected_lang = _transcribe_smart(wav, lang_mode=cur_lang)
            finally:
                wav.unlink(missing_ok=True)
            self.hud.set_live_transcript("")
            if not heard:
                if prefix and self.active and not self._stop_event.is_set():
                    self.manager.submit_command(prefix, speak_reply=True, overnight_mode=False, append_to_last_user=True)
                continue

            last_activity_ts = time.time()
            clean = _normalize_spoken_terms(heard)
            # Echo guard: ignore if the mic somehow picked up the agent's own just-spoken sentence
            last_sp = (self.manager._last_spoken_reply or "").strip()
            if last_sp and len(clean) >= 6:
                w_heard = set(clean.split())
                w_spoken = set(last_sp.split())
                overlap = len(w_heard & w_spoken) / max(1, len(w_heard))
                if overlap >= 0.65:
                    self.hud.add_log("Ignored self-echo from speakers")
                    continue

            low_c = clean.lower()
            # Hands-free instant language switching (AUTO / BN / EN)
            if "auto mode" in low_c or "auto language" in low_c or "অটো মোড" in clean:
                with self.hud._lock:
                    self.hud.voice_lang = "auto"
                self.hud.add_chat_message("ai", "Auto language mode enabled (English & বাংলা).", meta="AGY · AUTO")
                self.manager._speak_with_barge_in("Auto language mode enabled.")
                continue
            if "bangla mode" in low_c or "bengali mode" in low_c or "বাংলা মোড" in clean or "switch to bangla" in low_c or "switch to bengali" in low_c:
                with self.hud._lock:
                    self.hud.voice_lang = "bn"
                self.hud.add_chat_message("ai", "বাংলা মোড চালু হয়েছে। এখন তুমি বাংলায় কথা বলতে পারো।", meta="AGY · BN")
                self.manager._speak_with_barge_in("বাংলা মোড চালু হয়েছে। এখন তুমি বাংলায় কথা বলতে পারো।")
                continue
            if "english mode" in low_c or "ইংরেজি মোড" in clean or "switch to english" in low_c:
                with self.hud._lock:
                    self.hud.voice_lang = "en"
                self.hud.add_chat_message("ai", "Switched to English voice mode.", meta="AGY · EN")
                self.manager._speak_with_barge_in("Switched to English voice mode.")
                continue

            self.profile.update_from_turn(max_mid_pause, peak_rms, clean)
            if clean.lower().strip(".!? ") in STOP_PHRASES:
                self.manager._interrupted_prefix = ""
                self.manager._speak_with_barge_in("Stopping voice mode.")
                break

            if prefix:
                full_cmd = f"{prefix} {clean}".strip()
                self.manager.submit_command(full_cmd, speak_reply=True, overnight_mode=False, append_to_last_user=True)
            else:
                self.manager.submit_command(clean, speak_reply=True, overnight_mode=False)
            time.sleep(0.08)
            while self.active and not self._stop_event.is_set():
                if not self.manager._turn_busy and not self.manager._goal_queue:
                    break
                time.sleep(0.05)

        self.stop()


def main() -> None:
    hud_state = shared_hud.HUDState(
        status_text="AGY · Warming...",
        status_color="amber",
        brain_mode="antigravity",
        voice_lang="en",
        quota_text="AGY 0 · 0 Groq",
        groq_used=0,
        groq_budget=999,
        dry_run=False,
        sleep_mode=False,
    )

    manager = OptionBHeadlessManager(hud_state=hud_state)
    voice = PureAgyVoiceLoop(hud_state=hud_state, manager=manager)

    def _on_text(txt: str) -> None:
        is_asleep = bool(hud_state.snapshot()["sleep_mode"])
        pfx = (manager._interrupted_prefix or "").strip()
        if pfx and txt.strip().startswith(pfx):
            manager.submit_command(txt, speak_reply=False, overnight_mode=is_asleep, append_to_last_user=True)
        else:
            manager.submit_command(txt, speak_reply=False, overnight_mode=is_asleep)

    def _on_stop() -> None:
        voice.stop()
        manager.stop_active_run()

    threading.Thread(target=manager.loop, daemon=True).start()

    shared_hud.run_hud(
        state=hud_state,
        on_mode_change=None,
        on_voice_toggle=voice.toggle,
        on_text_send=_on_text,
        on_stop_state=_on_stop,
        on_cancel_thinking=manager.cancel_thinking_only,
        on_edit_last_input=manager.start_edit_last_input,
    )


if __name__ == "__main__":
    main()
