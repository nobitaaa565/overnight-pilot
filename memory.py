#!/usr/bin/env python3
"""
Anti-Copy Memory, Deterministic Story Picker, Media Verifier & 16 GB RAM Render Lock (memory.py)

Implements the exact ground-truth rules from MASTER_PLAYBOOK.md:
  - Cross-checks 3 sources before picking the next Stickman story (never repeats #1, #2, #25, #38, #52, #67 or any existing folder)
  - Stores rich video fingerprints in logs/recent_videos_memory.json
  - Enforces Stickman anti-copy rule (>=2 matching motif fields among last 3 -> reject)
  - Enforces Antigravity Math Reel fresh-number rule
  - Verifies audio_master.mp3 & final .mp4 via ffprobe + ffmpeg volumedetect + lsof
  - Generates 3x3 ffmpeg contact sheets for post-render visual sanity checks
  - Coordinates global 16 GB RAM render.lock + active render process detection
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
LOGS_DIR = PROJECT_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

MEMORY_FILE = LOGS_DIR / "recent_videos_memory.json"
RENDER_LOCK_FILE = LOGS_DIR / "render.lock"
STATE_FILE = PROJECT_DIR / "state.json"

STORIES_ARCHIVE = (Path.home() / "work/gemini-works/75_greatest_motivational_stories.md")
STICKMAN_OUT_ROOT = (Path.home() / "work/faceless-videos/stickman-shorts")
LEGACY_STICKMAN_ROOT = (Path.home() / "work/gemini-works/reels")
REELS_OUT_ROOT = (Path.home() / "work/faceless-videos/reels")

# User's Top-20 Emotional & Visual Priority Ranking for Gemini Stickman Shorts.
# The agent completes these in exact order first, then proceeds sequentially through the remaining 75 stories.
PRIORITY_STICKMAN_ORDER = [
    25, 67, 38, 47, 52, 36, 43, 33, 75,   # Tier 1 (#1-#8) + Tier 2 #9 (#75)
    1, 64, 13, 2, 23, 70, 60, 72, 65, 44, 8,  # Tier 2 (#10-#20)
]

# Story #75 ("Tuning for Achievement") explicitly notes author permission is required for YouTube adaptation.
PERMISSION_REQUIRED_STORY_NUMS = {75}

# Confirmed completed Stickman stories (verified on disk + Gemini's last generated story #52)
LEGACY_DONE_STORY_NUMS = {1, 2, 25, 38, 47, 52, 67}
LAST_GEMINI_CONFIRMED_STORY = 52

# Folder slug aliases for completed legacy projects whose folder names differ from the book heading
STORY_FOLDER_ALIASES: dict[int, tuple[str, ...]] = {
    1: ("nails-in-the-fence",),
    2: ("donkey-in-the-well",),
    25: ("the-flying-brick", "flying-bricks"),
    38: ("carnival-strongman",),
    47: ("the-boy-and-the-puppy", "little-boy-and-the-puppy"),
    52: ("i-knew-you-would-come", "blood-brothers"),
    67: ("an-hour-of-your-time", "father-son-conversation"),
}

BREW_ENV = {**os.environ, "PATH": f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}"}


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return re.sub(r"-+", "-", s)[:44]


class RecentVideosMemory:
    """Rolling anti-copy memory persisted in logs/recent_videos_memory.json."""

    def __init__(self, path: Path = MEMORY_FILE):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(d, dict) and "videos" in d:
                    return d
            except Exception:
                pass
        return {"videos": []}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")

    def reload(self) -> None:
        self.data = self._load()

    def add_record(self, record: dict[str, Any]) -> None:
        self.reload()
        rec = dict(record)
        rec.setdefault("created_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        # Replace existing entry with same slug+app if updating from in_progress -> completed
        self.data["videos"] = [
            v for v in self.data["videos"]
            if not (v.get("slug") == rec.get("slug") and v.get("app") == rec.get("app"))
        ]
        self.data["videos"].append(rec)
        self.data["videos"] = self.data["videos"][-30:]
        self._save()

    def recent(self, app_tag: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        self.reload()
        vids = self.data.get("videos", [])
        if app_tag:
            vids = [v for v in vids if v.get("app") == app_tag]
        return vids[-limit:]

    def get_recent_motifs_text(self, app_tag: str = "gemini-stickman", limit: int = 3) -> str:
        items = self.recent(app_tag=app_tag, limit=limit)
        if not items:
            return "none yet (first automated run — pick a bold, fresh visual world)"
        parts = []
        for it in items:
            if app_tag == "gemini-stickman":
                bits = [
                    it.get("palette_family"),
                    it.get("primary_setting"),
                    it.get("dark_void_metaphor"),
                    it.get("hook_archetype"),
                ]
                parts.append(f"{it.get('title', it.get('slug'))}: " + ", ".join(b for b in bits if b))
            else:
                bits = [
                    it.get("board_theme"),
                    it.get("hook_visual"),
                    ", ".join(it.get("analogy_styles") or []),
                ]
                parts.append(f"{it.get('slug')}: " + " | ".join(b for b in bits if b))
        return " ; ".join(parts)

    def check_stickman_clone(self, candidate: dict[str, Any]) -> tuple[bool, list[str]]:
        """
        Section 8.3 rule: Reject Gate 1 plan if >= 2 of palette_family, primary_setting,
        dark_void_metaphor, or hook_archetype match any of the last 3 Stickman entries.
        """
        fields = ("palette_family", "primary_setting", "dark_void_metaphor", "hook_archetype")
        recent_3 = self.recent(app_tag="gemini-stickman", limit=3)
        for prev in recent_3:
            overlaps = []
            for f in fields:
                a = str(candidate.get(f) or "").strip().lower()
                b = str(prev.get(f) or "").strip().lower()
                if a and b and (a == b or (len(a) > 5 and (a in b or b in a))):
                    overlaps.append(f"{f}='{a}' (matches {prev.get('slug')})")
            if len(overlaps) >= 2:
                return True, overlaps
        return False, []

    def check_reel_number_overlap(self, numbers: list[Any]) -> list[str]:
        """Check if candidate Math Reel numbers were used in the last 5 Antigravity reels."""
        cand = {str(n).strip() for n in numbers if str(n).strip()}
        recent_5 = self.recent(app_tag="antigravity-reel", limit=5)
        hits = []
        for prev in recent_5:
            prev_nums = {str(n).strip() for n in (prev.get("key_numbers") or [])}
            common = sorted(cand & prev_nums)
            if len(common) >= 2:
                hits.append(f"Recycled numbers {common} from {prev.get('slug')}")
        return hits


# =====================================================================
# DETERMINISTIC 3-SOURCE STICKMAN STORY PICKER (Section 8.1)
# =====================================================================

def parse_story_archive(path: Path = STORIES_ARCHIVE) -> list[dict[str, Any]]:
    """Parse `## N) <Title>` entries from 75_greatest_motivational_stories.md."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    stories = []
    for m in re.finditer(r"^##\s+(\d+)\)\s+(.+?)\s*$", text, re.M):
        num = int(m.group(1))
        title = m.group(2).strip()
        slug = f"story-{num:02d}-{_slugify(title)}"
        stories.append({"story_number": num, "title": title, "slug": slug})
    stories.sort(key=lambda s: s["story_number"])
    return stories


