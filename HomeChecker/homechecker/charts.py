"""Графіки наявності світла та режимів станції (PNG).

Смуга «Світло» — за розеткою (або пінгом роутера в старій схемі).
Смуга «Станція» (лише на ноутбуці з панеллю): пропускає струм з мережі, з мережі із зарядом,
від батареї, очікування. Так видно, коли станція працювала від мережі, а коли світла фактично не було.
"""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from .history import UNKNOWN, day_bounds, day_segments, totals  # noqa: E402
from .timeutil import fmt_day, fmt_day_short, fmt_duration, local  # noqa: E402

# Кольори перевірено на розрізнення при дальтонізмі; заряд — той самий синій із крапками.
COLORS = {
    "online": "#2e9e4f", "offline": "#3d3d3d",
    "grid": "#257de0", "charge": "#257de0", "battery": "#f2a600", "idle": "#c9c9c9",
    UNKNOWN: "#e3e3e3",
}
LABELS = {
    "online": "Світло є", "offline": "Світла немає",
    "grid": "Від мережі", "charge": "Від мережі + заряд", "battery": "Від батареї", "idle": "Очікування",
    UNKNOWN: "Немає даних",
}
HATCH = {UNKNOWN: "///", "charge": "...."}
ORDER = ("online", "offline", "grid", "charge", "battery", "idle", UNKNOWN)
ICON = {"online": "🟢", "offline": "⚫", UNKNOWN: "⚪"}

plt.rcParams["hatch.color"] = "white"
plt.rcParams["hatch.linewidth"] = 1.2


def _hours(dt: datetime, d: date) -> float:
    start, _ = day_bounds(d)
    return (dt - start).total_seconds() / 3600


def _draw_row(ax, segs, d: date, y: float, height: float) -> None:
    for s in segs:
        hatch = HATCH.get(s.status)
        ax.barh(y, _hours(s.end, d) - _hours(s.start, d), left=_hours(s.start, d), height=height,
                color=COLORS.get(s.status, COLORS[UNKNOWN]), hatch=hatch,
                edgecolor="#9a9a9a" if s.status == UNKNOWN else "white", linewidth=0.6)


def _style_axis(ax) -> None:
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 2))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(0, 25, 2)], fontsize=8)
    ax.grid(axis="x", color="#e5e5e5", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)


def _legend(fig, used: set[str]) -> None:
    keys = [k for k in ORDER if k in used]
    handles = [Patch(facecolor=COLORS[k], hatch=HATCH.get(k),
                     edgecolor="#9a9a9a" if k == UNKNOWN else "white", label=LABELS[k]) for k in keys]
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 4), frameon=False, fontsize=9)


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def _summary(t: dict[str, float]) -> str:
    known = t["online"] + t["offline"]
    pct = f" ({t['online'] / known:.0%})" if known else ""
    return f"світло {fmt_duration(t['online'])}{pct}"


def _station_summary(t: dict[str, float]) -> str:
    parts = [f"{LABELS[k].lower()} {fmt_duration(t[k])}" for k in ("grid", "charge", "battery", "idle")
             if t.get(k, 0) >= 60]
    return ", ".join(parts) if parts else "немає даних"


def _cut(caption: str) -> str:
    return caption if len(caption) <= 1024 else caption[:1020] + "…"


