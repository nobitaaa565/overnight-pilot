#!/usr/bin/env python3
"""
Dual-App Autonomous Producer Brain & Gate State Machine (producer.py)

Trained directly on MASTER_PLAYBOOK.md for:
  1. Antigravity IDE — 9:16 Bengali Math Tricks Reels (4-Gate Workflow:
     GATE_1_SCRIPT -> GATE_2_HOOK -> GATE_3_FULL_PREVIEW -> GATE_4_RENDER -> DONE)
     * Protects precious Google AI Studio TTS quota by enforcing 100% math/Bangla/originality
       at Gate 1 BEFORE any voiceover is synthesized.
     * Reads lossless Bengali transcripts & Playwright QC PNGs directly from disk.
  2. Gemini Desktop App — 9:16 Stickman Shorts (2-Gate + Render Workflow:
     START -> GATE_1_SCRIPT -> GATE_2_QC -> GATE_3_RENDER -> DONE)
     * Enforces Section 8.1 exact 1-line starter prompt with anti-repeat memory.
     * Tiles preview_sample_0..5.png into a single 3x2 sheet for 1-call Vision QC.
     * Verifies vo_script.txt, audio_master.mp3 (-14..-16 dB), StickmanEngine discipline,
       and final 1080x1920 MP4 via ffprobe + volumedetect.
     * Coordinates global 16 GB RAM render.lock so Antigravity & Gemini NEVER render concurrently.
"""

import json
import re
import time
from pathlib import Path
from typing import Any

from PIL import Image

from brain import Brain
from memory import (
    LOGS_DIR,
    RecentVideosMemory,
    acquire_render_lock,
    active_render_processes,
    build_gemini_starter_prompt,
    is_render_lock_free,
    make_contact_sheet,
    release_render_lock,
    verify_audio_file,
    verify_mp4_file,
)

PROJECT_DIR = Path(__file__).resolve().parent
ANTIGRAVITY_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"

# Short, natural Gate commands (Gemini & Antigravity chats already know their full skills)
GEMINI_GATE1_APPROVAL = "Approved. Proceed to Gate 2 and stop at the QC samples (don't render MP4 yet)."

GEMINI_LOCKED_DEFAULTS_REPLY = "Use the locked defaults."

GEMINI_PATH_FIX_REPLY = 'Prefix shell commands with export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH" and retry.'

# Banned formal Bangla words & inverted Bangla percentage regex
BANNED_BANGLA_RE = re.compile(r"(অবৈধ|বৈধতা|বৈধ)")
INVERTED_PCT_RE = re.compile(r"(?:[0-9০-৯]+%\s*এর\s*[0-9০-৯]+)")


# =====================================================================
# IMAGE TILING HELPER (6 QC samples -> 1 single Vision API call!)
# =====================================================================

def tile_images_grid(image_paths: list[Path], out_path: Path, cols: int = 3, tile_w: int = 360) -> Path | None:
    """Combine multiple QC PNGs into one crisp labeled contact sheet for 1-call Vision QC."""
    valid = [p for p in image_paths if p.exists() and p.stat().st_size > 1000]
    if not valid:
        return None
    imgs = []
    for p in valid[:6]:
        try:
            im = Image.open(p).convert("RGB")
            ratio = tile_w / max(1, im.width)
            im = im.resize((tile_w, max(1, int(im.height * ratio))), Image.Resampling.LANCZOS)
            imgs.append(im)
        except Exception:
            continue
    if not imgs:
        return None

    rows = (len(imgs) + cols - 1) // cols
    cell_h = max(im.height for im in imgs)
    canvas = Image.new("RGB", (cols * tile_w, rows * cell_h), (12, 14, 18))
    for idx, im in enumerate(imgs):
        r, c = divmod(idx, cols)
        canvas.paste(im, (c * tile_w, r * cell_h))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, optimize=True)
    return out_path


# =====================================================================
# DIRECT DISK INSPECTORS (LOSSLESS, 0 OCR ERRORS)
# =====================================================================

def inspect_latest_antigravity_transcript(exclude_conv_id: str | None = None) -> dict[str, Any]:
    """
    Read the newest Antigravity conversation transcript directly from ~/.gemini/antigravity/brain/.
    Returns: {conv_id, mtime_age_s, last_role, last_text, qc_pngs}
    """
    if not ANTIGRAVITY_BRAIN_ROOT.exists():
        return {"found": False}

    candidates = []
    for d in ANTIGRAVITY_BRAIN_ROOT.iterdir():
        if not d.is_dir() or (exclude_conv_id and d.name == exclude_conv_id):
            continue
        tfile = d / ".system_generated" / "logs" / "transcript.jsonl"
        if tfile.exists():
            candidates.append((tfile.stat().st_mtime, d, tfile))
    if not candidates:
        return {"found": False}

    candidates.sort(key=lambda x: x[0], reverse=True)
    mtime, conv_dir, tfile = candidates[0]
    age_s = round(time.time() - mtime, 1)

    last_role = ""
    last_text = ""
    try:
        lines = tfile.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in reversed(lines[-40:]):
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            role = str(obj.get("role") or obj.get("type") or "").lower()
            text = ""
            if isinstance(obj.get("text"), str):
                text = obj["text"]
            elif isinstance(obj.get("content"), str):
                text = obj["content"]
            elif isinstance(obj.get("parts"), list):
                text = "\n".join(str(p.get("text", "")) for p in obj["parts"] if isinstance(p, dict) and p.get("text"))
            if text.strip() and len(text.strip()) > 12 and not text.strip().startswith("Created At:"):
                if role in ("", "assistant", "model", "agent", "ai", "response"):
                    last_role = role
                    last_text = text.strip()[:4500]
                    break
    except Exception:
        pass

    qc_pngs = sorted(conv_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:6]
    return {
        "found": True,
        "conv_id": conv_dir.name,
        "mtime_age_s": age_s,
        "last_role": last_role,
        "last_text": last_text,
        "qc_pngs": qc_pngs,
    }


def deterministic_audit_math_script(script_text: str, mem: RecentVideosMemory) -> list[str]:
    """
    Deterministic zero-token audit for Antigravity Math Tricks Reel Gate 1:
      - Catches banned formal words (অবৈধ/বৈধ)
      - Catches inverted Dhaka Bangla math grammar (৭% এর ৪০০ instead of ৪০০ এর ৭%)
      - Checks for recycled numbers against recent_videos_memory.json
    """
    issues = []
    if not script_text or len(script_text.strip()) < 40:
        return ["Script text appears empty or too short to audit."]

    bad_words = sorted(set(BANNED_BANGLA_RE.findall(script_text)))
    if bad_words:
        issues.append(f"Banned formal Bangla wording found ({', '.join(bad_words)}) — replace with 'সঠিক না' / 'ভুল' / 'সঠিক'.")

    inv = INVERTED_PCT_RE.findall(script_text)
    if inv:
        issues.append(f"Inverted Bangla math grammar ({', '.join(inv[:3])}) — use Dhaka Bangla order like '৪০০ এর ৭%'.")

    # Extract multi-digit numbers (ASCII or Bengali digits) to check recycling
    bn_trans = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
    nums = re.findall(r"\b\d{2,4}\b", script_text.translate(bn_trans))
    overlaps = mem.check_reel_number_overlap(nums)
    issues.extend(overlaps)
    return issues


