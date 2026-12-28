"""Disposable project and workspace checks. No live data or inference."""
import json
import shutil
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import app as web, config, runner_bridge as bridge
from test_entries import local_site
from conftest import TEMPLATE


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    root = tmp_path / "test-stores"
    root.mkdir()
    monkeypatch.setattr(config, "DEFAULT_RUNS_DIR", root)
    monkeypatch.setattr(bridge, "DEFAULT_RUNS_DIR", root)
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    return root


def sample(root, name="example"):
    target = root / name
    target.mkdir()
    (target / "run.json").write_text(json.dumps(dict(runs_root=str(root), variant=name, model="demo",
                                                     model_mode="api", framework="Python / pytest")))
    return target


def test_owner_and_scan(client, project_copy, stores, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    url = "/api/projects/workspace"
    cfg = dict(name="第二轮")
    headers = {"Origin":str(client.base_url).rstrip("/")}
    assert client.post(url, json=cfg).status_code == 403
    assert client.post(url, json=cfg, headers={"Origin":"https://other.invalid"}).status_code == 403
    auto = config.project_runs_dir(str(project_copy), create=False)
    assert not auto.exists()
    res = client.post(url, json=cfg, headers=headers)
    assert res.status_code == 200, res.text
    space = res.json()["workspace"]
    assert space["title"] == "第二轮" and space["managed"] and not space["project_key"]
    path = Path(space["path"])
    assert path == stores / "第二轮"
    assert config.project_runs_dir(str(project_copy), str(path)) == path
    assert client.post(url, json=cfg, headers=headers).status_code == 400
    other = tmp_path/"other"/project_copy.name
    other.mkdir(parents=True)
    assert not (path/".utt-project").exists()
    config.check_workspace_project(str(project_copy), path, bind=True)
    with pytest.raises(ValueError):
        config.project_runs_dir(str(other), str(path))
    assert config.project_runs_dir(str(project_copy)) == auto
    with pytest.raises(ValueError):
        config.project_runs_dir(str(other), str(auto))
    assert config.project_runs_dir(str(project_copy), str(path)) == path
    assert len(config.discover_preset_runs_dirs()) == 2


def test_readable_names_keep_old_stores_and_reject_collisions(stores, project_copy):
    legacy = stores / ("space-" + "a"*32)
    legacy.mkdir()
    (legacy / ".utt-workspace").write_text(legacy.name, encoding="ascii")
    (legacy / ".utt-title").write_text("旧空间", encoding="utf-8")
    assert config.workspace_info(legacy)["managed"]
    config.check_workspace_project(str(project_copy), legacy, bind=True)
    title = "aup云端模型 01"
    root = stores / title
    assert config.create_workspace(title)["workspace"]["path"] == str(root)
    assert config.workspace_info(root)["managed"]
    assert config.project_runs_dir(str(project_copy), str(root)) == root
    config.set_workspace_archived(str(root), title, True)
    for blocked in ("旧空间", title.upper()):
        with pytest.raises(ValueError):
            config.create_workspace(blocked)
    assert config.set_workspace_archived(str(root), title, False)["workspace"]["path"] == str(root)
    occupied = stores / "已存在"
    occupied.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError):
        config.create_workspace(occupied.name)
    assert occupied.read_text(encoding="utf-8") == "keep"
    assert {p.name for p in stores.iterdir()} == {legacy.name, title, occupied.name}


@pytest.mark.parametrize("title", ["..", ".", "../x", r"..\x", "x/y", "a:b", "a*", "a?", "a|b",
                                   'a"b', "a<b", "a>b", "end.", "CON", "NUL.txt", "Com1.log",
                                   "LPT²", "derived", "revision-drafts", "__pycache__", ".utt-title"])
def test_invalid_space_names_make_no_directories(stores, title):
    with pytest.raises(ValueError):
        config.create_workspace(title)
    assert not list(stores.iterdir())


