# Overnight Pilot — Windows 10/11 One-Time Setup (PowerShell)
$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

Write-Host "=== Overnight Pilot — Windows One-Time Setup ===" -ForegroundColor Cyan

# 1. Verify Antigravity CLI (agy)
$AgyCmd = Get-Command agy -ErrorAction SilentlyContinue
if ($AgyCmd) {
    Write-Host "[OK] Found Antigravity CLI: $($AgyCmd.Source)" -ForegroundColor Green
} else {
    Write-Host "[WARN] Antigravity CLI (agy) not found in PATH. Install Antigravity and sign in once." -ForegroundColor Yellow
}

# 2. Create .venv & install Windows dependencies
$VenvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[INFO] Creating .venv..."
    python -m venv (Join-Path $RootDir ".venv")
}
& $VenvPy -m pip install -q --upgrade pip
& $VenvPy -m pip install -q -r (Join-Path $RootDir "requirements-windows.txt")
Write-Host "[OK] Installed Windows dependencies in .venv" -ForegroundColor Green

# 3. Copy default apps_config.json if missing
$AppsCfg = Join-Path $RootDir "option-b\apps_config.json"
if (-not (Test-Path $AppsCfg)) {
    Copy-Item (Join-Path $RootDir "option-b\apps_config.example.json") $AppsCfg
    Write-Host "[OK] Created option-b\apps_config.json" -ForegroundColor Green
}

# 4. Register mac-desktop MCP server in %USERPROFILE%\.gemini\config\mcp_config.json
& $VenvPy -c "
import json, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
cfg_path = Path.home() / '.gemini' / 'config' / 'mcp_config.json'
cfg_path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(cfg_path.read_text(encoding='utf-8')) if cfg_path.exists() else {'mcpServers': {}}
data.setdefault('mcpServers', {})['mac-desktop'] = {
    'command': str(root / '.venv' / 'Scripts' / 'python.exe'),
    'args': [str(root / 'mac_desktop_mcp.py')],
}
cfg_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
print('[OK] Registered mac-desktop MCP in', cfg_path)
" $RootDir

Write-Host "=== Setup complete! Double-click Launch-Windows.bat to start. ===" -ForegroundColor Green
