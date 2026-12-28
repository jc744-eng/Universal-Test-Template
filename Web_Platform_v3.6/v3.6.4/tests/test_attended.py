"""Offline external boundaries only. Simulate the official UI in a second Chromium context."""
import base64
import json
from pathlib import Path

import pytest
import requests
from playwright.sync_api import sync_playwright, expect

from backend import app as web, attended as a, deploy_export
from backend.config import TEMPLATE_DIR
from backend.deploy_spec import Denied
from backend.own_project import inspect_project
from lesson.project_cases import decode, render
from test_entries import local_site

SITE = "https://private-campus.invalid"
PROJECT = dict(files={"maths.py":"def triple(n):\n    return n*3\n"},target="maths.py",
               function="triple",requirements="Triple the value, including negative integers.",trusted=True)
CHOICE = dict(repo="unlisted/Example-7",ref="main",seconds=300,dtype="float16")


@pytest.mark.parametrize("overrides",[
    {"target":"bad.py"},{"trusted":1},{"function":"not-a-name"},{"files":{"../out.py":"pass"}},
    {"files":{"maths.py":"import subprocess\ndef triple(n): return n"}},
    {"files":{"maths.py":"def triple(n): return open(n)"}},
    {"files":{"maths.py":"def triple(n): return n\n# api_key='x'"}},
    {"files":{"maths.py":"def triple(n): return n\n"+" "*65536}},
    {"requirements":"password = secret"}, {"shell":"launch"},
    {"files":dict(PROJECT["files"],**{"TeSt.py":"pass","test.py":"pass"})}
])
def test_bad_project(overrides):
    with pytest.raises(Denied):
        inspect_project(dict(PROJECT,**overrides))


@pytest.mark.parametrize("data",["[]",'{"cases":[]}', '{"cases":[{"args":[1],"expected":NaN}]}',
                                '{"cases":[{"args":[],"expected":0}]}','{"cases":[{"args":[1],"expected":0,"code":"pass"}]}',
                                '{"cases":[{"args":[1],"expected":0},{"args":[1],"expected":1}]}',
                                '{"cases":[{"args":[1],"expected":0,"expected":1}]}'])
def test_untrusted_response(data):
    with pytest.raises(ValueError):
        decode(data,dict(personal=dict(arity=[1,1])))


def test_quoting():
    import ast
    spec=dict(personal=dict(arity=[1,1]),function="echo",source="src/names.py")
    value="'); print('never executed') #"
    pairs=decode(json.dumps(dict(cases=[dict(args=[value],expected=value)])),spec)
    tree=ast.parse(render(spec,pairs))
    assert len([n for n in ast.walk(tree) if isinstance(n,ast.Call)])==1


def test_disabled(local_site):
    url=local_site+"/api/deploy/attended"
    assert requests.post(url,json={},headers={"Origin":local_site},timeout=5).status_code==403


def test_project_book(tmp_path):
    doc=deploy_export.build(dict(choice=CHOICE,origin="",project=PROJECT))
    env={"__name__":"offline"}
    exec(compile("".join(doc["cells"][1]["source"]),"launcher","exec"),env)
    book=tmp_path/"UTT-Deploy.ipynb"
    book.write_text(json.dumps(doc),encoding="utf8")
    env["unpack"](book,tmp_path/"ok")
    assert json.loads((tmp_path/"ok/project.json").read_bytes())==PROJECT
    doc["metadata"]["utt_project"]=base64.b64encode(b"{}").decode()
    book.write_text(json.dumps(doc),encoding="utf8")
    with pytest.raises(RuntimeError):env["unpack"](book,tmp_path/"tampered")


@pytest.mark.parametrize("site",["http://campus.invalid","https://a:b@example.invalid",
                                 "https://course.invalid/hub","https://domain.invalid?x=1"])
def test_invalid_origin(site):
    with pytest.raises(Denied): a.origin(site)


def test_no_false_completion():
    assert a.progress("UTT6 another completed","job")["state"]=="sent"
    with pytest.raises(Denied):a.progress("UTT6 job completed","job")


