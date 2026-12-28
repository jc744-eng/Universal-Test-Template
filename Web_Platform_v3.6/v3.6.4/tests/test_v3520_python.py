"""Offline Python example. The model boundary returns a fixed teaching reply."""
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
import pytest
from conftest import TEMPLATE, wait_job
from test_backend_v31 import base_payload, reply_text


def test_python_example(client, mock_model, tmp_path):
    project = tmp_path / "example"
    shutil.copytree(TEMPLATE / "examples/python", project)
    tests = """import pytest
from src.capacity import remaining

def test_edges():
    assert remaining(8, 8) == 0
    assert remaining(8, 3) == 5
    assert remaining(8, 9) == 0

def test_invalid_count():
    with pytest.raises(ValueError):
        remaining(8, -1)
"""
    mock_model.push({"stream":True, "content":reply_text(tests)})
    runs = tmp_path / "runs"
    payload = base_payload(project,mock_model,runs,variant="offline-demo",
        requirements="Compute remaining capacity. Negative counts raise ValueError.",
        focus_files=["src/capacity.py"])
    pre = client.post("/api/preflight", json=payload)
    assert pre.status_code == 200 and pre.json()["ok"],pre.text
    res = client.post("/api/runs/start",json=payload)
    assert res.status_code == 200,res.text
    job = wait_job(client,res.json()["id"])
    assert job["status"] == "succeeded",job.get("error")
    name = job["result"]["experiment"]
    detail = client.get("/api/runs/"+name,params={"runs_dir":str(runs)}).json()
    assert detail["status"] == "finished"
    assert detail["executed_tests"][0]["content"] == tests
    card = detail["scorecard"]
    assert card["passed"] == card["use_cases"] == 2,card
    assert detail["metric_states"]["line_coverage"]=="not_executed"
    att=Path(detail["path"])/"attempts"/job["result"]["attempt"]
    xml, = (att/"test").rglob("*.xml")
    assert len(ET.parse(xml).findall(".//testcase"))==2
    for fmt in ("csv","md","json"):
        export = client.get("/api/compare",params={"runs_dir":str(runs),"experiments":name,"format":fmt})
        assert export.status_code==200 and name in export.text
        if fmt=="json":
            row,=export.json()["experiments"]
            assert row["passed"]==row["use_cases"]==2
    print("python example: simulated generation, real pytest, JUnit XML 2/2, CSV/MD/JSON exports")


@pytest.mark.parametrize("sources, imports, expected", [
    (("src/__init__.py", "src/tariff.py"), "from src.tariff import charge", []),
    (("src/__init__.py",), "import src\nimport utt_absent", ["utt_absent"]),
    (("src/tariff.py",), "import src.tariff as t", []),
    (("src/tariff.py",), "from src import tariff", []),
    (("src/prices/tariff.py",), "from src.prices.tariff import charge", []),
    (("src/tariff.py",), "from tariff import charge", []),
    (("src/prices/__init__.py",), "import prices\nimport utt_absent", ["utt_absent"]),
    (("src/other.py",), "import src.other\nfrom src.tariff import charge", ["src"]),
    (("src/other.py",), "from src import other, tariff", ["src"]),
    (("main.py",), "from src.tariff import charge", ["src"]),
])
def test_dependency_check_src_layout(tmp_path, monkeypatch, sources, imports, expected):
    from backend import dependency_check
    from utt.project_scale import analyze_project

    lookups = []
    class EmptyEnvironment:
        @staticmethod
        def find_spec(name):
            lookups.append(name)

    monkeypatch.setattr(dependency_check, "PathFinder", EmptyEnvironment)
    for rel in sources:
        file = tmp_path / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("raise RuntimeError('scan must not import sources')\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_existing.py").write_text(imports, encoding="utf-8")
    report = dependency_check.check(tmp_path, analyze_project(tmp_path))
    assert report["checked_files"] == len(sources) + 1
    assert report["status"] == ("attention" if expected else "no_issue_found")
    assert lookups == [item["name"] for item in report["issues"]] == expected


