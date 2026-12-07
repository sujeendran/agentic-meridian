"""Shared test setup. Tests never use the GPU and never run MCMC fits."""
import os

# Must run before anything imports TensorFlow / Meridian.
os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["MERIDIAN_BACKEND"] = "tensorflow"
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ["MERIDIAN_APP_FAKE_FIT"] = "1"  # the fit job kind never samples in tests
os.environ["MERIDIAN_APP_FAKE_LLM"] = "1"  # agents use the scripted fake model

from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
GEO_FIXTURE_MODEL = APP_DIR / "tests" / "fixtures" / "geo_fitted.binpb"  # fitted, 40 geos x 156 weeks, 5 channels; untracked (7 MB)


def require_geo_fixture():
    """Skip the calling test when the fitted geo fixture model is not on this machine."""
    if not GEO_FIXTURE_MODEL.exists():
        pytest.skip("geo fixture model not present (tests/fixtures/geo_fitted.binpb)")
NATIONAL_TINY_MODEL = Path(__file__).parent / "fixtures" / "national_tiny.binpb"  # prior samples only


@pytest.fixture(autouse=True)
def _var_dir(tmp_path, monkeypatch):
    """Every test gets its own app var dir (app.db, sessions.db, projects/)."""
    monkeypatch.setenv("MERIDIAN_APP_VAR", str(tmp_path / "var"))
    yield tmp_path / "var"


