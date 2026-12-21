"""Мінімальний клієнт Telegram Bot API на стандартній бібліотеці."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid


class TelegramError(Exception):
    def __init__(self, text: str, code: int | None = None):
        super().__init__(text)
        self.code = code

    @property
    def recipient_gone(self) -> bool:
        """Користувач заблокував бота, видалив акаунт або бота вилучили з групи."""
        return self.code == 403 or (self.code == 400 and "chat not found" in str(self).lower())


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)

    def _call(self, method: str, data: bytes, content_type: str, timeout: float = 30) -> object:
        url = f"{os.environ.get('TELEGRAM_API', 'https://api.telegram.org')}/bot{self.token}/{method}"
        req = urllib.request.Request(url, data=data, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise TelegramError(f"{method}: HTTP {e.code}: {body}", e.code) from None
        except Exception as e:  # noqa: BLE001
            raise TelegramError(f"{method}: {type(e).__name__}: {e}") from None
        if not payload.get("ok"):
            raise TelegramError(f"{method}: {payload.get('description')}", payload.get("error_code"))
        return payload.get("result")

    def _json(self, method: str, params: dict) -> object:
        return self._call(method, json.dumps(params).encode("utf-8"), "application/json")

    def send_message(self, text: str, chat_id: str | None = None, reply_markup: dict | None = None) -> None:
        params = {
            "chat_id": chat_id or self.chat_id,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        self._json("sendMessage", params)

    def send_photo(self, png: bytes, caption: str = "", chat_id: str | None = None,
                   reply_markup: dict | None = None) -> None:
        boundary = uuid.uuid4().hex
        parts = []
        fields = [("chat_id", chat_id or self.chat_id), ("caption", caption[:1024])]
        if reply_markup:
            fields.append(("reply_markup", json.dumps(reply_markup, ensure_ascii=False)))
        for name, value in fields:
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
            )
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"chart.png\"\r\n"
            f"Content-Type: image/png\r\n\r\n".encode("utf-8") + png + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        self._call("sendPhoto", b"".join(parts), f"multipart/form-data; boundary={boundary}", timeout=60)

    def get_updates(self, offset: int | None) -> list[dict]:
        params: dict = {"timeout": 0, "allowed_updates": ["message"]}
        if offset:
            params["offset"] = offset
        result = self._json("getUpdates", params)
        return result if isinstance(result, list) else []

    def get_me(self) -> dict:
        result = self._json("getMe", {})
        return result if isinstance(result, dict) else {}

    def set_my_commands(self, commands: list[tuple[str, str]], scope: dict | None = None) -> None:
        params: dict = {"commands": [{"command": c, "description": d} for c, d in commands]}
        if scope:
            params["scope"] = scope
        self._json("setMyCommands", params)
