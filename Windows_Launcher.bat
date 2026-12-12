@echo off
REM Kept for compatibility (shortcuts, the updater's restart). It now starts the macro WITHOUT a console:
REM   - first time: Setup_and_Repair.bat installs the packages into the macro's own .venv folder
REM   - after that: Start_Macro.vbs (pythonw, no console window)
REM For troubleshooting use Debug_Launch.bat. The previous launcher is saved in .launcher\Windows_Launcher_original.bat
cd /d "%~dp0"
if not exist "app\requirements.txt" (
    echo   [ERROR] app\requirements.txt was not found - unzip the download first ^("Extract All..."^).
    pause
    exit /b 1
)
if exist ".launcher\use_global_python.txt" (
    start "" wscript.exe "%~dp0Start_Macro.vbs"
    exit /b 0
)
if not exist ".venv\Scripts\pythonw.exe" (
    call "%~dp0Setup_and_Repair.bat" --then-start
    exit /b %errorlevel%
)
fc /b "app\requirements.txt" ".launcher\venv_requirements.txt" >nul 2>&1 || (
    echo Packages changed - updating the macro's environment first...
    call "%~dp0Setup_and_Repair.bat" --then-start
    exit /b %errorlevel%
)
start "" wscript.exe "%~dp0Start_Macro.vbs"
exit /b 0
