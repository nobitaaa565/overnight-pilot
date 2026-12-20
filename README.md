# Notch Agent — Cross-Platform Dynamic Island Operations Manager (macOS & Windows)

A **\$0-cost, open-source Dynamic Island Operations Manager** for **macOS** and **Windows 10/11**, powered by **headless Antigravity (`agy`)** and a local **UI Automation MCP server (`mac_desktop_mcp.py`)**.

Supervise **any desktop AI app, IDE, or browser tab** (Antigravity, Gemini, Claude, Cursor, VS Code, Google AI Studio, etc.) with isolated per-app memory, 60fps OLED Dynamic Island HUD, global double-tap voice hotkey, and overnight autonomous execution.

---

## Features
- **Cross-Platform (macOS + Windows 10/11):**
  - **macOS:** Native 60fps transparent `AppKit.NSPanel` + `WKWebView`, zero Dock bouncing, Accessibility + Quartz cross-Space multi-window switching, AppleScript Chrome tab control, double-tap **`Option` (`⌥ ⌥`)** global mic hotkey.
  - **Windows 10/11:** Frameless always-on-top `pywebview` (Edge WebView2) top-center island, Windows UI Automation (`pywinauto`), Win32 keep-awake/sleep, double-tap **`Alt` (`Alt + Alt`)** global mic hotkey.
- **Zero Paid APIs / Zero API Keys:** Runs on your local Antigravity CLI (`agy`) headlessly — no blank Antigravity window required.
- **Dynamic Bilingual Voice (`AUTO` / `EN` / `বাংলা`):** Parallel English & Bengali detection, live word-by-word voice input stream, 3-dot thinking wave, instant barge-in (even mid-thinking or mid-TTS), seamless mid-thinking sentence continuation, and 5-minute mic inactivity auto-off.
- **Universal Multi-App Control:** Configure any apps in `option-b/apps_config.json` — or just tell the agent in chat: *"Add Cursor and Claude to my allowed apps."*
- **Strictly Isolated Per-App Memory:** Every app stores its full chat outputs in its own isolated `option-b/logs/memory_<app_slug>.json` so contexts never mix.
- **`☀ Awake` vs. `☾ Asleep` Modes:**
  - **`☀ Awake`:** Fast warm `agy` co-pilot (~3–4s replies), hands-off mouse/focus, never blocks OS sleep.
  - **`☾ Asleep`:** Deep autonomous overnight manager, critiques outputs specifically (never generic *"Yes, proceed"*), verifies all assigned tasks are 100% complete from chat output, then turns off `Asleep` mode and puts your machine to sleep automatically.

---

## Quick Start

### Prerequisites
- Python 3.12+
- [Antigravity CLI (`agy`)](https://antigravity.google) installed & signed in once (`agy models` should work)

### macOS (Apple Silicon / Intel)
```bash
git clone https://github.com/nobitaaa565/notch-agent.git
cd notch-agent
chmod +x setup.sh Launch-macOS.command
./setup.sh
```
Grant **Accessibility** and **Microphone** permissions once in **System Settings → Privacy & Security**, then run:
```bash
./Launch-macOS.command
```

### Windows 10 / 11
```powershell
git clone https://github.com/nobitaaa565/notch-agent.git
cd notch-agent
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
Then double-click **`Launch-Windows.bat`** (runs silently via `pythonw.exe` with no console window).

---

## Using It With Any App
1. Press **`⌥ ⌥`** (macOS) or **`Alt + Alt`** (Windows) from any app — or click the Dynamic Island pill.
2. Tell it which apps you want to manage and what you're working on:
   > *"Add Cursor and Claude to my allowed apps, check what Claude just outputted, and help me finish this feature."*
3. Toggle **`☾ Asleep`** when stepping away — it will supervise your assigned task, verify completion from chat output, turn off `Asleep` mode, and put your computer to sleep.

---

## License
MIT License — see [LICENSE](LICENSE).
