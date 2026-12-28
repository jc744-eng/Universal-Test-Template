"""Offline route B. Substitute only site evidence and the external HTTP + WS boundaries."""
import base64
import hashlib
import json
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright, expect
from test_directory_preview import env, local_site, Config, Cloud
from backend import workspace_hub as hub, workspace_session as session, workspace_plan as plans
from backend import aup_readonly as ro, cloud_runtime as runtime
from integrations.aup_cloud.aup_auto import server_client

BASE = "https://example.invalid"


def model():
    return dict(repo="demo/fixture", commit="c"*40, license="example", device="cpu",
                memory_bytes=400, disk_bytes=800, source="cache",
                files={k:dict(bytes=5,sha256=hashlib.sha256(b"abcde").hexdigest())
                       for k in ["config.json","tokenizer.json","model.safetensors"]})


@pytest.fixture
def site(env, monkeypatch, _isolate_backend_data_dir):
    t = int(time.time())
    p = dict(profile=env.ids["RED"], revision=runtime.revision(), site=BASE, owner="person",
             tenant="tenant", target="named", server="private", begin=t-100, cutoff=t+400, end=t+600,
             level="probe", budget="2.50", unit="credits", handoff=True, model=None)
    row = dict(name="private", ready=True, pending=None, url="/user/person/private/")
    user = dict(kind="user", name="person", tenant="tenant", scopes=["access:servers!user=person"],
                servers={"private":row})
    site = SimpleNamespace(connected=False, plan=p, user=user, row=row, events=env.events, sent=[], ws=[], writes=[],
                           grant=hub.Attestation("a1","instance1",True,t-90,t+520,Decimal("2.50"),"credits","fixture",True),
                           env=env, trigger=lambda *_:None, perms=200, old=[], kid="kernel-1", tamper=False,
                           proof=hub.attest, phase=[], observation="person")
    monkeypatch.setattr(session, "_active", {})
    monkeypatch.setenv("UTT_MANUAL_WORKSPACE_READ","1")
    monkeypatch.setenv("UTT_MANUAL_WORKSPACE_EXECUTE","1")
    monkeypatch.setattr(hub, "attest", lambda *args:site.grant)
    cloud = Cloud()
    cloud.trusted_hosts=["example.invalid"]
    monkeypatch.setattr(ro,"load_config",lambda:Config(cloud))
    # dataclasses.replace drops extra instance attributes
    monkeypatch.setattr(Cloud, "trusted_hosts", ["example.invalid"], raising=False)

    def reply(data, status=200):
        return SimpleNamespace(status_code=status, body=json.dumps(data).encode(),content_type="application/json")

    class Wire:
        def __init__(self,cfg,token):
            self._token=token
            self._redactor=self.redact=lambda x:x
        def close(self): pass
        def set_monotonic_deadline(self,d): assert d > time.monotonic()
        def request(self,method,url,params=None,json_body=None):
            assert url.startswith(BASE+"/")
            path=url[len(BASE):]
            site.events.append((method,path))
            if method!="GET":
                site.writes.append((method,path))
            site.trigger(method,path)
            if path=="/api/user":
                assert method=="GET"
                return reply(user)
            assert path.startswith(site.row["url"]+"api/")
            path=path[len(site.row["url"]+"api/"):]
            if path=="me":
                assert method=="GET"
                return reply(dict(identity=dict(username=site.observation),
                                  permissions=json.loads(params["permissions"])),site.perms)
            if path.startswith("contents/"):
                name = path[len("contents/"):]
                if method=="PUT":
                    self.stored=dict(path=name,**json_body)
                    return reply(self.stored,201)
                assert method=="GET"
                if params["content"]=="0": return reply({},404)
                site.data=base64.b64decode(self.stored["content"])
                return reply(dict(self.stored,content="AA==") if site.tamper else self.stored)
            kernel=dict(id=site.kid,name="python",connections=int(site.connected),execution_state="idle")
            if path=="kernels":
                if method=="GET": return reply(site.old)
                assert method=="POST" and re.fullmatch("utt_[0-9a-f]{32}",json_body["path"])
                site.dir=json_body["path"]
                return reply(kernel,201)
            assert path=="kernels/"+site.kid
            if method=="GET": return reply(kernel)
            assert method=="DELETE"
            return reply({},204)

    class WS:
        def __init__(self,url,**kwargs):
            site.connected=True
            site.ws.append(url)
            assert url.startswith("wss://example.invalid"+site.row["url"]+"api/kernels/kernel-1/channels?")
            site.trigger("WS","open")
        def settimeout(self,value): pass
        def close(self): site.connected=False
        def send(self,raw):
            request=json.loads(raw)
            code=request["content"]["code"]
            site.sent.append(code)
            assert "synthetic-" not in code and "person" not in code
            nonce=re.search(r"print\('(\w+)'",code)[1]
            payload=json.loads(base64.b64decode(re.search(r"b64decode\('([^']+)'",code)[1]))
            if "_utt_root" in code:
                result=dict(folder=site.dir,digest=hashlib.sha256(site.data).hexdigest())
            elif "def prepare" in code:
                result=dict(source=payload["model"]["source"],verified=3,hardware="test",torch="test",transformers="test")
            elif "def load" in code:
                result=dict(loaded=True)
            else:
                result=dict(input_digest=hashlib.sha256(payload["challenge"].encode()).hexdigest(),output_token=5)
            site.trigger("WS","send")
            def frame(channel,kind,**fields):
                return json.dumps(dict(header=dict(msg_type=kind),parent_header=request["header"],
                                       channel=channel, content=fields))
            self.frames=iter([frame("iopub","stream",text=nonce+json.dumps(result)),
                   frame("shell","execute_reply",status="ok"),frame("iopub","status",execution_state="idle")])
        def recv(self): return next(self.frames)
    monkeypatch.setattr(ro,"HttpTransport",Wire)
    monkeypatch.setattr(server_client._WsDefault,"connect",WS)
    return site


