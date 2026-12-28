"""Real browser and CLI over anonymous isolated workspaces and fake credentials."""
import json
import subprocess
import sys
import pytest
from playwright.sync_api import expect,sync_playwright
from test_entries import local_site
from test_local_inference import setup, queue, verify, KEY, MODEL, TEMPLATE
from backend import runner_bridge as bridge
from utt import config_schema as cs


def test_command_labels_and_manual_mode(local_site):
    import re
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(3500)
            page.goto(local_site+"/#/practice-1", wait_until="networkidle")
            panel = page.locator("details").filter(has=page.locator("summary",has_text="高级执行设置")).last
            panel.locator("summary").first.click()
            for field in ("framework", "test_dir", "test_command", "baseline_command",
                          "coverage_command", "mutation_command", "timeout_seconds", "coverage_timeout_seconds",
                          "mutation_timeout_seconds", "mutmut_workers"):
                expect(panel.get_by_label(re.compile("^"+field+"(?:（|$)"))).to_have_count(1)
            command = panel.get_by_label(re.compile("^mutation_command"))
            command.fill("[]")
            expect(panel).to_contain_text("已手动配置 1 项命令")
            expect(panel).not_to_contain_text("全部使用自动识别")
            command.fill("  ")
            expect(panel).not_to_contain_text("已手动配置")
        finally:
            browser.close()


@pytest.mark.parametrize("protocol",["ollama","chat-completions"])
def test_web(local_site,project_copy,mock_model,tmp_path,monkeypatch,protocol):
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    args=setup(mock_model,protocol,"api-key",protocol=="chat-completions")
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page()
            page.set_default_timeout(7000)
            page.goto(local_site+"/#/models",wait_until="networkidle")
            page.get_by_role('button',name='本地模型',exact=False).first.click()
            page.get_by_role("button",name="新建模型",exact=True).click()
            page.locator("#mp-mode").select_option("local")
            page.locator("#mp-label").fill("new local")
            page.locator("#mp-local-protocol").select_option(protocol)
            page.locator("#mp-local-auth").select_option("api-key")
            for field,value in [("endpoint",args["endpoint"]),("model",MODEL),("max-tokens","2048"),("temp","0.34")]:
                page.locator("#mp-"+field).fill(value)
            page.get_by_role("button",name="保存为浏览器档案").click()
            expect(page.locator(".model-profile-card")).to_have_count(1)
            expect(page.locator(".model-editor")).not_to_be_visible()
            page.get_by_role("button",name="复制",exact=True).click()
            expect(page.locator("#mp-label")).to_have_value("new local · 副本")
            page.locator(".model-editor").get_by_text("取消",exact=True).click()
            expect(page.locator(".model-editor")).not_to_be_visible()
            expect(page.locator(".model-profile-card")).to_have_count(1)
            page.goto(local_site+"/#/practice-1",wait_until="networkidle")
            expect(page.get_by_test_id("current-model")).to_contain_text('new local')
            expect(page.locator("#run-local-protocol")).not_to_be_visible()
            page.get_by_text("调整参数与认证").click()
            expect(page.locator("#run-local-protocol")).to_have_value(protocol)
            expect(page.locator("#run-local-auth")).to_have_value("api-key")
            key=page.locator("#run-local-key")
            for selector,temp in [("auth","bearer"),("protocol","ollama" if protocol!="ollama" else "chat-completions"),("endpoint",mock_model.url)]:
                control=page.locator("#run-local-"+selector)
                original=control.input_value()
                change=control.fill if selector=="endpoint" else control.select_option
                key.fill(KEY)
                change(temp)
                expect(key).to_have_value("")
                change(original)
            page.get_by_label("选择已保存模型").select_option(index=0)
            page.get_by_label("选择已保存模型").select_option(index=1)
            page.get_by_text("调整参数与认证").click()
            page.locator("#new-project-dir").fill(str(project_copy))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            page.locator('input[value="src/calc.py"]').check()
            page.locator('textarea[placeholder*="描述被测行为"]').fill("Check division")
            key.fill(KEY)
            assert not mock_model.requests
            queue(mock_model,protocol,args["stream"])
            cleared=[]
            def check_pending(route):
                cleared.append(key.input_value()=="")
                route.continue_()
            page.route("**/api/runs/start",check_pending)
            with page.expect_response("**/api/runs/start") as response:
                page.get_by_test_id("submit-btn").click()
            assert response.value.status==200,response.value.text()[:300]
            assert cleared==[True]
            page.locator("button").filter(has_text="查看实验 ").first.wait_for(timeout=60000)
            sent,=mock_model.requests
            verify(sent,protocol,"api-key",args["stream"])
            assert KEY not in json.dumps(page.context.storage_state())
        finally:
            browser.close()



def test_profile_protocol_keeps_stream_controls_honest(local_site):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(4500)
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            stream, options = [page.get_by_role("checkbox", name=label, exact=True)
                               for label in ("支持流式 stream", "支持 stream_options")]
            options.uncheck()
            for protocol in ("anthropic-messages", "gemini-generate-content"):
                page.locator("#mp-protocol").select_option(protocol)
                for control in (stream, options):
                    expect(control).to_be_disabled()
                    expect(control).not_to_be_checked()
            page.locator("#mp-protocol").select_option("chat")
            expect(stream).to_be_enabled()
            expect(stream).to_be_checked()
            expect(options).not_to_be_checked()
            page.locator("#mp-mode").select_option("local")
            page.locator("#mp-local-protocol").select_option("ollama")
            expect(stream).to_be_disabled()
            expect(stream).not_to_be_checked()
            page.locator("#mp-local-protocol").select_option("chat-completions")
            expect(stream).to_be_enabled()
        finally:
            browser.close()


@pytest.mark.parametrize("disabled", ["支持流式 stream", "支持 stream_options"])
def test_external_stream_off(local_site, project_copy, mock_model, tmp_path, monkeypatch, disabled):
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(8000)
            page.goto(local_site+"/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button",name="新建模型",exact=True).click()
            page.locator("#mp-label").fill("External demo")
            page.locator("#mp-endpoint").fill(mock_model.url)
            page.locator("#mp-model").fill(MODEL)
            edit_existing = disabled == "支持流式 stream"
            if not edit_existing:
                page.get_by_role("checkbox", name=disabled, exact=True).uncheck()
            page.get_by_role("button",name="保存为浏览器档案").click()
            expect(page.locator(".model-profile-card")).to_have_count(1)
            page.get_by_role("button",name="进入实践 1",exact=True).click()
            expect(page.get_by_test_id("current-model")).to_contain_text("External demo")
            if edit_existing:
                expect(page.get_by_test_id("response-mode")).to_have_text("流式响应")
                page.locator("nav button").filter(has_text="模型管理").click()
                page.locator(".model-profile-card").get_by_text("编辑",exact=True).click()
                page.get_by_role("checkbox", name=disabled, exact=True).uncheck()
                page.get_by_role("button",name="保存修改",exact=True).click()
                expect(page.locator("#mp-model")).not_to_be_visible()
                page.locator("nav button").filter(has_text="实践 1").click()
            expect(page.get_by_test_id("response-mode")).to_have_text("非流式响应")
            expect(page.get_by_test_id("model-issue")).to_have_count(0, timeout=2500)
            page.get_by_text("调整参数与认证").click()
            page.get_by_text("更多高级参数",exact=False).click()
            sse = page.get_by_role("checkbox", name="启用 SSE 流式输出")
            expect(sse).not_to_be_checked()
            expect(sse).to_be_disabled()
            if edit_existing:
                page.get_by_test_id("current-model").screenshot(path=str(TEMPLATE/"evidence"/"v4"/"non-stream.png"))
            page.locator("#new-project-dir").fill(str(project_copy))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            page.locator('input[value="src/calc.py"]').check()
            page.locator('textarea[placeholder*="描述被测行为"]').fill("Check division")
            page.locator("#run-api-key").fill(KEY)
            with page.expect_response("**/api/preflight") as preflight:
                page.get_by_test_id("preflight-btn").click()
            assert preflight.value.request.post_data_json["stream"] is False
            assert preflight.value.json()["ok"], preflight.value.json()["errors"]
            assert not mock_model.requests
            queue(mock_model,"chat-completions",False)
            with page.expect_response("**/api/runs/start") as response:
                page.get_by_test_id("submit-btn").click()
            assert response.value.request.post_data_json["stream"] is False
            assert response.value.status == 200, response.value.text()[:250]
            page.locator("button").filter(has_text="查看实验 ").first.wait_for(timeout=60000)
            sent, = mock_model.requests
            assert sent["body"]["stream"] is False and "stream_options" not in sent["body"]
        finally:
            browser.close()


