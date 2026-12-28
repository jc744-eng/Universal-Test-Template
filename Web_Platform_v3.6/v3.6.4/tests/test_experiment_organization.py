"""Workspace-local experiment organization, using disposable historical records only."""
import json
from pathlib import Path

import pytest

from backend import app as web, config


@pytest.fixture
def space(tmp_path, monkeypatch):
    root = tmp_path / "stores"
    root.mkdir()
    monkeypatch.setattr(config, "DEFAULT_RUNS_DIR", root)
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    return Path(config.create_workspace("演示空间")["workspace"]["path"])


def record(space, name, day, role="baseline", parent=""):
    directory = space / name
    directory.mkdir()
    data = dict(model="示例模型", runs_root=str(space), variant="实验配置", created_at=f"2026-09-{day:02d}T08:00:00",
                design_role=role, model_mode="api", temperature=0, generation_id=f"id-{name}")
    (directory / "run.json").write_text(json.dumps(data), encoding="utf-8")
    if parent:
        (directory / "baseline.json").write_text(json.dumps({"experiment": parent, "generation_id": f"id-{parent}"}))
    return directory


def listing(client, space, **filters):
    rsp = client.get("/api/runs", params={"runs_dir": str(space), **filters})
    assert rsp.status_code == 200, rsp.text
    return {item["name"]: item for item in rsp.json()["experiments"]}


def edit(client, space, items, changes, **kwargs):
    headers = kwargs.pop("headers", {"Origin": str(client.base_url).rstrip("/")})
    return client.post("/api/runs/organize", headers=headers, json={
        "runs_dir": str(space), "items": [{"name": item["name"], "version": item["organization"]["version"]}
                                           for item in items], "changes": changes}, **kwargs)


def test_old_experiment_can_be_named_grouped_and_found_without_changing_evidence(client, space):
    record(space, "contrast", 5, "comparison", "base")
    base = record(space, "base", 1)
    original = (base / "run.json").read_bytes()
    old = listing(client, space)
    assert old["base"]["organization"]["number"] == 1
    assert old["contrast"]["organization"]["source_number"] == 1
    res = edit(client, space, [old["base"]], {"title": "初次运行", "group": "温度研究", "note": "保留零温度"})
    assert res.status_code == 200, res.text
    item = listing(client, space, q="初次运行")["base"]
    assert item["variant"] == "实验配置" and item["role_category"] == "baseline"
    assert item["organization"]["group"] == "温度研究"
    assert item["organization"]["note"] == "保留零温度"
    assert item["organization"]["title"] == "初次运行"
    assert item["organization"]["number"] == 1
    assert (base / "run.json").read_bytes() == original
    assert (space / "contrast" / "baseline.json").is_file()


def test_new_followups_inherit_group_but_remain_individually_editable(client, space):
    record(space, "base", 3)
    base = listing(client, space)["base"]
    assert edit(client, space, [base], {"group": "第一组", "note": "仅基线"}).status_code == 200
    record(space, "revision", 5, "revision", "base")
    record(space, "contrast", 4, "comparison", "base")
    items = listing(client, space)
    observed = items["revision"]["organization"]
    assert observed["number"] == 3 and observed["source_number"] == 1
    assert observed["group"] == "第一组" and observed["note"] == ""
    assert edit(client, space, [items["revision"]], {"group": ""}).status_code == 200
    assert edit(client, space, [items["revision"], items["contrast"]], {"group": "旧编辑"}).status_code == 409
    updated = listing(client, space)
    assert updated["revision"]["organization"]["group"] == ""
    assert updated["contrast"]["organization"]["group"] == "第一组"
    assert edit(client, space, [updated["revision"], updated["contrast"]], {"group": "第二组"}).status_code == 200
    record(space, "earlier-import", 1)
    final = listing(client, space)
    assert final["earlier-import"]["organization"]["number"] == 4
    assert final["base"]["organization"]["group"] == "第一组"
    assert final["revision"]["organization"]["group"] == "第二组"
    assert final["contrast"]["organization"]["group"] == "第二组"
    assert final["revision"]["organization"]["number"] == 3


