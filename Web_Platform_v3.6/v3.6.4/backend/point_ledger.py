"""Private per-account quota observations, kept separate from provider settlement."""
from contextlib import closing
import hashlib
import re
import secrets
import sqlite3
import time
from . import portal
from .deploy_spec import need, Denied


def bucket(site, owner):
    return hashlib.sha256((site+"\n"+owner).encode()).hexdigest()


def database():
    from .config import DATA_DIR
    return DATA_DIR/"aup-points.sqlite3"


def amount(value):
    return type(value) is int and 0<=value<=10**9


def current(page):
    # Only read the visible quota label, never the account's usage history here.
    item=page.get_by_text(re.compile(r"^\s*(?:·\s*)?(?:Quota:\s*)?[0-9]{1,9}\s+min\s+remaining\s*$"))
    item.wait_for(timeout=3500)
    text=item.inner_text().strip()
    match=re.fullmatch(r"(?:·\s*)?(?:Quota:\s*)?([0-9]{1,9})\s+min\s+remaining",text)
    need(match and item.count()==1,"未能核实首页剩余额度")
    if "Quota:" not in text:
        need("Quota:" in item.locator("..").inner_text(),"余额单位未确认")
    return int(match[1])


def observe(w,stopped=False):
    p=portal.home(w.context,w.site)
    try:
        owner=portal.identify(p)
        if stopped:
            p.get_by_text("Stopped",exact=True).wait_for(timeout=4000)
            for label in portal.STOP_BUTTONS:
                loc=p.get_by_role("button",name=label,exact=True)
                if hasattr(loc,"all"):
                    need(not any(item.is_visible() for item in loc.all()),"官网仍显示停止按钮，请先确认已停机")
        value=current(p)
        need(p.url==w.site+"/hub/home" and owner==portal.identify(p),"请重新核实登录账号")
        return owner,value
    finally:
        p.close()


def bind(w,owner):
    if getattr(w,"points_owner",None) is None:
        w.points_owner=owner
    need(w.points_owner==owner,"专用窗口已切换账号，请关闭连接后重新登录")
    return bucket(w.site,owner)


def read(db,scope):
    rows=db.execute("""SELECT id,mode,resource,accelerator,gpu,minutes,estimate,opening,closing,
                         created,checked,declared,declared_at FROM sessions
                         WHERE scope=? ORDER BY created DESC,rowid DESC""",(scope,))
    extras={}
    for obs in db.execute("""SELECT session_id,balance,observed_at FROM balance_observations
                             WHERE scope=? AND kind='recheck' ORDER BY seq ASC""",(scope,)):
        extras.setdefault(obs["session_id"],[]).append(dict(balance=obs["balance"],observed_at=obs["observed_at"]))
    result=[]
    for row in rows:
        item=dict(row)
        item["net"]=None if item["closing"] is None else item["opening"]-item["closing"]
        rechecks=[dict(o,net=item["opening"]-o["balance"]) for o in extras.get(item["id"],[])]
        if rechecks:
            item["rechecks"]=rechecks
        result.append(item)
    return result


def ledger(scope, *, create=None, close=None, recheck=None, declare=None, withdraw=None):
    path=database()
    for suffix in ("","-journal","-wal","-shm"):
        item=path.with_name(path.name+suffix)
        need(item.resolve()==item and not item.is_symlink() and
             (not item.exists() or item.is_file() and item.stat().st_nlink==1),"账本路径异常")
    try:
        with closing(sqlite3.connect(path,timeout=1)) as db,db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS sessions(
                id TEXT PRIMARY KEY,scope TEXT NOT NULL,mode TEXT NOT NULL,resource TEXT NOT NULL,
                accelerator TEXT NOT NULL,gpu TEXT NOT NULL,minutes INTEGER,estimate INTEGER,opening INTEGER,
                closing INTEGER,created INTEGER,checked INTEGER,declared INTEGER,declared_at INTEGER)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS single_entry ON sessions(scope)
                          WHERE closing IS NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS balance_observations(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT NOT NULL,scope TEXT NOT NULL,
                kind TEXT NOT NULL,balance INTEGER NOT NULL,observed_at INTEGER NOT NULL)""")
            now=int(time.time())
            if create:
                number,mode,card,q=create
                need(amount(q["balance"]) and amount(q["cost"]) and portal.integer(q["minutes"]))
                try:
                    db.execute("""INSERT INTO sessions(id,scope,mode,resource,accelerator,gpu,minutes,
                        estimate,opening,created) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (number,scope,mode,card["resource"],card["accelerator"],q["gpu"],
                         q["minutes"],q["cost"],q["balance"],now))
                    db.execute("""INSERT INTO balance_observations(session_id,scope,kind,balance,observed_at)
                        VALUES(?,?,?,?,?)""",(number,scope,"opening",q["balance"],now))
                except sqlite3.IntegrityError:
                    raise Denied("有未核账记录，请先结束上笔记账") from None
            if withdraw:
                # Only the just-created, never-submitted reservation can be rolled back.
                changed=db.execute("""DELETE FROM sessions WHERE id=? AND scope=? AND mode IN ('managed','attended')
                                      AND closing IS NULL AND declared IS NULL""",(withdraw,scope))
                need(changed.rowcount==1,"申请已取消，开场记录需复核")
                db.execute("""DELETE FROM balance_observations WHERE session_id=? AND scope=?
                              AND kind='opening'""",(withdraw,scope))
            if close:
                number,value=close
                need(amount(value),"余额不可用，已保留开场记录")
                change=db.execute("""UPDATE sessions SET closing=?,checked=? WHERE id=? AND scope=?
                                     AND closing IS NULL""",(value,now,number,scope))
                need(change.rowcount==1,"账目不存在或已经记录")
                db.execute("""INSERT INTO balance_observations(session_id,scope,kind,balance,observed_at)
                    VALUES(?,?,?,?,?)""",(number,scope,"closing",value,now))
            if recheck:
                number,value=recheck
                need(amount(value),"余额不可用，已保留原记录")
                row=db.execute("""SELECT id FROM sessions WHERE id=? AND scope=?
                                  AND closing IS NOT NULL AND declared IS NULL""",(number,scope)).fetchone()
                need(row is not None,"请先完成首次停机核对，已录入实扣的记录不再补采")
                db.execute("""INSERT INTO balance_observations(session_id,scope,kind,balance,observed_at)
                    VALUES(?,?,?,?,?)""",(number,scope,"recheck",value,now))
            if declare:
                number,value=declare
                need(amount(value),"请输入已核实的非负整数积分")
                change=db.execute("""UPDATE sessions SET declared=?,declared_at=? WHERE id=? AND scope=?
                                     AND closing IS NOT NULL AND declared IS NULL""",(value,now,number,scope))
                need(change.rowcount==1,"须先核对余额，不能重复登记")
            return read(db,scope)
    except sqlite3.OperationalError:
        raise Denied("本机积分账本正被锁定或无法写入，未改动已有记录，请稍后重试") from None


