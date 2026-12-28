import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import time
import zipfile
import pytest
import requests
from playwright.sync_api import sync_playwright, expect
from backend import deploy_job as d, deploy_spec as s, workspace_model as wm, deploy_export
from test_entries import local_site
from backend.config import TEMPLATE_DIR

CHOICE = dict(repo="demo/Course-1",ref="stable",dtype="float16",seconds=150)
PASS = "synthetic-password-only"
REV = "b"*40

def fixture(sharded=False):
    names=["model-00001-of-00002.safetensors","model-00002-of-00002.safetensors"] if sharded else [s.SINGLE]
    files={"config.json":b'{"max_position_embeddings":8192,"num_hidden_layers":16,"hidden_size":1024,"num_attention_heads":8}',"tokenizer_config.json":b'{"chat_template":"mock"}',
           "tokenizer.json":b"{}", **{name:b"synthetic" for name in names}}
    if sharded:
        files[s.INDEX]=json.dumps(dict(weight_map=dict(enumerate(names)))).encode()
    rows=[]
    for name,raw in files.items():
        size=len(raw)
        row=dict(rfilename=name,size=size,blobId=hashlib.sha1(f"blob {size}\0".encode()+raw).hexdigest())
        if name in names:
            row.update(lfs=dict(size=size,sha256=hashlib.sha256(raw).hexdigest()))
        rows.append(row)
    meta=dict(id=CHOICE["repo"],private=False,gated=False,sha=REV,cardData=dict(license="mock"),siblings=rows)
    return files,meta

def install(monkeypatch,sharded=False):
    files,meta=fixture(sharded)
    calls=[]
    def read(url,consume):
        calls.append(url)
        if url=="https://huggingface.co/api/models/demo/Course-1/revision/stable?blobs=true":
            raw=json.dumps(meta).encode()
        else:
            assert url.startswith("https://huggingface.co/demo/Course-1/resolve/"+REV+"/")
            raw=files[url.split("/")[-1]]
        return consume(io.BytesIO(raw))
    monkeypatch.setattr(wm,"public_read",read)
    monkeypatch.setattr(d,"hardware",lambda *a:dict(device="sim",disk=2**32,total=2**32,free=2**32))
    return calls,files,meta

def result(job):
    return dict(device=dict(model=CHOICE["repo"],commit=REV,manifest=job.digest,name="sim",dtype="float16",
                load_count=1,simulated=True),counts=dict(simulated=True,posts=3,generations=3,completed=3),
                experiments=[dict(answer=dict(simulated=True),wire=dict(request=dict(model=CHOICE["repo"])),
                card=dict(valid=True,passed=2,use_cases=2,line_covered=4,line_total=8,branch_ratio="50.00%（1/2）")) for _ in range(3)])

@pytest.mark.parametrize("sharded",[True,False])
def test_preview_then_stage(tmp_path,monkeypatch,sharded):
    calls,files,_=install(monkeypatch,sharded)
    m=s.resolve(CHOICE)
    assert all(not x.endswith(".safetensors") for x in calls)
    wm.stage(m,tmp_path,tmp_path/"cache",True)
    assert all((tmp_path/name).read_bytes()==body for name,body in files.items())

@pytest.mark.parametrize("bad",["gated","private","disabled","sha","blob","weight","size","index","duplicate","license"])
def test_reject_before_weights(monkeypatch,bad):
    calls,files,m=install(monkeypatch,True)
    if bad in ("gated","private","disabled"):m[bad]=True
    if bad=="sha":m["sha"]="latest"
    if bad=="license":m.pop("cardData")
    if bad=="blob":files["tokenizer.json"]=b"[]"
    if bad=="weight":m["siblings"][3].pop("lfs")
    if bad=="size":m["siblings"][3]["size"]=True
    if bad=="index":m["siblings"].pop()
    if bad=="duplicate":m["siblings"].append(m["siblings"][0])
    with pytest.raises(s.Denied):s.resolve(CHOICE)
    assert not any(u.endswith(".safetensors") for u in calls)

def ready(tmp_path,monkeypatch,execute):
    install(monkeypatch)
    job=d.Job(PASS,time.monotonic()+500,tmp_path,execute)
    job.operation("preview",dict(choice=CHOICE,allow_metadata=True))
    job.thread.join()
    assert job.snapshot()["state"]=="ready",job.snapshot()
    return job,dict(ticket=job.snapshot()["ticket"],confirmed=True)

def test_concurrent(tmp_path,monkeypatch):
    seen=[]
    job,data=ready(tmp_path,monkeypatch,lambda j:seen.append(1) or result(j))
    def run(i):
        try:job.operation("run",data)
        except s.Denied:return False
        return True
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(run,range(12)))==1
    job.thread.join()
    assert seen==[1] and job.snapshot()["state"]=="completed"

