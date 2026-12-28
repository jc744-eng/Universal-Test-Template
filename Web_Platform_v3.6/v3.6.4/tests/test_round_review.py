"""Regression cases for comparing completed executions, never inferred from totals."""
from pathlib import Path
import json
import hashlib
import sys
from zipfile import ZipFile, ZipInfo

import pytest

TEMPLATE = Path(__file__).resolve().parents[3] / "Baseline_Template_v3.6/v3.6.4"
sys.path.insert(0, str(TEMPLATE))
from utt import round_review as review

FILE = "tests/test_seats.py"
ORIGINAL = """from seats import remaining

def test_empty():
    assert remaining(5, 0) == 5

def test_partial():
    assert remaining(5, 2) == 3
"""
MORE = """
def test_full():
    assert remaining(3, 3) == 0
"""


def sample(answers, *, file=FILE, include_baseline=False):
    rows = [dict(file=file, classname="Seat", name=n, outcome=r) for n, r in answers]
    counts = {k: sum(c["outcome"] == k for c in rows) for k in ("passed", "failed", "errors", "skipped")}
    counts["total"] = len(rows)
    report = {"test_cases": rows, "test_counts": counts, "type": "JUnit XML"}
    metrics = {"test/reports/junit.xml": report}
    if include_baseline:
        metrics["baseline/junit.xml"] = sample([("private", "failed")])["metrics"]["test/reports/junit.xml"]
    return dict(metrics=metrics, test_scope="all", project_content_sha256="1"*64, requirements_sha256="2"*64,
                stages={"生成后测试": {"exit_code": int(bool(counts["failed"] or counts["errors"]))}},
                settings={"framework": "Python / pytest", "test_command": ["{python}", "-m", "pytest"],
                          "focus_files": ["src/seats.py"]})


def test_failures_are_partitioned_by_execution_identity():
    prev = sample([("a","passed"),("b","passed"),("c","failed"),("d","passed"),("e","passed")])
    new = sample([("a","failed"),("b","skipped"),("c","passed"),("e","passed"),
                  ("new","failed"),("other","errors")], include_baseline=True)
    diff = review.case_delta(prev, new)
    assert diff["state"] == "matched"
    groups = diff["groups"]
    for key in ("regressed", "now_skipped", "recovered", "missing_passed", "still_passed"):
        assert groups[key]["count"] == 1
    assert groups["new_failed"]["count"] == 2
    assert groups["regressed"]["examples"][0]["name"] == "a"
    assert "private" not in json.dumps(diff)


def test_missing_aggregate_duplicate_and_broken_evidence_are_not_zero():
    old = sample([("a","passed")])
    for field in ("aggregate", "partial", "invalid_test_counts"):
        new = sample([("a","passed")])
        new["metrics"]["test/reports/junit.xml"][field] = True
        assert review.case_delta(old, new)["state"] == "unavailable"
    for new in (sample([("x","passed"), ("x","failed")]), {}, sample([]), sample([("x","mystery")])):
        assert review.case_delta(old, new)["state"] == "unavailable"
    latest = sample([("a","passed")])
    latest["metrics"]["test/reports/junit.xml"]["test_counts"]["total"] = 11
    assert review.case_delta(old, latest)["state"] == "unavailable"


def test_module_identity_and_parameter_redaction():
    def multi(pass1):
        ex = sample([("same[user@example.com]","passed" if pass1 else "failed")])
        r = ex["metrics"]["test/reports/junit.xml"]
        r["module_scope"] = "unit-a"
        other = sample([("same[user@example.com]","passed")])["metrics"]["test/reports/junit.xml"]
        other["module_scope"] = "unit-b"
        ex["metrics"]["test/more/junit.xml"] = other
        return ex
    result = review.case_delta(multi(True),multi(False))
    assert result["groups"]["regressed"]["count"] == result["groups"]["still_passed"]["count"] == 1
    assert "example.com" not in json.dumps(result)


def test_dropping_a_case_cannot_be_offset_by_passing_new_cases():
    prev = sample([("test_empty","passed"),("test_partial","passed")])
    curr = sample([("test_empty","passed"),("test_full","passed"),("test_more","passed")])
    assert review.case_delta(prev,curr)["groups"]["missing_passed"]["count"]==1
    missing = ORIGINAL.split('def test_partial')[0]+MORE
    found = review.audit_sources({FILE:missing},{FILE:ORIGINAL})
    assert found["removed"] == 1 and found["requires_review"]
    same_name = ORIGINAL.replace("remaining(5, 2) == 3", "remaining(5, 0) == 5")
    found = review.audit_sources({FILE:same_name},{FILE:ORIGINAL})
    assert found["changed"]==1 and found["duplicates"]==1 and found["requires_review"]
    extra = review.audit_sources({FILE:ORIGINAL+MORE},{FILE:ORIGINAL})
    assert extra["added"]==1 and not extra["requires_review"]


def test_assertion_risks_not_treated_as_proof_of_product_failure():
    code = """
import pytest
def test_a():
    assert True
def test_b():
    assert actual == actual
def test_c():
    pass
@pytest.mark.skip(reason="disabled")
def test_d():
    assert test(1) == 1
def test_e():
    try:
        check()
    except Exception:
        pass
def test_f():
    with pytest.raises(ValueError):
        something()
"""
    report = review.audit_sources({FILE:code})
    kinds = {r["code"] for r in report['findings']}
    assert {"constant", "self_compare", "empty", "skip", "swallowed"} <= kinds
    assert all(r.get("test")!="test_f" for r in report["findings"])
    assert report["requires_review"]


def test_identical_source_zip_content_across_timestamps_and_order(tmp_path):
    for index,name in enumerate(("one","two","other")):
        with ZipFile(tmp_path/(name+".zip"),"w") as z:
            for key in ("ab" if index==0 else "ba"):
                z.writestr(ZipInfo(key,(2024+index,1,1,0,0,0)),key+str(index==2))
    stamps=[review.snapshot_identity(tmp_path/(k+".zip")) for k in ("one","two","other")]
    assert stamps[0] and stamps[0]==stamps[1] and stamps[0]!=stamps[2]
    assert review.snapshot_identity(tmp_path/"no.zip") is None


def evidence(code=ORIGINAL, rows=None, covered=5, total=6):
    summary=sample(rows or [("test_empty","passed"),("test_partial","passed")])
    summary["template"] = {"sha256": "d"*64}
    summary["execution_context"] = {"schema": 1, "system": "linux", "release": "6.1.0", "arch": "x86_64",
                                    "python": "cpython-3.11.2", "pytest": "9.2.0"}
    summary["executed_sha256"]={FILE:hashlib.sha256(code.encode()).hexdigest()}
    summary["generated_sha256"]=summary["executed_sha256"]
    summary["prompt_sha256"]="a"*64
    score=dict(line_total=total, line_covered=covered, coverage_unit="line", coverage_scope="focus_files",
               branch_total=4, branch_covered=3, metric_states={"line_coverage":"measured","branch_coverage":"measured"})
    return {"summary":summary,"score":score,"sources":{FILE:code}}


def test_same_scores_under_changed_conditions_remain_observations():
    a = evidence()
    assert review.compare(a, a)["execution_context"]["state"] == "matched"
    for key, value in (("system", "win32"), ("release", "6.8.1"), ("arch", "arm64"),
                       ("python", "cpython-3.14.11"), ("pytest", "8.4.0")):
        b = evidence()
        b["summary"]["execution_context"][key] = value
        diff = review.compare(a, b)
        assert diff["execution_context"]["state"] == "changed"
        assert diff["verdict"] == "incomparable" and diff["same_metrics"] is None
        assert diff["same_cases"] is True and diff["same_tests"] is True
        assert diff["needs_review"] and "执行条件不同" in review.digest_text(diff)
    b = evidence()
    b["summary"]["template"]["sha256"] = "c"*64
    assert review.compare(a, b)["execution_context"]["changed"] == ["共享内核摘要"]
    for item in (a, b):
        item["summary"]["settings"]["framework"] = "Go / go test"
        item["summary"]["settings"]["test_command"] = ["go", "test"]
        item["summary"]["execution_context"].pop("pytest")
    assert review.compare(a, b)["verdict"] == "incomparable"
    b["summary"]["template"] = a["summary"]["template"]
    assert review.compare(a, b)["execution_context"]["state"] == "matched"