def test_recycle_guards(client, project_copy, stores, monkeypatch):
    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    url = "/api/projects/workspace/"
    headers = {"Origin":str(client.base_url).rstrip("/")}
    space = config.create_workspace("保留记录")["workspace"]
    root = Path(space["path"])
    config.check_workspace_project(str(project_copy), root, bind=True)
    original = sample(root)
    body = dict(title=space["title"], path=str(root), confirmed=True)
    def request(action, **changes):
        return client.post(url+action, json={**body, **changes}, headers=headers)
    assert client.post(url+"archive", json=body).status_code == 403
    assert request("archive", confirmed=False).status_code == 400
    assert request("archive", path=str(project_copy)).status_code == 400
    assert request("archive", title="其他").status_code == 400
    monkeypatch.setattr(web.job_manager, "_jobs", {"x":dict(status="running", runs_dir=str(root))})
    assert request("archive").status_code == 400
    monkeypatch.setattr(web.job_manager, "_jobs", {})
    assert request("archive").status_code == 200
    assert config.discover_preset_runs_dirs()[0]["placeholder"]
    assert request("trash").json()["items"][0]["count"] == 1
    with pytest.raises(ValueError):
        config.resolve_runs_dir(str(root))
    with pytest.raises(ValueError):
        config.project_runs_dir(str(project_copy),str(root))
    with pytest.raises(ValueError):
        config.project_runs_dir(str(project_copy),str(stores))
    assert request("restore").status_code == 200
    assert original.is_dir() and project_copy.is_dir()
    assert config.discover_preset_runs_dirs()[0]["path"] == str(root)
    assert config.project_runs_dir(str(project_copy),str(root)) == root


def test_system_trash_guards(client, stores, monkeypatch, tmp_path):
    """Use only an isolated runs root. The test suite must never touch the OS bin."""
    from backend import system_trash
    calls = []
    def unavailable(path):
        calls.append(path)
        raise OSError("recycle unavailable")

    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    monkeypatch.setattr(system_trash, "available", lambda: True)
    monkeypatch.setattr(system_trash, "move", unavailable)
    url = "/api/projects/workspace/"
    headers = {"Origin": str(client.base_url).rstrip("/")}
    space = config.create_workspace("归档验证")["workspace"]
    root = Path(space["path"])
    original = sample(root)
    body = dict(path=str(root), title=space["title"], confirmed=True)
    def post(action, **changes):
        return client.post(url + action, json={**body, **changes}, headers=headers)

    assert post("delete", count=1, archive_version="bad").status_code == 400
    assert post("archive").status_code == 200
    listing = post("trash").json()
    assert listing["system_trash"] is True
    item, = listing["items"]
    body.update(count=item["count"], archive_version=item["archive_version"])
    assert item["count"] == 1 and body["archive_version"]
    assert client.post(url + "delete", json=body).status_code == 403
    assert client.post(url + "delete", json=body, headers={"Origin":"https://other.invalid"}).status_code == 403
    for invalid in [dict(confirmed=False), dict(confirmed=1), dict(count=0), dict(count=True),
                    dict(title="其他"), dict(archive_version=""), dict(archive_version="old"),
                    dict(path=str(tmp_path)), dict(path=str(stores)), dict(path=str(original)),
                    dict(path=str(stores/"other"/".."/root.name))]:
        assert post("delete", **invalid).status_code == 400
    for status in ("queued", "running", "cancelling", "needs_attention"):
        monkeypatch.setattr(web.job_manager, "_jobs", {"x":dict(status=status, meta={"runs_dir":str(original)})})
        assert post("delete").status_code == 400
    monkeypatch.setattr(web.job_manager, "_jobs", {})
    assert not calls
    assert post("delete").status_code == 400
    assert calls == [root] and (original/"run.json").is_file()
    assert post("restore").status_code == 200
    assert post("delete").status_code == 400
    assert post("archive").status_code == 200
    assert post("delete").status_code == 400  # A new archive cannot reuse a stale confirmation.
    body.update(archive_version=post("trash").json()["items"][0]["archive_version"])
    sample(root, "new-record")
    assert post("delete").status_code == 400
    (root/".utt-archived").write_text("unrelated", encoding="utf-8")
    assert post("delete", count=2).status_code == 400
    assert calls == [root] and (original/"run.json").is_file()


def test_missing_space_is_not_recreated_by_a_stale_tab(stores):
    # The OS has moved the folder. A stale request must not occupy its restore location.
    for name in ("已移走的实验空间", "space-" + "a"*32, "sample-" + "a"*20, "project-" + "b"*24):
        path = stores / name
        for request in (path, path / "derived"):
            with pytest.raises(ValueError, match="空间"):
                config.resolve_runs_dir(str(request))
        assert not path.exists()


