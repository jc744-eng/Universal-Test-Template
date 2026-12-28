"""Real browser and CLI over anonymous isolated workspaces and fake credentials."""
import json
import subprocess
import sys
import pytest
from playwright.sync_api import expect,sync_playwright
from test_entries import local_site, new_profile, select_model_panel, tune_saved_profile
from test_local_inference import setup, queue, verify, KEY, MODEL, TEMPLATE
from backend import runner_bridge as bridge
from utt import config_schema as cs


@pytest.mark.parametrize("protocol",["ollama","chat-completions"])
def test_cli(mock_model,project_copy,tmp_path,protocol,monkeypatch):
    stream=protocol=="chat-completions"
    cfg=setup(mock_model,protocol,"api-key",stream)
    cfg.pop("api_key")
    cfg.update(local_endpoint=cfg.pop("endpoint"),project=str(project_copy),requirements="Test division",
               api_key_env="LOCAL_LAB_KEY",defect_limit=0,model_retries=0,
               options=dict(focus_files=["src/calc.py"],runs_dir=str(tmp_path/"runs"),
                            coverage_command=[],mutation_command=[]))
    monkeypatch.setenv("LOCAL_LAB_KEY",KEY)
    path=tmp_path/"local.json"
    path.write_text(json.dumps(cfg),encoding="utf8")
    queue(mock_model,protocol,stream)
    p=subprocess.run([sys.executable,"-B","run_experiment.py",str(path)],capture_output=True,
                     cwd=TEMPLATE,timeout=90)
    assert KEY.encode() not in p.stdout+p.stderr
    assert p.returncode==0,(p.stdout+p.stderr).decode(errors="replace")[-1200:]
    sent,=mock_model.requests
    verify(sent,protocol,"api-key",stream)
    snap,=(tmp_path/"runs").rglob("inputs/run.json")
    assert json.loads(snap.read_text("utf-8-sig"))["local_protocol"]==protocol


def test_legacy(local_site,mock_model):
    saved=json.dumps([dict(id="legacy",label="old local",model_mode="local",endpoint=mock_model.url,model=MODEL)])
    fixture=dict(cookies=[],origins=[dict(origin=local_site,localStorage=[
        dict(name="utt_model_profiles_v32",value=saved)])])
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            page=browser.new_page(storage_state=fixture)
            page.set_default_timeout(6000)
            page.goto(local_site+"/#/practice-1",wait_until="networkidle")
            expect(page.get_by_label("选择已保存模型").locator("option").filter(has_text="old local")).to_be_disabled()
            page.goto(local_site+"/#/models",wait_until="networkidle")
            select_model_panel(page, "local")
            card=page.locator(".model-profile-card")
            card.get_by_role("button",name="编辑").click()
            expect(page.locator("#mp-local-protocol")).to_have_value("")
            page.locator("#mp-local-protocol").select_option("ollama")
            page.get_by_role("button",name="重置",exact=True).click()
            expect(page.locator("#mp-local-protocol")).to_have_value("")
            page.get_by_role("button", name="取消", exact=True).click()
            assert fixture["origins"][0]["localStorage"][0] in page.context.storage_state()["origins"][0]["localStorage"]
            card.get_by_role("button",name="编辑").click()
            page.locator("#mp-local-protocol").select_option("chat-completions")
            page.get_by_role("button",name="保存修改").click()
            expect(card).to_contain_text("chat-completions")
            page.reload(wait_until="networkidle")
            select_model_panel(page, "local")
            expect(card).to_contain_text("chat-completions")
            assert not mock_model.requests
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
            new_profile(page, "local")
            page.locator("#mp-label").fill("new local")
            page.locator("#mp-local-protocol").select_option(protocol)
            page.locator("#mp-local-auth").select_option("api-key")
            for field,value in [("endpoint",args["endpoint"]),("model",MODEL),("max-tokens","2048"),("temp","0.34")]:
                page.locator("#mp-"+field).fill(value)
            page.get_by_role("button",name="保存为浏览器档案").click()
            expect(page.locator(".model-profile-card")).to_have_count(1)
            page.goto(local_site+"/#/practice-1",wait_until="networkidle")
            tune_saved_profile(page)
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
            tune_saved_profile(page)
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


def test_inherit(mock_model):
    cfg=setup(mock_model,"ollama","bearer")
    cfg.pop("api_key")
    cfg["api_key_env"]="LOCAL_FIXTURE_KEY"
    for change in ({"endpoint":mock_model.url},{"api_auth":"x-api-key"},{"local_protocol":"chat-completions"}):
        new,_=cs.resolve_inheritance(cfg,change)
        assert new["api_key_env"]==""
    same,_=cs.resolve_inheritance(cfg,{"temperature":0.6})
    assert same["api_key_env"]==cfg["api_key_env"] and same["ollama_json"]



