import sys,time,os,json
from pathlib import Path

class Fake:
    simulated=True
    name="example/demo"
    def pick(self,text,choices,budget,settings,seed,begin):
        begin()
        return list(range(budget)),dict(input_tokens=300,output_tokens=budget+1)

def test_local():
    assert sys._utt_offline_ready and sys._utt_offline_guard_installed
    if __name__ != "__main__":
        import subprocess
        subprocess.run([sys.executable, "-B", "-m", "lesson.test_flow"], check=True, timeout=260)
        return
    from lesson.browser import run,D,W
    out=W/f"study-test{time.time_ns()}"
    print(out.name)
    assert out.resolve().parent==W and out.name.startswith("study-test")
    out.mkdir()
    run(Fake(),out,time.monotonic()+240,json.loads((D/'study.json').read_bytes()))
    from lesson.evidence import collect
    (out/"device.json").write_text('{"simulated":true}')
    collect(out,json.loads((D/'study.json').read_bytes()))
    counts=json.loads((out/'counts.json').read_bytes())
    assert counts==dict(simulated=True,posts=3,generations=3,completed=3)

if __name__ == "__main__":
    test_local()
