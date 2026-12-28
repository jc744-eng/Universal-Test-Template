"""Third-stage regression tests using synthetic data and actual local job execution."""
import json

import pytest
from conftest import wait_job
from test_backend_v31 import base_payload
from test_http_mapping import MAP, MODEL, SECRET, url, reply
from utt import model_lab


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def setup_response(server, counts):
    server.push(dict(json_body=dict(reply(), billing=counts)))
    return dict(api_mapping=MAP, api_auth="api-key", api_key=SECRET,
                model=MODEL, stream=False, model_retries=2, retry_ambiguous=True)


INVALID = [dict(inCount=23, sum=8), dict(outCount=6, sum=0),
           dict(inCount=4, outCount=5, sum=10), dict(inCount=2, outCount=5, sum=6)]


@pytest.mark.parametrize("counts", INVALID)
def test_invalid_usage(mock_model, tmp_path, counts):
    options = setup_response(mock_model, counts)
    log = tmp_path / "calls.json"
    retries = options.pop("model_retries")
    with pytest.raises(model_lab.ModelCallError, match="用量矛盾"):
        model_lab.call_model(prompt="unit", endpoint=url(mock_model), call_log_path=log,
                             max_retries=retries, retry_backoff=0, **options)
    assert len(mock_model.requests) == 1
    check_error(log)


def check_error(path):
    call, = load(path)["calls"]
    assert call["status"] == "error" and call["error_kind"] == "inconsistent_usage"
    assert call["token_source"] == "missing" and not call.get("usage")
    assert "用量矛盾" in call["error_message"] and SECRET not in path.read_text(encoding="utf-8")
    assert not call["error"]["retryable"]


@pytest.mark.parametrize("counts", [
    {}, {"sum": 8}, {"inCount": 0, "sum": 0}, {"outCount": 7, "sum": 7},
    {"inCount": 2, "sum": 5}, {"outCount": 4, "sum": 12},
    {"inCount": 2, "outCount": 4}, {"inCount": 3, "outCount": 4, "sum": 7},
])
def test_valid_usage(mock_model, counts):
    options = setup_response(mock_model, counts)
    options.pop("model_retries")
    result = model_lab.call_model(prompt="unit", endpoint=url(mock_model), **options)
    usage = result["meta"]["usage"]
    assert usage["token_source"] == ("reported" if counts else "missing")
    assert usage["prompt_tokens"] == counts.get("inCount")
    assert usage["completion_tokens"] == counts.get("outCount")
    assert usage["total_tokens"] == counts.get("sum", 6 if counts else None)
    assert usage["cost"]["actual_charge"] is None
    assert len(mock_model.requests) == 1


def run(client, payload):
    start = client.post("/api/runs/start", json=payload)
    assert start.status_code == 200, start.text[:180]
    return wait_job(client, start.json()["id"])


@pytest.mark.parametrize("counts", INVALID[:2])
def test_reject_job(client, project_copy, mock_model, tmp_path, counts):
    root = tmp_path / "runs"
    options = setup_response(mock_model, counts)
    job = run(client, base_payload(project_copy, mock_model, root, api_endpoint=url(mock_model), **options))
    assert job["status"] == "failed"
    assert len(mock_model.requests) == 1
    path, = root.rglob("model_calls.json")
    check_error(path)
    assert not list(root.rglob("scorecard.json"))
    assert all(SECRET.encode() not in f.read_bytes() for f in root.rglob("*") if f.is_file())


@pytest.mark.parametrize("baseline_ok", [False, True])
def test_mutation_gate(client, project_copy, mock_model, tmp_path, baseline_ok):
    if not baseline_ok:
        # Fails only in the disposable, rewritten project, before any mutation command.
        (project_copy / "tests/test_layout.py").write_text(
            "from pathlib import Path\ndef test_layout():\n    assert (Path(__file__).parents[1] / 'src').is_dir()\n")
    root = tmp_path / "runs"
    options = setup_response(mock_model, dict(inCount=3, sum=3))
    # Reproducible missing dependency even on a host with mutmut installed.
    command = [["{python}", "-c", """raise ModuleNotFoundError("No module named 'mutmut'")""",
                "run", "--paths-to-mutate={focus_paths}"]]
    job = run(client, base_payload(project_copy, mock_model, root, api_endpoint=url(mock_model),
                                    test_command=[["{python}", "-m", "pytest", "-o", "junit_family=xunit1",
                                                   "--junitxml=reports/junit.xml"]],
                                    mutation_command=command, **options))
    assert job["status"] == "succeeded", job.get("error")
    path, = root.rglob("scorecard.json")
    card = load(path)
    stage = load(path.with_name("execution_summary.json"))["stages"]["变异测试"]
    info = stage["mutation_adapter"]
    assert info["baseline_pytest_passed"] is baseline_ok
    assert info["baseline_gate_status"] == ("passed" if baseline_ok else "failed")
    assert [s["exit_code"] for s in stage["step_results"]] == ([0, 1] if baseline_ok else [1])
    expected = "变异工具不可用" if baseline_ok else "适配后基线测试未通过"
    assert stage["diagnosis"] == card["diagnosis"]["变异测试"] == expected
    assert not card["mutation_scores"] and card["evidence_status"] == "partial"
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("counts", [{}, {"outCount": 5, "sum": 5}, {"inCount": 3, "sum": 8},
                                    {"inCount": 2, "outCount": 5, "sum": 7}])
def test_valid_job(client, project_copy, mock_model, tmp_path, counts):
    root = tmp_path / "runs"
    options = setup_response(mock_model, counts)
    job = run(client, base_payload(project_copy, mock_model, root, api_endpoint=url(mock_model), **options))
    assert job["status"] == "succeeded" and len(mock_model.requests) == 1
    path, = root.rglob("model_calls.json")
    call, = load(path)["calls"]
    assert call["status"] == "ok" and call["token_source"] == ("reported" if counts else "missing")
    usage = call["usage"]
    assert usage["prompt_tokens"] == counts.get("inCount")
    assert usage["completion_tokens"] == counts.get("outCount")
    assert usage["total_tokens"] == counts.get("sum")
    assert usage["cost"]["actual_charge"] is None
    assert SECRET not in path.read_text(encoding="utf-8")


def test_missing_step_evidence(tmp_path):
    from utt import mutation_compat
    (tmp_path / mutation_compat.ADAPTER_ROOT_NAME).write_text(json.dumps({"status": "adapted"}))
    for steps in ([], [{"role": "baseline", "exit_code": None, "status": "timeout"}]):
        info = mutation_compat.stage_adapter_info(tmp_path, tmp_path, 1, step_results=steps)
        assert info["baseline_gate_status"] == "unknown"
        assert info["baseline_pytest_passed"] is None
        assert "diagnostic_code" not in info
    info = mutation_compat.stage_adapter_info(tmp_path, tmp_path, 1, step_results=[
        {"role": "baseline", "exit_code": 0}, {"exit_code": 1}])
    assert info["baseline_gate_status"] == "passed"
    assert "diagnostic_code" not in info
