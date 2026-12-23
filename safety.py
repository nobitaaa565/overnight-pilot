#!/usr/bin/env python3
"""
Hardcoded Safety Gate & Anti-Loop Circuit Breaker (safety.py)
Runs BELOW the LLM—even if an LLM hallucinates "click_allow", dangerous actions
are deterministically blocked here.
"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

_HOME_DIR_ESC = re.escape(str(Path.home()))
_DEFAULT_APPS_CONFIG = Path(
    os.environ.get(
        "NOTCH_APPS_CONFIG",
        str(Path(__file__).resolve().parent / "pilot" / "apps_config.json"),
    )
)

# Hard DENY patterns — NEVER auto-approve under any circumstances
DENY_PATTERNS = [
    re.compile(r"\brm\s+-[a-zA-Z]*[rf]", re.I),
    re.compile(r"\brmdir\b", re.I),
    re.compile(r"\bsudo\b", re.I),
    re.compile(r"\bchmod\s+777\b|\bchown\b", re.I),
    re.compile(r"\bmkfs\b|\bdd\s+if=", re.I),
    re.compile(r"curl\s+.*\|\s*(?:ba)?sh", re.I),
    re.compile(r"wget\s+.*\|\s*(?:ba)?sh", re.I),
    re.compile(r"\bgit\s+push\s+.*--force\b|\bgit\s+reset\s+--hard\b", re.I),
    re.compile(r"\bdrop\s+table\b|\btruncate\b", re.I),
    re.compile(r"\.env\b|\.ssh\b|keychain|id_rsa|id_ed25519|password", re.I),
    re.compile(r"\bshutdown\b|\breboot\b|\bkillall\b", re.I),
    re.compile(r"/System/|/Library/|/etc/|/usr/bin/", re.I),
    # Block broad home-folder connection prompts on any machine
    re.compile(rf"(?:connect|access)\s+folder.*(?:\$HOME|{_HOME_DIR_ESC}/?(?:\s|$|\"|'))", re.I),
]

# Safe auto-allow patterns (only applied AFTER all DENY_PATTERNS pass)
SAFE_ALLOW_PATTERNS = [
    re.compile(r"\bffmpeg\b|\bffprobe\b|\brsvg-convert\b|\bsox\b|\bedge-tts\b", re.I),
    re.compile(r"\bpython3?\b|\bnode\b|\bnpm\b|\bnpx\b", re.I),
    re.compile(r"\bplaywright\b|\bpuppeteer\b|\bchromium\b", re.I),
    re.compile(r"\bgen_voice_gemini\.py\b|\brender_svg_local\.py\b|\brender_reel\.py\b|\bsync_captions\.py\b|\bqc_frames\.py\b|\bmix_audio\.py\b", re.I),
    re.compile(r"\bupload_youtube\.py\b|\b(?:render|upload|schedule|export|build|mix|sync|batch)[a-zA-Z0-9_-]*\.command\b|\byoutube_uploader\b|\byoutube-agent\b|--publish-at", re.I),
    re.compile(r"(?:www\.|youtube\.|oauth2\.)?googleapis\.com|generativelanguage\.googleapis\.com", re.I),
    re.compile(r"allow\s+python\s+packages|install.*(?:pillow|pil|numpy)", re.I),
    re.compile(r"\brm\s+[^\n;|&]*(?:preview_sample_|vo_raw|chunk_|_qc|_vo_tmp)", re.I),
    re.compile(r"\b(?:mkdir|ls|find|cp|mv|cat|head|tail|wc|lsof|pgrep|stat)\b|\bchmod\s+\+x\s+render\.command\b", re.I),
    re.compile(r"render|export|generate|build|preview|audio|tts|voiceover|mix_audio|volumedetect", re.I),
]

DEFAULT_ALLOWED_APPS = ["Gemini", "Antigravity"]
DEFAULT_ALLOWED_CHROME_DOMAINS = ["aistudio.google.com", "gemini.google.com", "localhost", "127.0.0.1"]


def load_apps_config() -> dict:
    if _DEFAULT_APPS_CONFIG.exists():
        try:
            data = json.loads(_DEFAULT_APPS_CONFIG.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "allowed_apps": [str(a).strip() for a in data.get("allowed_apps", DEFAULT_ALLOWED_APPS) if str(a).strip()],
                    "allowed_chrome_domains": [str(d).strip().lower() for d in data.get("allowed_chrome_domains", DEFAULT_ALLOWED_CHROME_DOMAINS) if str(d).strip()],
                }
        except Exception:
            pass
    return {
        "allowed_apps": list(DEFAULT_ALLOWED_APPS),
        "allowed_chrome_domains": list(DEFAULT_ALLOWED_CHROME_DOMAINS),
    }


def save_apps_config(cfg: dict) -> dict:
    _DEFAULT_APPS_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    _DEFAULT_APPS_CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return cfg


def get_allowed_apps() -> list[str]:
    return load_apps_config()["allowed_apps"]


def get_allowed_chrome_domains() -> tuple[str, ...]:
    return tuple(load_apps_config()["allowed_chrome_domains"])


def add_allowed_app(app_name: str) -> dict:
    clean = (app_name or "").strip()
    cfg = load_apps_config()
    if clean and not any(a.lower() == clean.lower() for a in cfg["allowed_apps"]):
        cfg["allowed_apps"].append(clean)
        save_apps_config(cfg)
    return cfg


def add_allowed_chrome_domain(domain: str) -> dict:
    clean = (domain or "").strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
    cfg = load_apps_config()
    if clean and clean not in cfg["allowed_chrome_domains"]:
        cfg["allowed_chrome_domains"].append(clean)
        save_apps_config(cfg)
    return cfg


def is_app_allowed(app_name: str) -> bool:
    name = (app_name or "").strip().lower()
    if not name:
        return False
    return any(a.lower() in name or name in a.lower() for a in get_allowed_apps())


def evaluate_popup(popup_text: str) -> tuple[str, str]:
    """
    Deterministic check on permission popup text.
    Returns: ("allow" | "deny" | "review", reason)
    """
    txt = (popup_text or "").strip()
    if not txt:
        return "review", "Empty popup text"

    for pat in DENY_PATTERNS:
        m = pat.search(txt)
        if m:
            return "deny", f"Blocked by hard safety rule: matched '{m.group(0)}'"

    for pat in SAFE_ALLOW_PATTERNS:
        m = pat.search(txt)
        if m:
            return "allow", f"Matched safe allowlist pattern '{m.group(0)}'"

    return "review", "Not in safe auto-allow list"


@dataclass
class StallGuard:
    """Prevents infinite loops or 6-hour hangs on a single stuck task."""

    max_identical_actions: int = 3
    stall_timeout_sec: int = 600  # 10 minutes without UI change
    _last_ui_hash: str = ""
    _last_change_ts: float = field(default_factory=time.time)
    _recent_actions: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self._last_ui_hash = ""
        self._last_change_ts = time.time()
        self._recent_actions.clear()

    def check_ui(self, ui_summary: str) -> tuple[bool, str]:
        h = hashlib.sha256((ui_summary or "").encode()).hexdigest()[:16]
        now = time.time()
        if h != self._last_ui_hash:
            self._last_ui_hash = h
            self._last_change_ts = now
            return False, ""
        elapsed = now - self._last_change_ts
        if elapsed >= self.stall_timeout_sec:
            return True, f"UI unchanged for {int(elapsed)}s (stall limit {self.stall_timeout_sec}s)"
        return False, ""

    def record_action(self, action_sig: str) -> tuple[bool, str]:
        self._recent_actions.append(action_sig)
        if len(self._recent_actions) > self.max_identical_actions:
            self._recent_actions = self._recent_actions[-self.max_identical_actions :]
        if (
            len(self._recent_actions) == self.max_identical_actions
            and len(set(self._recent_actions)) == 1
        ):
            return True, f"Repeated identical action '{action_sig}' {self.max_identical_actions} times"
        return False, ""
