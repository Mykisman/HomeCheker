"""Стан між запусками (data/state.json).

Тут свідомо немає часу останньої перевірки: файл змінюється лише при подіях,
тож коміт у репозиторій робиться тільки тоді, коли щось сталося.
"""
from __future__ import annotations

import json
from pathlib import Path

DEFAULT = {
    "status": None,          # останній відомий стан світла: online / offline
    "since": None,           # ISO UTC: з якого моменту цей стан
    "logged_status": None,   # останній стан, записаний у events.csv (включно з unknown)
    "tg_offset": None,       # offset для getUpdates
    "last_daily_report": None,
    "errors": {},            # тип -> {since, last_notified, message}
}


def load(path: Path) -> dict:
    data = dict(DEFAULT)
    if path.exists() and path.stat().st_size:
        data.update(json.loads(path.read_text(encoding="utf-8")))
    data.setdefault("errors", {})
    return data


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