def request(site,action="read",ticket=""):
    return dict(action=action,plan=site.plan,scope=plans.fingerprint(site.plan),ticket=ticket,consent=True)


def read(site):
    return session.dispatch(request(site))["ticket"]


def run(site):
    return session.dispatch(request(site,"probe",read(site)))


@pytest.mark.parametrize("level",["read","probe","predict"])
def test_limits(site,level):
    site.plan.update(level=level, model=model() if level=="predict" else None)
    ticket=read(site)
    if level=="read":
        assert not ticket
        with pytest.raises(plans.Blocked): session.dispatch(request(site,"probe",ticket))
        assert not site.writes
        return
    data=session.dispatch(request(site,"probe",ticket))
    if level=="predict":
        assert len(site.sent)==1 and data["state"]=="predict"
        data=session.dispatch(request(site,"predict",ticket))
        assert len(site.sent)==4 and data["events"][-3]["output_token"]==5
    assert data["state"]=="done" and data["settlement"]=="unverified" and data["actual_charge"] is None
    assert data["environment"]=="offline" and not session.interrupted()
    assert [k for k,_ in site.writes]==["PUT","PUT","POST","DELETE"]
    assert all("/user/person/private/api/" in path for _,path in site.writes)
    assert not any(b"person" in p.read_bytes() or b"synthetic-" in p.read_bytes()
                   for p in session.registry().glob("*/*.json"))
    with pytest.raises(plans.Blocked): session.dispatch(request(site,"probe",ticket))
    with pytest.raises(plans.Blocked, match="used"): run(site)
    assert len(site.writes)==4


@pytest.mark.parametrize("case",["owner","tenant","generation","ready","pending","route","other",
        "missing","forbidden","redirect","wrong_user","over","unbounded","unit","mixed","end","begin",
        "scope","no_auth","missing_consent","disabled","unknown","deadline","named","default"])
