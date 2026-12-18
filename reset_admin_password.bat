@echo off
setlocal
cd /d "%~dp0"
set "reset_python=%~dp0runtime\python.exe"
if not exist "%reset_python%" set "reset_python=%~dp0venv\Scripts\python.exe"
if not exist "%reset_python%" (
  echo [ERROR] Project Python was not found.
  echo Run install_and_run.bat first.
  pause
  exit /b 1
)
"%reset_python%" "%~dp0reset_admin_launcher.py" %*
set "reset_exit_code=%ERRORLEVEL%"
if not "%reset_exit_code%"=="0" echo [ERROR] Admin reset stopped. See the error above.
if /I "%~1"=="--check" exit /b %reset_exit_code%
echo.
echo Press any key to close this window.
pause >nul
exit /b %reset_exit_code%
