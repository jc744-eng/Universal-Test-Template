"""Browser integration with a temporary project, fresh profile and loopback-only service."""
import json

from playwright.sync_api import sync_playwright, expect
from test_entries import local_site, new_profile, select_model_panel, tune_saved_profile
from test_http_mapping import MAP, MODEL, SECRET, reply, url
from conftest import wait_job
from backend import runner_bridge as bridge


def test_lifecycle(local_site, client, mock_model, project_copy, tmp_path, monkeypatch):
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page()
            tab.set_default_timeout(7000)
            tab.goto(local_site + "/#/models", wait_until="networkidle")
            new_profile(tab, "api")
            tab.locator("#mp-label").fill("Test JSON")
            tab.locator("#mp-protocol").select_option("json")
            tab.locator("#mp-endpoint").fill(url(mock_model))
            tab.locator("#mp-model").fill(MODEL)
            tab.locator("#mp-auth").select_option("api-key")
            for section, paths in MAP.items():
                for key, path in paths.items():
                    tab.locator(f"#map-{section}-{key}").fill(path)
            tab.get_by_role("button", name="保存为浏览器档案").click()
            cards = tab.locator(".model-profile-card")
            expect(cards).to_have_count(1)
            assert not mock_model.requests
            tab.goto(local_site + "/#/practice-1")
            tune_saved_profile(tab)
            expect(tab.get_by_test_id("mapped-summary")).to_be_visible()
            expect(tab.get_by_test_id("api-connection-run")).to_have_count(0)
            tab.locator("#new-project-dir").fill(str(project_copy))
            tab.get_by_role("button", name="扫描项目", exact=True).click()
            tab.locator('input[value="src/calc.py"]').check()
            tab.locator('textarea[placeholder*="描述被测行为"]').fill("Test division.")
            tab.locator("#run-api-key").fill(SECRET)
            tab.get_by_test_id("api-policy").locator("summary").click()
            tab.locator("#price-limit").fill("0")
            expect(tab.get_by_test_id("submit-btn")).to_be_disabled()
            assert not mock_model.requests
            tab.locator("#price-limit").fill("")
            tab.locator("#price-currency").fill("CNY")
            tab.locator("#price-input").fill("2")
            tab.locator("#price-output").fill("5")
            mock_model.push(dict(json_body=reply()))
            with tab.expect_response("**/api/runs/start") as response:
                tab.get_by_test_id("submit-btn").click()
            assert response.value.status == 200, response.value.text()[:320]
            job = wait_job(client, response.value.json()["id"])
            assert job["status"] == "succeeded", job.get("error")
            sent, = mock_model.requests
            assert sent["path"] == "/arbitrary/generate" and sent["body"]["engine"] == MODEL
            folder = next(runs.rglob(job["result"]["experiment"]))
            snapshot, = folder.glob("attempts/run-*/inputs/run.json")
            original = snapshot.read_bytes()
            assert json.loads(original)["api_policy"]["rates"] == dict(input=2, output=5, currency="CNY")
            assert json.loads(original)["api_mapping"] == MAP and SECRET.encode() not in original
            assert snapshot.parents[1].joinpath("scorecard.json").exists()
            tab.goto(local_site + "/#/models", wait_until="networkidle")
            select_model_panel(tab, "api")
            cards.first.get_by_role("button", name="复制").click()
            expect(tab.locator("#mp-key")).to_have_value("")
            tab.get_by_role("button", name="保存为浏览器档案").click()
            expect(cards).to_have_count(2)
            cards.first.get_by_role("button", name="编辑").click()
            tab.locator("#mp-model").fill("new/other")
            tab.locator("#map-request-model").fill("next.engine")
            tab.get_by_role("button", name="保存修改").click()
            expect(cards.first).to_contain_text("new/other")
            expect(cards.last).to_contain_text(MODEL)
            tab.once("dialog", lambda dialog: dialog.accept())
            cards.first.get_by_role("button", name="删除").click()
            expect(cards).to_have_count(1)
            assert snapshot.read_bytes() == original and len(mock_model.requests) == 1
            assert SECRET not in json.dumps(tab.context.storage_state())
        finally:
            browser.close()
