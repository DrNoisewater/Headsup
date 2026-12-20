"""The web page on the server: live status (public) and settings (password).

  http://<server>:8095            status + settings page
  /health                         for Portainer/uptime checks
  /api                            status rows as JSON (kept for older scripts)
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import tomllib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from typing import Callable

from . import __version__, cards, configio
from .auth import COOKIE, SESSION_DAYS, Auth
from .cards import ampm, mins
from .config import ConfigError, EmailConfig, NtfyConfig, parse, read_raw
from .engine import Engine
from .notify import Notifier
from .tomtom import Holdup, Route, TomTom, TomTomError, countries
from .weather import LEGEND

log = logging.getLogger("headsup.web")
PAGE = Path(__file__).parent / "web" / "index.html"
ICONS = {f"/{p.name}": "image/svg+xml" if p.suffix == ".svg" else "image/png" for p in PAGE.parent.glob("icon-*.*")}
MAX_BODY = 256 * 1024
SOURCE = {"yours": "your history", "tomtom": "TomTom typical"}
_CONFIRM = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Headsup</title><style>body{font:17px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:90vh;
margin:0;background:#0f1115;color:#e8eaf0}main{text-align:center;padding:24px}button{font:inherit;font-weight:600;padding:12px 22px;
border:0;border-radius:99px;background:#4f7cff;color:#fff;cursor:pointer}p{color:#b3bbc8}</style><main><div style="font-size:44px">%ICON%</div>
<h1>%Q%</h1><p>%TEXT%</p>
<button id=b>%BTN%</button><p id=m></p></main><script>b.onclick=async()=>{b.disabled=true;try{const r=await(await fetch(
location.href,{method:"POST",headers:{"X-Headsup":"1"}})).json();m.textContent=r.ok?r.message:r.error}catch(e){m.textContent=
"Couldn't reach Headsup."}};</script>"""


def _confirm(icon: str, q: str, text: str, btn: str) -> str:
    return _CONFIRM.replace("%ICON%", icon).replace("%Q%", q).replace("%TEXT%", text).replace("%BTN%", btn)


SNOOZE_PAGE = _confirm("💤", "Snooze today's alerts?", "No more traffic alerts today. Back on watch tomorrow.", "Snooze today")
EARLY_PAGE = _confirm("⏰", "Wake up early tomorrow?", f"Your Headsup wake-up moves {Engine.EARLY_MIN} min earlier tomorrow, "
                      "and earlier still if traffic is slow.", "Wake me early")


