"""Main UI flows, end to end (fake fits, scripted LLM, real stage-0 and package builds)."""
import re
import time

import pytest

from meridian_app.agents.fake_llm import FakeCall
from meridian_app.tests.helpers import make_synthetic_package

pytestmark = pytest.mark.e2e


def _project(env, tmp_path, name="e2e") -> tuple[str, str]:
    """A project with an approved synthetic package -> (project id, package id)."""
    pid = env.action(None, "create_project", {"name": name})["id"]
    pkg = make_synthetic_package(tmp_path)
    env.app.state.store.register_package(pid, pkg)
    return pid, pkg.meta.id


def _finished_run(env, tmp_path) -> tuple[str, str, int]:
    """A project, config and succeeded (fake) fit -> (project id, config id, run id)."""
    pid, pkg_id = _project(env, tmp_path)
    cid = env.action(pid, "create_config", {"package_id": pkg_id, "name": "base"})["id"]
    handle = env.action(pid, "submit_fit", {"config_id": cid, "preset": "quick"})
    job = env.wait_job(pid, handle["job_id"])
    assert job["status"] == "succeeded", job
    return pid, cid, handle["run_id"]


def _wait(pred, timeout=60.0, what="condition"):
    deadline = time.time() + timeout
    while not (value := pred()):
        assert time.time() < deadline, f"timed out waiting for {what}"
        time.sleep(0.3)
    return value


def test_data_import_to_config(page, server, tmp_path):
    from meridian_app.tests.test_importspec import _table
    page.goto("/#/")
    page.get_by_placeholder("Name *").fill("E2E data")
    page.get_by_role("button", name="Create").click()
    page.get_by_test_id("overview").wait_for()  # a new project opens on its overview
    pid = _wait(lambda: next((p["id"] for p in server.action(None, "list_projects") if p["name"] == "E2E data"), None),
                what="project")
    csv = tmp_path / "toy.csv"
    csv.write_text(_table().to_csv(index=False))
    page.goto(f"/#/p/{pid}/data")
    page.set_input_files("[data-testid=file-input]", str(csv))
    fid = _wait(lambda: next((f["id"] for f in server.action(pid, "list_files") if f["filename"] == "toy.csv"), None),
                what="upload")
    page.goto(f"/#/p/{pid}/data/import?file={fid}")
    page.get_by_test_id("suggest-import").click()
    page.get_by_test_id("spec-ok").wait_for()
    page.get_by_test_id("build-package").click()
    page.get_by_test_id("build-status").get_by_text("succeeded").wait_for(timeout=90_000)
    pkg = _wait(lambda: server.action(pid, "list_packages"), what="package")[0]
    page.goto(f"/#/p/{pid}/data/{pkg['id']}")
    page.get_by_text("approved", exact=True).first.wait_for()  # built by the user: approved at once
    _wait(lambda: page.get_by_test_id("create-config").is_enabled(), what="approval")
    page.get_by_test_id("create-config").click()
    page.wait_for_url(f"**/#/p/{pid}/model/cfg_*")
    assert server.action(pid, "list_configs")
    assert page.errors == []


def test_config_stage0_and_fit(page, server, tmp_path):
    pid, pkg_id = _project(server, tmp_path)
    cid = server.action(pid, "create_config", {"package_id": pkg_id, "name": "base"})["id"]
    page.goto(f"/#/p/{pid}/model/{cid}")
    page.get_by_role("button", name="Run stage-0").click()
    page.get_by_test_id("stage0-report").get_by_text("stage-0 ok").wait_for(timeout=120_000)
    page.get_by_role("button", name="Fit quick").click()
    run = _wait(lambda: next((r for r in server.action(pid, "list_runs") if r["status"] == "succeeded"), None),
                timeout=60, what="fit")
    page.goto(f"/#/p/{pid}/runs/{run['id']}")
    page.get_by_test_id("run-detail").wait_for()
    page.get_by_test_id("run-tab-channels").click()  # a run's results are in tabs (U4)
    page.get_by_test_id("roas-chart").wait_for()
    assert page.errors == []


