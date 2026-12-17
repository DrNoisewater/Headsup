"""Public holidays (observed dates) for US, UK (England & Wales) and Canada."""
from datetime import date, timedelta

COUNTRIES = {
    "US": "United States",
    "UK": "United Kingdom (England & Wales)",
    "CA": "Canada",
}

MON, THU = 0, 3


def _nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year, month, weekday):
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year):
    """Anonymous Gregorian (Meeus) algorithm."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ll = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ll) // 451
    month, day = divmod(h + ll - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _us_observed(d):
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _next_monday(d):
    return d + timedelta(days=(7 - d.weekday()) % 7) if d.weekday() >= 5 else d


def _xmas_boxing(year):
    """Christmas and Boxing Day with weekend substitutes (UK and Canada)."""
    xmas, boxing = date(year, 12, 25), date(year, 12, 26)
    wd = xmas.weekday()
    if wd == 5:  # Christmas Sat, Boxing Sun
        return [(date(year, 12, 27), "Christmas Day (substitute day)"),
                (date(year, 12, 28), "Boxing Day (substitute day)")]
    if wd == 6:  # Christmas Sun, Boxing Mon
        return [(date(year, 12, 27), "Christmas Day (substitute day)"),
                (boxing, "Boxing Day")]
    if wd == 4:  # Boxing Sat
        return [(xmas, "Christmas Day"),
                (date(year, 12, 28), "Boxing Day (substitute day)")]
    return [(xmas, "Christmas Day"), (boxing, "Boxing Day")]


def _us(year):
    out = []
    fixed = [(1, 1, "New Year's Day"), (6, 19, "Juneteenth"),
             (7, 4, "Independence Day"), (11, 11, "Veterans Day"),
             (12, 25, "Christmas Day")]
    for y in (year, year + 1):  # next year's Jan 1 may be observed on Dec 31
        for m, d, name in fixed:
            actual = date(y, m, d)
            obs = _us_observed(actual)
            if obs.year == year:
                out.append((obs, name + (" (observed)" if obs != actual else "")))
    out += [
        (_nth_weekday(year, 1, MON, 3), "Martin Luther King Jr. Day"),
        (_nth_weekday(year, 2, MON, 3), "Presidents' Day"),
        (_last_weekday(year, 5, MON), "Memorial Day"),
        (_nth_weekday(year, 9, MON, 1), "Labor Day"),
        (_nth_weekday(year, 10, MON, 2), "Columbus Day"),
        (_nth_weekday(year, 11, THU, 4), "Thanksgiving"),
    ]
    return out


def _uk(year):
    ny = date(year, 1, 1)
    ny_obs = _next_monday(ny)
    easter = _easter(year)
    out = [
        (ny_obs, "New Year's Day" + (" (substitute day)" if ny_obs != ny else "")),
        (easter - timedelta(days=2), "Good Friday"),
        (easter + timedelta(days=1), "Easter Monday"),
        (_nth_weekday(year, 5, MON, 1), "Early May bank holiday"),
        (_last_weekday(year, 5, MON), "Spring bank holiday"),
        (_last_weekday(year, 8, MON), "Summer bank holiday"),
    ]
    return out + _xmas_boxing(year)


def _ca(year):
    ny = date(year, 1, 1)
    ny_obs = _next_monday(ny)
    cd = date(year, 7, 1)
    cd_obs = cd + timedelta(days=1) if cd.weekday() == 6 else cd
    rd = date(year, 11, 11)
    # Victoria Day: the Monday before May 25
    vic = date(year, 5, 24)
    vic -= timedelta(days=(vic.weekday() - MON) % 7)
    out = [
        (ny_obs, "New Year's Day" + (" (observed)" if ny_obs != ny else "")),
        (_easter(year) - timedelta(days=2), "Good Friday"),
        (vic, "Victoria Day"),
        (cd_obs, "Canada Day" + (" (observed)" if cd_obs != cd else "")),
        (_nth_weekday(year, 9, MON, 1), "Labour Day"),
        (_nth_weekday(year, 10, MON, 2), "Thanksgiving"),
        (rd, "Remembrance Day"),
    ]
    return out + _xmas_boxing(year)


_RULES = {"US": _us, "UK": _uk, "CA": _ca}


def holidays(country, year):
    rule = _RULES.get((country or "").upper())
    if rule is None:
        return []
    return sorted(rule(year))


def holiday_name(country, day):
    for d, name in holidays(country, day.year):
        if d == day:
            return name
    return None
