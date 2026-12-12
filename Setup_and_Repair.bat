@echo off
setlocal enabledelayedexpansion
title yeahhvere's Clover Macro - Setup and Repair
REM Always work from the folder this launcher is in ("Run as administrator" starts in System32)
cd /d "%~dp0"

echo.
echo yeahhvere's Clover Macro - Setup and Repair
echo ============================================
echo.

if not exist "app\requirements.txt" (
    echo   [ERROR] app\requirements.txt was not found next to this launcher.
    echo.
    echo     1. UNZIP the download first: right-click the .zip, "Extract All...",
    echo        then run Windows_Launcher.bat from the extracted folder.
    echo     2. Don't use "Run as administrator" - just double-click it.
    echo.
    echo     Current folder: !CD!
    echo.
    pause
    exit /b 1
)

set "CACHE=.launcher"
if not exist "!CACHE!" mkdir "!CACHE!" >nul 2>&1
set "PY_EXE="

REM ---------------------------------------------------------------------------
REM [1/3] Find Python 3.11 - 3.14  (remembered after the first start, so this is instant)
REM ---------------------------------------------------------------------------
<nul set /p "=[1/4] Python ........ "

if exist "!CACHE!\python.txt" (
    set /p PY_EXE=<"!CACHE!\python.txt"
    if defined PY_EXE call :check_python "!PY_EXE!" || set "PY_EXE="
)
if not defined PY_EXE call :find_python
if not defined PY_EXE goto :no_python

> "!CACHE!\python.txt" echo !PY_EXE!
for /f "tokens=2 delims= " %%V in ('call "!PY_EXE!" --version 2^>^&1') do set "PY_VER=%%V"
echo Python !PY_VER!

REM ---------------------------------------------------------------------------
REM [2/4] The macro's own environment (.venv) - packages never touch your global Python
REM ---------------------------------------------------------------------------
set "VENV=!CD!\.venv"
set "VPY=!VENV!\Scripts\python.exe"
<nul set /p "=[2/4] Environment ... "
if exist "!VPY!" (
    call "!VPY!" -c "import sys" >nul 2>&1 || (
        echo damaged - recreating
        rmdir /s /q "!VENV!" >nul 2>&1
    )
)
if not exist "!VPY!" (
    call "!PY_EXE!" -m venv "!VENV!"
    if errorlevel 1 (
        echo.
        echo   [ERROR] Couldn't create the .venv folder with !PY_EXE!
        echo     Reinstall Python 3.12 from python.org ^(tick "pip" and "venv"^), then run this again.
        pause
        exit /b 1
    )
    echo created .venv
) else (
    echo .venv ok
)

REM ---------------------------------------------------------------------------
REM [3/4] Packages (only inside .venv)
REM ---------------------------------------------------------------------------
echo [3/4] Packages ...... installing / checking - the first time takes a few minutes
call "!VPY!" -m pip --version >nul 2>&1 || call "!VPY!" -m ensurepip --upgrade >nul 2>&1
call "!VPY!" -m pip install -r "app\requirements.txt" --disable-pip-version-check --no-warn-script-location
if errorlevel 1 (
    echo.
    echo   [ERROR] Couldn't install the packages into .venv.
    echo     - Check your internet connection, then run Setup_and_Repair.bat again
    echo     - Install Microsoft Visual C++ Redistributable x64: https://aka.ms/vs/17/release/vc_redist.x64.exe
    echo.
    pause
    exit /b 1
)
copy /y "app\requirements.txt" "!CACHE!\venv_requirements.txt" >nul

if not exist "!SystemRoot!\System32\vcruntime140_1.dll" (
    echo.
    echo   [WARNING] Microsoft Visual C++ Redistributable x64 is missing - text reading ^(OCR^) won't work.
    echo     Download: https://aka.ms/vs/17/release/vc_redist.x64.exe
    echo.
)

REM ---------------------------------------------------------------------------
REM [4/4] Check files and packages
REM ---------------------------------------------------------------------------
<nul set /p "=[4/4] Checking ...... "
call "!VPY!" "app\launcher_check.py" > "!CACHE!\damaged.txt" 2>nul
if errorlevel 3 (
    echo damaged packages - reinstalling fresh
    type "!CACHE!\damaged.txt"
    call "!VPY!" -m pip install -r "app\requirements.txt" --force-reinstall --no-cache-dir --disable-pip-version-check --no-warn-script-location -q
    call "!VPY!" "app\launcher_check.py" > "!CACHE!\damaged.txt" 2>nul
)
if errorlevel 1 (
    echo.
    echo   [ERROR] Still damaged:
    type "!CACHE!\damaged.txt"
    echo     Download the macro again, copy your "data" folder into the new one, and run this again.
    pause
    exit /b 1
)
> "!CACHE!\venv_ok.txt" echo !PY_VER!
echo all good
echo.
echo   Setup finished. Start the macro with Start_Macro.vbs ^(no console window^)
echo   or Debug_Launch.bat ^(keeps a console open for troubleshooting^).
echo.
if /i "%~1"=="--then-start" (
    start "" wscript.exe "!CD!\Start_Macro.vbs"
    exit /b 0
)
set /p "CHOICE=  Start the macro now? (Y/N): "
if /i "!CHOICE!"=="Y" start "" wscript.exe "!CD!\Start_Macro.vbs"
exit /b 0