def test_revision_prompt_limit(local_site, client, project_copy, mock_model, tmp_path, monkeypatch):
    from test_backend_v31 import _run_basic, FAIL_TEST, reply_text
    from conftest import wait_job
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    parent, _, _ = _run_basic(client, mock_model, project_copy, runs, content=FAIL_TEST, max_prompt_chars=60000)
    saved = (runs/parent/"run.json").read_bytes()
    profiles = [
        dict(id="different",label="Other host",model="mock-model",model_mode="api",
             endpoint="https://other.invalid/v1/chat/completions",max_prompt_chars=70000),
        dict(id="matching",label="Demo",model="mock-model",model_mode="api",
             endpoint=mock_model.url, max_tokens=2048, temperature=0, max_prompt_chars=200000),
    ]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(storage_state={"cookies":[],"origins":[{"origin":local_site,
                "localStorage":[{"name":"utt_model_profiles_v32","value":json.dumps(profiles)}]}]})
            page.set_default_timeout(10000)
            page.goto(local_site+"/#/practice-2",wait_until="networkidle")
            page.locator(".page-2 select").first.select_option(parent)
            hint = page.get_by_test_id("revision-chars")
            expect(hint).to_contain_text("200,000")
            expect(hint).to_contain_text("Demo")
            # An already-running server may still return the old feedback format.
            old_calls = []
            def older_feedback(route):
                response = route.fetch()
                data = response.json()
                old_calls.append(data.pop("prompt_source"))
                route.fulfill(response=response, json=data)
            page.route("**/feedback**", older_feedback)
            page.locator("nav button").filter(has_text="模型管理").click()
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.locator(".model-profile-card").filter(has_text="Demo").get_by_text("编辑",exact=True).click()
            page.locator("#mp-chars").fill("240000")
            page.get_by_role("button",name="保存修改").click()
            expect(page.locator("#mp-chars")).not_to_be_visible()
            page.locator("nav button").filter(has_text="实践 2").click()
            expect(hint).to_contain_text("240,000")
            assert old_calls and old_calls[0]["max_prompt_chars"] == 60000
            page.get_by_test_id("revision-budget").locator("summary").click()
            field = page.locator("#revision-chars")
            field.fill("190000")
            expect(hint).to_contain_text("190,000")
            field.fill("")
            expect(hint).to_contain_text("240,000")
            page.get_by_test_id("revision-token-summary").screenshot(path=str(TEMPLATE/"evidence"/"v4"/"revision-chars.png"))
            page.get_by_label("只生成草稿",exact=False).check()
            page.locator('.page-2 input[type=password]').fill("demo-placeholder")
            mock_model.push({"stream":True,"content":reply_text()})
            with page.expect_response("**/revise") as response:
                page.get_by_role("button",name="生成草稿",exact=True).click()
            assert response.value.request.post_data_json["max_prompt_chars"] == 240000
            job = wait_job(client,response.value.json()["id"])
            assert job["status"] == "succeeded", job["error"]
            child = json.loads((runs/job["result"]["experiment"]/"run.json").read_text(encoding="utf8"))
            assert child["max_prompt_chars"] == 240000 and child["max_tokens"] == 2048
            assert (runs/parent/"run.json").read_bytes() == saved
        finally:
            browser.close()


def test_exploratory_step(local_site):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width":1000, "height":760})
            page.goto(local_site+"/#/practice-1", wait_until="networkidle")
            steps = page.locator(".step-strip")
            third = steps.locator(".step-chip").nth(2)
            mode = page.locator('select:has(option[value="exploratory"])')
            text = page.get_by_placeholder("描述被测行为、边界与预期结果…")
            expect(third).to_contain_text("可选/待确认")
            mode.select_option("exploratory")
            expect(third).to_contain_text("探索式", timeout=2000)
            expect(third).to_have_css("background-color", "rgb(239, 251, 247)")
            expect(text).to_have_value("")
            expect(steps.locator(".step-chip").nth(3)).to_contain_text("待预检")
            steps.screenshot(path=str(TEMPLATE/"evidence"/"v4"/"exploratory-step.png"))
            mode.select_option("spec")
            expect(third).to_contain_text("可选/待确认")
            expect(steps.locator(".step-chip.done")).to_have_count(0)
            text.fill("Check edge cases")
            expect(third).to_contain_text("已填写")
            mode.select_option("exploratory")
            expect(third).to_contain_text("探索式")
            mode.select_option("spec")
            expect(text).to_have_value("Check edge cases")
            expect(third).to_contain_text("已填写")
        finally:
            browser.close()


