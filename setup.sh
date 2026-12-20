#!/bin/bash
set -e
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

echo "=== Overnight Pilot — macOS One-Time Setup ==="

# 1. Verify Antigravity CLI (agy)
AGY_BIN="$(command -v agy || echo "$HOME/.gemini/bin/agy")"
if [ -x "$AGY_BIN" ]; then
  echo "[OK] Found Antigravity CLI: $AGY_BIN"
else
  echo "[WARN] Antigravity CLI (agy) not found at $AGY_BIN. Install Antigravity and sign in once."
fi

# 2. Create .venv & install macOS dependencies
if [ ! -x "$ROOT_DIR/.venv/bin/python" ]; then
  echo "[INFO] Creating .venv..."
  python3 -m venv "$ROOT_DIR/.venv"
fi
"$ROOT_DIR/.venv/bin/pip" install -q --upgrade pip
"$ROOT_DIR/.venv/bin/pip" install -q -r "$ROOT_DIR/requirements-macos.txt"
echo "[OK] Installed macOS dependencies in $ROOT_DIR/.venv"

# 3. Copy default apps_config.json if missing
if [ ! -f "$ROOT_DIR/option-b/apps_config.json" ]; then
  cp "$ROOT_DIR/option-b/apps_config.example.json" "$ROOT_DIR/option-b/apps_config.json"
  echo "[OK] Created option-b/apps_config.json"
fi

# 4. Register mac-desktop MCP server in ~/.gemini/config/mcp_config.json
"$ROOT_DIR/.venv/bin/python" -c '
import json, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
cfg_path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {"mcpServers": {}}
data.setdefault("mcpServers", {})["mac-desktop"] = {
    "command": str(root / ".venv" / "bin" / "python"),
    "args": [str(root / "mac_desktop_mcp.py")],
}
cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print("[OK] Registered mac-desktop MCP in", cfg_path)
' "$ROOT_DIR"

chmod +x "$ROOT_DIR/Launch-macOS.command"
"$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/check_permissions.py" || true
echo "=== Setup complete! Run ./Launch-macOS.command to start silently. ==="
