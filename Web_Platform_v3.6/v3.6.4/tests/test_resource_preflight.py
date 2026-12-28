"""Local preflight must neither reserve nor present a directory as an executable request."""
import json
import threading
import pytest
from playwright.sync_api import sync_playwright, expect
from backend.resource_preflight import compare_budget
from test_directory_preview import directory, env, lookup, local_site, rejected
from test_environment_plan import options, verify


def request_for(env, limit='50', source='registry', accelerator=None):
    body = lookup(env)
    body['selection'].update(deployment=options(source=source), accelerator=accelerator)
    result = directory.local_preview(body)
    return dict(body,action='preflight',review=dict(plan_sha256=result['environment']['sha256'],
                                                    limit=limit,unit='credit'))


def inspect(body):
    report = directory.local_preview(body)['preflight']
    assert report['status']=='blocked' and verify(report)
    assert report['simulated'] and not report['research_eligible']
    assert report['verified_live'] is report['can_apply'] is report['submitted'] is False
    assert report['budget']['reserved'] is report['budget']['enforceable'] is False
    assert report['budget']['upper_bound'] is report['budget']['actual'] is None
    assert {'stable_owner','capacity','enforceable_limit','queue_cancel','stop_billing',
            'final_invoice','authorization'} <= set(report['blockers'])
    assert report['plan_sha256']==body['review']['plan_sha256']
    assert report['links']['ticket'] is None
    return report


@pytest.mark.parametrize('limit,expected',[(None,'not_set'),('0','over'),('41.999999999999','over'),
    ('42','partial'),('83.999999999999','partial'),('84','within_estimate'),('100','within_estimate')])
def test_boundary(env,limit,expected):
    body=request_for(env,limit)
    r=inspect(body)
    assert r==inspect(body)
    assert r['budget']['comparison']==expected
    assert r['budget']['estimate']==['42','84']
    p=r['proposal']
    assert p['selection_mode']=='auto' and p['adapter_fields']['gpu_selection'] is None
    assert set(p['adapter_fields'])=={'resource_type','gpu_selection','gpu_count','runtime_minutes'}
    assert p['mapping_verified'] is False and p['actual'] is None
    assert p['adapter_fields']['resource_type'] is None and len(p['catalog_key_sha256'])==64
    assert r['budget']['basis']['rates']=={'x':'2','y':'4'}
    assert 'adapter_mapping' in r['blockers']
    assert all(v not in json.dumps(r) for v in (body['profile'],'org/id:v2','private-rev','synthetic-RED','other'))
    assert len(env.events)==4


@pytest.mark.parametrize('v',[False,0,1.5,[],{},'','01',' 1','-1','0.0000000000001','1e3','NaN','9'*31])
def test_invalid_limit(env,v):
    rejected(request_for(env,v))
    assert len(env.events)==4


@pytest.mark.parametrize('patch',[dict(plan_sha256='x'),dict(unit='EUR'),dict(can_apply=True),
                                  dict(estimate=['0','0']),dict(authorization=True)])
def test_forged_review(env,patch):
    req=request_for(env)
    req['review'].update(patch)
    rejected(req)
    assert len(env.events)==4


@pytest.mark.parametrize('change',['minutes','model','candidate','deployment','expired','profile','rotated','repriced'])
def test_stale(env,change):
    req=request_for(env)
    s=req['selection']
    if change=='minutes':s['minutes']+=1
    if change=='model':s['model']='different'
    if change=='candidate':s['accelerator']='x'
    if change=='deployment':s['deployment']['precision']='other'
    if change=='expired':env.clock+=300
    if change=='profile':req['profile']=env.ids['BLUE']
    if change=='rotated':env.tokens['UTT_CLOUD_CREDENTIAL_RED']='other'
    if change=='repriced':
        env.rates['x']=9
        new=request_for(env)
        assert inspect(new)['budget']['comparison']=='over'
    rejected(req)
    assert len(env.events)==(8 if change=='repriced' else 4)


def test_missing_and_zero(env):
    env.rates={'x':0}
    r=inspect(request_for(env,'0'))
    assert r['budget']['comparison']=='unknown' and 'incomplete_pricing' in r['blockers']
    r=inspect(request_for(env,'0','artifact','x'))
    assert r['budget']['comparison']=='within_estimate'
    assert r['proposal']['adapter_fields']['gpu_selection']=='x'
    assert r['budget']['estimate']==['0','0'] and r['budget']['actual'] is None


@pytest.mark.parametrize('source,route',[('existing_service','reuse'),('unspecified','undecided')])
def test_no_resource(env,source,route):
    r=inspect(request_for(env,source=source))
    assert r['proposal']['adapter_fields'] is None and r['proposal']['route']==route
    assert 'basis' not in r['budget'] and r['budget']['estimate'] is None
    if route=='reuse':
        assert r['budget']['estimate'] is None and r['budget']['comparison']=='service_unknown'


def test_cross_platform_unit():
    b=dict(unit='minutes',estimate=['0.000000000001','0.000000000002'])
    assert compare_budget('0.000000000001','minutes',b)['comparison']=='partial'
    with pytest.raises(ValueError): compare_budget('1','credit',b)


@pytest.mark.parametrize('change',['expire','budget','selection','profile'])
def test_browser(env,local_site,monkeypatch,change):
    ready,release=threading.Event(),threading.Event()
    old=directory.local_preview
    def pause(body):
        if body['action']=='preflight':
            ready.set()
            assert release.wait(10)
        return old(body)
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page()
        page.set_default_timeout(6000)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        s=page.locator('section.directory')
        s.locator('select').first.select_option(env.ids['RED'])
        s.get_by_text('授权本次只读查询').click()
        s.locator('.deployment summary').click()
        s.locator('.deployment select').select_option('registry')
        q=s.locator('.quote')
        q.locator('input').first.fill('21')
        q.locator('input').last.fill('org/model')
        q.get_by_role('button',name='核对配置',exact=True).click()
        box=s.locator('.preflight')
        amount=box.locator('input')
        check=box.get_by_text('复核申请条件')
        amount.fill('-5')
        expect(check).to_be_disabled()
        amount.fill('50')
        check.click()
        expect(box.locator('.result')).to_contain_text('部分候选可能超预算')
        export=box.get_by_text('导出复核记录')
        with page.expect_download() as f:export.click()
        record=json.loads(f.value.path().read_bytes())
        assert verify(record) and record['budget']['limit']=='50' and record['can_apply'] is False
        monkeypatch.setattr(directory,'local_preview',pause)
        files=[]
        page.on('download',lambda f:files.append(f))
        try:
            with page.expect_response(lambda r:r.url.endswith('/directory-preview') and r.request.post_data_json['action']=='preflight') as response:
                export.click()
                assert ready.wait(5)
                if change=='budget':amount.fill('84')
                if change=='selection':q.locator('input').first.fill('25')
                if change=='profile':s.locator('select').first.select_option(env.ids['BLUE'])
                if change=='expire':env.clock+=300
                release.set()
            if change=='expire': assert response.value.status==409
            page.wait_for_load_state('networkidle')
            expect(export).to_have_count(0)
            assert not files and len(env.events)==4
        finally:
            release.set()
            browser.close()
