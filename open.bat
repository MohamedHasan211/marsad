@echo off
cd /d "%~dp0"
if not exist "dashboard.html" (
  echo No dashboard yet. Run run.bat first.
  pause
  exit /b 1
)
start "" "%~dp0dashboard.html"