def test_curves_and_optimize(page, server, tmp_path):
    pid, _, run_id = _finished_run(server, tmp_path)
    page.goto(f"/#/p/{pid}/runs/{run_id}")
    page.get_by_test_id("run-curves-link").click()
    page.get_by_test_id("curves-view").wait_for()
    page.get_by_test_id("curve-multiples").wait_for(timeout=60_000)
    page.goto(f"/#/p/{pid}/runs/{run_id}")
    page.get_by_test_id("run-optimize-link").click()
    page.get_by_test_id("optimize-view").wait_for()
    page.get_by_test_id("scenario-form").get_by_role("button", name="Run optimization").click()
    page.get_by_test_id("allocation-table").wait_for(timeout=90_000)
    assert page.errors == []


def test_export_and_reference_compare(page, server, tmp_path):
    from meridian_app.tests.test_reference import make_results_workbook
    pid, _, run_id = _finished_run(server, tmp_path)
    page.goto(f"/#/p/{pid}/runs/{run_id}")
    page.get_by_test_id("run-export").click()  # the export formats are in a menu (U4)
    page.get_by_test_id("run-export-workbook").click()
    link = page.get_by_test_id("run-export-link")
    link.wait_for(timeout=60_000)
    with page.expect_download() as dl:
        link.click()
    saved = tmp_path / dl.value.suggested_filename
    dl.value.save_as(saved)
    assert saved.name == f"run_{run_id}.xlsx" and saved.read_bytes()[:2] == b"PK"

    page.get_by_test_id("run-reference-link").click()
    page.set_input_files("[data-testid=reference-import]", str(make_results_workbook(tmp_path / "team.xlsx")))
    compare = page.get_by_test_id("reference-compare")
    compare.wait_for(timeout=30_000)
    compare.get_by_text("R²").first.wait_for()
    assert server.action(pid, "list_references")["references"][0]["layout"] == "Meridian results workbook"
    page.get_by_test_id("reference-panel").get_by_role("button", name="Close").click()
    page.get_by_test_id("reference-panel").wait_for(state="detached")  # used to stay on screen, unresponsive
    page.get_by_test_id("run-reference-link").click()  # the run detail still works: reopen it
    page.get_by_test_id("reference-compare").wait_for()
    assert page.errors == []


def test_chat_tool_and_approval_cards(page, server, tmp_path):
    from playwright.sync_api import expect
    pid, pkg_id = _project(server, tmp_path)
    cid = server.action(pid, "create_config", {"package_id": pkg_id, "name": "base"})["id"]
    server.llm.add_rule(r"^please fit", reply="Submitting the fit.",
                        calls=[FakeCall(name="submit_fit", args={"config_id": cid})],
                        summary="The fit is running in the background.")
    server.llm.add_rule(r"^status", reply="Still here while the fit runs.")
    page.goto(f"/#/p/{pid}/runs")
    page.get_by_test_id("chat-toggle").click()  # the copilot panel starts collapsed (UX decision D4)
    box = page.get_by_test_id("chat-input")
    box.fill("please fit the base config")
    box.press("Enter")
    card = page.get_by_test_id("confirm-card")
    card.wait_for(timeout=30_000)
    expect(card.locator(".approval-title")).to_have_text("Start a fit")  # what is asked, in words (U6)
    expect(card.locator(".approval-args pre")).to_be_hidden()  # the raw arguments are folded away
    card.get_by_role("button", name="Approve").click()
    run = _wait(lambda: next(iter(server.action(pid, "list_runs")), None), what="run from the agent's fit")
    box.fill("status?")
    box.press("Enter")
    page.get_by_test_id("chat-dock").get_by_text("Still here while the fit runs.").wait_for(timeout=30_000)
    _wait(lambda: server.action(pid, "get_run", {"run_id": run["id"]})["status"] == "succeeded", what="fit")
    assert page.errors == []