def test_practice_forms_keep_organization_outside_model_and_audit(client, space, project_copy, mock_model):
    """The isolated HTTP fixture returns fixed test text. No model or AUP session."""
    from test_backend_v31 import FAIL_TEST, _run_basic, base_payload, reply_text, wait_job
    name, _, _ = _run_basic(client, mock_model, project_copy, space, content=FAIL_TEST, organization={
        "group": "首轮研究", "title": "初始测试", "note": "工作台私有备注"})
    item = listing(client, space)[name]
    assert item["organization"]["title"] == "初始测试"
    assert item["organization"]["group"] == "首轮研究"
    assert "工作台私有备注" not in (space / name / "run.json").read_text(encoding="utf-8")
    feedback = client.get(f"/api/runs/{name}/feedback", params={"runs_dir": str(space)}).json()
    for role, endpoint, payload in [
        ("revision", f"/api/runs/{name}/revise",
         dict(runs_dir=str(space), revision_goal="改进边界", draft_only=True, defect_limit=0,
              api_key="demo-placeholder", source_attempt=feedback["attempt"], preview_sha256=feedback["preview_sha256"])),
        ("comparison", "/api/runs/start",
         base_payload(project_copy, mock_model, space, variant="P3-Opt", design_role="comparison",
                      baseline_run=name, overrides={"guidance": "改变指导"}, strict_single_variable=True,
                      expected_variable="guidance"))]:
        mock_model.push({"stream": True, "content": reply_text()})
        response = client.post(endpoint, json={**payload, "organization": {"title": "独立标题-" + role}})
        assert response.status_code == 200, response.text[:280]
        job = wait_job(client, response.json()["id"])
        assert job["status"] == "succeeded", job.get("error")
        child = job["result"]["experiment"]
        saved = listing(client, space)[child]
        assert saved["role_category"] == role
        assert saved["organization"]["source_number"] == 1
        assert saved["organization"]["group"] == "首轮研究"
        assert saved["organization"]["title"] == "独立标题-" + role
        assert saved["organization"]["note"] == ""
        detail = client.get(f"/api/runs/{child}", params={"runs_dir": str(space)}).json()
        if role == "comparison":
            assert detail["config"]["inheritance"]["single_variable_audit"]["changed_primary"] == ["guidance"]
    for field in ("首轮研究", "工作台私有备注", "独立标题-"):
        assert field not in json.dumps(mock_model.requests, ensure_ascii=False)


def test_existing_compare_exports_keep_design_and_omit_private_notes(client, space):
    import csv
    import io
    record(space, "old", 1)
    record(space, "new", 2, "comparison", "old")
    initial = listing(client, space)
    assert edit(client, space, [initial["new"]], {"title": "=1+1", "group": "第一组", "note": "仅供个人"}).is_success
    params = {"runs_dir": str(space), "experiments": "new"}
    for fmt in ("json", "csv", "md"):
        response = client.get("/api/compare", params={**params, "format": fmt})
        assert response.is_success, response.text[:250]
        text = response.content.decode("utf-8-sig")
        assert "第一组" in text and "仅供个人" not in text and "实验配置" in text
        if fmt == "csv":
            row, = list(csv.DictReader(io.StringIO(text)))
            assert row["experiment_number"] == "002" and row["source_number"] == "001"
            assert row["experiment_title"] == "'=1+1" and row["experiment_group"] == "第一组"
        elif fmt == "json":
            row = response.json()["experiments"][0]
            assert row["organization"]["title"] == "=1+1"
            assert row["organization"]["source_number"] == 1
            assert "note" not in row["organization"]
        else:
            assert "实验分组" in text and "来源编号" in text and "002" in text


