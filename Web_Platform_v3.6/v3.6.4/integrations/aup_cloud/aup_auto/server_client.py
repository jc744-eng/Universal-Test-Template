"""Jupyter Server Contents/Kernel API client and kernel WebSocket channel.

All single-user server calls go through the JupyterHub proxy under
``/user/{username}/`` with the Hub token in the ``Authorization`` header.
The token is never appended to a URL or WebSocket query string.

The WebSocket client speaks the standard legacy JSON Jupyter messaging
protocol (no ``v1.kernel.websocket.jupyter.org`` subprotocol requested), which
Jupyter Server supports by default.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import ssl
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlsplit, urlunsplit

from .config import AupConfig
from .errors import (
    AuthenticationError,
    AuthorizationError,
    AupError,
    DownloadFailedError,
    InferenceTimeoutError,
    InputValidationError,
    KernelCleanupError,
    KernelConnectionError,
    KernelStartError,
    NetworkError,
    RemoteFileError,
    RemotePathExistsError,
    ResultIntegrityError,
    TaskCancelledError,
    UnexpectedRedirectError,
    UploadFailedError,
    UploadVerificationError,
)
from .hub_client import HubClient
from .redact import SecretRedactor
from .state import utc_now_iso
from .transport import HttpTransport, validate_endpoint


def _now_wall() -> float:
    return time.time()


def _now_monotonic() -> float:
    return time.monotonic()

_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_KERNEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")

# execute_code 状态/预算边界常量（v3.4.3 P2-1）
_REQUEST_STATE_NOT_SENT = "not_sent"
_REQUEST_STATE_SENT = "sent"
_REQUEST_STATE_SEND_UNKNOWN = "send_result_unknown"
_REQUEST_STATE_CANCELLED = "cancelled"
_REQUEST_STATE_TIMED_OUT = "timed_out"
_REQUEST_STATE_COMPLETED = "completed"
_MIN_EXECUTE_REMAINING_SECONDS = 0.05
_MIN_WS_HANDSHAKE_CAP_SECONDS = 1.0


def _new_transfer_trace(
    operation: str, path: str, trace: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Create/initialize a JSON-safe transfer diagnostics trace.

    Only metadata (HTTP method/status, path, byte counts, whitespace counts,
    SHA-256 values and step outcomes) is stored; raw response content is never
    placed in the trace.
    """
    if not isinstance(trace, dict):
        trace = {}
    trace.setdefault("operation", operation)
    trace.setdefault("path", path)
    if not isinstance(trace.get("steps"), list):
        trace["steps"] = []
    return trace


def _trace_step(trace: dict[str, Any] | None, step: str, **fields: Any) -> dict[str, Any] | None:
    if trace is None:
        return None
    entry = {"step": step, **fields}
    trace.setdefault("steps", []).append(entry)
    return entry


def _mark_trace_failure(
    trace: dict[str, Any] | None,
    step: str,
    *,
    error_code: str | None = None,
    exc: BaseException | None = None,
) -> None:
    if trace is None:
        return
    trace["failed_step"] = step
    if error_code is not None:
        trace["failed_step_error_code"] = error_code
    elif isinstance(exc, AupError):
        trace["failed_step_error_code"] = exc.code
    if exc is not None:
        trace["failed_step_exception_type"] = type(exc).__name__


def _attach_transfer_trace(exc: BaseException, trace: dict[str, Any] | None) -> None:
    if trace is None or not isinstance(exc, AupError):
        return
    try:
        if not isinstance(exc.details, dict):
            exc.details = {}
        exc.details.setdefault("transfer_diagnostics", trace)
    except Exception:
        pass


def _strip_base64_whitespace(content: str) -> tuple[str, dict[str, Any]]:
    """Strip only ASCII line/indent whitespace and return safe metrics.

    Jupyter Server's FileContentsManager encodes files with
    ``base64.encodebytes`` (76-column lines separated by ``\\n``).  Standard
    single-line base64, LF/CRLF-wrapped base64 and trailing newlines are all
    accepted; any other character is still rejected by the strict alphabet
    regex and ``validate=True`` decoding in the caller.
    """
    compact = re.sub(r"[ \t\r\n]+", "", content)
    metrics: dict[str, Any] = {
        "raw_response_content_chars": len(content),
        "encoded_length": len(compact),
        "newline_count": content.count("\n"),
        "crlf_count": content.count("\r\n"),
        "carriage_return_count": content.count("\r"),
        "space_count": content.count(" "),
        "tab_count": content.count("\t"),
        "whitespace_count": len(content) - len(compact),
        "line_wrapped": compact != content,
    }
    return compact, metrics


def validate_relative_path(path: str) -> str:
    if not isinstance(path, str) or not path or not _PATH_RE.fullmatch(path):
        raise RemoteFileError("云端相对路径非法", code="REMOTE_PATH_INVALID", details={"path": str(path)[:200]})
    parts = path.split("/")
    if any(p in (".", "..") for p in parts):
        raise RemoteFileError("云端相对路径非法", code="REMOTE_PATH_INVALID", details={"path": path})
    return path


def validate_kernel_id(kernel_id: str) -> str:
    if not isinstance(kernel_id, str) or not _KERNEL_ID_RE.fullmatch(kernel_id):
        raise KernelConnectionError("Kernel ID 格式非法", details={"kernel_id": str(kernel_id)[:100]})
    return kernel_id


@dataclass(frozen=True)
class RemoteFile:
    path: str
    data: bytes
    sha256: str
    size: int
    model: dict[str, Any]


@dataclass
class KernelExecutionResult:
    status: str
    reply_content: dict[str, Any]
    error_messages: list[dict[str, Any]]
    msg_id: str
    session_id: str
    elapsed_seconds: float
    request_state: str = _REQUEST_STATE_COMPLETED
    request_sent: bool = True

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class _WsDefault:
    """Late import so unit tests can run without opening sockets."""

    @staticmethod
    def connect(url: str, *, timeout: float, header: list[str], sslopt: dict[str, Any] | None) -> Any:
        import websocket  # websocket-client

        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "header": header,
            "suppress_origin": True,
            "enable_multithread": True,
            # websocket-client follows redirects by default and reuses the
            # handshake headers (including Authorization) on the redirected
            # connection.  Never allow an authenticated WebSocket handshake to
            # be forwarded to another location.
            "redirect_limit": 0,
        }
        if sslopt is not None:
            kwargs["sslopt"] = sslopt
        return websocket.create_connection(url, **kwargs)


