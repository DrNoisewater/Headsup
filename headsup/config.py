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
class Person:
    name: str
    places: list[str]
    days: set[int]
    watch_from: time
    watch_until: time
    summary_at: time | None
    summary: str  # "always" | "only_if_slow" | "off"
    ntfy_topic: str = ""
    email: str = ""
    admin: bool = False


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
    return Place(
        key=key,
        name=raw.get("name", key),
        address=raw.get("address", ""),
        lat=raw.get("lat"),
        lon=raw.get("lon"),
        days=_days(raw.get("days")),
    )


def load(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"No config file at {path}. Copy config.example.toml to config.toml and fill it in.")
    with path.open("rb") as f:
        raw = tomllib.load(f)

    key = raw.get("tomtom", {}).get("api_key", "")
    if not key or key.startswith("PASTE"):
        raise ConfigError("Add your TomTom API key under [tomtom] api_key")

    home = _place("home", raw.get("home", {}))
    places = {k: _place(k, v) for k, v in raw.get("places", {}).items()}
    if not places:
        raise ConfigError("Add at least one [places.<name>] section")

    s = raw.get("settings", {})
    settings = Settings(**{k: v for k, v in s.items() if k in Settings.__dataclass_fields__})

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
        missing = [k for k in p.get("places", []) if k not in places]
        if missing:
            raise ConfigError(f"{name}: unknown places {missing}; they must match a [places.<name>] section")
        summary = p.get("summary", "always")
        if summary not in ("always", "only_if_slow", "off"):
            raise ConfigError(f"{name}: summary must be always, only_if_slow or off")
        person = Person(
            name=name,
            places=list(p.get("places", [])),
            days=_days(p.get("days")),
            watch_from=_time(p.get("watch_from", "07:00"), f"{name} watch_from"),
            watch_until=_time(p.get("watch_until", "09:30"), f"{name} watch_until"),
            summary_at=_time(p.get("summary_at", "07:30"), f"{name} summary_at"),
            summary=summary,
            ntfy_topic=p.get("ntfy_topic", ""),
            email=p.get("email", ""),
            admin=bool(p.get("admin", False)),
        )
        if not person.ntfy_topic and not person.email:
            raise ConfigError(f"{name}: needs an ntfy_topic or an email to send alerts to")
        if person.watch_from >= person.watch_until:
            raise ConfigError(f"{name}: watch_from must be before watch_until")
        people.append(person)
    if not people:
        raise ConfigError("Add at least one [[people]] section")

    return Config(tomtom_key=key, home=home, places=places, people=people,
                  settings=settings, ntfy=ntfy, email=email)
