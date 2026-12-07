"""A fetched public series on the project's week grid (docs/S7_SPEC.md, "Public data").

The grid is the package's weeks: week-ending dates 7 days apart (Sunday by default, like the
package's `time`). Rules by the series' frequency:
  daily       mean of the values in the 7 days ending on each week date (days without a
              value are skipped; a week with none stays empty)
  weekly      each value moves to the week it falls in (prep.lib.align_weeks); several in
              one week are averaged
  monthly, quarterly, annual
              each period's value goes to the weeks whose week-ending date falls in that
              period (forward fill); with interpolate=True, linear between period midpoints,
              and weeks before the first or after the last midpoint hold the end value
Weeks the series doesn't cover stay empty (NaN); the report counts them.
"""
from datetime import date

import numpy as np
import pandas as pd

from meridian_app.prep.lib import WEEKDAYS, align_weeks

PERIODS = {"monthly": ("M", "month"), "quarterly": ("Q", "quarter"), "annual": ("Y", "year")}
FREQUENCIES = ("daily", "weekly", *PERIODS)


def week_grid(start: date | str, end: date | str, week_ending: str = "SUN") -> pd.DatetimeIndex:
    """Week-ending dates from the first `week_ending` day on or after `start` through `end`."""
    first = align_weeks([start], week_ending).iloc[0]
    return pd.date_range(first, pd.Timestamp(end).normalize(), freq="7D")


def weekday_of(day: date | str) -> str:
    """MON..SUN of a date (the package's week-ending day, from its first week)."""
    return WEEKDAYS[pd.Timestamp(day).weekday()]


def infer_frequency(dates) -> str:
    """daily | weekly | monthly | quarterly | annual, from the median gap between dates."""
    d = pd.DatetimeIndex(pd.to_datetime(pd.Series(dates)).dropna().unique()).sort_values()
    if len(d) < 2:
        raise ValueError("need at least two dates to tell the frequency")
    gap = float(np.median(np.diff(d.asi8))) / 86_400e9
    for lo, hi, freq in ((0.5, 1.5, "daily"), (4, 10, "weekly"), (25, 35, "monthly"), (80, 100, "quarterly"),
                         (350, 380, "annual")):
        if lo <= gap <= hi:
            return freq
    raise ValueError(f"unsupported frequency: dates are about {gap:.0f} days apart")


def _rule(frequency: str, week_ending: str, interpolate: bool) -> tuple[str, str]:
    if frequency == "daily":
        return "daily_mean", f"mean of the daily values in the 7 days ending on each week date (weeks end {week_ending})"
    if frequency == "weekly":
        return "align_weeks", (f"each weekly value moved to the week it falls in (prep.lib.align_weeks, weeks end "
                               f"{week_ending}); several in one week are averaged")
    unit = PERIODS[frequency][1]
    if interpolate:
        return "interpolate", (f"linear interpolation between {unit} midpoints at each week-ending date; weeks before "
                               f"the first or after the last midpoint hold the end value")
    return "forward_fill", f"each {unit}'s value repeated for the weeks whose week-ending date falls in that {unit}"


def to_weekly(series: pd.DataFrame, frequency: str, weeks: pd.DatetimeIndex, *,
              interpolate: bool = False) -> tuple[pd.Series, dict]:
    """`series` (date, value) on `weeks` -> (values indexed by week, report).

    The report has frequency, method, rule (one sentence), week_ending, n_weeks, n_missing
    (missing_before / missing_inside / missing_after the covered weeks), first_week,
    last_week, series_start and series_end."""
    if frequency not in FREQUENCIES:
        raise ValueError(f"unknown frequency {frequency!r}; one of {', '.join(FREQUENCIES)}")
    if len(weeks) == 0:
        raise ValueError("no weeks to fill")
    weeks = pd.DatetimeIndex(weeks).normalize()
    week_ending = weekday_of(weeks[0])
    s = series.assign(date=pd.to_datetime(series["date"]).dt.normalize()).dropna(subset=["date", "value"])
    if frequency in ("daily", "weekly"):
        by_week = s.groupby(align_weeks(s["date"], week_ending).to_numpy())["value"].mean()
        values = by_week.reindex(weeks).to_numpy(dtype=float)
    else:
        freq = PERIODS[frequency][0]
        by_period = s.groupby(s["date"].dt.to_period(freq))["value"].mean()
        values = by_period.reindex(weeks.to_period(freq)).to_numpy(dtype=float)
        covered = ~np.isnan(values)
        if interpolate and covered.any():
            idx = by_period.index
            mids = idx.start_time + (idx.end_time - idx.start_time) / 2
            values[covered] = np.interp(weeks.asi8[covered].astype(float), mids.asi8.astype(float),
                                        by_period.to_numpy(dtype=float))
    out = pd.Series(values, index=weeks, name="value")
    method, rule = _rule(frequency, week_ending, interpolate and frequency in PERIODS)
    have = np.flatnonzero(~np.isnan(values))
    n = len(values)
    before = int(have[0]) if len(have) else n
    after = int(n - 1 - have[-1]) if len(have) else 0
    n_missing = int(np.isnan(values).sum())
    report = {"frequency": frequency, "method": method, "rule": rule, "week_ending": week_ending,
              "n_weeks": n, "n_missing": n_missing, "missing_before": before, "missing_after": after,
              "missing_inside": n_missing - before - after,
              "first_week": f"{weeks[0]:%Y-%m-%d}", "last_week": f"{weeks[-1]:%Y-%m-%d}",
              "series_start": f"{s['date'].min():%Y-%m-%d}" if len(s) else None,
              "series_end": f"{s['date'].max():%Y-%m-%d}" if len(s) else None}
    return out, report


def weekly_frame(values: pd.Series, name: str) -> pd.DataFrame:
    """The weekly file's table: `time` (YYYY-MM-DD) and one value column."""
    return pd.DataFrame({"time": values.index.strftime("%Y-%m-%d"), name: values.to_numpy().round(6)})
