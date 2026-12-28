"""Synthetic services only. Credentials, paths and model identities are fabricated."""
import hashlib,json
from pathlib import Path
import pytest
from conftest import MockModelServer,wait_job
from test_backend_v31 import base_payload,reply_text
from backend import runner_bridge as bridge
from utt import model_lab as ml
import run_experiment as cli

A="Glade/Canopy:2";B="Glade/Moss:19"
KA="offline-a-only-371";KB="offline-b-only-849"
VAR="GLADE_DEMO_API_KEY"
def digest(s):return hashlib.sha256(s.encode()).hexdigest()
def auth(req):
    return {k.lower():v for k,v in req["headers"].items() if k.lower() in ["api-key","x-api-key","authorization"]}
def push(peer,model):
    peer.push(dict(stream=True,model=model,content=reply_text(),usage={"prompt_tokens":13,"completion_tokens":7,"total_tokens":20}))
@pytest.fixture
def pair(client,project_copy,mock_model,tmp_path,monkeypatch):
    a=mock_model
    a.url=a.url.replace('/v1/','/a/leaf/v2/')
    b=MockModelServer()
    b.url=b.url.replace('127.0.0.1','localhost').replace('/v1/','/zone77/seed/')
    try:
        preset=tmp_path/'seed.json'
        preset.write_text(json.dumps([dict(id='oak',model_mode='api',endpoint=a.url,api_auth="api-key",api_key_env=VAR,model=A)]))
        monkeypatch.setattr(bridge,"MODEL_PRESETS_FILE",preset)
        monkeypatch.setenv("UTT_MODEL_PRESETS",str(preset))
        monkeypatch.setenv(VAR,KA)
        assert bridge.get_presets()["presets"][0]["id"]=="oak"
        push(a,A)
        data=base_payload(project_copy,a,tmp_path/"runs",api_auth="api-key",api_key_env=VAR,api_key="",model=A,
            api_policy=dict(rates=dict(input=7,output=11,currency="GBP")))
        res=client.post("/api/runs/start",json=data)
        assert res.status_code==200,res.text[:200]
        done=wait_job(client,res.json()["id"])
        assert done["status"]=="succeeded",done.get("error")
        name=done["result"]["experiment"]
        folder=next((tmp_path/"runs").rglob(name))
        assert len(a.requests)==1 and auth(a.requests[0])=={"api-key":KA}
        frozen={f:f.read_bytes() for f in [folder/"run.json",folder/"model_calls.json",*folder.glob("attempts/*/inputs/run.json")]}
        req=dict(runs_dir=str(folder.parent),baseline_run=name,strict_single_variable=False)
        yield a,b,folder,req
        assert all(f.read_bytes()==x for f,x in frozen.items())
    finally:b.close()

def test_reprice(pair,client):
    a,b,folder,base=pair
    def exported(run):
        response=client.get("/api/runs/"+run+"/api-evidence",params={"runs_dir":str(folder.parent)})
        assert response.status_code==200
        assert all(s not in response.text for s in [a.url,b.url,KA,KB,VAR,A,B,str(folder)])
        return response.json()["calls"][0]
    first=exported(folder.name)
    assert first["cost"]["estimate"]=="0.000168"
    for i,(peer,changes,model,cred,amount) in enumerate([
        (a,dict(model=B),B,"",None),
        (b,dict(endpoint=b.url),A,KB,None),
        (b,dict(endpoint=b.url,model=B,api_policy=dict(rates=dict(input=2,output=19,currency="JPY"))),B,KB,"0.000159")]):
        push(peer,model)
        start=client.post('/api/runs/start',json=dict(base,variant='Cross'+str(i),overrides=changes,api_key=cred))
        assert start.status_code==200,start.text[:200]
        job=wait_job(client,start.json()['id'])
        assert job['status']=='succeeded',job.get('error')
        call=exported(job["result"]["experiment"])
        print("target",i,call["endpoint_sha256"],call["cost"])
        assert call["endpoint_sha256"]==digest(peer.url) and call["model_sha256"]==digest(model)
        assert auth(peer.requests[-1])=={'api-key':cred or KA}
        assert call["cost"]["estimate"]==amount and call["cost"]["actual"] is None
        if amount: assert call["cost"]["rates_per_million"]["currency"]=="JPY"
        assert exported(folder.name)==first
    assert len(a.requests)==len(b.requests)==2

@pytest.mark.parametrize("kind",["no-key","reserved","budget","preset","preset-auth"])
def test_denial(pair,client,kind):
    a,b,folder,req=pair
    changes=dict(endpoint=b.url,model=B)
    if kind=="reserved":changes["api_key_env"]="AUP_API_TOKEN"
    if kind=="budget":changes.update(api_policy=dict(limit=1),api_key_env=VAR)
    if kind=="preset-auth":changes["api_auth"]="x-api-key"
    if kind.startswith("preset"):req["model_preset"]="oak"
    push(b,B)
    res=client.post("/api/runs/start",json=dict(req,overrides=changes,variant="Reject"))
    status=wait_job(client,res.json()["id"])['status'] if res.status_code==200 else "refused"
    print(kind,res.status_code,status,"A",len(a.requests),"B",len(b.requests),"old_credential_used",any(KA in auth(r).values() for r in b.requests))
    assert len(a.requests)==1 and not b.requests and res.status_code in (400,422)

def test_cli_target(pair,monkeypatch):
    a,b,folder,req=pair
    observed=[]
    class Stop(Exception):pass
    def inventory(state):
        observed.append((state['endpoint']==b.url,state["api_key_env"]==VAR))
        raise Stop
    monkeypatch.setattr(cli,"_prepare_inventory",inventory)
    try:
        cli.run_practice3(dict(baseline_run=str(folder),strict_single_variable=False,preset="oak",
                             options=dict(endpoint=b.url,model=B)),dry_run=True)
    except (Stop,SystemExit) as e:print("CLI",type(e).__name__,"(new destination,old binding)",observed)
    assert not b.requests and not observed

