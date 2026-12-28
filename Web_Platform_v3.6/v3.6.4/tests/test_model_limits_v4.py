"""Offline fixtures for model context limits. No external requests or real credentials."""
import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import app as web, model_connection as service
from test_entries import local_site
from test_local_inference import TEMPLATE
from utt import api_protocol, model_lab


GO = "https://opencode.ai/zen/go/v1/chat/completions"
NEW_GO = "https://opencode.ai/inference/go/openai/v1/chat/completions"
CHAT = "/v1/chat/completions"
MODEL = "deepseek-v4-pro"


def test_go_session_and_http_errors(monkeypatch, tmp_path):
    from io import BytesIO
    from urllib.error import HTTPError
    requests = []
    error = {}
    def reject(request, timeout):
        requests.append({k.lower(): v for k, v in request.header_items()})
        raw = json.dumps({"error": dict(error, message=error.get("message", "") + " private-echo")}).encode()
        raise HTTPError(request.full_url, 400, "Bad Request", {}, BytesIO(raw))
    monkeypatch.setattr(api_protocol, "build_opener", lambda *args: SimpleNamespace(open=reject))

    def check(reason, *, endpoint=NEW_GO, stream=True, run="first", headers=None):
        log = tmp_path / (run + ".json")
        before = len(requests)
        with pytest.raises(model_lab.ModelCallError) as caught:
            model_lab.call_model(prompt="synthetic", endpoint=endpoint, model="deepseek-v4.1-flash",
                                 api_headers=headers, api_key="synthetic-only", stream=stream,
                                 max_retries=2, retry_backoff=0, call_log_path=log)
        assert caught.value.http_status == 400 and len(requests) == before + 1
        record = log.read_text(encoding="utf-8")
        assert reason in str(caught.value) and reason in record
        assert "private-echo" not in record + str(caught.value)
        assert "synthetic-only" not in record
        return requests[-1]

    error = {"message":"Missing header x-opencode-session"}
    first = check("x-opencode-session")
    session = first["x-opencode-session"]
    assert session.startswith("ses_") and "first" not in session
    assert first["user-agent"] == "Universal-Test-Template/4.0"
    assert session not in (tmp_path / "first.json").read_text(encoding="utf-8")
    error = {"code":"unsupported_parameter", "param":"stream_options"}
    assert check("不支持参数 stream_options")["x-opencode-session"] == session
    error = {"message":"max_tokens must be less than the model limit"}
    assert check("max_tokens", stream=False, run="second")["x-opencode-session"] != session
    error = {"code":"model_not_found"}
    assert check("未找到该模型", endpoint=GO, headers={"X-OpenCode-Session":"manual"})["x-opencode-session"] == "manual"
    error = {"message":"other error"}
    for url in ("https://opencode.ai.invalid"+CHAT, "https://opencode.ai:8443/zen/go"+CHAT,
                "https://opencode.ai/zen"+CHAT, "https://gateway.invalid/zen/go"+CHAT):
        assert "x-opencode-session" not in check("检查模型 ID", endpoint=url)


@pytest.fixture
def catalog(monkeypatch):
    fixture = SimpleNamespace(calls=[], status=200, data={}, timeout=False)
    class Connection:
        def __init__(self, host, port, timeout):
            self.host, self.port = host, port
            assert 0 < timeout <= 10

        def request(self, method, path, headers):
            assert method == "GET"
            fixture.calls.append((self.host, self.port, path, headers))
            if fixture.timeout:
                raise TimeoutError()

        def getresponse(self):
            return SimpleNamespace(status=fixture.status, read=lambda n: json.dumps(fixture.data).encode()[:n])

        def close(self):
            pass

    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(service, "HTTPSConnection", Connection)
    monkeypatch.setattr(service, "HTTPConnection", Connection)
    monkeypatch.setattr(model_lab, "_recent_limits", {})
    return fixture


@pytest.mark.parametrize("endpoint,name,context,output", [
    (NEW_GO, "deepseek-v4.1-flash", 1048576, 393216),
    (GO, "glm-5.1", 202752, 32768),
    ("https://open.bigmodel.cn/api/paas/v4/chat/completions", "glm-5.1", 200000, 131072),
    ("https://api.deepseek.com" + CHAT, "deepseek-flash", 1048576, 393216),
    ("https://api.openai.com" + CHAT, "gpt-4.1", 1047576, 32768),
    ("https://api.anthropic.com/v1/messages", "claude-haiku-4-5", 200000, 64000),
    ("https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
     "gemini-2.5-flash", 1048576, 65536),
    ("https://dashscope.aliyuncs.com/compatible-mode" + CHAT, "qwen3.5-plus", 1000000, 65536),
    (GO, "qwen3.5-plus", 262144, 65536),
    ("https://api.moonshot.cn" + CHAT, "kimi-k2.6", 262144, 262144),
    ("https://api.minimax.io" + CHAT, "MiniMax-M2.7", 204800, 131072),
])
def test_local_catalog(endpoint, name, context, output):
    limits = model_lab.provider_limits(endpoint, name)
    assert (limits["context_limit"], limits["output_limit"]) == (context, output)
    assert not model_lab.provider_limits("https://other.invalid" + CHAT, name)


