"""S3-B. Offline queue, durable allocation claims and simulated provider receipts.

The scheduler never runs in the background. Only the isolated lab may advance
a queued item. Provider and observer commit separately so recovery must query
the original ticket even when an acknowledgement disappears.
"""
from dataclasses import dataclass
import json
import time

from .offline_budget import ORIGIN, check, code, digest
from .resource_preview import run
from . import offline_settlement as billing
from .compute_fixtures import Simulator


@dataclass(frozen=True)
class Scenario:
    # Faults are supplied by the local test harness, never by an HTTP request.
    lose_create_response: bool = False
    lose_stop_response: bool = False
    fail_stop: bool = False
    fail_experiment: bool = False
    existing: tuple | None = None  # (verified synthetic owner, instance)


def latest(db, scope, op):
    row=db.execute("SELECT payload FROM lifecycle WHERE scope=? AND op=? ORDER BY seq DESC LIMIT 1",
                   (scope,op)).fetchone()
    return json.loads(row[0]) if row else None


def record(db, task, reason, **changes):
    entry=dict(task,**changes)
    entry.update(reason=reason,at=int(time.time()))
    db.execute("INSERT INTO lifecycle(scope,op,intent,payload) VALUES(?,?,?,?)",
               (entry["scope"],entry["operation"],entry["intent"],json.dumps(entry)))
    if entry["resource"]=="cancelled" and task["resource"]!="cancelled":
        billing.issue(db,entry)
    return entry


def receipt(db, task):
    row=db.execute("SELECT payload FROM receipts WHERE ticket=? AND scope=? AND op=? AND intent=?",
                   (task["ticket"], task["scope"], task["operation"], task["intent"])).fetchone()
    if not row:
        return None
    item=json.loads(row[0])
    for key in ("owner","scope","operation","ticket","intent","request_hash","origin"):
        check(item[key]==task[key])
    check(item["source"]==ORIGIN and item["simulated"] is True)
    return item


def store_receipt(db, task, **changes):
    item=dict(task,**changes)
    db.execute("""INSERT INTO receipts VALUES(?,?,?,?,?)
        ON CONFLICT(ticket) DO UPDATE SET payload=excluded.payload""",
        (item["ticket"],item["scope"],item["operation"],item["intent"],json.dumps(item)))


def reflect(db, task):
    """Read the committed provider result without issuing a second write request."""
    if task["resource"] not in ("creating","stopping"):
        return task
    result=receipt(db,task)
    if task["resource"]=="creating":
        if result is None:
            return task
        check(result["resource"]=="running" and result["creates"]==1)
        return record(db,task,"instance_confirmed",resource="running",billing="unsettled",
                      instance=result["instance"],provider_operation=result["provider_operation"],
                      actual=result["actual"],started=result["started"],creates=1,alert="running")
    check(result is not None and result["instance"]==task["instance"])
    if result["resource"]=="stopped":
        return record(db,task,"release_confirmed",resource="stopped",billing="stopped_unsettled",
                      alert="await_settlement",ended=result["ended"],release_receipt=result["release_receipt"])
    if result["resource"]=="release_unrecognized" and task["reason"]!="release_unrecognized":
        return record(db,task,"release_unrecognized",resource="stopping",billing="unknown",
                      alert="may_still_bill",release_receipt=None)
    if result["resource"]=="release_failed":
        return record(db,task,"release_failed",resource="release_failed",alert="may_still_bill",
                      billing="unsettled")
    return task