@pytest.mark.parametrize("case",["expired","ticket","confirmed","extra","cancel","capacity","device","receipt"])
def test_boundaries(tmp_path,monkeypatch,case):
    seen=[]
    def execute(j):
        seen.append(1)
        r=result(j)
        r["device"]["model"]="different/other"
        return r
    job,data=ready(tmp_path,monkeypatch,execute)
    if case=="expired":job.expires=0
    if case=="ticket":data["ticket"]="stale"
    if case=="confirmed":data["confirmed"]=1
    if case=="extra":data["plus"]=True
    if case=="cancel":job.operation("cancel",{})
    if case in {"capacity","device","receipt"}:
        if case!="receipt":
            monkeypatch.setattr(d,"hardware",lambda *a:dict(device="sim" if case=="capacity" else "other",
                disk=2**32,total=2**32,free=1 if case=="capacity" else 2**32))
        job.operation("run",data)
        job.thread.join()
        assert job.snapshot()["state"]=="failed"
    with pytest.raises(s.Denied):job.operation("run",data)
    assert seen==([1] if case=="receipt" else [])

def test_book_and_restrictions(tmp_path):
    for change in (dict(repo="../path"),dict(ref="test?token"),dict(seconds=True),dict(dtype="auto")):
        with pytest.raises(s.Denied):deploy_export.build(dict(choice={**CHOICE,**change},origin=""))
    with pytest.raises(s.Denied):deploy_export.build(dict(choice=CHOICE,origin="https://example.invalid"))
    doc=deploy_export.build(dict(choice=CHOICE,origin=""))
    env={"__name__":"offline"}
    exec(compile("".join(doc["cells"][1]["source"]),"entry","exec"),env)
    assert env["SETTINGS"]==dict(choice=CHOICE,origin="") and not doc["cells"][1]["outputs"]
    blob=base64.b64decode(doc["metadata"]["utt_bundle"])
    assert hashlib.sha256(blob).hexdigest()==env["PACKAGE"]
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert "deploy.py" in z.namelist() and "three.py" in z.namelist()
        for n in z.namelist():
            assert (TEMPLATE_DIR.parents[1]/n).read_bytes()==z.read(n)
    doc["metadata"]["utt_bundle"]="AAAA"
    bad=tmp_path/"bad.ipynb"
    bad.write_text(json.dumps(doc))
    with pytest.raises(RuntimeError):env["unpack"](bad,tmp_path/"out")
    assert not (tmp_path/"out").exists()

def test_browser(local_site,tmp_path,monkeypatch):
    calls,_,_=install(monkeypatch)
    ran=[]
    def execute(job):
        ran.append(1)
        target=tmp_path/"weights"
        target.mkdir()
        wm.stage(job.manifest,target,tmp_path/"cache",True)
        return result(job)
    job=d.Job(PASS,time.monotonic()+600,tmp_path,execute)
    with d.bridge(job,local_site) as port,sync_playwright() as pw:
        url=f"http://127.0.0.1:{port}/deploy/"
        assert requests.post(url+"id",json={},headers={"Origin":"https://bad.invalid"},timeout=3).status_code==403
        browser=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        page=browser.new_page(viewport={"width":1380,"height":1280},service_workers="block")
        page.set_default_timeout(6500)
        errors=[]
        page.on("pageerror",lambda exc:errors.append(str(exc)))
        sent=[]
        def guard(route):
            if route.request.url.startswith((local_site+"/",url,"blob:")):
                sent.append((route.request.url,route.request.post_data or ""))
                route.continue_()
            else:route.abort()
        page.route("**/*",guard)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "deploy")
        view=page.get_by_test_id("deployment")
        def btn(name):return view.get_by_role("button",name=name,exact=True)
        # R16 defaults to unified normal-user attended session; open legacy drawer for offline .ipynb & direct mode checks
        view.get_by_test_id("legacy-cloud-modes").locator("> summary").click()
        btn("AUP 工作区运行").click()
        expect(btn("AUP 工作区运行")).to_have_attribute("aria-pressed","true")
        expect(view).to_contain_text("JupyterLab")
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_disabled()
        picker=view.get_by_label("选择候选模型")
        view.locator("summary").filter(has_text="高级选项").click()
        limit=view.get_by_label("本次可选的单卡显存上限")
        expect(limit).to_have_value("")
        limit.fill("1")
        picker.select_option(index=2)
        expect(view.locator(".memory")).to_contain_text("超出上限")
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_disabled()
        assert not calls
        limit.fill("18")
        expect(view.locator(".memory")).to_contain_text("显存紧张")
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/selection.png"))
        limit.fill("3.5")
        picker.select_option(index=1)
        assert view.get_by_label("Hugging Face 模型 ID").input_value() and not calls
        view.get_by_label("Hugging Face 模型 ID").fill(CHOICE["repo"])
        view.get_by_label("版本或提交号").fill("stable")
        view.get_by_label("加载精度").select_option("float16")
        view.get_by_label("实验时限").fill("150")
        with page.expect_download() as dl:btn("导出 Jupyter 文件（.ipynb）").click()
        assert dl.value.suggested_filename=="UTT-Deploy.ipynb"
        book=json.loads(dl.value.path().read_bytes())
        assert CHOICE["repo"] in "".join(book["cells"][1]["source"]) and not calls
        assert "'vram_gib': '3.5'" in "".join(book["cells"][1]["source"])
        btn("网站直连").click()
        expect(btn("AUP 工作区运行")).to_have_attribute("aria-pressed","false")
        expect(view.get_by_label("本场配对口令")).to_have_attribute("placeholder","填写在 JupyterLab 中设置的口令")
        btn("AUP 工作区运行").click()
        expect(view.get_by_label("本场配对口令")).to_have_count(0)
        btn("网站直连").click()
        view.get_by_label("本机转发端口").fill(str(port))
        view.get_by_label("本场配对口令").fill(PASS)
        btn("连接工作区").click()
        expect(view.locator(".inventory")).to_contain_text("当前空闲 4.00 GiB")
        expect(picker.locator("option")).to_have_count(1)
        assert not calls
        btn("联网预检模型").click()
        run=btn("下载、加载并运行三实践")
        expect(run).to_be_disabled(timeout=8000)
        assert not ran and calls and not any(x.endswith(".safetensors") for x in calls)
        expect(view.locator(".measured")).to_contain_text("3.50 GiB")
        expect(view.locator(".memory")).to_have_count(0)
        view.get_by_role("checkbox").check()
        limit.fill("")
        expect(run).to_have_count(0)
        limit.fill("3.5")
        expect(run).to_be_disabled()
        view.get_by_role("checkbox").check()
        view.get_by_label("版本或提交号").fill("changed")
        expect(run).to_have_count(0)
        view.get_by_label("版本或提交号").fill("stable")
        expect(run).to_be_disabled()
        view.get_by_role("checkbox").check()
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/deploy.png"))
        run.click()
        expect(view).to_contain_text("模拟结果",timeout=8000)
        expect(view.locator("tbody tr")).to_have_count(3)
        expect(view.locator("tbody tr").first).to_contain_text("50.00%（1/2）")
        assert not errors and ran==[1] and sum(x.endswith(".safetensors") for x in calls)==1
        assert PASS not in str(sent)+str(page.context.storage_state())
        browser.close()


