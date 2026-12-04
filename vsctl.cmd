@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
if exist "%~dp0runtime\Scripts\python.exe" set "PY=%~dp0runtime\Scripts\python.exe"
if not defined PY if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY if defined VOICESWAP_PYTHON set "PY=%VOICESWAP_PYTHON%"
if not defined PY (
  echo Cannot find Python runtime: %~dp0runtime\python.exe
  exit /b 1
)
"%PY%" -X utf8 "%~dp0s\vsctl.py" %*
