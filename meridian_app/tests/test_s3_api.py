"""S3 actions over REST (FakeDispatcher: jobs are recorded, never run) and their agent gates."""
import json

import pytest

from meridian_app.api.actions.configs import SetPriorsIn
from meridian_app.api.registry import REGISTRY, ActionContext
from meridian_app.core.config import ParamPrior
from meridian_app.events import EventBus
from meridian_app.jobs import kinds
from meridian_app.store.proposals import finish_proposal
from meridian_app.tests.test_api import act, client, config, fake_scorecard, project  # noqa: F401

STAGE0 = {
    "ok": True, "errors": [], "warnings": [], "eda": [],
    "prior_channels": [
        {"channel": "TV", "variable": "tv", "roas_mean": 2.2, "roas_lo": 1.4, "roas_hi": 3.5,
         "pct_of_outcome_mean": 1.0, "spend": 180.0, "incremental_mean": 400.0},
        {"channel": "Search", "variable": "search", "roas_mean": 1.8, "roas_lo": 0.3, "roas_hi": 5.0,
         "pct_of_outcome_mean": 0.5, "spend": 45.0, "incremental_mean": 81.0}],
    "prior_non_media": [{"name": "TPR", "variable": "tpr", "pct_mean": 2.0, "pct_lo": 0.5, "pct_hi": 4.0,
                         "prob_positive": 1.0}],
    "prior_media_pct_mean": 1.5, "prior_non_media_pct_mean": 2.0, "prior_baseline_pct_mean": 96.5,
}


def ctx(store, pid, actor="agent", confirmed=False):
    return ActionContext(actor=actor, store=store, dispatcher=None, bus=EventBus(), project_id=pid,
                         confirmed=confirmed)


def lognormal(mean, sd, var=None, source="user"):
    return ParamPrior.lognormal("roi_m", mean, sd, variable=var, source=source).model_dump(mode="json")


def test_new_project_is_seeded_with_company_defaults(client, project):
    exps = act(client, "list_expectations", project.id)
    assert {e["source"] for e in exps} == {"company_default"} and len(exps) == 6
    assert act(client, "get_project_state", project.id)["active_expectations"] == 6


def test_company_defaults_settings_roundtrip(client, project):
    d = act(client, "get_company_defaults")
    d["envelope"]["mean_pct"] = 10
    d["expectations"] = d["expectations"][:2]
    saved = act(client, "save_company_defaults", **d)
    assert saved["envelope"]["mean_pct"] == 10 and saved["updated_at"]
    assert act(client, "get_company_defaults")["envelope"]["mean_pct"] == 10
    # existing projects keep their copy; new ones get the new defaults
    assert len(act(client, "list_expectations", project.id)) == 6
    pid2 = act(client, "create_project", name="other")["id"]
    assert len(act(client, "list_expectations", pid2)) == 2


def test_existing_project_is_seeded_lazily_once(client):
    store = client.app.state.store
    p = store.create_project("legacy")  # store-level create: no seeding (a pre-S3 project)
    assert store.list_expectations(p.id) == []
    assert len(act(client, "list_expectations", p.id)) == 6
    ids = [e["id"] for e in act(client, "list_expectations", p.id)]
    act(client, "remove_expectations", p.id, ids=ids)
    assert act(client, "list_expectations", p.id) == []  # removing everything doesn't re-seed
    restored = act(client, "restore_company_defaults", p.id)
    assert sorted(e["id"] for e in restored) == sorted(ids)  # archived defaults come back, no copies


def test_brief_versions_and_approval(client, project):
    state = act(client, "get_brief", project.id)
    assert state["brief"] is None and state["suggested"]["client"] == "Example org"
    assert "30 weeks" in state["suggested"]["modeling_window"]
    assert "Volume" in state["suggested"]["kpi_definition"] and "Price" in state["suggested"]["kpi_definition"]
    b1 = act(client, "save_brief", project.id, brief={"client": "Example org", "category": "consumer goods",
                                                       "known_events": [{"name": "Holiday push", "start": "2023-11-20"}]})
    assert (b1["version"], b1["status"]) == (1, "draft")
    b2 = act(client, "save_brief", project.id, brief={**b1["body"], "market": "US MULO+"})
    assert b2["version"] == 2 and b2["body"]["known_events"][0]["name"] == "Holiday push"
    ok = act(client, "approve_brief", project.id)
    assert ok["status"] == "approved" and ok["version"] == 2 and ok["approved_by"] == "user"
    b3 = act(client, "save_brief", project.id, brief={**b2["body"], "notes": "x"}, approve=True)
    state = act(client, "get_brief", project.id)
    assert state["brief"]["version"] == 3 and state["approved_version"] == 3 and state["suggested"] is None
    assert act(client, "get_project_state", project.id)["brief"] == {"version": 3, "status": "approved",
                                                                     "approved_version": 3}
    assert b3["status"] == "approved"


