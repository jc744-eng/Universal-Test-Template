"""SINGLE-01-FEE-01: in-page rendering, stable failure evidence and partial charges."""
import json

import pytest
from playwright.sync_api import expect

from backend import config
from test_single_inference import page, local_site, peer, settings, fill, send, grant, post


def reject(options, usage):
    options.update(status=422, body=json.dumps(dict(
        error={"message": "private-error-body"}, usage=usage)).encode())


def test_failed_receipt_view(page, peer):
    tab, api = page
    url, seen, options = peer
    s = settings(url)
    reject(options, dict(prompt_tokens=12, completion_tokens=3, total_tokens=15,
                         billed_cost=0.25, currency="CAD"))
    tab.get_by_text("按用户提供", exact=False).check()
    tab.get_by_label("输入单价").fill("5")
    tab.get_by_label("输出单价").fill("10")
    tab.get_by_label("三位大写币种").fill("EUR")
    fill(tab, s)
    with tab.expect_response("**/api/single/send") as response:
        send(tab)
    first = response.value.json()
    assert first["state"] == "invalid" and not first["success"] and "answer" not in first
    assert not first["billing_confirmed"] and first["result"]["charge_uncertain"]
    cost = first["result"]["cost"]
    assert cost["partial"] and cost["simulated"] and cost["source"] == "fixture"
    assert cost["reported_source"] == "service" and cost["rate_source"] == "user"
    assert cost["actual"] == 0.25 and cost["currency"] == "CAD"
    assert cost["estimate"] == "0.00009" and cost["rates_per_million"]["currency"] == "EUR"
    for step in ("first", "query", "reload"):
        if step != "first":
            with tab.expect_response("**/api/single/status") as status:
                if step == "query":
                    tab.get_by_text("只查状态").click()
                else:
                    tab.reload(wait_until="networkidle")
            assert status.value.json() == first
        expect(tab.get_by_test_id("state")).to_have_text("未取得有效回答")
        expect(tab.get_by_test_id("usage")).to_have_text("输入 12 · 输出 3 · 总计 15 tokens")
        expect(tab.get_by_test_id("cost")).to_have_text(
            "服务报告金额 0.25（币种 CAD） · 按用户单价估算 0.00009（币种 EUR）")
        expect(tab.get_by_text("结算未核实", exact=False)).to_be_visible()
        assert not tab.get_by_test_id("answer").count()
        with tab.expect_download() as event:
            tab.get_by_text("导出脱敏回执").click()
        assert json.loads(event.value.path().read_bytes()) == first
    assert len(seen) == 1 and sum(u.endswith("/send") for u in api) == 1
    stored = (config.DATA_DIR / "single.sqlite3").read_bytes()
    for value in ("private-error-body", s["key"], s["endpoint"], s["prompt"]):
        assert value not in json.dumps(first) and value.encode() not in stored


@pytest.mark.parametrize("usage,total,amount,code,estimate", [
    ({}, None, None, None, None),
    (dict(prompt_tokens=2, completion_tokens=5, total_tokens=1,
          actual_cost=0.125, currency="JPY"), None, 0.125, "JPY", None),
    (dict(prompt_tokens=2, completion_tokens=5, actual_cost=1, billed_cost=2,
          currency="CAD"), 7, None, None, "0.000012"),
    (dict(total_tokens=3, actual_cost=-1, currency="bad-code"), 3, None, None, None),
])
def test_partial_reports(client, peer, usage, total, amount, code, estimate):
    url, seen, options = peer
    reject(options, usage)
    body = grant(client, dict(settings(url), rates=dict(input=1, output=2, currency="EUR")))
    first = post(client, "send", **body)
    assert first == post(client, "status", id=body["id"]) == post(client, "send", **body)
    assert len(seen) == 1 and first["state"] == "invalid" and not first["billing_confirmed"]
    result = first["result"]
    assert result["status"] == "error" and result["charge_uncertain"] and result["cost"]["partial"]
    assert result["tokens"]["total_tokens"] == total
    cost = result["cost"]
    assert (cost["actual"], cost["currency"], cost["estimate"]) == (amount, code, estimate)
