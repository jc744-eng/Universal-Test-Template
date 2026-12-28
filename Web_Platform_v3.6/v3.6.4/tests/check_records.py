"""R2: new loopback controls for model identity and disputed historical call IDs."""
import json
from copy import deepcopy
from pathlib import Path
import pytest
from playwright.sync_api import sync_playwright,expect
from backend import runner_bridge as bridge,v35_service as v35
from test_api_evidence import send
from test_entries import local_site
from conftest import TEMPLATE,wait_job
from test_backend_v31 import base_payload,reply_text
from utt import model_lab as ml
from decimal import Decimal
MODEL="Larch/lane:5"
ALIAS="Larch/lane-5-r20"
KEY="synthetic-larch-001"
RATES={"rates":dict(input=1,output=11,currency="CHF")}
def seed(server):
    server.push(dict(content=reply_text(),model=ALIAS,usage=dict(prompt_tokens=14,completion_tokens=3,
                     total_tokens=17,actual_cost=0.125,currency="CHF")))

@pytest.fixture
def row(mock_model,tmp_path):
    mock_model.url=mock_model.url.replace("/v1/","/relay-k/spruce/")
    seed(mock_model)
    rec=send(mock_model,model=MODEL,api_auth="x-api-key",api_key=KEY,temperature=0.15,
             api_policy=RATES,reply_path=tmp_path/"answer.txt")["record"]
    assert rec["requested_model"]==MODEL and rec["response_model"]==ALIAS and rec["status"]=="ok"
    assert len(mock_model.requests)==1
    yield rec
    assert len(mock_model.requests)==1

def store(tmp_path,row,rows):
    folder=tmp_path/"demo"
    att=folder/"attempts"/"run-123"
    att.mkdir(parents=True)
    summary=dict(settings=deepcopy(row["params"]),prompt_sha256=row["prompt_sha256"],model_reply_sha256=row["raw_reply_sha256"])
    (att/"execution_summary.json").write_text(json.dumps(summary))
    (folder/"run.json").write_text(json.dumps(summary["settings"]))
    path=folder/"model_calls.json"
    path.write_text(json.dumps(dict(calls=rows)))
    return path

