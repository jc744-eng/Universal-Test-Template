"""Teaching probe. Run one actual new pytest process for each single boundary edit."""
import ast, importlib, json, sys, subprocess, copy
from pathlib import Path
import pytest

path, = [p for p in Path("src").glob("*.py") if p.stem != "__init__"]
name = "src." + path.stem
def variants():
    tree=ast.parse(path.read_text(encoding="utf8"))
    compare = {ast.Lt:ast.LtE, ast.Gt:ast.GtE, ast.LtE:ast.Lt, ast.GtE:ast.Gt, ast.Eq:ast.NotEq}
    for node in ast.walk(tree):
        if isinstance(node,ast.Compare) and len(node.ops)==1 and type(node.ops[0]) in compare:
            op=node.ops[0]
            node.ops[0]=compare[type(op)]()
            yield f"{name}.line{node.lineno}_{type(op).__name__}_to_{type(node.ops[0]).__name__}",copy.deepcopy(tree)
            node.ops[0]=op
if len(sys.argv)==2:
    label,tree=list(variants())[int(sys.argv[1])]
    sys.path.insert(0,str(Path.cwd()))
    target=importlib.import_module(name)
    reached=[]
    line=int(label.rsplit(".line",1)[1].split("_")[0])
    for node in ast.walk(tree):
        if isinstance(node,ast.If) and node.test.lineno==line:
            node.test=ast.Call(func=ast.Name(id="_record",ctx=ast.Load()),args=[node.test],keywords=[])
            break
    else:
        raise ValueError("expected a single condition on the target line")
    target._record=lambda value: reached.append(line) or value
    exec(compile(ast.fix_missing_locations(tree),str(path),"exec"),target.__dict__)
    class Check:
        failures=[]
        calls=0
        def pytest_runtest_logreport(self,report):
            if report.when=="call":self.calls+=1
            if report.failed:self.failures.append(report.when)
    check=Check()
    rc=pytest.main(["-q","-p","no:cacheprovider","tests"],plugins=[check])
    if not check.calls or rc not in (0,1) or (rc and set(check.failures)!={"call"}):
        raise SystemExit("invalid execution")
    if rc and not reached:raise ValueError("unrelated test failure")
    print("MUTATION_OUTCOME",label,"killed" if rc else "survived" if reached else "no_coverage")
else:
    out=Path("mutants")
    out.mkdir(exist_ok=True)
    rows=[]
    for i,(label,_) in enumerate(variants()):
        r=subprocess.run([sys.executable,"-B",__file__,str(i)],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=40)
        (out/f"trial-{i}.txt").write_bytes(r.stdout)
        if r.returncode:raise SystemExit(r.returncode)
        prefix=f"MUTATION_OUTCOME {label} "
        status=r.stdout.decode("utf8","replace").strip().splitlines()[-1].removeprefix(prefix)
        assert status in ("killed","survived","no_coverage")
        rows.append((label,status))
        print(label,status)
    assert rows
    (out/"mutmut-results.txt").write_text("".join(f"{k}: {v}\n" for k,v in rows),encoding="utf8")
    counts={s:sum(v==s for _,v in rows) for s in ("killed","survived","no_coverage")}
    (out/"mutmut-cicd-stats.json").write_text(json.dumps(dict(counts,total=len(rows))),encoding="utf8")
