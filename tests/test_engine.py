"""Simulated mornings: no network, fake TomTom, fake phone."""

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from headsup.config import load
from headsup.engine import Engine
from headsup.notify import Notifier
from headsup.store import Store
from headsup.tomtom import Holdup, Route, TomTomError, parse_route

TZ = ZoneInfo("America/New_York")

CONFIG = """
[tomtom]
api_key = "test"
[settings]
data_dir = "{data}"
[home]
lat = 39.0
lon = -84.1
[places.mason]
name = "Mason"
lat = 39.3
lon = -84.3
[places.beechmont]
name = "Beechmont"
lat = 39.1
lon = -84.3
[places.milford]
name = "Milford"
days = ["sun"]
lat = 39.2
lon = -84.2
[[people]]
name = "Me"
places = ["mason"]
ntfy_topic = "me"
admin = true
[[people]]
name = "Wife"
places = ["beechmont", "milford"]
ntfy_topic = "wife"
summary = "only_if_slow"
"""


class FakeTomTom:
    def __init__(self):
        self.minutes = {"mason": 40, "milford": 20, "beechmont": 30}
        self.typical = {"mason": 40, "milford": 20, "beechmont": 30}
        self.asked = []
        self.fail = False
        self.calls = 0

    def geocode(self, address):
        raise AssertionError("should use lat/lon")

    def routes(self, origin, dest):
        self.calls += 1
        if self.fail:
            raise TomTomError("Couldn't reach TomTom: timeout")
        spot = origin if dest[0] == 39.0 else dest  # the drive home: look up by where it starts
        key = {39.3: "mason", 39.2: "milford", 39.1: "beechmont"}[spot[0]]
        self.asked.append(key)
        m = self.minutes[key]
        holdups = [Holdup("I-275", "a crash", (m - self.typical[key]) * 60)] if m - self.typical[key] >= 5 else []
        return [Route(m * 60, self.typical[key] * 60, 30 * 60, 0, 50000, "I-275 & I-71", holdups),
                Route((self.typical[key] + 25) * 60, (self.typical[key] + 3) * 60, 33 * 60, 0, 52000, "OH-32", [])]


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, person, title, message, priority="default", tags=None, kind="alert", click="", actions=None,
             icon="", sequence=""):
        self.sent.append((person.name, title, message, priority))
        self.extra = getattr(self, "extra", []) + [(click, [(a.label, a.background) for a in actions or []])]
        self.looks = getattr(self, "looks", []) + [(title, icon, sequence)]
        return True


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = Path(self.tmp.name) / "config.toml"
        p.write_text(CONFIG.format(data=self.tmp.name))
        self.cfg = load(p)
        self.tt = FakeTomTom()
        self.n = FakeNotifier()
        self.e = Engine(self.cfg, self.tt, self.n, Store(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def run_morning(self, day, start="07:00", end="09:30", changes=None):
        """Tick once a minute; changes = {"HH:MM": {"mason": minutes}}"""
        t = datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=TZ)
        stop = datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=TZ)
        while t < stop:
            for k, v in (changes or {}).get(t.strftime("%H:%M"), {}).items():
                self.tt.minutes[k] = v
            self.e.tick(t)
            t += timedelta(minutes=1)

    def titles(self, who=None):
        return [s[1] for s in self.n.sent if who is None or s[0] == who]

    def test_quiet_normal_morning(self):
        self.run_morning("2026-12-17")
        self.assertEqual(self.titles("Me"), ["🟢 All clear"])
        self.assertEqual(self.titles("Wife"), [])  # only_if_slow
        # Thursday: Mason + Beechmont (Milford is Sundays only), every 5 min for 2.5h = 2 * 30 checks
        self.assertEqual(self.tt.calls, 60)
        self.assertNotIn("milford", self.tt.asked)

    def test_milford_only_on_sunday(self):
        self.tt.minutes["milford"] = 40  # +20, would alert if checked
        self.run_morning("2026-12-19")   # Saturday
        self.assertNotIn("milford", self.tt.asked)
        self.run_morning("2026-12-20")   # Sunday
        self.assertIn("milford", self.tt.asked)
        self.assertIn("🔴 Heads up: Milford +20 min · leave 20 min early", self.titles("Wife"))

    def test_crash_alert_worse_and_clear(self):
        self.run_morning("2026-12-17", changes={
            "07:50": {"mason": 52},   # +12 -> alert
            "08:10": {"mason": 60},   # +20 -> worse
            "08:40": {"mason": 41},   # back to normal -> cleared
        })
        t = self.titles("Me")
        self.assertEqual(t[0], "🟢 All clear")
        self.assertIn("🔴 Mason +12 min · leave 12 min early", t)
        self.assertIn("🔺 Mason now +20 min · leave 20 min early", t)
        self.assertIn("🟢 Mason cleared up · 41 min", t)
        self.assertEqual(len(t), 4)
        alert = next(s for s in self.n.sent if s[1] == "🔴 Mason +12 min · leave 12 min early")
        self.assertEqual(alert[2], "52 min · usually 40 · 💥 Crash")
        self.assertEqual(alert[3], "high")
        # On the phone: the picture matches the signal, and the follow-ups replace the first alert
        looks = [(icon, seq) for title, icon, seq in self.n.looks if title in t]
        self.assertEqual([i for i, _ in looks], ["go", "late", "late", "go"])
        self.assertEqual(looks[0][1], "")  # the summary stands on its own
        self.assertTrue(looks[1][1] and looks[1][1] == looks[2][1] == looks[3][1])
        self.assertRegex(looks[1][1], r"^[A-Za-z0-9_-]{1,64}$")
        self.assertNotEqual(looks[1][1], Engine.alert_sequence(self.cfg.people[0], "mason", "2026-12-18"))

    def test_bad_address_looked_up_twice_an_hour_not_every_minute(self):
        lookups = []

        def geocode(address):
            lookups.append(address)
            raise TomTomError(f"TomTom couldn't find the address {address!r}")
        self.tt.geocode = geocode
        self.cfg.places["mason"].lat = self.cfg.places["mason"].lon = None
        self.cfg.places["mason"].address = "1 Nowhere Rd"
        self.e.coords.pop("mason", None)
        self.run_morning("2026-12-17", end="07:45")
        self.assertEqual(len(lookups), 1)
        self.assertIn("1 Nowhere Rd", self.e.resolve()[0])  # still reported, without asking TomTom again
        self.e.apply_config(self.cfg)  # saving settings looks again straight away
        self.assertEqual(len(lookups), 2)

    def test_slow_at_summary_time_no_double_alert(self):
        self.run_morning("2026-12-17", changes={"07:30": {"beechmont": 45}})  # +15 right at summary time
        self.assertEqual(self.titles("Wife"), ["🔴 Heads up: Beechmont +15 min · leave 15 min early"])
        self.assertIn("Beechmont 45 min (+15) · 💥 Crash", self.n.sent[-1][2] if self.n.sent[-1][0] == "Wife"
                      else next(s[2] for s in self.n.sent if s[0] == "Wife"))

    def test_small_wobble_no_alert(self):
        self.run_morning("2026-12-17", changes={"08:00": {"mason": 46}, "08:20": {"mason": 40}})
        self.assertEqual(self.titles("Me"), ["🟢 All clear"])

    def test_outside_window_no_calls(self):
        self.run_morning("2026-12-17", start="10:00", end="23:59")
        self.assertEqual(self.tt.calls, 0)
        self.assertEqual(self.n.sent, [])

    def test_outage_tells_admin_once(self):
        self.tt.fail = True
        self.run_morning("2026-12-17")
        down = [s for s in self.n.sent if s[1] == "🚨 Headsup can't get traffic data"]
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0][0], "Me")

    def test_learns_your_normal(self):
        # TomTom thinks Mason is normally 40, but it's really 50 every day for us
        self.tt.typical["mason"] = 40
        self.tt.minutes["mason"] = 50
        for d in range(17, 24):
            self.run_morning(f"2026-12-{d}")
        self.n.sent.clear()
        self.run_morning("2026-12-24")
        self.assertEqual(self.titles("Me"), ["🟢 All clear"])
        self.assertEqual(self.e.state.latest["mason"].normal_source, "yours")


