"""S4 data-import actions over REST (FakeDispatcher; build jobs are run by hand) and agent gates."""
import io
import json
from types import SimpleNamespace

import pytest

from meridian_app.api.registry import REGISTRY, ActionContext
from meridian_app.events import EventBus
from meridian_app.jobs import kinds
from meridian_app.tests.test_api import act, client  # noqa: F401
from meridian_app.tests.test_importspec import NAMES, _table, next_delivery


class _JobCtx:
    project_id = ""

    def progress(self, *a, **k):
        pass

    def log(self, *a, **k):
        pass


def agent_ctx(store, pid, confirmed=False):
    return ActionContext(actor="agent", store=store, dispatcher=None, bus=EventBus(), project_id=pid,
                         confirmed=confirmed)


@pytest.fixture
def toy(client):
    """A project with an uploaded toy table (parquet) and a dictionary CSV."""
    pid = act(client, "create_project", name="Toy", client="Acme", brand="Widget")["id"]
    buf = io.BytesIO()
    _table().to_parquet(buf, index=False)
    dict_csv = "code,label,drv\n" + "\n".join(f"{k},{v['name']},{v['driver']}" for k, v in NAMES.items())
    r = client.post(f"/api/projects/{pid}/files", files=[
        ("files", ("toy.parquet", buf.getvalue(), "application/octet-stream")),
        ("files", ("dict.csv", dict_csv.encode(), "text/csv"))])
    assert r.status_code == 200, r.text
    ids = {f["filename"]: f["id"] for f in r.json()}
    return SimpleNamespace(id=pid, data=ids["toy.parquet"], dictionary=ids["dict.csv"])


def run_build(client, handle):
    """Run a recorded build_package job and its finalize, as the dispatcher would."""
    store = client.app.state.store
    job = store.get_job(handle["job_id"])
    ctx = _JobCtx()
    ctx.project_id = job.project_id
    result = kinds.build_package(job.payload, ctx)
    kinds._finalize_build(store, job, json.loads(json.dumps(result)))
    return result


def suggested(client, toy):
    return act(client, "suggest_import", toy.id, file_id=toy.data, title="Toy",
               dictionary={"file_id": toy.dictionary, "code": "code", "name": "label", "driver": "drv"})


def test_inspect_file(client, toy):
    prof = act(client, "inspect_file", toy.id, file_id=toy.data, rows=3)
    assert prof["filename"] == "toy.parquet" and prof["n_rows"] == 20 and len(prof["head"]) == 3
    hints = {c["name"]: c["hint"] for c in prof["columns"]}
    assert hints["time"] == "date" and hints["week"] == "week_code" and hints["store"] == "constant"
    assert hints["tpr_y1"] == "fraction"
    r = client.post(f"/api/projects/{toy.id}/actions/inspect_file", json={"file_id": 999})
    assert r.status_code == 404


def test_suggest_edit_preview(client, toy):
    view = suggested(client, toy)
    assert view["problems"] == [] and view["roles"]["media"] == 2
    tv = next(v for v in view["variables"] if v["id"] == "v1")
    assert tv["name"] == "TV_Year 1" and tv["driver"] == "TV" and tv["period"] == "FY23"
    edited = act(client, "edit_import_spec", toy.id, spec_id=view["spec_id"], note="basevol is a control",
                 edits=[{"id": "basevol", "role": "control"}])
    assert edited["parent_id"] == view["spec_id"] and edited["roles"]["control"] == 1
    assert next(v for v in edited["variables"] if v["id"] == "basevol")["reason"] == ""
    only_media = act(client, "get_import_spec", toy.id, spec_id=edited["spec_id"], roles=["media"])
    assert {v["id"] for v in only_media["variables"]} == {"v1", "v2"} and only_media["n_variables"] > 2
    prev = act(client, "preview_import", toy.id, spec_id=view["spec_id"])
    assert prev["problems"] == [] and [v["kind"] for v in prev["variants"]] == ["as_delivered"]
    assert all(v["validation"]["issues"] is not None for v in prev["variants"])
    bad = act(client, "edit_import_spec", toy.id, spec_id=view["spec_id"],
              edits=[{"id": "store", "excluded_reason": "unassigned: decide"}])
    assert any("unassigned" in p for p in bad["problems"])
    r = client.post(f"/api/projects/{toy.id}/actions/build_package", json={"spec_id": bad["spec_id"]})
    assert r.status_code == 400 and "fix the spec" in r.text
    r = client.post(f"/api/projects/{toy.id}/actions/edit_import_spec",
                    json={"spec_id": view["spec_id"], "edits": [{"id": "nope", "role": "control"}]})
    assert r.status_code == 400 and "nope" in r.text
    assert len(act(client, "list_import_specs", toy.id)) == 3


