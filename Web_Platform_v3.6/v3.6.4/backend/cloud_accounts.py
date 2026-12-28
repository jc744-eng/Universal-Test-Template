"""Single-desktop cloud identities. Browser input never selects a secret, host or module."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from enum import Enum

from . import config

identity_lock = threading.RLock()
_KEY = secrets.token_bytes(32)
_LABEL = re.compile(r"[\w .-]{1,48}")
_ALIAS = re.compile(r"[A-Z][A-Z0-9_]{0,39}")
_ID = re.compile(r"[0-9a-f]{32}")


class Support(str, Enum):
    VERIFIED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unverified"


OPERATIONS = ("balance", "inventory", "quote", "create", "query", "deploy",
              "infer", "release", "reconcile")


class IdentityError(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    instance: str
    tenant: str
    subject: str
    stable: bool
    authenticated: bool


@dataclass(frozen=True)
class Adapter:
    instance: str
    verify: Callable[[str, str], Identity] | None
    simulated: bool = False
    capabilities: dict[str, Support] = field(default_factory=dict)

    usage_reader: Callable | None = None
    usage_scope: Callable | None = None

    def describe(self):
        return {name: self.capabilities.get(name, Support.UNKNOWN).value for name in OPERATIONS}


# Trusted server code only. AUP UserState.username has no proven stability.
def _aup_usage(env, guard):
    from .aup_usage import read
    return read(env, guard)


def _aup_usage_scope():
    from . import aup_readonly as ro
    return ro.endpoint(ro.load_config())


ADAPTERS = {"aup": Adapter("aup", None, usage_reader=_aup_usage, usage_scope=_aup_usage_scope)}


@dataclass(frozen=True)
class Binding:
    profile: str
    platform: str
    env: str
    scope: str
    proof: bytes = field(repr=False)
    simulated: bool = False


current: Binding | None = None


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _proof(value):
    return hmac.digest(_KEY, value.encode(), "sha256")


def matches(binding):
    return bool(binding and binding.proof and hmac.compare_digest(
        binding.proof, _proof(os.getenv(binding.env, "").strip())))


def verified():
    with identity_lock:
        if not current or not current.proof:
            return False
        if matches(current):
            return True
        from . import cloud_runtime
        cloud_runtime.revoke()
        return False


def scope():
    # Keep the previous namespace during rotation so that a stale binding cannot
    # make a pending shutdown disappear. Only explicit verification can replace it.
    return current.scope if current else "unbound"


def credential_env():
    with identity_lock:
        if not verified():
            raise IdentityError("云端身份尚未核实或凭据已变更，请重新核验。")
        return current.env


def _safe(path):
    if path.resolve() != path.absolute() or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise IdentityError("云端记录路径异常。")
    return path


def root():
    return _safe(Path(config.DATA_DIR) / "cloud_accounts" / scope())


def scoped_dir(*parts):
    return _safe(root().joinpath(*parts))


def _profiles_path():
    return _safe(Path(config.DATA_DIR) / "cloud_accounts" / "profiles.json")


def _validate(profile):
    if type(profile) is not dict or set(profile) != {"name", "platform", "tenant", "alias"}:
        raise IdentityError("档案仅接受名称、平台、租户及服务端凭据别名。")
    if (not all(type(x) is str and x.strip() == x for x in profile.values())
            or profile["platform"] not in ADAPTERS or not _ALIAS.fullmatch(profile["alias"])
            or any(not _LABEL.fullmatch(profile[k]) for k in ("name", "tenant"))):
        raise IdentityError("平台或档案字段无效。")
    return profile


def profiles():
    path = _profiles_path()
    if not path.exists():
        return {}
    records = json.loads(path.read_text("utf8"))
    if type(records) is not dict or any(not _ID.fullmatch(k) for k in records):
        raise IdentityError("档案损坏，已停止操作。")
    return {k: _validate(v) for k, v in records.items()}


def _save(items):
    from utt.storage import atomic_write_json
    path = _profiles_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, items)


def snapshot():
    return {"profiles": profiles(), "active": current.profile if current else None,
            "verified": verified(), "subject_hint": scope()[:12] if verified() else "",
            "simulated": bool(current and current.simulated),
            "platforms": {k: {"identity": "unverified" if a.verify is None else "supported",
                              "simulated": a.simulated, "operations": a.describe()} for k, a in ADAPTERS.items()}}


def credential_name(platform, alias):
    return "AUP_API_TOKEN" if (platform, alias) == ("aup", "DEFAULT") else "UTT_CLOUD_CREDENTIAL_" + alias


def _resolve(key, profile):
    platform, tenant, alias = (profile[k] for k in ("platform", "tenant", "alias"))
    adapter = ADAPTERS[platform]
    if adapter.verify is None:
        raise IdentityError("该平台尚未提供可核实的稳定账号标识，当前只读。")
    env = credential_name(platform, alias)
    secret = os.getenv(env, "").strip()
    if not secret:
        raise IdentityError("服务器未配置该凭据别名。")
    try:
        identity = adapter.verify(tenant, secret)
    except Exception:
        raise IdentityError("身份核验失败，未切换。") from None
    if (not isinstance(identity, Identity) or identity.stable is not True or identity.authenticated is not True
            or identity.instance != adapter.instance or identity.tenant != tenant
            or type(identity.subject) is not str or not identity.subject.strip()
            or identity.subject != identity.subject.strip() or secret != os.getenv(env, "").strip()):
        raise IdentityError("身份、租户或凭据无法核实。")
    keyspace = _digest(platform, adapter.instance, tenant, identity.subject, adapter.simulated)
    return Binding(key, platform, env, keyspace, _proof(secret), adapter.simulated)


def change(action, body):
    """Called under the runtime transition gate. Failed mutations never publish a new binding."""
    global current
    items = profiles()
    if action == "add":
        items[uuid.uuid4().hex] = _validate(body)
        _save(items)
        return
    if type(body) is not str or body not in items:
        raise IdentityError("未知连接档案。")
    if action == "delete":
        if current and current.profile == body:
            raise IdentityError("请先断开当前档案。")
        del items[body]
        _save(items)
    elif action == "verify":
        return _resolve(body, items[body])
    elif action == "disconnect" and current and current.profile == body:
        current = None
    else:
        raise IdentityError("无效的档案操作。")


def legacy_records(owner):
    """Local read-only summary. Never import the old job, server paths, prompts or credentials."""
    directory = _safe(Path(config.DATA_DIR) / "aup" / "runs")
    if not directory.is_dir():
        return []
    result = []
    for path in sorted(directory.glob("*.json")):
        try:
            raw = _safe(path).read_bytes()
            row = json.loads(raw)
            if (type(row) is not dict or row.get("owner_id") != owner
                    or row.get("platform_job_id") != path.stem or not re.fullmatch(r"[\w-]{1,80}", path.stem)):
                continue
            digest = hashlib.sha256(raw).hexdigest()
            index = _safe(root() / "legacy" / (digest + ".json"))
            linked = False
            if verified() and index.is_file():
                linked = json.loads(index.read_bytes()) == {"digest": digest, "scope": scope(), "owner": owner}
            state = row.get("status")
            result.append({"id": path.stem, "digest": digest, "readonly": True, "linked": linked,
                           "status": state if state in ("completed","cancelled","failed","needs_attention") else "unknown"})
        except (ValueError, OSError, IdentityError):
            continue
    return result


def index_legacy(owner, digest, verify_ownership):
    """Trusted migration hook only. No browser assertion of ownership is accepted."""
    from utt.storage import atomic_write_json
    binding = current
    if not verified() or not any(r["digest"] == digest for r in legacy_records(owner)):
        raise IdentityError("无法核实历史记录。")
    if verify_ownership(binding, digest) is not True or binding is not current or not verified():
        raise IdentityError("历史记录归属未核实。")
    path = _safe(root() / "legacy" / (digest + ".json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {"digest": digest, "owner": owner, "scope": scope()})
