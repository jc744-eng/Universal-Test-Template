"""Separate synthetic log per case. Only unmodified loopback traffic provides the controls."""
import hashlib,json
from decimal import Decimal
from copy import deepcopy
import pytest
from backend import runner_bridge as bridge
from test_api_evidence import send
from test_backend_v31 import reply_text

def sha(s):return hashlib.sha256(s.encode()).hexdigest()
@pytest.mark.parametrize("case",["control","legacy","endpoint","params-endpoint","rate","call-id","model","response-model","auth","configured","wire-model","duplicate"])
def test_export(client,mock_model,tmp_path,case):
    endpoint=mock_model.url.replace('/v1/','/proof/edge/')
    target="Teal/Juniper-4"
    mock_model.push(dict(model=target,content=reply_text(),usage=dict(prompt_tokens=4,completion_tokens=2,total_tokens=6)))
    rec=send(mock_model,model=target,endpoint=endpoint,temperature=0.33,api_auth="api-key",api_key="offline-cedar-audit",
             api_policy=dict(rates=dict(input=8,output=14,currency="CAD")),reply_path=tmp_path/"answer.txt")["record"]
    assert rec["wire"]["request_values"]["model"]==mock_model.requests[0]["body"]["model"]==target
    assert rec["wire"]["server_confirmed"]["model"]==target
    folder=tmp_path/"log"
    attempt=folder/"attempts"/"run-001"
    attempt.mkdir(parents=True)
    summary=dict(settings=deepcopy(rec["params"]),prompt_sha256=rec["prompt_sha256"],model_reply_sha256=rec["raw_reply_sha256"])
    (attempt/"execution_summary.json").write_text(json.dumps(summary))
    (folder/"run.json").write_text(json.dumps(summary["settings"]))
    row=deepcopy(rec)
    api=row["api_evidence"]
    other="Teal/Spruce-7"
    if case=="legacy":del api["endpoint_sha256"]
    if case=="endpoint":row["endpoint"]=mock_model.url
    if case=="params-endpoint":row["params"]["endpoint"]=mock_model.url
    if case=="rate":api["cost"]["rates_per_million"]["output"]=1400
    if case=="call-id":row["call_id"]="foreign"
    if case=="model":row["requested_model"]=other
    if case=="response-model":row["response_model"]=other
    if case=="auth":api["auth"]="bearer"
    if case=="configured":api["parameters"]["temperature"]["configured"]=1.9
    if case=="wire-model":row["wire"]["request_values"]["model"]=other
    (folder/"model_calls.json").write_text(json.dumps(dict(calls=[row]*(2 if case=="duplicate" else 1))))
    res=client.get("/api/runs/log/api-evidence",params={"runs_dir":str(tmp_path)})
    assert res.status_code==200
    assert not any(s in res.text for s in (endpoint,"offline-cedar-audit",target,other,str(tmp_path),"private-prompt-text"))
    root=res.json()
    call=root["calls"][0]
    compare=bridge._temperature_evidence(folder,attempt.name)
    print("case",case,"count",root["total_calls"],"conflict",call["conflict_fields"],"target",call["endpoint_sha256"]==sha(endpoint),
        "wrong_id",call["model_sha256"]==sha(other),"wrong_response",call["response_model_sha256"]==sha(other),"auth",call["auth"],
        "temp",call["parameters"]["temperature"],"estimate",call["cost"]["estimate"],"comparison",compare["request_protocol"],compare["evidence_warning"])
    (tmp_path/"export.json").write_bytes(res.content)
    assert len(mock_model.requests)==1
    if case in ("control","legacy"):
        assert not call["evidence_conflict"] and call["endpoint_sha256"]==(None if case=="legacy" else sha(endpoint))
        assert Decimal(call["cost"]["estimate"])==Decimal("0.000060")
        assert compare["endpoint_sha256"]==call["endpoint_sha256"]
    elif case=="duplicate":
        assert len({x["call_id_sha256"] for x in root["calls"] if not x["evidence_conflict"]})==sum(1 for x in root["calls"] if not x["evidence_conflict"])
    else:
        assert call["evidence_conflict"] and not compare["request_protocol"]
        if case=="rate":assert call["cost"]["estimate"] is None
        if case in ("endpoint","params-endpoint","call-id"):assert not call["endpoint_sha256"] and not call["request_sha256"]

