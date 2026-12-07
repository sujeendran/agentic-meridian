"""Sampler starting points and the frozen-chain retry (core/sampling.py)."""
from types import SimpleNamespace

import arviz as az
import numpy as np
import pytest

from meridian_app.core import sampling
from meridian_app.core.config import Sampler


def _stats(step_last: list[float], diverging: list[float], n_draws: int = 50):
    """sample_stats for len(step_last) chains: a constant step size per chain, and each chain's
    divergent fraction."""
    n = len(step_last)
    step = np.repeat(np.asarray(step_last, dtype=float)[:, None], n_draws, axis=1)
    div = np.zeros((n, n_draws), dtype=bool)
    for c, frac in enumerate(diverging):
        div[c, : int(round(frac * n_draws))] = True
    return az.from_dict(sample_stats={"step_size": step, "diverging": div})


def test_frozen_chains():
    idata = _stats([0.08, 0.0, 0.07, 0.06], [0.0, 1.0, 1.0, 0.02])
    assert sampling.frozen_chains(idata) == [1, 2]  # step size 0; every draw divergent
    assert sampling.frozen_chains(_stats([float("nan")], [0.0])) == [0]
    assert sampling.frozen_chains(_stats([0.1, 0.1], [0.0, 0.5])) == []
    assert sampling.frozen_chains(SimpleNamespace()) == []  # no sample_stats (e.g. prior only)


class FakeMmm:
    """Records sample_posterior's starting state; each call's chains are frozen or not."""

    def __init__(self, frozen_per_call: list[bool]):
        self.frozen_per_call, self.starts = frozen_per_call, []

    def sample_posterior(self, *, current_state, **kw):
        assert set(kw) == {"n_chains", "n_adapt", "n_burnin", "n_keep", "seed", "max_tree_depth"}
        self.starts.append(current_state)
        frozen = self.frozen_per_call[len(self.starts) - 1]
        self.inference_data = _stats([0.0 if frozen else 0.08] * kw["n_chains"], [1.0 if frozen else 0.0] * kw["n_chains"])


@pytest.fixture
def start(monkeypatch):
    monkeypatch.setattr(sampling, "prior_start", lambda mmm, n, seed: {"x": np.zeros(n)})


def test_organic_models_start_from_prior_draws(start):
    mmm = FakeMmm([False])
    how, notes = sampling.sample_posterior(mmm, Sampler(n_chains=2), seed=1, prior_start_first=True)
    assert how == "prior draws" and notes == [] and mmm.starts[0] is not None and len(mmm.starts) == 1


def test_healthy_fit_keeps_meridians_start(start):
    mmm = FakeMmm([False])
    assert sampling.sample_posterior(mmm, Sampler(), seed=1, prior_start_first=False) == ("meridian", [])
    assert mmm.starts == [None]


def test_frozen_fit_is_sampled_again_from_prior_draws(start):
    seen = []
    mmm = FakeMmm([True, False])
    how, notes = sampling.sample_posterior(mmm, Sampler(n_chains=3), seed=1, prior_start_first=False,
                                           progress=seen.append)
    assert how == "prior draws (retry)" and mmm.starts[0] is None and mmm.starts[1] is not None
    assert len(notes) == 1 and "never moved from Meridian's random start" in notes[0] and seen
    still = FakeMmm([True, True])
    _, notes = sampling.sample_posterior(still, Sampler(n_chains=2), seed=1, prior_start_first=False)
    assert len(still.starts) == 2 and notes[-1].startswith("chain(s) [0, 1] never moved (")


def test_no_retry_when_the_prior_start_is_unavailable(monkeypatch):
    monkeypatch.setattr(sampling, "prior_start", lambda mmm, n, seed: None)
    mmm = FakeMmm([True])
    how, notes = sampling.sample_posterior(mmm, Sampler(n_chains=2), seed=1, prior_start_first=True)
    assert how == "meridian" and len(mmm.starts) == 1 and "never moved (" in notes[0]


@pytest.mark.slow
def test_prior_start_on_an_organic_model(tmp_path):
    from meridian_app.core import compiler
    from meridian_app.tests.test_organic import base_cfg, organic_package
    pkg = organic_package(tmp_path)
    mmm = compiler.build_meridian(base_cfg(pkg, organic_media=["var_o0", "var_o3"]), pkg)
    a, b = sampling.prior_start(mmm, 3, seed=5), sampling.prior_start(mmm, 3, seed=5)
    assert {"contribution_om", "ec_om", "roi_m", "sigma"} <= set(a)
    om = np.asarray(a["contribution_om"])
    assert om.shape == (3, 2) and np.all((om > 0) & (om < 1))
    assert np.allclose(om, np.asarray(b["contribution_om"]))  # same seed, same start
