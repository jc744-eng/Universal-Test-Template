import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
import requests
from playwright.sync_api import sync_playwright,expect
from backend import config,workspace_model
from backend.workspace_site import Demo,Session,serve
from workspace import assets

PASS="synthetic-access-123456"
PROMPT="One synthetic short input"

class TestDouble(Demo):
    model="alternate/ordinary-v8"
    def generate(self,prompt,limit,started):
        started()
        return "four",7,2,"stop"

def site(model=None):
    return Session(model or TestDouble(),PASS,time.monotonic()+60)

def pages():
    return assets(lambda n:(config.FRONTEND_DIST/n).read_bytes())

def authorize(s):
    p=s.operation("preview",dict(id=s.session,prompt=PROMPT,limit=12))
    return dict(confirmed=True,id=s.session,ticket=p["ticket"])

def test_overlap():
    s=site()
    with serve(s,pages()):
        ticket=authorize(s)
        def send(_):
            try:
                return s.operation("send",ticket)
            except ValueError:
                return None
        with ThreadPoolExecutor(6) as pool:
            replies=list(pool.map(send,range(12)))
        assert [r.get("answer") for r in replies if r]==["four"],s.snapshot()
        assert s.counts==dict(non_generation=0,transport=1,sent=1,peer=1,accepted=1,generation=1)
        assert s.receipt["request_sha256"]==s.receipt["received_sha256"]
        assert s.receipt["simulated"] and s.receipt["result"]["simulated"]
        assert s.receipt["settled_credits"] is None and not s.receipt["billing_confirmed"]
        assert not any(v in json.dumps(s.receipt) for v in [s.key,PASS,PROMPT,ticket["ticket"],"four"])

def test_workspace_confirmation_lifetime():
    s=site()
    with serve(s,pages()):
        for seconds in (30,210):
            s.deadline=time.monotonic()+seconds
            p=s.operation("preview",dict(id=s.session,prompt=PROMPT,limit=64))
            assert 0 < p["ticket_ttl_ms"] <= min(seconds,90)*1000
            s.ticket_end=time.monotonic()-1
            with pytest.raises(ValueError):
                s.operation("send",dict(confirmed=True,id=s.session,ticket=p["ticket"]))
        assert not any(s.counts.values())

def test_stale_and_changed():
    s=site()
    with serve(s,pages()):
        old=authorize(s)
        current=authorize(s)
        with pytest.raises(ValueError):s.operation("send",old)
        with pytest.raises(ValueError):s.operation("send",dict(current,endpoint="http://127.0.0.1:1"))
        s.deadline=time.monotonic()-1
        with pytest.raises(ValueError):s.operation("send",current)
        assert not any(s.counts.values())

@pytest.mark.parametrize("reason",["length","empty","exception"])
def test_invalid(reason):
    class Bad(Demo):
        def generate(self,*args):
            args[-1]()
            if reason=="exception":raise RuntimeError("sensitive")
            return (" " if reason=="empty" else "partial"),7,2,reason
    s=site(Bad())
    with serve(s,pages()):
        grant=authorize(s)
        r=s.operation("send",grant)
        assert "answer" not in r and not r["record"]["success"]
        assert "sensitive" not in str(r)
        assert s.counts["generation"]==1
        if reason=="length":
            assert r["record"]["measured_tokens"]["total_tokens"]==9
        with pytest.raises(ValueError):s.operation("send",grant)

def test_auth():
    s=site()
    with serve(s,pages()) as url:
        for key,origin in [(PASS,"https://other.invalid"),("bad",url.rstrip("/"))]:
            headers={"Origin":origin,"X-Workspace-Access":key}
            assert requests.post(url+"api/workspace/preview",json={},headers=headers,timeout=3).status_code==403
        assert requests.post(s.endpoint,json={},timeout=3).status_code==403
        assert requests.get(url+"api/health",timeout=3).status_code==404
        assert not any(s.counts.values())

