"""Only synthetic service credentials and loopback endpoints. No cloud account."""
import hashlib

import pytest
from playwright.sync_api import expect, sync_playwright

from conftest import MockModelServer, wait_job
from test_backend_v31 import _run_basic, reply_text
from test_entries import local_site, new_profile, tune_saved_profile
from utt import call_evidence, config_schema as cs

VAR = "SYNTHETIC_SERVICE_API_KEY"
RATES = dict(input=3, output=4, currency="EUR")


@pytest.mark.parametrize("field,new", [("endpoint", "http://127.0.0.1:1/alt/chat/completions"),
                                       ("api_auth", "api-key"), ("model", "second/model")])
def test_service_inheritance(field, new):
    original = dict(model_mode="api", endpoint="http://127.0.0.1:2/v1/chat/completions",
                    api_auth="x-api-key", model="first/model", api_key_env=VAR,
                    api_policy=dict(rates=RATES, capabilities=dict(supports_stream=False)))
    resolved, _ = cs.resolve_inheritance(original, {field: new})
    if field != "model":
        assert resolved["api_key_env"] == ""
    assert resolved["api_policy"] == dict(capabilities=dict(supports_stream=False))
    unchanged, _ = cs.resolve_inheritance(original, {"temperature": 0.4})
    assert unchanged["api_policy"]["rates"] == RATES and unchanged["api_key_env"] == VAR
    original["api_policy"]["limit"] = 0
    with pytest.raises(ValueError, match="上限"):
        cs.resolve_inheritance(original, {field: new, "api_policy": None})


def test_credentials_in_browser(local_site, mock_model):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(local_site + "/#/models", wait_until="networkidle")
            new_profile(page, "api")
            page.locator("#mp-label").fill("Separate service")
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-model").fill("first/model")
            page.locator("#mp-env").fill(VAR)
            page.get_by_role("button", name="保存为浏览器档案").click()
            page.locator(".model-profile-card").get_by_role("button", name="编辑").click()
            expect(page.locator("#mp-env")).to_have_value(VAR)
            page.locator("#mp-key").fill("synthetic-temporary")
            page.locator("#mp-endpoint").fill(mock_model.url.replace("/v1/", "/other/"))
            assert page.locator("#mp-key").input_value() == ""
            assert page.locator("#mp-env").input_value() == ""
            page.get_by_role("button", name="取消", exact=True).click()
            expect(page.locator(".model-editor")).not_to_be_visible()
            page.goto(local_site + "/#/practice-1", wait_until="networkidle")
            tune_saved_profile(page)
            expect(page.locator("#run-api-env")).to_have_value(VAR)
            page.locator("#run-api-key").fill("synthetic-temporary")
            page.locator("#run-api-auth").select_option("x-api-key")
            assert page.locator("#run-api-env").input_value() == ""
            assert page.locator("#run-api-key").input_value() == ""
            page.locator("#run-api-env").fill(VAR)
            page.locator("#run-api-endpoint").fill(mock_model.url.replace("/v1/", "/other/"))
            assert page.locator("#run-api-env").input_value() == ""
            assert not mock_model.requests
        finally:
            browser.close()


