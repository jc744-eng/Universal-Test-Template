"""Offline site contract and one-use lifecycle. All browser traffic is intercepted."""
import time
from datetime import datetime,timezone
import pytest
from backend import portal,managed,attended as a
from backend.deploy_spec import Denied
from test_entries import local_site
from test_attended import PROJECT, CHOICE, web, requests, sync_playwright, expect, json

SITE="https://gpu-lab.invalid"
CARD=dict(resource="lab",accelerator="a",name="Compact",capacity=8*2**30,label="8 GiB")
OWNER=portal.fingerprint("ordinary")
QUOTE=dict(minutes=20,cost=80,balance=100,budget=90,gpu="Compact",blocked=False)
SETTINGS=dict(project=PROJECT,choice=dict(CHOICE,vram_gib="8"),origin="")

def policy():
    return dict(site=SITE,account_sha256=OWNER,rate=4,expires=int(time.time())+3600,hard_total=True,
                enforced_minutes=True,exclusive_default=True,evidence="simulated agreement",status="RUNNING",
                stop_button="Stop My Server",resource="lab",accelerator="a")


@pytest.mark.parametrize("field,value",[("hard_total",False),("enforced_minutes",False),("exclusive_default",False),
    ("account_sha256","a"*64),("expires",1),("rate",True),("rate",5),("accelerator","bad"),("site",SITE+".other"),
    ("resource","other"),("stop_button","Launch Server")])
def test_no_permission(monkeypatch,field,value):
    monkeypatch.setattr(portal,"policy",dict(policy(),**{field:value}))
    assert not portal.coverage(SITE,CARD,QUOTE,OWNER)


@pytest.mark.parametrize("txt,budget",[
    ("Est. cost: 80 · Remaining: 20 Quota: 100",79),
    ("Est. cost: 80 · Remaining: 30 Quota: 100",90),
    ("Est. cost: -80 · Remaining: 20 Quota: 100",90),
    ("Est. cost: 80 · Remaining: 20 Quota: 100.5",90),
    ("Est. cost: 80 · Remaining: 20 Quota: 100",True)])
def test_quote_refused(txt,budget):
    with pytest.raises(Denied):
        portal.quote_text(txt,20,budget)


@pytest.mark.parametrize("bad",[None,"9","32","NaN"])
def test_no_larger_cap(bad):
    choice=dict(CHOICE)
    if bad: choice["vram_gib"]=bad
    with pytest.raises(Denied):
        managed.validate(dict(SETTINGS,choice=choice),CARD,20)


@pytest.mark.parametrize("case",["other","wrong_count","multiple","old","wrong_gpu","finished","naive"])
def test_no_unrelated_shutdown(monkeypatch,case):
    owner=OWNER
    count=6
    t=datetime.now(timezone.utc).isoformat()
    active=[(t,"a","RUNNING")]
    if case=="other":owner="another"
    if case=="wrong_count":count=7
    if case=="multiple":active*=2
    if case=="old":active=[("2020-01-01T00:00:00Z","a","RUNNING")]
    if case=="wrong_gpu":active=[(t,"b","RUNNING")]
    if case=="finished":active=[(t,"a","COMPLETED")]
    if case=="naive":active=[(t[:19],"a","RUNNING")]
    win=a.Window(SITE)
    win.context=None
    m=win.managed
    m.attempt=True
    m.state="working"
    m.owner,m.before,m.since,m.status,m.started,m.card=OWNER,5,time.time(),"RUNNING",t,CARD
    m.end=time.monotonic()-1
    monkeypatch.setattr(managed,"snapshot",lambda *_:(owner,count,active))
    m.tick()
    assert m.state=="uncertain" and not m.stop_sent


