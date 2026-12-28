"""S4 acceptance driver. Only synthetic simulators, real browser jobs and local pytest."""
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import csv
import json
import time

import pytest
from playwright.sync_api import expect, sync_playwright
from backend import compute_fixtures, runner_bridge
from backend.budget_lab import bootstrap, serve, cli
from backend.offline_budget import digest, isolated
from backend.offline_lifecycle import latest, receipt, record
from backend.offline_settlement import Profile
from conftest import TEMPLATE
from test_entries import local_site
from test_s2_compute import inputs
from test_stage5_web import CASES, exercise


def sha(value):
    return sha256(value.encode()).hexdigest()


# Fixtures supply account-specific catalogue/login replies, never real profiles.
def identity(monkeypatch,subject):
    original=compute_fixtures.sample
    def sample(protocol,now):
        data=original(protocol,now)
        if "account" in data:
            data["account"]=subject
        else:
            data["data"]["tenant"]=subject
        return data
    monkeypatch.setattr(compute_fixtures,"sample",sample)


class BoundReplies(list):
    """Check the active allocation at HTTP receipt, before sending any fixture text."""
    def __init__(self,session):
        super().__init__()
        self.session=session

    def pop(self,index):
        s=self.session
        with s.lab.ledger.transaction() as db:
            t=latest(db,s.scope,s.op)
            assert t["resource"]=="running" and t["experiment"]=="not_run"
            item=receipt(db,t)
            assert item["resource"]=="running" and item["instance"]==t["instance"]
            assert t["owner"]==s.lab.ledger.budget.owner and t["ticket"]==s.ticket
            assert t["reason"]=="fixture_loaded"
            body=s.peer.requests[-1]["body"]
            assert body["model"]==s.model and len(s.peer.requests)==s.stage
            assert digest(body["model"])==t["snapshot"]["model"]
            assert t["cache"]==digest([t["owner"],t["snapshot"]["revision"]])
            assert set(t["snapshot"]["configured"])=={"temperature","max_tokens"}
            record(db,t,"web_request",wire=s.peer.body_digests[-1],sent_ns=str(time.time_ns()))
        return super().pop(index)


