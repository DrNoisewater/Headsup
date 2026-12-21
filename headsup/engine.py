"""The decision-making: when to check, what counts as slow, who gets told."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time as clock
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from . import cards
from .cards import Action, Card, mins
from .config import Config, Person, Place, Trip
from .notify import Notifier
from .store import Store
from .tomtom import Route, TomTomError, countries

log = logging.getLogger("headsup.engine")


def hhmm(t: time | datetime) -> str:
    return t.strftime("%H:%M")


@dataclass
class Check:
    place: str          # route key: "work" (home -> work) or "work~home" (work -> home)
    when: datetime
    routes: list[Route]
    normal_s: int
    normal_source: str  # "yours" (learned) or "tomtom" (historic)

    @property
    def best(self) -> Route:
        return min(self.routes, key=lambda r: r.travel_s)

    @property
    def excess_min(self) -> int:
        return mins(self.best.travel_s - self.normal_s)


@dataclass
class State:
    latest: dict[str, Check] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    fail_streak: int = 0
    last_ok: datetime | None = None


def holiday_name(country: str, day: date) -> str | None:
    if not country:
        return None
    try:
        from .holidays import holiday_name as lookup
    except ImportError:  # pragma: no cover
        return None
    return lookup(country, day)


class Engine:
    def __init__(self, cfg: Config, provider, notifier: Notifier, store: Store, weather=None):
        self.cfg = cfg
        self.provider = provider
        self.notifier = notifier
        self.store = store
        self.weather = weather  # optional headsup.weather.Weather
        self.state = State()
        self.coords: dict[str, tuple[float, float]] = {}
        self.labels: dict[str, str] = {}
        self.geo_failed: dict[str, tuple[float, str]] = {}  # place key -> (when to try again, the problem)
        self.lock = threading.RLock()  # the settings page swaps config while the loop runs
        self._provider_settings()

    def _provider_settings(self):
        if hasattr(self.provider, "key"):
            self.provider.key = self.cfg.tomtom_key
        if hasattr(self.provider, "country"):
            self.provider.country = countries(self.cfg.settings.holidays, self.cfg.settings.timezone)

    def apply_config(self, cfg: Config) -> list[str]:
        """Switch to new settings without a restart. Returns address problems."""
        with self.lock:
            old = {p.key: p for p in [self.cfg.home, *self.cfg.places.values()]}
            new = {p.key: p for p in [cfg.home, *cfg.places.values()]}
            for key in list(self.coords):
                o, n = old.get(key), new.get(key)
                if not n or (o.address, o.lat, o.lon) != (n.address, n.lat, n.lon):
                    self.coords.pop(key, None)
                    self.labels.pop(key, None)
                    for route in [r for r in self.state.latest if r.split("~")[0] == key]:
                        self.state.latest.pop(route, None)
                        self.state.errors.pop(route, None)
                    self.state.errors.pop(key, None)
            if self.cfg.home.key not in self.coords:  # home moved: every drive time changed
                self.state.latest.clear()
            self.geo_failed.clear()  # a new address or key: look again straight away
            self.cfg = cfg
            self.notifier.cfg = cfg
            self._provider_settings()
            return self.resolve()

    # ------------------------------------------------------------------ setup
    def _locate(self, place: Place) -> tuple[float, float]:
        if place.lat is not None and place.lon is not None:
            self.labels[place.key] = place.address or f"{place.lat},{place.lon}"
            return place.lat, place.lon
        cached = self.store.geocode_get(place.address)
        if cached:
            self.labels[place.key] = cached[2]
            return cached[0], cached[1]
        lat, lon, label = self.provider.geocode(place.address)
        self.store.geocode_put(place.address, lat, lon, label)
        self.labels[place.key] = label
        log.info("Found %s -> %s (%.5f, %.5f)", place.address, label, lat, lon)
        return lat, lon

    GEOCODE_RETRY_S = 30 * 60  # an address TomTom can't find is looked up again this often, not every minute

    def resolve(self) -> list[str]:
        """Geocode home and every place. Returns problems (empty list = all good)."""
        problems = []
        for place in [self.cfg.home, *self.cfg.places.values()]:
            if place.key in self.coords:
                continue
            failed = self.geo_failed.get(place.key)
            if failed and clock.monotonic() < failed[0]:
                problems.append(failed[1])
                continue
            try:
                self.coords[place.key] = self._locate(place)
                self.geo_failed.pop(place.key, None)
            except TomTomError as e:
                problems.append(f"{place.name}: {e}")
                self.geo_failed[place.key] = (clock.monotonic() + self.GEOCODE_RETRY_S, problems[-1])
        return problems

    # ------------------------------------------------------------- schedule
    def day_off(self, day: date) -> str | None:
        """Why today is a day off (public holiday or a household day off), else None."""
        s = self.cfg.settings
        if day.isoformat() in s.days_off:
            return "Day off"
        return holiday_name(s.holidays, day)

    def usual_s(self, trip: Trip, now: datetime) -> int | None:
        """Usual drive time for a trip's route, used to work out when to watch an arrive-by trip."""
        c = self.state.latest.get(trip.route)
        if c and c.when.date() == now.date():
            return c.normal_s
        if trip.arrive_by:
            at = now.replace(hour=trip.arrive_by.hour, minute=trip.arrive_by.minute) - timedelta(minutes=30)
            learned = self.store.my_normal(at, trip.route)
            if learned:
                return learned
        return self.store.last_typical(trip.route)

    def trips_now(self, person: Person, now: datetime) -> list[Trip]:
        """This person's trips being watched right now."""
        if person.paused(now.date()):
            return []
        off = bool(self.day_off(now.date()))
        return [t for t in person.trips if t.active(now, off, self.usual_s(t, now))]

    def places_now(self, person: Person, now: datetime) -> list[str]:
        """Route keys this person is watching right now."""
        return list(dict.fromkeys(t.route for t in self.trips_now(person, now)))

    def routes(self) -> list[str]:
        """Every route anyone drives: each place, plus the drive home where a trip uses it."""
        homes = {t.route for p in self.cfg.people for t in p.trips if t.direction == "home"}
        out = []
        for key in self.cfg.places:
            out.append(key)
            if f"{key}~home" in homes:
                out.append(f"{key}~home")
        return out

    def leave_info(self, route: str, now: datetime, check: Check | None = None) -> list[dict]:
        """For arrive-by trips on this route today: when to leave now vs usually."""
        c = check or self.state.latest.get(route)
        out = []
        off = bool(self.day_off(now.date()))
        for p in self.cfg.people:
            if p.paused(now.date()):
                continue
            for t in p.trips:
                if t.route != route or t.mode != "arrive" or not t.arrive_by or not t.runs_on(now.date(), off):
                    continue
                arrive = now.replace(hour=t.arrive_by.hour, minute=t.arrive_by.minute, second=0, microsecond=0)
                usual = self.usual_s(t, now)
                out.append({
                    "person": p.name, "arrive_by": hhmm(t.arrive_by),
                    "leave_by": hhmm(arrive - timedelta(seconds=c.best.travel_s)) if c else None,
                    "usual_leave": hhmm(arrive - timedelta(seconds=usual)) if usual else None,
                })
        return out

    # ---------------------------------------------------------------- wake-up
    WAKE_LOOKAHEAD = 150  # minutes before someone's usual alarm to start checking their drive
    WAKE_MARGIN = 5       # only wake people early for at least this many minutes

    def wake_trip(self, person: Person, now: datetime) -> Trip | None:
        """Today's first arrive-by drive from home after the usual alarm: the one the wake-up is for."""
        if not person.wake or not person.wake_at or person.paused(now.date()):
            return None
        off = bool(self.day_off(now.date()))
        trips = [t for t in person.trips if t.mode == "arrive" and t.arrive_by and t.direction == "to"
                 and t.arrive_by > person.wake_at and t.runs_on(now.date(), off)]
        return min(trips, key=lambda t: t.arrive_by, default=None)

    def wake_window(self, person: Person, now: datetime) -> bool:
        """True while it's worth checking traffic to decide whether to wake this person early."""
        if not self.wake_trip(person, now):
            return False
        usual = now.replace(hour=person.wake_at.hour, minute=person.wake_at.minute, second=0, microsecond=0)
        return usual - timedelta(minutes=self.WAKE_LOOKAHEAD) <= now < usual

    def wake_plan(self, person: Person, now: datetime, check: Check | None = None) -> dict | None:
        """When this person should get up today, from the latest drive time. None if wake-up is off."""
        t = self.wake_trip(person, now)
        if not t:
            return None
        c = check or self.state.latest.get(t.route)
        if c and c.when.date() != now.date():
            c = None
        usual = now.replace(hour=person.wake_at.hour, minute=person.wake_at.minute, second=0, microsecond=0)
        arrive = now.replace(hour=t.arrive_by.hour, minute=t.arrive_by.minute, second=0, microsecond=0)
        plan = {"person": person.name, "place": self._name(t.route), "route": t.route,
                "usual": hhmm(usual), "alarm": hhmm(usual), "early": False, "minutes_early": 0,
                "arrive_by": hhmm(arrive), "leave_by": None, "ready": person.ready,
                "drive": mins(c.best.travel_s) if c else None, "normally": mins(c.normal_s) if c else None,
                "checked": c.when.isoformat(timespec="minutes") if c else None,
                "sent": bool(self.store.get(f"day:{now.date().isoformat()}:wake:{person.name}"))}
        buffer = int(self.store.get(f"day:{now.date().isoformat()}:early:{person.name}") or 0)
        if buffer:  # asked for the night before, from the weather heads-up
            plan.update(alarm=hhmm(usual - timedelta(minutes=buffer)), early=True, minutes_early=buffer)
        if c:
            leave = arrive - timedelta(seconds=c.best.travel_s)
            wake = (leave - timedelta(minutes=person.ready)).replace(second=0, microsecond=0)
            plan["leave_by"] = hhmm(leave)
            early = int((usual - wake).total_seconds() // 60)
            if early >= self.WAKE_MARGIN and early > plan["minutes_early"]:
                plan.update(alarm=hhmm(wake), early=True, minutes_early=early)
        return plan

    def _maybe_wake(self, person: Person, c: Check, now: datetime, today: str):
        """Send the wake-up alarm once, when it's time to get up early."""
        key = f"day:{today}:wake:{person.name}"
        if self.store.get(key):
            return
        plan = self.wake_plan(person, now, c)
        if not plan or not plan["early"]:
            return
        h, m = (int(x) for x in plan["alarm"].split(":"))
        wake = now.replace(hour=h, minute=m, second=0, microsecond=0)
        # Checks run every few minutes: go off at the check nearest the wake time, never later.
        if now + timedelta(minutes=self.cfg.settings.poll_minutes / 2) < wake:
            return
        self._send(person, cards.wake(plan, c, self.weather_info(person, now)), c.place, today)
        self.store.put(key, plan["alarm"])
        if c.excess_min >= self.cfg.settings.alert_minutes:  # this covers the usual slow-traffic alert
            self.store.put(f"day:{today}:alert:{person.name}:{c.place}", c.excess_min)

    def send_wake_test(self, person: Person):
        self._send(person, cards.wake_test())

    # -------------------------------------------------------------- checking
    def check_place(self, key: str, now: datetime) -> Check | None:
        place = key.split("~")[0]
        if "home" not in self.coords or place not in self.coords:
            return None
        origin, dest = self.coords["home"], self.coords[place]
        if key.endswith("~home"):
            origin, dest = dest, origin
        try:
            routes = self.provider.routes(origin, dest)
        except TomTomError as e:
            self.state.errors[key] = str(e)
            self.state.fail_streak += 1
            log.warning("Check failed for %s: %s", key, e)
            return None
        self.state.errors.pop(key, None)
        self.state.fail_streak = 0
        self.state.last_ok = now

        best = min(routes, key=lambda r: r.travel_s)
        learned = self.store.my_normal(now, key)
        if learned:
            normal, source = learned, "yours"
        else:
            normal, source = (best.typical_s or routes[0].typical_s or best.travel_s), "tomtom"
        self.store.add_sample(now, key, best.travel_s, best.typical_s)
        check = Check(place=key, when=now, routes=routes, normal_s=int(normal), normal_source=source)
        self.state.latest[key] = check
        log.info("%s: %d min (normal %d, %s) via %s", key, mins(best.travel_s), mins(normal), source, best.via)
        return check

    def _fresh(self, key: str, now: datetime) -> Check | None:
        c = self.state.latest.get(key)
        if c and now - c.when < timedelta(minutes=self.cfg.settings.poll_minutes) - timedelta(seconds=5):
            return c
        return self.check_place(key, now)

    # ------------------------------------------------------------- messages
    def _name(self, key: str) -> str:
        place = self.cfg.places[key.split("~")[0]].name
        return f"{place} → Home" if key.endswith("~home") else place

    def _my_leave(self, person: Person, c: Check, now: datetime) -> dict | None:
        return next((x for x in self.leave_info(c.place, now, c) if x["person"] == person.name), None)

    def fahrenheit(self) -> bool:
        s = self.cfg.settings
        return s.holidays == "US" or (s.timezone.startswith("America/") and s.holidays != "CA")

    def _windows(self, person: Person, at: datetime, trips: list[Trip]) -> tuple[time, time]:
        windows = [t.window(self.usual_s(t, at)) for t in trips]
        return min(w[0] for w in windows), max(t.arrive_by or w[1] for t, w in zip(trips, windows))

    def weather_info(self, person: Person, now: datetime) -> tuple[int, str] | None:
        """(severity, icons) for the weather during the drives this person is watching today. Severity 0 = fine."""
        if not (self.weather and self.cfg.settings.weather and "home" in self.coords):
            return None
        trips = self.trips_now(person, now)
        if not trips:
            return None
        start, end = self._windows(person, now, trips)
        try:
            return self.weather.sky(*self.coords["home"], self.cfg.settings.timezone, now.date(), start, end,
                                    self.fahrenheit())
        except Exception:  # weather is a nice-to-have; never let it stop alerts
            log.exception("Weather lookup failed")
            return None

    def _maybe_evening(self, person: Person, now: datetime, today: str):
        """The night before: a heads-up if snow, ice or storms are forecast for tomorrow's drive from home."""
        s = self.cfg.settings
        if not (s.weather and s.evening_heads_up and self.weather and "home" in self.coords):
            return
        h, m = (int(x) for x in s.evening_at.split(":"))
        if now.time() < time(h, m):
            return
        key = f"day:{today}:evening:{person.name}"
        if self.store.get(key):
            return
        self.store.put(key, True)  # once an evening, even if the forecast can't be read
        tmrw = now + timedelta(days=1)
        if person.paused(tmrw.date()):
            return
        off = bool(self.day_off(tmrw.date()))
        trips = [t for t in person.trips if t.direction == "to" and t.runs_on(tmrw.date(), off)]
        if not trips:
            return
        start, end = self._windows(person, tmrw, trips)
        try:
            wx = self.weather.hazard(*self.coords["home"], s.timezone, tmrw.date(), start, end, self.fahrenheit())
        except Exception:
            log.exception("Weather lookup failed")
            return
        if not wx or wx[0] < 3:  # only snow, ice and storms are worth a message the night before
            return
        drives = []
        for t in sorted(trips, key=lambda t: self._windows(person, tmrw, [t])[0]):
            usual = self.usual_s(t, tmrw)
            leave = None
            if t.mode == "arrive" and t.arrive_by and usual:
                arrive = tmrw.replace(hour=t.arrive_by.hour, minute=t.arrive_by.minute, second=0, microsecond=0)
                leave = hhmm(arrive - timedelta(seconds=usual))
            if self._name(t.route) not in [d[0] for d in drives]:
                drives.append((self._name(t.route), leave))
        wake_on = bool(self.wake_trip(person, tmrw))
        card = cards.evening(wx, drives, wake_on)
        if wake_on and s.public_url:
            day = tmrw.date().isoformat()
            card.actions.append(Action(f"⏰ Wake me {self.EARLY_MIN} min early",
                                       self._signed_url("early", person, day), background=True))
        self._send(person, card)

    # ------------------------------------------------------------------ tick
    def tick(self, now: datetime):
        with self.lock:
            self._tick(now)

    def _tick(self, now: datetime):
        today = now.date().isoformat()
        problems = self.resolve()
        snoozed = {p.name for p in self.cfg.people if self.snoozed(p, today)}
        watching = {p.name: [] if p.name in snoozed else self.places_now(p, now) for p in self.cfg.people}
        active = [p for p in self.cfg.people if watching[p.name]]
        if problems and active:
            self._admin_once(today, "geocode", "Headsup can't find an address",
                             "\n".join(problems) + "\nFix it on the settings page (Places), or pin the exact spot with lat/lon.")

        # Before someone's usual alarm, check the drive their wake-up depends on.
        waking = {p.name: self.wake_trip(p, now).route for p in self.cfg.people
                  if p.name not in snoozed and self.wake_window(p, now)}

        # Check every route someone active is watching.
        checks: dict[str, Check] = {}
        for key in sorted({k for p in active for k in watching[p.name]} | set(waking.values())):
            c = self._fresh(key, now)
            if c:
                checks[key] = c

        if active and self.state.fail_streak >= 10:  # ~10 failed requests in a row
            self._admin_once(today, "tomtom-down", "Headsup can't get traffic data",
                             "Last error: " + next(iter(self.state.errors.values()), "unknown") +
                             "\nYou won't get traffic alerts until this is fixed.")

        for person in self.cfg.people:
            if not person.paused(now.date()):
                self._maybe_evening(person, now, today)
            if person.name in waking and waking[person.name] in checks:
                self._maybe_wake(person, checks[waking[person.name]], now, today)

        for person in active:
            mine = [checks[k] for k in watching[person.name] if k in checks]
            if not mine:
                continue
            self._maybe_summary(person, mine, now, today)
            for c in mine:
                self._maybe_alert(person, c, today, now)

        if now.hour == 0 and now.minute < 2:
            self.store.prune(today)

    def _send(self, person: Person, card: Card, route: str | None = None, today: str | None = None):
        """Send a card, with Directions for its route and Snooze/Details when phones can reach this server."""
        if route and route.split("~")[0] in self.coords and "home" in self.coords:
            lat, lon = self.coords["home" if route.endswith("~home") else route.split("~")[0]]
            card.click = cards.maps_url(person.maps_app, lat, lon)
            card.actions.append(Action("Directions", card.click))
        base = self.cfg.settings.public_url
        if base and today and card.kind != "snooze":
            card.actions.append(Action("Snooze today", self.snooze_url(person, today), background=True))
        if base:
            card.actions.append(Action("Details", base + "/"))
            if not card.click and card.kind == "admin":
                card.click = base + "/"  # tapping a "Headsup is broken" message opens the settings page
        self.notifier.send(person, card.title, card.body, card.priority, [], kind=card.kind,
                           click=card.click, actions=card.actions, icon=card.icon, sequence=card.sequence)

    # ---------------------------------------------------------------- snooze
    def _secret(self) -> str:
        s = self.store.get("snooze_secret")
        if not s:
            s = secrets.token_hex(32)
            self.store.put("snooze_secret", s)
        return s

    def snooze_token(self, name: str, day: str, what: str = "snooze") -> str:
        msg = f"{name}|{day}" if what == "snooze" else f"{name}|{day}|{what}"
        return hmac.new(self._secret().encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]

    def _signed_url(self, what: str, person: Person, day: str) -> str:
        q = urlencode({"p": person.name, "d": day, "t": self.snooze_token(person.name, day, what)})
        return f"{self.cfg.settings.public_url}/api/{what}?{q}"

    def snooze_url(self, person: Person, day: str) -> str:
        return self._signed_url("snooze", person, day)

    EARLY_MIN = 20  # the evening heads-up's "Wake me early" button

    def wake_early(self, name: str, day: str, token: str) -> dict | None:
        """From the evening heads-up: move that morning's wake-up EARLY_MIN earlier. None if the link is bad."""
        person = next((p for p in self.cfg.people if p.name == name), None)
        if not person or not hmac.compare_digest(self.snooze_token(name, day, "early"), str(token)):
            return None
        key = f"day:{day}:early:{person.name}"
        with self.lock:
            if not self.store.get(key):
                self.store.put(key, self.EARLY_MIN)
                at = datetime.combine(date.fromisoformat(day), person.wake_at) - timedelta(minutes=self.EARLY_MIN)
                self._send(person, cards.alarm_set(hhmm(at), person.wake_at, self.EARLY_MIN))
        return {"person": person.name, "minutes": self.EARLY_MIN}

    def snoozed(self, person: Person, day: str) -> bool:
        return bool(self.store.get(f"day:{day}:snooze:{person.name}"))

    def snooze(self, name: str, day: str, token: str) -> Person | None:
        """Stop today's alerts for one person, from the Snooze button. Returns them, or None if the link is bad."""
        person = next((p for p in self.cfg.people if p.name == name), None)
        if not person or not hmac.compare_digest(self.snooze_token(name, day), str(token)):
            return None
        with self.lock:
            if not self.snoozed(person, day):
                self.store.put(f"day:{day}:snooze:{person.name}", True)
                self._send(person, cards.snoozed())
        return person

    def _maybe_summary(self, person: Person, mine: list[Check], now: datetime, today: str):
        """Send the morning summary once a day. Slow places it mentions count as already alerted."""
        if person.summary == "off" or not person.summary_at or now.time() < person.summary_at:
            return
        key = f"day:{today}:summary:{person.name}"
        if self.store.get(key):
            return
        slow = [c for c in mine if c.excess_min >= self.cfg.settings.alert_minutes]
        self.store.put(key, True)
        weather = self.weather_info(person, now)
        if person.summary == "only_if_slow" and not slow and not (weather and weather[0] >= 1):
            return
        mine = sorted(mine, key=lambda c: c.best.travel_s)
        card = cards.summary([(self._name(c.place), c, self._my_leave(person, c, now)) for c in mine],
                             self.cfg.settings.alert_minutes, weather)
        worst = max(slow, key=lambda c: c.excess_min) if slow else mine[0]
        self._send(person, card, worst.place, today)
        for c in slow:
            self.store.put(f"day:{today}:alert:{person.name}:{c.place}", c.excess_min)

    @staticmethod
    def alert_sequence(person: Person, route: str, today: str) -> str:
        """One id per person, route and day: 'now +18 min' and 'cleared up' replace the first alert on the phone."""
        return "hu" + hashlib.sha256(f"{person.name}|{route}|{today}".encode()).hexdigest()[:20]

    def _maybe_alert(self, person: Person, c: Check, today: str, now: datetime | None = None):
        s = self.cfg.settings
        key = f"day:{today}:alert:{person.name}:{c.place}"
        sent = self.store.get(key)
        ex = c.excess_min
        # sent: None = nothing sent today, 0 = alerted earlier but it cleared, N = last alert was +N min
        if not sent:
            if ex < s.alert_minutes:
                return
            make, after = cards.slow, ex
        elif ex >= sent + s.worse_minutes:
            make, after = cards.worse, ex
        elif ex <= s.clear_minutes:
            make, after = cards.cleared, 0
        else:
            return
        leave = self._my_leave(person, c, now) if now else None
        card = make(self._name(c.place), c, leave, self.weather_info(person, now) if now else None)
        card.sequence = self.alert_sequence(person, c.place, today)
        self._send(person, card, c.place, today)
        self.store.put(key, after)

    def _admin_once(self, today: str, what: str, title: str, body: str):
        key = f"day:{today}:admin:{what}"
        if self.store.get(key):
            return
        self.store.put(key, True)
        for p in self.cfg.people:
            if p.admin:
                self._send(p, cards.admin(title, body))