def test_incomplete_or_private_context_is_never_echoed_or_treated_as_a_match():
    a = evidence()
    for value in (None, {}, True, {"schema": True}, {"schema": 8}, "private-tag",
                  dict(a["summary"]["execution_context"], pytest="9.2.0+private-tag")):
        b = evidence()
        b["summary"]["execution_context"] = value
        diff = review.compare(a,b)
        assert diff["execution_context"]["state"] == "unknown" and diff["same_metrics"] is None
        assert diff["verdict"] == "unknown" and diff["same_cases"] is True
        assert "private-tag" not in json.dumps(diff)
    b = evidence(rows=[("test_empty","failed"),("test_partial","passed")])
    b["summary"].pop("execution_context")
    report = review.compare(a, b)
    assert report["verdict"] == "regression" and report["conditions"]
    assert report["case_delta"]["groups"]["regressed"]["count"] == 1


def test_observed_runner_versions_are_scoped_and_coverage_drift_is_visible(monkeypatch):
    monkeypatch.setattr(review.metadata, "version", lambda key: "7.12.0" if key == "coverage" else "8.3.5")
    assert "pytest" not in review.execution_context({"framework":"Go / go test"})
    assert "coverage" not in review.execution_context({"framework":"Python / pytest"})
    a,b=evidence(),evidence()
    for item in (a,b):
        summary = item["summary"]
        summary["settings"]["coverage_command"] = [["{python}", "-m", "coverage"]]
        summary["execution_context"] = review.execution_context(summary["settings"])
    b["summary"]["execution_context"]["coverage"] = "7.13.1"
    assert review.compare(a,b)["execution_context"]["changed"] == ["工作台 coverage"]
    assert not {"host","user","path","executable","env"} & a["summary"]["execution_context"].keys()


def test_aggregation_control_identity_excludes_treatment_and_rejects_mixed_projects():
    from copy import deepcopy
    s = evidence()["summary"]
    identity = review.evaluation_identity(s)
    assert identity and len(identity) == 64
    other = deepcopy(s)
    other["settings"].update(temperature=0.4, model="changed", guidance="new guidance")
    assert review.evaluation_identity(other) == identity
    other["project_content_sha256"] = "b"*64
    assert review.evaluation_identity(other) not in (None, identity)
    other = deepcopy(s)
    other["settings"]["test_command"] = ["run", "other"]
    assert review.evaluation_identity(other) not in (None, identity)
    other.pop("execution_context")
    assert review.evaluation_identity(other) is None


def test_aggregation_controls_scope_sample_and_per_metric_limits():
    import aggregate
    def group():
        return [dict(status="ok", expected_n=5, independence_verified=True,
                     evaluation_sha256="a"*64, coverage_scope="focus_files",
                     model="label", temperature=0.0, coverage_unit="line",
                     line_total=5, branch_total=4, values={"line_ratio":80,"branch_ratio":50,"passed":4})
                for _ in range(5)]
    def limits(after):
        return {metric: value for (_,metric),value in aggregate.comparison_limits(
            {"A":group(),"B":after}, "A", ["line_ratio","branch_ratio","passed"]).items()}
    b=group()
    for row in b:
        row.update(temperature=0.4, model="different model")
    assert not any(limits(b).values())
    b[-1]["temperature"] = 0
    assert all("组内温度" in text for text in limits(b).values())
    b=group()
    b[-1]["line_total"] = 10
    diff=limits(b)
    assert "分母不同" in diff["line_ratio"] and not diff["branch_ratio"] and not diff["passed"]
    b[-1]["line_total"]=True
    assert "未核实" in limits(b)["line_ratio"]
    for row in b:
        row["evaluation_sha256"] = "b"*64
    assert all("需分层" in text for text in limits(b).values())
    b[-1]["evaluation_sha256"]=None
    assert all("未核实" in text for text in limits(b).values())


def test_mixed_execution_conditions_do_not_enter_inference(monkeypatch):
    import aggregate
    def group(digest):
        return [dict(model="m",temperature=0,plan_source="manual",scope_mode="file",template="1",
                     status="ok",expected_n=5,independence_verified=True,evaluation_sha256=digest*64,
                     values={"passed":j}) for j in range(5)]
    groups={"A":group("a"),"B":group("b")}
    calls=[]
    def record(first, second):
        calls.append((len(first),len(second)))
        return 0.5, "test"
    monkeypatch.setattr(aggregate,"mann_whitney_p",record)
    monkeypatch.setattr(aggregate,"BOOTSTRAP",20)
    message=" ".join(aggregate.group_summary_lines(groups,groups["A"]+groups["B"],"A"))
    assert not calls and "仅报告描述性差异" in message
    groups["B"]=group("a")
    aggregate.group_summary_lines(groups,groups["A"]+groups["B"],"A")
    assert calls==[(5,5)]


def test_equal_scores_and_equal_artifacts_are_separate():
    a=b=evidence()
    same=review.compare(a,b)
    assert same["verdict"]=="unchanged" and same["same_tests"] is True
    assert same["case_delta"]["groups"]["still_passed"]["count"]==2
    c=evidence(ORIGINAL.replace("remaining(5, 2)","remaining(7, 4)"))
    changed=review.compare(a,c)
    assert changed["same_tests"] is False and changed["same_metrics"] is True
    assert changed["quality"]["changed"]==1
    assert changed["verdict"]!="unchanged"


def test_regression_and_missing_cases_take_priority_over_metrics():
    a=evidence()
    worse=evidence(rows=[("test_empty","passed"),("test_partial","failed"),("test_extra","passed")])
    assert review.compare(a,worse)["verdict"]=="regression"
    b=evidence(ORIGINAL.split("def test_partial")[0]+MORE, [("test_empty","passed"),("test_full","passed")], 6)
    assert review.compare(a,b)["verdict"]=="missing"
    b=evidence(ORIGINAL+MORE,[("test_empty","passed"),("test_partial","passed"),("test_full","failed")])
    assert review.compare(a,b)["verdict"]=="new_failures"


def test_incomparable_denominators_evidence_and_scope():
    a=evidence()
    b=evidence(total=7)
    assert review.compare(a,b)["same_metrics"] is None
    assert review.compare(a,b)["verdict"]=="incomparable"
    b=evidence()
    b["summary"]["project_content_sha256"]="3"*64
    assert review.compare(a,b)["verdict"]=="incomparable"
    c=evidence()
    c["summary"]["metrics"]={}
    assert review.compare(a,c)["verdict"]=="unknown"
    d=evidence()
    d["summary"]["project_content_sha256"]=None
    assert review.compare(a,d)["verdict"]=="unknown"
    e=evidence()
    e["sources"]=None
    assert review.compare(a,e)["same_tests"] is None
    assert review.compare(a,e)["verdict"]=="unknown"