def test_refuses(site,case,monkeypatch):
    u,r,p=site.user,site.row,site.plan
    if case=="owner":u["name"]="else"
    if case=="tenant":u.pop("tenant")
    if case=="generation":monkeypatch.setattr(hub,"attest",site.proof)
    if case=="ready":r["ready"]=False
    if case=="pending":r["pending"]="spawn"
    if case=="route":r["url"]="//bad.invalid/?token"
    if case=="other":r["url"]="/user/person/replacement/"
    if case=="missing":u["servers"]={}
    if case=="forbidden":site.perms=403
    if case=="redirect":site.perms=302
    if case=="wrong_user":site.observation="different"
    if case=="over":site.grant=replace(site.grant,ceiling=Decimal("2.51"))
    if case=="unbounded":site.grant=replace(site.grant,ceiling=Decimal("NaN"))
    if case=="unit":p["unit"]="money"
    if case=="mixed":site.grant=replace(site.grant,isolated=False)
    if case=="end":site.grant=replace(site.grant,enforced_end=p["end"]+1)
    if case=="begin":site.grant=replace(site.grant,charge_begin=p["begin"]-1)
    if case=="scope":u["scopes"]=["access:servers!user=else"]
    if case=="no_auth":site.grant=replace(site.grant,immutable_no_wake=False)
    if case=="disabled":monkeypatch.delenv("UTT_MANUAL_WORKSPACE_READ")
    if case=="unknown":p["force"]=True
    if case=="deadline":p["cutoff"]=0
    if case=="named":p["server"]="../private"
    if case=="default":p["target"]="default"
    body=request(site)
    if case=="missing_consent":body["consent"]=1
    with pytest.raises(plans.Blocked):session.dispatch(body)
    assert not site.writes and not site.sent and not session._active
    if case in ("no_auth","generation","tenant","route","other","missing"):
        assert site.events==[("GET","/api/user")]
    if case in ("disabled","missing_consent","default","named","unknown","deadline"):
        assert not site.events


@pytest.mark.parametrize("case",["cancel","expiry","disconnect","change","lost","mismatch","reused",
                                "change_after","credential","scope","restart","no_execute","budget"])
def test_interrupted(site,case,monkeypatch):
    ticket=read(site)
    s=session._active[ticket]
    if case=="expiry":s.deadline=0
    if case=="disconnect":s.pulse-=1000
    if case=="credential":site.env.tokens["UTT_CLOUD_CREDENTIAL_RED"]="rotated"
    if case=="scope":site.plan=dict(site.plan,budget="3")
    if case=="restart":session._active.clear()
    if case=="no_execute":monkeypatch.delenv("UTT_MANUAL_WORKSPACE_EXECUTE")
    if case=="budget":site.grant=replace(site.grant,ceiling=Decimal("500"))
    if case=="mismatch":site.tamper=True
    if case=="reused":site.old=[dict(id=site.kid)]
    def trigger(method,path):
        if method=="POST":
            if case=="lost":raise TimeoutError()
            if case=="change":site.grant=replace(site.grant,generation="another")
            if case=="cancel":session.dispatch(dict(action="cancel",ticket=ticket))
        if method=="WS" and path=="send" and case=="change_after":
            site.grant=replace(site.grant,generation="other")
    site.trigger=trigger
    with pytest.raises((plans.Blocked,TimeoutError)):
        session.dispatch(request(site,"probe",ticket))
    assert not any(method=="DELETE" for method,_ in site.writes)
    if case in ("cancel","change","lost","reused","change_after","mismatch"):
        assert session.interrupted()
        assert [op for op,path in site.writes].count("POST")==int(case!="mismatch")
        assert len(site.sent)==int(case=="change_after")
    else:
        assert not site.writes