class ButtonsTest(EngineTest):
    def test_directions_snooze_and_details(self):
        self.e.cfg.settings.public_url = "http://box:8095"
        self.run_morning("2026-12-17", changes={"07:50": {"mason": 52}})
        click, acts = self.n.extra[[s[1] for s in self.n.sent].index("🔴 Mason +12 min · leave 12 min early")]
        self.assertTrue(click.startswith("https://www.google.com/maps/dir/?api=1&destination=39.300000%2C-84.300000"))
        self.assertEqual(acts, [("Directions", False), ("Snooze today", True), ("Details", False)])

    def test_no_server_buttons_without_address(self):
        self.run_morning("2026-12-17", end="07:31")
        self.assertEqual(self.n.extra[0][1], [("Directions", False)])

    def test_snooze_stops_today_only(self):
        me = self.cfg.people[0]
        self.assertIsNone(self.e.snooze("Me", "2026-12-17", "wrong"))
        self.assertIs(self.e.snooze("Me", "2026-12-17", self.e.snooze_token("Me", "2026-12-17")), me)
        self.assertEqual(self.titles("Me"), ["💤 Snoozed for today"])
        self.run_morning("2026-12-17", changes={"07:50": {"mason": 52}})
        self.assertEqual(self.titles("Me"), ["💤 Snoozed for today"])
        self.assertNotIn("mason", self.tt.asked)  # nobody else watches Mason, so no checks either
        self.run_morning("2026-12-18", changes={"07:00": {"mason": 40}})
        self.assertEqual(self.titles("Me")[-1], "🟢 All clear")


