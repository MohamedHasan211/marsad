@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist "data" mkdir "data"
if not exist "reports" mkdir "reports"
if not exist "logs" mkdir "logs"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python is not installed. Install it from python.org, tick "Add python.exe to PATH", then run this again.
  pause
  exit /b 1
)

%PY% -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)"
if errorlevel 1 (
  echo Marsad needs Python 3.9 or newer. Update Python from python.org, then run this again.
  pause
  exit /b 1
)

echo.
echo Marsad - first collection from open sources.
echo This takes 1 to 3 minutes. Nothing to configure.
echo.
%PY% "%~dp0marsad.py" collect --once
echo.

if exist "%~dp0dashboard.html" start "" "%~dp0dashboard.html"

echo Marsad keeps collecting while this window stays open.
echo Close the window to stop. Everything collected stays in data\marsad.db
echo Dashboard: dashboard.html     Daily report: reports\latest.md
echo.
%PY% "%~dp0marsad.py" daemon
echo.
echo Marsad stopped.
pause
