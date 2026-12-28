"""Local, explicit, single-use manual sessions. No managed resource or experiment ledger."""
import json
import os
import secrets
import threading
import time
from . import cloud_accounts as accounts, cloud_runtime as runtime, config
from . import workspace_hub as hub
from .workspace_plan import Blocked, fingerprint, require, validate
from .workspace_probe import Probe

_lock = threading.Lock()
_active = {}
HEARTBEAT = 25


def execution_open():
    return os.getenv("UTT_MANUAL_WORKSPACE_EXECUTE") == "1"


def registry():
    return accounts._safe(config.DATA_DIR / "manual_workspace_v1")


def interrupted():
    root = registry()
    if not root.exists():
        return False
    # Never resume/operate from disk. Only surface the existence of a handoff warning.
    return any(not accounts._safe(p / "handed_off").is_file() for p in root.iterdir())


class Session:
    def __init__(self, plan, summary):
        self.plan, self.summary = plan, summary
        self.ticket = secrets.token_hex(32)
        self.binding = self.key = self.path = self.proof = None
        self.probe = self.folder = None
        self.stage = "read"
        self.busy = True
        self.abort = threading.Event()
        self.events = []
        self.deadline = time.monotonic() + plan["cutoff"] - time.time()
        self.pulse = time.monotonic()

    def check(self):
        now = time.monotonic()
        require(not self.abort.is_set(), "cancelled")
        require(fingerprint(self.plan) == self.summary["scope"], "scope")
        require(now - self.pulse < HEARTBEAT and now < self.deadline
                and self.plan["begin"] <= time.time() < self.plan["cutoff"], "expired")
        if self.stage != "read" and self.busy:
            require(execution_open(), "execution_closed")

    def cancelled(self):
        try:
            self.check()
            return False
        except Blocked:
            return True

    def record(self, event, **details):
        row = dict(event=event, utc_epoch=int(time.time()), **details)
        if self.folder is not None:
            from utt.storage import atomic_write_json
            target = accounts._safe(self.folder / ("%04d.json" % len(self.events)))
            atomic_write_json(target, row)
        self.events.append(row)

    def reserve(self):
        require(not interrupted(), "previous")
        folder = accounts._safe(registry() / self.key)
        try:
            folder.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise Blocked("used") from None
        self.folder = folder
        self.record("manual_handoff_required", **self.summary, cutoff=self.plan["cutoff"],
                    end=self.plan["end"], begin=self.plan["begin"], binding=self.binding,
                    unit=self.plan["unit"], budget=self.plan["budget"],
                    environment="offline" if runtime._offline_tests else "manual")

    def step(self, action):
        with hub.Connection(self) as link:
            if action == "read":
                facts = link.inspect()
                self.record("declarations_checked", **facts)
                self.stage = "observed" if self.plan["level"] == "read" else "probe"
                return
            link.verify()
            if action == "probe":
                self.reserve()
                self.probe = Probe(link)
                self.probe.probe()
                if self.plan["model"] is not None:
                    self.stage = "predict"
                    return
            else:
                self.probe.link = link
                self.probe.model()
            self.probe.finish()
            self.check()
            self.record("handed_back_to_owner", shutdown_confirmed=False)
            accounts._safe(self.folder / "handed_off").touch(exist_ok=False)
            self.stage = "done"


def options():
    return dict(revision=runtime.revision(), read_enabled=hub.enabled(), offline=runtime._offline_tests,
                execution_enabled=execution_open(), interrupted=interrupted(),
                profiles={k: dict(name=p["name"], tenant=p["tenant"])
                          for k, p in accounts.profiles().items() if p["platform"] == "aup"})


def dispatch(body):
    require(type(body) is dict and type(body.get("action")) is str)
    action = body["action"]
    if action in ("cancel", "heartbeat"):
        require(set(body) == {"action", "ticket"} and type(body["ticket"]) is str)
        with _lock:
            s = _active.get(body["ticket"])
            require(s, "expired")
            if action == "cancel":
                s.abort.set()
                _active.pop(s.ticket, None)
            else:
                s.check()
                s.pulse = time.monotonic()
        return dict(state=action)
    with runtime.request_slot() as admitted:
        require(admitted, "profile")
        if action == "options":
            require(set(body) == {"action"})
            return options()
        if action == "plan":
            require(set(body) == {"action", "plan"})
            summary = validate(body["plan"], time.time())
            summary["environment"] = "local_plan"
            summary["offline_test"] = runtime._offline_tests
            return dict(summary, state="local", permission_to_start=False)
        require(action in ("read", "probe", "predict"))
        require(set(body) == {"action", "plan", "scope", "ticket", "consent"}
                and type(body["ticket"]) is str and body["consent"] is True, "consent")
        summary = validate(body["plan"], time.time())
        require(summary["scope"] == body["scope"], "scope")
        with _lock:
            for tok, old in list(_active.items()):
                if not old.busy and old.cancelled():
                    _active.pop(tok)
            if action == "read":
                require(hub.enabled(), "closed")
                require(not _active and not body["ticket"], "busy")
                s = Session(body["plan"], summary)
                _active[s.ticket] = s
            else:
                s = _active.get(body["ticket"])
                require(s and not s.busy and s.stage == action and s.summary == summary
                        and s.plan["level"] in ("probe", "predict"), "expired")
                s.busy = True
        try:
            s.check()
            if action == "read":
                s.proof = hub.local_profile(s.plan)[1]
            s.step(action)
            with _lock:
                require(not s.abort.is_set(), "cancelled")
                s.busy = False
                if s.stage in ("observed", "done"):
                    _active.pop(s.ticket, None)
                return dict(state=s.stage, ticket=s.ticket if s.stage not in ("observed", "done") else "",
                            events=list(s.events), environment="offline" if runtime._offline_tests else "manual", **summary)
        except BaseException:
            with _lock:
                s.abort.set()
                _active.pop(s.ticket, None)
            if s.folder:
                s.record("manual_check_required", remote_state="unknown", retry=False)
            raise
