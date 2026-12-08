@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"
set "PY=%HERE%..\runtime\python.exe"
if not exist "%PY%" set "PY=%HERE%..\runtime\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -X utf8 "%HERE%preview_notify.py"
echo.
pause
