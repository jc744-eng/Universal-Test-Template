"""S3-A only. Private lab database, no provider interface or billable action."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import stat
import time
import threading

from .compute import money, show

ORIGIN = "offline_budget_simulation"
SCHEMA = """
CREATE TABLE provider_bills (
    ticket TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES budgets(scope),
    payload TEXT NOT NULL);
CREATE TRIGGER immutable_bill BEFORE UPDATE ON provider_bills
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER keep_bill BEFORE DELETE ON provider_bills
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TABLE lifecycle (
    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL REFERENCES budgets(scope),
    op TEXT NOT NULL, intent TEXT NOT NULL REFERENCES quotes(intent),
    payload TEXT NOT NULL);
CREATE INDEX lifecycle_lookup ON lifecycle(scope,op,seq);
CREATE TRIGGER immutable_lifecycle BEFORE UPDATE ON lifecycle
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER keep_lifecycle BEFORE DELETE ON lifecycle
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TABLE receipts (
    ticket TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES budgets(scope), op TEXT NOT NULL,
    intent TEXT NOT NULL REFERENCES quotes(intent), payload TEXT NOT NULL, UNIQUE(scope,op));
CREATE TABLE identity (id BLOB PRIMARY KEY);
CREATE TABLE guard.head (id BLOB PRIMARY KEY, checksum TEXT NOT NULL);
CREATE TABLE quotes (
    scope TEXT NOT NULL REFERENCES budgets(scope), intent TEXT PRIMARY KEY,
    snapshot TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)));
CREATE TRIGGER immutable_quote BEFORE UPDATE OF scope,intent,snapshot ON quotes
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER keep_quote BEFORE DELETE ON quotes
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TABLE IF NOT EXISTS budgets (
    scope TEXT PRIMARY KEY, ceiling INTEGER NOT NULL, expires INTEGER NOT NULL,
    source TEXT NOT NULL CHECK(source='offline_budget_simulation'));
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL REFERENCES budgets(scope),
    op TEXT NOT NULL, intent TEXT NOT NULL REFERENCES quotes(intent), status TEXT NOT NULL, reason TEXT NOT NULL,
    at INTEGER NOT NULL, quote TEXT NOT NULL, version TEXT NOT NULL, evidence TEXT NOT NULL,
    requested INTEGER NOT NULL, prior INTEGER NOT NULL, held INTEGER NOT NULL, released INTEGER NOT NULL,
    settled INTEGER NOT NULL CHECK(settled>=0 AND ((status='settled' AND settled<=released AND released=requested AND held=0) OR (status!='settled' AND settled=0))), remaining INTEGER NOT NULL CHECK(remaining>=0),
    source TEXT NOT NULL CHECK(source='offline_budget_simulation'),
    CHECK(remaining=prior-held+released-settled), UNIQUE(scope,op,status));
CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT,'immutable'); END;
"""


def check(ok):
    if not ok:
        raise ValueError("invalid offline intent")


def code(value):
    check(type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}",value))
    return value


def digest(values):
    return sha256(json.dumps(values,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def isolated():
    check(getattr(sys,"_utt_offline_ready",False) is True and
          getattr(sys,"_utt_offline_guard_installed",False) is True)
    root = Path(os.environ["UTT_OFFLINE_ROOT"])
    expected = Path(os.environ["UTT_TEMPLATE_DIR"])/"_work"
    check(root == Path(os.environ["UTT_AUDIT_ARTIFACTS"]) and
          Path(os.environ["UTT_DATA_DIR"]).is_relative_to(root))
    check(root.is_absolute() and root.resolve()==root and root.parent==expected and root.is_dir())
    return root


@dataclass(frozen=True)
class Budget:
    platform: str
    instance: str
    tenant: str
    subject: str
    budget: str
    unit: str
    limit: str
    expires: int

    def __post_init__(self):
        for item in (self.platform,self.instance,self.tenant,self.subject,self.budget,self.unit):
            code(item)
        check(type(self.expires) is int and 0 < self.expires < 2**53)
        money(self.limit)

    @property
    def owner(self):
        return digest([self.platform,self.instance,self.tenant,self.subject])

    @property
    def scope(self):
        return digest([self.owner,self.budget,self.unit,self.expires])


@dataclass(frozen=True)
class Quote:
    scope: str
    key: str
    version: str
    evidence: str
    upper: str
    expires: int
    bounded: bool = True

    def __post_init__(self):
        for item in (self.scope,self.key,self.version,self.evidence):
            code(item)
        money(self.upper)
        check(type(self.expires) is int and 0 < self.expires < 2**53 and self.bounded is True)

    @property
    def fingerprint(self):
        return digest(vars(self))


def public(row):
    event = dict(row)
    for k in ("requested","prior","held","released","settled","remaining"):
        event[k] = show(event[k])
    return dict(event,simulated=True)


_local_gate = threading.RLock()


@contextmanager
def session_gate():
    """Serialize path checks and opening both DB files with journal cleanup.

    This lock is independent of SQLite. A process exit releases the OS lock,
    allowing SQLite to recover hot journals before checking the history.
    """
    root = isolated()
    lock = root/"budget.lock"
    check(lock.resolve()==lock and not lock.is_symlink())
    with _local_gate, lock.open("a+b") as handle:
        check(os.fstat(handle.fileno()).st_nlink==1)
        if os.name=="nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX)
        yield


class Ledger:
    """One DB for all synthetic scopes within an isolated runner session."""
    def __init__(self, budget, *, initialize=False):
        self.budget = budget
        with session_gate():
            self.prepare(initialize)
        with self.transaction(write=initialize) as db:
            if initialize:
                db.execute("INSERT OR IGNORE INTO budgets VALUES (?,?,?,?)",
                           (budget.scope,money(budget.limit),budget.expires,ORIGIN))
            self.balance(db)

    def prepare(self,initialize):
        root = isolated()
        self.path = root/"offline-budget.sqlite3"
        self.anchor = root/"offline-budget-head.sqlite3"
        permit = root/"budget.new"
        seal = root/"budget.id"
        # Only the runner issues this permit, once per new isolation root.
        # An interrupted initial setup must fail closed, never recreate files.
        fresh = initialize and permit.exists()
        if fresh:
            check(not any(p.exists() for p in (seal,self.path,self.anchor)))
            permit.rename(seal)
        check(seal.resolve()==seal and seal.stat().st_nlink==1)
        self.identity = seal.read_bytes()
        check(len(self.identity)==32)
        if fresh:
            with closing(self.connect(create=True)) as db:
                db.executescript("BEGIN IMMEDIATE;"+SCHEMA)
                db.execute("INSERT INTO identity VALUES (?)",(self.identity,))
                db.execute("INSERT INTO guard.head VALUES (?,?)",(self.identity,self.checksum(db)))
                db.commit()

    @staticmethod
    def checksum(db):
        # Check the full lab history, including policies with no events yet.
        # This small offline ledger favors simple replay over incremental caching.
        return digest([[tuple(row) for row in db.execute(
            "SELECT * FROM "+table+" ORDER BY rowid")]
            for table in ("budgets","quotes","events","lifecycle","receipts","provider_bills")])

    def connect(self,create=False):
        check(self.path.parent==isolated())
        seal=self.path.with_name("budget.id")
        check(seal.resolve()==seal and seal.read_bytes()==self.identity)
        for base in (self.path,self.anchor):
            for suffix in ("","-journal","-wal","-shm"):
                path=base.with_name(base.name+suffix)
                try:
                    info=path.lstat()
                except FileNotFoundError:
                    check(suffix or create)
                    continue
                check(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and
                      not (getattr(info,"st_file_attributes",0) & 1024))
                if not suffix:
                    check(not create and info.st_size>0)
        mode="?mode=rwc" if create else "?mode=rw"
        db=sqlite3.connect(self.path.as_uri()+mode,uri=True,isolation_level=None,timeout=2)
        try:
            db.row_factory=sqlite3.Row
            db.execute("ATTACH DATABASE ? AS guard",(self.anchor.as_uri()+mode,))
            db.execute("PRAGMA foreign_keys=ON")
            # Attached databases must use rollback journals for atomic commits.
            for alias in ("main","guard"):
                check(db.execute(f"PRAGMA {alias}.journal_mode").fetchone()[0]=="delete")
                db.execute(f"PRAGMA {alias}.synchronous=FULL")
            return db
        except Exception:
            db.close()
            raise

    @contextmanager
    def transaction(self,write=True):
        with session_gate(), closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            head=db.execute("SELECT id,checksum FROM guard.head").fetchall()
            ids=db.execute("SELECT id FROM main.identity").fetchall()
            check(len(head)==len(ids)==1 and head[0][0]==ids[0][0]==self.identity
                  and head[0][1]==self.checksum(db))
            yield db
            if write:
                db.execute("UPDATE guard.head SET checksum=?",(self.checksum(db),))
            db.commit()

    def activate(self,quotes):
        """Persist immutable quote fields; a retired intent cannot become live again."""
        with self.transaction() as db:
            scope=self.budget.scope
            previous={row[0]:row[1] for row in db.execute(
                "SELECT intent,active FROM quotes WHERE scope=?",(scope,))}
            for q in quotes:
                check(q.scope==scope and previous.get(q.fingerprint,1))
            db.execute("UPDATE quotes SET active=0 WHERE scope=?",(scope,))
            for q in quotes:
                db.execute("""INSERT INTO quotes VALUES (?,?,?,1)
                    ON CONFLICT(intent) DO UPDATE SET active=1""",
                    (scope,q.fingerprint,json.dumps(vars(q),sort_keys=True)))

    def balance(self,db):
        b=self.budget
        policy=db.execute("SELECT * FROM budgets WHERE scope=?",(b.scope,)).fetchone()
        check(policy and policy["ceiling"]==money(b.limit) and policy["expires"]==b.expires)
        last=db.execute("SELECT remaining FROM events WHERE scope=? ORDER BY seq DESC LIMIT 1",
                        (b.scope,)).fetchone()
        return last[0] if last else policy["ceiling"]

    def last(self,db,operation):
        return db.execute("SELECT * FROM events WHERE scope=? AND op=? ORDER BY seq DESC LIMIT 1",
                          (self.budget.scope,code(operation))).fetchone()

    def append(self,db,op,fp,status,reason,at,key,version,evidence,requested,prior,held=0,released=0,settled=0):
        db.execute("""INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (self.budget.scope,op,fp,status,reason,at,key,version,evidence,
                    requested,prior,held,released,settled,prior-held+released-settled,ORIGIN))
        return public(self.last(db,op))

    def reserve(self,op,quote,current):
        check(type(quote) is Quote and quote.scope==self.budget.scope)
        with self.transaction() as db:
            prior=self.balance(db)
            old=self.last(db,op)
            if old:
                check(old["intent"]==quote.fingerprint)
                return public(old)
            row=db.execute("SELECT active FROM quotes WHERE scope=? AND intent=?",
                           (self.budget.scope,quote.fingerprint)).fetchone()
            check(row and row["active"])
            now=int(time.time())
            amount=money(quote.upper)
            reason="accepted"
            if current()!=quote:
                reason="quote_changed"
            elif now>=min(self.budget.expires,quote.expires):
                reason="expired"
            elif amount>prior:
                reason="insufficient"
            ok=reason=="accepted"
            return self.append(db,op,quote.fingerprint,"held" if ok else "rejected",reason,
                               now,quote.key,quote.version,quote.evidence,amount,prior,amount if ok else 0)

    def cancel_unsubmitted(self,op):
        # Serialize with dispatch. A durable claim or provider record forbids
        # this pre-submission path even after cancellation or shutdown.
        with self.transaction() as db:
            prior=self.balance(db)
            old=self.last(db,op)
            check(old and old["status"] in ("held","released") and old["source"]==ORIGIN)
            for table in ("lifecycle","receipts"):
                check(db.execute("SELECT 1 FROM "+table+" WHERE scope=? AND op=? LIMIT 1",
                                 (self.budget.scope,op)).fetchone() is None)
            if old["status"]=="released":
                return public(old)
            return self.append(db,op,old["intent"],"released","never_dispatched",int(time.time()),
                               old["quote"],old["version"],old["evidence"],old["requested"],prior,released=old["held"])

    def report(self):
        b=self.budget
        with self.transaction(False) as db:
            available=self.balance(db)
            events=[public(r) for r in db.execute("SELECT * FROM events WHERE scope=? ORDER BY seq",(b.scope,))]
            history=[dict(json.loads(row["payload"]),sequence=row["seq"]) for row in
                     db.execute("SELECT seq,payload FROM lifecycle WHERE scope=? ORDER BY seq",(b.scope,))]
            quotes=[]
            for row in db.execute("SELECT * FROM quotes WHERE scope=? ORDER BY rowid",(b.scope,)):
                q=Quote(**json.loads(row["snapshot"]))
                check(q.scope==b.scope and q.fingerprint==row["intent"])
                quotes.append(dict(vars(q),intent=q.fingerprint,active=bool(row["active"]),
                                   simulated=True,source=ORIGIN))
            from .offline_settlement import summaries
            from .environment_evidence import simulation_records
            snapshots = summaries(history)
            return dict(snapshots=snapshots, environments=simulation_records(history, snapshots),
                        source=ORIGIN,simulated=True,can_apply=False,owner=b.owner,scope=b.scope,quotes=quotes,history=history,
                        budget=b.budget,unit=b.unit,expires=b.expires,limit=show(money(b.limit)),
                        available=show(available),events=events)
