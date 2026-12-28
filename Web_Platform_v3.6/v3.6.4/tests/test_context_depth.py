"""Depth from the real local dependency index. No provider or cloud connection."""
import json

import pytest
from playwright.sync_api import expect, sync_playwright

from test_entries import local_site
from test_experiment_organization import space


@pytest.fixture
def dependency_project(tmp_path):
    project = tmp_path / "deps"
    project.mkdir()
    files = {
        "entry.py": "import middle\nimport satellite\nimport external_package\ndef entry(): return 1\n",
        "middle.py": "import leaf\ndef middle(): return 2\n",
        "satellite.py": "import leaf\n",
        "leaf.py": "import middle\n",
        "isolated.py": "import os\n",
        "head.py": "import start_here\n",
        "start_here.py": "import entry\n",
    }
    for name, source in files.items():
        (project / name).write_text(source, encoding="utf8")
    return project


@pytest.mark.parametrize("source", ["isolated.py", "entry.py"])
def test_batch_plan_uses_its_fixed_dependency_list(dependency_project, mock_model, source):
    from backend import v35_service

    plan = v35_service.plan_batch({
        "projects": [{"project_dir": str(dependency_project), "requirements": "Check the selected file.",
                      "selection": {"kind": "file", "value": source}}],
        "models": [{"model_mode": "api", "model": "mock-model", "api_endpoint": mock_model.url}],
    })
    assert plan["ok"], plan["errors"]
    task, = plan["tasks"]
    assert task["focus_files"] == [source]
    assert bool(task["context_files"]) == (source == "entry.py")
    assert task["payload"]["context_files"] == task["context_files"]
    assert task["preflight"]["ok"], task["preflight"]["errors"]
    assert plan["blocked_count"] == 0 and task["payload"]["context_depth"] == 0
    assert not mock_model.requests


def test_scope_depth_counts_only_new_files_and_separates_project_limit(client, dependency_project):
    def depth(**extra):
        result = client.post("/api/projects/context-depth", json={"project_dir": str(dependency_project), **extra})
        assert result.status_code == 200, result.text[:300]
        return result.json()

    whole = depth()
    assert whole["project_max"] == 4 and whole["scope_max"] is None
    assert whole["project_path"][0] == "head.py" and whole["project_path"][-1] == "leaf.py"
    assert len(whole["project_path"]) == 5
    selected = depth(focus_files=["entry.py"])
    assert selected["project_max"] == 4 and selected["scope_max"] == 2
    assert selected["layer_counts"] == [2, 1]
    assert depth(target_selection={"kind":"function", "value":"entry.py::entry"})["layer_counts"] == [2, 1]
    assert depth(focus_files=["isolated.py"])["scope_max"] == 0
    assert depth(focus_files=["middle.py", "leaf.py"])["layer_counts"] == []
    assert depth(focus_files=["entry.py", "leaf.py"])["layer_counts"] == [2]
    assert depth(focus_files=["head.py"])["layer_counts"] == [1, 1, 2, 1]


def test_prompt_preview_enforces_reachable_integer_layers(client, dependency_project):
    def preview(**change):
        return client.post("/api/prompt/preview", json={
            "project_dir": str(dependency_project), "framework": "Python / pytest",
            "requirements_mode": "exploratory", "focus_files": ["entry.py"], **change,
        })
    for value in (3, -1, 0.5, True, "1", None):
        rsp = preview(context_depth=value)
        assert rsp.status_code == 400 and "上下文深度" in rsp.text, value
    for depth, names in [(0, []), (1, ["middle.py","satellite.py"]), (2, ["middle.py","satellite.py","leaf.py"])]:
        result = preview(context_depth=depth)
        assert result.is_success, result.text[:240]
        assert result.json()["selected_context"] == names
    assert preview(context_depth=1, context_files=[]).status_code == 400
    assert preview(context_depth=0, context_files=["leaf.py"]).json()["selected_context"] == ["leaf.py"]
    assert preview(focus_files=["isolated.py"]).json()["selected_context"] == []
    assert preview(focus_files=["isolated.py"], context_depth=1).status_code == 400
    assert preview(focus_files=["head.py"], context_depth=4).json()["selected_context"][-1] == "leaf.py"


