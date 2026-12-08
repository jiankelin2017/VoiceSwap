@echo off
chcp 65001 >nul
title VoiceSwap Setup
cd /d "%~dp0"
set "PY=%VOICESWAP_PYTHON%"
if not defined PY if exist "%~dp0..\runtime\Scripts\python.exe" set "PY=%~dp0..\runtime\Scripts\python.exe"
if not defined PY if exist "%~dp0runtime\Scripts\python.exe" set "PY=%~dp0runtime\Scripts\python.exe"
if not defined PY set "PY=python"

"%PY%" -X utf8 "%~dp0install.py" %*
echo.
pause
