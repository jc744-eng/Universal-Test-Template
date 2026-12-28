"""Wire-level local inference, using ephemeral loopback services only."""
import json
import pytest
from utt import model_lab as ml, config_schema as cs
from test_backend_v31 import base_payload, reply_text
from conftest import wait_job, TEMPLATE
from test_entries import local_site
from playwright.sync_api import sync_playwright, expect

KEY = "synthetic-local-secret-948"
MODEL = "experimental/Delta-47"
AUTH = {"none":None,"bearer":"authorization","api-key":"api-key","x-api-key":"x-api-key"}


def setup(peer, protocol, kind, stream=False):
    native = protocol=="ollama"
    endpoint = peer.url.replace("/v1/chat/completions","/api/chat" if native else "/custom/v7/chat/completions")
    return dict(model_mode="local", model=MODEL, endpoint=endpoint, local_protocol=protocol, stream=stream,
                api_auth=kind, api_key=KEY if kind!="none" else "",temperature=0.34,max_tokens=2048)


def queue(peer, protocol, stream=False):
    if protocol=="ollama":
        peer.push({"json_body":{"model":MODEL,"message":{"content":reply_text()},"done":True}})
    else:
        peer.push(dict(content=reply_text(),model=MODEL,stream=stream))


def verify(sent, protocol, kind, stream):
    headers={k.lower():v for k,v in sent["headers"].items()}
    assert set(headers)&{"api-key","x-api-key","authorization"} == ({AUTH[kind]} if kind!="none" else set())
    if kind!="none":
        assert headers[AUTH[kind]] == ("Bearer " if kind=="bearer" else "")+KEY
    body=sent["body"]
    assert body["model"]==MODEL and body["stream"] is stream
    if protocol=="ollama":
        assert sent["path"]=="/api/chat" and body["format"]=="json"
        assert body["options"]["num_predict"]==2048 and body["options"]["temperature"]==0.34
    else:
        assert sent["path"]=="/custom/v7/chat/completions"
        assert body["max_tokens"]==2048 and body["temperature"]==0.34


@pytest.mark.parametrize("kind",AUTH)
@pytest.mark.parametrize("protocol,stream",[("ollama",False),("chat-completions",False),("chat-completions",True)])
def test_wire(mock_model,kind,protocol,stream):
    args=setup(mock_model,protocol,kind,stream)
    queue(mock_model,protocol,stream)
    result=ml.call_model(prompt="fixture",**args)
    assert result["text"]==reply_text() and KEY not in str(result)
    sent,=mock_model.requests
    verify(sent,protocol,kind,stream)


@pytest.mark.parametrize("overrides",[
    dict(local_protocol=None),dict(local_protocol="other"),dict(local_protocol="chat-completions"),
    dict(stream=True),dict(endpoint="http://example.invalid/api/chat"),dict(endpoint="http://localhost:0/api/chat"),
    dict(api_auth="none"),dict(api_key=""),dict(api_policy={"limit":1}),dict(api_auth="signature"),
    dict(api_key_env="AUP_API_TOKEN"),dict(capabilities={"supports_temperature":False})])
def test_reject(mock_model,overrides):
    args=setup(mock_model,"ollama","bearer")
    args.update(overrides)
    with pytest.raises((ValueError, ml.ModelCallError)):
        ml.call_model(prompt="fixture",**args)
    assert not mock_model.requests


@pytest.mark.parametrize("protocol",["ollama","chat-completions"])
@pytest.mark.parametrize("status",[302,401,422,503])
def test_failed(mock_model,protocol,status):
    mock_model.push(dict(status=status,json_body={"error":KEY}))
    with pytest.raises(ml.ModelCallError) as e:
        ml.call_model(prompt="fixture",**setup(mock_model,protocol,"x-api-key"),max_retries=2)
    assert len(mock_model.requests)==1 and KEY not in str(e.value)


