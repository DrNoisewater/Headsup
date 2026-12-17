"""Load and validate config.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class ConfigError(Exception):
    pass


@dataclass
class Place:
    key: str
    name: str
    address: str
    lat: float | None = None
    lon: float | None = None
    days: set[int] = field(default_factory=lambda: set(range(7)))  # days this place is ever driven to


@dataclass
class Trip:
    """A place someone drives to, on which days, and when to watch the traffic."""
    place: str
    days: set[int]
    start: time
    end: time

    def active(self, weekday: int, now: time) -> bool:
        return weekday in self.days and self.start <= now < self.end


@dataclass
class Person:
    name: str
    trips: list[Trip]
    summary_at: time | None
    summary: str  # "always" | "only_if_slow" | "off"
    ntfy_topic: str = ""
    email: str = ""
    admin: bool = False

    @property
    def places(self) -> list[str]:
        return list(dict.fromkeys(t.place for t in self.trips))


@dataclass
class Settings:
    timezone: str = "America/New_York"
    poll_minutes: int = 5
    alert_minutes: int = 8
    worse_minutes: int = 5
    clear_minutes: int = 3
    status_port: int = 8080
    data_dir: str = "/data"


@dataclass
class NtfyConfig:
    server: str = "https://ntfy.sh"
    token: str = ""


@dataclass
class EmailConfig:
    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    username: str = ""
    password: str = ""
    sender: str = ""


@dataclass
class Config:
    tomtom_key: str
    home: Place
    places: dict[str, Place]
    people: list[Person]
    settings: Settings = field(default_factory=Settings)
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    email: EmailConfig = field(default_factory=EmailConfig)


def _time(value: str, what: str) -> time:
    try:
        h, m = str(value).split(":")
        return time(int(h), int(m))
    except Exception:
        raise ConfigError(f"{what} must look like \"07:30\", got {value!r}") from None


def _days(values) -> set[int]:
    if values in (None, "all", "every"):
        return set(range(7))
    out = set()
    for v in values:
        v = str(v).strip().lower()[:3]
        if v not in DAY_NAMES:
            raise ConfigError(f"Unknown day {v!r}; use mon, tue, wed, thu, fri, sat, sun")
        out.add(DAY_NAMES.index(v))
    return out


def _place(key: str, raw: dict) -> Place:
    if "address" not in raw and not ("lat" in raw and "lon" in raw):
        raise ConfigError(f"Place {key!r} needs an address (or lat and lon)")
    lat, lon = raw.get("lat"), raw.get("lon")
    if (lat is None) != (lon is None):
        raise ConfigError(f"Place {raw.get('name', key)!r}: give both lat and lon, or neither")
    if lat is not None:
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            raise ConfigError(f"Place {raw.get('name', key)!r}: lat and lon must be numbers") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ConfigError(f"Place {raw.get('name', key)!r}: lat/lon are out of range")
    return Place(
        key=key,
        name=raw.get("name", key),
        address=raw.get("address", ""),
        lat=lat,
        lon=lon,
        days=_days(raw.get("days")),
    )


def raw_trips(person: dict, places: dict) -> list[dict]:
    """A person's trips as written in the file. Older files list places + one watch window
    (and maybe days on a place); those are turned into one trip per place."""
    if "trips" in person:
        return list(person["trips"] or [])
    out = []
    for key in person.get("places", []):
        try:
            days = _days(person.get("days")) & _days((places.get(key) or {}).get("days"))
        except ConfigError:
            days = set(range(7))
        if days:
            out.append({"place": key, "days": [DAY_NAMES[d] for d in sorted(days)],
                        "from": person.get("watch_from", "07:00"), "until": person.get("watch_until", "09:30")})
    return out


def read_raw(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"No config file at {path}. Copy config.example.toml to config.toml and fill it in.")
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config.toml has a typo: {e}") from None


def load(path: str | Path) -> Config:
    return parse(read_raw(path))


def _int(section: dict, name: str, lo: int, hi: int, default: int) -> int:
    v = section.get(name, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ConfigError(f"{name} must be a whole number from {lo} to {hi}, got {v!r}")
    return v


def parse(raw: dict) -> Config:
    """Build and check a Config from the parsed TOML (or the settings page)."""
    key = raw.get("tomtom", {}).get("api_key", "")
    if not key or key.startswith("PASTE"):
        raise ConfigError("Add your TomTom API key (settings page: Advanced, or [tomtom] api_key in config.toml)")

    home = _place("home", raw.get("home", {}))
    places = {k: _place(k, v) for k, v in raw.get("places", {}).items()}
    if not places:
        raise ConfigError("Add at least one [places.<name>] section")

    s = raw.get("settings", {})
    settings = Settings(**{k: v for k, v in s.items() if k in Settings.__dataclass_fields__})
    for name, lo, hi in (("poll_minutes", 1, 60), ("alert_minutes", 1, 120),
                         ("worse_minutes", 1, 120), ("clear_minutes", 0, 60), ("status_port", 1, 65535)):
        _int(s, name, lo, hi, getattr(Settings, name))
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(settings.timezone)
    except Exception:
        raise ConfigError(f"Unknown timezone {settings.timezone!r}; use a name like America/New_York") from None

    n = raw.get("ntfy", {})
    ntfy = NtfyConfig(server=n.get("server", "https://ntfy.sh").rstrip("/"), token=n.get("token", ""))

    e = raw.get("email", {})
    email = EmailConfig(
        enabled=bool(e.get("enabled", False)),
        smtp_host=e.get("smtp_host", "smtp.gmail.com"),
        smtp_port=int(e.get("smtp_port", 587)),
        username=e.get("username", ""),
        password=e.get("password", ""),
        sender=e.get("from", e.get("username", "")),
    )

    people = []
    for p in raw.get("people", []):
        name = p.get("name", "?")
        if any(q.name == name for q in people):
            raise ConfigError(f"Two people are called {name!r}; give each a different name")
        trips = []
        for t in raw_trips(p, raw.get("places", {})):
            if not isinstance(t, dict):
                raise ConfigError(f"{name}: each trip needs place, days, from and until")
            where = t.get("place")
            if where not in places:
                raise ConfigError(f"{name}: a trip goes to an unknown place {where!r}")
            label = f"{name}'s trip to {places[where].name}"
            trip = Trip(place=where, days=_days(t.get("days")) if t.get("days") not in ([], None) else set(),
                        start=_time(t.get("from", ""), f"{label}: from"), end=_time(t.get("until", ""), f"{label}: until"))
            if not trip.days:
                raise ConfigError(f"{label}: pick at least one day")
            if trip.start >= trip.end:
                raise ConfigError(f"{label}: 'from' must be before 'until'")
            trips.append(trip)
        if not trips:
            raise ConfigError(f"{name}: add at least one trip (a place, days and times)")
        summary = p.get("summary", "always")
        if summary not in ("always", "only_if_slow", "off"):
            raise ConfigError(f"{name}: summary must be always, only_if_slow or off")
        person = Person(
            name=name,
            trips=trips,
            summary_at=_time(p.get("summary_at") or "07:30", f"{name} summary_at"),
            summary=summary,
            ntfy_topic=p.get("ntfy_topic", ""),
            email=p.get("email", ""),
            admin=bool(p.get("admin", False)),
        )
        if not person.ntfy_topic and not person.email:
            raise ConfigError(f"{name}: needs an ntfy_topic or an email to send alerts to")
        people.append(person)
    if not people:
        raise ConfigError("Add at least one [[people]] section")

    return Config(tomtom_key=key, home=home, places=places, people=people,
                  settings=settings, ntfy=ntfy, email=email)
