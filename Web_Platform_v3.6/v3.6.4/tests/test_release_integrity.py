"""Release audit regressions. Only synthetic projects, disposable jobs and loopback inference."""
import json
import hashlib
import pytest

from backend import runner_bridge as bridge, jobs
from test_backend_v31 import FAIL_TEST, GOOD_TEST, _run_basic, wait_job, reply_text, base_payload


def snapshot(folder):
    return {str(path.relative_to(folder)):hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob('*') if path.is_file()}


def test_review_identity_uses_selected_execution():
    summary = {"test_version": "reviewed", "executed_sha256": {"a.py": "a"*64},
               "executed_versions": {"a.py": "original"}, "revised_files": []}
    count = bridge.runner.executed_modified_count
    assert count(summary) == 0
    assert count({**summary, "revised_files": ["a.py"]}) is None
    assert count({**summary, "executed_versions": {"b.py": "original"}}) is None
    assert count({**summary, "executed_versions": {}}) is None
    assert count({"test_version": "reviewed"}) is None
    summary.update(executed_versions={"a.py": "reviewed"}, revised_files=["a.py"])
    assert count(summary) == 1
    assert count({**summary, "test_version": "original"}) is None
    assert count({**summary, "executed_sha256": {}}) is None
    assert count({**summary, "revised_files": [None]}) is None
    assert count({**summary, "executed_versions": {"a.py": []}}) is None


def test_review_snapshot_rejects_stale_execution(client, project_copy, mock_model, tmp_path):
    root = tmp_path / "runs"
    name, first, _ = _run_basic(client, mock_model, project_copy, root)
    path = f"/api/runs/{name}"
    params = {"runs_dir": str(root)}
    def detail(**query):
        return client.get(path, params={**params, **query}).json()
    old = detail()
    assert old["executed_modified_file_count"] == 0
    before = old["test_snapshots"]
    req = {**params, "test_version": "reviewed", "defect_limit": 0}
    def edit(content):
        row = {"path": "tests/test_generated.py", "content": content}
        assert client.put(path + "/tests", json={**params, "files": [row]}).status_code == 200
    edit(GOOD_TEST + "\n# independent change\n")
    new = detail()
    assert new["has_reviewed_diff"] and new["executed_modified_file_count"] == 0
    after = new["test_snapshots"]
    assert before["original"] == after["original"] and before["reviewed"] != after["reviewed"]
    on_disk = snapshot(root)
    stale = dict(req, expected_test_snapshot=before["reviewed"])
    resp = client.post(path + "/execute", json=stale)
    assert resp.status_code == 409 and "刷新" in resp.json()["detail"]
    with pytest.raises(ValueError, match="刷新"):
        bridge.execute_draft_experiment(str(root), name, stale, lambda *_: None, lambda *_: None)
    assert on_disk == snapshot(root)
    saved = client.post(path + "/execute", json=dict(req, expected_test_snapshot=after["reviewed"]))
    assert saved.status_code == 200 and wait_job(client, saved.json()["id"])["status"] == "succeeded"
    edit(GOOD_TEST)
    current = detail()
    assert not current["has_reviewed_diff"] and current["executed_modified_file_count"] == 1
    from backend import system_service
    assert system_service._metric_summary(current)["executed_modified_file_count"] == 1
    assert "相对原稿改动文件数　1" in system_service.export_experiment_detail(current, "markdown")[-1]
    assert "executed_modified_file_count,1" in system_service.export_experiment_detail(current, "csv")[-1]
    assert detail(attempt=first)["executed_modified_file_count"] == 0
    assert client.get("/api/runs", params=params).json()["experiments"][0]["executed_modified_file_count"] == 1
    compare = client.get("/api/compare", params=dict(params, experiments=name)).json()
    assert compare["experiments"][0]["executed_modified_file_count"] == 1
    tab = client.get("/api/compare", params=dict(params, experiments=name, format="csv"))
    import csv
    assert next(csv.DictReader(tab.text.lstrip('\ufeff').splitlines()))["executed_modified_file_count"] == "1"
    md = client.get("/api/compare", params=dict(params, experiments=name, format="md")).text
    assert "相对原稿改动文件数" in md
    # Older API clients can deliberately execute an untouched copy. The record
    # must distinguish that selection from a real change to the test files.
    fresh = client.post(path + "/execute", json=req)
    assert fresh.status_code == 200 and wait_job(client, fresh.json()["id"])["status"] == "succeeded"
    same = detail()
    assert same["executed_modified_file_count"] == 0 and same["execution_summary"]["test_version"] == "reviewed"


def test_review_changed_during_snapshot_never_executes(tmp_path, monkeypatch):
    runner = bridge.runner
    name = "test_copy.py"
    data = b"def test_copy(): pass\n"
    for folder in ("generated_tests", "reviewed_tests"):
        file = tmp_path / folder / name
        file.parent.mkdir()
        file.write_bytes(data)
    hashes = {name: hashlib.sha256(data).hexdigest()}
    seen = runner.test_input_fingerprint("reviewed", hashes, hashes)
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    (tmp_path / "reviewed_tests" / name).write_bytes(b"# replaced after the queue check\n")
    monkeypatch.setattr(runner, "java_generated_tests", lambda *_: pytest.fail("changed tests reached execution"))
    with pytest.raises(runner.ChangedTestInputs):
        runner._execute_attempt(tmp_path, attempt, "reviewed", {}, [name], (), expected_test_snapshot=seen)
    assert not (attempt / "execution_summary.json").exists()


