"""Offline synthetic provider, shared selection and billing regression."""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from backend import app, compute_api, cloud_runtime
from backend.compute import Demand, Rejected, confirm_simulation, estimate, money
from backend.resource_preview import main, run, platforms
from test_entries import local_site
from playwright.sync_api import sync_playwright, expect

T=1800000000


def inputs(bundle=False, now=T):
    return {"platform":"bundle" if bundle else "per_card",
            "demand":{"cards":1,"minutes":20,"gpu":"","vcpu":4,"min_mib":16384},
            "budget":{"id":"demo","limit":"100","unit":"CNY" if bundle else "credit","expires":now+300},
            "selection":"small" if bundle else "A24-1"}


@pytest.mark.parametrize("bundle", [False,True])
def test_request_and_release(bundle):
    adapter,plan=run(inputs(bundle),T)
    expected={"package":"small","ttl_seconds":1200} if bundle else {
        "resource_type":"gpu","gpu_selection":"A24","gpu_count":1,"runtime_minutes":20}
    assert plan["request"]==expected
    assert plan["cost"]["upper"]==("2.80" if bundle else "7.80")
    assert plan["expires"]==plan["cost"]["valid_until"]==T+(60 if bundle else 90)
    assert not adapter.transport.active
    result=confirm_simulation(adapter,plan,T+1)
    assert result["released"] and result["actual"]["free_mib"] is None
    assert not result["charged"] and not result["inference"]
    assert result["operation"]!=result["instance"]
    assert adapter.transport.calls[2][1]==expected
    assert [m for m,_ in adapter.transport.calls]==(
        ["list","list","reserve","poll","release"] if bundle else
        ["GET /catalog","GET /catalog","POST /allocate","release"])
    assert not adapter.transport.active


@pytest.mark.parametrize("field,value",[
    ("vcpu",True),("cards",0),("cards",1.0),("gpu","unavailable"),("min_mib",None),
    ("vcpu",9),("minutes",121),("minutes",-1),("min_mib",24577),("ram",1)])
def test_no_downgrade(field,value):
    data=inputs()
    data["demand"][field]=value
    with pytest.raises(Rejected):
        run(data,T)


def test_per_card():
    data=inputs(True)
    data["selection"]="dual"
    data["demand"].update(cards=2,min_mib=49152)
    with pytest.raises(Rejected):
        run(data,T)
    data["demand"]["min_mib"]=24576
    _,plan=run(data,T)
    assert plan["cost"]["factor"]==1 and plan["cost"]["upper"]=="4.50"
    assert platforms()["bundle"]["fields"]["cards"]=="filter"


@pytest.mark.parametrize("key",["A80-1","missing","pending"])
def test_unavailable(key):
    data=inputs(key=="pending")
    data["selection"]=key
    with pytest.raises(Rejected):
        run(data,T)


@pytest.mark.parametrize("value",[False,None,1.1,"1e4","NaN","Infinity","-1","0.0000001"," 0",""])
def test_money(value):
    with pytest.raises(Rejected):
        money(value)


@pytest.mark.parametrize("key,value",[("limit","7.799999"),("expires",T),("unit","CNY"),("id",""),("limit",None)])
def test_budget(key,value):
    data=inputs()
    data["budget"][key]=value
    with pytest.raises(Rejected):
        run(data,T)


@pytest.mark.parametrize("field,value",[("rate",None),("period",0),("at",T+1),("expires",T),
    ("startup",False),("basis","unknown"),("release",-1),("minimum",2.5),("storage","NaN"),
    ("bounded","true"),("balance","1.00"),("unknown_fee",1)])
def test_fail_closed(field,value):
    data=inputs()
    a,p=run(data,T)
    rows,_,_=a.inventory(T)
    with pytest.raises(Rejected):
        estimate(Demand.read(data["demand"]),rows[0],{**p["terms"],field:value},data["budget"],T)


@pytest.mark.parametrize("minutes,periods",[(1,2),(27,2),(28,3),(42,3),(43,4)])
def test_rounding(minutes,periods):
    d=inputs(True)
    d["demand"]["minutes"]=minutes
    _,p=run(d,T)
    assert p["cost"]["periods"]==periods


@pytest.mark.parametrize("change",["stock","price","currency","subject","permission","missing","expired",
                                   "session","business","version","limits"])
