"""Світло й стан станції з панелі TSUN Manager на домашньому ноутбуці.

Панель знає про світло точно: за розумною розеткою, що стоїть між мережею та станцією
(роутер живиться від станції, тому пінг роутера показує лише, чи є інтернет).
Запити йдуть на http://127.0.0.1:8090; панель лише читає станцію й розетку.
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .checker import OFFLINE, ONLINE, CheckServiceError
from .history import UNKNOWN
from .timeutil import fmt_day_short, local

USER_AGENT = "HomeChecker/1.0 (+power monitor)"
FRESH = timedelta(minutes=2)   # дані старші за це вважаємо застарілими
FLOW_W = 25

# Режими станції на графіках (смуга «Станція» під смугою «Світло»).
GRID, CHARGE, BATTERY, IDLE = "grid", "charge", "battery", "idle"
STATION_MODES = (GRID, CHARGE, BATTERY, IDLE)


@dataclass
class PanelReading:
    status: str                       # ONLINE / OFFLINE
    changed_at: datetime | None       # коли розетка помітила останню зміну (UTC)
    station_text: str | None          # блок для /status: режим, заряд, навантаження
    issues: dict[str, dict] = field(default_factory=dict)   # code -> {title, level, detail}
    battery_line: str | None = None   # один рядок про заряд для сповіщень про світло
    station_mode: str = UNKNOWN       # grid / charge / battery / idle / unknown — для графіків
    texts: dict[str, str] = field(default_factory=dict)     # station / grid / journal — для команд


# ---------- форматування ----------

def num(v: float, digits: int = 0) -> str:
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def duration(minutes: float) -> str:
    m = int(round(minutes))
    if m < 60:
        return f"{m} хв"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} год {m} хв" if m else f"{h} год"
    d, h = divmod(h, 24)
    return f"{d} д {h} год"


def _ts(ms) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _hm(dt: datetime) -> str:
    return local(dt).strftime("%H:%M")


def _when(dt: datetime, now: datetime) -> str:
    """«14:02» сьогодні або «20.12 14:02» раніше."""
    return _hm(dt) if local(dt).date() == local(now).date() else f"{local(dt):%d.%m %H:%M}"


def _fresh(data: dict, now: datetime) -> bool:
    updated = _ts(data.get("updatedAt"))
    return bool(data.get("online") and updated and now - updated < FRESH)


def _socket_fresh(data: dict, now: datetime) -> dict | None:
    sock = data.get("socket") or {}
    seen = _ts(sock.get("seenAt"))
    return sock if seen and now - seen < FRESH and sock.get("voltage") else None


# ---------- рядки ----------

def mode_line(data: dict) -> str | None:
    mode = data.get("mode") or {}
    if not mode.get("title"):
        return None
    icon = {"critical": "⛔", "warning": "⚠️"}.get(mode.get("tone"), "⚙️")
    return f"{icon} Режим: {mode['title'].lower()}" + (f". {mode['detail']}" if mode.get("detail") else "")


def battery_line(data: dict) -> str | None:
    """«🔋 Заряд 60%, віддає 620 Вт, вистачить ≈ 5 год 20 хв (до 10%)» — або None, якщо станція мовчить."""
    e = data.get("energy") or {}
    if not data.get("online") or e.get("soc") is None:
        return None
    soc = e["soc"]
    battery = e.get("battery") or 0
    control = data.get("control") or {}
    left = data.get("minutesLeft")
    if battery <= -FLOW_W:
        tail = f", вистачить ≈ {duration(left)}" if left else ""
        if left and control.get("minSoc") is not None:
            tail += f" (до {control['minSoc']}%)"
        return f"🔋 Заряд {soc}%, віддає {num(-battery)} Вт{tail}"
    if battery >= FLOW_W:
        tail = f", до {control['maxSoc']}% ≈ {duration(left)}" if left and control.get("maxSoc") else ""
        return f"🔋 Заряд {soc}%, заряджається {num(battery)} Вт{tail}"
    return f"🔋 Заряд {soc}%, батарея у спокої"


def mode_from_power(battery, grid) -> str:
    """Режим за потужностями (для похвилинної історії панелі)."""
    if battery is None and grid is None:
        return UNKNOWN
    battery, grid = battery or 0, grid or 0
    if battery <= -FLOW_W:
        return BATTERY
    if grid >= FLOW_W:
        return CHARGE if battery >= FLOW_W else GRID
    return IDLE


def station_mode(data: dict, now: datetime) -> str:
    """Режим для графіка: від мережі (пропускає струм), від мережі із зарядом, від батареї, очікування."""
    if not _fresh(data, now):
        return UNKNOWN
    mode = data.get("mode") or {}
    key, title = mode.get("key"), mode.get("title")
    if key == "bypass-charging":
        return CHARGE
    if title == "Від мережі":
        return GRID
    if title in ("Від батареї", "Живить квартиру"):
        return BATTERY
    if title:
        return IDLE
    e = data.get("energy") or {}
    return mode_from_power(e.get("battery"), e.get("grid"))


def issue_lines(data: dict) -> list[str]:
    out = []
    for issue in data.get("issues") or []:
        if issue.get("code") == "outage":
            continue   # відключення вже в першому рядку статусу
        icon = "⛔" if issue.get("level") == "critical" else "⚠️"
        out.append(f"{icon} Триває: {issue.get('title')}")
    return out


def stale_line(data: dict, now: datetime) -> str | None:
    updated = _ts(data.get("updatedAt"))
    if updated and now - updated > FRESH:
        return f"(дані станції застарілі: востаннє о {_hm(updated)})"
    return None


# ---------- тексти команд ----------

def device_load(e: dict) -> float | None:
    """Споживання всіх приладів. backup — лише один вихід станції: запасний варіант для старої версії панелі."""
    return e["load"] if e.get("load") is not None else e.get("backup")


def station_text(data: dict, now: datetime) -> str:
    """Блок для /status: режим, заряд, навантаження розетки й станції."""
    if not data.get("online"):
        return "🔋 Станція: панель вдома не має з нею зв'язку."
    lines = [x for x in (mode_line(data), battery_line(data)) if x]
    e = data.get("energy") or {}
    sock = _socket_fresh(data, now)
    if sock:
        lines.append(f"🔌 Розетка: {num(sock.get('power') or 0)} Вт, {num(sock['voltage'], 1)} В")
    if (load := device_load(e)) is not None:
        lines.append(f"🏠 Прилади від станції: {num(load)} Вт")
    lines += issue_lines(data)
    if s := stale_line(data, now):
        lines.append(s)
    return "\n".join(lines)


def station_details(data: dict, now: datetime) -> str:
    """/station: усе про станцію, що показує панель."""
    if not data.get("online"):
        return "🔋 Станція\nПанель вдома не має зв'язку зі станцією."
    e = data.get("energy") or {}
    c = data.get("control") or {}
    lines = ["🔋 Станція"]
    if m := mode_line(data):
        lines.append(m)
    lines.append("")
    if e.get("soc") is not None:
        limits = (f" (межі {c['minSoc']}–{c['maxSoc']}%)"
                  if c.get("minSoc") is not None and c.get("maxSoc") is not None else "")
        lines.append(f"Заряд: {e['soc']}%{limits}")
    battery = e.get("battery") or 0
    left = data.get("minutesLeft")
    if battery >= FLOW_W:
        lines.append(f"Батарея: заряджається {num(battery)} Вт"
                     + (f", до {c.get('maxSoc')}% ≈ {duration(left)}" if left else ""))
    elif battery <= -FLOW_W:
        lines.append(f"Батарея: віддає {num(-battery)} Вт"
                     + (f", вистачить ≈ {duration(left)} (до {c.get('minSoc')}%)" if left else ""))
    else:
        lines.append("Батарея: у спокої")
    grid = e.get("grid")
    if grid is not None:
        lines.append(f"З мережі: {num(grid)} Вт" if grid >= 0 else f"Віддає в мережу квартири: {num(-grid)} Вт")
    if (load := device_load(e)) is not None:
        lines.append(f"Прилади: {num(load)} Вт")
    if e.get("pv"):
        lines.append(f"Сонячні панелі: {num(e['pv'])} Вт")
    if e.get("storageOn") is False:
        lines.append("⚠️ Блок батареї вимкнено")
    if c:
        if c.get("from") and c.get("setpoint"):
            kind = "заряд" if c["setpoint"] > 0 else "розряд"
            lines.append(f"Розклад: {kind} {num(abs(c['setpoint']))} Вт, {c['from']}–{c['to']}")
        else:
            lines.append("Розклад: немає активного")
    lines += issue_lines(data)
    updated = _ts(data.get("updatedAt"))
    if updated:
        lines.append(f"\n🕒 Дані на {_hm(updated)}" + (" (застарілі)" if now - updated > FRESH else ""))
    return "\n".join(lines)


def grid_text(data: dict, now: datetime) -> str:
    """/grid: мережа за розумною розеткою та останні відключення."""
    lines = ["🔌 Мережа (розумна розетка перед станцією)"]
    since = data.get("gridSince") or {}
    since_at = _ts(since.get("t"))
    grid = data.get("grid")
    if grid in ("on", "off"):
        state = "💡 Світло є" if grid == "on" else "🔌 Світла немає"
        lines.append(state + (f" з {_when(since_at, now)}" if since_at and since.get("grid") == grid else ""))
    else:
        lines.append("Стан світла невідомий")
    sock = data.get("socket") or {}
    seen = _ts(sock.get("seenAt"))
    if _socket_fresh(data, now):
        lines.append("")
        v = sock["voltage"]
        warn = " ⚠️ знижена" if v < 207 else (" ⚠️ підвищена" if v > 240 else "")
        lines.append(f"Напруга: {num(v, 1)} В{warn}")
        if sock.get("current") is not None:
            lines.append(f"Струм: {num(sock['current'], 2)} А")
        if sock.get("power") is not None:
            lines.append(f"Потужність: {num(sock['power'])} Вт")
        if sock.get("powerFactor") is not None:
            lines.append(f"Коефіцієнт потужності: {num(sock['powerFactor'], 2)}")
        if sock.get("frequency") is not None:
            lines.append(f"Частота: {num(sock['frequency'], 1)} Гц")
        if data.get("socketToday") is not None:
            lines.append(f"Сьогодні спожито: {num(data['socketToday'], 2)} кВт·год")
        if sock.get("energyKwh") is not None:
            lines.append(f"Лічильник розетки: {num(sock['energyKwh'], 2)} кВт·год")
        if sock.get("relay") is not None:
            lines.append("Живлення станції: " + ("увімкнено" if sock["relay"] else "⛔ вимкнено розеткою"))
    elif seen:
        lines.append(f"\nРозетка не відповідає з {_when(seen, now)}")
    outages = data.get("outages") or []
    if outages:
        lines.append("\nОстанні відключення:")
        for o in outages[:5]:
            start, end = _ts(o.get("start")), _ts(o.get("end"))
            if not start:
                continue
            if end:
                lines.append(f"• {_when(start, now)}–{_hm(end)} ({duration((end - start).total_seconds() / 60)})")
            else:
                lines.append(f"• з {_when(start, now)}, триває ({duration((now - start).total_seconds() / 60)})")
    return "\n".join(lines)


def journal_text(data: dict, events: list[dict] | None, now: datetime) -> str:
    """/journal: аварії, що тривають, і завершені за сьогодні."""
    lines = ["⚠️ Журнал аварій"]
    active = data.get("issues") or []
    if active:
        lines.append("\nТриває зараз:")
        for i in active:
            start = _ts(i.get("start"))
            icon = "⛔" if i.get("level") == "critical" else "⚠️"
            detail = f" ({i['detail']})" if i.get("detail") else ""
            lines.append(f"{icon} {i.get('title')}{detail}" + (f", з {_when(start, now)}" if start else ""))
    else:
        lines.append("\nЗараз усе гаразд.")
    if events is None:
        lines.append("\nЖурнал за сьогодні недоступний.")
        return "\n".join(lines)
    done = [e for e in events if e.get("end")]
    if not done:
        lines.append("\nСьогодні завершених подій не було.")
    else:
        lines.append(f"\nСьогодні ({fmt_day_short(local(now).date())}) завершено: {len(done)}")
        for e in sorted(done, key=lambda e: e["start"], reverse=True)[:15]:
            icon = "⛔" if e.get("level") == "critical" else "•"
            lines.append(f"{icon} {_hm(_ts(e['start']))}–{_hm(_ts(e['end']))} {e.get('title')}")
        if len(done) > 15:
            lines.append(f"… і ще {len(done) - 15}")
    lines.append("\nОписи й поради — у журналі на панелі вдома.")
    return "\n".join(lines)


# ---------- читання ----------

def parse(data: dict, now: datetime, events: list[dict] | None = None) -> PanelReading:
    grid = data.get("grid")
    if grid not in ("on", "off"):
        raise CheckServiceError("Панель ще не знає, чи є світло: розетка не відповідає, а станція не бере енергії з мережі.")
    status = ONLINE if grid == "on" else OFFLINE
    since = data.get("gridSince") or {}
    changed_at = _ts(since.get("t")) if since.get("grid") == grid else None
    issues = {
        i["code"]: {"title": i.get("title", i["code"]), "level": i.get("level", "warning"), "detail": i.get("detail")}
        for i in data.get("issues") or [] if i.get("code")
    }
    texts = {
        "station": station_details(data, now),
        "grid": grid_text(data, now),
        "journal": journal_text(data, events, now),
    }
    return PanelReading(status, changed_at, station_text(data, now), issues, battery_line(data),
                        station_mode(data, now), texts)


def _get(url: str, path: str, timeout: float):
    req = urllib.request.Request(f"{url.rstrip('/')}{path}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def read(url: str, now: datetime, timeout: float = 10) -> PanelReading:
    try:
        data = _get(url, "/api/state", timeout)
    except Exception as e:  # noqa: BLE001
        raise CheckServiceError(f"Панель TSUN не відповідає: {type(e).__name__}: {e}") from None
    day_start = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        events = _get(url, f"/api/events?from={int(day_start.timestamp() * 1000)}", timeout).get("events", [])
    except Exception:  # noqa: BLE001
        events = None   # журнал — не головне: світло й станцію все одно показуємо
    return parse(data, now, events)


def history(url: str, timeout: float = 30) -> tuple[list[tuple[datetime, str]], list[tuple[datetime, str]]]:
    """Історія з панелі для першого запуску: зміни світла за розеткою та режими станції за тиждень."""
    data = _get(url, "/api/bot-history", timeout)
    light = [(_ts(e["t"]), ONLINE if e["grid"] == "on" else OFFLINE)
             for e in data.get("grid", []) if _ts(e.get("t"))]
    cols = data.get("columns", ["t", "soc", "battery", "grid"])
    ti, si, bi, gi = (cols.index(k) for k in ("t", "soc", "battery", "grid"))
    station: list[tuple[datetime, str]] = []
    last_t = None
    for row in data.get("rows", []):
        t = _ts(row[ti])
        if not t:
            continue
        if last_t and t - last_t > timedelta(minutes=3):
            station.append((last_t + timedelta(minutes=1), UNKNOWN))   # панель або станція мовчала
        mode = UNKNOWN if row[si] is None else mode_from_power(row[bi], row[gi])
        if not station or station[-1][1] != mode:
            station.append((t, mode))
        last_t = t
    return light, station
