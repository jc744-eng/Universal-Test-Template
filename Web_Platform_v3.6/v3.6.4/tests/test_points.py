"""AUP point records. All site and price values are artificial."""
import json
import pytest
from playwright.sync_api import sync_playwright,expect
from test_entries import local_site
from test_managed import SITE,CARD,QUOTE,make_site
from backend import point_ledger as pl,portal,attended as a,app as web
from backend.config import TEMPLATE_DIR
from backend.deploy_spec import Denied


@pytest.fixture
def isolated(monkeypatch,tmp_path):
    monkeypatch.setattr(pl,"database",lambda:tmp_path/"bill.sqlite3")
    return pl.bucket(SITE,"first")


@pytest.mark.parametrize("bad",[None,True,False,-1,0.1,10**10,"3"])
def test_not_amount(isolated,bad):
    with pytest.raises(Denied):
        pl.ledger(isolated,create=("task","manual",CARD,dict(QUOTE,balance=bad)))


@pytest.mark.parametrize("after,net",[(0,100),(100,0),(96,4),(104,-4)])
def test_diff(isolated,after,net):
    record=("task","managed",CARD,QUOTE)
    assert pl.ledger(isolated,create=record)[0]["net"] is None
    with pytest.raises(Denied):pl.ledger(isolated,create=record)
    with pytest.raises(Denied):pl.ledger(isolated,declare=("task",10))
    row=pl.ledger(isolated,close=("task",after))[0]
    assert row["net"]==net and row["declared"] is None
    with pytest.raises(Denied):pl.ledger(isolated,close=("task",40))
    assert pl.ledger(isolated,declare=("task",0))[0]["declared"]==0
    with pytest.raises(Denied):pl.ledger(isolated,declare=("task",1))
    for scope in [pl.bucket(SITE,"second"),pl.bucket(SITE+".other","first")]:
        assert pl.ledger(scope)==[]
        with pytest.raises(Denied):pl.ledger(scope,declare=("task",9))


@pytest.mark.parametrize("response",[(("first",72),("second",72)),(("first",79),("first",77))])
def test_refuse_changed(isolated,monkeypatch,response):
    pl.ledger(isolated,create=("task","managed",CARD,QUOTE))
    w=a.Window(SITE)
    results=iter(response)
    monkeypatch.setattr(pl,"observe",lambda *_:next(results))
    with pytest.raises(Denied):
        pl.handle(w,"checkout",dict(id="task"))
    assert pl.ledger(isolated)[0]["closing"] is None


def test_cannot_launch_from_comparison():
    txt="Est. cost: 70 · Remaining: -30 Quota: 40"
    assert portal.quote_text(txt,20,portal.PREVIEW)==dict(minutes=20,cost=70,balance=40)
    with pytest.raises(Denied):portal.quote_text(txt,20,80)


@pytest.mark.parametrize("warning",[False,True])
def test_points_ui(local_site,monkeypatch,isolated,warning):
    events=dict(opened=False,start=0,stop=0,running=False,warning=warning)
    monkeypatch.setattr(a,"launch",make_site(events))
    monkeypatch.setattr(web.app.state,"personal_desktop",True,raising=False)
    with sync_playwright() as pw:
        b=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        page=b.new_page(viewport={"width":1350,"height":1600},service_workers="block")
        page.on("dialog",lambda d:d.accept("17") if d.type=="prompt" else d.accept())
        page.set_default_timeout(13000)
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.route("**/*",lambda r:r.continue_() if r.request.url.startswith((local_site+"/","blob:")) else r.abort())
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "deploy")
        view=page.get_by_test_id("deployment")
        btn=lambda s:view.get_by_role("button",name=s,exact=True)
        # R16 defaults directly to the ordinary-user AUP portal view (no extra tab click needed)
        expect(view.get_by_label("AUP 站点")).to_be_visible()
        view.get_by_label("AUP 站点").fill(SITE)
        btn("打开官网登录窗口").click()
        box=view.get_by_test_id("points")
        btn("刷新余额与账本").click()
        expect(box.locator(".balance")).to_contain_text("100")
        btn("读取 AUP 显存并筛选").click()
        card=view.get_by_label("运行配置")
        card.select_option("0")
        view.get_by_label("整场时长").fill("20")
        btn("查询所选配置价格").click()
        prices=box.get_by_role("table",name="官网报价对比").locator("tbody tr")
        expect(prices).to_have_count(1)
        expect(prices.first).to_contain_text("80")
        btn("刷新余额与账本").click()
        card.select_option("1")
        btn("查询所选配置价格").click()
        expect(prices).to_have_count(2)
        expect(prices.first).to_contain_text("90")
        expect(prices.first).to_contain_text("4.5")
        expect(prices.first.locator("td").nth(5)).to_have_text("10")
        if warning:
            expect(prices.first).to_contain_text("繁忙，可手动申请")
        assert a._current.window.managed.offer is None
        btn("手动开机前记账").click()
        expect(btn("停机后核对余额")).to_be_visible()
        events["balance"]=83
        btn("停机后核对余额").click()
        expect(box).to_contain_text("净减 17 积分")
        btn("录入账单实扣").click()
        expect(box).to_contain_text("合计 17 积分")
        box.screenshot(path=str(TEMPLATE_DIR/"evidence"/("points-busy.png" if warning else "points.png")))
        with page.expect_download() as dl:
            btn("导出积分记录").click()
        bill=json.loads(dl.value.path().read_bytes())
        assert len(bill["rows"])==1
        row=bill["rows"][0]
        assert row["estimate"]==90 and row["declared"]==17 and row["net"]==17
        assert "scope" not in row and "ordinary" not in str(bill)
        assert not errors and events["start"]==events["stop"]==0
        btn("关闭专用窗口").click()
        expect(btn("打开官网登录窗口")).to_be_visible()
        b.close()

