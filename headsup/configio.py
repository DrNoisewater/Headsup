"""Turn config.toml into what the settings page edits, and back, with backups.

Python can read TOML but not write it, so `dump` writes it here. Only the
shapes config.toml uses are needed: strings, numbers, booleans, lists of
strings, tables, [places.x] tables and [[people]] blocks.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from datetime import date, datetime
from pathlib import Path

from .config import DAY_NAMES, ConfigError, parse, raw_trips

SECRETS = {("tomtom", "api_key"): "tomtom_key", ("ntfy", "token"): "ntfy_token", ("email", "password"): "email_password"}
SETTINGS_EDITABLE = ("timezone", "poll_minutes", "alert_minutes", "worse_minutes", "clear_minutes")
KEEP_BACKUPS = 30


# ------------------------------------------------------------- file -> page
def _days_list(v) -> list[str]:
    if v in (None, "all", "every"):
        return list(DAY_NAMES)
    return [d for d in DAY_NAMES if d in {str(x).strip().lower()[:3] for x in v}]


def _place_ui(key: str, p: dict) -> dict:
    return {"key": key, "name": p.get("name", key), "address": p.get("address", ""),
            "lat": p.get("lat"), "lon": p.get("lon")}


def _trip_ui(t: dict) -> dict:
    mode = t.get("mode") or ("arrive" if t.get("arrive_by") else "window")
    return {"place": str(t.get("place", "")), "direction": t.get("direction", "to"),
            "date": str(t["date"]) if t.get("date") else None, "days": _days_list(t.get("days")),
            "mode": mode, "arrive_by": t.get("arrive_by"), "lead": t.get("lead", 60),
            "from": str(t.get("from", "07:00")), "until": str(t.get("until", "09:30"))}


def to_ui(raw: dict) -> tuple[dict, dict]:
    """Returns (config for the page, which secrets are saved). Secrets are sent as null."""
    t, s, n, e = (raw.get(k, {}) for k in ("tomtom", "settings", "ntfy", "email"))
    key = t.get("api_key", "")
    if key.startswith("PASTE"):
        key = ""
    secrets = {"tomtom_key": bool(key), "ntfy_token": bool(n.get("token")), "email_password": bool(e.get("password"))}
    h = raw.get("home", {})
    ui = {
        "tomtom": {"api_key": None if key else ""},
        "settings": {
            "timezone": s.get("timezone", "America/New_York"),
            "poll_minutes": s.get("poll_minutes", 5), "alert_minutes": s.get("alert_minutes", 8),
            "worse_minutes": s.get("worse_minutes", 5), "clear_minutes": s.get("clear_minutes", 3),
            "holidays": s.get("holidays", ""), "days_off": [str(d) for d in s.get("days_off", [])],
            "weather": bool(s.get("weather", True)), "public_url": s.get("public_url", ""),
            "evening_heads_up": bool(s.get("evening_heads_up", True)), "evening_at": s.get("evening_at", "20:00"),
        },
        "ntfy": {"server": n.get("server", "https://ntfy.sh"), "token": None if n.get("token") else ""},
        "email": {
            "enabled": bool(e.get("enabled", False)), "smtp_host": e.get("smtp_host", "smtp.gmail.com"),
            "smtp_port": e.get("smtp_port", 587), "username": e.get("username", ""),
            "password": None if e.get("password") else "", "from": e.get("from", ""),
        },
        "home": {"address": h.get("address", ""), "lat": h.get("lat"), "lon": h.get("lon")},
        "places": [_place_ui(k, v) for k, v in raw.get("places", {}).items()],
        "people": [{
            "name": p.get("name", ""),
            "trips": [_trip_ui(t) for t in raw_trips(p, raw.get("places", {})) if isinstance(t, dict)],
            "summary_at": p.get("summary_at", "07:30"), "summary": p.get("summary", "always"),
            "ntfy_topic": p.get("ntfy_topic", ""), "email": p.get("email", ""), "admin": bool(p.get("admin", False)),
            "paused_until": str(p["paused_until"]) if p.get("paused_until") else None,
            "wake": bool(p.get("wake", False)), "wake_at": p.get("wake_at", "07:00"),
            "ready": p.get("ready", 25), "phone": p.get("phone", "android"),
            "maps": p.get("maps", ""),
        } for p in raw.get("people", [])],
    }
    return ui, secrets


# ------------------------------------------------------------- page -> file
def _str(v, what: str, limit: int = 500) -> str:
    if v is None:
        return ""
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise ConfigError(f"{what} should be text")
    v = str(v).strip()
    if len(v) > limit or any(ord(c) < 32 for c in v):
        raise ConfigError(f"{what} is too long or has odd characters")
    return v


def _num(v, what: str, kind=int):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ConfigError(f"{what} must be a number")
    try:
        n = kind(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{what} must be a number") from None
    if kind is int and n != float(v):
        raise ConfigError(f"{what} must be a whole number")
    return n


def _days_out(v, what: str):
    if not isinstance(v, list) or not v:
        return "all"
    days = [d for d in DAY_NAMES if d in {str(x).lower() for x in v}]
    if len(days) != len({str(x).lower() for x in v}):
        raise ConfigError(f"{what}: unknown day in {v}")
    return "all" if len(days) == 7 else days


def _place_out(p: dict, what: str) -> dict:
    out = {"name": _str(p.get("name"), f"{what} name", 100) or what, "address": _str(p.get("address"), f"{what} address")}
    lat, lon = _num(p.get("lat"), f"{what} lat", float), _num(p.get("lon"), f"{what} lon", float)
    if lat is not None or lon is not None:
        out["lat"], out["lon"] = lat, lon
    if not out["address"]:
        del out["address"]
    return out


def _date_out(v, what: str) -> str | None:
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)).isoformat()
    except ValueError:
        raise ConfigError(f"{what} isn't a valid date") from None


def from_ui(ui: dict, old: dict, today: date | None = None) -> dict:
    """Merge what the page sent onto the current file. Unknown keys in the file are kept.
    Past one-off trips, past days off and finished pauses are dropped."""
    today = today or date.today()
    if not isinstance(ui, dict):
        raise ConfigError("Settings were not sent in the expected form")
    raw = json.loads(json.dumps(old))  # deep copy
    sec = lambda name: ui.get(name) if isinstance(ui.get(name), dict) else {}

    for (section, field), _ in SECRETS.items():
        v = sec(section).get(field)
        raw.setdefault(section, {})
        if v is None:  # keep what's saved
            continue
        v = _str(v, field)
        if v:
            raw[section][field] = v
        else:
            raw[section].pop(field, None)
    if "api_key" not in raw["tomtom"]:
        raw["tomtom"]["api_key"] = ""

    s = sec("settings")
    raw.setdefault("settings", {})
    raw["settings"]["timezone"] = _str(s.get("timezone"), "timezone", 64) or "America/New_York"
    for k in SETTINGS_EDITABLE[1:]:
        v = _num(s.get(k), k)
        if v is None:
            raise ConfigError(f"{k} needs a number")
        raw["settings"][k] = v
    raw["settings"]["holidays"] = s.get("holidays") if s.get("holidays") in ("US", "UK", "CA") else ""
    raw["settings"]["days_off"] = sorted({d for d in (_date_out(x, "A day off") for x in (s.get("days_off") or []))
                                          if d and d >= today.isoformat()})
    raw["settings"]["weather"] = bool(s.get("weather", True))
    raw["settings"]["evening_heads_up"] = bool(s.get("evening_heads_up", True))
    raw["settings"]["evening_at"] = _str(s.get("evening_at"), "evening heads-up time", 5) or "20:00"
    url = _str(s.get("public_url"), "Headsup address", 200).rstrip("/")
    if url and not re.match(r"^https?://[^\s/]+", url):
        raise ConfigError("The Headsup address must start with http:// or https://")
    if url:
        raw["settings"]["public_url"] = url
    else:
        raw["settings"].pop("public_url", None)

    n = sec("ntfy")
    raw["ntfy"]["server"] = (_str(n.get("server"), "ntfy server", 200) or "https://ntfy.sh").rstrip("/")
    if not re.match(r"^https?://[^\s/]+", raw["ntfy"]["server"]):
        raise ConfigError("The ntfy server must start with http:// or https://")

    e = sec("email")
    raw["email"].update({
        "enabled": bool(e.get("enabled")), "smtp_host": _str(e.get("smtp_host"), "SMTP host", 200),
        "smtp_port": _num(e.get("smtp_port"), "SMTP port") or 587, "username": _str(e.get("username"), "email username"),
        "from": _str(e.get("from"), "email from"),
    })

    raw["home"] = _place_out(sec("home"), "Home")
    raw["home"]["name"] = "Home"

    places, keys = {}, set()
    for p in ui.get("places") or []:
        key = _str(p.get("key"), "place key", 60)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key or ""):
            raise ConfigError(f"Place {p.get('name')!r} has a bad key {key!r}")
        if key in keys:
            raise ConfigError(f"Two places share the key {key!r}")
        keys.add(key)
        places[key] = _place_out(p, key)
    raw["places"] = places

    people = []
    for p in ui.get("people") or []:
        name = _str(p.get("name"), "person's name", 60)
        if not name:
            raise ConfigError("Every person needs a name")
        trips = []
        for t in p.get("trips") or []:
            if not isinstance(t, dict):
                raise ConfigError(f"{name}: a trip wasn't sent in the expected form")
            if not t.get("date") and (not isinstance(t.get("days"), list) or not t["days"]):
                raise ConfigError(f"{name}: every weekly trip needs at least one day")
            mode = "arrive" if t.get("mode") == "arrive" else "window"
            trip = {"place": _str(t.get("place"), f"{name} trip place", 60)}
            if t.get("direction") == "home":
                trip["direction"] = "home"
            when = _date_out(t.get("date"), f"{name}'s one-off trip")
            if when:
                if when < today.isoformat():
                    continue  # a one-off trip that's over
                trip["date"] = when
            else:
                trip["days"] = _days_out(t.get("days"), name)
            trip["mode"] = mode
            if mode == "arrive":
                trip["arrive_by"] = _str(t.get("arrive_by"), f"{name} arrive by", 5)
                trip["lead"] = _num(t.get("lead"), f"{name} start watching") or 60
            else:
                trip["from"] = _str(t.get("from"), f"{name} trip from", 5)
                trip["until"] = _str(t.get("until"), f"{name} trip until", 5)
            trips.append(trip)
        if not trips:
            raise ConfigError(f"{name}: add at least one trip (a place, days and times)")
        summary = p.get("summary", "always")
        people.append({
            "name": name, "trips": trips,
            "summary_at": _str(p.get("summary_at"), f"{name} summary time", 5) or "07:30",
            "summary": summary, "ntfy_topic": _str(p.get("ntfy_topic"), f"{name} ntfy topic", 100),
            "email": _str(p.get("email"), f"{name} email", 200), "admin": bool(p.get("admin")),
        })
        if p.get("phone") == "iphone":
            people[-1]["phone"] = "iphone"
        if p.get("maps") in ("google", "apple", "waze"):
            people[-1]["maps"] = p["maps"]
        if p.get("wake") or p.get("wake_at") not in (None, "", "07:00") or p.get("ready") not in (None, 25):
            people[-1].update(wake=bool(p.get("wake")),
                              wake_at=_str(p.get("wake_at"), f"{name} wake time", 5) or "07:00",
                              ready=p.get("ready", 25))
        paused = _date_out(p.get("paused_until"), f"{name} paused until")
        if paused and paused >= today.isoformat():
            people[-1]["paused_until"] = paused
    raw["people"] = people
    parse(raw)  # raises ConfigError with a plain message if anything is off
    return raw


# --------------------------------------------------------------- TOML out
def _val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # JSON string escapes are valid TOML
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_val(x)}" for k, x in v.items()) + " }"
    if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
        return "[\n" + "".join(f"  {_val(x)},\n" for x in v) + "]"
    if isinstance(v, list):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    raise ConfigError(f"Can't save value {v!r}")


def _key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def _table(lines: list[str], header: str, d: dict):
    lines.append(header)
    for k, v in d.items():
        if not isinstance(v, dict):
            lines.append(f"{_key(k)} = {_val(v)}")
    lines.append("")


ORDER = ("tomtom", "settings", "ntfy", "email", "home")


def dump(raw: dict) -> str:
    lines = ["# Headsup settings. Edited from the settings page (http://<server>:8095).",
             "# You can still edit this file by hand; restart the container afterwards.", ""]
    for name in [*ORDER, *(k for k in raw if k not in ORDER and k not in ("places", "people"))]:
        if isinstance(raw.get(name), dict):
            _table(lines, f"[{_key(name)}]", raw[name])
    for key, place in raw.get("places", {}).items():
        _table(lines, f"[places.{_key(key)}]", place)
    for person in raw.get("people", []):
        _table(lines, "[[people]]", person)
    text = "\n".join(lines)
    if tomllib.loads(text) != json.loads(json.dumps(raw)):  # never write something that reads back differently
        raise ConfigError("Internal problem writing the settings; nothing was changed")
    return text


# ------------------------------------------------------------- save/backup
def writable(path: Path) -> tuple[bool, str]:
    if path.exists() and os.access(path, os.W_OK):
        return True, ""
    if not path.exists() and os.access(path.parent, os.W_OK):
        return True, ""
    return False, (f"Headsup can't save to {path}. On the server, in the Headsup folder, run: "
                   "sudo chown 1000 config.toml  and make sure docker-compose.yml doesn't mount it with :ro, "
                   "then: docker compose up -d")


def backup_dir(data_dir: str | Path) -> Path:
    return Path(data_dir) / "config-backups"


def save(path: Path, text: str, data_dir: str | Path) -> None:
    """Back up the current file, then write the new one in place (works on a single-file bind mount)."""
    ok, hint = writable(path)
    if not ok:
        raise ConfigError(hint)
    bdir = backup_dir(data_dir)
    if path.exists():
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        (bdir / f"config-{stamp}.toml").write_bytes(path.read_bytes())
        for old in sorted(bdir.glob("config-*.toml"))[:-KEEP_BACKUPS]:
            old.unlink(missing_ok=True)
    with path.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def backups(data_dir: str | Path) -> list[dict]:
    out = []
    for p in sorted(backup_dir(data_dir).glob("config-*.toml"), reverse=True):
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size,
                    "when": datetime.fromtimestamp(st.st_mtime).strftime("%a %d %b %Y, %I:%M %p").replace(", 0", ", ")})
    return out


def read_backup(data_dir: str | Path, name: str) -> dict:
    if not re.fullmatch(r"config-[0-9-]+\.toml", name or ""):
        raise ConfigError("Unknown backup")
    p = backup_dir(data_dir) / name
    if not p.exists():
        raise ConfigError("That backup no longer exists")
    return tomllib.loads(p.read_text(encoding="utf-8"))