def test_review_large_files_avoid_prefix_equality(tmp_path):
    name = "test_large.py"
    (tmp_path / "generated_files.json").write_text(json.dumps([name]), encoding="utf8")
    results = []
    for folder in ("generated_tests", "reviewed_tests"):
        target = tmp_path / folder / name
        target.parent.mkdir()
        target.write_text("#" * 150 + folder, encoding="utf8")
        hashes = {}
        item = bridge._read_test_files(target.parent, limit=10, digests=hashes)[0]
        assert item["preview_only"] and item["content_sha256"] is None
        assert hashes[name] == hashlib.sha256(target.read_bytes()).hexdigest()
        results.append(hashes)
    signatures, changed = bridge._test_snapshots(tmp_path, *results)
    assert changed and signatures["original"] != signatures["reviewed"]
    results[1][name] = results[0][name]
    results[1]["obsolete.py"] = "f" * 64
    assert bridge._test_snapshots(tmp_path, *results)[1] is False


def test_invalid_policy_does_not_escape_config_validation(client):
    payload = {"options": {"api_policy": {"currency": "CNY"}}}
    denied = client.post("/api/config/validate", json=payload)
    assert denied.status_code == 400 and "api_policy" in denied.json()["detail"]


def test_aggregate_after_archiving_returns_actionable_error(client, tmp_path, monkeypatch):
    from conftest import managed_runs
    from backend import config
    root = managed_runs(tmp_path, monkeypatch, "archivable")
    config.set_workspace_archived(str(root), "archivable", True)
    before = snapshot(root)
    denied = client.post("/api/aggregate", json={"runs_dir": str(root)})
    assert denied.status_code == 400 and "恢复" in denied.json()["detail"]
    assert before == snapshot(root)
    config.set_workspace_archived(str(root), "archivable", False)
    assert client.get("/api/aggregate", params={"runs_dir": str(root)}).status_code == 200


@pytest.mark.parametrize("layout", ["empty", "draft", "project", "file"])
def test_aggregate_no_execution_is_rejected_before_queue(client, tmp_path, monkeypatch, layout):
    from conftest import managed_runs
    from backend import app as web
    root = managed_runs(tmp_path, monkeypatch, "no-execution")
    if layout == "draft":
        (root / "case" / "attempts").mkdir(parents=True)
        (root / "case" / "run.json").write_text("{}", encoding="utf-8")
    elif layout == "project":
        (root / "case" / "project" / "attempts" / "run-001").mkdir(parents=True)
    elif layout == "file":
        (root / "case" / "attempts").mkdir(parents=True)
        (root / "case" / "attempts" / "run-001").touch()
    submitted = []
    def capture(**kwargs):
        submitted.append(kwargs["kind"])
        return {"id": "unexpected"}
    monkeypatch.setattr(web.job_manager, "submit", capture)
    before = snapshot(root)
    params = {"runs_dir": str(root)}
    denied = client.post("/api/aggregate", json=params)
    assert not submitted and denied.status_code == 400
    assert "执行记录" in denied.json()["detail"]
    assert client.get("/api/aggregate", params=params).json()["has_attempts"] is False
    assert snapshot(root) == before and not (root / "derived").exists()


def test_aggregate_no_history_never_promises_saved_results(client, tmp_path, monkeypatch):
    from conftest import managed_runs
    root = managed_runs(tmp_path, monkeypatch, "no-history")
    derived = root / "derived"
    derived.mkdir()
    marker = derived / "aggregation.json"
    marker.write_text('{"status":"failed"}', encoding="utf-8")
    before = snapshot(root)
    data = client.get("/api/aggregate", params={"runs_dir": str(root)}).json()
    assert data["stale"] and not data["results_csv_exists"]
    assert "历史报告已保留" not in data["warning"] and "执行记录" in data["warning"]
    with pytest.raises(ValueError, match="执行记录"):
        bridge.execute_aggregate(str(root), None, lambda _: None, lambda _: None)
    assert snapshot(root) == before


def test_aggregate_presence_is_scoped_and_independent_of_mutation(client, tmp_path, monkeypatch):
    from conftest import managed_runs
    from backend import config
    first = managed_runs(tmp_path, monkeypatch, "with-attempt")
    other = config.create_workspace("empty-second")["workspace"]["path"]
    nested = first / "revision-drafts" / "case" / "attempts" / "run-002"
    nested.mkdir(parents=True)
    (nested / "execution_summary.json").write_text("{}", encoding="utf-8")
    for path, expected in ((other, False), (first, True), (other, False)):
        data = client.get("/api/aggregate", params={"runs_dir": str(path)}).json()
        assert data["has_attempts"] is expected


def test_provider_mode_independent_of_runtime(client):
    rows = client.get("/api/models/providers").json()["providers"]
    assert [x["mode"] for x in rows] == ["local", "api", "aup"]
    assert rows[-1]["runtime_mode"] == bridge.aup_service.runtime_mode()


