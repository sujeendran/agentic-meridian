"""Prep library: deterministic helpers that turn raw tables into package frames.

Shared by the ImportSpec engine (core/importspec.py) and the data-prep sandbox,
where it is pre-imported as `lib`. Pure functions over pandas with no app state.
"""
import re
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from meridian_app.core.datapkg import VariableDef, validate

EXCEL_SUFFIXES = (".xlsx", ".xlsm", ".xls", ".xlsb", ".ods")
TABLE_SUFFIXES = EXCEL_SUFFIXES + (".csv", ".tsv", ".txt", ".parquet")
DEFAULT_WEEK_ZERO = "1970-01-04"  # Sunday; week codes are mapped as week_zero + 7 * code
EXCEL_EPOCH = "1899-12-30"

# ---- reading ---------------------------------------------------------------------------------


def list_sheets(path) -> list[str]:
    """Sheet names of a workbook; [] for CSV / parquet (one table)."""
    p = Path(path)
    if p.suffix.lower() in EXCEL_SUFFIXES:
        return list(pd.ExcelFile(p, engine="calamine").sheet_names)
    return []


def read_table(path, sheet: str | int | None = None) -> pd.DataFrame:
    """Read one table: a workbook sheet (default the first, via calamine), CSV, TSV or parquet."""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix in EXCEL_SUFFIXES:
        book = pd.ExcelFile(p, engine="calamine")
        return pd.read_excel(book, sheet_name=book.sheet_names[0] if sheet is None else sheet)
    if suffix == ".csv":
        return pd.read_csv(p)
    if suffix in (".tsv", ".txt"):
        return pd.read_csv(p, sep="\t")
    if suffix == ".parquet":
        return pd.read_parquet(p)
    raise ValueError(f"{p.name}: unsupported file type {suffix!r} (xlsx, csv, tsv or parquet)")


# ---- time ------------------------------------------------------------------------------------


def week_code_to_date(codes, week_zero: str = DEFAULT_WEEK_ZERO) -> pd.Series:
    """Week codes -> week-ending dates: week_zero + 7 * code (keeps the input's index)."""
    s = codes if isinstance(codes, pd.Series) else pd.Series(codes)
    return pd.Timestamp(week_zero) + pd.to_timedelta(7 * s.astype(int), unit="D")


def excel_serial_to_date(serials) -> pd.Series:
    """Excel serial day numbers (1900 date system) -> dates."""
    s = serials if isinstance(serials, pd.Series) else pd.Series(serials)
    return pd.Timestamp(EXCEL_EPOCH) + pd.to_timedelta(s.astype(float), unit="D")


def parse_dates(values) -> pd.Series:
    s = values if isinstance(values, pd.Series) else pd.Series(values)
    return pd.to_datetime(s, errors="raise")


def fiscal_year(day, fy_end_month: int = 10) -> int:
    """Fiscal year named by the calendar year it ends in (default: FY ends in October)."""
    day = pd.Timestamp(day)
    return day.year + (1 if day.month > fy_end_month else 0)


def check_cadence(times) -> dict:
    """Weekly-cadence summary: n, duplicates, step counts in days, weekday counts."""
    t = pd.to_datetime(pd.Series(times)).sort_values()
    steps = t.drop_duplicates().diff().dropna().dt.days.astype(int)
    return {"n": int(len(t)), "duplicates": int(t.duplicated().sum()),
            "steps": dict(Counter(steps.tolist())), "weekdays": dict(Counter(t.dt.day_name())),
            "start": str(t.iloc[0].date()) if len(t) else None,
            "end": str(t.iloc[-1].date()) if len(t) else None,
            "weekly": bool(len(steps) and (steps == 7).all())}


def aggregate_weekly(frame: pd.DataFrame, date_col: str, how: str = "sum",
                     week_ending: str = "SUN") -> pd.DataFrame:
    """Daily (or irregular) rows -> one row per week ending on `week_ending`.

    Numeric columns are aggregated with `how` (sum / mean / max / last); the result's
    `date_col` holds the week-ending date."""
    df = frame.copy()
    df[date_col] = pd.to_datetime(df[date_col])
    numeric = df.select_dtypes("number").columns.tolist()
    out = df.set_index(date_col)[numeric].resample(f"W-{week_ending}").agg(how)
    return out.reset_index()


WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def align_weeks(dates, week_ending: str = "SUN") -> pd.Series:
    """Dates -> the week-ending date of the week each belongs to (keeps the input's index).

    Weeks end on `week_ending` (MON..SUN; default SUN, like the package's `time`, a Sunday
    week ending). A date maps to the first `week_ending` day on or after it, so a date that
    already is a week-ending day maps to itself. Weeks that end on another day are re-labelled
    the same way: with week_ending="SUN", a Saturday-ending POS week (dated by its last day)
    maps to the Sunday after it, and a Monday maps to the Sunday six days later."""
    day = week_ending.upper()[:3]
    if day not in WEEKDAYS:
        raise ValueError(f"week_ending must be one of {', '.join(WEEKDAYS)}, got {week_ending!r}")
    s = pd.to_datetime(dates if isinstance(dates, pd.Series) else pd.Series(dates)).dt.normalize()
    return s + pd.to_timedelta((WEEKDAYS.index(day) - s.dt.weekday) % 7, unit="D")


def join_weekly(tables: dict[str, pd.DataFrame], on: str = "time") -> tuple[pd.DataFrame, dict]:
    """Outer-join weekly tables on the week column `on`; returns (joined, coverage report).

    `joined` is sorted by week, with `on` as datetime. Raises ValueError for a table with no
    `on` column, missing or duplicate weeks in it, or a column (other than `on`) in more
    than one table. The report (weeks as YYYY-MM-DD) has:
      tables  per name: first, last, n_weeks, missing_within (weeks missing inside its own
              first..last range), not_covered (weeks of the joined range it lacks)
      common  start, end (the range every table covers; None when they don't overlap) and
              n_weeks (joined weeks present in every table)
      n_weeks, start, end of the joined range; same_weekday: all weeks fall on one weekday."""
    if not tables:
        raise ValueError("join_weekly needs at least one table")
    weeks, owner = {}, {}
    for name, df in tables.items():
        if on not in df.columns:
            raise ValueError(f"table {name!r} has no {on!r} column")
        w = pd.to_datetime(df[on]).dt.normalize()
        if w.isna().any():
            raise ValueError(f"table {name!r}: {int(w.isna().sum())} blank weeks in {on!r}")
        if w.duplicated().any():
            dup = sorted({str(d.date()) for d in w[w.duplicated()]})
            raise ValueError(f"table {name!r} has duplicate weeks: {dup[:5]}"
                             + (f" and {len(dup) - 5} more" if len(dup) > 5 else ""))
        weeks[name] = w
        for c in df.columns.drop(on):
            if c in owner:
                raise ValueError(f"column {c!r} is in both {owner[c]!r} and {name!r}; "
                                 "rename it in one of them")
            owner[c] = name
    joined = None
    for name, df in tables.items():
        part = df.assign(**{on: weeks[name]})
        joined = part if joined is None else joined.merge(part, on=on, how="outer")
    joined = joined.sort_values(on).reset_index(drop=True)
    all_weeks = pd.DatetimeIndex(joined[on])

    def day(d):
        return str(d.date())

    report: dict = {"tables": {}}
    for name, w in weeks.items():
        have = pd.DatetimeIndex(w)
        if len(have):
            span = pd.date_range(have.min(), have.max(), freq="7D")
            missing = span.difference(have)
        else:
            missing = pd.DatetimeIndex([])
        report["tables"][name] = {
            "first": day(have.min()) if len(have) else None,
            "last": day(have.max()) if len(have) else None,
            "n_weeks": int(len(have)),
            "missing_within": [day(d) for d in missing],
            "not_covered": [day(d) for d in all_weeks.difference(have)]}
    firsts = [pd.Timestamp(t["first"]) for t in report["tables"].values() if t["first"]]
    lasts = [pd.Timestamp(t["last"]) for t in report["tables"].values() if t["last"]]
    start, end = (max(firsts), min(lasts)) if firsts else (None, None)
    overlap = start is not None and start <= end
    in_all = all_weeks
    for w in weeks.values():
        in_all = in_all.intersection(pd.DatetimeIndex(w))
    report["common"] = {"start": day(start) if overlap else None, "end": day(end) if overlap else None,
                        "n_weeks": int(len(in_all))}
    report.update(n_weeks=int(len(all_weeks)),
                  start=day(all_weeks.min()) if len(all_weeks) else None,
                  end=day(all_weeks.max()) if len(all_weeks) else None,
                  same_weekday=bool(all_weeks.weekday.nunique() <= 1))
    return joined, report


