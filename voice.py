#!/usr/bin/env python3
"""
Low-Latency (~1s) Live Siri-Style Voice + Vision Assistant (voice.py)
  - Anti-hallucination STT: sustained speech onset + Groq Whisper verbose_json
    (`no_speech_prob` & `avg_logprob` filtering) so background noise never invents "Thank you"
  - Instant Voice Commands: switch brain mode (groq_first / hybrid / local_only),
    toggle screen vision (on/off), pause/resume agent hands-free
  - Honest Model Identity: injects exact active provider & model ID into every turn
  - Live Speed Telemetry: measures real tokens/sec + latency and displays it on every AI bubble
  - Real Screen Vision: captures ONLY allowed Antigravity/Gemini windows (privacy-gated)
"""

import asyncio
import base64
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path

import edge_tts
import numpy as np
import requests
import sounddevice as sd
import speech_recognition as sr

from brain import (
    GROQ_TEXT_MODEL,
    GROQ_VISION_MODEL,
    Brain,
    is_sensitive_context,
    sanitize_for_cloud,
)
from hud import HUDState
from mac_control import (
    capture_app_window,
    click_button,
    click_element_id,
    click_normalized,
    copy_file_to_clipboard,
    drag_points,
    focus_chat_input,
    get_app_window_bounds,
    get_element_table,
    get_frontmost_app,
    get_running_app,
    get_ui_snapshot,
    minimize_window,
    move_window,
    paste_and_send,
    press_shortcut,
    scroll_at,
    switch_app,
    verify_send_started,
)
from memory import RecentVideosMemory, build_gemini_starter_prompt, pick_next_stickman_stories
from safety import evaluate_popup, is_app_allowed

DEFAULT_VOICE = os.environ.get("VOICE_NAME", "en-US-AvaMultilingualNeural")
BENGALI_VOICE = os.environ.get("BENGALI_VOICE_NAME", "bn-BD-NabanitaNeural")
BENGALI_CHAR_RE = re.compile(r"[\u0980-\u09FF]")
VOICE_MODEL = os.environ.get("GROQ_VOICE_MODEL", GROQ_TEXT_MODEL)
SAMPLE_RATE = 16000
VOICE_PROFILE_PATH = Path(__file__).resolve().parent / "logs" / "voice_profile.json"
IO_TRACE_JSONL = Path(__file__).resolve().parent / "logs" / "agent_io_trace.jsonl"
IO_TRACE_MD = Path(__file__).resolve().parent / "logs" / "agent_io_trace.md"
STOP_PHRASES = {"stop", "stop listening", "goodbye", "bye", "exit", "exit voice", "cancel"}
SENTENCE_END_RE = re.compile(r"([.!?।]+(?:\s+|$)|\n+)")

DEFAULT_VOCAB = [
    "Antigravity", "Gemini", "Hydrogen", "Neon", "Carbon", "Helium",
    "Groq", "Goose", "Freefall", "Qwen", "Dynamic Island", "Stickman Shorts",
    "ChintaBox", "Reels", "YouTube Shorts", "ffmpeg", "MLX",
]

PHONETIC_FIXES = [
    (re.compile(r"\b(?:entry[\s\-]*prevery|entry[\s\-]*raviddy|andrew[\s\-]*gravity|android[\s\-]*gravity|anti[\s\-]*gravity|antigravity)\b", re.I), "Antigravity"),
    (re.compile(r"\b(?:hydrosine|hydrozine|hydro[\s\-]*gene|hydrosin)\b", re.I), "Hydrogen"),
    (re.compile(r"\b(?:gemi|jemini|geminy)\b", re.I), "Gemini"),
    (re.compile(r"\b(?:grok)\b", re.I), "Groq"),
]


def _normalize_spoken_terms(text: str) -> str:
    out = (text or "").strip()
    for pat, repl in PHONETIC_FIXES:
        out = pat.sub(repl, out)
    return out


def _record_io_trace(
    source: str,
    raw_input: str,
    normalized_input: str,
    reply_raw: str,
    reply_clean: str,
    actions: list[str],
    meta: str = "",
) -> None:
    """Persist EVERY agent input, raw STT, LLM decision, executed action, and output for observation & debugging."""
    IO_TRACE_JSONL.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    rec = {
        "ts": ts,
        "source": source,
        "raw_input": raw_input,
        "normalized_input": normalized_input,
        "reply_raw": reply_raw,
        "reply_clean": reply_clean,
        "actions": actions,
        "meta": meta,
    }
    with IO_TRACE_JSONL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    if not IO_TRACE_MD.exists():
        IO_TRACE_MD.write_text("# Agent Live Input / Output Trace\n\n", encoding="utf-8")
    with IO_TRACE_MD.open("a", encoding="utf-8") as f:
        act_s = ", ".join(actions) if actions else "none"
        f.write(
            f"### [{ts}] ({source}) {meta}\n"
            f"- **Raw Input:** `{raw_input}`\n"
            f"- **Normalized:** `{normalized_input}`\n"
            f"- **Actions:** `{act_s}`\n"
            f"- **Output:** {reply_clean}\n\n"
        )


class VoiceProfile:
    """
    Lightweight local profile (logs/voice_profile.json) that gradually learns:
      - Your natural mid-sentence pause cadence -> adapts silence_seconds (1.35s..2.6s)
      - Your typical speaking volume (EMA) -> cleaner speech vs. room-noise separation
      - Your accent/domain vocabulary -> fed into Whisper `prompt` for higher accuracy
    """

    def __init__(self, path: Path = VOICE_PROFILE_PATH):
        self.path = path
        self._lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "turns": 0,
            "silence_seconds": 1.65,
            "avg_mid_pause": 0.65,
            "avg_voice_rms": 0.09,
            "vocab": list(DEFAULT_VOCAB),
        }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def get_silence_seconds(self) -> float:
        with self._lock:
            return float(self.data.get("silence_seconds", 1.65))

    def get_whisper_prompt(self, lang: str = "en") -> str:
        with self._lock:
            # Always use clean domain terms (never poison Whisper with random past mishearings!)
            terms = ", ".join(DEFAULT_VOCAB)
            if lang == "bn":
                return f"হ্যালো, আমি বাংলায় এবং ইংরেজিতে কথা বলছি। {terms}"
            return f"Commands for macOS assistant: Open Antigravity, Switch to Gemini, Change Neon model to Hydrogen, Carbon, Helium. Terms: {terms}."

    def update_from_turn(self, max_mid_pause: float, peak_rms: float, transcript: str) -> None:
        with self._lock:
            turns = int(self.data.get("turns", 0)) + 1
            self.data["turns"] = turns

            # Gradually adapt silence cutoff based on user's actual mid-sentence pauses
            if 0.25 <= max_mid_pause <= 2.2:
                prev_p = float(self.data.get("avg_mid_pause", 0.65))
                new_p = prev_p * 0.8 + max_mid_pause * 0.2
                self.data["avg_mid_pause"] = round(new_p, 3)
                # Always leave comfortable buffer (~0.95s) above user's typical mid-sentence pause
                target_sil = max(1.35, min(2.6, new_p + 0.95))
                prev_sil = float(self.data.get("silence_seconds", 1.65))
                self.data["silence_seconds"] = round(prev_sil * 0.75 + target_sil * 0.25, 2)

            if peak_rms > 0.02:
                prev_rms = float(self.data.get("avg_voice_rms", 0.09))
                self.data["avg_voice_rms"] = round(prev_rms * 0.85 + peak_rms * 0.15, 4)

            # Keep clean curated domain vocab so Whisper is never poisoned by past mishearings
            self.data["vocab"] = list(DEFAULT_VOCAB)
            self._save()

# Common Whisper silence/background-noise phantom phrases
WHISPER_PHANTOMS = {
    "thank you",
    "thanks",
    "thank you very much",
    "thanks for watching",
    "thank you for watching",
    "all right thank you",
    "all right thank you no problem",
    "alright thank you",
    "no problem",
    "you",
    "bye",
    "okay",
    "ok",
    "mm-hmm",
    "hmm",
    "subtitles by",
}

SCREEN_TRIGGER_RE = re.compile(
    r"\b(see|screen|look|window|panel|antigravity|anti[\s\-]?gravity|gemini|model|neon|hydrogen|carbon|helium|minimize|restore|unminimize|explorer|folder|editor|code|error|popup|button|showing|open|read this|check this|watch|click|scroll|move|cursor|mouse|hover|select|sidebar|tab|chat|send|type|message|drag|snap|maximize|press|file|change|switch)\b",
    re.I,
)

KNOWN_APPS = [
    ("antigravity", "Antigravity"),
    ("anti-gravity", "Antigravity"),
    ("anti gravity", "Antigravity"),
    ("andrew gravity", "Antigravity"),
    ("gemini", "Gemini"),
]