def make_site(events):
    def mock(pw):
        browser=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        original=browser.new_context
        def new(**kwargs):
            context=original(**kwargs)
            def handle(route):
                req=route.request
                if not req.url.startswith(SITE+"/hub/") or req.method!="GET":
                    return route.abort()
                name=req.url.split("/")[-1]
                nav='<nav><ul><li>ordinary <button>Change Password</button><button>Logout</button></li></ul></nav>'
                if name=="home" and not events["opened"]:
                    events["opened"]=True
                    html=nav+"""<script>history.replaceState({},'', '/hub/spawn?resource=lab')
                    fetch('/hub/api/resources');fetch('/hub/api/accelerators')</script>
                    <input id="lab" type="radio" checked>
                    <aside>
                    <div class="sidebar-gpu-card selected"><input type="radio" checked class="sidebar-gpu-radio">
                    <div class="sidebar-gpu-name">Compact</div>
                    <div class="sidebar-gpu-desc">Example | 8GiB HBM3</div></div>
                    <div class="sidebar-gpu-card"><input type="radio" class="sidebar-gpu-radio">
                    <div class="sidebar-gpu-name">Large</div>
                    <div class="sidebar-gpu-desc">Example | 64GiB HBM3</div></div>
                    <select id="gpu-count" disabled><option value="1">1 GPU</option></select>
                    <input class="sidebar-runtime-input" type="number" min="10" max="60" step="5" value="15">
                    <p>Est. cost: <strong>80</strong> · Remaining: 20</p>
                    <button onclick="fetch('/hub/begin').then(openLab)">Launch Server</button>
                    <p>Quota: 100</p>
                    <code>SITE/hub/spawn?resource=lab&amp;accelerator=a&amp;gpu_count=1</code></aside><script>
                const cards=Array.from(document.querySelectorAll('.sidebar-gpu-card'))
                cards.forEach((c,i)=>c.onclick=()=>{
                  cards.forEach(x=>{x.classList.toggle('selected',x===c);x.querySelector('input').checked=x===c})
                  document.querySelector('code').textContent='SITE/hub/spawn?resource=lab&accelerator='+(i?'b':'a')+'&gpu_count=1'
                  document.querySelector('aside p').textContent=i?'Est. cost: 90 · Remaining: 10':'Est. cost: 80 · Remaining: 20'
                })
                function openLab() {
                  history.replaceState({},'', '/user/ordinary/lab/tree/personal/FOLDER')
                  document.body.innerHTML='<div class="jp-BreadCrumbs"><span data-path="/">home</span><span data-path="personal/FOLDER">FOLDER</span></div><div style="height:70px" class="jp-DirListing"></div><button>Upload Files</button><input type="file" hidden>'
                  const f=document.querySelector('input')
                  document.querySelector('button').onclick=()=>f.click()
                  f.onchange=async()=>{
                    const book=JSON.parse(await f.files[0].text())
                    const project=JSON.parse(atob(book.metadata.utt_project))
                    if(project.function!=='triple') return
                    const key=book.cells[1].source[1].match(/'job': '([a-f0-9]+)'/)[1]
                    const btn=document.createElement('button')
                    document.querySelector('.jp-DirListing').appendChild(btn)
                    btn.textContent=f.files[0].name
                    btn.ondblclick=()=>{
                      history.replaceState({},'',location.pathname+'/'+f.files[0].name)
                      document.body.innerHTML='<div class="jp-Notebook"><pre class="jp-OutputArea-output"></pre><div class="jp-Stdin">RUN3<input></div></div>'
                      const out=document.querySelector('pre'),input=document.querySelector('input')
                      const signal=s=>out.textContent+='UTT6 '+key+' '+s+'\\n'
                      signal('ready '+'e'.repeat(40)+' mit 34567 8589934592 8000000000 2000000000')
                      input.onkeydown=e=>{
                        if(e.key==='Enter' && input.value==='RUN3'){
                          signal('running')
                          signal('row 1 3 3 3 4');signal('row 2 4 4 4 4');signal('row 3 2 3 3 4');signal('completed')
                        }
                      }
                    }
                  }
                }

                    </script>"""
                    if events.get("warning"):
                        html="<div>Cluster at capacity</div>"+html
                    html=html.replace("SITE",SITE).replace("FOLDER",a._current.window.folder)
                    return route.fulfill(content_type="text/html; charset=utf-8",body="<html><body>"+html+"</body></html>")
                if name=="home":
                    status='<button onclick="fetch(\'/hub/end\')">Stop My Server</button>' if events["running"] else "<span>Stopped</span>"
                    quota='<span class="lb-quota-inline"> · Quota: '+str(events.get("balance",72 if events["stop"] else 100))+" min remaining</span>"
                    return route.fulfill(content_type="text/html; charset=utf-8",body=nav+status+quota+"<script>fetch('/hub/api/resources')</script>"+
                           '<button onclick="fetch(\'/hub/api/stats/me\')">Usage</button>')
                if name=="begin":
                    events["start"]+=1
                    events["running"]=True
                    events["start_time"]=datetime.now(timezone.utc).isoformat()
                    return route.fulfill(body="OK")
                if name=="end":
                    events["stop"]+=1
                    events["running"]=False
                    return route.fulfill(body="OK")
                if name=="me":
                    rows=([dict(start_time=events["start_time"],accelerator_type="a",status="RUNNING")]
                        if events["running"] else [])
                    if events["stop"]:
                        rows.append(dict(start_time=events["start_time"],accelerator_type="a",status="COMPLETED",
                                         end_time=datetime.now(timezone.utc).isoformat()))
                    rows.append(dict(start_time="2020-02-01T01:00:00Z",end_time="2020-02-01T01:12:00Z",
                                     accelerator_type="old",status="COMPLETED"))
                    return route.fulfill(json=dict(username="ordinary",total_sessions=5+events["start"],recent_sessions=rows))
                if name=="resources":
                    return route.fulfill(json=dict(acceleratorKeys=["a","b","global"],resources=[
                        dict(key="lab",metadata=dict(accelerator="GPU",resourceType="notebook",acceleratorKeys=["a","b"]),
                             requirements={"vendor/gpu":"1"})]))
                if name=="accelerators":
                    return route.fulfill(json={"accelerators":{"a":{"name":"Compact","description":"Example | 8GiB HBM3"},
                                           "b":{"name":"Large","description":"Example | 64GiB HBM3"},
                                           "global":{"description":"Other | 256GB"}}})
                route.abort()
            context.route("**/*",handle)
            return context
        browser.new_context=new
        return browser
    return mock


