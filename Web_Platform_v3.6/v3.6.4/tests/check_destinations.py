"""Offline, fabricated keys and two temporary loopback receivers. Never emit credentials."""
import json
import pytest
from backend import runner_bridge as bridge
from conftest import MockModelServer,wait_job
from test_backend_v31 import base_payload,reply_text
from audit_routes import auth
from utt import config_schema as cs

@pytest.fixture
def peers(tmp_path,monkeypatch,mock_model):
    old=mock_model
    old.url=old.url.replace("/v1/","/maple/a9/")
    new=MockModelServer()
    new.url=new.url.replace("127.0.0.1","localhost").replace("/v1/","/quartz/s4/")
    try:
        preset=tmp_path/"profile.json"
        item=dict(id="harbour",model_mode="api",api_auth="x-api-key",api_key_env="MAPLE_AUDIT_API_KEY",
                  model="maple/echo:11",endpoint=old.url)
        preset.write_text(json.dumps([item]))
        monkeypatch.setattr(bridge,"MODEL_PRESETS_FILE",preset)
        monkeypatch.setenv("UTT_MODEL_PRESETS",str(preset))
        monkeypatch.setenv(item["api_key_env"],"synthetic-only-maple-r2")
        yield old,new,item
    finally:new.close()

@pytest.mark.parametrize("field,profile,phase",[
    ("endpoint",False,1),("api_endpoint",True,1),("endpoint",True,1),("endpoint",True,3)])
def test_destination(client,project_copy,tmp_path,peers,field,profile,phase):
    a,b,preset=peers
    model="quartz/marble:27"
    kb="synthetic-only-quartz-r2"
    root=tmp_path/"runs"
    def submit(payload):
        result=client.post("/api/runs/start",json=payload)
        if result.status_code==200:
            job=wait_job(client,result.json()["id"])
            return result.status_code,job["status"],(job.get("result") or {}).get("experiment")
        return result.status_code,"refused",None
    if phase==3:
        a.push(dict(stream=True,model=preset["model"],content=reply_text()))
        status,state,baseline=submit(base_payload(project_copy,a,root,api_auth="x-api-key",api_key_env=preset['api_key_env'],api_key="",model=preset["model"]))
        assert status==200 and state=="succeeded" and len(a.requests)==1
        folder=next(root.rglob(baseline))
        payload=dict(runs_dir=str(folder.parent),baseline_run=baseline,strict_single_variable=False,
                     overrides=dict(endpoint=b.url,model=model),api_key=kb,variant="ScopeP3")
    else:
        payload=base_payload(project_copy,b,root,api_auth="x-api-key",api_key=kb,model=model)
        del payload["api_endpoint"],payload["api_key_env"]
        payload[field]=b.url
        assert ("api_endpoint" in payload)+("endpoint" in payload)==1
    if profile:payload["model_preset"]=preset["id"]
    for server in (a,b):server.push(dict(stream=True,model=model,content=reply_text()))
    before=len(a.requests)
    pre=client.post('/api/preflight',json=payload)
    obj=pre.json()
    effective=(obj.get("info") or {}).get("endpoint")
    assert len(a.requests)==before and not b.requests
    code,state,name=submit(payload)
    observations=[]
    for label,rows in [("A",a.requests[before:]),("B",b.requests)]:
        for row in rows:
            observations.append(dict(receiver=label,path=row["path"],model=row["body"]["model"],
                                     received_B_key=auth(row)=={"x-api-key":kb},has_project="src/calc.py" in str(row["body"])))
    result=dict(phase=phase,field=field,using_preset=profile,explicit_target="B",
        preflight_ok=obj.get("ok"),preflight_target="A" if effective==a.url else "B" if effective==b.url else "missing",
        status=code,job=state,wire=observations)
    print("TARGET",json.dumps(result))
    (tmp_path/"receiver.json").write_text(json.dumps(result,indent=2))
    assert len(a.requests)==before, "non-selected preset received a request"
    if code in (400,422):
        assert profile and not b.requests
    else:
        assert code==200 and state=="succeeded" and len(b.requests)==1
        assert observations[0]["received_B_key"] and observations[0]["has_project"]

def test_mapping_change(peers):
    old,new,p=peers
    p.update(api_mapping=dict(request={"model":"v1.name"}))
    base=dict(p,api_policy=dict(rates=dict(input=9,output=12,currency="CAD")))
    for change in [dict(api_mapping=None),dict(api_mapping=dict(request={"model":"v2.name"})),
                   dict(endpoint=old.url.replace("/maple/","/fir/")),dict(api_auth="api-key")]:
        cfg,source=cs.resolve_inheritance(base,change,credential_preset=p)
        assert cfg["api_key_env"]=="" and not (cfg["api_policy"] or {}).get("rates")
    cfg,source=cs.resolve_inheritance(base,{"temperature":0.1},credential_preset=p)
    assert cfg["api_key_env"]==p["api_key_env"] and source["api_key_env"]["source"]=="preset"
    assert not old.requests and not new.requests
    print("mapping, protocol, path, auth reset. unchanged target retains its own binding")