def day_chart(events, d: date, now: datetime, station=None) -> tuple[bytes, str]:
    """PNG і підпис зі списком інтервалів. station — зміни режиму станції (або None)."""
    segs = day_segments(events, d, now)
    t = totals(segs)
    ssegs = day_segments(station, d, now) if station is not None else None
    st = totals(ssegs) if ssegs is not None else None
    two = ssegs is not None

    fig, ax = plt.subplots(figsize=(10, 3.2 if two else 2.4))
    fig.subplots_adjust(left=0.1 if two else 0.03, right=0.97, top=0.84 if two else 0.82,
                        bottom=0.3 if two else 0.3)
    light_y = 1 if two else 0
    _draw_row(ax, segs, d, light_y, 0.6)
    used = {s.status for s in segs}
    if two:
        _draw_row(ax, ssegs, d, 0, 0.6)
        used |= {s.status for s in ssegs}
        ax.set_yticks([1, 0])
        ax.set_yticklabels(["Світло", "Станція"], fontsize=9)
        ax.tick_params(axis="y", length=0)
        ax.set_ylim(-0.45, 1.75)
    else:
        ax.set_yticks([])
        ax.set_ylim(-0.4, 0.75)
    _style_axis(ax)
    # підписи моментів зміни світла; близькі підписи рознесено по висоті
    last_x, level = -10.0, 0
    for s in segs[1:]:
        x = _hours(s.start, d)
        level = (level + 1) % 2 if x - last_x < 0.9 else 0
        last_x = x
        ax.text(x, light_y + 0.34 + level * 0.17, local(s.start).strftime("%H:%M"),
                ha="center", va="bottom", fontsize=7, color="#555555")
    title = f"{fmt_day(d)}: {_summary(t)}"
    if st and st.get("battery", 0) >= 60:
        title += f", від батареї {fmt_duration(st['battery'])}"
    fig.suptitle(title, fontsize=12, fontweight="bold")
    _legend(fig, used or {UNKNOWN})

    lines = [f"{fmt_day(d)}", f"Світло: {fmt_duration(t['online'])}, без світла: {fmt_duration(t['offline'])}"]
    if t[UNKNOWN] >= 60:
        lines[-1] += f", немає даних: {fmt_duration(t[UNKNOWN])}"
    if st is not None:
        lines.append(f"Станція: {_station_summary(st)}")
    lines.append("")
    for s in segs:
        lines.append(f"{ICON[s.status]} {local(s.start):%H:%M}–{local(s.end):%H:%M} ({fmt_duration(s.seconds)})")
    if ssegs:
        battery = [s for s in ssegs if s.status == "battery" and s.seconds >= 120]
        if battery:
            lines.append("\n🔋 Від батареї:")
            for s in battery:
                lines.append(f"• {local(s.start):%H:%M}–{local(s.end):%H:%M} ({fmt_duration(s.seconds)})")
    return _png(fig), _cut("\n".join(lines))


def week_chart(events, end_day: date, now: datetime, station=None, days: int = 7) -> tuple[bytes, str]:
    day_list = [end_day - timedelta(days=i) for i in range(days - 1, -1, -1)]
    two = station is not None
    fig, ax = plt.subplots(figsize=(10, (0.8 if two else 0.55) * days + 1.7))
    fig.subplots_adjust(left=0.1, right=0.8 if two else 0.84, top=0.9, bottom=0.14 if two else 0.16)
    used: set[str] = set()
    total_on = total_battery = 0.0
    lines = []
    for row, d in enumerate(day_list):
        y = days - 1 - row
        segs = day_segments(events, d, now)
        used |= {s.status for s in segs}
        t = totals(segs)
        total_on += t["online"]
        no_data = t["online"] + t["offline"] == 0
        label = "немає даних" if no_data else fmt_duration(t["online"])
        if two:
            ssegs = day_segments(station, d, now)
            used |= {s.status for s in ssegs}
            st = totals(ssegs)
            total_battery += st.get("battery", 0)
            _draw_row(ax, segs, d, y + 0.19, 0.34)
            _draw_row(ax, ssegs, d, y - 0.19, 0.34)
            ax.text(24.3, y + 0.19, label, va="center", fontsize=8.5, color="#888888" if no_data else "black")
            bat = st.get("battery", 0)
            if bat >= 60:
                ax.text(24.3, y - 0.19, f"бат. {fmt_duration(bat)}", va="center", fontsize=8.5, color="#555555")
            lines.append(f"{fmt_day_short(d)}: світло {label}"
                         + (f", від батареї {fmt_duration(bat)}" if bat >= 60 else ""))
        else:
            _draw_row(ax, segs, d, y, 0.65)
            ax.text(24.3, y, label, va="center", fontsize=9, color="#888888" if no_data else "black")
            lines.append(f"{fmt_day_short(d)}: {label}")
    _style_axis(ax)
    ax.set_yticks([days - 1 - i for i in range(days)])
    ax.set_yticklabels([fmt_day_short(d) for d in day_list], fontsize=9)
    ax.tick_params(axis="y", length=0)
    ax.set_ylim(-0.6, days - 0.4)
    period = f"{day_list[0]:%d.%m}–{day_list[-1]:%d.%m}"
    title = f"Світло за {period}: всього {fmt_duration(total_on)}"
    if two:
        title += f", від батареї {fmt_duration(total_battery)}"
        ax.text(0, days - 0.35, "у кожному дні: верхня смуга — світло, нижня — станція",
                fontsize=8, color="#777777", va="bottom")
    fig.suptitle(title, fontsize=12, fontweight="bold")
    _legend(fig, used or {UNKNOWN})
    caption = f"Світло за {period}\n" + "\n".join(lines)
    return _png(fig), _cut(caption)
