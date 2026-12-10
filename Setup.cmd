@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install.ps1"
set "setup_result=%errorlevel%"
if not "%setup_result%"=="0" (
    echo.
    echo Setup failed. See the message above or read README.ja.md.
)
pause
exit /b %setup_result%