def test_historical_numbers_are_not_reused_after_deletion(client, space):
    record(space, "first", 1)
    record(space, "second", 2)
    assert listing(client, space)["second"]["organization"]["number"] == 2
    response = client.delete("/api/runs/first", params={"runs_dir": str(space)})
    assert response.is_success, response.text
    assert listing(client, space)["second"]["organization"]["number"] == 2
    record(space, "third", 3)
    assert listing(client, space)["third"]["organization"]["number"] == 3


def test_cross_space_and_recycle_guard(client, space):
    other = Path(config.create_workspace("另一空间")["workspace"]["path"])
    for root in (space, other):
        record(root, "same", 1)
    same = listing(client, space)["same"]
    assert edit(client, other, [same], {"title": "跨空间误改"}).status_code == 409
    assert edit(client, space, [same], {"title": "我的试验", "group": "A"}).is_success
    assert listing(client, other)["same"]["organization"]["title"] == ""
    config.set_workspace_archived(str(space), space.name, True)
    assert edit(client, space, [same], {"group": "B"}).status_code == 400
    config.set_workspace_archived(str(space), space.name, False)
    after = listing(client, space)["same"]["organization"]
    assert (after["title"], after["group"], after["number"]) == ("我的试验", "A", 1)


def test_invalid_title_rejected_before_start_validation(client, space, project_copy, monkeypatch):
    def unexpected_validation(*args, **kwargs):
        pytest.fail("invalid title must be rejected before checking a provider or authorizing a job")
    monkeypatch.setattr(web.bridge, "validate_start_payload", unexpected_validation)
    response = client.post("/api/runs/start", json={
        "project_dir": str(project_copy), "runs_dir": str(space), "organization": {"title": "a" * 81},
    })
    assert response.status_code == 400 and "实验名称" in response.text
    assert not list(space.glob("*/run.json")) and not (space / ".utt-experiments.json").exists()


def test_invalid_label_or_invalid_index_leaves_original_records_readable(client, space):
    record(space, "example", 1)
    item = listing(client, space)["example"]
    for change in ({"title": "a"*81}, {"note": "x"*601}, {"group": "bad\nname"},
                   {"group": ["A"]}, {"role": "revision"}, {"variant": "changed"}):
        assert edit(client, space, [item], change).status_code == 400
    for origin in ("https://elsewhere.invalid", ""):
        response = edit(client, space, [item], {"title": "误改"}, headers={"Origin":origin})
        assert response.status_code == 403
    index = space / ".utt-experiments.json"
    index.write_text("{broken", encoding="utf8")
    rsp = client.get("/api/runs", params={"runs_dir":str(space)})
    assert rsp.is_success and rsp.json()["organization_error"] and rsp.json()["count"] == 1
    assert edit(client, space, [item], {"title": "误改"}).status_code == 400
    assert index.read_text(encoding="utf8") == "{broken"
    assert (space / "example" / "run.json").is_file()


def test_save_returns_exact_normalized_patch_and_revision_without_other_private_fields(client, space):
    record(space, "old", 1)
    record(space, "new", 2)
    before = listing(client, space)
    response = edit(client, space, [before["old"]], {"note": "not part of a later group edit"})
    assert response.is_success
    snapshot = listing(client, space)
    rows = [snapshot[name] for name in ("new", "old")]
    saved = edit(client, space, rows, {"group": "  研究组  "})
    assert saved.is_success
    after = listing(client, space)
    expected = {name: row["organization"]["version"] for name, row in after.items()}
    assert saved.json() == {"updated": 2, "changes": {"group": "研究组"}, "versions": expected}
    assert edit(client, space, rows, {"group": "旧页面"}).status_code == 409
    current = dict(snapshot["old"], organization={"version": saved.json()["versions"]["old"]})
    response = edit(client, space, [current], {"group": "未分组"})
    assert response.is_success and response.json()["changes"] == {"group": ""}
    result = listing(client, space)
    assert result["old"]["organization"]["group"] == ""
    assert result["new"]["organization"]["group"] == "研究组"
    assert result["old"]["organization"]["note"] == "not part of a later group edit"