def test_expectation_checked_on_run(page, server, tmp_path):
    pid, _, run_id = _finished_run(server, tmp_path)
    page.goto(f"/#/p/{pid}/brief?tab=expectations")  # the Brief's sections are tabs (U7)
    page.get_by_role("button", name="Add expectation").click()
    editor = page.get_by_test_id("expectation-editor")
    editor.locator("select").first.select_option("fit_target")  # the "Type" select
    editor.get_by_label("R² at least (fraction, e.g. 0.8)").fill("0.5")
    editor.get_by_placeholder("e.g. TV ROAS should be 1.5–4").fill("E2E: R² at least 0.5")
    editor.get_by_role("button", name="Add").click()
    _wait(lambda: any(e.get("statement") == "E2E: R² at least 0.5" for e in server.action(pid, "list_expectations")),
          what="expectation saved")
    page.goto(f"/#/p/{pid}/runs/{run_id}")
    page.get_by_test_id("expectation-checks").get_by_text("R²").first.wait_for()
    assert page.errors == []


def test_experiment_screen_confirm_promote(page, server, tmp_path):
    pid, pkg_id = _project(server, tmp_path)
    server.action(pid, "create_config", {"package_id": pkg_id, "name": "base"})
    page.goto(f"/#/p/{pid}/experiments/new")
    form = page.get_by_test_id("experiment-new")
    form.get_by_test_id("experiment-name").fill("E2E lags")
    autopilot = form.get_by_test_id("experiment-autopilot")
    if autopilot.is_checked():
        autopilot.uncheck()
    for name, lag in (("lag 4", "4"), ("lag 2", "2")):
        form.get_by_test_id("add-scenario-row").click()
        card = form.get_by_test_id("scenario-card").last
        card.get_by_test_id("scenario-name").fill(name)
        card.get_by_role("button", name="Model settings, prior width, S-curve").click()
        card.get_by_label("Max lag").fill(lag)
    form.get_by_test_id("start-experiment").click()
    exp = _wait(lambda: next(iter(server.action(pid, "list_experiments")), None), what="experiment")
    page.get_by_test_id("leaderboard").wait_for()
    _wait(lambda: server.action(pid, "get_experiment", {"experiment_id": exp["id"]})["experiment"]["status"] == "idle",
          timeout=180, what="screening")
    page.get_by_label("Select lag 4 for confirmation").check()
    page.get_by_test_id("confirm-selected").click()
    _wait(lambda: any(s["status"] == "confirmed" for s in
                      server.action(pid, "get_experiment", {"experiment_id": exp["id"]})["scenarios"]),
          timeout=120, what="confirmation")
    page.get_by_role("button", name="Promote").first.click()
    page.get_by_text("promoted run").wait_for()
    view = server.action(pid, "get_experiment", {"experiment_id": exp["id"]})
    assert view["experiment"]["promoted_run_id"] is not None
    assert page.errors == []


# --- S7: extra variables ---------------------------------------------------------------------

def test_organic_media_config_and_stage0(page, server, tmp_path):
    from meridian_app.tests.test_organic import organic_package
    pid = server.action(None, "create_project", {"name": "organic"})["id"]
    pkg = organic_package(tmp_path)
    server.app.state.store.register_package(pid, pkg)
    cid = server.action(pid, "create_config", {"package_id": pkg.meta.id, "name": "base"})["id"]
    page.goto(f"/#/p/{pid}/model/{cid}")
    page.get_by_test_id("config-tab-settings").click()  # a config's sections are in tabs (U4)
    group = page.get_by_test_id("organic-media")
    group.get_by_label("Competitor TV").check()
    assert page.get_by_test_id("organic-prior-type").input_value() == "contribution"
    page.get_by_role("button", name="Save as new config").click()
    new = _wait(lambda: next((c for c in server.action(pid, "list_configs") if c["id"] != cid), None), what="config")
    page.wait_for_url(re.compile(rf"/#/p/{pid}/model/{new['id']}(\?|$)"))  # opens on the same tab (?tab=settings)
    assert server.app.state.store.get_config(pid, new["id"]).body.organic_media == ["var_o0"]
    page.get_by_role("button", name="Run stage-0").click()
    # the test package also has a non-media copy of the competitor column, so the EDA collinearity check fails
    page.get_by_test_id("prior-organic").get_by_text("Competitor TV").wait_for(timeout=120_000)
    assert page.errors == []


