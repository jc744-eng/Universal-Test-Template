"""Browser workflow with disposable records only. No external traffic or job submission."""
import json

import pytest
from playwright.sync_api import expect, sync_playwright

from test_entries import local_site
from test_experiment_organization import record, space


@pytest.fixture
def browser_page(local_site, space):
    base = record(space, "base", 1)
    (base / "attempts" / "run-001-original").mkdir(parents=True)
    adjusted = record(space, "adjust", 2, "comparison", "base")
    data = json.loads((adjusted / "run.json").read_bytes())
    data["temperature"] = 0.4
    (adjusted / "run.json").write_text(json.dumps(data), encoding="utf8")
    (adjusted / "baseline.json").write_text(json.dumps({
        "experiment": "base", "experiment_path": str(base), "generation_id": "id-base",
    }), encoding="utf8")
    record(space, "repair", 3, "revision", "base")
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1320, "height": 840})
        page.set_default_timeout(15000)
        page.set_default_navigation_timeout(30000)
        page.on("pageerror", lambda exc: errors.append(exc.name))
        def local(route):
            url = route.request.url
            if url.startswith(local_site + "/") and (route.request.method == "GET" or
                    url == local_site + "/api/runs/organize"):
                return route.continue_()
            return route.abort()
        page.context.route("**/*", local)
        try:
            page.goto(local_site + "/#/experiments")
            expect(page.get_by_label("选择实验 #001", exact=True)).to_be_visible(timeout=30000)
            yield page
            assert not errors
        finally:
            browser.close()


def test_batch_group_needs_explicit_target_and_valid_name(browser_page):
    page = browser_page
    for number in ("#001", "#002"):
        page.get_by_label("选择实验 " + number, exact=True).check()
    page.get_by_role("button", name="批量分组", exact=True).click()
    dialog = page.get_by_role("dialog")
    save = dialog.get_by_role("button", name="保存", exact=True)
    expect(save).to_be_disabled()
    dialog.get_by_role("button", name="新建分组", exact=True).click()
    name = dialog.get_by_label("新分组名称", exact=True)
    for blank in ("", "   ", "　", " 未分组 "):
        name.fill(blank)
        expect(save).to_be_disabled()
    name.press("Enter")
    expect(dialog).to_be_visible()
    name.fill("甲组")
    save.click()
    expect(dialog).to_be_hidden(timeout=15000)
    page.get_by_role("button", name="编辑实验 #001", exact=True).click()
    dialog.get_by_role("button", name="新建分组", exact=True).click()
    name.fill("   ")
    expect(save).to_be_disabled()
    dialog.get_by_role("button", name="取消新建", exact=True).click()
    expect(dialog.get_by_label("实验分组", exact=True)).to_have_value("甲组")
    dialog.get_by_label("实验分组", exact=True).select_option(label="未分组")
    save.click()
    expect(dialog).to_be_hidden(timeout=15000)
    page.reload()
    expect(page.get_by_label("按实验分组筛选")).to_be_visible(timeout=30000)
    page.get_by_label("按实验分组筛选").select_option(label="甲组")
    expect(page.get_by_label("选择实验 #002", exact=True)).to_be_visible()
    expect(page.get_by_label("选择实验 #001", exact=True)).to_have_count(0)