def test_user_build_is_approved_and_usable(client, toy):
    view = suggested(client, toy)
    result = run_build(client, act(client, "build_package", toy.id, spec_id=view["spec_id"]))
    pkgs = {p["id"]: p for p in act(client, "list_packages", toy.id)}
    assert set(result["package_ids"]) == set(pkgs)
    assert {p["status"] for p in pkgs.values()} == {"approved"} and {p["source"] for p in pkgs.values()} == {"import"}
    prep = act(client, "preview_import", toy.id, spec_id=view["spec_id"])
    assert set(prep["existing"]) == set(result["package_ids"])  # previews now match built packages
    act(client, "create_config", toy.id, package_id=result["package_ids"][0], name="c")


def test_agent_build_is_a_draft_until_approved(client, toy):
    store = client.app.state.store
    view = suggested(client, toy)
    pooled = {"kind": "pooled", "variant": "pooled", "name": "Toy (pooled)", "description": ""}
    view = act(client, "edit_import_spec", toy.id, spec_id=view["spec_id"], variants=[*view["variants"], pooled])
    handle = act(client, "build_package", toy.id, spec_id=view["spec_id"])
    payload = {**store.get_job(handle["job_id"]).payload, "actor": "agent"}
    job = store.create_job(toy.id, "build_package", "cpu", payload, actor="agent")
    ctx = _JobCtx()
    ctx.project_id = toy.id
    kinds._finalize_build(store, job, json.loads(json.dumps(kinds.build_package(payload, ctx))))
    pkgs = act(client, "list_packages", toy.id)
    assert {p["status"] for p in pkgs} == {"draft"} and {p["source"] for p in pkgs} == {"agent"}
    pkg_id = pkgs[0]["id"]
    r = client.post(f"/api/projects/{toy.id}/actions/create_config", json={"package_id": pkg_id, "name": "x"})
    assert r.status_code == 400 and "draft" in r.text
    gate = REGISTRY["approve_package"].gated
    assert gate(agent_ctx(store, toy.id), None) is True
    out = REGISTRY["approve_package"].fn(agent_ctx(store, toy.id, confirmed=True),
                                         REGISTRY["approve_package"].input_model(package_id=pkg_id))
    assert out.status == "approved" and out.decided_by == "user"
    act(client, "create_config", toy.id, package_id=pkg_id, name="x")
    other = pkgs[1]["id"]
    act(client, "reject_package", toy.id, package_id=other, reason="wrong KPI")
    r = client.post(f"/api/projects/{toy.id}/actions/create_config", json={"package_id": other, "name": "y"})
    assert r.status_code == 400 and "wrong KPI" in r.text


