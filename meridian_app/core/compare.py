"""compare_packages: a structured diff of two DataPackages (docs/S4_SPEC.md).

Differences come in three levels:
  substantive  changes what the model sees: a variable's role, its data, the weeks,
               or a model variable present on one side only
  labels       driver, channel type, period, name: grouping used by expectations,
               pooling and charts, but not the model's inputs
  cosmetic     unit wording, transform, source columns, excluded_reason text
Variables match by id; unmatched model variables with identical data match as renames.
"""
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from meridian_app.core.datapkg import DataPackage, VariableDef

MODEL_ROLES = ("kpi", "revenue_per_kpi", "population", "media", "organic_media", "non_media", "control")
LABEL_FIELDS = ("name", "driver", "channel_type", "period")
COSMETIC_FIELDS = ("unit", "transform", "source_columns", "excluded_reason")


class VarDiff(BaseModel):
    id: str
    name: str = ""
    kind: Literal["only_a", "only_b", "changed", "renamed"]
    other_id: str | None = Field(None, description="renamed: the matching id in b")
    substantive: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    cosmetic: list[str] = Field(default_factory=list)


class PackageComparison(BaseModel):
    a: str
    b: str
    verdict: str
    identical: bool
    equivalent: bool = Field(description="No substantive differences")
    n_substantive: int
    n_labels: int
    n_cosmetic: int
    times: str = Field(description="'same' or how the weeks differ")
    roles_a: dict[str, int]
    roles_b: dict[str, int]
    variables: list[VarDiff] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list, description="Readable lines, substantive first")


def _series(frame: pd.DataFrame, v: VariableDef) -> list[np.ndarray]:
    cols = [c for c in (v.exposure_column, v.spend_column) if c] if v.role == "media" else (
        [v.column] if v.column else [])
    return [pd.to_numeric(frame[c], errors="coerce").to_numpy(dtype=float) if c in frame else None
            for c in cols]


def _same_data(a: list, b: list) -> bool:
    if len(a) != len(b) or any(x is None for x in a + b):
        return False
    return all(x.shape == y.shape and np.allclose(x, y, rtol=1e-9, atol=1e-12, equal_nan=True)
               for x, y in zip(a, b))


def _fmt(value) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(map(str, value[:4])) + (" ..." if len(value) > 4 else "") + "]"
    return repr(value) if value not in (None, "") else "—"


def _field_diffs(va: VariableDef, vb: VariableDef, fields) -> list[str]:
    return [f"{f}: {_fmt(getattr(va, f))} → {_fmt(getattr(vb, f))}"
            for f in fields if getattr(va, f) != getattr(vb, f)]


def _roles(pkg: DataPackage) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in pkg.dictionary:
        out[v.role] = out.get(v.role, 0) + 1
    return out


def compare(a: DataPackage, b: DataPackage) -> PackageComparison:
    fa, fb = a.frame(), b.frame()
    ta, tb = list(fa["time"].astype(str)), list(fb["time"].astype(str))
    if ta == tb:
        times = "same"
    else:
        only_a, only_b = sorted(set(ta) - set(tb)), sorted(set(tb) - set(ta))
        times = (f"{len(ta)} vs {len(tb)} rows; " + (f"only in a: {only_a[:3]} " if only_a else "")
                 + (f"only in b: {only_b[:3]}" if only_b else "")).strip()
    aligned = times == "same"
    da, db = {v.id: v for v in a.dictionary}, {v.id: v for v in b.dictionary}
    diffs: list[VarDiff] = []
    for vid in [v.id for v in a.dictionary if v.id in db]:
        va, vb = da[vid], db[vid]
        d = VarDiff(id=vid, name=va.name, kind="changed")
        if va.role != vb.role:
            d.substantive.append(f"role: {va.role} → {vb.role}")
        if va.role in MODEL_ROLES and vb.role in MODEL_ROLES and aligned \
                and not _same_data(_series(fa, va), _series(fb, vb)):
            d.substantive.append("data differs")
        d.labels = _field_diffs(va, vb, LABEL_FIELDS)
        d.cosmetic = _field_diffs(va, vb, COSMETIC_FIELDS)
        if d.substantive or d.labels or d.cosmetic:
            diffs.append(d)
    only_a = [v for v in a.dictionary if v.id not in db]
    only_b = [v for v in b.dictionary if v.id not in da]
    matched_b: set[str] = set()
    for va in only_a:
        match = None
        if va.role in MODEL_ROLES and aligned:
            sa = _series(fa, va)
            match = next((vb for vb in only_b if vb.id not in matched_b and vb.role == va.role
                          and _same_data(sa, _series(fb, vb))), None)
        if match is not None:
            matched_b.add(match.id)
            diffs.append(VarDiff(id=va.id, name=va.name, kind="renamed", other_id=match.id,
                                 labels=[f"id: {va.id} → {match.id}"] + _field_diffs(va, match, LABEL_FIELDS),
                                 cosmetic=_field_diffs(va, match, COSMETIC_FIELDS)))
        else:
            in_model = va.role in MODEL_ROLES
            diffs.append(VarDiff(id=va.id, name=va.name, kind="only_a",
                                 **{"substantive" if in_model else "cosmetic": [f"only in a ({va.role})"]}))
    for vb in only_b:
        if vb.id not in matched_b:
            in_model = vb.role in MODEL_ROLES
            diffs.append(VarDiff(id=vb.id, name=vb.name, kind="only_b",
                                 **{"substantive" if in_model else "cosmetic": [f"only in b ({vb.role})"]}))
    n_sub = sum(bool(d.substantive) for d in diffs) + (0 if aligned else 1)
    n_lab = sum(bool(d.labels) for d in diffs)
    n_cos = sum(bool(d.cosmetic) for d in diffs)
    identical = a.meta.id == b.meta.id
    if identical:
        verdict = "identical (same package id)"
    elif n_sub == 0:
        parts = [f"{n_lab} with label differences" if n_lab else "", f"{n_cos} cosmetic" if n_cos else ""]
        verdict = "equivalent: the model sees the same data and roles" + (
            f" ({', '.join(p for p in parts if p)})" if n_lab or n_cos else "")
    else:
        verdict = f"{n_sub} substantive difference(s)"
    summary = ([] if aligned else [f"weeks differ: {times}"])
    for level in ("substantive", "labels", "cosmetic"):
        for d in diffs:
            for line in getattr(d, level):
                summary.append(f"[{level}] {d.id}{f' ({d.name})' if d.name and d.name != d.id else ''}: {line}")
    return PackageComparison(a=a.meta.id, b=b.meta.id, verdict=verdict, identical=identical,
                             equivalent=n_sub == 0, n_substantive=n_sub, n_labels=n_lab,
                             n_cosmetic=n_cos, times=times, roles_a=_roles(a), roles_b=_roles(b),
                             variables=diffs, summary=summary)