def deterministic_audit_stickman_disk(out_dir: str | Path) -> dict[str, Any]:
    """
    Deterministic Section 8.3 & 8.4 disk audit for a Gemini Stickman Short folder:
      - Checks vo_script.txt (single paragraph, 0 blank lines, 95-130 words)
      - Checks audio_master.mp3 (35-48s, -14..-16 dB mean, peak < -0.5 dB)
      - Checks reel.js (uses StickmanEngine, did not rewrite drawPuppet)
      - Lists preview_sample_0..5.png and any finished .mp4
    """
    d = Path(out_dir)
    if not d.exists():
        return {"exists": False, "issues": [], "samples": [], "mp4": None, "newest_mtime_age_s": 99999}

    issues: list[str] = []
    mtimes = [p.stat().st_mtime for p in d.rglob("*") if p.is_file()]
    newest_age = round(time.time() - max(mtimes), 1) if mtimes else 99999

    # 1. vo_script.txt check
    vo_script = d / "vo_script.txt"
    word_count = 0
    if vo_script.exists():
        raw = vo_script.read_text(encoding="utf-8", errors="replace").strip()
        if "\n\n" in raw:
            issues.append("vo_script.txt has blank lines (must be 1 continuous single-take paragraph).")
        word_count = len(raw.split())
        if word_count < 80 or word_count > 145:
            issues.append(f"vo_script.txt word count is {word_count} (target 95–130 words for 35–46s runtime).")

    # 2. audio_master.mp3 check
    audio_info = None
    audio_mp3 = d / "audio_master.mp3"
    if audio_mp3.exists():
        audio_info = verify_audio_file(audio_mp3, min_sec=32.0, max_sec=50.0)
        issues.extend(audio_info.get("issues", []))

    # 3. reel.js StickmanEngine discipline check
    reel_js = d / "reel.js"
    if reel_js.exists():
        code = reel_js.read_text(encoding="utf-8", errors="replace")
        if "StickmanEngine" not in code:
            issues.append("reel.js does not reference window.StickmanEngine.")
        if re.search(r"function\s+drawPuppet\s*\(", code):
            issues.append("reel.js rewrote drawPuppet() instead of using universal StickmanEngine.")

    # 4. QC samples & final MP4
    samples = sorted(d.glob("preview_sample_*.png"))
    mp4s = [p for p in sorted(d.glob("*.mp4")) if p.stat().st_size > 1_000_000]
    mp4_path = mp4s[0] if mp4s else None
    mp4_info = verify_mp4_file(mp4_path, expected_w=1080, expected_h=1920, min_sec=28.0) if mp4_path else None

    return {
        "exists": True,
        "newest_mtime_age_s": newest_age,
        "word_count": word_count,
        "audio": audio_info,
        "samples": samples,
        "mp4": mp4_path,
        "mp4_info": mp4_info,
        "issues": issues,
    }


def _resolve_stickman_out_dir(task: dict[str, Any]) -> Path:
    """
    Locate the active project directory for this Stickman story.
    Checks task['out_dir'] first (only if it belongs to THIS story), then scans both
    ~/work/faceless-videos/stickman-shorts and ~/work/gemini-works/reels
    for a folder matching THIS story's number/title (never another story's finished folder!).
    """
    snum = str(task.get("story_number") or "")
    slug = str(task.get("slug") or "story")
    default_dir = Path(f"{Path.home()}/work/faceless-videos/stickman-shorts/{slug}")

    explicit = Path(task.get("out_dir") or str(default_dir))
    # Guard against stale/wrong story-NN path assigned to another story
    m_exp = re.search(r"story[-_]?(\d+)", explicit.name.lower())
    if m_exp and snum and m_exp.group(1).lstrip("0") != snum.lstrip("0"):
        explicit = default_dir
    if explicit.exists():
        return explicit

    search_roots = (
        (Path.home() / "work/faceless-videos/stickman-shorts"),
        (Path.home() / "work/gemini-works/reels"),
    )
    started_ts = float(task.get("started_ts") or 0)
    stop_words = {"story", "about", "classic", "personal", "motivation", "greatest", "short", "first"}
    title_words = [
        w.lower()
        for w in re.findall(r"[A-Za-z]{4,}", str(task.get("title") or ""))
        if w.lower() not in stop_words
    ]

    best_path = None
    best_score = (0, 0.0)
    for root in search_roots:
        if not root.exists():
            continue
        for item in root.iterdir():
            if not item.is_dir():
                continue
            nl = item.name.lower()
            # Never hijack a folder explicitly tagged with a DIFFERENT story number!
            m_other = re.search(r"story[-_]?(\d+)", nl)
            if m_other and snum and m_other.group(1).lstrip("0") != snum.lstrip("0"):
                continue
            try:
                mtime = item.stat().st_mtime
            except OSError:
                continue
            name_score = 0
            if snum and re.search(rf"story[-_]?0*{re.escape(snum)}\b", nl):
                name_score += 5
            name_score += sum(2 for w in title_words if w in nl)
            # Require at least one real name match (never match purely on mtime!)
            if name_score == 0:
                continue
            time_bonus = 2 if (started_ts > 0 and mtime >= started_ts) else 0
            total = name_score + time_bonus
            if (total, mtime) > best_score:
                best_score = (total, mtime)
                best_path = item
    return best_path or default_dir


def _extract_latest_gemini_reply(ui_snapshot: dict[str, Any], task: dict[str, Any]) -> tuple[str, bool]:
    """
    Extract ONLY Gemini's newest reply for the current story (strictly AFTER our latest prompt),
    stripping Gemini footer boilerplate. Returns (reply_text, was_stopped_by_user).
    """
    raw_texts = ui_snapshot.get("texts") or []
    footer_skip = (
        "files in your connected folders are backed up",
        "gemini is ai and can make mistakes",
    )
    cleaned: list[str] = []
    for t in raw_texts:
        tl = t.strip().lower()
        if not tl or tl in ("info", "expanded", "collapsed", "copy", "copy table", "download code"):
            continue
        if any(tl.startswith(f) for f in footer_skip):
            continue
        cleaned.append(t.strip())

    # Detect if the very last turn was stopped by user
    tail_stopped = bool(cleaned and "you stopped this response" in cleaned[-1].lower())

    # Find the last user prompt sent for this story so we NEVER audit old turns from earlier stories!
    snum = str(task.get("story_number") or "")
    last_prompt_idx = -1
    for i, t in enumerate(cleaned):
        tl = t.lower()
        if (
            "using my local kinetic-parable-shorts skill" in tl
            or (snum and f"generate story #{snum}" in tl)
            or (snum and f"story #{snum}" in tl and "stop" in tl)
            or tl.startswith("approved. proceed to gate 2")
            or tl.startswith("qc passes.")
            or tl.startswith("fix these before rendering")
            or tl.startswith("too similar to a recent")
            or tl.startswith("script and beat plan approved")
            or tl.startswith("tighten the opening")
        ):
            last_prompt_idx = i

    if last_prompt_idx >= 0 and last_prompt_idx + 1 < len(cleaned):
        reply_chunks = cleaned[last_prompt_idx + 1 :]
    else:
        reply_chunks = cleaned[-6:]

    reply_chunks = [c for c in reply_chunks if "you stopped this response" not in c.lower()]
    joined = "\n\n".join(reply_chunks).strip()
    return joined[-6500:], tail_stopped


