"""Holiday calendars by country (docs/S7_SPEC.md, "Holidays by country").

`holiday_calendar(country, subdivision, start, end)` lists the holidays between two dates,
each as {date, name, kind}:
  official    the country's public holidays from the `holidays` package, plus the
              subdivision's own when one is given (e.g. a US state's). Actual dates only
              (observed=False): a holiday moved to a Monday off work is not listed twice.
  observance  the package's observance categories where the country has them
              (OBSERVANCE_CATEGORIES, e.g. US 'unofficial': Valentine's Day, Halloween;
              India 'optional').
  retail      the built-in RETAIL_EVENTS table below: retail and seasonal events that
              official calendars miss.
Names are in English wherever the package has an English translation. A name the
package already lists on the same date is not repeated (official, then observance,
then retail), so e.g. US Mother's Day comes back once, as an observance.

The `holidays` version is pinned (requirements.txt): derived holiday columns are part of
a package's content hash, so a calendar change would change package ids.
"""
import re
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Callable

import holidays as _hol
import pandas as pd
from dateutil.easter import EASTER_ORTHODOX, EASTER_WESTERN, easter

KINDS = ("official", "observance", "retail")
# Package categories that are observances (days people mark), not closures. Left out:
# bank, government, half_day, school, workday, armed_forces (who is off work, not what
# shoppers do).
OBSERVANCE_CATEGORIES = ("unofficial", "optional", "de_facto", "catholic", "christian",
                         "protestant", "orthodox", "hebrew", "hindu", "islamic")
# Countries whose Easter follows the Orthodox computus (dateutil EASTER_ORTHODOX).
ORTHODOX_EASTER = {"BG", "BY", "CY", "GE", "GR", "MD", "ME", "MK", "RO", "RS", "RU", "UA"}

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)