def test_wrong_card_same_size(monkeypatch):
    class Node:
        url=SITE+"/hub/spawn"
        def __init__(self,selector=""):
            self.selector=selector
        def locator(self,selector):return Node(selector)
        def count(self):return 1
        def input_value(self):return "1" if self.selector=="#gpu-count" else "20"
        def inner_text(self):
            return {".sidebar-gpu-name":"Alternative",".sidebar-gpu-desc":"board | 8 GiB"}.get(
                self.selector,"Est. cost: 80 · Remaining: 20 Quota: 100")
    monkeypatch.setattr(portal,"share",lambda *_:dict(resource=["lab"],accelerator=["a"],gpu_count=["1"]))
    with pytest.raises(Denied):portal.read_quote(Node(),SITE,CARD,20,90)


def test_lifecycle(local_site,monkeypatch,tmp_path):
    from backend.config import TEMPLATE_DIR
    from backend import point_ledger
    monkeypatch.setattr(point_ledger,"database",lambda:tmp_path/"points.sqlite3")
    scope=point_ledger.bucket(SITE,OWNER)
    point_ledger.ledger(scope,create=("prior","manual",CARD,dict(QUOTE,balance=121)))
    point_ledger.ledger(scope,close=("prior",100))
    point_ledger.ledger(scope,declare=("prior",21))
    events=dict(opened=False,start=0,stop=0,running=False)
    monkeypatch.setattr(a,"launch",make_site(events))
    monkeypatch.setattr(managed,"marker",lambda:tmp_path/"pending.json")
    monkeypatch.setattr(portal,"policy",None)
    monkeypatch.setattr(web.app.state,"personal_desktop",True,raising=False)
    with sync_playwright() as pw:
        b=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        page=b.new_page(viewport={"width":1300,"height":2300},service_workers="block")
        page.on("dialog",lambda d:d.accept())
        page.set_default_timeout(10000)
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.route("**/*",lambda r:r.continue_() if r.request.url.startswith((local_site+"/","blob:")) else r.abort())
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "deploy")
        view=page.get_by_test_id("deployment")
        def btn(label):return view.get_by_role("button",name=label,exact=True)
        # R16 defaults to own portal mode; expand legacy fallback drawer for managed single-function upload flow
        view.get_by_test_id("legacy-cloud-modes").locator("> summary").click()
        view.get_by_label("AUP 站点").fill(SITE)
        btn("打开官网登录窗口").click()
        expect(btn("关闭专用窗口")).to_be_visible()
        page.wait_for_timeout(650)
        btn("读取 AUP 显存并筛选").click()
        expect(view.locator(".inventory")).to_contain_text("64 GiB")
        card=view.get_by_label("运行配置")
        card.select_option("0")
        expect(view.locator(".inventory")).to_contain_text("筛选预算 8.00 GiB")
        view.get_by_label("项目源文件").set_input_files(dict(name="maths.py",mimeType="text/plain",buffer=PROJECT["files"]["maths.py"].encode()))
        view.get_by_label("被测函数").fill("triple")
        view.get_by_label("行为与边界条件").fill(PROJECT["requirements"])
        view.get_by_label("Hugging Face 模型 ID").fill(CHOICE["repo"])
        view.get_by_label("我有权发送",exact=False).check()
        btn("开机前检查项目").click()
        view.get_by_label("整场时长").fill("20")
        view.get_by_label("积分上限").fill("90")
        btn("读取官网报价").click()
        section=view.get_by_test_id("lifecycle")
        expect(section).to_contain_text("自动开机未开放")
        assert not events["start"]
        monkeypatch.setattr(portal,"policy",policy())
        btn("读取官网报价").click()
        start=btn("确认开机并在结束后自动停机")
        expect(start).to_be_disabled()
        card.select_option("1")
        expect(start).to_have_count(0)
        expect(view.locator(".inventory")).to_contain_text("筛选预算 64.00 GiB")
        card.select_option("0")
        btn("开机前检查项目").click()
        btn("读取官网报价").click()
        view.get_by_label("我已核实本人独占账号",exact=False).check()
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/managed-quote.png"))
        start.click()
        try:
            expect(section).to_contain_text("本人工作区已就绪",timeout=15000)
            assert events["start"]==1 and managed.marker().exists()
            key=a._current.key
            def request(action,**kw):
                return requests.post(local_site+"/api/deploy/attended",json=dict(consent=True,key=key,action=action,**kw),
                                     headers={"Origin":local_site},timeout=10)
            assert request("start",settings=SETTINGS,ticket="wrong",authorize=True).status_code==409
            assert request("close").status_code==409
            assert request("send",settings=SETTINGS).status_code==409  # dtype changed
            btn("发送项目到本人 AUP").click()
            view.get_by_label("已核对本人实例").check(timeout=17000)
            btn("确认下载并运行三实践").click()
            expect(section).to_contain_text("官网已两次确认停止",timeout=22000)
            expect(view.locator(".receipt tbody tr")).to_have_count(3)
            expect(view.get_by_test_id("points")).to_contain_text("净减 28 积分")
            expect(view.get_by_test_id("points").locator(".balance")).to_contain_text("72")
            assert a._current.window.managed.points["declared"] is None
            expect(view.get_by_test_id("points")).to_contain_text("合计 21 积分")
            with page.expect_download() as dl:
                btn("导出积分记录").click()
            assert json.loads(dl.value.path().read_bytes())["rows"]==point_ledger.ledger(scope)
            expect(view.get_by_test_id("points")).to_contain_text("合计 21 积分")
            assert events["start"]==events["stop"]==1 and not events["running"]
            assert not managed.marker().exists() and not errors
            view.screenshot(path=str(TEMPLATE_DIR/"evidence/managed-result.png"))
            assert request("cancel").status_code==409
            btn("关闭专用窗口").click()
            expect(btn("打开官网登录窗口")).to_be_visible()
        finally:
            if a._current and not a._current.closed.is_set():
                print("phase",a._current.window.managed.state,events,errors)
                print(view.locator(".danger").all_inner_texts())
            b.close()

