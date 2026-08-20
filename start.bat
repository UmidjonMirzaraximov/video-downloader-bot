@echo off
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python topilmadi. Python 3.12 ni o'rnating: https://www.python.org/downloads/
  pause
  exit /b 1
)
if not exist .venv (
  %PY% -m venv .venv
)
call .venv\Scripts\activate.bat
set "NEED_INSTALL=0"
if not exist .venv\.deps_ok (
  set "NEED_INSTALL=1"
) else (
  for /f "delims=" %%A in ('powershell -NoProfile -Command "if ((Get-Item 'requirements.txt').LastWriteTimeUtc -gt (Get-Item '.venv\.deps_ok').LastWriteTimeUtc) { '1' } else { '0' }"') do set "NEED_INSTALL=%%A"
)
if "%NEED_INSTALL%"=="1" (
  echo Kutubxonalar o'rnatilmoqda...
  python -m pip install -U pip
  pip install -r requirements.txt
  if errorlevel 1 (
    echo Kutubxonalar o'rnatilmadi.
    pause
    exit /b 1
  )
  type nul > .venv\.deps_ok
) else (
  echo Kutubxonalar tayyor, bot ishga tushirilmoqda...
)
python bot.py
pause
