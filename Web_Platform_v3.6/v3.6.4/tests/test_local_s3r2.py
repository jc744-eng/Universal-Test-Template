"""Regression coverage for sampling, SSE snapshots and local provenance."""
import csv
import io
import json
import pytest

from test_local_billing import (PROTOCOLS, setup, response, send, ml, ce, base_payload, wait_job)


@pytest.fixture(params=PROTOCOLS)
def experiment(request, client, project_copy, tmp_path, mock_model):
    protocol = request.param
    args = setup(mock_model, protocol, "none")
    args["local_endpoint"] = args.pop("endpoint")
    root = tmp_path/"runs"
    cfg = base_payload(project_copy, mock_model, root, **args)
    cfg.pop("api_endpoint")
    spec = dict(json_body=response(protocol))
    mock_model.push(spec, spec)
    started = client.post("/api/runs/start", json=cfg)
    job = wait_job(client, started.json()["id"])
    assert job["status"] == "succeeded"
    folder = next(root.rglob(job["result"]["experiment"]))
    assert len(mock_model.requests) == 1
    return folder, "/api/runs/" + folder.name, dict(runs_dir=str(folder.parent))


@pytest.mark.parametrize("invalid", [-1, False, 1.25])
def test_defect_count_before_any_job(invalid):
    from backend.app import (StartRunRequest, ReviseRequest, ExecuteDraftRequest,
                             ResumeReplyRequest, SampleRequest)
    for cls in (StartRunRequest, ReviseRequest, ExecuteDraftRequest, ResumeReplyRequest, SampleRequest):
        with pytest.raises(ValueError, match="defect_limit"):
            cls(defect_limit=invalid)
        assert cls(defect_limit=0).defect_limit == 0
        assert cls(defect_limit=2).defect_limit == 2
    if type(invalid) is bool:
        with pytest.raises(ValueError, match="times"):
            SampleRequest(times=invalid)


def test_invalid_sampling_cli_limits_precede_loading(monkeypatch, tmp_path):
    import repeat_sampling
    import sys
    for option, bad in (("--defect-limit", "-1"), ("--start", "0"), ("--times", "0")):
        monkeypatch.setattr(sys, "argv", ["repeat_sampling.py", str(tmp_path), option, bad])
        with pytest.raises(SystemExit, match=option):
            repeat_sampling.main()


def test_sample_before_queue(experiment, client, mock_model, monkeypatch):
    from backend.app import job_manager
    folder, route, params = experiment
    body = dict(params, times=1, defect_limit=0)
    with monkeypatch.context() as patch:
        patch.setattr(job_manager, "submit", lambda **kw: pytest.fail("unexpected job"))
        for bad in (-1, True, 1.25):
            r = client.post(route+"/sample", json={**body, "defect_limit": bad})
            assert r.status_code == 422
        for amount in (0, 19):
            policy = dict(api_policy=dict(limit=amount))
            for layer in (policy, dict(options=policy), dict(overrides=policy)):
                r = client.post(route+"/sample", json={**body, **layer})
                assert r.status_code == 400 and "上限" in r.text
        path = folder/"run.json"
        original = path.read_bytes()
        try:
            path.write_text(json.dumps(dict(json.loads(original), api_policy=dict(limit=0))), encoding="utf8")
            assert client.post(route+"/sample", json=body).status_code == 400
        finally:
            path.write_bytes(original)
        assert len(mock_model.requests) == 1
    r = client.post(route+"/sample", json=body)
    assert r.status_code == 200, r.text
    job = wait_job(client, r.json()["id"])
    assert job["status"] == "succeeded", job.get("error")
    assert len(mock_model.requests) == 2


def test_three_views(experiment, client):
    folder, route, params = experiment
    path = folder/"model_calls.json"
    original = path.read_bytes()
    try:
        for case in ("control", "missing", "modified", "no_response", "partial", "legacy"):
            log = json.loads(original)
            row, = log["calls"]
            temp = row["api_evidence"]["parameters"]["temperature"]
            if case == "missing":
                row.pop("wire")
                temp.update(confirmed=0.34, state="confirmed")
            if case == "modified":
                temp["configured"] = 0.77
            if case == "no_response":
                row["wire"]["response_received"] = False
            if case == "partial":
                row["wire"].pop("request_values")
            if case == "legacy":
                row.pop("wire")
                row.pop("api_evidence")
                row["effective_parameters"] = {"temperature": 0.63}
            path.write_text(json.dumps(log), encoding="utf8")
            detail = client.get(route, params=params).json()["model_calls"]["calls"][0]["api_evidence"]
            exported = client.get(route+"/api-evidence", params=params).json()["calls"]
            if case == "legacy":
                assert detail is None and not exported
            else:
                assert exported == [detail]
                assert detail["evidence_conflict"] == (case != "control")
                view = detail["parameters"]["temperature"]
                assert view["configured"] == (None if case == "modified" else 0.34) and view["confirmed"] is None
                assert view["requested"] == (0.34 if case == "control" else None)
            res = client.get("/api/compare", params=dict(params, experiments=folder.name, format="csv"))
            line, = csv.DictReader(io.StringIO(res.content.decode("utf-8-sig")))
            assert line["configured_temperature"] == "0.34"
            assert not line["confirmed_temperature"]
            assert line["request_temperature"] == ("0.34" if case == "control" else "")
    finally:
        path.write_bytes(original)


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("case", ["null", "absent", "repeat", "zero", "tokens", "charge", "currency"])
def test_snapshots(mock_model, tmp_path, monkeypatch, complete, case):
    seen = []
    first = dict(prompt_tokens=17, actual_cost=0 if case=="zero" else 0.42, currency="CAD")
    second = dict(completion_tokens=3)
    second.update({"null":dict(prompt_tokens=None,actual_cost=None,currency=None),
                   "repeat":first, "zero":dict(actual_cost=None), "tokens":dict(prompt_tokens=11),
                   "charge":dict(actual_cost=0), "currency":dict(currency="GBP")}.get(case, {}))
    def events(h):
        seen.append(h.rfile.read(int(h.headers["Content-Length"])))
        h.send_response(200)
        h.send_header("Content-Type","text/event-stream")
        h.send_header("Connection","close")
        h.end_headers()
        stream = [dict(usage=first, choices=[dict(delta=dict(content="fixture"))]), dict(usage=second)]
        h.wfile.write(b"".join(b"data: "+json.dumps(e).encode()+b"\n\n" for e in stream)
                      + (b"data: [DONE]\n\n" if complete else b""))
    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_POST", events)
    conflict = case in ("tokens", "charge", "currency")
    path = tmp_path/"calls.json"
    def invoke():
        return send(mock_model, "chat-completions", stream=True, call_log_path=path)
    if complete and not conflict:
        invoke()
    else:
        with pytest.raises(ml.ModelCallError):
            invoke()
    row, = ml.load_call_log(path)["calls"]
    data = ce.project(row)
    assert len(seen) == 1 and data["charge_uncertain"] == (not complete or conflict)
    if case == "tokens":
        assert data["cost"]["estimate"] is None and data["tokens"]["prompt_tokens"] is None
    else:
        assert data["tokens"] == dict(prompt_tokens=17, completion_tokens=3, total_tokens=20)
    if case in ("charge","currency"):
        assert data["cost"]["actual"] is None
    else:
        assert data["cost"]["actual"] == first["actual_cost"] and data["cost"]["currency"] == "CAD"
