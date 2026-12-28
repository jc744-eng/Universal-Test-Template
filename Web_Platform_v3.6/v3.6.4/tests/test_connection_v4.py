"""Test only in isolated, temporary desktop fixtures against a loopback peer."""
import pytest
from playwright.sync_api import expect, sync_playwright

from backend import app as web, model_connection
from test_entries import local_site
from test_local_inference import TEMPLATE

ROUTE = "/api/models/test-connection"


@pytest.fixture(autouse=True)
def desktop(monkeypatch):
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)


@pytest.fixture
def check(client, mock_model, monkeypatch):
    monkeypatch.setattr(web, "_local_desktop", lambda request: True)
    def post(origin=None, **kwargs):
        payload = dict(confirmed=True, model_mode="api", endpoint=mock_model.url, model="demo")
        headers = {"Origin": origin or str(client.base_url).rstrip("/")}
        return client.post(ROUTE, json={**payload, **kwargs}, headers=headers)
    return post


def test_guard(check, mock_model):
    assert check(confirmed=False).status_code == 403
    assert check(confirmed=1).status_code == 403
    assert check(origin="https://other.invalid").status_code == 403
    for invalid in [dict(model_mode="aup"),dict(prompt="custom"),dict(max_tokens=0),
                    dict(model_mode="local", local_protocol="ollama",endpoint="https://other.invalid/api/chat"),
                    dict(api_key_env="UTT_ACCESS_TOKEN"),dict(api_key_env="MISSING_TEST_API_KEY")]:
        assert not check(**invalid).json()["ok"]
    with model_connection._probe_lock:
        assert not check().json()["ok"]
    assert not mock_model.requests


@pytest.mark.parametrize("protocol", ["api", "chat-completions", "ollama", "anthropic-messages", "gemini-generate-content"])
def test_short_reply(check, mock_model, monkeypatch, protocol):
    monkeypatch.setenv("DEMO_API_KEY", "synthetic-only")
    cfg = dict(max_tokens=384000, api_key_env="DEMO_API_KEY")
    base = mock_model.url.split("/v1/")[0]
    response = {"content":"secret-test-reply"}
    if protocol in ("chat-completions", "ollama"):
        cfg.update(model_mode="local", local_protocol=protocol, api_auth="bearer")
    if protocol == "ollama":
        cfg.update(endpoint=base+"/api/chat")
        response = {"json_body":{"model":"demo","message":{"content":"OK"},"done":True}}
    if protocol == "anthropic-messages":
        cfg.update(endpoint=base+"/v1/messages",api_protocol=protocol,api_auth="x-api-key")
        response = {"json_body":{"model":"demo","content":[{"type":"text","text":"OK"}],"stop_reason":"end_turn"}}
    if protocol == "gemini-generate-content":
        cfg.update(endpoint=base+"/v1beta/models/demo:generateContent",api_protocol=protocol,api_auth="x-goog-api-key")
        response = {"json_body":{"candidates":[{"content":{"parts":[{"text":"OK"}]},"finishReason":"STOP"}]}}
    mock_model.push(response)
    result = check(**cfg)
    assert result.json()["ok"], result.text
    assert result.headers["cache-control"] == "no-store"
    assert "synthetic-only" not in result.text and "secret-test-reply" not in result.text
    req, = mock_model.requests
    assert "Reply only with OK." in str(req["body"])
    assert "128" in str(req["body"]) and "384000" not in str(req["body"])
    assert "synthetic-only" in str(req["headers"])


def test_custom_mapping(check, mock_model):
    from test_http_mapping import MAP, url
    mock_model.push(dict(json_body={"engine":"demo","answers":[{"output":"OK"}]}))
    result = check(api_mapping=MAP, endpoint=url(mock_model), max_tokens=16,
                   api_headers={"X-Team":"demo-team"})
    assert result.json()["ok"], result.text
    req, = mock_model.requests
    assert req["body"]["input"]["query"] == "Reply only with OK."
    assert req["body"]["params"]["limit"] == 16
    assert "demo-team" in str(req["headers"])


@pytest.mark.parametrize("text,finish", [("partial","length"), ("","stop")])
def test_incomplete_reply(check, mock_model, text, finish):
    mock_model.push(dict(content=text, finish_reason=finish))
    result = check()
    assert not result.json()["ok"] and "服务已响应" in result.text
    assert len(mock_model.requests)==1


