"""Open-Meteo forecast helper (no API key, standard library only)."""
import json
import logging
import threading
import time as _time
import urllib.parse
import urllib.request
from datetime import time

log = logging.getLogger("headsup.weather")

URL = "https://api.open-meteo.com/v1/forecast"
CACHE_SECONDS = 60 * 60
RETRY_SECONDS = 10 * 60  # after a failed lookup, wait this long before asking again (alerts never wait on it)
LIKELY_PCT = 40

# WMO code -> (icon, text)
_TEXT = {
    0: ("clear", "Clear"), 1: ("cloud", "Partly cloudy"), 2: ("cloud", "Partly cloudy"),
    3: ("cloud", "Cloudy"), 45: ("fog", "Fog"), 48: ("fog", "Freezing fog"),
    51: ("rain", "Drizzle"), 53: ("rain", "Drizzle"), 55: ("rain", "Drizzle"),
    56: ("ice", "Freezing drizzle"), 57: ("ice", "Freezing drizzle"),
    61: ("rain", "Light rain"), 63: ("rain", "Rain"), 65: ("rain", "Heavy rain"),
    66: ("ice", "Freezing rain"), 67: ("ice", "Freezing rain"),
    71: ("snow", "Light snow"), 73: ("snow", "Snow"), 75: ("snow", "Heavy snow"),
    77: ("snow", "Snow grains"),
    80: ("rain", "Showers"), 81: ("rain", "Showers"), 82: ("rain", "Heavy showers"),
    85: ("snow", "Snow showers"), 86: ("snow", "Snow showers"),
    95: ("storm", "Thunderstorm"), 96: ("storm", "Thunderstorm"), 99: ("storm", "Thunderstorm"),
}


def describe(code):
    return _TEXT.get(code, ("cloud", "Cloudy"))


def _fmt_hour(h):
    return "%d%s" % (h % 12 or 12, "am" if h < 12 else "pm")


def _fmt_span(first, last):
    if first == last:
        return "around " + _fmt_hour(first)
    a, b = _fmt_hour(first), _fmt_hour(last)
    if a[-2:] == b[-2:]:
        a = a[:-2]
    return "%s\u2013%s" % (a, b)


def _category(code, snowfall, precip):
    """Severity: 5 storm, 4 ice, 3 snow, 2 heavy rain, 1 fog, 0 none."""
    if code in (95, 96, 97, 98, 99):
        return 5
    if code in (56, 57, 66, 67):
        return 4
    if code in (71, 72, 73, 74, 75, 76, 77, 85, 86) or (snowfall or 0) > 0:
        return 3
    if code in (65, 82) or (precip or 0) >= 4:
        return 2
    if code in (45, 48):
        return 1
    return 0


GUSTY_KMH = 60       # strong enough to push a car around
HURRICANE_KMH = 118  # hurricane-force


def _icon(code, snowfall, precip, is_day):
    """(rank, label) for one hour: higher rank = worse for driving.
    Problems get an icon plus one word, so they read at a glance on any phone; fine weather is just an icon."""
    cat = _category(code, snowfall, precip)
    if cat:
        return cat + 4, {5: "⛈️ Storms", 4: "🧊 Ice", 3: "❄️ Snow", 2: "🌧️ Rain", 1: "🌁 Fog"}[cat]
    if code in (61, 63, 80, 81):
        return 4, "🌧️ Rain"
    if code in (51, 53, 55):
        return 3, "🌦️ Drizzle"
    if code == 3:
        return 2, "☁️"
    if code == 2:
        return 1, "⛅"
    return 0, "🌙" if is_day == 0 else "☀️"


WINDY, HURRICANE = "🌬️ Windy", "🌀 Hurricane winds"

# Every icon a notification can show, for the legend on the settings page
LEGEND = [("☀️", "Clear"), ("🌙", "Clear night"), ("⛅", "Partly cloudy"), ("☁️", "Cloudy"), ("🌦️", "Drizzle"),
          ("🌧️", "Rain"), ("❄️", "Snow"), ("🧊", "Ice"), ("⛈️", "Storms"), ("🌁", "Fog"), ("🌬️", "Windy"),
          ("🌀", "Hurricane winds")]