def test_brief_and_expectation_gates(client, project):
    store = client.app.state.store
    from meridian_app.api.actions.business import (AddExpectationsIn, ApproveBriefIn, RemoveExpectationsIn,
                                                   SaveBriefIn)
    save = REGISTRY["save_brief"].gated
    assert save(ctx(store, project.id), SaveBriefIn(brief={})) is False  # drafting is free
    assert save(ctx(store, project.id), SaveBriefIn(brief={}, approve=True)) is True
    assert save(ctx(store, project.id, "user"), SaveBriefIn(brief={}, approve=True)) is False
    assert REGISTRY["approve_brief"].gated(ctx(store, project.id), ApproveBriefIn()) is True
    add = AddExpectationsIn(items=[{"type": "mroas_floor", "low": 0}])
    assert REGISTRY["add_expectations"].gated(ctx(store, project.id), add) is True
    assert REGISTRY["add_expectations"].gated(ctx(store, project.id, "user"), add) is False
    assert REGISTRY["remove_expectations"].gated(ctx(store, project.id), RemoveExpectationsIn(ids=[1])) is True


def test_expectations_crud(client, project):
    pid = project.id
    added = act(client, "add_expectations", pid, items=[
        {"type": "roas_range", "target_kind": "variable", "target": "tv", "low": 1.5, "high": 4,
         "statement": "TV ROAS 1.5-4"},
        {"type": "roas_order", "target": "tv", "other": "search", "source": "llm"}])
    assert [e["created_by"] for e in added] == ["user", "user"] and added[0]["id"] > 6
    eid = added[0]["id"]
    upd = act(client, "update_expectation", pid, id=eid,
              expectation={**{k: added[0][k] for k in ("type", "target_kind", "target", "statement")},
                           "low": 2, "high": 5})
    assert (upd["low"], upd["high"]) == (2, 5)
    act(client, "remove_expectations", pid, ids=[eid])
    assert eid not in [e["id"] for e in act(client, "list_expectations", pid)]
    archived = act(client, "list_expectations", pid, include_inactive=True)
    assert next(e for e in archived if e["id"] == eid)["active"] is False
    r = client.post(f"/api/projects/{pid}/actions/add_expectations",
                    json={"items": [{"type": "roas_range", "target": "tv"}]})
    assert r.status_code in (400, 422)


def test_taxonomy_overrides(client, project):
    pid = project.id
    tax = act(client, "get_taxonomy", pid)
    assert {r["variable"] for r in tax["rows"]} == {"tv", "search", "tpr", "acv"}
    assert any(t["id"] == "linear_tv" for t in tax["channel_types"])
    tax = act(client, "set_channel_types", pid, items=[{"key": "tv", "channel_type": "linear_tv"},
                                                       {"key": "tpr", "channel_type": "promo"}])
    rows = {r["variable"]: r for r in tax["rows"]}
    assert rows["tv"]["channel_type"] == "linear_tv" and rows["tv"]["override"] == "variable"
    r = client.post(f"/api/projects/{pid}/actions/set_channel_types",
                    json={"items": [{"key": "tv", "channel_type": "bogus"}]})
    assert r.status_code == 400 and "unknown channel type" in r.text
    tax = act(client, "set_channel_types", pid, items=[{"key": "tv", "channel_type": ""}])
    assert {r["variable"]: r["override"] for r in tax["rows"]}["tv"] is None


