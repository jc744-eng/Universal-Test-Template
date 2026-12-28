"""Isolated synthetic profiles, including a legacy browser state."""
import json
from playwright.sync_api import sync_playwright, expect
from test_entries import local_site, select_model_panel, tune_saved_profile
from conftest import wait_job
from test_backend_v31 import _run_basic, FAIL_TEST, reply_text


def test_profile_validation_is_not_authorization(client, mock_model):
    cfg = dict(model_mode="api", model="new/id", endpoint=mock_model.url, api_auth="api-key")
    result = client.post("/api/models/simulate", json=dict(cfg, profile_only=True)).json()
    assert result["ok"] and not result["network_called"]
    assert not client.post("/api/models/simulate", json=cfg).json()["ok"]
    for bad in (dict(api_auth="Cookie"), dict(api_key_env="AUP_API_TOKEN"),
                dict(endpoint=mock_model.url+"?key=unsafe")):
        check = client.post("/api/models/simulate", json={**cfg, **bad, "profile_only": True})
        assert not check.json()["ok"]
    assert not mock_model.requests


def test_old_browser_profile(local_site, mock_model):
    saved = json.dumps([dict(id="previous", label="Prior profile", model_mode="api",
                             endpoint=mock_model.url, model="old/one")])
    fixture = dict(cookies=[], origins=[dict(origin=local_site, localStorage=[
        dict(name="utt_model_profiles_v32", value=saved)])])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(storage_state=fixture)
            page.set_default_timeout(5000)
            page.goto(local_site + "/#/models", wait_until="networkidle")
            select_model_panel(page, "api")
            expect(page.locator(".model-profile-card")).to_contain_text("Prior profile")
            page.goto(local_site + "/#/practice-1")
            tune_saved_profile(page)
            expect(page.locator("#run-api-auth")).to_have_value("bearer")
            assert fixture["origins"][0]["localStorage"][0] in page.context.storage_state()["origins"][0]["localStorage"]
            assert not mock_model.requests
        finally:
            browser.close()


def test_three_practices(client, mock_model, project_copy, tmp_path, monkeypatch):
    key = "synthetic-only-test-key"
    var = "LESSON_MODEL_API_KEY"
    monkeypatch.setenv(var, key)
    root = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, root, content=FAIL_TEST,
                             api_auth="x-api-key", api_key_env=var, api_key="", model="fresh/alias")
    folder = next(root.rglob(name)).parent
    for url, data in [
        (f"/api/runs/{name}/revise", dict(revision_variant="Update", revision_goal="Check more cases.",
                                         defect_limit=0, draft_only=False)),
        ("/api/runs/start", dict(baseline_run=name, overrides={"temperature": 0.3},
                                strict_single_variable=True, variant="Alternate"))]:
        mock_model.push({"stream": True, "content": reply_text()})
        start = client.post(url, json=dict(data, runs_dir=str(folder)))
        assert start.status_code == 200, start.text[:250]
        job = wait_job(client, start.json()["id"])
        assert job["status"] == "succeeded", job.get("error")
        child = folder / job["result"]["experiment"]
        if url.endswith("/revise"):
            assert job["result"]["review_required"] and job["result"]["draft_only"]
            path = "/api/runs/" + child.name
            state = client.get(path, params={"runs_dir": str(folder)}).json()
            assert state["draft_review"]["removed"] == 1
            resume = client.post(path + "/execute", json={"runs_dir": str(folder), "defect_limit": 0,
                                 "expected_test_snapshot": state["test_snapshots"]["original"]})
            assert resume.status_code == 200
            assert wait_job(client, resume.json()["id"])["status"] == "succeeded"
        snap, = child.glob("attempts/run-*/inputs/run.json")
        assert json.loads(snap.read_text(encoding="utf-8-sig"))["api_auth"] == "x-api-key"
    assert len(mock_model.requests) == 3
    for request in mock_model.requests:
        h = {k.lower(): v for k, v in request["headers"].items()}
        assert h.get("x-api-key") == key and "authorization" not in h
        assert request["body"]["model"] == "fresh/alias"
    assert mock_model.requests[-1]["body"]["temperature"] == 0.3
    assert all(key.encode() not in p.read_bytes() for p in folder.rglob("*") if p.is_file())


def test_limits_are_metadata():
    from utt.model_lab import provider_limits
    assert provider_limits("https://api.deepseek.com/v1/chat/completions", "deepseek-flash")["output_limit"] == 393216
    assert provider_limits("https://different.invalid/v1/chat/completions", "deepseek-flash") == {}
    assert provider_limits("https://api.deepseek.com/v1/chat/completions", "unlisted") == {}


def test_cli_uses_explicit_auth(project_copy, mock_model, monkeypatch):
    import run_experiment
    monkeypatch.setenv("LESSON_MODEL_API_KEY", "synthetic-cli-only")
    state = run_experiment._state_for_cli(dict(
        project=str(project_copy), requirements="Check arithmetic", model_mode="api",
        model="other/cli", api_endpoint=mock_model.url, api_key_env="LESSON_MODEL_API_KEY",
        api_auth="api-key", max_tokens=1024, options=dict(focus_files=["src/calc.py"])))
    assert state["api_auth"] == "api-key"
    assert state["model"] == "other/cli"
    assert not mock_model.requests
