"""No real hardware or networks. Inject only the reported capacity and repository data."""
import pytest
from backend import deploy_job as d, deploy_spec as s
from test_deployment import CHOICE, PASS, install
import time
G = 1 << 30

def stats(total=32*G, free=32*G):
    return dict(device="plain", total=total, free=free, disk=100*G)

def manifest(size=30*G):
    return dict(files={"model.safetensors":{"bytes":size}},
                geometry=dict(layers=48, kv_heads=8, head_dim=128, context=32768))

def test_file_plus_one_is_unsafe(monkeypatch,tmp_path):
    monkeypatch.setattr(d, "hardware", lambda *a:stats())
    with pytest.raises(s.Denied,match="显存"):
        d.capacity(tmp_path,CHOICE,manifest())

def test_selected_limit_wins(monkeypatch,tmp_path):
    monkeypatch.setattr(d,"hardware", lambda *a:stats())
    with pytest.raises(s.Denied,match="显存"):
        d.capacity(tmp_path,dict(CHOICE,vram_gib="8"),manifest(9*G))

from backend import deploy_memory as mem, deploy_export

@pytest.mark.parametrize("value",[None,False,True,0,-1,1.0,"0","-3","nan","Infinity","0.0001","1e3","8 GB"," 3","99999999"])
def test_bad_cap_never_exported(value):
    with pytest.raises(s.Denied):
        deploy_export.build(dict(choice=dict(CHOICE,vram_gib=value),origin=""))

@pytest.mark.parametrize("total,free",[(0,0),(8*G,9*G),(None,1),(False,True),(4*G,float("inf")),(8*G,0)])
def test_unknown_capacity(monkeypatch,tmp_path,total,free):
    monkeypatch.setattr(d,"hardware",lambda *a:stats(total,free))
    with pytest.raises(s.Denied):
        d.capacity(tmp_path,CHOICE,manifest(G))

def test_budget_boundaries(monkeypatch,tmp_path):
    choice=dict(CHOICE,vram_gib="15.125")
    plan=mem.make_plan(choice,manifest(3*G),24*G)
    need=mem.check_memory(plan,20*G,24*G)["required"]
    assert mem.check_memory(plan,20*G,24*G)["budget"]==15*G+G//8
    exact=mem.check_memory(plan,need,24*G)
    assert exact["spare"]==0 and exact["tight"] is True
    assert exact["kv"]==4*48*8*128*exact["tokens"]
    with pytest.raises(s.Denied):mem.check_memory(plan,need-1,24*G)
    with pytest.raises(s.Denied):mem.check_memory(plan,need,32*G)
    assert mem.limit_bytes(dict(vram_gib="31.86"))==3186*G//100
    assert mem.check_memory(plan,need,24*G,tokens=1024,allocated=4*G)["weights"]==4*G
    with pytest.raises(s.Denied):mem.check_memory(plan,need,24*G,tokens=1024,allocated=16*G)
    with pytest.raises(s.Denied):mem.check_memory(plan,3*G,24*G,tokens=32768,allocated=4*G)

def test_float16_expansion(monkeypatch,tmp_path):
    monkeypatch.setattr(d,"hardware",lambda *a:stats(12*G,10*G))
    small=manifest(4*G)
    small["weight_floor"]=11*G
    with pytest.raises(s.Denied):d.capacity(tmp_path,CHOICE,small)

def test_no_download_after_capacity_drop(monkeypatch,tmp_path):
    calls,_,_=install(monkeypatch)
    job=d.Job(PASS,time.monotonic()+600,tmp_path,lambda _:pytest.fail("must not start worker"))
    job.operation("preview",dict(choice=CHOICE,allow_metadata=True))
    job.thread.join()
    state=job.snapshot()
    assert state["state"]=="ready"
    monkeypatch.setattr(d,"hardware",lambda *a:dict(stats(4*G,G),device="sim"))
    job.operation("run",dict(ticket=state["ticket"],confirmed=True))
    job.thread.join()
    assert job.snapshot()["state"]=="failed" and "显存" in job.snapshot()["error"]
    assert not (tmp_path/"chosen.json").exists() and not any(x.endswith(".safetensors") for x in calls)

def test_pair_cannot_raise_exported_ceiling(monkeypatch,tmp_path):
    calls,_,_=install(monkeypatch)
    chosen=dict(CHOICE,vram_gib="3.125")
    job=d.Job(PASS,time.monotonic()+600,tmp_path,lambda _:None,exported_choice=chosen)
    for changed in (CHOICE,dict(CHOICE,vram_gib="3.126")):
        with pytest.raises(s.Denied):job.operation("preview",dict(choice=changed,allow_metadata=True))
    assert not calls
    job.operation("preview",dict(choice=chosen,allow_metadata=True))
    job.thread.join()
    before=job.snapshot()
    assert before["memory"]["budget"]==3*G+G//8
    with pytest.raises(s.Denied):job.operation("preview",dict(choice=CHOICE,allow_metadata=True))
    with pytest.raises(s.Denied):job.operation("run",dict(ticket=before["ticket"],confirmed=True))

def test_preflight_insufficient_never_fetches_weight(monkeypatch,tmp_path):
    calls,_,meta=install(monkeypatch)
    meta["safetensors"]={"total":4*G}
    job=d.Job(PASS,time.monotonic()+600,tmp_path,lambda _:None)
    job.operation("preview",dict(choice=CHOICE,allow_metadata=True))
    job.thread.join()
    denied=job.snapshot()
    assert denied["state"]=="rejected" and "显存不足" in denied["error"]
    assert calls and not any(x.endswith(".safetensors") for x in calls) and "ticket" not in denied

def test_geometry():
    cfg=dict(num_hidden_layers=10,num_attention_heads=16,hidden_size=2048,max_position_embeddings=4096)
    assert mem.geometry(cfg)==dict(layers=10,head_dim=128,kv_heads=16,context=4096)
    assert mem.geometry(dict(cfg,head_dim=256,num_key_value_heads=4))["head_dim"]==256
    for changes in (dict(num_attention_heads=0),dict(num_hidden_layers=True),dict(head_dim=-1),
                    dict(hidden_size=2049),dict(num_key_value_heads=17)):
        with pytest.raises(s.Denied):mem.geometry(dict(cfg,**changes))

def test_on_device():
    class Cuda:
        def mem_get_info(self,device):return (6*G,16*G)
        def memory_allocated(self,device):return 4*G
    plan=mem.make_plan(dict(CHOICE,vram_gib="8"),manifest(4*G),16*G)
    with pytest.raises(s.Denied):mem.on_device(plan,Cuda(),0)
    assert mem.on_device(plan,Cuda(),0,1024)["budget"]==4*G
    with pytest.raises(s.Denied):mem.on_device(plan,Cuda(),0,32768)

def test_reference():
    rows=deploy_export.examples()
    assert any(x["estimated_bytes"] and x["estimated_bytes"]>G for x in rows)
    assert all(x["estimated_bytes"] is None or mem.positive(x["estimated_bytes"]) for x in rows)
