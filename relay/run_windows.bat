@echo off
rem Discord Voice Relay 起動 (Windows)。停止は Ctrl+C。
setlocal
cd /d %~dp0
if exist .venv\Scripts\python.exe (
  .venv\Scripts\python.exe run_relay.py %*
) else (
  echo [run] .venv がありません。先に setup_windows.bat を実行してください。
  pause
  exit /b 1
)
pause
