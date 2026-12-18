"""The decision-making: when to check, what counts as slow, who gets told."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .config import Config, Person, Place, Trip
from .notify import Notifier
from .store import Store
from .tomtom import Route, TomTomError

log = logging.getLogger("headsup.engine")


def mins(seconds: float) -> int:
    return int(round(seconds / 60))


def hhmm(t: time | datetime) -> str:
    return t.strftime("%H:%M")


def ampm(v: str | None) -> str:
    """'07:05' -> '7:05 AM' for messages people read."""
    if not v:
        return ""
    h, m = (int(x) for x in v.split(":")[:2])
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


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
        self.lock = threading.RLock()  # the settings page swaps config while the loop runs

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
            self.cfg = cfg
            self.notifier.cfg = cfg
            if hasattr(self.provider, "key"):
                self.provider.key = cfg.tomtom_key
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

    def resolve(self) -> list[str]:
        """Geocode home and every place. Returns problems (empty list = all good)."""
        problems = []
        for place in [self.cfg.home, *self.cfg.places.values()]:
            if place.key in self.coords:
                continue
            try:
                self.coords[place.key] = self._locate(place)
            except TomTomError as e:
                problems.append(f"{place.name}: {e}")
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
        if c:
            leave = arrive - timedelta(seconds=c.best.travel_s)
            wake = (leave - timedelta(minutes=person.ready)).replace(second=0, microsecond=0)
            plan["leave_by"] = hhmm(leave)
            early = int((usual - wake).total_seconds() // 60)
            if early >= self.WAKE_MARGIN:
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
        body = (f"Traffic to {plan['place']} is slow: {plan['drive']} min right now (normally {plan['normally']}).\n"
                f"Leave by {ampm(plan['leave_by'])} to arrive by {ampm(plan['arrive_by'])}.\n"
                f"That's {plan['minutes_early']} min before your usual {ampm(plan['usual'])} alarm.")
        if c.best.holdups:
            body += f"\nCause: {c.best.holdups[0].what} on {c.best.holdups[0].road}."
        self._send(person, f"⏰ Wake up: leave by {ampm(plan['leave_by'])}", body, "urgent", ["alarm_clock"], "wake")
        self.store.put(key, plan["alarm"])
        if c.excess_min >= self.cfg.settings.alert_minutes:  # this covers the usual slow-traffic alert
            self.store.put(f"day:{today}:alert:{person.name}:{c.place}", c.excess_min)

    def send_wake_test(self, person: Person):
        self._send(person, "⏰ Wake up (test)",
                   "This is how Headsup wakes you when traffic means leaving early. "
                   "If this didn't ring loudly, check your phone's settings for urgent ntfy alerts.",
                   "urgent", ["alarm_clock"], "test")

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

    def _detail(self, c: Check, leave: dict | None = None) -> str:
        b = c.best
        lines = [f"{mins(b.travel_s)} min right now (normally {mins(c.normal_s)})."]
        if b.holdups:
            h = b.holdups[0]
            lines.append(f"Cause: {h.what} on {h.road} (+{mins(h.delay_s)} min).")
        lines.append(f"Fastest way now: via {b.via}.")
        others = [r for r in c.routes if r is not b]
        if others:
            o = min(others, key=lambda r: r.travel_s)
            lines.append(f"Other option: via {o.via}, {mins(o.travel_s)} min.")
        if leave and leave["leave_by"]:
            usual = f" (usually {ampm(leave['usual_leave'])})" if leave["usual_leave"] else ""
            lines.append(f"Leave by {ampm(leave['leave_by'])} to arrive by {ampm(leave['arrive_by'])}{usual}.")
        else:
            lines.append(f"Leave about {c.excess_min} min earlier than usual.")
        return "\n".join(lines)

    def _summary_line(self, c: Check, leave: dict | None = None) -> str:
        b = c.best
        when = f", leave by {ampm(leave['leave_by'])}" if leave and leave["leave_by"] else ""
        if c.excess_min >= self.cfg.settings.alert_minutes:
            why = f" - {b.holdups[0].what} on {b.holdups[0].road}" if b.holdups else ""
            return f"⚠️ {self._name(c.place)}: {mins(b.travel_s)} min (+{c.excess_min}){why}{when}"
        tag = "normal" if c.excess_min <= 2 else f"+{c.excess_min}"
        return f"✅ {self._name(c.place)}: {mins(b.travel_s)} min via {b.via} ({tag}){when}"

    def fahrenheit(self) -> bool:
        s = self.cfg.settings
        return s.holidays == "US" or (s.timezone.startswith("America/") and s.holidays != "CA")

    def weather_line(self, person: Person, now: datetime) -> str | None:
        """A short weather warning for the times this person is driving today, if any."""
        if not (self.weather and self.cfg.settings.weather and "home" in self.coords):
            return None
        trips = self.trips_now(person, now)
        if not trips:
            return None
        windows = [t.window(self.usual_s(t, now)) for t in trips]
        start = min(w[0] for w in windows)
        end = max(t.arrive_by or w[1] for t, w in zip(trips, windows))
        lat, lon = self.coords["home"]
        try:
            text = self.weather.warning(lat, lon, self.cfg.settings.timezone, now, start, end, self.fahrenheit())
        except Exception:  # weather is a nice-to-have; never let it stop alerts
            log.exception("Weather lookup failed")
            return None
        return f"🌦 {text}" if text else None

    # ------------------------------------------------------------------ tick
    def tick(self, now: datetime):
        with self.lock:
            self._tick(now)

    def _tick(self, now: datetime):
        today = now.date().isoformat()
        problems = self.resolve()
        watching = {p.name: self.places_now(p, now) for p in self.cfg.people}
        active = [p for p in self.cfg.people if watching[p.name]]
        if problems and active:
            self._admin_once(today, "geocode", "Headsup can't find an address",
                             "\n".join(problems) + "\nFix it on the settings page (Places), or pin the exact spot with lat/lon.")

        # Before someone's usual alarm, check the drive their wake-up depends on.
        waking = {p.name: self.wake_trip(p, now).route for p in self.cfg.people if self.wake_window(p, now)}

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

    def _send(self, person: Person, title: str, body: str, priority: str, tags: list[str], kind: str):
        self.notifier.send(person, title, body, priority, tags, kind=kind)

    def _maybe_summary(self, person: Person, mine: list[Check], now: datetime, today: str):
        """Send the morning summary once a day. Slow places it mentions count as already alerted."""
        if person.summary == "off" or not person.summary_at or now.time() < person.summary_at:
            return
        key = f"day:{today}:summary:{person.name}"
        if self.store.get(key):
            return
        slow = [c for c in mine if c.excess_min >= self.cfg.settings.alert_minutes]
        self.store.put(key, True)
        weather = self.weather_line(person, now)
        if person.summary == "only_if_slow" and not slow and not weather:
            return
        body = "\n".join(self._summary_line(c, self._my_leave(person, c, now))
                         for c in sorted(mine, key=lambda c: c.best.travel_s))
        if slow:
            worst = max(slow, key=lambda c: c.excess_min)
            leave = self._my_leave(person, worst, now)
            if leave and leave["leave_by"]:
                body += f"\n\nFor {self._name(worst.place)}, leave by {ampm(leave['leave_by'])} to arrive by {ampm(leave['arrive_by'])}."
            else:
                body += f"\n\nIf you're going to {self._name(worst.place)}, leave about {worst.excess_min} min early."
            title, prio, tags = "⚠️ Traffic this morning", "high", ["warning"]
        else:
            title, prio, tags = "Morning drive check: all clear", "low", ["car"]
        if weather:
            body += f"\n{weather}"
        self._send(person, title, body, prio, tags, "summary")
        for c in slow:
            self.store.put(f"day:{today}:alert:{person.name}:{c.place}", c.excess_min)

    def _maybe_alert(self, person: Person, c: Check, today: str, now: datetime | None = None):
        s = self.cfg.settings
        key = f"day:{today}:alert:{person.name}:{c.place}"
        sent = self.store.get(key)
        ex = c.excess_min
        name = self._name(c.place)
        leave = self._my_leave(person, c, now) if now else None
        # sent: None = nothing sent today, 0 = alerted earlier but it cleared, N = last alert was +N min
        if not sent:
            if ex >= s.alert_minutes:
                self._send(person, f"⚠️ {name}: +{ex} min", self._detail(c, leave), "high", ["warning"], "alert")
                self.store.put(key, ex)
        elif ex >= sent + s.worse_minutes:
            self._send(person, f"🔺 {name}: getting worse, +{ex} min", self._detail(c, leave), "high", ["warning"], "alert")
            self.store.put(key, ex)
        elif ex <= s.clear_minutes:
            back = f"Back to about normal: {mins(c.best.travel_s)} min via {c.best.via}."
            if leave and leave["leave_by"]:
                back += f" Leave by {ampm(leave['leave_by'])}."
            self._send(person, f"✅ {name}: cleared up", back, "low", ["car"], "alert")
            self.store.put(key, 0)

    def _admin_once(self, today: str, what: str, title: str, body: str):
        key = f"day:{today}:admin:{what}"
        if self.store.get(key):
            return
        self.store.put(key, True)
        for p in self.cfg.people:
            if p.admin:
                self._send(p, title, body, "default", ["rotating_light"], "admin")