def test_delete_guards(project_copy, monkeypatch):
    root = config.project_runs_dir(str(project_copy))
    target = sample(root)
    jobs = {"test":dict(id="test", status="running", runs_dir=str(root), meta={"experiment":target.name})}
    monkeypatch.setattr(bridge.job_manager, "_jobs", jobs)
    with pytest.raises(ValueError):
        bridge.delete_experiment(str(root), target.name)
    assert target.exists()
    jobs.clear()
    with pytest.raises(ValueError):
        bridge.delete_experiment(str(root),"..")
    assert target.exists()


def test_job_destination(client, mock_model, project_copy, monkeypatch, tmp_path):
    from test_backend_v31 import base_payload
    custom = config.create_workspace("自定义复测")["workspace"]["path"]
    monkeypatch.setattr(web.job_manager, "submit", lambda **job: {"runs_dir": job["runs_dir"], "dedupe":job["dedupe_key"]})
    payload = base_payload(project_copy, mock_model, custom)
    assert client.post("/api/runs/start",json={**payload, "runs_dir":""}).status_code == 400
    assert len(config.discover_preset_runs_dirs()) == 1
    assert client.post("/api/preflight",json=payload).json()["ok"]
    assert client.post("/api/runs/start",json={**payload, "project_dir":""}).status_code == 400
    assert not config.workspace_info(Path(custom))["project_key"]
    response = client.post("/api/runs/start",json=base_payload(project_copy, mock_model, custom))
    assert response.status_code == 200, response.text[:300]
    assert response.json()["runs_dir"] == custom
    assert config.workspace_info(Path(custom))["project_key"]
    other = shutil.copytree(project_copy, tmp_path/"second"/project_copy.name)
    bad = base_payload(other, mock_model, custom)
    assert not client.post("/api/preflight",json=bad).json()["ok"]
    assert client.post("/api/runs/start",json=bad).status_code == 400
    second = config.create_workspace("另一组")["workspace"]["path"]
    next_job = client.post("/api/runs/start",json=base_payload(project_copy, mock_model, second))
    assert next_job.json()["runs_dir"] == second
    assert response.json()["dedupe"] != next_job.json()["dedupe"]
    assert not mock_model.requests


