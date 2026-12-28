"""S2: provider boundary is replaced, no real accounts or services."""
import json
from hashlib import sha256
import pytest
from playwright.sync_api import expect, sync_playwright
from test_directory_preview import env, lookup, directory, rejected, local_site


def options(**update):
    return dict(dict(source="registry", revision="private-rev", framework="test-runner/2",
                     precision="fpX", quantization="qX", min_cpu=8,
                     min_cards=2, min_vram_mib=100), **update)


def verify(record):
    payload = {k:v for k,v in record.items() if k!="sha256"}
    return sha256(json.dumps(payload, sort_keys=True, separators=(",",":")).encode()).hexdigest()==record["sha256"]


@pytest.mark.parametrize("source",["existing_service","registry","artifact","unspecified"])
def test_plan(env,source):
    req=lookup(env)
    req["selection"]["deployment"]=options(source=source)
    result=directory.local_preview(req)
    doc=result["environment"]
    assert verify(doc) and doc["source"]=="fixture_plan" and doc["simulated"]
    assert doc["links"]["projection_sha256"]==req["input_sha256"]
    assert doc["model"]["source"]==source and doc["plan"]["deployment_steps"]
    assert not any(doc[k] for k in ("can_apply","research_eligible"))
    assert not doc["plan"]["submitted"] and not doc["plan"]["model_verified"]
    assert doc["hardware"]["actual"] is doc["hardware"]["request"] is None
    assert not any(doc["parameters"].values())
    assert {"stable_owner","enforceable_limit","capacity","queue_cancel","stop_billing",
            "final_invoice","authorization"} <= set(doc["plan"]["unproven"])
    assert doc["billing"]["amount"] is doc["billing"]["upper_bound"] is None
    assert doc["billing"]["basis"]["rates"]=={"x":"2","y":"4"}
    assert doc["plan"]["checks"]==dict(min_cpu="meets_directory",min_cards="below",
                                         min_vram_mib="unknown")
    assert doc["plan"]["fit"]=="below"
    assert doc["plan"]["authorized"] is doc["plan"]["available"] is None
    assert doc["billing"]["estimate"]==["42","84"]
    for value in ["synthetic-RED",req["profile"],"other","private-rev","org/id:v2","test-runner/2"]:
        assert value not in json.dumps(doc)
    req["selection"]["deployment"]["precision"]="different"
    changed=directory.local_preview(req)["environment"]
    assert doc["sha256"]!=changed["sha256"] and verify(doc)
    changed["model"]["precision"]="tampered"
    assert not verify(changed)
    assert len(env.events)==4


@pytest.mark.parametrize("change",[dict(source="auto-run"),dict(source=[]),dict(min_cpu=True),
    dict(min_cards=0),dict(min_vram_mib=-1),dict(min_cpu=3.5),dict(min_cards="1"),
    dict(framework="https://example.invalid"),dict(revision="a\nb"),dict(precision=""),
    dict(quantization="q"*97),dict(approved=True),dict(can_apply=True),dict(min_cards=2**31)])
def test_untrusted(env,change):
    req=lookup(env)
    req["selection"]["deployment"]=options(**change)
    rejected(req)
    assert len(env.events)==4


def test_plan_unknown(env):
    env.rates={"x":0}
    req=lookup(env)
    doc=directory.local_preview(req)["environment"]
    assert doc["billing"]["estimate"] is None
    assert "rate_incomplete" in doc["plan"]["pricing_issues"]
    assert doc["model"]["revision_sha256"] is None
    req["selection"]["accelerator"]="x"
    chosen=directory.local_preview(req)["environment"]
    assert chosen["billing"]["estimate"]==["0","0"]
    assert chosen["billing"]["amount"] is None
    assert chosen["plan"]["candidates"]==["x"] and chosen["plan"]["unproven"]


def test_browser_plan(local_site,env):
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        tab=browser.new_page()
        tab.set_default_timeout(6000)
        from legacy_check import mount_legacy
        mount_legacy(tab, local_site, "accounts")
        s=tab.locator('section.directory')
        s.locator('select').first.select_option(env.ids['RED'])
        s.get_by_text('授权本次只读查询').click()
        d=s.locator('.deployment')
        d.locator('summary').click()
        d.locator('select').select_option('artifact')
        expect(d).to_contain_text('挂载权限')
        d.get_by_label('模型修订').fill('test-rev')
        d.get_by_label('最低 GPU 卡数').fill('2')
        q=s.locator('.quote')
        q.locator('input').first.fill('11')
        q.locator('input').last.fill('sample/model')
        check=q.get_by_role('button',name='核对配置',exact=True)
        check.click()
        expect(q.locator('section')).to_contain_text('不满足下限')
        button=q.get_by_text('导出环境计划',exact=True)
        with tab.expect_download() as file:
            button.click()
        plan=json.loads(file.value.path().read_bytes())
        assert verify(plan) and plan['model']['source']=='artifact'
        assert plan['billing']['estimate']==['22','44']
        d.get_by_label('最低 GPU 卡数').fill('0')
        expect(check).to_be_disabled()
        expect(button).to_have_count(0)
        d.get_by_label('最低 GPU 卡数').fill('1')
        check.click()
        expect(q.locator('section')).to_contain_text('目录值满足下限')
        env.clock+=300
        with tab.expect_response(lambda response:response.url.endswith('/directory-preview')) as expired:
            button.click()
        assert expired.value.status==409
        expect(q).to_have_count(0)
        assert len(env.events)==4
        browser.close()


@pytest.mark.parametrize("cpu,cards,vram,fit",[
    (None,None,None,"not_requested"),(8,1,None,"meets_directory"),
    (1,1,1,"unknown"),(9,None,1024,"below")])
def test_directory_limits(env,cpu,cards,vram,fit):
    req=lookup(env)
    req["selection"]["deployment"]=options(min_cpu=cpu,min_cards=cards,min_vram_mib=vram)
    record=directory.local_preview(req)["environment"]
    assert record["plan"]["fit"]==fit and not record["can_apply"]
    assert record["hardware"]["actual"] is None
    assert record["hardware"]["requirements"]["memory"]=="24Gi"
    assert record["hardware"]["requirements"]["vram"] is None
    assert len(env.events)==4