class NtfyTest(unittest.TestCase):
    """What actually goes to the ntfy server, with the network faked."""

    def setUp(self):
        from types import SimpleNamespace
        from headsup.config import NtfyConfig
        self.n = Notifier(SimpleNamespace(ntfy=NtfyConfig()))
        self.n.retry_wait = 0
        self.posts = []

    def answers(self, *codes):
        codes = list(codes)

        def post(msg):
            self.posts.append(dict(msg))
            code = codes.pop(0)
            return code, "" if code == 200 else f"HTTP {code}"
        self.n._post = post

    def test_icon_and_sequence(self):
        self.answers(200, 200)
        self.assertTrue(self.n._ntfy("t", "🔴 Work +12 min", "52 min", "high", [], icon="late", sequence="hu~1"))
        self.assertTrue(self.posts[0]["icon"].endswith("/headsup/web/icon-late.png"))
        self.assertEqual(self.posts[0]["sequence_id"], "hu-1")
        self.n._ntfy("t", "x", "y", "default", [], icon="nonsense")
        self.assertTrue(self.posts[1]["icon"].endswith("/icon-info.png"))
        self.assertNotIn("sequence_id", self.posts[1])

    def test_older_server_gets_it_without_sequence(self):
        self.answers(400, 200)
        self.assertTrue(self.n._ntfy("t", "x", "y", "high", [], sequence="hu1"))
        self.assertEqual(["sequence_id" in p for p in self.posts], [True, False])

    def test_retries_a_network_hiccup_once(self):
        self.answers(0, 200)
        self.assertTrue(self.n._ntfy("t", "x", "y", "high", []))
        self.answers(503, 503)
        self.assertFalse(self.n._ntfy("t", "x", "y", "high", []))
        self.assertEqual(len(self.posts), 4)

    def test_no_retry_when_the_topic_is_refused(self):
        self.answers(403)
        self.assertFalse(self.n._ntfy("t", "x", "y", "high", []))
        self.assertEqual(len(self.posts), 1)

    def test_address_country(self):
        from headsup.tomtom import countries
        self.assertEqual(countries("US", "America/Chicago"), "US")
        self.assertEqual(countries("UK", "Europe/London"), "GB")
        self.assertEqual(countries("", "America/Toronto"), "US,CA")
        self.assertEqual(countries("", "Europe/Berlin"), "")


