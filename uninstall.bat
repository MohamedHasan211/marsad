@echo off
setlocal
schtasks /Delete /TN "Marsad\Collect" /F >nul 2>nul
schtasks /Delete /TN "Marsad\Tray" /F >nul 2>nul
echo Marsad is no longer starting on its own.
echo Your data stays in data\marsad.db - delete the folder to remove everything.
timeout /t 10 >nul
exit /b 0
