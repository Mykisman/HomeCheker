"""Один запуск моніторингу: перевірка → сповіщення → команди бота → щоденний звіт.

Запускається з GitHub Actions кожні ~5 хв: python -m homechecker.main
або постійно на домашньому ноутбуці: python -m homechecker.main --loop 60
(тоді світло й стан станції беруться з панелі TSUN Manager, див. panel.py).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from . import charts, checker, history, panel
from . import state as state_mod
from .checker import ONLINE, CheckServiceError
from .history import UNKNOWN
from .subscribers import STATE_KEY as SUBS_KEY
from .subscribers import Subscribers, SubscribersDecryptError
from .telegram import Telegram, TelegramError
from .timeutil import (fmt_duration, fmt_time, from_iso, local, now_utc, parse_day, to_iso,
                       today_local)
from .worker import WorkerClient, WorkerError

UNKNOWN_AFTER = timedelta(minutes=15)   # через скільки збою перевірки позначати "немає даних"
REMIND_EVERY = timedelta(hours=6)       # як часто нагадувати про незниклу помилку

INVITE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")   # обмеження Telegram для ?start=

# Кнопки постійної клавіатури: текст кнопки -> команда
BUTTONS = {
    "💡 Статус": "/status",
    "📊 Сьогодні": "/today",
    "📅 Вчора": "/yesterday",
    "📈 Тиждень": "/week",
    "❓ Довідка": "/help",
    "👥 Підписники": "/users",
    "🔗 Запрошення": "/invite",
}


def keyboard(owner: bool) -> dict:
    rows = [["💡 Статус", "📊 Сьогодні"], ["📅 Вчора", "📈 Тиждень"]]
    if owner:
        rows.append(["👥 Підписники", "🔗 Запрошення"])
    rows.append(["❓ Довідка"])
    return {
        "keyboard": [[{"text": t} for t in row] for row in rows],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Оберіть дію внизу",
    }


REMOVE_KEYBOARD = {"remove_keyboard": True}

# Меню команд Telegram (кнопка «/» біля поля введення)
MENU_COMMON = [
    ("status", "Чи є світло зараз"),
    ("today", "Графік за сьогодні"),
    ("yesterday", "Графік за вчора"),
    ("week", "Графік за 7 днів"),
    ("day", "Графік за день, напр. /day 05.12"),
    ("help", "Довідка"),
]
MENU_SUBSCRIBER = MENU_COMMON + [("stop", "Відписатися від сповіщень")]
MENU_OWNER = MENU_COMMON + [
    ("users", "Список підписників"),
    ("invite", "Посилання-запрошення"),
    ("remove", "Видалити підписника, напр. /remove 2"),
]

HELP_COMMANDS = (
    "Я стежу, чи є вдома світло, і пишу, коли воно зникає та з'являється.\n\n"
    "Кнопки внизу та команди:\n"
    "💡 Статус (/status): чи є світло зараз і скільки часу\n"
    "📊 Сьогодні (/today): графік за сьогодні\n"
    "📅 Вчора (/yesterday): графік за вчора\n"
    "📈 Тиждень (/week): графік за останні 7 днів\n"
    "/day 05.12: графік за вказаний день (також 2026-12-05)\n"
    "❓ Довідка (/help): ця довідка\n"
)
HELP_NOTE = (
    "\n⏱ Про затримку: я не працюю постійно, а «прокидаюся» приблизно раз на 5 хв "
    "(інколи рідше): перевіряю світло і саме тоді читаю нові повідомлення. "
    "Тому відповідь на кнопку чи команду приходить не одразу, а протягом 5–15 хв. "
    "Сповіщення про зміну стану приходять так само: час у них означає момент, "
    "коли зміну помітили, а не точний час вимкнення."
)
HELP_SUBSCRIBER = HELP_COMMANDS + "/stop: відписатися від сповіщень\n" + HELP_NOTE
HELP_OWNER = (
    HELP_COMMANDS
    + "\nКерування підписниками:\n"
    "👥 Підписники (/users): список підписників\n"
    "🔗 Запрошення (/invite): посилання для підписки\n"
    "/remove 2: видалити підписника за номером зі списку\n"
    + HELP_NOTE
)
PRIVATE_TEXT = (
    "Це приватний бот: він повідомляє, чи є світло в конкретному домі.\n"
    "Щоб підписатися, попросіть у власника посилання-запрошення."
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
    invite_code: str | None
    worker_url: str | None = None
    ingest_secret: str | None = None
    panel_url: str | None = None   # панель TSUN Manager: джерело світла замість пінгу роутера

    @classmethod
    def from_env(cls) -> "Config":
        need = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
        if not os.environ.get("PANEL_URL", "").strip():
            need.insert(0, "ROUTER_IP")
        missing = [k for k in need if not os.environ.get(k)]
        if missing:
            print(f"Не задано змінні середовища: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        port = os.environ.get("ROUTER_TCP_PORT", "").strip()
        nodes = [n.strip() for n in os.environ.get("CHECK_NODES", "").split(",") if n.strip()]
        hour = os.environ.get("DAILY_REPORT_HOUR", "").strip().lower() or "23"
        return cls(
            router_ip=os.environ.get("ROUTER_IP", "").strip(),
            token=os.environ["TELEGRAM_BOT_TOKEN"].strip(),
            chat_id=os.environ["TELEGRAM_CHAT_ID"].strip(),
            tcp_port=int(port) if port else None,
            nodes=nodes or None,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            daily_hour=None if hour in ("off", "-1") else int(hour),
            invite_code=os.environ.get("INVITE_CODE", "").strip() or None,
            worker_url=os.environ.get("WORKER_URL", "").strip() or None,
            ingest_secret=os.environ.get("INGEST_SECRET", "").strip() or None,
            panel_url=os.environ.get("PANEL_URL", "").strip() or None,
        )


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tg = Telegram(cfg.token, cfg.chat_id)
        self.state_path = cfg.data_dir / "state.json"
        self.events_path = cfg.data_dir / "events.csv"
        self.station_path = cfg.data_dir / "station.csv"   # режими станції (лише на ноутбуці)
        self.state = state_mod.load(self.state_path)
        self.now = now_utc()
        self.failed_kinds: set[str] = set()
        self.checked_ok = False
        self.reading: panel.PanelReading | None = None   # дані панелі цього запуску
        self.status_changed = False
        # режим Cloudflare Worker: Worker відповідає на повідомлення, ми надсилаємо йому знімки
        self.worker = (WorkerClient(cfg.worker_url, cfg.ingest_secret)
                       if cfg.worker_url and cfg.ingest_secret else None)
        self.subs_lost = False
        try:
            self.subs = Subscribers(cfg.token, self.state)
        except SubscribersDecryptError:
            # найімовірніше, змінено токен бота: старий список уже не прочитати
            self.state.pop(SUBS_KEY, None)
            self.subs = Subscribers(cfg.token, self.state)
            self.subs.dirty = True
            self.subs_lost = True

    # ---------- службове ----------

    def clean(self, text: str) -> str:
        """Прибирає IP роутера й токен бота з тексту (логи репозиторію публічні)."""
        for secret in (self.cfg.token, self.cfg.router_ip, self.cfg.invite_code,
                       self.cfg.ingest_secret, self.cfg.worker_url):
            if secret:
                text = text.replace(secret, "***")
        return text

    def log(self, text: str) -> None:
        print(self.clean(text), flush=True)

    def markup(self, chat_id: str) -> dict | None:
        if chat_id == self.cfg.chat_id:
            return keyboard(owner=True)
        if chat_id in self.subs:
            return keyboard(owner=False)
        return None

    def msg(self, chat_id: str, text: str, markup: dict | None = None) -> None:
        self.tg.send_message(text, chat_id, markup or self.markup(chat_id))

    def photo(self, chat_id: str, png: bytes, caption: str) -> None:
        self.tg.send_photo(png, caption, chat_id, self.markup(chat_id))

    def send(self, text: str) -> bool:
        try:
            self.msg(self.cfg.chat_id, text)
            return True
        except TelegramError as e:
            self.log(f"Не вдалося надіслати повідомлення: {e}")
            return False

    def to_subscribers(self, deliver) -> None:
        """Викликає deliver(chat_id) для кожного підписника; хто заблокував бота, видаляється."""
        for chat_id in self.subs.ids():
            try:
                deliver(chat_id)
            except TelegramError as e:
                if e.recipient_gone:
                    item = self.subs.remove(chat_id) or {}
                    self.log("Підписник недоступний (заблокував бота), видалено зі списку")
                    self.send(f"👤 {item.get('name', 'Підписник')} заблокував бота або видалив чат, "
                              "тому його прибрано зі списку підписників.")
                else:
                    self.log(f"Не вдалося надіслати повідомлення підписнику: {e}")

    def broadcast(self, text: str, skip_owner: bool = False) -> bool:
        """Власнику (якщо не skip_owner), потім підписникам.

        Режим Worker: розсилає Worker (у нього список підписників); False, якщо він недоступний.
        Без Worker: False, якщо не вдалося надіслати власнику (тоді Telegram, найімовірніше,
        недоступний, і підписникам не надсилаємо теж).
        """
        if self.worker:
            try:
                self.worker.broadcast(text=text, skip_owner=skip_owner)
                return True
            except WorkerError as e:
                self.fail("worker", "Не вдається зв'язатися з Cloudflare Worker", str(e))
                return False
        if not skip_owner and not self.send(text):
            return False
        self.to_subscribers(lambda cid: self.msg(cid, text))
        return True

    def notify_important(self, text: str) -> None:
        """Сповіщення про світло: якщо доставка не вдалась, повторимо наступного запуску."""
        if self.broadcast(text):
            return
        owner_ok = False
        if self.worker:
            # Worker недоступний: власнику напряму, підписникам наступного запуску
            owner_ok = self.send(text)
        self.state.setdefault("pending", []).append({"text": text, "skip_owner": owner_ok})
        if not self.worker:
            self.fail("telegram", "Не вдається надіслати повідомлення в Telegram", "sendMessage не спрацював")

    def flush_pending(self) -> None:
        if self.subs_lost:
            self.subs_lost = False
            self.send("⚠️ Не вдалося розшифрувати список підписників (можливо, змінено токен бота). "
                      "Список очищено: підписникам треба підписатися знову за посиланням /invite.")
        pending = self.state.get("pending") or []
        while pending:
            item = pending[0] if isinstance(pending[0], dict) else {"text": pending[0], "skip_owner": False}
            if not self.broadcast(item["text"] + "\n\n(повідомлення затримане через збій зв'язку)",
                                  item.get("skip_owner", False)):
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
            if self.cfg.panel_url:
                self.reading = panel.read(self.cfg.panel_url, self.now)
                result = self.reading.status
            else:
                result = checker.is_router_up(self.cfg.router_ip, self.cfg.tcp_port, self.cfg.nodes)
        except CheckServiceError as e:
            title = ("Не вдається дізнатися стан світла від панелі TSUN на ноутбуці. Стан світла зараз невідомий."
                     if self.cfg.panel_url else
                     "Не вдається перевірити роутер: сервіс перевірки недоступний. Стан світла зараз невідомий.")
            self.fail("check", title, str(e))
            since = from_iso(self.state["errors"]["check"]["since"])
            if self.now - since >= UNKNOWN_AFTER and self.state.get("logged_status") != UNKNOWN \
                    and self.state.get("status"):
                history.append_event(self.events_path, since, UNKNOWN)
                self.state["logged_status"] = UNKNOWN
            return
        self.log(f"Результат перевірки: {result}")
        self.checked_ok = True
        self.ok("check", "Перевірка світла знову працює" if self.cfg.panel_url else "Перевірка роутера знову працює")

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
            prev_since = from_iso(self.state["since"])
            changed = self.change_time(prev_since)
            dur = fmt_duration((changed - prev_since).total_seconds())
            at = local(changed).strftime("%H:%M")
            if result == ONLINE:
                text = f"💡 Світло з'явилося о {at}\nНе було {dur}"
            else:
                text = f"🔌 Світло зникло о {at}\nБуло {dur}"
            if self.reading and self.reading.battery_line:
                text += f"\n{self.reading.battery_line}"
            if was_unknown:
                text += "\n\n(Точний час невідомий: перевірка певний час не працювала.)"
            self._set_status(result, changed)
            self.status_changed = True
            self.notify_important(text)
        elif self.state.get("logged_status") != result:
            # перевірка відновилась, стан той самий: закриваємо "пробіл" у журналі
            history.append_event(self.events_path, self.now, result)
            self.state["logged_status"] = result

    def change_time(self, prev_since):
        """Час зміни: від розетки (точніший), якщо він правдоподібний, інакше — зараз."""
        at = self.reading.changed_at if self.reading else None
        if at and prev_since < at <= self.now and self.now - at < UNKNOWN_AFTER:
            return at
        return self.now

    def _set_status(self, status: str, at=None) -> None:
        at = at or self.now
        history.append_event(self.events_path, at, status)
        self.state.update(status=status, since=to_iso(at), logged_status=status)

    # ---------- 1а. історія з панелі (один раз) та режим станції ----------

    def station(self):
        """Зміни режиму станції для графіків або None, якщо бот працює без панелі."""
        return history.load_events(self.station_path) if self.cfg.panel_url else None

    def panel_history(self) -> None:
        """Перший запуск на ноутбуці: світло за розеткою замість пінгу роутера й режими станції за тиждень."""
        if not self.cfg.panel_url or self.state.get("panel_history"):
            return
        try:
            light, station = panel.history(self.cfg.panel_url)
        except Exception as e:  # noqa: BLE001
            self.log(f"Історія з панелі поки недоступна: {self.clean(str(e))}")
            return
        if light:
            cut = light[0][0]
            events = [e for e in history.load_events(self.events_path) if e[0] < cut] + light
            history.write_events(self.events_path, events)
            last_at, last = light[-1]
            self.state.update(status=last, since=to_iso(last_at), logged_status=last)
        if station and not self.station_path.exists():
            history.write_events(self.station_path, station)
            self.state.update(station_mode=station[-1][1], station_seen=to_iso(self.now))
        self.state["panel_history"] = to_iso(self.now)
        self.state.pop("days_pushed", None)   # перебудувати графіки минулих днів
        self.log(f"Історію з панелі перенесено: змін світла {len(light)}, змін режиму станції {len(station)}")

    def record_station(self) -> None:
        if not self.cfg.panel_url:
            return
        mode = self.reading.station_mode if self.reading else UNKNOWN
        last = self.state.get("station_mode")
        seen = self.state.get("station_seen")
        if seen and last not in (None, UNKNOWN) and self.now - from_iso(seen) > timedelta(minutes=5):
            # бот не працював: проміжок без даних, а не «той самий режим»
            history.append_event(self.station_path, from_iso(seen) + timedelta(minutes=1), UNKNOWN)
            last = UNKNOWN
        if mode != last:
            history.append_event(self.station_path, self.now, mode)
        self.state.update(station_mode=mode, station_seen=to_iso(self.now))

    # ---------- 1б. аварії станції та розетки (з журналу панелі) ----------

    def station_issues(self) -> None:
        """Нові аварії та їх усунення — лише власнику. Відключення світла тут не дублюємо."""
        if not self.reading:
            return
        current = {code: i for code, i in self.reading.issues.items() if code != "outage"}
        known = self.state.get("station_issues")
        if known is None:
            # перший запуск: запам'ятовуємо те, що вже триває, без повідомлень
            self.state["station_issues"] = {c: i["title"] for c, i in current.items()}
            return
        for code, issue in current.items():
            if code in known:
                continue
            icon = "⛔" if issue["level"] == "critical" else "⚠️"
            detail = f" ({issue['detail']})" if issue.get("detail") else ""
            if self.send(f"{icon} {issue['title']}{detail}\n\nПодробиці та що робити — у журналі панелі."):
                known[code] = issue["title"]
        for code in [c for c in known if c not in current]:
            if self.send(f"✅ Усунено: {known[code]}"):
                del known[code]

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
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id"))
            text = (msg.get("text") or "").strip()
            if not text or not chat.get("id"):
                continue
            try:
                self.handle_message(chat_id, chat, msg, text)
            except TelegramError as e:
                if chat_id == self.cfg.chat_id:
                    self.fail("telegram", "Не вдається відповісти на команду в Telegram", str(e))
                elif e.recipient_gone:
                    self.subs.remove(chat_id)
                else:
                    self.log(f"Не вдалося відповісти на повідомлення: {e}")
        self.ok("telegram", "Зв'язок із Telegram відновлено")
        self.update_menu()

    def update_menu(self) -> None:
        """Реєструє меню команд у Telegram, лише якщо воно змінилось (щоб не комітити щоразу)."""
        menus = {"default": MENU_SUBSCRIBER, "owner": MENU_OWNER, "owner_chat": self.cfg.chat_id}
        digest = hashlib.sha256(json.dumps(menus, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
        if self.state.get("menu_version") == digest:
            return
        try:
            self.tg.set_my_commands(MENU_SUBSCRIBER)
            self.tg.set_my_commands(MENU_OWNER, {"type": "chat", "chat_id": int(self.cfg.chat_id)})
        except (TelegramError, ValueError) as e:
            self.log(f"Не вдалося оновити меню команд: {e}")
            return
        self.state["menu_version"] = digest

    def handle_message(self, chat_id: str, chat: dict, msg: dict, text: str) -> None:
        text = BUTTONS.get(text, text)
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        is_owner = chat_id == self.cfg.chat_id

        if is_owner or chat_id in self.subs:
            if is_owner and cmd in ("/invite", "/users", "/remove"):
                self.handle_owner_command(cmd, args)
            elif cmd == "/stop":
                if is_owner:
                    self.msg(chat_id, "Ви власник бота, тому сповіщення приходять вам завжди. "
                                      "Щоб вимкнути їх, зупиніть завдання на cron-job.org.")
                else:
                    self.subs.remove(chat_id)
                    self.msg(chat_id, "Ви відписалися від сповіщень. Щоб повернутися, "
                                      "відкрийте посилання-запрошення ще раз.", REMOVE_KEYBOARD)
            else:
                self.handle_command(chat_id, cmd, args, HELP_OWNER if is_owner else HELP_SUBSCRIBER)
            return

        code = self.cfg.invite_code
        if cmd == "/start" and args and code and hmac.compare_digest(args[0].encode(), code.encode()):
            name = display_name(chat, msg)
            self.subs.add(chat_id, name, to_iso(self.now))
            self.log("Додано нового підписника")
            self.msg(chat_id, "✅ Ви підписалися на сповіщення про світло.\n\n"
                              + self.status_text() + "\n\n" + HELP_SUBSCRIBER)
            self.send(f"👤 Новий підписник: {name}. Усього підписників: {len(self.subs)}.")
        else:
            self.log("Повідомлення від непідписаного чату")
            self.msg(chat_id, PRIVATE_TEXT, REMOVE_KEYBOARD)

    def handle_owner_command(self, cmd: str, args: list[str]) -> None:
        owner = self.cfg.chat_id
        if cmd == "/invite":
            code = self.cfg.invite_code
            if not code:
                self.msg(owner, "Запрошення вимкнені. Додайте на GitHub секрет INVITE_CODE "
                                "(8–64 символи: латинські літери, цифри, _ або -).")
                return
            if not INVITE_RE.match(code):
                self.msg(owner, "Секрет INVITE_CODE має містити 8–64 символи: латинські літери, "
                                "цифри, _ або -. Змініть його на GitHub.")
                return
            username = self.tg.get_me().get("username")
            self.msg(
                owner,
                "Посилання для підписки на сповіщення:\n"
                f"https://t.me/{username}?start={code}\n\n"
                "Надсилайте його лише тим, кому довіряєте: підписатися зможе будь-хто, хто його має. "
                "Щоб скасувати посилання, змініть секрет INVITE_CODE на GitHub "
                "(наявні підписники залишаться).")
        elif cmd == "/users":
            items = self.subs.sorted()
            if not items:
                self.msg(owner, "Підписників поки немає. Надішліть /invite, щоб отримати посилання.")
                return
            lines = [f"{i}. {it['name']} (з {fmt_time(from_iso(it['since']), self.now)})"
                     for i, (_, it) in enumerate(items, 1)]
            self.msg(owner, f"Підписники ({len(items)}):\n" + "\n".join(lines)
                     + "\n\nВидалити: /remove <номер>")
        elif cmd == "/remove":
            items = self.subs.sorted()
            if not args or not args[0].isdigit() or not 1 <= int(args[0]) <= len(items):
                self.msg(owner, "Вкажіть номер зі списку /users, наприклад: /remove 2")
                return
            chat_id, item = items[int(args[0]) - 1]
            self.subs.remove(chat_id)
            self.msg(owner, f"Підписника «{item['name']}» видалено.")
            try:
                self.msg(chat_id, "Власник бота відключив вам сповіщення про світло.", REMOVE_KEYBOARD)
            except TelegramError:
                pass

    def handle_command(self, chat_id: str, cmd: str, args: list[str], help_text: str) -> None:
        reply = lambda t: self.msg(chat_id, t)  # noqa: E731
        today = today_local(self.now)
        if cmd == "/status":
            reply(self.status_text())
        elif cmd == "/today":
            self.send_day(today, chat_id)
        elif cmd == "/yesterday":
            self.send_day(today - timedelta(days=1), chat_id)
        elif cmd == "/day":
            if not args:
                reply("Вкажіть дату, наприклад: /day 05.12 або /day 2026-12-05")
                return
            try:
                day = parse_day(args[0], today)
            except ValueError:
                reply(f"Не розумію дату «{args[0]}». Приклад: /day 05.12")
                return
            if day > today:
                reply("Ця дата ще не настала 🙂")
                return
            self.send_day(day, chat_id)
        elif cmd == "/week":
            self.send_chart(lambda ev: charts.week_chart(ev, today, self.now, self.station()), chat_id)
        else:
            reply(help_text)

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
        if self.reading and self.reading.station_text:
            text += "\n\n" + self.reading.station_text
        if "check" in st["errors"]:
            err_since = from_iso(st["errors"]["check"]["since"])
            text += (f"\n\n⚠️ Перевірка не працює з {fmt_time(err_since, self.now)}, "
                     "тому стан може бути застарілим.")
        return text

    def send_day(self, day, chat_id: str) -> None:
        self.send_chart(lambda ev: charts.day_chart(ev, day, self.now, self.station()), chat_id)

    def send_chart(self, build, chat_id: str) -> None:
        try:
            png, caption = build(history.load_events(self.events_path))
        except Exception as e:  # noqa: BLE001
            self.fail("chart", "Не вдалося побудувати графік", f"{type(e).__name__}: {e}")
            self.msg(chat_id, "😕 Не вдалося побудувати графік. Спробуйте пізніше.")
            return
        self.ok("chart", "Графіки знову будуються")
        self.photo(chat_id, png, caption)

    # ---------- 2б. знімок для Cloudflare Worker ----------

    def push_snapshot(self) -> None:
        events = history.load_events(self.events_path)
        today = today_local(self.now)
        charts_out: dict[str, tuple[bytes, str]] = {}
        builders = {
            "today": lambda: charts.day_chart(events, today, self.now, self.station()),
            "yesterday": lambda: charts.day_chart(events, today - timedelta(days=1), self.now, self.station()),
            "week": lambda: charts.week_chart(events, today, self.now, self.station()),
        }
        # На ноутбуці знімок іде щохвилини, а графіки — раз на 5 хв або одразу після зміни стану:
        # побудова графіків помітно навантажує старий процесор.
        last_charts = self.state.get("charts_pushed_at")
        if self.cfg.panel_url and not self.status_changed and last_charts \
                and self.now - from_iso(last_charts) < timedelta(minutes=5) \
                and self.state.get("days_pushed") == today.isoformat():
            builders = {}
        # графіки минулих днів не змінюються: надсилаємо їх раз на добу
        daily = self.state.get("days_pushed") != today.isoformat()
        if daily:
            for k in range(2, 8):
                d = today - timedelta(days=k)
                builders[f"day:{d.isoformat()}"] = lambda d=d: charts.day_chart(events, d, self.now, self.station())
        try:
            for key, build in builders.items():
                charts_out[key] = build()
        except Exception as e:  # noqa: BLE001
            self.fail("chart", "Не вдалося побудувати графіки", f"{type(e).__name__}: {e}")
        else:
            self.ok("chart", "Графіки знову будуються")
            if builders:
                self.state["charts_pushed_at"] = to_iso(self.now)

        st = self.state
        check_err = st["errors"].get("check")
        snap = {
            "status": st.get("status"),
            "since": st.get("since"),
            "checked_at": to_iso(self.now) if self.checked_ok else None,
            "run_at": to_iso(self.now),
            "today": today.isoformat(),
            "today_online": history.totals(history.day_segments(events, today, self.now))["online"],
            "check_error_since": check_err["since"] if check_err else None,
        }
        if self.cfg.panel_url:
            snap["source"] = "laptop"
            snap["station_text"] = self.reading.station_text if self.reading else None
            snap["texts"] = self.reading.texts if self.reading else {}
        migrate = dict(self.subs.items) if len(self.subs) else None
        try:
            days = self.worker.snapshot(snap, charts_out, migrate)
        except WorkerError as e:
            self.fail("worker", "Не вдається передати дані в Cloudflare Worker", str(e))
            return
        self.ok("worker", "Зв'язок із Cloudflare Worker відновлено")
        if daily and "chart" not in self.failed_kinds:
            st["days_pushed"] = today.isoformat()
        if migrate:
            # підписники тепер живуть у Worker: з публічного репозиторію їх прибираємо
            for chat_id in list(migrate):
                self.subs.remove(chat_id)
            self.log("Підписників перенесено в Cloudflare Worker")
            self.send(f"👥 Підписників ({len(migrate)}) перенесено в Cloudflare Worker.")

        for day_str in days:
            try:
                day = date.fromisoformat(day_str)
            except ValueError:
                continue
            if day > today:
                continue
            try:
                png, caption = charts.day_chart(events, day, self.now, self.station())
                self.worker.chart(day.isoformat(), png, caption)
            except WorkerError as e:
                self.log(f"Не вдалося передати графік за замовлений день: {self.clean(str(e))}")
            except Exception as e:  # noqa: BLE001
                self.fail("chart", "Не вдалося побудувати графік", f"{type(e).__name__}: {e}")

    # ---------- 3. щоденний звіт ----------

    def daily_report(self) -> None:
        if self.cfg.daily_hour is None:
            return
        lt = local(self.now)
        day = lt.date().isoformat()
        if lt.hour < self.cfg.daily_hour or self.state.get("last_daily_report") == day:
            return
        try:
            png, caption = charts.day_chart(history.load_events(self.events_path), lt.date(), self.now, self.station())
        except Exception as e:  # noqa: BLE001
            self.fail("chart", "Не вдалося побудувати щоденний звіт", f"{type(e).__name__}: {e}")
            return
        caption = "📊 Щоденний звіт\n" + caption
        if self.worker:
            try:
                # графік «today» Worker щойно отримав у знімку
                self.worker.broadcast(chart="today", caption=caption)
                self.state["last_daily_report"] = day
                return
            except WorkerError as e:
                self.fail("worker", "Не вдається надіслати щоденний звіт через Cloudflare Worker", str(e))
                # нижче: хоча б власнику напряму
        try:
            self.photo(self.cfg.chat_id, png, caption)
        except TelegramError as e:
            self.fail("telegram", "Не вдається надіслати щоденний звіт", str(e))
            return
        if not self.worker:
            self.to_subscribers(lambda cid: self.photo(cid, png, caption))
        self.state["last_daily_report"] = day

    # ---------- запуск ----------

    def run(self) -> None:
        middle = self.push_snapshot if self.worker else self.process_commands
        steps = (self.flush_pending, self.panel_history, self.check_power, self.record_station,
                 self.station_issues, middle, self.daily_report)
        for step in steps:
            try:
                step()
            except Exception as e:  # noqa: BLE001
                self.log(traceback.format_exc())
                self.fail("internal", f"Неочікувана помилка HomeChecker ({step.__name__})",
                          f"{type(e).__name__}: {e}")
        self.ok("internal", "HomeChecker знову працює без помилок")
        self.subs.save()
        state_mod.save(self.state_path, self.state)


def display_name(chat: dict, msg: dict) -> str:
    if chat.get("type") != "private" and chat.get("title"):
        return f"група «{chat['title']}»"
    user = msg.get("from") or chat
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or "Без імені"
    if user.get("username"):
        name += f" (@{user['username']})"
    return name


def main() -> None:
    cfg = Config.from_env()
    if len(sys.argv) >= 3 and sys.argv[1] == "--loop":
        # Постійна робота (ноутбук): запуск щохвилини без повторного завантаження бібліотек.
        period = max(30, int(sys.argv[2]))
        while True:
            started = time.monotonic()
            try:
                App(cfg).run()
            except Exception:  # noqa: BLE001
                print(traceback.format_exc(), flush=True)
            time.sleep(max(5.0, period - (time.monotonic() - started)))
    App(cfg).run()


if __name__ == "__main__":
    main()
