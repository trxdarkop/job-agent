@echo off
rem Double-click to start the Job Tracker dashboard.
rem Keep the minimized "Job Tracker server" window open — closing it stops the app.
cd /d "%~dp0"
start "Job Tracker server" /min cmd /k "python -m streamlit run dashboard.py --server.port 8502 --server.headless true"
timeout /t 4 /nobreak >nul
start "" http://localhost:8502