def test_cleanup_keeps_upload_during_job(client, project_copy, mock_model, tmp_path, monkeypatch):
    import io
    import threading
    import zipfile
    from pathlib import Path
    monkeypatch.setattr(bridge, "UPLOADS_DIR", tmp_path / "uploads")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for path in project_copy.rglob("*"):
            if path.is_file():
                z.write(path, "repo/" + path.relative_to(project_copy).as_posix())
    def upload():
        r = client.post("/api/projects/upload", files={"file": ("example.zip", archive.getvalue())})
        assert r.status_code == 200
        return Path(r.json()["upload_dir"])
    active, idle = upload(), upload()
    before = snapshot(active)
    entered, finish = threading.Event(), threading.Event()
    def prepare(*args, **kwargs):
        entered.set()
        assert finish.wait(15)
        assert snapshot(active) == before
        return {}
    monkeypatch.setattr(bridge, "execute_practice_1_or_3", prepare)
    start = client.post("/api/runs/start", json=base_payload(active, mock_model, tmp_path/"runs"))
    assert start.status_code == 200
    try:
        assert entered.wait(5)
        result = client.post("/api/uploads/cleanup").json()
        assert active.exists() and snapshot(active) == before and not idle.exists()
        assert result["removed"] == result["protected"] == 1
    finally:
        finish.set()
        done = wait_job(client, start.json()["id"])
    assert done["status"] == "succeeded"
    assert client.post("/api/uploads/cleanup").json()["removed"] == 1
    assert not active.exists()


def test_revision_preserves_source_attempt(client, mock_model, project_copy, tmp_path):
    folder = tmp_path / "runs"
    name, attempt, _ = _run_basic(client, mock_model, project_copy, folder, content=FAIL_TEST)
    source = folder / name / "attempts" / attempt
    feedback = source / "feedback.json"
    feedback.write_text(json.dumps({**json.loads(feedback.read_bytes()), "retained": "history"}), encoding="utf8")
    before = snapshot(source)
    url = f"/api/runs/{name}"
    preview = client.get(url + "/feedback", params={"runs_dir":str(folder)}).json()
    assert preview["repair_mode"]
    body = dict(runs_dir=str(folder), source_attempt=attempt, preview_sha256=preview["preview_sha256"],
                draft_only=True, api_key="demo-placeholder")
    pre = client.post(url + "/revise/preflight", json=body).json()
    assert pre["ok"] and snapshot(source) == before
    mock_model.push({"stream":True,"content":reply_text(GOOD_TEST)})
    done = wait_job(client, client.post(url + "/revise", json=body).json()["id"])
    assert done["status"] == "succeeded"
    child = folder / done["result"]["experiment"]
    assert (child / "feedback.json").is_file()
    assert hashlib.sha256((child / "prompt.txt").read_bytes()).hexdigest() == pre["prompt_sha256"]
    assert snapshot(source) == before


def test_missing_live_precision_rejected():
    with pytest.raises(ValueError, match="精度"):
        bridge.check_attended_version({"aup_dtype":"bfloat16"}, {})


@pytest.mark.parametrize("flag,count", [(False,1),(True,2),(None,2)])
def test_format_correction_separate_from_transport(client, mock_model, project_copy, tmp_path, flag, count):
    folder = tmp_path / "runs"
    payload = base_payload(project_copy,mock_model,folder,model_retries=0,generate_only=True)
    if flag is not None:
        payload["retry_invalid_reply"] = flag
    mock_model.push({"stream":True,"content":"{}"})
    mock_model.push({"stream":True,"content":reply_text(GOOD_TEST)})
    result = client.post("/api/runs/start",json=payload)
    assert result.status_code == 200
    done = wait_job(client,result.json()["id"])
    assert len(mock_model.requests) == count
    assert (done["status"] == "succeeded") == (count == 2)
    exp = next(folder.glob("*/run.json")).parent
    assert (exp/"model_reply_invalid.txt").is_file()
    assert (exp/"model_reply_retry.txt").is_file() == (count == 2)
    assert json.loads((exp/"run.json").read_bytes())["retry_invalid_reply"] == (count == 2)


def test_feedback_declares_aup_binding(monkeypatch, tmp_path):
    attempt = tmp_path / "attempts/run-001-original"
    attempt.mkdir(parents=True)
    monkeypatch.setattr(bridge,"_resolve_experiment_dir", lambda *_: tmp_path)
    cfg = {"model_mode":"aup","aup_transport":"attended_session","model":"Test/Only",
           "aup_dtype":"bfloat16","aup_model_revision":"a"*40}
    monkeypatch.setattr(bridge,"_read_revision_source", lambda *a, **k: {
        "settings":cfg,"summary":{},"feedback":{},"fingerprint":"b"*64})
    p = bridge.preview_feedback(None, "test")["prompt_source"]
    assert p["aup_model_revision"] == "a"*40 and p["aup_dtype"] == "bfloat16"


def manager(root):
    return jobs.JobManager(jobs_file=root / "jobs.json", logs_dir=root / "logs")


def test_attention_protected_from_cleanup(tmp_path):
    j = manager(tmp_path)
    for status in ("succeeded","needs_attention","cancelled","failed"):
        j._jobs[status] = {"id":status,"status":status,"runs_dir":str(tmp_path)}
    j._jobs["alert"] = dict(j._jobs["failed"],id="alert",result={"aup":{"needs_attention":True}})
    assert j.clear_finished() == 3
    assert set(j._jobs) == {"needs_attention","alert"}
    with pytest.raises(ValueError):
        manager(tmp_path)._check_workspace_idle(tmp_path)


def test_older_tasks_survive_page_and_persistence(tmp_path, monkeypatch):
    j = manager(tmp_path)
    root = tmp_path / "runs"
    experiment = root / "baseline"
    experiment.mkdir(parents=True)
    (experiment / "run.json").write_text(json.dumps({"variant":"v","runs_root":str(root)}))
    for i in range(250):
        status = ("running","needs_attention")[i] if i<2 else "succeeded"
        j._jobs[str(i)] = dict(id=str(i),status=status,runs_dir=str(root),
                                meta={"experiment":"baseline"},created_at=f"{i:03}")
    j._persist()
    monkeypatch.setattr(bridge,"job_manager",j)
    with pytest.raises(ValueError):
        bridge._deletion_target(root,experiment.name)
    assert {"0","1"} <= {x["id"] for x in j.list_jobs()}
    resumed = manager(tmp_path)
    assert resumed.get_job("1")["status"] == "needs_attention"
    assert resumed.get_job("0")["status"] == "interrupted"