class Session:
    def __init__(self,browser,peer,out,bundle,selection,subject,model):
        self.browser,self.peer,self.out=browser,peer,out
        self.bundle,self.selection,self.subject,self.model=bundle,selection,subject,model
        self.stack=ExitStack()
        self.web=[]
        self.peer.queue=BoundReplies(self)

    def open(self,stage,selected):
        self.stage=stage
        request=inputs(self.bundle,int(time.time()))
        request["selection"]=self.selection
        request["budget"]["id"]=uuid4().hex
        self.config=dict(simulated=True,offers={"offer":request})
        self.lab=bootstrap(self.config)
        budget=self.lab.ledger.budget
        assert budget.subject==self.subject
        self.scope=budget.scope
        self.op="practice"+str(stage)
        self.lab.lifecycle.profile=Profile(model=self.model,revision=sha(self.model+"/fixture-v1"),
            framework="synthetic-http/1",**selected)
        self.server=self.stack.enter_context(serve(self.lab))
        self.tab=self.browser.new_page(viewport={"width":1320,"height":1120})
        self.stack.callback(self.tab.close)
        tab=self.tab
        tab.set_default_timeout(12000)
        tab.goto("http://"+self.server.authority)
        tab.locator("#op").fill(self.op)
        self.click("模拟预占","尚未派单")
        self.click("加入模拟队列","排队中")
        self.click("模拟启动","运行中")
        with self.lab.ledger.transaction() as db:
            task=latest(db,self.scope,self.op)
            self.ticket=task["ticket"]
            assert task["actual"]["id"]==self.selection
            assert bool(task["provider_operation"])==self.bundle
            assert task["creates"]==1 and task["origin"]=="lab"
            cache=digest([budget.owner,task["snapshot"]["revision"]])
            record(db,task,"fixture_loaded",cache=cache,loaded_ns=str(time.time_ns()))

    def click(self,label,target):
        self.tab.get_by_role("button",name=label,exact=True).click()
        expect(self.tab.locator(".job")).to_contain_text(target,timeout=12000)

    def close(self,stage,name,call,result,attempt,body):
        assert stage==self.stage and call["request_sha256"]==self.peer.body_digests[-1]
        assert call["model_sha256"]==sha(self.model) and result["valid"]
        assert call["status"]=="ok" and not call["evidence_conflict"]
        params={k:call["parameters"][k] for k in ("temperature","max_tokens")}
        sent={k:v["requested"] for k,v in params.items()}
        assert all(body[k]==v for k,v in sent.items())
        assert call["simulated"] is True and call["cost"]["source"]=="fixture"
        confirmed={k:v["confirmed"] for k,v in params.items() if v["confirmed"] is not None}
        prompt=body["messages"][-1]["content"]
        proof=dict(passed=result["passed"],line_covered=result["line_covered"],
                   line_total=result["line_total"],killed=result["mutation_scores"][0]["killed"],
                   survived=result["mutation_scores"][0]["survived"])
        with self.lab.ledger.transaction() as db:
            t=latest(db,self.scope,self.op)
            assert t["snapshot"]["configured"]=={k:v["configured"] for k,v in params.items()}
            assert t["reason"]=="web_request" and t["wire"]==call["request_sha256"]
            assert receipt(db,t)["resource"]=="running"
            evidence=dict(execution=digest([name,attempt.name]),experiment_id=sha(name),
                call_id=call["call_id_sha256"],prompt_digest=sha(prompt),sent=sent,
                confirmed=confirmed or None,outcome="succeeded",reason=None,
                test_result=proof,result_digest=digest(result),loaded_ns=t["loaded_ns"],
                sent_ns=t["sent_ns"],finished_ns=str(time.time_ns()))
            record(db,t,"web_evaluated",experiment="succeeded",call=evidence)
        del self.lab.lifecycle.profile
        self.tab.locator("#refresh").click()
        expect(self.tab.locator(".job")).to_contain_text("模拟成功")
        self.click("停止模拟实例","已停未结清")
        self.click("核对模拟账单","模拟已结清")
        base=self.out/f"cloud-{stage}"
        for selector,suffix in (("#save",".json"),("#csv",".csv")):
            with self.tab.expect_download() as save:
                self.tab.locator(selector).click()
            save.value.save_as(str(base.with_suffix(suffix)))
        self.tab.screenshot(path=str(base.with_suffix(".png")),full_page=True)
        report=json.loads(base.with_suffix(".json").read_bytes())
        assert report==cli(self.server,{"action":"report"})==bootstrap(self.config).handle({"action":"report"})
        row,=report["snapshots"]
        env,=report["environments"]
        assert env["schema"]=="utt.environment/1" and env["simulated"] is True
        assert env["research_eligible"] is env["can_apply"] is False
        assert env["parameters"]=={k:row[k] for k in ("configured","sent","confirmed")}
        assert env["hardware"]["actual"]==row["actual"] and row["actual"]
        assert env["billing"]["unit"]==row["unit"] and env["billing"]["amount"]==row["amount"]
        for key,value in env["links"].items():
            assert row[key]==value and value
        assert env["model"]["revision_sha256"]==row["revision"]
        assert env["sha256"]==digest({k:v for k,v in env.items() if k!="sha256"})
        previous=None
        assert len(env["stages"])==len(report["history"])
        for step,event in zip(env["stages"], report["history"]):
            assert step["previous"]==previous and step["event_sha256"]==digest(event)
            previous=step["sha256"]
            assert previous==digest({k:v for k,v in step.items() if k!="sha256"})

        assert row["test_result"]==proof and row["closure"] and row["ticket"]==self.ticket
        with base.with_suffix(".csv").open(encoding="utf-8-sig",newline="") as f:
            exported,=csv.DictReader(f)
        for k,v in row.items():
            assert (exported[k] if type(v) is str else json.loads(exported[k]))==v
        self.web.append(row["ticket"])
        self.stack.close()
        if stage==3:
            assert len(set(self.web))==3 and not self.peer.queue
            self.peer.queue=[]  # Separate local CLI controls after all browser sessions closed.


