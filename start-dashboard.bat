@echo off
setlocal
title Job Tracker launcher
cd /d "%~dp0"

rem ---------------------------------------------------------------------------
rem Double-click to start the Job Tracker dashboard.
rem
rem This window stays open and IS the server. Closing it stops the app.
rem It runs the server in the foreground on purpose: the previous version
rem launched it in a detached window and opened the browser after a fixed 4s,
rem so a slow cold start (or a python error in the hidden window) showed up as
rem ERR_CONNECTION_REFUSED with nothing on screen to explain why.
rem ---------------------------------------------------------------------------

echo Checking Python...
python --version 2>nul
if errorlevel 1 (
  echo.
  echo   ERROR: "python" was not found on PATH for this window.
  echo   Try reinstalling Python with "Add python.exe to PATH" ticked.
  echo.
  pause
  exit /b 1
)

echo Checking Streamlit...
python -c "import streamlit" 2>nul
if errorlevel 1 (
  echo.
  echo   ERROR: Streamlit is not installed for this Python.
  echo   Fix:  pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

rem Open the browser once the port is actually listening. Runs in its own window
rem so a slow cold start can't race the browser into ERR_CONNECTION_REFUSED.
start "" /min powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0wait-and-open.ps1"

echo.
echo ============================================================
echo   Job Tracker starting on http://localhost:8502
echo   KEEP THIS WINDOW OPEN - closing it stops the dashboard.
echo   Press Ctrl+C here to stop.
echo ============================================================
echo.

python -m streamlit run dashboard.py --server.port 8502 --server.headless true

echo.
echo The dashboard has stopped. Any error above explains why.
pause