def test_aggregation_rejects_changed_evidence_and_new_samples(client, mock_model, project_copy, tmp_path):
    folder = tmp_path / "runs"
    name, attempt, _ = _run_basic(client, mock_model, project_copy, folder)
    params = {"runs_dir": str(folder)}
    def aggregate():
        done = wait_job(client, client.post("/api/aggregate", json=params).json()["id"])
        assert done["status"] == "succeeded", done
        data = client.get("/api/aggregate", params=params).json()
        assert data["results_rows"] and not data["stale"]
        return {**params, "aggregation_id": data["aggregation_id"]}
    original = aggregate()
    card = folder / name / "attempts" / attempt / "scorecard.json"
    raw = card.read_bytes()
    card.write_bytes(raw + b" ")
    assert client.get("/api/aggregate/csv", params=original).status_code == 409
    card.write_bytes(raw)
    assert client.get("/api/aggregate/csv", params=original).status_code == 200
    _run_basic(client, mock_model, project_copy, folder, variant="additional")
    stale = client.get("/api/aggregate", params=params).json()
    assert stale["stale"] and not stale["results_rows"] and not stale["summary_markdown"]
    assert client.get("/api/aggregate/csv", params=original).status_code == 409
    current = aggregate()
    assert client.get("/api/aggregate/csv", params=original).status_code == 409
    assert client.get("/api/aggregate/csv", params=current).status_code == 200


@pytest.mark.parametrize("practice", [1, 2, 3])
def test_failed_task_links_exact_child(client, project_copy, mock_model, tmp_path, practice):
    folder = tmp_path / "runs"
    parent = ""
    extra = {}
    if practice in (2, 3):
        parent, _, _ = _run_basic(client, mock_model, project_copy, folder, content=FAIL_TEST,
                                  retry_invalid_reply=False)
    mock_model.push({"stream":True, "content":'{"files": ['})
    if practice == 2:
        response = client.post(f"/api/runs/{parent}/revise", json={
            "runs_dir":str(folder), "revision_goal":"检查除法断言", "draft_only":True,
            "defect_limit":0, "api_key":"demo-placeholder", "retry_invalid_reply":False})
    else:
        if practice == 3:
            extra = dict(variant="P3-Opt", design_role="comparison", baseline_run=parent,
                         overrides={"guidance":"不同提示"}, strict_single_variable=True, expected_variable="guidance")
        response = client.post("/api/runs/start", json=base_payload(
            project_copy, mock_model, folder, draft_only=True, retry_invalid_reply=False, **extra))
    assert response.status_code == 200, response.text
    job = wait_job(client, response.json()["id"])
    assert job["status"] == "failed" and not job["result"]
    output, = [p.parent for p in folder.glob("*/run.json") if p.parent.name != parent]
    assert job["meta"].get("experiment") == output.name
    assert (output / "model_reply.txt").read_text("utf-8") == '{"files": ['
    assert json.loads((output / "run.json").read_text("utf-8"))["status"] == "failed"
    assert (output / "attempts").exists() is False
    detail = client.get(f"/api/runs/{output.name}", params={"runs_dir":str(folder)}).json()
    assert detail["recovery"]["no_local_execution"]
    assert detail["metric_states"]["tests"] == "not_executed"
    assert not detail["test_counts"]


def test_failed_pre_execution_uses_intact_single_reply_evidence(client, mock_model, project_copy, tmp_path):
    folder = tmp_path / "runs"
    mock_model.push({"stream":True, "content":'{"files": ['})
    job = client.post("/api/runs/start",json=base_payload(project_copy,mock_model,folder,
                      draft_only=True, retry_invalid_reply=False)).json()
    assert wait_job(client,job["id"])["status"] == "failed"
    root = next(folder.glob("*/run.json")).parent
    def detail():
        return client.get("/api/runs/" + root.name,params={"runs_dir":str(folder)}).json()
    before = snapshot(root)
    assert detail()["recovery"]["no_local_execution"]
    assert snapshot(root) == before
    raw = root / "model_reply.txt"
    kept = raw.read_bytes()
    raw.write_bytes(kept+b" ")
    assert not detail()["recovery"]["no_local_execution"]
    raw.write_bytes(kept)
    (root / "attempts" / "run-001-original").mkdir(parents=True)
    assert not detail()["recovery"]["no_local_execution"]