def test_recheck_no_reserve(change):
    a,p=run(inputs(True),T)
    raw=a.transport.source
    d=raw["data"]
    row=d["packages"][0]
    if change=="stock": row["stock"]=0
    if change=="price": row["price"]="1.26"
    if change=="currency": d["wallet"]["unit"]="USD"
    if change=="subject": d["tenant"]="other"
    if change=="permission": row["grant"]=False
    if change=="missing": row["gib"]=None
    if change=="session": a.transport.session=None
    if change=="business": raw["status"]["code"]="DENIED"
    if change=="version": d["version"]="next"
    if change=="limits": d["max_seconds"]=180
    with pytest.raises(ValueError):
        confirm_simulation(a,p,T+(60 if change=="expired" else 1))
    assert all(method=="list" for method,_ in a.transport.calls)


@pytest.mark.parametrize("bundle", [False,True])
@pytest.mark.parametrize("owned", [False,True])
def test_actual_hardware_and_ownership(bundle,owned,monkeypatch):
    a,p=run(inputs(bundle),T)
    send=a.transport.send
    def altered(method,*args):
        result=send(method,*args)
        if method=="poll":
            result["data"]["created_here"]=owned
            result["data"]["spec"]["gib"]=8
        if method=="POST /allocate":
            result["new"]=owned
            result["hardware"]["cores"]=1
        return result
    monkeypatch.setattr(a.transport,"send",altered)
    with pytest.raises(Rejected):
        confirm_simulation(a,p,T+1)
    assert a.transport.active is (not owned)
    assert sum(m=="release" for m,_ in a.transport.calls)==int(owned)


@pytest.fixture
def web():
    base="http://127.0.0.1"
    with TestClient(app.app,base_url=base,client=("127.0.0.1",4201),headers={"origin":base}) as c:
        yield c


URL="/api/compute-simulation"


@pytest.mark.parametrize("bundle",[True,False])
def test_web_cli(web,bundle,capsys):
    data=inputs(bundle,int(time.time()))
    response=web.post(URL,json=data)
    assert response.status_code==200
    plan=response.json()
    assert main([json.dumps(data),"--simulate"])==0
    out=json.loads(capsys.readouterr().out)
    for k in ("platform","subject","offer","budget","request","demand"):
        assert plan[k]==out["preview"][k]
    assert plan["cost"]["upper"]==out["preview"]["cost"]["upper"]
    assert web.post(URL,json={"ticket":plan["ticket"]}).json()["actual"]==out["receipt"]["actual"]
    assert web.post(URL,json={"ticket":plan["ticket"]}).status_code==409
    data["budget"]["limit"]="0"
    assert main([json.dumps(data)])==2 and web.post(URL,json=data).status_code==409


def test_unknowns(web):
    for payload in ({"ticket":"unknown"}, {**inputs(),"token":"x"}, {**inputs(),"platform":"live"}):
        assert web.post(URL,json=payload).status_code==409
    assert web.post(URL,content='{"ticket":1,"ticket":2}',headers={"content-type":"application/json"}).status_code==409
    assert web.post(URL,json={},headers={"origin":"https://example.invalid"}).status_code==403


def test_revoked_quote(web,monkeypatch):
    plan=web.post(URL,json=inputs(now=int(time.time()))).json()
    monkeypatch.setattr(cloud_runtime,"_revision","changed")
    assert web.post(URL,json={"ticket":plan["ticket"]}).status_code==409


def test_once():
    p=compute_api.handle(inputs(),T)
    def submit(_):
        try:
            return compute_api.handle({"ticket":p["ticket"]},T+1)["released"]
        except Rejected:
            return False
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(submit,range(8)))==1