def test_workspace_browser(local_site, project_copy, stores, tmp_path, monkeypatch):
    first = config.project_runs_dir(str(project_copy))
    original = sample(first)
    other = shutil.copytree(project_copy, tmp_path/"another")
    second = config.project_runs_dir(str(other), create=False)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1160,height=830))
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror",lambda e:errors.append(str(e)))
            # Cold start on slow CPUs can finish navigation before the workspace loads.
            page.set_default_navigation_timeout(30000)
            page.goto(local_site+"/#/experiments",wait_until="domcontentloaded")
            chooser = page.locator("#workspace")
            expect(chooser).to_have_value(str(first), timeout=30000)
            row = page.locator(".experiment-table tbody tr").first
            expect(row).to_contain_text("example", timeout=30000)
            page.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"spaces-list.png"),animations="disabled")
            page.once("dialog",lambda d:d.dismiss())
            row.get_by_text("删除",exact=True).click()
            assert original.exists()
            page.get_by_role("button",name="＋ 新建实验",exact=True).click()
            path = page.locator("#new-project-dir")
            path.fill(str(other))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            expect(page.get_by_text("重新扫描",exact=True)).to_be_visible()
            expect(chooser).to_have_value(str(first))
            expect(page.locator("main #run-space")).to_have_count(0)
            expect(page.locator("main").get_by_text("保存到实验空间")).to_have_count(0)
            expect(page.locator("main").get_by_role("button",name="＋ 新建空间")).to_have_count(0)
            expect(page.get_by_role("alert").filter(has_text="已绑定其他项目")).to_be_visible()
            page.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"space-switch.png"),animations="disabled")
            expect(page.get_by_test_id("submit-btn")).to_be_disabled()
            expect(path).to_have_value(str(other))
            page.get_by_text("实验与报告",exact=True).click()
            expect(row).to_contain_text("example")
            assert not second.exists()
            page.get_by_text("实践 1 · 基线测试",exact=True).click()
            expect(path).to_have_value(str(other))
            expect(chooser).to_have_value(str(first))
            page.locator("aside").get_by_role("button",name="新建实验空间",exact=True).click()
            page.locator("#space-name").fill("独立复测")
            expect(page.locator("#space-path")).to_have_count(0)
            expect(page.get_by_role("dialog").locator("input")).to_have_count(1)
            page.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"space-name.png"),animations="disabled")
            page.get_by_text("创建并切换",exact=True).click()
            expect(page.locator(".space-label")).to_contain_text("独立复测")
            expect(path).to_have_value(str(other))
            expect(page.get_by_text("重新扫描",exact=True)).to_be_visible()
            custom = Path(chooser.input_value())
            assert custom == stores / "独立复测" and custom != first
            expect(page.locator("#run-space")).to_have_count(0)
            expect(page.get_by_role("alert").filter(has_text="已绑定其他项目")).to_have_count(0)
            assert not (custom/".utt-project").exists() and not second.exists()
            config.check_workspace_project(str(other),custom,bind=True)
            assert config.project_runs_dir(str(other),str(custom)) == custom
            assert original.exists()
            new_item = sample(custom)
            page.get_by_text("实验与报告",exact=True).click()
            expect(row).to_contain_text("example")
            page.once("dialog",lambda d:d.accept())
            row.get_by_text("删除",exact=True).click()
            expect(row).to_have_count(0)
            assert not new_item.exists() and original.exists()
            page.reload(wait_until="domcontentloaded")
            expect(chooser).to_have_value(str(custom), timeout=30000)
            # Hold the post-archive list refresh. The chooser changes before the
            # operation finishes, which previously exposed a button that ignored clicks.
            import threading
            asked = threading.Event()
            release = threading.Event()
            normal_list = bridge.list_experiments
            def delayed_list(directory, *args, **kwargs):
                if directory == str(first) and (custom/".utt-archived").exists():
                    asked.set()
                    assert release.wait(12)
                return normal_list(directory, *args, **kwargs)
            monkeypatch.setattr(bridge, "list_experiments", delayed_list)
            trash = page.get_by_role("button", name="回收站", exact=True)
            page.once("dialog",lambda d:d.accept())
            try:
                page.get_by_role("button",name="删除空间",exact=True).click()
                expect(chooser).to_have_value(str(first))
                assert asked.wait(3)
                expect(trash).to_be_disabled(timeout=1500)
                expect(page.get_by_role("button",name="新建实验空间",exact=True)).to_be_disabled()
                expect(chooser).to_be_disabled()
            finally:
                release.set()
            expect(trash).to_be_enabled()
            trash.click()
            expect(page.get_by_role("dialog")).to_contain_text("独立复测")
            row_actions = page.get_by_role("dialog").locator(".trash-row").get_by_role("button")
            expect(row_actions).to_have_text(["删除", "恢复"])
            if row_actions.first.is_enabled():
                page.once("dialog", lambda d: d.dismiss())
                row_actions.first.click()
                assert (custom/".utt-archived").exists()
            page.get_by_role("button",name="恢复",exact=True).click()
            expect(page.get_by_role("dialog")).to_contain_text("回收站为空")
            page.keyboard.press("Escape")
            expect(chooser.locator("option")).to_have_count(2)
            chooser.select_option(str(first))
            expect(row).to_contain_text("example")
            row.get_by_text("查看",exact=True).click()
            page.get_by_role("button",name="更多",exact=True).click()
            page.once("dialog",lambda d:d.dismiss())
            page.get_by_role("button",name="删除实验",exact=True).click()
            assert original.exists()
            assert not errors, errors
        finally:
            browser.close()


def test_blank_workspace_browser(local_site, project_copy, stores):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(7000)
            page.set_default_navigation_timeout(30000)
            page.goto(local_site+"/#/practice-1",wait_until="domcontentloaded")
            expect(page.get_by_text("请先在侧栏新建或恢复实验空间。", exact=True)).to_be_visible(timeout=30000)
            expect(page.get_by_test_id("submit-btn")).to_be_disabled()
            page.locator("#new-project-dir").fill(str(project_copy))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            expect(page.get_by_text("重新扫描",exact=True)).to_be_visible()
            assert not list(stores.iterdir())
            page.get_by_role("button",name="新建实验空间",exact=True).click()
            expect(page.get_by_role("dialog")).to_contain_text("文件夹名")
            page.locator("#space-name").fill("a/b")
            page.get_by_text("创建并切换",exact=True).click()
            expect(page.get_by_role("dialog").get_by_role("alert")).to_contain_text("文件夹名")
            assert not list(stores.iterdir())
            page.locator("#space-name").fill("首轮")
            expect(page.get_by_role("dialog").get_by_role("alert")).to_have_count(0)
            page.locator("#space-name").press("Enter")
            expect(page.locator(".space-label")).to_contain_text("首轮")
            expect(page.locator("#new-project-dir")).to_have_value(str(project_copy))
            expect(page.get_by_text("重新扫描",exact=True)).to_be_visible()
            assert len(list(stores.iterdir())) == 1
            assert not config.discover_preset_runs_dirs()[0]["project_key"]
        finally:
            browser.close()


