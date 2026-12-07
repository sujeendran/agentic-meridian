"""Where the posterior sampler starts, and a check for chains that never moved.

Meridian runs tfp's windowed adaptive NUTS, which starts each chain at a random point of the
unconstrained space (uniform in [-2, 2]). For a share-of-outcome prior that point can mean
"this variable drives 60% of sales" (organic media's `contribution_om` maps it onto 12-88%).
The posterior there is so steep that every step diverges, step-size adaptation drives the step
to 0 and the chain never moves: R-hat around 1e14 and a meaningless fit. Starting from
draws of the model's own prior avoids this failure mode for organic-media fits.

`prior_start` gives those starting points. The fit job uses them for every model with organic
media, and reruns any other fit once from them when `frozen_chains` finds a stuck chain.
Meridian and TensorFlow are imported lazily (worker processes only).
"""
from typing import Any

import numpy as np

SEED_SALT = 7919  # second word of the stateless seed: the start draw differs from the prior draws


def prior_start(mmm, n_chains: int, seed: int) -> dict[str, Any] | None:
    """One draw of the model's prior per chain, as `sample_posterior(current_state=...)` takes
    it (latent name -> tensor with a leading chain axis). None if Meridian doesn't expose the
    sampling distribution (the fit then keeps Meridian's own random start)."""
    import tensorflow as tf
    try:
        # Meridian 2.0 posterior_sampler.py: the joint distribution NUTS samples (KPI pinned)
        jd = mmm.posterior_sampler_callable._get_joint_dist_sampling()
        draw = jd.sample_unpinned(n_chains, seed=tf.constant([int(seed), SEED_SALT], dtype=tf.int32))
    except (AttributeError, TypeError, ValueError):
        return None
    return dict(draw._asdict())


def frozen_chains(inference_data, *, min_divergent: float = 0.99) -> list[int]:
    """Chains that never moved: their final step size is 0, or (nearly) every draw diverged."""
    ss = getattr(inference_data, "sample_stats", None)
    if ss is None:
        return []
    n = ss.sizes.get("chain", 0)
    stuck = np.zeros(n, dtype=bool)
    if "step_size" in ss:
        step = np.asarray(ss["step_size"].values, dtype=float).reshape(n, -1)
        stuck |= ~(step[:, -1] > 0)  # 0 or NaN
    if "diverging" in ss:
        div = np.asarray(ss["diverging"].values, dtype=float).reshape(n, -1)
        stuck |= div.mean(axis=1) >= min_divergent
    return [int(c) for c in np.flatnonzero(stuck)]


def sample_posterior(mmm, sampler, *, seed: int, prior_start_first: bool,
                     progress=lambda msg: None) -> tuple[str, list[str]]:
    """Run `mmm.sample_posterior` with the config's sampler settings. Chains start from prior
    draws when `prior_start_first` (models with organic media), else from Meridian's random
    start; a fit whose chains froze from that start is sampled once more from prior draws (the
    second call replaces the first one's draws: inference_data.extend(join="right")).
    -> (how the chains started, warnings for the run)."""

    def run(start):
        mmm.sample_posterior(n_chains=sampler.n_chains, n_adapt=sampler.n_adapt, n_burnin=sampler.n_burnin,
                             n_keep=sampler.n_keep, seed=seed, max_tree_depth=sampler.max_tree_depth,
                             current_state=start)

    start = prior_start(mmm, sampler.n_chains, seed) if prior_start_first else None
    run(start)
    how = "prior draws" if start is not None else "meridian"
    notes: list[str] = []
    frozen = frozen_chains(mmm.inference_data)
    if frozen and start is None and (start := prior_start(mmm, sampler.n_chains, seed)) is not None:
        progress(f"chain(s) {frozen} never moved: sampling again from prior draws")
        run(start)
        how = "prior draws (retry)"
        notes.append(f"chain(s) {frozen} never moved from Meridian's random start, so the fit was sampled "
                     "again with the chains started from prior draws")
        frozen = frozen_chains(mmm.inference_data)
    if frozen:
        notes.append(f"chain(s) {frozen} never moved (step size 0 or every draw divergent)")
    return how, notes