def _clean_for_speech(text: str) -> str:
    s = re.sub(r"```[\s\S]*?```", " ", text)
    s = re.sub(r"[*_`#>-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _short_model_name(model_id: str) -> str:
    return model_id.split("/")[-1] if "/" in model_id else model_id


def _synthesize_mp3(text: str, voice: str) -> Path | None:
    spoken = _clean_for_speech(text)
    if not spoken:
        return None
    # Automatically use natural Bangladeshi Bengali neural voice when reply has Bengali script
    chosen_voice = BENGALI_VOICE if BENGALI_CHAR_RE.search(spoken) else voice
    tmp = Path(tempfile.gettempdir()) / f"mac_agent_tts_{int(time.time()*1000)}_{threading.get_ident()}.mp3"
    try:
        async def _gen():
            await edge_tts.Communicate(spoken, chosen_voice, rate="+12%").save(str(tmp))

        asyncio.run(_gen())
        if tmp.exists() and tmp.stat().st_size > 200:
            return tmp
    except Exception:
        pass
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    return None


class StreamingSpeaker:
    """2-stage pipelined TTS player (synthesizes sentence N+1 while sentence N plays)."""

    def __init__(self, voice: str = DEFAULT_VOICE):
        self.voice = voice
        self._text_q: queue.Queue[str | None] = queue.Queue()
        self._audio_q: queue.Queue[tuple[Path | None, str] | None] = queue.Queue()
        self._stop_ev = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    def start_turn(self) -> None:
        self.abort()
        self._stop_ev.clear()
        self._text_q = queue.Queue()
        self._audio_q = queue.Queue()
        t1 = threading.Thread(target=self._synth_worker, daemon=True)
        t2 = threading.Thread(target=self._play_worker, daemon=True)
        t1.start()
        t2.start()
        self._threads = [t1, t2]

    def push(self, sentence: str) -> None:
        s = _clean_for_speech(sentence)
        if s and not self._stop_ev.is_set():
            self._text_q.put(s)

    def finish_and_wait(self) -> None:
        self._text_q.put(None)
        # Return immediately (<25ms) if aborted — never block waiting on an in-flight edge-tts download!
        while any(t.is_alive() for t in self._threads):
            if self._stop_ev.is_set():
                break
            time.sleep(0.025)
        self._threads = []

    def abort(self) -> None:
        self._stop_ev.set()
        with self._proc_lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
            self._proc = None
        for q in (self._text_q, self._audio_q):
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass
        self._text_q.put(None)
        self._audio_q.put(None)

    def _synth_worker(self) -> None:
        while not self._stop_ev.is_set():
            item = self._text_q.get()
            if item is None:
                self._audio_q.put(None)
                return
            mp3 = _synthesize_mp3(item, self.voice)
            if not self._stop_ev.is_set():
                self._audio_q.put((mp3, item))
            elif mp3 and mp3.exists():
                mp3.unlink(missing_ok=True)

    def _play_worker(self) -> None:
        while not self._stop_ev.is_set():
            item = self._audio_q.get()
            if item is None:
                return
            mp3, text = item
            try:
                if sys.platform == "win32":
                    if mp3 and mp3.exists():
                        import ctypes
                        alias = f"na_{int(time.time()*1000)}"
                        mci = ctypes.windll.winmm.mciSendStringW
                        mci(f'open "{mp3}" type mpegvideo alias {alias}', None, 0, None)
                        mci(f"play {alias}", None, 0, None)
                        buf = ctypes.create_unicode_buffer(64)
                        while not self._stop_ev.is_set():
                            mci(f"status {alias} mode", buf, 64, None)
                            if buf.value.lower() != "playing":
                                break
                            time.sleep(0.05)
                        mci(f"stop {alias}", None, 0, None)
                        mci(f"close {alias}", None, 0, None)
                    else:
                        with self._proc_lock:
                            if self._stop_ev.is_set():
                                return
                            ps = f'Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak("{text.replace(chr(34), chr(39))}")'
                            self._proc = subprocess.Popen(["powershell", "-NoProfile", "-Command", ps])
                        self._proc.wait()
                elif mp3 and mp3.exists():
                    with self._proc_lock:
                        if self._stop_ev.is_set():
                            return
                        self._proc = subprocess.Popen(["afplay", str(mp3)])
                    self._proc.wait()
                else:
                    with self._proc_lock:
                        if self._stop_ev.is_set():
                            return
                        self._proc = subprocess.Popen(["say", text])
                    self._proc.wait()
            finally:
                if mp3 and mp3.exists():
                    mp3.unlink(missing_ok=True)


def monitor_barge_in(
    done_event: threading.Event,
    on_interrupt,
    room_noise_floor: float = 0.03,
    on_level=None,
    is_speaking_fn=None,
) -> None:
    """
    Responsive barge-in detector:
      - During silent Thinking (is_speaking_fn() == False): sensitive normal-voice threshold (~0.020)
        so speaking again immediately stops thinking in ~110ms!
      - During active TTS playback (is_speaking_fn() == True): speaker-bleed threshold so it never
        self-triggers on its own speakers while still cutting off instantly when you speak.
    """
    chunk_dur = 0.055
    chunk_samples = int(SAMPLE_RATE * chunk_dur)
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32") as stream:
            # Brief 0.16s baseline sample of ambient room floor
            bleed = []
            for _ in range(3):
                if done_event.is_set():
                    return
                d, _ = stream.read(chunk_samples)
                bleed.append(float(np.sqrt(np.mean(np.square(d)))))

            bleed_floor = min(0.024, float(np.median(bleed))) if bleed else min(0.024, room_noise_floor)
            think_thresh = max(0.019, min(0.028, bleed_floor * 1.75))
            speak_thresh = max(0.038, min(0.10, max(room_noise_floor, bleed_floor) * 1.45))
            loud_chunks = 0

            while not done_event.is_set():
                data, _ = stream.read(chunk_samples)
                rms = float(np.sqrt(np.mean(np.square(data))))
                speaking_now = True if is_speaking_fn is None else bool(is_speaking_fn())
                thresh = speak_thresh if speaking_now else think_thresh
                if on_level:
                    lvl = max(0.0, (rms - bleed_floor) / max(0.025, thresh))
                    on_level(min(1.0, lvl))
                if rms >= thresh:
                    loud_chunks += 1
                    if loud_chunks >= 2:
                        on_interrupt()
                        return
                else:
                    loud_chunks = 0
    except Exception:
        pass


def record_utterance(
    stop_event: threading.Event,
    on_level=None,
    max_seconds: float = 300.0,
    silence_seconds: float = 1.65,
    min_speech_chunks: int = 3,
    on_partial_audio=None,
    partial_interval: float = 1.15,
) -> tuple[Path | None, float, float]:
    """
    Patient, auto-calibrating mic capture:
      1. Measures ambient room noise floor for 0.30s so fan/AC hum never triggers recording.
      2. Triggers when real voice rises cleanly above (noise_floor * 1.8).
      3. Waits comfortably for natural breathing/thinking pauses (adaptive silence_seconds,
         plus +0.35s extra room on longer sentences > 3s) before finalizing.
      4. Tracks max_mid_pause so VoiceProfile gradually learns your exact speaking cadence.
    Returns: (wav_path, peak_rms, max_mid_pause_sec)
    """
    chunk_dur = 0.06
    chunk_samples = int(SAMPLE_RATE * chunk_dur)
    pre_buf: deque[np.ndarray] = deque(maxlen=6)
    frames: list[np.ndarray] = []
    speech_chunks = 0
    started = False
    speech_elapsed = 0.0
    silent_time = 0.0
    max_mid_pause = 0.0
    elapsed = 0.0
    peak_rms = 0.0
    last_partial_at = 0.0

    def _emit_partial(snap_frames: list[np.ndarray]) -> None:
        if not on_partial_audio or not snap_frames:
            return
        try:
            a = np.concatenate(snap_frames, axis=0).reshape(-1)
            mx0 = float(np.max(np.abs(a)))
            if mx0 > 0.01:
                a = a * min(3.5, 0.85 / mx0)
            p16 = (np.clip(a, -1.0, 1.0) * 32767.0).astype(np.int16)
            ptmp = Path(tempfile.gettempdir()) / f"mac_agent_partial_{int(time.time()*1000)}.wav"
            with wave.open(str(ptmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(p16.tobytes())
            try:
                on_partial_audio(ptmp)
            finally:
                ptmp.unlink(missing_ok=True)
        except Exception:
            pass

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32") as stream:
        # 1. Calibrate ambient noise floor (~0.30s = 5 chunks)
        # Cap noise_floor at 0.024 so if the user is ALREADY speaking (e.g. after barge-in),
        # their own voice is NEVER mistaken for room noise — and starts recording immediately!
        cal_rms = []
        for _ in range(5):
            if stop_event.is_set():
                return None, 0.0, 0.0
            d, _ = stream.read(chunk_samples)
            r = float(np.sqrt(np.mean(np.square(d))))
            cal_rms.append(r)
            pre_buf.append(d.copy())

        raw_floor = float(np.median(cal_rms)) if cal_rms else 0.015
        noise_floor = min(0.024, raw_floor)
        start_thresh = max(0.016, noise_floor * 1.80)
        # Softer stop threshold so trailing quiet syllables don't count as silence
        stop_thresh = max(0.011, noise_floor * 1.25)

        # If user was already speaking during calibration (barge-in!), start immediately without dropping their words
        if sum(1 for r in cal_rms if r >= max(0.028, start_thresh)) >= 2:
            started = True
            frames.extend(pre_buf)
            pre_buf.clear()
            peak_rms = max(cal_rms)

        # 2. Listen for voice above dynamic noise floor
        while elapsed < max_seconds and not stop_event.is_set():
            data, _ = stream.read(chunk_samples)
            elapsed += chunk_dur
            rms = float(np.sqrt(np.mean(np.square(data))))

            if on_level:
                norm_lvl = max(0.0, (rms - noise_floor * 1.15) / max(0.035, noise_floor * 2.4))
                on_level(min(1.0, norm_lvl))

            if not started:
                pre_buf.append(data.copy())
                if rms >= start_thresh:
                    speech_chunks += 1
                    peak_rms = max(peak_rms, rms)
                    if speech_chunks >= min_speech_chunks:
                        started = True
                        frames.extend(pre_buf)
                        pre_buf.clear()
                else:
                    speech_chunks = 0
            else:
                frames.append(data.copy())
                speech_elapsed += chunk_dur
                peak_rms = max(peak_rms, rms)
                if on_partial_audio and (speech_elapsed - last_partial_at) >= partial_interval and len(frames) >= 10:
                    last_partial_at = speech_elapsed
                    threading.Thread(target=_emit_partial, args=(list(frames),), daemon=True).start()
                # Dynamic stop threshold adapts to your speaking loudness so room/fan hum never hangs recording!
                dyn_stop = max(stop_thresh, min(0.048, peak_rms * 0.28))
                if rms >= dyn_stop:
                    if silent_time > 0.18:
                        max_mid_pause = max(max_mid_pause, silent_time)
                    silent_time = 0.0
                else:
                    silent_time += chunk_dur
                    # Give slightly more thinking room on longer multi-clause sentences
                    effective_sil = silence_seconds + (0.35 if speech_elapsed > 3.0 else 0.0)
                    if silent_time >= effective_sil:
                        break

    if on_level:
        on_level(0.0)

    if not started or len(frames) < 6:
        return None, noise_floor, 0.0

    audio = np.concatenate(frames, axis=0).reshape(-1)
    # Lightweight 1st-order high-pass filter (~85 Hz) to strip MacBook fan/AC rumble
    if len(audio) > 2:
        alpha = 0.967
        hp = np.empty_like(audio)
        hp[0] = audio[0]
        for i in range(1, len(audio)):
            hp[i] = alpha * (hp[i - 1] + audio[i] - audio[i - 1])
        audio = hp
    # Gentle peak normalization for crisp consonant clarity
    mx = float(np.max(np.abs(audio)))
    if 0.01 < mx < 0.7:
        audio = audio * (0.7 / mx)
    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    wav_path = Path(tempfile.gettempdir()) / f"mac_agent_mic_{int(time.time()*1000)}.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())
    return wav_path, max(peak_rms, noise_floor), round(max_mid_pause, 2)


def transcribe_google_bn(wav_path: Path) -> str:
    """High-accuracy Bangladeshi Bengali ASR (Google bn-BD, same engine as Gboard Bengali)."""
    recognizer = sr.Recognizer()
    with sr.AudioFile(str(wav_path)) as source:
        audio_data = recognizer.record(source)
    try:
        return (recognizer.recognize_google(audio_data, language="bn-BD") or "").strip()
    except sr.UnknownValueError:
        return ""


def transcribe_groq(
    wav_path: Path,
    groq_key: str,
    peak_rms: float,
    whisper_prompt: str = "",
    lang: str = "en",
) -> str:
    """Transcribe via Groq Whisper (turbo for EN speed, full large-v3 for BN backup)."""
    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {groq_key}"}
    model = "whisper-large-v3" if lang == "bn" else "whisper-large-v3-turbo"
    form_data = {"model": model, "response_format": "verbose_json"}
    if lang == "bn":
        form_data["language"] = "bn"
    elif lang == "en":
        form_data["language"] = "en"
    if whisper_prompt:
        form_data["prompt"] = whisper_prompt
    with wav_path.open("rb") as f:
        resp = requests.post(
            url,
            headers=headers,
            files={"file": (wav_path.name, f, "audio/wav")},
            data=form_data,
            timeout=18,
        )
    resp.raise_for_status()
    data = resp.json()

    segments = data.get("segments") or []
    if segments:
        # Filter out segments Whisper itself flags as likely silence/hallucination
        kept = []
        for seg in segments:
            no_speech = float(seg.get("no_speech_prob", 0.0))
            avg_logprob = float(seg.get("avg_logprob", 0.0))
            if no_speech > 0.65 or avg_logprob < -1.55:
                continue
            txt = (seg.get("text") or "").strip()
            if txt:
                kept.append(txt)
        text = " ".join(kept).strip()
    else:
        text = (data.get("text") or "").strip()

    # Keep ALL Unicode scripts (Bengali, English, etc.) — never strip non-ASCII characters!
    if not text or not text.strip():
        return ""

    # Only run English phantom-phrase check on pure ASCII text
    if text.isascii():
        norm = re.sub(r"[^a-z0-9\s]+", "", text.lower()).strip()
        if not norm:
            return ""
        if norm in WHISPER_PHANTOMS and peak_rms < 0.06:
            return ""
    return text


class LiveVoiceAssistant:
    """Real-time ~1s streaming Voice + Screen Vision + Voice-Command assistant."""

    def __init__(self, brain: Brain, hud_state: HUDState, voice: str = DEFAULT_VOICE):
        self.brain = brain
        self.hud = hud_state
        self.speaker = StreamingSpeaker(voice=voice)
        self.profile = VoiceProfile()
        self.history: deque[tuple[str, str]] = deque(maxlen=10)
        self._stop_event = threading.Event()
        self._barge_event = threading.Event()
        self._room_noise_floor = 0.035
        self._last_elements: dict[int, dict] = {}
        self._thread: threading.Thread | None = None
        self.active = False

    def toggle(self) -> bool:
        if self.active:
            self.stop()
            return False
        self.start()
        return True

    def start(self) -> None:
        if self.active:
            return
        self.hud.note_user_interaction()
        self.active = True
        self._stop_event.clear()
        self.hud.set_voice_state("listening")
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.active = False
        self._stop_event.set()
        self.speaker.abort()
        self.hud.set_audio_level(0.0)
        self.hud.set_voice_state("off")
        self.hud.set_status("Ready", "green")
        self.hud.add_log("Voice ended")

    def stop_current_state(self) -> None:
        """Stop active voice/speaking and return smoothly to idle WITHOUT closing the island."""
        self.active = False
        self._stop_event.set()
        self.speaker.abort()
        self.hud.set_audio_level(0.0)
        self.hud.set_voice_state("off")
        self.hud.set_status("Ready", "green")
        self.hud.add_log("Stopped current state (idle)")

    def handle_text_message(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        self.hud.note_user_interaction()
        threading.Thread(
            target=self._respond_to_turn,
            args=(clean, False),
            daemon=True,
        ).start()

    def _try_voice_command(self, text: str) -> str | None:
        """
        Detect hands-free settings commands (mode switch, vision toggle, pause/resume)
        and execute them immediately without burning an LLM call.
        """
        low = text.lower().strip()

        # Language switching commands (BN <-> EN)
        if re.search(r"\b(switch|change|set|use|talk|speak)\b.*\b(bangla|bengali)\b", low) or "বাংলা মোড" in text or "বাংলায় কথা" in text:
            with self.hud._lock:
                self.hud.voice_lang = "bn"
            self.hud.add_log("Voice lang -> BN (Google bn-BD)")
            return "বাংলা মোড চালু হয়েছে। এখন তুমি বাংলায় কথা বলতে পারো।"

        if re.search(r"\b(switch|change|set|use|talk|speak)\b.*\b(english)\b", low) or "ইংরেজি মোড" in text or "ইংলিশ মোড" in text:
            with self.hud._lock:
                self.hud.voice_lang = "en"
            self.hud.add_log("Voice lang -> EN (Groq Whisper)")
            return "Switched to English voice mode."

        # Mode switching commands
        if re.search(r"\b(switch|change|set|use|go)\b.*\b(local[\s\-]*only|local model|offline mode|qwen local)\b", low) or low in ("local only", "local mode"):
            self.brain.set_mode("local_only")
            with self.hud._lock:
                self.hud.brain_mode = "local_only"
            self.hud.add_log("Voice cmd -> Local-Only (Qwen3-VL-4B)")
            return "Switched to Local-Only mode using mlx-community/Qwen3-VL-4B-Instruct-4bit."

        if re.search(r"\b(switch|change|set|use|go)\b.*\b(hybrid)\b", low) or low in ("hybrid", "hybrid mode"):
            self.brain.set_mode("hybrid")
            with self.hud._lock:
                self.hud.brain_mode = "hybrid"
            self.hud.add_log("Voice cmd -> Hybrid mode")
            return "Switched to Hybrid mode: local Qwen3-VL-4B for routine checks and Groq gpt-oss-120b for deep thinking."

        if re.search(r"\b(switch|change|set|use|go)\b.*\b(groq|grok|cloud|groq[\s\-]*first)\b", low) or low in ("groq first", "grok first"):
            self.brain.set_mode("groq_first")
            with self.hud._lock:
                self.hud.brain_mode = "groq_first"
            self.hud.add_log("Voice cmd -> Groq-First mode")
            return f"Switched to Groq-First mode using {VOICE_MODEL} for chat and {GROQ_VISION_MODEL} for vision."

        # Vision toggle commands
        if re.search(r"\b(turn on|enable|activate|start)\b.*\b(vision|screen vision|eye)\b", low):
            with self.hud._lock:
                self.hud.vision_enabled = True
            self.hud.add_log("Voice cmd -> Vision ON")
            return "Screen vision is now turned on for Antigravity and Gemini."

        if re.search(r"\b(turn off|disable|deactivate|stop)\b.*\b(vision|screen vision|eye)\b", low):
            with self.hud._lock:
                self.hud.vision_enabled = False
            self.hud.add_log("Voice cmd -> Vision AUTO")
            return "Always-on screen vision turned off. I will still inspect your screen when you ask about it."

        # Awake / Asleep overnight autonomous toggle commands
        if re.search(r"\b(i'?m asleep|i am asleep|sleep mode|go autonomous|start overnight|start auto[\s\-]?work)\b", low):
            self.hud.set_sleep_mode(True)
            self.hud.add_log("Voice cmd -> ASLEEP (Continuous autonomous producer ON)")
            return "Asleep mode active. I will work through your stories continuously."

        if re.search(r"\b(i'?m awake|i am awake|awake mode|stop overnight|stop auto[\s\-]?work|back at desk)\b", low):
            self.hud.set_sleep_mode(False)
            self.hud.add_log("Voice cmd -> AWAKE (Standby)")
            return "Welcome back. Switched to Awake standby mode."

        # Stop-after-done / skip-playbook + audio alert instruction (must run BEFORE generic "go along with" regex!)
        wants_skip_playbook = bool(re.search(
            r"\b(no need to (?:go along with|follow|do) (?:the )?playbook|don'?t (?:go along with|follow|do) (?:the )?playbook|skip (?:the )?playbook|after (?:you'?re |you )?done.*(?:audio|tell me|notify|ask me)|reply me with.*audio)\b",
            low,
        ))
        if wants_skip_playbook:
            from agent import start_dynamic_go_along
            t_app = "Antigravity" if ("antigravity" in low or "anti-gravity" in low or "anti gravity" in low) else ("Gemini" if "gemini" in low else "auto")
            t_task = start_dynamic_go_along(app=t_app, note=text.strip(), stop_after_done=True, notify_audio=True)
            self.hud.set_sleep_mode(True)
            self.hud.add_log(f"Dynamic ({t_task['app']}): skip playbook + audio alert on finish")
            return f"Got it—I'll finish with {t_task['app']}, skip the playbook afterwards, and notify you out loud with audio to ask what else to do."

        # Dynamic Go-Along trigger ("go along with Gemini and allow all permissions" / "follow Antigravity")
        if not re.search(r"\b(no need|don'?t|do not|stop|skip)\s+(?:to\s+)?(?:go along|follow)", low) and (
            re.search(
                r"\b(go along with|follow along|go with|keep allowing|allow all (?:the )?permissions|stay with)\b.*\b(gemini|antigravity|anti[\s\-]?gravity|it|this)\b",
                low,
            )
            or re.search(r"\b(gemini|antigravity|anti[\s\-]?gravity)\b.*\b(allow all|go along|keep saying yes)\b", low)
        ):
            from agent import start_dynamic_go_along
            t_app = "Antigravity" if ("antigravity" in low or "anti-gravity" in low or "anti gravity" in low) else ("Gemini" if "gemini" in low else "auto")
            t_task = start_dynamic_go_along(app=t_app, note=text.strip())
            self.hud.set_sleep_mode(True)
            self.hud.add_log(f"Dynamic Go-Along ON ({t_task['app']}) -> Asleep")
            return f"On it—going along dynamically with {t_task['app']}, approving all safe permissions and saying yes until it finishes, then waiting 5 minutes before the playbook."

        # Direct User Override commands (Tier-1 priority — ALWAYS overwrites default playbook!)
        if re.search(r"\b(clear override|reset override|back to playbook|follow (?:the )?normal (?:playbook|roadmap))\b", low):
            from agent import set_user_override
            set_user_override(clear=True)
            self.hud.add_log("Cleared user override -> default playbook")
            return "Cleared your override. Back to the normal playbook."

        m_ovr = re.search(
            r"^(?:override|instead|ignore (?:the )?playbook|forget (?:the )?(?:playbook|roadmap)|do this next|follow my (?:command|instruction))\s*[:,-]?\s+(.+)",
            text.strip(),
            re.I,
        )
        if m_ovr:
            from agent import set_user_override
            cmd_txt = m_ovr.group(1).strip()
            t_task = set_user_override(cmd_txt, app="auto")
            if t_task:
                self.hud.add_log(f"User Override ({t_task['app']}): {cmd_txt[:50]}")
                return f"Got it—overriding the playbook for {t_task['app']}. I'll run that first."

        # Pause / Resume agent
        if re.search(r"\b(pause)\b.*\b(agent|assistant|tasks|queue)\b", low):
            with self.hud._lock:
                self.hud.paused = True
            self.hud.add_log("Voice cmd -> Agent paused")
            return "Agent queue is paused."

        if re.search(r"\b(resume|unpause|continue)\b.*\b(agent|assistant|tasks|queue)\b", low):
            with self.hud._lock:
                self.hud.paused = False
            self.hud.add_log("Voice cmd -> Agent resumed")
            return "Agent queue resumed."

        # Trained Producer Commands: Next Stickman Story / Queue Stickman / Queue Math Reel / Queue Status
        if re.search(r"\b(next|pending)\b.*\b(stickman|story|stories)\b", low) and not re.search(r"\b(queue|add|start|send)\b", low):
            nxt = pick_next_stickman_stories(count=3, include_state_queue=True)
            if not nxt:
                return "All 75 stories in the archive are already done or queued."
            listing = ", ".join(f"Story {s['story_number']} ({s['title']})" for s in nxt)
            return f"Next unused Stickman stories are: {listing}."

        m_qstick = re.search(r"\b(?:queue|add)\b(?:\s+next)?\s*(\d+)?\s*(?:stickman|story|stories)\b", low)
        if m_qstick:
            cnt = max(1, min(10, int(m_qstick.group(1) or 1)))
            stories = pick_next_stickman_stories(count=cnt, include_state_queue=True)
            if not stories:
                return "No unused Stickman stories left to queue."
            sf = Path(__file__).resolve().parent / "state.json"
            st_data = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {"tasks": []}
            for st in stories:
                st_data["tasks"].append({
                    "id": st["slug"],
                    "app": "Gemini",
                    "type": "stickman",
                    "story_number": st["story_number"],
                    "title": st["title"],
                    "slug": st["slug"],
                    "out_dir": st["out_dir"],
                    "gate": "START",
                    "round": 0,
                    "status": "pending",
                })
            sf.write_text(json.dumps(st_data, indent=2, ensure_ascii=False), encoding="utf-8")
            names = ", ".join(f"#{s['story_number']} {s['title']}" for s in stories)
            self.hud.add_log(f"Queued {len(stories)} Stickman story(s): {names[:50]}")
            return f"Queued {len(stories)} Stickman {'story' if len(stories)==1 else 'stories'}: {names}."

        m_qmath = re.search(r"\b(?:queue|add)\b.*\b(?:math|reel)\b\s*(?:about|on|:)?\s+(.+)", text.strip(), re.I)
        if m_qmath:
            topic = m_qmath.group(1).strip().rstrip(".!?")
            slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:36] or "math-reel"
            sf = Path(__file__).resolve().parent / "state.json"
            st_data = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {"tasks": []}
            st_data["tasks"].append({
                "id": f"ag-{slug}",
                "app": "Antigravity",
                "type": "reel",
                "topic": topic,
                "slug": slug,
                "project_dir": f"{Path.home()}/work/faceless-videos/reels/{slug}",
                "gate": "START",
                "round": 0,
                "status": "pending",
            })
            sf.write_text(json.dumps(st_data, indent=2, ensure_ascii=False), encoding="utf-8")
            self.hud.add_log(f"Queued Math Reel: {topic[:50]}")
            return f"Queued Antigravity Math Reel: {topic}."

        if re.search(r"\b(queue status|what'?s in the queue|how did last night go|morning report)\b", low):
            sf = Path(__file__).resolve().parent / "state.json"
            st_data = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {"tasks": []}
            tasks = st_data.get("tasks", [])
            done_n = sum(1 for t in tasks if t.get("status") == "done")
            pend_n = sum(1 for t in tasks if t.get("status") in ("pending", "in_progress"))
            rev_n = sum(1 for t in tasks if t.get("status") == "needs_review")
            return f"Queue status: {done_n} done, {pend_n} pending, and {rev_n} needing review."

        # Direct Window Minimize ("minimize gemini" / "minimize antigravity")
        m_min = re.search(r"\bminimize\s+(gemini|antigravity)\b", low)
        if m_min:
            target = "Gemini" if "gemini" in m_min.group(1) else "Antigravity"
            ok = minimize_window(target)
            self.hud.add_log(f"Action -> Minimized {target} ({'ok' if ok else 'failed'})")
            return f"Minimized {target}." if ok else f"Could not minimize {target}."

        # Direct App Switching / Launching ("switch to gemini" / "open antigravity")
        m_sw = re.search(
            r"^(?:please\s+)?(?:switch to|open|launch|focus|go to|show)\s+([A-Za-z0-9][A-Za-z0-9\s\-]{1,28})[.!?]?$",
            text.strip(),
            re.I,
        )
        if m_sw and not re.search(r"\b(new window|new tab|new chat|send|type|paste|write|ask|tell|click)\b", low):
            raw_t = m_sw.group(1).strip()
            target = "Antigravity" if "antigravity" in raw_t.lower() or "anti-gravity" in raw_t.lower() or "anti gravity" in raw_t.lower() else raw_t
            if not is_app_allowed(target):
                return f"Blocked opening {target} for security."
            ok = switch_app(target)
            self.hud.add_log(f"Action -> Opened/Switched to {target}")
            return f"Opened {target}." if ok else f"Could not open {target}."

        # Direct Prompt Sending ("send to antigravity: ..." / "tell gemini ...")
        m_send = re.search(
            r"\b(?:send to|type in|paste in|tell|ask)\s+(gemini|antigravity|anti[\s\-]?gravity)\s*(?:to|:|,)?\s+(.+)",
            text.strip(),
            re.I,
        )
        if m_send:
            target = "Gemini" if "gemini" in m_send.group(1).lower() else "Antigravity"
            prompt_to_send = m_send.group(2).strip()
            if prompt_to_send and is_app_allowed(target):
                switch_app(target)
                prev_ui = get_ui_snapshot(target, max_nodes=80, max_depth=10)
                focus_chat_input(target)
                ok = paste_and_send(prompt_to_send, press_enter=True, expected_app=target)
                verified = verify_send_started(target, prev_ui) if ok else False
                self.hud.add_log(f"Action -> Sent to {target} ({'verified' if verified else 'sent' if ok else 'blocked'})")
                return (
                    f"Sent that to {target}."
                    if ok
                    else f"Focus guard blocked pasting into {target}—please keep {target} visible."
                )

        # Direct Click Allow / Deny ("click allow in antigravity")
        m_click = re.search(r"\bclick\s+(allow|deny|cancel|send)\b(?:\s+(?:in|on)\s+(gemini|antigravity|anti[\s\-]?gravity))?", low)
        if m_click:
            btn_label = m_click.group(1).capitalize()
            raw_app = m_click.group(2) or ""
            target = "Gemini" if "gemini" in raw_app else ("Antigravity" if raw_app else (get_frontmost_app()[0] or "Antigravity"))
            if "antigravity" in target.lower():
                target = "Antigravity"
            if not is_app_allowed(target):
                return f"Blocked clicking inside {target} for safety."
            if btn_label == "Allow":
                ui_snap = get_ui_snapshot(target, max_nodes=80, max_depth=10)
                verdict, vreason = evaluate_popup(" | ".join(ui_snap.get("texts", [])[:8]))
                if verdict == "deny":
                    self.hud.add_log(f"Safety blocked Allow: {vreason}")
                    return f"Blocked Allow for safety: {vreason}"
            ok = click_button(target, btn_label)
            self.hud.add_log(f"Action -> Click {btn_label} in {target} ({'ok' if ok else 'not found'})")
            return f"Clicked {btn_label} in {target}." if ok else f"I could not find an {btn_label} button in {target}."

        return None

    def _execute_action_tags(self, reply: str) -> str:
        """
        Parse and execute chained Freefall-style macOS operator actions emitted by the LLM:
          [[SWITCH:Antigravity]]
          [[CLICK_ID:Gemini|#2]]          (smooth real mouse glide + click on numbered element)
          [[DBLCLICK_ID:Gemini|#2]]       (double-click numbered element)
          [[MOVE_ID:Gemini|#2]]           (smooth real mouse hover)
          [[CLICK_XY:Antigravity|500,820]] (vision normalized 0..1000 real mouse click)
          [[SCROLL:Gemini|down]]          (smooth real mouse scroll in app window)
          [[KEY:Antigravity|cmd+shift+n]]
          [[CLICK:Gemini|Scheduled Task Overview]]
          [[SEND:Antigravity|Create the next reel]]
          [[TYPE:Gemini|draft text]]
          [[WAIT:1.5]]
        """
        tag_re = re.compile(
            r"\[\[(SWITCH|MINIMIZE|KEY|CLICK|CLICK_ID|DBLCLICK_ID|MOVE_ID|CLICK_XY|SCROLL|DRAG|WINDOW|SEND_FILE|SEND|TYPE|WAIT|OVERRIDE|CLEAR_OVERRIDE|GO_ALONG):([^\]]+)\]\]"
        )
        matches = tag_re.findall(reply or "")
        clean_reply = tag_re.sub("", reply or "").strip()

        for kind, payload in matches:
            if kind == "WAIT":
                try:
                    sec = max(0.2, min(5.0, float(payload.strip())))
                    time.sleep(sec)
                except Exception:
                    time.sleep(1.0)
                continue

            if kind == "CLEAR_OVERRIDE":
                from agent import set_user_override
                set_user_override(clear=True)
                self.hud.add_log("Action -> Cleared user override")
                continue

            if kind == "GO_ALONG":
                from agent import start_dynamic_go_along
                gparts = [p.strip() for p in payload.split("|", 1)]
                g_app = gparts[0] if gparts else "auto"
                g_note = gparts[1] if len(gparts) == 2 else "Go along dynamically & allow safe permissions"
                t_task = start_dynamic_go_along(app=g_app, note=g_note)
                self.hud.set_sleep_mode(True)
                self.hud.add_log(f"Action -> Dynamic Go-Along ({t_task['app']})")
                continue

            if kind == "OVERRIDE":
                from agent import set_user_override
                oparts = [p.strip() for p in payload.split("|", 1)]
                if len(oparts) == 2:
                    o_app, o_cmd = oparts[0], oparts[1]
                else:
                    o_app, o_cmd = "auto", oparts[0]
                t_task = set_user_override(o_cmd, app=o_app)
                if t_task:
                    self.hud.add_log(f"Action -> Override ({t_task['app']}): {o_cmd[:48]}")
                continue

            parts = [p.strip() for p in payload.split("|", 1)]
            app_raw = parts[0]
            app_name = (
                "Gemini"
                if "gemini" in app_raw.lower()
                else ("Antigravity" if "antigravity" in app_raw.lower() else app_raw)
            )
            if not is_app_allowed(app_name):
                self.hud.add_log(f"Safety blocked {kind} on {app_name}")
                continue

            if kind == "SWITCH":
                switch_app(app_name)
                self.hud.add_log(f"Action -> Switch to {app_name}")
            elif kind == "MINIMIZE":
                ok = minimize_window(app_name)
                self.hud.add_log(f"Action -> Minimize {app_name} ({'ok' if ok else 'failed'})")
            elif kind in ("CLICK_ID", "DBLCLICK_ID", "MOVE_ID") and len(parts) == 2:
                raw_id = parts[1].lstrip("#").strip()
                try:
                    eid = int(raw_id)
                except ValueError:
                    continue
                switch_app(app_name)
                el = self._last_elements.get(eid)
                if el and el.get("label", "").lower() in ("allow", "approve", "accept"):
                    ui_snap = get_ui_snapshot(app_name, max_nodes=80, max_depth=10)
                    verdict, vreason = evaluate_popup(" | ".join(ui_snap.get("texts", [])[:8]))
                    if verdict == "deny":
                        self.hud.add_log(f"Safety blocked Allow: {vreason}")
                        continue
                ok = click_element_id(
                    self._last_elements,
                    eid,
                    clicks=2 if kind == "DBLCLICK_ID" else 1,
                    move_only=(kind == "MOVE_ID"),
                )
                self.hud.add_log(f"Action -> {kind} #{eid} in {app_name} ({'ok' if ok else 'miss'})")
            elif kind == "CLICK_XY" and len(parts) == 2:
                try:
                    nx_s, ny_s = parts[1].split(",", 1)
                    nx, ny = float(nx_s.strip()), float(ny_s.strip())
                    switch_app(app_name)
                    ok = click_normalized(app_name, nx, ny)
                    self.hud.add_log(f"Action -> Mouse click ({int(nx)},{int(ny)}) in {app_name} ({'ok' if ok else 'miss'})")
                except Exception:
                    pass
            elif kind == "SCROLL" and len(parts) == 2:
                # Supports "down", "up", "down|left" (sidebar), "down|right", "down|center"
                sub = [x.strip().lower() for x in parts[1].split("|")]
                direction = "up" if "up" in sub[0] else "down"
                region = sub[1] if len(sub) > 1 else "center"
                x_ratio = 0.16 if region == "left" else (0.84 if region == "right" else 0.50)
                switch_app(app_name)
                b = get_app_window_bounds(app_name)
                if b:
                    scroll_at(b[0] + b[2] * x_ratio, b[1] + b[3] * 0.5, direction=direction, amount=8)
                    self.hud.add_log(f"Action -> Scroll {direction} ({region}) in {app_name}")
            elif kind == "DRAG" and len(parts) == 2:
                try:
                    p1, p2 = parts[1].split("->", 1)
                    x1, y1 = [float(v.strip()) for v in p1.split(",")]
                    x2, y2 = [float(v.strip()) for v in p2.split(",")]
                    switch_app(app_name)
                    b = get_app_window_bounds(app_name)
                    if b:
                        wx, wy, ww, wh = b
                        drag_points(wx + (x1 / 1000.0) * ww, wy + (y1 / 1000.0) * wh, wx + (x2 / 1000.0) * ww, wy + (y2 / 1000.0) * wh)
                        self.hud.add_log(f"Action -> Dragged in {app_name}")
                except Exception:
                    pass
            elif kind == "WINDOW" and len(parts) == 2:
                preset = parts[1].strip().lower()
                switch_app(app_name)
                ok = move_window(app_name, preset)
                self.hud.add_log(f"Action -> Window {preset} on {app_name} ({'ok' if ok else 'failed'})")
            elif kind == "SEND_FILE" and len(parts) == 2:
                fpath = parts[1].strip()
                if copy_file_to_clipboard(fpath):
                    switch_app(app_name)
                    time.sleep(0.25)
                    press_shortcut("cmd+v")
                    time.sleep(0.45)
                    press_shortcut("enter")
                    self.hud.add_log(f"Action -> Sent file '{Path(fpath).name}' to {app_name}")
                else:
                    self.hud.add_log(f"Action -> File not found or blocked: {fpath}")
            elif kind == "KEY" and len(parts) == 2:
                combo = parts[1]
                switch_app(app_name)
                ok = press_shortcut(combo)
                self.hud.add_log(f"Action -> Key '{combo}' in {app_name} ({'ok' if ok else 'blocked'})")
            elif kind == "CLICK" and len(parts) == 2:
                label = parts[1]
                switch_app(app_name)
                if label.lower() in ("allow", "approve", "accept"):
                    ui_snap = get_ui_snapshot(app_name, max_nodes=80, max_depth=10)
                    verdict, vreason = evaluate_popup(" | ".join(ui_snap.get("texts", [])[:8]))
                    if verdict == "deny":
                        self.hud.add_log(f"Safety blocked Allow: {vreason}")
                        continue
                ok = click_button(app_name, label)
                self.hud.add_log(f"Action -> Click '{label}' in {app_name} ({'ok' if ok else 'not found'})")
            elif kind == "SEND" and len(parts) == 2:
                text_to_send = parts[1]
                switch_app(app_name)
                prev_ui = get_ui_snapshot(app_name, max_nodes=80, max_depth=10)
                focus_chat_input(app_name)
                ok = paste_and_send(text_to_send, press_enter=True, expected_app=app_name)
                verified = verify_send_started(app_name, prev_ui) if ok else False
                self.hud.add_log(f"Action -> Sent to {app_name} ({'verified' if verified else 'sent' if ok else 'focus-blocked'})")
            elif kind == "TYPE" and len(parts) == 2:
                text_to_type = parts[1]
                switch_app(app_name)
                ok = paste_and_send(text_to_type, press_enter=False, expected_app=app_name)
                self.hud.add_log(f"Action -> Typed into {app_name} ({'ok' if ok else 'focus-blocked'})")

        return clean_reply

    def _capture_safe_screen_context(self, user_text: str) -> tuple[str | None, str, str, str]:
        vision_on = self.hud.snapshot().get("vision_enabled", False)
        wants_screen = vision_on or bool(SCREEN_TRIGGER_RE.search(user_text))
        if not wants_screen:
            return None, "", "", ""

        low = user_text.lower()
        target = ""
        for kw, canonical in KNOWN_APPS:
            if kw in low:
                target = canonical
                break

        front_app, _ = get_frontmost_app()
        if not target:
            if front_app and is_app_allowed(front_app):
                target = front_app
            else:
                target = "Antigravity" if get_running_app("Antigravity") else "Gemini"

        if not is_app_allowed(target):
            return None, target, "", f"Privacy guard: {target} is blocked."

        # Bring target app to front BEFORE taking screenshot so we actually see its window!
        if get_running_app(target) is None or target.lower() not in (front_app or "").lower():
            switch_app(target, wait_sec=1.0)
            time.sleep(0.35)

        if get_running_app(target) is None:
            return None, target, "", f"{target} is not currently open."

        snap = get_ui_snapshot(target, max_nodes=80, max_depth=10)
        win_title = snap.get("window_title", "")

        sensitive, sens_reason = is_sensitive_context(
            text=win_title, app_name=target, window_title=win_title, has_image=True
        )
        if sensitive:
            return None, target, win_title, f"Privacy guard active ({sens_reason}) — skipped screenshot."

        tmp_img = Path(tempfile.gettempdir()) / f"mac_agent_live_vision_{int(time.time()*1000)}.png"
        shot = capture_app_window(target, tmp_img, max_width=1280)
        elems, table_text = get_element_table(target, limit=40)
        self._last_elements = elems
        if shot and shot.exists():
            note = f"Viewing {target} window '{win_title}'."
            if table_text:
                note += f"\nCLICKABLE ELEMENTS (use [[CLICK_ID:{target}|#N]] for exact cursor click):\n{table_text}"
            return str(shot), target, win_title, note
        if table_text:
            return None, target, win_title, f"{target} clickable elements:\n{table_text}"
        return None, target, win_title, f"Could not capture {target} window."

    def _stream_groq_reply(
        self,
        system_prompt: str,
        user_text: str,
        image_path: str | None,
        speak_audio: bool,
    ) -> tuple[str, str, float, float]:
        """Returns (reply_text, model_id, latency_s, tokens_per_sec)."""
        ok, reason = self.brain.quota.can_use_groq()
        if not ok or not self.brain.groq_key or self.brain.mode == "local_only":
            raise RuntimeError(reason or "Groq disabled")

        model = GROQ_VISION_MODEL if image_path else VOICE_MODEL
        messages = [{"role": "system", "content": sanitize_for_cloud(system_prompt)}]
        for u, a in list(self.history)[-6:]:
            messages.append({"role": "user", "content": sanitize_for_cloud(u)})
            messages.append({"role": "assistant", "content": sanitize_for_cloud(a)})

        if image_path:
            b64 = base64.b64encode(Path(image_path).read_bytes()).decode()
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": sanitize_for_cloud(user_text)},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            )
        else:
            messages.append({"role": "user", "content": sanitize_for_cloud(user_text)})

        body = {
            "model": model,
            "messages": messages,
            "max_tokens": 280,
            "temperature": 0.3,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"

        headers = {
            "Authorization": f"Bearer {self.brain.groq_key}",
            "Content-Type": "application/json",
        }
        t0 = time.time()
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers=headers,
            json=body,
            stream=True,
            timeout=25,
        )
        resp.raise_for_status()
        resp.encoding = "utf-8"

        full_text = ""
        buf = ""
        first_spoken = False
        actual_model = model
        comp_tokens = 0
        comp_time = 0.0
        chunk_count = 0

        for raw_line in resp.iter_lines(decode_unicode=True):
            if speak_audio and (self._stop_event.is_set() or self._barge_event.is_set()):
                break
            if not raw_line or not raw_line.startswith("data: "):
                continue
            payload = raw_line[6:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
                if chunk.get("model"):
                    actual_model = chunk["model"]
                # Groq sends x_groq.usage or top-level usage on final chunk
                usage = (chunk.get("x_groq") or {}).get("usage") or chunk.get("usage")
                if usage:
                    comp_tokens = int(usage.get("completion_tokens") or comp_tokens)
                    comp_time = float(usage.get("completion_time") or comp_time)
                choices = chunk.get("choices") or []
                delta = choices[0]["delta"].get("content") if choices else ""
            except Exception:
                continue
            if not delta:
                continue

            chunk_count += 1
            full_text += delta
            buf += delta
            # Never show or speak raw [[ACTION:...]] tags while streaming
            display_so_far = re.sub(r"\[\[[^\]]*\]?\]?", "", full_text).strip()
            if display_so_far:
                self.hud.update_last_ai_message(display_so_far)

            if speak_audio and "[[" not in buf:
                m = SENTENCE_END_RE.search(buf)
                if m and len(buf[: m.end()].strip()) >= 12:
                    sent = buf[: m.end()].strip()
                    buf = buf[m.end() :]
                    if not first_spoken:
                        first_spoken = True
                        self.hud.set_voice_state("speaking")
                        self.hud.set_status("Speaking...", "green")
                    self.speaker.push(sent)

        clean_tail = re.sub(r"\[\[[^\]]*\]?\]?", "", buf).strip()
        if speak_audio and clean_tail and not self._stop_event.is_set() and not self._barge_event.is_set():
            if not first_spoken:
                self.hud.set_voice_state("speaking")
                self.hud.set_status("Speaking...", "green")
            self.speaker.push(clean_tail)

        dt = max(0.05, time.time() - t0)
        est_tokens = comp_tokens or max(chunk_count, int(len(full_text.split()) * 1.35))
        tps = round(est_tokens / (comp_time if comp_time > 0 else dt), 1)
        self.brain.quota.record("groq", tokens=est_tokens)
        return full_text.strip(), actual_model, round(dt, 2), tps

    def _respond_to_turn(self, user_text: str, speak_audio: bool = True, raw_text: str | None = None) -> None:
        raw_in = raw_text if raw_text is not None else user_text
        user_text = _normalize_spoken_terms(user_text)
        source_kind = "voice" if speak_audio else "text"
        self.hud.add_chat_message("user", user_text)

        # 1. Check for instant voice/text control commands first
        cmd_reply = self._try_voice_command(user_text)
        if cmd_reply:
            _record_io_trace(source_kind, raw_in, user_text, cmd_reply, cmd_reply, ["instant_cmd"], meta="system · instant")
            self.hud.add_chat_message("ai", cmd_reply, meta="system · instant")
            if speak_audio:
                self.hud.set_voice_state("speaking")
                self.hud.set_status("Speaking...", "green")
                self.speaker.start_turn()
                self.speaker.push(cmd_reply)
                self.speaker.finish_and_wait()
            else:
                self.hud.set_status("Ready", "green")
            return

        self.hud.add_chat_message("ai", "...")
        self.hud.set_status("Thinking...", "amber")
        if speak_audio:
            self.hud.set_voice_state("thinking")

        img_path, target_app, win_title, screen_note = self._capture_safe_screen_context(user_text)
        if img_path:
            self.hud.add_log(f"Vision: inspecting {target_app}")

        # Determine exact active model identity BEFORE calling so the model answers truthfully
        will_use_local = self.brain.mode == "local_only" or not self.brain.groq_key
        active_provider = "Local MLX (on-device)" if will_use_local else "Groq Cloud"
        active_model_id = (
            "mlx-community/Qwen3-VL-4B-Instruct-4bit"
            if will_use_local
            else (GROQ_VISION_MODEL if img_path else VOICE_MODEL)
        )

        system_prompt = (
            "You are a fast, honest personal AI assistant running in mac-agent on macOS.\n"
            f"YOUR EXACT RUNTIME INFO:\n"
            f"- Routing Mode: {self.brain.mode}\n"
            f"- Active Provider: {active_provider}\n"
            f"- Exact Model Name: {active_model_id}\n"
            f"- Screen Vision Attached This Turn: {'YES (' + target_app + ')' if img_path else 'NO'}\n"
            "CAPABILITIES & REAL MACOS CURSOR + KEYBOARD ACTIONS (LOCKED TO ANTIGRAVITY & GEMINI ONLY):\n"
            "- You HAVE real macOS smooth mouse cursor + Accessibility + keyboard control strictly over Antigravity and Gemini.\n"
            "- Append one or more action tags at the VERY END of your reply (executed in order, hidden from the user):\n"
            "  * Open, restore, or switch to Gemini/Antigravity: [[SWITCH:Gemini]] or [[SWITCH:Antigravity]]\n"
            "  * Minimize Gemini/Antigravity window: [[MINIMIZE:Gemini]] or [[MINIMIZE:Antigravity]]\n"
            "  * Click numbered element with smooth cursor (PREFERRED when element table is given): [[CLICK_ID:App|#2]] or [[DBLCLICK_ID:App|#5]]\n"
            "  * Hover cursor over element: [[MOVE_ID:App|#2]]\n"
            "  * Click by visual coordinates (0..1000 inside window, e.g. Antigravity's bottom-right model picker): [[CLICK_XY:Antigravity|860,925]]\n"
            "  * Open any file in Antigravity Explorer/Quick Open: [[SWITCH:Antigravity]] [[KEY:Antigravity|cmd+p]] [[WAIT:0.4]] [[TYPE:Antigravity|filename]] [[WAIT:0.4]] [[KEY:Antigravity|enter]]\n"
            "  * Change model in Gemini: [[SWITCH:Gemini]] [[CLICK:Gemini|Choose model]] [[WAIT:0.6]] [[CLICK:Gemini|Hydrogen]]\n"
            "  * Scroll window/sidebar up or down: [[SCROLL:Telegram|down|left]] (for left chat list/sidebar), [[SCROLL:App|down|center]], or [[SCROLL:App|up|right]]\n"
            "  * Move/snap window: [[WINDOW:Telegram|left]] or [[WINDOW:Antigravity|full]] (left/right/full/center)\n"
            "  * Drag smoothly (0..1000 coords): [[DRAG:App|200,500->600,500]]\n"
            "  * Copy & send a real file into an open chat: [[SEND_FILE:Telegram|~/path/to/file.mp4]]\n"
            "  * Press shortcut (new window = cmd+shift+n or cmd+n): [[KEY:App|cmd+shift+n]]\n"
            "  * Click by label: [[CLICK:App|Exact Label]]\n"
            "  * Focus chat & send message/prompt (pastes AND presses Enter): [[SEND:App|message text]]\n"
            "  * Paste without pressing Enter: [[TYPE:App|text]] (follow with [[KEY:App|enter]] if you need to send)\n"
            "  * Start Dynamic Go-Along mode (continuously allow safe permissions & reply positively until app finishes, then wait 5m -> scheduled -> playbook): [[GO_ALONG:Gemini|go along & allow permissions]] or [[GO_ALONG:Antigravity|go along & allow permissions]]\n"
            "  * Queue a custom user instruction that OVERWRITES the default playbook (Tier-1 priority): [[OVERRIDE:Gemini|exact instruction]] or [[OVERRIDE:Antigravity|exact instruction]]\n"
            "  * Clear custom override and return to playbook: [[CLEAR_OVERRIDE:all]]\n"
            "  * Wait between steps: [[WAIT:1.2]]\n"
            "- CRITICAL UI-VS-CHAT RULE: NEVER use [[SEND:...]] or [[OVERRIDE:...]] for UI actions like opening/switching an app, clicking a button, or changing a model dropdown (e.g. 'Change Neon to Hydrogen'). For UI actions, ALWAYS use [[SWITCH:...]], [[CLICK_ID:...]], [[CLICK:...]], or [[CLICK_XY:...]]! Only use [[SEND:...]] when the user explicitly wants you to send a chat message/prompt inside Gemini or Antigravity.\n"
            "- PRIORITY RULE: Whenever the user gives you a multi-step video/coding goal for Gemini or Antigravity in agent mode (by voice or typing), use [[OVERRIDE:App|instruction]] (or [[GO_ALONG:App|...]] when asked to go along dynamically) — user commands ALWAYS overwrite the default playbook!\n"
            "- Only emit action tags when the user asks you to perform an action. When sending a message in any app (Telegram, Gemini, Antigravity), ALWAYS make sure Enter is pressed via [[SEND:...]] or [[KEY:App|enter]].\n"
            "WORKFLOW KNOWLEDGE (TRAINED PRODUCER RULES):\n"
            "- Antigravity = ChintaBox 9:16 Bengali Math Tricks Reels (4-Gate rule: Gate 1 Script w/ fresh numbers & Dhaka Bangla before ANY TTS -> Gate 2 fresh Hook preview -> Gate 3 full preview w/ Turtle mascot, Theme 3 title + Yellow-Box subs -> Gate 4 render).\n"
            "- Gemini = 9:16 Stickman Shorts from 75_greatest_motivational_stories.md (2-Gate + Render: Gate 1 95-130w script + 5-row beat plan + Dark-Void cutaway -> Gate 2 Puck 1.03x audio + StickmanEngine faceless puppets + 6 preview_sample PNGs -> Final Render w/ volumedetect).\n"
            "- NEVER allow Antigravity & Gemini to render MP4s simultaneously on 16 GB RAM, and NEVER approve rendering before visual QC passes.\n"
            "RULES:\n"
            "1. If asked your model name, provider, or mode, state the EXACT Model Name and Active Provider above honestly.\n"
            "2. If a screenshot is attached, describe or help with what you see directly.\n"
            "3. BREVITY RULE: When performing an action, reply in 3 to 8 words MAX (e.g. 'Done, sent it.' or 'Opening Telegram.'). NEVER narrate or explain the step-by-step process you did!\n"
            "4. For normal questions (no action), answer in 1 to 3 crisp sentences—no markdown symbols or asterisks.\n"
            "5. LANGUAGE RULE: If the user speaks Bengali OR Banglish, reply in Bengali script; if English, reply in English."
        )
        if screen_note:
            system_prompt += f"\nScreen Context: {screen_note}"

        barge_done = threading.Event()
        barge_started = threading.Event()
        self._barge_event.clear()

        def _ensure_barge_monitor():
            if not speak_audio or barge_started.is_set():
                return
            barge_started.set()

            def _on_barge():
                self._barge_event.set()
                self.speaker.abort()
                self.hud.set_voice_state("listening")
                self.hud.set_status("Listening...", "cyan")
                self.hud.add_log("Interrupted by user voice (barge-in)")

            threading.Thread(
                target=monitor_barge_in,
                args=(barge_done, _on_barge, self._room_noise_floor, self.hud.set_audio_level),
                daemon=True,
            ).start()

        if speak_audio:
            self.speaker.start_turn()
            # Start barge-in monitor once first audio begins playing (~0.35s)
            threading.Timer(0.35, _ensure_barge_monitor).start()

        reply = ""
        meta = ""
        try:
            reply, actual_model, dt, tps = self._stream_groq_reply(
                system_prompt, user_text, img_path, speak_audio
            )
            tag = " (vision)" if img_path else ""
            meta = f"{_short_model_name(actual_model)}{tag} · {tps} tok/s · {dt}s"
            self.hud.set_speed_text(f"{_short_model_name(actual_model)} · {tps} tok/s")
        except Exception:
            # Seamless fallback to Local MLX / Brain.think()
            local_sys = system_prompt.replace(active_provider, "Local MLX (on-device)").replace(
                active_model_id, "mlx-community/Qwen3-VL-4B-Instruct-4bit"
            )
            hist = "\n".join([f"User: {u}\nAssistant: {a}" for u, a in list(self.history)[-6:]])
            prompt = f"{hist}\nUser: {user_text}".strip()
            res = self.brain.think(
                prompt=prompt,
                system=local_sys,
                image_path=img_path,
                task_type="deep",
                app_name=target_app or "Antigravity",
                window_title=win_title,
                max_tokens=220,
            )
            reply = res.text.strip()
            est_toks = max(1, int(len(reply.split()) * 1.35))
            tps = round(est_toks / max(0.2, res.latency_s), 1)
            meta = f"{_short_model_name(res.model)} (local) · {tps} tok/s · {res.latency_s}s"
            self.hud.set_speed_text(f"{_short_model_name(res.model)} · {tps} tok/s")
            if speak_audio and not self._barge_event.is_set():
                self.hud.set_voice_state("speaking")
                self.hud.set_status("Speaking...", "green")
                self.speaker.push(reply)
        finally:
            if img_path:
                Path(img_path).unlink(missing_ok=True)

        found_tags = re.findall(r"\[\[[^\]]+\]\]", reply or "")
        clean_reply = self._execute_action_tags(reply)
        _record_io_trace(source_kind, raw_in, user_text, reply, clean_reply or "(done)", found_tags, meta=meta)
        self.hud.update_last_ai_message(clean_reply or "(done)", meta=meta)
        if speak_audio:
            self.speaker.finish_and_wait()
            barge_done.set()

        q = self.brain.quota.status()
        self.hud.set_quota(q["groq_used"], q["groq_budget"], q["local_used"])
        if clean_reply:
            self.history.append((user_text, clean_reply))
            self.hud.add_log(f"AI [{meta}]: {clean_reply[:45]}")
        if not speak_audio:
            self.hud.set_status("Ready", "green")

    def _loop(self) -> None:
        self.hud.add_log("Live voice active")
        while self.active and not self._stop_event.is_set():
            self.hud.set_voice_state("listening")
            self.hud.set_status("Listening...", "cyan")
            try:
                wav, peak_rms, max_mid_pause = record_utterance(
                    self._stop_event,
                    on_level=self.hud.set_audio_level,
                    silence_seconds=self.profile.get_silence_seconds(),
                )
            except Exception as e:
                self.hud.set_status("Mic permission needed", "red")
                self.hud.add_log(f"Mic error: {e}")
                break

            if self._stop_event.is_set():
                break
            if wav is None:
                if peak_rms > 0:
                    self._room_noise_floor = peak_rms
                continue

            self.hud.set_voice_state("thinking")
            self.hud.set_status("Transcribing...", "amber")
            cur_lang = self.hud.snapshot().get("voice_lang", "en")
            try:
                if cur_lang == "bn":
                    try:
                        user_text = transcribe_google_bn(wav)
                    except Exception:
                        user_text = transcribe_groq(
                            wav,
                            self.brain.groq_key,
                            peak_rms,
                            whisper_prompt=self.profile.get_whisper_prompt(lang="bn"),
                            lang="bn",
                        )
                        self.brain.quota.record("groq")
                else:
                    user_text = transcribe_groq(
                        wav,
                        self.brain.groq_key,
                        peak_rms,
                        whisper_prompt=self.profile.get_whisper_prompt(lang="en"),
                        lang="en",
                    )
                    self.brain.quota.record("groq")
                q_stt = self.brain.quota.status()
                self.hud.set_quota(q_stt["groq_used"], q_stt["groq_budget"], q_stt["local_used"])
            except Exception as e:
                self.hud.add_log(f"STT error: {str(e)[:45]}")
                continue
            finally:
                wav.unlink(missing_ok=True)

            if not user_text:
                # Filtered out as background noise / Whisper phantom
                continue

            raw_heard = user_text
            user_text = _normalize_spoken_terms(raw_heard)
            # Gradually learn user's natural pause cadence & voice level
            self.profile.update_from_turn(max_mid_pause, peak_rms, user_text)

            self.hud.add_log(f"You: {user_text[:55]}")
            if user_text.lower().strip(".!? ") in STOP_PHRASES:
                self.speaker.start_turn()
                self.speaker.push("Okay, stopping voice mode.")
                self.speaker.finish_and_wait()
                break

            self._respond_to_turn(user_text, speak_audio=True, raw_text=raw_heard)

        self.active = False
        self.hud.set_audio_level(0.0)
        self.hud.set_voice_state("off")
        self.hud.set_status("Ready", "green")