class JupyterServerClient:
    def __init__(
        self,
        config: AupConfig,
        username: str,
        transport: HttpTransport,
        *,
        hub: HubClient | None = None,
        redactor: SecretRedactor | None = None,
        ws_connect: Callable[..., Any] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.username = username
        self.transport = transport
        self.hub = hub or HubClient(config, transport)
        self.redactor = redactor or transport.redact
        self._ws_connect = ws_connect or _WsDefault.connect
        self._guard = guard
        self._base_path = f"/user/{quote(username, safe='')}"
        self._diagnostic_stage = "unspecified"
        self._target_workdir: str | None = None

    def _check_guard(self) -> None:
        if self._guard is not None:
            # Re-validate that the Hub still reports our owned instance with
            # unchanged stable identity immediately before every remote call.
            self._guard()

    def set_diagnostic_context(self, *, stage: str | None = None, target_workdir: str | None = None) -> None:
        """Record the current execution stage and resolved target workdir.

        These values are attached to HTTP diagnostics so a 401/403 can be
        attributed to a concrete request (method, relative path, stage and
        target directory) without logging headers, tokens or raw response
        bodies.
        """
        if stage is not None:
            self._diagnostic_stage = str(stage)[:120]
        if target_workdir is not None:
            self._target_workdir = str(target_workdir)[:500]

    def _diagnostic_context(self) -> tuple[str, str | None]:
        stage = getattr(self, "_diagnostic_stage", "unspecified")
        target = getattr(self, "_target_workdir", None)
        return stage, target

    def _contents_request_path(self, path: str) -> str:
        base = getattr(self, "_base_path", "")
        if path == "":
            return f"{base}/api/contents"
        return f"{base}/api/contents/{quote(path, safe='/')}"

    def _api_request_path(self, suffix: str) -> str:
        base = getattr(self, "_base_path", "")
        return f"{base}/api/{suffix.lstrip('/')}"

    def _http_error_details(
        self,
        *,
        exception_type: str,
        method: str,
        path: str,
        status: int,
        body: bytes = b"",
        api_scope: str = "single_user_server",
        request_path: str | None = None,
        operation: str | None = None,
        stage: str | None = None,
        server_message: str | None = None,
    ) -> dict[str, Any]:
        stage_cur, target = self._diagnostic_context()
        effective_stage = stage or stage_cur
        if (not effective_stage or effective_stage == "unspecified") and operation:
            effective_stage = operation
        details: dict[str, Any] = {
            "exception_type": exception_type,
            "api_scope": api_scope,
            "method": method.upper() if isinstance(method, str) else method,
            "path": path,
            "request_path": request_path or "",
            "status": status,
            "stage": effective_stage or "unspecified",
            "target_workdir": target,
        }
        if operation:
            details["operation"] = operation
        if server_message is None and body:
            server_message = self._safe_server_message(body)
        if server_message:
            details["server_message"] = server_message
        if status == 401:
            details["permission_category"] = "authentication"
        elif status == 403:
            msg = (server_message or "").lower()
            if any(
                token in msg
                for token in ("permission denied", "read-only", "not writable", "write permission", "access denied")
            ):
                details["permission_category"] = "filesystem_permission"
            else:
                details["permission_category"] = "authorization"
        else:
            details["permission_category"] = "other_http_error"
        return details

    @property
    def server_base_url(self) -> str:
        return self.config.cloud.base_url.rstrip("/") + self._base_path

    # -- URL helpers ---------------------------------------------------------
    def _contents_url(self, path: str) -> str:
        if path == "":
            # The contents root is addressed without a trailing path.
            return f"{self.server_base_url}/api/contents"
        validate_relative_path(path)
        encoded = quote(path, safe="/")
        return f"{self.server_base_url}/api/contents/{encoded}"

    def _api_url(self, suffix: str) -> str:
        return f"{self.server_base_url}/api/{suffix}"

    def _ws_url(self, kernel_id: str, session_id: str) -> str:
        validate_kernel_id(kernel_id)
        parsed = urlsplit(self.config.cloud.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        netloc = parsed.netloc
        path = f"{self._base_path}/api/kernels/{quote(kernel_id, safe='')}/channels"
        url = urlunsplit((scheme, netloc, path, f"session_id={quote(session_id, safe='')}", ""))
        # Validate by mapping ws(s) back to http(s).
        http_equiv = urlunsplit(("https" if scheme == "wss" else "http", netloc, path, "", ""))
        validate_endpoint(http_equiv, self.config, allowed_schemes=("https", "http"))
        return url

    # -- low-level contents requests ----------------------------------------
    def _safe_server_message(self, body: bytes) -> str | None:
        """Return a short, redacted server error message for diagnostics."""
        if not body:
            return None
        text = body[:1000].decode("utf-8", "replace")
        try:
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("message"), str):
                text = data["message"]
        except Exception:
            pass
        cleaned = " ".join(text.split())
        if not cleaned:
            return None
        redacted = self.redactor(cleaned)
        return str(redacted)[:200]

    def _handle_server_status(
        self,
        response_status: int,
        path: str,
        body: bytes,
        *,
        method: str = "UNKNOWN",
        request_path: str | None = None,
        operation: str | None = None,
        stage: str | None = None,
    ) -> None:
        if response_status == 401:
            details = self._http_error_details(
                exception_type="AuthenticationError",
                method=method,
                path=path,
                status=401,
                body=body,
                request_path=request_path,
                operation=operation,
                stage=stage,
            )
            raise AuthenticationError(
                "单用户服务器认证失败（Token 无效或缺少 access:servers 权限）",
                details=details,
            )
        if response_status == 403:
            details = self._http_error_details(
                exception_type="AuthorizationError",
                method=method,
                path=path,
                status=403,
                body=body,
                request_path=request_path,
                operation=operation,
                stage=stage,
            )
            raise AuthorizationError(
                "单用户服务器拒绝访问（权限不足）", details=details
            )

    def _contents_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any | None = None,
        retries: int = 0,
    ) -> tuple[int, bytes]:
        url = self._contents_url(path)
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self._check_guard()
            try:
                response = self.transport.request(
                    method, url, params=params, json_body=json_body
                )
            except NetworkError as exc:
                last_exc = exc
                if attempt < retries:
                    continue
                raise
            if response.status_code in (502, 503, 504) and attempt < retries:
                continue
            return response.status_code, response.body
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _parse_model(body: bytes, path: str) -> dict[str, Any]:
        try:
            model = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise RemoteFileError(
                "Jupyter Contents 响应不是合法 JSON",
                code="REMOTE_RESPONSE_INVALID",
                details={"path": path},
            ) from exc
        if not isinstance(model, dict) or "type" not in model:
            raise RemoteFileError(
                "Jupyter Contents 响应缺少 type 字段",
                code="REMOTE_RESPONSE_INVALID",
                details={"path": path},
            )
        return model

    # -- contents API --------------------------------------------------------
    def get_content(
        self,
        path: str,
        *,
        content: bool = False,
        fmt: str | None = "base64",
        missing_ok: bool = False,
        retries: int = 2,
        trace: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        params: dict[str, str] = {"content": "1" if content else "0"}
        if content and fmt is not None:
            params["format"] = fmt
        status, body = self._contents_request("GET", path, params=params, retries=retries)
        if trace is not None:
            trace["get_status"] = status
            trace["get_method"] = "GET"
            trace["get_request_path"] = self._contents_request_path(path)
        if status == 404:
            if missing_ok:
                return None
            details = self._http_error_details(
                exception_type="RemoteFileError",
                method="GET",
                path=path,
                status=404,
                body=body,
                request_path=self._contents_request_path(path),
                operation="get_content",
            )
            raise RemoteFileError(
                "云端文件不存在", code="REMOTE_FILE_NOT_FOUND", details=details
            )
        self._handle_server_status(
            status,
            path,
            body,
            method="GET",
            request_path=self._contents_request_path(path),
            operation="get_content",
        )
        if status != 200:
            details = self._http_error_details(
                exception_type="RemoteFileError",
                method="GET",
                path=path,
                status=status,
                body=body,
                request_path=self._contents_request_path(path),
                operation="get_content",
            )
            raise RemoteFileError(
                f"读取云端路径失败: HTTP {status}",
                code="REMOTE_GET_FAILED",
                details=details,
            )
        return self._parse_model(body, path)

    def exists(self, path: str) -> dict[str, Any] | None:
        return self.get_content(path, content=False, missing_ok=True)

    def get_root_model(self) -> dict[str, Any]:
        """Return the Jupyter Contents root directory model (GET /api/contents)."""
        model = self.get_content("", content=False, retries=2)
        if model is None:  # pragma: no cover - missing_ok=False never returns None
            raise RemoteFileError(
                "无法读取云端 Contents 根目录", code="REMOTE_ROOT_UNAVAILABLE", details={"path": ""}
            )
        return model

    def create_directory(self, path: str, *, must_not_exist: bool = False) -> dict[str, Any]:
        validate_relative_path(path)
        existing = self.exists(path)
        if existing is not None:
            stage, target = self._diagnostic_context()
            if existing.get("type") != "directory":
                raise RemotePathExistsError(
                    "云端目标路径已存在且不是目录",
                    details={
                        "path": path,
                        "type": existing.get("type"),
                        "method": "GET",
                        "request_path": self._contents_request_path(path),
                        "stage": stage,
                        "target_workdir": target,
                    },
                )
            if must_not_exist:
                raise RemotePathExistsError(
                    "云端任务目录已存在，拒绝复用",
                    details={
                        "path": path,
                        "type": "directory",
                        "method": "GET",
                        "request_path": self._contents_request_path(path),
                        "stage": stage,
                        "target_workdir": target,
                    },
                )
            return existing
        try:
            status, body = self._contents_request(
                "PUT", path, json_body={"type": "directory"}, retries=0
            )
        except NetworkError as exc:
            # Directory creation is idempotent; check whether it actually exists.
            check = self.exists(path)
            if check is not None and check.get("type") == "directory":
                return check
            stage, target = self._diagnostic_context()
            raise UploadFailedError(
                "创建云端目录时网络异常",
                details={
                    "path": path,
                    "cause": exc.code,
                    "method": "PUT",
                    "request_path": self._contents_request_path(path),
                    "stage": stage,
                    "target_workdir": target,
                    "exception_type": "UploadFailedError",
                },
            ) from exc
        self._handle_server_status(
            status,
            path,
            body,
            method="PUT",
            request_path=self._contents_request_path(path),
            operation="create_directory",
        )
        if status not in (200, 201):
            details = self._http_error_details(
                exception_type="RemoteFileError",
                method="PUT",
                path=path,
                status=status,
                body=body,
                request_path=self._contents_request_path(path),
                operation="create_directory",
            )
            raise RemoteFileError(
                f"创建云端目录失败: HTTP {status}",
                code="REMOTE_MKDIR_FAILED",
                details=details,
            )
        verified = self.exists(path)
        if verified is None or verified.get("type") != "directory":
            stage, target = self._diagnostic_context()
            raise RemoteFileError(
                "创建云端目录后校验失败",
                code="REMOTE_MKDIR_FAILED",
                details={
                    "path": path,
                    "method": "GET",
                    "request_path": self._contents_request_path(path),
                    "stage": stage,
                    "target_workdir": target,
                },
            )
        return verified

    def put_file_new(
        self,
        path: str,
        data: bytes,
        *,
        trace: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        validate_relative_path(path)
        trace = _new_transfer_trace("put_file_new", path, trace)
        if not isinstance(data, (bytes, bytearray)):
            raise UploadFailedError("上传内容必须是 bytes")
        data = bytes(data)
        limit = self.config.safety.max_upload_bytes
        if len(data) > limit:
            _trace_step(
                trace,
                "size_limit_check",
                method="PUT",
                path=path,
                ok=False,
                raw_file_bytes=len(data),
                limit_bytes=limit,
            )
            _mark_trace_failure(trace, "size_limit_check", error_code="UPLOAD_FAILED")
            raise UploadFailedError(
                "上传文件超过大小限制",
                details={
                    "path": path,
                    "bytes": len(data),
                    "limit": limit,
                    "transfer_diagnostics": trace,
                },
            )
        sha = hashlib.sha256(data).hexdigest()
        try:
            existing = self.exists(path)
        except AupError as exc:
            _trace_step(
                trace,
                "preflight_exists_check",
                method="GET",
                path=path,
                ok=False,
                error_code=exc.code,
            )
            _mark_trace_failure(trace, "preflight_exists_check", exc=exc)
            _attach_transfer_trace(exc, trace)
            raise
        if existing is not None:
            _trace_step(
                trace,
                "preflight_exists_check",
                method="GET",
                path=path,
                ok=False,
                existing=True,
                existing_type=existing.get("type"),
            )
            _mark_trace_failure(trace, "preflight_exists_check", error_code="REMOTE_PATH_EXISTS")
            stage, target = self._diagnostic_context()
            raise RemotePathExistsError(
                "云端文件已存在，拒绝覆盖",
                details={
                    "path": path,
                    "method": "GET",
                    "request_path": self._contents_request_path(path),
                    "stage": stage,
                    "target_workdir": target,
                    "transfer_diagnostics": trace,
                },
            )

        encoded = base64.b64encode(data).decode("ascii")
        payload = {
            "type": "file",
            "format": "base64",
            "content": encoded,
        }
        trace["request_base64_length"] = len(encoded)
        trace["request_raw_file_bytes"] = len(data)
        ambiguous_error: Exception | None = None
        status = 0
        try:
            status, body = self._contents_request("PUT", path, json_body=payload, retries=0)
        except NetworkError as exc:
            ambiguous_error = exc
            status = 0

        put_ok = status in (200, 201)
        _trace_step(
            trace,
            "put_write",
            method="PUT",
            path=path,
            status=status,
            ok=put_ok,
            raw_file_bytes=len(data),
            base64_length=len(encoded),
            request_base64_has_whitespace=False,
            error_code=ambiguous_error.code if ambiguous_error is not None else None,
        )

        def _record_readback_verification(verified: RemoteFile) -> tuple[bool, bool, bool, bool]:
            expected_remote_path = path
            observed_path = verified.model.get("path")
            sha_match = verified.sha256 == sha
            length_match = len(verified.data) == len(data)
            content_match = verified.data == data
            path_match = isinstance(observed_path, str) and observed_path == expected_remote_path
            _trace_step(
                trace,
                "sha256_verify",
                method="GET",
                path=path,
                ok=bool(sha_match and length_match and content_match),
                expected_sha256=sha,
                actual_sha256=verified.sha256,
                expected_bytes=len(data),
                decoded_bytes=len(verified.data),
                content_equal=bool(content_match),
            )
            _trace_step(
                trace,
                "path_verify",
                method="GET",
                path=path,
                ok=bool(path_match),
                expected_path=expected_remote_path,
                observed_path=observed_path if isinstance(observed_path, str) else None,
            )
            return sha_match, length_match, content_match, path_match

        def _verified_result(verified: RemoteFile, status_code: int) -> dict[str, Any]:
            return {
                "path": path,
                "remote_path": verified.model.get("path"),
                "sha256": sha,
                "bytes": len(data),
                "decoded_bytes": len(verified.data),
                "content_verified": True,
                "path_verified": True,
                "verified": True,
                "status_code": status_code,
                "transfer_diagnostics": trace,
            }

        if ambiguous_error is not None:
            # Never blindly overwrite: check whether the upload actually landed.
            try:
                remote = self.get_file_bytes(path, max_bytes=limit, trace=trace)
            except AupError as exc:
                if "failed_step" not in trace:
                    _mark_trace_failure(trace, "get_readback", exc=exc)
                err = UploadFailedError(
                    "上传请求网络异常且无法确认远端文件",
                    details={
                        "path": path,
                        "cause": ambiguous_error.code,
                        "transfer_diagnostics": trace,
                    },
                )
                _attach_transfer_trace(err, trace)
                raise err from exc
            if remote is None:
                _mark_trace_failure(trace, "get_readback", error_code=ambiguous_error.code, exc=ambiguous_error)
                raise UploadFailedError(
                    "上传请求网络异常，远端未发现文件",
                    details={
                        "path": path,
                        "cause": ambiguous_error.code,
                        "transfer_diagnostics": trace,
                    },
                ) from ambiguous_error
            sha_match, length_match, content_match, path_match = _record_readback_verification(remote)
            if not (sha_match and length_match and content_match and path_match):
                _mark_trace_failure(
                    trace,
                    "sha256_verify" if not (sha_match and length_match and content_match) else "path_verify",
                    error_code="UPLOAD_VERIFY_FAILED",
                )
                raise UploadVerificationError(
                    "上传请求网络异常，且远端内容校验不一致",
                    details={"path": path, "transfer_diagnostics": trace},
                )
            return _verified_result(remote, 200)

        try:
            self._handle_server_status(
                status,
                path,
                body,
                method="PUT",
                request_path=self._contents_request_path(path),
                operation="put_file_new",
            )
        except AupError as exc:
            _mark_trace_failure(trace, "put_write", exc=exc)
            _attach_transfer_trace(exc, trace)
            raise
        if status >= 500 or status == 429:
            # Ambiguous server-side failure: verify before deciding.
            try:
                remote = self.get_file_bytes(path, max_bytes=limit, missing_ok=True, trace=trace)
            except AupError:
                raise
            if remote is not None:
                sha_match, length_match, content_match, path_match = _record_readback_verification(remote)
                if sha_match and length_match and content_match and path_match:
                    return _verified_result(remote, status)
                _mark_trace_failure(
                    trace,
                    "sha256_verify" if not (sha_match and length_match and content_match) else "path_verify",
                    error_code="UPLOAD_FAILED",
                )
            else:
                _mark_trace_failure(trace, "put_write", error_code="UPLOAD_FAILED")
            details = self._http_error_details(
                exception_type="UploadFailedError",
                method="PUT",
                path=path,
                status=status,
                body=body,
                request_path=self._contents_request_path(path),
                operation="put_file_new",
            )
            details["transfer_diagnostics"] = trace
            raise UploadFailedError(
                "上传文件失败（服务端错误）", details=details
            )
        if status not in (200, 201):
            _mark_trace_failure(trace, "put_write", error_code="UPLOAD_FAILED")
            details = self._http_error_details(
                exception_type="UploadFailedError",
                method="PUT",
                path=path,
                status=status,
                body=body,
                request_path=self._contents_request_path(path),
                operation="put_file_new",
            )
            details["transfer_diagnostics"] = trace
            raise UploadFailedError("上传文件失败", details=details)

        # Mandatory read-back SHA-256 verification.
        try:
            verified = self.get_file_bytes(path, max_bytes=limit, trace=trace)
        except (NetworkError, RemoteFileError) as exc:
            if "failed_step" not in trace:
                _mark_trace_failure(trace, "get_readback", exc=exc)
            err = UploadVerificationError(
                "上传后回读校验失败",
                details={
                    "path": path,
                    "cause": getattr(exc, "code", type(exc).__name__),
                    "transfer_diagnostics": trace,
                },
            )
            _attach_transfer_trace(err, trace)
            raise err from exc
        if verified is None:
            _mark_trace_failure(trace, "get_readback", error_code="UPLOAD_VERIFY_FAILED")
            raise UploadVerificationError(
                "上传后回读校验失败",
                details={"path": path, "cause": "REMOTE_FILE_NOT_FOUND", "transfer_diagnostics": trace},
            )
        sha_match, length_match, content_match, path_match = _record_readback_verification(verified)
        if not (sha_match and length_match and content_match):
            _mark_trace_failure(trace, "sha256_verify", error_code="UPLOAD_VERIFY_FAILED")
            err = UploadVerificationError(
                "上传后回读 SHA-256 不一致",
                details={
                    "path": path,
                    "expected": sha,
                    "actual": verified.sha256,
                    "transfer_diagnostics": trace,
                },
            )
            _attach_transfer_trace(err, trace)
            raise err
        if not path_match:
            _mark_trace_failure(trace, "path_verify", error_code="UPLOAD_VERIFY_FAILED")
            err = UploadVerificationError(
                "上传后回读路径不一致",
                details={
                    "path": path,
                    "observed_path": verified.model.get("path"),
                    "transfer_diagnostics": trace,
                },
            )
            _attach_transfer_trace(err, trace)
            raise err
        return _verified_result(verified, status)

    def get_file_bytes(
        self,
        path: str,
        *,
        max_bytes: int,
        missing_ok: bool = False,
        retries: int = 2,
        trace: dict[str, Any] | None = None,
    ) -> RemoteFile | None:
        if trace is not None:
            trace = _new_transfer_trace("get_file_bytes", path, trace)
        try:
            model = self.get_content(
                path, content=True, fmt="base64", missing_ok=missing_ok, retries=retries, trace=trace
            )
        except AupError as exc:
            if trace is not None:
                status = trace.get("get_status")
                if not isinstance(status, int) and isinstance(exc.details, dict):
                    status = exc.details.get("status")
                _trace_step(
                    trace,
                    "get_readback",
                    method="GET",
                    path=path,
                    status=status if isinstance(status, int) else None,
                    ok=False,
                    error_code=exc.code,
                )
                _mark_trace_failure(trace, "get_readback", exc=exc)
                _attach_transfer_trace(exc, trace)
            raise
        if model is None:
            if trace is not None:
                _trace_step(
                    trace,
                    "get_readback",
                    method="GET",
                    path=path,
                    status=trace.get("get_status", 404),
                    ok=False,
                    missing=True,
                )
            return None
        get_status = trace.get("get_status", 200) if trace is not None else 200
        if model.get("type") != "file":
            if trace is not None:
                _trace_step(
                    trace,
                    "get_readback",
                    method="GET",
                    path=path,
                    status=get_status,
                    ok=False,
                    observed_type=model.get("type"),
                    error_code="DOWNLOAD_FAILED",
                )
                _mark_trace_failure(trace, "get_readback", error_code="DOWNLOAD_FAILED")
            err = DownloadFailedError(
                "云端路径不是普通文件", details={"path": path, "type": model.get("type")}
            )
            _attach_transfer_trace(err, trace)
            raise err
        content = model.get("content")
        fmt = model.get("format")
        if not isinstance(content, str) or fmt != "base64":
            if trace is not None:
                _trace_step(
                    trace,
                    "get_readback",
                    method="GET",
                    path=path,
                    status=get_status,
                    ok=False,
                    observed_format=fmt,
                    content_is_string=isinstance(content, str),
                    error_code="DOWNLOAD_FAILED",
                )
                _mark_trace_failure(trace, "get_readback", error_code="DOWNLOAD_FAILED")
            err = DownloadFailedError(
                "云端文件响应缺少 base64 内容", details={"path": path, "format": fmt}
            )
            _attach_transfer_trace(err, trace)
            raise err
        if trace is not None:
            _trace_step(
                trace,
                "get_readback",
                method="GET",
                path=path,
                status=get_status,
                ok=True,
                response_type="file",
                content_format=fmt,
                content_is_string=True,
            )
        # Jupyter Server's FileContentsManager returns base64 produced by
        # base64.encodebytes(), which wraps lines at 76 characters with '\n'.
        # Standard base64 decoders accept that whitespace; strip only ASCII
        # line/indent whitespace before validating the base64 alphabet, and
        # never accept other stray characters.
        compact, metrics = _strip_base64_whitespace(content)
        if not _BASE64_RE.fullmatch(compact) or len(compact) % 4 != 0:
            stage, target = self._diagnostic_context()
            if trace is not None:
                _trace_step(
                    trace,
                    "base64_decode",
                    method="GET",
                    path=path,
                    status=get_status,
                    ok=False,
                    error_code="DOWNLOAD_FAILED",
                    reason="invalid_base64_alphabet_or_length",
                    **metrics,
                )
                _mark_trace_failure(trace, "base64_decode", error_code="DOWNLOAD_FAILED")
            details: dict[str, Any] = {
                "path": path,
                "format": fmt,
                "content_length": len(content),
                **metrics,
                "stage": stage,
                "target_workdir": target,
                "exception_type": "DownloadFailedError",
                "api_scope": "single_user_server",
            }
            if trace is not None:
                details["transfer_diagnostics"] = trace
            err = DownloadFailedError("云端文件 base64 内容非法", details=details)
            raise err
        try:
            data = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            if trace is not None:
                _trace_step(
                    trace,
                    "base64_decode",
                    method="GET",
                    path=path,
                    status=get_status,
                    ok=False,
                    error_code="DOWNLOAD_FAILED",
                    reason="decode_error",
                    error_type=type(exc).__name__,
                    **metrics,
                )
                _mark_trace_failure(trace, "base64_decode", exc=None, error_code="DOWNLOAD_FAILED")
            details = {"path": path, "format": fmt, **metrics}
            if trace is not None:
                details["transfer_diagnostics"] = trace
            err = DownloadFailedError("云端文件 base64 解码失败", details=details)
            _attach_transfer_trace(err, trace)
            raise err from exc
        decoded_sha = hashlib.sha256(data).hexdigest()
        if trace is not None:
            _trace_step(
                trace,
                "base64_decode",
                method="GET",
                path=path,
                status=get_status,
                ok=True,
                **metrics,
                decoded_bytes=len(data),
                decoded_sha256=decoded_sha,
            )
        within_limit = len(data) <= max_bytes
        if trace is not None:
            _trace_step(
                trace,
                "size_limit_check",
                method="GET",
                path=path,
                status=get_status,
                ok=within_limit,
                decoded_bytes=len(data),
                limit_bytes=max_bytes,
            )
        if not within_limit:
            if trace is not None:
                _mark_trace_failure(trace, "size_limit_check", error_code="DOWNLOAD_FAILED")
            details = {
                "path": path,
                "format": fmt,
                "bytes": len(data),
                "limit": max_bytes,
                "decoded_bytes": len(data),
                "limit_bytes": max_bytes,
                **metrics,
            }
            if trace is not None:
                details["transfer_diagnostics"] = trace
            err = DownloadFailedError("云端文件超过下载大小限制", details=details)
            _attach_transfer_trace(err, trace)
            raise err
        return RemoteFile(
            path=path, data=data, sha256=decoded_sha, size=len(data), model=model
        )

    def list_directory(self, path: str) -> list[dict[str, Any]] | None:
        model = self.get_content(path, content=True, fmt=None, missing_ok=True)
        if model is None:
            return None
        if model.get("type") != "directory":
            raise RemoteFileError("云端路径不是目录", details={"path": path})
        content = model.get("content")
        if not isinstance(content, list) or len(content) > 2000:
            raise RemoteFileError("云端目录列表格式非法或过大", details={"path": path})
        out: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            out.append(
                {
                    "name": item.get("name"),
                    "path": item.get("path"),
                    "type": item.get("type"),
                    "size": item.get("size"),
                }
            )
        return out

    def delete_path(self, path: str, *, trace: dict[str, Any] | None = None) -> bool:
        status, body = self._contents_request("DELETE", path, retries=1)
        if trace is not None:
            trace["delete_status"] = status
            _trace_step(
                trace,
                "delete_path",
                method="DELETE",
                path=path,
                status=status,
                ok=status in (204, 404),
            )
            if status not in (204, 404):
                _mark_trace_failure(trace, "delete_path", error_code="REMOTE_DELETE_FAILED")
        if status in (204, 404):
            return True
        self._handle_server_status(
            status,
            path,
            body,
            method="DELETE",
            request_path=self._contents_request_path(path),
            operation="delete_path",
        )
        details = self._http_error_details(
            exception_type="RemoteFileError",
            method="DELETE",
            path=path,
            status=status,
            body=body,
            request_path=self._contents_request_path(path),
            operation="delete_path",
        )
        if trace is not None:
            details["transfer_diagnostics"] = trace
        raise RemoteFileError(
            f"删除云端路径失败: HTTP {status}", code="REMOTE_DELETE_FAILED", details=details
        )

    # -- kernels -------------------------------------------------------------
    def start_kernel(self, path: str | None = None) -> dict[str, Any]:
        self._check_guard()
        body: dict[str, Any] = {}
        if path:
            body["path"] = validate_relative_path(path)
        try:
            response = self.transport.request("POST", self._api_url("kernels"), json_body=body)
        except NetworkError as exc:
            raise KernelStartError("创建 Kernel 时网络异常", details={"cause": exc.code}) from exc
        status = response.status_code
        kernel_request_path = self._api_request_path("kernels")
        self._handle_server_status(
            status,
            "/api/kernels",
            response.body,
            method="POST",
            request_path=kernel_request_path,
            operation="start_kernel",
        )
        if status != 201:
            details = self._http_error_details(
                exception_type="KernelStartError",
                method="POST",
                path="/api/kernels",
                status=status,
                body=response.body,
                request_path=kernel_request_path,
                operation="start_kernel",
            )
            details["message"] = self.redactor(response.body[:300].decode("utf-8", "replace"))
            raise KernelStartError(f"创建 Kernel 失败: HTTP {status}", details=details)
        try:
            model = json.loads(response.body.decode("utf-8"))
        except Exception as exc:
            raise KernelStartError("创建 Kernel 响应不是合法 JSON") from exc
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            raise KernelStartError("创建 Kernel 响应缺少 id")
        validate_kernel_id(model["id"])
        return model

    def get_kernel(self, kernel_id: str) -> dict[str, Any] | None:
        validate_kernel_id(kernel_id)
        self._check_guard()
        try:
            response = self.transport.request("GET", self._api_url(f"kernels/{quote(kernel_id, safe='')}"))
        except NetworkError as exc:
            raise KernelConnectionError("查询 Kernel 时网络异常", details={"cause": exc.code}) from exc
        if response.status_code == 404:
            return None
        kernel_request_path = self._api_request_path(f"kernels/{quote(kernel_id, safe='')}")
        self._handle_server_status(
            response.status_code,
            "/api/kernels",
            response.body,
            method="GET",
            request_path=kernel_request_path,
            operation="get_kernel",
        )
        if response.status_code != 200:
            details = self._http_error_details(
                exception_type="KernelConnectionError",
                method="GET",
                path=f"/api/kernels/{kernel_id}",
                status=response.status_code,
                body=response.body,
                request_path=kernel_request_path,
                operation="get_kernel",
            )
            raise KernelConnectionError(
                f"查询 Kernel 失败: HTTP {response.status_code}", details=details
            )
        try:
            data = json.loads(response.body.decode("utf-8"))
        except Exception as exc:
            raise KernelConnectionError("查询 Kernel 响应非法") from exc
        return data if isinstance(data, dict) else None

    def interrupt_kernel(self, kernel_id: str) -> bool:
        validate_kernel_id(kernel_id)
        self._check_guard()
        try:
            response = self.transport.request(
                "POST", self._api_url(f"kernels/{quote(kernel_id, safe='')}/interrupt"), json_body={}
            )
        except NetworkError:
            return False
        if response.status_code in (204, 404, 410):
            return response.status_code == 204
        return False

    def delete_kernel(self, kernel_id: str, *, retries: int = 2) -> bool:
        validate_kernel_id(kernel_id)
        url = self._api_url(f"kernels/{quote(kernel_id, safe='')}")
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            self._check_guard()
            try:
                response = self.transport.request("DELETE", url)
            except NetworkError as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(0.2)
                    continue
                raise KernelCleanupError(
                    "释放 Kernel 时网络异常", details={"kernel_id": kernel_id, "cause": exc.code}
                ) from exc
            if response.status_code in (204, 404, 410):
                return True
            if response.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(0.2)
                continue
            self._handle_server_status(
                response.status_code,
                "/api/kernels",
                response.body,
                method="DELETE",
                request_path=urlsplit(url).path,
                operation="delete_kernel",
            )
            details = self._http_error_details(
                exception_type="KernelCleanupError",
                method="DELETE",
                path=f"/api/kernels/{kernel_id}",
                status=response.status_code,
                body=response.body,
                request_path=urlsplit(url).path,
                operation="delete_kernel",
            )
            details["kernel_id"] = kernel_id
            raise KernelCleanupError(f"释放 Kernel 失败: HTTP {response.status_code}", details=details)
        if last_error is not None:
            raise KernelCleanupError("释放 Kernel 失败", details={"kernel_id": kernel_id})
        return True

    # -- WebSocket execution -------------------------------------------------
    def execute_code(
        self,
        kernel_id: str,
        code: str,
        *,
        timeout: float,
        hard_deadline: float | None = None,
        on_stream: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        idle_grace_s: float = 2.5,
    ) -> KernelExecutionResult:
        # 入口立即固定本次操作的单调截止时间；之后墙钟变化/阶段耗时不得重新获得整段预算。
        entry_mono = _now_monotonic()
        entry_wall = _now_wall()
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise InputValidationError("Kernel execute timeout 必须是非负有限数值")
        timeout_s = float(timeout)
        if not math.isfinite(timeout_s) or timeout_s < 0.0:
            raise InputValidationError("Kernel execute timeout 必须是非负有限数值")
        hard_deadline_s: float | None = None
        if hard_deadline is not None:
            if isinstance(hard_deadline, bool) or not isinstance(hard_deadline, (int, float)):
                raise InputValidationError("hard_deadline 必须是有限正数值或 null")
            hard_deadline_s = float(hard_deadline)
            if not math.isfinite(hard_deadline_s) or hard_deadline_s <= 0.0:
                raise InputValidationError("hard_deadline 必须是有限正数值或 null")
        overall_deadline_mono = entry_mono + timeout_s
        if hard_deadline_s is not None:
            # 绝对 wall 截止时间只在入口转换一次为单调时钟，避免阶段耗时后重置/墙钟回拨延长预算。
            overall_deadline_mono = min(
                overall_deadline_mono,
                entry_mono + (hard_deadline_s - entry_wall),
            )

        def _gate_details(stage: str, *, request_sent: bool | None, send_attempted: bool,
                          send_state: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
            details: dict[str, Any] = {
                "timeout_seconds": round(timeout_s, 3),
                "hard_deadline": hard_deadline_s,
                "kernel_id": kernel_id,
                "stage": stage,
                "deadline_clock": "monotonic",
                "request_sent": request_sent,
                "send_attempted": send_attempted,
                "send_state": send_state,
                "retry_performed": False,
            }
            if extra:
                details.update(extra)
            return details

        def _raise_cancelled(stage: str, *, request_sent: bool, send_attempted: bool,
                             send_state: str) -> None:
            raise TaskCancelledError(
                "收到取消请求，已中止 Kernel 执行",
                details={
                    "kernel_id": kernel_id,
                    "stage": stage,
                    "request_state": _REQUEST_STATE_CANCELLED,
                    "request_sent": request_sent,
                    "send_attempted": send_attempted,
                    "send_state": send_state,
                    "retry_performed": False,
                },
            )

        def _check_gate(stage: str, *, request_sent: bool | None, send_attempted: bool,
                        send_state: str, min_remaining: float = 0.0) -> None:
            if cancel_check is not None and cancel_check():
                _raise_cancelled(stage, request_sent=bool(request_sent), send_attempted=send_attempted,
                                 send_state=send_state)
            remaining = overall_deadline_mono - _now_monotonic()
            threshold = max(0.0, min_remaining)
            if remaining <= 0.0 or (threshold > 0.0 and remaining <= threshold):
                details = _gate_details(
                    stage, request_sent=request_sent, send_attempted=send_attempted,
                    send_state=send_state,
                    extra={
                        "request_state": _REQUEST_STATE_TIMED_OUT,
                        "remaining_seconds": round(max(0.0, remaining), 3),
                        "got_reply": False,
                        "reason": "deadline_expired" if remaining <= 0.0 else "insufficient_remaining_budget",
                    },
                )
                raise InferenceTimeoutError(
                    "等待 Kernel 执行结果超时" if request_sent else "Kernel 执行剩余时间不足，未发送请求",
                    details=details,
                )

        _check_gate(
            "entry", request_sent=False, send_attempted=False, send_state="not_sent",
            min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
        )
        validate_kernel_id(kernel_id)
        session_id = uuid.uuid4().hex
        msg_id = uuid.uuid4().hex
        url = self._ws_url(kernel_id, session_id)
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED} if url.startswith("wss://") else None
        header = [f"Authorization: token {self.transport._token}"]  # noqa: SLF001
        _check_gate(
            "before_guard", request_sent=False, send_attempted=False, send_state="not_sent",
            min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
        )
        self._check_guard()
        _check_gate(
            "after_guard", request_sent=False, send_attempted=False, send_state="not_sent",
            min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
        )

        handshake_min = min(_MIN_WS_HANDSHAKE_CAP_SECONDS, timeout_s * 0.5)
        remaining_before_connect = overall_deadline_mono - _now_monotonic()
        if handshake_min > 0.0 and remaining_before_connect < handshake_min:
            details = _gate_details(
                "before_ws_connect", request_sent=False, send_attempted=False, send_state="not_sent",
                extra={
                    "request_state": _REQUEST_STATE_TIMED_OUT,
                    "remaining_seconds": round(max(0.0, remaining_before_connect), 3),
                    "got_reply": False,
                    "reason": "insufficient_ws_handshake_budget",
                },
            )
            raise InferenceTimeoutError("Kernel WebSocket 握手剩余预算不足，未发起连接", details=details)
        connect_timeout = min(5.0, max(0.0, remaining_before_connect))

        ws: Any = None
        request_sent = False
        send_attempted = False
        try:
            try:
                ws = self._ws_connect(url, timeout=connect_timeout, header=header, sslopt=sslopt)
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                stage_cur, target = self._diagnostic_context()
                ws_details: dict[str, Any] = {
                    "exception_type": type(exc).__name__,
                    "api_scope": "single_user_server",
                    "method": "GET",
                    "path": f"/api/kernels/{kernel_id}/channels",
                    "request_path": urlsplit(url).path,
                    "stage": stage_cur,
                    "target_workdir": target,
                    "request_state": _REQUEST_STATE_NOT_SENT,
                    "request_sent": False,
                    "send_attempted": False,
                    "send_state": "not_sent",
                    "retry_performed": False,
                }
                if status is not None:
                    ws_details["status"] = status
                if isinstance(status, int) and 300 <= status < 400:
                    ws_details["status"] = status
                    raise UnexpectedRedirectError(
                        "Kernel WebSocket 握手收到重定向响应，已拒绝跟随",
                        details=ws_details,
                    ) from exc
                if status == 401:
                    ws_details["permission_category"] = "authentication"
                    raise AuthenticationError("Kernel WebSocket 认证失败", details=ws_details) from exc
                if status == 403:
                    ws_details["permission_category"] = "authorization"
                    raise AuthorizationError("Kernel WebSocket 无权限", details=ws_details) from exc
                remaining_after_connect = overall_deadline_mono - _now_monotonic()
                exc_name = f"{type(exc).__module__}.{type(exc).__name__}".casefold()
                timeout_like = isinstance(exc, TimeoutError) or "timeout" in exc_name or "timedout" in exc_name
                if timeout_like or remaining_after_connect <= 0.0:
                    raise InferenceTimeoutError(
                        "Kernel WebSocket 连接超时或剩余执行预算耗尽，未发送执行请求",
                        details=_gate_details(
                            "ws_connect", request_sent=False, send_attempted=False, send_state="not_sent",
                            extra={
                                "request_state": _REQUEST_STATE_TIMED_OUT,
                                "remaining_seconds": round(max(0.0, remaining_after_connect), 3),
                                "got_reply": False,
                                "reason": "ws_connect_timeout" if timeout_like else "deadline_expired",
                                "error_type": type(exc).__name__,
                            },
                        ),
                    ) from exc
                raise KernelConnectionError(
                    "无法连接 Kernel WebSocket",
                    details={"error_type": type(exc).__name__, **ws_details},
                ) from exc

            _check_gate(
                "after_ws_connect", request_sent=False, send_attempted=False, send_state="not_sent",
                min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
            )
            request = {
                "header": {
                    "msg_id": msg_id,
                    "username": "aup-auto",
                    "session": session_id,
                    "date": utc_now_iso(),
                    "msg_type": "execute_request",
                    "version": "5.3",
                },
                "parent_header": {},
                "metadata": {},
                "content": {
                    "code": code,
                    "silent": False,
                    "store_history": False,
                    "user_expressions": {},
                    "allow_stdin": False,
                    "stop_on_error": True,
                },
                "buffers": [],
                "channel": "shell",
            }
            try:
                payload = json.dumps(request, ensure_ascii=False)
            except Exception as exc:
                raise KernelConnectionError(
                    "序列化 Kernel 执行请求失败，未发送请求",
                    details={
                        "error_type": type(exc).__name__,
                        "kernel_id": kernel_id,
                        "stage": "serialize_request",
                        "request_state": _REQUEST_STATE_NOT_SENT,
                        "request_sent": False,
                        "send_attempted": False,
                        "send_state": "not_sent",
                        "retry_performed": False,
                    },
                ) from exc
            _check_gate(
                "before_send", request_sent=False, send_attempted=False, send_state="not_sent",
                min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
            )
            remaining_before_send = overall_deadline_mono - _now_monotonic()
            if remaining_before_send > 0.0:
                try:
                    # 发送本身也受实际剩余预算约束，不得使用超过截止时间的超时值。
                    ws.settimeout(min(remaining_before_send, 5.0))
                except Exception:
                    pass
            # settimeout 等准备动作后再次检查取消/截止；剩余时间减少时收紧发送超时。
            _check_gate(
                "before_send", request_sent=False, send_attempted=False, send_state="not_sent",
                min_remaining=_MIN_EXECUTE_REMAINING_SECONDS,
            )
            remaining_final = overall_deadline_mono - _now_monotonic()
            if remaining_final < remaining_before_send:
                try:
                    ws.settimeout(min(max(0.0, remaining_final), 5.0))
                except Exception:
                    pass
            send_attempted = True
            try:
                ws.send(payload)
            except Exception as exc:
                send_exc_name = f"{type(exc).__module__}.{type(exc).__name__}".casefold()
                send_timeout_like = (
                    isinstance(exc, TimeoutError) or "timeout" in send_exc_name or "timedout" in send_exc_name
                )
                send_details = {
                    "error_type": type(exc).__name__,
                    "kernel_id": kernel_id,
                    "stage": "ws_send",
                    "request_state": _REQUEST_STATE_SEND_UNKNOWN,
                    "request_sent": None,
                    "send_attempted": True,
                    "send_state": "unknown",
                    "retry_performed": False,
                    "timeout_related": bool(send_timeout_like),
                }
                if send_timeout_like:
                    raise InferenceTimeoutError(
                        "发送 Kernel 执行请求超时（发送结果未知，不自动重试）",
                        details={**send_details, "timeout_seconds": round(timeout_s, 3),
                                 "hard_deadline": hard_deadline_s, "deadline_clock": "monotonic"},
                    ) from exc
                raise KernelConnectionError(
                    "发送 Kernel 执行请求失败（发送结果未知，不自动重试）",
                    details=send_details,
                ) from exc
            request_sent = True

            reply_content: dict[str, Any] | None = None
            error_messages: list[dict[str, Any]] = []
            idle_seen = False
            reply_deadline_mono: float | None = None
            while True:
                now_mono = _now_monotonic()
                if cancel_check is not None and cancel_check():
                    _raise_cancelled("waiting_after_send", request_sent=True,
                                     send_attempted=True, send_state="sent")
                if reply_content is not None and idle_seen:
                    break
                limit_mono = overall_deadline_mono
                if reply_deadline_mono is not None:
                    limit_mono = min(limit_mono, reply_deadline_mono)
                if now_mono >= limit_mono:
                    if reply_content is not None:
                        # The execute reply arrived; an idle status is optional at this point.
                        break
                    raise InferenceTimeoutError(
                        "等待 Kernel 执行结果超时",
                        details={
                            "timeout_seconds": round(timeout_s, 3),
                            "hard_deadline": hard_deadline_s,
                            "got_reply": False,
                            "kernel_id": kernel_id,
                            "deadline_clock": "monotonic",
                            "stage": "waiting_after_send",
                            "request_state": _REQUEST_STATE_TIMED_OUT,
                            "request_sent": True,
                            "send_attempted": True,
                            "send_state": "sent",
                            "retry_performed": False,
                        },
                    )
                # 等待切片不得超过实际剩余预算，不使用会越过截止时间的最小 timeout 兜底。
                slice_timeout = min(0.25, max(0.0, limit_mono - now_mono))
                if slice_timeout <= 0.0:
                    continue
                try:
                    ws.settimeout(slice_timeout)
                except Exception:
                    pass
                try:
                    raw = ws.recv()
                except Exception as exc:
                    cls_name = type(exc).__name__
                    folded = f"{type(exc).__module__}.{cls_name}".casefold()
                    if "timeout" in folded or "timedout" in folded:
                        continue
                    raise KernelConnectionError(
                        "Kernel WebSocket 在执行请求发送后中断",
                        details={
                            "error_type": cls_name,
                            "kernel_id": kernel_id,
                            "stage": "waiting_after_send",
                            "request_state": _REQUEST_STATE_SENT,
                            "request_sent": True,
                            "send_attempted": True,
                            "send_state": "sent",
                            "retry_performed": False,
                        },
                    ) from exc
                if raw is None or raw == "" or raw == b"":
                    if reply_content is not None:
                        break
                    raise KernelConnectionError(
                        "Kernel WebSocket 已关闭，执行请求已发送但未收到结果（不重试）",
                        details={
                            "kernel_id": kernel_id,
                            "stage": "waiting_after_send",
                            "request_state": _REQUEST_STATE_SENT,
                            "request_sent": True,
                            "send_attempted": True,
                            "send_state": "sent",
                            "retry_performed": False,
                        },
                    )
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        raw = bytes(raw).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise KernelConnectionError(
                            "收到不支持的二进制 Kernel 消息",
                            details={
                                "kernel_id": kernel_id,
                                "request_state": _REQUEST_STATE_SENT,
                                "request_sent": True,
                                "send_attempted": True,
                                "send_state": "sent",
                                "retry_performed": False,
                            },
                        ) from exc
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                header_obj = msg.get("header") or {}
                parent = msg.get("parent_header") or {}
                if not isinstance(header_obj, dict) or not isinstance(parent, dict):
                    continue
                if parent.get("msg_id") != msg_id:
                    # Unrelated kernel traffic (e.g. startup messages); ignore.
                    continue
                channel = msg.get("channel")
                msg_type = header_obj.get("msg_type") or msg.get("msg_type")
                content = msg.get("content") or {}
                if not isinstance(content, dict):
                    content = {}
                if msg_type == "stream" and channel == "iopub":
                    name = str(content.get("name", "stdout"))
                    text = content.get("text", "")
                    if isinstance(text, str) and on_stream is not None:
                        on_stream(name, text)
                elif msg_type == "error" and channel == "iopub":
                    error_messages.append(
                        {
                            "ename": content.get("ename"),
                            "evalue": self.redactor(str(content.get("evalue", ""))[:1000]),
                            "traceback": [self.redactor(str(t))[:2000] for t in (content.get("traceback") or [])[:30]]
                            if isinstance(content.get("traceback"), list)
                            else [],
                        }
                    )
                elif msg_type == "status" and channel == "iopub":
                    if content.get("execution_state") == "idle":
                        idle_seen = True
                elif msg_type == "execute_reply" and channel in ("shell", None):
                    reply_content = dict(content)
                    if reply_deadline_mono is None:
                        reply_deadline_mono = min(
                            overall_deadline_mono,
                            _now_monotonic() + max(0.1, idle_grace_s),
                        )
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

        assert reply_content is not None
        status = str(reply_content.get("status", "error"))
        elapsed = _now_monotonic() - entry_mono
        return KernelExecutionResult(
            status=status,
            reply_content={
                k: (self.redactor(v) if isinstance(v, (str, list, dict)) else v)
                for k, v in reply_content.items()
            },
            error_messages=error_messages,
            msg_id=msg_id,
            session_id=session_id,
            elapsed_seconds=elapsed,
            request_state=_REQUEST_STATE_COMPLETED,
            request_sent=True,
        )