class CardsTest(unittest.TestCase):
    @staticmethod
    def check(*minutes, normal=30):
        from types import SimpleNamespace
        routes = [Route(m * 60, None, None, 0, 1000, f"R{i}") for i, m in enumerate(minutes)]
        best = min(routes, key=lambda r: r.travel_s)
        return SimpleNamespace(best=best, routes=routes, normal_s=normal * 60, excess_min=round((best.travel_s - normal * 60) / 60))

    def test_one_line_with_icons(self):
        from headsup import cards
        c = self.check(42, 44)
        c.best.holdups = [Holdup("I-71", "a crash", 600), Holdup("I-71", "a hazard", 120), Holdup("US-22", "a crash", 60)]
        self.assertEqual(cards.slow("Work", c, None, (1, "🌁 Fog")).body, "42 min · usually 30 · 💥 Crash · 🌁 Fog")

    def test_many_places_get_a_signal_each(self):
        from headsup import cards
        c = cards.summary([("Gym", self.check(31), {"leave_by": "07:00", "arrive_by": "07:30"}),
                           ("Work", self.check(45), None)], 8, (1, "🌁 Fog"))
        self.assertEqual(c.title, "🔴 Heads up: Work +15 min · leave 15 min early")
        self.assertEqual(c.body, "🟢 Gym 31 min · leave 7:00 AM · 🌁 Fog\n🔴 Work 45 min (+15)")


class FakeWeather:
    def __init__(self):
        self.by_day = {}  # date -> (severity, text): the evening heads-up
        self.icons = {}   # date -> (severity, icons): during the drive
        self.asked = []

    def hazard(self, lat, lon, tz, day, start, end, fahrenheit):
        self.asked.append((day, start, end))
        return self.by_day.get(day)

    def sky(self, lat, lon, tz, day, start, end, fahrenheit):
        return self.icons.get(day)


class WeatherInAlertsTest(EngineTest):
    def setUp(self):
        super().setUp()
        self.w = FakeWeather()
        self.e.weather = self.w

    def test_weather_icon_without_words(self):
        self.w.icons[date(2026, 12, 17)] = (0, "☀️")
        self.run_morning("2026-12-17")
        self.assertEqual(self.n.sent[0][1:3], ("🟢 All clear", "Mason 40 min · ☀️"))
        self.assertEqual(self.titles("Wife"), [])  # only_if_slow: sunshine isn't news

    def test_bad_weather_icons_in_alerts(self):
        self.w.icons[date(2026, 12, 17)] = (3, "❄️ Snow · 🌬️ Windy")
        self.run_morning("2026-12-17", changes={"07:50": {"mason": 52}})
        self.assertEqual(self.n.sent[0][1:3], ("🟢 All clear", "Mason 40 min · ❄️ Snow · 🌬️ Windy"))
        self.assertEqual(self.titles("Wife"), ["🟢 All clear"])  # only_if_slow, but snow counts
        alert = next(s for s in self.n.sent if s[1] == "🔴 Mason +12 min · leave 12 min early")
        self.assertEqual(alert[2], "52 min · usually 40 · 💥 Crash · ❄️ Snow · 🌬️ Windy")

    def test_evening_heads_up_for_snow_only(self):
        self.w.by_day[date(2026, 12, 17)] = (3, "Snow likely 6–9am")
        self.run_morning("2026-12-16", start="19:55", end="20:10")
        me = [s for s in self.n.sent if s[0] == "Me"]
        self.assertEqual([s[1] for s in me], ["❄️ Tomorrow: snow likely 6–9am"])
        self.assertEqual(me[0][2], "Mason · allow extra time")
        self.assertEqual(self.n.extra[0][1], [])  # no wake-up set up, no public address: no buttons
        self.assertEqual(self.w.asked[0][0], date(2026, 12, 17))
        self.n.sent.clear()
        self.w.by_day[date(2026, 12, 18)] = (2, "Heavy rain likely 7–9am")  # not worth a message the night before
        self.run_morning("2026-12-17", start="19:55", end="20:10")
        self.assertEqual(self.n.sent, [])

    def test_no_evening_heads_up_without_a_drive_tomorrow(self):
        self.e.cfg.settings.days_off = ["2026-12-19"]  # a day off: no drive tomorrow
        self.w.by_day[date(2026, 12, 19)] = (4, "Freezing rain likely 7–9am")
        self.run_morning("2026-12-18", start="19:55", end="20:10")
        self.assertEqual(self.titles("Me"), [])


