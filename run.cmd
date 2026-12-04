@echo off
chcp 65001 >nul
set "ROOT=%~dp0"
set "PY=%VOICESWAP_PYTHON%"
if not defined PY if exist "%ROOT%runtime\Scripts\python.exe" set "PY=%ROOT%runtime\Scripts\python.exe"
if not defined PY if exist "%ROOT%runtime\python.exe" set "PY=%ROOT%runtime\python.exe"
if not defined PY goto nopy

rem Entry script: standard install uses scripts\, dev layout uses the s junction.
set "ENTRY=%ROOT%scripts\voiceswap.py"
if not exist "%ENTRY%" set "ENTRY=%ROOT%s\voiceswap.py"
if not exist "%ENTRY%" (
  echo Cannot find voiceswap.py: %ROOT%scripts\voiceswap.py
  pause
  exit /b 1
)

"%PY%" -X utf8 "%ENTRY%" %*
echo.
pause
exit /b 0

:nopy
echo Python runtime not found.
echo   Put it at "%ROOT%runtime" or set VOICESWAP_PYTHON to python.exe
pause
exit /b 1