def test_preflight_and_start_recheck_current_project_before_any_job(client, dependency_project, tmp_path):
    project = dependency_project
    runs = tmp_path / "results"
    runs.mkdir()
    payload = dict(project_dir=str(project), runs_dir=str(runs), model_mode="api", model="example",
                   api_endpoint="http://127.0.0.1:9/v1/chat/completions", api_key="test-placeholder", requirements_mode="exploratory",
                   framework="Python / pytest", test_command=[["python", "-m", "pytest"]],
                   focus_files=["entry.py"], context_depth=2)
    before = client.post("/api/preflight", json=payload).json()
    assert before["ok"], before["errors"]
    (project / "middle.py").write_text("pass\n", encoding="utf8")
    (project / "satellite.py").write_text("pass\n", encoding="utf8")
    failed = client.post("/api/preflight", json=payload).json()
    assert not failed["ok"] and "最多为 1 层" in str(failed["errors"])
    for value in (2, -1, 1.5, None, "1", True):
        request = {**payload, "model": "", "context_depth": value}
        rsp = client.post("/api/runs/start", json=request)
        assert rsp.status_code in (400, 422) and ("上下文深度" in rsp.text or "context_depth" in rsp.text), value
    assert not list(runs.glob("*/run.json"))


def stored_experiment(runs, project, mode="手动", depth=1, files=None, focus="entry.py"):
    base = runs / "base"
    base.mkdir(parents=True)
    actual = [] if files is None else files
    record = dict(project_dir=str(project), model_mode="api", model="example",
                  endpoint="http://127.0.0.1:9/v1/chat/completions", requirements_mode="exploratory",
                  framework="Python / pytest", test_command=[["python", "-m", "pytest"]],
                  focus_files=[focus], context_depth=depth, context_files=actual,
                  design_role="baseline", variant="Base", generation_id="depth-1")
    (base / "run.json").write_text(json.dumps(record), encoding="utf8")
    attempt = base / "attempts/run-001-original/inputs"
    attempt.mkdir(parents=True)
    (attempt / "run.json").write_bytes((base / "run.json").read_bytes())
    selection = {"mode": mode, "files": [{"file": name} for name in actual]}
    (base / "context_selection.json").write_text(json.dumps(selection), encoding="utf8")
    return {"baseline_run":"base", "runs_dir":str(runs)}


def test_inherited_depth_cannot_accidentally_change_a_fixed_file_list(client, dependency_project, tmp_path):
    info = stored_experiment(tmp_path/"runs", dependency_project, depth=1)
    baseline = tmp_path/"runs/base/run.json"
    original = baseline.read_bytes()
    def inherit(**overrides):
        return client.post("/api/config/inherit", json={**info, "overrides": overrides})
    untouched = inherit().json()
    assert untouched["resolved"]["context_depth"] == 1 and untouched["resolved"]["context_files"] == []
    assert untouched["overrides"] == {}
    profile = client.post("/api/projects/context-depth", json=info).json()
    assert profile["scope_max"] == 2 and profile["automatic"] is False and profile["manual_count"] == 0
    assert inherit(context_depth=1).status_code == 400
    options = inherit(context_files=None)
    assert options.status_code == 200
    effective = options.json()
    assert effective["resolved"]["context_files"] is None
    assert effective["resolved"]["context_depth"] == 1
    assert effective["overrides"] == {"context_files": None}
    for wrong in (None, 3, -1, "1", 1.5, True):
        assert inherit(context_depth=wrong, context_files=None).status_code == 400
    bad = {**info, "overrides": {"context_depth": 3, "context_files":None}, "strict_single_variable":False}
    failed = client.post("/api/preflight", json=bad).json()
    assert not failed["ok"] and "上下文深度" in str(failed["errors"])
    assert client.post("/api/runs/start", json=bad).status_code == 400
    assert baseline.read_bytes() == original


