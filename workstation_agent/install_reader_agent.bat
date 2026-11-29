@echo off
REM J-ONE Reader Agent -- double-click install for the reception PC (Windows 10/11).
REM Installs isolated Python if missing, binds Windows' signed inbox WinUSB
REM driver (no paid SDK license required), and verifies reader readiness before
REM reporting success.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_reader_agent.ps1" -AllowPythonDownload %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" (
  echo Installer exited with code %EXITCODE%. The fingerprint reader is NOT confirmed ready.
)
pause
exit /b %EXITCODE%