def test_offline_plan(site,monkeypatch):
    monkeypatch.setattr(ro,"load_token",lambda _:pytest.fail("no credential for plan"))
    a=session.dispatch(dict(action="plan",plan=site.plan))
    assert not a["permission_to_start"] and not site.events
    assert session.dispatch(dict(action="options"))["profiles"]


@pytest.mark.parametrize("bad",["files","hash","duplicate","commit","device","license","source","capacity","code"])
def test_manifest_validation(site,bad):
    m=model()
    if bad=="files":m["files"]["../file.txt"]=m["files"]["config.json"]
    if bad=="hash":m["files"]["config.json"]["sha256"]="missing"
    if bad=="duplicate":m["files"]["CONFIG.json"]=m["files"]["config.json"]
    if bad=="commit":m["commit"]="main"
    if bad=="device":m["device"]="shell"
    if bad=="license":m["license"]=""
    if bad=="source":m["source"]="guess"
    if bad=="capacity":m["disk_bytes"]=1
    if bad=="code":m["files"]["unsafe.py"]=m["files"]["config.json"]
    with pytest.raises(plans.Blocked):plans.check_model(m)


@pytest.mark.parametrize("mode",["read","probe","predict"])
def test_browser(local_site,site,mode,monkeypatch):
    if mode=="read":
        monkeypatch.delenv("UTT_MANUAL_WORKSPACE_READ")
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":1320,"height":980})
        page.set_default_timeout(6500)
        errors=[]
        page.on("pageerror",lambda exc:errors.append(str(exc)))
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "manual")
        page.get_by_role("heading",name="接入已有工作区").wait_for(timeout=7000)
        def input(label):return page.get_by_label(label,exact=False)
        input("连接档案").select_option(value=site.plan["profile"],timeout=5000)
        input("官网站点根地址").fill(BASE)
        input("本人用户名").fill("person")
        input("服务器类型").select_option("named")
        input("服务器名称").fill("private")
        for field,seconds in [("最早计费时间",-200),("开发方停止派发",360),("最迟完成关机",780)]:
            stamp=datetime.fromtimestamp(time.time()+seconds,timezone(timedelta(hours=8)))
            input(field).fill(stamp.strftime("%Y-%m-%dT%H:%M"))
        input("会话总预算").fill("2.50")
        input("计费单位代码").fill("credits")
        input("本次最多执行").select_option(mode)
        if mode=="predict":
            input("已核对许可的模型清单").fill(json.dumps(model()))
        input("我本人负责官网启停").check()
        page.get_by_role("button",name="在本机检查方案").click()
        expect(page.get_by_text("范围摘要",exact=False)).to_be_visible()
        assert not site.events
        expect(page.get_by_text("离线模拟", exact=False)).to_be_visible()
        if mode!="read":
            for label,button in [("已在官网确认就绪","核对本人工作区"),("授权在随机独立目录","验证专用内核"),
                                ("已核对清单和许可","执行一次最小推理")][:2 if mode=="probe" else 3]:
                btn=page.get_by_role("button",name=button)
                expect(btn).to_be_disabled()
                input(label).check()
                btn.click()
            expect(page.get_by_text("本次范围已完成",exact=False)).to_be_visible()
            assert len(site.sent)==(1 if mode=="probe" else 4)
            assert [method for method,_ in site.writes]==["PUT","PUT","POST","DELETE"]
        with page.expect_download(timeout=5000) as dl:
            page.get_by_role("button",name="导出脱敏检查记录").click()
        raw=Path(dl.value.path()).read_text("utf8")
        assert not any(word in raw for word in ["ticket","synthetic-","person","private","/user/","demo/fixture"])
        assert json.loads(raw)["environment"]==("local_plan" if mode=="read" else "offline")
        from backend import config
        out=config.TEMPLATE_DIR/"evidence"/"screens"
        out.mkdir(parents=True,exist_ok=True)
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.screenshot(path=str(out/("manual-"+mode+".png")),full_page=True)
        page.set_viewport_size({"width":385,"height":780})
        expect(page.get_by_role("heading",name="接入已有工作区")).to_be_visible()
        assert page.evaluate("document.body.scrollWidth<=window.innerWidth")
        page.screenshot(path=str(out/("manual-"+mode+"-small.png")),full_page=True)
        assert not errors and not session._active
        browser.close()


