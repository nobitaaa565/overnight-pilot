#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR/option-b"
mkdir -p logs
pkill -f "option_b_app\.py" 2>/dev/null || true
sleep 0.3
rm -f STOP
nohup "$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/option-b/option_b_app.py" > logs/option_b_stdout.log 2>&1 &
disown
exit 0
