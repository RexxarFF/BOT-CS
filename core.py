"""Local state and pure logic; no Discord credentials needed to test."""
from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.commit()

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value):
        with self.db:
            self.db.execute("INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(value, ensure_ascii=False)))

    def delete(self, key: str):
        with self.db:
            self.db.execute("DELETE FROM state WHERE key=?", (key,))

    def scan(self, prefix: str):
        # Prefixes originate in application code, not user input.
        rows = self.db.execute("SELECT key,value FROM state WHERE key LIKE ?", (prefix + "%",)).fetchall()
        return [(key, json.loads(value)) for key, value in rows]

    def close(self):
        self.db.close()


def update_party(party: dict, user_id: int, action: str) -> dict:
    """Validate before mutating; callers serialize writes under a per-message lock."""
    result = {**party, "players": list(party["players"]), "later": list(party["later"])}
    if result.get("closed"):
        raise ValueError("Этот сбор уже закрыт.")
    if action == "close":
        if user_id != result["host"]:
            raise ValueError("Закрыть сбор может только организатор.")
        result["closed"] = True
        return result
    if action not in {"join", "later", "leave"}:
        raise ValueError("Неизвестное действие.")
    if action == "join" and user_id not in result["players"] and len(result["players"]) >= result["slots"]:
        raise ValueError("Пачка уже полная. Можно выбрать «Позже».")
    for key in ("players", "later"):
        result[key] = [uid for uid in result[key] if uid != user_id]
    if action in {"join", "later"}:
        result["players" if action == "join" else "later"].append(user_id)
    return result


def split_teams(ids: list[int]) -> tuple[list[int], list[int]]:
    players = list(dict.fromkeys(ids))
    if len(players) < 2:
        raise ValueError("Для разделения нужны хотя бы два игрока.")
    random.SystemRandom().shuffle(players)
    middle = (len(players) + 1) // 2
    return players[:middle], players[middle:]


def load_blueprint(path: str | Path) -> dict:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    if not 2 <= len(config["name"]) <= 100:
        raise ValueError("Название сервера должно содержать от 2 до 100 символов.")
    role_keys = [r["key"] for r in config["roles"]]
    cat_keys = [c["key"] for c in config["categories"]]
    chan_keys = [ch["key"] for c in config["categories"] for ch in c["channels"]]
    for keys in (role_keys, cat_keys, chan_keys):
        if len(keys) != len(set(keys)):
            raise ValueError("Ключи ролей, категорий и каналов должны быть уникальны в своей группе.")
    for category in config["categories"]:
        for channel in category["channels"]:
            if channel["type"] not in {"text", "voice"}:
                raise ValueError("Неизвестный тип канала.")
    return config
