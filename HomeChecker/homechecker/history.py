"""Журнал переходів (data/events.csv) та обчислення інтервалів."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .timeutil import KYIV, from_iso, to_iso

UNKNOWN = "unknown"
HEADER = ["timestamp_utc", "status"]


@dataclass
class Segment:
    start: datetime
    end: datetime
    status: str  # online / offline / unknown

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def load_events(path: Path) -> list[tuple[datetime, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        rows = [(from_iso(r["timestamp_utc"]), r["status"]) for r in csv.DictReader(f)]
    rows.sort(key=lambda r: r[0])
    return rows


def append_event(path: Path, when: datetime, status: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(HEADER)
        w.writerow([to_iso(when), status])


def segments(events: list[tuple[datetime, str]], start: datetime, end: datetime) -> list[Segment]:
    """Інтервали стану в [start, end). Час до першої події вважається невідомим."""
    if end <= start:
        return []
    current = UNKNOWN
    result: list[Segment] = []
    cursor = start
    for when, status in events:
        if when <= start:
            current = status
            continue
        if when >= end:
            break
        if status != current:
            result.append(Segment(cursor, when, current))
            cursor, current = when, status
    result.append(Segment(cursor, end, current))
    # склеїти сусідні однакові й прибрати нульові
    merged: list[Segment] = []
    for s in result:
        if s.seconds <= 0:
            continue
        if merged and merged[-1].status == s.status:
            merged[-1].end = s.end
        else:
            merged.append(s)
    return merged


def day_bounds(d: date) -> tuple[datetime, datetime]:
    start = datetime.combine(d, time.min, tzinfo=KYIV)
    end = datetime.combine(d + timedelta(days=1), time.min, tzinfo=KYIV)
    return start, end


def day_segments(events, d: date, now: datetime) -> list[Segment]:
    start, end = day_bounds(d)
    return segments(events, start, min(end, now))


def totals(segs: list[Segment]) -> dict[str, float]:
    t = {"online": 0.0, "offline": 0.0, UNKNOWN: 0.0}
    for s in segs:
        t[s.status] = t.get(s.status, 0.0) + s.seconds
    return t


def write_events(path: Path, events: list[tuple[datetime, str]]) -> None:
    """Перезаписує журнал повністю (через тимчасовий файл, щоб не залишити його обірваним)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for when, status in sorted(events, key=lambda e: e[0]):
            w.writerow([to_iso(when), status])
    tmp.replace(path)
