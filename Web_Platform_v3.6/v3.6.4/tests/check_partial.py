"""Reduce the same-ID dispute to two rows. Keep a separate ID and reverse positions."""
import json
from copy import deepcopy
from check_records import row,store,observe
from backend import runner_bridge as bridge
from utt.model_lab import load_call_log,call_log_counts

def test_minimal(client,tmp_path,row):
    alt=deepcopy(row)
    alt.pop("status")
    alt["usage"]["cost"]["actual_charge"]=alt["api_evidence"]["cost"]["actual"]=alt["wire"]["reported_usage"]["actual_cost"]=2
    cases=[("first",[row,alt]),("last",[alt,row])]
    outcomes=[]
    for name,rows in cases:
        path=store(tmp_path/name,row,rows)
        ex,detail,totals,comp=observe(client,path)
        cnt=call_log_counts(load_call_log(path))
        assert cnt["read_state"]=="partial" and ex["total_calls"] is None
        assert not comp["request_protocol"] and comp["evidence_warning"]
        print(name,"export flags",[(c["charge_uncertain"],c["evidence_conflict"]) for c in ex["calls"]])
        outcomes.append((ex["retained"],ex["disputed_ids"],totals["model_calls"]))
    assert outcomes==[(0,1,0)]*2

def test_distinct_partial(client,tmp_path,row):
    other=deepcopy(row)
    other.pop("status")
    other["call_id"]="unrelated-001"
    path=store(tmp_path,row,[row,other])
    exp=bridge.external_evidence(path.parent)
    assert exp["retained"]==1 and exp["disputed_ids"]==0 and exp["total_calls"] is None and exp["warning"]
    assert exp["calls"][0]["cost"]["actual"]==0.125
    print("unrelated unreadable row did not suppress the known call")