@pytest.mark.parametrize("env_case", ["not_ready", "disconnected", "missing_spaces"])
def test_new_run_waits_for_first_environment(local_site, stores, monkeypatch, env_case):
    """The empty initial state must not imply a local, writable experiment space."""
    import threading
    normal = bridge.get_environment_info
    waiting, release = threading.Event(), threading.Event()
    requested = []

    def blocked():
        waiting.set()
        if env_case == "not_ready":
            assert release.wait(40)
        info = normal()
        if env_case == "missing_spaces":
            info.pop("preset_runs_dirs", None)
        return info

    monkeypatch.setattr(bridge, "get_environment_info", blocked)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(12000)

            def intercept(route):
                request = route.request
                if not request.url.startswith(local_site + "/"):
                    return route.abort()
                if request.method != "GET":
                    requested.append(request.url.split("?", 1)[0][len(local_site):])
                    return route.fulfill(status=409, json={"detail": "unexpected write"})
                if env_case == "disconnected" and request.url == local_site + "/api/env":
                    return route.fulfill(status=503, json={"detail": "offline"})
                return route.continue_()

            page.context.route("**/*", intercept)
            page.goto(local_site+"/#/practice-1", wait_until="domcontentloaded", timeout=30000)
            submit = page.get_by_test_id("submit-btn")
            expect(submit).to_be_visible(timeout=30000)
            if env_case == "disconnected":
                expect(page.get_by_role("button", name="重新连接", exact=True)).to_be_visible()
            elif env_case == "missing_spaces":
                expect(page.get_by_text("本地可信模式", exact=True)).to_be_visible()
            else:
                # Keep the Playwright event loop responsive until the GET
                # reaches the server, even under emulated Linux.
                for _ in range(200):
                    if waiting.is_set():
                        break
                    page.wait_for_timeout(25)
                assert waiting.is_set()
            if submit.is_enabled():
                submit.click()
            assert not requested, requested
            expect(submit).to_be_disabled(timeout=3000)
            if env_case != "missing_spaces":
                expect(page.get_by_text("本地可信模式", exact=True)).to_have_count(0)
            assert not list(stores.iterdir())
            release.set()
            monkeypatch.setattr(bridge, "get_environment_info", normal)
            if env_case == "disconnected":
                page.context.unroute("**/*", intercept)
                page.get_by_role("button", name="重新连接", exact=True).click()
            elif env_case == "missing_spaces":
                page.get_by_role("button", name="刷新数据", exact=True).click()
            expect(page.get_by_text("请先在侧栏新建或恢复实验空间。", exact=True)).to_be_visible(timeout=30000)
            expect(submit).to_be_disabled()
            assert not list(stores.iterdir())
        finally:
            release.set()
            browser.close()


@pytest.mark.parametrize("failure", ["offline", "invalid_mode"])
def test_refresh_failure_pauses_submission(local_site, stores, failure):
    """Never submit with the previously confirmed mode after a failed refresh."""
    space = config.create_workspace("可恢复")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(12000)
            requested = []
            failed = False

            def intercept(route):
                req = route.request
                if not req.url.startswith(local_site + "/"):
                    return route.abort()
                if req.method != "GET":
                    requested.append(req.url.split("?", 1)[0][len(local_site):])
                    return route.fulfill(status=409, json={"detail": "unexpected write"})
                if failed and req.url == local_site + "/api/env":
                    if failure == "offline":
                        return route.fulfill(status=503, json={"detail": "offline"})
                    return route.fulfill(status=200, json={"server_mode": "false"})
                return route.continue_()

            page.context.route("**/*", intercept)
            page.goto(local_site + "/#/practice-1", wait_until="domcontentloaded", timeout=30000)
            submit = page.get_by_test_id("submit-btn")
            expect(submit).to_be_enabled(timeout=30000)
            project = page.locator("#new-project-dir")
            project.fill("keep-this-local-input")
            failed = True
            page.get_by_role("button", name="刷新数据", exact=True).click()
            retry = page.get_by_role("button", name="重新连接", exact=True)
            expect(retry).to_be_visible()
            if submit.is_enabled():
                submit.click()
            assert not requested, requested
            expect(submit).to_be_disabled()
            expect(page.get_by_text("本地可信模式", exact=True)).to_have_count(0)
            failed = False
            retry.click()
            expect(retry).not_to_be_visible()
            expect(submit).to_be_enabled()
            expect(project).to_have_value("keep-this-local-input")
            expect(page.locator("#workspace")).to_have_value(str(space["workspace"]["path"]))
            assert not requested
        finally:
            browser.close()