def test_two_independent_services(client, mock_model, project_copy, tmp_path, monkeypatch, local_site):
    import run_experiment
    from backend import runner_bridge as bridge

    monkeypatch.setenv(VAR, "synthetic-first-only")
    root = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, root, model="first/model",
                            api_key="", api_auth="x-api-key", api_key_env=VAR, api_policy=dict(rates=RATES))
    baseline = next(root.rglob(name))
    original = (baseline / "run.json").read_bytes()
    monkeypatch.setattr(bridge, "discover_preset_runs_dirs",
                        lambda: [dict(label="unit", path=str(baseline.parent))])
    second = MockModelServer()
    try:
        change = dict(endpoint=second.url, model="second/model")
        config = dict(runs_dir=str(baseline.parent), baseline_run=name, overrides=change,
                      strict_single_variable=False)
        preview = client.post("/api/config/inherit", json=config)
        assert preview.status_code == 200
        assert preview.json()["resolved"]["api_key_env"] == ""
        # The CLI dry-run must resolve the same policy without sending a request.
        observed = []
        inventory = run_experiment._prepare_inventory
        def capture(state):
            observed.append((state["endpoint"], state["api_key_env"], state.get("api_policy")))
            return inventory(state)
        monkeypatch.setattr(run_experiment, "_prepare_inventory", capture)
        cli = dict(baseline_run=str(baseline), strict_single_variable=False,
                   api_endpoint=second.url, model="second/model")
        with pytest.raises(SystemExit, match="模型专用密钥"):
            run_experiment.run_practice3(cli, dry_run=True)
        assert not observed and not second.requests
        second_var = "SECOND_SERVICE_API_KEY"
        monkeypatch.setenv(second_var, "synthetic-second-only")
        run_experiment.run_practice3(dict(cli, api_key_env=second_var), dry_run=True)
        assert observed == [(second.url, second_var, None)]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                page.goto(local_site + "/#/practice-3", wait_until="networkidle")
                page.get_by_label("基线实验", exact=True).select_option(name)
                page.get_by_role("button", name="更多可改字段").click()
                env_row = page.locator('tr[data-field="api_key_env"]')
                endpoint_row = page.locator('tr[data-field="endpoint"]')
                env_row.locator('input[type="checkbox"]').check()
                env_field = env_row.locator('input:not([type="checkbox"])')
                expect(env_field).to_have_value(VAR)
                page.locator('main input[type="password"]').fill("synthetic-temp")
                endpoint_row.locator('input[type="checkbox"]').check()
                endpoint_row.locator('input:not([type="checkbox"])').fill(second.url)
                expect(env_field).to_have_value("")
                expect(page.locator('main input[type="password"]')).to_have_value("")
            finally:
                browser.close()
        assert not second.requests
        second.push(dict(stream=True, content=reply_text(), model="second/model"))
        start = client.post("/api/runs/start", json=dict(config, variant="Separate", api_key="synthetic-second-only"))
        assert start.status_code == 200, start.text[:200]
        job = wait_job(client, start.json()["id"])
        assert job["status"] == "succeeded", job.get("error")
        child = job["result"]["experiment"]
        hashes = []
        for service, run, key in [(mock_model, name, "synthetic-first-only"), (second, child, "synthetic-second-only")]:
            request, = service.requests
            headers = {k.lower(): v for k, v in request["headers"].items()}
            assert headers["x-api-key"] == key and "authorization" not in headers
            response = client.get(f"/api/runs/{run}/api-evidence", params=dict(runs_dir=str(baseline.parent)))
            assert response.status_code == 200
            assert service.url not in response.text and key not in response.text
            call, = response.json()["calls"]
            assert call["request_sha256"] == service.body_digests[0]
            assert call["model_sha256"] == hashlib.sha256(request["body"]["model"].encode()).hexdigest()
            assert call["endpoint_sha256"] == hashlib.sha256(service.url.encode()).hexdigest()
            hashes.append(call["endpoint_sha256"])
            if run == child:
                assert call["cost"]["estimate"] is None
        assert hashes[0] != hashes[1]
        assert (baseline / "run.json").read_bytes() == original
    finally:
        second.close()


def test_endpoint_binding_is_not_inferred_for_legacy_or_conflicting_records(mock_model):
    from test_api_evidence import send

    mock_model.push(dict(content=reply_text()))
    record = send(mock_model)["record"]
    digest = hashlib.sha256(mock_model.url.encode()).hexdigest()
    assert call_evidence.project(record)["endpoint_sha256"] == digest
    swapped = dict(record, endpoint=mock_model.url.replace("/v1/", "/other/"))
    result = call_evidence.project(swapped)
    assert result["conflict_fields"] == ["endpoint"] and result["endpoint_sha256"] is None
    assert result["charge_uncertain"] and result["request_sha256"] is None
    del record["api_evidence"]["endpoint_sha256"]
    legacy = call_evidence.project(record)
    assert legacy["endpoint_sha256"] is None and not legacy["evidence_conflict"]
