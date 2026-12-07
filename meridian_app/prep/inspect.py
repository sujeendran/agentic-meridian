"""File inspection: sheet listing, column profiles and first rows, with a parsed-sheet cache.

Parsed sheets are cached as parquet under `<project>/files/.cache/<sha256>-<sheet>.parquet`
(content-addressed, so a re-upload of the same bytes reuses the cache). The ImportSpec
engine reads tables through `load_table`, so previews and builds after an inspection
skip the xlsx parse.
"""
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from meridian_app.prep import lib

Hint = Literal["date", "week_code", "constant", "id", "0/1", "fraction", "numeric", "text", "empty"]
MAX_COLUMNS = 400


class ColumnProfile(BaseModel):
    name: str
    dtype: str
    non_null: int
    zeros: int | None = None
    min: float | str | None = None
    max: float | str | None = None
    mean: float | None = None
    distinct: int
    samples: list[str] = Field(default_factory=list)
    hint: Hint


class TableProfile(BaseModel):
    file_id: int | None = None
    filename: str
    sheets: list[str] = Field(default_factory=list, description="Workbook sheets ([] for CSV/parquet)")
    sheet: str | None = Field(None, description="The sheet profiled")
    n_rows: int
    n_cols: int
    columns: list[ColumnProfile]
    columns_truncated: bool = False
    head: list[dict[str, Any]] = Field(default_factory=list)


def _cache_path(cache_dir: Path, sha256: str, sheet: str | None) -> Path:
    tag = hashlib.sha1((sheet or "").encode()).hexdigest()[:8] if sheet else "0"
    return Path(cache_dir) / f"{sha256[:16]}-{tag}.parquet"


def load_table(path, sheet: str | None = None, *, sha256: str | None = None,
               cache_dir: Path | None = None) -> pd.DataFrame:
    """read_table with a parquet cache keyed by file content and sheet."""
    if not (sha256 and cache_dir):
        return lib.read_table(path, sheet)
    if sheet is None and Path(path).suffix.lower() in lib.EXCEL_SUFFIXES:
        sheet = lib.list_sheets(path)[0]
    cached = _cache_path(cache_dir, sha256, sheet)
    if cached.exists():
        try:
            return pd.read_parquet(cached)
        except Exception:  # noqa: BLE001 - a broken cache entry is rebuilt
            cached.unlink(missing_ok=True)
    df = lib.read_table(path, sheet)
    try:
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        _stringify_mixed(df).to_parquet(tmp, index=False)
        tmp.rename(cached)
    except Exception:  # noqa: BLE001 - mixed-type columns parquet can't hold: skip the cache
        pass
    return df


def _stringify_mixed(df: pd.DataFrame) -> pd.DataFrame:
    """Parquet needs one type per column: object columns with mixed types become str."""
    out = df.copy()
    out.columns = [str(c) for c in out.columns]
    for c in out.columns:
        if out[c].dtype == object:
            kinds = {type(v) for v in out[c].dropna()}
            if len(kinds) > 1:
                out[c] = out[c].map(lambda v: None if pd.isna(v) else str(v))
    return out


def _jsonable(v):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return None
    if isinstance(v, (pd.Timestamp, np.datetime64)):
        return str(pd.Timestamp(v).date()) if pd.Timestamp(v) == pd.Timestamp(v).normalize() else str(v)
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def _hint(name: str, s: pd.Series) -> Hint:
    nn = s.dropna()
    if nn.empty:
        return "empty"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "date"
    if nn.nunique() == 1:
        return "constant"
    if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s):
        integral = bool(np.all(np.mod(nn.astype(float), 1) == 0))
        if integral and re.search(r"week|(^|_)wk($|_)", name, re.I) and nn.min() > 0:
            steps = np.diff(np.unique(nn.astype(int)))
            if steps.size and (steps == 1).all():  # consecutive codes, one per week
                return "week_code"
        if set(np.unique(nn.astype(float))) <= {0.0, 1.0}:
            return "0/1"
        if integral and re.search(r"(^|_)id$|_id_|code$", name, re.I):
            return "id"
        if nn.min() >= 0 and nn.max() <= 1:
            return "fraction"
        return "numeric"
    if s.dtype == object:
        sample = nn.astype(str).head(20)
        parsed = pd.to_datetime(sample, errors="coerce", format="mixed")
        if parsed.notna().mean() > 0.9 and sample.str.contains(r"\d{4}|\d{1,2}[/-]\d{1,2}").all():
            return "date"
    return "text"


def profile_column(name: str, s: pd.Series) -> ColumnProfile:
    nn = s.dropna()
    numeric = pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s)
    p = ColumnProfile(name=str(name), dtype=str(s.dtype), non_null=int(nn.size),
                      distinct=int(nn.nunique()), hint=_hint(str(name), s),
                      samples=[str(_jsonable(v)) for v in nn.drop_duplicates().head(2)])
    if numeric and nn.size:
        f = nn.astype(float)
        p.zeros, p.min, p.max, p.mean = int((f == 0).sum()), float(f.min()), float(f.max()), float(f.mean())
    elif pd.api.types.is_datetime64_any_dtype(s) and nn.size:
        p.min, p.max = str(nn.min().date()), str(nn.max().date())
    return p


def profile_table(df: pd.DataFrame, *, filename: str, file_id: int | None = None,
                  sheets: list[str] | None = None, sheet: str | None = None,
                  rows: int = 10) -> TableProfile:
    cols = list(df.columns)[:MAX_COLUMNS]
    head = [{str(k): _jsonable(v) for k, v in r.items()}
            for r in df[cols].head(max(0, min(rows, 200))).to_dict("records")]
    return TableProfile(file_id=file_id, filename=filename, sheets=sheets or [], sheet=sheet,
                        n_rows=int(len(df)), n_cols=int(df.shape[1]),
                        columns=[profile_column(c, df[c]) for c in cols],
                        columns_truncated=df.shape[1] > MAX_COLUMNS, head=json.loads(json.dumps(head)))