def test_mutation_skip_display(local_site):
    reason = "变异测试阶段证据不可用（已跳过，退出码 None）"
    counts = dict(total=710, passed=705, failed=4, errors=0, skipped=1)
    record = dict(name="rev", metric_states={"mutation": "not_executed"}, test_counts=counts,
                  metric_details={"mutation": dict(state="not_executed", reason=reason, stage="mutation")})
    detail = dict(record, run_json=dict(framework="Python / pytest"),
                  scorecard=dict(coverage_gaps=14, mutation_gaps=None, partial_reasons=["5 条用例未通过", reason]),
                  stages=[dict(key="test", title="生成后测试", diagnosis="断言失败", exit_code=1),
                          dict(key="mutation", title="变异测试", status="已跳过", skipped=True,
                               detail="生成后测试未全部通过，跳过变异测试；避免 PIT 把失败用例当成杀死变异体。")])
    rows = [record, dict(name="pending", metric_states={"mutation": "not_executed"},
                         test_counts=dict(failed=0, skipped=1)),
            dict(name="broken", metric_states={"mutation": "execution_failed"}),
            dict(name="done", metric_states={"mutation": "measured"},
                 mutation_tools=[dict(tool="mutmut", effective_rate=75)])]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.route("**/api/env", lambda r: r.fulfill(json=dict(
                server_mode=False, preset_runs_dirs=[dict(path="/runs/demo", label="demo")])))
            page.route("**/api/runs?*", lambda r: r.fulfill(json=dict(runs_dir="/runs/demo", experiments=rows)))
            page.route("**/api/runs/rev?*", lambda r: r.fulfill(json=detail))
            page.goto(local_site + "/#/experiments")
            page.get_by_label("完整指标").check()
            entries = page.locator("tr.clickable")
            for index, label in enumerate(["已跳过（4 条测试失败）", "未执行", "执行失败", "75.0%"]):
                expect(entries.nth(index)).to_contain_text(label)
            entries.first.click()
            grid = page.get_by_test_id("key-metrics")
            expect(grid.locator(":scope > .kpi-card")).to_have_count(6)
            card = grid.get_by_test_id("main-mutation")
            expect(card).to_be_visible()
            expect(card.locator(".kpi-label")).to_have_text("变异率（有效杀死率）")
            expect(grid.get_by_test_id("main-defect")).to_be_visible()
            page.get_by_text("更多指标与用量", exact=False).first.click()
            expect(card.locator(".kpi-value")).to_have_text("已跳过")
            expect(card.locator(".kpi-sub")).to_have_text("4 条测试失败")
            gaps = page.locator(".kpi-card").filter(has_text="覆盖率缺口 / 变异缺口")
            expect(gaps.locator(".kpi-value")).to_have_text("14 / 已跳过")
            expect(gaps.locator(".kpi-sub")).to_have_text("变异测试已跳过（4 条测试失败）")
            expect(page.locator("body")).not_to_contain_text("退出码 None")
            page.get_by_text("执行阶段与日志", exact=True).click()
            execution_card = page.locator(".kpi-card").filter(has_text="变异测试")
            expect(execution_card).to_have_count(1)
            expect(execution_card).to_contain_text("4 条测试失败")
            page.get_by_text("覆盖率 / 变异 / 报告", exact=True).click()
            expect(page.locator("body")).to_contain_text("变异测试状态：已跳过（4 条测试失败）")
            detail["test_counts"] = dict(total=2, passed=1, failed=0, errors=0, skipped=1)
            detail["stages"][0].update(diagnosis="新增用例全部跳过", exit_code=0)
            def refresh_metrics():
                page.get_by_role("button", name="更多", exact=True).click()
                with page.expect_response("**/api/runs/rev?*") as result:
                    page.get_by_text("刷新详情", exact=True).click()
                assert result.value.ok
                page.get_by_role("button", name="结果概览", exact=True).click()
                expect(card).to_be_visible()
                if not gaps.is_visible():
                    page.get_by_text("更多指标与用量", exact=False).first.click()
            refresh_metrics()
            expect(card.locator(".kpi-sub")).to_contain_text("新增用例全部跳过")
            detail["stages"][0].update(diagnosis="通过")
            detail["stages"].append(dict(key="baseline", title="原项目基线", diagnosis="超时"))
            refresh_metrics()
            expect(card.locator(".kpi-sub")).to_have_text("原项目基线未通过（超时）")
            detail.update(stages=[], metric_details={})
            for state, value, label in [("not_executed", None, "未执行"), ("execution_failed", None, "执行失败"),
                                        ("not_measured", None, "未测得"), ("measured", 0, "0"), ("measured", 7, "7")]:
                detail.update(metric_states={"mutation": state}, scorecard=dict(coverage_gaps=14, mutation_gaps=value))
                refresh_metrics()
                expect(gaps.locator(".kpi-value")).to_have_text("14 / " + label)
        finally:
            browser.close()