def _query(path: str) -> dict:
    return {k: v[0] for k, v in parse_qs(path.partition("?")[2]).items()}


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _timezones() -> list[str]:
    try:
        from zoneinfo import available_timezones
        zones = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix", "right")))
        return zones + ["UTC"]
    except Exception:
        return ["America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "UTC"]


class App:
    """Holds the running engine (None while Headsup isn't set up yet) and the config file."""

    def __init__(self, config_path: str | Path, build: Callable[[object], Engine],
                 engine: Engine | None = None, config_error: str | None = None):
        self.config_path = Path(config_path)
        self.build = build
        self.engine = engine
        self.config_error = config_error
        self.lock = threading.Lock()
        self.data_dir = engine.cfg.settings.data_dir if engine else self._data_dir_guess()
        self.auth = Auth(self.data_dir)
        self._zones: list[str] | None = None

    def _data_dir_guess(self) -> str:
        try:
            return read_raw(self.config_path).get("settings", {}).get("data_dir", "/data")
        except ConfigError:
            return "/data"

    def raw(self) -> dict:
        try:
            return read_raw(self.config_path)
        except ConfigError:
            if self.config_path.exists():
                raise
            return {}

    def revision(self) -> str:
        try:
            return hashlib.sha256(self.config_path.read_bytes()).hexdigest()[:16]
        except OSError:
            return "none"

    @property
    def timezones(self) -> list[str]:
        if self._zones is None:
            self._zones = _timezones()
        return self._zones

    # -------------------------------------------------------------- reading
    def now(self) -> datetime:
        tz = self.engine.cfg.settings.timezone if self.engine else "America/New_York"
        try:
            return datetime.now(ZoneInfo(tz))
        except Exception:
            return datetime.now().astimezone()

    def health(self) -> tuple[int, dict]:
        """For Docker and uptime checks: quick, no traffic or weather lookups."""
        e = self.engine
        ok = bool(e) and e.state.fail_streak < 10
        last_ok = e.state.last_ok.isoformat() if e and e.state.last_ok else None
        return (200 if ok or not e else 503), {"ok": ok, "last_ok": last_ok, "setup_needed": not e}

    def status(self) -> dict:
        e = self.engine
        rows, weather, holiday, paused, wake = [], None, None, [], []
        if e:
            now = self.now()
            for key in e.routes():
                c = e.state.latest.get(key)
                row = {"key": key, "route": key, "direction": "home" if key.endswith("~home") else "to",
                       "place": e._name(key), "label": e._name(key), "error": e.state.errors.get(key),
                       "leave": e.leave_info(key, now)}
                if c:
                    b = c.best
                    row.update(checked=c.when.strftime("%a %I:%M %p").replace(" 0", " "), minutes=mins(b.travel_s),
                               normal=mins(c.normal_s), extra=c.excess_min, via=b.via,
                               normal_from=SOURCE.get(c.normal_source, c.normal_source),
                               holdup=(f"{b.holdups[0].what} on {b.holdups[0].road}" if b.holdups else ""))
                rows.append(row)
            holiday = e.day_off(now.date())
            paused = [p.name + ("" if p.paused(now.date()) else " (today)") for p in e.cfg.people
                      if p.paused(now.date()) or e.snoozed(p, now.date().isoformat())]
            wake = [self._wake_view(w) for w in (e.wake_plan(p, now) for p in e.cfg.people) if w]
            if e.weather and e.cfg.settings.weather and "home" in e.coords:
                try:
                    weather = e.weather.today(*e.coords["home"], e.cfg.settings.timezone, now, e.fahrenheit())
                except Exception:
                    log.exception("Weather lookup failed")
        return {
            "version": __version__, "ok": bool(e) and e.state.fail_streak < 10,
            "last_ok": e.state.last_ok.isoformat() if e and e.state.last_ok else None,
            "fail_streak": e.state.fail_streak if e else 0, "config_error": self.config_error,
            "alert_minutes": e.cfg.settings.alert_minutes if e else 8, "places": rows,
            "weather": weather, "holiday": holiday, "paused": paused, "wake": wake,
        }

    @staticmethod
    def _wake_view(plan: dict) -> dict:
        h, m = (int(x) for x in plan["alarm"].split(":"))
        return {**plan, "hour": h, "minute": m, "alarm_text": ampm(plan["alarm"]), "wake_early": "yes" if plan["early"] else "no",
                "usual_text": ampm(plan["usual"]), "leave_text": ampm(plan["leave_by"])}

    def wake(self, name: str) -> dict:
        """When one person should get up today; checks the drive now if the last check is old.
        Used by the iPhone Shortcut that sets a real alarm."""
        e = self.engine
        if not e:
            return {"ok": False, "error": "Headsup isn't set up yet"}
        p = next((x for x in e.cfg.people if x.name.lower() == name.strip().lower()), None)
        if not p:
            return {"ok": False, "error": f"No person called {name!r}"}
        now = self.now()
        with e.lock:
            t = e.wake_trip(p, now)
            if not t:
                why = "Wake-up is off for " + p.name if not p.wake else "No drive that needs a wake-up today"
                return {"ok": True, "person": p.name, "early": False, "alarm": None, "message": why}
            c = e.state.latest.get(t.route)
            arrive = now.replace(hour=t.arrive_by.hour, minute=t.arrive_by.minute, second=0, microsecond=0)
            if (not c or c.when.date() != now.date() or now - c.when > timedelta(minutes=10)) and now < arrive:
                c = e.check_place(t.route, now) or c
            plan = self._wake_view(e.wake_plan(p, now, c))
        plan["message"] = (f"Get up at {plan['alarm_text']} ({plan['minutes_early']} min early): leave by "
                           f"{plan['leave_text']} for {plan['place']}." if plan["early"] else
                           f"Your usual {plan['usual_text']} alarm is fine." if plan["leave_by"] else
                           "No traffic check yet; keep your usual alarm.")
        return {"ok": True, **plan}

    def test_wake(self, body: dict) -> dict:
        e = self.engine
        p = e and next((x for x in e.cfg.people if x.name == body.get("person")), None)
        if not p:
            return {"ok": False, "error": "Save this person first, then test"}
        e.send_wake_test(p)
        return {"ok": True, "message": f"Sent an urgent test alarm to {p.name}."}

    def usual(self) -> dict:
        """Usual drive minutes per route, for showing when arrive-by trips are watched."""
        e = self.engine
        if not e:
            return {}
        now, out = self.now(), {}
        for p in e.cfg.people:
            for t in p.trips:
                if t.route not in out:
                    s = e.usual_s(t, now)
                    out[t.route] = mins(s) if s else None
        for key in e.routes():
            if key not in out:
                s = e.store.last_typical(key)
                out[key] = mins(s) if s else None
        return out

    def history(self, route: str, days: int) -> dict:
        e = self.engine
        if not e or route.split("~")[0] not in e.cfg.places:
            return {"route": route, "label": route, "days": [], "usual": []}
        data = e.store.history(route, self.now(), max(1, min(60, days)))
        return {"route": route, "label": e._name(route), **data}

    def config_view(self) -> dict:
        raw = self.raw()
        ui, secrets = configio.to_ui(raw)
        ok, hint = configio.writable(self.config_path)
        s = raw.get("settings", {})
        labels = dict(self.engine.labels) if self.engine else {}
        return {
            "config": ui, "secrets": secrets, "labels": labels, "revision": self.revision(), "usual": self.usual(),
            "timezones": self.timezones,
            "info": {"config_path": str(self.config_path), "writable": ok, "writable_hint": hint,
                     "status_port": s.get("status_port", 8080), "data_dir": self.data_dir,
                     "version": __version__, "running": self.engine is not None},
        }

    # -------------------------------------------------------------- writing
    def save(self, ui: dict, revision: str | None) -> dict:
        with self.lock:
            if revision and revision != self.revision():
                raise Conflict("The settings file was changed somewhere else since you opened this page. "
                               "Reload to see the latest, then make your changes again.")
            return self._write(configio.from_ui(ui, self.raw(), today=self.now().date()))

    def restore(self, name: str) -> dict:
        with self.lock:
            raw = configio.read_backup(self.data_dir, name)
            parse(raw)
            return self._write(raw)

    def _write(self, raw: dict) -> dict:
        cfg = parse(raw)
        text = configio.dump(raw)
        configio.save(self.config_path, text, self.data_dir)
        log.info("Settings saved from the settings page")
        self.config_error = None
        if self.engine:
            warnings = self.engine.apply_config(cfg)
        else:
            self.engine = self.build(cfg)
            warnings = self.engine.resolve()
        if cfg.settings.data_dir != self.data_dir:
            warnings.append("The data folder setting changes after a restart: docker restart headsup")
        return {"ok": True, "warnings": warnings, "labels": dict(self.engine.labels), "revision": self.revision()}

    # ---------------------------------------------------------------- tests
    def _secret(self, value, section: str, field: str) -> str:
        if value is None:
            return str(self.raw().get(section, {}).get(field, ""))
        return str(value).strip()

    def _tomtom(self, key_value) -> TomTom:
        key = self._secret(key_value, "tomtom", "api_key")
        if not key or key.startswith("PASTE"):
            raise TomTomError("Add your TomTom API key first (Advanced tab)")
        s = self.engine.cfg.settings if self.engine else None
        return TomTom(key, timeout=12, country=countries(s.holidays, s.timezone) if s else "US")

    def test_tomtom(self, body: dict) -> dict:
        self._tomtom(body.get("api_key")).geocode("Times Square, New York, NY")
        return {"ok": True, "message": "The key works."}

    def test_address(self, body: dict) -> dict:
        address = str(body.get("address") or "").strip()
        if not address:
            return {"ok": False, "error": "Type an address first"}
        lat, lon, label = self._tomtom(body.get("api_key")).geocode(address)
        return {"ok": True, "lat": lat, "lon": lon, "label": label}

    def preview(self, q: dict) -> dict:
        """Sample notifications, built by the same code as the real ones, for the settings page."""
        e = self.engine
        alert = e.cfg.settings.alert_minutes if e else 8
        place = str(q.get("place") or "Work")[:60]
        base = (e.cfg.settings.public_url if e else "") or str(q.get("url") or "")
        normal = 28 * 60
        fast = Route(normal + 60, normal, 24 * 60, 0, 30000, "I-71")
        slow = Route(normal + 14 * 60, normal, 24 * 60, 14 * 60, 30000, "I-71", [Holdup("I-71 N", "a crash", 14 * 60)])
        back = Route(normal + 19 * 60, normal, 25 * 60, 0, 33000, "US-22")
        check = lambda *r: SimpleNamespace(best=min(r, key=lambda x: x.travel_s), routes=list(r), normal_s=normal,
                                           excess_min=mins(min(x.travel_s for x in r) - normal))
        leave = {"leave_by": "07:38", "arrive_by": "08:30", "usual_leave": "08:01"}
        calm = {"leave_by": "08:00", "arrive_by": "08:30", "usual_leave": "08:01"}
        wake = {"place": place, "drive": 42, "normally": 28, "leave_by": "07:48", "minutes_early": 22, "usual": "07:45"}
        out = [("Evening heads-up", cards.evening((3, "Snow likely 6–9am"), [(place, "08:01")], True)),
               ("Wake-up", cards.wake(wake, check(slow), (3, "❄️ Snow"))),
               ("Morning summary", cards.summary([(place, check(fast), calm)], alert, (0, "☀️"))),
               ("Slow traffic", cards.slow(place, check(slow, back), leave, (1, "🌁 Fog"))),
               ("Cleared up", cards.cleared(place, check(fast), calm, (0, "⛅"))),
               ("Snoozed", cards.snoozed())]
        acts = lambda c: (["Directions"] if c.kind not in ("snooze", "weather") else []) + \
            (["Snooze today"] if base and c.kind not in ("snooze", "weather") else []) + \
            ([f"⏰ Wake me {Engine.EARLY_MIN} min early"] if base and c.kind == "weather" else []) + (["Details"] if base else [])
        return {"cards": [{"label": label, "title": c.title, "body": c.body, "priority": c.priority, "actions": acts(c),
                           "icon": f"/icon-{c.icon}.png"} for label, c in out], "buttons": bool(base),
                "legend": [[i, t] for i, t in cards.ROAD_LEGEND + LEGEND]}

    def early(self, q: dict) -> dict:
        r = self.engine and self.engine.wake_early(str(q.get("p", "")), str(q.get("d", "")), str(q.get("t", "")))
        if not r:
            return {"ok": False, "error": "This link isn't valid (it may be from another day)."}
        return {"ok": True, "message": f"Done. {r['person']} will be woken {r['minutes']} min early."}

    def snooze(self, q: dict) -> dict:
        p = self.engine and self.engine.snooze(str(q.get("p", "")), str(q.get("d", "")), str(q.get("t", "")))
        if not p:
            return {"ok": False, "error": "This snooze link isn't valid (it may be from another day)."}
        return {"ok": True, "message": f"Snoozed {p.name} for today."}

    def test_ntfy(self, body: dict) -> dict:
        topic = str(body.get("topic") or "").strip()
        if not topic:
            return {"ok": False, "error": "Add a topic first"}
        server = (str(body.get("server") or "https://ntfy.sh")).strip().rstrip("/")
        cfg = SimpleNamespace(ntfy=NtfyConfig(server=server, token=self._secret(body.get("token"), "ntfy", "token")))
        card = cards.connected()
        ok = Notifier(cfg)._ntfy(topic, card.title, card.body, card.priority, [], icon=card.icon)
        return {"ok": True, "message": "Sent. Check the ntfy app."} if ok else \
            {"ok": False, "error": "Couldn't send. Check the ntfy server address (and token, if it needs one)."}

    def test_email(self, body: dict) -> dict:
        e = body.get("email") or {}
        to = str(body.get("to") or "").strip()
        if not to:
            return {"ok": False, "error": "Add an email address first"}
        cfg = SimpleNamespace(email=EmailConfig(
            enabled=True, smtp_host=str(e.get("smtp_host") or ""), smtp_port=int(e.get("smtp_port") or 587),
            username=str(e.get("username") or ""), password=self._secret(e.get("password"), "email", "password"),
            sender=str(e.get("from") or e.get("username") or "")))
        ok = Notifier(cfg)._email(to, "Headsup test 👋", "Email alerts are working.")
        return {"ok": True, "message": f"Sent to {to}."} if ok else \
            {"ok": False, "error": "Couldn't send. Check the server, port, username and password."}


def send_message(app: "App", body: dict) -> dict:
    """The admin's own message to some or all people, using the saved settings."""
    if not app.engine:
        return {"ok": False, "error": "Finish setting up and save first, so Headsup knows who to send to."}
    title = str(body.get("title") or "").strip()[:120]
    message = str(body.get("message") or "").strip()[:2000]
    priority = body.get("priority") if body.get("priority") in ("low", "default", "high", "urgent") else "default"
    if not message:
        return {"ok": False, "error": "Write a message first"}
    names = body.get("to")
    people = [p for p in app.engine.cfg.people if not isinstance(names, list) or p.name in names]
    if not people:
        return {"ok": False, "error": "Pick at least one person"}
    tags = {"urgent": ["rotating_light"], "high": ["warning"]}.get(priority, ["speech_balloon"])
    results = {p.name: app.engine.notifier.send(p, title or "Message from Headsup", message, priority, tags, kind="message")
               for p in people}
    log.info("Admin message sent to %s", ", ".join(f"{n} ({'ok' if ok else 'failed'})" for n, ok in results.items()))
    failed = [n for n, ok in results.items() if not ok]
    if failed:
        return {"ok": False, "results": results, "error": "Couldn't reach " + ", ".join(failed) +
                ". Check their ntfy topic or email (Send test on the People tab)."}
    return {"ok": True, "results": results, "message": "Sent to " + ", ".join(results) + "."}


class Conflict(Exception):
    pass


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Headsup"

        def log_message(self, *a):
            pass

        # ------------------------------------------------------------ helpers
        def _send(self, code: int, body: str | bytes, ctype: str, cookie: str | None = None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, obj, cookie: str | None = None):
            self._send(code, json.dumps(obj), "application/json", cookie)

        def _session_cookie(self, token: str) -> str:
            return f"{COOKIE}={token}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Strict"

        def _logged_in(self) -> bool:
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            return COOKIE in c and app.auth.valid(c[COOKIE].value)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("Request too large")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return data

        # ---------------------------------------------------------------- GET
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            try:
                if path == "/health":
                    return self._json(*app.health())
                if path == "/api":
                    return self._json(200, app.status()["places"])
                if path == "/api/status":
                    return self._json(200, app.status())
                q = _query(self.path)
                if path == "/api/wake":  # public, like the status page: for the iPhone alarm Shortcut
                    return self._json(200, app.wake(q.get("person", "")))
                if path == "/api/history":  # same drive times the public status shows, over time
                    return self._json(200, app.history(q.get("route", ""), _int(q.get("days"), 21)))
                if path == "/api/snooze":  # from an alert's Snooze button opened in a browser: confirm first
                    return self._send(200, SNOOZE_PAGE, "text/html; charset=utf-8")
                if path == "/api/early":
                    return self._send(200, EARLY_PAGE, "text/html; charset=utf-8")
                if path == "/api/auth":
                    return self._json(200, {"setup_needed": app.auth.setup_needed, "logged_in": self._logged_in()})
                if path.startswith("/api/"):
                    if not self._logged_in():
                        return self._json(401, {"error": "Please log in"})
                    if path == "/api/config":
                        return self._json(200, app.config_view())
                    if path == "/api/preview":
                        return self._json(200, app.preview(q))
                    if path == "/api/sent":
                        items = app.engine.store.sent(_int(q.get("limit"), 100)) if app.engine else []
                        return self._json(200, {"items": items})
                    if path == "/api/holidays":
                        from .holidays import holidays
                        year = app.now().year
                        days = [{"date": d.isoformat(), "name": n} for y in (year, year + 1)
                                for d, n in holidays(q.get("country", ""), y)]
                        return self._json(200, {"holidays": days})
                    if path == "/api/backups":
                        return self._json(200, {"backups": configio.backups(app.data_dir)})
                    return self._json(404, {"error": "Not found"})
                if path in ICONS:
                    return self._send(200, (PAGE.parent / path[1:]).read_bytes(), ICONS[path])
                if path in ("/", "/index.html", "/settings"):
                    return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                return self._send(404, "Not found", "text/plain")
            except (ConfigError, tomllib.TOMLDecodeError) as e:
                return self._json(500, {"error": str(e)})
            except Exception:
                log.exception("Web page error")
                return self._json(500, {"error": "Something went wrong; see the container log"})

        # --------------------------------------------------------------- POST
        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if self.headers.get("X-Headsup") != "1":  # blocks forms posted from other sites
                return self._json(403, {"error": "Forbidden"})
            ip = self.client_address[0]
            try:
                body = self._body()
                if path == "/api/auth/setup":
                    if not app.auth.setup_needed:
                        return self._json(400, {"error": "A password is already set. Log in instead."})
                    token = app.auth.set_password(str(body.get("password") or ""))
                    return self._json(200, {"ok": True}, self._session_cookie(token))
                if path == "/api/auth/login":
                    wait = app.auth.blocked_for(ip)
                    if wait:
                        return self._json(429, {"error": f"Too many wrong tries. Wait {wait // 60 + 1} min."})
                    if not app.auth.check_password(str(body.get("password") or "")):
                        app.auth.failed(ip)
                        return self._json(401, {"error": "Wrong password"})
                    app.auth.succeeded(ip)
                    return self._json(200, {"ok": True}, self._session_cookie(app.auth.new_session()))
                if path in ("/api/snooze", "/api/early"):  # buttons on alerts; the link carries its own key
                    q = _query(self.path)
                    return self._json(200, app.snooze(q) if path == "/api/snooze" else app.early(q))
                if path == "/api/auth/logout":
                    return self._json(200, {"ok": True}, f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")

                if not self._logged_in():
                    return self._json(401, {"error": "Please log in"})
                if path == "/api/auth/password":
                    if not app.auth.check_password(str(body.get("current") or "")):
                        return self._json(400, {"error": "Current password is wrong"})
                    token = app.auth.set_password(str(body.get("new") or ""))
                    return self._json(200, {"ok": True}, self._session_cookie(token))
                if path == "/api/config":
                    return self._json(200, app.save(body.get("config"), body.get("revision")))
                if path == "/api/message":
                    return self._json(200, send_message(app, body))
                if path == "/api/backups/restore":
                    return self._json(200, app.restore(str(body.get("name") or "")))
                tests = {"/api/test/tomtom": app.test_tomtom, "/api/test/address": app.test_address,
                         "/api/test/ntfy": app.test_ntfy, "/api/test/email": app.test_email, "/api/test/wake": app.test_wake}
                if path in tests:
                    try:
                        return self._json(200, tests[path](body))
                    except TomTomError as e:
                        return self._json(200, {"ok": False, "error": str(e)})
                return self._json(404, {"error": "Not found"})
            except Conflict as e:
                return self._json(409, {"error": str(e)})
            except (ConfigError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            except Exception:
                log.exception("Web page error")
                return self._json(500, {"error": "Something went wrong; see the container log"})

    return Handler


def serve(app: App, port: int):
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(app))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
