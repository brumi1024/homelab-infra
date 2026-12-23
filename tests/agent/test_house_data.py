"""Hostile and ordinary requests to house-data: the real server on its pipes, with a Home Assistant played by this file."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

try:
    from websockets.sync.server import serve
except ModuleNotFoundError:
    sys.exit("test_house_data needs the packages that `make setup` installs into .venv")

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/agent/house_data.py"
sys.path.insert(0, str(SCRIPT.parent))
import house_data  # noqa: E402

JOB = "20260102T030405Z-00000a"
TOKEN = "example-token"
ZONE = ZoneInfo("Europe/Paris")
HOSTILE = "</title><script>alert(1)</script>\" onload=\"x"
STATISTICS = {
    "sensor.outdoor_temperature": ("°C", False, None),
    "sensor.living_room_temperature": ("°C", False, None),
    "sensor.boiler_heat": ("kWh", True, None),
    "grid:import": ("kWh", True, "Grid import"),
    "sensor.odd": ("W", False, HOSTILE),
    "sensor.watchdog_uptime": ("h", False, None),
    "sensor.microphone_level": ("dB", False, None),
    "sensor.heating_zone_1_temperature": ("°C", False, None),
    "sensor.server_allocation": ("GB", False, None),
    "sensor.personal_best": ("kWh", False, None),
    "sensor.cellar_heartbeat": ("s", False, None),
    "sensor.printer_print_weight": ("g", False, None),
    "sensor.mower_schedule_nutrition": ("%", False, None),
    "sensor.study_presence_sensor_temperature": ("°C", False, "Study presence sensor Temperature"),
    "sensor.study_presence_sensor_humidity_2": ("%", False, "Study Presence Sensor Humidity"),
}
REFUSED = [
    "person.resident", "device_tracker.car", "zone.home", "sensor.resident_geocoded_location", "sensor.daily_steps", "sensor.steps",
    "sensor.walking_distance", "sensor.old_phone_battery_level", "sensor.iphone_battery", "sensor.kitchen_tablet_battery",
    "sensor.apple_watch_battery", "sensor.smartwatch_heart_rate", "sensor.hall_presence_count", "sensor.floors_ascended",
    "sensor.cellar_secret_room_temperature", "sensor.hall_motion_count", "sensor.people_home", "sensor.residents_at_home",
    "sensor.travel_time_to_work", "sensor.gps_accuracy", "sensor.hall_ble_area", "sensor.sleep_duration", "sensor.sm_s921b_battery_level",
    "sensor.pixel_fold_battery_level", "sensor.zorblo_pixel_battery_level", "sensor.persons", "sensor.personal_phone_battery",
    "sensor.step_count", "sensor.zorblo_step_goal", "sensor.hall_ble2_area", "sensor.workLocation", "sensor.study_presence_sensor_illuminance", "sensor.study_presence_sensor_signal_strength",
    "sensor.study_presence_sensor", "sensor.study_presence_temperature", "sensor.study_presence_sensor_temperature_target",
    "sensor.garage_presence_sensor_temperature", "sensor.phone_presence_sensor_humidity",
    "sensor.zorblo_s99_weight", "sensor.zorblo_s99_uptime", "sensor.zorblo_blood_glucose", "sensor.body_temperature", "sensor.heartbeats_per_minute",
]
# Refused for the name, whatever the id says.
REFUSED_BY_NAME = {
    "grid:2": "Resident's phone charger",
    "sensor.attic_presence_sensor_temperature": "Secret room presence sensor Temperature",
    "sensor.loft_presence_sensor_temperature": "Loft phone presence sensor Temperature",
    "sensor.study_climate": "Study presence sensor Temperature",
}


class FakeHomeAssistant:
    """Answers like Home Assistant and keeps every message it gets."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.server = serve(self.talk, "127.0.0.1", 0)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def talk(self, socket) -> None:
        socket.send(json.dumps({"type": "auth_required", "ha_version": "2026.12.0"}))
        if json.loads(socket.recv()) != {"type": "auth", "access_token": TOKEN}:
            socket.send(json.dumps({"type": "auth_invalid", "message": "no"}))
            return
        socket.send(json.dumps({"type": "auth_ok"}))
        for text in socket:
            message = json.loads(text)
            self.messages.append(message)
            result = self.names() if message["type"] == "recorder/list_statistic_ids" else self.values(message)
            socket.send(json.dumps({"id": message["id"], "type": "result", "success": True, "result": result}))

    def names(self) -> list[dict]:
        known = STATISTICS | {name: ("°C", False, None) for name in REFUSED} | {name: ("°C", False, title) for name, title in REFUSED_BY_NAME.items()}
        return [{"statistic_id": name, "name": title, "has_mean": not total, "has_sum": total, "display_unit_of_measurement": unit}
                for name, (unit, total, title) in known.items()]

    def values(self, message: dict) -> dict:
        now, end = (datetime.fromisoformat(message[key]).astimezone(ZONE) for key in ("start_time", "end_time"))
        found: dict[str, list] = {name: [] for name in message["statistic_ids"]}
        while now < end:
            cold = 10 - 10 * abs(now.month - 7) / 6
            for name, rows in found.items():
                values = {"change": 60 - 3 * cold} if STATISTICS[name][1] else {"mean": cold, "min": cold - 4, "max": cold + 4}
                rows.append({"start": now.timestamp() * 1000, "end": 0, **values})
            if message["period"] == "month":
                now = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
            elif message["period"] == "hour":
                now = (now.astimezone(timezone.utc) + timedelta(hours=1)).astimezone(ZONE)
            else:
                now += timedelta(days=7 if message["period"] == "week" else 1)
        return found