def test_home(local_site):
    from pathlib import Path
    dest=TEMPLATE/'evidence'/'v4'
    dest.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        page=b.new_page(viewport=dict(width=1440,height=920))
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto(local_site,wait_until="networkidle")
        assert not errors, errors
        page.locator('nav button').filter(has_text='模型管理').first.click()
        expect(page.locator('h1')).to_contain_text("模型管理")
        assert '单次推理验证' not in page.locator('body').inner_text()
        expect(page.locator('#cloudRepo')).to_have_count(0)
        expect(page.get_by_role('button',name='保存档案',exact=True)).to_have_count(0)
        if dest.is_dir(): page.screenshot(path=dest/'live.png', full_page=True)
        page.get_by_role('button',name='新建模型',exact=True).click()
        expect(page.locator('#mp-mode')).to_have_value('aup')
        page.locator('#mp-model').fill('example/demo')
        page.locator('#mp-aup-retain').uncheck()
        page.locator('#mp-context').fill('8192')
        expect(page.get_by_test_id('token-budget-meter')).to_contain_text('6,144')
        page.get_by_role('button',name='保存为浏览器档案',exact=True).click()
        expect(page.get_by_test_id('aup-profiles')).to_contain_text('不另存副本')
        page.reload(wait_until="networkidle")
        expect(page.get_by_test_id('aup-profiles')).to_contain_text('example/demo')
        page.get_by_test_id('aup-profiles').get_by_role('button',name='编辑',exact=True).click()
        expect(page.locator('#mp-aup-retain')).not_to_be_checked()
        expect(page.locator('#mp-context')).to_have_value('8192')
        page.get_by_role('button',name='取消',exact=True).click()
        expect(page.locator('.model-editor')).not_to_be_visible()
        page.set_viewport_size(dict(width=390,height=844))
        if dest.is_dir():page.screenshot(path=dest/'live-mobile.png',full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.goto(local_site,wait_until="networkidle")
        expect(page.get_by_role("button",name="浏览器模型档案 1 个")).to_be_visible(timeout=5000)
        assert not errors,errors
        b.close()

def test_model_environment(client, monkeypatch):
    from backend import app as web
    url = "/api/models/environment"
    monkeypatch.setattr(web, "_local_desktop", lambda req: True)
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    address = "https://mock.invalid/team/v1"
    for name in ("OPENCODE_KEY", "DEEPSEEK_API_KEY", "AUP_API_KEY", "UTT_API_KEY",
                 "SSH_PRIVATE_KEY", "AWS_SECRET_ACCESS_KEY", "OTHER_PASSWORD", "UTT_ENDPOINT"):
        monkeypatch.setenv(name, "synthetic-only-never-return")
    monkeypatch.setenv("OPENCODE_ENDPOINT", address)
    headers = {"Origin": str(client.base_url).rstrip("/")}
    assert client.post(url, json={}, headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
    data = client.post(url, json={}, headers=headers)
    assert data.status_code == 200 and data.headers["cache-control"] == "no-store"
    assert "OPENCODE_ENDPOINT" in data.json()["endpoints"]
    assert {"OPENCODE_KEY", "DEEPSEEK_API_KEY"} <= set(data.json()["keys"])
    assert not any(x in data.text for x in (address, "synthetic-only", "AUP_", "UTT_", "SSH_", "AWS_", "OTHER_PASSWORD"))
    def resolve(name):
        return client.post(url, json={"name": name, "protocol": "chat"}, headers=headers)
    assert resolve("OPENCODE_ENDPOINT").json()["endpoint"] == address + "/chat/completions"
    for name in ("OPENCODE_KEY", "DEEPSEEK_API_KEY", "UTT_ENDPOINT", "PATH"):
        result = resolve(name)
        assert result.status_code == 400 and "synthetic-only" not in result.text
    for bad in ("https://user:synthetic-only@mock.invalid/v1", address+"?key=synthetic-only", "synthetic-only"):
        monkeypatch.setenv("OPENCODE_ENDPOINT", bad)
        result = resolve("OPENCODE_ENDPOINT")
        assert result.status_code == 400 and "synthetic-only" not in result.text
    monkeypatch.setattr(web, "_local_desktop", lambda req: False)
    assert client.post(url, json={}, headers=headers).status_code == 403


def test_model_environment_picker(local_site, mock_model, monkeypatch):
    from backend import app as web
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    address = mock_model.url
    monkeypatch.setenv("OPENCODE_ENDPOINT", address)
    monkeypatch.setenv("OPENCODE_KEY", "synthetic-only-never-return")
    monkeypatch.setenv("EXTRA_API_KEY", "other-test-value")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=1130, height=870))
            page.set_default_timeout(6500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            page.get_by_role("button", name="新建模型", exact=True).click()
            def pick(field, name):
                select = page.get_by_test_id(field + "-picker")
                select.click()
                select.locator("input").fill("opencode")
                page.get_by_role("option", name=name, exact=True).click()
            pick("mp-endpoint", "OPENCODE_ENDPOINT")
            expect(page.locator("#mp-endpoint")).to_have_value(address)
            expect(page.get_by_text("已从 OPENCODE_ENDPOINT 填入地址", exact=False)).to_be_visible()
            page.locator("#mp-label").fill("Demo")
            page.locator("#mp-model").fill("demo/model")
            page.locator("#mp-key").fill("temporary")
            pick("mp-env", "OPENCODE_KEY")
            expect(page.locator("#mp-env")).to_have_value("OPENCODE_KEY")
            expect(page.locator("#mp-key")).to_have_value("")
            expect(page.get_by_text("已配置", exact=True)).to_be_visible()
            page.screenshot(path=str(TEMPLATE / "evidence" / "v4" / "env-picker.png"), animations="disabled")
            page.get_by_role("button", name="保存为浏览器档案").click()
            expect(page.locator(".model-profile-card")).to_have_count(1)
            page.get_by_role("button", name="编辑", exact=True).click()
            expect(page.locator("#mp-endpoint")).to_have_value(address)
            expect(page.locator("#mp-env")).to_have_value("OPENCODE_KEY")
            page.locator("#mp-endpoint").fill("https://other.invalid/v1/chat/completions")
            expect(page.locator("#mp-env")).to_have_value("")
            page.keyboard.press("Escape")
            page.locator("nav button").filter(has_text="实践 1").click()
            page.get_by_text("调整参数与认证").click()
            expect(page.locator("#run-api-endpoint")).to_have_value(address)
            expect(page.locator("#run-api-env")).to_have_value("OPENCODE_KEY")
            page.locator("#run-api-endpoint").fill("")
            expect(page.locator("#run-api-env")).to_have_value("")
            pick("run-api-endpoint", "OPENCODE_ENDPOINT")
            expect(page.locator("#run-api-endpoint")).to_have_value(address)
            pick("run-api-env", "OPENCODE_KEY")
            expect(page.locator("#run-api-env")).to_have_value("OPENCODE_KEY")
            assert "synthetic-only" not in json.dumps(page.context.storage_state()) + page.content()
            assert not errors and not mock_model.requests
        finally:
            browser.close()


def test_new_profile_endpoint(local_site):
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page()
            page.set_default_timeout(6000)
            errors=[]
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.goto(local_site+"/#/models",wait_until="networkidle")
            expect(page.get_by_role("button",name="＋ 添加模型")).to_have_count(0)
            expect(page.get_by_text("选择接入方式",exact=True)).to_have_count(0)
            page.locator(".v4-tile").filter(has_text="外部 API").click()
            expect(page.get_by_role("button",name="新建档案")).to_have_count(0)
            create=page.get_by_role("button",name="新建模型",exact=True)
            expect(create).to_have_count(1)
            expect(page.locator("#mp-mode")).to_have_count(0)
            create.click()
            expect(page.locator("#mp-mode")).to_have_value("api")
            address=page.locator("#mp-endpoint")
            expect(address).to_have_value("")
            address.fill("https://synthetic.invalid/v1/chat/completions")
            page.locator("#mp-key").fill("fake-temporary")
            page.keyboard.press("Escape")
            expect(page.locator(".model-editor")).not_to_be_visible()
            create.click()
            expect(page.locator("#mp-key")).to_have_value("")
            expect(address).to_have_value("")
            page.locator(".model-editor").get_by_text("取消",exact=True).click()
            expect(page.locator(".model-editor")).not_to_be_visible()
            page.locator(".v4-tile").filter(has_text="本地模型").click()
            expect(page.locator("#mp-mode")).to_have_count(0)
            create.click()
            expect(page.locator("#mp-mode")).to_have_value("local")
            expect(address).to_have_value("")
            assert "/v1/chat/completions" in address.get_attribute("placeholder")
            page.locator("#mp-local-protocol").select_option("ollama")
            expect(address).to_have_value("")
            assert "/api/chat" in address.get_attribute("placeholder")
            page.locator("#mp-catalog").select_option("ollama")
            expect(page.locator("#mp-discover")).to_be_disabled()
            address.fill("http://127.0.0.1:17890/api/chat")
            page.get_by_role("button",name="重置",exact=True).click()
            expect(page.locator("#mp-mode")).to_have_value("local")
            expect(address).to_have_value("")
            page.locator(".model-editor").get_by_text("取消",exact=True).click()
            expect(page.locator(".model-editor")).not_to_be_visible()
            page.locator("nav button").filter(has_text="实践 1").click()
            page.locator(".field").filter(has_text="模型来源").locator("select").select_option("local")
            expect(page.locator("#run-local-endpoint")).to_have_value("")
            assert not errors,errors
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1120, 710), (390, 780)])
def test_model_dialog(local_site, width, height):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=dict(width=width, height=height))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            title = page.locator(".manager .v4-title")
            create = title.get_by_role("button", name="新建模型", exact=True)
            assert create.bounding_box()["x"] > title.locator("h1").bounding_box()["x"]
            create.click()
            modal = page.get_by_role("dialog", name="新建模型")
            expect(modal).to_be_visible()
            expect(modal.locator("#mp-mode")).to_have_value("aup")
            expect(modal.locator("#mp-endpoint")).to_have_count(0)
            expect(modal.locator("#mp-temp")).to_have_attribute("step", "0.1")
            modal.locator("#mp-mode").select_option("local")
            expect(modal.locator("#mp-mode")).to_have_value("local")
            body = modal.locator(".el-dialog__body")
            save = modal.get_by_role("button", name="保存为浏览器档案")
            expect(save).to_be_in_viewport()
            assert body.evaluate("e => e.scrollHeight > e.clientHeight && e.scrollWidth <= e.clientWidth + 1")
            page.mouse.click(2, 2)
            expect(modal).to_be_visible()
            page.screenshot(path=str(TEMPLATE / "evidence" / "v4" / f"model-dialog-{width}.png"), animations="disabled")
            body.evaluate("e => e.scrollTop = e.scrollHeight")
            expect(save).to_be_in_viewport()
            save.click()
            expect(modal.get_by_text("请填写档案名称、接口地址和模型 ID。")).to_be_in_viewport()
            modal.locator("#mp-mode").select_option("api")
            expect(modal.locator("#mp-protocol")).to_be_visible()
            assert body.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            modal.locator(".el-dialog__headerbtn").click()
            expect(modal).not_to_be_visible()
        finally:
            browser.close()


