"""Personal usage snapshots. No grant issuer is enabled on shared or standalone sites."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hmac
import json
import os
import secrets
import time
from typing import Callable
from types import MappingProxyType

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import cloud_accounts as accounts, cloud_runtime as runtime


@dataclass(frozen=True)
class Grant:
    """Issued only by a trusted operator-authentication layer, never from HTTP input."""
    profile_id: str
    profile: dict = field(repr=False)
    revision: str
    credential_proof: bytes = field(repr=False)
    expires: float
    still_authorized: Callable[[], bool] = field(repr=False)

    # One opaque correlation value per issuance, including dataclasses.replace.
    # Bind each instance to one operator only. This value never grants access.
    version: str = field(init=False, default_factory=lambda: secrets.token_hex(16))

    def __post_init__(self):
        object.__setattr__(self, "profile", MappingProxyType(dict(self.profile)))


def operator_grant(request):
    # Without an authenticated operator and explicit personal access, deny even localhost.
    from .personal_view import console_for
    console = console_for(request)
    if console is not None:
        return console.resolve(request)
    return request.scope.get("utt.personal_usage_grant")


def require_grant(grant):
    if not isinstance(grant, Grant):
        raise PermissionError
    if grant.still_authorized() is not True:
        raise PermissionError
    profile = accounts.profiles().get(grant.profile_id)
    if (not profile or profile != grant.profile or runtime.revision() != grant.revision
            or not time.monotonic() < grant.expires):
        raise PermissionError
    platform = profile["platform"]
    adapter = accounts.ADAPTERS[platform]
    if not adapter.usage_reader or adapter.simulated:
        raise PermissionError
    env = accounts.credential_name(platform, profile["alias"])
    secret = os.getenv(env, "").strip()
    if not secret or not hmac.compare_digest(grant.credential_proof, accounts._proof(secret)):
        raise PermissionError
    return adapter.usage_reader, env


def query(grant):
    with runtime.request_slot() as admitted:
        if not admitted:
            raise PermissionError
        reader, env = require_grant(grant)
        def guard(credential):
            require_grant(grant)
            if not hmac.compare_digest(grant.credential_proof, accounts._proof(credential)):
                raise PermissionError
        result = reader(env, guard)
        require_grant(grant)
        return result


def reply(data, status=200):
    return JSONResponse(data, status_code=status, headers={"Cache-Control":"private, no-store"})


async def handle(request, local):
    if not local:
        return reply({"detail":"共享模式未开放个人用量。"}, 403)
    try:
        if request.query_params:
            raise PermissionError
        grant = operator_grant(request)
        if grant is None and request.method == "GET":
            return reply(None)
        require_grant(grant)
        if request.method == "GET":
            return reply({"profile":grant.profile_id, "name":grant.profile["name"],
                          "revision":grant.revision, "grant_version":grant.version})
        if (request.headers.get("origin") != f"{request.url.scheme}://{request.headers.get('host')}"
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
                or request.headers.get("content-type","").split(";")[0].strip() != "application/json"):
            raise PermissionError
        from .aup_service import _unique_fields
        raw = await request.body()
        if len(raw)>1024:
            raise PermissionError
        body = json.loads(raw, object_pairs_hook=_unique_fields)
        if (type(body) is not dict or body.get("consent") is not True or
                body != {"profile":grant.profile_id, "revision":grant.revision,
                         "grant_version":grant.version, "consent":True}):
            raise PermissionError
        try:
            result = await run_in_threadpool(query, grant)
            require_grant(grant)
        except Exception:
            console = getattr(request.app.state, "personal_view", None)
            if console is not None:
                console.discard(grant)
            raise
        ttl = min(120, int(grant.expires-time.monotonic()))
        if ttl <= 0:
            raise PermissionError
        return reply(dict(result, grant_version=grant.version, observed_at=datetime.now(timezone.utc).isoformat(), valid_seconds=ttl))
    except PermissionError:
        return reply({"detail":"未获本人用量查看权限，或授权已失效。"}, 403)
    except Exception:
        return reply({"detail":"身份或平台响应无法核实，已丢弃本次结果。"}, 409)

