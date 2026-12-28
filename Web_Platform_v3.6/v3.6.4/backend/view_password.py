"""Opt-in local viewer. Only a trusted console may enroll or replace a profile."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from starlette.concurrency import run_in_threadpool
from . import cloud_accounts as accounts, config, cloud_runtime as runtime
from .usage_history import reply


def path():
    return accounts._safe(config.DATA_DIR / "cloud_accounts" / "local_view.json")


def read_record():
    file = path()
    if not file.exists():
        return None
    if not file.is_file() or file.stat().st_size > 1024 or file.stat().st_nlink != 1:
        raise PermissionError
    record = json.loads(file.read_bytes())
    if (set(record) != {"profile", "salt", "binding", "verifier"} or
            any(not re.fullmatch("[a-f0-9]{32}" if k in ("profile", "salt") else "[a-f0-9]{64}", v)
                for k, v in record.items())):
        raise PermissionError
    return record


def binding(key, profile, salt, secret):
    adapter = accounts.ADAPTERS[profile["platform"]]
    if not adapter.usage_reader or adapter.simulated or not secret:
        raise PermissionError
    scope = adapter.usage_scope() if adapter.usage_scope else adapter.instance
    encoded = json.dumps(["local-view-v1", key, profile, scope, salt], sort_keys=True).encode()
    return hmac.digest(secret.encode(), encoded, "sha256").hex()


def verifier(password, record, secret):
    if (type(password) is not str or not 15 <= len(password) <= 128
            or password != password.strip() or not password.isprintable()):
        raise PermissionError
    derived = hashlib.scrypt(password.encode(), salt=bytes.fromhex(record["salt"]),
                             n=2**15, r=8, p=3, maxmem=64*1024*1024, dklen=32)
    return hmac.digest(secret.encode(), bytes.fromhex(record["binding"]) + derived, "sha256").hex()


def enroll(console, key, profile, supplied, password):
    from utt.storage import atomic_write_json
    with console.lock:
        console.revoke()
        if (config.SERVER_MODE or accounts.profiles().get(key) != profile or
                password in (supplied, config.ACCESS_TOKEN)):
            raise PermissionError
        env = accounts.credential_name(profile["platform"], profile["alias"])
        if not hmac.compare_digest(accounts._proof(supplied), accounts._proof(os.getenv(env, "").strip())):
            raise PermissionError
        salt = secrets.token_hex(16)
        record = dict(profile=key, salt=salt, binding=binding(key, profile, salt, supplied))
        record["verifier"] = verifier(password, record, supplied)
        file = path()
        file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(file, record)
        console.failures = 0
        console.retry_at = 0


def disable(console):
    with console.lock:
        console.revoke()
        path().unlink(missing_ok=True)


def valid(record):
    key = record["profile"]
    profile = accounts.profiles().get(key)
    if not profile:
        raise PermissionError
    env = accounts.credential_name(profile["platform"], profile["alias"])
    secret = os.getenv(env, "").strip()
    if not hmac.compare_digest(binding(key, profile, record["salt"], secret), record["binding"]):
        raise PermissionError
    return profile, secret


def unlock(console, body, session, generation):
    with console.lock:
        if (config.SERVER_MODE or console.generation != generation or time.monotonic() < console.retry_at):
            raise PermissionError
        record = read_record()
        if not record or body["enrollment"] != record["salt"]:
            raise PermissionError
        try:
            profile, secret = valid(record)
        except Exception:
            disable(console)
            raise
        revision = runtime.revision()
        try:
            if not hmac.compare_digest(verifier(body["password"], record, secret), record["verifier"]):
                raise PermissionError
        except PermissionError:
            console.failures += 1
            if console.failures >= 5:
                console.retry_at = time.monotonic() + 60
            raise
        code = hashlib.sha256(session.encode("ascii")).hexdigest()[:32]
        if (code in console.used or read_record() != record or runtime.revision() != revision
                or valid(record) != (profile, secret)):
            raise PermissionError
        console.issue(record["profile"], profile, code, secret, enrollment=record)
        console.failures = 0


async def handle(request, local):
    from .personal_view import console_for
    from .aup_service import _unique_fields
    try:
        if (not local or request.query_params or request.headers.getlist("origin") !=
                [f"{request.url.scheme}://{request.headers.get('host')}"]
                or request.headers.get("sec-fetch-site") != "same-origin"
                or request.headers.get("content-type") != "application/json"):
            raise PermissionError
        console = console_for(request)
        if console is None:
            raise PermissionError
        generation = console.generation
        headers = request.headers.getlist("x-usage-session")
        if len(headers) != 1 or not re.fullmatch("[a-f0-9]{64}", headers[0]):
            raise PermissionError
        raw = await request.body()
        if len(raw) > 2048:
            raise PermissionError
        body = json.loads(raw, object_pairs_hook=_unique_fields)
        if type(body) is not dict or set(body) != {"enrollment", "password"}:
            raise PermissionError
        await run_in_threadpool(unlock, console, body, headers[0], generation)
        return reply({"authorized": True})
    except Exception:
        return reply({"detail":"查看口令或绑定无效。连续失败请稍后重试，凭据改变后需重新设置。"}, 403)
