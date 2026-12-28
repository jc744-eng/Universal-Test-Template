"""One paid operation at most, tied to one desktop window and one exact project."""
import json
import os
import secrets
import time
from . import portal, point_ledger
from .deploy_memory import limit_bytes
from .deploy_spec import need, validate_choice, Denied
from .own_project import inspect_project


def validate(settings,card,minutes):
    from .deploy_export import examples
    need(type(settings) is dict and set(settings)=={"origin","project","choice"} and settings["origin"]=="")
    choice=validate_choice(settings["choice"])
    info=inspect_project(settings["project"])
    bound=limit_bytes(choice)
    need(bound and bound<=card["capacity"],"显存上限与所选卡不匹配")
    need(portal.integer(minutes) and minutes<=1440 and minutes*60>=choice["seconds"]+120,
         "请为启动、环境准备及停机预留至少两分钟")
    for item in examples():
        if (item["repo"],item["ref"])==(choice["repo"],choice["ref"]):
            need((item["estimated_bytes"] or 0)<=bound,"所选卡显存不足")
    return info


def snapshot(ctx,site):
    portal.clear_detail(ctx)
    p=portal.home(ctx,site)
    try:
        info=portal.inspect_stats(p,site)
        portal._store_detail(ctx,info)
        return info["owner"],info["count"],[(s,g,st) for s,g,st,_ in info["active"]]
    finally:
        p.close()


def marker():
    from .config import DATA_DIR
    path=DATA_DIR/"aup-pending.json"
    need(path.resolve()==path,"本地状态目录异常")
    return path


def persist(path,entry):
    with path.open("x",encoding="utf8") as f:
        json.dump(entry,f)
        f.flush()
        os.fsync(f.fileno())



def reconcile(w):
    """Never resume execution from disk. Check only an expired reservation."""
    import re
    path=marker()
    need(not w.managed.attempt and path.is_file() and path.stat().st_nlink==1
         and path.stat().st_size<2048,"请在全新专用窗口复核上场")
    rec=json.loads(path.read_bytes())
    need(re.fullmatch("[0-9a-f]{24}",rec["id"]) and portal.integer(rec["minutes"])
         and rec["site_hash"]==portal.fingerprint(w.site)
         and time.time()>rec["submitted"]+60*rec["minutes"]+60,
         "请先核实原官网，过了上场时限和停机预留再复核")
    first=None
    if rec.get("mode")=="attended":
        for _ in range(2):
            owner_obs,bal_obs=point_ledger.observe(w,stopped=True)
            need(owner_obs==rec["owner"],"账号或停机状态未核实，保留待核实记录")
            first=owner_obs,bal_obs
        need(json.loads(path.read_bytes())==rec)
        persist(path.with_name("aup-checked-"+rec["id"]+".json"),dict(rec,state="checked_stopped",charge=None))
        path.unlink()
        return dict(checked=True)
    for _ in range(2):
        portal.clear_detail(w.context)
        account,count=portal.stopped(w.context,w.site)
        need(first is None or first==(account,count),"两次会话统计不同，保留待核实记录")
        first=account,count
        need(account==rec["owner"] and count in (rec["before"],rec["before"]+1),
             "账号或用量已变化，无法恢复")
        detail=portal.last_detail(w.context)
        if detail and count==rec["before"]+1 and rec.get("accelerator") and "prior_starts" in rec:
            prior=set(rec["prior_starts"])
            matched=[item for item in detail["complete"]
                     if item[1]==rec["accelerator"] and item[0] not in prior
                     and portal.instant(item[0])>=rec["submitted"]-2]
            need(len(matched)==1,"新增完成会话与本场配置不符，保留待核实记录")
    need(json.loads(path.read_bytes())==rec)
    persist(path.with_name("aup-checked-"+rec["id"]+".json"),dict(rec,state="checked_stopped",charge=None))
    path.unlink()
    return dict(checked=True)


