"""Test helpers: a synthetic national DataPackage written by hand.

Does not use datapkg.save_package, so compiler tests don't depend on it. The
folder layout matches core.datapkg (data.parquet, dictionary.json,
validation.json, package.json, prep.py).
"""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from meridian_app.core.datapkg import DataPackage, PackageMeta, ValidationReport, VariableDef

# Deliberately not alphabetical, so tests can tell dictionary order from Meridian's order.
MEDIA_NAMES = ["TV", "Search", "Display", "Social", "OLV", "Audio", "Print", "Cinema"]
NON_MEDIA_NAMES = ["TPR", "Feature", "Base_Price", "Holiday"]
CONTROL_NAMES = ["ACV", "Temperature"]


def make_synthetic_package(tmp_path: Path, n_times: int = 104, n_media: int = 3, n_non_media: int = 2,
                           with_rpk: bool = True, n_controls: int = 1, seed: int = 0) -> DataPackage:
    """Write a national package folder under tmp_path and return it.

    Ids: kpi `var_volume`, rpk `var_price`, media `var_m<i>`, non-media `var_n<i>`,
    controls `var_c<i>`, plus `var_units` (role other).
    """
    rng = np.random.default_rng(seed)
    time = pd.date_range("2022-11-06", periods=n_times, freq="W-SUN").strftime("%Y-%m-%d")
    df = pd.DataFrame({"time": time})
    dictionary: list[VariableDef] = []
    signal = np.zeros(n_times)
    for i, name in enumerate(MEDIA_NAMES[:n_media]):
        col = name.lower()
        imp = rng.gamma(2.0, 1e5, n_times) * (rng.random(n_times) > 0.15)
        df[f"{col}_impressions"] = imp
        df[f"{col}_spend"] = imp * rng.uniform(0.005, 0.02)
        signal += (i + 1) * 0.02 * np.sqrt(imp)
        dictionary.append(VariableDef(id=f"var_m{i}", name=name, role="media",
                                      exposure_column=f"{col}_impressions", spend_column=f"{col}_spend",
                                      unit="impressions", driver=name.upper(), channel_type="display"))
    for i, name in enumerate(NON_MEDIA_NAMES[:n_non_media]):
        col = name.lower()
        df[col] = rng.uniform(0.0, 0.3, n_times)
        signal += 500 * df[col].to_numpy()
        dictionary.append(VariableDef(id=f"var_n{i}", name=name, role="non_media", column=col,
                                      channel_type="promo"))
    for i, name in enumerate(CONTROL_NAMES[:n_controls]):
        col = name.lower()
        df[col] = 80 + rng.normal(0, 3, n_times)
        signal += 5 * df[col].to_numpy()
        dictionary.append(VariableDef(id=f"var_c{i}", name=name, role="control", column=col))
    df["volume"] = 5000 + signal + 200 * np.sin(np.arange(n_times) / 8) + rng.normal(0, 50, n_times)
    dictionary.insert(0, VariableDef(id="var_volume", name="volume", role="kpi", column="volume",
                                     unit="units"))
    if with_rpk:
        df["price"] = 4.5 + rng.normal(0, 0.2, n_times)
        dictionary.insert(1, VariableDef(id="var_price", name="price", role="revenue_per_kpi",
                                         column="price", unit="USD"))
    df["units"] = df["volume"] * 1.1
    dictionary.append(VariableDef(id="var_units", name="units", role="other", column="units"))

    blob = json.dumps([v.model_dump(mode="json") for v in dictionary], sort_keys=True)
    pkg_id = "pkg_" + hashlib.sha256(
        pd.util.hash_pandas_object(df, index=False).values.tobytes() + blob.encode()).hexdigest()[:12]
    meta = PackageMeta(id=pkg_id, project_id="prj_test0000", name="synthetic", variant="synthetic",
                       created_by="test", n_times=n_times, start=time[0], end=time[-1], recipe="synthetic")
    folder = Path(tmp_path) / "packages" / pkg_id
    folder.mkdir(parents=True, exist_ok=True)
    df.to_parquet(folder / "data.parquet", index=False)
    (folder / "dictionary.json").write_text(json.dumps([v.model_dump(mode="json") for v in dictionary], indent=2))
    (folder / "validation.json").write_text(ValidationReport().model_dump_json(indent=2))
    (folder / "package.json").write_text(meta.model_dump_json(indent=2))
    (folder / "prep.py").write_text(f"# synthetic test package: make_synthetic_package(n_times={n_times}, "
                                    f"n_media={n_media}, n_non_media={n_non_media}, with_rpk={with_rpk})\n")
    return DataPackage(meta=meta, dictionary=dictionary, validation=ValidationReport(), path=str(folder))
