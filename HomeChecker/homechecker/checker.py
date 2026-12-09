"""Перевірка доступності роутера.

GitHub-hosted runners блокують вихідний ICMP, тому ping виконують вузли
check-host.net через їхнє безкоштовне API. Додатково можна перевіряти TCP-порт.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.parse
import urllib.request

API = "https://check-host.net"
USER_AGENT = "HomeChecker/1.0 (+power monitor)"

ONLINE = "online"
OFFLINE = "offline"


class CheckServiceError(Exception):
    """Сервіс перевірки не дав відповіді: про стан роутера нічого не відомо."""


def _get_json(url: str, timeout: float = 15) -> object:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_host_ping(ip: str, nodes: list[str] | None, max_nodes: int = 3, wait: float = 30) -> str:
    """Повертає ONLINE / OFFLINE; кидає CheckServiceError, якщо відповіді немає."""
    params: list[tuple[str, str]] = [("host", ip)]
    if nodes:
        params += [("node", n) for n in nodes]
    else:
        params.append(("max_nodes", str(max_nodes)))
    try:
        started = _get_json(f"{API}/check-ping?{urllib.parse.urlencode(params)}")
    except Exception as e:  # noqa: BLE001
        raise CheckServiceError(f"check-host.net не відповідає: {type(e).__name__}: {e}") from None
    if not isinstance(started, dict) or not started.get("request_id"):
        raise CheckServiceError(f"check-host.net: неочікувана відповідь на запуск перевірки: {str(started)[:200]}")

    request_id = started["request_id"]
    deadline = time.monotonic() + wait
    result: dict = {}
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            data = _get_json(f"{API}/check-result/{urllib.parse.quote(request_id)}")
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict):
            result = data
            if result and all(v is not None for v in result.values()):
                break

    completed = 0
    for node_result in result.values():
        if not isinstance(node_result, list):
            continue  # вузол ще не відповів
        for pings in node_result:
            if not isinstance(pings, list):
                continue  # помилка вузла
            completed += 1
            for ping in pings:
                if isinstance(ping, list) and ping and ping[0] == "OK":
                    return ONLINE
    if completed == 0:
        raise CheckServiceError("check-host.net: жоден вузол не повернув результат ping")
    return OFFLINE


def tcp_check(ip: str, port: int, timeout: float = 5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_router_up(ip: str, tcp_port: int | None = None, nodes: list[str] | None = None,
                 attempts: int = 3, pause: float = 20) -> str:
    """Кілька спроб: ONLINE, якщо вдалася хоч одна; OFFLINE, якщо всі дали чітке 'ні'.

    Якщо жодна спроба не дала чіткої відповіді, кидає CheckServiceError.
    """
    definite_offline = False
    last_error: CheckServiceError | None = None
    for i in range(attempts):
        if i:
            time.sleep(pause)
        if tcp_port and tcp_check(ip, tcp_port):
            return ONLINE
        try:
            if check_host_ping(ip, nodes) == ONLINE:
                return ONLINE
            definite_offline = True
        except CheckServiceError as e:
            last_error = e
    if definite_offline:
        return OFFLINE
    raise last_error or CheckServiceError("невідома помилка перевірки")
