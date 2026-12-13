@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .env (
  copy .env.example .env >nul
  echo Создан .env. Укажи DISCORD_TOKEN и GUILD_ID, затем запусти start.bat снова.
  notepad .env
  pause
  exit /b 0
)
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv
  if errorlevel 1 (
    echo Установи Python 3.11 или новее с python.org, затем повтори запуск.
    pause
    exit /b 1
  )
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  pause
  exit /b 1
)
.venv\Scripts\python.exe bot.py
pause
