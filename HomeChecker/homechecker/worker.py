"""Клієнт API Cloudflare Worker (див. worker/worker.js).

Worker приймає повідомлення Telegram і відповідає одразу, а GitHub Actions
після кожної перевірки надсилає йому «знімок»: стан світла і свіжі графіки.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

USER_AGENT = "HomeChecker/1.0 (+power monitor)"


class WorkerError(Exception):
    pass


def _multipart(fields: list[tuple[str, str]], files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    for name, data in files:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"chart.png\"\r\n"
            f"Content-Type: image/png\r\n\r\n".encode("utf-8") + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class WorkerClient:
    def __init__(self, url: str, secret: str):
        self.url = url.rstrip("/")
        self.secret = secret

    def _post(self, path: str, data: bytes, content_type: str, timeout: float = 60) -> dict:
        req = urllib.request.Request(f"{self.url}{path}", data=data, headers={
            "Content-Type": content_type,
            "Authorization": f"Bearer {self.secret}",
            "User-Agent": USER_AGENT,
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise WorkerError(f"{path}: HTTP {e.code}: {body}") from None
        except Exception as e:  # noqa: BLE001
            raise WorkerError(f"{path}: {type(e).__name__}: {e}") from None
        if not payload.get("ok"):
            raise WorkerError(f"{path}: {payload.get('error') or payload}")
        return payload

    def snapshot(self, snap: dict, charts: dict[str, tuple[bytes, str]],
                 subscribers: dict | None = None) -> list[str]:
        """Надсилає стан і графіки. Повертає дні (YYYY-MM-DD), графіки яких замовили користувачі."""
        fields = [("snapshot", json.dumps(snap, ensure_ascii=False))]
        fields += [(f"caption:{key}", caption) for key, (_, caption) in charts.items()]
        if subscribers:
            fields.append(("subscribers", json.dumps(subscribers, ensure_ascii=False)))
        files = [(f"chart:{key}", png) for key, (png, _) in charts.items()]
        data, ctype = _multipart(fields, files)
        return list(self._post("/api/snapshot", data, ctype).get("requests") or [])

    def chart(self, day: str, png: bytes, caption: str) -> None:
        data, ctype = _multipart([("day", day), ("caption", caption)], [("png", png)])
        self._post("/api/chart", data, ctype)

    def broadcast(self, text: str | None = None, chart: str | None = None, caption: str | None = None,
                  skip_owner: bool = False) -> bool:
        """Розсилка власнику й підписникам. Повертає, чи отримав повідомлення власник."""
        body = {"text": text, "chart": chart, "caption": caption, "skip_owner": skip_owner}
        payload = self._post("/api/broadcast", json.dumps(body, ensure_ascii=False).encode("utf-8"),
                             "application/json")
        return bool(payload.get("owner_ok"))