def test_origin_and_strict_format(local_site,site):
    import requests
    url=local_site+"/api/manual-workspace"
    h={"Origin":local_site,"Content-Type":"application/json"}
    for extra in ({"Origin":"http://else.invalid"},{"X-Forwarded-For":"1.1.1.1"},{"Sec-Fetch-Site":"cross-site"}):
        assert requests.post(url,json=request(site),headers={**h,**extra}).status_code==403
    for body in [b'{"action":"read","action":"options"}',json.dumps({**request(site),"force":True}).encode(),
                 b'{"action":"read","plan":{"model":"{\\"files\\":{},\\"files\\":{}}"}}']:
        assert requests.post(url,data=body,headers=h).status_code==409
    assert not site.events


@pytest.mark.parametrize("case",["cache","download","wrong_size","wrong_hash","disk","memory","cache_miss","redirect"])
def test_worker_files(tmp_path,case,monkeypatch):
    # Execute the actual preparation function on expendable synthetic files.
    import sys
    import io
    import requests
    from backend import workspace_worker
    folder=tmp_path/"synthetic"
    folder.mkdir()
    monkeypatch.chdir(folder)
    for key in ("HF_HUB_OFFLINE","TRANSFORMERS_OFFLINE","HF_HUB_DISABLE_TELEMETRY","HF_HUB_DISABLE_IMPLICIT_TOKEN"):
        monkeypatch.setenv(key,"1")
    path=tmp_path/"test.blob"
    path.write_bytes(b"abcde")
    def cache(*args,**kwargs):
        assert case not in {"download","redirect"}
        return None if case=="cache_miss" else str(path)
    monkeypatch.setitem(sys.modules,"psutil",SimpleNamespace(virtual_memory=lambda:SimpleNamespace(available=500)))
    monkeypatch.setitem(sys.modules,"huggingface_hub",SimpleNamespace(try_to_load_from_cache=cache))
    for mod in ("torch","transformers"):
        monkeypatch.setitem(sys.modules,mod,SimpleNamespace(__version__="fixture"))
    seen=[]
    def get(client,url,**kw):
        from contextlib import nullcontext
        assert client.trust_env is False and not kw["allow_redirects"] and url.startswith("https://huggingface.co/")
        seen.append(url)
        return nullcontext(SimpleNamespace(raw=io.BytesIO(b"abcde"),headers={"location":"https://else.invalid/"},
                                           status_code=302 if case=="redirect" else 200))
    monkeypatch.setattr(requests.Session,"get",get)
    spec=model()
    if case in ("download","redirect"):spec["source"]="download"
    if case=="wrong_hash":spec["files"]["config.json"]["sha256"]="0"*64
    if case=="wrong_size":spec["files"]["config.json"]["bytes"]=4
    if case=="disk":spec["disk_bytes"]=2**64
    if case=="memory":spec["memory_bytes"]=501
    data=dict(directory=folder.name,cutoff=time.time()+100,model=spec)
    if case in ("cache","download"):
        assert workspace_worker.prepare(data)["verified"]==3
    else:
        with pytest.raises((ValueError,RuntimeError)):workspace_worker.prepare(data)
    assert len(seen)==(3 if case=="download" else 1 if case=="redirect" else 0)


def test_default_requires_explicit_binding(site):
    site.plan.update(server="",target="default")
    site.row.update(name="",url="/user/person/")
    site.user["servers"]={"":site.row,"unknown":dict(name="unknown",ready=True)}
    assert run(site)["state"]=="done"
    assert all(path.startswith("/user/person/api/") for method,path in site.writes)


