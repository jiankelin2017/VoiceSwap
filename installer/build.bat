@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---- find python for packaging -------------------------------------------
rem Python 3.12 required: PyInstaller bundles stdlib silently, a wrong build
rem only fails at runtime on the user machine.
set "PY="
py -3.12 -c "import tkinter" >nul 2>&1
if not errorlevel 1 for /f "delims=" %%P in ('py -3.12 -c "import sys;print(sys.executable)"') do set "PY=%%P"
if not defined PY goto nopy

rem ---- find Inno Setup 6 ---------------------------------------------------
rem Per-user install puts ISCC under %LOCALAPPDATA%\Programs.
set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" goto noiscc

echo ============================================
echo  VoiceSwap installer build
echo  PY   = %PY%
echo  ISCC = %ISCC%
echo ============================================
echo.

echo [1/4] payload
if exist payload rmdir /s /q payload
mkdir payload\core
mkdir payload\scripts
copy /y "..\core\*.py" "payload\core\" >nul
copy /y "..\scripts\*.py" "payload\scripts\" >nul
copy /y "..\ui\VoiceSwap.lua" "payload\" >nul
copy /y "..\run.cmd" "payload\" >nul
copy /y "..\vsctl.cmd" "payload\" >nul
if exist "..\config.example.json" copy /y "..\config.example.json" "payload\" >nul
rem count with python: "for /f ... | find /c" hangs when stdin is not a console
"%PY%" -c "import os;print('      files:', sum(len(f) for _,_,f in os.walk('payload')))"

echo [2/4] zip package
"%PY%" -X utf8 make_zip.py
if errorlevel 1 goto fail

echo [3/4] PyInstaller onefile core
if exist build rmdir /s /q build
if exist "dist\VoiceSwapSetupCore.exe" del /q "dist\VoiceSwapSetupCore.exe"
"%PY%" -m PyInstaller --noconfirm --clean --onefile --console --name "VoiceSwapSetupCore" --add-data "payload;payload" --distpath dist --workpath build install.py
if errorlevel 1 goto fail
if not exist "dist\VoiceSwapSetupCore.exe" goto nocore
for %%F in ("dist\VoiceSwapSetupCore.exe") do echo       %%~nxF  %%~zF bytes

echo [4/4] Inno Setup compile
"%ISCC%" VoiceSwap.iss
if errorlevel 1 goto fail

echo.
echo BUILD OK
dir /b dist\*.exe
exit /b 0

:nopy
echo [ERROR] Python 3.12 with tkinter not found (py -3.12 unusable)
pause
exit /b 1

:noiscc
echo [ERROR] Inno Setup 6 ISCC.exe not found
echo         https://jrsoftware.org/isdl.php
pause
exit /b 1

:nocore
echo [ERROR] dist\VoiceSwapSetupCore.exe not produced
pause
exit /b 1

:fail
echo.
echo BUILD FAILED
pause
exit /b 1
