@echo off
setlocal
set "ROOT_DIR=%~dp0"
if not exist "%ROOT_DIR%pilot\logs" mkdir "%ROOT_DIR%pilot\logs"
start "" /B "%ROOT_DIR%.venv\Scripts\pythonw.exe" "%ROOT_DIR%pilot\app.py"
exit /b 0