def test_real_junit_sibling_total_and_unreliable_skips():
    a = sample([("t", "passed"), ("x", "skipped")])
    b = sample([("t", "skipped"), ("x", "failed")])
    for item in (a, b):
        report = next(iter(item["metrics"].values()))
        report["tests"] = report["test_counts"].pop("total")
        report["parsed_testcases"] = 2
    groups = review.case_delta(a, b)["groups"]
    assert groups["now_skipped"]["count"] == 1
    assert groups["skipped_to_failed"]["count"] == 1
    report["parsed_testcases"] = 3
    assert review.case_delta(a, b)["state"] == "unavailable"
    report["parsed_testcases"] = 2
    report["integrity"] = {"complete": False}
    assert review.case_delta(a, b)["state"] == "unavailable"


def test_changed_failure_or_skip_is_never_reported_unchanged():
    a = evidence(rows=[("test_empty", "passed"), ("test_partial", "failed")])
    b = evidence(rows=[("test_empty", "passed"), ("test_partial", "skipped")])
    assert review.compare(a,b)["same_metrics"] is False
    assert review.compare(a,a)["verdict"] == "still_failing"
    assert review.compare(a,b)["verdict"] == "skipped"


def test_unconfirmed_or_ignored_parameters():
    a = dict(configured_temperature=0, request_temperature=0)
    b = dict(configured_temperature=.7, request_temperature=.7)
    assert review.parameter_changes(a,b)[0]["status"] == "已发送，服务端未完整确认"
    assert review.parameter_changes(a,dict(b,request_temperature=0))[0]["status"] == "配置与实际请求不符"
    c = dict(b,confirmed_temperature=.3)
    assert review.parameter_changes(a,c)[0]["status"] == "服务端确认值与请求不符"
    assert review.parameter_changes(a,dict(configured_temperature=.7))[0]["status"] == "请求证据不足"
    assert review.parameter_changes(a,a) == []


def test_skip_hints_and_independent_test_files():
    samples = {"e.ts": "test.only('a', fn)", "f.mjs": "it.skip('a', fn)",
               "Test.java": " @Disabled\nvoid test(){}",
               "Test.cs": '[Fact(Skip="x")]\nvoid Test() {}',
               "thing_test.go": ' t.Skip("not ready")', "lib.rs": "#[ignore]\nfn sample(){}"}
    report = review.audit_sources(samples, {"prior.java":"class Prior {}"})
    assert report["counts"] == {"skip": 6, "file_removed": 1}
    assert not review.audit_sources({"test.js": "// test.skip('disabled', fn)"})["requires_review"]
    findings = review.audit_sources({FILE: "def test_x():\n    run()\n\ndef test_x():\n    return\n    assert value()\n"})
    assert {"unchecked", "shadowed", "unreachable"} <= findings["counts"].keys()


def test_only_verified_sources_and_bounded_labels(tmp_path):
    file = tmp_path/FILE
    file.parent.mkdir()
    file.write_bytes(ORIGINAL.encode())
    hashes = evidence()["summary"]["executed_sha256"]
    assert review.source_files(tmp_path,hashes)=={FILE:ORIGINAL}
    file.write_bytes(b"changed")
    assert review.source_files(tmp_path,hashes) is None
    assert review.source_files(tmp_path,{"../secret.txt":next(iter(hashes.values()))}) is None
    assert review.digest_text({"case_delta":{"state":"matched"}}).startswith("本轮核对记录不完整")
    assert review.digest_text({}) == ""


def test_recheck_real_execution_immutable_and_stale_bindings(client, project_copy, mock_model, tmp_path):
    from conftest import wait_job
    from test_backend_v31 import _run_basic
    import project_runner as runner
    folder = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, folder, variant="repeat")
    root = next(p for p in folder.rglob(name) if (p/"run.json").exists())
    params = {"runs_dir": str(root.parent)}
    url = f"/api/runs/{name}"
    def detail(**kwargs):
        r = client.get(url, params=dict(params,**kwargs))
        assert r.status_code == 200
        return r.json()
    first = detail()
    assert first["round_review"]["verdict"] == "first"
    old = root / "attempts" / first["attempt"]
    assert (old/"round_review.json").is_file()
    original = (old/"execution_summary.json").read_bytes()
    calls = (root/"model_calls.json").read_bytes()
    target = first["recheck"]
    assert target["summary_sha256"] == hashlib.sha256(original).hexdigest()
    payload = dict(params, expected_test_snapshot=first["test_snapshots"]["original"],
                   test_version="original", defect_limit=0, recheck_of=target)
    def execute(**edits):
        return client.post(url+"/execute",json=dict(payload,**edits))
    assert execute(recheck_of=dict(target,summary_sha256="0"*64)).status_code == 409
    assert execute(recheck_of=dict(target,attempt="../first")).status_code == 422
    assert execute(expected_test_snapshot=None).status_code == 409
    req = root/"requirements.txt"
    raw = req.read_bytes()
    req.write_bytes(b"different")
    assert execute().status_code == 409
    req.write_bytes(raw)
    saved = root.parent/"comparison"
    saved.mkdir()
    runner.save_baseline(saved, runner.baseline_pointer(root))
    assert runner.resolve_baseline(saved) == old
    start = execute()
    assert start.status_code == 200, start.text[:200]
    job = wait_job(client,start.json()["id"])
    assert job["status"] == "succeeded", job.get("error")
    second = detail()
    assert second["attempt"] != first["attempt"]
    assert second["round_review"]["repeat"]["state"] == "equal"
    assert second["round_review"]["repeat"]["attempt"] == old.name
    assert (old/"execution_summary.json").read_bytes() == original
    assert (root/"model_calls.json").read_bytes() == calls
    assert runner.resolve_baseline(saved) == old
    (old/"execution_summary.json").write_bytes(original+b"\n")
    assert runner.resolve_baseline(saved) is None
    assert detail()["round_review"]["repeat"]["state"] == "unknown"


def test_net_pass_gain_does_not_allow_old_failure_or_ambiguous_repair(tmp_path):
    from utt import test_repair
    before = tmp_path/"one"
    after = tmp_path/"two"
    before.mkdir()
    after.mkdir()
    parent = sample([("a","passed"), ("b","failed"), ("c","failed")])
    (before/"execution_summary.json").write_text(json.dumps(parent), encoding="utf8")
    counts = {"total": 3, "passed": 1, "failed": 2}
    candidate = {"total": 3, "passed": 2, "failed": 1}
    decision = test_repair._is_improvement(counts, candidate)
    assert decision[0]
    def check(rows):
        (after/"execution_summary.json").write_text(json.dumps(sample(rows)), encoding="utf8")
        return test_repair._verify_transitions(before, after, counts, {}, decision)
    assert not check([("a","failed"), ("b","passed"), ("c","passed")])[0]
    assert not check([("x","passed"), ("b","passed"), ("c","failed")])[0]
    assert not check([("a","passed"), ("b","passed"), ("b","failed")])[0]
    assert check([("a","passed"), ("b","passed"), ("c","failed")])[0]
    assert test_repair._verify_transitions(before, after, {"total":0},{}, decision) == decision


def test_equal_coverage_can_hide_swapped_targets_and_incomplete_gaps():
    a, b = evidence(), evidence()
    def feedback(line):
        file = {"file":"src/seats.py", "report_id":"r"}
        return {"coverage_totals":[dict(file,kind="行",covered=5,total=6)],
                "coverage_gaps":[dict(file,line=line,source="sensitive input")]}
    a["feedback"], b["feedback"] = feedback(3), feedback(5)
    report = review.compare(a,b)
    assert report["same_metrics"] is True and report["verdict"] == "moved"
    locations = report["gap_delta"][0]
    assert locations["appeared"]["examples"][0]["line"] == 5
    assert locations["disappeared"]["examples"][0]["line"] == 3
    assert "sensitive" not in json.dumps(report)
    b["feedback"]["coverage_gaps"] = []
    assert not review.compare(a,b)["gap_delta"]
    b["feedback"] = feedback(3)
    for row in b["feedback"].values():
        row[0]["file"] = "src/other.py"
    assert review.compare(a,b)["verdict"] == "incomparable"