class ParseTest(unittest.TestCase):
    def test_parse_tomtom_route(self):
        raw = {
            "summary": {"lengthInMeters": 50000, "travelTimeInSeconds": 3000,
                        "trafficDelayInSeconds": 600, "historicTrafficTravelTimeInSeconds": 2500,
                        "noTrafficTravelTimeInSeconds": 2200},
            "guidance": {"instructions": [
                {"routeOffsetInMeters": 0, "pointIndex": 0, "street": "Redleaf Dr"},
                {"routeOffsetInMeters": 1000, "pointIndex": 10, "roadNumbers": ["OH-32"]},
                {"routeOffsetInMeters": 12000, "pointIndex": 100, "roadNumbers": ["I-275"]},
                {"routeOffsetInMeters": 40000, "pointIndex": 300, "roadNumbers": ["I-71"]},
                {"routeOffsetInMeters": 49000, "pointIndex": 390, "street": "Reading Rd"},
            ]},
            "sections": [
                {"sectionType": "TRAFFIC", "startPointIndex": 150, "endPointIndex": 180,
                 "simpleCategory": "JAM", "delayInSeconds": 540, "tec": {"causes": [{"mainCauseCode": 2}]}},
                {"sectionType": "TRAFFIC", "startPointIndex": 310, "delayInSeconds": 30, "simpleCategory": "JAM"},
            ],
        }
        r = parse_route(raw)
        self.assertEqual(r.via, "I-275 & OH-32")
        self.assertEqual(r.typical_s, 2500)
        self.assertEqual(len(r.holdups), 1)
        self.assertEqual((r.holdups[0].road, r.holdups[0].what), ("I-275", "a crash"))


if __name__ == "__main__":
    unittest.main()


TRIPS = """
[tomtom]
api_key = "test"
[settings]
data_dir = "{data}"
[home]
lat = 39.0
lon = -84.1
[places.mason]
name = "Mason"
lat = 39.3
lon = -84.3
[places.milford]
name = "Milford"
lat = 39.2
lon = -84.2
[[people]]
name = "Me"
ntfy_topic = "me"
trips = [
  {{ place = "mason", days = ["mon", "tue", "wed", "thu", "fri"], from = "07:00", until = "08:00" }},
  {{ place = "milford", days = ["sat"], from = "16:00", until = "17:00" }},
]
"""


class TripBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.toml"
        self.path.write_text(TRIPS.format(data=self.tmp.name))
        self.tt, self.n = FakeTomTom(), FakeNotifier()
        self.e = Engine(load(self.path), self.tt, self.n, Store(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def run_day(self, day, start, end):
        t = datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=TZ)
        while t < datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=TZ):
            self.e.tick(t)
            t += timedelta(minutes=1)