def test_device_snapshot(monkeypatch):
    from backend import attended_session as s
    from types import SimpleNamespace
    pg=SimpleNamespace(url='https://example.invalid/user/demo/lab')
    window=SimpleNamespace(target_page=lambda:pg,infer_session=None)
    stopped=[]
    monkeypatch.setattr(s,'_js_ensure_kernel',lambda *a:'test-only')
    monkeypatch.setattr(s,'_js_shutdown_kernel',lambda *a:stopped.append(a[-1]))
    monkeypatch.setattr(s,'_install_worker',lambda *a:None)
    monkeypatch.setattr(s,'_js_exec_kernel',lambda *a,**k:dict(device='stub',vram_total=200,vram_free=130))
    assert s.call_memory(window)['vram_free']==130
    assert stopped==['test-only']
    monkeypatch.setattr(s,'_js_exec_kernel',lambda *a,**k:dict(vram_total=50,vram_free=True))
    with pytest.raises(s.Denied):s.call_memory(window)
    assert stopped==['test-only']*2

def test_worker_cache(tmp_path,monkeypatch):
    from backend.attended_session import REMOTE_WORKER_SOURCE
    import hashlib,os,contextlib
    from pathlib import Path
    space={}
    exec(REMOTE_WORKER_SOURCE,space)
    slot=tmp_path/'managed'
    slot.mkdir()
    m={'repo':'sample/one','commit':'1'*40,'files':{'config.json':{'bytes':2,'sha256':hashlib.sha256(b'{}').hexdigest()}}}
    def scan(fd,m):
        return {p.name:(p.stat().st_ino,p.stat().st_dev,p.stat().st_size,p.stat().st_mtime_ns) for p in slot.iterdir()}
    @contextlib.contextmanager
    def getslot(m):
        yield 44
    monkeypatch.setitem(space,'_cache_slot',getslot)
    monkeypatch.setitem(space,'_slot_scan',scan)
    space['_UTT_STATE']['prepared']={'manifest':m,'digest':'d'}
    x=slot/'config.json';x.write_bytes(b'{}')
    preview=space['utt_cache']('preview','')
    assert preview['size']==2
    x.write_bytes(b'old')
    with pytest.raises(Exception):space['utt_cache']('delete',preview['ticket'])
    assert x.exists()
    space['_UTT_STATE']['loaded']={'active':True}
    with pytest.raises(Exception):space['utt_cache']('preview','')

def test_browser_attach(monkeypatch,local_site):
    from backend import browser_link
    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    monkeypatch.setattr(browser_link,'binding',(local_site,port))
    with sync_playwright() as pw:
        b=pw.chromium.launch(args=['--remote-debugging-port='+str(port)])
        other=b.new_page()
        try:
            tabs=browser_link.BackgroundTabs(pw,local_site)
            tabs.set_default_timeout(3500)
            tabs.on("response",lambda r:None)
            page=tabs.new_page()
            page.goto(local_site)
            assert tabs.pages==[page]
            tabs.close()
            assert not other.is_closed() and b.is_connected()
        finally:
            b.close()


@pytest.mark.parametrize("scenario", ["valid", "expired", "unauthorized", "error", "cancel", "network"])
def test_aup_auto_login(local_site, tmp_path, monkeypatch, scenario):
    """No real site, sign-in data, visible login windows, or cloud operations."""
    import threading
    from backend import attended, app as web, config, attended_session
    site = "https://example.invalid"
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(attended, "_current", None)
    launches, discoveries = [], []
    signed_in = threading.Event()
    if scenario == "valid":
        signed_in.set()
    if scenario in ("expired", "valid"):
        path = attended.profile_dir(site)
        path.mkdir(parents=True)
        (path / "Preferences").write_text("{}")

    def launch(pw, path, *, background=False):
        assert path == attended.profile_dir(site)
        launches.append(background)
        # Simulate Chromium's dedicated directory even on a first login.
        path.mkdir(parents=True, exist_ok=True)
        (path / "Preferences").touch()
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        def respond(route):
            url = route.request.url
            if url == site + "/hub/home":
                if scenario == "error":
                    return route.fulfill(status=503, body="unavailable")
                if scenario == "network":
                    return route.abort()
                if signed_in.is_set():
                    return route.fulfill(content_type="text/html", body="<li>demo <button>Logout</button></li>")
                if scenario == "unauthorized":
                    return route.fulfill(status=401, body="sign in")
                # Navigate within the routed fixture. A 302's follow-up bypasses Playwright routing.
                return route.fulfill(content_type="text/html", body="""<script>
                    setTimeout(()=>location.replace('/hub/login?next=home'),300)</script>""")
            if url.startswith(site + "/hub/login?"):
                return route.fulfill(content_type="text/html", body="""<form><input type="password"></form>
                    <script>setInterval(async()=>{if((await fetch('/done')).ok)location.href='/hub/home'},100)</script>""")
            if url == site + "/done":
                return route.fulfill(status=200 if signed_in.is_set() else 404)
            return route.abort()
        ctx.route("**/*", respond)
        return ctx

    def discover(window):
        discoveries.append(window.site)
        return dict(balance=100, rows=[], inventory=dict(cards=[]), boot={})
    monkeypatch.setattr(attended, "launch_persistent", launch)
    monkeypatch.setattr(attended_session, "call_discover", discover)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            actions = []
            page.on("request", lambda r: actions.append(r.post_data_json["action"])
                    if r.url.endswith("/api/deploy/attended") else None)
            page.goto(local_site + "/#/models", wait_until="networkidle")
            assert not launches
            connect = page.get_by_role("button", name="连接 AUP", exact=True)
            if scenario == "valid":
                page.evaluate("site => localStorage.setItem('utt4.site', JSON.stringify(site))", site)
                page.reload(wait_until="networkidle")
                assert not launches
                page.locator(".v4-tile").filter(has_text="AUP 云端").click()
            else:
                page.get_by_label("AUP 站点").fill(site)
                connect.click()
            if scenario in ("network", "error"):
                expect(page.locator(".connecting-hint")).to_contain_text(
                    "站点响应异常" if scenario == "error" else "无法连接", timeout=15000)
                expect(connect).to_be_enabled()
                assert launches == [True] and not discoveries
                return
            if scenario != "valid":
                expect(page.get_by_text("等待登录", exact=True)).to_be_visible(timeout=15000)
                assert launches == [True, False] and not discoveries
                if scenario == "cancel":
                    attended.request(dict(action="close", key=attended._current.key, consent=True))
                    expect(page.locator(".connecting-hint")).to_contain_text("已关闭", timeout=8000)
                    expect(connect).to_be_enabled()
                    assert not discoveries
                    return
                signed_in.set()
            expect(page.get_by_text("已连接控制页", exact=True)).to_be_visible(timeout=15000)
            expect(page.get_by_role("button", name="同步余额与算力")).to_be_enabled(timeout=10000)
            assert launches == ([True] if scenario == "valid" else [True, False, True])
            assert discoveries == [site]
            assert set(actions) <= {"open", "login_state", "close", "session_discover"}
            assert attended.resume_snapshot()["channel"] == "background"
        finally:
            browser.close()
            current = attended._current
            if current and not current.closed.is_set():
                current.call("close", {})
                assert current.closed.wait(8)