@pytest.mark.parametrize("status", [400,401,403,429,500])
def test_no_retry(check, mock_model, status):
    mock_model.push(dict(status=status, json_body={"error":{"message":"temperature private-echo"}}))
    result = check(api_key="temp-only")
    assert not result.json()["ok"] and str(status) in result.text
    assert "private-echo" not in result.text and "temp-only" not in result.text
    assert len(mock_model.requests)==1


def test_remember_external_key(local_site, mock_model, tmp_path, monkeypatch, project_copy):
    from backend import runner_bridge
    from test_backend_v31 import reply_text
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    secret = "synthetic-browser-secret"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1140,height=890))
            page.set_default_timeout(7500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(local_site+"/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-label").fill("Demo")
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-model").fill("unlisted-demo")
            page.get_by_role("checkbox",name="支持流式 stream",exact=True).uncheck()
            expect(page.locator("#mp-remember")).to_be_checked()
            page.locator("#mp-key").fill(secret)
            card = page.locator(".model-profile-card")
            dialog = page.get_by_role("dialog",name="测试连接")
            def probe(source, expected):
                source.get_by_text("测试连接",exact=True).click()
                mock_model.push(dict(content="OK"))
                dialog.get_by_text("确认测试",exact=True).click()
                expect(dialog).to_contain_text("连接成功")
                dialog.get_by_text("关闭",exact=True).click()
                expect(dialog).not_to_be_visible()
                assert mock_model.requests[-1]["headers"].get("Authorization") == "Bearer " + expected
            probe(page.get_by_role("dialog",name="新建模型"),secret)
            expect(page.locator("#mp-key")).to_have_value(secret)
            with page.expect_request("**/api/models/simulate") as save:
                page.get_by_text("保存为浏览器档案",exact=True).click()
            assert secret not in save.value.post_data
            expect(card.get_by_test_id("saved-key")).to_be_visible()
            assert len(mock_model.requests) == 1
            page.reload(wait_until="networkidle")
            expect(card.get_by_test_id("saved-key")).to_be_visible()
            assert secret not in str(page.context.storage_state()) + page.content()
            def key_count():
                return page.evaluate("""async () => new Promise(resolve => {
                  const op = indexedDB.open('utt-browser-credentials-v1')
                  op.onsuccess = () => {
                    const db = op.result
                    const all = db.transaction('entries').objectStore('entries').getAll()
                    all.onsuccess = () => resolve(all.result.every(e => e.key.extractable === false &&
                      e.data instanceof ArrayBuffer && e.iv.byteLength === 12) ? all.result.length : -1)
                    db.close()
                  }
                })""")
            assert key_count() == 1
            card.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"saved-key.png"))
            probe(card, secret)
            card.get_by_text("复制",exact=True).click()
            expect(page.locator("#mp-key")).to_have_value("")
            expect(page.get_by_text("移除密钥",exact=True)).to_have_count(0)
            page.locator(".model-editor").get_by_text("取消",exact=True).click()
            card.get_by_text("进入实践 1",exact=True).click()
            expect(page.get_by_test_id("current-model")).to_contain_text("使用已保存密钥")
            page.get_by_text("调整参数与认证").click()
            expect(page.locator("#run-api-key")).to_have_value("")
            page.locator("#new-project-dir").fill(str(project_copy))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            page.locator('input[value="src/calc.py"]').check()
            page.locator('textarea[placeholder*="描述被测行为"]').fill("Check division")
            with page.expect_response("**/api/preflight") as preflight:
                page.get_by_test_id("preflight-btn").click()
            assert preflight.value.json()["ok"] and secret not in preflight.value.text()
            assert len(mock_model.requests) == 2
            mock_model.push(dict(content=reply_text(),model="unlisted-demo"))
            page.get_by_test_id("submit-btn").click()
            page.locator("button").filter(has_text="查看实验 ").first.wait_for(timeout=60000)
            assert len(mock_model.requests) == 3
            assert mock_model.requests[-1]["headers"]["Authorization"] == "Bearer " + secret
            assert secret not in page.content()
            assert all(secret.encode() not in f.read_bytes() for f in runs.rglob("*") if f.is_file())
            page.locator("nav button").filter(has_text="模型管理").click()
            card.get_by_text("编辑",exact=True).click()
            expect(page.locator("#mp-key")).to_have_value("")
            page.locator("#mp-endpoint").fill(mock_model.url.replace("127.0.0.1","localhost"))
            expect(page.get_by_text("移除密钥",exact=True)).to_have_count(0)
            editor = page.get_by_role("dialog",name="编辑模型")
            editor.get_by_text("测试连接",exact=True).click()
            expect(dialog).not_to_contain_text("使用已保存密钥")
            dialog.get_by_text("取消",exact=True).click()
            expect(dialog).not_to_be_visible()
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-auth").select_option("x-api-key")
            expect(page.get_by_text("移除密钥",exact=True)).to_have_count(0)
            page.locator("#mp-auth").select_option("bearer")
            page.locator("#mp-model").fill("different-model")
            expect(page.get_by_text("移除密钥",exact=True)).to_have_count(0)
            page.locator("#mp-model").fill("unlisted-demo")
            expect(page.get_by_text("移除密钥",exact=True)).to_be_visible()
            page.locator("#mp-key").fill("replacement")
            page.get_by_text("保存修改",exact=True).click()
            expect(page.locator("#mp-key")).not_to_be_visible()
            probe(card,"replacement")
            assert key_count() == 1
            card.get_by_text("编辑",exact=True).click()
            page.once("dialog",lambda d:d.accept())
            page.get_by_text("移除密钥",exact=True).click()
            expect(card.get_by_test_id("saved-key")).to_have_count(0)
            assert key_count() == 0
            page.reload(wait_until="networkidle")
            expect(card).to_be_visible()
            expect(card.get_by_test_id("saved-key")).to_have_count(0)
            card.get_by_text("编辑",exact=True).click()
            page.locator("#mp-key").fill("delete-with-profile")
            page.get_by_text("保存修改",exact=True).click()
            expect(card.get_by_test_id("saved-key")).to_be_visible()
            page.once("dialog",lambda d:d.accept())
            card.get_by_text("删除", exact=True).click()
            expect(card).to_have_count(0)
            assert key_count() == 0
            assert not errors, errors
        finally:
            browser.close()