def test_check_expectations_prior_and_posterior(client, project, config):
    pid, store = project.id, client.app.state.store
    act(client, "set_channel_types", pid, items=[{"key": "tv", "channel_type": "linear_tv"}])
    act(client, "add_expectations", pid, items=[
        {"type": "roas_range", "target_kind": "channel_type", "target": "linear_tv", "low": 1.5, "high": 4}])
    rep = act(client, "check_expectations", pid, config_id=config["id"])
    assert rep["checks"] == [] and "stage-0 has not run" in rep["note"]
    store.set_config_stage0(pid, config["id"], {**STAGE0, "config_id": config["id"]})
    rep = act(client, "check_expectations", pid, config_id=config["id"])
    tv = next(c for c in rep["checks"] if c["subject"] == "TV" and c["type"] == "roas_range")
    assert rep["basis"] == "prior" and tv["status"] == "pass" and tv["overlap"] is True
    base = next(c for c in rep["checks"] if c["subject"] == "baseline")
    assert base["status"] == "fail" and base["value"] == 96.5
    fit = act(client, "submit_fit", pid, config_id=config["id"])
    store.update_run(fit["run_id"], status="succeeded", scorecard=fake_scorecard())
    rep = act(client, "check_expectations", pid, run_id=fit["run_id"])
    assert rep["basis"] == "posterior" and rep["run_id"] == fit["run_id"]
    roas = {c["subject"]: c["status"] for c in rep["checks"] if c["type"] == "roas_range"}
    assert roas == {"TV": "fail"}  # ROAS 1.4 < 1.5
    assert {c["status"] for c in rep["checks"] if c["type"] == "mroas_floor"} == {"na"}  # no mROAS here
    assert next(c for c in rep["checks"] if c["subject"] == "r2 (all)")["status"] == "pass"
    r = client.post(f"/api/projects/{pid}/actions/check_expectations", json={})
    assert r.status_code == 400


def test_user_prior_edit_is_an_approval_and_children_inherit(client, project, config):
    pid = project.id
    assert config["approval"] is None
    edited = act(client, "set_priors", pid, config_id=config["id"], priors=[lognormal(2, 1, "tv")])
    assert edited["approval"]["via"] == "user_edit" and edited["approval"]["actor"] == "user"
    assert len(edited["approval"]["expectations"]) == 6  # snapshot of the active expectations
    child = act(client, "update_config", pid, config_id=edited["id"], changes={"max_lag": 4})
    assert child["approval"]["via"] == "inherited" and child["approval"]["base_config_id"] == edited["id"]
    state = act(client, "get_project_state", pid)
    assert {c["id"]: c["priors_approved"] for c in state["configs"]}[child["id"]] == "inherited"
    plain = act(client, "approve_config_priors", pid, config_id=config["id"])
    assert plain["approval"]["via"] == "user_edit" and plain["approval"]["note"] == "approved as is"


def test_agent_set_priors_gate_and_envelope(client, project, config):
    pid, store = project.id, client.app.state.store
    gate = REGISTRY["set_priors"].gated
    set_priors = REGISTRY["set_priors"].fn
    inp = SetPriorsIn(config_id=config["id"], priors=[lognormal(2, 1, "tv", "agent")])
    assert gate(ctx(store, pid), inp) is True  # nothing approved yet
    assert gate(ctx(store, pid, "user"), inp) is False
    # the user approves on a card: the call runs with confirmed=True
    approved = set_priors(ctx(store, pid, confirmed=True), inp)
    assert approved.approval.via == "approval_card" and approved.approval.actor == "user"
    small = SetPriorsIn(config_id=approved.id, priors=[lognormal(2.3, 1.1, "tv", "agent")])
    assert gate(ctx(store, pid), small) is False  # inside the envelope
    nudged = set_priors(ctx(store, pid), small)
    assert nudged.approval.via == "envelope" and nudged.approval.actor == "agent"
    assert nudged.approval.base_config_id == approved.id
    # the envelope is measured from the last approved config (nudged), not the first one
    big = SetPriorsIn(config_id=nudged.id, priors=[lognormal(4, 1.1, "tv", "agent")])
    assert gate(ctx(store, pid), big) is True
    new_var = SetPriorsIn(config_id=nudged.id, priors=[lognormal(1, 1, "search", "agent")])
    assert gate(ctx(store, pid), new_var) is True  # no approved prior to compare with