def test_project_suite_green_does_not_confirm_generated_cases():
    a, b = evidence(), evidence()
    for side in (a,b):
        side["score"]["metric_states"]["tests"] = "measured"
        side["score"]["test_count_audit"] = {"generated_case_counts": None}
    assert review.compare(a,b)["same_metrics"] is None
    for side in (a,b):
        side["score"]["test_count_audit"]["generated_case_counts"] = {
            "passed": 1, "failed": 0, "errors": 0, "skipped": 0}
    report = review.compare(a,b)
    assert report["same_metrics"] is True
    assert next(row for row in report["metrics"] if row["key"]=="generated")["before"] == [1,1]
    b["score"]["test_count_audit"]["generated_case_counts"]["passed"]=2
    assert review.compare(a,b)["same_metrics"] is False


def test_repeated_attempt_without_external_baseline_checks_previous_edits(tmp_path):
    base = tmp_path / "trial" / "attempts"
    def write(n, code, rows):
        sub = base / f"run-{n:03d}-reviewed-20261228"
        folder = sub / "executed_tests/tests"
        folder.mkdir(parents=True)
        (folder/"test_seats.py").write_bytes(code.encode())
        summary = evidence(code=code, rows=rows)["summary"]
        (sub/"execution_summary.json").write_text(json.dumps(summary), encoding="utf8")
        return sub
    first=write(1, ORIGINAL, [("test_empty","passed"),("test_partial","passed")])
    second=write(2, ORIGINAL.replace(" == 3"," == 4"),[("test_empty","passed"),("test_partial","failed")])
    report = review.analyze_attempt(second)
    assert report["reference_kind"] == "previous" and report["reference_attempt"]==first.name
    assert report["verdict"]=="regression" and report["quality"]["changed"]==1
    assert report["repeat"] is None
    assert "原通过 2" in review.digest_text(report)


def test_comparison_exports_never_substitute_a_later_rerun(client, project_copy, mock_model, tmp_path):
    from conftest import wait_job
    from test_backend_v31 import _run_basic
    folder = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, folder, variant="export")
    root = next(p for p in folder.rglob(name) if (p/"run.json").exists())
    params = {"runs_dir": str(root.parent)}
    query = dict(params, experiments=name)
    def compare(**edits):
        return client.get("/api/compare", params=dict(query, **edits))
    shown = compare().json()
    first = shown["experiments"][0]["attempt"]
    settings = json.loads((root/"attempts"/first/"execution_summary.json").read_text("utf8"))["settings"]
    assert shown["experiments"][0]["listing"]["mutation_command_empty"] is (settings.get("mutation_command") == [])
    stamp = shown["comparison_sha256"]
    shared = compare(format="json", download=True, expected_comparison=stamp).json()
    assert "runs_dir" not in shared and "listing" not in shared["experiments"][0]
    assert shared["experiments"][0]["comparison_role"] == ""
    assert compare(format="json", download=True, expected_comparison="bad").status_code == 422
    for fmt in ("csv", "md", "json"):
        assert compare(format=fmt, expected_comparison=stamp).status_code == 200
    run = client.post(f"/api/runs/{name}/execute", json=dict(params, test_version="original", defect_limit=0))
    assert wait_job(client, run.json()["id"])["status"]=="succeeded"
    latest = compare().json()
    assert latest["experiments"][0]["attempt"] != first
    for fmt in ("csv", "md", "json"):
        stale = compare(format=fmt, expected_comparison=stamp)
        assert stale.status_code == 409, "another run was returned under an earlier selection"
        assert "重新对比" in stale.text and "content-disposition" not in stale.headers
        assert compare(format=fmt, expected_comparison=latest["comparison_sha256"]).status_code == 200


def test_shared_comparison_omits_navigation_and_does_not_fill_in_unknown_deltas():
    from backend import comparison_export as exp
    payload = {"runs_dir": "/tmp/fixture/local space",
               "experiments":[{"attempt":"r1", "listing":{"path":r"Q:\fixtures\Anon\old"}},
                              {"attempt":"r2", "failure_reason":"failed at /tmp/fixture/project name/log.txt",
                               "project_dir":"/opt/demoproj", "extra":r"at Q:\fixtures\Anon\my repo\sample.py",
                               "evidence": ["src/test_seats.py", "5/6"]}],
               "pairwise":{"round_review":{"verdict":"unknown", "case_delta":{"state":"unavailable"}}}}
    exported = exp.shareable(payload)
    assert payload["experiments"][0]["listing"] and "runs_dir" in payload
    assert "runs_dir" not in exported and "listing" not in exported["experiments"][0]
    body = json.dumps(exported, ensure_ascii=False)
    assert not any(x in body for x in ["Anon", "/tmp", "my repo", "project name", "/opt"])
    assert exported["experiments"][1]["evidence"] == ["src/test_seats.py", "5/6"]
    cells = dict(zip(exp.EXTRA_COLUMNS, exp.additional_cells(exported, exported["experiments"][1]), strict=True))
    assert cells["case_delta_state"] == "unavailable"
    assert cells["delta_new_failed"] is None and cells["delta_regressed"] is None
    assert exp.spreadsheet_cell(-0.25) == -0.25
    for label in ("=1+1", "\t@field", "\ufeff +value", " -name", "＝1"):
        assert exp.spreadsheet_cell(label) == "'" + label


def test_shared_batch_has_order_but_no_false_pair_assignment():
    from backend import comparison_export as exp
    snapshot = exp.shareable({"experiments": [{"name":n} for n in "abc"]})
    for i,row in enumerate(snapshot["experiments"], 1):
        assert row["comparison_role"] == "" and row["comparison_position"] == i
        values = dict(zip(exp.EXTRA_COLUMNS, exp.additional_cells(snapshot, row), strict=True))
        assert values["review_verdict"] is None and values["delta_new_failed"] is None


def test_native_redundant_or_constant_assertions_are_detected_without_compiling():
    samples = {
        "web.test.ts": ("expect(actual).toStrictEqual(actual);", "expect(true).toBeTruthy();"),
        "web.test.cjs": ("assert.deepStrictEqual(answer, answer)", "assert.ok(true)"),
        "Test.java": ("Assertions.assertEquals(result, result);", "assertTrue(true);"),
        "Test.cs": ("Assert.AreEqual(total, total);", "Assert.True(true);"),
        "size_test.go": ("require.Equal(t, got, got)", "assert.True(t, true)"),
        "lib.rs": ("assert_eq!(answer, answer);", "assert!(true);"),
    }
    for file, (self_check, constant) in samples.items():
        report = review.audit_sources({file: self_check + "\n" + constant})
        assert report["counts"] == {"self_compare": 1, "constant": 1}, file
        assert [f["line"] for f in report["findings"]] == [1, 2], file
    assert review.audit_sources({"Test.java":"assertEquals(\n  result,\n result\n );"})["counts"] == {"self_compare":1}
    assert review.audit_sources({"v.tsx":"expect(actual).toBe(expected);"})["counts"] == {}


def test_native_comments_strings_and_real_assertions_are_not_flags():
    files = {
        "Test.java": '/*\n @Disabled\n assertEquals(x, x);\n*/\nassertEquals(0, result);',
        "Test.cs": 'var s = "Assert.Equal(x, x);";\nAssert.True(condition);',
        "web.ts": "const data = " + chr(96) + "\ntest.only('case',fn);\nexpect(v).toBe(v);\n" + chr(96) +
                  "\nexpect(input).not.toBe(input);\nexpect(first).toEqual(first2);",
        "size_test.go": 'require.Equal(t, expected, got)\n// t.Skip("not called")',
        "lib.rs": '// assert_eq!(v, v);\nassert_eq!(v, 42);',
        "other.mjs": 'assert.equal("old", "new");\nexpect(value).toBe(value2);',
    }
    assert not review.audit_sources(files)["requires_review"]
    assert review.audit_sources({"web.ts":"it('sample', () => {}); test.only('next', fn)"})["counts"] == {"skip": 1}
    assert review.audit_sources({"Test.java":"/*disabled*/ @Disabled\nvoid test() {}"})["counts"] == {"skip": 1}


