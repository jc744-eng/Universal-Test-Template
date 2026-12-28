"""Stage 4 R2. Real web boundaries, loopback failures and comparison lineage."""
import csv
import io
import json

import pytest
from playwright.sync_api import sync_playwright, expect

from backend import runner_bridge as bridge
from conftest import wait_job
from test_entries import local_site
from test_api_evidence import send, RATES
from test_backend_v31 import base_payload
from test_http_mapping import MAP, MODEL, SECRET, reply, url
from utt import model_lab as ml


@pytest.mark.parametrize("layer", ["top", "options", "overrides"])
@pytest.mark.parametrize("amount", [0, 5])
def test_budget_boundaries(layer, amount, client, mock_model, project_copy, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    policy = {"api_policy": {"limit": amount}}
    data = policy if layer == "top" else {layer: policy}
    def unexpected(*args, **kwargs):
        pytest.fail("budget should be refused before selecting a task directory")
    monkeypatch.setattr("backend.app.project_runs_dir", unexpected)
    for extra in ({}, {"baseline_run": "origin"}):
        args = base_payload(project_copy, mock_model, root, **data, **extra)
        result = client.post("/api/runs/start", json=args)
        assert result.status_code == 400 and "费用上限" in result.text
    result = client.post("/api/runs/origin/revise", json=data)
    assert result.status_code == 400 and "费用上限" in result.text
    assert not root.exists() and not mock_model.requests


@pytest.mark.parametrize("mode", ["error", "empty", "http500", "sse", "mapped", "conflict"])
def test_failure_billing(mode, mock_model, tmp_path, monkeypatch):
    path = tmp_path / "failed.json"
    posts = []
    def serve(handler):
        posts.append(handler.rfile.read(int(handler.headers["Content-Length"])))
        usage = dict(prompt_tokens=13, completion_tokens=4, total_tokens=17,
                     actual_cost=0.375, currency="EUR", ignored=SECRET)
        body = dict(usage=usage, error={"message": SECRET}, choices=[dict(message=dict(content="reject"))])
        if mode == "empty":
            body = dict(usage=usage, choices=[])
        if mode == "mapped":
            body = dict(error=True, billing=dict(inCount=13, outCount=4, sum=17),
                        usage=dict(actual_cost=0.375, currency="EUR"))
        if mode == "conflict":
            usage["total_tokens"] = 1
        raw = json.dumps(body).encode()
        if mode == "sse":
            raw = b'data: {"choices":[]}\n\ndata: ' + raw + b'\n\n'
        handler.send_response(500 if mode == "http500" else 200)
        handler.send_header("Content-Type", "text/event-stream" if mode=="sse" else "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_POST", serve)
    extra = dict(api_mapping=MAP, endpoint=url(mock_model)) if mode == "mapped" else {}
    with pytest.raises(ml.ModelCallError):
        send(mock_model, **extra, stream=mode=="sse", retry_ambiguous=True, max_retries=2,
             api_policy=dict(rates=RATES), call_log_path=path)
    row, = ml.load_call_log(path)["calls"]
    assert len(posts) == 1 and SECRET not in path.read_text(encoding="utf-8")
    for data in (row["api_evidence"], ml.call_evidence.project(row)):
        cost = data["cost"]
        assert data["charge_uncertain"] and cost["partial"] and cost["source"] == "service"
        assert cost["actual"] == 0.375 and cost["currency"] == "EUR"
        if mode == "conflict":
            assert row["error_kind"] == "inconsistent_usage"
            assert all(v is None for v in data["tokens"].values()) and cost["estimate"] is None
        else:
            assert data["tokens"] == dict(prompt_tokens=13, completion_tokens=4, total_tokens=17)
            assert cost["estimate"] == "0.000046"


def test_bound_comparison(local_site, client, mock_model, project_copy, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    mapping = dict(MAP, response=dict(MAP["response"], confirmed_temperature="echo.temp",
                                      confirmed_max_tokens="echo.limit"))
    args = base_payload(project_copy, mock_model, root, api_mapping=mapping,
                        api_endpoint=url(mock_model), api_key=SECRET, model=MODEL,
                        stream=False, temperature=0.2, max_tokens=2048)
    def run(payload):
        mock_model.push(dict(json_body=dict(reply(), echo=dict(temp=0.0, limit=1700))))
        r = client.post("/api/runs/start", json=payload)
        assert r.status_code == 200, r.text[:160]
        job = wait_job(client, r.json()["id"])
        assert job["status"] == "succeeded", job.get("error")
        return next(root.rglob(job["result"]["experiment"]))
    base = run(args)
    opts = dict(runs_dir=str(base.parent), baseline_run=base.name, api_key=SECRET,
                variant="Change", overrides=dict(temperature=0.8))
    for limit in [0, 5]:
        rejected = client.post("/api/runs/start", json=dict(opts, options=dict(api_policy=dict(limit=limit))))
        assert rejected.status_code == 400 and len(mock_model.requests) == 1
    child = run(opts)
    query = dict(runs_dir=str(base.parent), experiments=base.name + "," + child.name)
    def compare(fmt):
        response = client.get("/api/compare", params=dict(query, format=fmt))
        assert response.status_code == 200
        return response.content.decode("utf-8-sig")
    md = compare("md")
    rows = list(csv.DictReader(io.StringIO(compare("csv"))))
    assert len(rows) == 2 and "服务端确认温度" in md
    for row, req in zip(rows, mock_model.requests, strict=True):
        value = req["body"]["params"]["heat"]
        assert float(row["request_temperature"]) == value and float(row["confirmed_temperature"]) == 0
        assert row["request_max_tokens"] == "2048" and row["confirmed_max_tokens"] == "1700"
        assert f"| {value} | {value} | 0.0 | 2048 | 2048 | 1700 |" in md
    monkeypatch.setattr(bridge, "discover_preset_runs_dirs", lambda: [dict(label="unit", path=str(base.parent))])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(7000)
            page.goto(local_site + "/#/compare", wait_until="networkidle")
            expect(page.locator(".compare-item")).to_have_count(2)
            page.get_by_text("全选当前").click()
            page.get_by_role("button", name="开始对比").click()
            items = page.get_by_test_id("temperature-evidence")
            expect(items).to_have_count(2)
            for temperature in ("0.2", "0.8"):
                item = items.filter(has_text="请求温度 " + temperature)
                expect(item).to_contain_text("服务端确认温度 0")
                expect(item).to_contain_text("服务端确认 1700")
        finally:
            browser.close()
    log = base / "model_calls.json"
    record = json.loads(log.read_bytes())
    original, = record["calls"]
    for calls in ([original, original], [dict(original, raw_reply_sha256="0"*64)],
                  [dict(original, status="error")], [dict(original, requested_model="other")], []):
        log.write_text(json.dumps(dict(record, calls=calls)), encoding="utf-8")
        row = json.loads(compare("json"))["experiments"][0]
        assert row["configured_temperature"] == 0.2
        for field in ("request_temperature", "confirmed_temperature", "request_max_tokens", "confirmed_max_tokens"):
            assert row[field] is None