class TripTest(TripBase):
    """Each person picks, per place, the days and the times to watch."""

    def test_each_trip_has_its_own_days_and_times(self):
        self.run_day("2026-12-17", "06:00", "18:00")  # Thursday
        self.assertEqual(set(self.tt.asked), {"mason"})
        self.assertEqual(self.tt.calls, 12)  # 07:00-08:00 every 5 min
        self.tt.asked.clear()
        self.run_day("2026-12-19", "06:00", "18:00")  # Saturday
        self.assertEqual(set(self.tt.asked), {"milford"})

    def test_old_config_becomes_trips(self):
        p = Path(self.tmp.name) / "old.toml"
        p.write_text(CONFIG.format(data=self.tmp.name))
        wife = load(p).people[1]
        self.assertEqual([(t.place, sorted(t.days)) for t in wife.trips],
                         [("beechmont", list(range(7))), ("milford", [6])])  # Milford was Sunday-only

    def test_settings_page_round_trip(self):
        from headsup import configio
        import tomllib
        raw = tomllib.loads(self.path.read_text())
        ui, _ = configio.to_ui(raw)
        trip = ui["people"][0]["trips"][1]
        self.assertEqual({k: trip[k] for k in ("place", "days", "mode", "from", "until")},
                         {"place": "milford", "days": ["sat"], "mode": "window", "from": "16:00", "until": "17:00"})
        ui["people"][0]["trips"][1]["days"] = ["sat", "sun"]
        new = configio.from_ui(ui, raw)
        text = configio.dump(new)
        self.assertIn('{ place = "milford", days = ["sat", "sun"], mode = "window", from = "16:00", until = "17:00" }', text)
        self.assertEqual(sorted(load_text(text, self.tmp.name).people[0].trips[1].days), [5, 6])

    def test_bad_trip_rejected(self):
        from headsup import configio
        import tomllib
        from headsup.config import ConfigError
        raw = tomllib.loads(self.path.read_text())
        ui, _ = configio.to_ui(raw)
        ui["people"][0]["trips"][0]["until"] = "06:00"
        with self.assertRaisesRegex(ConfigError, "'from' must be before 'until'"):
            configio.from_ui(ui, raw)


def load_text(text, folder):
    p = Path(folder) / "roundtrip.toml"
    p.write_text(text)
    return load(p)


class MessageTest(TripBase):
    """The admin's own message from the settings page."""

    def test_send_to_chosen_people(self):
        from types import SimpleNamespace
        from headsup.status import send_message
        app = SimpleNamespace(engine=self.e)
        r = send_message(app, {"to": ["Me"], "title": "Hi", "message": "Snow tomorrow", "priority": "high"})
        self.assertTrue(r["ok"])
        self.assertEqual(self.n.sent, [("Me", "Hi", "Snow tomorrow", "high")])
        self.assertFalse(send_message(app, {"to": ["Me"], "message": "  "})["ok"])
        self.assertFalse(send_message(app, {"to": ["Nobody"], "message": "x"})["ok"])


ARRIVE = TRIPS.replace('''trips = [
  {{ place = "mason", days = ["mon", "tue", "wed", "thu", "fri"], from = "07:00", until = "08:00" }},
  {{ place = "milford", days = ["sat"], from = "16:00", until = "17:00" }},
]''', '''trips = [
  {{ place = "mason", days = ["mon", "tue", "wed", "thu", "fri"], mode = "arrive", arrive_by = "08:00", lead = 30 }},
  {{ place = "mason", direction = "home", days = ["thu"], mode = "window", from = "17:00", until = "17:30" }},
  {{ place = "milford", date = "2026-12-19", mode = "arrive", arrive_by = "12:00" }},
]
summary_at = "06:00"''')


