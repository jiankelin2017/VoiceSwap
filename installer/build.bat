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
rem NOTE: this file MUST stay pure ASCII. cmd.exe reads .bat files by byte
rem   position and counts characters, so a UTF-8 comment gets split mid-line and
rem   the fragments are executed as commands (same trap as scripts/install_menu.py).
rem Copying only *.py would drop two files the runtime really needs:
rem   notify_card.ps1 - the completion toast card script (notify.py looks it up
rem                      in the same directory)
rem   userdict.txt    - the jieba user dictionary; without it proper nouns
rem                      get split into fragments and cannot be searched
copy /y "..\core\*.py" "payload\core\" >nul
copy /y "..\core\*.ps1" "payload\core\" >nul
copy /y "..\core\*.txt" "payload\core\" >nul
copy /y "..\scripts\*.py" "payload\scripts\" >nul
copy /y "..\scripts\*.bat" "payload\scripts\" >nul
rem canary / dbcanary are research tools for reverse engineering Project.db.
rem The product has not shipped them since 1.2.7, so they stay out of the
rem package (the deployed directory does not have them either).
del /q "payload\core\dbcanary.py" 2>nul
del /q "payload\scripts\canary.py" 2>nul
copy /y "..\ui\VoiceSwap.lua" "payload\" >nul
copy /y "..\run.cmd" "payload\" >nul
copy /y "..\vsctl.cmd" "payload\" >nul
if exist "..\config.example.json" copy /y "..\config.example.json" "payload\" >nul
rem count with python: "for /f ... | find /c" hangs when stdin is not a console
"%PY%" -c "import os;print('      files:', sum(len(f) for _,_,f in os.walk('payload')))"
rem ---- payload freshness gate -------------------------------------------
rem The payload dir is rebuilt from source every time, but a missed copy or
rem   a stale artifact can still ship old code. 1.3.1.0 fixed the quoting in
rem   make_vbs() (autostart 800A0401) while the released package still had
rem   the broken panel inside.  Verify before packaging.
"%PY%" check_payload.py
if errorlevel 1 goto fail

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