def _resolve_antigravity_proj_dir(task: dict[str, Any]) -> Path:
    """Resolve Antigravity reel folder inside ~/work/faceless-videos/reels/."""
    slug = str(task.get("slug") or "")
    default_dir = Path(task.get("project_dir") or f"{Path.home()}/work/faceless-videos/reels/{slug}")
    if default_dir.exists():
        return default_dir
    reels_root = (Path.home() / "work/faceless-videos/reels")
    if not reels_root.exists():
        return default_dir
    started_ts = float(task.get("started_ts") or 0)
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", str(task.get("topic") or slug))]
    best = None
    best_score = (0, 0.0)
    for item in reels_root.iterdir():
        if not item.is_dir():
            continue
        nl = item.name.lower()
        try:
            mt = item.stat().st_mtime
        except OSError:
            continue
        score = sum(2 for w in words if w in nl)
        if score == 0:
            continue
        if started_ts > 0 and mt >= started_ts:
            score += 3
        if (score, mt) > best_score:
            best_score = (score, mt)
            best = item
    return best or default_dir


def _collect_antigravity_qc_pngs(proj_dir: Path, tr: dict[str, Any], limit: int = 6) -> list[Path]:
    """Collect Playwright QC PNGs from proj_dir/_qc/ first, then proj_dir/, then transcript dir."""
    pngs: list[Path] = []
    qc_sub = proj_dir / "_qc"
    if qc_sub.exists():
        pngs.extend(sorted(qc_sub.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit])
    if len(pngs) < limit and proj_dir.exists():
        for pat in ("*qc*.png", "*preview*.png"):
            for p in sorted(proj_dir.glob(pat), key=lambda x: x.stat().st_mtime, reverse=True):
                if p not in pngs:
                    pngs.append(p)
    if not pngs:
        pngs = list(tr.get("qc_pngs") or [])[:limit]
    return pngs[:limit]


def _audit_antigravity_disk(proj_dir: Path, stage: str) -> list[str]:
    """Deterministic zero-token disk check matching Antigravity's 6-step Math Reel pipeline."""
    issues: list[str] = []
    if not proj_dir.exists():
        return [f"Project folder does not exist yet: {proj_dir}"]
    if stage == "GATE_2_HOOK":
        if not (proj_dir / "vo_hook.mp3").exists():
            issues.append("vo_hook.mp3 missing (Gate 2 requires Gemini TTS Aoede hook audio).")
        if not (proj_dir / "index.html").exists():
            issues.append("index.html missing for Gate 2 Hook preview.")
    elif stage == "GATE_3_FULL_PREVIEW":
        vo_full = proj_dir / "vo_full.mp3"
        if not vo_full.exists():
            issues.append("vo_full.mp3 missing (stitched -14 LUFS full audio required before render).")
        else:
            ainfo = verify_audio_file(vo_full, min_sec=20.0, max_sec=95.0)
            issues.extend(ainfo.get("issues", []))
        if not (proj_dir / "exact_word_captions.json").exists():
            issues.append("exact_word_captions.json missing (word-level speech-island timestamps required).")
        idx = proj_dir / "index.html"
        if not idx.exists():
            issues.append("index.html missing.")
        else:
            html = idx.read_text(encoding="utf-8", errors="replace")
            if "setTime" not in html and "render(" not in html:
                issues.append("index.html missing deterministic window.setTime(t) / render(t) hook for Playwright frame capture.")
    return issues


def extract_last_output_context(app_name: str, ui_snapshot: dict[str, Any]) -> tuple[str, str, bool]:
    """
    Read the latest generated output AND its exact LAST TWO PARAGRAPHS for either Gemini or Antigravity.
    Returns: (latest_output_text, last_two_paragraphs, user_stopped)
    """
    if "antigravity" in app_name.lower():
        tr = inspect_latest_antigravity_transcript()
        raw = (tr.get("last_text") or "").strip()
        if not raw:
            raw = "\n\n".join(ui_snapshot.get("texts", [])[-12:]).strip()
        paras = [p.strip() for p in re.split(r"\n\s*\n+", raw) if p.strip()]
        last_two = "\n\n".join(paras[-2:])[-2200:] if paras else raw[-2200:]
        return raw[-4500:], last_two, False

    # Gemini: strip footer boilerplate and read the newest reply + its exact last two paragraphs
    raw_texts = ui_snapshot.get("texts") or []
    footer_skip = (
        "files in your connected folders are backed up",
        "gemini is ai and can make mistakes",
    )
    cleaned: list[str] = []
    for t in raw_texts:
        tl = t.strip().lower()
        if not tl or tl in ("info", "expanded", "collapsed", "copy", "copy table", "download code"):
            continue
        if any(tl.startswith(f) for f in footer_skip):
            continue
        cleaned.append(t.strip())

    user_stopped = bool(cleaned and "you stopped this response" in cleaned[-1].lower())
    cleaned = [c for c in cleaned if "you stopped this response" not in c.lower()]
    if not cleaned:
        return "", "", user_stopped

    recent_block = "\n\n".join(cleaned[-6:]).strip()
    # Collect paragraphs across the last 2 text nodes so we ALWAYS capture the last 2 full paragraphs
    paras: list[str] = []
    for node_txt in cleaned[-3:]:
        for p in re.split(r"\n\s*\n+", node_txt):
            ps = p.strip()
            if ps:
                paras.append(ps)
    last_two = "\n\n".join(paras[-2:])[-2200:] if paras else cleaned[-1][-2200:]
    return recent_block[-4500:], last_two, user_stopped


def detect_gemini_state(ui: dict[str, Any], out_dir: str | Path) -> str:
    """
    Returns one of:
      WORKING | WAITING_APPROVAL | GATE_PAUSED | STUCK_ERROR | COMPLETELY_FINISHED
    """
    btns = [b.lower() for b in ui.get("buttons", [])]
    texts_joined = " ".join(ui.get("texts", [])).lower()
    disk = deterministic_audit_stickman_disk(out_dir)

    # 1. Completely finished?
    if disk["mp4"] and disk["mp4_info"] and disk["mp4_info"].get("ok") and not disk["samples"]:
        if not any(k in b for b in btns for k in ("stop generating", "stop response")):
            return "COMPLETELY_FINISHED"

    # 2. Waiting on an interactive confirmation card?
    approval_kws = ("allow", "approve", "connect folder", "allow network", "allow python packages")
    if any(any(kw in b for kw in approval_kws) for b in btns) and not active_render_processes():
        return "WAITING_APPROVAL"

    # 3. Actively working? (UI streaming/thinking/in-progress OR render process active OR recent file activity < 75s)
    # Note: NEVER match 'getting started' (permanent top-right toolbar button in Gemini Desktop!)
    tail_texts_l = " ".join(ui.get("texts", [])[-6:]).lower()
    if "waiting for input" in tail_texts_l:
        return "WAITING_APPROVAL"
    if any(b == "stop" or k in b for b in btns for k in ("stop generating", "stop response", ", in progress")):
        return "WORKING"
    if "thinking it through" in tail_texts_l:
        return "WORKING"
    if active_render_processes():
        return "WORKING"
    if disk["exists"] and disk["newest_mtime_age_s"] < 75:
        return "WORKING"

    # 4. Explicit error text?
    if any(err in texts_joined for err in ("command not found", "traceback", "failed to render", "quota exceeded")):
        return "STUCK_ERROR"

    return "GATE_PAUSED"