class Weather:
    def __init__(self, timeout=10, fetch=None):
        self.timeout = timeout
        self._fetch = fetch or self._http_get
        self._cache = {}
        self._lock = threading.Lock()
        self._warned = False

    def _http_get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "Headsup"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _data(self, lat, lon, tz, fahrenheit):
        key = (round(lat, 2), round(lon, 2), tz, bool(fahrenheit))
        with self._lock:
            hit = self._cache.get(key)
            if hit and _time.monotonic() - hit[0] < (CACHE_SECONDS if hit[1] is not None else RETRY_SECONDS):
                return hit[1]
            query = urllib.parse.urlencode({
                "latitude": key[0], "longitude": key[1],
                "hourly": "weather_code,temperature_2m,precipitation_probability,snowfall,precipitation,is_day,wind_gusts_10m",
                "timezone": tz, "forecast_days": 2,
                "temperature_unit": "fahrenheit" if fahrenheit else "celsius",
            })
            try:
                hourly = self._fetch(URL + "?" + query)["hourly"]
                data = {k: hourly[k] for k in hourly}
                data["time"]  # must exist
            except Exception as exc:  # network, JSON, shape: never raise
                if not self._warned:
                    self._warned = True
                    log.warning("Weather lookup failed: %s", exc)
                self._cache[key] = (_time.monotonic(), None)
                return None
            if self._warned:
                self._warned = False
                log.info("Weather lookups are working again")
            self._cache[key] = (_time.monotonic(), data)
            return data

    @staticmethod
    def _hours(data, day):
        """Yield (hour, index) for the given date."""
        prefix = day.isoformat() + "T"
        for i, t in enumerate(data["time"]):
            if t.startswith(prefix):
                yield int(t[11:13]), i

    @staticmethod
    def _get(data, name, i):
        try:
            return data[name][i]
        except (KeyError, IndexError, TypeError):
            return None

    def _warning(self, data, now, start, end):
        hit = self._hazard(data, now.date(), start, end)
        return hit[1] if hit else None

    def _hazard(self, data, day, start, end):
        """(severity, text) for the worst weather on `day` between start and end, or None. Severity as _category."""
        found = {}  # category -> list of (hour, probability)
        for h, i in self._hours(data, day):
            if not (start.hour <= h <= end.hour):
                continue
            cat = _category(self._get(data, "weather_code", i),
                            self._get(data, "snowfall", i),
                            self._get(data, "precipitation", i))
            if cat:
                found.setdefault(cat, []).append(
                    (h, self._get(data, "precipitation_probability", i) or 0))
        if not found:
            return None
        cat = max(found)
        hrs = found[cat]
        first, last = hrs[0][0], hrs[-1][0]
        span = _fmt_span(first, last)
        likely = max(p for _, p in hrs) >= LIKELY_PCT
        word = "likely" if likely else "possible"
        if cat == 5:
            return cat, "Thunderstorms " + span
        if cat == 4:
            return cat, "Freezing rain %s %s" % (word, span)
        if cat == 3:
            return cat, "Snow %s %s" % (word, span)
        if cat == 2:
            return cat, "Heavy rain %s %s" % (word, span)
        return cat, ("Fog early, " if first < 9 and first != last else "Fog ") + span

    def hazard(self, lat, lon, tz, day, start, end, fahrenheit):
        """(severity, text) for driving-relevant weather on `day` (today or tomorrow) between start and end."""
        data = self._data(lat, lon, tz, fahrenheit)
        if data is None:
            return None
        try:
            return self._hazard(data, day, start, end)
        except Exception as exc:
            log.warning("Weather parse failed: %s", exc)
            return None

    def sky(self, lat, lon, tz, day, start, end, fahrenheit):
        """(severity 0-5, label) for the drive window: the worst condition, plus wind if it's gusty.
        Severity as _category (0 = nothing that slows a drive); strong wind counts as 2, hurricane-force as 5."""
        data = self._data(lat, lon, tz, fahrenheit)
        if data is None:
            return None
        try:
            hours = [i for h, i in self._hours(data, day) if start.hour <= h <= end.hour]
            if not hours:
                return None
            g = lambda name, i: self._get(data, name, i)
            ranked = [(_icon(g("weather_code", i), g("snowfall", i), g("precipitation", i), g("is_day", i)), i)
                      for i in hours]
            (rank, icon), _ = max(ranked, key=lambda x: x[0][0])
            sev = max(rank - 4, 0)
            gust = max((g("wind_gusts_10m", i) or 0) for i in hours)
            if gust >= HURRICANE_KMH:
                return 5, f"{icon} · {HURRICANE}"
            if gust >= GUSTY_KMH:
                return max(sev, 2), f"{icon} · {WINDY}"
            return sev, icon
        except Exception as exc:
            log.warning("Weather parse failed: %s", exc)
            return None

    def today(self, lat, lon, tz, now, fahrenheit):
        data = self._data(lat, lon, tz, fahrenheit)
        if data is None:
            return None
        try:
            hours = dict(self._hours(data, now.date()))
            temps = [data["temperature_2m"][i] for i in hours.values()
                     if data["temperature_2m"][i] is not None]
            i = hours[now.hour]
            icon, text = describe(data["weather_code"][i])
            start = time(max(now.hour, 5))
            alert = None
            if start.hour <= 22:
                alert = self._warning(data, now, start, time(22))
            return {
                "icon": icon, "text": text,
                "temp": round(data["temperature_2m"][i]),
                "unit": "\u00b0F" if fahrenheit else "\u00b0C",
                "high": round(max(temps)), "low": round(min(temps)),
                "alert": alert,
            }
        except Exception as exc:
            log.warning("Weather parse failed: %s", exc)
            return None