def compare(w,body):
    need(not w.managed.attempt and not w.sent,"已有任务，禁止更改配置")
    w.managed.offer=None
    w.interactive_quote=None
    selected=next((c for c in w.inventory()["cards"] if c==body["card"]),None)
    need(selected and portal.integer(body["minutes"]),"请选择有效配置与时长")
    page=w.catalog[1]
    owner=portal.identify_context(page,w.site)
    scope=bind(w,owner)
    q=portal.configure_card(page,w.site,selected,body["minutes"],portal.PREVIEW)
    page.wait_for_timeout(300)
    need(portal.read_quote(page,w.site,selected,body["minutes"],portal.PREVIEW)==q
         and owner==portal.identify_context(page,w.site) and selected in w.inventory()["cards"],
         "官网报价、账号或目录正在变化，请刷新")
    return scope,dict(q,card=selected,observed=int(time.time()))


def handle(w,action,body):
    need(not w.managed.active,"任务运行中，请等本场结束")
    stamp=int(time.time())
    preview=None
    if action in ("history","usage_history"):
        p=portal.home(w.context,w.site)
        try:
            owner=portal.identify(p)
            need(p.url==w.site+"/hub/home")
            scope=bind(w,owner)
            if action=="usage_history":
                info=portal.usage_history(p,w.site,owner)
                return dict(recent=info["recent"],total=info["count"],observed=stamp)
            return dict(rows=ledger(scope))
        finally:
            p.close()
    if action in ("compare","meter"):
        scope,preview=compare(w,body)
        value=preview["balance"]
        if action=="meter":
            who,before=observe(w,True)
            need(bind(w,who)==scope and before==value and preview["cost"]<=value
                 and not preview["blocked"],
                 "请确认已停止、所选型号可识别且余额一致")
            rows=ledger(scope,create=(secrets.token_hex(12),"manual",preview["card"],preview))
        else:
            rows=ledger(scope)
            if not preview["blocked"]:
                # Bound to this connection, account and exact displayed offer. Never persisted.
                preview["quote_id"]=secrets.token_hex(16)
                w.interactive_quote=(scope,dict(preview),time.monotonic()+300)
    else:
        owner,value=observe(w,action in ("checkout","recheck"))
        scope=bind(w,owner)
        if action in ("checkout","recheck"):
            who,again=observe(w,True)
            need(owner==who and again==value,"余额未稳定或账号发生变化，请稍后复核")
            rows=ledger(scope,**{("close" if action=="checkout" else "recheck"):(body["id"],value)})
        elif action=="declare":
            need(body["confirmed"] is True,"请先核实账单")
            rows=ledger(scope,declare=(body["id"],body["points"]))
        else:
            rows=ledger(scope)
    return dict(balance=value,observed=stamp,rows=rows,preview=preview)


def record(m):
    """Durably reserve the exact opening balance before submitting any paid action."""
    scope=bucket(m.w.site,m.owner)
    rows=ledger(scope,create=(m.number,"managed",m.card,m.quote))
    m.points=next(row for row in rows if row["id"]==m.number)


def settle(m):
    # Missing, unstable, or unchanged-immediately-after-paid-stop quota never closes the row.
    first=observe(m.w,True)
    second=observe(m.w,True)
    need(first==second and first[0]==m.owner,"停机后额度待核")
    if m.quote.get("cost",0)>0 and first[1]==m.quote["balance"]:
        raise Denied("停机后余额暂未变化，可能存在延迟结算，请稍后手动核对余额")
    scope=bucket(m.w.site,m.owner)
    rows=ledger(scope,close=(m.number,first[1]))
    m.points=next(row for row in rows if row["id"]==m.number)