def test_three_levels(client, catalog, monkeypatch):
    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    url = "/api/models/limits"
    headers = {"Origin": str(client.base_url).rstrip("/")}
    payload = dict(model_mode="api", endpoint=GO, model=MODEL, api_key="fake-no-forward")
    def lookup(**kw):
        return client.post(url, json={**payload, **kw}, headers=headers).json()
    assert lookup()["method"] == "local"
    payload["query_provider"] = True
    assert client.post(url, json=payload, headers={"Origin":"https://untrusted.invalid"}).status_code == 403
    assert not catalog.calls
    catalog.data = dict(data=[dict(id=MODEL, limit=dict(context=60000, output=12000))])
    result = lookup()
    assert result["method"] == "provider" and result["context_limit"] == 60000
    assert catalog.calls[0][:3] == ("opencode.ai", None, "/inference/go/v1/models")
    assert "fake-no-forward" not in str(catalog.calls) + str(result)
    assert model_lab.provider_limits(GO, MODEL)["output_limit"] == 12000
    assert model_lab.provider_limits(NEW_GO, MODEL)["output_limit"] == 393216
    assert lookup(query_provider=False, local_only=True)["method"] == "local"
    assert model_lab.provider_limits(GO, MODEL)["output_limit"] == 393216
    catalog.data = dict(data=[dict(id=MODEL)])
    assert lookup(endpoint=NEW_GO)["method"] == "local"
    catalog.status = 302
    assert lookup(endpoint=NEW_GO)["method"] == "local"
    assert len(catalog.calls) == 3
    catalog.timeout = True
    assert lookup(model="unknown-v1")["method"] == "manual"
    before = len(catalog.calls)
    for invalid in ("https://someone:bad@mock.invalid/v1/chat/completions", GO + "?token=bad", "http://mock.invalid"+CHAT):
        assert lookup(endpoint=invalid)["method"] == "manual"
    assert lookup(api_protocol="mapped-json")["method"] == "manual"
    assert len(catalog.calls) == before


def test_custom_catalog_without_output(tmp_path, monkeypatch, catalog):
    custom = tmp_path / "limits.json"
    custom.write_text(json.dumps([dict(hosts=["proxy.invalid"], paths=["/prefix/chat/completions"],
                                      models=["org/alias"], limits=dict(context_limit=34000))]))
    monkeypatch.setenv("UTT_ENDPOINT_LIMITS_FILE", str(custom))
    endpoint = "https://proxy.invalid/prefix/chat/completions"
    result = service.lookup_limits(endpoint, "org/alias", {})
    assert result["context_limit"] == 34000 and "output_limit" not in result
    assert service.lookup_limits(endpoint, "org", {})["method"] == "manual"
    assert not catalog.calls


def test_generic_provider(catalog, monkeypatch):
    monkeypatch.setenv("CUSTOM_API_KEY", "fake-only")
    endpoint = "https://gateway.invalid:8443/team/v7/chat/completions"
    payload = dict(endpoint=endpoint, api_key_env="CUSTOM_API_KEY", api_auth="x-api-key")
    catalog.data = {"data": [{"id":"org/coder", "context_length": 65536, "top_provider":{"max_completion_tokens":8192}}]}
    res = service.lookup_limits(endpoint, "org/coder", payload, True)
    assert (res["context_limit"], res["output_limit"]) == (65536, 8192)
    assert catalog.calls[0][:3] == ("gateway.invalid", 8443, "/team/v7/models")
    assert {k.lower():v for k,v in catalog.calls[0][3].items()}["x-api-key"] == "fake-only"
    assert "fake-only" not in str(res)
    assert service.lookup_limits(endpoint, "org", payload, True)["method"] == "manual"
    for invalid in (True, -1, 0, "65536", 1.5, 2**60, None):
        catalog.data = {"data": [{"id":"a", "context_length":invalid, "max_tokens":2048}]}
        assert service.lookup_limits(endpoint, "a", payload, True)["method"] == "manual"
    catalog.data = {"data":[{"id":"a", "max_model_len":16000}]}
    res = service.lookup_limits(endpoint, "a", payload, True)
    assert res["context_limit"] == 16000 and "output_limit" not in res
    catalog.data["data"].append({"id":"a","context_window":8000})
    assert service.lookup_limits(endpoint, "a", payload, True)["method"] == "manual"