@pytest.mark.parametrize("kind", ["cancelled", "empty_response", "http_5xx"])
def test_generation_stop_is_not_broken_execution(tmp_path, kind):
    root = tmp_path / "early"
    root.mkdir()
    status = "cancelled" if kind == "cancelled" else "failed"
    prior = ["created", "prompt_ready", "generating"]
    def history(steps):
        (root / "run.json").write_text(json.dumps(dict(
            status=status, status_history=[dict(status=s) for s in [*steps, status]])))
    history(prior)
    if kind != "cancelled":
        (root / "model_calls.json").write_text(json.dumps(dict(
            calls=[dict(status="error", error_kind=kind, response_saved=False)])))
    if kind == "empty_response":
        (root / "model_reply.txt").write_bytes(b"")
    def card():
        return bridge._experiment_metrics(root, None, {}, {},
            {"status":"missing","valid":False,"reason":"no attempt"}, status)[0]
    before = snapshot(root)
    assert card()["evidence_status"] == "not_executed"
    assert card()["metric_states"]["tests"] == "not_executed"
    assert not card().get("test_counts")
    assert before == snapshot(root)
    if kind == "http_5xx":
        assert "计费" in bridge.ml.recovery_hint(kind)
        call = {"status":"error", "error_kind":kind, "ambiguous":True, "recovery_hint":"稍后重试。"}
        (root / "model_calls.json").write_text(json.dumps({"calls":[call]}))
        record = snapshot(root)
        view = bridge._call_log_summary(root)
        assert "计费" in view["latest_error"]["recovery_hint"]
        assert snapshot(root) == record
    history(prior + ["generated", "executing"])
    assert card()["evidence_status"] != "not_executed"
    history(prior)
    (root / "model_reply.txt").write_bytes(b"some output")
    assert card()["evidence_status"] != "not_executed"
    (root / "model_reply.txt").unlink()
    (root / "attempts").mkdir()
    assert card()["evidence_status"] != "not_executed"


@pytest.mark.parametrize("target", ["beta/rate.py", "rate.py", "src/beta/rate.py"])
@pytest.mark.parametrize("target_first", [False, True])
def test_indexed_focus_never_uses_sibling_hits(tmp_path, target, target_first):
    from utt import coverage_contribution, coverage_stats
    runner = bridge.runner
    project, exp = tmp_path / "project", tmp_path / "exp"
    attempt = exp / "attempts" / "run-001"
    report = "coverage/coverage.json"
    (attempt / "coverage").mkdir(parents=True)
    names = [target, "alpha/rate.py"]
    if not target_first:
        names.reverse()
    files = {}
    for name in names:
        source = project / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("x = 1\ny = 2\n", encoding="utf8")
        hit = name != target
        files[name] = {"summary": {"covered_lines": 1 + int(hit), "num_statements": 2,
                                   "covered_branches": int(hit), "num_branches": 1},
                       "executed_lines": [1, 2] if hit else [1],
                       "missing_lines": [] if hit else [2],
                       "executed_branches": [[1, 2]] if hit else [],
                       "missing_branches": [] if hit else [[1, 2]]}
    runner.pack_project_snapshot(project, exp / runner.SNAPSHOT_ZIP_NAME)
    runner.save_json(attempt / report, {"files": files, "totals": {"covered_lines": 3, "num_statements": 4,
                                                                    "covered_branches": 1, "num_branches": 2}})
    metrics = runner.report_metrics(attempt, [report])
    summary = {"settings": {"focus_files": [target]}, "stages": {}, "artifacts": [report],
               "metrics": metrics}
    evidence = runner._feedback_from_reports(attempt, project, [target], summary)
    card = runner.quality_scorecard(metrics, {}, evidence, [], "")
    _, html_counts = runner.scoped_report_table(attempt, summary, metrics)
    for result in (card, html_counts):
        assert [result[k] for k in ("line_covered", "line_total", "branch_covered", "branch_total")] == [1, 2, 0, 1]
    assert [item["file"] for item in evidence["coverage_gaps"]] == [target, target]
    stats = coverage_stats.compute_coverage_metrics(
        rows_full=evidence["coverage_project_totals"], focus_files=[target],
        source_meta={"feedback_coverage_project_meta": evidence["coverage_project_meta"]})
    assert stats["target_file"]["line"]["percent"] == 50
    assert stats["project"]["line"]["percent"] == 75
    selectors = coverage_contribution._scope_predicates_v351([target])
    assert selectors["file"](target) and not selectors["file"]("alpha/rate.py")
    if target.startswith("src/"):
        assert not selectors["module"]("src/shared.py")
        assert selectors["module"]("src/beta/util/helper.py")


def test_indexed_focus_accepts_only_complete_relocated_path():
    match = bridge.runner.match_focus_path
    target = "src/a/price.py"
    assert match("cache/src/a/price.py", "", [target]) == (target, "matched")
    assert match("a/price.py", "", [target]) == (target, "matched")
    assert match("other/price.py", "", [target]) == (None, "none")
    assert match("price.py", "", [target, "other/price.py"]) == (None, "ambiguous")


def test_static_assertion_denominators_and_report_scopes():
    from backend import system_service
    r = bridge.runner
    tally = dict(requirement=6, source_inferred=0, regression=0)
    card = dict(valid=True, use_cases=16, passed=16, assertions=7, assertions_per_case=0.44,
                test_origin={"tests": tally, "assertions": {**tally, "requirement": 7}},
                generated_use_cases=6, generated_assertions_per_case=999,
                line_total=5, line_covered=5, coverage_unit="line", coverage_scope="focus_files")
    report = r.scorecard_markdown(card)
    assert "静态断言／测试块／每块断言 | 7／6／1.17" in report
    assert "断言数／每用例" not in report and "目标文件" in report
    details = dict(scorecard=card, metric_states={"tests":"measured","line_coverage":"measured"},
                   coverage_contribution={"comparable": True, "scopes": {"project": {
                       "line": {"comparable": True, "denominator": 8, "added_count": 1}}}})
    public = system_service._metric_summary(details)
    columns = bridge.result_columns(details)
    assert public["coverage_scope"] == columns["coverage_scope"] == "focus_files"
    assert public["coverage"]["total"] == 5
    assert public["project_lines_total"] == columns["project_lines_total"] == 8
    assert public["project_contribution"] == {"lines_added": 1}
    assert public["static_test_blocks"] == columns["static_test_blocks"] == 6
    assert public["static_assertions"] == 7
    assert public["static_assertions_per_block"] == columns["static_assertions_per_block"] == 1.17
    card["use_cases"] = 160  # more original tests must not change the source statistic
    assert bridge.result_columns(details)["static_assertions_per_block"] == 1.17
    for invalid in [dict(valid=False),dict(generated_use_cases=True),dict(generated_use_cases=99),
                    dict(assertions=None),dict(assertions=-1),dict(test_origin={})]:
        details["scorecard"] = {**card, **invalid, "coverage_scope":"private/path"}
        result = system_service._metric_summary(details)
        assert result["static_assertions_per_block"] is None
        assert result["static_test_blocks"] is None and result["coverage_scope"] is None
        assert "private" not in json.dumps(result)