def test_derived_holiday_variable_in_the_wizard(page, server, tmp_path):
    from meridian_app.tests.test_importspec import _table
    pid = server.action(None, "create_project", {"name": "derived"})["id"]
    csv = tmp_path / "toy.csv"
    csv.write_text(_table().to_csv(index=False))
    fid = server.app.state.store.add_file(pid, "toy.csv", csv.read_bytes()).id
    page.goto(f"/#/p/{pid}/data/import?file={fid}")
    page.get_by_test_id("suggest-import").click()
    page.get_by_test_id("spec-ok").wait_for()
    page.get_by_test_id("spec-tab-derived").click()  # the mapping is split into tabs (U3)
    panel = page.get_by_test_id("derived-panel")
    panel.get_by_test_id("derived-add").click()
    panel.get_by_test_id("derived-kind").select_option("holiday_weeks")
    panel.get_by_test_id("derived-name").fill("us_holidays")
    holidays = panel.get_by_test_id("derived-holidays")
    holidays.get_by_text("Thanksgiving", exact=False).first.wait_for()
    holidays.get_by_label("Christmas Day", exact=False).first.check()
    page.get_by_test_id("save-spec").click()
    store = server.app.state.store
    spec = _wait(lambda: next((s.spec for s in store.list_import_specs(pid)
                               if any(d.name == "us_holidays" for d in s.spec.derived)), None), what="saved spec")
    d = next(d for d in spec.derived if d.name == "us_holidays")
    assert (d.kind, d.country, d.holidays) == ("holiday_weeks", "US", ["Christmas Day"])
    page.get_by_test_id("spec-ok").wait_for()
    page.get_by_test_id("build-package").click()
    page.get_by_test_id("build-status").get_by_text("succeeded").wait_for(timeout=90_000)
    pkg = _wait(lambda: server.action(pid, "list_packages"), what="package")[0]
    dic = server.action(pid, "get_package", {"package_id": pkg["id"]})["dictionary"]
    assert any(v["name"] == "us_holidays" for v in dic)
    assert page.errors == []


def test_public_data_fetch_with_approval(page, server, tmp_path, monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_FAKE_PUBLIC_DATA", "1")
    pid, _ = _project(server, tmp_path, name="public")
    page.goto(f"/#/p/{pid}/data/files")  # public data lives on the Files page (U3)
    panel = page.get_by_test_id("public-data")
    panel.get_by_test_id("public-source").select_option("fred")
    panel.get_by_test_id("public-series").select_option("CPIAUCSL")
    panel.get_by_test_id("public-fetch").click()
    confirm = panel.get_by_test_id("public-confirm")
    confirm.get_by_test_id("public-first-use").wait_for()
    assert "CPIAUCSL" in confirm.get_by_test_id("public-url").inner_text()
    confirm.get_by_test_id("public-confirm-go").click()
    result = panel.get_by_test_id("public-result")
    result.get_by_test_id("public-summary").wait_for(timeout=60_000)
    assert "CPIAUCSL" in result.get_by_test_id("public-summary").inner_text()
    result.get_by_test_id("public-file-weekly").wait_for()
    assert "fred" in server.app.state.store.get_project_settings(pid).get("approved_sources", [])
    page.get_by_test_id("file-origin").first.wait_for()
    assert "FRED" in page.get_by_test_id("file-origin").first.inner_text()
    assert page.errors == []


def test_component_gallery(page):
    """UX slice U1: the shared components behave as the Modern Web Guidance patterns require."""
    from playwright.sync_api import expect
    page.goto("/#/gallery")
    # menu: ArrowDown opens and enters, End jumps to the last item, Escape closes and returns focus
    trigger = page.get_by_test_id("g-menu")
    trigger.focus()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_test_id("g-menu-copy")).to_be_focused()
    page.keyboard.press("End")
    expect(page.get_by_test_id("g-menu-delete")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("g-menu-list")).to_be_hidden()
    expect(trigger).to_be_focused()
    expect(trigger).to_have_attribute("aria-expanded", "false")
    # split button by pointer: choosing an item runs it and closes the menu
    page.get_by_test_id("g-split-more").click()
    page.get_by_test_id("g-fit-full").click()
    expect(page.get_by_test_id("g-last-action")).to_have_text("Fit full")
    expect(page.get_by_test_id("g-split-menu")).to_be_hidden()
    expect(page.get_by_test_id("toasts")).to_contain_text("Fit full")
    # confirm dialog: focus starts on Cancel for a destructive action; Esc keeps, Delete confirms
    page.get_by_test_id("g-confirm-open").click()
    expect(page.get_by_test_id("confirm-cancel")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("g-confirm-result")).to_have_text("kept")
    expect(page.get_by_test_id("g-confirm-open")).to_be_focused()
    page.get_by_test_id("g-confirm-open").click()
    page.get_by_test_id("confirm-ok").click()
    expect(page.get_by_test_id("g-confirm-result")).to_have_text("deleted")
    # tabs: arrow keys move focus and selection follows; hidden panels stay findable (until-found)
    page.get_by_test_id("g-tab-overview").click()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_test_id("g-tab-variables")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_test_id("g-tabs").get_by_text("Media, promo and control variables")).to_be_visible()
    # sortable table: aria-sort on the sorted header only, numbers compared as numbers, empties last
    roas = page.get_by_test_id("g-table").locator("th").nth(4)
    roas.locator("button").click()
    roas.locator("button").click()
    expect(roas).to_have_attribute("aria-sort", "descending")
    expect(page.get_by_test_id("g-table").locator("th[aria-sort]")).to_have_count(1)
    ids = page.get_by_test_id("g-table").locator("tbody tr").evaluate_all("rs => rs.map(r => r.dataset.testid)")
    assert ids == ["g-row-r12", "g-row-r11", "g-row-r8", "g-row-r10", "g-row-r9"], ids
    # density is kept per browser
    page.get_by_test_id("g-density-compact").click()
    assert page.evaluate("document.documentElement.dataset.density") == "compact"
    page.reload()
    assert page.evaluate("document.documentElement.dataset.density") == "compact"
    assert page.errors == []


