"""A361-08: compare observations within one call without changing its saved ledger."""
from copy import deepcopy
import json

import pytest

from playwright.sync_api import sync_playwright, expect
from backend import runner_bridge as bridge
from test_entries import local_site
from conftest import wait_job
from test_api_evidence import RATES, send
from test_backend_v31 import base_payload
from test_http_mapping import MAP, MODEL, SECRET, reply, url
from utt import call_evidence


def response():
    return dict(reply(), usage=dict(actual_cost=0.125, currency="EUR", ignored=SECRET))


@pytest.fixture
def row(mock_model):
    mock_model.push(dict(json_body=response()))
    return send(mock_model, endpoint=url(mock_model), api_mapping=MAP,
                api_policy=dict(rates=RATES))["record"]


@pytest.mark.parametrize("path,value,issue", [
    ("wire.reported_usage.actual_cost", 0, "amount"),
    ("usage.cost.actual_charge", 0.25, "amount"),
    ("api_evidence.cost.actual", 4.25, "amount"),
    ("api_evidence.cost.actual", True, "amount"),
    ("wire.reported_usage.currency", "JPY", "currency"),
    ("usage.cost.currency", "USD", "currency"),
    ("api_evidence.cost.currency", "CNY", "currency"),
    ("wire.reported_usage.prompt_tokens", 4, "tokens"),
    ("usage.completion_tokens", 7, "tokens"),
    ("api_evidence.tokens.total_tokens", 2, "tokens"),
    ("api_evidence.tokens.prompt_tokens", False, "tokens"),
    ("api_evidence.cost.rates_per_million.input", 5, "rates"),
])
def test_mutation(row, path, value, issue):
    parent = row
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[key]
    parent[field] = value
    original = deepcopy(row)
    view = call_evidence.project(row)
    assert row == original and view["evidence_conflict"] and view["charge_uncertain"]
    assert view["conflict_fields"] == [issue]
    cost = view["cost"]
    if issue in ("amount", "currency"):
        assert cost["actual"] is None and cost["source"] == "unknown"
        assert cost["currency"] is None and cost["estimate"] == "0.000078"
    else:
        assert cost["estimate"] is None and cost["actual"] == 0.125
        assert cost["currency"] == "EUR" and cost["source"] == "service"
    if issue == "tokens":
        assert all(n is None for n in view["tokens"].values())


def test_legacy_partial(row):
    evidence = row["api_evidence"]
    evidence.pop("call_id_sha256")
    row.pop("wire")
    row.pop("usage")
    evidence["cost"]["actual"] = 0
    evidence["cost"].pop("currency")
    view = call_evidence.project(row)
    assert not view["evidence_conflict"] and view["cost"]["actual"] == 0
    assert view["cost"]["currency"] is None
    evidence["cost"].pop("actual")
    view = call_evidence.project(row)
    assert not view["evidence_conflict"] and view["cost"]["actual"] is None
    assert view["cost"]["source"] == "unknown"


def test_same_request_same_charge_different_call(row, mock_model):
    mock_model.push(dict(json_body=response()))
    second = send(mock_model, endpoint=url(mock_model), api_mapping=MAP,
                  api_policy=dict(rates=RATES))["record"]
    assert row["wire"] == second["wire"] and row["call_id"] != second["call_id"]
    row["api_evidence"] = second["api_evidence"]
    view = call_evidence.project(row)
    assert view["conflict_fields"] == ["call_id"] and view["cost"]["actual"] is None
    assert view["cost"]["estimate"] is None
    # Old evidence without a call ID still checks the redundant observations.
    row["api_evidence"].pop("call_id_sha256")
    row["api_evidence"]["cost"]["actual"] = 0.5
    assert call_evidence.project(row)["conflict_fields"] == ["amount"]


def test_partial_counters_cannot_be_combined(row):
    row["wire"]["reported_usage"] = {"total_tokens": 8}
    row["usage"] = {"completion_tokens": 6}
    row["api_evidence"]["tokens"] = {"prompt_tokens": 4}
    view = call_evidence.project(row)
    assert view["conflict_fields"] == ["tokens"] and view["cost"]["estimate"] is None


def test_detail_and_download(client, project_copy, mock_model, tmp_path, local_site, monkeypatch):
    mock_model.push(dict(json_body=response()))
    root = tmp_path / "runs"
    args = base_payload(project_copy, mock_model, root, api_mapping=MAP,
                        api_endpoint=url(mock_model), api_key=SECRET, model=MODEL,
                        api_policy=dict(rates=RATES), stream=False)
    result = client.post("/api/runs/start", json=args)
    assert result.status_code == 200
    job = wait_job(client, result.json()["id"])
    assert job["status"] == "succeeded"
    name = job["result"]["experiment"]
    folder = next(root.rglob(name))
    path = folder / "model_calls.json"
    route = "/api/runs/" + name
    params = dict(runs_dir=str(folder.parent))
    original = path.read_bytes()
    for issue in ("rates", "currency", "tokens", "amount"):
        log = json.loads(original)
        call, = log["calls"]
        if issue == "amount":
            call["usage"]["cost"]["actual_charge"] = 99
        elif issue == "currency":
            call["wire"]["reported_usage"]["currency"] = "GBP"
        elif issue == "tokens":
            call["api_evidence"]["tokens"]["total_tokens"] = 9
        else:
            call["api_evidence"]["cost"]["rates_per_million"]["output"] = 7
        saved = json.dumps(log).encode()
        path.write_bytes(saved)
        detail = client.get(route, params=params).json()["model_calls"]["calls"][0]
        export = client.get(route + "/api-evidence", params=params)
        view, = export.json()["calls"]
        assert view == detail["api_evidence"] and view["conflict_fields"] == [issue]
        assert view["cost"]["actual"] == detail["usage"]["cost"]["actual_charge"]
        assert view["cost"]["currency"] == detail["usage"]["cost"]["currency"]
        assert view["tokens"]["total_tokens"] == detail["usage"]["total_tokens"]
        assert SECRET not in export.text and path.read_bytes() == saved
    assert len(mock_model.requests) == 1

    monkeypatch.setattr(bridge, "discover_preset_runs_dirs", lambda: [dict(label="unit", path=str(folder.parent))])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(7000)
            page.goto(local_site + "/#/experiments", wait_until="networkidle")
            page.locator("tr.clickable").first.click()
            page.locator(".tab-btn").filter(has_text="模型调用与用量").click()
            panel = page.get_by_test_id("api-evidence")
            expect(panel.get_by_role("alert")).to_contain_text("报告金额")
            expect(panel).to_contain_text("服务端扣费记录 未知")
            expect(panel).to_contain_text("0.000078 CNY")
            assert path.read_bytes() == saved and len(mock_model.requests) == 1
        finally:
            browser.close()
