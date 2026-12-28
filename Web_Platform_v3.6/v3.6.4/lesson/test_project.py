"""Isolated integration of a new Python project and unconstrained JSON case generation."""
import json, sys, time
from pathlib import Path


import pytest

@pytest.mark.parametrize("wrong_first", [False,True])
def test_project(wrong_first):
    # Match production's one fresh interpreter per work directory. The site
    # resolves run and data roots once, when its configuration is imported.
    import subprocess
    assert sys._utt_offline_ready and sys._utt_offline_guard_installed
    subprocess.run([sys.executable,"-B","-m","lesson.test_project",str(int(wrong_first))],
                   check=True,timeout=260)

def exercise(monkeypatch, wrong_first):
    assert sys._utt_offline_ready and sys._utt_offline_guard_installed
    from lesson import browser, evidence
    from backend.own_project import materialize, inspect_project
    spec = dict(target="price.py",function="fee",trusted=True,
                requirements="Count parcels. Charge 2 per parcel up to four, or 1 each thereafter. Zero costs nothing.",
                files={"price.py":"from src.rates import rate\ndef fee(n):\n    if n == 0:\n        return 0\n    return rate(n)*n\n",
                       "rates.py":"def rate(n):\n    if n > 4:\n        return 1\n    return 2\n"})
    root=browser.W/f"study-test{time.time_ns()}"
    root.mkdir()
    print("isolated project",root.name)
    plan=materialize(spec,root,inspect_project(spec)["sha256"],json.loads((browser.D/'study.json').read_bytes()))
    monkeypatch.setattr(browser,'D',root)
    out=root/'lesson-result'
    out.mkdir()

    class External:
        simulated=True
        name="demo/Own-Model"
        prompts=[]
        def cases(self,prompt,settings,seed,begin):
            begin()
            self.prompts.append(prompt)
            assert "def fee(" in prompt
            which=len(self.prompts)
            cases=[(1,2),(4,8)]
            if which==1 and wrong_first:
                cases[0]=(1,3)
            if which==2:cases.extend([(5,5),(0,0)])
            raw=json.dumps(dict(cases=[dict(args=[a],expected=b) for a,b in cases]))
            return raw,dict(raw_text=raw,input_tokens=123,output_tokens=45)
    model=External()
    browser.run(model,out,time.monotonic()+230,plan)
    (out/'device.json').write_text('{"simulated":true}')
    evidence.collect(out,plan)
    assert model.prompts[0]==model.prompts[2] and model.prompts[1]!=model.prompts[0]
    data=json.loads((out/"record.json").read_bytes())
    assert [x["card"]["passed"] for x in data["experiments"]]==[1 if wrong_first else 2,4,2]
    assert 'fee as _subject' in data["experiments"][0]["executed"]

    for idx in (1,2,3):
        assert (out/f"test_p{idx}.py").read_text(encoding="utf8")==data["experiments"][idx-1]["executed"]


if __name__=="__main__":
    with pytest.MonkeyPatch.context() as mp:
        exercise(mp,sys.argv[1]=="1")
