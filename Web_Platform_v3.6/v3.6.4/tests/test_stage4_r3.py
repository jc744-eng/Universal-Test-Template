"""Stage 4 R3. Billing parity and internally inconsistent execution evidence."""
import csv
import io
import json

import pytest
from playwright.sync_api import sync_playwright, expect

from backend import runner_bridge as bridge
from conftest import wait_job
from test_api_evidence import RATES, send
from test_backend_v31 import base_payload
from test_entries import local_site
from test_http_mapping import MAP, MODEL, SECRET, reply, url
from utt import model_lab as ml


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("report,amount,currency", [
    ({}, None, None),
    (dict(actual_cost=0, currency="GBP"), 0, "GBP"),
    (dict(actual_cost=0.5), 0.5, None),
    (dict(billed_cost=0.125, currency="EUR"), 0.125, "EUR"),
    (dict(actual_cost=False, currency="USD"), None, None),
])
def test_same_source(mock_model, tmp_path, failed, report, amount, currency):
    body = dict(reply(), usage=dict(report, extra=SECRET))
    if failed:
        body["error"] = dict(message=SECRET)
    mock_model.push(dict(json_body=body))
    log = tmp_path / "calls.json"
    args = dict(api_mapping=MAP, endpoint=url(mock_model), api_policy=dict(rates=RATES),
                call_log_path=log, max_retries=2, retry_ambiguous=True)
    if failed:
        with pytest.raises(ml.ModelCallError):
            send(mock_model, **args)
    else:
        result = send(mock_model, **args)
        assert result["meta"]["usage"]["cost"]["actual_charge"] == amount
    row, = ml.load_call_log(log)["calls"]
    assert len(mock_model.requests) == 1 and SECRET not in log.read_text(encoding="utf-8")
    assert row["usage"]["cost"]["actual_charge"] == amount
    for data in (row["api_evidence"], ml.call_evidence.project(row)):
        cost = data["cost"]
        assert cost["actual"] == amount and cost["currency"] == currency
        assert cost["source"] == ("unknown" if amount is None else "service")
        assert cost["estimate"] == "0.000078" and cost["partial"] is failed


@pytest.mark.parametrize("issue", ["sum", "duplicate", "charges"])
def test_double_reporting(mock_model, tmp_path, issue):
    fields = dict(actual_cost=0.125, currency="EUR")
    fields.update({"sum": dict(total_tokens=1), "duplicate": dict(prompt_tokens=8),
                   "charges": dict(billed_cost=0.25)}[issue])
    mock_model.push(dict(json_body=dict(reply(), usage=fields)))
    log = tmp_path / "calls.json"
    with pytest.raises(ml.ModelCallError):
        send(mock_model, api_mapping=MAP, endpoint=url(mock_model), api_policy=dict(rates=RATES),
             call_log_path=log, max_retries=2, retry_ambiguous=True)
    row, = ml.load_call_log(log)["calls"]
    data = ml.call_evidence.project(row)
    assert len(mock_model.requests) == 1 and data["charge_uncertain"]
    if issue == "charges":
        assert data["cost"]["actual"] is None and data["tokens"]["total_tokens"] == 21
    else:
        assert data["cost"]["actual"] == 0.125 and data["cost"]["estimate"] is None
        assert all(v is None for v in data["tokens"].values())


def test_web_surfaces(local_site, client, mock_model, project_copy, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    mapping = dict(MAP, response=dict(MAP["response"], confirmed_temperature="service.temp",
                                      confirmed_max_tokens="service.limit"))
    mock_model.push(dict(json_body=dict(reply(), service=dict(temp=0.75, limit=1500),
                                       usage=dict(actual_cost=0.05, currency="EUR", ignored=SECRET))))
    args = base_payload(project_copy, mock_model, root, api_mapping=mapping,
                        api_endpoint=url(mock_model), api_key=SECRET, model=MODEL,
                        api_policy=dict(rates=RATES), stream=False, temperature=0.25, max_tokens=2048)
    r = client.post("/api/runs/start", json=args)
    assert r.status_code == 200
    job = wait_job(client, r.json()["id"])
    assert job["status"] == "succeeded" and len(mock_model.requests) == 1
    name = job["result"]["experiment"]
    folder = next(root.rglob(name))
    path = folder / "model_calls.json"
    params = dict(runs_dir=str(folder.parent))
    route = "/api/runs/" + name

    def compare(fmt="json"):
        response = client.get("/api/compare", params=dict(params, experiments=name, format=fmt))
        assert response.status_code == 200
        if fmt == "json":
            return response.json()["experiments"][0]
        return response.content.decode("utf-8-sig")

    def evidence():
        detail = client.get(route, params=params).json()["model_calls"]["calls"][0]
        download = client.get(route + "/api-evidence", params=params)
        assert SECRET not in download.text and detail["api_evidence"] == download.json()["calls"][0]
        return detail["api_evidence"]

    original = path.read_bytes()
    record = json.loads(original)["calls"][0]
    assert record["usage"]["cost"]["actual_charge"] == 0.05
    assert record["api_evidence"]["cost"] == evidence()["cost"]
    assert evidence()["cost"]["actual"] == 0.05
    assert compare()["confirmed_temperature"] == 0.75

    def change(func):
        log = json.loads(original)
        func(log["calls"][0])
        path.write_text(json.dumps(log), encoding="utf-8")

    change(lambda c: c.pop("wire"))
    assert compare()["confirmed_temperature"] == 0.75
    def legacy(call):
        call.pop("wire")
        call.pop("api_evidence")
        call["effective_parameters"] = {"temperature": 0.25}
    change(legacy)
    assert compare()["request_temperature"] == 0.25 and compare()["confirmed_temperature"] is None

    for corrupt in (lambda c: c["wire"]["request_values"].update(temperature=0.2),
                    lambda c: c["wire"]["server_confirmed"].update(max_tokens=1600),
                    lambda c: c["wire"].update(request_sha256="invalid"),
                    lambda c: c["api_evidence"].update(request_sha256="0"*64)):
        change(corrupt)
        row = compare()
        assert row["configured_temperature"] == 0.25 and row["configured_max_tokens"] == 2048
        assert all(row[k] is None for k in ("request_temperature", "confirmed_temperature",
                                           "request_max_tokens", "confirmed_max_tokens"))
        assert "证据不一致" in row["evidence_warning"]
        assert evidence()["evidence_conflict"] and evidence()["cost"]["actual"] is None
    assert "证据不一致" in compare("md")
    item, = csv.DictReader(io.StringIO(compare("csv")))
    assert "证据不一致" in item["evidence_warning"] and not item["confirmed_temperature"]
    monkeypatch.setattr(bridge, "discover_preset_runs_dirs", lambda: [dict(label="unit", path=str(folder.parent))])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(7000)
            page.goto(local_site + "/#/compare", wait_until="networkidle")
            expect(page.locator(".compare-item")).to_have_count(1)
            page.get_by_text("全选当前").click()
            expect(page.get_by_test_id("compare-single")).to_be_visible()
            expect(page.get_by_test_id("quick-compare")).to_have_count(0)
            page.get_by_role("button", name="查看结果（1）", exact=True).click()
            expect(page.get_by_test_id("quick-compare").locator(".open-run")).to_have_count(1)
            page.get_by_test_id("all-metrics").locator(":scope > summary").click()
            entry = page.get_by_test_id("temperature-evidence")
            expect(entry).to_contain_text("证据不一致")
            expect(entry).to_contain_text("请求温度 未核实")
            expect(entry).to_contain_text("服务端确认温度 未核实")
        finally:
            browser.close()
