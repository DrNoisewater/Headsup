"""How Headsup's notifications look: one voice and one layout for ntfy and email.

Every notification follows the same shape, built to be read at a glance:

    title:  <signal> <place> <change> · <what to do>        🔴 Work +14 min · leave by 7:38 AM
    line 1: the numbers, then what's going on                42 min · usually 28 · 💥 Crash · 🌁 Fog

Signals work like a traffic light: 🟢 normal, 🟡 a little slow, 🔴 slow enough to act on.
Problems are an icon plus one word, so they read the same on every phone: what's on the road (💥 Crash,
🚧 Roadwork, ⚠️ Hazard, ...) and the weather during the drive (🌁 Fog, 🌧️ Rain, ❄️ Snow, ...). Fine weather is
just an icon (☀️ ⛅ ☁️ 🌙). Headsup isn't a map: routes and road names are left to the maps app,
one tap away. On Android the picture beside each notification is coloured to match (see ICONS), and a
route's follow-ups share a sequence id so "now +N" and "cleared up" replace the first alert.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from urllib.parse import quote

GREEN, AMBER, RED = "🟢", "🟡", "🔴"
WORSE, WAKE, SNOOZE, ADMIN = "🔺", "⏰", "💤", "🚨"

# What's holding traffic up: an icon plus one word, so it reads at a glance on any phone
ROAD = {"a crash": "💥 Crash", "roadwork": "🚧 Roadwork", "a lane closure": "🚧 Lane closed", "a road closure": "⛔ Closed",
        "a hazard": "⚠️ Hazard", "a disabled vehicle": "🚗 Stalled car", "an emergency": "🚑 Emergency",
        "an event": "🏟️ Event"}
ROAD_LEGEND = [("💥", "Crash"), ("🚧", "Roadwork or lane closed"), ("⛔", "Road closed"), ("⚠️", "Object or hazard on the road"),
               ("🚗", "Stalled car"), ("🚑", "Emergency"), ("🏟️", "Event traffic")]
SKY = {5: "⛈️", 4: "🧊", 3: "❄️", 2: "🌧️", 1: "🌁"}  # weather severity (headsup.weather._category)

# The picture beside each notification on Android (ntfy downloads it; iPhone always shows the ntfy icon).
# Its colour matches the alert, like the title's signal: green all clear, red leave early, orange wake up,
# night blue for the evening weather heads-up, grey snoozed. Anything else gets the usual blue road ("info",
# the app icon with rounded corners; icon-day.png stays square for the iPhone home screen).
ICON_BASE = "https://raw.githubusercontent.com/DrNoisewater/Headsup/main/headsup/web/"
ICONS = ("info", "go", "late", "wake", "weather", "snooze")


def icon_url(name: str) -> str:
    return f"{ICON_BASE}icon-{name if name in ICONS else 'info'}.png"


@dataclass
class Action:
    label: str
    url: str
    background: bool = False  # True: the phone calls the address quietly (POST) instead of opening it


@dataclass
class Card:
    title: str
    body: str
    priority: str = "default"
    kind: str = "alert"
    icon: str = "info"                    # one of ICONS: the picture beside it on Android
    click: str = ""                       # opened when the notification itself is tapped
    actions: list[Action] = field(default_factory=list)
    sequence: str = ""                    # cards with the same sequence replace each other on the phone


def mins(seconds: float) -> int:
    return int(round(seconds / 60))


def ampm(v: str | time | None) -> str:
    """'07:05' -> '7:05 AM' for messages people read."""
    if not v:
        return ""
    if isinstance(v, time):
        v = v.strftime("%H:%M")
    h, m = (int(x) for x in v.split(":")[:2])
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def signal(extra: int, alert_minutes: int) -> str:
    if extra <= 2:
        return GREEN
    return RED if extra >= alert_minutes else AMBER


def _leave(leave: dict | None) -> str | None:
    return ampm(leave["leave_by"]) if leave and leave.get("leave_by") else None


def _todo(c, leave: dict | None) -> str:
    """The 'what to do' half of a title."""
    lb = _leave(leave)
    if lb:
        return f"leave by {lb}"
    return f"leave {c.excess_min} min early" if c.excess_min > 0 else "leave as usual"


def _road(c) -> str:
    """The worst thing on the road, as icon + word ('💥 Crash'), if TomTom says what it is."""
    return next((ROAD[h.what] for h in c.best.holdups if h.what in ROAD), "")


def _icons(c, wx) -> str:
    return " · ".join(x for x in (_road(c) if c else "", wx[1] if wx else "") if x)


def _with(text: str, icons: str) -> str:
    return f"{text} · {icons}" if icons else text


def _numbers(c, wx=None) -> str:
    return _with(f"{mins(c.best.travel_s)} min · usually {mins(c.normal_s)}", _icons(c, wx))


# ------------------------------------------------------------------ cards
def slow(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{RED} {name} +{c.excess_min} min · {_todo(c, leave)}", _numbers(c, wx), "high", icon="late")


def worse(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{WORSE} {name} now +{c.excess_min} min · {_todo(c, leave)}", _numbers(c, wx), "high", icon="late")


def cleared(name: str, c, leave: dict | None, wx=None) -> Card:
    todo = f"leave by {_leave(leave)}" if _leave(leave) else f"{mins(c.best.travel_s)} min"
    return Card(f"{GREEN} {name} cleared up · {todo}", _with(f"{mins(c.best.travel_s)} min · back to normal",
                                                             wx[1] if wx else ""), "low", icon="go")


def summary(entries: list[tuple[str, object, dict | None]], alert_minutes: int, wx=None) -> Card:
    """The morning (or afternoon) round-up. entries: (place name, check, leave info), fastest first."""
    many = len(entries) > 1
    lines = []
    for n, (name, c, leave) in enumerate(entries):
        ex = c.excess_min
        line = f"{name} {mins(c.best.travel_s)} min" + (f" (+{ex})" if ex > 2 else "")
        if many and _leave(leave):
            line += f" · leave {_leave(leave)}"
        lines.append(_with(f"{signal(ex, alert_minutes)} {line}" if many else line,
                           _icons(c, wx if n == 0 else None)))
    slow_ones = [e for e in entries if e[1].excess_min >= alert_minutes]
    if slow_ones:
        name, c, leave = max(slow_ones, key=lambda e: e[1].excess_min)
        return Card(f"{RED} Heads up: {name} +{c.excess_min} min · {_todo(c, leave)}", "\n".join(lines), "high", "summary",
                    icon="late")
    leaves = [e for e in entries if _leave(e[2])]
    tail = f" · leave by {_leave(leaves[0][2])}" if len(leaves) == 1 else ""
    serious = bool(wx) and wx[0] >= 3
    return Card(f"{GREEN} All clear{tail}", "\n".join(lines), "default" if serious else "low", "summary", icon="go")


def wake(plan: dict, c, wx=None) -> Card:
    drive = _with(f"{plan['place']} {plan['drive']} min · usually {plan['normally']}", _icons(c, wx))
    return Card(f"{WAKE} Wake up · leave by {ampm(plan['leave_by'])}",
                f"{drive}\n{WAKE} {plan['minutes_early']} min before your {ampm(plan['usual'])} alarm", "urgent", "wake",
                icon="wake")


def evening(wx: tuple[int, str], drives: list[tuple[str, str | None]], wake_on: bool) -> Card:
    """The night before: snow, ice or storms forecast during tomorrow's drive. wx: (severity, text with times);
    drives: (place, usual leave HH:MM)."""
    leave = drives[0][1] if len(drives) == 1 and drives[0][1] else None
    body = ", ".join(p for p, _ in drives) + (f" · usually leave {ampm(leave)}" if leave else "") + " · allow extra time"
    if wake_on:
        body += f"\n{WAKE} Wake-up is on: you'll be woken early if needed"
    return Card(f"{SKY.get(wx[0], '🌦️')} Tomorrow: {wx[1][:1].lower() + wx[1][1:]}", body, "default", "weather",
                icon="weather")


def wake_test() -> Card:
    return Card(f"{WAKE} Wake up · test", "Didn't ring loudly? Check your phone's settings for urgent ntfy alerts.",
                "urgent", "wake", icon="wake")


def alarm_set(at: str, usual: time, minutes: int) -> Card:
    """After 'Wake me early' on the evening heads-up. at: the new alarm, HH:MM."""
    return Card(f"{WAKE} Alarm set · {ampm(at)} tomorrow",
                f"{minutes} min before your usual {ampm(usual)} · earlier if traffic is slow", "low", "wake", icon="wake")


def connected() -> Card:
    """The test from the settings page."""
    return Card("👋 Headsup is connected", "Alerts will look like this.\nTap one to open directions.", kind="test")


def snoozed() -> Card:
    return Card(f"{SNOOZE} Snoozed for today", "No traffic alerts until tomorrow.", "low", "snooze", icon="snooze")


def admin(title: str, body: str) -> Card:
    return Card(f"{ADMIN} {title}", body, "default", "admin")


# ------------------------------------------------------------------ links
def maps_url(app: str, lat: float, lon: float) -> str:
    """Directions from wherever the phone is to (lat, lon), in the person's maps app."""
    ll = quote(f"{lat:.6f},{lon:.6f}")
    if app == "apple":
        return f"https://maps.apple.com/?daddr={ll}&dirflg=d"
    if app == "waze":
        return f"https://waze.com/ul?ll={ll}&navigate=yes"
    return f"https://www.google.com/maps/dir/?api=1&destination={ll}&travelmode=driving"
