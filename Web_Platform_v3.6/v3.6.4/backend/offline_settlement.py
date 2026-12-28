"""Synthetic provider and verifier. No live credentials, network or bill import."""
from dataclasses import dataclass
import time
import json

from .compute import money, show
from .offline_budget import ORIGIN, check, digest


@dataclass(frozen=True)
class Profile:
    # Only the isolated harness can change a synthetic profile.
    model: str = "simulation"
    revision: str = "1"
    temperature: float = 0.2
    precision: str = "fp16"
    quantization: str = "none"
    framework: str = "offline/1"
    max_tokens: int | None = None


def capture(plan, budget, profile):
    check(type(profile) is Profile and all(type(v) is str and v for k,v in vars(profile).items()
                                          if k not in ("temperature","max_tokens")))
    check(type(profile.temperature) in (int,float) and 0 <= profile.temperature <= 2)
    configured={"temperature":profile.temperature}
    if profile.max_tokens is not None:
        check(type(profile.max_tokens) is int and 0<profile.max_tokens<2**53)
        configured["max_tokens"]=profile.max_tokens
    check(profile.precision in ("fp16","fp32","bf16") and
          profile.quantization in ("none","int4","int8"))
    # Profile names, paths and deployment aliases never enter the export.
    return dict(platform=budget.platform, unit=budget.unit, hardware=plan["offer"],
                demand=plan["demand"], request=plan["request"],
                tariff={k:v for k,v in plan["terms"].items() if k!="balance"},
                model=digest(profile.model), revision=digest([profile.model,profile.revision]),
                precision=profile.precision, quantization=profile.quantization,
                framework=digest(profile.framework), configured=configured)


def simulate_call(request, fail):
    if fail:
        return {"status":"failed","reason":"synthetic_inference_error"}
    # An echo does not establish the effective temperature.
    return {"status":"succeeded","echo":request["parameters"]}


def experiment(task, fail):
    frozen=task["snapshot"]
    execution=digest([task["ticket"],"execution"])
    prompt=digest(["synthetic-test",execution])
    request=dict(revision=frozen["revision"],parameters=frozen["configured"].copy(),
                 prompt_digest=prompt,execution=execution)
    loaded=time.time_ns()
    sent=time.time_ns()
    response=simulate_call(request,fail)
    finished=time.time_ns()
    confirmed=response.get("effective")
    if confirmed is not None:
        check(type(confirmed) is dict and set(confirmed)=={"temperature"} and
              type(confirmed["temperature"]) in (int,float) and 0<=confirmed["temperature"]<=2)
    status=response["status"]
    check(status in ("failed","succeeded"))
    return dict(execution=execution,experiment_id=digest([task["ticket"],"experiment"]),
                call_id=digest(request),prompt_digest=prompt,sent=request["parameters"],
                confirmed=confirmed,outcome=status,reason="synthetic_inference_error" if status=="failed" else None,
                result_digest=digest([execution,status]),test_result=None,
                loaded_ns=str(loaded),sent_ns=str(sent),finished_ns=str(finished))


def expected(task):
    """One aggregate usage event plus a distinct final closure per simulated ticket."""
    s=task["snapshot"]
    t=s["tariff"]
    check(t["bounded"] is True and t["unit"]==s["unit"])
    cancelled=task["resource"]=="cancelled"
    seconds=blocks=total=0
    if not cancelled:
        check(task["resource"]=="stopped" and task["ended"]>=task["started"])
        seconds=task["ended"]-task["started"]+sum(t[k] for k in ("startup","load","release"))
        blocks=(max(seconds,t["minimum"])+t["period"]-1)//t["period"]
        cards=task["actual"]["cards"] if t["basis"]=="card" else 1
        total=blocks*cards*money(t["rate"])+money(t["storage"])+money(t["traffic"])
    binding=digest([task[k] for k in ("scope","owner","ticket","intent","instance","release_receipt")])
    common=dict(source=ORIGIN,simulated=True,binding=binding,unit=s["unit"],amount=show(total))
    usage=dict(common,event=digest([binding,"usage"]),kind="usage",seconds=seconds,blocks=blocks)
    final=dict(common,event=digest([binding,"closure"]),kind="closure",usage_digest=digest(usage),
               billing_ended=True,final=True)
    return [usage,final]