@pytest.mark.parametrize("case",["invalid-limit","preview-expiry"])
def test_workspace_confirmation_form(case):
    s=site()
    s.deadline=time.monotonic()+240
    with serve(s,pages()) as url,sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,args=['--disable-gpu'])
        page=browser.new_page()
        page.set_default_timeout(5000)
        sent=[]
        page.on("request",lambda req:sent.append(req.url.rsplit("/",1)[-1]))
        page.clock.install()
        page.goto(url)
        page.get_by_label("工作区验证口令").fill(PASS)
        page.get_by_text("读取本次状态").click()
        expect(page.get_by_text("alternate/ordinary-v8")).to_be_visible()
        text=page.get_by_label("短输入")
        text.fill(PROMPT)
        cap=page.get_by_role("spinbutton")
        preview=page.get_by_role("button",name="核对本次请求")
        if case=="invalid-limit":
            for bad in ["65","0","-1","1.5",""]:
                cap.fill(bad)
                expect(preview).to_be_disabled(timeout=1200)
                expect(page.get_by_role("alert")).to_contain_text("1–64")
                expect(text).to_have_value(PROMPT)
            assert "preview" not in sent
        else:
            preview.click()
            page.get_by_role("checkbox").check()
            expect(page.get_by_text("确认发送一次")).to_be_enabled()
            page.clock.fast_forward(92000)
            expect(page.get_by_text("确认发送一次")).to_have_count(0,timeout=1500)
            expect(page.get_by_role("alert")).to_contain_text("已过期")
            expect(text).to_have_value(PROMPT)
            assert sent.count("preview")==1
        for valid in ["1","64"]:
            cap.fill(valid)
            preview.click()
            expect(page.get_by_role("checkbox")).not_to_be_checked()
            expect(page.get_by_text("确认发送一次")).to_be_disabled()
            page.get_by_text("返回修改").click()
            expect(text).to_have_value(PROMPT)
        assert "send" not in sent and not any(s.counts.values())
        browser.close()

def test_browser(tmp_path):
    s=site()
    with serve(s,pages(),prefix="/new-site/proxy/8000/") as url,sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page()
        page.set_default_timeout(5000)
        requests_seen=[]
        page.on("request",lambda r:requests_seen.append(r.url))
        page.goto(url)
        page.get_by_label("工作区验证口令").fill(PASS)
        page.get_by_text("读取本次状态").click()
        expect(page.get_by_text("alternate/ordinary-v8")).to_be_visible()
        page.get_by_role("textbox").fill(PROMPT)
        page.get_by_text("核对本次请求").click()
        page.get_by_role("checkbox").check()
        assert not any(s.counts.values())
        page.get_by_text("确认发送一次").click()
        expect(page.get_by_test_id("answer")).to_have_text("four")
        page.get_by_text("只查状态").click()
        page.reload()
        page.get_by_label("工作区验证口令").fill(PASS)
        page.get_by_text("读取本次状态").click()
        expect(page.get_by_text("已取得有效回答").first).to_be_visible()
        assert page.get_by_test_id("answer").count()==0
        with page.expect_download() as ev:
            page.get_by_text("导出脱敏回执").click()
        assert json.loads(ev.value.path().read_bytes())==s.snapshot()
        assert all(address.startswith(url) for address in requests_seen)
        assert sum(x.endswith("/send") for x in requests_seen)==s.counts["generation"]==1
        assert not page.evaluate("Object.keys(localStorage).length + Object.keys(sessionStorage).length")
        browser.close()

def test_no_implicit_download(tmp_path,monkeypatch):
    m=dict(repo="different/public",commit="1"*40,files={n:dict(bytes=2,sha256=hashlib.sha256(b"{}").hexdigest(),
                       blob="2"*40) for n in ["config.json","tokenizer_config.json","tokenizer.json","model.safetensors"]})
    monkeypatch.setattr(workspace_model,"get_public",lambda *a:pytest.fail("network"))
    with pytest.raises(RuntimeError,match="no_download"):
        workspace_model.stage(m,tmp_path,tmp_path/"cache",False)


def test_rejected_echo_preserves_measurements():
    s=site(Demo())
    with serve(s,pages()):
        preview=s.operation("preview",dict(id=s.session,prompt="demo",limit=5))
        state=s.operation("send",dict(id=s.session,ticket=preview["ticket"],confirmed=True))["record"]
        assert state["state"]=="invalid" and not state["success"]
        assert state["result"]["status"]=="error" and state["result"]["cost"]["partial"]
        assert state["measured_tokens"]["total_tokens"]==2


def test_replay_refused_and_session_change_between_check_and_post():
    import base64,secrets
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    s,other=site(),site()
    with serve(s,pages()),serve(other,pages()):
        iv=secrets.token_bytes(12)
        key=AESGCM(hashlib.pbkdf2_hmac("sha256",PASS.encode(),s.session.encode(),600000,32))
        content=json.dumps(dict(id=s.session,prompt=PROMPT,limit=5)).encode()
        packet=dict(id=s.session,iv=iv.hex(),body=base64.b64encode(key.encrypt(iv,content,b"preview")).decode())
        assert s.exchange("preview",packet)["body"]
        with pytest.raises(ValueError):s.exchange("preview",packet)
        with pytest.raises(ValueError):other.exchange("preview",packet)
        assert not any(s.counts.values()) and not any(other.counts.values())