@pytest.mark.parametrize("scenario",["expired","active","other","changed","current","rollback"])
def test_reconcile(monkeypatch,tmp_path,scenario):
    p=tmp_path/"pending.json"
    monkeypatch.setattr(managed,"marker",lambda:p)
    win=a.Window(SITE)
    win.context=None
    data=dict(id="f"*24,minutes=20,submitted=int(time.time())-(0 if scenario=="current" else 1500),
              owner=OWNER,before=8,site_hash=portal.fingerprint(SITE))
    managed.persist(p,data)
    calls=[]
    def check(*_):
        calls.append(1)
        if scenario=="active":raise Denied("running")
        if scenario=="rollback":return OWNER,10-len(calls)
        return ("other" if scenario=="other" else OWNER,10 if scenario=="changed" else 9)
    monkeypatch.setattr(portal,"stopped",check)
    if scenario=="expired":
        assert managed.reconcile(win)["checked"] and len(calls)==2 and not p.exists()
    else:
        with pytest.raises(Denied):managed.reconcile(win)
        assert p.exists()


@pytest.mark.parametrize("reason",["cancel","failed","rejected","deadline","cancelled"])
def test_cleanup_triggers(monkeypatch,reason):
    win=a.Window(SITE)
    win.sent=True
    m=win.managed
    m.attempt=True
    m.state="working"
    m.end=time.monotonic()+(-1 if reason=="deadline" else 100)
    m.cancel=reason=="cancel"
    called=[]
    def finish():
        called.append(1)
        m.state="stopped"
    monkeypatch.setattr(m,"finish",finish)
    monkeypatch.setattr(m,"check_lab",lambda:None)
    monkeypatch.setattr(win,"output",lambda:(None,dict(state=reason)))
    m.tick()
    m.next_poll=0
    m.tick()
    assert called==[1]