# =====================================================================
# TRAINED PRODUCER CRITIQUE ENGINE (LLM + DETERMINISTIC RULES)
# =====================================================================

class ProducerEngine:
    """Orchestrates Gate-by-Gate quality reviews for Antigravity Math Reels & Gemini Stickman Shorts."""

    def __init__(self, brain: Brain, memory: RecentVideosMemory | None = None):
        self.brain = brain
        self.memory = memory or RecentVideosMemory()

    def build_starter_prompt(self, task: dict[str, Any]) -> str:
        app = task.get("app", "Antigravity").lower()
        if "gemini" in app:
            return build_gemini_starter_prompt(task, self.memory)

        # Antigravity 9:16 Bengali Math Tricks Reel Gate 1 starter prompt (short & natural)
        topic = task.get("topic") or task.get("prompt") or "Mental Math Trick"
        return f'New math trick reel on: "{topic}". Stop at Gate 1 (script only, fresh numbers).'

    def evaluate_gemini_gate(
        self,
        task: dict[str, Any],
        ui_snapshot: dict[str, Any],
        window_screenshot: str | None = None,
    ) -> dict[str, Any]:
        """
        Evaluate Gemini Stickman Short at its current gate (GATE_1_SCRIPT, GATE_2_QC, GATE_3_RENDER).
        Returns: {decision, next_gate, prompt_to_send, reason, fingerprint}
        """
        gate = task.get("gate", "START")
        out_dir = _resolve_stickman_out_dir(task)
        if out_dir.exists():
            task["out_dir"] = str(out_dir)

        # START -> ALWAYS open a fresh Gemini chat & send exact 1-line starter prompt (never inspect prior chat text!)
        if gate == "START":
            return {
                "decision": "advance_gate",
                "next_gate": "GATE_1_SCRIPT",
                "prompt_to_send": self.build_starter_prompt(task),
                "reason": f"Starting Story #{task.get('story_number')} Gate 1",
            }

        disk = deterministic_audit_stickman_disk(out_dir)
        latest_reply, user_stopped = _extract_latest_gemini_reply(ui_snapshot, task)
        tail_low = latest_reply[-1200:].lower()

        if user_stopped:
            return {
                "decision": "wait",
                "next_gate": gate,
                "prompt_to_send": "",
                "reason": "User stopped Gemini's response — standing by cleanly",
            }

        # Quick deterministic error recovery from Section 8.5 (only check latest turn, ignore docs/tables)
        if "situation / error" not in tail_low and "root cause" not in tail_low:
            if "node: command not found" in tail_low or "ffmpeg: command not found" in tail_low:
                return {
                    "decision": "push_back",
                    "next_gate": gate,
                    "prompt_to_send": GEMINI_PATH_FIX_REPLY,
                    "reason": "Missing Homebrew PATH in non-login shell (Section 8.5 auto-fix)",
                }
            if "which voice" in tail_low or "which speed" in tail_low or "preferred narrator" in tail_low:
                return {
                    "decision": "answer_question",
                    "next_gate": gate,
                    "prompt_to_send": GEMINI_LOCKED_DEFAULTS_REPLY,
                    "reason": "Answered narrator/style clarification with locked defaults",
                }

        # GATE 1: Script & 5-Row Beat Plan Critique
        if gate == "GATE_1_SCRIPT":
            if len(latest_reply.strip()) < 140 and not window_screenshot:
                return {
                    "decision": "wait",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": "",
                    "reason": "Waiting for Gemini Gate 1 script & 5-row beat plan to appear",
                }
            recent_3 = self.memory.recent("gemini-stickman", limit=3)
            sys_prompt = (
                "You are a pragmatic Creative Director auditing Gate 1 (Script + 5-row beat plan) of a 9:16 Stickman Short.\n"
                "APPROVE (gate_passed=true) if ALL four core checks are reasonably satisfied:\n"
                "1. Single-paragraph spoken script (~90-140 words) with an instant hook (no 'Once upon a time' / 'There was a man').\n"
                "2. Short punchy spoken clauses + tight ending advice (no 'So the lesson is...').\n"
                "3. Includes a 5-row beat plan with a dedicated human-scale Dark-Void Focus Cutaway (#06080f) near the climax.\n"
                "4. Anti-Copy: does NOT copy >=2 motifs from the last 3 Stickman entries.\n"
                "Do NOT nitpick minor wording if all 4 checks are solid. Keep JSON compact and valid.\n"
                'Reply ONLY in valid JSON: {"gate_passed": bool, "feedback": "<specific concise fix if false, else empty>", '
                '"fingerprint": {"palette_family": "...", "primary_setting": "...", "protagonist_prop": "...", '
                '"dark_void_metaphor": "...", "hook_archetype": "...", "camera_signature": "...", "music_mood": "..."}, '
                '"reason": "<1-line summary>"}'
            )
            user_prompt = (
                f"Story: #{task.get('story_number')} - {task.get('title')}\n"
                f"Recent 3 Stickman Fingerprints:\n{json.dumps(recent_3, indent=2)}\n\n"
                f"Gemini's Latest Gate 1 Reply:\n{latest_reply[-5500:]}"
            )
            try:
                res = self.brain.think(
                    prompt=user_prompt,
                    system=sys_prompt,
                    image_path=window_screenshot if len(latest_reply) < 140 else None,
                    expect_json=True,
                    max_tokens=1600,
                    app_name="Gemini",
                )
            except Exception as e:
                return {
                    "decision": "wait",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": "",
                    "reason": f"Audit brain transient error ({str(e)[:60]}) — retrying next poll",
                }
            data = res.parsed_json
            if not isinstance(data, dict) or "gate_passed" not in data:
                return {
                    "decision": "wait",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": "",
                    "reason": "Audit JSON incomplete — waiting instead of sending bogus pushback",
                }
            fp = data.get("fingerprint") or {}
            is_clone, overlaps = self.memory.check_stickman_clone(fp)

            if is_clone:
                return {
                    "decision": "push_back",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": (
                        f"Too similar to a recent short ({'; '.join(overlaps)}). "
                        "Give it a fresh setting/palette and show Gate 1 again."
                    ),
                    "reason": f"Anti-copy blocked Gate 1: {overlaps}",
                }

            if data.get("gate_passed"):
                return {
                    "decision": "advance_gate",
                    "next_gate": "GATE_2_QC",
                    "prompt_to_send": GEMINI_GATE1_APPROVAL,
                    "fingerprint": fp,
                    "reason": data.get("reason", "Gate 1 script & beat plan passed"),
                }

            fb = (data.get("feedback") or "").strip()
            if not fb:
                return {
                    "decision": "wait",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": "",
                    "reason": "Gate 1 reviewer returned empty feedback — waiting cleanly",
                }
            return {
                "decision": "push_back",
                "next_gate": "GATE_1_SCRIPT",
                "prompt_to_send": fb,
                "reason": data.get("reason", "Gate 1 needs revision"),
            }

        # GATE 2: Audio + 6-Sample PNG Vision QC (Before Final MP4 Render!)
        if gate == "GATE_2_QC":
            # Deterministic disk issues first
            if not disk["samples"] and not disk["mp4"]:
                return {
                    "decision": "push_back",
                    "next_gate": "GATE_2_QC",
                    "prompt_to_send": "Render the 6 QC preview PNGs first and stop before the final MP4.",
                    "reason": "Missing preview_sample_*.png for Gate 2 visual QC",
                }

            grid_path = tile_images_grid(disk["samples"], LOGS_DIR / f"qc_grid_{task.get('slug', 'stickman')}.png")
            sys_prompt = (
                "You are a strict Visual QC Director inspecting a 3x2 grid of 6 preview PNGs from a 9:16 Stickman Short.\n"
                "Reject if ANY of these fail:\n"
                "1. Faceless puppets rule violated (any eyes, mouths, or ugly distortion).\n"
                "2. Text/speech clouds clipped or overlapping YouTube Shorts UI zones (top-right, right action column, bottom bar).\n"
                "3. Dark-Void cutaway uses a tiny floating icon or SaaS dashboard/card slop instead of a human-scale spotlight scene.\n"
                "4. Blank/black broken frame, missing ChintaBox brand logo, or narrator subtitle clashing with speech cloud.\n"
                'Reply ONLY in valid JSON: {"gate_passed": bool, "feedback": "<specific fix naming which sample(s) to repair in reel.js>", "reason": "<1-line summary>"}'
            )
            user_prompt = (
                f"Deterministic disk audit issues: {disk['issues']}\n"
                f"Audio check: {disk['audio']}\n"
                f"Word count: {disk['word_count']}\n"
                "Inspect the attached 6-sample QC grid carefully."
            )
            res = self.brain.think(
                prompt=user_prompt,
                system=sys_prompt,
                image_path=str(grid_path) if grid_path else window_screenshot,
                expect_json=True,
                app_name="Gemini",
            )
            data = res.parsed_json or {}
            all_issues = list(disk["issues"])
            if not data.get("gate_passed") and data.get("feedback"):
                all_issues.append(data["feedback"])

            if all_issues:
                fix_msg = "Fix these before rendering: " + " | ".join(all_issues) + " Re-render the fixed samples and stop."
                return {
                    "decision": "push_back",
                    "next_gate": "GATE_2_QC",
                    "prompt_to_send": fix_msg,
                    "reason": "; ".join(all_issues)[:120],
                }

            # Gate 2 PASSED! Check global 16 GB RAM render lock before approving render!
            if not is_render_lock_free():
                return {
                    "decision": "wait",
                    "next_gate": "GATE_2_QC",
                    "prompt_to_send": "",
                    "reason": "Gate 2 passed — waiting for global 16 GB RAM render.lock to free",
                }

            acquire_render_lock(task.get("id", "gemini"))
            render_cmd = "QC passes. Clean up temp files and render the final MP4."
            return {
                "decision": "advance_gate",
                "next_gate": "GATE_3_RENDER",
                "prompt_to_send": render_cmd,
                "reason": "Gate 2 QC passed + render.lock acquired -> starting final MP4 render",
            }

        # GATE 3: Final MP4 Verification & Fingerprint Save
        if gate == "GATE_3_RENDER":
            if disk["mp4"] and disk["mp4_info"] and disk["mp4_info"].get("ok"):
                release_render_lock(task.get("id", "gemini"))
                # Optional 3x3 final contact sheet
                sheet = make_contact_sheet(disk["mp4"], LOGS_DIR / f"final_{task.get('slug', 'stickman')}.png")
                fp = dict(task.get("fingerprint") or {})
                fp.update({
                    "app": "gemini-stickman",
                    "story_number": task.get("story_number"),
                    "slug": task.get("slug"),
                    "title": task.get("title"),
                    "duration_sec": disk["mp4_info"].get("duration"),
                    "mp4_path": str(disk["mp4"]),
                    "contact_sheet": str(sheet) if sheet else "",
                })
                self.memory.add_record(fp)
                return {
                    "decision": "mark_done",
                    "next_gate": "DONE",
                    "prompt_to_send": "",
                    "reason": f"Verified final MP4 ({disk['mp4_info'].get('duration')}s, {disk['mp4_info'].get('size_mb')} MB)",
                }
            return {
                "decision": "wait",
                "next_gate": "GATE_3_RENDER",
                "prompt_to_send": "",
                "reason": "Waiting for final MP4 render to finish & pass ffprobe",
            }

        return {"decision": "wait", "next_gate": gate, "prompt_to_send": "", "reason": "Standing by"}

    def evaluate_antigravity_gate(
        self,
        task: dict[str, Any],
        ui_snapshot: dict[str, Any],
        window_screenshot: str | None = None,
    ) -> dict[str, Any]:
        """
        Evaluate Antigravity 9:16 Bengali Math Tricks Reel at its current gate:
          START -> GATE_1_SCRIPT -> GATE_2_HOOK -> GATE_3_FULL_PREVIEW -> GATE_4_RENDER -> DONE
        """
        gate = task.get("gate", "START")
        if gate == "START":
            return {
                "decision": "advance_gate",
                "next_gate": "GATE_1_SCRIPT",
                "prompt_to_send": self.build_starter_prompt(task),
                "reason": f"Starting Antigravity Math Reel Gate 1 ({task.get('topic', task.get('id'))})",
            }

        tr = inspect_latest_antigravity_transcript()
        reply_text = tr.get("last_text") or "\n".join(ui_snapshot.get("texts", [])[-20:])
        proj_dir = _resolve_antigravity_proj_dir(task)
        if proj_dir.exists():
            task["project_dir"] = str(proj_dir)

        # GATE 1: Math Script Audit (BEFORE ANY Gemini TTS Aoede QUOTA IS SPENT!)
        if gate == "GATE_1_SCRIPT":
            det_issues = deterministic_audit_math_script(reply_text, self.memory)
            recent_5 = self.memory.recent("antigravity-reel", limit=5)
            sys_prompt = (
                "You are a pragmatic Bengali Math Teacher & Creative Director auditing Gate 1 of a 9:16 Math Tricks Reel.\n"
                "CRITICAL: Catch ALL math, number, and Bangla issues NOW before any scarce Gemini TTS (Aoede) quota is spent!\n"
                "Checklist:\n"
                "1. Every single intermediate math step & final answer is 100% mathematically correct.\n"
                "2. All numbers (base, examples, trap, quiz) are 100% fresh (not recycled from recent reels).\n"
                "3. Natural Dhaka Bangla ('৪০০ এর ৭%', never '৭% এর ৪০০'; never 'অবৈধ'/'বৈধ').\n"
                "4. Strong 2-3s curiosity hook + clear 4-beat flow (Hook -> Step-by-Step -> Fast Proof -> Quiz & CTA).\n"
                'Reply ONLY in valid JSON: {"gate_passed": bool, "feedback": "<specific fix if false, else empty>", '
                '"key_numbers": [35, 75], "reason": "<1-line summary>"}'
            )
            user_prompt = (
                f"Deterministic issues already detected: {det_issues}\n"
                f"Recent 5 Antigravity Reels: {json.dumps(recent_5, ensure_ascii=False)}\n\n"
                f"Antigravity's Gate 1 Script:\n{reply_text[-4500:]}"
            )
            try:
                res = self.brain.think(prompt=user_prompt, system=sys_prompt, expect_json=True, max_tokens=1600, app_name="Antigravity")
            except Exception as e:
                return {"decision": "wait", "next_gate": "GATE_1_SCRIPT", "prompt_to_send": "", "reason": f"Audit retry: {str(e)[:60]}"}
            data = res.parsed_json
            if not isinstance(data, dict) or "gate_passed" not in data:
                return {"decision": "wait", "next_gate": "GATE_1_SCRIPT", "prompt_to_send": "", "reason": "Incomplete JSON — waiting cleanly"}
            all_issues = list(det_issues)
            if not data.get("gate_passed") and data.get("feedback"):
                all_issues.append(data["feedback"])

            if all_issues:
                return {
                    "decision": "push_back",
                    "next_gate": "GATE_1_SCRIPT",
                    "prompt_to_send": (
                        "Before we generate any voiceover, fix these Gate 1 script issues: "
                        + " | ".join(all_issues)
                        + " Show me the revised Gate 1 script only."
                    ),
                    "reason": "; ".join(all_issues)[:120],
                }

            return {
                "decision": "advance_gate",
                "next_gate": "GATE_2_HOOK",
                "prompt_to_send": "Gate 1 approved. Proceed to Gate 2 (fresh hook preview + QC) and stop.",
                "fingerprint": {"key_numbers": data.get("key_numbers") or []},
                "reason": data.get("reason", "Gate 1 math & Bangla script approved"),
            }

        # Collect Playwright QC PNGs from proj_dir/_qc/ first, then proj_dir/ or transcript dir
        qc_pngs = _collect_antigravity_qc_pngs(proj_dir, tr, limit=6)

        # GATE 2: Hook Preview & Anti-Clone Audit
        if gate == "GATE_2_HOOK":
            disk_issues = _audit_antigravity_disk(proj_dir, "GATE_2_HOOK")
            grid = tile_images_grid(qc_pngs[:4], LOGS_DIR / f"ag_g2_{task.get('slug', 'reel')}.png", cols=2)
            recent_3 = self.memory.recent("antigravity-reel", limit=3)
            sys_prompt = (
                "You are a pragmatic Creative Director auditing Gate 2 (Hook Preview) of a 9:16 Bengali Math Tricks Reel.\n"
                "Reject if: (1) cloned Caution-Banner + Slashed-Calculator trope or same board palette as recent reels, "
                "(2) SaaS cards/boxes around teacher math, (3) yellow box used in top title, (4) clipped Bengali text or bad safe zones.\n"
                'Reply ONLY in valid JSON: {"gate_passed": bool, "feedback": "<specific visual fix if false, else empty>", '
                '"board_theme": "...", "hook_visual": "...", "reason": "<1-line summary>"}'
            )
            try:
                res = self.brain.think(
                    prompt=f"Disk checks: {disk_issues}\nRecent reels: {json.dumps(recent_3, ensure_ascii=False)}\nAntigravity reply:\n{reply_text[-2500:]}",
                    system=sys_prompt,
                    image_path=str(grid) if grid else window_screenshot,
                    expect_json=True,
                    max_tokens=1600,
                    app_name="Antigravity",
                )
            except Exception as e:
                return {"decision": "wait", "next_gate": "GATE_2_HOOK", "prompt_to_send": "", "reason": f"Vision audit retry: {str(e)[:60]}"}
            data = res.parsed_json
            if not isinstance(data, dict) or "gate_passed" not in data:
                return {"decision": "wait", "next_gate": "GATE_2_HOOK", "prompt_to_send": "", "reason": "Incomplete JSON — waiting cleanly"}

            all_g2 = list(disk_issues)
            if not data.get("gate_passed") and data.get("feedback"):
                all_g2.append(data["feedback"])

            if not all_g2 and data.get("gate_passed"):
                fp = dict(task.get("fingerprint") or {})
                fp.update({"board_theme": data.get("board_theme", ""), "hook_visual": data.get("hook_visual", "")})
                return {
                    "decision": "advance_gate",
                    "next_gate": "GATE_3_FULL_PREVIEW",
                    "prompt_to_send": "Gate 2 approved. Proceed to Gate 3 (full reel preview + QC) and stop before rendering.",
                    "fingerprint": fp,
                    "reason": data.get("reason", "Gate 2 Hook visual passed"),
                }
            return {
                "decision": "push_back",
                "next_gate": "GATE_2_HOOK",
                "prompt_to_send": ("Fix these Gate 2 Hook issues: " + " | ".join(all_g2) + " Re-run Playwright QC into _qc/ and stop (don't regenerate vo_hook.mp3)."),
                "reason": "; ".join(all_g2)[:120],
            }

        # GATE 3: Full Reel Preview Audit (Before Calling "render")
        if gate == "GATE_3_FULL_PREVIEW":
            disk_issues = _audit_antigravity_disk(proj_dir, "GATE_3_FULL_PREVIEW")
            grid = tile_images_grid(qc_pngs[:6], LOGS_DIR / f"ag_g3_{task.get('slug', 'reel')}.png", cols=3)
            sys_prompt = (
                "You are a pragmatic QC Producer auditing Gate 3 (Full 9:16 Bengali Math Reel Preview) BEFORE final MP4 render.\n"
                "Check: Turtle mascot present & clean, NO SaaS boxes around math, Theme 3 teal boxless top title (no yellow pill at top), "
                "Yellow-Box bottom subtitles inside safe zone, 0 overlapping/clipped Bengali text, 0 console errors.\n"
                'Reply ONLY in valid JSON: {"gate_passed": bool, "feedback": "<specific HTML fix if false — remind not to re-synth VO>", "reason": "<1-line summary>"}'
            )
            try:
                res = self.brain.think(
                    prompt=f"Disk checks: {disk_issues}\nAntigravity Gate 3 summary:\n{reply_text[-2500:]}",
                    system=sys_prompt,
                    image_path=str(grid) if grid else window_screenshot,
                    expect_json=True,
                    max_tokens=1600,
                    app_name="Antigravity",
                )
            except Exception as e:
                return {"decision": "wait", "next_gate": "GATE_3_FULL_PREVIEW", "prompt_to_send": "", "reason": f"Vision audit retry: {str(e)[:60]}"}
            data = res.parsed_json
            if not isinstance(data, dict) or "gate_passed" not in data:
                return {"decision": "wait", "next_gate": "GATE_3_FULL_PREVIEW", "prompt_to_send": "", "reason": "Incomplete JSON — waiting cleanly"}

            all_g3 = list(disk_issues)
            if not data.get("gate_passed") and data.get("feedback"):
                all_g3.append(data["feedback"])

            if all_g3 or not data.get("gate_passed"):
                return {
                    "decision": "push_back",
                    "next_gate": "GATE_3_FULL_PREVIEW",
                    "prompt_to_send": (
                        "Fix these Gate 3 preview issues in index.html (do NOT re-synthesize voiceover): "
                        + " | ".join(all_g3)
                        + " Re-run Playwright QC into _qc/ and stop before rendering."
                    ),
                    "reason": "; ".join(all_g3)[:120],
                }

            if not is_render_lock_free():
                return {
                    "decision": "wait",
                    "next_gate": "GATE_3_FULL_PREVIEW",
                    "prompt_to_send": "",
                    "reason": "Gate 3 passed — waiting for global 16 GB RAM render.lock",
                }

            acquire_render_lock(task.get("id", "antigravity"))
            return {
                "decision": "advance_gate",
                "next_gate": "GATE_4_RENDER",
                "prompt_to_send": "render",
                "reason": "Gate 3 passed + render.lock acquired -> triggering Gate 4 render",
            }

        # GATE 4: Final MP4 Verification
        if gate == "GATE_4_RENDER":
            mp4s = list(proj_dir.glob("*.mp4")) if proj_dir.exists() else []
            for mp4 in sorted(mp4s, key=lambda p: p.stat().st_mtime, reverse=True):
                info = verify_mp4_file(mp4, expected_w=1080, expected_h=1920, min_sec=20.0)
                if info.get("ok"):
                    release_render_lock(task.get("id", "antigravity"))
                    sheet = make_contact_sheet(mp4, LOGS_DIR / f"final_ag_{task.get('slug', 'reel')}.png")
                    fp = dict(task.get("fingerprint") or {})
                    fp.update({
                        "app": "antigravity-reel",
                        "slug": task.get("slug") or proj_dir.name,
                        "topic": task.get("topic", ""),
                        "duration_sec": info.get("duration"),
                        "mp4_path": str(mp4),
                        "contact_sheet": str(sheet) if sheet else "",
                    })
                    self.memory.add_record(fp)
                    return {
                        "decision": "mark_done",
                        "next_gate": "DONE",
                        "prompt_to_send": "",
                        "reason": f"Verified Antigravity MP4 ({info.get('duration')}s, {info.get('size_mb')} MB)",
                    }
            return {
                "decision": "wait",
                "next_gate": "GATE_4_RENDER",
                "prompt_to_send": "",
                "reason": "Waiting for Antigravity MP4 render to complete",
            }

        return {"decision": "wait", "next_gate": gate, "prompt_to_send": "", "reason": "Standing by"}

    # =====================================================================
    # LIVE CONTEXT-FIRST HANDOFF (BOTH GEMINI & ANTIGRAVITY)
    # =====================================================================

    def detect_active_handoff(
        self,
        app_name: str,
        ui_snapshot: dict[str, Any],
        is_busy: bool = False,
    ) -> dict[str, Any]:
        """
        Inspect the last paragraph of app_name's current output BEFORE following any roadmap.
        Detects if the user is manually in the middle of an active task/video so mac-agent
        continues along THAT exact instruction instead of blindly starting a roadmap task.
        """
        latest_out, last_para, user_stopped = extract_last_output_context(app_name, ui_snapshot)
        if is_busy:
            return {
                "has_active_task": True,
                "task_summary": f"Active live generation in {app_name}",
                "waiting_for": "App is currently generating — watch for Allow cards and continue from its reply",
                "last_paragraph": last_para,
            }
        if user_stopped or len(last_para.strip()) < 20:
            return {"has_active_task": False, "task_summary": "", "waiting_for": "", "last_paragraph": last_para}

        sys_prompt = (
            f"You are an autonomous macOS Creative Director checking the active {app_name} chat right after the user activated you.\n"
            "Read the LAST PARAGRAPH (and brief preceding context) of the generated output and decide:\n"
            "- has_active_task=true ONLY if this output is clearly part of an ongoing, UNFINISHED video/coding/production task "
            "that is asking for approval, offering a next step, waiting at a gate/preview/QC, asking a question, or ready to render.\n"
            "- has_active_task=false if the task is ALREADY completely finished (final MP4 rendered & verified, nothing left to do) "
            "OR is just a casual/meta chat about mac-agent itself.\n"
            'Reply ONLY in valid JSON: {"has_active_task": bool, "task_summary": "<short 4-8 word label>", '
            '"waiting_for": "<what the last paragraph is asking or offering next>", "reason": "<1-line summary>"}'
        )
        user_prompt = (
            f"App: {app_name}\n"
            f"=== LAST PARAGRAPH OF OUTPUT ===\n{last_para}\n\n"
            f"=== RECENT OUTPUT CONTEXT ===\n{latest_out[-2500:]}"
        )
        try:
            res = self.brain.think(
                prompt=user_prompt,
                system=sys_prompt,
                expect_json=True,
                max_tokens=1200,
                app_name=app_name,
            )
            data = res.parsed_json or {}
            if isinstance(data, dict) and data.get("has_active_task"):
                data["last_paragraph"] = last_para
                return data
        except Exception:
            pass
        return {"has_active_task": False, "task_summary": "", "waiting_for": "", "last_paragraph": last_para}

    def evaluate_handoff_turn(
        self,
        task: dict[str, Any],
        ui_snapshot: dict[str, Any],
        window_screenshot: str | None = None,
    ) -> dict[str, Any]:
        """
        Continue an adopted manual Gemini or Antigravity session strictly following the
        last paragraph of the app's generated output (instead of forcing the roadmap).
        """
        app_name = "Gemini" if "gemini" in str(task.get("app", "")).lower() else "Antigravity"
        latest_out, last_para, user_stopped = extract_last_output_context(app_name, ui_snapshot)
        if user_stopped:
            return {
                "decision": "wait",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": "",
                "reason": "User stopped the response — standing by",
            }
        if len(last_para.strip()) < 15:
            return {
                "decision": "wait",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": "",
                "reason": "Waiting for generated output paragraph to appear",
            }

        # Check if an MP4 render was already triggered and is still running
        if active_render_processes():
            return {
                "decision": "wait",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": "",
                "reason": "Active render process running — waiting for completion",
            }

        sys_prompt = (
            f"You are in DYNAMIC GO-ALONG MODE continuing the user's live session in {app_name}.\n"
            "CRITICAL RULES:\n"
            "1. Read the LAST TWO PARAGRAPHS of the generated output and ALWAYS BE POSITIVE — go along with whatever next step the app asks or proposes!\n"
            "   - Examples: If it asks 'Shall I start with #1 (nails-in-the-fence-project-1)?' -> reply 'Yes, start with #1.'\n"
            "   - If it asks 'Ready to render the final MP4 and move to #2?' -> set wants_render=true and reply 'Yes, render the final MP4 and move to the next one.'\n"
            "   - If it asks 'Should I proceed / fix / build / upgrade X?' -> reply 'Yes, go ahead and do that.'\n"
            "   - Do NOT nitpick, do NOT switch topics, and do NOT force the roadmap while this live session is ongoing.\n"
            "2. Keep every reply ultra-short & positive (3 to 14 words max).\n"
            "3. Set wants_render=true whenever approving a final MP4 render.\n"
            "4. ONLY return decision='mark_done' when the last two paragraphs clearly confirm ALL requested/scheduled projects in this thread are COMPLETELY FINISHED (nothing pending, no follow-up question asked).\n"
            "5. Only return decision='needs_review' on an unrecoverable hard crash.\n"
            'Reply ONLY in valid JSON: {"decision": "continue_reply" | "wait" | "mark_done" | "needs_review", '
            '"wants_render": bool, "prompt_to_send": "<short positive reply if continue_reply, else empty>", "reason": "<1-line summary>"}'
        )
        user_prompt = (
            f"Adopted Task: {task.get('title') or task.get('id')}\n"
            f"Previous Turn Count: {task.get('handoff_turns', 0)}\n\n"
            f"=== LAST TWO PARAGRAPHS OF GENERATED OUTPUT ===\n{last_para}\n\n"
            f"=== RECENT OUTPUT CONTEXT ===\n{latest_out[-3200:]}"
        )
        try:
            res = self.brain.think(
                prompt=user_prompt,
                system=sys_prompt,
                image_path=window_screenshot if len(latest_out) < 160 else None,
                expect_json=True,
                max_tokens=1600,
                app_name=app_name,
            )
        except Exception as e:
            return {
                "decision": "wait",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": "",
                "reason": f"Handoff brain retry: {str(e)[:60]}",
            }

        data = res.parsed_json
        if not isinstance(data, dict) or not data.get("decision"):
            return {
                "decision": "wait",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": "",
                "reason": "Incomplete handoff JSON — waiting cleanly",
            }

        dec = str(data.get("decision")).strip().lower()
        wants_render = bool(data.get("wants_render"))
        prompt_msg = str(data.get("prompt_to_send") or "").strip()
        reason = str(data.get("reason") or "Following live output").strip()

        if dec == "mark_done":
            release_render_lock(task.get("id", "handoff"))
            return {"decision": "mark_done", "next_gate": "DONE", "prompt_to_send": "", "reason": reason}

        if dec == "needs_review":
            release_render_lock(task.get("id", "handoff"))
            return {"decision": "needs_review", "next_gate": "HANDOFF_FOLLOW", "prompt_to_send": "", "reason": reason}

        if dec == "continue_reply" and prompt_msg:
            if wants_render:
                if not is_render_lock_free():
                    return {
                        "decision": "wait",
                        "next_gate": "HANDOFF_FOLLOW",
                        "prompt_to_send": "",
                        "reason": "Waiting for global 16 GB RAM render.lock before approving render",
                    }
                acquire_render_lock(task.get("id", "handoff"))
            return {
                "decision": "advance_gate",
                "next_gate": "HANDOFF_FOLLOW",
                "prompt_to_send": prompt_msg,
                "reason": reason,
            }

        return {"decision": "wait", "next_gate": "HANDOFF_FOLLOW", "prompt_to_send": "", "reason": reason}

    def evaluate_user_override_turn(
        self,
        task: dict[str, Any],
        ui_snapshot: dict[str, Any],
        window_screenshot: str | None = None,
    ) -> dict[str, Any]:
        """
        Tier-1 Priority: Execute the user's direct voice/typed command, OVERWRITING the default playbook.
          - OVERRIDE_START -> send the user's exact instruction to Gemini or Antigravity
          - OVERRIDE_FOLLOW -> read the last paragraph of generated output and continue strictly
            along the user's command until finished!
        """
        app_name = "Gemini" if "gemini" in str(task.get("app", "")).lower() else "Antigravity"
        instruction = str(task.get("instruction") or task.get("title") or "").strip()
        gate = task.get("gate", "OVERRIDE_START")

        if gate == "OVERRIDE_START":
            if not instruction:
                return {"decision": "mark_done", "next_gate": "DONE", "prompt_to_send": "", "reason": "Empty override"}
            return {
                "decision": "advance_gate",
                "next_gate": "OVERRIDE_FOLLOW",
                "prompt_to_send": instruction,
                "reason": f"Executing user command (overriding playbook): {instruction[:70]}",
            }

        latest_out, last_para, user_stopped = extract_last_output_context(app_name, ui_snapshot)
        if user_stopped:
            return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": "User stopped response"}
        if active_render_processes():
            return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": "Render process running"}
        if len(last_para.strip()) < 15:
            return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": "Waiting for output"}

        sys_prompt = (
            f"You are in DYNAMIC GO-ALONG MODE executing the user's DIRECT COMMAND in {app_name} (OVERWRITES default playbook).\n"
            f"USER'S DIRECT COMMAND (HIGHEST PRIORITY): {instruction}\n"
            "Read the LAST PARAGRAPH of the generated output and BE POSITIVE — go along with whatever next step the app asks to complete the user's command:\n"
            "- Keep replies ultra-short & positive (3 to 12 words, e.g. 'Yes, go ahead and do that.' or 'Yes, render the final MP4.').\n"
            "- Set wants_render=true when approving a final MP4 render.\n"
            "- ONLY return decision='mark_done' when the last paragraph clearly confirms ALL tasks requested by the user are COMPLETELY FINISHED (nothing pending, no question asked).\n"
            "- Only return decision='needs_review' on an unrecoverable hard crash/error.\n"
            'Reply ONLY in valid JSON: {"decision": "continue_reply" | "wait" | "mark_done" | "needs_review", '
            '"wants_render": bool, "prompt_to_send": "<short positive reply if continue_reply, else empty>", "reason": "<1-line summary>"}'
        )
        user_prompt = (
            f"=== LAST PARAGRAPH OF GENERATED OUTPUT ===\n{last_para}\n\n"
            f"=== RECENT OUTPUT CONTEXT ===\n{latest_out[-3000:]}"
        )
        try:
            res = self.brain.think(
                prompt=user_prompt,
                system=sys_prompt,
                image_path=window_screenshot if len(latest_out) < 160 else None,
                expect_json=True,
                max_tokens=1600,
                app_name=app_name,
            )
        except Exception as e:
            return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": f"Override retry: {str(e)[:60]}"}

        data = res.parsed_json
        if not isinstance(data, dict) or not data.get("decision"):
            return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": "Incomplete JSON — waiting"}

        dec = str(data.get("decision")).strip().lower()
        wants_render = bool(data.get("wants_render"))
        prompt_msg = str(data.get("prompt_to_send") or "").strip()
        reason = str(data.get("reason") or "Following user override").strip()

        if dec == "mark_done":
            release_render_lock(task.get("id", "override"))
            return {"decision": "mark_done", "next_gate": "DONE", "prompt_to_send": "", "reason": reason}
        if dec == "needs_review":
            release_render_lock(task.get("id", "override"))
            return {"decision": "needs_review", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": reason}
        if dec == "continue_reply" and prompt_msg:
            if wants_render:
                if not is_render_lock_free():
                    return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": "Waiting for render.lock"}
                acquire_render_lock(task.get("id", "override"))
            return {"decision": "advance_gate", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": prompt_msg, "reason": reason}

        return {"decision": "wait", "next_gate": "OVERRIDE_FOLLOW", "prompt_to_send": "", "reason": reason}