def test_python_oracle_reuses_same_computation_without_independent_expectation():
    code = ("def test_auto():\n    expected = amount(5, 2)\n    actual = amount(5, 2)\n"
            "    assert actual == expected\n")
    findings = review.audit_sources({FILE:code})["findings"]
    assert [(f["code"], f["line"]) for f in findings] == [("same_call", 4)]
    for other in (code.replace("expected = amount(5, 2)", "expected = 3"),
                  code.replace("actual = amount(5, 2)", "actual = amount(7, 4)"),
                  code.replace("    actual =", "    expected = 3\n    actual ="),
                  code.replace("    actual =", "    adjust_state()\n    actual =")):
        assert not review.audit_sources({FILE:other})["requires_review"]
    alias = "def test_x(self):\n    got = subject(3)\n    self.assertEqual(got, subject(3))\n"
    assert review.audit_sources({FILE:alias})["counts"] == {"same_call":1}


def test_execution_scope_tracks_the_selected_attempt_across_pages(client, project_copy, mock_model, tmp_path):
    from test_backend_v31 import _run_basic
    import csv, io
    runs = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, runs, variant="scope")
    root = next(p for p in runs.rglob(name) if (p/"run.json").exists())
    es_file, = root.glob("attempts/run-*/execution_summary.json")
    es = json.loads(es_file.read_bytes())
    params = {"runs_dir": str(root.parent)}
    selected = dict(params, experiments=name)
    for flag, label in (("all", "按项目命令"), ("generated_only", "仅生成文件"), ("unverified-field", "范围未核实")):
        es_file.write_text(json.dumps(dict(es, test_scope=flag)), encoding="utf-8")
        expected = flag if flag != "unverified-field" else None
        def get(path, **params):
            r = client.get("/api/"+path, params=params)
            assert r.status_code == 200
            return r
        listing = get("runs", **params).json()["experiments"][0]
        detail = get("runs/"+name, **params).json()
        row = get("compare", **selected).json()["experiments"][0]
        summary = get("export/run/"+name, format="summary", **params).json()
        for item in (listing, detail, row):
            assert item["test_scope"] == expected
        assert summary["test_scope"] == (expected or "unknown")
        assert "unverified-field" not in json.dumps(summary)
        text = get("compare", format="csv", **selected).content.decode("utf-8-sig")
        exported, = list(csv.DictReader(io.StringIO(text)))
        assert exported["test_scope"] == (expected or "")
        assert label in get("compare", format="md", **selected).text
        assert label in get("export/run/"+name, format="markdown", **params).text
        text = get("export/run/"+name, format="csv", **params).content.decode("utf-8-sig")
        assert dict(line for line in csv.reader(io.StringIO(text)) if len(line)==2)["test_scope"] == (expected or "")


_GUID_OLD = "0940d8e4-dbef-4f27-8185-f2abeea5a65f"
_GUID_NEW = "01084845-8b1b-4b4e-aac9-2936ec25ebca"


def _coverlet_case(run, *, module="Fee", folder="TestResults", line=4, name="coverage.cobertura.xml"):
    sample = evidence()
    base = {"report_id": f"reports/{module}/{folder}/{run}/{name}", "file": "Fee/Tariff.cs"}
    sample["feedback"] = {
        "coverage_totals": [dict(base, kind="行", covered=5, total=6), dict(base, kind="分支", covered=3, total=4)],
        "coverage_gaps": [dict(base, line=line), dict(base, line=2, missing_branch_to=5)],
    }
    return sample


@pytest.mark.parametrize("line, expected", [(4, "unchanged"), (6, "moved")])
def test_coverlet_run_folders_match_in_both_reports_without_touching_evidence(line, expected):
    import project_runner as runner
    a, b = _coverlet_case(_GUID_OLD), _coverlet_case(_GUID_NEW, line=line)
    original = json.dumps([a, b])
    stats = runner.compare_coverage(a["feedback"], b["feedback"])
    assert len(stats) == 2 and all(r["change_percentage_points"] == 0 for r in stats)
    for left, right in ((a, b), (b, a)):
        report = review.compare(left, right)
        assert report["verdict"] == expected and report["same_metrics"] is True
        assert len(report["gap_delta"]) == 2
        assert report["gap_delta"][1]["remain"] == 1
        assert report["gap_delta"][0]["appeared"]["count"] == int(expected == "moved")
        assert _GUID_NEW not in json.dumps(report)
    assert json.dumps([a, b]) == original


@pytest.mark.parametrize("options", [
    {"module": "Other"}, {"folder": "Reports"}, {"name": "custom.xml"}, {"run": "other-run"},
])
def test_coverlet_pairing_does_not_normalize_other_paths(options):
    before = _coverlet_case(_GUID_OLD)
    after = _coverlet_case(**{"run": _GUID_NEW, **options})
    assert review.compare(before, after)["verdict"] == "incomparable"


def test_two_coverlet_reports_in_one_module_cannot_be_greedily_paired():
    before, after = _coverlet_case(_GUID_OLD), _coverlet_case(_GUID_NEW)
    before["feedback"]["coverage_totals"].append({
        "report_id": "reports/Fee/TestResults/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/coverage.cobertura.xml",
        "file": "Fee/Empty.cs", "kind": "行", "covered": 0, "total": 0,
    })
    for a, b in ((before, after), (after, before)):
        report = review.compare(a, b)
        assert report["verdict"] == "incomparable" and report["same_metrics"] is None


def test_coverlet_cannot_borrow_a_gap_from_a_different_report_in_one_attempt():
    a, b = _coverlet_case(_GUID_OLD), _coverlet_case(_GUID_NEW)
    a["feedback"]["coverage_gaps"][0]["report_id"] = b["feedback"]["coverage_gaps"][0]["report_id"]
    assert not any(row["key"] == "line" for row in review.compare(a, b)["gap_delta"])


def test_paired_project_change_keeps_observations_but_neither_direction_claims_comparability():
    a = evidence()
    b = evidence(rows=[("test_empty", "passed"), ("test_partial", "failed")])
    b["summary"]["project_content_sha256"] = "9" * 64
    for left, right, key in ((a, b, "regressed"), (b, a, "recovered")):
        report = review.compare(left, right)
        assert report["verdict"] == "incomparable" and "项目快照不同" in report["conditions"]
        assert report["same_metrics"] is None and report["same_cases"] is False
        assert report["case_delta"]["groups"][key]["count"] == 1 and report["needs_review"]
        assert "比较条件有变化" in review.digest_text(report)


def test_paired_spec_change_cannot_transfer_old_cases_to_an_unrelated_task():
    a = evidence()
    b = evidence(rows=[("test_empty", "passed"), ("test_partial", "failed")])
    for key, value in (("requirements_sha256", "9" * 64), ("project_content_sha256", "3" * 64)):
        b["summary"][key] = value
        for left, right in ((a, b), (b, a)):
            result = review.compare(left, right)
            assert result["verdict"] == "incomparable" and result["same_cases"] is None
            assert result["case_delta"]["state"] == "unavailable" and "groups" not in result["case_delta"]
            assert "需求" in result["case_delta"]["reason"] and "原通过 " not in review.digest_text(result)
            raw = next(row for row in result["metrics"] if row["key"] == "tests")
            assert sorted([raw["before"], raw["after"]]) == [[1, 2], [2, 2]]


