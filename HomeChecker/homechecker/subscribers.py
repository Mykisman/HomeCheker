"""Підписники бота, збережені в state.json у зашифрованому вигляді.

Репозиторій публічний, тому chat_id та імена підписників не можна зберігати
відкрито. Ключ шифрування виводиться з токена бота (він і так секретний).
Шифротекст переписується лише тоді, коли список змінився: Fernet щоразу дає
інший шифротекст, і без цього кожен запуск робив би новий коміт.
"""
from __future__ import annotations

import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken

STATE_KEY = "subscribers_enc"


class SubscribersDecryptError(Exception):
    """Список є, але розшифрувати його не вдалося (найімовірніше, змінено токен бота)."""


def _fernet(token: str) -> Fernet:
    digest = hashlib.sha256(b"homechecker-subscribers:" + token.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class Subscribers:
    def __init__(self, token: str, state: dict):
        self._fernet = _fernet(token)
        self._state = state
        self.dirty = False
        self.items: dict[str, dict] = {}   # chat_id -> {"name": str, "since": iso}
        blob = state.get(STATE_KEY)
        if blob:
            try:
                self.items = json.loads(self._fernet.decrypt(blob.encode("ascii")))
            except (InvalidToken, ValueError) as e:
                raise SubscribersDecryptError(type(e).__name__) from None

    def __contains__(self, chat_id: str) -> bool:
        return chat_id in self.items

    def __len__(self) -> int:
        return len(self.items)

    def ids(self) -> list[str]:
        return list(self.items)

    def sorted(self) -> list[tuple[str, dict]]:
        return sorted(self.items.items(), key=lambda kv: kv[1].get("since", ""))

    def add(self, chat_id: str, name: str, since: str) -> None:
        self.items[chat_id] = {"name": name, "since": since}
        self.dirty = True

    def remove(self, chat_id: str) -> dict | None:
        item = self.items.pop(chat_id, None)
        if item is not None:
            self.dirty = True
        return item

    def save(self) -> None:
        """Записує зашифрований список у state, якщо він змінився."""
        if not self.dirty:
            return
        if self.items:
            raw = json.dumps(self.items, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self._state[STATE_KEY] = self._fernet.encrypt(raw).decode("ascii")
        else:
            self._state.pop(STATE_KEY, None)
        self.dirty = False
