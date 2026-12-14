@echo off
REM Double-click this file. It installs the tools if needed, builds the Setu firmware,
REM waits until the ESP32 is plugged in, ERASES everything on it and installs the new firmware.
setlocal
title Setu ESP32 installer
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0erase_and_flash.ps1" -Monitor %*
set "RESULT=%ERRORLEVEL%"
echo.
echo ============================================================
if "%RESULT%"=="0" (
  echo  Finished. Press any key to close this window.
) else (
  echo  NOT finished. Read the red message above, then try again.
  echo  Press any key to close this window.
)
echo ============================================================
pause >nul
exit /b %RESULT%