def test_edit_old_records_and_choose_group_for_comparison(browser_page):
    page = browser_page
    expect(page.get_by_text("#001", exact=True).first).to_be_visible(timeout=4000)
    page.get_by_role("button", name="编辑实验 #001", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("实验名称", exact=True).fill("边界条件")
    dialog.get_by_role("button", name="新建分组", exact=True).click()
    dialog.get_by_label("新分组名称", exact=True).fill("第一组")
    dialog.get_by_label("备注", exact=True).fill("仅供自己")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_be_hidden(timeout=15000)
    page.reload()
    expect(page.get_by_text("边界条件", exact=True)).to_be_visible(timeout=30000)
    page.get_by_label("选择实验 #002", exact=True).check()
    page.get_by_label("选择实验 #003", exact=True).check()
    page.get_by_role("button", name="批量分组", exact=True).click()
    dialog.get_by_label("实验分组", exact=True).select_option(label="第一组")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_be_hidden(timeout=15000)
    heading = page.get_by_role("button", name="折叠第一组")
    heading.click()
    expect(page.get_by_text("边界条件", exact=True)).not_to_be_visible()
    page.get_by_role("button", name="展开第一组").click()
    page.get_by_label("搜索实验").fill("仅供自己")
    expect(page.get_by_label("选择实验 #002", exact=True)).to_have_count(0)
    page.get_by_label("搜索实验").fill("")
    page.get_by_role("button", name="对比本组", exact=True).click()
    result = page.get_by_test_id("quick-compare")
    expect(result).to_be_visible()
    expect(result.locator(".open-run")).to_have_count(3)
    expect(result.locator(".open-run").first).to_contain_text("#001")
    expect(result.locator("thead")).to_contain_text("边界条件")
    expect(result.locator("thead")).not_to_contain_text("变化")
    assert {item.strip()[:4] for item in result.locator(".open-run").all_inner_texts()} == {"#001", "#002", "#003"}
    expect(page.locator(".compare-picker")).to_have_count(0)
    page.get_by_role("button", name="重新选择实验", exact=True).click()
    expect(page.get_by_role("button", name="开始对比（3）", exact=True)).to_be_enabled()
    expect(page.locator(".compare-item input:checked")).to_have_count(3)
    expect(page.get_by_text("边界条件", exact=False).first).to_be_visible()


def test_group_names_follow_source_in_all_three_forms(browser_page, local_site):
    page = browser_page
    page.get_by_role("button", name="编辑实验 #001", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("实验名称", exact=True).fill("自定义基线")
    dialog.get_by_role("button", name="新建分组", exact=True).click()
    dialog.get_by_label("新分组名称", exact=True).fill("参数组甲")
    dialog.get_by_role("button", name="保存", exact=True).click()
    # A saved row can update while the closing overlay still intercepts clicks.
    expect(dialog).to_be_hidden(timeout=15000)
    expect(page.get_by_text("自定义基线", exact=True)).to_be_visible()
    page.get_by_label("按实验分组筛选").select_option(label="参数组甲")
    page.get_by_role("button", name="＋ 新建实验", exact=True).click()
    title = page.get_by_label("实验名称", exact=True)
    group = page.get_by_label("实验分组", exact=True)
    # A cold lazy-loaded form can take longer than the field assertion timeout.
    # Wait for the actual control, then check its value with the usual deadline.
    expect(group).to_be_visible(timeout=30000)
    expect(group).to_have_value("参数组甲")
    title.fill("本轮标题")
    page.on("dialog", lambda d: d.accept())
    page.get_by_role("button", name="＋ 新建实验", exact=True).click()
    expect(title).to_have_value("")
    expect(group).to_have_value("参数组甲")
    for practice, picker in ((3, "基线实验"), (2, "源实验")):
        page.goto(f"{local_site}/#/practice-{practice}")
        select = page.get_by_label(picker, exact=True)
        expect(select).to_be_visible(timeout=30000)
        expect(select).to_contain_text("#001 自定义基线")
        select.select_option("base")
        expect(group).to_have_value("参数组甲")
        expect(title).to_have_value("")
        title.fill("新实验")
        expect(select).to_have_value("base")


def test_detail_starts_with_results_and_keeps_evidence_accessible(browser_page):
    page = browser_page
    page.locator("tr").filter(has=page.get_by_label("选择实验 #002", exact=True)).get_by_role("button", name="查看").click()
    summary = page.get_by_test_id("report-summary")
    expect(summary).to_be_visible()
    expect(summary).to_contain_text("#002")
    expect(summary).to_contain_text("示例模型")
    expect(summary).to_contain_text("温度 0.4")
    expect(page.locator("summary").filter(has_text="与基线的差异")).to_contain_text("采样温度 0 → 0.4", timeout=2500)
    expect(page.get_by_text("用例数", exact=True)).to_be_visible()
    expect(page.get_by_text("模型与运行配置", exact=True)).not_to_be_visible()
    expect(page.get_by_text("导出 CSV", exact=True)).not_to_be_visible()
    page.get_by_role("button", name="导出", exact=True).click()
    expect(page.get_by_text("导出 CSV", exact=True)).to_be_visible()
    page.get_by_role("button", name="导出", exact=True).click()
    page.get_by_text("运行配置与路径", exact=True).click()
    expect(page.get_by_text("模型与运行配置", exact=True)).to_be_visible()
    for width in [360, 768, 1024, 1440]:
        page.set_viewport_size({"width":width, "height":820})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    summary.get_by_role("button", name="来源 #001").click()
    expect(summary).to_contain_text("#001")
    expect(page.get_by_text("模型与运行配置", exact=True)).not_to_be_visible()
    page.get_by_role("button", name="返回列表", exact=False).click()
    expect(page.get_by_label("选择实验 #002", exact=True)).to_be_visible()


def test_experiment_heading_keeps_checkbox_number_name_and_edit_together(browser_page):
    page = browser_page
    edit = page.get_by_role("button", name="编辑实验 #001", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("实验名称", exact=True).fill("测试1")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_be_hidden(timeout=15000)
    title = page.get_by_text("测试1", exact=True)
    expect(title).to_be_visible()
    for width in (1440, 1100, 840, 390, 320):
        page.set_viewport_size({"width":width,"height":850})
        cells = [item.bounding_box() for item in (
            page.get_by_label("选择实验 #001", exact=True), page.get_by_text("#001", exact=True).first, title, edit)]
        centers = [box["y"] + box["height"]/2 for box in cells]
        assert max(centers) - min(centers) < 4, (width, centers)
        assert 0 <= cells[3]["x"] - cells[2]["x"] - cells[2]["width"] <= 8
        assert cells[3]["width"] >= 24 and cells[3]["height"] >= 24
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    edit.focus()
    edit.press("Enter")
    expect(dialog).to_be_visible()
    dialog.get_by_label("实验名称", exact=True).fill("超长实验名称" * 12)
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_be_hidden(timeout=15000)
    expect(page.get_by_text("超长实验名称" * 12, exact=True)).to_be_visible()
    expect(edit).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


def test_compact_list_keeps_actions_on_screen(browser_page):
    page = browser_page
    row = page.locator("tr").filter(has=page.get_by_label("选择实验 #001", exact=True))
    expect(row).to_be_visible()
    for width in (320, 390, 768, 960, 1100, 1440):
        page.set_viewport_size({"width":width, "height":820})
        assert page.locator(".experiment-table").first.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        bounds = row.get_by_role("button", name="查看", exact=True).bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
    page.get_by_label("完整指标").check()
    expect(page.get_by_role("columnheader", name="缺陷检出")).to_be_visible()
    page.get_by_label("完整指标").uncheck()
    expect(page.get_by_role("columnheader", name="缺陷检出")).not_to_be_visible()


def test_batch_edit_followed_by_single_edit_uses_saved_group_during_delayed_reload(browser_page, local_site):
    """A late list read must never send the previous revision with the next edit."""
    page = browser_page
    for number in ("#001", "#002"):
        page.get_by_label("选择实验 " + number, exact=True).check()
    page.get_by_role("button", name="批量分组", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="新建分组", exact=True).click()
    dialog.get_by_label("新分组名称", exact=True).fill("先分组")
    save = dialog.get_by_role("button", name="保存", exact=True)

    pending = []
    path = local_site + "/api/runs?"

    def hold_first(route):
        # Read real data now but deliver the old snapshot only after the next save.
        assert route.request.method == "GET"
        pending.append((route, route.fetch(max_redirects=0)))
        page.evaluate("window.firstListingIsHeld = true")

    def listing(response):
        return response.request.method == "GET" and response.url.startswith(path)

    def groups(response):
        assert response.ok
        return {r["name"]: r["organization"]["group"] for r in response.json()["experiments"]}

    def check_saved_group():
        picker = page.get_by_label("按实验分组筛选")
        expect(picker).to_be_visible(timeout=30000)
        picker.select_option(label="先分组")
        expect(page.get_by_label("选择实验 #002", exact=True)).to_be_visible()
        expect(page.get_by_label("选择实验 #001", exact=True)).to_have_count(0)

    page.route(lambda url: url.startswith(path), hold_first, times=1)
    try:
        with page.expect_response("**/api/runs/organize", timeout=15000) as first:
            save.click()
        assert first.value.ok
        expect(dialog).to_be_hidden(timeout=15000)
        # The environment request can still be in flight after the dialog closes.
        page.wait_for_function("() => window.firstListingIsHeld === true", timeout=30000)
        delayed, snapshot = pending[0]
        assert groups(snapshot)["base"] == "先分组"
        page.get_by_role("button", name="编辑实验 #001", exact=True).click()
        saved = dialog.get_by_label("实验分组", exact=True)
        expect(saved).to_have_value("先分组")
        saved.select_option(label="未分组")
        with page.expect_response(listing, timeout=30000) as fresh:
            with page.expect_response("**/api/runs/organize", timeout=15000) as second:
                save.click()
            assert second.value.ok
        expect(dialog).to_be_hidden(timeout=15000)
        assert groups(fresh.value)["base"] == ""
        with page.expect_response(listing, timeout=15000) as stale:
            delayed.fulfill(response=snapshot)
            pending.clear()
        assert groups(stale.value)["base"] == "先分组"
        check_saved_group()
    finally:
        if pending:
            pending[0][0].abort()
    page.reload()
    check_saved_group()
