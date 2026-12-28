"""Keep retired cloud components separate from the v4 production UI and router."""
from pathlib import Path


def with_single_fixture(app):
    """Serve a reloadable document over actual loopback HTTP in the test server only."""
    from starlette.responses import HTMLResponse
    async def test_site(scope, receive, send):
        if (scope.get("type") == "http" and scope.get("method") == "GET"
                and scope.get("path") == "/__fixture_single.html"):
            page = HTMLResponse(
                '<meta charset="utf-8"><link rel="stylesheet" href="/fixture.css">'
                '<div id="app" data-component="single"></div><script src="/fixture.js"></script>')
            return await page(scope, receive, send)
        return await app(scope, receive, send)
    return test_site

def mount_legacy(page, site, component="deploy"):
    if component not in {"deploy", "accounts", "manager", "single", "manual"}:
        raise ValueError("Unsupported legacy component")
    assets = Path(__file__).resolve().parents[1]/"frontend"/"node_modules"/".legacy-test"
    assert (assets/"fixture.js").is_file(), "Run node legacy-check.mjs in frontend before testing the legacy component."
    page.route(site+"/fixture.js",lambda r:r.fulfill(path=assets/"fixture.js",content_type="text/javascript"))
    page.route(site+"/fixture.css",lambda r:r.fulfill(path=next(assets.glob("*.css")),content_type="text/css"))
    if component == "single":
        page.goto(site+"/__fixture_single.html", wait_until="networkidle")
        return
    # A synthetic top-level response has no loopback address space in Chromium.
    # Navigate to the real local server first, then mount only the fixture HTML.
    page.goto(site+"/api/health")
    page.set_content(
        '<meta charset="utf-8"><link rel="stylesheet" href="/fixture.css">'
        f'<div id="app" data-component="{component}"></div><script src="/fixture.js"></script>',
        wait_until="networkidle")