@pytest.mark.parametrize("protocol",["ollama","chat-completions"])
def test_job(client,mock_model,project_copy,tmp_path,protocol):
    runs=tmp_path/"runs"
    args=setup(mock_model,protocol,"x-api-key")
    args["local_endpoint"]=args.pop("endpoint")
    queue(mock_model,protocol)
    payload=base_payload(project_copy,mock_model,runs,**args)
    payload.pop("api_endpoint")
    resp=client.post("/api/runs/start",json=payload)
    assert resp.status_code==200,resp.text
    done=wait_job(client,resp.json()["id"])
    assert done["status"]=="succeeded",str(done)[-900:]
    sent,=mock_model.requests
    verify(sent,protocol,"x-api-key",False)
    folder=next(runs.rglob(done["result"]["experiment"]))
    snap,=folder.glob("attempts/run-*/inputs/run.json")
    cfg=json.loads(snap.read_text("utf-8-sig"))
    assert cfg["local_protocol"]==protocol and cfg["api_auth"]=="x-api-key"
    assert cfg["ollama_json"] is (protocol=="ollama")
    assert all(KEY.encode() not in p.read_bytes() for p in folder.rglob("*") if p.is_file())



def test_port_swap_without_real_service(mock_model,monkeypatch):
    """Route the historical port into this fixture, never contact a user service."""
    import socket
    connect=socket.create_connection
    seen=[]
    def fake_destination(address,*args,**kwargs):
        assert address[0]=="127.0.0.1" and address[1] in (11434,mock_model.port)
        seen.append(address[1])
        return connect(("127.0.0.1",mock_model.port),*args,**kwargs)
    monkeypatch.setattr(socket,"create_connection",fake_destination)
    monkeypatch.setenv("HTTP_PROXY","http://example.invalid")
    for port in [11434,mock_model.port]:
        for protocol in ("chat-completions","ollama"):
            args=setup(mock_model,protocol,"none")
            path="/api/chat" if protocol=="ollama" else "/v1/chat/completions"
            args.update(endpoint=f"http://localhost:{port}"+path,model="blind/id-99")
            queue(mock_model,protocol)
            ml.call_model(prompt="test",**args)
            req=mock_model.requests[-1]
            assert req["path"]==path and req["body"]["model"]=="blind/id-99"
            assert ("options" in req["body"]) is (protocol=="ollama")
    assert seen==[11434,11434,mock_model.port,mock_model.port]


@pytest.mark.parametrize("protocol",["ollama","chat-completions"])
def test_echo_is_not_saved(mock_model,tmp_path,protocol):
    args=setup(mock_model,protocol,"bearer")
    path=tmp_path/"reply.txt"
    message={"content":KEY}
    mock_model.push({"json_body":{"message":message,"choices":[{"message":message}]}})
    with pytest.raises(ml.ModelCallError) as info:
        ml.call_model(prompt="test",reply_path=path,call_log_path=tmp_path/"calls.json",**args)
    assert KEY not in str(info.value)
    assert not any(KEY.encode() in p.read_bytes() for p in tmp_path.glob("*") if p.is_file())


def test_preset_binding(mock_model,monkeypatch):
    import run_experiment
    preset=setup(mock_model,"ollama","x-api-key")
    preset.update(id="local-one",api_key_env="TEST_LOCAL_SERVICE_KEY")
    preset.pop("api_key")
    monkeypatch.setattr(run_experiment.runner,"load_model_presets",lambda:[preset])
    cfg=run_experiment.apply_model_preset(dict(preset=preset["id"]))
    assert cfg["api_key_env"]=="TEST_LOCAL_SERVICE_KEY" and cfg["api_auth"]=="x-api-key"
    for change in (dict(local_endpoint=mock_model.url),dict(api_auth="api-key"),dict(local_protocol="chat-completions")):
        cfg=run_experiment.apply_model_preset(dict(preset=preset["id"],**change))
        assert not cfg.get("api_key_env")


def test_protocol_in_task_identity(mock_model):
    from backend.v35_service import _task_config_fingerprint_material
    cfg=setup(mock_model,"ollama","none")
    fingerprint=lambda x:_task_config_fingerprint_material(x,None)
    for change in (dict(local_protocol="chat-completions"),dict(api_auth="x-api-key"),dict(api_key_env="TEST_LOCAL_KEY")):
        assert fingerprint(cfg)!=fingerprint(dict(cfg,**change))
