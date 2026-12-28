"""Isolated browser and server. Only provider transport and test credentials substituted."""
import json
from dataclasses import dataclass
from types import SimpleNamespace
import pytest
from playwright.sync_api import sync_playwright, expect
from backend import aup_directory as directory, aup_readonly as ro
from backend import cloud_accounts as accounts, cloud_runtime as runtime, directory_preview as preview
from test_entries import local_site


@dataclass
class Cloud:
    token_env: str = ''
    base_url: str = 'https://example.invalid'
    hub_api_prefix: str = '/api'


@dataclass
class Config:
    cloud: Cloud


@pytest.fixture
def env(monkeypatch):
    for alias in ('RED','BLUE'):
        accounts.change('add',dict(platform='aup',name=alias,tenant='tenant',alias=alias))
    ids = {p['alias']:k for k,p in accounts.profiles().items()}
    state = SimpleNamespace(ids=ids, rates={'x':2,'y':4,'other':8}, events=[], switched=False,
                            clock=1, tokens={'UTT_CLOUD_CREDENTIAL_'+k:'synthetic-'+k for k in ids})
    class Transport:
        def __init__(self, config, token):
            self.token = token
            self.calls = 0
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def request(self, method, url):
            self.calls += 1
            state.events.append((method,url))
            assert method == 'GET' and url.startswith('https://example.invalid/api/')
            choices = ['x','y'] if self.token.endswith('RED') else ['other']
            raw = {
                '/user':dict(kind='user', name='changed' if state.switched and self.calls==4 else 'user'),
                '/resources':dict(acceleratorKeys=['x','y','other'],resources=[
                    dict(key='row',requirements={'cpu':'8','memory':'24Gi','amd.com/gpu':'1'},
                         metadata=dict(acceleratorKeys=choices))]),
                '/quota/rates':dict(enabled=True,minimum_to_start=3,rates=state.rates)
            }[url.split('/api')[1]]
            return SimpleNamespace(status_code=200,content_type='application/json',body=json.dumps(raw).encode())
    monkeypatch.setattr(ro,'HttpTransport',Transport)
    monkeypatch.setattr(ro,'load_config',lambda:Config(Cloud()))
    monkeypatch.setattr(ro,'load_token',lambda cfg:state.tokens[cfg.cloud.token_env])
    monkeypatch.setattr(preview,'monotonic',lambda:state.clock)
    monkeypatch.setattr(preview,'_active',{})
    return state


def lookup(env, alias='RED'):
    body = dict(profile=env.ids[alias], revision=runtime.revision(), consent=True)
    data = directory.for_profile(body)
    assert 'synthetic-' not in json.dumps(data)
    return dict(profile=body['profile'], revision=body['revision'], run_id=data['run_id'],
                input_sha256=data['input_sha256'], action='preview',
                selection=dict(row=1,minutes=21,model='org/id:v2',accelerator=None))


def rejected(body):
    with pytest.raises(ValueError):
        directory.local_preview(body)


@pytest.mark.parametrize('change',['credential','delete','revision','expiry','revoke','newer','failed_refresh'])
def test_invalidated(env,change,monkeypatch):
    req=lookup(env)
    assert directory.local_preview(req)['estimated_credits']==['42','84']
    if change=='credential':
        key='UTT_CLOUD_CREDENTIAL_RED'
        original=env.tokens.pop(key)
        rejected(req)
        env.tokens[key]=original
    if change=='delete': accounts.change('delete',req['profile'])
    if change=='revision': monkeypatch.setattr(runtime,'_revision','different')
    if change=='expiry': env.clock+=preview.TTL
    if change=='revoke':
        copy=dict(req,action='revoke')
        del copy['selection']
        assert directory.local_preview(copy)=={'revoked':True}
    if change=='newer':
        env.rates['x']=5
        new=lookup(env)
        assert directory.local_preview(new)['estimated_credits']==['84','105']
    if change=='failed_refresh':
        env.switched=True
        with pytest.raises(ValueError): lookup(env)
    rejected(req)
    assert len(env.events)==(8 if change in ('failed_refresh','newer') else 4)


@pytest.mark.parametrize('patch',[dict(row=True),dict(row=2),dict(minutes=True),dict(minutes=0),
    dict(minutes=1.2),dict(minutes='3'),dict(model=''),dict(model='a b'),dict(accelerator='other'),
    dict(price=1),dict(minutes=10**15)])
def test_bad_selection(env,patch):
    req=lookup(env)
    req['selection'].update(patch)
    rejected(req)
    assert len(env.events)==4


def test_isolation(env):
    red=lookup(env)
    blue=lookup(env,'BLUE')
    rejected(dict(red,profile=blue['profile']))
    rejected(dict(red,input_sha256='x'))
    for req,values in [(red,['42','84']),(blue,['168','168'])]:
        result=directory.local_preview(req)
        assert result['estimated_credits']==values and result['can_apply'] is False
        assert result['charged'] is result['actual_hardware'] is result['cost_upper'] is None
    assert len(env.events)==8