@pytest.mark.parametrize("bundle", [True,False])
def test_browser(local_site,bundle):
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            tab=browser.new_page(viewport={"width":1360,"height":940})
            tab.set_default_timeout(5000)
            errors=[]
            tab.on("pageerror",lambda err:errors.append(str(err)))
            from legacy_check import mount_legacy
            mount_legacy(tab, local_site, "manager")
            drawer=tab.get_by_test_id("legacy-token-panel")
            if drawer.count()==1 and drawer.get_attribute("open") is None:
                drawer.locator("> summary").click()
            card=tab.get_by_role("region",name="算力选择与报价")
            card.get_by_label("模拟平台").select_option("bundle" if bundle else "per_card")
            card.get_by_label("每卡最低显存").fill("48")
            card.get_by_text("筛选规格").click()
            chosen=card.locator("button.offer:enabled")
            expect(chosen).to_have_count(1)
            chosen.click()
            budget=card.get_by_label("单次预算上限")
            budget.fill("0.01")
            card.get_by_text("计算费用上限").click()
            expect(card.get_by_role("alert")).to_contain_text("超出预算")
            budget.fill("100")
            card.get_by_text("计算费用上限").click()
            expect(card.locator("article")).to_contain_text("6.10" if bundle else "14.40")
            card.get_by_text("查看模拟申请字段").click()
            expect(card.locator("pre")).to_contain_text("ttl_seconds" if bundle else "gpu_selection")
            card.get_by_text("确认模拟分配并释放").click()
            expect(card.get_by_role("status")).to_contain_text("已核对并释放")
            card.get_by_label("GPU 卡数").fill("2")
            expect(card.locator("article")).to_have_count(0)
            card.get_by_text("筛选规格").click()
            expect(card.get_by_role("status")).to_contain_text("没有匹配规格")
            assert not errors
        finally:
            browser.close()


def test_existing_option_contract():
    from types import SimpleNamespace
    from backend import aup_service
    client=aup_service._aup()["pipeline"].AupCloudClient
    settings=SimpleNamespace(resource_type="gpu",gpu_selection="A24",gpu_count=1,runtime_minutes=20)
    actual=client._options(None,SimpleNamespace(cloud=settings))
    assert run(inputs(),T)[1]["request"]==actual


@pytest.mark.parametrize("bundle",[True,False])
def test_budget_exact_and_stale(bundle):
    data=inputs(bundle)
    data["budget"].update(limit="2.800000" if bundle else "7.80",expires=T+2)
    a,p=run(data,T)
    assert p["expires"]==T+2
    with pytest.raises(Rejected):
        confirm_simulation(a,p,T+2)
    assert not a.transport.created


@pytest.mark.parametrize("bundle",[True,False])
def test_arbitrary_catalog(bundle):
    from backend.compute import preview
    data=inputs(bundle)
    adapter,_=run(data,T)
    if bundle:
        adapter.transport.source["data"]["packages"][0].update(sku="alt-2",chip="Beta",vcpu=23,gib=39)
        key="alt-2"
    else:
        d=adapter.transport.source
        d["rates"]={"Beta":"0.32"}
        d["resources"][0].update(gpu="Beta",cores=23,mib=39936)
        key="Beta-1"
    p=preview(adapter,Demand.read(dict(data["demand"],gpu="Beta",vcpu=23)),key,data["budget"],T)
    assert confirm_simulation(adapter,p,T+1)["actual"]["per_card_mib"]==39936
    assert "Beta" not in p["request"].values() if bundle else p["request"]["gpu_selection"]=="Beta"


@pytest.mark.parametrize("bundle",[True,False])
def test_session_not_exported_or_reused(bundle):
    a,p=run(inputs(bundle),T)
    receipt=confirm_simulation(a,p,T)
    assert a.credential not in json.dumps([p,receipt,a.transport.calls])
    with pytest.raises(Rejected):
        confirm_simulation(a,p,T)


def test_invalid_return_and_release(monkeypatch):
    a,p=run(inputs(True),T)
    monkeypatch.setattr(a,"release",lambda result:False)
    with pytest.raises(Rejected,match="释放未确认"):
        confirm_simulation(a,p,T)


def test_bad_operation_id(monkeypatch):
    a,p=run(inputs(True),T)
    send=a.transport.send
    def alter(method,*args):
        response=send(method,*args)
        if method=="poll":
            response["data"]["operation"]="different"
        return response
    monkeypatch.setattr(a.transport,"send",alter)
    with pytest.raises(Rejected,match="关联异常"):
        confirm_simulation(a,p,T)
    assert not any(m=="release" for m,_ in a.transport.calls)


@pytest.mark.parametrize("bundle",[False,True])
def test_unknown_extra_cost(bundle):
    a,p=run(inputs(bundle),T)
    d=a.transport.source
    terms=d["data"]["billing"] if bundle else d
    terms["extra_charge"]="5"
    with pytest.raises(Rejected):
        confirm_simulation(a,p,T)
    assert a.transport.created is None
