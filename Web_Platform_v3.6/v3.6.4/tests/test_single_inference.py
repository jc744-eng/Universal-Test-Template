"""Only synthetic inputs, two isolated loopback receivers and the built website."""
import hashlib
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import config, single_inference as single
from test_entries import local_site


@pytest.fixture
def peer():
    seen = []
    options = {"status": 200, "body": b'{"error":"temperature unsupported"}'}

    class Sink(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            seen.append(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if options["status"] is None:
                self.close_connection = True
                return
            self.send_response(options["status"])
            if options.get("redirect"):
                self.send_header("Location", options["redirect"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(options["body"])

        do_GET = do_POST

    with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/custom/chat/completions", seen, options
        finally:
            server.shutdown()
            thread.join(3)


def settings(url):
    return dict(endpoint=url, auth="bearer", model="alias-B", key="synthetic-key-only",
                prompt="Give one short answer.", temperature=0, max_tokens=32, rates=None)


def post(client, action, **body):
    response = client.post("/api/single/" + action, json=body)
    assert response.status_code == 200
    return response.json()


def grant(client, s):
    r = post(client, "preview", settings=s)
    assert r["state"] == "ready" and r["counts"] == single.ZERO
    return dict(id=r["id"], ticket=r["ticket"], settings=s, confirmed=True)


def test_independent_sends_and_private_receipts(client, mock_model):
    s = dict(settings(mock_model.url), rates=dict(input=2, output=5, currency="USD"))
    for n in range(2):
        body = grant(client, s)
        assert len(mock_model.requests) == n
        record = post(client, "send", **body)
        assert record["state"] == "ok"
        assert record.pop("answer") == "{}"
        assert record["counts"] == dict(non_generation=0, transport=1, sent=1, peer=1)
        assert record["request_sha256"] == mock_model.body_digests[n]
        assert record["result"]["cost"]["estimate"] == "0.000025"
        assert record["result"]["cost"]["actual"] is None
        assert record["result"]["tokens"]["total_tokens"] == 8
        assert post(client, "send", **body) == post(client, "status", id=body["id"]) == record
        assert len(mock_model.requests) == n+1
        for secret in (s["key"], s["endpoint"], s["prompt"], s["model"], body["ticket"]):
            assert secret not in json.dumps(record)
            assert secret.encode() not in (config.DATA_DIR / "single.sqlite3").read_bytes()


@pytest.mark.parametrize("change", [dict(endpoint="https://example.invalid/chat/completions"),
    dict(auth="api-key"), dict(key="other-key"), dict(model="alias-X"), dict(prompt="new input"),
    dict(max_tokens=1), dict(temperature=0.1), dict(rates=dict(input=0, output=0, currency="USD")),
    dict(model_retries=2), dict(limit=1), dict(project="forbidden")])
def test_irreversible_change(client, mock_model, change):
    s = settings(mock_model.url)
    body = grant(client, s)
    assert post(client, "send", **dict(body, settings=dict(s, **change)))["state"] == "revoked"
    assert post(client, "send", **body)["state"] == "revoked"
    assert not mock_model.requests


def test_no_authority(client, mock_model, monkeypatch):
    s = settings(mock_model.url)
    for change in [dict(endpoint="http://example.invalid/chat/completions"),
                   dict(endpoint=mock_model.url+"?key=x"), dict(limit=0), dict(max_tokens=True),
                   dict(retry_ambiguous=True), dict(rates={"limit": 1}), dict(prompt="")]:
        assert client.post("/api/single/preview", json={"settings": dict(s, **change)}).status_code == 400
    remote = dict(s, endpoint="https://example.invalid/v2/chat/completions")
    r = post(client, "preview", settings=remote)
    assert r["state"] == "blocked" and not r["ticket"] and r["counts"] == single.ZERO
    assert post(client, "send", id=r["id"], confirmed=True, settings=remote)["state"] == "blocked"
    body = grant(client, s)
    assert client.post("/api/single/send", json=dict(body, ticket="wrong")).status_code == 403
    assert post(client, "send", **dict(body, confirmed=1))["state"] == "revoked"
    monkeypatch.setattr(single, "TTL", -1)
    assert post(client, "send", **grant(client, s))["state"] == "expired"
    assert not mock_model.requests


def test_concurrent(client, mock_model):
    mock_model.push(dict(delay=.2))
    body = grant(client, settings(mock_model.url))
    gate = threading.Barrier(8)

    def submit(_):
        gate.wait(timeout=10)
        return post(client, "send", **body)

    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(submit, range(8)))
    assert sum("answer" in r for r in replies) == len(mock_model.requests) == 1
    assert post(client, "status", id=body["id"])["state"] == "ok"


def test_interrupted_claim(client, monkeypatch, mock_model):
    body = grant(client, settings(mock_model.url))
    class Interrupted(BaseException):
        pass
    def crash(*args):
        raise Interrupted
    with monkeypatch.context() as patch:
        patch.setattr(single, "execute", crash)
        with pytest.raises(Interrupted):
            single.dispatch("send", body)
    record = post(client, "send", **body)
    assert record["state"] == "claimed" and record["counts"]["sent"] is None
    assert not mock_model.requests


def test_process_restart_after_delivery(client, mock_model):
    body = grant(client, settings(mock_model.url))
    # First worker exits after receiving HTTP headers but before committing the receipt.
    # Second worker opens the same database from scratch and receives the entire same POST.
    program = """
import json, os, sys
from backend import config, single_inference as single
assert sys._utt_offline_ready and sys._utt_offline_guard_installed
if sys.argv[1] == 'interrupt':
    single.Transport.received = lambda *args: os._exit(73)
record = single.dispatch("send", json.load(sys.stdin))
assert record["state"] == "written" and record["counts"]["peer"] is None
"""
    for mode, expected in (("interrupt", 73), ("recover", 0)):
        worker = subprocess.run([sys.executable, "-B", "-c", program, mode],
                                input=json.dumps(body).encode(), timeout=20)
        assert worker.returncode == expected
        assert len(mock_model.requests) == 1
    assert post(client, "status", id=body["id"])["counts"]["peer"] is None


def test_failure_inside_transport(client, monkeypatch, mock_model):
    def fail(*args, **kwargs):
        raise OSError
    monkeypatch.setattr(single.api_protocol._HTTP, "connect", fail)
    body = grant(client, settings(mock_model.url))
    record = post(client, "send", **body)
    assert record["counts"] == dict(non_generation=0, transport=1, sent=None, peer=None)
    assert record == post(client, "send", **body)
    assert not mock_model.requests


@pytest.fixture
def page(local_site):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page(viewport={"width": 1160, "height": 940})
            tab.set_default_timeout(5000)
            errors, api = [], []
            tab.on("pageerror", lambda err: errors.append(err))
            tab.on("request", lambda req: api.append(req.url) if "/api/" in req.url else None)
            from legacy_check import mount_legacy
            mount_legacy(tab, local_site, "single")
            assert not api
            yield tab, api
            assert not errors
            assert all(url.startswith(local_site+"/api/single/") for url in api)
        finally:
            browser.close()


def fill(tab, s):
    tab.get_by_label("完整服务地址").fill(s["endpoint"])
    tab.get_by_label("模型 ID").fill(s["model"])
    tab.get_by_label("认证方式").select_option(s["auth"])
    tab.get_by_label("临时模型专用密钥").fill(s["key"])
    tab.get_by_label("短输入").fill(s["prompt"])
    tab.get_by_text("本地预检并核对").click()
    expect(tab.get_by_text("确认发送一次")).to_be_disabled()
    tab.get_by_text("我确认密钥归属", exact=False).check()


def send(tab):
    tab.get_by_text("确认发送一次").evaluate("(b) => { b.click(); b.click() }")


@pytest.mark.parametrize("auth", ["bearer", "x-api-key", "api-key"])
def test_browser_swap(page, mock_model, peer, auth):
    tab, api = page
    wrong, seen, _ = peer
    fill(tab, settings(wrong))
    tab.get_by_text("返回修改并撤销确认").click()
    expect(tab.get_by_label("临时模型专用密钥")).to_have_value("")
    s = dict(settings(mock_model.url.replace("/v1/", "/tenant/v3/")), auth=auth,
             model="changed-id", key="new-model-secret", prompt="只回复数字 7")
    mock_model.push(dict(content="<b>7</b>"))
    fill(tab, s)
    assert not mock_model.requests and not seen
    send(tab)
    expect(tab.get_by_test_id("answer")).to_have_text("<b>7</b>")
    assert not tab.get_by_test_id("answer").locator("b").count()
    tab.reload(wait_until="networkidle")
    expect(tab.get_by_test_id("state")).to_have_text("已取得有效回答")
    assert not tab.get_by_test_id("answer").count()
    assert len(mock_model.requests) == 1 and not seen
    req = mock_model.requests[0]
    assert req["path"] == "/tenant/v3/chat/completions"
    assert req["body"] == dict(model=s["model"], messages=[dict(role="user", content=s["prompt"])],
                               temperature=0, max_tokens=32, stream=False)
    field, prefix = single.api_protocol.HEADERS[auth]
    assert {k.lower():v for k,v in req["headers"].items()}[field.lower()] == prefix+s["key"]
    assert sum(u.endswith("/send") for u in api) == 1
    with tab.expect_download() as event:
        tab.get_by_text("导出脱敏回执").click()
    text = event.value.path().read_text(encoding="utf-8")
    assert json.loads(text)["request_sha256"] == mock_model.body_digests[0]
    assert all(v not in text for v in [s["key"], s["endpoint"], s["prompt"], "<b>7</b>"])


@pytest.mark.parametrize("code", [401, 429, 400, 307, 200, None])
def test_browser_failure(page, peer, mock_model, code, client):
    tab, api = page
    url, seen, options = peer
    options.update(status=code, redirect=mock_model.url)
    if code == 200:
        options["body"] = b"<html>Sign in</html>"
    fill(tab, settings(url))
    assert not seen
    with tab.expect_response("**/api/single/send") as response:
        send(tab)
    record = response.value.json()
    assert record["state"] == ("uncertain" if code is None else "invalid")
    assert record["counts"] == dict(non_generation=0, transport=1, sent=1, peer=None if code is None else 1)
    assert record["http_status"] == code and not record["success"] and not record["billing_confirmed"]
    assert len(seen) == 1 and hashlib.sha256(seen[0]).hexdigest() == record["request_sha256"]
    tab.reload(wait_until="networkidle")
    expect(tab.get_by_test_id("state")).to_contain_text("未知" if code is None else "未取得")
    tab.get_by_text("只查状态").click()
    assert post(client, "send", id=record["id"]) == record
    assert sum(u.endswith("/send") for u in api) == 1 and len(seen) == 1 and not mock_model.requests


def test_website_401(page, mock_model, monkeypatch):
    from backend import app
    tab, api = page
    fill(tab, settings(mock_model.url))
    monkeypatch.setattr(app, "ACCESS_TOKEN", "new-site-password")
    dialogs = []
    tab.on("dialog", lambda d: (dialogs.append(True), d.accept("new-site-password")))
    send(tab)
    expect(tab.get_by_role("alert")).to_contain_text("网站口令无效")
    tab.get_by_label("网站访问口令").fill("new-site-password")
    tab.get_by_text("只查状态").click()
    expect(tab.get_by_test_id("state")).to_have_text("尚未发送")
    assert sum(u.endswith("/send") for u in api) == 1 and not dialogs and not mock_model.requests


def test_website_loses_result_after_send(page, mock_model):
    tab, api = page
    fill(tab, settings(mock_model.url))
    def replace_response(route):
        received = route.fetch(max_redirects=0)
        assert received.json()["state"] == "ok"
        route.fulfill(status=401, body="")
    tab.route("**/api/single/send", replace_response)
    send(tab)
    expect(tab.get_by_role("alert")).to_contain_text("网站口令无效")
    tab.reload(wait_until="networkidle")
    expect(tab.get_by_test_id("state")).to_have_text("已取得有效回答")
    assert sum(u.endswith("/send") for u in api) == 1 and len(mock_model.requests) == 1
