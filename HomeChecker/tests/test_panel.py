"""Перевірки режиму «ноутбук»: світло й станція з панелі TSUN Manager.

Запуск: python -m unittest discover -s tests
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from homechecker import panel
from homechecker.checker import OFFLINE, ONLINE, CheckServiceError

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)
MS = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731


def panel_state(grid="on", **over):
    data = {
        "online": True,
        "updatedAt": MS(NOW - timedelta(seconds=5)),
        "energy": {"soc": 93, "battery": 0, "backup": 390},
        "control": {"minSoc": 10, "maxSoc": 95},
        "minutesLeft": None,
        "socket": {"voltage": 216.8, "current": 5.62, "power": 1240, "powerFactor": 0.98, "frequency": 50.0,
                   "energyKwh": 120.55, "relay": True, "seenAt": MS(NOW - timedelta(seconds=3))},
        "socketToday": 3.42,
        "outages": [{"start": MS(NOW - timedelta(hours=5)), "end": MS(NOW - timedelta(hours=2))}],
        "grid": grid,
        "gridSince": {"t": MS(NOW - timedelta(minutes=2)), "grid": grid},
        "mode": {"key": "bypass", "title": "Від мережі", "detail": "Пропускає струм до приладів", "tone": "normal"},
        "issues": [],
    }
    data.update(over)
    return data


class ParseTest(unittest.TestCase):
    def test_grid_on(self):
        r = panel.parse(panel_state(), NOW)
        self.assertEqual(r.status, ONLINE)
        self.assertEqual(r.changed_at, NOW - timedelta(minutes=2))
        self.assertIn("⚙️ Режим: від мережі. Пропускає струм до приладів", r.station_text)
        self.assertIn("🔋 Заряд 93%, батарея у спокої", r.station_text)
        self.assertIn("🔌 Розетка: 1 240 Вт, 216,8 В", r.station_text)
        self.assertIn("🏠 Прилади від станції: 390 Вт", r.station_text)
        self.assertEqual(r.station_mode, panel.GRID)

    def test_all_devices_load(self):
        # Нова панель дає споживання всіх приладів (load), а не лише одного виходу (backup).
        data = panel_state("on", energy={"soc": 87, "battery": -159, "grid": 0, "backup": 9, "load": 159})
        self.assertIn("Прилади від станції: 159 Вт", panel.station_text(data, NOW))
        self.assertIn("Прилади: 159 Вт", panel.station_details(data, NOW))

    def test_command_texts(self):
        r = panel.parse(panel_state(control={"minSoc": 10, "maxSoc": 95, "from": "00:00", "to": "00:01",
                                             "setpoint": -2500},
                                    energy={"soc": 93, "battery": 0, "grid": 410, "backup": 390}), NOW,
                        events=[{"code": "voltage-low", "title": "Знижена напруга", "level": "warning",
                                 "start": MS(NOW - timedelta(hours=3)), "end": MS(NOW - timedelta(hours=2, minutes=50))}])
        st = r.texts["station"]
        self.assertIn("Заряд: 93% (межі 10–95%)", st)
        self.assertIn("З мережі: 410 Вт", st)
        self.assertIn("Розклад: розряд 2 500 Вт, 00:00–00:01", st)
        g = r.texts["grid"]
        for part in ("Напруга: 216,8 В", "Струм: 5,62 А", "Потужність: 1 240 Вт", "Частота: 50,0 Гц",
                     "Сьогодні спожито: 3,42 кВт·год", "Живлення станції: увімкнено",
                     "• 15:00–18:00 (3 год)"):   # київський час
            self.assertIn(part, g)
        j = r.texts["journal"]
        self.assertIn("Зараз усе гаразд", j)
        self.assertIn("• 17:00–17:10 Знижена напруга", j)

    def test_station_modes(self):
        charge = panel_state(mode={"key": "bypass-charging", "title": "Від мережі"})
        self.assertEqual(panel.parse(charge, NOW).station_mode, panel.CHARGE)
        out = panel_state("off", mode={"key": "outage", "title": "Від батареї"})
        self.assertEqual(panel.parse(out, NOW).station_mode, panel.BATTERY)
        old = panel_state(updatedAt=MS(NOW - timedelta(minutes=10)))
        self.assertEqual(panel.parse(old, NOW).station_mode, "unknown")
        self.assertEqual(panel.mode_from_power(-600, 0), panel.BATTERY)
        self.assertEqual(panel.mode_from_power(500, 900), panel.CHARGE)
        self.assertEqual(panel.mode_from_power(0, 400), panel.GRID)
        self.assertEqual(panel.mode_from_power(0, 3), panel.IDLE)

    def test_outage_battery_line(self):
        r = panel.parse(panel_state("off", energy={"soc": 60, "battery": -620, "backup": 540},
                                    minutesLeft=320, mode={"title": "Від батареї", "tone": "warning"},
                                    issues=[{"code": "outage", "title": "Відключення світла", "level": "warning"}]), NOW)
        self.assertEqual(r.status, OFFLINE)
        self.assertEqual(r.battery_line, "🔋 Заряд 60%, віддає 620 Вт, вистачить ≈ 5 год 20 хв (до 10%)")
        self.assertIn("⚠️ Режим: від батареї", r.station_text)
        self.assertNotIn("Триває: Відключення", r.station_text)   # відключення вже в першому рядку статусу

    def test_issues_and_stale(self):
        r = panel.parse(panel_state(updatedAt=MS(NOW - timedelta(minutes=10)), issues=[
            {"code": "relay-off", "title": "Розетка вимкнула живлення станції", "level": "critical"},
            {"code": "voltage-low", "title": "Знижена напруга", "level": "warning", "detail": "203,5 В"}]), NOW)
        self.assertEqual(set(r.issues), {"relay-off", "voltage-low"})
        self.assertIn("⛔ Триває: Розетка вимкнула живлення станції", r.station_text)
        self.assertIn("дані станції застарілі: востаннє о 19:50", r.station_text)   # час київський

    def test_unknown_and_offline_station(self):
        with self.assertRaises(CheckServiceError):
            panel.parse(panel_state("unknown"), NOW)
        r = panel.parse(panel_state(online=False), NOW)
        self.assertIsNone(r.battery_line)
        self.assertIn("не має з нею зв'язку", r.station_text)


class Fake:
    """Підставні панель, Cloudflare Worker і Telegram на одному локальному сервері."""

    def __init__(self):
        self.state = panel_state()
        start = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)
        rows = [[MS(start + timedelta(minutes=i)), 90, -600 if 60 <= i < 120 else 0, 0 if 60 <= i < 120 else 400]
                for i in range(180) if not 150 <= i < 160]
        self.history = {"grid": [{"t": MS(start + timedelta(minutes=60)), "grid": "off"},
                                 {"t": MS(start + timedelta(minutes=120)), "grid": "on"}],
                        "columns": ["t", "soc", "battery", "grid"], "rows": rows}
        self.history_start = start
        self.snapshots, self.broadcasts, self.messages = [], [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/state":
                    fresh = MS(datetime.now(timezone.utc))   # дані «щойно оновлені»
                    return self._reply({**fake.state, "updatedAt": fresh,
                                        "socket": {**fake.state["socket"], "seenAt": fresh}})
                if self.path.startswith("/api/events"):
                    return self._reply({"events": []})
                if self.path == "/api/bot-history":
                    return self._reply(fake.history)
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/api/snapshot":
                    text = body.decode("utf-8", "replace")
                    start = text.index('name="snapshot"') + len('name="snapshot"') + 4
                    fake.snapshots.append((json.loads(text[start:text.index("\r\n--", start)]), text.count('name="chart:')))
                    return self._reply({"ok": True, "requests": []})
                if self.path == "/api/broadcast":
                    fake.broadcasts.append(json.loads(body))
                    return self._reply({"ok": True, "owner_ok": True})
                if "/sendMessage" in self.path:
                    fake.messages.append(json.loads(body)["text"])
                    return self._reply({"ok": True, "result": {}})
                return self._reply({"ok": True, "result": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class LaptopRunTest(unittest.TestCase):
    def test_full_cycle(self):
        from homechecker import main as m

        fake = Fake()
        data = tempfile.mkdtemp()
        Path(data, "state.json").write_text(json.dumps(
            {"status": "online", "since": "2026-12-21T10:00:00Z", "logged_status": "online", "errors": {}}), "utf-8")
        # стара історія роутера: «світло було весь час»
        Path(data, "events.csv").write_text("timestamp_utc,status\n2026-12-01T00:00:00Z,online\n", "utf-8")
        os.environ.update({
            "TELEGRAM_BOT_TOKEN": "123:test", "TELEGRAM_CHAT_ID": "42", "TELEGRAM_API": fake.url,
            "WORKER_URL": fake.url, "INGEST_SECRET": "s", "PANEL_URL": fake.url, "DATA_DIR": data,
            "DAILY_REPORT_HOUR": "off",
        })
        os.environ.pop("ROUTER_IP", None)
        cfg = m.Config.from_env()
        try:
            # 1. Світло є, нічого не змінилось: лише знімок зі станцією й графіками.
            m.App(cfg).run()
            snap, charts = fake.snapshots[-1]
            self.assertEqual(snap["source"], "laptop")
            self.assertIn("🔋 Заряд 93%", snap["station_text"])
            self.assertIn("Напруга: 216,8 В", snap["texts"]["grid"])
            self.assertIn("🔋 Станція", snap["texts"]["station"])
            self.assertGreater(charts, 0)
            self.assertEqual(fake.broadcasts, [])
            # історія з панелі: відключення замінило «світло весь час», режими станції — з похвилинних даних
            light = Path(data, "events.csv").read_text("utf-8").splitlines()
            self.assertTrue(light[1].startswith("2026-12-01T00:00:00") and light[1].endswith(",online"))
            self.assertTrue(light[2].endswith(",offline") and light[3].endswith(",online"))
            station = [l.split(",")[1] for l in Path(data, "station.csv").read_text("utf-8").splitlines()[1:]]
            self.assertEqual(station, ["grid", "battery", "grid", "unknown", "grid"])

            # 2. Хвилина без змін: знімок без графіків.
            m.App(cfg).run()
            self.assertEqual(fake.snapshots[-1][1], 0)

            # 3. Світло зникло + аварія розетки: розсилка про світло, власнику — про аварію.
            off_at = datetime.now(timezone.utc) - timedelta(seconds=70)
            fake.state = panel_state("off", gridSince={"t": MS(off_at), "grid": "off"},
                                     energy={"soc": 92, "battery": -500, "backup": 450}, minutesLeft=480,
                                     issues=[{"code": "outage", "title": "Відключення світла", "level": "warning"},
                                             {"code": "relay-off", "title": "Розетка вимкнула живлення станції",
                                              "level": "critical"}])
            m.App(cfg).run()
            text = fake.broadcasts[-1]["text"]
            self.assertIn("🔌 Світло зникло о", text)
            self.assertIn("вистачить ≈ 8 год (до 10%)", text)
            self.assertTrue(any("⛔ Розетка вимкнула живлення станції" in t for t in fake.messages))
            self.assertFalse(any("Відключення світла" in t for t in fake.messages))
            self.assertGreater(fake.snapshots[-1][1], 0)   # графіки одразу після зміни
            events = Path(data, "events.csv").read_text("utf-8")
            self.assertIn(off_at.strftime("%Y-%m-%dT%H:%M"), events)   # час від розетки, а не час запуску

            # 4. Світло повернулось, аварія минула.
            fake.state = panel_state()
            m.App(cfg).run()
            self.assertIn("💡 Світло з'явилося", fake.broadcasts[-1]["text"])
            self.assertTrue(any(t.startswith("✅ Усунено: Розетка вимкнула") for t in fake.messages))
        finally:
            fake.server.shutdown()


if __name__ == "__main__":
    unittest.main()