def test_scorecard_scope_does_not_survive_rebuilding_from_raw_coverage():
    r = bridge.runner
    metrics = {"coverage/reports/coverage.json": dict(line_covered=8, line_total=8)}
    score = dict(coverage_scope="focus_files", line_covered=5, line_total=5, assertions=7,
                 generated_use_cases=6, generated_assertions_per_case=1.17,
                 metric_details={"line_coverage":{"source":"feedback_evidence.coverage_totals"}},
                 metrics_digest=r.metrics_digest(metrics), metric_states={"line_coverage":"measured"})
    summary = {"metrics":metrics, "stages":{"覆盖率":{"status":"通过", "exit_code":0}}}
    cached, *_ = r.resolve_scorecard({k:v for k,v in score.items() if k!="coverage_scope"},summary)
    assert cached["coverage_scope"] == "focus_files"
    rebuilt, *_ = r.resolve_scorecard({**score, "metrics_digest":"old"},summary)
    assert rebuilt.get("coverage_scope") != "focus_files"
    assert rebuilt.get("generated_use_cases") is None and rebuilt.get("generated_assertions_per_case") is None


def test_counts_and_deltas_never_coerce_unknown_or_expose_trace():
    from backend import system_service
    counts = dict(passed=2, failed=1, errors=0, skipped=1)
    metric = dict(denominator=5, comparable=True, added_count=0, trace="private")
    report = dict(comparable=True, scopes={"project":{"comparable":True, "line":metric}},
                  baseline=dict(test_counts=counts, counts_reliable=True, existing_test_files=["private"]))
    detail = {"test_count_audit":{"generated_case_counts": counts}, "metric_states":{"tests":"measured"},
              "coverage_contribution":bridge._contribution_view(report)}
    assert "private" not in json.dumps(detail)
    result = system_service._metric_summary(detail)
    assert result["generated_tests"] == {**counts, "total":4}
    assert result["project_contribution"] == {"lines_added":0}
    assert bridge.result_columns(detail)["project_branches_added"] is None
    counts["passed"] = True
    assert bridge.result_columns(detail)["generated_test_total"] is None
    counts["passed"] = 2
    detail["test_count_audit"]["partial"] = True
    assert bridge.result_columns(detail)["generated_test_total"] is None
    report["comparable"] = False
    assert bridge.contribution_totals(bridge._contribution_view(report)) is None


def test_generated_only_is_not_positional_union():
    target = bridge.coverage._targeted_commands_for_generated_files
    gen = ["tests/test_generated.py"]
    cmd = ["python","-m","coverage","run","-m","pytest","-o","junit_family=xunit1"]
    assert target([cmd],gen,"pytest") == [cmd+gen]
    assert target([cmd+["tests"]],gen,"pytest") is None
    assert target([["node","--test","tests"]],["new.test.js"],"node") is None


def test_pytest_xunit2_requires_unique_module_identity(tmp_path):
    name = "tests/test_generated.py"
    (tmp_path/"tests").mkdir()
    (tmp_path/name).touch()
    case = dict(classname="tests.test_generated.TestMath", name="test_max", outcome="passed")
    def matched():
        return bridge.runner.generated_test_evidence([name],{"test/out.xml":{"test_cases":[case]}},tmp_path)[name]
    assert len(matched()) == 1
    case["classname"] = "other.test_generated"
    assert not matched()
    case["classname"] = "tests.test_generated"
    (tmp_path/"tests.test_generated.py").touch()
    assert not matched()


def test_go_contribution_is_weighted_and_never_counts_lines(tmp_path):
    def profile(name, n=2, hits=0):
        d = tmp_path / name
        d.mkdir()
        (d / "cover.out").write_text("mode: set\nsample/price.go:1.1,1.4 1 1\n"
                                    f"sample/price.go:1.5,1.8 {n} {hits}\n"
                                    "sample/price_test.go:3.1,4.1 9 1\n")
        return bridge.coverage.collect_coverage_snapshot_from_dir(d, known_source_files=["price.go"])
    a, b, other = profile("a"), profile("b", hits=1), profile("other", n=3)
    result = bridge.coverage.compute_scope_contribution(a,b,file_predicate=lambda x: True)
    assert result["comparable"] and result["statement"]["denominator"] == 3
    report = bridge._contribution_view({"unit":"statement","comparable":True,"scopes":{"project":result}})
    columns = bridge.result_columns({"coverage_contribution":report})
    assert columns["project_lines_added"] is None and columns["project_statements_added"] == 2
    mismatch = bridge.coverage.compute_scope_contribution(a,other,file_predicate=lambda x: True)
    assert not mismatch["comparable"] and mismatch["statement"]["added_count"] is None


