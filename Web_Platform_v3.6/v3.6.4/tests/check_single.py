"""SINGLE-01 audit. Non-project inputs, no remote calls, fabricated costs."""
import json,hashlib
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest
from playwright.sync_api import expect
from test_single_inference import page,local_site,peer,grant,post,settings,fill,send
from backend import single_inference as single,config

def sample(url):
    return dict(settings(url.replace('/custom/','/lagoon/v8/')),model="Blue/Estuary:4",auth="api-key",
                key="synthetic-only-tide-000",prompt="只回答数字三。",rates=dict(input=4,output=8,currency="NZD"))

def reply(opts,kind):
    usage=dict(prompt_tokens=9,completion_tokens=4,total_tokens=13,actual_cost=0.375,currency="NZD")
    data=dict(model="Blue/Estuary-r2",choices=[dict(message=dict(role="assistant",content="three"),
              finish_reason="length" if kind=="length" else "stop")])
    if kind=="empty":data["choices"][0]["message"]["content"]=""
    if kind=="error":data=dict(error=dict(message="synthetic error"))
    if kind!="none":data.update(usage=usage)
    opts.update(body=json.dumps(data).encode(),status=422 if kind=="error" else 200)

def check(row,seen,s,kind,path):
    assert len(seen)==1 and row["request_sha256"]==hashlib.sha256(seen[0]).hexdigest()
    assert row["counts"]==dict(non_generation=0,transport=1,sent=1,peer=1)
    assert row["success"]==(kind in ("ok","none")) and row["billing_confirmed"] is False
    assert row["simulated"] and row['http_status']==(422 if kind=="error" else 200)
    assert json.loads(seen[0])["messages"]==[dict(role="user",content=s["prompt"])]
    raw=json.dumps(row,ensure_ascii=False)
    assert all(v not in raw for v in (s["prompt"],s["key"],s["model"],s["endpoint"],"synthetic error","three"))
    path.write_text(raw,encoding="utf8")
    result=row.get("result") or {}
    counts=result.get("tokens",{})
    cost=result.get("cost",{})
    print("OUTCOME",kind,row["state"],row["counts"],counts.get("total_tokens"),cost.get("actual"),cost.get("currency"))
    if kind=="none":
        assert counts.get("total_tokens") is None and cost.get("actual") is None and cost.get("estimate") is None
    else:
        assert (counts.get("total_tokens"),cost.get("actual"),cost.get("currency"))==(13,0.375,"NZD")

@pytest.mark.parametrize("kind",["ok","none","length","empty","error"])
def test_observed_billing(client,peer,kind,tmp_path):
    url,seen,opts=peer
    s=sample(url)
    reply(opts,kind)
    grant1=grant(client,s)
    assert not seen
    first=post(client,"send",**grant1)
    first.pop("answer",None)
    saved=post(client,"status",id=grant1["id"])
    assert first==saved==post(client,"send",**grant1)
    check(saved,seen,s,kind,tmp_path/"receipt.json")

@pytest.mark.parametrize("kind",["ok","length"])
def test_web_report(page,peer,kind,tmp_path):
    tab,api=page
    url,seen,opts=peer
    s=sample(url)
    reply(opts,kind)
    fill(tab,s)
    assert not seen
    send(tab)
    expect(tab.get_by_test_id("state")).to_have_text("已取得有效回答" if kind=="ok" else "未取得有效回答")
    tab.reload(wait_until="networkidle")
    expect(tab.get_by_text("导出脱敏回执")).to_be_visible()
    assert [u.rsplit("/",1)[1] for u in api]==["preview","send","status"]
    with tab.expect_download() as downloaded:
        tab.get_by_text("导出脱敏回执").click()
    row=json.loads(downloaded.value.path().read_bytes())
    tab.screenshot(path=str(tmp_path/"screen.png"),full_page=True)
    check(row,seen,s,kind,tmp_path/"export.json")

@pytest.mark.parametrize("code",[308,422,503])
def test_no_fallback(client,peer,mock_model,code):
    url,seen,opts=peer
    s=sample(url)
    opts.update(status=code,redirect=mock_model.url,body=b'{"error":{"code":"unsupported_parameter","param":"temperature"}}')
    g=grant(client,s)
    r=post(client,"send",**g)
    assert r==post(client,"send",**g) and not r["success"] and len(seen)==1 and not mock_model.requests
    assert r["http_status"]==code and r["counts"]==dict(non_generation=0,transport=1,sent=1,peer=1)
    print("NO_FALLBACK",code,len(seen),len(mock_model.requests))

def test_cancel_race(client,peer):
    url,seen,opts=peer
    reply(opts,"ok")
    g=grant(client,sample(url))
    gate=Barrier(6)
    def invoke(i):
        gate.wait(timeout=10)
        return post(client,"cancel" if i%2==0 else "send",**g)
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses=list(pool.map(invoke,range(6)))
    r=post(client,"send",**g)
    assert r==post(client,"status",id=g["id"])
    assert (r["state"],len(seen)) in (("revoked",0),("ok",1))
    assert sum("answer" in x for x in responses)==len(seen)
    print("CANCEL_RACE",r["state"],len(seen))

def test_other_sandbox_and_bound_key(client,peer,monkeypatch):
    url,seen,opts=peer
    s=sample(url)
    g=grant(client,s)
    with monkeypatch.context() as m:
        m.setattr(single.sys,"_utt_offline_ready",False)
        assert post(client,"send",**g)["state"]=="revoked"
    assert post(client,"send",**g)["state"]=="revoked"
    ext=post(client,"preview",settings=dict(s,endpoint="https://reef.invalid/lab/chat/completions",
             rates=dict(input=0,output=0,currency="AUD")))
    assert ext["state"]=="blocked" and not ext["ticket"] and not seen
    print("RECHECK revoked; unknown remote with zero estimate blocked")

