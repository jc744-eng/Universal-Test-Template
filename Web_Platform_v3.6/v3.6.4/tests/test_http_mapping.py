"""Synthetic service intentionally has no model catalog or Chat Completions path."""
import hashlib
import json

import pytest

from conftest import wait_job
from test_backend_v31 import base_payload, reply_text, FAIL_TEST
from utt import http_mapping, model_lab, config_schema

MAP = dict(request=dict(model="engine", prompt="input.query", temperature="params.heat", max_tokens="params.limit"),
           response=dict(text="answers.0.output", model="engine", prompt_tokens="billing.inCount",
                         completion_tokens="billing.outCount", total_tokens="billing.sum"))
MODEL = "test/alias-73"
SECRET = "unit-mapped-only-203"


def url(mock):
    return mock.url.split("/v1/")[0] + "/arbitrary/generate"


def reply(content=None):
    return dict(engine=MODEL, answers=[dict(output=reply_text(content) if content else reply_text())],
                billing=dict(inCount=9, outCount=12, sum=21))


def test_three(client, project_copy, tmp_path, mock_model, monkeypatch):
    monkeypatch.setenv("UNIT_MODEL_API_KEY", SECRET)
    opts = dict(api_policy={"rates": dict(input=1, output=2, currency="CNY")},
                api_mapping=MAP, stream=False, api_auth="api-key", api_endpoint=url(mock_model),
                api_key_env="UNIT_MODEL_API_KEY", api_key="", model=MODEL)
    root = tmp_path / "runs"

    def run(path, payload, text=None):
        mock_model.push(dict(json_body=reply(text)))
        start = client.post(path, json=payload)
        assert start.status_code == 200, start.text[:400]
        job = wait_job(client, start.json()["id"])
        assert job["status"] == "succeeded", job.get("error")
        folder = next(root.rglob(job["result"]["experiment"]))
        if path.endswith("/revise"):
            assert job["result"]["review_required"] and job["result"]["draft_only"]
            params = {"runs_dir": str(folder.parent)}
            child = "/api/runs/" + folder.name
            state = client.get(child, params=params).json()
            assert state["draft_review"]["removed"] == 1
            start = client.post(child + "/execute", json=dict(params, defect_limit=0,
                                 expected_test_snapshot=state["test_snapshots"]["original"]))
            assert start.status_code == 200
            assert wait_job(client, start.json()["id"])["status"] == "succeeded"
        file, = folder.glob("attempts/run-*/inputs/run.json")
        assert json.loads(file.read_text(encoding="utf-8-sig"))["api_mapping"] == MAP
        assert json.loads(file.read_bytes())["api_policy"] == opts["api_policy"]
        return folder

    base = run("/api/runs/start", base_payload(project_copy, mock_model, root, **opts), FAIL_TEST)
    common = dict(runs_dir=str(base.parent))
    run(f"/api/runs/{base.name}/revise", dict(common, revision_variant="Fix", revision_goal="Check boundary",
        defect_limit=0, draft_only=False))
    run("/api/runs/start", dict(common, baseline_run=base.name, variant="Compare",
        overrides=dict(temperature=0.4), strict_single_variable=True))
    assert len(mock_model.requests) == 3
    for request, temperature in zip(mock_model.requests, (0, 0, 0.4)):
        assert request["path"] == "/arbitrary/generate"
        assert {k.lower(): v for k, v in request["headers"].items()}["api-key"] == SECRET
        body = request["body"]
        assert set(body) == {"engine", "input", "params"} and body["engine"] == MODEL
        assert body["input"]["query"] and body["params"] == {"heat": temperature, "limit": 2048}
    assert all(SECRET.encode() not in f.read_bytes() for f in root.rglob("*") if f.is_file())


def test_wire(mock_model):
    mock_model.push(dict(json_body=reply()))
    result = model_lab.call_model(prompt="sample", endpoint=url(mock_model), model=MODEL,
                         api_mapping=MAP, api_auth="api-key", api_key=SECRET, stream=False, max_retries=0)
    meta = result["meta"]
    assert result["text"] == reply_text()
    assert meta["usage"]["total_tokens"] == 21
    assert meta["usage"]["cost"]["actual_charge"] is None
    assert meta["wire"]["server_confirmed"] == {"model": MODEL}
    actual = json.dumps(mock_model.requests[0]["body"], sort_keys=True).encode()
    assert meta["wire"]["request_sha256"] == hashlib.sha256(actual).hexdigest()


