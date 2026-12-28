"""JupyterHub REST API client for the AMD AUP Learning Cloud.

Legacy endpoints. The live execution contract is not verified.

* ``GET  /hub/api/user``
* ``GET  /hub/api/quota/me``
* ``GET  /hub/api/quota/rates``
* ``GET  /hub/api/resources``
* ``POST /hub/api/users/{username}/server``
* ``DELETE /hub/api/users/{username}/server``

Start requests are never retried automatically.  Timeouts, connection errors
and 5xx responses raise :class:`StartAmbiguousError`; the caller must query
the actual server state instead of sending a second POST.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from .config import AupConfig
from .errors import (
    AuthenticationError,
    AuthorizationError,
    HubAPIError,
    NetworkError,
    NetworkTimeoutError,
    RateInconsistentError,
    StartAmbiguousError,
)
from .redact import SecretRedactor
from .transport import HttpTransport, HttpResponse

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _safe_snippet(body: bytes, redactor: SecretRedactor, limit: int = 240) -> str:
    text = body[:4096].decode("utf-8", "replace")
    # JSON error bodies from JupyterHub/Jupyter Server usually carry a short
    # ``message``; prefer it over the JSON envelope so diagnostics stay concise.
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            text = parsed["message"]
    except Exception:
        pass
    text = _TAG_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    text = redactor.redact(text)
    return text[:limit]


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


@dataclass
class ServerInfo:
    name: str = ""
    ready: bool = False
    pending: str | None = None
    url: str | None = None
    started: str | None = None
    user_options: dict[str, Any] = field(default_factory=dict)
    # Optional platform-provided stable instance identifier.  The verified
    # Hub API used by this module currently exposes only name/started/url, so
    # this stays None unless a Hub response explicitly carries one; it is
    # never derived from URL/options or synthesized from custom POST params.
    instance_id: str | None = None
    instance_id_invalid: bool = False

    def to_dict(self) -> dict[str, Any]:
        out = {
            "name": self.name,
            "ready": self.ready,
            "pending": self.pending,
            "url": self.url,
            "started": self.started,
            "user_options": dict(self.user_options),
        }
        if self.instance_id is not None:
            out["instance_id"] = self.instance_id
        return out


@dataclass
class UserState:
    username: str
    servers: dict[str, ServerInfo]
    pending: str | None = None
    server_url: str | None = None
    admin: bool = False

    def default_server(self) -> ServerInfo | None:
        if "" in self.servers:
            return self.servers[""]
        # Some deployments may only expose the legacy top-level fields.
        if self.server_url or self.pending:
            return ServerInfo(
                name="",
                ready=bool(self.server_url) and self.pending is None,
                pending=self.pending,
                url=self.server_url,
                user_options={},
            )
        return None

    def all_servers(self) -> list[ServerInfo]:
        out = list(self.servers.values())
        if "" not in self.servers and (self.server_url or self.pending):
            out.append(self.default_server())  # type: ignore[arg-type]
        return out

    def has_existing_server(self) -> bool:
        return bool(self.all_servers()) or bool(self.pending) or bool(self.server_url)


def parse_user_state(user: Any) -> UserState:
    if not isinstance(user, dict):
        raise HubAPIError("Hub /user 返回值不是 JSON 对象")
    name = user.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HubAPIError("Hub /user 响应缺少用户名")
    if len(name) > 256 or any(ord(c) < 32 for c in name):
        raise HubAPIError("Hub 返回的用户名不合法")
    servers_raw = user.get("servers")
    if servers_raw is None:
        servers_raw = {}
    if not isinstance(servers_raw, dict):
        raise HubAPIError("Hub /user 响应中的 servers 字段格式非法")
    servers: dict[str, ServerInfo] = {}
    for key, entry in servers_raw.items():
        if not isinstance(entry, dict):
            raise HubAPIError("Hub 返回的服务器状态格式非法")
        if entry.get("stopped") is True:
            continue
        opts = entry.get("user_options")
        if not isinstance(opts, dict):
            opts = {}
        pending = entry.get("pending")
        if pending is not None and not isinstance(pending, str):
            pending = str(pending)
        instance_id: str | None = None
        instance_id_invalid = False
        for id_key in ("instance_id", "server_id"):
            if id_key in entry and entry.get(id_key) is not None:
                id_val = entry.get(id_key)
                if (
                    isinstance(id_val, str)
                    and id_val.strip()
                    and len(id_val.strip()) <= 256
                    and not any(ord(c) < 32 for c in id_val)
                ):
                    instance_id = id_val.strip()
                    instance_id_invalid = False
                    break
                instance_id_invalid = True
        servers[str(key)] = ServerInfo(
            name=str(key),
            ready=entry.get("ready") is True,
            pending=pending,
            url=entry.get("url") if isinstance(entry.get("url"), str) else None,
            started=entry.get("started") if isinstance(entry.get("started"), str) else None,
            user_options=dict(opts),
            instance_id=instance_id,
            instance_id_invalid=instance_id_invalid,
        )
    pending_top = user.get("pending")
    if pending_top is not None and not isinstance(pending_top, str):
        pending_top = str(pending_top)
    return UserState(
        username=name,
        servers=servers,
        pending=pending_top,
        server_url=user.get("server") if isinstance(user.get("server"), str) else None,
        admin=user.get("admin") is True,
    )


def _norm_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    if type(value) is float and value.is_integer():
        return int(value)
    return None


def options_match(server: ServerInfo | Mapping[str, Any] | None, expected: Mapping[str, Any]) -> bool:
    """Strictly compare the four ownership-relevant spawn options."""
    if server is None:
        return False
    if isinstance(server, ServerInfo):
        if server.name != "":
            return False
        if not (server.ready or server.pending):
            return False
        observed = server.user_options
    else:
        observed = server.get("user_options") or {}
    if not isinstance(observed, Mapping) or not isinstance(expected, Mapping):
        return False
    for key in ("resource_type", "gpu_selection"):
        if key not in observed or str(observed.get(key)) != str(expected.get(key)):
            return False
    for key in ("gpu_count", "runtime_minutes"):
        a = _norm_int(observed.get(key))
        b = _norm_int(expected.get(key))
        if a is None or b is None or a != b:
            return False
    return True


def require_simulated_start(config: AupConfig) -> None:
    """Keep the legacy launcher confined to explicit local simulation."""
    cloud = config.cloud
    if (getattr(cloud, "allow_insecure_localhost", False) is not True or
            not re.fullmatch(r"http://(?:127[.]0[.]0[.]1|\[::1\])(?::[0-9]{1,5})?/?", cloud.base_url)):
        raise AuthorizationError("真实资源申请尚未开放，旧启动与停止入口仅支持显式本机回环模拟")


@dataclass(frozen=True)
class LaunchRequest:
    """Persistent correlation key, not proof that a submission succeeded."""
    origin: str
    account: str
    job_id: str
    launch_id: str
    request_id: str


@dataclass(frozen=True)
class CancelReceipt:
    """Provider proves this request can no longer start, not that it was free."""
    request: LaunchRequest


@dataclass(frozen=True)
class LaunchReceipt(LaunchRequest):
    """Verified by the provider, never inferred from echoed options."""
    instance_id: str
    released: bool = False


@dataclass(frozen=True)
class SettlementReceipt:
    """Trusted adapter evidence, in the bound launch's frozen billing unit."""
    release: LaunchReceipt
    billing_stop_reference: str
    final_reference: str
    actual_cost: float
    source: str