def mock_site(pw):
    browser=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
    original=browser.new_context
    def new(**kwargs):
        context=original(**kwargs)
        def handle(route):
            req=route.request
            if not req.url.startswith(SITE+"/hub/") or req.method!="GET":
                return route.abort()
            name=req.url.split("/")[-1]
            if name=="home":
                folder=a._current.window.folder
                html="""<html><body><script>
                fetch('/hub/api/resources');fetch('/hub/api/accelerators')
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
                      signal('ready '+'e'.repeat(40)+' mit 34567 34359738368 32000000000 2000000000')
                      input.onkeydown=e=>{
                        if(e.key==='Enter' && input.value==='RUN3'){
                          signal('running')
                          signal('row 1 3 3 3 4');signal('row 2 4 4 4 4');signal('row 3 2 3 3 4');signal('completed')
                        }
                      }
                    }
                  }
                }
                setTimeout(openLab,5000)
                </script></body></html>""".replace("FOLDER",folder)
                return route.fulfill(content_type="text/html",body=html)
            if name=="resources":
                return route.fulfill(json=dict(acceleratorKeys=["a","global"],resources=[
                    dict(key="lab",metadata=dict(accelerator="GPU",resourceType="notebook",acceleratorKeys=["a"]),
                         requirements={"vendor/gpu":"1"})]))
            if name=="accelerators":
                return route.fulfill(json={"accelerators":{"a":{"description":"Example | 32GiB HBM3"},
                                                           "global":{"description":"Other | 256GB"}}})
            route.abort()
        context.route("**/*",handle)
        return context
    browser.new_context=new
    return browser


def test_attended(local_site,monkeypatch):
    monkeypatch.setattr(a,"launch",mock_site)
    monkeypatch.setattr(web.app.state,"personal_desktop",True,raising=False)
    url=local_site+"/api/deploy/attended"
    def send(data,origin=local_site):
        return requests.post(url,json=data,headers={"Origin":origin},timeout=5)
    assert send(dict(action="open",site=SITE,consent=True),"https://other.invalid").status_code==403
    assert send(dict(action="open",site=SITE,consent=1)).status_code==409
    assert a._current is None or a._current.closed.is_set()
    with sync_playwright() as pw:
        b=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        page=b.new_page(viewport={"width":1300,"height":2300},service_workers="block")
        page.set_default_timeout(11000)
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.route("**/*",lambda r:r.continue_() if r.request.url.startswith((local_site+"/","blob:")) else r.abort())
        from legacy_check import mount_legacy
        mount_legacy(page,local_site)
        view=page.get_by_test_id("deployment")
        def btn(label):return view.get_by_role("button",name=label,exact=True)
        # R16 defaults to own portal mode; expand legacy fallback drawer for 1-12 .py upload flow
        view.get_by_test_id("legacy-cloud-modes").locator("> summary").click()
        view.get_by_label("AUP 站点").fill(SITE)
        btn("打开官网登录窗口").click()
        expect(btn("关闭专用窗口")).to_be_visible()
        page.wait_for_timeout(650)
        btn("读取 AUP 显存并筛选").click()
        expect(view.locator(".inventory")).to_contain_text("32 GiB")
        assert send(dict(action="inventory",key="wrong",consent=True)).status_code==409
        view.get_by_label("项目源文件").set_input_files(dict(name="maths.py",mimeType="text/plain",buffer=PROJECT["files"]["maths.py"].encode()))
        view.get_by_label("被测函数").fill("triple")
        view.get_by_label("行为与边界条件").fill(PROJECT["requirements"])
        view.get_by_label("Hugging Face 模型 ID").fill(CHOICE["repo"])
        expect(btn("发送项目到本人 AUP")).to_be_disabled()
        view.get_by_label("我有权发送",exact=False).check()
        expect(btn("发送项目到本人 AUP")).to_be_disabled()
        btn("开机前检查项目").click()
        expect(btn("发送项目到本人 AUP")).to_be_enabled()
        with page.expect_download() as dl:
            btn("导出 Jupyter 文件（.ipynb）").click()
        doc=json.loads(dl.value.path().read_bytes())
        assert json.loads(base64.b64decode(doc["metadata"]["utt_project"]))==PROJECT
        assert "'vram_gib': '32'" in "".join(doc["cells"][1]["source"])
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/own-selection.png"))
        page.wait_for_timeout(5000)
        btn("发送项目到本人 AUP").click()
        expect(btn("确认下载并运行三实践")).to_be_disabled(timeout=18000)
        assert send(dict(action="send",consent=True,key=a._current.key,settings=dict(origin="",project=PROJECT,choice=CHOICE))).status_code==409
        view.get_by_label("已核对本人实例").check()
        btn("确认下载并运行三实践").click()
        expect(view.locator("tbody tr")).to_have_count(3,timeout=15000)
        expect(view.locator("tbody tr").last).to_contain_text("2/3")
        with page.expect_download() as report:
            btn("保存三实践摘要").click()
        receipt=json.loads(report.value.path().read_bytes())
        assert receipt["rows"][2]["passed"]==2 and receipt["charge"] is None
        assert receipt["choice"]["project_sha256"]==inspect_project(PROJECT)["sha256"]
        assert "def triple" not in str(receipt)
        assert a._current.window.confirmed
        assert send(dict(action="run",consent=True,key=a._current.key,preview={})).status_code==409
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/own-result.png"))
        btn("关闭专用窗口").click()
        expect(btn("打开官网登录窗口")).to_be_visible()
        assert not errors and a._current.closed.wait(5)
        b.close()