@pytest.fixture
def deletion_race(space):
    target = record(space, "remove", 1)
    record(space, "keep", 2)
    ledger = space / "runs.jsonl"
    rows = [json.dumps({"path": k, "attempt": "run-0001"}).encode() + b"\n" for k in ["remove", "keep"]]
    ledger.write_bytes(b"".join(rows))
    return target, ledger, rows


def interrupt_deletion(monkeypatch, target, on_move):
    original = Path.rename
    count = []

    def intercept(path, to):
        if path == target and to.name == "project":
            count.append(1)
            on_move(len(count), to)
        return original(path, to)

    monkeypatch.setattr(Path, "rename", intercept)
    return count


def blocked_move(code=5):
    error = PermissionError("private detail should never appear on screen")
    error.winerror = code
    raise error


@pytest.mark.parametrize("code", [5, 32, 33])
def test_delete_transient_reader_preserves_numbers(client, deletion_race, monkeypatch, code):
    target, ledger, rows = deletion_race
    root = target.parent

    def hold(first, to):
        if first < 3:
            blocked_move(code)

    count = interrupt_deletion(monkeypatch, target, hold)
    res = client.delete("/api/runs/remove", params={"runs_dir": str(root)})
    assert res.status_code == 200 and len(count) == 3, res.text
    assert ledger.read_bytes() == rows[1] and not target.exists()
    assert listing(client, root)["keep"]["organization"]["number"] == 2
    assert not list((root / "derived").glob(".deleting-*"))
    assert json.loads((root / "derived/aggregation.json").read_bytes())["status"] == "invalidated"


@pytest.mark.parametrize("change", ["permanent", "other_error", "changed", "new_job", "ledger", "archived", "replacement"])
def test_delete_does_not_continue_with_changed_target(client, deletion_race, monkeypatch, change):
    target, ledger, rows = deletion_race
    root = target.parent
    data = (target / "run.json").read_bytes()

    def hold(n, to):
        if change == "permanent":
            blocked_move()
        if n == 1:
            if change == "other_error":
                blocked_move(123)
            elif change == "changed":
                (target / "run.json").write_bytes(data + b" ")
            elif change == "new_job":
                jobs = [{"runs_dir": str(root), "meta": {"experiment": target.name}}]
                monkeypatch.setattr(web.bridge.job_manager, "blocking_jobs", lambda: jobs)
            elif change == "ledger":
                ledger.write_bytes(b"".join(rows) + b"\n")
            elif change == "archived":
                config.set_workspace_archived(str(root), root.name, True)
            elif change == "replacement":
                target.rename(root / "saved")
                record(root, target.name, 1)
            blocked_move()

    count = interrupt_deletion(monkeypatch, target, hold)
    res = client.delete("/api/runs/remove", params={"runs_dir": str(root)})
    assert res.status_code == 400 and "private detail" not in res.text
    if change == "permanent":
        assert 1 < len(count) <= 30 and "占用" in res.text and "重新聚合" in res.text, res.text
    else:
        assert len(count) == 1
        expected = {"other_error": "移动权限", "changed": "实验或账本", "new_job": "正在运行",
                    "ledger": "实验或账本", "archived": "回收站", "replacement": "实验或账本"}
        assert expected[change] in res.json()["detail"], res.text
    assert (target / "run.json").read_bytes() == data + (b" " if change == "changed" else b"")
    assert (root / "keep/run.json").is_file()
    assert ledger.read_bytes() == b"".join(rows) + (b"\n" if change == "ledger" else b"")
    assert not list((root / "derived").glob(".deleting-*"))
    if change == "replacement":
        assert (root / "saved/run.json").read_bytes() == data