def observe(client,path):
    before=path.read_bytes()
    r=client.get("/api/runs/demo/api-evidence",params={"runs_dir":str(path.parent.parent)})
    assert r.status_code==200 and not any(x in r.text for x in (KEY,MODEL,ALIAS,"127.0.0.1","private-prompt-text"))
    ex=r.json()
    detail=bridge._call_log_summary(path.parent)
    totals=v35._tokens_and_time(path.parent)
    comp=bridge._temperature_evidence(path.parent,"run-123")
    assert before==path.read_bytes()
    report=dict(kept=ex["retained"],raw=ex["retained_rows"],duplicates=ex["duplicate_ids"],disputed=ex["disputed_ids"],
                actual=[i["cost"]["actual"] for i in ex["calls"]],lifetime=ex["total_calls"],warning=ex["warning"],
                detail_count=detail["count"],aggregate_count=totals["model_calls"],aggregate_tokens=totals["total_tokens"],
                comparison=comp["evidence_warning"])
    print("RESULT",json.dumps(report,ensure_ascii=False))
    (path.parent/"observed.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
    (path.parent/"export.json").write_bytes(r.content)
    assert detail["count"]==ex["retained"]
    return ex,detail,totals,comp

@pytest.mark.parametrize("case",["order","status","missing-status","bool-count"])
def test_duplicate(client,tmp_path,row,case):
    copy=deepcopy(dict(reversed(list(row.items()))))
    if case in ("status","missing-status"):
        if case=="status":copy["status"]="error"
        else:del copy["status"]
        for k in ("usage","api_evidence","wire"):
            if k=="usage":copy[k]["cost"]["actual_charge"]=2
            if k=="api_evidence":copy[k]["cost"]["actual"]=2
            if k=="wire":copy[k]["reported_usage"]["actual_cost"]=2
    if case=="bool-count":copy["attempt_no"]=True
    path=store(tmp_path,row,[row,copy,row])
    saved=path.read_bytes()
    ex,detail,totals,comp=observe(client,path)
    assert not comp["request_protocol"] and comp["evidence_warning"]
    with pytest.raises(ValueError):ml.record_call(path,dict(row,call_id="extra"))
    assert path.read_bytes()==saved
    if case=="order":
        assert ex["retained"]==ex["total_calls"]==1 and totals["total_tokens"]==17
        assert ex["calls"][0]["cost"]["actual"]==0.125
    else:
        assert totals["model_calls"]==0 and totals["total_tokens"]==0
        assert ex["retained"]==0 and ex["disputed_ids"]==1 and ex["total_calls"] is None

@pytest.mark.parametrize("case",["alias","telemetry","usage","protocol","multi"])
def test_identity(client,tmp_path,row,case):
    rec=deepcopy(row)
    if case=="telemetry":rec["telemetry"]["response_model"]="other/revision"
    if case=="usage":rec["usage"]["requested_model"]="other/request"
    if case=="protocol":rec["params"]["protocol"]="mapped-json"
    if case=="multi":
        rec["usage"]["requested_model"]="other/request"
        rec["params"]["api_auth"]="api-key"
        rec["params"]["temperature"]=0.44
    path=store(tmp_path,row,[rec])
    ex,detail,totals,comp=observe(client,path)
    c,=ex["calls"]
    assert c==detail["calls"][0]["api_evidence"]
    print(case,c["conflict_fields"])
    if case=="alias":
        assert not c["evidence_conflict"] and c["model_sha256"]!=c["response_model_sha256"]
        assert Decimal(c["cost"]["estimate"])==Decimal("0.000047") and comp["request_protocol"]=="chat-completions"
    else:
        assert c["evidence_conflict"] and not c["request_sha256"] and not c["endpoint_sha256"]
        assert c["cost"]["estimate"] is None and c["cost"]["actual"]==0.125 and c["tokens"]["total_tokens"]==17
        assert not comp["request_protocol"]
        if case=="multi":assert {"auth","requested_model","configured_temperature"}<=set(c["conflict_fields"])

def test_browser_warnings(client,local_site,project_copy,mock_model,tmp_path,monkeypatch):
    seed(mock_model)
    root=tmp_path/"runs"
    payload=base_payload(project_copy,mock_model,root,model=MODEL,api_key=KEY,api_auth="x-api-key",api_policy=RATES,stream=False)
    r=client.post("/api/runs/start",json=payload)
    assert r.status_code==200
    done=wait_job(client,r.json()["id"])
    assert done["status"]=="succeeded"
    folder=next(root.rglob(done["result"]["experiment"]))
    path=folder/"model_calls.json"
    original=path.read_bytes()
    monkeypatch.setattr(bridge,"discover_preset_runs_dirs",lambda:[dict(label="record",path=str(folder.parent))])
    out=TEMPLATE/"evidence"/"r2checks"/tmp_path.parents[1].name
    out.mkdir(parents=True)
    print("screens",out)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            for kind in ("exact","contradiction","identity"):
                data=json.loads(original)
                item=data["calls"][0]
                if kind=="identity":item["params"]["model"]="wrong/orchid"
                else:
                    extra=deepcopy(item)
                    if kind=="contradiction":extra["usage"]["cost"]["actual_charge"]=5
                    data["calls"].append(extra)
                raw=json.dumps(data).encode()
                path.write_bytes(raw)
                p=browser.new_page(viewport=dict(width=1430,height=960))
                p.set_default_timeout(9000)
                p.goto(local_site+"/#/experiments",wait_until="networkidle")
                p.locator("tr.clickable").first.click()
                p.locator(".tab-btn").filter(has_text="模型调用与用量").click()
                pane=p.get_by_test_id("api-evidence")
                if kind=="identity":
                    expect(pane.get_by_role("alert")).to_contain_text("请求模型")
                    expect(pane).not_to_contain_text("0.000047")
                else:
                    expect(p.locator("main")).to_contain_text("重复调用编号")
                    if kind=="contradiction":
                        expect(p.locator("main")).to_contain_text("累计次数未知")
                        expect(pane).to_have_count(0)
                    else:expect(pane).to_have_count(1)
                p.screenshot(path=str(out/(kind+".png")),full_page=True)
                assert path.read_bytes()==raw and len(mock_model.requests)==1
                print("UI",kind,"cards",pane.count())
                p.close()
        finally:browser.close()

