@echo off
setlocal
set "ROOT_DIR=%~dp0"
if not exist "%ROOT_DIR%option-b\logs" mkdir "%ROOT_DIR%option-b\logs"
start "" /B "%ROOT_DIR%.venv\Scripts\pythonw.exe" "%ROOT_DIR%option-b\option_b_app.py"
exit /b 0
