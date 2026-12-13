#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  cp .env.example .env
  echo 'Создан .env. Укажи DISCORD_TOKEN и GUILD_ID, затем повтори запуск.'
  exit 0
fi
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
exec .venv/bin/python bot.py
