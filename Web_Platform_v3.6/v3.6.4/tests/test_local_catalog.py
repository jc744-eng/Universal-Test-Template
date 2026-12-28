"""Two unrelated loopback protocols. No model runtime, real credentials or inference."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import pytest
from playwright.sync_api import expect, sync_playwright
from test_entries import local_site, new_profile, select_model_panel, tune_saved_profile


@pytest.fixture
def peer(request):
    family = getattr(request, "param", socket.AF_INET)
    class Server(ThreadingHTTPServer):
        address_family = family

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.calls.append((self.command, self.path, self.headers.get("Authorization")))
            code, payload = self.server.responses.get(self.path, (404, {}))
            if callable(payload):
                payload = payload()
            self.send_response(code)
            if code == 302:
                self.send_header("Location", self.server.base + "/trap")
            self.end_headers()
            self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

        do_POST = do_GET
        def log_message(self, *args):
            pass

    host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    with Server((host, 0), Handler) as s:
        s.base = "http://" + ("[::1]" if host == "::1" else host) + ":" + str(s.server_port)
        s.endpoint = s.base + "/edge/v2/chat/completions"
        s.calls = []
        s.responses = {"/edge/v2/models": (200, {"data": [{"id":"alpha/new"}, {"id":"alpha/new"}]}),
                       "/api/tags": (200, {"models":[{"name":"other:tag"}]}),
                       "/api/ps": (200, {"models":[]})}
        t = threading.Thread(target=s.serve_forever, kwargs={"poll_interval":.03}, daemon=True)
        t.start()
        try:
            yield s
        finally:
            s.shutdown()
            t.join(2)


def query(client, peer, protocol="chat-completions", endpoint=None):
    return client.get("/api/models/local", params={"endpoint": endpoint or peer.endpoint, "protocol": protocol})


@pytest.mark.parametrize("peer", [socket.AF_INET, socket.AF_INET6], indirect=True)
def test_two_protocols_same_port(client, peer, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", peer.base + "/trap")
    monkeypatch.setenv("NO_PROXY", "")
    res = query(client, peer).json()
    assert res["available"] and [x["name"] for x in res["models"]] == ["alpha/new"]
    assert res["models"][0]["running"] is None
    native = query(client, peer, "ollama", peer.base+"/v1/chat/completions").json()
    assert native["models"][0]["running"] is False
    assert peer.calls == [("GET", p, None) for p in ("/edge/v2/models", "/api/tags", "/api/ps")]


@pytest.mark.parametrize("code", [401,403,404,302,500])
def test_no_fallback(client, peer, code):
    peer.responses["/edge/v2/models"] = (code, {"message":"must-not-echo"})
    r = query(client, peer).json()
    assert not r["available"] and str(code) in r["error"] and "must-not-echo" not in str(r)
    assert peer.calls == [("GET","/edge/v2/models",None)]


@pytest.mark.parametrize("payload", [b"junk", {"data": {}}, {"data":[{"id":42}]}, pytest.param(b"x"*2097153, id="over-2MiB")])
def test_invalid_response(client,peer,payload):
    peer.responses["/edge/v2/models"]=(200,payload)
    assert not query(client,peer).json()["available"]
    assert len(peer.calls)==1


@pytest.mark.parametrize("target",["http://example.invalid/v1/chat/completions","http://127.0.0.1:0/v1/chat/completions",
    "http://u:p@127.0.0.1/v1/chat/completions", "{base}/api/chat", "{base}/v1/chat/completions?x",
    "{base}/v1/chat/completions#", "{base}/../chat/completions","{base}//evil/chat/completions"])
def test_reject(client, peer, target):
    assert query(client,peer,endpoint=target.format(base=peer.base)).status_code==400
    assert not peer.calls


def test_unknown(client,peer):
    assert query(client,peer,"guess").status_code==400 and not peer.calls


def test_state_unknown(client,peer):
    peer.responses["/api/ps"]=(403,{})
    result=query(client,peer,"ollama",peer.base+"/v1/chat/completions").json()
    assert result["available"] and result["models"][0]["running"] is None


def test_cli_matches_web(client,peer,capsys):
    from utt.local_catalog import main
    assert main(["--endpoint",peer.endpoint,"--protocol","chat-completions"])==0
    assert json.loads(capsys.readouterr().out)==query(client,peer).json()
    assert peer.calls==[("GET","/edge/v2/models",None)]*2


def test_browser_catalog(local_site,peer):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab=browser.new_page()
            tab.goto(local_site+"/#/models",wait_until="networkidle")
            new_profile(tab, "local")
            tab.locator("#mp-endpoint").fill(peer.endpoint)
            tab.locator("#mp-model").fill("manual/unknown")
            tab.locator("#mp-catalog").select_option("chat-completions")
            assert not peer.calls
            tab.locator("#mp-discover").click()
            expect(tab.locator("#mp-installed")).to_contain_text("alpha/new")
            expect(tab.locator("#mp-model")).to_have_value("manual/unknown")
            tab.locator("#mp-catalog").select_option("ollama")
            expect(tab.locator("#mp-installed")).to_have_count(0)
            tab.locator("#mp-catalog").select_option("chat-completions")
            peer.responses["/edge/v2/models"]=(404,{})
            tab.locator("#mp-discover").click()
            expect(tab.locator(".model-editor .catalog")).to_contain_text("HTTP 404")
            expect(tab.locator("#mp-model")).to_have_value("manual/unknown")
            assert peer.calls==[("GET","/edge/v2/models",None)]*2
        finally:
            browser.close()


def test_catalog_requires_explicit_selection(client,peer):
    for invalid in (None, "unknown", ["ollama"]):
        assert client.post("/api/models/local",json=dict(endpoint=peer.endpoint,protocol=invalid)).status_code==400
    assert not peer.calls


def test_empty_list_and_localhost(client,peer):
    peer.endpoint=peer.endpoint.replace("127.0.0.1","localhost")
    peer.responses["/edge/v2/models"]=(200,{"data":[]})
    res=query(client,peer).json()
    assert res["available"] and not res["models"] and res["inference"]=="unknown"
    assert len(peer.calls)==1


def test_native_info_only_on_demand(client,peer):
    peer.responses["/api/show"]=(200,{"model_info":{"general.architecture":"ar","ar.context_length":512}})
    url=peer.base+"/v1/chat/completions"
    params=dict(model_mode="local",endpoint=url,model="other:tag")
    assert client.post("/api/models/limits",json=params).json()["context_limit"]==512
    assert peer.calls==[("GET","/api/tags",None),("POST","/api/show",None)]


def test_save_reload_and_reuse(local_site,peer):
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            tab=browser.new_page()
            tab.goto(local_site+"/#/models",wait_until="networkidle")
            new_profile(tab, "local")
            tab.locator("#mp-label").fill("My loopback service")
            tab.locator("#mp-endpoint").fill(peer.endpoint)
            tab.locator("#mp-model").fill("manual/unknown")
            tab.get_by_role("button",name="保存为浏览器档案").click()
            card=tab.locator(".model-profile-card")
            expect(card).to_have_count(1)
            tab.reload(wait_until="networkidle")
            select_model_panel(tab, "local")
            expect(card).to_have_count(1)
            assert peer.calls==[]
            card.get_by_text("接口与能力", exact=True).click()
            card.locator("select[id$='-catalog']").select_option("chat-completions")
            card.get_by_role("button",name="查询目录").click()
            expect(card).to_contain_text("目录未列出此 ID")
            tab.goto(local_site+"/#/practice-1")
            tune_saved_profile(tab)
            expect(tab.locator("#experiment-model-id")).to_have_value("manual/unknown")
            tab.locator("#run-catalog").select_option("chat-completions")
            tab.locator("#run-discover").click()
            tab.locator("#run-installed").select_option("alpha/new")
            expect(tab.locator("#experiment-model-id")).to_have_value("alpha/new")
            assert peer.calls==[("GET","/edge/v2/models",None)]*2
        finally:
            browser.close()



def test_stale_directory_response(local_site, peer):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page()
            tab.goto(local_site+"/#/models",wait_until="networkidle")
            new_profile(tab, "local")
            tab.locator("#mp-endpoint").fill(peer.endpoint)
            tab.locator("#mp-catalog").select_option("chat-completions")
            waiting, release = threading.Event(), threading.Event()
            def delayed():
                waiting.set()
                release.wait(3)
                return {"data":[{"id":"alpha/new"}]}
            peer.responses["/edge/v2/models"] = (200, delayed)
            with tab.expect_request("**/api/models/local"):
                tab.locator("#mp-discover").click()
            assert waiting.wait(1)
            tab.locator("#mp-catalog").select_option("ollama")
            tab.locator("#mp-endpoint").fill(peer.base+"/v1/chat/completions")
            tab.locator("#mp-discover").click()
            expect(tab.locator("#mp-installed")).to_contain_text("other:tag",timeout=2000)
            with tab.expect_response("**/api/models/local"):
                release.set()
            tab.wait_for_load_state("networkidle")
            tab.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            expect(tab.locator("#mp-installed")).to_contain_text("other:tag")
            expect(tab.locator("#mp-installed")).not_to_contain_text("alpha/new")
            assert [p for _,p,_ in peer.calls]==["/edge/v2/models","/api/tags","/api/ps"]
        finally:
            browser.close()
