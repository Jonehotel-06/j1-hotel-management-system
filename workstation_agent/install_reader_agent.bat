@echo off
REM J-ONE Reader Agent -- double-click install for the reception PC (Windows 10/11).
REM Run ONCE when the computer is set up. The installer verifies the vendor SDK,
REM driver mode, architecture, and actual reader readiness before reporting success.
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_reader_agent.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
echo.
if not "%EXITCODE%"=="0" (
  echo Installer exited with code %EXITCODE%. The fingerprint reader is NOT confirmed ready.
)
pause
exit /b %EXITCODE%