def test_automatic_selection_stays_automatic_for_a_depth_only_comparison(client, dependency_project, tmp_path):
    selected = ["middle.py", "satellite.py"]
    info = stored_experiment(tmp_path/"automatic", dependency_project, "自动", files=selected)
    origin = tmp_path/"automatic/base/run.json"
    profile = client.post("/api/projects/context-depth", json=info).json()
    assert profile["automatic"] and profile["manual_count"] == 0
    result = client.post("/api/config/inherit", json={**info, "overrides":{"context_depth": 2}})
    assert result.status_code == 200, result.text[:200]
    preview = result.json()
    assert preview["resolved"]["context_files"] is None and preview["resolved"]["context_depth"] == 2
    assert preview["overrides"] == {"context_depth": 2}
    assert "context_files" not in preview["audit"]["changed_primary"]
    assert json.loads(origin.read_bytes())["context_files"] == selected
    (origin.parent/"context_selection.json").write_text('{"mode":"自动","files":[]}', encoding="utf8")
    assert client.post("/api/projects/context-depth", json=info).json()["automatic"] is False
    (origin.parent/"context_selection.json").write_text("{", encoding="utf8")
    assert client.post("/api/projects/context-depth", json=info).json()["manual_count"] == 2


def test_multi_target_depth_matches_merged_or_per_request_scope(client, dependency_project):
    def layers(**changes):
        p = {"project_dir":str(dependency_project), "focus_files":["entry.py", "middle.py"], **changes}
        rsp = client.post("/api/projects/context-depth", json=p)
        assert rsp.status_code == 200
        return rsp.json()["layer_counts"]
    assert layers() == [2]
    assert layers(model_mode="aup", aup_batch_mode="independent") == [2, 1]
    assert layers(model_mode="aup", aup_batch_mode="merged", aup_transport="attended_session") == [2]
    assert layers(model_mode="aup", aup_batch_mode="independent", aup_transport="attended_session") == [2, 1]
    assert layers(model_mode="aup", aup_batch_mode="independent",
                  focus_files=["entry.py", "middle.py", "satellite.py", "leaf.py"]) == []


@pytest.fixture
def depth_page(local_site, space):
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1240, "height": 900})
        page.set_default_timeout(4000)
        page.on("pageerror", lambda err: errors.append(err.name))
        allowed = {"/api/projects/scan", "/api/projects/context-depth", "/api/projects/resolve-requests",
                   "/api/v35/projects/analyze", "/api/v35/projects/targets", "/api/config/inherit",
                   "/api/prompt/preview", "/api/models/limits"}
        def local(route):
            url = route.request.url
            if url.startswith(local_site + "/") and (route.request.method == "GET"
                    or url[len(local_site):] in allowed):
                return route.continue_()
            return route.abort()
        page.context.route("**/*", local)
        try:
            yield page
            assert not errors, errors
        finally:
            browser.close()


def test_practice_one_shows_project_and_target_depth_and_clears_stale_choices(depth_page, local_site, dependency_project):
    page = depth_page
    page.goto(local_site + "/#/practice-1")
    page.get_by_label("项目目录（本机路径）").fill(str(dependency_project))
    page.get_by_role("button", name="扫描项目", exact=True).click()
    summary = page.get_by_test_id("depth-profile")
    select = page.get_by_label("上下文深度", exact=True)
    expect(summary).to_contain_text("项目最深 4 层", timeout=8000)
    expect(select.locator("option")).to_have_count(5)
    expect(select).to_have_value("1")
    select.select_option("4")
    page.get_by_text("entry.py", exact=True).first.click()
    expect(summary).to_contain_text("当前最多 2 层")
    expect(select.locator("option")).to_have_count(3)
    expect(select).to_have_value("1")
    select.select_option("2")
    expect(summary).to_contain_text("可附带 3 个文件")
    page.get_by_text("entry.py", exact=True).first.click()
    page.get_by_text("isolated.py", exact=True).first.click()
    expect(summary).to_contain_text("当前最多 0 层")
    expect(select.locator("option")).to_have_count(1)
    expect(select).to_have_value("0")
    page.get_by_test_id("scope-kind").select_option("function")
    page.get_by_test_id("scope-value").select_option("entry.py::entry")
    expect(summary).to_contain_text("当前最多 2 层")
    expect(summary).to_contain_text("未勾选附带依赖文件")
    expect(select).to_be_disabled()
    page.get_by_label("附带依赖文件", exact=True).check()
    expect(select).to_be_enabled()
    expect(select).to_have_value("1")
    summary.get_by_text("查看依赖路径", exact=True).click()
    expect(summary).to_contain_text("head.py")
    for width in (1240, 840, 390, 320):
        page.set_viewport_size({"width":width, "height":820})
        assert summary.evaluate("el => el.scrollWidth <= el.clientWidth + 1")