def test_shell_navigation_and_overview(page, server, tmp_path):
    """UX slice U2: overview landing page, grouped navigation, breadcrumbs, activity, copilot panel."""
    from playwright.sync_api import expect
    pid, _ = _project(server, tmp_path, name="Shell demo")
    page.goto(f"/#/p/{pid}")
    # a project opens on its overview, which suggests the next step
    expect(page.get_by_test_id("overview")).to_be_visible()
    expect(page.get_by_test_id("overview-next")).to_contain_text("Create a config")
    expect(page).to_have_title("Shell demo · Meridian")
    # the skip link is the first stop and moves focus to the main area
    page.keyboard.press("Tab")
    expect(page.get_by_test_id("skip-link")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("main#main")).to_be_focused()
    # every section is one click away; the current one is marked and named in the title and crumbs
    for tab, label in [("data", "Data"), ("brief", "Brief"), ("model", "Configs"), ("experiments", "Experiments"),
                       ("runs", "Runs"), ("curves", "Curves"), ("optimize", "Optimize"), ("jobs", "Jobs")]:
        page.get_by_test_id(f"nav-{tab}").click()
        expect(page.get_by_test_id(f"nav-{tab}")).to_have_attribute("aria-current", "page")
        expect(page).to_have_title(f"{label} · Shell demo · Meridian")
    expect(page.locator("[aria-current=page]")).to_have_count(2)  # nav link + last crumb
    # project switcher lists the project; activity shows what needs the user
    page.get_by_test_id("project-switcher").click()
    expect(page.get_by_test_id("project-switcher-panel")).to_contain_text("Shell demo")
    page.keyboard.press("Escape")
    page.get_by_test_id("activity-button").click()
    expect(page.get_by_test_id("activity-panel")).to_contain_text("Nothing is waiting for you")
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("activity-panel")).to_be_hidden()
    # copilot: collapsed by default, opens with focus in its input, remembered across reloads
    expect(page.get_by_test_id("chat-dock")).to_be_hidden()
    page.get_by_test_id("chat-toggle").click()
    expect(page.get_by_test_id("chat-input")).to_be_focused()
    expect(page.get_by_test_id("chat-toggle")).to_have_attribute("aria-expanded", "true")
    splitter = page.get_by_test_id("chat-splitter")
    before = int(splitter.get_attribute("aria-valuenow"))
    splitter.focus()
    page.keyboard.press("ArrowLeft")
    expect(splitter).to_have_attribute("aria-valuenow", str(before + 20))
    page.reload()
    expect(page.get_by_test_id("chat-dock")).to_be_visible()
    page.get_by_test_id("chat-close").click()
    expect(page.get_by_test_id("chat-dock")).to_be_hidden()
    expect(page.get_by_test_id("chat-toggle")).to_be_focused()
    assert page.errors == []