def make_dummies(times, events: dict[str, list]) -> pd.DataFrame:
    """0/1 columns, one per event name, set in the weeks listed (dates matched exactly)."""
    t = pd.to_datetime(pd.Series(times)).dt.normalize()
    out = pd.DataFrame(index=t.index)
    for name, days in events.items():
        wanted = set(pd.to_datetime(pd.Series(days)).dt.normalize())
        out[name] = t.isin(wanted).astype(int)
    return out


# ---- media and dictionary --------------------------------------------------------------------

EXPOSURE_SUFFIXES = ("_impressions", "_imps", "_impr", "_grps", "_grp", "_clicks", "_views",
                     "_exposure")
SPEND_SUFFIXES = ("_spend", "_cost")


def pair_media(columns, exposure_suffixes=EXPOSURE_SUFFIXES,
               spend_suffixes=SPEND_SUFFIXES) -> list[tuple[str, str, str]]:
    """(code, exposure_column, spend_column) for every code that has both; sorted by code.

    Suffixes match case-insensitively; the first exposure / spend suffix found wins."""
    cols = list(columns)
    lower = {c.lower(): c for c in cols}
    out = {}
    for c in cols:
        for suffix in exposure_suffixes:
            if c.lower().endswith(suffix):
                code = c[: -len(suffix)]
                spend = next((lower[(code + s).lower()] for s in spend_suffixes
                              if (code + s).lower() in lower), None)
                if spend is not None and code not in out:
                    out[code] = (code, c, spend)
                break
    return [out[k] for k in sorted(out)]


def _text(value, default: str = "") -> str:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return default
    text = str(value).strip()
    return text if text and text.lower() != "nan" else default


def map_dictionary(table: pd.DataFrame, code: str, name: str | None = None,
                   driver: str | None = None, type: str | None = None) -> dict[str, dict]:
    """Dictionary rows -> {code: {name, driver, type}}; blank names fall back to the code."""
    out = {}
    for row in table.to_dict("records"):
        c = _text(row.get(code))
        if not c:
            continue
        out[c] = {"name": _text(row.get(name), c) if name else c,
                  "driver": _text(row.get(driver)) if driver else "",
                  "type": _text(row.get(type)) if type else ""}
    return out


# ---- taxonomy --------------------------------------------------------------------------------

# Media driver -> channel_type, first match wins (regex on the upper-case driver).
MEDIA_CHANNEL_TYPES = [
    (r"^COMP\b", "competitor"), (r"^RMN|RETAIL", "retail_media"), (r"SPONSORED", "sponsored_products"),
    (r"SEARCH", "search"), (r"MULTICULTURAL", "multicultural"), (r"\bOTT\b", "ott"), (r"\bOLV\b", "olv"),
    (r"\bTV\b", "linear_tv"), (r"SOCIAL|META|PINTEREST|SNAPCHAT|TIKTOK", "social"), (r"^PR\b", "pr"),
    (r"DISPLAY|GUMGUM|CHICORY", "display"),
]
# Non-media column/driver -> channel_type.
NON_MEDIA_TYPES = [
    (r"PRICE|PRIU", "price"), (r"TPR|DISCOUNT|FEATURE|DISPLAY|MERCH|PROMO|DEAL", "promo"),
    (r"NUPC|ACV|TDP|DISTRIB|STORE", "distribution"), (r"DUMM|HOLIDAY|EVENT|COVID|STRIKE", "event"),
]


def guess_channel_type(name: str, driver: str | None = None) -> str:
    """Media channel type from the driver (or name); 'synergy' for SYNERGY* names."""
    if name.upper().startswith("SYNERGY"):
        return "synergy"
    key = (driver or name).upper()
    for pattern, kind in MEDIA_CHANNEL_TYPES:
        if re.search(pattern, key):
            return kind
    return "other"


def guess_non_media_type(name: str, driver: str | None = None) -> str | None:
    key = f"{name} {driver or ''}".upper()
    for pattern, kind in NON_MEDIA_TYPES:
        if re.search(pattern, key):
            return kind
    return None


def exposure_unit(kind: str, driver: str) -> str:
    """What a media exposure column likely holds, by channel type."""
    if kind == "linear_tv":
        return "GRPs"
    if kind in ("search", "sponsored_products") or "SEARCH" in driver.upper():
        return "clicks"
    if kind in ("synergy", "competitor"):
        return "unknown"
    return "impressions"


# ---- year splits -----------------------------------------------------------------------------

_SPLIT = re.compile(r"(?:_Year |_y)(\d)$")


def split_index(label: str) -> int | None:
    """1 for 'X_y1' / 'X_Year 1', 2 for '_y2', ...; None when not a year split."""
    m = _SPLIT.search(label)
    return int(m.group(1)) if m else None