def test_bad_baseline_with_zero_process_exit():
    state, abnormal, why = bridge.coverage.classify_baseline_observation(
        existing_test_count=1, baseline_status="passed", baseline_abnormal=False,
        baseline_detail={"counts_reliable":True, "test_counts":{"passed":1,"failed":1}})
    assert abnormal and state=="failed" and why=="partial_failure"


def test_ledger_separates_observed_files_and_coverage_units():
    import aggregate
    card = dict(coverage_unit="statement", line_covered=2, line_total=4, use_cases=5, passed=4,
                metric_states={"tests":"measured"}, test_count_audit={"generated_case_counts":
                dict(passed=1,failed=1,errors=0,skipped=0)})
    values = aggregate.metric_rows(card)
    assert values["generated_test_total"] == 2 and values["generated_test_passed"] == 1
    assert values["statement_ratio"] == 50 and values["line_ratio"] is None
    assert aggregate.observation_values({"line_ratio":50})["line_ratio"] is None
    card["coverage_unit"] = "line"
    card["test_count_audit"]["partial"] = True
    values = aggregate.metric_rows(card)
    assert values["generated_test_total"] is None
    assert values["line_ratio"] == 50 and values["statement_ratio"] is None


def test_pairwise_disables_different_sources_units_and_denominators(tmp_path):
    from zipfile import ZipFile
    left, right = (tmp_path / name / "attempts/run-001" for name in ("a","b"))
    for path in (left,right):
        path.mkdir(parents=True)
        with ZipFile(path.parent.parent / "project_snapshot.zip","w") as archive:
            archive.writestr("src/demo.py", "price = 3")
    runner = bridge.runner
    card = dict(coverage_unit="line",line_total=4,line_covered=1)
    def line(**updates):
        cmp = runner.compare_experiments(left, right, card, {**card,**updates})
        return next(row for row in cmp["rows"] if row["key"]=="line_ratio")
    assert line(line_covered=3)["change"] == 50
    assert line(line_covered=None)["change"] is None
    assert line(line_covered=0)["change"] == -25
    assert line(line_covered=4, line_total=8)["change"] is None
    assert line(line_covered=4, coverage_unit="statement")["change"] is None
    with ZipFile(right.parent.parent / "project_snapshot.zip","w") as archive:
        archive.writestr("src/demo.py","price = 4")
    assert line(line_covered=4)["change"] is None


def test_extra_coverage_bound_to_selected_attempt(client, mock_model, project_copy, tmp_path):
    folder = tmp_path / "runs"
    (project_copy/"tests").mkdir(exist_ok=True)
    (project_copy/"tests/test_old.py").write_text("def test_old():\n    assert 1 + 1 == 2\n", "utf8")
    cfg = [["python","-m","coverage","run","--source=src","--branch","-m","pytest","-q"],
           ["python","-m","coverage","json","-o","coverage.json"]]
    name, attempt, _ = _run_basic(client, mock_model, project_copy, folder, coverage_command=cfg)
    root = folder / name
    att = root / "attempts" / attempt
    original = snapshot(att)
    att_times = att.stat().st_mtime_ns
    assert client.post(f"/api/runs/{name}/contribution",
                       json={"runs_dir":str(folder), "attempt":attempt, "confirmed":False}).status_code == 403
    binding = bridge.contribution_inputs(root, attempt)[0]
    bridge.run_contribution(root, attempt, binding, lambda *_: None, lambda *_: None)
    view = bridge.get_experiment_detail(str(folder),name)["coverage_contribution"]
    assert view and view["comparable"] and view["combined"]["counts_reliable"], view
    a = view["baseline"]["test_counts"]["total"]
    b = view["combined"]["test_counts"]["total"]
    c = view["generated"]["generated_only_execution"]["test_counts"]["total"]
    assert a >= 1 and c >= 1 and b == a + c
    assert snapshot(att) == original and att.stat().st_mtime_ns == att_times
    path = next(p for p in (att/"executed_tests").rglob("*.py") if p.is_file())
    path.write_bytes(path.read_bytes()+b"\n")
    assert bridge._bound_contribution(root, att) is None
    with pytest.raises(ValueError):
        bridge.run_contribution(root, attempt, binding, lambda *_: None, lambda *_: None)