def test_cloud_controls(local_site, monkeypatch):
    """Use real Vue and FastAPI. Replace the remote boundary with a deterministic portal."""
    from backend import attended,app as web
    monkeypatch.setattr(web.app.state,'personal_desktop',True,raising=False)
    monkeypatch.setattr(attended,'resume_snapshot',lambda **kw:dict(open=False,profile_saved=True))
    events=[]
    gpu=dict(name='Test accelerator',capacity=8<<30,resource='gpu_test',accelerator='card',label='8 GiB')
    inventory=dict(cards=[dict(gpu,resource='temporary'),gpu],
                   resource_limits={'gpu_test':dict(title='Basic GPU Environment')})
    meter=dict(device='Test accelerator',vram_total=8<<30,vram_free=6<<30,updated_at=1720000000)
    model=dict(meter,repo='test/other',ref='branch',dtype='bfloat16',digest='d',commit='a'*40,
               required_vram=2<<30,can_load=True,active=True,context_limit=8192)
    boot=dict(active=True,phase='ready',lab_ready=True,id='example')
    def remote(body):
        action=body['action']
        events.append(body)
        if action=='open':return dict(key='isolated',site='https://example.invalid',channel='background')
        assert body['key']=='isolated'
        return {
          'session_discover':dict(balance=100,rows=[],inventory=inventory,boot={}),
          'compare':dict(balance=100,preview=dict(cost=35,blocked=body.get('minutes')==16)),
          'session_boot':dict(boot=boot,balance=100),
          'session_memory':meter,
          'session_prepare':dict(model,state='prepared',ready=False),
          'session_load':dict(model,state='ready',ready=True,vram_free=4<<30,vram_used=2<<30),
          'session_stop':dict(stopped=True,rows=[],balance=65),
        }[action]
    monkeypatch.setattr(attended,'request',remote)
    monkeypatch.setattr(attended,'active_inference_session',lambda:dict(model,state='ready',ready=True))
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        try:
            page=b.new_page()
            page.set_default_timeout(6000)
            page.on('dialog',lambda d:d.accept())
            page.goto(local_site+'/#/models',wait_until="networkidle")
            def btn(name):return page.get_by_role("button",name=name,exact=True)
            site=page.get_by_label('AUP 站点')
            site.fill("https://example.invalid")
            site.blur()
            btn('连接 AUP').click()
            expect(page.locator('#environment')).to_have_value('gpu_test')
            assert events[0]['channel']=='auto'
            page.locator('#gpu').select_option('card')
            points=page.get_by_test_id('aup-points')
            expect(points).to_contain_text('待查价')
            expect(page.locator('.cloud-stats')).not_to_contain_text('账户余额')
            page.locator('#minutes').fill("16")
            page.locator('#budget').fill("40")
            btn('查询官网报价').click()
            expect(page.get_by_role("status").filter(has_text="集群繁忙")).to_be_visible()
            expect(btn('开机')).to_be_disabled()
            page.locator('#minutes').fill("17")
            expect(points).to_contain_text('待查价')
            expect(btn('开机')).to_be_disabled()
            btn('查询官网报价').click()
            expect(points).to_contain_text('65 积分')
            expect(btn('开机')).to_be_enabled()
            btn('开机').click()
            btn('刷新显存').click()
            expect(page.locator('.number4')).to_have_text('6.00 GiB')
            expect(points).to_have_count(0)
            page.get_by_test_id('aup-countdown').get_by_role('button',name='为本场新建模型').click()
            page.locator('#mp-model').fill('test/other')
            page.locator('#mp-aup-ref').fill('branch')
            page.locator('#mp-aup-retain').uncheck()
            btn('保存并预检').click()
            expect(btn('加载模型')).to_be_enabled()
            btn('编辑档案').click()
            expect(page.get_by_test_id('model-official-limits')).to_contain_text('8,192')
            page.locator('#mp-model').fill('test/different')
            expect(page.get_by_test_id('model-official-limits')).to_have_count(0)
            btn('保存修改').click()
            expect(btn('加载模型')).to_be_disabled()
            btn('编辑档案').click()
            page.locator('#mp-model').fill('test/other')
            page.locator('#mp-aup-retain').check()
            btn('保存并预检').click()
            btn('加载模型').click()
            expect(page.locator('.number4')).to_have_text('4.00 GiB')
            assert events[-1]['keep_cache'] is True
            assert [x['minutes'] for x in events if x['action']=='session_boot']==[17]
            assert len(page.context.pages)==1
            page.locator('.cloud-bottom').get_by_role('button',name='用于实践 1',exact=True).click()
            expect(page.get_by_test_id("current-model")).to_contain_text('test/other')
            assert len(page.context.pages)==1
        finally:
            b.close()

