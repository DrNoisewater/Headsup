"""The decision-making: when to check, what counts as slow, who gets told."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import Config, Person, Place
from .notify import Notifier
from .store import Store
from .tomtom import Route, TomTomError

log = logging.getLogger("headsup.engine")


def mins(seconds: float) -> int:
    return int(round(seconds / 60))


@dataclass
class Check:
    place: str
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


class Engine:
    def __init__(self, cfg: Config, provider, notifier: Notifier, store: Store):
        self.cfg = cfg
        self.provider = provider
        self.notifier = notifier
        self.store = store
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
                    self.state.latest.pop(key, None)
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

    # -------------------------------------------------------------- checking
    def places_today(self, person: Person, now: datetime) -> list[str]:
        return [k for k in person.places if now.weekday() in self.cfg.places[k].days]

    def is_active(self, person: Person, now: datetime) -> bool:
        return now.weekday() in person.days and person.watch_from <= now.time() < person.watch_until

    def check_place(self, key: str, now: datetime) -> Check | None:
        if "home" not in self.coords or key not in self.coords:
            return None
        try:
            routes = self.provider.routes(self.coords["home"], self.coords[key])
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
        return self.cfg.places[key].name

    def _detail(self, c: Check) -> str:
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
        lines.append(f"Leave about {c.excess_min} min earlier than usual.")
        return "\n".join(lines)

    def _summary_line(self, c: Check) -> str:
        b = c.best
        if c.excess_min >= self.cfg.settings.alert_minutes:
            why = f" - {b.holdups[0].what} on {b.holdups[0].road}" if b.holdups else ""
            return f"⚠️ {self._name(c.place)}: {mins(b.travel_s)} min (+{c.excess_min}){why}"
        tag = "normal" if c.excess_min <= 2 else f"+{c.excess_min}"
        return f"✅ {self._name(c.place)}: {mins(b.travel_s)} min via {b.via} ({tag})"

    # ------------------------------------------------------------------ tick
    def tick(self, now: datetime):
        with self.lock:
            self._tick(now)

    def _tick(self, now: datetime):
        today = now.date().isoformat()
        problems = self.resolve()
        active = [p for p in self.cfg.people if self.is_active(p, now) and self.places_today(p, now)]
        if problems and active:
            self._admin_once(today, "geocode", "Headsup can't find an address",
                             "\n".join(problems) + "\nFix it in config.toml (or add lat/lon) and restart.")

        # Check every place someone active is watching.
        checks: dict[str, Check] = {}
        for key in sorted({k for p in active for k in self.places_today(p, now)}):
            c = self._fresh(key, now)
            if c:
                checks[key] = c

        if active and self.state.fail_streak >= 10:  # ~10 failed requests in a row
            self._admin_once(today, "tomtom-down", "Headsup can't get traffic data",
                             "Last error: " + next(iter(self.state.errors.values()), "unknown") +
                             "\nYou won't get traffic alerts until this is fixed.")

        for person in active:
            mine = [checks[k] for k in self.places_today(person, now) if k in checks]
            if not mine:
                continue
            self._maybe_summary(person, mine, now, today)
            for c in mine:
                self._maybe_alert(person, c, today)

        if now.hour == 0 and now.minute < 2:
            self.store.prune(today)

    def _maybe_summary(self, person: Person, mine: list[Check], now: datetime, today: str):
        """Send the morning summary once a day. Slow places it mentions count as already alerted."""
        if person.summary == "off" or not person.summary_at or now.time() < person.summary_at:
            return
        key = f"day:{today}:summary:{person.name}"
        if self.store.get(key):
            return
        slow = [c for c in mine if c.excess_min >= self.cfg.settings.alert_minutes]
        self.store.put(key, True)
        if person.summary == "only_if_slow" and not slow:
            return
        body = "\n".join(self._summary_line(c) for c in sorted(mine, key=lambda c: c.best.travel_s))
        if slow:
            worst = max(slow, key=lambda c: c.excess_min)
            body += f"\n\nIf you're going to {self._name(worst.place)}, leave about {worst.excess_min} min early."
            title, prio, tags = "⚠️ Traffic this morning", "high", ["warning"]
        else:
            title, prio, tags = "Morning drive check: all clear", "low", ["car"]
        self.notifier.send(person, title, body, prio, tags)
        for c in slow:
            self.store.put(f"day:{today}:alert:{person.name}:{c.place}", c.excess_min)

    def _maybe_alert(self, person: Person, c: Check, today: str):
        s = self.cfg.settings
        key = f"day:{today}:alert:{person.name}:{c.place}"
        sent = self.store.get(key)
        ex = c.excess_min
        name = self._name(c.place)
        # sent: None = nothing sent today, 0 = alerted earlier but it cleared, N = last alert was +N min
        if not sent:
            if ex >= s.alert_minutes:
                self.notifier.send(person, f"⚠️ {name}: +{ex} min", self._detail(c), "high", ["warning"])
                self.store.put(key, ex)
        elif ex >= sent + s.worse_minutes:
            self.notifier.send(person, f"🔺 {name}: getting worse, +{ex} min", self._detail(c), "high", ["warning"])
            self.store.put(key, ex)
        elif ex <= s.clear_minutes:
            self.notifier.send(person, f"✅ {name}: cleared up",
                               f"Back to about normal: {mins(c.best.travel_s)} min via {c.best.via}.", "low", ["car"])
            self.store.put(key, 0)

    def _admin_once(self, today: str, what: str, title: str, body: str):
        key = f"day:{today}:admin:{what}"
        if self.store.get(key):
            return
        self.store.put(key, True)
        for p in self.cfg.people:
            if p.admin:
                self.notifier.send(p, title, body, "default", ["rotating_light"])