class ArriveByTest(TripBase):
    """Arrive-by trips, drives home, one-off trips, pauses and days off."""

    def setUp(self):
        super().setUp()
        self.path.write_text(ARRIVE.format(data=self.tmp.name))
        self.e.apply_config(load(self.path))

    def test_arrive_by_watches_before_usual_leave_time(self):
        self.run_day("2026-12-17", "05:00", "09:00")
        # Mason usually 40 min, arrive 08:00 -> leave 07:20; watch 06:50-07:30 (the first guess is 30 min)
        times = sorted({t for t in self.tt.asked})
        self.assertEqual(times, ["mason"])
        summary = next(s for s in self.n.sent if s[1].startswith("🟢 All clear"))
        self.assertEqual(summary[1], "🟢 All clear · leave by 7:20 AM")
        self.assertEqual(summary[2], "Mason 40 min")

    def test_leave_by_in_alert(self):
        self.tt.minutes["mason"] = 55  # +15
        self.run_day("2026-12-17", "06:00", "08:00")
        summary = next(s for s in self.n.sent if s[1].startswith("🔴 Heads up"))
        self.assertEqual(summary[1], "🔴 Heads up: Mason +15 min · leave by 7:05 AM")
        self.e.store.put("day:2026-12-18:summary:Me", True)  # next day: no summary, so a plain alert
        self.run_day("2026-12-18", "06:00", "08:00")
        alert = next(s for s in self.n.sent if s[1].startswith("🔴 Mason"))
        self.assertEqual(alert[1], "🔴 Mason +15 min · leave by 7:05 AM")

    def test_drive_home_goes_the_other_way(self):
        seen = []
        real = self.tt.routes
        self.tt.routes = lambda o, d: (seen.append((o, d)), real(o, d))[1]
        self.run_day("2026-12-17", "17:00", "17:30")
        self.assertTrue(seen and all(d == self.e.coords["home"] for _, d in seen))
        self.assertIn("mason~home", self.e.state.latest)
        self.assertEqual(self.e._name("mason~home"), "Mason → Home")

    def test_one_off_trip_only_on_its_date(self):
        self.run_day("2026-12-26", "10:00", "12:00")  # a later Saturday
        self.assertNotIn("milford", self.tt.asked)
        self.run_day("2026-12-19", "10:00", "12:00")
        self.assertIn("milford", self.tt.asked)

    def test_pause_and_days_off(self):
        text = self.path.read_text()
        self.path.write_text(text.replace('ntfy_topic = "me"', 'ntfy_topic = "me"\npaused_until = "2026-12-17"'))
        self.e.apply_config(load(self.path))
        self.run_day("2026-12-17", "05:00", "09:00")
        self.assertEqual(self.tt.calls, 0)
        self.path.write_text(text.replace('data_dir', 'holidays = "US"\ndata_dir'))
        self.e.apply_config(load(self.path))
        self.run_day("2026-12-25", "05:00", "09:00")  # Christmas, a Friday
        self.assertEqual(self.tt.calls, 0)
        self.assertEqual(self.e.day_off(datetime(2026, 12, 25).date()), "Christmas Day")

    def test_sent_log_and_history(self):
        store = self.e.store
        self.e.notifier = Notifier(self.e.cfg, on_sent=store.log_sent)
        self.e.notifier._ntfy = lambda *a: True
        self.run_day("2026-12-17", "06:00", "08:00")
        self.assertEqual(store.sent()[0]["kind"], "summary")
        h = store.history("mason", datetime.fromisoformat("2026-12-17T09:00").replace(tzinfo=TZ))
        self.assertEqual(h["days"][0]["date"], "2026-12-17")
        self.assertTrue(h["days"][0]["points"])


WAKE = ARRIVE.replace('summary_at = "06:00"', 'summary_at = "06:00"\nwake = true\nwake_at = "06:50"\nready = 25', 1)


