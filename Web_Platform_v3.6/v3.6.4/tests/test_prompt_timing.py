"""A machine clock is not a new feedback treatment. Preserve local evidence and failures."""
import copy
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'Baseline_Template_v3.6/v3.6.4'))
from utt.practice import build_revision_prompt

CMD = '步骤 1  ["{python}", "-m", "pytest", "-q"]'
COV = '步骤 1  ["{python}", "-m", "coverage", "run", "-m", "pytest", "-q"]'


def build(page, repair=False):
    before = copy.deepcopy(page)
    prompt = build_revision_prompt(repair_mode=repair, group_tests=[], evidence_page=page,
                                   initial_prompt="spec time 0.17s")
    assert page == before
    return prompt


def test_clock_drift_is_not_feedback():
    def make(time, count=3):
        return build({"stages": {label: {"exit_code": 0, "diagnostics": [cmd, f"{count} passed in {time}"]}
                                 for label, cmd in [("生成后测试", CMD), ("覆盖率", COV)]}})
    first = make("0.16s")
    assert first == make("0.17s") == make("65.30s (0:01:05)")
    assert first.count('"3 passed"') == 2 and "spec time 0.17s" in first
    assert first != make("0.16s", count=4)


@pytest.mark.parametrize("code, cmd, line", [
    (0, CMD, "0 passed in 0.16s"),
    (1, CMD, "3 passed in 0.16s"),
    (None, CMD, "3 passed in 0.16s"),
    (False, CMD, "3 passed in 0.16s"),
    (0, CMD, "1 failed, 3 passed in 0.16s"),
    (0, CMD, "3 passed, 1 skipped in 0.16s"),
    (0, CMD, "E AssertionError: 3 passed in 0.16s"),
    (0, CMD, "Timeout after 0.16s"),
    (0, '步骤 2  ["node", "--test"]', "3 passed in 0.16s"),
    (0, '步骤 2  []', "3 passed in 0.16s"),
    (0, '步骤 2  [', "3 passed in 0.16s"),
])
def test_context_guard(code, cmd, line):
    stage = {"exit_code": code, "diagnostics": [CMD, cmd, line]}
    assert line in build({"stages": {"生成后测试": stage}})
    assert line in build({"test_execution": stage}, True)
    assert line in build({"stages": {"其他工具": stage}})
    assert line in build({"warnings": [line]})



@pytest.mark.parametrize("cmd", [CMD, COV])
def test_framed_pytest_summary_at_step_boundary(cmd):
    def submit(clock, width):
        line = f"{'=' * width} 2 passed in {clock} {'=' * (width + 1)}"
        page = {"stages": {"覆盖率": {"exit_code": 0, "diagnostics": [
            cmd, "collected 2 items", "", line, "",
            '步骤 2  ["{python}", "-m", "coverage", "json"]', "Wrote JSON report to coverage.json"
        ]}}}
        return build(page)
    prompt = submit("0.12s", 30)
    assert prompt == submit("61.42s (0:01:01)", 21)
    assert '"2 passed"' in prompt and "Wrote JSON report to coverage.json" in prompt


@pytest.mark.parametrize("counts", ["1 failed", "1 failed, 3 passed", "2 failed, 1 passed, 1 skipped, 1 warning"])
def test_repair_prompt_ignores_runner_clock_but_keeps_failure_evidence(counts):
    def submitted(clock, expected=4, banner=""):
        footer = counts + " in " + clock
        if banner:
            footer = f"{banner} {footer} {banner}"
        return build({"test_execution": {"exit_code": 1, "diagnostics": [
            CMD, "E AssertionError: timeout after 0.16s", f"FAILED test_price.py::test_tax - assert 3 == {expected}",
            footer, ""
        ]}}, True)
    prompt = submitted("0.18s", banner="=====")
    assert prompt == submitted("61.2s (0:01:01)") == submitted("5.00s", banner="============")
    assert counts in prompt and "0.18s" not in prompt
    assert "timeout after 0.16s" in prompt and "spec time 0.17s" in prompt
    assert prompt != submitted("0.18s", expected=5)


@pytest.mark.parametrize("code,cmd,line", [
    (0, CMD, "1 failed in 0.16s"),
    (1, CMD, "1 failed in 0.16s ==="),
    (1, CMD, "E AssertionError: 1 failed in 0.16s"),
    (1, CMD, "1 failed in 0.16s — timeout"),
    (1, CMD, "1 failed in 0.16s on target"),
    (1, CMD, "1 passed in 0.16s"),
    (1, '步骤 2  ["node", "-m", "pytest"]', "1 failed in 0.16s"),
    (True, CMD, "1 failed in 0.16s"),
    (2, CMD, "1 failed in 0.16s"),
])
def test_only_known_pytest_failure_footers_are_eligible(code, cmd, line):
    stage = {"exit_code": code, "diagnostics": [cmd, "FAILED test_x.py::test_a", line]}
    assert line in build({"test_execution": stage}, True)


def test_summary_like_text_is_not_a_runner_footer():
    line = "1 failed in 0.16s"
    for rows in ([CMD, line], ["FAILED test_a.py::test_a", line],
                 [CMD, "FAILED test_a.py::test_a", line, "Timeout after 0.16s"],
                 [CMD, "FAILED test_a.py::test_a", "步骤 2  []", line]):
        stage = {"exit_code": 1, "diagnostics": rows}
        assert line in build({"test_execution": stage}, True)


@pytest.mark.parametrize("repair", [False, True])
def test_long_runner_output_preserves_diagnostics_and_footer_context(tmp_path, repair):
    import project_runner as runner

    def from_log(clock, header, *, other_step=False):
        file = tmp_path / "test.log"
        msg = "1 failed, 3 passed" if repair else "3 passed"
        entries = [header, *["diagnostic " + str(i) for i in range(72)]]
        if other_step:
            entries.insert(4, '步骤 2  ["node", "--test"]')
        if repair:
            entries.extend(["E AssertionError: duration > 0.23s", "FAILED test_rate.py::test_bad"])
        entries.append(f"========= {msg} in {clock} =========")
        raw = ("\n".join(entries) + "\n\n").encode()
        file.write_bytes(raw)
        stage = dict(log=file.name, exit_code=int(repair), diagnosis="test")
        summary = {"stages": {"生成后测试": stage}, "artifacts": []}
        feedback = runner._feedback_from_reports(tmp_path, tmp_path, [], summary)
        chosen = feedback["stages"]["生成后测试"]
        assert chosen["diagnostics"] == raw.decode().splitlines()[-35:]
        prompt = build({"test_execution": chosen} if repair else feedback, repair)
        assert file.read_bytes() == raw and clock in chosen["diagnostics"][-2]
        assert "pytest_continuation" not in prompt and "sentinel-arg" not in prompt
        if repair:
            assert "E AssertionError: duration > 0.23s" in prompt
        return prompt

    hidden = '步骤 1  ["pytest", "sentinel-arg"]'
    assert from_log("0.16s", hidden) == from_log("0.35s", hidden)
    assert "0.16s" in from_log("0.16s", hidden, other_step=True)
    assert "0.16s" in from_log("0.16s", "test runner unspecified")