def test_data_pages(page, server, tmp_path):
    """UX slice U3: Data split into Packages / Files / Import / Data-prep pages; a package has its own page with tabs."""
    from playwright.sync_api import expect
    from meridian_app.tests.test_importspec import _table
    pid, pkg_id = _project(server, tmp_path, name="Data pages")
    csv = tmp_path / "weekly.csv"
    csv.write_text(_table().to_csv(index=False))
    fid = server.app.state.store.add_file(pid, "weekly.csv", csv.read_bytes()).id
    # with a package, Data opens on the packages list
    page.goto(f"/#/p/{pid}/data")
    expect(page.get_by_test_id("data-nav-packages")).to_have_attribute("aria-current", "page")
    table = page.get_by_test_id("packages-table")
    table.get_by_role("link", name="synthetic").click()
    # the package page: facts, then tabs; issues and comparison are one click away
    expect(page.get_by_test_id("package-detail")).to_be_visible()
    expect(page.get_by_test_id("dictionary-table")).to_be_visible()
    # the first tab's controls take clicks (hidden panels stacked after it must not cover them)
    page.get_by_test_id("edit-dictionary").click()
    page.get_by_role("button", name="Stop editing").click()
    page.get_by_test_id("package-tab-validation").click()
    expect(page.get_by_test_id("package-tab-validation")).to_have_attribute("aria-selected", "true")
    page.get_by_test_id("package-tab-compare").click()
    expect(page.get_by_test_id("compare-pick")).to_be_visible()
    expect(page.get_by_test_id("create-config")).to_be_enabled()
    page.get_by_role("link", name="All packages").click()
    expect(page.get_by_test_id("packages-table")).to_be_visible()
    # files: upload list, inspector, and the way into the import wizard
    page.get_by_test_id("data-nav-files").click()
    expect(page.get_by_test_id("files-card")).to_contain_text("weekly.csv")
    page.get_by_test_id(f"inspect-{fid}").click()
    expect(page.get_by_test_id("file-profile")).to_be_visible()
    page.get_by_test_id(f"import-{fid}").click()
    steps = page.get_by_test_id("import-steps")
    expect(steps.locator("[aria-current=step]")).to_contain_text("Choose the data")
    page.get_by_test_id("suggest-import").click()
    page.get_by_test_id("spec-ok").wait_for()
    expect(steps.locator("[aria-current=step]")).to_contain_text("Preview and build")
    expect(page.get_by_test_id("spec-tab-variables")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_test_id("data-nav-import")).to_have_attribute("aria-current", "page")
    assert page.errors == []