class WakeTest(TripBase):
    """Wake people up early when traffic means they must leave sooner than usual."""

    def setUp(self):
        super().setUp()
        self.path.write_text(WAKE.format(data=self.tmp.name))
        self.e.apply_config(load(self.path))
        self.at = []
        real = self.n.send
        self.n.send = lambda person, title, *a, **k: (self.at.append((self.e._now_for_test, title)), real(person, title, *a, **k))[1]
        tick = self.e.tick
        def timed(t):
            self.e._now_for_test = t.strftime("%H:%M")
            tick(t)
        self.e.tick = timed

    def wakes(self):
        return [s for s in self.n.sent if s[1].startswith("⏰")]

    def test_normal_traffic_keeps_the_usual_alarm(self):
        # 40 min drive, arrive 08:00 -> leave 07:20, up at 06:55: later than the usual 06:50
        self.run_day("2026-12-17", "04:00", "09:00")
        self.assertEqual(self.wakes(), [])

    def test_wake_me_early_button(self):
        me = self.e.cfg.people[0]
        self.e.cfg.settings.public_url = "http://box:8095"
        self.e.weather = FakeWeather()
        self.e.weather.by_day[date(2026, 12, 18)] = (3, "Snow likely 6–9am")
        self.run_day("2026-12-17", "19:55", "20:05")
        evening = next(s for s in self.n.sent if s[1] == "❄️ Tomorrow: snow likely 6–9am")
        self.assertIn("Wake-up is on", evening[2])
        self.assertEqual(self.n.extra[-1][1], [("⏰ Wake me 20 min early", True), ("Details", False)])
        self.assertIsNone(self.e.wake_early(me.name, "2026-12-18", "bad"))
        self.e.wake_early(me.name, "2026-12-18", self.e.snooze_token(me.name, "2026-12-18", "early"))
        self.assertEqual(self.n.sent[-1][1], "⏰ Alarm set · 6:30 AM tomorrow")
        self.n.sent.clear()
        self.run_day("2026-12-18", "04:00", "09:00")  # normal traffic, but up 20 min early anyway
        w = self.wakes()
        self.assertEqual(len(w), 1)
        self.assertIn("20 min before your 6:50 AM alarm", w[0][2])
        when = next(t for t, title in self.at if title.startswith("⏰ Wake up"))
        self.assertTrue("06:28" <= when <= "06:30", when)

    def test_slow_traffic_wakes_early_once(self):
        self.tt.minutes["mason"] = 55  # leave 07:05 -> get up 06:40, 10 min early
        self.run_day("2026-12-17", "04:00", "09:00")
        w = self.wakes()
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0][3], "urgent")
        self.assertIn("leave by 7:05 AM", w[0][1])
        self.assertIn("⏰ 10 min before your 6:50 AM alarm", w[0][2])
        when = next(t for t, title in self.at if title.startswith("⏰"))
        self.assertTrue("06:35" <= when <= "06:40", when)
        self.assertFalse(any(s[1].startswith("🔴 Mason") for s in self.n.sent))  # no second alert for the same slowdown

    def test_no_wake_up_when_paused_or_off(self):
        self.tt.minutes["mason"] = 55
        self.run_day("2026-12-19", "04:00", "09:00")  # Saturday: no weekday trip
        self.e.cfg.people[0].paused_until = date(2026, 12, 31)
        self.run_day("2026-12-17", "04:00", "09:00")
        self.assertEqual(self.wakes(), [])

    def test_plan_for_the_iphone_shortcut(self):
        self.tt.minutes["mason"] = 70
        t = datetime.fromisoformat("2026-12-17T05:30").replace(tzinfo=TZ)
        c = self.e.check_place("mason", t)
        plan = self.e.wake_plan(self.e.cfg.people[0], t, c)
        drive = c.best.travel_s // 60  # get up = 08:00 - drive - 25 min ready
        up = datetime(2026, 12, 17, 8, 0) - timedelta(minutes=drive + 25)
        self.assertEqual((plan["alarm"], plan["early"]), (up.strftime("%H:%M"), True))
        self.assertEqual(plan["minutes_early"], 50 - (up.hour * 60 + up.minute - 360))
