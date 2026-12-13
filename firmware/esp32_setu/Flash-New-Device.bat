@echo off
REM Double-click this file to erase a brand-new ESP32's flash and install
REM fresh Setu / SeriCare firmware on it. Plug the ESP32 in via USB first.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0erase_and_flash.ps1" -Monitor
echo.
echo ============================================================
echo  Done. Press any key to close this window.
echo ============================================================
pause >nul
