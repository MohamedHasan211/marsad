@echo off
setlocal enabledelayedexpansion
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

set "PYW="
for /f "delims=" %%P in ('where pythonw 2^>nul') do (
  if not defined PYW set "PYW=%%P"
)
if not defined PYW (
  echo pythonw.exe was not found. Reinstall Python from python.org with the default options.
  pause
  exit /b 1
)

echo.
echo Marsad - installing background collection.
echo It will collect every 30 minutes, and start with Windows.
echo.

schtasks /Create /TN "Marsad\Collect" /TR "\"%PYW%\" \"%~dp0marsad.py\" tick" /SC MINUTE /MO 30 /F >nul 2>nul
if errorlevel 1 (
  echo Could not register the background task. Send this window's text back and stop here.
  pause
  exit /b 1
)
schtasks /Create /TN "Marsad\Tray" /TR "\"%PYW%\" \"%~dp0marsad.py\" tray" /SC ONLOGON /F >nul 2>nul

echo Registered. First collection now, this takes a minute or two.
echo.
%PY% "%~dp0marsad.py" tick
echo.

start "" "%PYW%" "%~dp0marsad.py" tray
if exist "%~dp0dashboard.html" start "" "%~dp0dashboard.html"

echo Done. From now on it runs on its own: no window to keep open.
echo - Small indicator on screen: click it to open the numbers, right-click to collect now or close.
echo - now.bat collects everything immediately when you want an answer today.
echo - status.txt says the last time it collected.
echo - To stop it for good: uninstall.bat
echo.
timeout /t 12 >nul
exit /b 0