@pytest.mark.parametrize("bad", ["a.__proto__", "a.b()", "params", "params.heat", "api_key", "a..b", 5])
def test_reject_paths(bad, mock_model):
    with pytest.raises(ValueError):
        model_lab.call_model(prompt="sample", endpoint=url(mock_model), model=MODEL, stream=False,
            api_mapping=dict(MAP, request=dict(MAP["request"], prompt=bad)))
    assert not mock_model.requests


@pytest.mark.parametrize("patch", [dict(error="bad"), dict(engine="another"), dict(answers=[]),
    dict(billing={"inCount": -1}), dict(billing=dict(inCount=2, outCount=3, sum=10)),
    dict(answers=[dict(output=SECRET)])])
def test_invalid_response(patch, mock_model):
    mock_model.push(dict(json_body={**reply(), **patch}))
    with pytest.raises(model_lab.ModelCallError) as caught:
        model_lab.call_model(prompt="input", endpoint=url(mock_model), model=MODEL, stream=False,
                              api_mapping=MAP, api_auth="api-key", api_key=SECRET, max_retries=0)
    assert SECRET not in str(caught.value)
    assert len(mock_model.requests) == 1


def test_no_catalog_and_no_stream(client, mock_model):
    cfg = dict(endpoint=url(mock_model), model=MODEL, model_mode="api", api_mapping=MAP)
    assert not client.post("/api/models/connection", json=cfg).json()["network_called"]
    assert not client.post("/api/models/simulate", json=dict(cfg, stream=True)).json()["ok"]
    assert client.post("/api/models/simulate", json=dict(cfg, stream=False)).json()["ok"]
    assert not mock_model.requests


def test_diff():
    a = dict(model_mode="api", requirements="test", stream=False, temperature=0)
    b = dict(a, api_mapping=MAP, temperature=0.3)
    for before, after in [(a,b),(b,a)]:
        diff = config_schema.audit_single_variable(before, after)
        assert not diff["ok"] and set(diff["changed_primary"]) == {"api_mapping", "temperature"}


def test_unknown_usage(mock_model):
    mock_model.push(dict(json_body={**reply(), "billing": {}}))
    result = model_lab.call_model(prompt="sample", endpoint=url(mock_model), model=MODEL,
                                   api_mapping=MAP, stream=False, max_retries=0)
    usage = result["meta"]["usage"]
    assert usage["total_tokens"] is None and usage["token_source"] == "missing"
    assert usage["cost"]["actual_charge"] is None and usage["cost"]["knowledge"] == "unknown"


def test_catalog_unavailable(client, mock_model):
    checked = client.post("/api/models/connection", json=dict(endpoint=mock_model.url, model=MODEL)).json()
    assert checked["network_called"] and not checked["inference_called"] and not checked["ok"]
    mock_model.push(dict(content="manual", model=MODEL))
    response = model_lab.call_model(prompt="input", endpoint=mock_model.url, model=MODEL,
                                     stream=False, max_retries=0)
    assert response["text"] == "manual" and len(mock_model.requests) == 1


def test_cli_mapping(project_copy, mock_model):
    import run_experiment
    cfg = dict(project=str(project_copy), model_mode="api", model=MODEL, requirements="unit",
               api_mapping=MAP, api_endpoint=url(mock_model)+"/", stream=False, max_tokens=1024,
               options=dict(focus_files=["src/calc.py"]))
    state = run_experiment._state_for_cli(cfg)
    assert state["api_mapping"] == MAP and state["endpoint"] == cfg["api_endpoint"]
    mock_model.push(dict(json_body=reply()))
    result = model_lab.call_model(prompt="cli", endpoint=state["endpoint"], model=state["model"],
                                  api_mapping=state["api_mapping"], stream=state["stream"], max_retries=0)
    assert result["text"] == reply_text() and mock_model.requests[0]["path"].endswith("/generate/")
    changed = dict(state, endpoint=state["endpoint"].rstrip("/"), temperature=0.5)
    assert "endpoint" in config_schema.audit_single_variable(state, changed)["changed_primary"]
