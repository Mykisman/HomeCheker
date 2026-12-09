"""Графіки наявності світла (PNG)."""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from .history import UNKNOWN, day_bounds, day_segments, totals  # noqa: E402
from .timeutil import fmt_day, fmt_day_short, fmt_duration, local  # noqa: E402

COLORS = {"online": "#2e9e4f", "offline": "#3d3d3d", UNKNOWN: "#d9d9d9"}
LABELS = {"online": "Світло є", "offline": "Світла немає", UNKNOWN: "Немає даних"}
HATCH = {UNKNOWN: "///"}


def _hours(dt: datetime, d: date) -> float:
    start, _ = day_bounds(d)
    return (dt - start).total_seconds() / 3600


def _draw_row(ax, segs, d: date, y: float, height: float) -> None:
    for s in segs:
        ax.barh(y, _hours(s.end, d) - _hours(s.start, d), left=_hours(s.start, d), height=height,
                color=COLORS[s.status], hatch=HATCH.get(s.status), edgecolor="white", linewidth=0.6)


def _style_axis(ax) -> None:
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 2))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(0, 25, 2)], fontsize=8)
    ax.grid(axis="x", color="#e5e5e5", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)


def _legend(fig, used: set[str]) -> None:
    handles = [Patch(facecolor=COLORS[k], hatch=HATCH.get(k), edgecolor="white", label=LABELS[k])
               for k in ("online", "offline", UNKNOWN) if k in used]
    fig.legend(handles=handles, loc="lower center", ncol=len(handles), frameon=False, fontsize=9)


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def _summary(t: dict[str, float]) -> str:
    known = t["online"] + t["offline"]
    pct = f" ({t['online'] / known:.0%})" if known else ""
    return f"світло {fmt_duration(t['online'])}{pct}"


def day_chart(events, d: date, now: datetime) -> tuple[bytes, str]:
    """PNG і підпис зі списком інтервалів."""
    segs = day_segments(events, d, now)
    t = totals(segs)
    fig, ax = plt.subplots(figsize=(10, 2.4))
    fig.subplots_adjust(left=0.03, right=0.97, top=0.82, bottom=0.3)
    _draw_row(ax, segs, d, 0, 0.6)
    _style_axis(ax)
    ax.set_yticks([])
    ax.set_ylim(-0.4, 0.75)
    # підписи моментів переходу; близькі підписи рознесено по висоті
    last_x, level = -10.0, 0
    for s in segs[1:]:
        x = _hours(s.start, d)
        level = (level + 1) % 2 if x - last_x < 0.9 else 0
        last_x = x
        ax.text(x, 0.34 + level * 0.17, local(s.start).strftime("%H:%M"),
                ha="center", va="bottom", fontsize=7, color="#555555")
    fig.suptitle(f"{fmt_day(d)}: {_summary(t)}", fontsize=12, fontweight="bold")
    _legend(fig, {s.status for s in segs} or {UNKNOWN})

    icon = {"online": "🟢", "offline": "⚫", UNKNOWN: "⚪"}
    lines = [f"{fmt_day(d)}", f"Світло: {fmt_duration(t['online'])}, без світла: {fmt_duration(t['offline'])}"]
    if t[UNKNOWN] >= 60:
        lines[-1] += f", немає даних: {fmt_duration(t[UNKNOWN])}"
    lines.append("")
    for s in segs:
        lines.append(f"{icon[s.status]} {local(s.start):%H:%M}–{local(s.end):%H:%M} ({fmt_duration(s.seconds)})")
    caption = "\n".join(lines)
    if len(caption) > 1024:
        caption = caption[:1020] + "…"
    return _png(fig), caption


def week_chart(events, end_day: date, now: datetime, days: int = 7) -> tuple[bytes, str]:
    day_list = [end_day - timedelta(days=i) for i in range(days - 1, -1, -1)]
    fig, ax = plt.subplots(figsize=(10, 0.55 * days + 1.6))
    fig.subplots_adjust(left=0.1, right=0.84, top=0.88, bottom=0.16)
    used: set[str] = set()
    total_on = 0.0
    lines = []
    for row, d in enumerate(day_list):
        y = days - 1 - row
        segs = day_segments(events, d, now)
        used |= {s.status for s in segs}
        t = totals(segs)
        total_on += t["online"]
        _draw_row(ax, segs, d, y, 0.65)
        no_data = t["online"] + t["offline"] == 0
        label = "немає даних" if no_data else fmt_duration(t["online"])
        ax.text(24.3, y, label, va="center", fontsize=9, color="#888888" if no_data else "black")
        lines.append(f"{fmt_day_short(d)}: {label}")
    _style_axis(ax)
    ax.set_yticks([days - 1 - i for i in range(days)])
    ax.set_yticklabels([fmt_day_short(d) for d in day_list], fontsize=9)
    ax.tick_params(axis="y", length=0)
    ax.set_ylim(-0.6, days - 0.4)
    period = f"{day_list[0]:%d.%m}–{day_list[-1]:%d.%m}"
    fig.suptitle(f"Світло за {period}: всього {fmt_duration(total_on)}", fontsize=12, fontweight="bold")
    _legend(fig, used or {UNKNOWN})
    caption = f"Світло за {period}\n" + "\n".join(lines)
    return _png(fig), caption