@pytest.mark.parametrize("baseline_only", [False, True])
def test_python_mutation_skip_names_failed_prerequisite(tmp_path, baseline_only):
    from backend import runner_bridge, comparison_export

    runner = runner_bridge.runner
    source = tmp_path / "fixture"
    source.mkdir()
    (source / "test_old.py").write_text("def test_old(): assert False\n", encoding="utf8")
    runner.pack_project_snapshot(source, tmp_path / runner.SNAPSHOT_ZIP_NAME)
    name = "test_extra.py"
    for folder in ("generated_tests", "reviewed_tests"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_text(f"def test_new(): assert {baseline_only}\n", encoding="utf8")
    cmd = ["{python}", "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--junitxml=result.xml"]
    settings = dict(framework="Python / pytest", model="offline", prompt_sha256="0" * 64,
                    report_patterns=["result.xml"], timeout_seconds=30,
                    baseline_command=[*cmd, "test_old.py"] if baseline_only else [],
                    test_command=[*cmd, name], coverage_command=[], mutation_command=["{python}", "-m", "mutmut", "run"])
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    _, stages, _, _ = runner._execute_attempt(tmp_path, attempt, "original", settings, [name], ())
    assert stages["生成后测试"]["exit_code"] == (0 if baseline_only else 1)
    if baseline_only:
        assert stages["原项目基线"]["exit_code"] == 1
    skip = stages["变异测试"]
    reason = (attempt / skip["log"]).read_text("utf8").strip()
    assert skip["status"] == "已跳过" and skip["exit_code"] is None
    assert not (attempt / "mutation/step-1.log").exists()
    assert reason == skip["key_error"] and "PIT" not in reason
    assert reason.startswith("原项目基线未通过，跳过变异测试" if baseline_only else "生成后测试未全部通过，跳过变异测试")
    row = {"metric_states": {"mutation": "not_executed"}, "stages": [dict(skip, key="mutation")]}
    assert comparison_export.mutation_reason_code(row) == ("tests_failed" if baseline_only else "prerequisite")


# R34.3 execution order. A copied directory can have a newer mtime than a later run.
def _order_record(exp, name, when, *, complete=True, executed=True, passed=1):
    import os
    import zipfile

    path = exp / "attempts" / name
    path.mkdir(parents=True)
    (exp / "run.json").write_text(json.dumps({
        "status": "finished", "framework": "Python / pytest", "design_role": "baseline",
        "variant": "ordering", "model": "offline", "focus_files": [],
    }), encoding="utf8")
    if executed:
        (path / "executed_tests").mkdir()
    if complete:
        counts = dict(total=1, passed=passed, failed=1 - passed, errors=0, skipped=0)
        stats = {"type": "JUnit XML", "test_counts": counts}
        summary = dict(test_version="reviewed" if "-reviewed-" in name else "original",
                       metrics={"test/reports/junit.xml": stats}, settings={"framework": "Python / pytest"},
                       stages={"生成后测试": {"exit_code": 1 - passed, "status": "完成"}})
        (path / "execution_summary.json").write_text(json.dumps(summary), encoding="utf8")
        (path / "scorecard.json").write_text(json.dumps(dict(test_counts=counts)), encoding="utf8")
        with zipfile.ZipFile(path.with_suffix(".zip"), "w") as archive:
            archive.writestr("execution_summary.json", json.dumps(summary))
    os.utime(path, ns=(when, when))
    return path


@pytest.mark.parametrize("surface", ["list", "detail", "summary", "compare", "archive"])
def test_copied_attempt_order_reaches_application(tmp_path, surface):
    """Use the real HTTP handlers without starting a server or running test code."""
    from backend import app as api

    exp = tmp_path / "baseline"
    old = _order_record(exp, "run-001-original-20261228-125000", 1800000000000000000, passed=0)
    current = _order_record(exp, "run-002-reviewed-20261228-125001", 1700000000000000000)
    _order_record(exp, "run-003-original-20261228-125002", 1900000000000000000, complete=False)
    root = str(tmp_path)
    if surface == "list":
        row, = api.api_list_runs(root, "", "", "", "", "")["experiments"]
        assert row["attempt"] == current.name
    elif surface == "detail":
        assert api.api_run_detail(exp.name, root, old.name)["attempt"] == old.name
        assert api.api_run_detail(exp.name, root, None)["attempt"] == current.name
    elif surface == "summary":
        def summary(attempt):
            response = api.api_export_run(exp.name, root, attempt, "summary")
            assert response.status_code == 200
            return json.loads(response.body)
        assert summary(old.name)["test_version"] == "original"
        assert summary(None)["test_version"] == "reviewed"
    elif surface == "compare":
        second = tmp_path / "counterpart"
        _order_record(second, "run-001-original-20261228-121000", 1700000000000000000)
        response = api.api_compare(root, exp.name + "," + second.name, "json", None, True)
        assert response.status_code == 200
        row = json.loads(response.body)["experiments"][0]
        assert row["attempt"] == current.name and row["test_version"] == "reviewed"
    else:
        assert Path(api.api_download_archive(exp.name, root).path) == current.with_suffix(".zip")
        import zipfile
        for actual, version in [(old, "original"), (current, "reviewed")]:
            response = api.api_download_archive(exp.name, root, attempt=actual.name)
            assert Path(response.path) == actual.with_suffix(".zip")
            assert response.filename == f"{exp.name}_{actual.name}.zip"
            with zipfile.ZipFile(response.path) as bundle:
                assert json.loads(bundle.read("execution_summary.json"))["test_version"] == version
        for missing in ["no-such-attempt", "run-003-original-20261228-125002"]:
            with pytest.raises(api.HTTPException) as error:
                api.api_download_archive(exp.name, root, attempt=missing)
            assert error.value.status_code == 404


@pytest.mark.parametrize("selector", ["runner", "aup"])
@pytest.mark.parametrize("first,second", [
    ("run-999-reviewed-20261228-120002", "run-1000-original-20261228-115900"),
    ("run-002-reviewed-20261228-120001", "run-002-original-20261228-120002"),
    ("run-002-reviewed-20261228-120001-9", "run-002-original-20261228-120001-10"),
    ("run-002-reviewed-20261228-120001", "run-003-repair-01-20261228-120002"),
])
def test_attempt_order_numeric_and_collision(tmp_path, selector, first, second):
    import project_runner as runner
    from utt import aup_status

    _order_record(tmp_path, first, 1800000000000000000)
    expected = _order_record(tmp_path, second, 1700000000000000000)
    lookup = runner.latest_attempt if selector == "runner" else aup_status._latest_attempt
    assert lookup(tmp_path) == expected


@pytest.mark.parametrize("selector", ["runner", "aup"])
def test_attempt_order_prefers_complete_with_tests(tmp_path, selector):
    import project_runner as runner
    from utt import aup_status

    expected = _order_record(tmp_path, "run-001-original-20261228-120000", 1700000000000000000)
    _order_record(tmp_path, "run-002-reviewed-20261228-120001", 1800000000000000000, executed=False)
    _order_record(tmp_path, "run-003-original-20261228-120002", 1900000000000000000, complete=False)
    lookup = runner.latest_attempt if selector == "runner" else aup_status._latest_attempt
    assert lookup(tmp_path) == expected


@pytest.mark.parametrize("layout", ["legacy", "different_parents", "ns", "equal_time"])
def test_attempt_order_legacy_fallback(tmp_path, layout):
    import project_runner as runner

    older, newer = 1700000000000000000, 1800000000000000000
    both = layout == "different_parents"
    left = tmp_path / "batches/first" if both else tmp_path
    right = tmp_path / "combined" if both else tmp_path
    # For nanosecond precision, choose a lexically earlier name as the later run.
    if layout == "ns":
        first = _order_record(left, "run-z-old", older)
        expected = _order_record(right, "run-a-new", older + 100)
        if first.stat().st_mtime_ns == expected.stat().st_mtime_ns:
            # Low-resolution filesystems only expose a tie.
            expected = first
    elif layout == "equal_time":
        _order_record(left, "run-a", older)
        expected = _order_record(right, "run-z", older)
    else:
        _order_record(left, "run-999-original-20261228-120001", older)
        expected = _order_record(right, "run-001-original-20261228-120002" if both else "run-legacy", newer)
    assert runner.latest_attempt(tmp_path) == expected


@pytest.mark.parametrize("kind", ["original", "repair"])
def test_attempt_order_new_number_after_gap(tmp_path, kind):
    import project_runner as runner
    from utt import test_repair

    _order_record(tmp_path, "run-001-original-20261228-120000", 1700000000000000000)
    _order_record(tmp_path, "run-007-repair-01-20261228-120010", 1800000000000000000)
    if kind == "original":
        made = runner.attempt_folder_name(tmp_path, "original")
    else:
        made = test_repair._new_repair_attempt_dir(tmp_path, 2)
    assert made.name.startswith("run-008-")


def test_attempt_order_v35_original_is_first_complete(tmp_path):
    from backend import v35_service

    _order_record(tmp_path, "run-001-original-20261228-120000", 1800000000000000000, passed=0)
    _order_record(tmp_path, "run-002-original-20261228-120001", 1700000000000000000, passed=1)
    _order_record(tmp_path, "run-003-original-20261228-120002", 1600000000000000000, complete=False)
    result = v35_service.collect_experiment_v35_metrics(tmp_path)
    assert (result["original_passed"], result["original_total"]) == (0, 1)


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("layout", ["legacy", "batch"])
def test_attempt_slots_preserve_numbered_siblings(tmp_path, layout, position):
    from utt import round_review, aup_status
    import project_runner as runner

    times = [1700000000000000000 + i * 1000000000 for i in range(3)]
    stamp = times.pop(position)
    first = _order_record(tmp_path, "run-001-original-20261228-120000", times[1])
    second = _order_record(tmp_path, "run-002-reviewed-20261228-120001", times[0])
    legacy = layout == "legacy"
    other = _order_record(tmp_path if legacy else tmp_path / "batches" / "x",
                          "run-eq7adr0u" if legacy else "run-099-original-20261228-120002", stamp)
    wanted = [first, second]
    wanted.insert(position, other)
    for paths in ([second, other, first], [first, second, other]):
        assert round_review.ordered_attempts(paths) == wanted
    assert runner.latest_attempt(tmp_path) == wanted[-1]
    assert aup_status._latest_attempt(tmp_path) == (wanted[-1] if legacy else second)


@pytest.mark.parametrize("reverse", [False, True])
def test_mutant_examples_stable_before_limit(reverse):
    import project_runner as runner

    lines = [None, 1, 2, 10, 21, "1", "10", "2", "3", "4"]
    left, right = [], []
    for name, old, new in (("a.py", "SURVIVED", "KILLED"), ("b.py", "KILLED", "SURVIVED")):
        for line in lines:
            record = dict(report="mutants.xml", file=name, line=line, method="f", mutator="M")
            left.append(dict(record, status=old))
            right.append(dict(record, status=new))
    if reverse:
        left.reverse()
    else:
        right.reverse()
    before, after = {"mutation_results": left}, {"mutation_results": right}
    row, = runner.mutation_identity_change(before, after)
    assert (row["intersection"], row["newly_killed"], row["regressed"], row["other"]) == (20, 10, 10, 0)
    for field in ("examples_newly_killed", "examples_regressed"):
        assert [entry["line"] for entry in row[field]] == lines[:8]
    assert [entry["line"] for entry in runner.compare_mutations(before, after)] == lines

    result = dict(before=dict(experiment="a", attempt="1"), after=dict(experiment="b", attempt="2"),
                  rows=[], mutation_identity=[row])
    examples = [line for line in runner.comparison_markdown(result).splitlines() if line.startswith("- `")]
    assert examples == [f"- `{name}:{line}` f · M" for name in ("a.py", "b.py") for line in lines[:8]]


@pytest.mark.parametrize("reverse", [False, True])
def test_mutant_status_conflicts_count_once(tmp_path, reverse):
    import project_runner as runner

    project = tmp_path / "project"
    project.mkdir()
    (project / "Fee.java").write_text("class Fee {}", encoding="utf-8")
    stages = ["test", "mutation"]
    if reverse:
        stages.reverse()

    def evidence(first, second):
        files = []
        for phase in stages:
            name = f"{phase}/mutations.xml"
            target = tmp_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            statuses = (first, second) if phase == "mutation" else ("KILLED", "SURVIVED")
            body = "".join(f'<mutation status="{s}"><sourceFile>Fee.java</sourceFile>'
                           '<mutatedClass>Fee</mutatedClass><lineNumber>1</lineNumber>'
                           '<indexes><index>1</index></indexes></mutation>' for s in statuses)
            target.write_text(f"<mutations>{body}</mutations>", encoding="utf-8")
            files.append(name)
        return runner._feedback_from_reports(tmp_path, project, ["Fee.java"], dict(stages={}, artifacts=files))

    statuses = ["SURVIVED", "KILLED"]
    if reverse:
        statuses.reverse()
    conflict = evidence(*statuses)
    mutant, = conflict["mutation_results"]
    assert mutant["status"] == "CONFLICT" and not conflict["mutation_gaps"]
    assert len(conflict["warnings"]) == 1 and "状态冲突" in conflict["warnings"][0]
    clean = evidence("KILLED", "KILLED")
    assert not clean["warnings"] and [r["status"] for r in clean["mutation_results"]] == ["KILLED"]
    raw = {"mutation_results": [dict(mutant, status=s) for s in statuses]}
    for bad in (raw, conflict):
        for left, right in ((bad, clean), (clean, bad)):
            row, = runner.mutation_identity_change(left, right)
            assert row["intersection"] == row["other"] == row["conflicts"] == runner.identity_counts(row)["total"] == 1
            assert row["still_killed"] == row["newly_killed"] == row["regressed"] == 0
            assert not runner.compare_mutations(left, right)
            result = dict(before=dict(experiment="a", attempt="1"), after=dict(experiment="b", attempt="2"),
                          rows=[], mutation_identity=[row])
            assert "状态冲突" in runner.comparison_markdown(result)
            assert "状态冲突" in runner.comparison_console(result)
