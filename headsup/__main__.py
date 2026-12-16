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

from . import __version__
from .config import ConfigError, load
from .engine import Engine, mins
from .notify import Notifier
from .status import serve
from .store import Store
from .tomtom import TomTom

log = logging.getLogger("headsup")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="headsup")
    ap.add_argument("--config", default=os.environ.get("HEADSUP_CONFIG", "/config/config.toml"))
    ap.add_argument("--check-now", action="store_true", help="check all places once and print")
    ap.add_argument("--test-notify", action="store_true", help="send a test notification to everyone")
    args = ap.parse_args(argv)

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    try:
        cfg = load(args.config)
    except ConfigError as e:
        log.error("Config problem: %s", e)
        return 2

    tz = ZoneInfo(cfg.settings.timezone)
    store = Store(cfg.settings.data_dir)
    notifier = Notifier(cfg)
    engine = Engine(cfg, TomTom(cfg.tomtom_key), notifier, store)

    if args.test_notify:
        ok = all(notifier.send(p, "Headsup test 👋", f"Alerts for {p.name} are working.", "default", ["car"])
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

    log.info("Headsup %s watching %d places for %d people", __version__, len(cfg.places), len(cfg.people))
    serve(engine, cfg.settings.status_port)
    log.info("Status page on port %d", cfg.settings.status_port)
    while True:
        try:
            engine.tick(datetime.now(tz))
        except Exception:
            log.exception("Unexpected error; will keep going")
        time.sleep(60 - time.time() % 60 + 1)  # wake just after each minute


if __name__ == "__main__":
    sys.exit(main())
