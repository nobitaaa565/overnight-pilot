# ✈️ Overnight Pilot

**Turn your local Antigravity (`agy`) into a voice-driven, cross-platform Operations Manager that supervises and drives your desktop AI apps, IDEs, and browser tabs — even while you sleep.**

**\$0 paid APIs · Zero API keys · macOS & Windows 10/11 · MIT Licensed**

---

## ⚡ Why Overnight Pilot?

Most desktop agents either burn paid API credits on every click, blindly spam *"Yes, proceed"*, or require fragile screenshots and cloud relays. **Overnight Pilot** takes a different approach:

- 🧠 **Powered by Headless Antigravity (`agy`)** — Taps directly into your installed Antigravity CLI in the background (**no blank Antigravity window needed**, **0 Groq/OpenAI API keys**, **0 local GPU heat**).
- 🎭 **Acts Like a Manager, Not a Dumb Auto-Replier** — Reads the full live chat output of each app, compares it against that app's isolated memory, critiques specifics (hooks, repetition, QA errors), and writes concrete next prompts — **never** blindly pasting *"Yes, proceed"* and **never** auto-starting unasked playbooks.
- 🗂️ **Works With *Any* App You Choose** — Supervise **Gemini, Antigravity, Claude, Cursor, VS Code, Codex**, or allowlisted **Google Chrome** tabs (like Google AI Studio). Just tell it in chat: *"Add Cursor and Claude to my allowed apps."*
- 🔒 **Strictly Isolated Per-App Memory** — Every app stores its full outputs in its own file (`option-b/logs/memory_<app>.json`), so your work in one app never leaks into another.
- 💤 **Verified Completion → Auto-Sleep Your Computer** — In `☾ Asleep` mode, once it verifies from the live chat output that every assigned task is 100% done (no pending popups, no active renders/builds), it turns off `Asleep` mode, releases keep-awake, and puts your Mac/PC to sleep automatically.

---

## 🏗️ How It Works

```mermaid
flowchart LR
    U["You (Voice ⌥⌥ / Alt+Alt or Text)"] --> HUD["60fps Dynamic Island HUD<br/>macOS NSPanel · Windows pywebview"]
    HUD --> BRAIN["Headless Antigravity Backend (agy)<br/>☀ Warm (~3-4s) · ☾ Deep Overnight"]
    BRAIN <--> MCP["Local UI Automation MCP Server<br/>(mac_desktop_mcp.py · 0 API calls)"]
    MCP <--> MEM["Isolated Per-App Memory<br/>memory_gemini.json · memory_cursor.json ..."]
    MCP <--> APPS["Your Desktop Apps & Chrome Tabs<br/>Accessibility / Quartz / UI Automation"]
    MCP -.-> SAFE["Hard Safety Floor (safety.py)<br/>Blocks rm -rf, sudo, .env, .ssh, $HOME"]
```

1. **You speak or type** via the top-notch Dynamic Island HUD (or double-tap **`Option` (`⌥ ⌥`)** on macOS / **`Alt + Alt`** on Windows from any app).
2. **Headless `agy` reasons** using Antigravity's frontier models — **warm streaming** (`gemini-4-hydrogen-low`, ~3–4s replies) while you're Awake, or **deep one-shot** (`gemini-4-hydrogen-medium`) when you're Asleep.
3. **Local MCP (`mac_desktop_mcp.py`) acts as eyes & hands** — reads full app chat output via native OS Accessibility (no slow OCR), switches windows across macOS Spaces, focuses allowlisted Chrome tabs, clicks safe `Allow` cards, and saves every output into that app's isolated memory.
4. **Hardcoded `safety.py` sits *below* the LLM** — deterministically blocking destructive commands (`rm -rf`, `sudo`, `.env`, `.ssh`, `keychain`, `$HOME`) even if an LLM ever tries to approve them.

---

## ☀️ Awake vs. 🌙 Asleep Mode

| Capability | `☀ Awake` (You're at your computer) | `☾ Asleep` (You're away / overnight) |
|---|---|---|
| **Role** | **Fast Co-Pilot** (~3–4s warm streaming replies + ~0.3s instant local UI shortcuts) | **Deep Autonomous Operations Manager** (takes its time to audit & critique carefully) |
| **Mouse & Window Focus** | **Hands-off** — never steals your cursor, switches windows, or clicks popups unless you explicitly ask | **Full Pilot** — switches apps/windows, clicks safe `Allow` popups, and drives multi-step tasks end-to-end |
| **Computer Sleep** | **Never blocks sleep** — close your lid or sleep anytime | Keeps machine awake (`caffeinate` / Win32) during work → verifies all tasks complete via chat output → turns off `Asleep` mode → **puts machine to sleep** (`pmset` / `SetSuspendState`) |
| **RAM / Thermals** | 1 lightweight warm `agy` process | Exits `agy` cleanly between tasks + single-render lock for 16 GB laptops |

---

## ✨ Polished UX Details Included Out of the Box