@pytest.mark.parametrize("current,match,foreign", [
    ("/runs/Trial", "/runs/Trial/", "/runs/trial"),
    (r"/runs/a\b", r"/runs/a\b", "/runs/a/b"),
    (r"C:\runs\Trial", "c:/RUNS/trial/", "C:/other/trial"),
    (r"\\desk\share\Lab", r"\\desk\SHARE\lab", r"\\desk\other\lab"),
])
def test_job_scope_preserves_workspace_identity(local_site, current, match, foreign):
    """Only verified destinations belong in the current queue, even for identical names."""
    from urllib.parse import parse_qs, urlsplit
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(10000)
            tasks = [
                dict(id="own", title="own", result={"runs_dir": match, "experiment": "same"}),
                dict(id="elsewhere", title="elsewhere", runs_dir=foreign),
                dict(id="unknown", title="unknown", meta={"experiment": "same"}),
                dict(id="conflict", title="conflict", runs_dir=current, meta={"runs_dir": foreign, "experiment": "same"}),
                dict(id="removed", title="removed", runs_dir="/archived", result={"experiment": "same"}),
            ]
            for task in tasks:
                task.update(status="succeeded", kind="run", logs=[])
            presets = [dict(label="A", path=current), dict(label="B", path=foreign)]
            seen = []

            def intercept(route):
                url = route.request.url
                if not url.startswith(local_site + "/") or route.request.method != "GET":
                    return route.abort()
                path = urlsplit(url).path
                if path == "/api/env":
                    return route.fulfill(json={"server_mode": False, "preset_runs_dirs": presets})
                if path == "/api/jobs":
                    return route.fulfill(json={"jobs": tasks})
                if path.startswith("/api/jobs/"):
                    return route.fulfill(json=next(t for t in tasks if t["id"] == path.split("/")[-1]))
                if path.startswith("/api/runs"):
                    directory = parse_qs(urlsplit(url).query).get("runs_dir", [""])[0]
                    if path == "/api/runs":
                        return route.fulfill(json={"experiments": [{"name": "same"}], "runs_dir": directory})
                    seen.append(directory)
                    return route.fulfill(status=404, json={"detail": "no details"})
                if path.startswith("/api/"):
                    return route.fulfill(json={})
                return route.continue_()

            page.context.route("**/*", intercept)
            page.goto(local_site + "/#/jobs", wait_until="networkidle", timeout=30000)
            rows = page.locator("main tbody tr strong")
            expect(rows.first).to_have_text("own", timeout=30000)
            assert rows.all_text_contents() == ["own"]
            scope = page.locator('main select:has(option[value="project"])')
            scope.select_option("all")
            expect(rows).to_have_text(["own", "elsewhere", "unknown", "conflict", "removed"])
            page.locator("main tbody tr").nth(2).click()
            expect(page.get_by_role("heading", name="unknown", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="查看关联实验 same")).to_have_count(0)
            page.locator("main tbody tr").nth(3).click()
            expect(page.get_by_role("heading", name="conflict", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="查看关联实验 same")).to_have_count(0)
            page.locator("main tbody tr").nth(4).click()
            page.get_by_role("button", name="查看实验 same").click()
            expect(page.get_by_text("找不到唯一的关联空间。", exact=False)).to_be_visible()
            assert not seen
            page.locator("#workspace").select_option(foreign)
            scope.select_option("project")
            expect(rows).to_have_text(["elsewhere"])
            scope.select_option("all")
            page.locator("main tbody tr").first.click()
            with page.expect_response("**/api/runs/same?*", timeout=30000):
                page.get_by_role("button", name="查看实验 same").click()
            expect(page.locator("#workspace")).to_have_value(current)
            assert seen == [current]
        finally:
            browser.close()