def test_replaced_during_handshake(site):
    def trigger(method,path):
        if method=="WS" and path=="open":
            site.grant=replace(site.grant,generation="replacement")
    site.trigger=trigger
    with pytest.raises(Exception): run(site)
    assert site.ws and not site.sent and session.interrupted()
    assert all(method!="DELETE" for method,_ in site.writes)


def test_no_reuse_after_cancellation_between_stages(site):
    site.plan.update(level="predict",model=model())
    ticket=run(site)["ticket"]
    session.dispatch(dict(action="cancel",ticket=ticket))
    with pytest.raises(plans.Blocked):session.dispatch(request(site,"predict",ticket))
    assert session.interrupted() and len(site.sent)==1
    assert len(site.writes)==3


def test_read_only_no_budget_or_automatic_upgrade(site):
    site.plan.update(level="read")
    site.grant=replace(site.grant,ceiling=None)
    response=session.dispatch(request(site))
    assert response["state"]=="observed" and not response["ticket"]
    assert not response["events"][0]["execution_granted"]
    assert not session._active and not site.writes


def test_malformed_or_missing_attestation_cannot_be_supplied_by_ui(site):
    site.grant=None
    bad=request(site)
    bad["plan"]["generation"]="forged"
    with pytest.raises(plans.Blocked): session.dispatch(bad)
    assert not site.events


def test_scope_change_before_predict(site):
    site.plan.update(level="predict",model=model())
    ticket=run(site)["ticket"]
    site.plan=dict(site.plan, model=dict(model(), source="download"))
    with pytest.raises(plans.Blocked):session.dispatch(request(site,"predict",ticket))
    assert len(site.sent)==1 and len(site.writes)==3


def test_actual_loader_and_minimal_input(tmp_path,monkeypatch):
    import sys
    from contextlib import nullcontext
    from backend import workspace_worker as w
    monkeypatch.chdir(tmp_path)
    opts=[]
    source=tmp_path/"snapshot"
    source.mkdir()
    for name in model()["files"]:
        (source/name).write_bytes(b"abcde")
    roots=[]
    def fake(cls):
        def ctor(path,**kwargs):
            assert path.parent==tmp_path and path!=source and path.name.startswith("load_")
            assert {f.name:f.read_bytes() for f in path.iterdir()}=={k:b"abcde" for k in model()["files"]}
            roots.append(path)
            assert len(set(roots))==1
            assert kwargs["local_files_only"] and not kwargs["trust_remote_code"]
            opts.append(kwargs)
            return cls()
        return SimpleNamespace(from_pretrained=ctor)
    class Inputs(dict):
        def to(self,device):
            assert device=="cpu"
            return self
    class Tokenizer:
        def __call__(self,text,return_tensors):
            assert len(text)==24 and return_tensors=="pt"
            return Inputs(input_ids=SimpleNamespace(shape=(1,3)))
    class Output:
        shape=(1,4)
        def __getitem__(self,key):
            assert key==(0,-1)
            return 42
    class Model:
        def to(self,d):
            self.device=d
            return self
        def eval(self):return self
        def generate(self,**kwargs):
            assert kwargs["max_new_tokens"]==1 and not kwargs["do_sample"] and kwargs["num_return_sequences"]==1
            return Output()
    monkeypatch.setitem(sys.modules,"torch",SimpleNamespace(inference_mode=nullcontext))
    monkeypatch.setitem(sys.modules,"transformers",SimpleNamespace(
        AutoTokenizer=fake(Tokenizer),AutoConfig=fake(SimpleNamespace),AutoModelForCausalLM=fake(Model)))
    data=dict(directory=tmp_path.name,model=model(),cutoff=time.time()+40,challenge="a"*24)
    loaded=w.load(data)
    assert opts[-1]["use_safetensors"] is True
    assert w.infer(data,loaded)["output_token"]==42
    with pytest.raises(TimeoutError):w.infer(dict(data,cutoff=1),loaded)


