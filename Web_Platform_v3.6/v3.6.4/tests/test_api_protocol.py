"""Actual HTTP on loopback only. No provider-specific fixture is required."""
import json
import pytest
from test_entries import local_site
from playwright.sync_api import sync_playwright
from test_backend_v31 import _run_basic
from utt import api_protocol, model_lab


@pytest.mark.parametrize("kind,header", [("x-api-key", "x-api-key"), ("api-key", "api-key"),
                                         ("bearer", "authorization")])
def test_wire(client, mock_model, project_copy, tmp_path, kind, header):
    root = tmp_path / "runs"
    token = "fake-wire-only-726123"
    model = "tenant/alternate-47"
    name, _, _ = _run_basic(client, mock_model, project_copy, root, api_auth=kind,
                             api_key=token, model=model, temperature=0.25)
    sent, = mock_model.requests
    fields = {k.lower(): v for k, v in sent["headers"].items()}
    assert set(fields) & {"x-api-key", "api-key", "authorization"} == {header}
    assert fields[header] == ("Bearer " if kind == "bearer" else "") + token
    assert sent["body"]["model"] == model and sent["body"]["temperature"] == 0.25
    folder = next(root.rglob(name))
    snap, = folder.glob("attempts/run-*/inputs/run.json")
    assert json.loads(snap.read_text(encoding="utf-8-sig"))["api_auth"] == kind
    assert all(token.encode() not in p.read_bytes() for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize("url", ["http://invalid.test/v1/chat/completions",
    "https://user:pass@invalid.test/v1/chat/completions", "https://invalid.test/chat/completions?token=x",
    "https://invalid.test/v1/chat/completions#part", "https://invalid.test/v1/models"])
def test_bad_endpoint(url):
    with pytest.raises(ValueError):
        api_protocol.endpoint_parts(url)


@pytest.mark.parametrize("kind,key", [("Cookie", "fake"), ("x-api-key", ""), ("api-key", "a\r\nb")])
def test_fail_closed(client, mock_model, kind, key):
    result = client.post("/api/models/connection", json=dict(endpoint=mock_model.url,
                         api_auth=kind, api_key=key)).json()
    assert not result["network_called"] and not result["ok"]
    with pytest.raises(ValueError):
        api_protocol.headers(kind, key)


@pytest.mark.parametrize("code", [400, 401, 422])
def test_no_downgrade(mock_model, code):
    mock_model.push({"status": code, "content": "unsupported temperature fake-echo-837"})
    with pytest.raises(model_lab.ModelCallError) as caught:
        model_lab.call_model(prompt="sample", endpoint=mock_model.url, model="unit/other",
                             api_auth="api-key", api_key="fake-echo-837", temperature=0.4, stream=True,
                             max_retries=0)
    assert "fake-echo-837" not in str(caught.value)
    assert len(mock_model.requests) == 1


def test_web_catalog(local_site, mock_model, monkeypatch):
    received = []

    def catalog(handler):
        received.append((handler.path, handler.headers.get("X-API-Key"),
                         handler.headers.get("Authorization")))
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b'{"data":[{"id":"catalog-model"}]}')

    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_GET", catalog, raising=False)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page()
            tab.set_default_timeout(5000)
            tab.goto(local_site + "/#/practice-1", wait_until="networkidle")
            tab.locator('input[placeholder*="provider.example"]').fill(mock_model.url)
            key = tab.locator("#run-api-key")
            key.fill("fake-clear")
            tab.locator("#run-api-auth").select_option("x-api-key")
            assert key.input_value() == ""
            key.fill("fake-browser")
            with tab.expect_response("**/api/models/connection") as event:
                tab.get_by_test_id("api-connection-run").locator("button").click()
            assert event.value.json()["connected"]
            assert received == [("/v1/models", "fake-browser", None)]
            assert not mock_model.requests
        finally:
            browser.close()


def test_no_redirect(mock_model, monkeypatch):
    seen = []

    def redirect(handler):
        handler.rfile.read(int(handler.headers["Content-Length"]))
        seen.append(handler.command)
        handler.send_response(302)
        handler.send_header("Location", mock_model.url + "/other")
        handler.send_header("Connection", "close")
        handler.end_headers()

    for method in ("do_GET", "do_POST"):
        monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, method, redirect, raising=False)
    with pytest.raises(model_lab.ModelCallError):
        model_lab.call_model(prompt="sample", endpoint=mock_model.url, model="another",
                             api_auth="x-api-key", api_key="fake", stream=False, max_retries=0)
    assert seen == ["POST"]


def test_auth_part_of_configuration():
    from backend.v35_service import _task_config_fingerprint_sha
    from utt.config_schema import audit_single_variable
    base = dict(model_mode="api", model="m", endpoint="https://unit.invalid/chat/completions",
                requirements="any", temperature=0)
    custom = dict(base, api_auth="api-key", temperature=0.5)
    fingerprint = lambda cfg: _task_config_fingerprint_sha(cfg, None)
    assert fingerprint(base) == fingerprint(dict(base, api_auth="bearer"))
    assert fingerprint(base) != fingerprint(dict(base, api_auth="api-key"))
    for before, after in ((base, custom), (custom, base)):
        result = audit_single_variable(before, after)
        assert not result["ok"]
        assert set(result["changed_primary"]) == {"api_auth", "temperature"}


def test_stream_interruption(mock_model, monkeypatch):
    def interrupted(handler):
        handler.rfile.read(int(handler.headers["Content-Length"]))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')

    monkeypatch.setattr(mock_model.httpd.RequestHandlerClass, "do_POST", interrupted)
    with pytest.raises(model_lab.ModelCallError, match="流式响应中断"):
        model_lab.call_model(prompt="sample", endpoint=mock_model.url, model="another",
                             api_auth="api-key", api_key="fake", stream=True, max_retries=0)
