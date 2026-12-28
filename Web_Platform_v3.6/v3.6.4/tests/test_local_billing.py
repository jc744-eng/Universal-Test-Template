"""Stage 3. All services are temporary loopback fixtures."""
import json
import pytest
from utt import model_lab as ml, call_evidence as ce
from conftest import wait_job
from test_backend_v31 import base_payload, reply_text
from test_local_inference import setup, MODEL, KEY

RATES = dict(input=2, output=5, currency="EUR")
PROTOCOLS = ["ollama", "chat-completions"]


def response(protocol, **fields):
    message = {"content": reply_text()}
    if protocol == "ollama":
        return dict(model=MODEL, done=True, message=message, **fields)
    return dict(model=MODEL, choices=[dict(message=message, finish_reason="stop")], **fields)


def send(peer, protocol, **kw):
    args = setup(peer, protocol, "none")
    args.update(api_policy=dict(rates=RATES), max_retries=3, retry_ambiguous=True)
    return ml.call_model(prompt="synthetic private", **{**args, **kw})["record"]


def failure(peer, protocol, tmp_path, **kw):
    path = tmp_path/"log.json"
    with pytest.raises(ml.ModelCallError):
        send(peer, protocol, call_log_path=path, **kw)
    row, = ml.load_call_log(path)["calls"]
    assert row["status"] == "error"
    data = ce.project(row)
    assert data["charge_uncertain"] and data["cost"]["partial"]
    assert not data["evidence_conflict"]
    return data


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("amount", [0, 1, None, False, ""])
def test_limit(mock_model, protocol, amount):
    with pytest.raises(ValueError, match="上限"):
        send(mock_model, protocol, api_policy=dict(limit=amount, rates=RATES))
    assert not mock_model.requests


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("status", [200, 400, 401, 422, 503])
def test_rejected(mock_model, tmp_path, protocol, status):
    field = "options.num_predict" if protocol == "ollama" else "max_tokens"
    body = response(protocol, error=dict(code="unsupported_parameter", param=field, message=KEY),
                    usage=dict(actual_cost=0.47, currency="USD", prompt_tokens=7, private=KEY))
    mock_model.push(dict(status=status, json_body=body))
    data = failure(mock_model, protocol, tmp_path)
    assert len(mock_model.requests) == 1
    assert data["tokens"] == dict(prompt_tokens=7, completion_tokens=None, total_tokens=None)
    assert data["cost"]["actual"] == 0.47 and data["cost"]["currency"] == "USD"
    assert data["cost"]["estimate"] is None
    assert data["parameters"]["max_tokens"]["state"] == ("unsupported" if status in (400,422) else "unknown")
    assert KEY not in (tmp_path/"log.json").read_text("utf8")


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("usage", [{}, dict(actual_cost=0), dict(prompt_tokens=2,completion_tokens=4)])
def test_unknown(mock_model, protocol, usage):
    body = response(protocol, usage=usage, temperature=0.34, options=dict(num_predict=2048))
    mock_model.push(dict(json_body=body))
    data = ce.project(send(mock_model, protocol))
    assert data["protocol"] == protocol and data["auth"] == "none"
    assert data["request_sha256"] == mock_model.body_digests[0]
    assert data["cost"]["actual"] == usage.get("actual_cost")
    assert data["cost"]["estimate"] == ("0.000024" if "prompt_tokens" in usage else None)
    for name, value in dict(temperature=0.34, max_tokens=2048, stream=False).items():
        assert data["parameters"][name] == dict(configured=value, requested=value, confirmed=None, state="unknown")


@pytest.mark.parametrize("change", [dict(prompt_eval_count=-1), dict(eval_count=True),
                                    dict(prompt_eval_count=2), dict(eval_count=3, prompt_eval_count=10)])
def test_conflicting_native(mock_model, tmp_path, change):
    mock_model.push(dict(json_body=response("ollama", usage=dict(prompt_tokens=10, total_tokens=14,
                         billed_cost=1.27), **change)))
    data = failure(mock_model, "ollama", tmp_path)
    assert len(mock_model.requests) == 1
    assert data["cost"]["actual"] == 1.27 and data["cost"]["estimate"] is None
    assert not any(v is not None for v in data["tokens"].values())


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_timeout(mock_model, tmp_path, protocol):
    mock_model.push(dict(delay=0.35))
    data = failure(mock_model, protocol, tmp_path, timeout=0.1)
    assert len(mock_model.requests) == 1 and data["cost"]["actual"] is None
    assert data["parameters"]["temperature"]["requested"] is None


def test_interruption(mock_model, monkeypatch, tmp_path):
    seen = []
    def partial(handler):
        seen.append(handler.rfile.read(int(handler.headers["Content-Length"])))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b'data: {"usage":{"actual_cost":0.7,"prompt_tokens":17}}\n\n')
    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_POST", partial)
    data = failure(mock_model, "chat-completions", tmp_path, stream=True)
    assert len(seen) == 1 and data["tokens"]["prompt_tokens"] == 17
    assert data["cost"]["actual"] == 0.7 and data["cost"]["estimate"] is None


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_local_export(client, mock_model, project_copy, tmp_path, protocol):
    args = setup(mock_model, protocol, "bearer")
    args["local_endpoint"] = args.pop("endpoint")
    root = tmp_path/"runs"
    cfg = base_payload(project_copy, mock_model, root, **args, api_policy=dict(rates=RATES))
    cfg.pop("api_endpoint")
    for layer in ({'api_policy':dict(limit=0)}, {'options':dict(api_policy=dict(limit=1))},
                  {'overrides':dict(api_policy=dict(limit=1))}):
        assert client.post("/api/runs/start", json={**cfg, **layer}).status_code == 400
    assert not mock_model.requests and not root.exists()
    body = response(protocol, usage=dict(actual_cost=0.15, currency="USD"))
    if protocol == "ollama":
        body.update(prompt_eval_count=2, eval_count=4)
    else:
        body["usage"].update(prompt_tokens=2, completion_tokens=4)
    mock_model.push(dict(json_body=body))
    result = client.post("/api/runs/start", json=cfg)
    assert result.status_code == 200, result.text
    job = wait_job(client, result.json()["id"])
    assert job["status"] == "succeeded", job.get("error")
    name = job["result"]["experiment"]
    folder = next(root.rglob(name))
    snap, = folder.glob("attempts/run-*/inputs/run.json")
    assert json.loads(snap.read_bytes())["api_policy"]["rates"] == RATES
    report = client.get(f"/api/runs/{name}/api-evidence", params=dict(runs_dir=str(folder.parent)))
    assert all(item not in report.text for item in (KEY, MODEL, "127.0.0.1", str(project_copy)))
    row, = report.json()["calls"]
    assert row["protocol"] == protocol and row["auth"] == "bearer"
    assert row["cost"]["estimate"] == "0.000024" and row["cost"]["actual"] == 0.15
    assert row["cost"]["currency"] == "USD" and row["cost"]["rates_per_million"] == RATES
    assert row["tokens"]["total_tokens"] == 6 and len(mock_model.requests) == 1