def test_runs_and_config_pages(page, server, tmp_path):
    """UX slice U4: runs list and one run per page (summary, tabs, older/newer); configs list and one
    config per page (split Fit button, tabs); no sideways scroll at 1280 px with the copilot open."""
    from playwright.sync_api import expect
    pid, cid, first = _finished_run(server, tmp_path)
    second = server.wait_job(pid, server.action(pid, "submit_fit", {"config_id": cid, "preset": "quick"})["job_id"])["run_id"]
    # the list is its own page; a run opens on its own page, not under the list
    page.goto(f"/#/p/{pid}/runs")
    table = page.get_by_test_id("runs-table")
    expect(table.get_by_role("link", name=f"Run {second}")).to_be_visible()
    page.get_by_label(f"Select run {first} for comparison").check()
    page.get_by_label(f"Select run {second} for comparison").check()
    page.get_by_test_id("runs-compare").click()
    expect(page.get_by_test_id("run-compare")).to_be_visible()
    # only the main area scrolls: hidden live regions must not stretch the page (second scrollbar)
    assert page.evaluate("document.scrollingElement.scrollHeight <= document.scrollingElement.clientHeight")
    table.get_by_role("link", name=f"Run {first}", exact=True).click()
    expect(page.get_by_test_id("run-detail")).to_be_visible()
    expect(page.get_by_test_id("runs-table")).to_have_count(0)
    expect(page.get_by_test_id("run-stats")).to_contain_text("R²")
    expect(page).to_have_title(re.compile(rf"^Run {first} · Runs"))
    page.get_by_test_id("run-tab-priors").click()
    expect(page.get_by_test_id("prior-beyond").first).to_be_attached()
    page.get_by_test_id("run-newer").click()
    expect(page.get_by_role("heading", level=1)).to_contain_text(f"Run {second}")
    page.get_by_role("link", name="All runs").click()
    expect(page.get_by_test_id("runs-table")).to_be_visible()
    # configs: list, then the config's page with a split Fit button and tabs
    page.get_by_test_id("nav-model").click()
    page.get_by_test_id("configs-table").get_by_role("link", name="base").click()
    expect(page.get_by_test_id("config-detail")).to_be_visible()
    expect(page.get_by_test_id("config-tab-stage0")).to_have_attribute("aria-selected", "true")
    page.get_by_test_id("fit-more").click()
    expect(page.get_by_test_id("fit-full")).to_be_visible()
    page.keyboard.press("Escape")
    page.get_by_test_id("config-tab-runs").click()
    expect(page.get_by_test_id("config-runs").get_by_role("link", name=f"Run {second}")).to_be_visible()
    # 1280 px with the copilot open: the page never scrolls sideways
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_test_id("chat-toggle").click()
    for tab in ("stage0", "settings", "priors", "runs"):
        page.get_by_test_id(f"config-tab-{tab}").click()
        assert page.evaluate("(() => { const m = document.querySelector('main'); return m.scrollWidth <= m.clientWidth })()"), tab
    assert page.errors == []


def test_theme_setting(page, server):
    """Settings → Appearance: the theme follows the system unless pinned; the choice survives a reload."""
    from playwright.sync_api import expect
    page.emulate_media(color_scheme="light")
    page.goto("/#/settings")
    expect(page.get_by_test_id("theme-system")).to_be_checked()
    page.get_by_test_id("theme-dark").check()
    meta = "document.querySelector('meta[name=color-scheme]').content"
    assert page.evaluate(meta) == "dark"
    page.reload()
    assert page.evaluate(meta) == "dark"  # applied by index.html before the app loads
    expect(page.locator(".ui-logo .if-dark")).to_be_visible()
    page.get_by_test_id("theme-system").check()
    assert page.evaluate(meta) == "light dark"
    assert page.evaluate("localStorage.getItem('meridian.theme')") is None
    page.get_by_test_id("density-compact").check()
    assert page.evaluate("document.documentElement.dataset.density") == "compact"
    assert page.errors == []


def test_optimize_and_curves_pages(page, server, tmp_path):
    """UX slice U5: scenarios list, the form on its own page, one scenario per page with headline
    numbers and tabs; curves with a facts list and the read-out folded away."""
    from playwright.sync_api import expect
    pid, _, run_id = _finished_run(server, tmp_path)
    page.goto(f"/#/p/{pid}/optimize")
    page.get_by_test_id("new-scenario").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("New scenario")
    page.get_by_test_id("scenario-form").get_by_role("button", name="Run optimization").click()
    page.get_by_test_id("allocation-table").wait_for(timeout=90_000)  # the new scenario's own page
    expect(page.get_by_test_id("scenario-totals")).to_contain_text("Lift")
    page.get_by_test_id("scenario-tab-charts").click()
    page.get_by_test_id("delta-chart").wait_for()
    page.get_by_test_id("scenario-edit").click()  # edit as new: the form, pre-filled, on its own page
    expect(page.get_by_test_id("scenario-form")).to_be_visible()
    page.get_by_role("link", name="All scenarios").click()
    expect(page.get_by_test_id("scenario-list").locator("tbody tr")).to_have_count(1)
    page.goto(f"/#/p/{pid}/curves/{run_id}")
    page.get_by_test_id("curve-multiples").wait_for(timeout=60_000)
    expect(page.get_by_test_id("curves-meta")).to_contain_text("Window")
    page.get_by_test_id("curve-readout-section").locator("summary").click()
    page.get_by_test_id("curve-readout").wait_for(timeout=60_000)
    assert page.errors == []