def detect_gemini_last_generated_story(ui_texts: list[str] | None = None) -> int | None:
    """Parse Gemini UI chat text to find the last numbered story Gemini reported generating."""
    if not ui_texts:
        return None
    joined = "\n".join(ui_texts)
    # Match patterns like 'last numbered story video generated is Story #52' or 'Story #52'
    m = re.search(r"last\s+(?:numbered\s+)?story(?:\s+video)?\s+generated\s+is\s+Story\s*#(\d+)", joined, re.I)
    if m:
        return int(m.group(1))
    matches = re.findall(r"Story\s*#(\d+)", joined, re.I)
    return int(matches[-1]) if matches else None


def get_completed_or_used_story_numbers(
    include_state_queue: bool = True,
    last_generated_num: int | None = LAST_GEMINI_CONFIRMED_STORY,
) -> set[int]:
    """Cross-check ALL disk folders, memory, Gemini's last checkpoint, and state.json so a story is NEVER repeated."""
    used = set(LEGACY_DONE_STORY_NUMS)
    stories = parse_story_archive()

    # If Gemini confirmed a checkpoint inside PRIORITY_STICKMAN_ORDER, mark all stories up through that point as done
    if last_generated_num is not None and last_generated_num in PRIORITY_STICKMAN_ORDER:
        cut_idx = PRIORITY_STICKMAN_ORDER.index(last_generated_num)
        for num in PRIORITY_STICKMAN_ORDER[: cut_idx + 1]:
            used.add(num)

    def _scan_dir(root: Path) -> None:
        if not root.exists():
            return
        for item in root.iterdir():
            if not item.is_dir():
                continue
            name_l = item.name.lower()
            # 1. Explicit story-NN prefix
            m = re.match(r"story[-_]?(\d+)", name_l)
            if m:
                used.add(int(m.group(1)))
            # 2. Known legacy aliases
            for snum, aliases in STORY_FOLDER_ALIASES.items():
                if any(a in name_l for a in aliases):
                    used.add(snum)
            # 3. Match against story title slugs (handles folders like 'nails-in-the-fence')
            for st in stories:
                t_slug = _slugify(st["title"])
                if t_slug and len(t_slug) >= 8 and (t_slug == name_l or t_slug in name_l or name_l in t_slug):
                    used.add(st["story_number"])

    _scan_dir(STICKMAN_OUT_ROOT)
    _scan_dir(LEGACY_STICKMAN_ROOT)

    # 4. Check recent_videos_memory.json
    mem = RecentVideosMemory()
    for v in mem.data.get("videos", []):
        if v.get("app") == "gemini-stickman" and v.get("story_number"):
            used.add(int(v["story_number"]))

    # 5. Check state.json queue
    if include_state_queue and STATE_FILE.exists():
        try:
            st_data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            for t in st_data.get("tasks", []):
                if t.get("story_number"):
                    used.add(int(t["story_number"]))
        except Exception:
            pass

    return used