def test_practice_drafts(local_site,project_copy,tmp_path,monkeypatch):
    spaces=[dict(label=name,path=str(tmp_path/name)) for name in ("first","second")]
    for name in ("first","second"):
        (tmp_path/name).mkdir()
    monkeypatch.setattr(bridge,"discover_preset_runs_dirs",lambda:spaces)
    (project_copy/"src"/"demo.py").write_text("class Example:\n    def total(self): return 1\n")
    profiles=[dict(id=name,label=name,model=name,model_mode="local",local_protocol="ollama",
                   endpoint="http://127.0.0.1:11434/api/chat",api_auth="api-key",temperature=0.2)
              for name in ("first-model","second-model")]
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page(storage_state={"cookies":[],"origins":[{"origin":local_site,
                "localStorage":[{"name":"utt_model_profiles_v32","value":json.dumps(profiles)}]}]})
            page.set_default_timeout(8000)
            errors=[]
            scans=[]
            page.on("request",lambda req:scans.append(req.url) if req.url.endswith("/api/projects/scan") else None)
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.goto(local_site+"/#/practice-1",wait_until="networkidle")
            nav=page.locator("nav")
            def switch(name):
                nav.get_by_role("button",name=name).click()
            path=page.locator("#new-project-dir")
            path.fill(str(project_copy))
            page.get_by_role("button",name="扫描项目",exact=True).click()
            page.get_by_test_id("scope-kind").select_option("class")
            page.get_by_test_id("scope-value").select_option("src/demo.py::Example")
            budget=page.locator(".scope-tokens input[type=number]")
            budget.fill("7182")
            requirements=page.locator('textarea[placeholder*="描述被测行为"]')
            requirements.fill("draft-boundary-check")
            page.get_by_label("选择已保存模型").select_option("first-model")
            page.get_by_text("调整参数与认证").click()
            page.locator("#run-local-key").fill("only-in-this-form")
            temperature=page.get_by_test_id("visible-token-params").locator("input[step='0.1']")
            temperature.fill("0.7")
            page.locator("main").get_by_role("button",name="模型管理",exact=True).click()
            expect(page.get_by_role("heading",name="模型管理")).to_be_visible()
            switch("实践 1")
            expect(path).to_have_value(str(project_copy))
            expect(page.get_by_test_id("scope-kind")).to_have_value("class")
            expect(page.get_by_test_id("scope-value")).to_have_value("src/demo.py::Example")
            expect(budget).to_have_value("7182")
            expect(temperature).to_have_value("0.7")
            expect(page.locator("#run-local-key")).to_have_value("")
            switch("模型管理")
            page.locator(".model-profile-card").filter(has_text="first-model").get_by_text("进入实践 1").click()
            expect(temperature).to_have_value("0.7")
            switch("模型管理")
            page.locator(".v4-tile").filter(has_text="本地模型").click()
            page.locator(".model-profile-card").filter(has_text="second-model").get_by_text("使用此模型").click()
            expect(page.get_by_test_id("current-model")).to_contain_text("second-model")
            expect(temperature).to_have_value("0.2")
            expect(requirements).to_have_value("draft-boundary-check")
            switch("模型管理")
            second=page.locator(".model-profile-card").filter(has_text="second-model")
            second.get_by_text("编辑",exact=True).click()
            expect(page.locator("#mp-endpoint")).to_have_value(profiles[1]["endpoint"])
            page.locator("#mp-temp").fill("0.5")
            page.get_by_role("button",name="保存修改").click()
            expect(page.locator("#mp-temp")).not_to_be_visible()
            switch("实践 1")
            expect(temperature).to_have_value("0.5")
            switch("实践 2")
            goal=page.get_by_placeholder("例如，补测人数为零和超出容量的情况")
            goal.fill("revision-draft")
            page.locator("main input[type=password]").fill("temporary")
            switch("实践 3")
            tag=page.get_by_placeholder("例如 P3-Opt")
            tag.fill("optimization-draft")
            page.go_back()
            expect(goal).to_have_value("revision-draft")
            expect(page.locator("main input[type=password]")).to_have_value("")
            page.go_forward()
            expect(tag).to_have_value("optimization-draft")
            switch("环境监测")
            switch("实践 1")
            expect(requirements).to_have_value("draft-boundary-check")
            expect(page.get_by_test_id("scope-value")).to_have_value("src/demo.py::Example")
            assert len(scans)==1
            storage=json.dumps(page.context.storage_state())+page.evaluate("JSON.stringify(sessionStorage)")
            assert "draft-boundary-check" not in storage and "only-in-this-form" not in storage
            page.get_by_text("调整参数与认证",exact=True).click()
            temperature.fill("0.8")
            new_run=page.get_by_role("button",name="＋ 新建实验",exact=True)
            page.once("dialog",lambda dialog:dialog.accept())
            new_run.click()
            expect(path).to_have_value(str(project_copy))
            expect(page.get_by_test_id("scope-kind")).to_have_value("files")
            expect(requirements).to_have_value("")
            expect(page.get_by_label("选择已保存模型")).to_have_value("second-model")
            expect(temperature).to_have_value("0.5")
            assert len(scans)==1
            # Starting another form must not count as accepting a changed destination.
            switch("模型管理")
            second.get_by_text("编辑",exact=True).click()
            page.locator("#mp-endpoint").fill("http://127.0.0.1:11435/api/chat")
            page.get_by_role("button",name="保存修改").click()
            expect(page.locator("#mp-temp")).not_to_be_visible()
            switch("实践 1")
            confirm=page.get_by_role("button",name="确认使用更新后的档案")
            expect(confirm).to_be_visible()
            page.once("dialog",lambda dialog:dialog.accept())
            new_run.click()
            expect(confirm).to_be_visible()
            expect(page.get_by_test_id("submit-btn")).to_be_disabled()
            confirm.click()
            expect(confirm).not_to_be_visible()
            expect(page.locator("#run-local-endpoint")).to_have_value("http://127.0.0.1:11435/api/chat")
            requirements.fill("unsaved-before-switch")
            messages = []
            def cancel_switch(dialog):
                messages.append(dialog.message)
                dialog.dismiss()
            page.once("dialog", cancel_switch)
            page.locator("#workspace").select_option(label="second")
            assert len(messages) == 1 and "实践 1 未提交" in messages[0]
            expect(page.locator("#workspace")).to_have_value(str(tmp_path/"first"))
            expect(path).to_have_value(str(project_copy))
            expect(requirements).to_have_value("unsaved-before-switch")
            page.once("dialog",lambda dialog:dialog.accept())
            page.locator("#workspace").select_option(label="second")
            expect(page.locator("#workspace")).to_have_value(str(tmp_path/"second"))
            expect(path).to_have_value("")
            expect(requirements).to_have_value("")
            assert not errors,errors
        finally:
            browser.close()


def test_environment_monitor(local_site, monkeypatch):
    from backend import system_service
    counts=[]
    original=system_service.environment_health
    def report(**kw):
        h=original(**kw)
        counts.append(True)
        h["tools_available"]["mutmut"]=False
        return h
    monkeypatch.setattr(system_service,"environment_health",report)
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        try:
            page=b.new_page()
            errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(local_site+"/#/models",wait_until="networkidle")
            page.locator("nav button").filter(has_text="环境监测").click()
            expect(page).to_have_url(local_site+"/#/environment")
            panel=page.get_by_test_id("environment-health")
            expect(panel.locator('[data-tool=mutmut]')).to_contain_text('无法取得 Python 变异得分',timeout=35000)
            panel.get_by_role("button",name="Rust").click()
            expect(panel.locator('[data-tool=cargo]')).to_be_visible()
            with page.expect_response('**/api/env/health'):
                panel.get_by_role("button",name="重新检查环境").click()
            page.locator("nav button").filter(has_text="实践 1").click()
            page.locator("#new-project-dir").fill('synthetic-project')
            monitor=page.locator("main").get_by_role("button",name="环境监测")
            for width in (1280,390):
                page.set_viewport_size({"width":width,"height":844})
                check=page.get_by_test_id("preflight-btn").bounding_box()
                preview=page.get_by_role("button",name="生成提示词预览").bounding_box()
                env=monitor.bounding_box()
                assert env["y"]+env["height"]<=check["y"] and env["x"]>check["x"]
                assert check["y"]==preview["y"] and check["x"]+check["width"]<preview["x"]
                assert page.get_by_test_id("submit-btn").bounding_box()["y"]>preview["y"]
                assert env["x"]+env["width"]<=width and preview["x"]+preview["width"]<=width
            page.set_viewport_size({"width":1280,"height":844})
            monitor.click()
            expect(page.get_by_role("dialog").locator('[data-tool=mutmut]')).to_contain_text('未检测到')
            page.keyboard.press("Escape")
            expect(page.get_by_role("dialog")).to_have_count(0)
            expect(page.locator("#new-project-dir")).to_have_value("synthetic-project")
            assert len(counts)==3 and not errors,errors
        finally:
            b.close()


