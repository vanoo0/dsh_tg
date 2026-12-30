@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=
py -3 -c "" >nul 2>nul && set "PY=py -3"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY python -c "" >nul 2>nul && set "PY=python"
if not defined PY echo Python 3 is not installed
if defined PY %PY% dsh_tg.py
if not defined DSH_TG_TRAY pause