def issue(db, task):
    """Synthetic provider writes once at confirmed release or queue cancellation."""
    if task["resource"]=="stopped" and task["ended"]<task["started"]:
        return  # clock inconsistent: no proof
    db.execute("INSERT INTO provider_bills VALUES (?,?,?)",
               (task["ticket"],task["scope"],json.dumps(expected(task))))


def provider_history(db, task):
    row=db.execute("SELECT payload FROM provider_bills WHERE ticket=? AND scope=?",
                   (task["ticket"],task["scope"])).fetchone()
    return json.loads(row[0]) if row else None


def reconcile(db, ledger, hold, task):
    from .offline_lifecycle import receipt, record
    check(task["origin"]=="lab" and task["resource"] in ("cancelled","stopped"))
    if hold["status"]=="settled":
        check(task["billing"]=="settled")
        return task
    check(hold["status"]=="held" and task["snapshot"]["unit"]==ledger.budget.unit)
    item=receipt(db,task)
    if task["resource"]=="stopped":
        check(item and item["resource"]=="stopped" and item["instance"]==task["instance"] and
              item["actual"]==task["actual"] and item["release_receipt"]==task["release_receipt"]==
              digest([task["ticket"],task["instance"],"released"]))
    else:
        check(item is None and task["creates"]==0 and task["instance"] is None)

    def pending(reason):
        if task["alert"]==reason:
            return task
        return record(db,task,reason,alert=reason,billing="unknown")

    if task["alert"]=="bill_conflict":
        return task
    try:
        rows=provider_history(db,task)
    except (OSError,TimeoutError):
        return pending("bill_incomplete")
    if type(rows) is not list or not rows:
        return pending("bill_incomplete")
    canonical=expected(task)
    seen={}
    for row in rows:
        if type(row) is not dict or type(row.get("event")) is not str:
            return pending("bill_conflict")
        key=row["event"]
        if key in seen and digest(row)!=digest(seen[key]):
            return pending("bill_conflict")
        seen[key]=row
    if any(digest(row) not in {digest(r) for r in canonical} for row in seen.values()):
        return pending("bill_conflict")
    if list(seen.values())!=canonical:
        return pending("bill_incomplete")
    amount=money(canonical[0]["amount"])
    if amount>hold["held"]:
        return pending("bill_conflict")
    now=int(time.time())
    # Release the entire hold and debit once in the same guarded transaction.
    event=ledger.append(db,task["operation"],task["intent"],"settled","final_bill",now,
                        hold["quote"],hold["version"],hold["evidence"],hold["requested"],
                        ledger.balance(db),released=hold["held"],settled=amount)
    return record(db,task,"bill_verified",billing="settled",alert=None,
                  invoice=canonical,settlement_seq=event["seq"])

def summaries(history):
    """One row per operation. No prices added across units or repeated task states."""
    latest={}
    phases={}
    for t in history:
        latest[t["ticket"]]=t
        phases.setdefault(t["ticket"],[]).append([t["reason"],t["at"]])
    rows=[]
    for key,t in latest.items():
        s=t.get("snapshot")
        if not s:  # Pre-S3-C history remains readable without invented metadata.
            continue
        call=t.get("call",{})
        invoice=t.get("invoice")
        rows.append(dict(source=ORIGIN,simulated=True,ticket=key,operation=t["operation"],
                         owner=t["owner"],platform=s["platform"],unit=s["unit"],
                         hardware=s["hardware"],actual=t["actual"],request=s["request"],
                         model=s["model"],revision=s["revision"],precision=s["precision"],
                         framework=s["framework"],quantization=s["quantization"],
                         configured=s["configured"],sent=call.get("sent"),confirmed=call.get("confirmed"),
                         experiment=t["experiment"],experiment_id=call.get("experiment_id"),
                         execution=call.get("execution"),call_id=call.get("call_id"),
                         prompt_digest=call.get("prompt_digest"),result_digest=call.get("result_digest"),
                         test_result=call.get("test_result"),reason=call.get("reason"),
                         stages=phases[key],loaded_ns=call.get("loaded_ns"),sent_ns=call.get("sent_ns"),
                         finished_ns=call.get("finished_ns"),resource=t["resource"],billing=t["billing"],
                         amount=invoice[0]["amount"] if invoice else None,
                         closure=invoice[1]["event"] if invoice else None,alert=t["alert"]))
    return rows
