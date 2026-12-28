"""Collect only the newly created teaching records. Never copy workspace credentials."""
import csv,json,base64,zlib
from .service import check,save,sha,render

def read(p):
    return json.loads(p.read_bytes())

def collect(out,plan):
    personal="personal" in plan
    names=[read(out/f'p{i}.name.json')['name'] for i in (1,2,3)]
    info={f.stem:read(f) for f in [out/'browser.json',out/'counts.json',out/'feedback-view.json',out/'device.json']}
    counts=info["counts"]
    check(len(set(names))==3 and counts["posts"]==counts["generations"]==counts["completed"]==3,"counts")
    info.update(plan=plan,experiments=[],images={p.name:sha(p.read_bytes()) for p in out.glob("*.png")})
    ids=set()
    for i,name in enumerate(names,1):
        p=f'p{i}'
        def item(s):return read(out/(p+s+'.json'))
        job,submit,wire,answer,export,report=map(item,('.job','.submit','-input','-output','-calls','-report'))
        run,=out.glob('new_runs/*/'+name)
        attempt,=(d for d in (run/'attempts').glob('run-*-original-*') if d.is_dir())
        raw=attempt/'inputs'
        check(job["status"]=="succeeded" and job["kind"]==f"practice{i}" and not submit.get("api_key"),"job")
        if i==1:
            base_attempt=attempt.name
            base_prompt=wire["model_input"]
            base=answer["pairs"]
        if i==2:
            check(submit["source_attempt"]==base_attempt and (personal or answer["pairs"][:len(base)]==base),"feedback")
            text=wire["request"]["messages"][0]["content"]
            if personal:
                check(text!=info["experiments"][0]["wire"]["request"]["messages"][0]["content"]
                      and "test_generated" in text, "missing baseline feedback")
            else:
                check('"coverage_gaps":[{' in text and '"mutation_gaps":[{' in text and '"status":"SURVIVED"' in text
                and json.dumps(render(plan,base),ensure_ascii=False) in text,"feedback incomplete")
        if i==3:
            check(submit["baseline_run"]==names[0] and submit["overrides"]==plan["variant"]
                and base_prompt==wire["model_input"],"variant")
        if i>1:
            with (out/f"{p}-compare.csv").open(encoding="utf-8-sig") as f:rows=list(csv.DictReader(f))
            check([r["experiment"] for r in rows]==[names[0],name],"link")
            info[p+"-compare"]=rows
        call,=export["calls"]
        ids.add(call["call_id_sha256"])
        check(export["total_calls"]==export["retained"]==1 and call["status"]=="ok" and not call["evidence_conflict"]
            and call["request_sha256"]==wire["request_sha256"] and call["prompt_sha256"]==wire["prompt_sha256"]
            and call["tokens"]==answer["usage"] and call["response_sha256"]==answer["reply_sha256"]
            ==sha((raw/'model_reply.txt').read_bytes()),"export mismatch")
        tests=[(raw/t/"tests/test_generated.py").read_text(encoding="utf8") for t in ("generated_tests","reviewed_tests")]
        check(tests[0]==tests[1]==answer["code"]==render(plan,answer["pairs"]),"test mismatch")
        cov=read(attempt/"coverage/reports/coverage.json")
        junit=(attempt/"test/reports/junit.xml").read_text(encoding="utf8")
        mutants=None if personal else (attempt/"mutation/reports/mutants/mutmut-results.txt").read_text(encoding="utf8")
        card=report["scorecard"]
        if personal:
            with (out/f"test_{p}.py").open("xb") as fp:
                fp.write(tests[1].encode("utf8"))
            from .project_cases import decode
            check(decode(answer["model_output"]["raw_text"],plan)==answer["pairs"],"generation")
            check(type(card["passed"]) is int and card["use_cases"]==len(answer["pairs"])
                  and 0 <= card["passed"] <= card["use_cases"],"invalid test counts")
        else:
            check(card["valid"] and card["passed"]==card["use_cases"]==len(answer["pairs"])+1,"test count")
        card={k:card.get(k) for k in ("valid","passed","use_cases","line_covered","line_total","branch_ratio","mutation_scores")}
        info["experiments"].append(dict(name=name,attempt=attempt.name,job=job["id"],submit=submit,
           wire=wire,answer=answer,export=export,executed=tests[1],coverage=cov,junit=junit,mutants=mutants,
           card=card,report_sha256=sha((out/f"{p}-report.json").read_bytes())))
    check(len(ids)==3,"distinct calls")
    save(out/'record.json',info)
    raw=(out/'record.json').read_bytes()
    data=base64.b64encode(zlib.compress(raw,9)).decode()
    with (out/'transfer.txt').open("x",encoding="ascii") as f:
        for i in range(0,len(data),600):
            f.write(f"UTT{i//600:03d} {data[i:i+600]}\n")
    print("VERIFIED",len(data),sha(raw),flush=True)