@pytest.mark.parametrize("field", ["requirements_sha256", "project_content_sha256", "test_scope"])
def test_paired_legacy_identity_cannot_be_confirmed_by_two_equal_missing_fields(field):
    for bad in (None, "", "private-tag", True, {}):
        a = evidence()
        b = evidence(rows=[("test_empty", "passed"), ("test_partial", "failed")])
        for trial in (b, a):
            trial["summary"][field] = bad
            report = review.compare(a, b)
            assert report["verdict"] == "unknown" and report["same_cases"] is None
            assert report["case_delta"]["state"] == "unavailable" and "groups" not in report["case_delta"]
            assert "private-tag" not in json.dumps(report)
            assert report["same_metrics"] is None


def test_paired_different_test_frameworks_cannot_assign_identical_names():
    a = evidence()
    b = evidence(rows=[("test_empty", "passed"), ("test_partial", "failed")])
    b["summary"]["settings"]["framework"] = "Python / unittest"
    for left, right in ((a, b), (b, a)):
        report = review.compare(left, right)
        assert report["verdict"] == "incomparable"
        assert report["case_delta"]["state"] == "unavailable" and report["same_cases"] is None


def test_paired_archived_tables_reject_changed_inputs_and_preserve_originals(tmp_path):
    a, b = tmp_path / "left", tmp_path / "right"
    a.mkdir()
    b.mkdir()
    assert review.paired_execution_limit(a, b) == ""
    s = evidence()["summary"]
    base = json.dumps(s)
    (a / "execution_summary.json").write_text(base, encoding="utf8")
    for field, label in (("requirements_sha256", "需求"), ("project_content_sha256", "项目快照")):
        for value in (s[field], None, "3" * 64):
            changed = json.dumps({**s, field: value})
            (b / "execution_summary.json").write_text(changed, encoding="utf8")
            for left, right in ((a, b), (b, a)):
                reason = review.paired_execution_limit(left, right)
                assert reason == ("" if value == s[field] else label + ("未核实" if value is None else "不同"))
            assert (b / "execution_summary.json").read_text("utf8") == changed
    assert (a / "execution_summary.json").read_text("utf8") == base


def test_paired_generation_reply_files_and_reviewed_draft_are_separate():
    first, later = evidence(), evidence()
    a, b = first["summary"], later["summary"]
    edited = ORIGINAL.replace("remaining(5, 2)", "remaining(7, 4)")
    first["sources"] = {FILE: edited}
    a["executed_sha256"] = {FILE: hashlib.sha256(edited.encode()).hexdigest()}
    a["model_reply_sha256"] = "a" * 64
    b["model_reply_sha256"] = "b" * 64
    result = review.compare(first, later)
    assert result["same_reply"] is False and result["same_generated_pair"] is True
    assert result["same_generated"] is False and result["same_tests"] is False
    result.update(reference_attempt="run-001", reference_kind="selected")
    text = review.digest_text(result)
    assert "模型回复不同" in text and "两轮生成稿相同" in text
    assert "a"*64 not in text and "b"*64 not in text
    b["model_reply_sha256"] = a["model_reply_sha256"]
    b["generated_sha256"] = {FILE: "7"*64}
    result = review.compare(first, later)
    assert result["same_reply"] is True and result["same_generated_pair"] is False
    assert result["reviewed_diff"] is True


def test_paired_generation_unknown_when_archived_hash_is_missing_or_malformed():
    for invalid in ("", "private-note", None, ["a"*64], 4, hashlib.sha256(b"").hexdigest()):
        trial = evidence()
        trial["summary"].update(prompt_sha256=invalid, model_reply_sha256=invalid, generated_sha256={FILE:"invalid"})
        result = review.compare(trial, trial)
        assert result["same_prompt"] is None and result["same_reply"] is None
        assert result["same_generated_pair"] is None and result["same_generated"] is None
        assert "private-note" not in json.dumps(result)


def test_paired_csv_has_one_target_with_observable_fields_and_no_fabricated_zeros():
    from backend import comparison_export as exp
    first, later = evidence(), evidence()
    later["summary"]["requirements_sha256"] = "7" * 64
    report = review.compare(first, later)
    data = exp.shareable({"experiments": [{"name":"a"}, {"name":"b"}], "pairwise":{"round_review":report}})
    def cells(item):
        return dict(zip(exp.EXTRA_COLUMNS, exp.additional_cells(data, item), strict=True))
    a, b = map(cells, data["experiments"])
    for k in ("same_prompt","same_reply","same_generated_pair","same_generated","same_tests","same_cases","same_metrics","reviewed_diff"):
        assert a["review_"+k] is None and b["review_"+k] is report.get(k)
    assert b["review_same_generated_pair"] is True and b["review_same_reply"] is None
    assert b["delta_regressed"] is None and b["delta_recovered"] is None
    assert b["case_delta_state"] == "unavailable"


def test_paired_command_filter_is_not_a_deleted_or_new_test(tmp_path):
    a = evidence()
    b = evidence(rows=[("test_empty", "passed")])
    b["summary"]["settings"]["test_command"] += ["-k", "test_empty"]
    left, right = tmp_path / "all", tmp_path / "filtered"
    for p, trial in ((left, a), (right, b)):
        p.mkdir()
        (p / "execution_summary.json").write_text(json.dumps(trial["summary"]), encoding="utf8")
    for x, y in ((a, b), (b, a)):
        report = review.compare(x, y)
        assert report["verdict"] == "incomparable" and "测试命令不同" in report["conditions"]
        assert report["case_delta"]["state"] == "unavailable"
        assert report["same_metrics"] is None and report["same_cases"] is None
    assert review.paired_execution_limit(left, right) == "测试命令不同"


def test_paired_report_or_collection_filters_limit_the_case_population():
    for key in ("report_patterns", "test_dirs", "module_roots", "working_directory", "run_exclude"):
        a, b = evidence(), evidence(rows=[("test_empty", "failed")])
        b["summary"]["settings"][key] = ["view"] if key != "working_directory" else "view"
        for x, y in ((a, b), (b, a)):
            report = review.compare(x, y)
            assert report["verdict"] == "incomparable" and report["same_cases"] is None
            assert "groups" not in report["case_delta"]


@pytest.mark.parametrize("field", ["requirements", "test_command", "temperature"])
def test_paired_single_variable_and_metric_eligibility_are_independent(tmp_path, field):
    import project_runner as runner

    pair = []
    for index in range(2):
        attempt = tmp_path / str(index) / "attempts" / "run-001"
        inputs = attempt / "inputs"
        inputs.mkdir(parents=True)
        trial = evidence()
        summary = trial["summary"]
        settings = summary["settings"]
        settings["temperature"] = 0.6 if index and field == "temperature" else 0.1
        if index and field == "test_command":
            settings["test_command"] += ["-k", "test_empty"]
        text = b"changed" if index and field == "requirements" else b"base"
        summary["requirements_sha256"] = hashlib.sha256(text).hexdigest()
        (inputs / "requirements.txt").write_bytes(text)
        (inputs / "run.json").write_text(json.dumps(settings), encoding="utf8")
        (attempt / "execution_summary.json").write_text(json.dumps(summary), encoding="utf8")
        pair.append((attempt, dict(trial["score"], passed=2-index, use_cases=2)))
    for (a, first), (b, second) in (pair, pair[::-1]):
        report = runner.compare_experiments(a,b,before_card=first,after_card=second)
        assert report["config_primary_changes"] == [field]
        assert report["config_single_variable_ok"]
        note = runner._comparison_config_note(report)
        assert "符合实践 3 的单变量对照" in note
        measured = next(row for row in report["rows"] if row["key"] == "passed")
        if field == "temperature":
            assert abs(measured["change"]) == 1 and measured["status"] == "可比"
        else:
            assert measured["change"] is None and measured["status"].startswith("不可比")
            assert "指标" in note


