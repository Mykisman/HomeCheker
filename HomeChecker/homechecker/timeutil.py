"""Робота з часом і форматування для повідомлень українською."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")

MONTHS_GEN = [
    "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
]
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def local(dt: datetime) -> datetime:
    return dt.astimezone(KYIV)


def today_local(now: datetime | None = None) -> date:
    return local(now or now_utc()).date()


def fmt_time(dt: datetime, now: datetime | None = None) -> str:
    """'14:32', або '08.12 14:32', якщо не сьогодні."""
    lt = local(dt)
    if lt.date() == today_local(now):
        return lt.strftime("%H:%M")
    return lt.strftime("%d.%m %H:%M")


def fmt_duration(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    days, rem = divmod(minutes, 24 * 60)
    hours, mins = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} д")
    if hours:
        parts.append(f"{hours} год")
    if mins or not parts:
        parts.append(f"{mins} хв")
    return " ".join(parts)


def fmt_day(d: date) -> str:
    return f"{d.day} {MONTHS_GEN[d.month - 1]} {d.year} ({WEEKDAYS[d.weekday()]})"


def fmt_day_short(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"


def parse_day(text: str, today: date) -> date:
    """Розбирає '2026-12-05', '05.12.2026', '5.12'. Без року: найближча дата в минулому."""
    text = text.strip()
    if "-" in text:
        return date.fromisoformat(text)
    parts = [p for p in text.split(".") if p]
    if len(parts) == 3:
        d, m, y = (int(p) for p in parts)
        if y < 100:
            y += 2000
        return date(y, m, d)
    if len(parts) == 2:
        d, m = (int(p) for p in parts)
        candidate = date(today.year, m, d)
        if candidate > today:
            candidate = date(today.year - 1, m, d)
        return candidate
    raise ValueError(text)