def split_base(label: str) -> str | None:
    m = _SPLIT.search(label)
    return label[: m.start()] if m else None


def period_label(label: str, fy0: int) -> str | None:
    """'FY23' for a year-1 label when the data starts in FY23; None when not a split."""
    k = split_index(label)
    return f"FY{(fy0 + k - 1) % 100:02d}" if k else None


def split_groups(frame: pd.DataFrame, columns=None, atol: float = 1e-9) -> list[dict]:
    """Totals that equal the sum of their year-split parts: [{total, parts}].

    Parts share a base name ('anymerch_y1', 'anymerch_y2'); the total is a numeric
    column named like the base (equal, or ending with '_<base>') whose values are the
    parts' sum in every row. Sorted by total."""
    cols = list(frame.columns if columns is None else columns)
    bases: dict[str, list[str]] = {}
    for c in cols:
        if (b := split_base(str(c))) is not None:
            bases.setdefault(b, []).append(c)
    out = []
    for base, parts in bases.items():
        if len(parts) < 2:
            continue
        parts = sorted(parts, key=lambda c: split_index(c) or 0)
        try:
            summed = frame[parts].apply(pd.to_numeric, errors="coerce").sum(axis=1)
        except (KeyError, TypeError):
            continue
        for cand in cols:
            if cand in parts or split_base(str(cand)) is not None:
                continue
            name = str(cand)
            if name != base and not name.endswith("_" + base):
                continue
            values = pd.to_numeric(frame[cand], errors="coerce")
            if values.notna().all() and np.allclose(values, summed, atol=atol, rtol=1e-9):
                out.append({"total": cand, "parts": parts})
                break
    return sorted(out, key=lambda g: str(g["total"]))


# ---- packaging helpers -----------------------------------------------------------------------

DATA_EXCLUSION_CODES = ("spend_equals_exposure", "zero_total_spend", "invariant")


def slug(text: str) -> str:
    return re.sub(r"\W+", "_", text).strip("_").upper()


def exclude_by_checks(frame: pd.DataFrame, media: list[VariableDef],
                      codes=DATA_EXCLUSION_CODES) -> list[VariableDef]:
    """Media that fail data checks become role excluded, with the validator's message."""
    reasons: dict[str, list[str]] = {}
    for issue in validate(frame, media).issues:
        if issue.code in codes and issue.variable:
            reasons.setdefault(issue.variable, []).append(issue.message)
    return [v.model_copy(update={"role": "excluded", "excluded_reason": "; ".join(reasons[v.id])})
            if v.id in reasons else v for v in media]


def pool_by_driver(frame: pd.DataFrame,
                   media: list[VariableDef]) -> tuple[pd.DataFrame, list[VariableDef]]:
    """Sum kept media per driver (exposure and spend); the channel-years become excluded.

    Returns the frame with '<DRIVER>_impressions' / '<DRIVER>_spend' columns added and
    the dictionary: pooled media, then the pooled-away inputs, then media that were
    already excluded."""
    df = frame.copy()
    kept = [v for v in media if v.role == "media"]
    pooled, out = [], []
    for driver in sorted({v.driver for v in kept}):
        group = [v for v in kept if v.driver == driver]
        vid = slug(driver)
        exp, spend = f"{vid}_impressions", f"{vid}_spend"
        df[exp] = df[[v.exposure_column for v in group]].sum(axis=1)
        df[spend] = df[[v.spend_column for v in group]].sum(axis=1)
        units = sorted({v.unit for v in group})
        pooled.append(VariableDef(
            id=vid, name=driver, role="media", exposure_column=exp, spend_column=spend,
            unit="/".join(units), driver=driver, channel_type=group[0].channel_type,
            source_columns=[c for v in group for c in (v.exposure_column, v.spend_column)],
            transform="sum of " + ", ".join(v.name for v in group)))
        out += [v.model_copy(update={"role": "excluded",
                                     "excluded_reason": f"pooled into {driver!r} ({vid})"})
                for v in group]
    return df, pooled + out + [v for v in media if v.role == "excluded"]


ROLE_ORDER = ["time", "geo", "kpi", "revenue_per_kpi", "population", "media", "organic_media",
              "non_media", "control", "excluded", "other"]


def order_dictionary(dictionary: list[VariableDef]) -> list[VariableDef]:
    """Sorted by role (ROLE_ORDER), stable within a role."""
    return sorted(dictionary, key=lambda v: ROLE_ORDER.index(v.role))