class Managed:
    def __init__(self,window):
        self.w=window
        self.offer=None
        self.points=None
        self.state="idle"
        self.last={}
        self.attempt=False
        self.stop_sent=False
        self.stop_confirmed=False
        self.started=None
        self.session_id=None
        self.prior_starts=frozenset()
        self.count_on_complete=False
        self.stop_confirm_button=None
        self.next_poll=0
        self.cancel=False

    @property
    def active(self):
        return self.attempt and self.state not in {"stopped","uncertain"}

    def preview(self,body):
        w=self.w
        self.offer=None
        need(not self.attempt and not w.sent,"本场已提交")
        options=w.inventory()["cards"]
        card=next((c for c in options if c==body["card"]),None)
        need(card is not None,"请选择本次有效目录内的单卡")
        m,b=body["minutes"],body["budget"]
        need(portal.integer(b),"请填写本场积分上限")
        project=validate(body["settings"],card,m)
        page=w.catalog[1]
        quote=portal.configure_card(page,w.site,card,m,b)
        owner=portal.identify(page)
        scope=point_ledger.bind(w,owner)
        good=portal.coverage(w.site,card,quote,owner)
        rows=point_ledger.ledger(scope)
        previous=marker().exists() or any(row["closing"] is None for row in rows)
        allowed=good and not previous and not quote["blocked"]
        receipt=dict(quote,card=card,covered=good,previous=previous,allowed=allowed,history=rows,
                     project=project["sha256"],ticket=secrets.token_hex(16) if allowed else None)
        if allowed:
            self.offer=(page,owner,quote,card,body["settings"],time.monotonic()+60,receipt["ticket"])
        return receipt

    def launch(self,body):
        w=self.w
        need(self.offer and not w.sent and not self.attempt and body["authorize"] is True,
             "当前无法自动开机，请重新核价")
        page,owner,quote,card,settings,until,ticket=self.offer
        self.offer=None
        need(body["ticket"]==ticket and settings==body["settings"] and time.monotonic()<until,
             "报价失效或任务已变更")
        project=validate(settings,card,quote["minutes"])
        from .deploy_export import build
        build(settings)  # validate the frozen engine before spending anything
        need(len(w.context.pages)==1 and w.context.pages[0] is page,"仅保留一个官网资源选择页")
        portal.clear_detail(w.context)
        self.owner,self.before=portal.stopped(w.context,w.site)
        detail=portal.last_detail(w.context)
        self.prior_starts=(detail["starts"] if detail and detail["owner"]==self.owner
                           and detail["count"]==self.before else frozenset())
        need(owner==self.owner==portal.identify(page) and card in w.inventory()["cards"]
             and w.catalog[1] is page and portal.coverage(w.site,card,quote,owner)
             and not quote["blocked"] and time.monotonic()<until
             and portal.read_quote(page,w.site,card,quote["minutes"],quote["budget"])==quote,
             "账号、价格、规格、授权或库存已变化，已取消开机")
        scope=point_ledger.bind(w,owner)
        need(all(row["closing"] is not None for row in point_ledger.ledger(scope)),"请先核实上次积分记录")
        button=page.locator("aside:visible").get_by_role("button",name="Launch Server",exact=True)
        def fresh():
            # Reserve the full click timeout after both final read and durable write.
            current=w.inventory()
            return (card in current["cards"] and current.get("ttl",300)>5 and w.catalog[1] is page
                    and portal.coverage(w.site,card,quote,owner) and time.monotonic()+5<until)
        need(fresh(),"报价或目录即将过期，请重新核实")
        self.settings=settings
        self.card=card
        self.page=page
        self.quote=quote
        self.status=portal.policy["status"]
        self.stop_button=portal.policy["stop_button"]
        self.stop_confirm_button=portal.policy.get("stop_confirm_button")
        self.count_on_complete=bool(portal.policy.get("count_on_complete",False))
        self.number=secrets.token_hex(12)
        self.since=time.time()
        self.zero=time.monotonic()
        self.end=self.zero+quote["minutes"]*60-60
        try:
            persist(marker(),dict(id=self.number,submitted=int(self.since),minutes=quote["minutes"],
                                  owner=self.owner,before=self.before,site_hash=portal.fingerprint(w.site),
                                  balance=quote["balance"],resource=card["resource"],accelerator=card["accelerator"],
                                  estimate=quote["cost"],project=project["sha256"],
                                  count_on_complete=self.count_on_complete,
                                  prior_starts=sorted(self.prior_starts)[:32]))
        except OSError:
            raise Denied("有未核实的申请或无法记录本场，禁止开机") from None
        try:
            need(fresh(),"本场报价已过期，未申请算力")
            try:
                point_ledger.record(self)
            except Exception:
                raise Denied("无法保存开机前账目，未申请算力。请核实账本后再操作") from None
            need(fresh(),"开场记账后报价过期，未申请算力")
        except Exception:
            rollback_issue=False
            if self.points:
                try:
                    point_ledger.ledger(scope,withdraw=self.number)
                except Exception:
                    rollback_issue=True
                self.points=None
            path=marker()
            try:
                if path.exists() and json.loads(path.read_bytes())["id"]==self.number:
                    path.unlink()
            except Exception:
                pass
            if rollback_issue:
                raise Denied("未申请算力，但本机开场账目回滚时被锁定，请刷新账本并核对未结记录") from None
            raise
        self.attempt=True
        self.state="starting"
        try:
            button.click(timeout=4500,no_wait_after=True)
        except Exception:
            self.state="uncertain"
        return self.view()

    def view(self):
        need(self.attempt,"尚未申请")
        return dict(phase=self.state,task=self.number,remote=self.last,stop_sent=self.stop_sent,points=self.points,
                    charge=None,remaining=max(0,int(self.end-time.monotonic())) if self.active else 0)

    def bind(self):
        w=self.w
        portal.clear_detail(w.context)
        snap=snapshot(w.context,w.site)
        detail=portal.last_detail(w.context)
        if detail and detail["owner"]==snap[0] and detail["count"]==snap[1]:
            record=(detail["owner"],detail["count"],detail["active"])
        else:
            record=snap
        start,sid=portal.bind_session(record,self.owner,self.before,self.card["accelerator"],
                                      self.since,self.status,count_on_complete=self.count_on_complete,
                                      prior_starts=self.prior_starts,expected_start=self.started,
                                      expected_id=self.session_id)
        self.started=start
        self.session_id=sid

    def check_lab(self):
        w=self.w
        need(self.page is w.target_page(),"仅允许本次申请跳转的工作区")
        portal.match_lab(self.page,w.site,self.owner)

    def verify_send(self,settings):
        need(self.state=="workspace" and not self.cancel and self.settings==settings and
             self.end-time.monotonic()>settings["choice"]["seconds"]+40,"工作区、时间或本场设置不匹配")
        self.check_lab()
        self.bind()

    def finish(self):
        w=self.w
        self.state="uncertain"
        need(self.started and not self.stop_sent)
        self.bind()
        p=portal.home(w.context,w.site)
        try:
            need(portal.identify(p)==self.owner)
            button=portal.locate_stop_button(p,self.stop_button)
            pre_existing=False
            if self.stop_confirm_button:
                loc=p.get_by_role("button",name=self.stop_confirm_button,exact=True)
                if hasattr(loc,"all"):
                    pre_existing=any(item.is_visible() for item in loc.all())
            self.bind()
            need(p.url==w.site+"/hub/home" and portal.identify(p)==self.owner)
            self.stop_sent=True
            button.click(timeout=4000,no_wait_after=True)
            if self.stop_confirm_button:
                confirm=portal.locate_confirm_button(p,self.stop_button,self.stop_confirm_button,pre_existing)
                self.bind()
                need(p.url==w.site+"/hub/home" and portal.identify(p)==self.owner)
                confirm.click(timeout=4000,no_wait_after=True)
                self.stop_confirmed=True
            # Keep the official page alive until the two fresh status checks succeed.
            self.stop_page=p
        except Exception:
            if not self.stop_sent:
                p.close()
            else:
                self.stop_page=p
            raise
        self.state="stopping"
        self.verify_until=time.monotonic()+45

    def tick(self):
        if not self.active or time.monotonic()<self.next_poll:
            return
        self.next_poll=time.monotonic()+1.5
        w=self.w
        try:
            if self.state=="stopping":
                expected=((self.started,self.card["accelerator"],self.session_id)
                          if self.session_id is not None else (self.started,self.card["accelerator"]))
                try:
                    for _ in range(2):
                        need(portal.stopped(w.context,w.site,expected)==(self.owner,self.before+1))
                except Exception:
                    if time.monotonic()>=self.verify_until:
                        self.state="uncertain"
                    return
                path=marker()
                opening=json.loads(path.read_bytes())
                need(opening["id"]==self.number)
                persist(path.with_name("aup-"+self.number+".json"),dict(opening,
                        state="stopped",result=self.last.get("state"),rows=self.last.get("rows"),charge=None))
                path.unlink()
                self.state="stopped"
                try:
                    if not self.stop_page.is_closed():
                        self.stop_page.close()
                except Exception:
                    pass
                try:
                    if self.points and not self.points.get("error"):
                        point_ledger.settle(self)
                except Exception:
                    # Stopped and settled are separate facts. Keep the opening observation.
                    pass
                return
            if self.state=="starting":
                try:
                    self.check_lab()
                    self.bind()
                except Exception:
                    if time.monotonic()>min(self.end,self.zero+90):
                        self.state="uncertain"
                    return
                self.state="workspace"
            if self.cancel or time.monotonic()>=self.end:
                self.finish()
                return
            if w.sent:
                try:
                    self.check_lab()
                    self.last=w.output()[1]
                    self.fail_since=None
                except Exception:
                    if not getattr(self,"fail_since",None):
                        self.fail_since=time.monotonic()
                    if time.monotonic()-self.fail_since>25:
                        self.finish()
                    return
                self.state="working"
                if self.last["state"] in ("completed","failed","cancelled","rejected"):
                    self.finish()
        except Exception:
            self.state="uncertain"

    def command(self,action,body):
        if action=="reconcile":
            return reconcile(self.w)
        if action=="quote":
            return self.preview(body)
        if action=="start":
            return self.launch(body)
        if action=="cancel":
            need(self.active,"请在官网核实本场")
            self.cancel=True
            self.next_poll=0
        return self.view()