@pytest.mark.parametrize("assertions, blocks, tally, valid, expected", [
    (5, 6, (6, 0, 0), True, (5, 6, 0.83)),
    (0, 2, (1, 1, 0), True, (0, 2, 0.0)),
    (7, 6, (2, 3, 1), True, (7, 6, 1.17)),
    (5, 6, (5, 0, 0), True, (5, None, None)),
    (5, 6, None, True, (5, None, None)),
    (5, True, (1, 0, 0), True, (5, None, None)),
    (5, 6, (6, 0, 0), False, (None, None, None)),
    (5, 0, (0, 0, 0), True, (5, None, None)),
    (5, 6, (5, True, 0), True, (5, None, None)),
    (None, 6, (6, 0, 0), True, (None, None, None)),
])
def test_comparison_static_basis(tmp_path, monkeypatch, assertions, blocks, tally, valid, expected):
    """The selected scorecard drives all comparison columns, including unavailable ones."""
    cards = {}
    for i, (a, n, t, ok) in enumerate([(2, 2, (2, 0, 0), True), (assertions, blocks, tally, valid),
                                       (1, 3, (0, 1, 2), True)]):
        name = f"item-{i}"
        folder = tmp_path / name
        folder.mkdir()
        (folder / "run.json").write_text(json.dumps({"status": "finished", "variant": name}))
        origin = {"tests": dict(zip(("requirement", "source_inferred", "regression"), t)),
                  "file": "NOT_PUBLIC_SOURCE"} if t else None
        cards[name] = dict(assertions=a, valid=ok, generated_use_cases=n, test_origin=origin,
                           generated_assertions_per_case=999, use_cases=16, passed=16,
                           coverage_unit="line", coverage_scope="focus_files")
    observed = []

    def resolve(entry, *_):
        observed.append(entry.name)
        return dict(cards[entry.name]), None, {}

    monkeypatch.setattr(bridge, "_experiment_metrics", resolve)
    names = ["item-2", "item-1", "item-0"]
    rows = bridge._compare_items(tmp_path, names)
    assert [row["name"] for row in rows] == names and sorted(observed) == sorted(names)
    assert "NOT_PUBLIC_SOURCE" not in json.dumps(rows)
    keys = ("static_assertions", "static_test_blocks", "static_assertions_per_block")
    assert [tuple(row[k] for k in keys) for row in rows] == [(1, 3, 0.33), expected, (2, 2, 1.0)]
    assert all(row["use_cases"] == 16 and row["coverage_scope"] == "focus_files" for row in rows)


def test_comparison_static_exports(client, project_copy, mock_model, tmp_path):
    """Two source blocks generate three results. Never divide static assertions by result rows."""
    import csv
    import io
    from backend import system_service
    root = tmp_path / "runs"
    tests = (
        "import pytest\nfrom src.calc import divide\n\n"
        "@pytest.mark.parametrize('value', [3, 6])\n"
        "def test_ok(value):\n"
        "    assert divide(value, 3) == value / 3\n\n"
        "def test_zero():\n"
        "    with pytest.raises(ValueError):\n"
        "        divide(1, 0)\n"
    )
    first, _, _ = _run_basic(client, mock_model, project_copy, root, content=GOOD_TEST)
    other, _, _ = _run_basic(client, mock_model, project_copy, root, content=tests, variant="P2-Review")
    before = snapshot(root / other / "attempts")
    keys = ("static_assertions", "static_test_blocks", "static_assertions_per_block")

    def counts(row):
        return tuple(row[k] for k in keys)

    params = {"runs_dir": str(root)}
    detail = client.get(f"/api/runs/{other}", params=params).json()
    reference = counts(system_service._metric_summary(detail))
    assert reference == counts(detail["static_tests"])
    assert reference[1] == 2 and reference[2] == round(reference[0] / 2, 2)
    assert detail["scorecard"]["use_cases"] >= 3
    for names, position in [([other], 0), ([first, other], 1), ([other, first], 0)]:
        result = bridge.compare_experiments_data(str(root), names)
        assert counts(result["experiments"][position]) == reference
        def export(fmt):
            return bridge.export_comparison(str(root), names, fmt, checked_data=result)[-1]
        assert counts(json.loads(export("json"))["experiments"][position]) == reference
        csv_rows = list(csv.DictReader(io.StringIO(export("csv").lstrip("\ufeff"))))
        assert counts(csv_rows[position]) == tuple(map(str, reference))
        md = export("md").splitlines()
        head = next(i for i, line in enumerate(md) if "| 静态测试块 | 每块断言 |" in line)
        cols = md[head].split(" | ")
        row = md[head + position + 2].split(" | ")
        assert [row[cols.index(label)] for label in ("静态断言", "静态测试块", "每块断言")] == list(map(str, reference))
    assert snapshot(root / other / "attempts") == before
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("phase, launcher, last_line, code, missing", [
    ("mutation", True, "ModuleNotFoundError: No module named 'mutmut'", 1, True),
    ("mutation", True, "ModuleNotFoundError: No module named 'click'", 1, False),
    ("mutation", True, "ModuleNotFoundError: No module named 'mutmut'\nRuntimeError: unrelated", 1, False),
    ("mutation", True, "ModuleNotFoundError: No module named 'mutmut.__main__'", 1, False),
    ("mutation", True, "assert ModuleNotFoundError: No module named 'mutmut'", 1, False),
    ("mutation", False, "ModuleNotFoundError: No module named 'mutmut'", 1, False),
    ("coverage", True, "ModuleNotFoundError: No module named 'mutmut'", 1, False),
    ("mutation", True, "ModuleNotFoundError: No module named 'mutmut'", 0, False),
    ("mutation", True, "ModuleNotFoundError: No module named 'mutmut'", None, False),
])
def test_plain_mutmut_import_error_only_for_failed_tool_step(
        tmp_path, monkeypatch, phase, launcher, last_line, code, missing):
    runner = bridge.runner
    project = tmp_path / "project"
    project.mkdir()
    command = runner.default_quality_commands("Python / pytest", ["{python}", "-m", "pytest"])[1][:1]
    if not launcher:
        command[0][2] = "import unrelated"
    def execute(argv, folder, log, limit):
        log.write_bytes((last_line + "\r\n").encode())
        return {"status": "超时" if code is None else "命令失败" if code else "成功", "exit_code": code}
    monkeypatch.setattr(runner, "run_command", execute)
    result, _ = runner.run_stage_in_project(project, tmp_path / phase, command,
                                             {"timeout_seconds": 10, "report_patterns": []})
    assert bool(result["step_results"][0].get("missing_mutmut")) is missing