def test_late_response(env):
    old=preview.start('id')
    new=preview.start('id')
    with pytest.raises(ValueError): preview.publish('id',old,b'old',{})
    preview.publish('id',new,b'current',{})


def test_unknown(env):
    env.rates={'x':0}
    req=lookup(env)
    assert directory.local_preview(req)['estimated_credits'] is None
    req['selection']['accelerator']='x'
    assert directory.local_preview(req)['estimated_credits']==['0','0']


def test_web(env,local_site):
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page()
        page.set_default_timeout(6000)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        section=page.locator('section.directory')
        page.locator('.connection').filter(has_text='RED').get_by_text('选为只读档案').click()
        expect(section.locator('select').first).to_have_value(env.ids['RED'])
        assert not env.events
        section.get_by_text('授权本次只读查询').click()
        quote=section.locator('.quote')
        quote.locator('input').first.fill('21')
        quote.locator('input').last.fill('org/id:v2')
        quote.get_by_text('核对配置',exact=True).click()
        expect(quote.locator('section')).to_contain_text('42–84')
        quote.locator('select').last.select_option('y')
        expect(quote.locator('section')).to_have_count(0)
        quote.get_by_text('核对配置',exact=True).click()
        expect(quote.locator('section')).to_contain_text('预计积分 84')
        assert len(env.events)==4
        env.rates['y']=9
        section.get_by_text('授权重新查询并重置选择').click()
        expect(section.get_by_role('alert')).to_contain_text('已作废')
        expect(quote.locator('input').last).to_have_value('')
        section.locator('select').first.select_option(env.ids['BLUE'])
        expect(quote).to_have_count(0)
        section.get_by_text('授权本次只读查询').click()
        expect(quote.locator('select').last.locator('option')).to_have_text(['Auto','other'])
        env.clock+=preview.TTL
        section.get_by_text('导出第 1 行目录快照').click()
        expect(quote).to_have_count(0)
        assert len(env.events)==12
        browser.close()

def test_lost_before_refresh(env):
    req=lookup(env)
    alias='UTT_CLOUD_CREDENTIAL_RED'
    token=env.tokens.pop(alias)
    with pytest.raises(KeyError):
        lookup(env)
    env.tokens[alias]=token
    rejected(req)
    assert len(env.events)==4


def test_rotated_before_transport(env,monkeypatch):
    tokens=iter(['first','second'])
    monkeypatch.setattr(ro,'load_token',lambda cfg:next(tokens))
    with pytest.raises(ValueError):
        lookup(env)
    assert not env.events


def test_price_evidence(env):
    env.rates={'x':2,'y':4}
    body=lookup(env)
    data=preview._active[body['profile']].data
    for value in [None,2]:
        row=dict(data['resources'][0],gpu_count=value)
        assert preview.quote(dict(data,resources=[row]),body['selection'])['estimated_credits'] is None
    assert preview.quote(dict(data,enabled=False),body['selection'])['estimated_credits'] is None
    for rate,expected in [('0.000000000001',['0.000000000021']*2),('0.0000000000011',None)]:
        selection=dict(body['selection'],accelerator='x')
        assert preview.quote(dict(data,rates={'x':rate}),selection)['estimated_credits']==expected

def test_draft_after_edit(env,local_site):
    from backend.cost_report import analyze
    env.rates={'x':0,'other':10}
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page()
        page.set_default_timeout(5000)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        panel=page.locator('section.directory')
        panel.locator('select').first.select_option(env.ids['RED'])
        panel.get_by_text('授权本次只读查询').click()
        q=panel.locator('.quote')
        minutes,model=q.locator('input').first,q.locator('input').last
        minutes.fill('15')
        model.fill('example/revision')
        save=q.get_by_role('button',name='保存试算草稿')
        check=q.get_by_role('button',name='核对配置',exact=True)
        notice=q.get_by_role('status')
        expect(save).to_have_count(0)
        q.locator('select').last.select_option('x')
        check.click()
        expect(q.locator('section')).to_contain_text('15 分钟')
        minutes.fill('28')
        expect(q.locator('section')).to_have_count(0)
        expect(notice).to_contain_text('请重新核对完整配置')
        with page.expect_download() as download:
            save.click()
        doc=json.loads(download.value.path().read_bytes())
        row,=doc['sessions']
        assert row['requested']=='28' and row['status']=='planned'
        assert row['selected']=='x' and row['snapshot']['rates']=={'x':'0'}
        assert 'used' not in row and 'model' not in row
        analyze(doc)
        expect(notice).to_contain_text('请重新核对完整配置')
        check.click()
        expect(q.locator('section')).to_contain_text('28 分钟')
        expect(notice).to_have_count(0)
        model.fill('another-model')
        expect(notice).to_contain_text('请重新核对完整配置')
        assert len(env.events)==4
        browser.close()
