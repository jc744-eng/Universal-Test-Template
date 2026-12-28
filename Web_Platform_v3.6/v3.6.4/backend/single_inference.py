"""Project-free one-shot verification. No job queue, presets or replay worker."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing, contextmanager

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from utt import api_protocol, call_evidence, model_lab
from . import config

router = APIRouter(prefix="/api/single")
TTL = 180
FIXED = dict(protocol="chat-completions", stream=False, model_retries=0,
             retry_ambiguous=False, revision=None, timeout_seconds=30)
FIELDS = {"endpoint", "model", "auth", "key", "prompt", "temperature", "max_tokens", "rates"}
ZERO = dict(non_generation=0, transport=0, sent=0, peer=0)
SOURCES = dict(non_generation="generation-only; other routes prohibited",
               transport="R3 open_model admission", sent="complete HTTPConnection.request write",
               peer="HTTP status received (not proof of generation or billing)")


def sha(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def binding(ticket, settings):
    payload = json.dumps([settings, FIXED], sort_keys=True, allow_nan=False).encode()
    return hmac.new(ticket.encode(), payload, "sha256").hexdigest()


def admission(endpoint):
    # Never accept a client assertion of free service, price, credit or permission.
    parts = api_protocol.endpoint_parts(endpoint)
    if (parts.hostname in ("localhost", "127.0.0.1", "::1")
            and getattr(sys, "_utt_offline_ready", False) is True
            and getattr(sys, "_utt_offline_guard_installed", False) is True):
        return "isolated-loopback"
    return None  # No approved deployment-specific cost guarantee yet.


def validate(s):
    if not isinstance(s, dict) or set(s) != FIELDS:
        raise ValueError
    for k, limit in (("endpoint", 2048), ("model", 256), ("prompt", 512), ("key", 8192)):
        v = s[k]
        if not isinstance(v, str) or not v.strip() or len(v) > limit:
            raise ValueError
        if k != "prompt" and (not v.isprintable() or v.strip() != v):
            raise ValueError
        v.encode("utf-8")
    url = s["endpoint"]
    parts = api_protocol.endpoint_parts(url)
    if (not url.isascii() or not url.startswith(parts.scheme + "://")
            or not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[:a-fA-F0-9]+\])(?::[0-9]+)?", parts.netloc)
            or any(x in (".", "..") for x in parts.path.split("/"))
            or not re.fullmatch(r"/[a-zA-Z0-9._~:/+-]+", parts.path)):
        raise ValueError
    api_protocol.headers(s["auth"], s["key"])
    if s["key"] == config.ACCESS_TOKEN or any(c.isspace() for c in s["key"]):
        raise ValueError
    if type(s["max_tokens"]) is not int or not 1 <= s["max_tokens"] <= 256:
        raise ValueError
    if type(s["temperature"]) not in (int, float) or not 0 <= s["temperature"] <= 2:
        raise ValueError
    if s["rates"] is not None:
        call_evidence.validate({"rates": s["rates"]}, stream=False)


@contextmanager
def transaction():
    # All workers for one deployment use the same persistent local data directory.
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config.DATA_DIR / "single.sqlite3", timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                id TEXT PRIMARY KEY, token TEXT UNIQUE, binding TEXT, expires REAL,
                state TEXT NOT NULL, evidence TEXT NOT NULL)""")
            yield db


def lookup(db, rid):
    row = db.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if row is None:
        raise HTTPException(404, "没有该回执。")
    return row


def save(db, rid, state, evidence):
    db.execute("UPDATE receipts SET state=?, evidence=?, token=NULL, binding=NULL WHERE id=?",
               (state, json.dumps(evidence, allow_nan=False), rid))


def snapshot(rid, state, evidence):
    return {"id": rid, "state": state, **evidence}


def preview(s):
    validate(s)
    basis = admission(s["endpoint"])
    rid = secrets.token_hex(24)
    ticket = secrets.token_hex(32) if basis else None
    expires = time.time() + TTL
    evidence = dict(**FIXED, basis=basis, simulated=bool(basis), created=time.time(),
                    expires=expires, credential="temporary-model-key", auth=s["auth"],
                    endpoint_sha256=sha(s["endpoint"]), prompt_sha256=sha(s["prompt"]),
                    model_sha256=sha(s["model"]), temperature=s["temperature"],
                    max_tokens=s["max_tokens"], rates=s["rates"], counts=ZERO, sources=SOURCES,
                    success=False, http_status=None, billing_confirmed=False)
    state = "ready" if ticket else "blocked"
    with transaction() as db:
        db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)",
                   (rid, sha(ticket) if ticket else None, binding(ticket, s) if ticket else None,
                    expires, state, json.dumps(evidence, allow_nan=False)))
    return dict(snapshot(rid, state, evidence), ticket=ticket)


