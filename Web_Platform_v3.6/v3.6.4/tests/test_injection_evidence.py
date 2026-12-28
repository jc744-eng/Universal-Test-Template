"""A command exit code alone cannot establish a successful mutation observation."""
from pathlib import Path
import json

import pytest

import project_runner as runner


OK = {"exit_code": 0, "status": "完成"}


@pytest.mark.parametrize("console", [
    "No tests to run", "Ran 0 tests in 0.01s\n\nOK", "no tests ran in 0.12s",
    "2 skipped in 0.12s", "Ran 2 tests in 0.1s\n\nOK (skipped=2)", "no summary",
    "Tests run: 2, Failures: 0, Errors: 0, Skipped: 2\nBUILD SUCCESS",
    "# tests 3\n# pass 0\n# fail 0\n# skipped 3",
    "2 passed in 0.11s\n3 passed in 0.11s",
])
def test_exit_zero_without_executions_is_not_a_survivor(console):
    assert runner.defect_classify(OK, console) == "无效运行"


def test_a_reported_failure_takes_precedence_over_exit_zero():
    failed = "Tests run: 1, Failures: 1, Errors: 0, Skipped: 0\nBUILD SUCCESS"
    assert runner.defect_classify(OK, failed) == "检出"
    assert runner.defect_classify(OK, "1 passed in 0.11s") == "未检出"


