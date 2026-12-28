import pytest
from playwright.sync_api import sync_playwright
from backend import runner_bridge as bridge
from conftest import TEMPLATE
from test_entries import local_site
from test_stage5_web import exercise, CASES

@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
@pytest.mark.parametrize("alias", ["quartz-17", "kestrel-52"])
def test_local_matrix(case, protocol, alias, local_site, mock_model, tmp_path, monkeypatch):
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    out = TEMPLATE/"evidence"/"matrix"/tmp_path.parents[1].name/f"{case}-{protocol}-{alias}"
    out.mkdir(parents=True, exist_ok=False)
    print("matrix output", out, flush=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport=dict(width=1450,height=940))
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror",lambda exc:errors.append(str(exc)))
            exercise(page, local_site, mock_model, tmp_path, protocol, case, "synthetic/" + alias, out)
            assert not errors
        except Exception:
            print("visible",page.locator("main").inner_text()[-780:])
            raise
        finally:
            browser.close()
