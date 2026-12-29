"""Offline safety regression for rejected generated files, including R34.13."""
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from backend import runner_bridge as bridge
from backend import offline_replies as offline
from utt import model_output, model_lab

runner = bridge.runner
EXISTING = "tests/test_more.py"
CODE = "def test_more():\n    assert 2 + 2 == 4\n"
CLEAN = "tests/test_fresh.py"


def put(root, name, value):
    (root / name).write_text(json.dumps(value), encoding="utf8")


def hashes(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def failed(tmp_path):
    root = tmp_path / "runs" / "parent"
    root.mkdir(parents=True)
    with ZipFile(root / "project_snapshot.zip", "w") as z:
        z.writestr("src/calc.py", "def add(x,y): return x+y\n")
        z.writestr(EXISTING, "def test_old(): assert True\n")
        z.writestr("tests/TEST_MORE_001.py", "def test_first(): assert True\n")
        z.writestr("tests/test_dir.py/a", "a")
    (root / "prompt.txt").write_bytes(b"create tests")
    (root / "requirements.txt").write_bytes(b"addition")
    put(root, "run.json", dict(status="failed", test_dir="tests", framework="Python / pytest",
        test_command=["python","-m","pytest"], focus_files=["src/calc.py"], module_roots=["."],
        failure_reason="AUP 模型返回内容无法解析为合法测试文件：目标与已有项目文件冲突："+EXISTING,
        prompt_sha256=hashes(root)[Path("prompt.txt")]))
    put(root, "model_reply.txt", {"files":[{"path":EXISTING,"content":CODE},
        {"path":CLEAN,"content":CODE.replace("more","other")}]})
    digest = hashes(root)[Path("model_reply.txt")]
    put(root, "model_reply_parse.json", dict(raw_sha256=digest, files_count=2))
    put(root, "batch_results.json", dict(batch_mode="merged", requests=[
        dict(request_id="batch-01", status="rejected", raw_reply_sha256=digest)]))
    return root


def test_prompt_mentions_function_only_test(failed):
    prompt = runner.build_prompt(failed / "project_snapshot.zip", ["src/calc.py"],
        "test add","Python / pytest","tests","",10000)
    assert EXISTING in prompt
    assert "test_old" not in prompt


def test_conflict_reported_separately(failed):
    with pytest.raises(model_output.ModelOutputValidationError) as err:
        runner.save_model_tests(failed, failed / "project_snapshot.zip",
            (failed / "model_reply.txt").read_text("utf8"), "tests")
    assert err.value.code == "existing_file_conflict"
    assert "重命名" in model_lab.recovery_hint("existing_file_conflict")
    assert not (failed / "generated_tests").exists()


def test_preview_and_confirm(failed):
    before = hashes(failed)
    info = offline.preview_rename(failed)
    assert info["suggestions"] == {EXISTING:"tests/test_more_002.py"}
    assert bridge._recovery_options(failed,{},False)["can_rename"]
    assert not bridge._recovery_options(failed,{},False)["can_resume_reply"]
    new = "tests/test_manual.py"
    result = offline.save_rename(failed, info["preview_id"], {EXISTING:new}, "保留已有用例")
    assert hashes(failed)==before and not result["executed"]
    draft = failed.parent / result["experiment"]
    record = json.loads((draft/"offline_recovery.json").read_bytes())
    assert record["renames"] == {EXISTING:new} and record["reason"]=="保留已有用例"
    assert record["original_sha256"] == before[Path("model_reply.txt")]
    assert (draft/"generated_tests"/new).read_text("utf8")==CODE
    assert (draft/"reviewed_tests"/CLEAN).is_file()
    assert not (draft/"generated_tests"/EXISTING).exists()
    assert not (draft/"model_calls.json").exists()
    assert json.loads((draft/"run.json").read_bytes())["module_roots"]==["."]
    runner.preflight_attempt(draft)
    with pytest.raises(ValueError):
        offline.save_rename(failed,info["preview_id"],{EXISTING:new},"保留已有用例")


@pytest.mark.parametrize("name",["../test_x.py","tests/../test_x.py","tests/a/test_z.py",
    "Tests/test_new.py","tests/test_new.txt","tests/test_dir.py",CLEAN,EXISTING,"tests/TEST_MORE.py",
    "tests/test_more_001.py","tests/CON.py","tests/conftest.py","tests/missing.py","tests\\test_2.py"])
def test_reject_invalid_new_path(failed,name):
    info = offline.preview_rename(failed)
    before=hashes(failed)
    with pytest.raises(ValueError):
        offline.save_rename(failed,info["preview_id"],{EXISTING:name},"保留已有用例")
    assert hashes(failed)==before and list(failed.parent.iterdir())==[failed]


@pytest.mark.parametrize("which",["model_reply.txt","project_snapshot.zip","prompt.txt","run.json","requirements.txt"])
def test_stale_inputs(failed,which):
    info=offline.preview_rename(failed)
    with (failed/which).open("ab") as out:
        out.write(b" ")
    with pytest.raises(ValueError):
        offline.save_rename(failed,info["preview_id"],info["suggestions"],"换名")
    assert list(failed.parent.iterdir())==[failed]


@pytest.mark.parametrize("mapping,reason",[({},"原因"),({EXISTING:CLEAN},"  "),
    ({EXISTING:"tests/test_ok.py",CLEAN:"tests/test_add.py"},"修改非冲突目标")])
def test_full_mapping_required(failed,mapping,reason):
    with pytest.raises(ValueError):
        offline.save_rename(failed,offline.preview_rename(failed)["preview_id"],mapping,reason)


def test_bad_format_is_not_path_conflict(failed):
    (failed/"model_reply.txt").write_bytes(b"not JSON")
    assert not bridge._recovery_options(failed,{},False).get("can_rename")
    with pytest.raises(ValueError):
        offline.preview_rename(failed)


@pytest.mark.parametrize("suffix,stem", [
    (".py","test_边界"), ("_test.py","metrics"), ("_test.go","price"), (".go","store_test"),
    (".test.js","rate"), (".spec.ts","cart"), (".test.tsx","form"), (".test.mjs","util"),
    ("Test.java","Calculator"), ("Tests.cs","Invoice"), (".rs","calculation"),
])
def test_multilanguage_suggestions(failed,suffix,stem):
    import uuid
    name = "tests/子目录/"+stem+uuid.uuid4().hex[:9]+suffix
    if suffix==".go":
        name=name[:-3]+"_test.go"
    with ZipFile(failed/"project_snapshot.zip","a") as z:
        z.writestr(name,"original")
    payload={"files":[{"path":name,"content":CODE}]}
    put(failed,"model_reply.txt",payload)
    digest=hashes(failed)[Path("model_reply.txt")]
    put(failed,"batch_results.json",dict(batch_mode="merged",requests=[
        dict(request_id="batch-01",status="rejected",raw_reply_sha256=digest)]))
    with pytest.raises(model_output.ModelOutputValidationError):
        runner.save_model_tests(failed,failed/"project_snapshot.zip",json.dumps(payload),"tests")
    original=hashes(failed)
    info=offline.preview_rename(failed)
    new=info["suggestions"][name]
    assert new.startswith("tests/子目录/") and new.endswith(suffix)
    assert new.casefold()!=name.casefold()
    result=offline.save_rename(failed,info["preview_id"],info["suggestions"],"不同语言命名校验")
    assert hashes(failed)==original
    assert (failed.parent/result["experiment"]/"generated_tests"/new).read_text("utf8")==CODE


def test_multiple_collisions_and_sibling_reservations(failed):
    import uuid
    a="tests/test_"+uuid.uuid4().hex[:8]
    with ZipFile(failed/"project_snapshot.zip","a") as z:
        z.writestr(a.upper()+".PY","old")
    put(failed,"model_reply.txt",dict(files=[
        dict(path=x,content=CODE) for x in (a+".py",a+"_001.py",EXISTING)]))
    (failed/"batch_results.json").unlink()
    raw=(failed/"model_reply.txt").read_text("utf8")
    with pytest.raises(model_output.ModelOutputValidationError):
        runner.save_model_tests(failed,failed/"project_snapshot.zip",raw,"tests")
    info=offline.preview_rename(failed)
    assert info["suggestions"]=={a+".py":a+"_002.py", EXISTING:"tests/test_more_002.py"}
    with pytest.raises(ValueError):
        offline.save_rename(failed,info["preview_id"],dict.fromkeys(info["suggestions"],"tests/test_dup.py"),"重复")
    with pytest.raises(ValueError):
        offline.save_rename(failed,info["preview_id"],{EXISTING:"tests/test_new.py"},"只修改一个")
    out=offline.save_rename(failed,info["preview_id"],info["suggestions"],"保留三份文件")
    assert len(list((failed.parent/out["experiment"]/"generated_tests").rglob("*.py")))==3


def test_native_directory_conflict(tmp_path):
    name="tests/test_随机.py"
    project=tmp_path/"sample"
    (project/"tests").mkdir(parents=True)
    (project/name).write_bytes(b"original")
    run=tmp_path/"run"
    run.mkdir()
    raw=json.dumps({"files":[{"path":name,"content":CODE}]})
    with pytest.raises(model_output.ModelOutputValidationError):
        runner.save_model_tests(run,project,raw,"tests")
    assert (project/name).read_bytes()==b"original"


@pytest.mark.parametrize("marker",["generated_tests","reviewed_tests","attempts","base_tests.json","revision_meta.json"])
def test_never_reconstitute_partial_suite(failed,marker):
    (failed/marker).touch()
    with pytest.raises(ValueError):
        offline.preview_rename(failed)


def test_bind_source_and_evidence(failed):
    info=offline.preview_rename(failed)
    before=hashes(failed)
    assert bridge._experiment_metrics(failed,None,{}, {}, {"status":"missing"},"failed")[0]["metric_states"]["mutation"]=="not_executed"
    assert hashes(failed)==before
    with pytest.raises(ValueError):
        offline.save_rename(failed, info["preview_id"], info["suggestions"], "  ")


def test_web_conflict_recovery_execution(client,project_copy,mock_model,tmp_path):
    """Real web worker and pytest, local fixture model response only."""
    from conftest import wait_job
    from test_backend_v31 import base_payload, reply_text
    import uuid
    name = "tests/test_"+uuid.uuid4().hex[:9]+".py"
    (project_copy/name).parent.mkdir(exist_ok=True)
    (project_copy/name).write_bytes(b"def test_previous(): assert True\n")
    runs=tmp_path/"runs"
    request=base_payload(project_copy,mock_model,runs)
    mock_model.push({"stream": True, "content": reply_text(path=name)})
    job=client.post("/api/runs/start",json=request).json()
    result=wait_job(client,job["id"])
    assert result["status"]=="failed" and result["error_kind"]=="existing_file_conflict", result
    assert "重名" in result["stage"]
    reply,=runs.glob("*/model_reply.txt")
    parent=reply.parent
    before=hashes(parent)
    url="/api/runs/"+parent.name
    query=dict(runs_dir=str(runs))
    assert client.get(url,params=query).json()["recovery"]["can_rename"]
    info=client.post(url+"/rename-reply",json=query).json()
    assert name in info["suggestions"],info
    data=dict(**query,save=True,preview_id=info["preview_id"],reason="文件名重叠",renames=info["suggestions"])
    assert client.post(url+"/rename-reply",json={**data,"code":CODE}).status_code==422
    assert client.post(url+"/rename-reply",json={**data,"renames":{name:"../x.py"}}).status_code==400
    draft=client.post(url+"/rename-reply",json=data)
    assert draft.status_code==200,draft.text
    child="/api/runs/"+draft.json()["experiment"]
    detail=client.get(child,params=query).json()
    assert detail["recovery"]["can_execute"] and detail["run_json"]["offline_recovery"]
    execute=client.post(child+"/execute",json=dict(**query,test_version="original",defect_limit=0))
    done=wait_job(client,execute.json()["id"])
    assert done["status"]=="succeeded",done
    d=client.get(child,params=query).json()
    assert d["test_counts"]["passed"]>=2 and d["run_json"]["file_renames"]==info["suggestions"]
    assert hashes(parent)==before and len(mock_model.requests)==1


def test_aup_merged_conflict_stage(failed,monkeypatch):
    """AUP boundary white-box only, no network."""
    from utt.model_providers import ModelResult
    from utt.errors import ModelOutputError
    import run_experiment as exp
    raw=(failed/"model_reply.txt").read_text("utf8")
    source=json.loads((failed/"run.json").read_bytes())
    state=dict(focus_files=source["focus_files"],planning_batches=[],test_dir="tests",aup_backend=object(),
               temperature=0.2,max_tokens=2048,max_prompt_chars=50000,aup_batch_mode="merged")
    monkeypatch.setattr(exp,"build_batch",lambda *_:(failed,failed/"project_snapshot.zip",
                        source["focus_files"],[],"create tests",None))
    monkeypatch.setattr(exp,"build_settings",lambda *_:source)
    monkeypatch.setattr(exp.AUPCloudProvider,"generate_batch",
        lambda *a,**kw:[ModelResult(request_id="batch-01",ok=True,text=raw)])
    with pytest.raises(ModelOutputError) as err:
        exp._run_aup_batches(state,{"batches":[{}]})
    assert err.value.kind=="existing_file_conflict"
    batch=json.loads((failed/"batch_results.json").read_bytes())
    row=batch["requests"][0]
    assert row["stages"]["format_parse"]["status"]=="ok"
    assert row["stages"]["target_path_validation"]["status"]=="failed"
    assert row["error_kind"]=="existing_file_conflict" and row["failure_stage"]=="文件重名"
    assert offline.can_rename(failed)

def test_historical_merged_batch_only_reason(failed):
    run=json.loads((failed/"run.json").read_bytes())
    reason=run.pop("failure_reason")
    put(failed,"run.json",run)
    batch=json.loads((failed/"batch_results.json").read_bytes())
    batch["requests"][0]["rejection_reason"]=reason
    put(failed,"batch_results.json",batch)
    assert offline.can_rename(failed)


def test_preflight_stops_bound_target(failed):
    import run_experiment as exp
    focus="src/calc.py"
    *_,error=exp.inspect_aup_target_prompt({},failed/"project_snapshot.zip",{},[focus],focus,{focus:EXISTING},[])
    assert EXISTING in error and "已占用" in error


def test_java_public_type_not_silently_broken():
    with pytest.raises(ValueError, match="public"):
        offline._rename_check("tests/PriceTest.java","tests/Price_001Test.java","tests","public class PriceTest {}")
