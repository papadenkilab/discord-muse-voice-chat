@echo off
rem Discord Voice Relay セットアップ (Windows)
rem Python 3.12 推奨 (python.org からインストールし、py ランチャー有効化)
setlocal
cd /d %~dp0

where py >nul 2>nul
if errorlevel 1 (
  echo [setup] py ランチャーが見つかりません。Python 3.12 を https://www.python.org/ から入れてください。
  pause
  exit /b 1
)

py -3.12 --version >nul 2>nul
if errorlevel 1 (
  echo [setup] Python 3.12 が見つかりません。既定の Python で venv を作ります。
  py -m venv .venv
) else (
  py -3.12 -m venv .venv
)
if errorlevel 1 (
  echo [setup] venv 作成に失敗しました。
  pause
  exit /b 1
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
rem Silero VAD 込みを試し、失敗したらコアのみ (エネルギーVADで動作)
python -m pip install -r requirements-silero.txt
if errorlevel 1 (
  echo [setup] sherpa-onnx の導入に失敗したため、コア依存のみ入れます ^(エネルギーVADで動作^)。
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [setup] 依存の導入に失敗しました。
    pause
    exit /b 1
  )
)

if not exist config.json (
  copy config.example.json config.json >nul
  echo [setup] config.json を作成しました。メモ帳で開いて
  echo         discord_bot_token / voice_channel_id / bridge_token を入力してください。
  echo         別マシンのワーカーから接続する場合は bind_host の変更も必要です (README参照)。
)
python run_relay.py --self-test
echo [setup] 完了。config.json を編集したら run_windows.bat で起動します。
pause