REM ===========================================================================
:check_python
REM  ok (errorlevel 0) when %1 runs and is Python 3.11 - 3.14: the versions the text reader
REM  (onnxruntime 1.27.0) has builds for. 3.10 is too old for it, 3.15 too new (pip finds nothing).
REM  It must also be the normal Windows Python ("MSC" build): MSYS2 / MinGW / Cygwin ones refuse pip
REM  ("externally-managed-environment") and can't use the Windows packages anyway.
REM  And it must be 64-bit: the text reader has no 32-bit Windows build.
call "%~1" -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 14) and 'MSC v.' in sys.version and sys.maxsize > 2**32 else 1)" >nul 2>&1
exit /b %errorlevel%

:find_python
REM  1. the official "py" launcher, asking for a SUPPORTED version (3.12 first) - not just the newest
for %%v in (3.12 3.13 3.11 3.14) do (
    for /f "delims=" %%P in ('py -%%v -c "import sys; print(sys.executable)" 2^>nul') do (
        call :check_python "%%P" && (set "PY_EXE=%%P" & exit /b 0)
    )
)
REM  2. python on PATH (skipping the Microsoft Store shortcut that only opens the Store)
for /f "delims=" %%P in ('where python 2^>nul') do (
    echo %%P | findstr /i "WindowsApps" >nul || (
        call :check_python "%%P" && (set "PY_EXE=%%P" & exit /b 0)
    )
)
REM  3. the usual install folders
for %%v in (312 313 311 314) do (
    for %%R in ("!LocalAppData!\Programs\Python\Python%%v" "!ProgramFiles!\Python%%v") do (
        if exist "%%~R\python.exe" (
            call :check_python "%%~R\python.exe" && (set "PY_EXE=%%~R\python.exe" & exit /b 0)
        )
    )
)
exit /b 1


:damaged
echo.
echo   [ERROR] Your macro files are damaged - the download or unzip didn't finish properly:
type "!CACHE!\damaged.txt"
echo.
echo     Fix: download the macro again and unzip it again ("Extract All" - let it finish).
echo     Copy your old "data" folder into the new one first: it keeps your settings, routes and pictures.
echo     Tip: unzip it outside OneDrive / synced folders (e.g. C:\Games), and allow it in your antivirus.
echo.
pause
exit /b 1

:no_python
set "OTHER_PY="
for /f "tokens=2 delims= " %%V in ('python --version 2^>nul') do set "OTHER_PY=%%V"
if not defined OTHER_PY for /f "tokens=2 delims= " %%V in ('py --version 2^>nul') do set "OTHER_PY=%%V"
set "OTHER_BITS="
if defined OTHER_PY for /f %%B in ('python -c "import struct; print(struct.calcsize('P')*8)" 2^>nul') do set "OTHER_BITS=%%B"
if defined OTHER_PY (echo Python !OTHER_PY! - not supported) else (echo not found)
echo.
if "!OTHER_BITS!"=="32" (
    echo   [NOTE] You have Python !OTHER_PY! 32-bit, but the macro needs the 64-bit Python 3.11 - 3.14.
    echo       Its text reader, onnxruntime, has no 32-bit version. On python.org pick
    echo       "Windows installer (64-bit)". It installs NEXT TO your current Python.
) else if defined OTHER_PY (
    echo   [NOTE] You have Python !OTHER_PY!, but the macro needs Python 3.11 - 3.14 from python.org.
    echo       Its text reader, onnxruntime, isn't available for other versions, and the Python that
    echo       comes with MSYS2 / Git tools / Cygwin can't install the macro's packages.
    echo       Python 3.12 can be installed NEXT TO it - your current Python stays as it is.
) else (
    echo   [ERROR] Python 3.11 - 3.14 is needed and wasn't found.
)
echo.
set /p "CHOICE=  Download and install Python 3.12 now? (Y/N): "
if /i not "!CHOICE!"=="Y" exit /b 1
set "PY_URL=https://www.python.org/ftp/python/3.12.3/python-3.12.3-amd64.exe"
set "PY_INST=!TEMP!\python_installer_vunvun.exe"
echo.
echo   Downloading Python 3.12 ...
if exist "!PY_INST!" del /f /q "!PY_INST!" >nul 2>&1
curl -L -s -f -o "!PY_INST!" "!PY_URL!" || powershell -NoProfile -Command "Invoke-WebRequest -Uri '!PY_URL!' -OutFile '!PY_INST!'"
if not exist "!PY_INST!" (
    echo   [ERROR] Download failed. Install Python from python.org, then run this again.
    pause
    exit /b 1
)
REM  Only run it if it really is Python's installer: signed by the Python Software Foundation and not
REM  cut off (a broken download or an error page would otherwise be started as the installer)
powershell -NoProfile -Command "$s = Get-AuthenticodeSignature '!PY_INST!'; if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -like '*Python Software Foundation*') { exit 0 } else { exit 1 }" >nul 2>&1
if errorlevel 1 (
    del /f /q "!PY_INST!" >nul 2>&1
    echo   [ERROR] The download is incomplete or isn't the real Python installer - it was deleted.
    echo     Install Python 3.12 (64-bit^) from python.org yourself, then run this again.
    pause
    exit /b 1
)
echo   Installing ... tick "Add Python to PATH" if the installer asks.
start /wait "" "!PY_INST!" /passive PrependPath=1
echo.
echo   Done. Close this window and run the launcher again.
pause
exit /b 0