@pytest.mark.parametrize("account",["a","b","c"])
@pytest.mark.parametrize("case",list(CASES))
@pytest.mark.parametrize("size",[0,1])
def test_cloud_matrix(account,case,size,local_site,mock_model,tmp_path,monkeypatch):
    isolated()
    bundle=account=="c"
    selection=(("small","large") if bundle else ("A24-1","A48-1"))[size]
    subject="synthetic-"+account
    identity(monkeypatch,subject)
    model="synthetic/"+("quartz-17" if (case==list(CASES)[0]) != (account=="b") else "kestrel-52")
    # The isolated driver owns this exact workspace and supplies all replies.
    # Mark only these two roots, including the separate CLI control.
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    for base in (runs, tmp_path/"cli-runs"):
        (isolated()/("fixture-"+sha(str(base.resolve())))).write_bytes(b"synthetic-model-v1")
    out=TEMPLATE/"evidence"/"s4"/tmp_path.parents[1].name/f"{account}-{case}-{size}"
    out.mkdir(parents=True,exist_ok=False)
    print("SIMULATED",out,flush=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport=dict(width=1450,height=940))
        page.set_default_timeout(15000)
        errors=[]
        page.on("pageerror",lambda exc:errors.append(str(exc)))
        session=Session(browser,mock_model,out,bundle,selection,subject,model)
        try:
            exercise(page,local_site,mock_model,tmp_path,"chat-completions",case,model,out,session)
            assert not errors and len(mock_model.requests)==6
            (out/"complete.json").write_text(json.dumps(dict(simulated=True,source="offline_budget_simulation",
                tickets=session.web,web=3,cli=3,account=account,case=case,selection=selection)))
        finally:
            session.stack.close()
            browser.close()

@pytest.mark.parametrize("bundle",[False,True])
def test_foreign_session(bundle,monkeypatch):
    """Same operation, budget ID and model. Never share owner, ticket or cache."""
    isolated()
    req=inputs(bundle,int(time.time()))
    req["budget"]["id"]=uuid4().hex
    actors=[]
    for subject in ("first","second"):
        with monkeypatch.context() as m:
            identity(m,subject)
            # Session restore metadata belongs to one identity. The identical
            # startup key must fail closed after an account switch.
            config=dict(simulated=True,offers={"same":req})
            if actors:
                with pytest.raises(ValueError):
                    bootstrap(config)
                config=dict(simulated=True,offers={"alternate":req})
            lab=bootstrap(config)
            q,=lab.quotes.values()
            cmd=dict(operation="same",intent=q.fingerprint,scope=q.scope)
            lab.handle(dict(action="reserve",operation="same",intent=q.fingerprint,quote=q.key))
            for action in ("dispatch","start"):
                task=lab.handle(dict(cmd,action=action))["task"]
            actors.append((lab,cmd,task))
    for i,(lab,cmd,t) in enumerate(actors):
        other,foreign,u=actors[1-i]
        assert t["owner"]!=u["owner"] and t["ticket"]!=u["ticket"]
        assert t["snapshot"]["revision"]==u["snapshot"]["revision"]
        assert digest([t["owner"],t["snapshot"]["revision"]])!=digest([u["owner"],u["snapshot"]["revision"]])
        before=lab.ledger.report()
        for action in ("recover","stop","reconcile","experiment","start"):
            with pytest.raises(ValueError):
                lab.handle(dict(foreign,action=action))
        assert before==lab.ledger.report() and u["ticket"] not in json.dumps(before)
        for action in ("stop","reconcile"):
            lab.handle(dict(cmd,action=action))