@pytest.mark.parametrize("case", ["none", "fewer", "same", "interrupted", "bad_baseline"])
def test_injection_restores_and_cleans_secondary_project(tmp_path, monkeypatch, case):
    root = tmp_path / "sample"
    root.mkdir()
    subject = root / "price.py"
    subject.write_text("def price():\n    return 17\n", encoding="utf-8")
    before = subject.read_bytes()
    run = tmp_path / "attempt"
    (run / "inputs").mkdir(parents=True)
    (run / "executed_tests").mkdir()
    (run / "executed_tests/test_price.py").write_text("assert True\n", encoding="utf-8")
    (run / "inputs/run.json").write_text(json.dumps({"test_command": ["pytest"]}), encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(runner, "execution_work_parent", lambda *_: str(scratch))
    calls = []
    def command(argv, project, log, timeout, **opts):
        assert Path(project).is_relative_to(scratch)
        calls.append(Path(project))
        text = "2 passed in 0.10s"
        if case == "bad_baseline":
            text = "Tests run: 2, Failures: 0, Errors: 0, Skipped: 2\nBUILD SUCCESS"
        elif len(calls) > 1:
            assert (Path(project) / "price.py").read_bytes() != before
            if case == "interrupted":
                raise InterruptedError("interrupted by user")
            text = {"none": "Ran 0 tests", "fewer": "1 passed, 1 skipped in 0.1s"}.get(case, text)
        Path(log).write_text(text + "\n", encoding="utf-8")
        return dict(OK)
    monkeypatch.setattr(runner, "run_command", command)
    def run_injection():
        return runner.defect_injection(run, root, ["price.py"], limit=1, progress=lambda *_: None)
    if case == "interrupted":
        with pytest.raises(InterruptedError):
            run_injection()
    else:
        result = run_injection()
        if case == "bad_baseline":
            assert result["status"] == "已跳过" and len(calls) == 1
        elif case == "same":
            assert result["judged"] == 1 and result["detection_rate"] == 0
        else:
            assert result["judged"] == 0 and result["detection_rate"] is None
            assert result["cases"][0]["verdict"] == "无效运行"
            assert result["cases"][0]["reason"] and "执行" in (run/"Defect_Injection.md").read_text("utf8")
        assert (run/"defect_injection/baseline.log").exists()
    assert calls and subject.read_bytes() == before
    assert not list(scratch.iterdir())


def test_dependency_cleanup_does_not_remove_replacement_directory_or_file(tmp_path):
    target = tmp_path / "node_modules"
    target.mkdir()
    runner.unlink_node_modules(tmp_path)
    assert target.is_dir()
    target.rmdir()
    target.write_text("replacement", encoding="utf-8")
    runner.unlink_node_modules(tmp_path)
    assert target.read_text(encoding="utf-8") == "replacement"


@pytest.mark.parametrize("console", [
    "_________ ERROR collecting tests/test_api.py _________\nE  AssertionError\n1 error in 0.10s",
    "_________ ERROR at setup of test_one _________\nE  AssertionError\n1 error in 0.10s",
    "_________ ERROR at teardown of test_one _________\n1 passed, 1 error in 0.10s",
    "1 failed in 0.12s\n!!!! Interrupted: 1 error during collection !!!!",
    "ImportError: failed to import test module: tests.test_api\nRan 1 test in 0.0s\nFAILED (errors=1)",
])
def test_setup_collection_errors_are_inconclusive(console):
    assert runner.defect_classify({"exit_code": 1, "status": "失败"}, console) == "无效运行"
    assert runner.defect_classify(OK, console) == "无效运行"


def test_failure_during_case_is_not_masked_by_misc_console_text():
    output = "test subject included ERROR at setup of test_one in a literal\n1 failed in 0.12s"
    assert runner.defect_classify({"exit_code": 1, "status": "失败"}, output) == "检出"


def test_baseline_or_previous_mutation_cannot_leave_poisoned_project_state(tmp_path, monkeypatch):
    import sys
    root = tmp_path / "quote"
    subject = root / "price.py"
    root.mkdir()
    subject.write_text("def price():\n    return 17 + 29\n", encoding="utf-8")
    before = subject.read_bytes()
    run = tmp_path / "attempt"
    (run / "inputs").mkdir(parents=True)
    (run / "executed_tests").mkdir()
    (run / "executed_tests/test_price.py").write_text(
        "from pathlib import Path\nfrom price import price\n"
        "def test_report_is_created_once():\n"
        "    state = Path('first-run.marker')\n"
        "    assert not state.exists()\n"
        "    state.write_text('done', encoding='utf-8')\n"
        "    assert price() > 0\n",
        encoding="utf-8")
    settings = {"test_command": [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]}
    (run / "inputs/run.json").write_text(json.dumps(settings), encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(runner, "execution_work_parent", lambda *_: str(scratch))
    result = runner.defect_injection(run, root, ["price.py"], limit=2, progress=lambda *_: None)
    assert subject.read_bytes() == before
    assert not list(scratch.iterdir()) and not (root / "first-run.marker").exists()
    assert result["judged"] == 2 and result["baseline_tests"] == 1
    assert [c["verdict"] for c in result["cases"]] == ["未检出", "未检出"]
    assert result["detection_rate"] == 0


ERROR_EXIT = {"exit_code": 1, "status": "失败"}
TAP_FAILURE = """TAP version 13
ok 1 - before
not ok 2 - nine
  ---
  failureType: 'testCodeFailure'
  error: |-
    Expected values to be strictly equal:
    13 !== 12
  code: 'ERR_ASSERTION'
  name: 'AssertionError'
  ...
1..2
# tests 2
# pass 1
# fail 1
# cancelled 0
# skipped 0
# todo 0
"""


def test_node_tap_error_field_is_not_a_compiler_diagnostic():
    for text in (TAP_FAILURE, TAP_FAILURE.replace("13 !== 12", "SyntaxError !== RangeError"),
                 TAP_FAILURE.replace("ERR_ASSERTION", "ERR_OUT_OF_RANGE").replace("AssertionError", "RangeError")):
        assert runner._judge_injection(ERROR_EXIT, text, 2)[:2] == ("检出", 2)
    assert runner.defect_classify(ERROR_EXIT, "error TS2322: invalid value") == "编译失败"
    assert runner.defect_classify(ERROR_EXIT, "error[E0123]: type mismatch") == "编译失败"


@pytest.mark.parametrize("text", [
    TAP_FAILURE.replace("testCodeFailure", "hookFailed").replace("ERR_ASSERTION", "ERR_TEST_FAILURE"),
    TAP_FAILURE.replace("testCodeFailure", "testTimeoutFailure"),
    TAP_FAILURE.replace("ERR_ASSERTION", "ERR_MODULE_NOT_FOUND"),
    TAP_FAILURE.replace("ERR_ASSERTION", "ERR_TEST_FAILURE").replace("error: |-", "exitCode: 1\n  error: |-"),
    TAP_FAILURE.replace("# fail 1\n# cancelled 0", "# fail 0\n# cancelled 1"),
    "FAIL\tlesson/fee [setup failed]\nFAIL",
    "FAIL tests/unit.spec.js\nTest suite failed to run\nTests: 0 total",
    "FAIL\tlesson/fee\nunsupported toolchain",
])
def test_non_case_failures_are_not_caught_defects(text):
    assert runner.defect_classify(ERROR_EXIT, text) == "无效运行"


def test_go_build_failure_not_credited_as_a_killed_mutant():
    assert runner.defect_classify(ERROR_EXIT, "# lesson/fee\nfee.go:4:3: undefined: Sum\nFAIL\tlesson/fee [build failed]") == "编译失败"
    assert runner.defect_classify(ERROR_EXIT, "--- FAIL: TestFee (0.1s)\nFAIL\tlesson/fee") == "检出"


@pytest.mark.parametrize("summary", [
    TAP_FAILURE,
    "Tests run: 1, Failures: 1, Errors: 0, Skipped: 0\nBUILD FAILURE",
    "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out",
    "=== RUN   TestPrice\n--- FAIL: TestPrice (0.00s)\nFAIL\nFAIL\texample.org/fee\t0.1s\nFAIL",
    "Failed!  - Failed:     1, Passed:     2, Skipped:     0, Total:     3, Duration: 8 ms - Fee.dll",
    "Tests: 1 failed, 1 passed, 2 total",
    "1 passing (10ms)\n1 failing",
])
def test_supported_case_failure_is_stronger_than_compile_words_in_a_message(summary):
    text = "Assertion failed for input 'SyntaxError: example value error CS2024'\n" + summary
    assert runner.analyze_text_test_counts(text)["counts"]["failed"] == 1
    assert runner.defect_classify(ERROR_EXIT, text) == "检出"


@pytest.mark.parametrize("reason", [
    "  Error: setup\n      at TestHook.runInAsyncScope (node:async_hooks:214:14)",
    "  'test failed'",
    "  'test timed out after 7ms'",
])
def test_node_spec_file_process_hook_or_timeout_are_not_detected(reason):
    spec = ("✖ trial (5ms)\nℹ tests 1\nℹ suites 0\nℹ pass 0\nℹ fail 1\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0\n"
            "✖ failing tests:\ntest at module.js:1:1\n✖ trial (5ms)\n")
    assert runner.defect_classify(ERROR_EXIT, spec + reason) == "无效运行"
    assert runner.defect_classify(ERROR_EXIT, spec + "  Error: wrong fee") == "检出"


@pytest.mark.parametrize("report", [
    "AssertionError: initialization failed, no report",
    "helper: 1 failed dependency",
    "Example: AssertionError\n1 passed in 0.1s",
    "1 failed in 0.1s\n2 passed in 0.2s",
    "Tests: 1 failed, 0 passed, 1 total\nTests: 2 passed, 2 total",
    "1 failed in 0.1s\n1 passing (0ms)\n1 passing (2ms)",
    "test result: FAILED. 0 passed; 0 failed; 0 ignored",
    "0 passed, 2 skipped in 0.11s\nExample: AssertionError",
    "AssertionError: no tests\nRan 1 test in 0.0s\nOK",
])
def test_contradictory_or_unverified_output_cannot_prove_detection(report):
    assert runner.defect_classify(ERROR_EXIT, report) == "无效运行"


@pytest.mark.parametrize("kind", ["ERROR", "FAILURE"])
@pytest.mark.parametrize("frame", ["preflight", "dispose", "constructor", "price"])
def test_maven_traceback_must_contain_named_body_when_available(kind, frame):
    counts = f"Failures: {int(kind == 'FAILURE')}, Errors: {int(kind == 'ERROR')}"
    out = (f"[ERROR] lesson.BillTest.price -- Time elapsed: 0.1 s <<< {kind}!\n"
           "java.lang.IllegalStateException: input\n"
           "\tat lesson.Price.calculate(Price.java:7)\n"
           f"\tat lesson.BillTest.{frame}(BillTest.java:11)\n"
           f"[ERROR] Tests run: 2, {counts}, Skipped: 0\n[INFO] BUILD FAILURE")
    assert runner.defect_classify(ERROR_EXIT, out) == ("检出" if frame == "price" else "无效运行")


def test_maven_cannot_borrow_evidence_from_another_test_or_count_an_error_without_detail():
    summary = "[ERROR] Tests run: 2, Failures: 0, Errors: 2, Skipped: 0\n[INFO] BUILD FAILURE"
    assert runner.defect_classify(ERROR_EXIT, summary) == "无效运行"
    out = ("[ERROR] lesson.BillTest.first -- Time elapsed: 0 s <<< ERROR!\n"
           "    at lesson.BillTest.first(BillTest.java:5)\n"
           "[ERROR] lesson.BillTest.second -- Time elapsed: 0 s <<< ERROR!\n"
           "    at lesson.BillTest.prepare(BillTest.java:9)\n" + summary)
    assert runner.defect_classify(ERROR_EXIT, out) == "无效运行"


@pytest.mark.parametrize("frame", [".ctor", ".cctor", "Dispose", "InitializeAsync", "DisposeAsync", "Four"])
def test_dotnet_fixture_lifecycle_and_subject_constructor_are_distinct(frame):
    out = ("  Failed Fee.Tests.MoreTests.Four [3 ms]\n"
           "   System.InvalidOperationException : test input\n  Stack Trace:\n"
           "     at Fee.Tariff..ctor() in Tariff.cs:line 1\n"
           f"     at Fee.Tests.MoreTests.{frame}() in MoreTests.cs:line 6\n"
           "Failed!  - Failed: 1, Passed: 2, Skipped: 0, Total: 3, Duration: 8 ms - Fee.Tests.dll")
    assert runner.defect_classify(ERROR_EXIT, out) == ("检出" if frame == "Four" else "无效运行")
