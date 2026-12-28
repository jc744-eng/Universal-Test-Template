"""A36-01: check actual attempt snapshots, automatic files and both export directions."""
import json

import pytest
import project_runner as runner
from conftest import wait_job
from test_backend_v31 import _run_basic, reply_text, FAIL_TEST


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _check_pair_downloads(client, args, full, folder):
    import csv
    import io
    stamp = full["comparison_sha256"]
    attempts = [v["attempt"] for v in full["experiments"]]
    assert full["runs_dir"] == str(folder)  # navigation remains backward compatible
    for fmt in ("csv", "json", "md"):
        request = dict(args, format=fmt, download="true", expected_comparison=stamp)
        resp = client.get("/api/compare", params=request)
        assert resp.status_code == 200
        assert "attachment" in resp.headers.get("content-disposition", "")
        body = resp.content.decode("utf-8-sig")
        assert str(folder) not in body.replace("\\\\", "\\")
        assert stamp in body and all(name in body for name in attempts)
        if fmt == "md":
            assert "执行轮次" in body and "对比位置" in body
            continue
        if fmt == "json":
            exported = resp.json()
            assert "runs_dir" not in exported
            assert exported["pairwise"]["round_review"]["verdict"] == full["pairwise"]["round_review"]["verdict"]
            rows = exported["experiments"]
            assert not any("listing" in row for row in rows)
        else:
            rows = list(csv.DictReader(io.StringIO(body)))
            assert all(row["comparison_sha256"] == stamp for row in rows)
            delta = full["pairwise"]["round_review"]["case_delta"]
            assert rows[1]["case_delta_state"] == delta["state"] == "matched"
            for k, item in delta["groups"].items():
                assert rows[0]["delta_"+k] == ""  # only the target carries the delta
                assert int(rows[1]["delta_"+k]) == item["count"]
        assert [row["attempt"] for row in rows] == attempts
        assert [row["comparison_role"] for row in rows] == ["base", "target"]
        assert [int(row["comparison_position"]) for row in rows] == [1, 2]


@pytest.mark.parametrize("case", ["revision", "requirements", "mixed", "temperature", "timeout", "metadata"])
def test_reports(client, project_copy, mock_model, tmp_path, case):
    root = tmp_path / "runs"
    revision = case == "revision"
    base, _, _ = _run_basic(client, mock_model, project_copy, root, variant="Base",
                            **({"content": FAIL_TEST} if revision else {}))
    folder = next(root.rglob(base)).parent
    opts = {"runs_dir": str(folder)}
    edits = {
        "revision": {}, "requirements": {"requirements": "Include division by zero."},
        "mixed": {"requirements": "Include division by zero.", "temperature": 0.6},
        "temperature": {"temperature": 0.6}, "timeout": {"api_timeout": 45},
        "metadata": {"model_tag": "different"},
    }[case]
    expected = set(edits) & {"requirements", "temperature"}
    eligible = case in {"requirements", "temperature"}
    mock_model.push({"stream": True, "content": reply_text()})
    if revision:
        url = f"/api/runs/{base}/revise"
        payload = dict(opts, revision_variant="Update", revision_goal="Check edge cases.",
                       defect_limit=0, draft_only=False)
    else:
        payload = dict(opts, baseline_run=base, overrides=edits, strict_single_variable=eligible)
        preview = client.post("/api/config/inherit", json=payload).json()["audit"]
        assert preview["ok"] and set(preview["changed_primary"]) == expected
        url = "/api/runs/start"
        payload["variant"] = "Comparison"
    start = client.post(url, json=payload)
    assert start.status_code == 200, start.text[:240]
    job = wait_job(client, start.json()["id"])
    assert job["status"] == "succeeded"
    child = job["result"]["experiment"]
    if revision:
        # This reply replaces test_divide_wrong with a differently named
        # passing case. It needs a reviewed, explicit execution.
        assert job["result"]["review_required"] and job["result"]["draft_only"]
        assert not list((folder / child / "attempts").glob("run-*"))
        detail = client.get(f"/api/runs/{child}", params=opts).json()
        assert detail["draft_review"]["removed"] == 1
        run = client.post(f"/api/runs/{child}/execute", json=dict(
            opts, defect_limit=0, expected_test_snapshot=detail["test_snapshots"]["original"]))
        assert run.status_code == 200, run.text[:240]
        assert wait_job(client, run.json()["id"])["status"] == "succeeded"
        detail = client.get(f"/api/runs/{child}", params=opts).json()
        assert detail["round_review"]["case_delta"]["groups"]["missing_other"]["count"] == 1
        assert "模块范围不同" not in detail["round_review"]["conditions"]
    def attempt(name):
        directory, = (p for p in (folder/name/"attempts").glob("run-*") if p.is_dir())
        return directory
    a, b = attempt(base), attempt(child)
    assert ((a/"inputs/requirements.txt").read_bytes() !=
            (b/"inputs/requirements.txt").read_bytes()) == ("requirements" in expected)
    if revision:
        assert "Check edge cases." in (b/"inputs/prompt.txt").read_text(encoding="utf8")
    results = [read_json(b/"comparison.json")]
    reports = [(b/"Comparison_Analysis.md").read_text(encoding="utf8")]
    for left, right in ((base, child), (child, base)):
        args = dict(opts, experiments=left + "," + right)
        full = client.get("/api/compare", params=dict(args, format="json")).json()
        pair = full["pairwise"]
        if revision:
            _check_pair_downloads(client, args, full, folder)
        exported = client.get("/api/compare", params=dict(args, format="md"))
        assert exported.status_code == 200 and pair["markdown"] in exported.text
        reports.extend([pair["console"], pair["markdown"], exported.text])
        results.append(runner.compare_experiments(attempt(left), attempt(right)))
    print(case, [(r["config_primary_changes"], r["config_single_variable_ok"]) for r in results])
    for result in results:
        assert set(result["config_primary_changes"]) == expected
        assert result["config_single_variable_ok"] is eligible
    for report in reports:
        assert ("符合实践 3 的单变量对照" in report) == eligible
        assert ("需求正文" in report) == ("requirements" in expected)
        if revision:
            assert "反馈" in report and "人工改进目标" in report
        if case == "mixed":
            assert "不能归因到单个因素" in report
        if case in ("timeout","metadata"):
            assert ("运行控制" if case == "timeout" else "元数据") in report