class Lifecycle:
    def __init__(self,ledger,plans):
        self.ledger=ledger
        self.plans=plans
        self.scenario=Scenario()
        self.profile=billing.Profile()

    def handle(self,data):
        check(set(data)=={"action","operation","scope","intent"})
        op=code(data["operation"])
        b=self.ledger.budget
        scope=b.scope
        check(data["scope"]==scope)
        action=data["action"]
        fp=code(data["intent"])
        with self.ledger.transaction() as db:
            hold=self.ledger.last(db,op)
            check(hold and hold["status"] in ("held","settled") and hold["intent"]==fp)
            task=latest(db,scope,op)
            if not task:
                check(action=="dispatch")
                return self.enqueue(db,op,fp)
            check(task["owner"]==b.owner and task["intent"]==fp)
            if action=="reconcile":
                return billing.reconcile(db,self.ledger,hold,task)
            if hold["status"]=="settled":
                check(action in ("recover","stop","dispatch","cancel"))
                return task
            state=task["resource"]
            if action in ("dispatch","recover"):
                return reflect(db,task)
            if action=="cancel":
                # Only a waiting job can be cancelled. Once claimed, a cancel
                # cannot race the allocator into reporting a false terminal state.
                if state=="queued":
                    return record(db,task,"queue_cancelled",resource="cancelled",
                                  billing="unsettled",alert="await_settlement")
                return reflect(db,task)
            if action=="experiment":
                if task["experiment"]!="not_run":
                    return task
                check(state=="running")
                result=receipt(db,task)
                check(result and result["resource"]=="running" and result["instance"]==task["instance"])
                call=billing.experiment(task,self.scenario.fail_experiment)
                return record(db,task,"synthetic_experiment",experiment=call["outcome"],call=call)
            if action=="start":
                if state!="queued":
                    return reflect(db,task)
                adapter,plan=self.revalidate(db,fp)
                check(digest(plan["request"])==task["request_hash"])
                task=record(db,task,"dispatch_claimed",resource="creating",billing="unknown",
                            alert="check_original_operation")
            elif action=="stop":
                check(task["origin"]=="lab")
                if state in ("stopped","stopping"):
                    return reflect(db,task)
                check(state in ("running","release_failed"))
                item=receipt(db,task)
                check(item and item["instance"]==task["instance"] and item["resource"]==state)
                # Remove a previous explicit failure before starting a new attempt.
                if state=="release_failed":
                    store_receipt(db,item,resource="running")
                task=record(db,task,"stop_claimed",resource="stopping",billing="unknown",
                            alert="may_still_bill")
            else:
                raise ValueError("invalid action")

        # Only the transaction that won the claim can reach either method.
        if action=="start":
            self.allocate(task,adapter,plan)
            lost=self.scenario.lose_create_response
        else:
            self.release(task)
            lost=self.scenario.lose_stop_response
        if lost:
            return task
        with self.ledger.transaction() as db:
            return reflect(db,latest(db,scope,op))

    def revalidate(self,db,fp):
        b=self.ledger.budget
        check(fp in self.plans)
        row=db.execute("SELECT snapshot,active FROM quotes WHERE scope=? AND intent=?",
                       (b.scope,fp)).fetchone()
        check(row and row["active"])
        quote=json.loads(row["snapshot"])
        request,epoch=self.plans[fp]
        adapter,plan=run(request,epoch)
        check(type(adapter.transport) is Simulator and adapter.simulated is True and
              plan["simulated"] is True and plan["subject"]==b.subject and plan["platform"]==b.platform)
        check(digest(plan)==quote["evidence"] and digest(quote)==fp and
              int(time.time())<min(plan["expires"],b.expires,quote["expires"]))
        return adapter,plan

    def enqueue(self,db,op,fp):
        _,plan=self.revalidate(db,fp)
        b=self.ledger.budget
        task=dict(source=ORIGIN,simulated=True,scope=b.scope,owner=b.owner,operation=op,intent=fp,
                  snapshot=billing.capture(plan,b,self.profile),
                  request_hash=digest(plan["request"]),ticket=digest([b.scope,op,fp]),
                  instance=None,provider_operation=None,actual=None,release_receipt=None,
                  origin="lab",resource="queued",experiment="not_run",billing="reserved",
                  creates=0,alert="queued")
        if self.scenario.existing is not None:
            owner,instance=self.scenario.existing
            check(owner==b.owner)
            task.update(origin="user",instance=code(instance),resource="running",
                        billing="unsettled",alert="user_managed")
            store_receipt(db,task)
            return record(db,task,"borrowed_instance")
        return record(db,task,"queue_accepted")

    def allocate(self,task,adapter,plan):
        with self.ledger.transaction() as db:
            check(receipt(db,task) is None)
            check(latest(db,task["scope"],task["operation"])==task)
            now=int(time.time())
            row=db.execute("SELECT active FROM quotes WHERE intent=?",(task["intent"],)).fetchone()
            if not row or not row["active"] or now>=plan["expires"]:
                record(db,task,"quote_invalid_before_send",resource="cancelled",
                       billing="unsettled",alert="await_settlement")
                return
            result=adapter.allocate(plan["request"],now)
            check(result["owned"] is True and result["subject"]==plan["subject"])
            actual=result["actual"]
            for key in ("id","cards","gpu","vcpu","per_card_mib"):
                expected=plan["offer"][key]
                check(type(actual[key]) is type(expected) and actual[key]==expected)
            free=actual.get("free_mib")
            check(free is None or (type(free) is int and 0<=free<=actual["per_card_mib"]))
            instance=code(result["instance"])
            check(instance!=result["operation"] and instance==adapter.transport.created)
            store_receipt(db,task,instance=instance,provider_operation=result["operation"],
                          actual=actual,resource="running",started=now,creates=1)

    def release(self,task):
        with self.ledger.transaction() as db:
            item=receipt(db,task)
            check(item and item["origin"]=="lab" and item["resource"]=="running"
                  and item["instance"]==task["instance"] and item["creates"]==1)
            # Rehydrate only the synthetic allocation identified by the receipt.
            provider=Simulator(self.ledger.budget.platform,int(time.time()))
            provider.active=True
            provider.created=item["instance"]
            reply=False if self.scenario.fail_stop else provider.release(task["instance"])
            # Only native booleans belong to the simulator contract. Unknown
            # acknowledgements cannot authorize a retry or prove shutdown.
            if reply is False:
                store_receipt(db,item,resource="release_failed")
                return
            if reply is not True:
                store_receipt(db,item,resource="release_unrecognized")
                return
            proof=digest([item["ticket"],item["instance"],"released"])
            closed=dict(item,resource="stopped",ended=int(time.time()),release_receipt=proof)
            store_receipt(db,closed)
            billing.issue(db,closed)