@pytest.mark.parametrize("reason",["changed","expired","ticket","settings","pending","existing","full","switched"])
def test_launch_refused(monkeypatch,tmp_path,reason):
    from types import SimpleNamespace
    win=a.Window(SITE)
    p=tmp_path/"pending.json"
    monkeypatch.setattr(managed,"marker",lambda:p)
    if reason=="pending":managed.persist(p,{"unknown":True})
    monkeypatch.setattr(portal,"policy",policy())
    page=SimpleNamespace(locator=lambda *_: SimpleNamespace(get_by_role=lambda *a,**k:None))
    win.context=SimpleNamespace(pages=[page])
    win.catalog=({},page,0,SITE)
    monkeypatch.setattr(win,"inventory",lambda:dict(cards=[CARD]))
    monkeypatch.setattr(portal,"stopped",lambda *_:("other" if reason=="existing" else OWNER,1))
    monkeypatch.setattr(portal,"identify",lambda *_:OWNER)
    monkeypatch.setattr(portal,"read_quote",lambda *_:dict(QUOTE,cost=81 if reason=="changed" else 80,blocked=reason=="full"))
    m=win.managed
    m.offer=(page,OWNER,QUOTE,CARD,SETTINGS,time.monotonic()+(-1 if reason=="expired" else 60),"ticket")
    if reason=="switched":monkeypatch.setattr(win,"inventory",lambda:dict(cards=[]))
    body=dict(ticket="x" if reason=="ticket" else "ticket",authorize=True,
              settings={} if reason=="settings" else SETTINGS)
    with pytest.raises(Denied):m.launch(body)
    assert not m.attempt and not m.stop_sent and m.offer is None
    assert p.exists()==(reason=="pending")

@pytest.mark.parametrize("bad",["",False,1,"invalid","2026-01-01T01:00:00Z"])
def test_invalid_end_even_if_stopped(monkeypatch,bad):
    from contextlib import nullcontext
    from types import SimpleNamespace as NS
    class Page:
        url=SITE+"/hub/home"
        main_frame=object()
        def expect_response(self,*args,**kwargs):
            data=dict(username="ordinary",total_sessions=8,recent_sessions=[dict(
                accelerator_type="a",start_time="2026-01-01T00:00:00Z",end_time=bad,status="RUNNING")])
            return nullcontext(NS(value=NS(status=200,body=lambda:json.dumps(data).encode(),frame=self.main_frame)))
        def get_by_role(self,*a,**kw):return self
        def get_by_text(self,*a,**kw):return self
        def click(self):pass
        def wait_for(self,**kw):pass
        def close(self):pass
    monkeypatch.setattr(portal,"home",lambda *_:Page())
    monkeypatch.setattr(portal,"identify",lambda *_:OWNER)
    with pytest.raises(Denied):
        portal.stopped(None,SITE)


@pytest.mark.parametrize("delay",["read","write"])
def test_timeout_no_click(monkeypatch,tmp_path,delay):
    from types import SimpleNamespace as NS
    p=tmp_path/"pending.json"
    monkeypatch.setattr(managed,"marker",lambda:p)
    monkeypatch.setattr(portal,"policy",policy())
    calls=[]
    class Page:
        def locator(self,*a):return self
        def get_by_role(self,*a,**k):return self
        def click(self,**kw):calls.append(1)
    page=Page()
    win=a.Window(SITE)
    win.context=NS(pages=[page])
    win.catalog=({},page,0,SITE)
    monkeypatch.setattr(win,"inventory",lambda:dict(cards=[CARD]))
    monkeypatch.setattr(portal,"stopped",lambda *_:(OWNER,1))
    monkeypatch.setattr(portal,"identify",lambda *_:OWNER)
    now=[0]
    monkeypatch.setattr(managed,"time",NS(time=time.time,monotonic=lambda:now[0]))
    save=managed.persist
    def read(*args):
        if delay=="read":now[0]=61
        return QUOTE
    def write(*args):
        save(*args)
        if delay=="write":now[0]=61
    monkeypatch.setattr(portal,"read_quote",read)
    monkeypatch.setattr(managed,"persist",write)
    m=win.managed
    m.offer=(page,OWNER,QUOTE,CARD,SETTINGS,60,"ticket")
    with pytest.raises(Denied):
        m.launch(dict(ticket="ticket",authorize=True,settings=SETTINGS))
    assert not calls and not p.exists() and not m.attempt