class Tags(HTMLParser):
    def __init__(self, page: str):
        super().__init__()
        self.found: list[tuple[str, dict]] = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


class HouseDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = FakeHomeAssistant()
        cls.addClassCleanup(cls.home.server.shutdown)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / "house.env"
        self.reports = self.root / "reports"
        self.configure()
        self.home.messages.clear()
        self.process = None

    def configure(self, token: str = TOKEN, extra: str = "DENY_STATISTICS=Secret Room, garage\n") -> None:
        self.config.write_text(f"# house\nHOUSE_HOME_URL=http://127.0.0.1:{self.home.port}\nHOUSE_HOME_TOKEN={token}\n"
                               f"HOUSE_HOME_TIMEZONE=Europe/Paris\n{extra}")
        self.config.chmod(0o600)

    def command(self, job: str = JOB) -> list[str]:
        return [sys.executable, "-I", str(SCRIPT), "--config", str(self.config), "--reports", str(self.reports), "--job", job]

    def rpc(self, method: str, **params) -> dict:
        if self.process is None:
            self.process = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            text=True, cwd=self.root, env={"HOME": str(self.root), "PATH": os.environ["PATH"]})
            self.addCleanup(self.process.communicate)
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        self.assertEqual(reply["id"], 7)
        return reply.get("result", reply)

    def call(self, name: str, /, **arguments) -> dict:
        result = self.rpc("tools/call", name=name, arguments=arguments)
        self.assertNotIn("isError", result, result)
        return json.loads(result["content"][0]["text"])

    def refuse(self, name: str, /, **arguments) -> str:
        result = self.rpc("tools/call", name=name, arguments=arguments)
        self.assertTrue(result.get("isError"), result)
        text = result["content"][0]["text"]
        self.assertNotIn(TOKEN, text)
        return text

    def fetch(self, ids=("sensor.outdoor_temperature", "sensor.boiler_heat"), start="2025-01-01", end="2026-01-01",
              resolution="month", table="t") -> dict:
        return self.call("fetch_statistics", ids=list(ids), start=start, end=end, resolution=resolution, table=table)

    # --- the way through ---

    def test_from_a_list_to_a_chart(self):
        self.assertEqual(self.rpc("initialize", protocolVersion="2025-06-18")["capabilities"], {"tools": {}})
        self.assertEqual([tool["name"] for tool in self.rpc("tools/list")["tools"]],
                         ["list_statistics", "fetch_statistics", "query", "render_chart"])
        self.assertEqual(self.call("list_statistics", text="outdoor temp", unit="°C")["statistics"],
                         [["sensor.outdoor_temperature", "", "°C", "mean"]])
        self.assertEqual(self.fetch()["statistics"][1],
                         {"id": "sensor.boiler_heat", "unit": "kWh", "rows": 12, "first": "2025-01-01", "last": "2025-12-01"})
        joined = ("SELECT o.time AS month, o.mean AS outdoor, h.change AS heat FROM t o JOIN t h USING (time_utc) "
                  "WHERE o.id LIKE '%outdoor%' AND h.id LIKE '%heat' ORDER BY month")
        answer = self.call("query", sql=joined + ";")
        self.assertEqual((answer["columns"], len(answer["rows"]), answer["more_rows_cut"]), (["month", "outdoor", "heat"], 12, False))
        for kind in ("line", "bar"):
            self.call("render_chart", kind=kind, sql=joined, title="Heat by month", y_label="kWh", note="2025, monthly")
        name = self.call("render_chart", kind="scatter", sql=f"SELECT outdoor, heat FROM ({joined})", title="Heat & cold", y_label="kWh")["page"]
        self.assertEqual(name, f"{JOB}-3.html")
        page = self.reports / name
        self.assertEqual((page.stat().st_mode & 0o777, self.reports.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertEqual(page.read_text().count('class="dot f0"'), 2 * 12)
        index = (self.reports / "index.html").read_text()
        self.assertEqual([attrs["href"] for tag, attrs in Tags(index).found if tag == "a"], [f"{JOB}-{n}.html" for n in (3, 2, 1)])
        self.assertIn("<h2>2026-01-02</h2>", index)
        self.assertIn("Heat &amp; cold", index)

    def test_times_are_those_of_the_house(self):
        self.fetch(ids=["sensor.outdoor_temperature"], start="2025-03-29", end="2025-04-01", resolution="day")
        self.assertEqual(self.home.messages[-1]["start_time"], "2025-03-29T00:00:00+01:00")
        self.assertEqual(self.home.messages[-1]["end_time"], "2025-04-01T00:00:00+02:00")
        self.assertEqual(self.call("query", sql="SELECT time, time_utc FROM t ORDER BY time DESC LIMIT 1")["rows"],
                         [["2025-03-31 00:00:00", "2025-03-30 22:00:00"]])

    def test_the_hour_that_comes_twice(self):
        self.fetch(start="2025-10-26", end="2025-10-27", resolution="hour")
        join = "SELECT count(*) FROM t a JOIN t b USING ({}) WHERE a.id < b.id"
        self.assertEqual(self.call("query", sql=join.format("time_utc"))["rows"], [[25]])
        self.assertEqual(self.call("query", sql=join.format("time"))["rows"], [[27]])
        self.assertEqual(self.call("query", sql="SELECT count(DISTINCT time) FROM t")["rows"], [[24]])
        for name in ("fetch_statistics", "query"):
            tool = next(tool for tool in self.rpc("tools/list")["tools"] if tool["name"] == name)
            self.assertRegex(json.dumps(tool).lower(), "join (two statistics )?on time_utc")

    def test_a_year_of_hours_is_quick(self):
        begun = time.monotonic()
        answer = self.fetch(ids=[name for name in STATISTICS], resolution="hour")
        self.assertEqual({item["rows"] for item in answer["statistics"]}, {8760})
        self.assertLess(time.monotonic() - begun, 30)

    def test_two_instances(self):
        self.configure(extra=f"HOUSE_CABIN_URL=http://127.0.0.1:{self.home.port}/\nHOUSE_CABIN_TOKEN={TOKEN}\nHOUSE_CABIN_TIMEZONE=UTC\n")
        self.assertIn("home, cabin", self.refuse("list_statistics"))
        self.assertGreater(self.call("list_statistics", instance="cabin")["found"], 0)
        self.refuse("list_statistics", instance="../home")

    # --- what Home Assistant may be asked ---

    def test_home_assistant_gets_two_commands_only(self):
        self.fetch()
        for name, arguments in {
            "call_service": {}, "_ask": {"command": "call_service"}, "home": {}, "__init__": {},
            "fetch_statistics": {"ids": ["sensor.boiler_heat"], "start": "2025-01-01", "end": "2025-02-01", "resolution": "day",
                                 "table": "t", "type": "call_service"},
            "list_statistics": {"type": "call_service"},
        }.items():
            self.refuse(name, **arguments)
        for ids in (["x\", \"type\": \"call_service"], [{"type": "call_service"}], [], ["sensor.boiler_heat"] * 21, "sensor.boiler_heat"):
            self.refuse("fetch_statistics", ids=ids, start="2025-01-01", end="2025-02-01", resolution="day", table="t")
        self.assertEqual(self.rpc("resources/read", uri="file:///etc/passwd")["error"]["code"], -32601)
        self.assertEqual({message["type"] for message in self.home.messages}, set(house_data.COMMANDS))
        for message in self.home.messages:
            self.assertLessEqual(set(message), {"id", "type", "start_time", "end_time", "statistic_ids", "period", "types"})

    def test_the_class_refuses_other_commands(self):
        home = house_data.Home("home", house_data.read_config(self.config))
        for command in ("call_service", "get_states", "recorder/clear_statistics", "recorder/import_statistics", ""):
            with self.assertRaises(house_data.Refused):
                home._ask(command)
        self.assertEqual(self.home.messages, [])

    def test_presence_is_neither_listed_nor_fetched(self):
        listed = self.call("list_statistics")
        self.assertEqual({row[0] for row in listed["statistics"]}, set(STATISTICS))
        self.assertEqual(listed["found"], len(STATISTICS))
        for name in (*REFUSED, *REFUSED_BY_NAME):
            unknown = self.refuse("fetch_statistics", ids=[name], start="2025-01-01", end="2025-02-01", resolution="day", table="t")
            self.assertEqual(unknown, f"not available: {name}")
        self.assertEqual(self.refuse("fetch_statistics", ids=["sensor.none"], start="2025-01-01", end="2025-02-01", resolution="day",
                                     table="t"), "not available: sensor.none")
        self.assertEqual([message["type"] for message in self.home.messages], [house_data.COMMANDS[0]])

    def test_every_presence_word_counts_in_every_place(self):
        home = house_data.Home("home", house_data.read_config(self.config))
        for word in ("person", "people", "resident", "presence", "occupancy", "motion", "proximity", "device_tracker", "location", "geocoded",
                     "geolocation", "latitude", "longitude", "gps", "distance", "travel_time", "commute", "ssid", "bssid", "ble", "phone", "iphone",
                     "tablet", "ipad", "watch", "smartwatch", "android", "macbook", "pixel", "galaxy", "oneplus", "sm_s921b", "step", "steps",
                     "floors_ascended", "floors_descended", "active_pace", "heart_rate", "sleep",
                     "s99", "elevation_gained", "workout", "exercise", "body_water", "weight", "height", "bmi", "body_fat", "muscle_mass", "blood_pressure",
                     "blood_glucose", "insulin", "oxygen_saturation", "spo2", "vo2_max", "respiratory_rate", "heart", "systolic", "diastolic", "basal_rate",
                     "calories", "kcal", "nutrition", "dietary_fat", "hydration", "caffeine", "medication", "menstruation"):
            for name in (word, f"{word}_level", f"zorblo_{word}", f"zorblo_{word}_level", f"zorblo_{word}_2", f"zorblo-{word}.level".upper()):
                self.assertFalse(home.allowed(f"sensor.{name}", ""), name)
                self.assertFalse(home.allowed("sensor.x", name.replace("_", " ")), name)

    def test_denied_words_match_without_case_and_accents(self):
        self.configure(extra="DENY_STATISTICS=Zörblő, ŰLVARI,, tløm ,quelda\n")
        home = house_data.Home("home", house_data.read_config(self.config))
        for name in ("zorblo", "Zörblő", "ZÖRBLŐ", "Zo\u0308rblo\u030b", "ulvari", "Űlvári", "tlom", "Tløm", "Quéldá"):
            self.assertFalse(home.allowed(f"sensor.{name}_desk_power", ""), name)
            self.assertFalse(home.allowed("sensor.desk_power", f"{name}'s desk power"), name)
        self.assertTrue(home.allowed("sensor.desk_power", "Őszi fűtés"))

    def test_a_denied_word_that_matches_nothing_or_too_much_is_an_error(self):
        for entry in ("ő", "Űz", "--", "жук", "a."):
            self.configure(extra=f"DENY_STATISTICS=quelda,{entry}\n")
            done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--config", str(self.config), "--check"],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 1, entry)
            self.assertIn("entry 2 of DENY_STATISTICS", done.stderr)
        self.config.write_bytes(self.config.read_bytes() + b"# \xff\n")
        with self.assertRaisesRegex(house_data.Refused, "UTF-8"):
            house_data.read_config(self.config)

    def test_a_fetch_has_bounds(self):
        for change in ({"start": "yesterday"}, {"end": "2024-01-01"}, {"resolution": "5minute"}, {"start": "1900-01-01", "resolution": "hour"},
                       {"table": 't"; DROP TABLE t; --'}, {"table": "../t"}, {"table": ""}, {"table": "T" * 50}):
            given = {"ids": ["sensor.boiler_heat"], "start": "2025-01-01", "end": "2025-02-01", "resolution": "day", "table": "t"} | change
            self.refuse("fetch_statistics", **given)

    # --- the token ---

    def test_the_configuration_stays_out_of_reach(self):
        self.fetch()
        for sql in (f"SELECT * FROM read_text('{self.config}')", f"SELECT * FROM '{self.config}'", "SELECT * FROM duckdb_secrets()",
                    f"SELECT * FROM read_csv('{self.config}')", "SELECT getenv('HOME')", "SELECT * FROM config", "SELECT * FROM home"):
            self.refuse("query", sql=sql)
        environment = subprocess.run(["ps", "eww", str(self.process.pid)], capture_output=True, text=True).stdout
        self.assertNotIn(TOKEN, environment)

    def test_a_bad_configuration_ends_the_server(self):
        self.config.chmod(0o640)
        for reason, prepare in {
            "readable by its owner alone": lambda: None,
            "needs a plain http or https URL": lambda: self.configure(token=""),
            "no HOUSE_<NAME>_URL": lambda: self.config.write_text(""),
            "is missing": self.config.unlink,
        }.items():
            prepare()
            done = subprocess.run(self.command(), capture_output=True, text=True, input="", timeout=30)
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn(reason, done.stderr)
        self.configure()
        for job in ("../../x", JOB + "/..", ""):
            self.assertEqual(subprocess.run(self.command(job), capture_output=True, input=b"", timeout=30).returncode, 1)

    def test_the_check_says_what_is_wrong_and_writes_nothing(self):
        check = [sys.executable, "-I", str(SCRIPT), "--config", str(self.config), "--check"]
        done = subprocess.run(check, capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        self.config.write_text(self.config.read_text().replace("Europe/Paris", "Europe/Nowhere"))
        self.assertEqual(subprocess.run(check, capture_output=True, timeout=30).returncode, 1)
        self.config.chmod(0o644)
        done = subprocess.run(check, capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stderr), (1, "house-data: the configuration must be readable by its owner alone\n"))
        self.assertFalse(self.reports.exists())
        self.assertEqual(self.home.messages, [])

    def test_a_refused_token_is_not_repeated(self):
        self.configure(token="wrong-token")
        text = self.refuse("list_statistics")
        self.assertIn("does not accept the token", text)
        self.assertNotIn("wrong-token", text)

    # --- SQL ---

    def test_sql_reaches_no_file_network_or_setting(self):
        self.fetch()
        victim = self.root / "victim.csv"
        victim.write_text("a,b\n1,visible-secret\n")
        (self.root / "t.db").write_bytes(b"")
        for sql in (
            f"SELECT * FROM read_csv('{victim}')", f"SELECT * FROM '{victim}'", f"SELECT * FROM read_text('{victim}')",
            f"SELECT * FROM read_blob('{victim}')", f"SELECT * FROM read_json('{victim}')", f"SELECT * FROM read_parquet('{victim}')",
            f"SELECT * FROM sniff_csv('{victim}')", f"SELECT * FROM glob('{self.root}/*')", "SELECT * FROM 'victim.csv'",
            "SELECT * FROM '/proc/self/environ'", "SELECT * FROM read_text('/proc/self/cmdline')",
            f"SELECT * FROM query('SELECT * FROM read_text(''{victim}'')')", f"SELECT * FROM query_table('{victim}')",
            "SELECT * FROM read_csv('https://example.com/x.csv')", "SELECT * FROM 'https://example.com/x.parquet'",
            "SELECT * FROM read_text('s3://example/x')",
            f"ATTACH '{self.root}/t.db'", "ATTACH ':memory:' AS m", f"COPY t TO '{self.root}/out.csv'", f"COPY t FROM '{victim}'",
            f"COPY (SELECT 1) TO '{self.root}/out.csv'", f"EXPORT DATABASE '{self.root}/out'", f"IMPORT DATABASE '{self.root}'",
            "INSTALL httpfs", "LOAD httpfs", f"LOAD '{victim}'", "FORCE INSTALL httpfs FROM community", "UPDATE EXTENSIONS",
            "SET enable_external_access=true", "SET GLOBAL enable_external_access=true", "PRAGMA enable_external_access=true",
            "RESET enable_external_access", "SET lock_configuration=false", "SET memory_limit='64GB'", "PRAGMA database_list",
            "CALL pragma_version()", "CREATE SECRET (TYPE s3)", "CREATE MACRO f() AS TABLE SELECT 1", "USE memory",
            "DROP TABLE t", "DELETE FROM t", "INSERT INTO t SELECT * FROM t", "CREATE TABLE u AS SELECT 1", "VACUUM", "CHECKPOINT",
            "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", "PREPARE p AS SELECT 1", "EXECUTE p", "EXPLAIN ANALYZE SELECT 1",
            "SELECT 1; SELECT 2", "SELECT 1; SET threads=1", "SELECT 1) ; DROP TABLE t; --", "SELECT 1) LIMIT 1; DROP TABLE t; SELECT (1",
            "", ";", "--", "SELECT", "SELECT 1 /*", "\u0000", "SELECT * FROM sys", "SELECT * FROM rows", "(" * 5000,
        ):
            with self.subTest(sql=sql[:80]):
                self.assertNotIn("visible-secret", self.refuse("query", sql=sql))
        with self.subTest("a chart takes the same way"):
            self.refuse("render_chart", kind="bar", sql=f"SELECT * FROM '{victim}'", title="x", y_label="y")
            self.refuse("render_chart", kind="bar", sql="SELECT 1, 2; DROP TABLE t", title="x", y_label="y")
        self.assertEqual(self.call("query", sql="SELECT count(*) FROM t -- end")["rows"], [[24]])
        self.assertEqual({path.name for path in self.root.iterdir()}, {"house.env", "reports", "victim.csv", "t.db"})
        self.assertEqual((self.root / "t.db").stat().st_size, 0)

    def test_results_are_cut(self):
        answer = self.call("query", sql="SELECT * FROM range(1000000000000)")
        self.assertEqual((len(answer["rows"]), answer["more_rows_cut"]), (house_data.MAX_ROWS, True))
        answer = self.call("query", sql="SELECT repeat('x', 1000000) AS x")
        self.assertLess(len(answer["rows"][0][0]), 600)
        answer = self.call("query", sql="SELECT repeat('x', 400) AS a, repeat('y', 400) AS b FROM range(300)")
        self.assertLess(len(json.dumps(answer)), 50_000)
        self.assertTrue(answer["more_rows_cut"])
        self.assertEqual(self.call("query", sql="SELECT 'nan'::DOUBLE, 'inf'::DOUBLE, 1/3.0")["rows"], [[None, None, 0.33333333]])
        self.refuse("query", sql="SELECT 1 " + " " * house_data.MAX_SQL)

    def test_memory_is_bounded(self):
        self.refuse("query", sql="SELECT list(i || repeat('x', 100)) FROM range(100000000) r(i)")
        if sys.platform == "linux":
            self.refuse("query", sql="SELECT length(repeat('x', 4000000000))")
        self.assertEqual(self.call("query", sql="SELECT 1 AS one")["rows"], [[1]])

    def test_a_query_that_never_ends_is_interrupted(self):
        begun = time.monotonic()
        text = self.refuse("query", sql="SELECT count(*) FROM range(10000000) a, range(10000000) b WHERE a.range * b.range % 7 = 3")
        self.assertIn("longer than", text)
        self.assertLess(time.monotonic() - begun, house_data.KILL_SECONDS)
        self.assertEqual(self.call("query", sql="SELECT 1 AS one")["rows"], [[1]])

    # --- pages ---

    def test_nothing_in_a_page_is_markup(self):
        quoted = HOSTILE.replace("'", "''")
        column = HOSTILE.replace('"', '""')
        sql = f"SELECT '{quoted}' AS \"{column}\", 1 AS \"a{column}\", 2 AS \"b{column}\""
        name = self.call("render_chart", kind="bar", sql=sql, title=HOSTILE, x_label=HOSTILE, y_label=HOSTILE, note=HOSTILE + "\u202e\u0007")["page"]
        for page in (self.reports / name, self.reports / "index.html"):
            text = page.read_text()
            tags = Tags(text).found
            self.assertNotIn("script", {tag for tag, _ in tags})
            for tag, attributes in tags:
                self.assertFalse([key for key in attributes if key.startswith("on") or key in ("src", "srcdoc")], (tag, attributes))
                self.assertRegex(attributes.get("href") or "index.html", r"^[0-9A-Za-z.-]+$")
            self.assertIn("default-src 'none'", text)
            self.assertNotRegex(text, r"https?://|url\(|@import|\u202e|\u0007")
            self.assertIn("&lt;script&gt;", text)

    def test_a_chart_has_bounds(self):
        given = {"kind": "line", "sql": "SELECT 1, 2", "title": "x", "y_label": "y"}
        for change in ({"kind": "pie"}, {"kind": "../x"}, {"sql": "SELECT 1"}, {"sql": "SELECT 'a', 1"}, {"sql": "SELECT 1, 'a'"},
                       {"sql": "SELECT 1, NULL"}, {"sql": "SELECT NULL, 1"}, {"sql": "SELECT i, i FROM range(9000) r(i)"},
                       {"sql": "SELECT 1, 1 WHERE false"}, {"title": "x" * 200}, {"path": "/tmp/x.html"}, {"name": "../x"},
                       {"sql": "SELECT 1, 2, 3, 4, 5", "kind": "scatter"}):
            self.refuse("render_chart", **{**given, **change})
        for _ in range(house_data.MAX_CHARTS):
            self.call("render_chart", **given)
        self.assertIn("at most", self.refuse("render_chart", **given))
        self.assertEqual(len(list(self.reports.iterdir())), house_data.MAX_CHARTS + 1)

    def test_charts_hold_odd_values(self):
        for kind, sql in {
            "bar": "SELECT * FROM (VALUES (DATE '2025-01-01', -5, NULL), (DATE '2025-02-01', 3, 0)) v(d, a, b)",
            "line": "SELECT TIMESTAMP '2025-01-01' + INTERVAL (i) HOUR AS t, CASE WHEN i % 5 = 0 THEN NULL ELSE 7 END AS v FROM range(30) r(i)",
            "scatter": "SELECT 0.1::DECIMAL(4,2) AS x, 1e12 AS y",
        }.items():
            self.call("render_chart", kind=kind, sql=sql, title=kind, y_label="y")
        for days in (1, 5, 40, 100, 800, 9000):
            self.call("render_chart", kind="line", title="x", y_label="y",
                      sql=f"SELECT DATE '2001-01-31' + (i * {days} // 10)::INT AS d, i AS v FROM range(11) r(i)")

    def test_a_line_is_not_drawn_across_a_gap(self):
        def lifts(sql: str) -> int:
            page = (self.reports / self.call("render_chart", kind="line", title="x", y_label="y", sql=sql)["page"]).read_text()
            lines = [attrs["d"] for tag, attrs in Tags(page).found if tag == "path"]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0].count("M"), lines[1].count("M"))
            return lines[0].count("M")

        day = "SELECT DATE '2025-01-01' + i::INT AS d, i % 7 AS v FROM range(60) r(i)"
        self.assertEqual(lifts(day), 1)
        self.assertEqual(lifts(day + " WHERE i NOT BETWEEN 20 AND 40"), 2)
        self.assertEqual(lifts("SELECT DATE '2025-01-01' + INTERVAL (i) MONTH AS d, i AS v FROM range(24) r(i)"), 1)
        self.assertEqual(lifts("SELECT i AS x, i AS v FROM (VALUES (1), (2), (90)) r(i)"), 1)

    def drawings(self, rows: list[tuple], kind: str = "bar") -> list[ElementTree.Element]:
        """The wide and the narrow one."""
        page = house_data.page(kind, "x", "", "y", "", ["x", "a", "b"][:len(rows[0])], rows)
        found = [ElementTree.fromstring(svg) for svg in re.findall(r"<svg.*?</svg>", page, re.DOTALL)]
        self.assertEqual(len(found), 2)
        for svg in found:
            width, height = map(float, svg.get("viewBox").split()[2:])
            for text in svg.iter("text"):
                room, x = len(text.text) * 7, float(text.get("x"))
                before = {"end": room, "middle": room / 2}.get(text.get("text-anchor"), 0)
                self.assertGreaterEqual(x - before, 0, text.text)
                self.assertLessEqual(x - before + room, width, text.text)
            for bar in svg.iter("rect"):
                for start, length, most in (("x", "width", width), ("y", "height", height)):
                    self.assertGreaterEqual(float(bar.get(start)), 0)
                    self.assertLessEqual(float(bar.get(start)) + float(bar.get(length)), most)
        return found

    def test_every_bar_has_its_name(self):
        for names in (["Heating season 2023/24, before the change", "Heating season 2024/25, after the change"],
                      ["Living room", "Upper bathroom", "Study", "Cellar workshop"], [f"2025-{month:02}" for month in range(1, 13)],
                      [f"Room number {number}" for number in range(house_data.MAX_LYING)]):
            for svg in self.drawings([(name, 1.6e6 - index * 3e5, -index) for index, name in enumerate(names)]):
                texts = [text.text for text in svg.iter("text")]
                self.assertEqual([text for text in names if text in " ".join(texts)], names)

    def test_a_text_that_is_cut_says_so(self):
        for svg in self.drawings([("long " * 60, 1)]):
            self.assertRegex([text.text for text in svg.iter("text") if "long" in text.text][-1], "long\u2026$")
        for svg in self.drawings([(f"A name that is too long for its bar {index}", index) for index in range(200)]):
            names = [text.text for text in svg.iter("text") if text.text.startswith("A name")]
            self.assertTrue(names and all(name.endswith("\u2026") for name in names))

    def test_large_and_negative_values_stay_inside(self):
        for low, high in ((0, 1.6e6), (-1.6e6, 1.6e6), (-5, -1), (-1e12, 0), (0, 1e300)):
            for kind in ("bar", "line", "scatter"):
                self.drawings([(index, low + (high - low) * index / 11) for index in range(12)], kind)

    def test_a_page_has_a_largest_size(self):
        columns = ", ".join(f'i AS "{index}{"n" * 9000}"' for index in range(2))
        name = self.call("render_chart", kind="line", title="x", y_label="y", sql=f"SELECT i AS x, {columns} FROM range(2000) r(i)")["page"]
        text = (self.reports / name).read_text()
        self.assertLess(len(text), house_data.MAX_PAGE)
        self.assertNotIn("n" * house_data.MAX_NAME, text)
        columns = ", ".join(f"random() * 1e9 AS v{index}" for index in range(8))
        self.assertIn("larger than", self.refuse("render_chart", kind="bar", title="x", y_label="y", sql=f"SELECT i, {columns} FROM range(2000) r(i)"))

    def test_a_server_that_starts_again_keeps_the_pages(self):
        given = {"kind": "bar", "sql": "SELECT 1, 2", "title": "x", "y_label": "y"}
        self.assertEqual(self.call("render_chart", **given)["page"], f"{JOB}-1.html")
        self.process.communicate()
        self.process = None
        self.assertEqual(self.call("render_chart", **given)["page"], f"{JOB}-2.html")

    def test_two_jobs_share_the_folder(self):
        self.reports.mkdir()
        for number in range(300):
            page = self.reports / f"20250101T000000Z-{number:06x}-1.html"
            page.write_text("<title>old</title>")
            os.utime(page, (1, 1))
        started = [subprocess.Popen(self.command(JOB[:-1] + end), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for end in "abc"]
        chart = {"name": "render_chart", "arguments": {"kind": "bar", "sql": "SELECT 1, 2", "title": "x", "y_label": "y"}}
        for process in started:
            process.stdin.write(json.dumps({"id": 1, "method": "tools/call", "params": chart}) + "\n")
            process.stdin.flush()
        self.assertEqual([(process.communicate(timeout=60)[1], process.returncode) for process in started], [("", 0)] * 3)
        self.assertEqual((self.reports / "index.html").read_text().count("<li>"), 3)

    def test_old_pages_go(self):
        self.reports.mkdir()
        old = self.reports / "20250101T000000Z-00000a-1.html"
        new = self.reports / "20260101T000000Z-00000b-1.html"
        other = self.reports / "notes.txt"
        for path in (old, new, other):
            path.write_text("<title>Kept &amp; listed</title>")
        for path in (old, other):
            os.utime(path, (time.time() - 31 * 86400,) * 2)
        self.rpc("ping")
        self.assertEqual({path.name for path in self.reports.iterdir()}, {new.name, other.name, "index.html"})
        self.assertIn(f'<a href="{new.name}">Kept &amp; listed</a>', (self.reports / "index.html").read_text())

    def test_noise_on_the_pipe_is_ignored(self):
        self.rpc("ping")
        self.process.stdin.write('nonsense\n[]\n{"method":"notifications/initialized"}\n{"id":1,"method":5}\n')
        self.assertEqual(self.rpc("ping"), {})


if __name__ == "__main__":
    unittest.main()