# ---- date rules ----------------------------------------------------------------------------


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` (0 = Monday) of a month; n = -1 for the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def us_thanksgiving(year: int) -> date:
    """Fourth Thursday of November."""
    return nth_weekday(year, 11, THU, 4)


def super_bowl(year: int) -> date:
    """Second Sunday of February from 2022 (the 17-game season); first Sunday of February
    before. Exact for 2002 and 2004-2026; earlier games were sometimes in late January."""
    return nth_weekday(year, 2, SUN, 2 if year >= 2022 else 1)


def easter_sunday(year: int, country: str) -> date:
    """Western Easter (dateutil), or Orthodox Easter for ORTHODOX_EASTER countries."""
    return easter(year, EASTER_ORTHODOX if country in ORTHODOX_EASTER else EASTER_WESTERN)


@dataclass(frozen=True)
class RetailEvent:
    name: str
    countries: tuple[str, ...]  # alpha-2 codes; ("*",) = every country
    rule: Callable[[int, str], date]  # (year, country) -> date
    doc: str
    unless_named: str = ""  # skip a year whose calendar has a holiday containing this word that day


# Extend here: one row per event, with the rule in `doc`. Rules take (year, country).
RETAIL_EVENTS: list[RetailEvent] = [
    RetailEvent("Super Bowl Sunday", ("US",), lambda y, c: super_bowl(y),
                "second Sunday of February from 2022, first Sunday of February before"),
    RetailEvent("Mother's Day", ("US",), lambda y, c: nth_weekday(y, 5, SUN, 2),
                "second Sunday of May"),
    RetailEvent("Father's Day", ("US",), lambda y, c: nth_weekday(y, 6, SUN, 3),
                "third Sunday of June"),
    RetailEvent("Black Friday", ("US", "GB"), lambda y, c: us_thanksgiving(y) + timedelta(days=1),
                "the Friday after US Thanksgiving (fourth Thursday of November)"),
    RetailEvent("Cyber Monday", ("US",), lambda y, c: us_thanksgiving(y) + timedelta(days=4),
                "the Monday after US Thanksgiving"),
    RetailEvent("Mothering Sunday", ("GB",), lambda y, c: easter_sunday(y, c) - timedelta(days=21),
                "three weeks before Easter Sunday (fourth Sunday of Lent)"),
    RetailEvent("Easter Sunday", ("*",), easter_sunday,
                "Easter Sunday (Orthodox date in ORTHODOX_EASTER countries), added only when the "
                "country's calendar has no Easter holiday that day", unless_named="easter"),
]


# ---- countries -----------------------------------------------------------------------------


def _camel_words(name: str) -> str:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    return re.sub(r" (And|Of|The|Da)\b", lambda m: " " + m.group(1).lower(), words)


@lru_cache(maxsize=1)
def _registry() -> tuple[dict[str, str], dict[str, str]]:
    """({alpha-2: name}, {any code or alias: alpha-2})."""
    from holidays.registry import COUNTRIES
    supported = set(_hol.list_supported_countries(include_aliases=False))
    names, codes = {}, {}
    for cls_name, *aliases in COUNTRIES.values():
        alpha2 = aliases[0]
        if alpha2 not in supported:
            continue
        names[alpha2] = _camel_words(cls_name)
        for a in aliases:
            if a.isupper() and len(a) in (2, 3):
                codes[a] = alpha2
    return names, codes


def list_countries() -> list[tuple[str, str]]:
    """(alpha-2 code, English name) for every country the `holidays` package covers."""
    names, _ = _registry()
    return sorted(names.items())


def country_code(country: str) -> str:
    """The alpha-2 code for a code or alias (US, USA, GB, GBR, UK, ...); ValueError if unknown."""
    names, codes = _registry()
    key = (country or "").strip().upper()
    if key not in codes:
        raise ValueError(f"unknown country {country!r}: use an ISO 3166 code such as US, GB, DE "
                         f"or IN (list_holiday_countries lists the {len(names)} countries covered)")
    return codes[key]


@lru_cache(maxsize=256)
def _entity(code: str):
    return _hol.country_holidays(code)


def subdivisions(country: str) -> dict[str, str]:
    """{code: name} of a country's subdivisions (states, provinces, ...)."""
    ent = _entity(country_code(country))
    names = {}
    for name, code in getattr(ent, "subdivisions_aliases", {}).items():
        names.setdefault(code, name)
    return {c: names.get(c, c) for c in ent.subdivisions}


def subdivision_code(country: str, subdivision: str | None) -> str | None:
    """The package's code for a subdivision code or name (CA, California); ValueError if unknown."""
    if subdivision is None or not str(subdivision).strip():
        return None
    code = country_code(country)
    subs = subdivisions(code)
    key = str(subdivision).strip().casefold()
    for c, name in subs.items():
        if key in (c.casefold(), name.casefold()):
            return c
    if not subs:
        raise ValueError(f"{code} has no subdivisions in the holiday calendar; leave subdivision empty")
    listing = ", ".join(list(subs)[:40]) + (" ..." if len(subs) > 40 else "")
    raise ValueError(f"unknown subdivision {subdivision!r} for {code}; codes: {listing}")


def _language(ent) -> str | None:
    default = ent.default_language
    if default is None or default.startswith("en"):
        return default
    langs = list(ent.supported_languages)
    for pref in ("en_US", "en_GB"):
        if pref in langs:
            return pref
    return next((lang for lang in langs if lang.startswith("en")), None)


@lru_cache(maxsize=256)
def _package_days(code: str, subdiv: str | None, years: tuple[int, ...],
                  categories: tuple[str, ...]) -> tuple[tuple[date, str], ...]:
    ent = _entity(code)
    cal = _hol.country_holidays(code, subdiv=subdiv, years=years, categories=categories,
                                observed=False, language=_language(ent))
    return tuple((d, name) for d in sorted(cal) for name in cal.get_list(d))


def _day(value) -> date:
    return pd.Timestamp(value).date()


def holiday_calendar(country: str = "US", subdivision: str | None = None, start=None,
                     end=None) -> list[dict]:
    """Holidays from `start` to `end` (inclusive; dates or 'YYYY-MM-DD'), sorted by date:
    [{date: datetime.date, name, kind: official|observance|retail}]. ValueError for an
    unknown country or subdivision, or end before start."""
    code = country_code(country)
    subdiv = subdivision_code(code, subdivision)
    if start is None or end is None:
        raise ValueError("holiday_calendar needs start and end dates")
    lo, hi = _day(start), _day(end)
    if hi < lo:
        raise ValueError(f"end {hi} is before start {lo}")
    years = tuple(range(lo.year, hi.year + 1))
    ent = _entity(code)
    supported = set(ent.supported_categories)
    out: list[dict] = []
    seen: set[tuple[date, str]] = set()

    def add(d: date, name: str, kind: str):
        key = (d, name.casefold())
        if lo <= d <= hi and key not in seen:
            seen.add(key)
            out.append({"date": d, "name": name, "kind": kind})

    official = tuple(c for c in ("public",) if c in supported) or (ent.default_category,)
    for d, name in _package_days(code, subdiv, years, official):
        add(d, name, "official")
    observance = tuple(c for c in OBSERVANCE_CATEGORIES if c in supported)
    if observance:
        for d, name in _package_days(code, subdiv, years, observance):
            add(d, name, "observance")
    by_day: dict[date, list[str]] = {}
    for item in out:
        by_day.setdefault(item["date"], []).append(item["name"].casefold())
    for ev in RETAIL_EVENTS:
        if "*" not in ev.countries and code not in ev.countries:
            continue
        for y in years:
            d = ev.rule(y, code)
            if ev.unless_named and any(ev.unless_named in n for n in by_day.get(d, [])):
                continue
            add(d, ev.name, "retail")
    order = {k: i for i, k in enumerate(KINDS)}
    return sorted(out, key=lambda h: (h["date"], order[h["kind"]], h["name"]))