def test_delete_ledger_busy_restores_before_retry(client, deletion_race, monkeypatch):
    target, ledger, rows = deletion_race
    root = target.parent
    data = (target / "run.json").read_bytes()
    with monkeypatch.context() as changes:
        changes.setattr(web.bridge, "atomic_write_bytes", lambda path, body: blocked_move())
        res = client.delete("/api/runs/remove", params={"runs_dir": str(root)})
        assert res.status_code == 400 and "账本" in res.text and "重新聚合" in res.text
        assert "private detail" not in res.text
        assert (target / "run.json").read_bytes() == data
        assert ledger.read_bytes() == b"".join(rows)
        assert not list((root / "derived").glob(".deleting-*"))
    assert client.delete("/api/runs/remove", params={"runs_dir": str(root)}).status_code == 200
    assert not target.exists() and ledger.read_bytes() == rows[1]


def test_delete_completed_even_if_index_refresh_is_busy(client, deletion_race, monkeypatch):
    target, ledger, rows = deletion_race
    root = target.parent
    register = web.bridge.organization.register

    def busy(path):
        if not target.exists():
            blocked_move()
        return register(path)

    monkeypatch.setattr(web.bridge.organization, "register", busy)
    res = client.delete("/api/runs/remove", params={"runs_dir": str(root)})
    assert res.status_code == 200 and res.json()["deleted"] == "remove"
    assert not target.exists() and ledger.read_bytes() == rows[1]
    assert "索引" in res.json()["warning"]
    assert listing(client, root)["keep"]["organization"]["number"] == 2
    record(root, "new", 3)
    assert listing(client, root)["new"]["organization"]["number"] == 3


@pytest.fixture
def local_queue(tmp_path, monkeypatch):
    from backend.jobs import JobManager
    manager = JobManager(max_workers=1, jobs_file=tmp_path / "local.json", logs_dir=tmp_path / "logs")
    monkeypatch.setattr(web.bridge, "job_manager", manager)
    monkeypatch.setattr(web, "job_manager", manager)
    try:
        yield manager
    finally:
        manager._executor.shutdown(wait=True)


def test_delete_sampling_source_is_protected(client, deletion_race, local_queue):
    from threading import Event
    target, ledger, rows = deletion_race
    root = target.parent
    running, release = Event(), Event()

    def sample(log, stage):
        running.set()
        assert release.wait(15)
        return {}

    local_queue.submit("sampling", "sample", str(root), sample, meta={"source": target.name})
    try:
        assert running.wait(10)
        response = client.delete("/api/runs/remove", params={"runs_dir": str(root)})
        assert response.status_code == 400 and "正在运行" in response.text
        assert (target / "run.json").is_file() and ledger.read_bytes() == b"".join(rows)
        assert not (root / "derived/aggregation.json").exists()
    finally:
        release.set()


@pytest.mark.parametrize("request_kind", ["list", "detail", "metadata"])
def test_delete_rollback_hidden_from_readers(client, deletion_race, monkeypatch, request_kind):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event
    target, ledger, rows = deletion_race
    root = target.parent
    other = Path(config.create_workspace("独立空间")["workspace"]["path"])
    record(other, "separate", 1)
    item = listing(client, root)[target.name]
    inside, release, started = Event(), Event(), Event()

    def refuse(path, body):
        assert path == ledger and not target.exists()
        inside.set()
        assert release.wait(15)
        blocked_move()

    def observe():
        started.set()
        if request_kind == "list":
            return listing(client, root)[target.name]["organization"]["number"]
        if request_kind == "detail":
            response = client.get("/api/runs/remove", params={"runs_dir": str(root)})
            assert response.status_code == 200, response.text
            return response.json()["name"]
        return edit(client, root, [item], {"title": "保留标注"}).status_code

    monkeypatch.setattr(web.bridge, "atomic_write_bytes", refuse)
    with ThreadPoolExecutor(max_workers=3) as pool:
        deleting = pool.submit(web.bridge.delete_experiment, str(root), target.name)
        try:
            assert inside.wait(10)
            pending = pool.submit(observe)
            assert started.wait(5)
            assert set(pool.submit(listing, client, other).result(timeout=5)) == {"separate"}
            assert not wait([pending], timeout=0.2).done
        finally:
            release.set()
        with pytest.raises(ValueError, match="账本"):
            deleting.result(timeout=10)
        assert pending.result(timeout=10) == {"list": 1, "detail": "remove", "metadata": 200}[request_kind]
    assert ledger.read_bytes() == b"".join(rows)
    assert (target / "run.json").is_file()


