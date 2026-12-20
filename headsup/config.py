"""Load and validate config.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import date, time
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
    """A drive someone makes: where, which days (or one date), and either the time they
    need to arrive by (Headsup works out when to watch) or a fixed watch window."""
    place: str
    days: set[int]
    start: time = time(7, 0)        # watch window (mode "window")
    end: time = time(9, 30)
    mode: str = "window"            # "arrive" | "window"
    arrive_by: time | None = None   # mode "arrive"
    lead: int = 60                  # mode "arrive": start watching this many minutes before the usual leave time
    direction: str = "to"           # "to" the place, or "home" from it
    date: date | None = None        # one-off trip on this date only

    @property
    def route(self) -> str:
        return self.place if self.direction == "to" else f"{self.place}~home"

    def runs_on(self, day: date, day_off: bool) -> bool:
        """One-off trips run on their date (even on days off); weekly ones on their days unless it's a day off."""
        if self.date:
            return day == self.date
        return not day_off and day.weekday() in self.days

    def window(self, usual_s: int | None) -> tuple[time, time]:
        """When to watch. Arrive-by trips: from `lead` min before the usual leave time to 10 min after it."""
        if self.mode != "arrive" or not self.arrive_by:
            return self.start, self.end
        leave = self.arrive_by.hour * 60 + self.arrive_by.minute - round((usual_s or 1800) / 60)
        clamp = lambda m: max(0, min(23 * 60 + 59, m))
        a, b = clamp(leave - self.lead), clamp(leave + 10)
        return time(a // 60, a % 60), time(b // 60, b % 60)

    def active(self, now, day_off: bool = False, usual_s: int | None = None) -> bool:
        if not self.runs_on(now.date(), day_off):
            return False
        a, b = self.window(usual_s)
        return a <= now.time() < b


@dataclass
class Person:
    name: str
    trips: list[Trip]
    summary_at: time | None
    summary: str  # "always" | "only_if_slow" | "off"
    ntfy_topic: str = ""
    email: str = ""
    admin: bool = False
    paused_until: date | None = None
    wake: bool = False          # wake me up early when traffic means leaving sooner
    wake_at: time | None = None  # usual alarm time
    ready: int = 25              # minutes needed between waking and leaving
    phone: str = "android"       # "android" or "iphone": decides how the wake-up is set up
    maps: str = ""               # "google", "apple" or "waze" for Directions; "" picks by phone

    @property
    def maps_app(self) -> str:
        return self.maps or ("apple" if self.phone == "iphone" else "google")

    def paused(self, day: date) -> bool:
        return bool(self.paused_until) and day <= self.paused_until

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
    holidays: str = ""             # "", "US", "UK" or "CA": skip weekly trips on public holidays
    days_off: list = field(default_factory=list)  # extra whole-household days off, "YYYY-MM-DD"
    weather: bool = True           # add a weather line to summaries and alerts
    evening_heads_up: bool = True  # the night before: warn about snow, ice or storms during tomorrow's drive
    evening_at: str = "20:00"
    public_url: str = ""           # this page's address as phones reach it: lets alert buttons (Snooze, Details) work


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


def _date(value, what: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ConfigError(f"{what} must look like \"2026-12-24\", got {value!r}") from None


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
    if settings.holidays not in ("", "US", "UK", "CA"):
        raise ConfigError("holidays must be US, UK, CA or empty")
    if not isinstance(settings.days_off, list):
        raise ConfigError("days_off must be a list of dates")
    settings.days_off = [_date(d, "A day off").isoformat() for d in settings.days_off]
    settings.weather = bool(settings.weather)
    settings.evening_heads_up = bool(settings.evening_heads_up)
    settings.evening_at = _time(str(settings.evening_at or "20:00"), "evening_at").strftime("%H:%M")
    settings.public_url = str(settings.public_url or "").strip().rstrip("/")
    if settings.public_url and not settings.public_url.startswith(("http://", "https://")):
        raise ConfigError("public_url must start with http:// or https://")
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
            direction = t.get("direction", "to")
            if direction not in ("to", "home"):
                raise ConfigError(f"{name}: trip direction must be to or home")
            label = f"{name}'s trip " + (f"to {places[where].name}" if direction == "to" else f"home from {places[where].name}")
            mode = t.get("mode") or ("arrive" if t.get("arrive_by") else "window")
            if mode not in ("arrive", "window"):
                raise ConfigError(f"{label}: mode must be arrive or window")
            trip = Trip(place=where, direction=direction, mode=mode,
                        days=_days(t.get("days")) if t.get("days") not in ([], None) else set())
            if t.get("date"):
                trip.date = _date(t["date"], f"{label}: date")
            elif not trip.days:
                raise ConfigError(f"{label}: pick at least one day")
            if mode == "arrive":
                trip.arrive_by = _time(t.get("arrive_by", ""), f"{label}: arrive by")
                trip.lead = t.get("lead", 60)
                if isinstance(trip.lead, bool) or not isinstance(trip.lead, int) or not 15 <= trip.lead <= 180:
                    raise ConfigError(f"{label}: start watching 15 to 180 minutes before you leave")
            else:
                trip.start = _time(t.get("from", ""), f"{label}: from")
                trip.end = _time(t.get("until", ""), f"{label}: until")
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
            paused_until=_date(p["paused_until"], f"{name} paused until") if p.get("paused_until") else None,
            wake=bool(p.get("wake", False)),
            wake_at=_time(p.get("wake_at") or "07:00", f"{name} wake_at"),
            ready=p.get("ready", 25),
            phone=p.get("phone", "android"),
            maps=p.get("maps", ""),
        )
        if person.phone not in ("android", "iphone"):
            raise ConfigError(f"{name}: phone must be android or iphone")
        if person.maps not in ("", "google", "apple", "waze"):
            raise ConfigError(f"{name}: maps must be google, apple or waze")
        if not isinstance(person.ready, int) or isinstance(person.ready, bool) or not 5 <= person.ready <= 180:
            raise ConfigError(f"{name}: getting-ready time must be 5 to 180 minutes")
        if not person.ntfy_topic and not person.email:
            raise ConfigError(f"{name}: needs an ntfy_topic or an email to send alerts to")
        people.append(person)
    if not people:
        raise ConfigError("Add at least one [[people]] section")

    return Config(tomtom_key=key, home=home, places=places, people=people,
                  settings=settings, ntfy=ntfy, email=email)