class HubClient:
    def verified_local_settlement(self, request_id: str) -> SettlementReceipt | None:
        """Verify independent local evidence without network I/O or caller assertions.

        No AUP billing proof verifier is available. Never trust the ledger as
        its own authority, including when replaying a previously settled job.
        """
        return None

    supports_launch_receipts = False
    supports_conditional_stop = False
    supports_request_cancel = False

    def submit_launch(self, request: LaunchRequest, options: Mapping[str, Any]):
        """Submit once with documented correlation.

        Only emit HubAPIError(START_REJECTED, retryable=False) for a final
        authorization denial of this very request that can never start.
        Otherwise keep the outcome ambiguous, even on client errors.
        """
        raise AuthorizationError("未证实平台支持可查回的单次申请")

    def cancel_launch(self, request: LaunchRequest) -> CancelReceipt | LaunchReceipt:
        """Atomically cancel this request or identify the launch that won the race."""
        raise AuthorizationError("未证实平台支持按原申请取消")

    def stop_instance(self, target: LaunchReceipt):
        """Require server-side compare-and-stop or an immutable instance endpoint.

        Never delegate to the username-only default server DELETE.
        """
        raise AuthorizationError("未证实平台支持实例专属停机")


    def verified_launch_receipt(self, request_id: str) -> LaunchReceipt | None:
        """No supported authoritative binding in this adapter. No network fallback."""
        return None

    def __init__(self, config: AupConfig, transport: HttpTransport, redactor: SecretRedactor | None = None) -> None:
        self.config = config
        self.transport = transport
        self.redactor = redactor or transport._redactor  # noqa: SLF001 - shared redactor

    # -- URL helpers ---------------------------------------------------------
    @property
    def hub_api_base(self) -> str:
        base = self.config.cloud.base_url.rstrip("/")
        prefix = self.config.cloud.hub_api_prefix.rstrip("/")
        return f"{base}{prefix}"

    def api_url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.hub_api_base}{path}"

    def user_server_path(self, username: str) -> str:
        return f"/users/{quote(username, safe='')}/server"

    # -- low level -----------------------------------------------------------
    def _hub_http_details(
        self,
        *,
        exception_type: str,
        method: str,
        path: str,
        status: int,
        body: bytes = b"",
        operation: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        prefix = self.config.cloud.hub_api_prefix.rstrip("/")
        request_path = f"{prefix}{path}" if path.startswith("/") else f"{prefix}/{path}"
        details: dict[str, Any] = {
            "exception_type": exception_type,
            "api_scope": "hub",
            "method": method.upper(),
            "path": path,
            "request_path": request_path,
            "status": status,
            "stage": stage or operation or "hub_api",
            "target_workdir": None,
        }
        server_message = _safe_snippet(body, self.redactor) if body else ""
        if server_message:
            details["server_message"] = server_message
        if status == 401:
            details["permission_category"] = "authentication"
        elif status == 403:
            details["permission_category"] = "authorization"
        else:
            details["permission_category"] = "other_http_error"
        return details

    def _handle_read_status(self, method: str, path: str, response: HttpResponse) -> Any:
        status = response.status_code
        if status in (401, 403):
            message = "AUP_API_TOKEN 无效、过期或缺少所需权限"
            exc_type = "AuthenticationError" if status == 401 else "AuthorizationError"
            details = self._hub_http_details(
                exception_type=exc_type,
                method=method,
                path=path,
                status=status,
                body=response.body,
                operation="hub_read",
            )
            if status == 401:
                raise AuthenticationError(message, details=details)
            raise AuthorizationError(message, details=details)
        if status != 200:
            details = self._hub_http_details(
                exception_type="HubAPIError",
                method=method,
                path=path,
                status=status,
                body=response.body,
                operation="hub_read",
            )
            snippet = _safe_snippet(response.body, self.redactor) if response.body else ""
            if snippet:
                details["message"] = snippet
            raise HubAPIError(
                f"Hub API 返回 HTTP {status}",
                details=details,
            )
        try:
            return json.loads(response.body.decode("utf-8"))
        except Exception as exc:
            raise HubAPIError("Hub API 返回了无法解析的 JSON", details={"path": path}) from exc

    def _get_json(self, path: str, *, retries: int = 2) -> Any:
        url = self.api_url(path)
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = self.transport.request("GET", url)
            except NetworkError as exc:
                last_exc = exc
                if attempt < retries:
                    continue
                raise
            if response.status_code in (502, 503, 504) and attempt < retries:
                continue
            return self._handle_read_status("GET", path, response)
        assert last_exc is not None
        raise last_exc

    # -- read endpoints ------------------------------------------------------
    def get_user(self) -> UserState:
        return parse_user_state(self._get_json("/user"))

    def get_quota_me(self) -> dict[str, Any]:
        data = self._get_json("/quota/me")
        if not isinstance(data, dict):
            raise HubAPIError("/quota/me 返回值不是 JSON 对象")
        return data

    def get_quota_rates(self) -> dict[str, Any]:
        data = self._get_json("/quota/rates")
        if not isinstance(data, dict):
            raise HubAPIError("/quota/rates 返回值不是 JSON 对象")
        return data

    def get_resources(self) -> dict[str, Any]:
        data = self._get_json("/resources")
        if not isinstance(data, dict):
            raise HubAPIError("/resources 返回值不是 JSON 对象")
        return data

    def get_quota_snapshot(self, user: UserState | None = None) -> dict[str, Any]:
        me = self.get_quota_me()
        rates_doc = self.get_quota_rates()
        if user is not None:
            me_user = me.get("username")
            if me_user is not None and str(me_user).lower() != user.username.lower():
                raise HubAPIError("/quota/me 返回的用户与 /user 不一致")

        rates_me = me.get("rates")
        rates_table = rates_doc.get("rates")
        if not isinstance(rates_table, dict) or not rates_table:
            raise HubAPIError("/quota/rates 缺少 rates 表")
        if rates_me is not None and not isinstance(rates_me, dict):
            raise HubAPIError("/quota/me 的 rates 字段格式非法")
        normalized_rates: dict[str, float] = {}
        for key, value in rates_table.items():
            if not _is_number(value) or value < 0:
                raise HubAPIError(f"费率表中 {key} 的费率非法")
            normalized_rates[str(key)] = float(value)
        if isinstance(rates_me, dict):
            for key, value in rates_me.items():
                if not _is_number(value) or value < 0:
                    raise HubAPIError(f"/quota/me 中 {key} 的费率非法")
                if key in normalized_rates and float(value) != normalized_rates[key]:
                    raise RateInconsistentError(
                        "两个配额接口返回的费率不一致",
                        details={"key": key, "quota_me": float(value), "quota_rates": normalized_rates[key]},
                    )

        balance = me.get("balance")
        if not _is_number(balance):
            raise HubAPIError("/quota/me 缺少合法 balance")
        unlimited_raw = me.get("unlimited", False)
        unlimited = unlimited_raw is True or unlimited_raw == 1
        enabled = rates_doc.get("enabled", me.get("enabled"))
        if type(enabled) is not bool:
            raise HubAPIError("配额接口缺少合法 enabled 标志")
        minimum_to_start = rates_doc.get("minimum_to_start", 0)
        if not _is_number(minimum_to_start) or minimum_to_start < 0:
            raise HubAPIError("配额接口 minimum_to_start 非法")
        gpu = self.config.cloud.gpu_selection
        rate = normalized_rates.get(gpu)
        if rate is None and enabled:
            raise HubAPIError(f"费率表中没有 {gpu} 的费率")
        return {
            "username": user.username if user else me.get("username"),
            "balance": float(balance) if isinstance(balance, float) else int(balance),
            "unlimited": bool(unlimited),
            "quota_enabled": enabled,
            "rates": normalized_rates,
            "minimum_to_start": minimum_to_start,
            "gpu_selection": gpu,
            "rate_per_minute": rate,
            "default_quota": rates_doc.get("default_quota"),
        }

    def get_status_snapshot(self) -> dict[str, Any]:
        user = self.get_user()
        default = user.default_server()
        return {
            "username": user.username,
            "admin": user.admin,
            "has_existing_server": user.has_existing_server(),
            "default_server": default.to_dict() if default else None,
            "servers": [s.to_dict() for s in user.all_servers()],
            "pending": user.pending,
        }

    # -- start / stop --------------------------------------------------------
    def start_server(self, username: str, options: Mapping[str, Any]) -> dict[str, Any]:
        """Send exactly one POST. Never retried here."""
        require_simulated_start(self.config)
        url = self.api_url(self.user_server_path(username))
        try:
            response = self.transport.request("POST", url, json_body=dict(options))
        except NetworkError as exc:
            raise StartAmbiguousError(
                "启动请求网络异常，服务器可能已经启动；必须先重新查询状态",
                details={"cause_code": exc.code, "cause": self.redactor(exc.message)},
            ) from exc
        status = response.status_code
        if status in (201, 202):
            return {"status_code": status, "body": _safe_snippet(response.body, self.redactor, 500)}
        path = self.user_server_path(username)
        if status in (401, 403):
            details = self._hub_http_details(
                exception_type="HubAPIError",
                method="POST",
                path=path,
                status=status,
                body=response.body,
                operation="start_server",
                stage="start_server",
            )
            details["message"] = _safe_snippet(response.body, self.redactor) if response.body else ""
            raise HubAPIError(
                "启动请求被拒绝（认证或配额权限）",
                code="START_REJECTED",
                details=details,
            )
        details = self._hub_http_details(
            exception_type="StartAmbiguousError",
            method="POST",
            path=path,
            status=status,
            body=response.body,
            operation="start_server",
            stage="start_server",
        )
        details["message"] = _safe_snippet(response.body, self.redactor) if response.body else ""
        raise StartAmbiguousError(
            f"启动请求返回 HTTP {status}，无法确认是否受理",
            details=details,
        )

    def stop_server(self, username: str) -> dict[str, Any]:
        require_simulated_start(self.config)
        url = self.api_url(self.user_server_path(username))
        response = self.transport.request("DELETE", url)
        status = response.status_code
        if status in (202, 204):
            return {"status_code": status, "accepted": True}
        if status == 404:
            return {"status_code": status, "accepted": False, "unconfirmed": True}
        details = self._hub_http_details(
            exception_type="HubAPIError",
            method="DELETE",
            path=self.user_server_path(username),
            status=status,
            body=response.body,
            operation="stop_server",
            stage="stop_server",
        )
        details["message"] = _safe_snippet(response.body, self.redactor) if response.body else ""
        raise HubAPIError(
            f"停止服务器请求返回 HTTP {status}",
            code="STOP_REQUEST_REJECTED",
            details=details,
        )