def test_propose_from_expectations_preview_and_approve(client, project, config):
    pid, store = project.id, client.app.state.store
    act(client, "add_expectations", pid, items=[
        {"type": "roas_range", "target": "tv", "low": 1.5, "high": 4, "statement": "TV ROAS 1.5-4"}])
    r = client.post(f"/api/projects/{pid}/actions/propose_priors",
                    json={"config_id": config["id"], "source": "expectations"})
    assert r.status_code == 200, r.text
    handle = r.json()
    prop_id, cand_id = handle["result"]["proposal_id"], handle["result"]["candidate_config_id"]
    job = store.get_job(handle["job_id"])
    assert job.kind == "stage0" and job.payload["config_id"] == cand_id  # the preview is queued
    detail = act(client, "get_prior_proposal", pid, proposal_id=prop_id)
    p = detail["proposal"]
    assert p["status"] == "ready" and p["source"] == "expectations" and p["created_by"] == "user"
    rows = {(r["parameter"], r["variable"]): r for r in detail["rows"]}
    tv = rows[("roi_m", "tv")]["proposed"]
    assert tv["lo90"] == pytest.approx(1.5) and tv["source"] == "user" and rows[("roi_m", "tv")]["current"] == ""
    assert detail["candidate_stage0"] == "running" and detail["checks"] is None
    cand = store.get_config(pid, cand_id)
    assert cand.parent_id == config["id"] and cand.approval is None and "priors #" in cand.name
    store.set_config_stage0(pid, cand_id, {**STAGE0, "config_id": cand_id})
    detail = act(client, "get_prior_proposal", pid, proposal_id=prop_id)
    assert detail["candidate_stage0"] == "ready" and detail["checks"]["basis"] == "prior"
    assert act(client, "get_project_state", pid)["open_proposals"][0]["id"] == prop_id

    out = act(client, "approve_prior_proposal", pid, proposal_id=prop_id)
    assert out["id"] == cand_id  # approved as proposed: the candidate itself (keeps its preview)
    assert out["approval"]["via"] == "proposal" and out["approval"]["proposal_id"] == prop_id
    assert out["stage0"] is not None
    assert act(client, "get_prior_proposal", pid, proposal_id=prop_id)["proposal"]["status"] == "approved"
    assert act(client, "get_project_state", pid)["open_proposals"] == []

    # no matching expectation at all -> a clear error
    store2 = client.app.state.store
    ids = [e.id for e in store2.list_expectations(pid)]
    act(client, "remove_expectations", pid, ids=ids)
    r = client.post(f"/api/projects/{pid}/actions/propose_priors",
                    json={"config_id": config["id"], "source": "expectations"})
    assert r.status_code == 400 and "no ROAS-band" in r.text


def test_approve_with_edits_and_reject(client, project, config):
    pid, store = project.id, client.app.state.store
    prop = store.create_proposal(pid, config["id"], "llm", actor="agent")
    from meridian_app.core.priors import roi_item
    proposal, followup = finish_proposal(store, pid, prop.id, [roi_item("tv", 1, 3, source="llm", rationale="r")],
                                         "s", [], actor="agent")
    assert followup["kind"] == "stage0" and followup["payload"]["config_id"] == proposal.candidate_config_id
    edited = act(client, "approve_prior_proposal", pid, proposal_id=prop.id,
                 items=[lognormal(2, 0.5, "tv")], note="tighter")
    assert edited["id"] != proposal.candidate_config_id and edited["name"].endswith("(edited)")
    assert edited["approval"]["note"] == "tighter"
    r = client.post(f"/api/projects/{pid}/actions/reject_prior_proposal", json={"proposal_id": prop.id})
    assert r.status_code == 400  # already approved
    prop2 = store.create_proposal(pid, config["id"], "llm", actor="agent")
    rej = act(client, "reject_prior_proposal", pid, proposal_id=prop2.id, reason="too wide")
    assert rej["status"] == "rejected" and rej["error"] == "too wide"
    r = client.post(f"/api/projects/{pid}/actions/approve_prior_proposal", json={"proposal_id": prop2.id})
    assert r.status_code == 400 and "rejected" in r.text


