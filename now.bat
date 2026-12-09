@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python is not installed. Run run.bat first.
  pause
  exit /b 1
)

%PY% "%~dp0marsad.py" now
echo.
timeout /t 8 >nul
exit /b 0
