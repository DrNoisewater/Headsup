"""How Headsup's notifications look: one voice and one layout for ntfy and email.

Every notification follows the same shape:

    title:  <signal> <place> <what's happening> · <what to do>
    body:   short lines, each led by a glyph, so the eye can jump to the one it wants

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
CAUSE, FASTEST, BACKUP, PLAN = "🚧", "🛣️", "↪️", "🏁"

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


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _leave(leave: dict | None) -> str | None:
    return ampm(leave["leave_by"]) if leave and leave.get("leave_by") else None


def _todo(c, leave: dict | None) -> str:
    """The 'what to do' half of a title."""
    lb = _leave(leave)
    if lb:
        return f"leave by {lb}"
    return f"leave {c.excess_min} min early" if c.excess_min > 0 else "leave as usual"


def _cause(c) -> str | None:
    if not c.best.holdups:
        return None
    h = c.best.holdups[0]
    return f"{CAUSE} {_cap(h.what)} on {h.road} · +{mins(h.delay_s)} min"


def _plan(c, leave: dict | None) -> str:
    lb = _leave(leave)
    if lb:
        usual = ampm(leave.get("usual_leave"))
        tail = f" · usually {usual}" if usual and usual != lb else ""
        return f"{PLAN} Leave {lb} → arrive {ampm(leave['arrive_by'])}{tail}"
    return f"{PLAN} Leave about {c.excess_min} min earlier than usual"


def sky_line(wx: tuple[int, str] | None) -> str | None:
    return f"{SKY.get(wx[0], '🌦️')} {wx[1]}" if wx else None


def _sky_tag(wx: tuple[int, str] | None) -> str:
    return f" · {SKY[wx[0]]} {SKY_WORD[wx[0]]}" if wx and wx[0] in SKY_WORD else ""


def _detail(c, leave: dict | None, wx=None) -> str:
    b = c.best
    lines = [f"{mins(b.travel_s)} min now · usually {mins(c.normal_s)}"]
    if cause := _cause(c):
        lines.append(cause)
    lines.append(f"{FASTEST} Fastest: {b.via}")
    others = [r for r in c.routes if r is not b]
    if others:
        o = min(others, key=lambda r: r.travel_s)
        lines.append(f"{BACKUP} Backup: {o.via} · {mins(o.travel_s)} min")
    lines.append(_plan(c, leave))
    if sky := sky_line(wx):
        lines.append(sky)
    return "\n".join(lines)


# ------------------------------------------------------------------ cards
def slow(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{RED} {name} +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", _detail(c, leave, wx), "high")


def worse(name: str, c, leave: dict | None, wx=None) -> Card:
    return Card(f"{WORSE} {name} now +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", _detail(c, leave, wx), "high")


def cleared(name: str, c, leave: dict | None) -> Card:
    b = c.best
    lines = [f"Back to normal: {mins(b.travel_s)} min via {b.via}."]
    if _leave(leave):
        lines.append(_plan(c, leave))
    return Card(f"{GREEN} {name} cleared up · {mins(b.travel_s)} min", "\n".join(lines), "low")


def summary(entries: list[tuple[str, object, dict | None]], alert_minutes: int, wx=None) -> Card:
    """The morning (or afternoon) round-up. entries: (place name, check, leave info), fastest first."""
    lines = []
    for name, c, leave in entries:
        ex = c.excess_min
        tag = f" (+{ex})" if ex > 2 else ""
        when = f" · leave {_leave(leave)}" if _leave(leave) else ""
        lines.append(f"{signal(ex, alert_minutes)} {name} · {mins(c.best.travel_s)} min{tag}{when}")
        if ex >= alert_minutes and (cause := _cause(c)):
            lines.append(f"    {cause}")
    if sky := sky_line(wx):
        lines.append(sky)
    slow_ones = [e for e in entries if e[1].excess_min >= alert_minutes]
    if slow_ones:
        name, c, leave = max(slow_ones, key=lambda e: e[1].excess_min)
        if not _leave(leave):
            lines.append(_plan(c, leave))
        return Card(f"{RED} Heads up: {name} +{c.excess_min} min · {_todo(c, leave)}{_sky_tag(wx)}", "\n".join(lines),
                    "high", "summary")
    leaves = [e for e in entries if _leave(e[2])]
    tail = f" · leave by {_leave(leaves[0][2])}" if len(leaves) == 1 else ""
    return Card(f"{GREEN} All clear{tail}{_sky_tag(wx)}", "\n".join(lines), "default" if _sky_tag(wx) else "low", "summary")


def wake(plan: dict, c, wx=None) -> Card:
    lines = [f"{plan['place']} is slow: {plan['drive']} min · usually {plan['normally']}"]
    if cause := _cause(c):
        lines.append(cause)
    lines.append(f"{PLAN} Leave {ampm(plan['leave_by'])} → arrive {ampm(plan['arrive_by'])}")
    lines.append(f"{WAKE} {plan['minutes_early']} min before your usual {ampm(plan['usual'])} alarm")
    if sky := sky_line(wx):
        lines.append(sky)
    return Card(f"{WAKE} Wake up · leave by {ampm(plan['leave_by'])}", "\n".join(lines), "urgent", "wake")


def evening(wx: tuple[int, str], drives: list[tuple[str, str | None]], wake_on: bool) -> Card:
    """The night before: snow, ice or storms forecast during tomorrow's drive. drives: (place, usual leave HH:MM)."""
    lines = []
    for place, leave in drives:
        lines.append(f"{PLAN} {place}" + (f" · usually leave {ampm(leave)}" if leave else ""))
    lines.append("Roads may be slow. Plan a few extra minutes.")
    lines.append(f"{WAKE} Your wake-up is on: Headsup will get you up early if the roads are slow." if wake_on else
                 "Headsup checks the roads before you go and will tell you when to leave.")
    return Card(f"{SKY.get(wx[0], '🌦️')} Tomorrow: {wx[1][:1].lower() + wx[1][1:]}", "\n".join(lines), "default", "weather")


def wake_test() -> Card:
    return Card(f"{WAKE} Wake up · test",
                "This is how Headsup wakes you when traffic means leaving early.\n"
                "If it didn't ring loudly, check your phone's settings for urgent ntfy alerts.", "urgent", "wake")


def snoozed() -> Card:
    return Card(f"{SNOOZE} Snoozed for today", "No more traffic alerts today.\nBack on watch tomorrow.", "low", "snooze")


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