@pytest.mark.skipif(sys.platform!="win32", reason="Windows desktop PATH")
def test_refresh_windows_tools(local_site,tmp_path,monkeypatch):
    """Rechecking must discover a new tool, then stop using its old location."""
    import os
    from pathlib import Path
    from backend import app as web, system_service as system
    from utt import languages as tools, sanitize
    from types import SimpleNamespace
    machine={"PATH":str(tmp_path/"system")}
    user={}
    monkeypatch.setattr(web.app.state,"personal_desktop",True,raising=False)
    monkeypatch.setattr(system,"_read_tool_settings",lambda:(machine,user))
    monkeypatch.setattr(system,"_loaded_dirs",set())
    monkeypatch.setattr(tools,"_CACHE",None)
    monkeypatch.setenv("PATH",machine["PATH"])
    monkeypatch.delenv("GRADLE_HOME",raising=False)
    monkeypatch.setenv("JAVA_HOME","old")
    monkeypatch.setenv("UTT_TEST_SECRET","unchanged")
    monkeypatch.setattr(tools,"_NATIVE",{"gradle":("gradle.bat","--version")})
    original=tools._execute
    def version(argv,cwd,env):
        if argv[0]==sys.executable:
            return original(argv,cwd,env)
        return SimpleNamespace(returncode=0,stdout="Gradle "+Path(argv[0]).read_text(),stderr="")
    monkeypatch.setattr(tools,"_execute",version)
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page()
            page.goto(local_site+"/#/environment")
            panel=page.get_by_test_id("environment-health")
            panel.get_by_role("button",name="Java ·").click()
            row=panel.locator("[data-tool=gradle]")
            expect(row.get_by_role("button",name="gradle 一键下载")).to_be_enabled()
            def refresh():
                with page.expect_response("**/api/env/health") as res:
                    panel.get_by_role("button",name="重新检查环境").click()
                return res.value.json()
            for version_number in ("9.9.4","9.9.5"):
                home=tmp_path/("tools "+version_number)
                (home/"bin").mkdir(parents=True)
                (home/"bin"/"gradle.bat").write_text(version_number)
                user.update(PATH=r"%GRADLE_HOME%\bin",GRADLE_HOME=str(home),
                            JAVA_HOME=str(tmp_path/"jdk"),UTT_TEST_SECRET="wrong")
                report=refresh()
                assert report["tool_versions"].get("gradle")==version_number
                assert report["path_refreshed"] is True
                expect(row.get_by_role("button",name="gradle 已下载")).to_be_disabled()
                assert tools.tool_snapshot()["versions"]["gradle"]==version_number
                env=sanitize.clean_subprocess_env()
                assert env["PATH"]==machine["PATH"]+";"+str(home/"bin")
                assert env["JAVA_HOME"]==user["JAVA_HOME"]
                assert os.environ["UTT_TEST_SECRET"]=="unchanged"
            import project_runner
            log=tmp_path/"lookup.log"
            result=project_runner.run_command(
                ["{python}","-c","import shutil; print(shutil.which('gradle.bat'))"],
                tmp_path,log,15)
            assert result["exit_code"]==0
            assert str(home/"bin"/"gradle.bat") in log.read_text(encoding="utf8")
            with monkeypatch.context() as isolated:
                def denied():
                    raise PermissionError("private details")
                isolated.setattr(system,"_read_tool_settings",denied)
                report=refresh()
                assert report["path_refreshed"] is False
                assert report["tool_versions"]["gradle"]=="9.9.5"
                assert "private details" not in str(report)
                expect(panel.get_by_role("alert")).to_contain_text("Windows Path")
            user.clear()
            assert refresh()["tool_status"]["gradle"]=="missing"
            expect(row.get_by_role("button",name="gradle 一键下载")).to_be_enabled()
            assert "GRADLE_HOME" not in os.environ
            expect(panel.get_by_role("alert")).to_have_count(0)
        finally:
            browser.close()


def test_child_interpreter_probe(tmp_path, monkeypatch):
    """A module visible to the task interpreter must work even with an isolated desktop."""
    from utt import languages as tools
    import os
    package=tmp_path/"modules"/"mutmut"
    package.mkdir(parents=True)
    (package/"__init__.py").write_text("")
    (package/"__main__.py").write_text("def cli(): pass\n")
    meta=package.parent/"mutmut-9.8.7.dist-info"
    meta.mkdir()
    (meta/"METADATA").write_text("Metadata-Version: 2.1\nName: mutmut\nVersion: 9.8.7\n")
    monkeypatch.setenv("PYTHONPATH",str(package.parent)+os.pathsep+os.environ.get("PYTHONPATH",""))
    monkeypatch.setenv("UTT_ACCESS_TOKEN","synthetic")
    monkeypatch.setenv("OPENAI_API_KEY","synthetic")
    env=tools._probe_env()
    assert "UTT_ACCESS_TOKEN" not in env and "OPENAI_API_KEY" not in env
    work=tmp_path/"scratch"
    work.mkdir()
    assert tools._python_tools(work,env)["mutmut"]==("ready","9.8.7")
    assert str(package.parent) not in sys.path
    (package/"__main__.py").write_text("raise ImportError('missing dependency')\n")
    work=tmp_path/"again"
    work.mkdir()
    assert tools._python_tools(work,env)["mutmut"]==("broken","")


def test_native_probes(tmp_path,monkeypatch):
    from utt import languages as tools
    from types import SimpleNamespace
    fake=dict(node="v22.21.1",go="go version go1.27.4 windows/amd64",cargo="cargo-mutants 27.1.0")
    def probe(command,cwd,env):
        assert cwd==tmp_path and "OPENAI_API_KEY" not in env
        if command[0]=="cargo":
            assert command[1:]==["mutants","--version"]
        if command[0]=="java":
            raise subprocess.TimeoutExpired(command,15)
        return SimpleNamespace(returncode=int(command[0] not in fake),stdout=fake.get(command[0],""),stderr="")
    monkeypatch.setattr(tools.shutil,"which",lambda name,**kw:name)
    monkeypatch.setattr(tools,"_execute",probe)
    def run(name):
        return tools._native_tool(name,tmp_path,tools._probe_env())
    assert run("node")==("ready","22.21.1") and run("go")==("ready","1.27.4")
    assert run("cargo-mutants")==("ready","27.1.0")
    assert run("java")[0]=="unknown" and run("gremlins")[0]=="broken"


def test_shared_tool_snapshot(client,project_copy,tmp_path,monkeypatch,mock_model):
    from utt import languages as tools
    from test_backend_v31 import base_payload
    enabled=False
    def collect(env):
        values={k:True for k in (*tools._NATIVE,*tools._PYTHON)}
        values.update(mutmut=enabled,gradle=False)
        return dict(available=values,versions={k:"1.2" for k,v in values.items() if v},
                    status={k:"ready" if v else "missing" for k,v in values.items()})
    monkeypatch.setattr(tools,"_CACHE",None)
    monkeypatch.setattr(tools,"_collect_tools",collect)
    for enabled in (False,True):
        health=client.get("/api/env/health").json()
        assert len(health["tools_available"])==15
        report=client.get("/api/env").json()
        assert report["tools"]==health["tools_available"]==report["capability_matrix"]["tools_installed"]
        assert report["tool_versions"]==health["tool_versions"]
        assert ("mutmut" in report["tool_versions"])==enabled
        scan=client.post("/api/projects/scan",json={"project_dir":str(project_copy)}).json()
        assert scan["tool_versions"]==health["tool_versions"]
        assert ("mutmut" in scan["missing_tools"])!=enabled
        payload=base_payload(project_copy,mock_model,tmp_path/"runs")
        data=client.post("/api/preflight",json=payload).json()
        assert data["ok"],data.get("errors")
        assert ("mutmut" in data["info"]["missing_tools"])!=enabled
        assert any("mutmut" in warning for warning in data["warnings"])!=enabled
        assert not mock_model.requests
    health["tools_available"]["python"]=False
    assert tools.tool_availability()["python"]
    project=tmp_path/"wrapper"
    project.mkdir()
    assert "gradle" not in tools.detect_project_languages(project,framework="Java / Maven / JUnit")["missing_tools"]
    script=project/("gradlew.bat" if sys.platform=="win32" else "gradlew")
    script.write_text("not executable")
    result=tools.detect_project_languages(project,framework="JVM / Gradle")
    assert "gradle" not in result["missing_tools"]
    assert result["capabilities"][0]["project_wrappers"]["gradle"]==script.name
