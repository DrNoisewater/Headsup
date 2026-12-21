"""TomTom geocoding + traffic-aware routing (free tier: 2,500 requests/day, no card)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field

from . import __version__

BASE = "https://api.tomtom.com"

# TPEG cause codes TomTom uses in traffic sections (subset we care about).
CAUSES = {1: "heavy traffic", 2: "a crash", 3: "roadwork", 4: "a lane closure", 5: "an event",
          9: "a hazard", 11: "weather", 13: "a disabled vehicle", 14: "an emergency"}
CATEGORIES = {"JAM": "heavy traffic", "ROAD_WORK": "roadwork", "ROAD_CLOSURE": "a road closure"}


class TomTomError(Exception):
    pass


@dataclass
class Holdup:
    road: str
    what: str
    delay_s: int


@dataclass
class Route:
    travel_s: int
    typical_s: int | None   # TomTom's historic traffic time for this time of day
    free_s: int | None      # no-traffic time
    delay_s: int            # delay vs free flow
    length_m: int
    via: str
    holdups: list[Holdup] = field(default_factory=list)


def countries(holidays: str, timezone: str) -> str:
    """Where to look up addresses: the holiday country, or a guess from the timezone ("" = anywhere)."""
    if holidays:
        return {"UK": "GB"}.get(holidays, holidays)
    if timezone.startswith("America/"):
        return "US,CA"
    return "GB" if timezone == "Europe/London" else ""


class TomTom:
    def __init__(self, key: str, timeout: int = 20, country: str = "US"):
        self.key = key
        self.timeout = timeout
        self.country = country  # TomTom countrySet for addresses, e.g. "US" or "US,CA"; "" for anywhere

    def _get(self, path: str, params: dict) -> dict:
        query = urllib.parse.urlencode({**params, "key": self.key})
        req = urllib.request.Request(f"{BASE}{path}?{query}", headers={"User-Agent": f"Headsup/{__version__}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode(errors="replace")
            if e.code in (401, 403):
                raise TomTomError(f"TomTom rejected the API key (HTTP {e.code})") from None
            raise TomTomError(f"TomTom HTTP {e.code}: {body}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TomTomError(f"Couldn't reach TomTom: {getattr(e, 'reason', e)}") from None

    def geocode(self, address: str) -> tuple[float, float, str]:
        data = self._get(f"/search/2/geocode/{urllib.parse.quote(address)}.json",
                         {"limit": 1, **({"countrySet": self.country} if self.country else {})})
        results = data.get("results") or []
        if not results:
            raise TomTomError(f"TomTom couldn't find the address {address!r}")
        top = results[0]
        return top["position"]["lat"], top["position"]["lon"], top.get("address", {}).get("freeformAddress", address)

    def routes(self, origin: tuple[float, float], dest: tuple[float, float], alternatives: int = 2) -> list[Route]:
        loc = f"{origin[0]},{origin[1]}:{dest[0]},{dest[1]}"
        data = self._get(f"/routing/1/calculateRoute/{loc}/json", {
            "traffic": "true",
            "travelMode": "car",
            "routeType": "fastest",
            "maxAlternatives": alternatives,
            "computeTravelTimeFor": "all",
            "instructionsType": "coded",
            "sectionType": "traffic",
        })
        routes = [parse_route(r) for r in data.get("routes", [])]
        if not routes:
            raise TomTomError("TomTom returned no routes")
        return routes


def _road_name(ins: dict) -> str:
    nums = ins.get("roadNumbers") or []
    return nums[0] if nums else (ins.get("street") or "")


def parse_route(r: dict) -> Route:
    s = r["summary"]
    total = int(s.get("lengthInMeters", 0))
    instructions = sorted(r.get("guidance", {}).get("instructions", []),
                          key=lambda i: i.get("routeOffsetInMeters", 0))

    # Which roads carry most of the distance -> "via I-275 & OH-32"
    per_road: dict[str, int] = defaultdict(int)
    for i, ins in enumerate(instructions):
        nxt = instructions[i + 1].get("routeOffsetInMeters", total) if i + 1 < len(instructions) else total
        name = _road_name(ins)
        if name:
            per_road[name] += max(0, nxt - ins.get("routeOffsetInMeters", 0))
    top = [n for n, d in sorted(per_road.items(), key=lambda kv: -kv[1]) if total and d >= 0.15 * total][:2]
    via = " & ".join(top) if top else "fastest route"

    # Traffic sections -> what and where
    def road_at(point_index: int) -> str:
        name = ""
        for ins in instructions:
            if ins.get("pointIndex", 0) <= point_index:
                name = _road_name(ins) or name
            else:
                break
        return name or "the route"

    holdups = []
    for sec in r.get("sections", []):
        if sec.get("sectionType") != "TRAFFIC":
            continue
        delay = int(sec.get("delayInSeconds", 0))
        if delay < 120:
            continue
        what = CATEGORIES.get(sec.get("simpleCategory"), "slow traffic")
        for c in (sec.get("tec") or {}).get("causes", []):
            if c.get("mainCauseCode") in CAUSES:
                what = CAUSES[c["mainCauseCode"]]
                break
        holdups.append(Holdup(road=road_at(sec.get("startPointIndex", 0)), what=what, delay_s=delay))
    holdups.sort(key=lambda h: -h.delay_s)

    return Route(
        travel_s=int(s["travelTimeInSeconds"]),
        typical_s=s.get("historicTrafficTravelTimeInSeconds"),
        free_s=s.get("noTrafficTravelTimeInSeconds"),
        delay_s=int(s.get("trafficDelayInSeconds", 0)),
        length_m=total,
        via=via,
        holdups=holdups,
    )