def test_corrupt_weight(tmp_path,monkeypatch):
    calls,files,_=install(monkeypatch)
    m=s.resolve(CHOICE)
    files[s.SINGLE]=b"corrupted"
    with pytest.raises(RuntimeError,match="digest"):
        wm.stage(m,tmp_path,tmp_path/"cache",True)
    assert sum(n.endswith(s.SINGLE) for n in calls)==1

def test_interrupted_check(tmp_path,monkeypatch):
    import threading
    calls,_,_=install(monkeypatch)
    entered, release=threading.Event(),threading.Event()
    original=wm.public_read
    def first(url,consume):
        entered.set()
        assert release.wait(3)
        return original(url,consume)
    monkeypatch.setattr(wm,"public_read",first)
    job=d.Job(PASS,time.monotonic()+500,tmp_path,lambda j:pytest.fail("unexpected"))
    job.operation("preview",dict(choice=CHOICE,allow_metadata=True))
    assert entered.wait(2)
    assert job.operation("cancel",{})["state"]=="cancelling"
    release.set()
    job.thread.join(4)
    assert len(calls)==1 and job.snapshot()["state"]=="cancelled"

def test_notebook_preparation_control(tmp_path,monkeypatch):
    import os,sys
    from types import SimpleNamespace
    doc=deploy_export.build(dict(choice=CHOICE,origin=""))
    env={"__name__":"offline"}
    exec(compile("".join(doc["cells"][1]["source"]),"entry","exec"),env)
    monkeypatch.chdir(tmp_path)
    (tmp_path/"UTT-Deploy.ipynb").write_text(json.dumps(doc))
    env["sys"]=SimpleNamespace(platform="linux")
    env["os"]=SimpleNamespace(geteuid=lambda:0)
    with pytest.raises(RuntimeError,match="普通用户"):env["run"]()
    env["os"]=SimpleNamespace(geteuid=lambda:1000,environ={},devnull=os.devnull)
    answers=iter(["202612251111","800","cancel"])
    env["input"]=lambda _:next(answers)
    called=[]
    def fake_stage(*a):
        called.append(1)
        raise RuntimeError("stop before network")
    env["stage_dependencies"]=fake_stage
    with pytest.raises(RuntimeError,match="已取消"):env["run"]()
    assert not called
    answers=iter(["202612251111","800","PREPARE"])
    with pytest.raises(RuntimeError,match="stop before network"):env["run"]()
    answers=iter(["202612251111"])
    with pytest.raises(RuntimeError,match="已有记录"):env["run"]()
    assert called==[1]