def test_experiment_pages(page, server, tmp_path):
    """UX slice U6: experiments list, the form on its own page, one experiment per page (facts,
    budget, Leaderboard / Modeler's log tabs); Stop asks in a dialog with the safe answer first."""
    from playwright.sync_api import expect
    pid, pkg_id = _project(server, tmp_path)
    server.action(pid, "create_config", {"package_id": pkg_id, "name": "base"})
    page.goto(f"/#/p/{pid}/experiments")
    page.get_by_test_id("new-experiment").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("New experiment")
    form = page.get_by_test_id("experiment-new")
    form.get_by_test_id("experiment-name").fill("E2E pages")
    autopilot = form.get_by_test_id("experiment-autopilot")
    if autopilot.is_checked():
        autopilot.uncheck()
    form.get_by_test_id("add-scenario-row").click()
    card = form.get_by_test_id("scenario-card").last
    card.get_by_test_id("scenario-name").fill("lag 2")
    card.get_by_role("button", name="Model settings, prior width, S-curve").click()
    card.get_by_label("Max lag").fill("2")
    form.get_by_test_id("start-experiment").click()
    expect(page.get_by_test_id("experiment-detail")).to_be_visible()
    expect(page.get_by_test_id("budget-meter")).to_be_visible()
    expect(page.get_by_test_id("leaderboard")).to_be_visible()
    page.get_by_test_id("experiment-tab-log").click()
    expect(page.get_by_test_id("modeler-log")).to_be_visible()
    page.get_by_test_id("stop-experiment").click()
    dialog = page.get_by_test_id("stop-confirm")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")  # the safe answer: keep running
    expect(dialog).to_be_hidden()
    exp = server.action(pid, "list_experiments")[0]
    assert server.action(pid, "get_experiment", {"experiment_id": exp["id"]})["experiment"]["status"] != "stopped"
    page.get_by_role("link", name="All experiments").click()
    expect(page.get_by_test_id("experiments-list")).to_contain_text("E2E pages")
    assert page.errors == []


def test_page_changes_and_keyboard(page, server, tmp_path):
    """UX slice U7: a page change starts at the top with focus on the new page's heading (a query
    change does not move focus); older sortable tables sort from the keyboard; Brief and Jobs pages."""
    from playwright.sync_api import expect
    pid, cid, run_id = _finished_run(server, tmp_path)
    page.goto(f"/#/p/{pid}/runs")
    link = page.get_by_test_id("runs-table").get_by_role("link", name=f"Run {run_id}", exact=True)
    link.focus()
    page.keyboard.press("Enter")
    heading = page.get_by_role("heading", level=1)
    expect(heading).to_contain_text(f"Run {run_id}")
    expect(heading).to_be_focused()
    assert page.evaluate("document.getElementById('main').scrollTop") == 0
    page.get_by_test_id("run-tab-channels").click()
    spend = page.get_by_role("button", name="Spend", exact=True)
    spend.focus()
    page.keyboard.press("Enter")
    expect(page.locator("th[aria-sort]")).to_have_text("Spend")
    expect(spend).to_be_focused()  # sorting is not a page change
    page.goto(f"/#/p/{pid}/brief")
    expect(page.get_by_test_id("brief-tab-brief")).to_have_attribute("aria-selected", "true")
    page.get_by_test_id("brief-tab-expectations").click()
    expect(page.get_by_role("button", name="Add expectation")).to_be_visible()
    page.get_by_test_id("nav-jobs").click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Jobs")
    expect(page.get_by_role("heading", level=1)).to_be_focused()
    assert page.errors == []
