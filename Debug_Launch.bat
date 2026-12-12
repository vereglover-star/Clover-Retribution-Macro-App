@echo off
setlocal
title yeahhvere's Clover Macro - debug console
cd /d "%~dp0"
REM Same as Start_Macro.vbs but with a console that stays open: every message and error is shown here
REM (they are also written to data\logs\macro.log).
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    if exist ".launcher\python.txt" set /p PY=<".launcher\python.txt"
)
if not exist "%PY%" (
    echo The macro's environment isn't set up yet - running Setup_and_Repair.bat first.
    call "%~dp0Setup_and_Repair.bat"
    set "PY=%~dp0.venv\Scripts\python.exe"
)
echo Using: %PY%
echo.
"%PY%" -X faulthandler "%~dp0app\main.py"
echo.
echo The macro exited with code %errorlevel%. The log is in data\logs\macro.log
pause