@pytest.mark.parametrize("when",["click","before_commit","expiry","closing"])
def test_ledger_failure(monkeypatch,tmp_path,isolated,when):
    import sqlite3,time
    from types import SimpleNamespace as NS
    from backend import managed
    from test_managed import OWNER,SETTINGS,policy
    path=tmp_path/"pending.json"
    monkeypatch.setattr(managed,"marker",lambda:path)
    monkeypatch.setattr(portal,"policy",policy())
    monkeypatch.setattr(portal,"identify",lambda *_:OWNER)
    monkeypatch.setattr(portal,"read_quote",lambda *_:QUOTE)
    monkeypatch.setattr(portal,"stopped",lambda *_:(OWNER,0))
    scope=pl.bucket(SITE,OWNER)
    now=[0]
    monkeypatch.setattr(managed,"time",NS(monotonic=lambda:now[0],time=time.time))
    clicks=[]
    blocker=sqlite3.connect(pl.database())
    class Page:
        def locator(self,*a):return self
        def get_by_role(self,*a,**kw):return self
        def click(self,**kw):
            clicks.append(1)
            if when=="click":blocker.execute("BEGIN IMMEDIATE")
        def is_closed(self):return True
    page=Page()
    w=a.Window(SITE)
    w.context=NS(pages=[page])
    w.catalog=({},page,0,SITE)
    monkeypatch.setattr(w,"inventory",lambda:dict(cards=[CARD],ttl=200))
    m=w.managed
    m.offer=(page,OWNER,QUOTE,CARD,SETTINGS,60,"offer")
    original=pl.record
    def delayed(manager):
        if when=="before_commit":blocker.execute("BEGIN IMMEDIATE")
        original(manager)
        if when=="expiry":now[0]=80
    monkeypatch.setattr(pl,"record",delayed)
    try:
        try:m.launch(dict(authorize=True,settings=SETTINGS,ticket="offer"))
        except Denied:pass
        blocker.rollback()
        if when in ("expiry","before_commit"):
            assert not clicks and not m.attempt and not path.exists() and not pl.ledger(scope)
            return
        assert clicks==[1] and pl.ledger(scope)[0]["opening"]==100
        m.state="stopping"
        m.stop_page=page
        m.started="2024-01-01T00:00:00Z"
        m.verify_until=90
        monkeypatch.setattr(portal,"stopped",lambda *_:(OWNER,1))
        monkeypatch.setattr(pl,"observe",lambda *_:(OWNER,79))
        if when=="closing":blocker.execute("BEGIN IMMEDIATE")
        m.tick()
        blocker.rollback()
        assert m.state=="stopped" and not path.exists()
        archived=json.loads((tmp_path/("aup-"+m.number+".json")).read_bytes())
        assert archived["balance"]==100 and archived["estimate"]==80
        assert pl.ledger(scope)[0]["net"]==(None if when=="closing" else 21)
    finally:
        blocker.close()