@pytest.mark.parametrize("before,after", [
    ("assert calc(5, 2) == 4", "assert calc(5, 2) > 0"),
    ("assert f(2) == 4", "assert 0 < f(2) < 8"),
    ("assert 4 == count", "assert 0 < count"),
    ("assert count == -3", "assert count <= -1"),
    ("assert count == 3", "assert count >= 3"),
    ("assert count == 3", "assert count != 0"),
    ("assert lookup() == 'valid'", "assert lookup() is not None"),
    ("assert data[0] == 3", "assert data[0]"),
    ("self.assertEqual(3, calc(5, 2))", "self.assertGreater(calc(5, 2), 0)"),
    ("self.assertEqual(count, 4)", "self.assertTrue(count > 0)"),
    ("self.assertEqual(count, 4)", "self.assertIsNotNone(count)"),
])
def test_oracle_less_specific_assertion_is_flagged_without_showing_values(before, after):
    header = "class TestSeat:\n    def test_count(self):\n        "
    result = review.audit_sources({FILE: header + after}, {FILE: header + before})
    details = [row for row in result["findings"] if row["code"] == "relaxed"]
    assert len(details) == 1 and details[0]["line"] == 3
    assert details[0]["test"] == "TestSeat.test_count" and result["requires_review"]
    assert "放宽" in details[0]["message"] and "calc(" not in str(result) and "'valid'" not in str(result)


@pytest.mark.parametrize("before,after", [
    ("assert f(2) == 4", "assert f(2) == 3"),      # genuine correction
    ("assert f(2) == 4", "assert f(3) > 0"),        # another input
    ("assert f(2) == 4", "assert f(2) > 4"),        # excludes old value
    ("assert f(2) == 4", "assert f(2) != 4"),
    ("assert f(2) == 0", "assert f(2)"),            # excludes zero
    ("assert f(2) == 4", "assert f(2) > 0\n    assert f(2) == 4"),
    ("assert f(2) > 0", "assert f(2) == 4"),        # narrowing
    ("assert f(2) == expected()", "assert f(2) > 0"),
    ("assert f(2) == 4", "assert f(2) >= limit()"),
    ("a = f(2)\n    assert a == 4", "a = f(3)\n    assert a > 0"),
    ("self.assertEqual(x, 4)", "self.assertEqual(x, 3)"),
])
def test_oracle_does_not_guess_a_change_in_strength(before, after):
    header = "def test_count():\n    "
    result = review.audit_sources({FILE: header + after}, {FILE: header + before})
    assert result["counts"].get("changed") == 1
    assert "relaxed" not in result["counts"]


def test_oracle_recovery_with_a_weaker_check_is_not_a_verified_repair():
    old = evidence(ORIGINAL.replace("== 3", "== 4"), [("test_empty", "passed"), ("test_partial", "failed")])
    good = review.compare(old, evidence())
    weak = review.compare(old, evidence(ORIGINAL.replace("== 3", "> 0")))
    assert good["case_delta"] == weak["case_delta"]
    assert good["case_delta"]["groups"]["recovered"]["count"] == 1
    assert good["verdict"] == "changed" and "relaxed" not in good["quality"]["counts"]
    assert weak["verdict"] == "risk" and weak["quality"]["counts"]["relaxed"] == 1
    assert "放宽" in review.digest_text(weak) and weak["needs_review"]


@pytest.mark.parametrize("replacement", [
    "assert charge(5) in (10, 11)",
    "assert charge(5) in [11, 10, 12]",
    "assert charge(5) in {11, 12}",
    "self.assertIn(charge(5), (10, 11))",
    "self.assertTrue(10 <= charge(5) <= 11)",
    "assert 9 <= charge(5) <= 11",
    "assert 9 < charge(5) < 12",
    "assert 10 <= charge(5) < 12",
    "assert 11 >= charge(5) > 8",
    "assert 13 > charge(5) >= 11",
])
def test_oracle_alternative_allows_original_bad_value_and_another_value(replacement):
    def script(line):
        return {FILE: "def test_amount(self):\n    " + line}
    r = review.audit_sources(script(replacement), script("assert charge(5) == 11"))
    assert r["counts"] == {"changed": 1, "relaxed": 1}
    assert next(item for item in r["findings"] if item["code"] == "relaxed")["line"] == 2


@pytest.mark.parametrize("replacement", [
    "assert charge(5) in (11,)",
    "assert charge(5) in (11, 11)",
    "assert charge(5) in (11, 11.0)",
    "assert charge(5) in (9, 10)",
    "assert charge(5) in [11, dynamic()]",
    "assert charge(5) in [11, *values]",
    "assert charge(5) not in (0, 10)",
    "assert 10 < charge(5) < 12",
    "assert 12 > charge(5) >= 11",
    "assert 11 <= charge(5) <= 11",
    "assert 9 < charge(5) < 11",
    "assert 11 > charge(5) >= 9",
    "assert 8 < charge(5) > 11",
    "assert 9 <= charge(6) <= 11",
    "assert a <= charge(5) <= 11",
    "assert 9 <= charge(5) <= 11.5",
    "assert charge(5) <= 10",
])
def test_oracle_avoid_singletons_exclusions_and_unverified_ranges(replacement):
    def script(line):
        return {FILE: "def test_amount():\n    " + line}
    r = review.audit_sources(script(replacement), script("assert charge(5) == 11"))
    assert r["counts"] == {"changed": 1}


def test_comparison_defect_counts_are_bounded_aggregate_values():
    from backend import runner_bridge
    data = {"defect": {"detected": 0, "judged": 3, "injected": 4,
                       "rate": 0, "cases": [{"file": "sample.py"}]}}
    assert runner_bridge._defect_counts(data) == {"detected": 0, "judged": 3, "injected": 4}
    assert runner_bridge._defect_counts({}) == {}
    assert runner_bridge._defect_counts({"defect": {"judged": -1, "injected": True, "detected": 2**55}}) == {}


@pytest.mark.parametrize("raw, expected", [
    ({"原项目基线": {"exit_code": 1}}, "已跳过（原项目基线未通过）"),
    ({"基线测试": {"exit_code": 1}}, "已跳过（原项目基线未通过）"),
    ({"原项目基线": {"exit_code": 0}, "基线测试": {"exit_code": 1}}, "已跳过（未记录原因）"),
])
def test_mutation_skip_uses_current_baseline_title(raw, expected):
    from backend import comparison_export as exp
    row = {"metric_states": {"mutation": "not_executed"},
           "execution_summary": {"stages": {**raw, "变异测试": {"status": "已跳过"}}}}
    assert exp.mutation_note(row) == expected


def test_mutation_tool_unavailable_in_summary_and_export():
    from backend import comparison_export as exp, system_service
    reason = "变异测试阶段证据不可用（变异工具不可用，退出码 1）"
    row = {"metric_states": {"mutation": "execution_failed"},
           "metric_details": {"mutation": {"reason": reason}}}
    assert exp.mutation_note(row) == "未找到变异工具"
    assert system_service._metric_summary(row)["mutation_reason_code"] == "tool_missing"
    assert exp.mutation_reason_code(dict(row, stages=[{"key": "mutation", "diagnosis": "超时"}])) == "timeout"
    assert exp.mutation_reason_code(dict(row, metric_states={"mutation": "measured"})) == "measured"
    row["execution_summary"] = {"stages": {"变异测试": {"diagnosis": "变异工具不可用"}}}
    row["metric_details"]["mutation"]["reason"] = "超时"
    assert exp.mutation_reason_code(row) == "tool_missing"