@pytest.mark.parametrize("action", ["list", "save"])
def test_delete_waits_until_reader_or_review_writer_finishes(deletion_race, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event
    target, ledger, rows = deletion_race
    root = target.parent
    inside, release, started = Event(), Event(), Event()
    original_write = web.bridge.atomic_write_bytes
    original_read = web.bridge._safe_read_json
    example = target / "reviewed_tests/test.py"

    def pause():
        if not inside.is_set():
            inside.set()
            assert release.wait(15)

    def saving(path, content):
        if path == example:
            pause()
        return original_write(path, content)

    def reading(path, *args, **kwargs):
        if path == target / "run.json":
            pause()
        return original_read(path, *args, **kwargs)

    def erase():
        started.set()
        return web.bridge.delete_experiment(str(root), target.name)

    with ThreadPoolExecutor(max_workers=2) as pool:
        if action == "save":
            monkeypatch.setattr(web.bridge, "atomic_write_bytes", saving)
            files = [{"path": "test.py", "content": "pass", "expected_sha256": "absent"}]
            first = pool.submit(web.bridge.save_reviewed_tests, str(root), target.name, files)
        else:
            monkeypatch.setattr(web.bridge, "_safe_read_json", reading)
            first = pool.submit(web.bridge.list_experiments, str(root))
        try:
            assert inside.wait(10)
            second = pool.submit(erase)
            assert started.wait(5)
            assert not wait([second], timeout=0.3).done
        finally:
            release.set()
        result = first.result(timeout=10)
        if action == "save":
            assert result["saved"] == ["test.py"]
        else:
            assert {x["name"] for x in result["experiments"]} == {"remove", "keep"}
        assert second.result(timeout=10)["deleted"] == target.name
    assert not target.exists() and ledger.read_bytes() == rows[1]


def test_delete_wins_over_late_job_submission(deletion_race, monkeypatch, local_queue):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event
    target, ledger, rows = deletion_race
    root = target.parent
    inside, release, started, ran = Event(), Event(), Event(), Event()

    def pause(n, to):
        inside.set()
        assert release.wait(15)

    def submit():
        started.set()
        return local_queue.submit("sampling", "late", str(root), lambda log, stage: ran.set(),
                                  meta={"source": target.name})

    interrupt_deletion(monkeypatch, target, pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(web.bridge.delete_experiment, str(root), target.name)
        try:
            assert inside.wait(10)
            second = pool.submit(submit)
            assert started.wait(5)
            assert not wait([second], timeout=0.3).done
        finally:
            release.set()
        assert first.result(timeout=10)["deleted"] == target.name
        with pytest.raises(ValueError, match="源实验"):
            second.result(timeout=10)
    assert not ran.is_set() and not local_queue.list_jobs()
    assert ledger.read_bytes() == rows[1] and not target.exists()


def test_delete_external_folder_disappears_after_enumeration(client, deletion_race, monkeypatch):
    target, ledger, rows = deletion_race
    root = target.parent
    original = Path.iterdir
    moved = root.parent / "moved"
    def enumerate_then_move(folder):
        entries = list(original(folder))
        if folder == root and target in entries and not moved.exists():
            target.rename(moved)
        return iter(entries)

    monkeypatch.setattr(Path, "iterdir", enumerate_then_move)
    assert set(listing(client, root)) == {"keep"}
    assert moved.is_dir() and ledger.read_bytes() == b"".join(rows)