class Transport:
    def __init__(self, rid, settings, evidence):
        self.rid, self.settings, self.evidence = rid, settings, evidence

    def checkpoint(self, expected, state, **updates):
        with transaction() as db:
            row = lookup(db, self.rid)
            if row["state"] != expected:
                raise ValueError
            data = dict(self.evidence, **updates)
            save(db, self.rid, state, data)
        self.evidence = data

    def enter(self, request):
        s = self.settings
        expected = dict(model=s["model"], messages=[dict(role="user", content=s["prompt"])],
                        temperature=s["temperature"], max_tokens=s["max_tokens"], stream=False)
        auth = api_protocol.headers(s["auth"], s["key"])
        headers = dict((k.lower(), v) for k, v in request.header_items())
        if (request.get_method() != "POST" or request.full_url != s["endpoint"]
                or json.loads(request.data) != expected
                or any(headers.get(k.lower()) != auth.get(k) for k, _ in api_protocol.HEADERS.values())
                or time.time() >= self.evidence["expires"]
                or admission(request.full_url) != self.evidence["basis"]):
            raise ValueError
        self.checkpoint("claimed", "entered", request_sha256=sha(request.data),
                        counts=dict(ZERO, transport=1, sent=None, peer=None))

    def written(self):
        self.checkpoint("entered", "written", counts=dict(ZERO, transport=1, sent=1, peer=None))

    def received(self, code):
        self.checkpoint("written", "responded", http_status=code,
                        counts=dict(ZERO, transport=1, sent=1, peer=1))


def execute(rid, s, evidence):
    observer = Transport(rid, s, evidence)
    answer = None
    safe = None

    def project_record(record):
        # Retain only the closed R3 projection, never the exception or upstream body.
        nonlocal safe
        safe = call_evidence.project(dict(record, simulation_source="fixture"))

    try:
        with api_protocol.observe_single(observer):
            result = model_lab.call_model(
                prompt=s["prompt"], endpoint=s["endpoint"], model=s["model"],
                api_key=s["key"], api_auth=s["auth"], max_tokens=s["max_tokens"],
                temperature=s["temperature"], stream=False, max_retries=0,
                api_policy={"rates": s["rates"]} if s["rates"] else None,
                retry_ambiguous=False, timeout=FIXED["timeout_seconds"], max_reply_bytes=65536,
                on_final_error=project_record)
        project_record(result["record"])
        if (safe["evidence_conflict"] or safe["request_sha256"] != observer.evidence["request_sha256"]
                or not 200 <= observer.evidence["http_status"] < 300 or not result["text"].strip()):
            raise ValueError
        answer = result["text"]
        observer.checkpoint("responded", "ok", success=True, result=safe,
                            answer_sha256=sha(answer), finished=time.time())
    except Exception:
        # No exception text, upstream body, URL or headers in receipts or logs.
        with transaction() as db:
            row = lookup(db, rid)
            previous = row["state"]
            data = json.loads(row["evidence"])
            state = {"claimed": "refused", "responded": "invalid"}.get(previous, "uncertain")
            if previous == "claimed":
                data["counts"] = ZERO
            elif (previous == "responded" and safe and data.get("request_sha256")
                  and all(safe.get(k) == data[k] for k in (
                      "request_sha256", "endpoint_sha256", "prompt_sha256", "model_sha256",
                      "protocol", "auth"))):
                # A response may be billable even if its answer is unusable. The
                # projection has already dropped inconsistent counters or prices.
                data["result"] = dict(safe, status="error", charge_uncertain=True,
                                      cost=dict(safe["cost"], partial=True))
            data["finished"] = time.time()
            save(db, rid, state, data)
        return snapshot(rid, state, data)
    # Visible only on the initial response. Never included in status or export.
    return dict(snapshot(rid, "ok", observer.evidence), answer=answer)


def dispatch(action, payload):
    if action == "preview" and set(payload) == {"settings"}:
        return preview(payload["settings"])
    rid = payload.get("id")
    if action not in {"send", "status", "cancel"} or not isinstance(rid, str):
        raise ValueError
    with transaction() as db:
        row = lookup(db, rid)
        state, data = row["state"], json.loads(row["evidence"])
        if state != "ready":
            return snapshot(rid, state, data)
        if time.time() >= row["expires"]:
            save(db, rid, "expired", data)
            return snapshot(rid, "expired", data)
        if action == "status":
            return snapshot(rid, state, data)
        ticket = payload.get("ticket")
        if not isinstance(ticket, str) or not hmac.compare_digest(row["token"], sha(ticket)):
            raise HTTPException(403, "授权无效。")
        s = payload.get("settings")
        valid = False
        if action == "send" and set(payload) == {"ticket", "id", "confirmed", "settings"}:
            try:
                validate(s)
                valid = (payload["confirmed"] is True and admission(s["endpoint"]) == data["basis"]
                         and hmac.compare_digest(row["binding"], binding(ticket, s)))
            except (ValueError, TypeError, OverflowError):
                pass
        if not valid:
            save(db, rid, "revoked", data)
            return snapshot(rid, "revoked", data)
        # Atomic consume before invoking any model code. No state can transition back to ready.
        data.update(claimed=time.time(), counts=dict(ZERO, transport=None, sent=None, peer=None))
        save(db, rid, "claimed", data)
    return execute(rid, s, data)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


@router.post("/{action}")
async def single(action: str, request: Request):
    origin = request.headers.get("origin")
    if (request.query_params or (origin and origin != str(request.base_url).rstrip("/"))
            or request.headers.get("content-type", "").split(";")[0] != "application/json"):
        raise HTTPException(403, "仅限本站 JSON 请求。")
    try:
        body = await request.body()
        if len(body) > 32768:
            raise ValueError
        payload = json.loads(body, object_pairs_hook=unique)
        if not isinstance(payload, dict):
            raise ValueError
        result = await run_in_threadpool(dispatch, action, payload)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise HTTPException(400, "请检查完整地址、模型专用密钥、短输入、输出上限及单价。禁止额外参数。") from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "无法核实记录，请只查询原回执。") from None
