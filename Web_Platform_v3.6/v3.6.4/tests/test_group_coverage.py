"""A361-09: test the real comparison route with controlled listing metrics."""
import json

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import runner_bridge as bridge
from conftest import TEMPLATE
from test_entries import local_site


@pytest.fixture
def experiments(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    root.mkdir()
    items = []
    monkeypatch.setattr(bridge, "discover_preset_runs_dirs", lambda: [dict(label="group", path=str(root))])
    monkeypatch.setattr(bridge, "list_experiments", lambda *args, **kw: {"runs_dir": str(root), "experiments": items})

    def add(group, covered, total, state="measured", display="75.0%（3/4）", *, unit="line", folder=""):
        name = f"sample-{len(items)}"
        (root/name).mkdir()
        (root/name/"run.json").write_text(json.dumps(dict(variant=group)), encoding="utf8")
        items.append(dict(name=name, variant=group, status="finished",
                          organization=dict(number=len(items)+1, group=folder, title=""),
                          metrics=dict(line_covered=covered, line_total=total, line_ratio=display, coverage_unit=unit),
                          metric_states=dict(line_coverage=state)))
        return dict(runs_dir=str(root), experiments=",".join(item["name"] for item in items))
    return add


def groups(client, params):
    response = client.get("/api/compare", params=params)
    assert response.status_code == 200
    return {g["group"]: g for g in response.json()["groups"]}


def test_single(client, experiments):
    experiments("G", 3, 4)
    params = experiments("G", 3, 4)
    params["experiments"] += ",sample-0"
    g = groups(client, params)["G"]
    assert g["count"] == 2
    assert g["line_ratio"] == dict(n=2, mean=75, median=75, min=75, max=75, unit="%")


def test_organization_is_not_a_statistical_variant(client, experiments):
    experiments("X", 3, 4, folder="一组")
    experiments("X", 1, 4, folder="二组")
    params = experiments("Y", 4, 4, folder="一组")
    data = groups(client, params)
    assert set(data) == {"X", "Y"}
    assert data["X"]["line_ratio"]["mean"] == 50 and data["X"]["line_ratio"]["n"] == 2
    assert data["Y"]["line_ratio"]["mean"] == 100 and data["Y"]["line_ratio"]["n"] == 1


@pytest.mark.parametrize("units", [("unknown","unknown"), ("line","statement")])
def test_do_not_pool_unknown_or_mixed_units(client, experiments, units):
    experiments("A", 2, 4, unit=units[0])
    data = groups(client, experiments("A", 4, 4, unit=units[1]))
    assert data["A"]["line_ratio"]["n"] == 0 and data["A"]["line_ratio"]["mean"] is None


def test_distinct_denominators(client, experiments):
    experiments("X", 1, 3, display="33.3%（1/3）")
    experiments("X", 9, 10, display=None)
    params = experiments("X", 1, 2, display=999)
    summary = groups(client, params)["X"]
    assert summary["line_ratio"] == dict(
        n=3, mean=57.7778, median=50, min=33.3333, max=90, unit="%")
    note = next(n for n in summary["comparison_notes"] if "分母不同" in n)
    for fmt in ("md", "csv", "json"):
        response = client.get("/api/compare", params=dict(params, format=fmt, download="true"))
        assert response.status_code == 200 and note in response.content.decode("utf-8-sig")


def test_separate_groups(client, experiments):
    experiments("A", 0, 7, "zero")
    experiments("A", 1, 2)
    experiments("A", 3, 4, "not_measured")
    experiments("B", 4, 4)
    params = experiments("C", 0, 0)
    result = groups(client, params)
    assert result["A"]["count"] == 3
    assert result["A"]["line_ratio"] == dict(n=2, mean=25, median=25, min=0, max=50, unit="%")
    assert result["B"]["line_ratio"] == dict(n=1, mean=100, median=100, min=100, max=100, unit="%")
    assert result["C"]["line_ratio"] == dict(n=0, mean=None, median=None, min=None, max=None, unit="%")
    md = client.get("/api/compare", params=dict(params, format="md")).text
    assert "line_ratio: mean=25.0% median=25.0% min=0.0% max=50.0% (n=2)" in md
    assert "line_ratio: 未测得 (n=0)" in md


@pytest.mark.parametrize("covered,total,state", [
    (3,4,"partial"), (3,4,"parse_error"), (3,4,"inconsistent"), (3,4,None),
    (3,4,"execution_failed"), (None,4,"measured"), (1,None,"measured"),
    (0,0,"zero"), (-1,4,"measured"), (5,4,"measured"), (1,-4,"measured"),
    (True,4,"measured"), (1,True,"measured"), (1.5,4,"measured"), ("3",4,"measured"),
    (2,4,"zero"),
])
def test_reject_invalid(client, experiments, covered, total, state):
    experiments("control", 0, 4, "measured")
    params = experiments("control", covered, total, state, display=75)
    assert groups(client, params)["control"]["line_ratio"] == dict(
        n=1, mean=0, median=0, min=0, max=0, unit="%")


def test_browser(local_site, experiments):
    experiments("A", 0, 4, "zero", "0%")
    experiments("A", 3, 4)
    experiments("A", None, None, "not_measured", None)
    experiments("B", 0, 0, "not_measured", None)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width":1600,"height":1000})
            page.set_default_timeout(8000)
            page.goto(local_site + "/#/compare", wait_until="networkidle")
            expect(page.locator(".compare-item")).to_have_count(4)
            page.get_by_text("全选当前").click()
            page.get_by_role("button", name="开始对比").click()
            cells = page.get_by_test_id("group-line-coverage")
            expect(cells).to_have_count(2)
            expect(cells.first).to_contain_text("37.5% / 37.5%")
            expect(cells.first).to_contain_text("0% / 75%")
            expect(cells.first).to_contain_text("n=2")
            expect(cells.last).to_contain_text("未测得 (n=0)")
            expect(page.get_by_test_id("comparison-notes")).to_contain_text("执行条件未核实")
            expect(page.get_by_test_id("group-note").first).to_contain_text("执行条件未核实")
            cells.first.scroll_into_view_if_needed()
            page.screenshot(path=str(TEMPLATE/"evidence/groups.png"))
        finally:
            browser.close()