@pytest.mark.parametrize("kind", ["missing", "expired", "closed", "different_page"])
def test_sync_inventory_recovery_instruction(kind):
    """A stale quote must lead to a visible action, without initiating a new launch."""
    from types import SimpleNamespace
    from backend import point_ledger
    w = a.Window(SITE)
    start = SITE + "/hub/spawn"
    view = SimpleNamespace(url=SITE + "/hub/home" if kind == "different_page" else start,
                           is_closed=lambda: kind == "closed")
    if kind != "missing":
        w.catalog = ({"cards": []}, view, a.time.monotonic() - (301 if kind == "expired" else 0), start)
    w.interactive_quote = ("old", {}, 0)
    with pytest.raises(Denied, match="同步余额与算力"):
        point_ledger.compare(w, {"card": {}, "minutes": 15})
    assert w.interactive_quote is None and w.boot_state is None


@pytest.mark.parametrize("age,available", [(0, True), (212, True), (300, False), (305, False)])
def test_sync_inventory_snapshot_respects_expiry(monkeypatch, age, available):
    """Reading status never navigates the browser or restores an expired catalog."""
    from types import SimpleNamespace
    from threading import Event
    w = a.Window(SITE)
    source = {"cards": [{"resource": "test", "accelerator": "card"}]}
    w.catalog = (source, object(), a.time.monotonic() - age, SITE + "/hub/spawn")
    monkeypatch.setattr(a, "_current", SimpleNamespace(window=w, key="local", persist=False, closed=Event()))
    monkeypatch.setattr(a, "has_pending", lambda: False)
    for result in (a.resume_snapshot(), a.request({"consent": True, "action": "resume"})):
        inv = result["inventory"]
        if available:
            assert inv["cards"] == source["cards"] and 0 < inv["ttl"] <= 300 - age
        else:
            assert inv is None
    assert "ttl" not in source


def test_sync_inventory_after_stop_and_expiry(local_site, monkeypatch):
    """Start with a timed-out launch. Synchronizing the directory can never start a second server."""
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    events = []
    card = dict(resource="gpu_test", accelerator="choice", name="Example", label="8 GiB", capacity=8 << 30)
    inventory = dict(cards=[card], resource_limits={"gpu_test": {"title": "Basic GPU Environment"}}, ttl=295)
    boot = dict(active=True, phase="uncertain", lab_ready=False, id="fixture", card=card, minutes=15, budget=40)
    state = dict(open=True, site=SITE, key="isolated", channel="browser", pending=True,
                 boot=boot, inventory=inventory, balance=100, rows=[])
    monkeypatch.setattr(a, "resume_snapshot", lambda **kw: dict(state))

    def respond(body):
        assert body["key"] == "isolated"
        action = body["action"]
        events.append(action)
        if action == "session_stop":
            state.update(boot=dict(active=False, phase="stopped", lab_ready=False, id="fixture"),
                         inventory=None, stopped=True, pending=False, balance=75)
        elif action == "session_discover":
            state["inventory"] = dict(inventory)
        elif action == "compare":
            assert state["inventory"] and body["card"] == card
            return dict(balance=75, preview=dict(quote_id="example", cost=15, blocked=False))
        else:
            assert action == "history"
        return dict(state)

    monkeypatch.setattr(a, "request", respond)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--disable-gpu"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.clock.install()
            page.on("dialog", lambda dialog: dialog.accept())
            page.goto(local_site + "/#/models", wait_until="networkidle")
            gpu = page.locator("#gpu")
            price = page.get_by_role("button", name="查询官网报价", exact=True)
            start = page.get_by_role("button", name="开机", exact=True)
            sync = page.get_by_role("button", name="同步余额与算力", exact=True)
            page.get_by_test_id("btn-session-stop").click()
            for iteration in (1, 2):
                expect(start).to_be_disabled()
                expect(price).to_be_disabled()
                expect(gpu).to_be_disabled()
                expect(page.locator(".cloud-form .storage-line")).to_contain_text("同步余额与算力")
                expect(sync).to_be_enabled()
                assert events.count("session_discover") == iteration - 1
                sync.click()
                gpu.select_option("choice")
                page.locator("#minutes").fill("15")
                page.locator("#budget").fill("40")
                price.click()
                expect(start).to_be_enabled()
                if iteration == 1:
                    page.clock.fast_forward(301000)
            assert events.count("session_stop") == 1 and events.count("session_discover") == 2
            assert events.count("compare") == 2 and not set(events) - {"session_stop", "session_discover", "compare", "history"}
        finally:
            browser.close()