def test_offline_inheritance_cannot_bypass_depth_limit_when_model_snapshot_is_missing(client, dependency_project, tmp_path):
    root = tmp_path / "runs"
    info = stored_experiment(root, dependency_project, "自动", files=["middle.py", "satellite.py"])
    (root/"base/attempts/run-001-original/inputs/run.json").write_text("{}", encoding="utf-8")
    assert client.post("/api/config/inherit", json=info).status_code == 200
    bad = client.post("/api/config/inherit", json={**info, "overrides":{"context_depth": 99}})
    assert bad.status_code == 400 and "上下文深度" in bad.text


def test_old_depth_is_displayed_unchanged_until_explicitly_adjusted(depth_page, local_site, dependency_project, space):
    page = depth_page
    stored_experiment(space, dependency_project, "自动", depth=5, files=["middle.py", "satellite.py", "leaf.py"])
    page.goto(local_site + "/#/practice-3")
    page.get_by_label("基线实验", exact=True).select_option("base")
    row = page.locator('tr[data-field="context_depth"]')
    expect(row.get_by_test_id("baseline-value")).to_have_text("5")
    expect(row).to_contain_text("原值超出当前范围")
    compare = page.get_by_role("button", name="核对配置差异", exact=True)
    expect(compare).to_be_disabled()
    page.get_by_label("调整 上下文深度", exact=True).check()
    select = page.get_by_label("上下文深度的覆盖值", exact=True)
    expect(select.locator("option")).to_have_count(3)
    select.select_option("2")
    with page.expect_response("**/api/config/inherit") as revised:
        compare.click()
    assert revised.value.ok
    assert revised.value.request.post_data_json["overrides"] == {"context_depth": 2}
    expect(row.get_by_test_id("baseline-value")).to_have_text("5")
    assert json.loads((space / "base/run.json").read_bytes())["context_depth"] == 5


def test_practice_three_requires_opt_in_before_replacing_a_fixed_selection(depth_page, local_site, dependency_project, space):
    stored_experiment(space, dependency_project, depth=1)
    page = depth_page
    page.goto(local_site + "/#/practice-3")
    page.get_by_label("基线实验", exact=True).select_option("base")
    summary = page.get_by_test_id("depth-profile")
    check = page.get_by_label("调整 上下文深度", exact=True)
    expect(summary).to_contain_text("项目最深 4 层")
    expect(summary).to_contain_text("当前最多 2 层")
    expect(summary).to_contain_text("未附带依赖文件")
    expect(check).to_be_disabled()
    refresh = page.get_by_role("button", name="核对配置差异", exact=True)
    with page.expect_response("**/api/config/inherit") as original:
        refresh.click()
    assert original.value.request.post_data_json["overrides"] == {}
    summary.get_by_role("button", name="改为自动附带", exact=True).click()
    files = page.locator('tr[data-field="context_files"] td:first-child input')
    expect(files).to_be_checked()
    expect(check).to_be_enabled()
    check.check()
    select = page.get_by_label("上下文深度的覆盖值", exact=True)
    expect(select.locator("option")).to_have_count(3)
    expect(select).to_have_value("1")
    select.select_option("2")
    expect(summary).to_contain_text("可附带 3 个文件")
    with page.expect_response("**/api/config/inherit") as revised:
        refresh.click()
    assert revised.value.ok
    assert revised.value.request.post_data_json["overrides"] == {"context_files": None, "context_depth": 2}
    files.click()  # The optional row is immediately hidden once deselected.
    expect(files).to_have_count(0)
    expect(summary).to_contain_text("未附带依赖文件")
    expect(check).not_to_be_checked()
    expect(check).to_be_disabled()
    with page.expect_response("**/api/config/inherit") as reverted:
        refresh.click()
    assert reverted.value.request.post_data_json["overrides"] == {}
    for width in (1240, 840, 390, 320):
        page.set_viewport_size({"width":width, "height":820})
        assert summary.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