def pick_next_stickman_stories(
    count: int = 1,
    include_state_queue: bool = True,
    last_generated_num: int | None = LAST_GEMINI_CONFIRMED_STORY,
    skip_permission_required: bool = True,
) -> list[dict[str, Any]]:
    """
    Return the next `count` unused Stickman stories:
      1. First in exact PRIORITY_STICKMAN_ORDER (starting right after Gemini's last generated story #52 -> #36, #43, #33...)
      2. Then sequentially through all remaining stories 1..75 in 75_greatest_motivational_stories.md
      3. Automatically skips Story #75 by default since the book explicitly states author permission is required for YouTube.
    """
    stories = parse_story_archive()
    by_num = {s["story_number"]: s for s in stories}
    used = get_completed_or_used_story_numbers(
        include_state_queue=include_state_queue,
        last_generated_num=last_generated_num,
    )

    ordered_candidates: list[tuple[str, dict[str, Any]]] = []
    priority_set = set(PRIORITY_STICKMAN_ORDER)

    # Phase 1: Top-20 Priority Ranking (in exact user order)
    for num in PRIORITY_STICKMAN_ORDER:
        if num in by_num:
            ordered_candidates.append(("Top-20 Priority", by_num[num]))

    # Phase 2: Sequential remainder of all 75 stories
    for st in stories:
        if st["story_number"] not in priority_set:
            ordered_candidates.append(("Sequential Archive", st))

    pending = []
    for tier, st in ordered_candidates:
        num = st["story_number"]
        if num in used:
            continue
        if skip_permission_required and num in PERMISSION_REQUIRED_STORY_NUMS:
            continue
        entry = dict(st)
        entry["priority_tier"] = tier
        entry["out_dir"] = str(STICKMAN_OUT_ROOT / st["slug"])
        pending.append(entry)
        if len(pending) >= count:
            break
    return pending


