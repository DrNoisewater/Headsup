"""How Headsup's notifications look: one voice and one layout for ntfy and email.

Every notification follows the same shape:

    title:  <signal> <place> <what's happening> · <what to do>
    line 1: the numbers (all a collapsed notification shows): "42 min via I-71 · usually 28"
    then:   at most a few short lines, each led by a glyph: why (🚧), a real alternative (↪️), weather

Signals work like a traffic light: 🟢 normal, 🟡 a little slow, 🔴 slow enough to act on.

Weather stays quiet: it only appears when it could change the drive, as one line at the bottom.
Snow, ice and storms also get a short tag at the end of the title, since roads can turn slow after the check.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from urllib.parse import quote

GREEN, AMBER, RED = "🟢", "🟡", "🔴"
WORSE, WAKE, SNOOZE, ADMIN = "🔺", "⏰", "💤", "🚨"
CAUSE, BACKUP = "🚧", "↪️"

# Weather by severity (headsup.weather._category): 5 storm, 4 ice, 3 snow, 2 heavy rain, 1 fog
SKY = {5: "⛈️", 4: "🧊", 3: "❄️", 2: "🌧️", 1: "🌫️"}
SKY_WORD = {5: "storms", 4: "ice", 3: "snow"}  # serious enough for the title

# Shown beside each notification on Android (ntfy downloads it; iPhone always shows the ntfy icon).
ICON_URL = "https://raw.githubusercontent.com/DrNoisewater/Headsup/main/headsup/web/icon-day.png"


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
    click: str = ""                       # opened when the notification itself is tapped
    actions: list[Action] = field(default_factory=list)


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


def _cause(c) -> str | None:
    """'Crash on I-71 N': the main holdup, without the article."""
    if not c.best.holdups:
        return None
    h = c.best.holdups[0]
    what = h.what.split(" ", 1)[1] if h.what.split(" ", 1)[0] in ("a", "an") and " " in h.what else h.what
    return f"{what[:1].upper() + what[1:]} on {h.road}"


def _backup(c) -> str | None:
    """Another route, only when it's a real option (within 5 min of the fastest)."""
    b = c.best
    others = [r for r in c.routes if r is not b and r.travel_s - b.travel_s <= 300]
    if not others:
        return None
    o = min(others, key=lambda r: r.travel_s)
    return f"{BACKUP} Or {o.via}, {mins(o.travel_s)} min"


def sky_line(wx: tuple[int, str] | None) -> str | None:
    return f"{SKY.get(wx[0], '🌦️')} {wx[1]}" if wx else None


def _sky_tag(wx: tuple[int, str] | None) -> str:
    return f" · {SKY[wx[0]]} {SKY_WORD[wx[0]]}" if wx and wx[0] in SKY_WORD else ""


def _lines(*lines) -> str:
    return "\n".join(x for x in lines if x)


def _detail(c, wx=None) -> str:
    """Line 1 (what a collapsed notification shows): the numbers. Then why, a real alternative, weather."""
    b = c.best
    cause = _cause(c)
    return _lines(f"{mins(b.travel_s)} min via {b.via} · usually {mins(c.normal_s)}",
                  cause and f"{CAUSE} {cause}", _backup(c), sky_line(wx))


# ------------------------------------------------------------------ cards
def slow(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{RED} {name} +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", _detail(c, wx), "high")


def worse(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{WORSE} {name} now +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", _detail(c, wx), "high")


def cleared(name: str, c, leave: dict | None) -> Card:
    b = c.best
    todo = f"leave by {_leave(leave)}" if _leave(leave) else f"{mins(b.travel_s)} min"
    return Card(f"{GREEN} {name} cleared up · {todo}", f"{mins(b.travel_s)} min via {b.via} · back to normal", "low")


def summary(entries: list[tuple[str, object, dict | None]], alert_minutes: int, wx=None) -> Card:
    """The morning (or afternoon) round-up. entries: (place name, check, leave info), fastest first."""
    many = len(entries) > 1
    lines = []
    for name, c, leave in entries:
        ex = c.excess_min
        line = f"{name} {mins(c.best.travel_s)} min" + (f" (+{ex})" if ex > 2 else "")
        if ex >= alert_minutes and (cause := _cause(c)):
            line += f" · {cause}"
        elif many and _leave(leave):
            line += f" · leave {_leave(leave)}"
        elif not many:
            line += f" via {c.best.via}"
        lines.append(f"{signal(ex, alert_minutes)} {line}" if many else line)
    lines.append(sky_line(wx))
    slow_ones = [e for e in entries if e[1].excess_min >= alert_minutes]
    if slow_ones:
        name, c, leave = max(slow_ones, key=lambda e: e[1].excess_min)
        return Card(f"{RED} Heads up: {name} +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", _lines(*lines),
                    "high", "summary")
    leaves = [e for e in entries if _leave(e[2])]
    tail = f" · leave by {_leave(leaves[0][2])}" if len(leaves) == 1 else ""
    return Card(f"{GREEN} All clear{tail}{_sky_tag(wx)}", _lines(*lines), "default" if _sky_tag(wx) else "low", "summary")


def wake(plan: dict, c, wx=None) -> Card:
    cause = _cause(c)
    return Card(f"{WAKE} Wake up · leave by {ampm(plan['leave_by'])}",
                _lines(f"{plan['place']} {plan['drive']} min · usually {plan['normally']}",
                       f"{WAKE} {plan['minutes_early']} min before your {ampm(plan['usual'])} alarm",
                       cause and f"{CAUSE} {cause}", sky_line(wx)), "urgent", "wake")


def evening(wx: tuple[int, str], drives: list[tuple[str, str | None]], wake_on: bool) -> Card:
    """The night before: snow, ice or storms forecast during tomorrow's drive. drives: (place, usual leave HH:MM)."""
    first = ", ".join(p for p, _ in drives)
    leave = drives[0][1] if len(drives) == 1 and drives[0][1] else None
    return Card(f"{SKY.get(wx[0], '🌦️')} Tomorrow: {wx[1][:1].lower() + wx[1][1:]}",
                _lines(f"{first}" + (f" · usually leave {ampm(leave)}" if leave else "") + " · allow extra time",
                       wake_on and f"{WAKE} Wake-up is on: you'll be woken early if needed"), "default", "weather")


def wake_test() -> Card:
    return Card(f"{WAKE} Wake up · test", "Didn't ring loudly? Check your phone's settings for urgent ntfy alerts.",
                "urgent", "wake")


def snoozed() -> Card:
    return Card(f"{SNOOZE} Snoozed for today", "No traffic alerts until tomorrow.", "low", "snooze")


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
