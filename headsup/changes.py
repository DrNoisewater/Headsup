"""What changed in each update, and which of your settings it touches.

Settings live in config.toml and /data, outside the container, so they survive updates.
After an update the settings page lists the changes since the version you last saw:
"check" items touch settings you already have, "new" items are off until you turn them on.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from . import __version__

log = logging.getLogger("headsup.changes")

# (version, kind, tab, title, text). kind: "check" = touches existing settings, "new" = off by default, "info".
CHANGES = [
    ("0.5.0", "check", "people", "Trips now use \u201carrive by\u201d",
     "Older watch times were turned into trips. Check that each person's schedule looks right."),
    ("0.5.4", "check", "alerts", "Timezone is now picked by state",
     "Your timezone was kept. Pick your state once under Alerts so it's easy to confirm."),
    ("0.5.4", "info", None, "Times show as AM/PM", "Everywhere, including notifications. Nothing to change."),
    ("0.6.0", "new", "people", "Wake-up alarm",
     "Off until you turn it on: People \u2192 a person \u2192 Wake-up alarm."),
    ("0.6.1", "info", None, "Cleaner phone layout", "Nothing to change."),
    ("0.7.0", "info", None, "Update notices",
     "After each update this list shows what changed. Your settings are backed up before every update."),
]
FIRST_TRACKED = "0.5.4"  # installs from before this list existed are treated as coming from here


def _v(s: str) -> tuple:
    try:
        return tuple(int(x) for x in s.split("."))
    except (ValueError, AttributeError):
        return (0,)


def _file(data_dir) -> Path:
    return Path(data_dir) / "version.json"


def load(data_dir) -> dict:
    try:
        return json.loads(_file(data_dir).read_text())
    except (OSError, ValueError):
        return {}


def _save(data_dir, state: dict) -> None:
    try:
        f = _file(data_dir)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(state))
    except OSError:
        log.warning("Couldn't save %s", _file(data_dir))


def pending(data_dir, raw: dict | None = None) -> list[dict]:
    """Changes since the version last seen on the settings page."""
    seen = load(data_dir).get("seen", __version__)
    items = [{"version": v, "kind": k, "tab": t, "title": ti, "text": tx}
             for v, k, t, ti, tx in CHANGES if _v(seen) < _v(v) <= _v(__version__)]
    if raw and any("trips" not in p for p in raw.get("people", [])):  # still the old format on disk
        items.insert(0, {"version": __version__, "kind": "check", "tab": "people", "title": "Schedules were converted",
                         "text": "Your config uses the older format. Check each schedule, then save once to update the file."})
    return items


def mark_seen(data_dir) -> None:
    state = load(data_dir)
    state["seen"] = __version__
    _save(data_dir, state)


def startup(data_dir, config_path, notify_admins=None) -> list[dict]:
    """Run once when Headsup starts: on a new version, back up the settings and tell admins what to check."""
    state = load(data_dir)
    config_path = Path(config_path)
    if not state:  # first start with update tracking
        state = {"seen": FIRST_TRACKED if config_path.exists() else __version__}
    if state.get("running") == __version__:
        return []
    if config_path.exists() and state.get("running"):
        bdir = Path(data_dir) / "config-backups"
        try:
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            (bdir / f"config-{stamp}-before-v{__version__}.toml").write_bytes(config_path.read_bytes())
        except OSError:
            log.warning("Couldn't back up settings before the update")
    state["running"] = __version__
    _save(data_dir, state)
    items = pending(data_dir)
    check = [i for i in items if i["kind"] == "check"]
    if notify_admins and check:
        notify_admins(f"Headsup updated to v{__version__}: check your settings",
                      "\n".join(f"\u2022 {i['title']}: {i['text']}" for i in check) +
                      "\nOpen the settings page to review. Your settings were kept and backed up.")
    log.info("Headsup v%s: %d change(s) since v%s", __version__, len(items), state.get("seen"))
    return items
