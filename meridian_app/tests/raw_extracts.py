"""Test helper: raw-style extracts cut from a model-ready weekly table (docs/S6_SPEC.md).

Not a test file. The extracts mimic what a project delivers instead of a model-ready
table; tests/test_raw_extracts.py rebuilds the weekly table from them with prep.lib.
"""
from pathlib import Path

import pandas as pd


def make_raw_extracts(frame: pd.DataFrame, out_dir, *, media: dict[str, tuple[str, str]],
                      promo: dict[str, str] | None = None, pos_cols: list[str]) -> dict[str, Path]:
    """Write pos.csv, media_daily.csv and promo_calendar.csv from a weekly frame; return the paths.

    `frame` has `time` = week-ending date (Sunday). `media` maps channel -> (impressions
    column, spend column); `promo` maps event name -> 0/1 dummy column.
    - pos.csv: `week_ending` (the Saturday before each week date) + `pos_cols`.
    - media_daily.csv: date, channel, impressions, spend; each week's values spread evenly
      over its 7 days (week date - 6 days .. week date).
    - promo_calendar.csv: event, start, end; each run of consecutive 1-weeks is one row,
      from the first day of its first week to the week date of its last."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = frame.assign(time=pd.to_datetime(frame["time"])).sort_values("time").reset_index(drop=True)
    paths = {"pos": out / "pos.csv", "media": out / "media_daily.csv",
             "promo": out / "promo_calendar.csv"}

    back = ((df["time"].dt.weekday - 5) % 7).replace(0, 7)  # days back to the Saturday before
    saturday_before = df["time"] - pd.to_timedelta(back, unit="D")
    pos = df[list(pos_cols)].copy()
    pos.insert(0, "week_ending", saturday_before.dt.strftime("%Y-%m-%d"))
    pos.to_csv(paths["pos"], index=False)

    days = pd.to_timedelta(range(-6, 1), unit="D")
    parts = []
    for channel, (imp, spend) in media.items():
        daily = pd.DataFrame({
            "date": (df["time"].to_numpy()[:, None] + days.to_numpy()[None, :]).ravel(),
            "channel": channel,
            "impressions": (df[imp].to_numpy()[:, None] / 7).repeat(7, axis=1).ravel(),
            "spend": (df[spend].to_numpy()[:, None] / 7).repeat(7, axis=1).ravel()})
        parts.append(daily)
    media_daily = pd.concat(parts, ignore_index=True).sort_values(["date", "channel"])
    media_daily["date"] = media_daily["date"].dt.strftime("%Y-%m-%d")
    media_daily.to_csv(paths["media"], index=False)

    rows = []
    for event, col in (promo or {}).items():
        on = df.loc[df[col] == 1, "time"]
        run_id = (on.diff() != pd.Timedelta(days=7)).cumsum()
        for _, run in on.groupby(run_id):
            rows.append({"event": event, "start": (run.iloc[0] - pd.Timedelta(days=6)).strftime("%Y-%m-%d"),
                         "end": run.iloc[-1].strftime("%Y-%m-%d")})
    pd.DataFrame(rows, columns=["event", "start", "end"]).to_csv(paths["promo"], index=False)
    return paths