def test_propose_llm_submits_io_job_with_context(client, project, config):
    pid, store = project.id, client.app.state.store
    act(client, "save_brief", pid, brief={"client": "Example org", "category": "consumer goods"})
    handle = act(client, "propose_priors", pid, config_id=config["id"], instructions="TV is the hero")
    job = store.get_job(handle["job_id"])
    assert job.kind == "propose_priors" and job.lane == "io"
    c = job.payload["context"]
    assert c["brief"]["category"] == "consumer goods" and c["instructions"] == "TV is the hero"
    assert c["total_media_spend"] == 225.0 and c["outcome_unit"].startswith("revenue")
    tv = next(v for v in c["variables"] if v["id"] == "tv")
    assert tv["spend"] == 180.0 and tv["spend_share_pct"] == pytest.approx(80.0) and tv["active_weeks"] == 30
    assert len(c["expectations"]) == 6
    prop = store.get_proposal(pid, handle["result"]["proposal_id"])
    assert prop.status == "pending" and prop.job_id == job.id and prop.brief_version == 1
    # run the kind (fake LLM), then its finalize as the dispatcher would
    result = kinds.propose_priors(job.payload, _JobCtx())
    assert result["proposal_id"] == prop.id and result["items"]
    follow = kinds._finalize_proposal(store, job, json.loads(json.dumps(result)))
    assert follow and follow[0]["kind"] == "stage0"
    prop = store.get_proposal(pid, prop.id)
    assert prop.status == "ready" and prop.candidate_config_id and prop.summary.startswith("Offline fake")
    # a failed job marks the proposal failed
    prop2 = store.create_proposal(pid, config["id"], "llm", actor="user")
    job2 = store.create_job(pid, "propose_priors", "io", {"proposal_id": prop2.id}, actor="user")
    assert kinds._proposal_status(store, job2, "failed", {"type": "Boom", "message": "x"}) == ("proposal", prop2.id)
    assert store.get_proposal(pid, prop2.id).status == "failed"


def test_propose_needs_roi_prior_type(client, project, config):
    pid = project.id
    cfg = act(client, "update_config", pid, config_id=config["id"], changes={"media_prior_type": "contribution"})
    r = client.post(f"/api/projects/{pid}/actions/propose_priors", json={"config_id": cfg["id"]})
    assert r.status_code == 400 and "media_prior_type" in r.text


class _JobCtx:
    def progress(self, *a, **k):
        pass

    def log(self, *a, **k):
        pass


def test_reject_pending_proposal_survives_the_job_finishing(client, project, config):
    pid, store = project.id, client.app.state.store
    handle = act(client, "propose_priors", pid, config_id=config["id"])
    prop_id = handle["result"]["proposal_id"]
    job = store.get_job(handle["job_id"])
    act(client, "reject_prior_proposal", pid, proposal_id=prop_id, reason="changed my mind")
    assert store.get_job(job.id).status == "cancelled"  # FakeDispatcher.cancel
    # the dispatcher's status hook and a late finalize leave the rejection alone
    assert kinds._proposal_status(store, job, "cancelled", {"type": "Cancelled", "message": "cancelled"}) is None
    result = kinds.propose_priors(job.payload, _JobCtx())
    assert kinds._finalize_proposal(store, job, json.loads(json.dumps(result))) == []
    p = store.get_proposal(pid, prop_id)
    assert p.status == "rejected" and p.candidate_config_id is None and p.items


def test_set_priors_refuses_mixed_families_before_a_card(client, project, config):
    """Rehearsal 2: a card with mixed contribution_n families was approved, then failed. The gate
    now lets the call through so set_priors refuses it at once, with the fix in the message."""
    from meridian_app.api.registry import ActionError
    pid, store = project.id, client.app.state.store
    mixed = SetPriorsIn(config_id=config["id"], priors=[
        ParamPrior(parameter="contribution_n", variable="tpr", family="truncated_normal", loc=0.05, scale=0.03,
                   low=0.0, high=1.0, source="agent"),
        ParamPrior(parameter="contribution_n", variable=None, family="normal", loc=0.0, scale=0.05, source="agent")])
    assert REGISTRY["set_priors"].gated(ctx(store, pid), mixed) is False  # no card
    with pytest.raises(ActionError, match="share one family.*low -1, high 0 negative"):
        REGISTRY["set_priors"].fn(ctx(store, pid), mixed)
    assert len(store.list_configs(pid)) == 1  # nothing created