def test_exported_mutation_reason_survives_removing_private_fields():
    from backend import comparison_export as exp
    base = {"attempt": "one", "metric_states": {"mutation": "not_executed"},
            "test_counts": {"failed": 1, "errors": 0}}
    rows = [
        dict(base, listing={"attempt": "one", "mutation_skipped": True}),
        dict(base, listing={"attempt": "one", "mutation_command_empty": True}),
        dict(base, listing={"attempt": "two", "mutation_skipped": True, "mutation_command_empty": True}),
        dict(base, listing={"attempt": "two", "mutation_skipped": True},
             metric_details={"mutation": {"reason": "变异测试阶段证据不可用（已跳过，退出码 None）"}}),
        dict(base, metric_states={"mutation": "execution_failed"},
             metric_details={"mutation": {"reason": "超时 private-note"}}),
        dict(base, metric_states={"mutation": "measured"}, listing={"attempt": "one", "mutation_skipped": True}),
    ]
    original = json.dumps(rows)
    shared = exp.shareable({"experiments": rows})
    assert json.dumps(rows) == original
    assert all("listing" not in row for row in shared["experiments"])
    notes = [r["mutation_note"] for r in shared["experiments"]]
    assert notes == ["已跳过（1 条测试失败）", "未执行（没有设置变异测试命令）", "未执行（未记录原因）",
                     "已跳过（1 条测试失败）", "变异测试超时", ""]
    for row in shared["experiments"]:
        cells = dict(zip(exp.EXTRA_COLUMNS, exp.additional_cells(shared, row), strict=True))
        assert cells["mutation_note"] == row["mutation_note"]


def test_report_export_starts_with_results_and_explains_skips():
    from backend import system_service, runner_bridge
    import csv
    import io
    row = {"name": "pair", "attempt": "r2", "metric_states": {"mutation": "not_executed",
           "tests": "measured", "line_coverage": "measured", "branch_coverage": "zero",
           "defect_injection": "disabled"}, "test_counts": {"total": 4, "passed": 2, "errors": 0,
           "failed": 1, "skipped": 1}, "execution_summary": {"settings":{"mutation_command":["mutmut"]}},
           "stages": [{"key":"mutation", "status":"已跳过", "detail":"private-note"}],
           "run_json": {"mutation_command": []}, "scorecard": {"use_cases":4, "passed":2,
           "coverage_unit":"statement", "line_covered": 3, "line_total": 4, "branch_covered":0, "branch_total":2}}
    note = "已跳过（1 条测试失败）"
    def single(fmt):
        return system_service.export_experiment_detail(row, fmt)[2]
    md = single("markdown")
    assert note in md.split("配置组")[0] and "3/4" in md and "0/2" in md and "语句" in md
    assert json.loads(single("json"))["mutation_note"] == note
    assert ["mutation_note", note] in list(csv.reader(io.StringIO(single("csv"))))
    minimal = single("summary")
    assert "private-note" not in minimal and json.loads(minimal)["mutation_reason_code"] == "tests_failed"
    one = {k:v for k,v in row.items() if k in ("name","attempt","test_counts","metric_states")}
    one.update(row["scorecard"], listing={"attempt":"r2","mutation_skipped":True})
    other = dict(one, name="later", attempt="r3", listing={"attempt":"r3","mutation_command_empty":True})
    data = {"count":2, "experiments":[one,other]}
    def pair(fmt):
        return runner_bridge.export_comparison(None, ["pair","later"], fmt, checked_data=data)[2]
    text = pair("md")
    before_details = text.split("<details>")[0]
    assert note in before_details and "没有设置变异测试命令" in before_details
    assert "2/4" in before_details and "3/4" in before_details
    assert "<details>" in text and "指标来源" in text and "</details>" in text
    for records in (list(csv.DictReader(io.StringIO(pair("csv")))), json.loads(pair("json"))["experiments"]):
        assert [r["mutation_note"] for r in records] == [note,"未执行（没有设置变异测试命令）"]


def test_export_does_not_present_stale_numbers_or_copy_diagnostics_into_summary():
    from backend import comparison_export as exp, system_service
    row = {"name": "tmp", "attempt":"r2", "test_counts":{"failed": True, "errors": -3},
           "metric_states": {"mutation":"not_executed", "line_coverage":"execution_failed"},
           "stages":[{"key":"mutation","skipped":True,"detail":"private-note"}],
           "scorecard":{"line_covered":37, "line_total":59}}
    assert exp.mutation_note(row) == "已跳过（未记录原因）"
    short = system_service.export_experiment_detail(row, "markdown")[2].split("配置组")[0]
    assert "37/59" not in short and "private-note" not in short
    assert "private-note" not in system_service.export_experiment_detail(row, "summary")[2]
    row.update(stages=[], run_json={"mutation_command":[]})
    assert exp.mutation_note(row) == "未执行（未记录原因）"
    row.update(metric_states={"mutation":"disabled"})
    assert exp.mutation_note(row) == "已关闭"


def test_exported_defect_samples_need_consistent_measured_counts():
    from backend import comparison_export as exp
    def columns(state, **counts):
        data = exp.shareable({"experiments": [{"metric_states":{"defect_injection":state},
                                              "defect_counts":counts}]})
        values = dict(zip(exp.EXTRA_COLUMNS, exp.additional_cells(data, data["experiments"][0]), strict=True))
        return tuple(values["defect_"+k] for k in ("detected","judged","injected"))
    assert columns("measured", detected=2, judged=3, injected=4) == (2, 3, 4)
    assert columns("zero", detected=0, judged=3) == (0, 3, None)
    assert columns("disabled", detected=1, judged=2) == (None,) * 3
    assert columns("measured", detected=True, judged=2) == (None,) * 3
    assert columns("measured", detected=3, judged=2) == (None,) * 3
    assert columns("measured", detected=2, judged=3, injected=2) == (None,) * 3


@pytest.mark.parametrize("filename, source, blocks, assertions", [
    ("test_case.py", '"""\ndef test_doc():\n    assert False\n"""\ndef test_live():\n    assert True', 1, 1),
    ("case_test.go", '/*\nfunc TestDead(t *testing.T) {t.Fatal()}\n*/\n'
                     'func TestLive(t *testing.T) {if false {t.Fatal()}}', 1, 1),
    ("case.js", '/*\ntest("dead", () => assert.fail());\n*/\ntest("ok", () => assert.ok(true));', 1, 1),
    ("case.ts", 'test("a", () => assert.ok(true)); test("b", () => assert.ok(true));', 2, 2),
    ("case.js", 'test.skip("a", () => assert.ok(true));\ntest("b", () => assert.ok(true));', 2, 2),
    ("case.mjs", 'it("a", () => { assert.ok(/x/.test("x")); }); it.only("b", () => {});', 2, 1),
    ("case.tsx", 'const label = "test(\'x\', () => {})";\n// it("fake", () => {})', 0, 0),
    ("case.js", 'describe("g", () => { test("a", () => {}); test("b", () => {}); });', 2, 0),
])
def test_static_declarations_exclude_comments_and_count_inline_sites(filename, source, blocks, assertions):
    import project_runner as runner
    rows = [(filename, source)]
    origin = runner.test_origin_breakdown(rows)
    assert sum(origin["tests"].values()) == blocks
    assert sum(origin["assertions"].values()) == runner.assertion_count(rows) == assertions
    counts = runner.static_test_counts({"assertions": assertions, "test_origin": origin,
                                        "generated_use_cases": blocks})
    assert counts["static_test_blocks"] == (blocks or None)
    assert counts["static_assertions_per_block"] == (round(assertions / blocks, 2) if blocks else None)
