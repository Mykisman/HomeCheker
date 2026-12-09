"""Один запуск моніторингу: перевірка → сповіщення → команди бота → щоденний звіт.

Запускається з GitHub Actions кожні ~5 хв: python -m homechecker.main
"""
from __future__ import annotations

import os
import sys
import traceback
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from . import charts, checker, history
from . import state as state_mod
from .checker import ONLINE, CheckServiceError
from .history import UNKNOWN
from .telegram import Telegram, TelegramError
from .timeutil import (fmt_duration, fmt_time, from_iso, local, now_utc, parse_day, to_iso,
                       today_local)

UNKNOWN_AFTER = timedelta(minutes=15)   # через скільки збою перевірки позначати "немає даних"
REMIND_EVERY = timedelta(hours=6)       # як часто нагадувати про незниклу помилку

HELP = (
    "Я стежу, чи є вдома світло, і пишу, коли воно зникає та з'являється.\n\n"
    "Команди:\n"
    "/status: чи є світло зараз\n"
    "/today: графік за сьогодні\n"
    "/yesterday: графік за вчора\n"
    "/day 05.12: графік за вказаний день (також 2026-12-05)\n"
    "/week: графік за останні 7 днів\n\n"
    "Я перевіряю повідомлення раз на 5–15 хв, тому відповідь приходить не одразу."
)