@pytest.mark.parametrize("conflict", ["final_get", "unknown", "busy_before_model", "own_count", "close_lost"])
def test_require_current_idle_and_exclusive(site, monkeypatch, conflict):
    """Late occupation must not send the next program or issue a kernel DELETE."""
    wire = ro.HttpTransport
    original = wire.request
    observed = []
    if conflict == "busy_before_model":
        site.plan.update(level="predict", model=model())

    def reply(self, method, url, **kw):
        r = original(self, method, url, **kw)
        if method == "GET" and url.endswith("/kernels/" + site.kid):
            state = json.loads(r.body)
            if site.connected and conflict == "own_count":
                state["connections"] = 0
            if site.sent and not site.connected:
                observed.append(len(site.sent))
                if conflict == "final_get" and len(observed) == 2:
                    state["connections"] = 1
                if conflict == "unknown":
                    state.pop("execution_state")
                if conflict == "busy_before_model" and len(observed) > 1:
                    state["execution_state"] = "busy"
            r.body = json.dumps(state).encode()
        return r

    monkeypatch.setattr(wire,"request",reply)
    if conflict == "close_lost":
        def close(self):
            site.connected=False
            raise TimeoutError()
        monkeypatch.setattr(server_client._WsDefault.connect,"close",close)
    with pytest.raises(Exception) as exc:
        outcome = run(site)
        if conflict == "busy_before_model":
            session.dispatch(request(site, "predict", outcome["ticket"]))
    assert isinstance(exc.value, plans.Blocked) or isinstance(exc.value, server_client.KernelConnectionError)
    assert [op for op, _ in site.writes] == ["PUT", "PUT", "POST"]
    assert session.interrupted() and not session._active
    assert len(site.sent) == int(conflict != "own_count")


@pytest.mark.parametrize("change", ["hardlink", "extra_dir", "shard_ref", "same_size_during_copy",
                                    "mutated_after_config", "load_copy_changed"])
def test_load_only_verified_files(tmp_path, monkeypatch, change):
    import os
    import sys
    from backend import workspace_worker as worker
    monkeypatch.chdir(tmp_path)
    source = tmp_path/"snapshot"
    source.mkdir()
    spec = model()
    for name in spec["files"]:
        (source/name).write_bytes(b"abcde")
    weight = source/"model.safetensors"
    if change == "hardlink":
        os.link(weight,tmp_path/"alias")
    if change == "extra_dir":
        (source/"other").mkdir()
    if change == "shard_ref":
        index = source/"model.safetensors.index.json"
        raw = b'{"weight_map":{"head":"../other.safetensors"}}'
        index.write_bytes(raw)
        spec["files"][index.name] = dict(bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    if change == "same_size_during_copy":
        original = os.open
        def rebound(path, *args, **kwargs):
            if path == weight:
                temp = tmp_path/"new"
                temp.write_bytes(b"other")
                temp.replace(weight)
            return original(path, *args, **kwargs)
        monkeypatch.setattr(os,"open",rebound)
    calls=[]
    def loader(stage):
        def invoke(path, **kw):
            calls.append(stage)
            assert path != source and (path/weight.name).read_bytes()==b"abcde"
            if change=="mutated_after_config":
                weight.write_bytes(b"other")
                assert (path/weight.name).read_bytes()==b"abcde"
            if change=="load_copy_changed":
                # Simulate a different process replacing the private directory.
                path.rename(tmp_path/"displaced")
                path.mkdir()
            return SimpleNamespace()
        return SimpleNamespace(from_pretrained=invoke)
    monkeypatch.setitem(sys.modules,"transformers",SimpleNamespace(AutoConfig=loader("config"),
        AutoTokenizer=loader("tokenizer"),AutoModelForCausalLM=loader("model")))
    with pytest.raises((ValueError,OSError)):
        worker.load(dict(directory=tmp_path.name, model=spec, cutoff=int(time.time())+100))
    assert calls == (["config"] if change in ("mutated_after_config","load_copy_changed") else [])