@pytest.mark.parametrize("protocol,endpoint,metadata", [
    ("anthropic-messages", "https://api.anthropic.com/v1/messages", dict(id="demo",max_input_tokens=64000,max_tokens=4096)),
    ("gemini-generate-content", "https://generativelanguage.googleapis.com/v1beta/models/demo:generateContent",
     dict(name="models/demo", inputTokenLimit=64000, outputTokenLimit=4096)),
])
def test_native(protocol, endpoint, metadata, catalog):
    catalog.data = metadata
    payload = dict(endpoint=endpoint, api_protocol=protocol, api_key="demo-test")
    result = service.lookup_limits(endpoint, "demo", payload, True)
    assert result["input_budget"] and result["context_limit"] == 64000 and result["output_limit"] == 4096
    assert catalog.calls[0][2].endswith("/models/demo")


def test_adjust_output_in_profile(local_site, catalog):
    catalog.data = {"data": [dict(id=MODEL, limit=dict(context=1000000, output=384000))]}
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1146, height=885))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-label").fill("Demo")
            page.locator("#mp-endpoint").fill(GO)
            page.locator("#mp-model").fill(MODEL)
            page.get_by_test_id("model-read-limits").click()
            context = page.locator("#mp-context")
            output = page.locator("#mp-max-tokens")
            expect(context).to_have_value("1000000")
            page.get_by_role("button", name="保存为浏览器档案").click()
            edit = page.get_by_role("button", name="编辑", exact=True)
            edit.click(timeout=5000)
            output.fill("3333333")
            fix = page.get_by_test_id("btn-fix-output")
            save = page.get_by_role("button", name="保存修改")
            expect(fix).to_contain_text("384000")
            expect(save).to_be_disabled()
            fix.click()
            expect(output).to_have_value("384000")
            expect(context).to_have_value("1000000")
            expect(page.get_by_test_id("token-limit-error")).not_to_be_visible()
            expect(page.get_by_test_id("token-budget-meter")).to_contain_text("616,000")
            expect(save).to_be_enabled()
            save.click()
            edit.click(timeout=5000)
            expect(output).to_have_value("384000")
            context.fill("32000")
            output.fill("3333333")
            fix.click()
            expect(fix).not_to_be_visible()
            assert 0 < int(output.input_value()) < 32000
            assert len(catalog.calls) == 1
        finally:
            browser.close()


def test_limit_dialog(local_site, catalog):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1200, height=940))
            errors = []
            page.on("pageerror", lambda e:errors.append(str(e)))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-endpoint").fill(GO)
            model = page.locator("#mp-model")
            context = page.locator("#mp-context")
            model.fill("deepseek")
            panel = page.get_by_test_id("model-limits-panel")
            live = panel.get_by_test_id("model-read-limits")
            panel.get_by_role("button", name=MODEL, exact=True).click()
            expect(model).to_have_value(MODEL)
            expect(context).to_have_value("1048576")
            assert not catalog.calls
            catalog.data = {"data":[dict(id=MODEL, limit=dict(context=131072, output=8192))]}
            live.click()
            expect(context).to_have_value("131072")
            expect(panel).to_contain_text("服务商目录")
            panel.scroll_into_view_if_needed()
            page.screenshot(path=str(TEMPLATE / "evidence" / "v4" / "provider-limits.png"), animations="disabled")
            panel.get_by_text("手动填写", exact=True).click()
            expect(context).to_be_focused()
            context.fill("32768")
            live.click()
            expect(live).to_be_enabled()
            expect(context).to_have_value("32768")
            pending = []
            def intercept(route):
                if route.request.post_data_json.get("query_provider"):
                    pending.append(route)
                else:
                    route.continue_()
            page.route("**/api/models/limits", intercept)
            with page.expect_request(lambda r: r.url.endswith("/api/models/limits") and r.post_data_json.get("query_provider")):
                live.click()
            model.fill("unlisted-test")
            expect(panel).to_contain_text("本地暂无匹配资料")
            pending[0].fulfill(json={"context_limit": 99999, "method": "provider", "source": "stale"})
            expect(panel).not_to_contain_text("stale")
            expect(context).to_have_value("32768")
            assert len(catalog.calls) == 2 and not errors
        finally:
            browser.close()