def make_attempt(tmp_path, name, config, text):
    path = tmp_path / name / "attempts" / "run-test"
    inputs = path / "inputs"
    inputs.mkdir(parents=True)
    (inputs/"run.json").write_text(json.dumps(config), encoding="utf8")
    if text is not None:
        (inputs/"requirements.txt").write_bytes(text)
    # Mutable experiment-level data must never be substituted for this attempt.
    (path.parent.parent/"requirements.txt").write_text("later", encoding="utf8")
    return path


@pytest.mark.parametrize("text,inline,known", [
    (None, {}, False), (b"\xff", {}, False), (b"same", {"requirements":"conflict"}, False),
    (b"", {}, True), (None, {"requirements":""}, True), (None, {"requirements_text":"same"}, True),
    (b"same", {"requirements":"same"}, True),
])
def test_missing_vs_empty(tmp_path, text, inline, known):
    a = make_attempt(tmp_path, "a", {"temperature":0.1}, b"same")
    b = make_attempt(tmp_path, "b", dict(inline, temperature=0.8), text)
    empty = known and (text == b"" or inline.get("requirements") == "")
    for left, right in ((a,b),(b,a)):
        result = runner._comparison_config(left, right)
        assert result["config_single_variable_ok"] is (known and not empty)
        assert ("requirements" in result["config_primary_changes"]) == empty
        note = runner._comparison_config_note(result)
        if not known:
            assert "无法核实" in note
        if empty:
            row = next(r for r in result["config_changes"] if r["key"]=="requirements")
            assert "明确为空" in (row["before_text"],row["after_text"])


def test_execution_identity_and_legacy(tmp_path):
    first = make_attempt(tmp_path, "source", {"temperature": 0.3}, b"alpha")
    second = first.parent / "run-next"
    (second / "inputs").mkdir(parents=True)
    (second / "inputs/run.json").write_text('{"temperature": 0.3}', encoding="utf8")
    (second / "inputs/requirements.txt").write_text("beta", encoding="utf8")
    (first.parent.parent / "run.json").write_text('{"temperature":0.9}', encoding="utf8")
    for left, right in ((first, second), (second, first)):
        result = runner._comparison_config(left, right)
        assert result["config_primary_changes"] == ["requirements"]
        assert result["config_single_variable_ok"]
        assert "alpha" not in json.dumps(result) and "beta" not in json.dumps(result)
    (second / "inputs/run.json").unlink()
    for left, right in ((first, second), (second, first)):
        result = runner._comparison_config(left, right)
        assert not result["config_single_variable_ok"]
        assert "无法核实" in runner._comparison_config_note(result)


def test_unknown_preview_matches_comparison(tmp_path):
    from utt import config_schema as schema
    a = make_attempt(tmp_path, "source", {"temperature":0.3}, None)
    b = make_attempt(tmp_path, "target", {"temperature":0.6}, b"")
    for left, right in ((a,b), (b,a)):
        before = schema.read_experiment_config(left / "inputs")
        after = schema.read_experiment_config(right / "inputs")
        strict = schema.audit_single_variable(before, after, strict=True)
        free = schema.audit_single_variable(before, after, strict=False)
        assert not strict["ok"] and free["ok"]
        assert strict["changed_primary"] == free["changed_primary"] == ["temperature"]
        assert "无法核实" in str(strict["violations"]) and "无法核实" in str(free["warnings"])


def test_revision_with_same_text_and_different_temperature(tmp_path):
    a = make_attempt(tmp_path, "source", {"temperature":0.3}, b"line1\r\nline2")
    b = make_attempt(tmp_path, "target", {"temperature":0.6, "design_role":"revision",
                                         "requirements":"line1\nline2"}, b"line1\nline2")
    for left, right in ((a,b), (b,a)):
        result = runner._comparison_config(left, right)
        assert result["config_primary_changes"] == ["temperature"]
        assert result["config_feedback_revision"] and not result["config_single_variable_ok"]
        assert "执行反馈" in runner._comparison_config_note(result)
