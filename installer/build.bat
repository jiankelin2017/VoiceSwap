@echo off
setlocal
cd /d "%~dp0"

set "PY=%VOICESWAP_PYTHON%"
if not defined PY set "PY=python"
set "PF86=%ProgramFiles(x86)%"
set "PF=%ProgramFiles%"
set "ISCC="
if exist "%PF86%\Inno Setup 6\ISCC.exe" set "ISCC=%PF86%\Inno Setup 6\ISCC.exe"
if exist "%PF%\Inno Setup 6\ISCC.exe" set "ISCC=%PF%\Inno Setup 6\ISCC.exe"

echo [1/4] build payload
if exist payload rmdir /s /q payload
mkdir payload\core
mkdir payload\scripts
copy /y "..\core\*.py" "payload\core\" >nul
copy /y "..\scripts\*.py" "payload\scripts\" >nul
copy /y "..\ui\VoiceSwap.lua" "payload\" >nul
copy /y "..\run.cmd" "payload\" >nul
if exist "..\config.example.json" copy /y "..\config.example.json" "payload\" >nul

echo [2/4] zip package
"%PY%" -X utf8 make_zip.py
if errorlevel 1 goto fail

echo [3/4] PyInstaller exe
"%PY%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 goto noexe
"%PY%" -m PyInstaller --noconfirm --clean --onefile --name "VoiceSwapSetupCore" --add-data "payload;payload" install.py
if errorlevel 1 goto fail
echo     dist\VoiceSwapSetupCore.exe
goto inno

:noexe
echo     PyInstaller not installed, skip exe

:inno
echo [4/4] Inno Setup installer
if not exist "dist\VoiceSwapSetupCore.exe" goto done
if not defined ISCC goto noinno
"%ISCC%" VoiceSwap.iss
if errorlevel 1 goto fail
echo     installer built
goto done

:noinno
echo     Inno Setup 6 not installed, skip

:done
echo.
echo Done. dist:
dir /b dist
exit /b 0

:fail
echo.
echo BUILD FAILED
exit /b 1
