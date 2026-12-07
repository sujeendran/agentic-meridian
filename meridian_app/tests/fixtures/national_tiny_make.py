import os, time, warnings
os.environ.setdefault("MERIDIAN_BACKEND", "tensorflow")
warnings.simplefilter("default")
import numpy as np, pandas as pd
from meridian import backend
from meridian.data.data_frame_input_data_builder import DataFrameInputDataBuilder
from meridian.model import spec, model, prior_distribution as pdist
from meridian.analysis import analyzer, optimizer, visualizer
tfd = backend.tfd
rng = np.random.default_rng(0)
T = 104
dates = pd.date_range("2022-11-06", periods=T, freq="W-SUN").strftime("%Y-%m-%d")
df = pd.DataFrame({"time": dates})
for c in ["TV","SEARCH","SOCIAL"]:
    imp = rng.gamma(2, 1e5, T) * (rng.random(T) > 0.2)
    df[f"{c}_imp"] = imp; df[f"{c}_spend"] = imp * 0.01
df["price"] = 4.5 + rng.normal(0, .2, T); df["tpr"] = rng.random(T) * 0.3
df["dollars"] = 5e6 + 3*df["TV_spend"] + 2*df["SEARCH_spend"] + rng.normal(0, 1e5, T) - 2e5*df["price"]
b = DataFrameInputDataBuilder(kpi_type="revenue")
b.with_kpi(df, kpi_col="dollars")                 # no geo col -> national
b.with_media(df, media_cols=[f"{c}_imp" for c in ["TV","SEARCH","SOCIAL"]],
             media_spend_cols=[f"{c}_spend" for c in ["TV","SEARCH","SOCIAL"]], media_channels=["TV","SEARCH","SOCIAL"])
b.with_non_media_treatments(df, non_media_treatment_cols=["price","tpr"])
data = b.build()
print("geo coords:", data.geo.values, "population:", data.population.values, "rpk all ones:", bool((data.revenue_per_kpi.values==1).all()))
f = backend.np_float_dtype
prior = pdist.PriorDistribution(
    roi_m=tfd.TruncatedNormal(loc=np.array([3.0, 2.87, 3.33], f), scale=f(0.9), low=f(0.0), high=f(50.0)),
    slope_m=tfd.Deterministic(f(2.0)),
    contribution_n=tfd.TruncatedNormal(loc=np.array([-0.05, 0.03], f), scale=f(0.02), low=f(-0.2), high=f(0.2)),
)
ms = spec.ModelSpec(prior=prior, enable_aks=True, max_lag=8, holdout_id=(np.arange(T) >= T-8))
t=time.time(); mmm = model.Meridian(input_data=data, model_spec=ms); print("construct s", round(time.time()-t,1))
t=time.time(); ki = mmm.knot_info; print("AKS knots:", ki.n_knots, ki.knot_locations.tolist(), "s", round(time.time()-t,1))
t=time.time(); eo = mmm.eda_outcomes
for fld in ["kpi_invariability","multicollinearity","pairwise_correlation"]:
    o = getattr(eo, fld); print("EDA", fld, [ (x.severity.name, x.explanation[:80]) for x in o.findings])
print("eda s", round(time.time()-t,1))
t=time.time(); mmm.sample_prior(200, seed=1); print("sample_prior(200) s", round(time.time()-t,1))
an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
t=time.time(); rc = an.response_curves(use_posterior=False, spend_multipliers=[0,0.5,1,1.5,2]); print("prior response_curves s", round(time.time()-t,1)); print(rc)
print("prior roi mean:", np.asarray(mmm.inference_data.prior["roi_m"].mean(("chain","draw"))))
try:
    sm = an.summary_metrics(); print("summary_metrics (no posterior) dims", dict(sm.sizes), list(sm.data_vars))
except Exception as e: print("summary_metrics w/o posterior ->", type(e).__name__, str(e)[:150])
try:
    t=time.time(); r = optimizer.BudgetOptimizer(mmm).optimize(use_posterior=False); print("prior optimize s", round(time.time()-t,1), r.optimized_data.attrs.get("total_roi"))
except Exception as e: print("optimize prior ->", type(e).__name__, str(e)[:200])
ch = visualizer.MediaSummary  # constructor needs posterior?
from meridian.schema.serde import meridian_serde
p = "/tmp/claude-1000/-home-smenon01-repos-meridian-ai/694de266-6dd0-4fea-9e51-e845fe2db803/scratchpad/smoke.binpb"
t=time.time(); meridian_serde.save_meridian(mmm, p); m2 = meridian_serde.load_meridian(p); print("serde roundtrip s", round(time.time()-t,1))
print("loaded roi_m:", type(m2.model_spec.prior.roi_m).__name__, np.asarray(m2.model_spec.prior.roi_m.loc), "slope_m:", type(m2.model_spec.prior.slope_m).__name__, np.asarray(m2.model_spec.prior.slope_m.loc))
print("loaded enable_aks:", m2.model_spec.enable_aks, "knots:", m2.model_spec.knots, "knot_info:", m2.knot_info.knot_locations.tolist(), "holdout sum:", int(np.sum(m2.model_spec.holdout_id)))
print("roi_m mean/stddev (app.model_config style):", np.asarray(m2.model_spec.prior.roi_m.mean()), np.asarray(m2.model_spec.prior.roi_m.stddev()))
print("prior group present:", "prior" in m2.inference_data.groups(), "posterior:", "posterior" in m2.inference_data.groups())