def build_gemini_starter_prompt(story: dict[str, Any], mem: RecentVideosMemory | None = None) -> str:
    """Build a short, natural 1-line starter prompt (Gemini chat already knows all skills & rules)."""
    m = mem or RecentVideosMemory()
    recent = m.recent("gemini-stickman", limit=3)
    base = f'Generate Story #{story["story_number"]} ("{story["title"]}"). Stop at Gate 1 for my approval.'
    if recent:
        palettes = [r.get("palette_family") or r.get("primary_setting") for r in recent if r.get("palette_family") or r.get("primary_setting")]
        if palettes:
            return f"{base} Keep the look fresh (not {', '.join(palettes[:3])})."
    return base


# =====================================================================
# MEDIA QC VERIFICATION (ffprobe + volumedetect + contact sheet)
# =====================================================================

def _run_cmd(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, env=BREW_ENV, timeout=timeout)


def check_volumedetect(media_path: Path) -> dict[str, float | None]:
    res = _run_cmd(
        ["ffmpeg", "-hide_banner", "-i", str(media_path), "-af", "volumedetect", "-f", "null", "-"],
        timeout=45,
    )
    txt = (res.stderr or "") + "\n" + (res.stdout or "")
    mean_m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", txt)
    max_m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", txt)
    return {
        "mean_db": float(mean_m.group(1)) if mean_m else None,
        "max_db": float(max_m.group(1)) if max_m else None,
    }


def verify_audio_file(audio_path: str | Path, min_sec: float = 30.0, max_sec: float = 50.0) -> dict[str, Any]:
    p = Path(audio_path)
    if not p.exists() or p.stat().st_size < 10_000:
        return {"ok": False, "issues": [f"Audio missing or tiny: {p}"]}

    res = _run_cmd(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(p)])
    dur = 0.0
    try:
        dur = float(json.loads(res.stdout).get("format", {}).get("duration", 0.0))
    except Exception:
        pass
    vol = check_volumedetect(p)
    issues = []
    if dur < min_sec or dur > max_sec:
        issues.append(f"Duration {dur:.1f}s outside target {min_sec}-{max_sec}s")
    if vol["max_db"] is not None and vol["max_db"] >= -0.4:
        issues.append(f"Audio peak {vol['max_db']} dB is clipping (need < -0.5 dB)")
    if vol["mean_db"] is not None and (vol["mean_db"] < -20.0 or vol["mean_db"] > -11.0):
        issues.append(f"Mean volume {vol['mean_db']} dB outside target -14 to -16 dB range")
    return {"ok": len(issues) == 0, "duration": round(dur, 2), **vol, "issues": issues}