- **60fps Zero-Flicker Dynamic Island HUD:**
  - **macOS:** Fixed transparent `AppKit.NSPanel` (`808×260`) with smart cursor click-through (zero window resizing = zero flicker) and zero Dock rocket bouncing (`NSApplicationActivationPolicyAccessory` + `Prohibited` MCP daemon).
  - **Windows 10/11:** Frameless always-on-top `pywebview` (Edge WebView2) top-center floating island running silently via `pythonw.exe`.
- **Natural Human-Speed Voice Engine:**
  - **Global Hotkey:** Double-tap **`⌥ ⌥`** (macOS) or **`Alt + Alt`** (Windows) from any app to toggle Live Voice without stealing focus.
  - **Dynamic Language Auto-Detection (`AUTO` / `EN` / `বাংলা`):** Runs English & Bengali recognition in parallel (~0.5s) and replies in whichever language you spoke — or click the top-bar pill to lock `EN` or `বাংলা`.
  - **Live Word-by-Word Input Stream:** See your spoken words flow in real time as you talk, followed by an animated **3-dot thinking wave** while the agent works.
  - **Instant Barge-In & Seamless Continuation:** Speak or type at *any* time (even mid-thinking or mid-TTS) to cut off audio in `<25 ms`. If you paused mid-thought and keep speaking while it's still thinking, your second phrase **appends directly onto the end of your first line** as one unified prompt.
  - **Self-Echo Guard & 5-Min Idle Auto-Off:** Ignores its own speaker output and automatically shuts off the mic after 5 minutes of inactivity.
- **Cross-Space Multi-Window Disambiguation:** Have two windows of the same IDE open across different macOS Spaces? `list_app_windows` + `focus_window` finds every window via Quartz and jumps directly to the exact one via the macOS `Window` menu.

---

## 📦 Prerequisites

- **Python 3.12+**
- **[Antigravity CLI (`agy`)](https://antigravity.google)** installed & signed in once (verify with `agy models`)
- **macOS 14+** *(Apple Silicon or Intel)* **or Windows 10 / 11**

---

## ⚡ Quick Start

### 🍎 macOS
```bash
git clone https://github.com/nobitaaa565/overnight-pilot.git
cd overnight-pilot
chmod +x setup.sh Launch-macOS.command
./setup.sh
```
1. Grant **Accessibility** and **Microphone** permissions once in **System Settings → Privacy & Security**.
2. Launch silently in the background (zero Terminal window left open):
   ```bash
   ./Launch-macOS.command
   ```

### 🪟 Windows 10 / 11
```powershell
git clone https://github.com/nobitaaa565/overnight-pilot.git
cd overnight-pilot
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
Double-click **`Launch-Windows.bat`** to start silently via `pythonw.exe`.

---

## 🚀 Using It With Any App or Workflow

1. Press **`⌥ ⌥`** (macOS) or **`Alt + Alt`** (Windows) — or click the Dynamic Island pill.
2. Tell **Overnight Pilot** which apps you want to manage and what you're working on:
   > *"Add Cursor and Claude to my allowed apps, read what Claude just outputted, and help me finish the auth refactor."*
3. Toggle **`☾ Asleep`** before stepping away — it will supervise your task, verify completion from the chat output, turn off `Asleep` mode, and put your computer to sleep.

*(You can also edit `option-b/apps_config.json` or `option-b/INSTRUCTIONS.md` anytime to customize your allowed apps, Chrome domains, and quality rules.)*

---

## 📁 Repository Structure

```text
overnight-pilot/
├── option-b/
│   ├── option_b_app.py           # Main headless Antigravity (agy) manager + voice loop
│   ├── hud_ui.html               # 60fps OLED Dynamic Island UI (shared by macOS & Windows)
│   ├── INSTRUCTIONS.md           # Universal Operations Manager prompt & rules
│   └── apps_config.example.json  # Template allowlist for desktop apps & Chrome domains
├── mac_desktop_mcp.py            # Local JSON-RPC 2.0 MCP server (17 tools, isolated per-app memory)
├── desktop_control.py            # Cross-platform router -> mac_control.py / win_control.py
├── mac_control.py                # macOS Accessibility, Quartz cross-Space windows, AppleScript Chrome
├── win_control.py                # Windows UI Automation (pywinauto) + Win32 sleep/wake
├── hud_router.py                 # Cross-platform HUD router -> hud.py / win_hud.py
├── hud.py                        # macOS native AppKit NSPanel + double-tap Option hotkey
├── win_hud.py                    # Windows pywebview floating island + double-tap Alt hotkey
├── voice.py                      # Adaptive mic capture, live partial stream, barge-in & streaming TTS
├── safety.py                     # Deterministic safety gate (below the LLM) + dynamic apps_config loader
├── setup.sh / setup.ps1          # One-time installers (macOS & Windows)
└── Launch-macOS.command / Launch-Windows.bat
```

---

## 📄 License

Released under the [MIT License](LICENSE).
