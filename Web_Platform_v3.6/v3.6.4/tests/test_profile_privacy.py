"""First-use contract, with synthetic secrets and clean browser contexts only."""
import json
import pytest
from playwright.sync_api import sync_playwright, expect
from test_entries import local_site, select_model_panel, tune_saved_profile
from backend import runner_bridge as bridge

TOKEN = "FAKEPRE8-not-a-real-credential-Z9YX"
VAR = "SANDBOX_MODEL_API_KEY"


def test_default(client):
    assert client.get("/api/models/profiles").json()["profiles"] == []
    env = client.get("/api/env").json()
    assert env["model_presets"] == []
    assert not any(k.endswith("_key_set") for k in env)
    assert client.get("/api/cloud-models").json()["items"] == []


def test_status_only(client, monkeypatch):
    monkeypatch.setenv(VAR, TOKEN)
    url = "/api/models/credential-status"
    reply = client.post(url, json={"api_key_env": VAR})
    assert reply.headers["cache-control"] == "no-store"
    assert TOKEN[:8] not in reply.text and TOKEN[-4:] not in reply.text
    assert reply.json() == dict(valid=True, configured=True, message="已配置")
    monkeypatch.delenv(VAR)
    assert client.post(url, json={"api_key_env": VAR}).json()["message"] == "未配置"
    monkeypatch.setattr(bridge, "SERVER_MODE", True)
    monkeypatch.setenv(VAR, TOKEN)
    assert not client.post(url, json={"api_key_env": VAR}).json()["configured"]


def test_custom_file(client, tmp_path, monkeypatch, mock_model):
    file = tmp_path / "chosen.json"
    file.write_text(json.dumps([dict(id="ollama-local", model_mode="api", model="different",
                                     endpoint=mock_model.url, api_auth="api-key")]))
    monkeypatch.setattr(bridge, "MODEL_PRESETS_FILE", file)
    item, = client.get("/api/models/profiles").json()["profiles"]
    assert item["api_auth"] == "api-key" and not item.get("template_only")
    assert not mock_model.requests


def test_first_open(local_site, monkeypatch, mock_model, tmp_path):
    monkeypatch.setenv(VAR, TOKEN)
    monkeypatch.setattr(bridge, "discover_preset_runs_dirs", lambda: [
        dict(label=k, path=str(tmp_path/k)) for k in ("one", "two")])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(5500)
            page.goto(local_site + "/#/practice-1", wait_until="networkidle")
            env = page.locator("#run-api-env")
            expect(env).to_have_value("")
            key = page.locator("#run-api-key")
            key.fill(TOKEN)
            key.blur()
            assert TOKEN[:8] not in page.locator("body").inner_text()
            # An input marks the draft dirty. Validate the destination too, so
            # an automatically dismissed dialog cannot pass the privacy check.
            prompts = []
            def allow_switch(dialog):
                prompts.append(dialog.message)
                dialog.accept()
            page.once("dialog", allow_switch)
            page.locator("#workspace").select_option(index=1)
            assert len(prompts) == 1 and "切换实验空间" in prompts[0]
            assert TOKEN[:8] not in prompts[0] and TOKEN[-4:] not in prompts[0]
            expect(page.locator("#workspace")).to_have_value(str(tmp_path/"two"))
            expect(page.locator("#run-api-key")).to_have_value("")
            page.goto(local_site + "/#/models")
            select_model_panel(page, "api")
            expect(page.get_by_text("还没有外部 API档案", exact=False)).to_be_visible()
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-label").fill("Protocol sample")
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-model").fill("unlisted/id")
            page.locator("#mp-auth").select_option("x-api-key")
            page.locator("#mp-env").fill(VAR)
            expect(page.get_by_text("已配置", exact=True)).to_be_visible()
            page.locator("#mp-key").fill(TOKEN)
            page.locator("#mp-key").blur()
            for fragment in (TOKEN[:8], TOKEN[-4:]):
                assert fragment not in page.locator("body").inner_text()
            with page.expect_request("**/api/models/simulate") as save:
                page.get_by_role("button", name="保存为浏览器档案").click()
            assert TOKEN not in save.value.post_data
            cards = page.locator(".model-profile-card")
            expect(cards).to_have_count(1)
            page.reload(wait_until="networkidle")
            select_model_panel(page, "api")
            expect(cards).to_have_count(1)
            assert TOKEN not in json.dumps(page.context.storage_state())
            assert not mock_model.requests
            page.goto(local_site + "/#/practice-1")
            tune_saved_profile(page)
            expect(page.locator("#run-api-auth")).to_have_value("x-api-key")
            expect(page.locator("#run-api-env")).to_have_value(VAR)
            expect(page.locator("#run-api-key")).to_have_value("")
            other = browser.new_page()
            other.goto(local_site + "/#/models", wait_until="networkidle")
            select_model_panel(other, "api")
            expect(other.locator(".model-profile-card")).to_have_count(0)
        finally:
            browser.close()
