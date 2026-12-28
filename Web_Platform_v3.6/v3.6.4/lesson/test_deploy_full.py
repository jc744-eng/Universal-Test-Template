"""Run alone with the isolated launcher so the regular website uses new run paths."""
import json
import sys
import time

def test_deploy_full(monkeypatch):
    assert sys._utt_offline_ready and sys._utt_offline_guard_installed
    if __name__ != "__main__":
        import subprocess
        subprocess.run([sys.executable, "-B", "-m", "lesson.test_deploy_full"], check=True, timeout=300)
        return
    from lesson.browser import D, W, T, run
    sys.path.insert(0,str(T))
    from lesson.evidence import collect
    from lesson.test_flow import Fake
    from backend import deploy_job as d
    root = W/f"study-test{time.time_ns()}"
    root.mkdir()
    out = root/"lesson-result"
    out.mkdir()
    spec = json.loads((D/"study.json").read_bytes())
    model = Fake()
    model.name = "classroom/another-2"
    choice = dict(repo=model.name, ref="stable", seconds=240, dtype="float16")
    monkeypatch.setattr(d, "resolve", lambda c, cancelled:dict(repo=c["repo"],commit="e"*40,license="mock",files={"model.safetensors":{"bytes":512}},geometry=dict(layers=8,kv_heads=2,head_dim=64,context=8192)))
    monkeypatch.setattr(d, "hardware", lambda *a:dict(device="mock",disk=2**32,total=2**32,free=2**32))
    def run_lesson(job):
        raw = (root/"chosen.json").read_bytes()
        assert json.loads(raw)["repo"] == model.name
        (out/"device.json").write_text(json.dumps(dict(model=model.name,commit="e"*40,manifest=job.digest,
                  name="mock",dtype="float16",load_count=1,simulated=True)))
        run(model,out,time.monotonic()+240,spec)
        collect(out,spec)
        return json.loads((out/"record.json").read_bytes())
    job=d.Job("synthetic-only-access",time.monotonic()+360,root,run_lesson)
    job.operation("preview",dict(choice=choice,allow_metadata=True))
    job.thread.join()
    job.operation("run",dict(ticket=job.snapshot()["ticket"],confirmed=True))
    job.thread.join(250)
    state=job.snapshot()
    assert state["state"]=="completed" and state["simulated"] and len(state["rows"])==3,state
    print("Simulated lesson",root.name,state["rows"])

if __name__ == "__main__":
    import pytest
    with pytest.MonkeyPatch.context() as patch:
        test_deploy_full(patch)
