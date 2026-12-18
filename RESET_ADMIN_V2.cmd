@echo off
call "%~dp0reset_admin_password.bat" %*
exit /b %ERRORLEVEL%
