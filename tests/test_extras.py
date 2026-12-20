import unittest
from datetime import date, datetime, time

from headsup.holidays import holidays, holiday_name
from headsup.weather import Weather


class HolidayTests(unittest.TestCase):
    def test_us(self):
        self.assertEqual(holiday_name("US", date(2026, 7, 3)), "Independence Day (observed)")
        self.assertIsNone(holiday_name("US", date(2026, 7, 4)))
        self.assertEqual(holiday_name("US", date(2026, 11, 26)), "Thanksgiving")
        self.assertEqual(holiday_name("US", date(2026, 5, 25)), "Memorial Day")
        self.assertEqual(holiday_name("US", date(2026, 1, 19)), "Martin Luther King Jr. Day")

    def test_us_new_year_observed_previous_year(self):
        self.assertIn(date(2021, 12, 31), [d for d, _ in holidays("US", 2021)])
        self.assertEqual(holiday_name("US", date(2021, 12, 31)), "New Year's Day (observed)")
        self.assertNotIn(date(2022, 1, 1), [d for d, _ in holidays("US", 2022)])

    def test_uk(self):
        self.assertEqual(holiday_name("UK", date(2026, 4, 6)), "Easter Monday")
        self.assertEqual(holiday_name("UK", date(2026, 4, 3)), "Good Friday")
        self.assertIn("Christmas", holiday_name("UK", date(2027, 12, 27)))
        self.assertIn("Boxing", holiday_name("UK", date(2027, 12, 28)))
        self.assertIsNone(holiday_name("UK", date(2027, 12, 25)))
        self.assertEqual(holiday_name("UK", date(2026, 8, 31)), "Summer bank holiday")

    def test_ca(self):
        self.assertEqual(holiday_name("CA", date(2026, 5, 18)), "Victoria Day")
        self.assertEqual(holiday_name("CA", date(2026, 10, 12)), "Thanksgiving")
        self.assertEqual(holiday_name("CA", date(2026, 7, 1)), "Canada Day")

    def test_unknown_and_sorted(self):
        self.assertEqual(holidays("", 2026), [])
        self.assertEqual(holidays("XX", 2026), [])
        for c in ("US", "UK", "CA"):
            ds = [d for d, _ in holidays(c, 2026)]
            self.assertEqual(ds, sorted(ds))


def payload(**overrides):
    times = ["2026-12-17T%02d:00" % h for h in range(24)] + \
            ["2026-12-18T%02d:00" % h for h in range(24)]
    n = len(times)
    h = {"time": times, "weather_code": [0] * n, "temperature_2m": [30.0] * n,
         "precipitation_probability": [0] * n, "snowfall": [0] * n,
         "precipitation": [0] * n, "is_day": [0] * n, "wind_gusts_10m": [0] * n}
    for key, vals in overrides.items():
        for idx, v in vals.items():
            h[key][idx] = v
    return {"hourly": h}


NOW = datetime(2026, 12, 17, 6, 30)
ARGS = (40.0, -75.0, "America/New_York")


def text(w, start, end):
    """The words of the worst weather today between start and end, or None."""
    hit = w.hazard(*ARGS, NOW.date(), start, end, True)
    return hit[1] if hit else None


class WeatherTests(unittest.TestCase):
    def test_sky_labels(self):
        from datetime import time as t
        sky = lambda **kw: Weather(fetch=lambda url: payload(**kw)).sky(*ARGS, NOW.date(), t(7), t(9), True)
        self.assertEqual(sky(is_day={7: 1, 8: 1, 9: 1}), (0, "☀️"))
        self.assertEqual(sky(), (0, "🌙"))  # no daylight in the data: before sunrise
        self.assertEqual(sky(weather_code={8: 45}), (1, "🌁 Fog"))
        self.assertEqual(sky(weather_code={8: 73}, wind_gusts_10m={8: 70}), (3, "❄️ Snow · 🌬️ Windy"))
        self.assertEqual(sky(wind_gusts_10m={7: 130}), (5, "🌙 · 🌀 Hurricane winds"))

    def test_snow_warning(self):
        data = payload(weather_code={7: 73, 8: 73, 9: 73},
                       snowfall={7: 0.5, 8: 0.5, 9: 0.5},
                       precipitation_probability={7: 70, 8: 80, 9: 60})
        w = Weather(fetch=lambda url: data)
        self.assertEqual(text(w, time(5), time(22)), "Snow likely 7\u20139am")
        self.assertEqual(w.today(*ARGS, NOW, True)["alert"], "Snow likely 7\u20139am")

    def test_clear_day(self):
        w = Weather(fetch=lambda url: payload())
        self.assertIsNone(text(w, time(5), time(22)))
        t = w.today(*ARGS, NOW, True)
        self.assertEqual((t["icon"], t["text"], t["temp"], t["unit"]), ("clear", "Clear", 30, "\u00b0F"))
        self.assertIsNone(t["alert"])

    def test_severity_and_formats(self):
        data = payload(weather_code={8: 66, 16: 95, 17: 95, 18: 95})
        w = Weather(fetch=lambda url: data)
        self.assertEqual(text(w, time(5), time(22)), "Thunderstorms 4\u20136pm")
        self.assertEqual(text(w, time(5), time(12)), "Freezing rain possible around 8am")

    def test_fog(self):
        data = payload(weather_code={6: 45, 7: 45, 8: 45})
        w = Weather(fetch=lambda url: data)
        self.assertEqual(text(w, time(5), time(22)), "Fog early, 6\u20138am")

    def test_errors_return_none(self):
        calls = []

        def boom(url):
            calls.append(url)
            raise OSError("down")
        w = Weather(fetch=boom)
        self.assertIsNone(w.today(*ARGS, NOW, True))
        self.assertIsNone(text(w, time(5), time(22)))
        self.assertEqual(len(calls), 1)  # a failure is remembered for a while, so alerts never wait on it twice
        self.assertIsNone(Weather(fetch=lambda u: {"nope": 1}).today(*ARGS, NOW, False))

    def test_cache(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return payload()
        w = Weather(fetch=fetch)
        w.today(*ARGS, NOW, True)
        text(w, time(5), time(22))
        self.assertEqual(len(calls), 1)
        w.today(*ARGS, NOW, False)  # different unit -> new request
        self.assertEqual(len(calls), 2)
        self.assertIn("temperature_unit=celsius", calls[1])


if __name__ == "__main__":
    unittest.main()