def verify_mp4_file(
    mp4_path: str | Path,
    expected_w: int = 1080,
    expected_h: int = 1920,
    min_sec: float = 25.0,
) -> dict[str, Any]:
    p = Path(mp4_path)
    if not p.exists():
        return {"ok": False, "issues": ["MP4 does not exist"]}
    size_mb = p.stat().st_size / (1024 * 1024)
    if size_mb < 1.5:
        return {"ok": False, "size_mb": round(size_mb, 2), "issues": [f"MP4 too small ({size_mb:.2f} MB)"]}

    # Check if still open for writing via lsof
    lsof_res = _run_cmd(["lsof", str(p)], timeout=10)
    if lsof_res.returncode == 0 and lsof_res.stdout.strip():
        return {"ok": False, "in_use": True, "issues": ["MP4 is still open for writing"]}

    res = _run_cmd(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", str(p)]
    )
    issues = []
    w = h = 0
    dur = 0.0
    nb_streams = 0
    try:
        info = json.loads(res.stdout)
        streams = info.get("streams", [])
        nb_streams = len(streams)
        dur = float(info.get("format", {}).get("duration", 0.0))
        for s in streams:
            if s.get("codec_type") == "video":
                w, h = int(s.get("width", 0)), int(s.get("height", 0))
    except Exception as e:
        issues.append(f"ffprobe parse failed: {e}")

    if w != expected_w or h != expected_h:
        issues.append(f"Resolution {w}x{h} != expected {expected_w}x{expected_h}")
    if nb_streams < 2:
        issues.append(f"Expected video+audio streams, found {nb_streams}")
    if dur < min_sec:
        issues.append(f"Duration {dur:.1f}s < {min_sec}s")

    vol = check_volumedetect(p)
    if vol["max_db"] is not None and vol["max_db"] >= -0.4:
        issues.append(f"Audio clipping ({vol['max_db']} dB)")

    return {
        "ok": len(issues) == 0,
        "width": w,
        "height": h,
        "streams": nb_streams,
        "duration": round(dur, 2),
        "size_mb": round(size_mb, 2),
        **vol,
        "issues": issues,
    }


def make_contact_sheet(mp4_path: str | Path, out_png: str | Path) -> Path | None:
    """Extract a 3x3 (9-frame) contact sheet from mp4_path for 1-call Vision QC."""
    p = Path(mp4_path)
    out = Path(out_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    info = verify_mp4_file(p, expected_w=0, expected_h=0, min_sec=1)
    dur = float(info.get("duration") or 30.0)
    fps = max(0.05, 9.0 / max(dur, 9.0))
    res = _run_cmd(
        [
            "ffmpeg", "-y", "-hide_banner", "-i", str(p),
            "-vf", f"fps={fps:.4f},scale=360:-1,tile=3x3",
            "-frames:v", "1", str(out),
        ],
        timeout=45,
    )
    return out if res.returncode == 0 and out.exists() else None


# =====================================================================
# GLOBAL 16 GB RAM SINGLE-RENDER LOCK & PROCESS MONITOR
# =====================================================================

def active_render_processes() -> list[str]:
    """Detect any live heavy MP4/Playwright/SVG render processes on this Mac."""
    res = _run_cmd(["pgrep", "-fl", "render_svg_local|render_reel|render_episode|ffmpeg.*libx264"], timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return [line.strip() for line in res.stdout.strip().splitlines() if line.strip()]


def is_render_lock_free() -> bool:
    if active_render_processes():
        return False
    if RENDER_LOCK_FILE.exists():
        try:
            lock_data = json.loads(RENDER_LOCK_FILE.read_text())
            age = time.time() - float(lock_data.get("ts", 0))
            # Auto-expire stale lock after 25 min if no render process is running
            if age < 1500:
                return False
            RENDER_LOCK_FILE.unlink(missing_ok=True)
        except Exception:
            RENDER_LOCK_FILE.unlink(missing_ok=True)
    return True


def acquire_render_lock(owner: str) -> bool:
    if not is_render_lock_free():
        return False
    RENDER_LOCK_FILE.write_text(json.dumps({"owner": owner, "ts": time.time(), "pid": os.getpid()}))
    return True


def release_render_lock(owner: str | None = None) -> None:
    if not RENDER_LOCK_FILE.exists():
        return
    if owner:
        try:
            d = json.loads(RENDER_LOCK_FILE.read_text())
            if d.get("owner") != owner:
                return
        except Exception:
            pass
    RENDER_LOCK_FILE.unlink(missing_ok=True)
