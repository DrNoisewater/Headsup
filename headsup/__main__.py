"""Run Headsup.

  python -m headsup                 run forever (what the Docker container does)
  python -m headsup --check-now     check every place right now and print the results
  python -m headsup --test-notify   send a test alert to everyone
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import __version__, changes
from .config import ConfigError, load
from .engine import Engine, mins
from .notify import Notifier
from .status import App, serve
from .store import Store
from .tomtom import TomTom
from .weather import Weather

log = logging.getLogger("headsup")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="headsup")
    ap.add_argument("--config", default=os.environ.get("HEADSUP_CONFIG", "/config/config.toml"))
    ap.add_argument("--check-now", action="store_true", help="check all places once and print")
    ap.add_argument("--test-notify", action="store_true", help="send a test notification to everyone")
    args = ap.parse_args(argv)

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    def build(cfg):
        store = Store(cfg.settings.data_dir)
        return Engine(cfg, TomTom(cfg.tomtom_key), Notifier(cfg, on_sent=store.log_sent), store, Weather())

    try:
        cfg = load(args.config)
    except ConfigError as e:
        log.error("Config problem: %s", e)
        if args.test_notify or args.check_now:
            return 2
        # Keep the web page up so it can be fixed from the settings page.
        port = int(os.environ.get("HEADSUP_PORT", 8080))
        app = App(args.config, build, config_error=str(e))
        serve(app, port)
        log.info("Not set up yet. Open the settings page (port %d inside the container) to finish setup.", port)
        while app.engine is None:
            time.sleep(2)
        return run(app)

    tz = ZoneInfo(cfg.settings.timezone)
    engine = build(cfg)
    notifier = engine.notifier

    if args.test_notify:
        ok = all(notifier.send(p, "Headsup test 👋", f"Alerts for {p.name} are working.", "default", ["car"], kind="test")
                 for p in cfg.people)
        print("Sent." if ok else "At least one send failed; see the log above.")
        return 0 if ok else 1

    problems = engine.resolve()
    for p in problems:
        log.error("Address problem: %s", p)

    if args.check_now:
        now = datetime.now(tz)
        for key, place in cfg.places.items():
            c = engine.check_place(key, now)
            if not c:
                print(f"{place.name:<22} ERROR {engine.state.errors.get(key, 'address not found')}")
                continue
            b = c.best
            hold = f"  [{b.holdups[0].what} on {b.holdups[0].road}]" if b.holdups else ""
            print(f"{place.name:<22} {mins(b.travel_s):>3} min  normal {mins(c.normal_s):>3}  "
                  f"({c.excess_min:+d})  via {b.via}{hold}")
        return 0 if not engine.state.errors else 1

    app = App(args.config, build, engine=engine)
    changes.startup(cfg.settings.data_dir, args.config, lambda title, body: [
        engine.notifier.send(p, title, body, "default", ["sparkles"], kind="admin") for p in cfg.people if p.admin])
    serve(app, cfg.settings.status_port)
    log.info("Status and settings page on port %d", cfg.settings.status_port)
    return run(app)


def run(app: App) -> int:
    cfg = app.engine.cfg
    log.info("Headsup %s watching %d places for %d people", __version__, len(cfg.places), len(cfg.people))
    while True:
        engine = app.engine
        try:
            engine.tick(datetime.now(ZoneInfo(engine.cfg.settings.timezone)))  # timezone can change live
        except Exception:
            log.exception("Unexpected error; will keep going")
        time.sleep(60 - time.time() % 60 + 1)  # wake just after each minute


if __name__ == "__main__":
    sys.exit(main())