@dataclass
class Config:
    router_ip: str
    token: str
    chat_id: str
    tcp_port: int | None
    nodes: list[str] | None
    data_dir: Path
    daily_hour: int | None

    @classmethod
    def from_env(cls) -> "Config":
        missing = [k for k in ("ROUTER_IP", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(k)]
        if missing:
            print(f"Не задано змінні середовища: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        port = os.environ.get("ROUTER_TCP_PORT", "").strip()
        nodes = [n.strip() for n in os.environ.get("CHECK_NODES", "").split(",") if n.strip()]
        hour = os.environ.get("DAILY_REPORT_HOUR", "").strip().lower() or "23"
        return cls(
            router_ip=os.environ["ROUTER_IP"].strip(),
            token=os.environ["TELEGRAM_BOT_TOKEN"].strip(),
            chat_id=os.environ["TELEGRAM_CHAT_ID"].strip(),
            tcp_port=int(port) if port else None,
            nodes=nodes or None,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            daily_hour=None if hour in ("off", "-1") else int(hour),
        )


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tg = Telegram(cfg.token, cfg.chat_id)
        self.state_path = cfg.data_dir / "state.json"
        self.events_path = cfg.data_dir / "events.csv"
        self.state = state_mod.load(self.state_path)
        self.now = now_utc()
        self.failed_kinds: set[str] = set()

    # ---------- службове ----------

    def clean(self, text: str) -> str:
        """Прибирає IP роутера й токен бота з тексту (логи репозиторію публічні)."""
        for secret in (self.cfg.token, self.cfg.router_ip):
            if secret:
                text = text.replace(secret, "***")
        return text

    def log(self, text: str) -> None:
        print(self.clean(text), flush=True)

    def send(self, text: str) -> bool:
        try:
            self.tg.send_message(text)
            return True
        except TelegramError as e:
            self.log(f"Не вдалося надіслати повідомлення: {e}")
            return False

    def notify_important(self, text: str) -> None:
        """Сповіщення про світло: якщо Telegram недоступний, повторимо наступного запуску."""
        if not self.send(text):
            self.state.setdefault("pending", []).append(text)
            self.fail("telegram", "Не вдається надіслати повідомлення в Telegram", "sendMessage не спрацював")

    def flush_pending(self) -> None:
        pending = self.state.get("pending") or []
        while pending:
            if not self.send(pending[0] + "\n\n(повідомлення затримане через збій Telegram)"):
                return
            pending.pop(0)
        self.state.pop("pending", None)

    # ---------- помилки з антиспамом ----------

    def fail(self, kind: str, title: str, detail: str) -> None:
        self.failed_kinds.add(kind)
        detail = self.clean(detail)[:500]
        self.log(f"[ПОМИЛКА] {kind}: {title}: {detail}")
        errors = self.state["errors"]
        err = errors.get(kind)
        if err is None:
            err = errors[kind] = {"since": to_iso(self.now), "last_notified": None, "message": detail}
            text = f"⚠️ {title}\n\n{detail}"
        else:
            last = err.get("last_notified")
            if last and self.now - from_iso(last) < REMIND_EVERY:
                return
            dur = fmt_duration((self.now - from_iso(err["since"])).total_seconds())
            text = f"⚠️ Досі не виправлено ({dur}): {title}\n\n{detail}"
        if self.send(text):
            err["last_notified"] = to_iso(self.now)
            err["message"] = detail

    def ok(self, kind: str, text: str) -> None:
        if kind in self.failed_kinds:
            return
        err = self.state["errors"].pop(kind, None)
        if err:
            dur = fmt_duration((self.now - from_iso(err["since"])).total_seconds())
            self.send(f"✅ {text}. Збій тривав {dur}.")

    # ---------- 1. перевірка світла ----------

    def check_power(self) -> None:
        try:
            result = checker.is_router_up(self.cfg.router_ip, self.cfg.tcp_port, self.cfg.nodes)
        except CheckServiceError as e:
            self.fail("check", "Не вдається перевірити роутер: сервіс перевірки недоступний. "
                               "Стан світла зараз невідомий.", str(e))
            since = from_iso(self.state["errors"]["check"]["since"])
            if self.now - since >= UNKNOWN_AFTER and self.state.get("logged_status") != UNKNOWN \
                    and self.state.get("status"):
                history.append_event(self.events_path, since, UNKNOWN)
                self.state["logged_status"] = UNKNOWN
            return
        self.log(f"Результат перевірки: {result}")
        self.ok("check", "Перевірка роутера знову працює")

        prev = self.state.get("status")
        was_unknown = self.state.get("logged_status") == UNKNOWN
        if prev is None:
            self._set_status(result)
            self.notify_important(
                "🚀 Моніторинг світла запущено.\n"
                + ("💡 Зараз світло є." if result == ONLINE else "🔌 Зараз світла немає.")
                + "\n\nНадішліть /help, щоб побачити команди."
            )
            return
        if result != prev:
            dur = fmt_duration((self.now - from_iso(self.state["since"])).total_seconds())
            at = local(self.now).strftime("%H:%M")
            if result == ONLINE:
                text = f"💡 Світло з'явилося о {at}\nНе було {dur}"
            else:
                text = f"🔌 Світло зникло о {at}\nБуло {dur}"
            if was_unknown:
                text += "\n\n(Точний час невідомий: перевірка певний час не працювала.)"
            self._set_status(result)
            self.notify_important(text)
        elif self.state.get("logged_status") != result:
            # перевірка відновилась, стан той самий: закриваємо "пробіл" у журналі
            history.append_event(self.events_path, self.now, result)
            self.state["logged_status"] = result

    def _set_status(self, status: str) -> None:
        history.append_event(self.events_path, self.now, status)
        self.state.update(status=status, since=to_iso(self.now), logged_status=status)

    # ---------- 2. команди бота ----------

    def process_commands(self) -> None:
        try:
            updates = self.tg.get_updates(self.state.get("tg_offset"))
        except TelegramError as e:
            self.fail("telegram", "Не вдається отримати команди від Telegram", str(e))
            return
        for upd in updates:
            self.state["tg_offset"] = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id"))
            text = (msg.get("text") or "").strip()
            if chat_id != self.cfg.chat_id:
                self.log("Пропущено повідомлення з чужого чату")
                continue
            if not text:
                continue
            try:
                self.handle_command(text)
            except TelegramError as e:
                self.fail("telegram", "Не вдається відповісти на команду в Telegram", str(e))
        self.ok("telegram", "Зв'язок із Telegram відновлено")

    def handle_command(self, text: str) -> None:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        today = today_local(self.now)
        if cmd == "/status":
            self.tg.send_message(self.status_text())
        elif cmd == "/today":
            self.send_day(today)
        elif cmd == "/yesterday":
            self.send_day(today - timedelta(days=1))
        elif cmd == "/day":
            if not args:
                self.tg.send_message("Вкажіть дату, наприклад: /day 05.12 або /day 2026-12-05")
                return
            try:
                day = parse_day(args[0], today)
            except ValueError:
                self.tg.send_message(f"Не розумію дату «{args[0]}». Приклад: /day 05.12")
                return
            if day > today:
                self.tg.send_message("Ця дата ще не настала 🙂")
                return
            self.send_day(day)
        elif cmd == "/week":
            self.send_chart(lambda ev: charts.week_chart(ev, today, self.now))
        else:
            self.tg.send_message(HELP)

    def status_text(self) -> str:
        st = self.state
        if not st.get("status"):
            return "Ще немає даних: перша перевірка не завершилась."
        since = from_iso(st["since"])
        dur = fmt_duration((self.now - since).total_seconds())
        if st["status"] == ONLINE:
            text = f"💡 Світло є з {fmt_time(since, self.now)} ({dur})"
        else:
            text = f"🔌 Світла немає з {fmt_time(since, self.now)} ({dur})"
        events = history.load_events(self.events_path)
        t = history.totals(history.day_segments(events, today_local(self.now), self.now))
        text += f"\nСьогодні світло було {fmt_duration(t['online'])}"
        if "check" in st["errors"]:
            err_since = from_iso(st["errors"]["check"]["since"])
            text += (f"\n\n⚠️ Перевірка не працює з {fmt_time(err_since, self.now)}, "
                     "тому стан може бути застарілим.")
        return text

    def send_day(self, day) -> None:
        self.send_chart(lambda ev: charts.day_chart(ev, day, self.now))

    def send_chart(self, build) -> None:
        try:
            png, caption = build(history.load_events(self.events_path))
        except Exception as e:  # noqa: BLE001
            self.fail("chart", "Не вдалося побудувати графік", f"{type(e).__name__}: {e}")
            self.tg.send_message("😕 Не вдалося побудувати графік. Подробиці надіслано окремим повідомленням.")
            return
        self.ok("chart", "Графіки знову будуються")
        self.tg.send_photo(png, caption)

    # ---------- 3. щоденний звіт ----------

    def daily_report(self) -> None:
        if self.cfg.daily_hour is None:
            return
        lt = local(self.now)
        day = lt.date().isoformat()
        if lt.hour < self.cfg.daily_hour or self.state.get("last_daily_report") == day:
            return
        try:
            png, caption = charts.day_chart(history.load_events(self.events_path), lt.date(), self.now)
        except Exception as e:  # noqa: BLE001
            self.fail("chart", "Не вдалося побудувати щоденний звіт", f"{type(e).__name__}: {e}")
            return
        try:
            self.tg.send_photo(png, "📊 Щоденний звіт\n" + caption)
        except TelegramError as e:
            self.fail("telegram", "Не вдається надіслати щоденний звіт", str(e))
            return
        self.state["last_daily_report"] = day

    # ---------- запуск ----------

    def run(self) -> None:
        for step in (self.flush_pending, self.check_power, self.process_commands, self.daily_report):
            try:
                step()
            except Exception as e:  # noqa: BLE001
                self.log(traceback.format_exc())
                self.fail("internal", f"Неочікувана помилка HomeChecker ({step.__name__})",
                          f"{type(e).__name__}: {e}")
        self.ok("internal", "HomeChecker знову працює без помилок")
        state_mod.save(self.state_path, self.state)


def main() -> None:
    App(Config.from_env()).run()


if __name__ == "__main__":
    main()
