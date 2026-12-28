"""Separate layer controls for SINGLE-01. All values are synthetic."""
import json
import pytest
from utt import model_lab
from check_single import sample, reply
from test_single_inference import peer

@pytest.mark.parametrize("kind",["length","empty","error"])
def test_r3_accounting(peer,kind,tmp_path):
    url,seen,opts=peer
    s=sample(url)
    reply(opts,kind)
    path=tmp_path/"control.json"
    with pytest.raises(model_lab.ModelCallError):
        model_lab.call_model(prompt=s["prompt"],endpoint=s["endpoint"],model=s["model"],
          api_key=s["key"],api_auth=s["auth"],max_tokens=s["max_tokens"],temperature=s["temperature"],
          stream=False,max_retries=0,retry_ambiguous=False,timeout=30,max_reply_bytes=65536,
          api_policy={"rates":s["rates"]},call_log_path=path)
    assert len(seen)==1
    raw,=json.loads(path.read_bytes())["calls"]
    ex=raw["api_evidence"]
    obs=dict(kind=kind,status=raw["status"],tokens=ex["tokens"],cost=ex["cost"],
             uncertain=ex["charge_uncertain"],digest=ex["request_sha256"],received=len(seen))
    print("CONTROL",json.dumps(obs))
    (tmp_path/"safe.json").write_text(json.dumps(obs))
    assert obs["status"]=="error" and obs["uncertain"]
    assert obs["tokens"]["total_tokens"]==13 and obs["cost"]["actual"]==0.375 and obs["cost"]["currency"]=="NZD"

