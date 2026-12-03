@echo off
chcp 65001 >nul
set "ROOT=%~dp0"
set "PY=%VOICESWAP_PYTHON%"
if not defined PY if exist "%ROOT%runtime\Scripts\python.exe" set "PY=%ROOT%runtime\Scripts\python.exe"
if not defined PY if exist "%ROOT%runtime\python.exe" set "PY=%ROOT%runtime\python.exe"
if not defined PY goto nopy

"%PY%" -X utf8 "%ROOT%scripts\voiceswap.py" %*
echo.
pause
exit /b 0

:nopy
echo Python runtime not found.
echo   Put it at "%ROOT%runtime" or set VOICESWAP_PYTHON to python.exe
pause
exit /b 1
