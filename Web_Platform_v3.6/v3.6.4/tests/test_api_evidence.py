"""Stage 4, production request path with a loopback-only synthetic peer."""
import json
import pytest

from conftest import wait_job
from test_backend_v31 import base_payload, reply_text
from test_http_mapping import MAP, MODEL, SECRET, reply, url
from utt import model_lab as ml

RATES = {"input": 2, "output": 5, "currency": "CNY"}


def send(server, **options):
    cfg = dict(prompt="private-prompt-text", endpoint=server.url, model=MODEL,
               api_key=SECRET, stream=False, max_retries=0, retry_backoff=0)
    return ml.call_model(**{**cfg, **options})


@pytest.mark.parametrize("policy", [
    {"limit": 0}, {"limit": 50, "rates": RATES}, {"limit": None},
    {"rates": dict(RATES, input=-2)}, {"rates": dict(RATES, output=True)},
    {"rates": dict(RATES, currency="usd")}, {"rates": dict(RATES, input=float("nan"))},
    {"capabilities": {"supports_temperature": False}}, {"capabilities": {"supports_stream": False}},
    {"capabilities": {"supports_stream_options": False}}, {"unexpected": 20},
])
def test_no_send(mock_model, policy):
    with pytest.raises(ValueError):
        send(mock_model, api_policy=policy, stream=True)
    assert not mock_model.requests


def test_job_limit(client, mock_model, project_copy, tmp_path):
    for amount in (0, 1, 200):
        payload = base_payload(project_copy, mock_model, tmp_path/"runs",
                               api_policy=dict(limit=amount, rates=RATES))
        r = client.post("/api/runs/start", json=payload)
        assert r.status_code == 400 and "费用上限" in r.text
    payload = base_payload(project_copy, mock_model, tmp_path/"runs", overrides={"api_policy": {"limit": 0}})
    assert client.post("/api/runs/start", json=payload).status_code == 400
    assert not mock_model.requests


@pytest.mark.parametrize("server_temp", [None, 0.4, 0.7, 0])
def test_confirmation(mock_model, server_temp):
    mapping = dict(MAP, response=dict(MAP["response"], confirmed_temperature="metadata.temp",
                                      confirmed_max_tokens="metadata.cap"))
    body = dict(reply(), metadata=dict(temp=server_temp, cap=4096))
    mock_model.push(dict(json_body=body))
    rec = send(mock_model, endpoint=url(mock_model), api_mapping=mapping, temperature=0.4,
               api_policy={"rates": RATES})["record"]
    data = rec["api_evidence"]
    temp = data["parameters"]["temperature"]
    assert temp["configured"] == temp["requested"] == mock_model.requests[0]["body"]["params"]["heat"] == 0.4
    assert temp["confirmed"] == server_temp
    assert temp["state"] == ("unknown" if server_temp is None else "confirmed" if server_temp == 0.4 else "different")
    assert data["parameters"]["max_tokens"]["state"] == "confirmed"
    assert data["parameters"]["stream"]["requested"] is None
    assert data["cost"]["estimate"] == "0.000078" and data["cost"]["actual"] is None


def test_usage_and_billing(mock_model):
    mock_model.push(dict(usage=dict(prompt_tokens=8, completion_tokens=0, actual_cost=0.8, currency="EUR",
                                    private=SECRET)), dict(usage={}), dict(usage=dict(actual_cost=0.1)))
    args = dict(api_policy=dict(rates=RATES))
    rec = send(mock_model, **args)["record"]
    assert SECRET not in json.dumps(rec)
    report = rec["api_evidence"]
    assert report["parameters"]["temperature"]["state"] == "unknown"
    assert report["cost"]["currency"] == "EUR" and report["cost"]["actual"] == 0.8
    assert report["cost"]["estimate"] == "0.000016"
    empty = send(mock_model, **args)["record"]["api_evidence"]
    assert empty["cost"]["estimate"] is None and empty["tokens"]["total_tokens"] is None
    assert send(mock_model, **args)["record"]["api_evidence"]["cost"]["currency"] is None