def test_compare_and_edit_dictionary(client, toy):
    view = suggested(client, toy)
    pooled = {"kind": "pooled", "variant": "pooled", "name": "Toy (pooled)", "description": ""}
    view = act(client, "edit_import_spec", toy.id, spec_id=view["spec_id"], variants=[*view["variants"], pooled])
    ids = run_build(client, act(client, "build_package", toy.id, spec_id=view["spec_id"]))["package_ids"]
    same = act(client, "compare_packages", toy.id, a=ids[0], b=ids[0])
    assert same["identical"] and same["verdict"].startswith("identical")
    edited = act(client, "edit_package_dictionary", toy.id, package_id=ids[0], note="TV is OLV",
                 edits=[{"id": "v1", "channel_type": "olv"}])
    assert edited["parent_id"] == ids[0] and edited["package_id"] != ids[0] and edited["status"] == "approved"
    cmp = act(client, "compare_packages", toy.id, a=ids[0], b=edited["package_id"])
    assert cmp["equivalent"] and cmp["n_labels"] == 1 and "channel_type" in cmp["summary"][0]
    moved = act(client, "edit_package_dictionary", toy.id, package_id=ids[0],
                edits=[{"id": "basevol", "role": "control"}])
    cmp = act(client, "compare_packages", toy.id, a=ids[0], b=moved["package_id"])
    assert not cmp["equivalent"] and cmp["n_substantive"] == 1 and "role: excluded → control" in cmp["summary"][0]
    # pooled vs as-delivered: TV channel-years vs one pooled TV variable
    cmp = act(client, "compare_packages", toy.id, a=ids[0], b=ids[1])
    assert not cmp["equivalent"] and any("TV" in s for s in cmp["summary"])
    # an agent's dictionary edit is a draft
    out = REGISTRY["edit_package_dictionary"].fn(
        agent_ctx(client.app.state.store, toy.id),
        REGISTRY["edit_package_dictionary"].input_model(package_id=ids[0], edits=[{"id": "v2", "unit": "impressions"}]))
    assert out.status == "draft"


def _upload(client, pid, name, frame):
    buf = io.BytesIO()
    frame.to_parquet(buf, index=False)
    r = client.post(f"/api/projects/{pid}/files", files=[("files", (name, buf.getvalue(), "application/octet-stream"))])
    assert r.status_code == 200, r.text
    return r.json()[0]["id"]


def test_apply_spec_to_file(client, toy):
    view = suggested(client, toy)
    q2 = _upload(client, toy.id, "toy_q2.parquet", next_delivery())
    out = act(client, "apply_spec_to_file", toy.id, spec_id=view["spec_id"], file_id=q2)
    assert out["parent_id"] == view["spec_id"] and out["source"] == {"file_id": q2, "prep_output": None, "sheet": None}
    assert out["note"].startswith(f"applied v{view['spec_id']} to toy_q2.parquet: dropped 1 variable(s)")
    assert "(24 weeks)" in out["note"] and "parts now tpr_y1 + tpr_y2 + tpr_y3" in out["note"]
    assert len(out["problems"]) == 1 and "(v3, tpr_y3)" in out["problems"][0]
    assert out["dictionary"]["file_id"] == toy.dictionary  # names for new columns come from the same dictionary
    decided = act(client, "edit_import_spec", toy.id, spec_id=out["spec_id"],
                  edits=[{"id": "v3", "role": "media"}, {"id": "tpr_y3", "role": "non_media"}])
    assert decided["problems"] == []
    res = run_build(client, act(client, "build_package", toy.id, spec_id=decided["spec_id"]))
    assert len(res["package_ids"]) == 1
    # refusals: the same file, another layout, a data-prep output
    post = lambda **body: client.post(f"/api/projects/{toy.id}/actions/apply_spec_to_file", json=body)  # noqa: E731
    r = post(spec_id=view["spec_id"], file_id=toy.data)
    assert r.status_code == 400 and "already reads toy.parquet" in r.text
    other = _upload(client, toy.id, "other.parquet", _table().drop(columns=["time"]))
    r = post(spec_id=view["spec_id"], file_id=other)
    assert r.status_code == 400 and "not the same layout" in r.text
    prep = client.app.state.store.project_dir(toy.id) / "prep" / "dp-9"
    prep.mkdir(parents=True)
    _table().to_parquet(prep / "clean.parquet", index=False)
    pv = act(client, "suggest_import", toy.id, prep_output="dp-9/clean.parquet")
    r = post(spec_id=pv["spec_id"], file_id=q2)
    assert r.status_code == 400 and "data-prep session dp-9" in r.text