def test_test_connection_dialog(local_site, mock_model):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1120,height=800))
            page.set_default_timeout(6000)
            page.goto(local_site+"/#/models",wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-label").fill("Demo")
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-model").fill("demo")
            editor=page.get_by_role("dialog",name="新建模型")
            dialog=page.get_by_role("dialog",name="测试连接")
            editor.get_by_text("测试连接",exact=True).click()
            dialog.get_by_text("取消",exact=True).click()
            expect(dialog).not_to_be_visible()
            assert not mock_model.requests
            editor.locator("#mp-remember").uncheck()
            editor.locator("#mp-key").fill("temporary-secret")
            editor.get_by_text("测试连接",exact=True).click()
            mock_model.push(dict(content="OK"))
            dialog.get_by_text("确认测试",exact=True).click()
            expect(dialog).to_contain_text("连接成功")
            expect(editor.locator("#mp-key")).to_have_value("")
            dialog.get_by_text("关闭",exact=True).click()
            editor.get_by_text("保存为浏览器档案",exact=True).click()
            card=page.locator(".model-profile-card").filter(has_text="Demo")
            card.get_by_text("测试连接",exact=True).click()
            mock_model.push(dict(status=401))
            dialog.get_by_text("确认测试",exact=True).click()
            expect(dialog).to_contain_text("HTTP 401")
            dialog.get_by_text("关闭",exact=True).click()
            expect(card).to_contain_text("HTTP 401")
            assert len(mock_model.requests) == 2
            assert "temporary-secret" in str(mock_model.requests[0]["headers"])
            assert "temporary-secret" not in str(mock_model.requests[1]["headers"])
            card.get_by_text("测试连接",exact=True).click()
            mock_model.push(dict(content="OK"))
            dialog.get_by_text("确认测试",exact=True).click()
            expect(dialog).to_contain_text("连接成功")
            dialog.get_by_text("关闭",exact=True).click()
            expect(dialog).not_to_be_visible()
            expect(card).to_contain_text("连接成功")
            page.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"test-connection.png"),animations="disabled")
            card.get_by_text("编辑",exact=True).click()
            expect(page.get_by_role("dialog",name="编辑模型").get_by_text("测试连接",exact=True)).to_be_visible()
            assert len(mock_model.requests)==3
        finally:
            browser.close()