def test_interrupted_partial(mock_model, monkeypatch, tmp_path):
    seen = []
    def partial(handler):
        seen.append(handler.rfile.read(int(handler.headers["Content-Length"])))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b'data: {"choices":[{"delta":{"content":"partial"}}],"usage":{"prompt_tokens":17,"total_tokens":22}}\n\n')
    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_POST", partial)
    path = tmp_path/"log.json"
    with pytest.raises(ml.ModelCallError):
        send(mock_model, stream=True, retry_ambiguous=True, max_retries=3, call_log_path=path)
    row, = ml.load_call_log(path)["calls"]
    data = row["api_evidence"]
    assert row["status"] == "error" and data["charge_uncertain"] and len(seen) == 1
    assert data["tokens"] == dict(prompt_tokens=17, completion_tokens=None, total_tokens=22)
    assert data["cost"]["actual"] is None and data["cost"]["partial"]


@pytest.mark.parametrize("status", [408, 504, 400])
def test_rejected(mock_model, tmp_path, status):
    path = tmp_path/"log.json"
    mock_model.push(dict(status=status, json_body=dict(error=dict(
        code="unsupported_parameter", param="temperature", message=SECRET))))
    with pytest.raises(ml.ModelCallError):
        send(mock_model, retry_ambiguous=True, max_retries=3, call_log_path=path)
    row, = ml.load_call_log(path)["calls"]
    assert len(mock_model.requests) == 1 and SECRET not in path.read_text(encoding="utf-8")
    assert row["api_evidence"]["parameters"]["temperature"]["state"] == ("unsupported" if status==400 else "unknown")


def test_export(client, project_copy, mock_model, tmp_path):
    mock_model.push(dict(content=reply_text(), model=MODEL))
    root = tmp_path/"runs"
    payload = base_payload(project_copy, mock_model, root, model=MODEL, api_key=SECRET,
                           api_policy={"rates": RATES}, stream=False)
    r = client.post("/api/runs/start", json=payload)
    assert r.status_code == 200, r.text[:240]
    job = wait_job(client, r.json()["id"])
    assert job["status"] == "succeeded", job.get("error")
    name = job["result"]["experiment"]
    folder = next(root.rglob(name))
    params = dict(runs_dir=str(folder.parent))
    snap, = folder.glob("attempts/run-*/inputs/run.json")
    assert json.loads(snap.read_bytes())["api_policy"]["rates"] == RATES
    result = client.get(f"/api/runs/{name}/api-evidence", params=params)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    for private in (SECRET, MODEL, "127.0.0.1", "src/calc.py", str(project_copy), payload["requirements"]):
        assert private not in result.text
    data, = result.json()["calls"]
    assert data["cost"]["estimate"] == "0.000025"
    assert data["parameters"]["stream"]["requested"] is False
    detail = client.get(f"/api/runs/{name}", params=params).json()
    assert detail["model_calls"]["calls"][0]["api_evidence"] == data

    original = snap.read_bytes()
    config = folder / "run.json"
    changed = json.loads(config.read_bytes())
    changed["model"] = "different/model"
    config.write_text(json.dumps(changed), encoding="utf-8")
    r = client.post("/api/runs/start", json=dict(params, baseline_run=name, variant="Check",
                    overrides=dict(temperature=0.4), strict_single_variable=True))
    assert r.status_code == 400 and "原执行快照" in r.text, r.text[:200]
    assert len(mock_model.requests) == 1 and snap.read_bytes() == original


def test_timeout(mock_model, monkeypatch, tmp_path):
    from utt import api_protocol
    calls = []
    def timeout(*args, **kwargs):
        calls.append(1)
        raise TimeoutError("no reply")
    monkeypatch.setattr(api_protocol, "open_model", timeout)
    path = tmp_path/"calls.json"
    with pytest.raises(ml.ModelCallError):
        send(mock_model, retry_ambiguous=True, max_retries=3, call_log_path=path)
    row, = ml.load_call_log(path)["calls"]
    report = row["api_evidence"]
    assert calls == [1] and report["charge_uncertain"]
    assert report["request_sha256"] and report["parameters"]["temperature"]["requested"] is None
    assert report["cost"]["actual"] is None


@pytest.mark.parametrize("stream", [True, False])
def test_echo(mock_model, tmp_path, stream):
    mock_model.push(dict(content="unsafe " + SECRET, stream=stream))
    path = tmp_path/"calls.json"
    with pytest.raises(ml.ModelCallError):
        send(mock_model, call_log_path=path, stream=stream)
    assert SECRET not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("practice", [1, 2, 3])
def test_cli_limit(practice):
    import run_experiment
    with pytest.raises(ValueError, match="费用上限"):
        getattr(run_experiment, f"run_practice{practice}")(
            dict(api_policy=dict(rates=RATES), options=dict(api_policy=dict(limit=0))))
