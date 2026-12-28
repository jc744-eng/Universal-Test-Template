"""v3.4.4 生产适配器：Hugging Face 元数据 + AUP 受管云端模型操作。

模式与安全边界：
- 仅在 `UTT_AUP_MODE=live` 时启用；默认 `disabled` 或 `mock` 时本模块不会被服务端调用。
- 真实 live：模型仓库默认 `https://huggingface.co`（可用 `UTT_MODEL_HUB_BASE` 配置受信任 HTTPS 镜像，仅公开元数据与文件，不发送任何 Hub Token）；
  AUP 站点须通过服务端环境变量 `UTT_AUP_BASE_URL` 显式配置受信任的 HTTPS 根地址（不内置任何特定站点），通过 vendored `aup_auto` 的只读预检、所有权校验启停、
  受控 Jupyter 会话复用，不访问其他地址、不跟随非允许域重定向。
- 离线替代（仅测试/离线验证）：显式设置 `UTT_CLOUD_MODEL_LIVE_OFFLINE_SUBSTITUTE=1` 时，
  才允许将 HF/AUP 基址指向本地回环 Mock 服务（`UTT_CLOUD_MODEL_HF_LIVE_BASE_URL`、
  `UTT_CLOUD_MODEL_AUP_LIVE_BASE_URL`），仍走与真实 live 相同的生产业务调用链；所有结果明确标注
  `execution_environment=offline_substitute_cloud` / `offline_substitute=True`，绝不冒充真实云端验证。
  若启用替代模式但回环地址不合法，直接按未就绪拒绝，绝不静默回退到真实网络。
- 不包含任何硬编码 Token、不记录 Token；错误信息经脱敏。
- 启动失败结果不确定时只做只读确认，不自动重发启动请求；关闭仅针对本操作已取得所有权的 job。
"""
from __future__ import annotations

from . import cloud_accounts
import gzip
import hashlib
import http.client
import io
import json
import math
import os
import posixpath
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from . import config as backend_config

REAL_HF_BASE_URL = "https://huggingface.co"
REAL_AUP_BASE_URL = ""
AUP_LIVE_BASE_ENV = "UTT_AUP_BASE_URL"
HF_LIVE_BASE_ENV = "UTT_MODEL_HUB_BASE"
REAL_REMOTE_ROOT_ENV = "UTT_CLOUD_REMOTE_ROOT"
OFFLINE_SUBSTITUTE_ENV = "UTT_CLOUD_MODEL_LIVE_OFFLINE_SUBSTITUTE"
HF_SUBSTITUTE_BASE_ENV = "UTT_CLOUD_MODEL_HF_LIVE_BASE_URL"
AUP_SUBSTITUTE_BASE_ENV = "UTT_CLOUD_MODEL_AUP_LIVE_BASE_URL"
REMOTE_ROOT_ENV = "UTT_CLOUD_MODEL_LIVE_REMOTE_ROOT"
REAL_REMOTE_ROOT = "/home/jovyan"
REMOTE_OP_ROOT = "aup_model_ops"
REMOTE_CACHE_DIR_NAME = "utt_cloud_model_cache"
EXECUTION_LIVE = "live_aup_cloud"
EXECUTION_OFFLINE = "offline_substitute_cloud"
METADATA_SOURCE_LIVE = "live_huggingface"

# v3.4.5 P1-2: metadata limits are per file type and also bounded in total.
# Large tokenizer files are legitimate; config/index files remain tightly capped.
HF_METADATA_FILE_LIMITS: dict[str, int] = {
    "config.json": 2 * 1024 * 1024,
    "generation_config.json": 2 * 1024 * 1024,
    "tokenizer_config.json": 4 * 1024 * 1024,
    "tokenizer.json": 32 * 1024 * 1024,
    "model.safetensors.index.json": 16 * 1024 * 1024,
}
HF_METADATA_TOTAL_BYTES_LIMIT = 48 * 1024 * 1024
HF_METADATA_MAX_FILES = 2000
HF_COMPRESSED_WIRE_OVERHEAD_BYTES = 64 * 1024
# Backward-compatible small-metadata default; raw metadata files use the
# per-file table above, never this single constant.
MAX_METADATA_FILE_BYTES = HF_METADATA_FILE_LIMITS["config.json"]
MAX_HEADER_RANGE_BYTES = 1024 * 1024
_HF_ALLOWED_RAW_FILES = (
    "config.json", "tokenizer_config.json", "tokenizer.json", "generation_config.json",
    "model.safetensors.index.json",
)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MAX_RATE_PER_MINUTE = 1_000_000.0
_MAX_BALANCE = 1_000_000_000_000.0
_TRAIN_USER_AGENT = "UniversalTestTemplate-CloudModel/3.5.0"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_TREE_PAGES = 20

_AMBIGUOUS_START_CODES = {
    "NETWORK_ERROR", "NETWORK_TIMEOUT", "START_AMBIGUOUS", "SERVER_READY_TIMEOUT",
    "INTERNAL_ERROR", "HUB_API_ERROR", "UNEXPECTED_REDIRECT", "LOCAL_PERSISTENCE_ERROR",
    "SETTLEMENT_REJECTED", "SETTLEMENT_CONFLICT", "START_UNCONFIRMED", "TIMEOUT",
}
_NON_RETRY_STOP_CODES = {
    "OWNERSHIP_UNCONFIRMED", "OWNERSHIP_MISMATCH", "JOB_NOT_FOUND", "JOB_STATE_ERROR",
    "AUTH_FAILED", "AUTHZ_FAILED", "TOKEN_MISSING", "UNTRUSTED_ENDPOINT", "INPUT_INVALID",
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _wall_time() -> float:
    return time.time()


def _mono_time() -> float:
    return time.monotonic()


_MIN_DISPATCH_SECONDS = 1.0


class _DeadlineViolation(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _extract_ledger_deadlines(server_block: Any) -> tuple[float, float]:
    """严格读取受控实例任务账本中的绝对截止时间；缺失/非法时 fail-closed，绝不回退重算。"""
    if not isinstance(server_block, Mapping):
        raise _DeadlineViolation("DEADLINE_MISSING", "任务账本缺少 server 段，无法确定统一绝对截止时间。")
    raw_server = server_block.get("server_deadline_epoch")
    raw_soft = server_block.get("soft_deadline_epoch")
    missing = [name for name, value in (("server_deadline_epoch", raw_server),
                                        ("soft_deadline_epoch", raw_soft)) if value is None]
    if missing:
        raise _DeadlineViolation("DEADLINE_MISSING",
                                 "任务账本缺少绝对截止时间字段：" + ", ".join(missing) + "；拒绝提交新的远端操作。")
    values: list[float] = []
    for name, raw in (("server_deadline_epoch", raw_server), ("soft_deadline_epoch", raw_soft)):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)) or float(raw) <= 0:
            raise _DeadlineViolation("DEADLINE_INVALID", f"任务账本 {name} 非法（必须为有限正数）；拒绝提交新的远端操作。")
        values.append(float(raw))
    server_deadline, soft_deadline = values
    if soft_deadline > server_deadline:
        raise _DeadlineViolation("DEADLINE_INVALID",
                                 "任务账本 soft_deadline_epoch 晚于 server_deadline_epoch；拒绝提交新的远端操作。")
    return server_deadline, soft_deadline


def _flag_on(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _safe_text(value: Any, limit: int = 300) -> str:
    text = str(value or "")
    try:
        from . import aup_service
        text = aup_service._safe_redact_text(text, limit)  # noqa: SLF001
    except Exception:  # noqa: BLE001
        text = text[:limit]
    return text[:limit]


def _cm_error(message: str, *, code: str, status: int, errors: Any = None, extra: Any = None):
    from . import cloud_model_service as svc
    return svc.CloudModelError(message, code=code, status=status, errors=errors, extra=extra)


def _validate_loopback_origin(raw: str, env_name: str) -> str:
    text = str(raw or "").strip()
    if not text or len(text) > 240 or "\\" in text or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "http" or not parsed.hostname or parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    if port is None or port == 0:
        return ""
    return text.rstrip("/")


def _validate_https_origin(raw: str) -> str:
    source = str(raw or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in source):
        return ""
    text = source.strip()
    if not text or len(text) > 240 or any(ch in text for ch in "?#\\") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or port == 0:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    return text.rstrip("/")


def _is_ip_literal(host: str) -> bool:
    return bool(host) and (":" in host or all(part.isdigit() for part in host.split(".")))


def _safe_posix_remote_root(raw: str) -> str:
    source = str(raw or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in source):
        return ""
    text = source.strip()
    if not text or len(text) > 240 or "\\" in text or not text.startswith("/"):
        return ""
    trimmed = text.rstrip("/")
    if not trimmed:
        return ""  # Reject bare "/"
    parts = trimmed.split("/")[1:]
    if not parts or any(part in ("", ".", "..") for part in parts):
        return ""
    normalized = "/" + "/".join(parts)
    if str(PurePosixPath(normalized)) != normalized:
        return ""
    return normalized


def _safe_remote_root(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        return ""
    path = Path(text)
    if not path.is_absolute():
        return ""
    if any(part == ".." for part in path.parts):
        return ""
    try:
        resolved = path.resolve()
    except OSError:
        return ""
    if str(resolved) == str(resolved.anchor) or resolved == resolved.parent:
        return ""
    if any(part == ".." for part in resolved.parts):
        return ""
    return str(resolved)


def live_state() -> dict[str, Any]:
    """只读 mode/配置状态；不访问网络、不返回 Token。"""
    try:
        from . import aup_service
        mode = aup_service.runtime_mode()
        token = aup_service.token_configured()
        deps = aup_service.deps_status()
    except Exception:  # noqa: BLE001
        mode, token, deps = "disabled", False, {"available": False, "error": ""}
    if mode != "live":
        return {
            "mode": mode, "live": False, "enabled": False, "offline_substitute": False,
            "execution_environment": EXECUTION_OFFLINE if False else "", "simulated": mode != "live",
            "hf_base_url": "", "aup_base_url": "", "remote_root": "", "managed_cache_dir": "",
            "metadata_ready": False, "paid_requirements_met": False,
            "token_configured": bool(token), "deps_available": bool(deps.get("available")),
            "deps_error": str(deps.get("error") or ""), "errors": [],
            "real_huggingface_allowed": False, "real_cloud_allowed": False,
        }
    substitute = _flag_on(os.getenv(OFFLINE_SUBSTITUTE_ENV, ""))
    errors: list[str] = []
    if substitute:
        hf = _validate_loopback_origin(os.getenv(HF_SUBSTITUTE_BASE_ENV, ""), HF_SUBSTITUTE_BASE_ENV)
        aup = _validate_loopback_origin(os.getenv(AUP_SUBSTITUTE_BASE_ENV, ""), AUP_SUBSTITUTE_BASE_ENV)
        remote_root = _safe_remote_root(os.getenv(REMOTE_ROOT_ENV, ""))
        if not hf:
            errors.append("离线替代模式需要合法的本地回环地址 UTT_CLOUD_MODEL_HF_LIVE_BASE_URL（仅 http://127.0.0.1:<port>）；"
                          "不会回退到真实 Hugging Face 网络。")
        if not aup:
            errors.append("离线替代模式需要合法的本地回环地址 UTT_CLOUD_MODEL_AUP_LIVE_BASE_URL（仅 http://127.0.0.1:<port>）；"
                          "不会回退到真实 AUP 云端。")
        if not remote_root:
            errors.append("离线替代模式需要绝对路径 UTT_CLOUD_MODEL_LIVE_REMOTE_ROOT（指向模拟云端根目录，用于受管缓存配置）。")
        execution_environment = EXECUTION_OFFLINE
        offline_substitute = True
        simulated = True
    else:
        raw_hf = os.getenv(HF_LIVE_BASE_ENV, "").strip()
        if raw_hf:
            hf = _validate_https_origin(raw_hf)
            if not hf:
                errors.append("环境变量 UTT_MODEL_HUB_BASE 须为合法的 HTTPS 根地址（无凭据、路径或查询参数）。")
        else:
            hf = REAL_HF_BASE_URL
        raw_aup = os.getenv(AUP_LIVE_BASE_ENV, "").strip()
        if raw_aup:
            aup = _validate_https_origin(raw_aup)
            if not aup:
                errors.append("环境变量 UTT_AUP_BASE_URL 须为合法的 HTTPS 根地址（无凭据、路径或查询参数）。")
        else:
            aup = REAL_AUP_BASE_URL
            if not aup:
                errors.append("未配置服务端环境变量 UTT_AUP_BASE_URL（须为受信任的 HTTPS AUP 站点根地址，不内置默认站点）。")
        raw_remote_root = os.getenv(REAL_REMOTE_ROOT_ENV, "")
        if raw_remote_root.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_remote_root):
            remote_root = _safe_posix_remote_root(raw_remote_root)
            if not remote_root:
                errors.append("环境变量 UTT_CLOUD_REMOTE_ROOT 须为合法的 POSIX 绝对路径（以 / 开头、非根目录、禁止 .. / . / 反斜杠或控制字符）。")
        else:
            remote_root = REAL_REMOTE_ROOT
        execution_environment = EXECUTION_LIVE
        offline_substitute = False
        simulated = False
    metadata_ready = bool(hf) and (bool(remote_root) if substitute else True)
    deps_ok = bool(deps.get("available"))
    paid_requirements_met = bool(metadata_ready and aup and remote_root and token and deps_ok)
    managed_cache_dir = ""
    if remote_root:
        try:
            if substitute:
                # Offline substitute runs against a real local mock cloud
                # directory: keep host OS semantics for the local filesystem.
                managed_cache_dir = str(Path(remote_root) / REMOTE_CACHE_DIR_NAME)
            else:
                # Real AUP is Linux: always build the remote cache path with
                # POSIX semantics, even when the website runs on Windows.
                managed_cache_dir = str(PurePosixPath(remote_root) / REMOTE_CACHE_DIR_NAME)
        except Exception:  # noqa: BLE001
            managed_cache_dir = ""
    return {
        "mode": "live", "live": True, "enabled": bool(metadata_ready),
        "offline_substitute": offline_substitute, "execution_environment": execution_environment,
        "simulated": simulated,
        "hf_base_url": hf, "aup_base_url": aup, "remote_root": remote_root,
        "managed_cache_dir": managed_cache_dir,
        "metadata_ready": metadata_ready, "paid_requirements_met": paid_requirements_met,
        "token_configured": bool(token), "deps_available": deps_ok,
        "deps_error": str(deps.get("error") or ""), "errors": errors,
        "real_huggingface_allowed": bool(metadata_ready and not offline_substitute),
        "real_cloud_allowed": bool(paid_requirements_met and not offline_substitute),
    }


def remote_managed_cache_dir() -> str:
    st = live_state()
    return str(st.get("managed_cache_dir") or "")


# ---------------------------------------------------------------------------
# Hugging Face 生产适配器（公开元数据与受管文件下载；不携带 Token）
# ---------------------------------------------------------------------------

class _RedirectBlocked(Exception):
    pass


_METADATA_FILE_KINDS = {
    "config.json": "config",
    "generation_config.json": "generation_config",
    "tokenizer_config.json": "tokenizer_config",
    "tokenizer.json": "tokenizer",
    "model.safetensors.index.json": "safetensors_index",
}


def metadata_file_kind(name: str) -> str:
    return _METADATA_FILE_KINDS.get(str(name or ""), "metadata")


def metadata_file_limit(name: str) -> int:
    return int(HF_METADATA_FILE_LIMITS.get(str(name or ""), MAX_METADATA_FILE_BYTES))


def _declared_content_length(headers: Mapping[str, Any]) -> tuple[int | None, str]:
    raw = headers.get("content-length")
    if raw is None:
        return None, ""
    text = str(raw).strip()
    if not text or not text.isdigit():
        return None, "invalid"
    try:
        return int(text), ""
    except ValueError:
        return None, "invalid"


def _read_limited_stream(stream: Any, limit: int, *, chunk_size: int = 65536) -> tuple[bytes, int]:
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        want = min(chunk_size, limit + 1 - total)
        if want <= 0:
            break
        chunk = stream.read(want)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            break
    return b"".join(chunks), total


def _decompress_limited(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes | None, int, str]:
    """Decompress a bounded wire payload and cap the *decompressed* size."""
    try:
        if encoding in {"gzip", "x-gzip"}:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                out = gz.read(max_bytes + 1)
            if len(out) > max_bytes:
                return None, len(out), ""
            return out, len(out), ""
        if encoding == "deflate":
            dec = zlib.decompressobj()
            out = bytearray()
            remaining = raw
            while remaining and len(out) <= max_bytes:
                chunk = dec.decompress(remaining, max_bytes + 1 - len(out))
                out.extend(chunk)
                remaining = dec.unconsumed_tail
                if len(out) > max_bytes or not remaining:
                    break
            if len(out) <= max_bytes:
                out.extend(dec.flush(max_bytes + 1 - len(out)))
            if len(out) > max_bytes:
                return None, len(out), ""
            if not dec.eof and not remaining:
                return None, len(out), "incomplete"
            return bytes(out), len(out), ""
    except zlib.error as exc:
        return None, 0, f"decode:{type(exc).__name__}"
    except OSError as exc:
        return None, 0, f"decode:{type(exc).__name__}"
    return None, 0, "unsupported"


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed: Callable[[str], bool]) -> None:
        super().__init__()
        self._allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not self._allowed(target):
            raise _RedirectBlocked(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


class LiveHfClient:
    def __init__(self, base_url: str, *, offline_substitute: bool, timeout: float = 20.0) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.offline_substitute = bool(offline_substitute)
        self.timeout = float(timeout)
        parsed = urllib.parse.urlsplit(self.base_url)
        self._origin = (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)

    def _allowed(self, url: str) -> bool:
        if "\\" in str(url or "") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in str(url or "")):
            return False
        try:
            p = urllib.parse.urlsplit(url)
            req_port = p.port
        except ValueError:
            return False
        if p.username is not None or p.password is not None or "@" in p.netloc or p.fragment or req_port == 0:
            return False
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower()
        if not host:
            return False
        if self.offline_substitute:
            port = req_port or (80 if scheme == "http" else 443)
            base_port = self._origin[2] or (443 if self._origin[0] == "https" else 80)
            return (scheme == "http" and self._origin[0] == "http" and host in _LOOPBACK_HOSTS
                    and host == self._origin[1] and port == base_port)
        base_scheme, base_host, raw_base_port = self._origin
        if scheme != "https" or base_scheme != "https" or not base_host:
            return False
        port = req_port or 443
        base_port = raw_base_port or 443
        if base_host in ("huggingface.co", "hf.co") and base_port == 443:
            return (port == 443
                    and (host == "huggingface.co" or host.endswith(".huggingface.co")
                         or host == "hf.co" or host.endswith(".hf.co")))
        return (port == base_port
                and (host == base_host or (not _is_ip_literal(base_host) and host.endswith("." + base_host))))

    def _opener(self):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect(self._allowed))

    def request(self, path: str, *, headers: Mapping[str, str] | None = None,
                max_bytes: int = 2 * 1024 * 1024, timeout: float | None = None) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_NOT_CONFIGURED", "message": "未配置 Hugging Face 数据源地址。"}}
        if not isinstance(path, str) or not path.startswith("/") or ".." in path or "\\" in path:
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "INVALID_PATH", "message": "内部请求路径非法。"}}
        url = self.base_url + path
        if not self._allowed(url):
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_REDIRECT_BLOCKED", "message": "请求地址不在允许的 Hugging Face 域内。"}}
        req_headers = {
            "Accept": "application/json, */*",
            "Accept-Encoding": "identity",
            "User-Agent": _TRAIN_USER_AGENT + (" (offline-substitute)" if self.offline_substitute else ""),
            "X-UTT-Client": "cloud-model-manager",
        }
        req_headers.update(dict(headers or {}))
        request = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with self._opener().open(request, timeout=float(timeout or self.timeout)) as resp:
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                final_url = resp.geturl()
                if not self._allowed(final_url):
                    return {"ok": False, "status": 0, "headers": resp_headers, "body": b"",
                            "error": {"code": "HF_REDIRECT_BLOCKED", "message": "响应最终地址不在允许域内。"}}
                declared_length, length_error = _declared_content_length(resp_headers)
                content_encoding = str(resp_headers.get("content-encoding") or "").strip().lower()
                transfer_encoding = str(resp_headers.get("transfer-encoding") or "").strip().lower()
                chunked = "chunked" in transfer_encoding
                if length_error:
                    return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                            "error": {"code": "HF_CONTENT_LENGTH_INVALID",
                                      "message": "Hugging Face 响应的 Content-Length 非法。"}}
                compressed = content_encoding not in {"", "identity"}
                if declared_length is not None and not chunked:
                    header_cap = max_bytes + (HF_COMPRESSED_WIRE_OVERHEAD_BYTES if compressed else 0)
                    if declared_length > header_cap:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "RESPONSE_TOO_LARGE",
                                          "message": "Hugging Face 响应超过元数据大小上限。",
                                          "limit_bytes": max_bytes,
                                          "observed_bytes": declared_length,
                                          "decoded": False}}
                if not compressed:
                    raw, wire_bytes = _read_limited_stream(resp, max_bytes)
                    if wire_bytes > max_bytes:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "RESPONSE_TOO_LARGE",
                                          "message": "Hugging Face 响应超过元数据大小上限。",
                                          "limit_bytes": max_bytes,
                                          "observed_bytes": wire_bytes,
                                          "decoded": False}}
                    if declared_length is not None and not chunked and wire_bytes != declared_length:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "HF_CONTENT_LENGTH_MISMATCH",
                                          "message": (f"Hugging Face 响应 Content-Length={declared_length} "
                                                      f"与实际接收 {wire_bytes} 字节不一致，拒绝使用。"),
                                          "declared_bytes": declared_length,
                                          "observed_bytes": wire_bytes}}
                    body = raw
                    decoded_bytes = wire_bytes
                else:
                    if content_encoding not in {"gzip", "x-gzip", "deflate"}:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "HF_ENCODING_UNSUPPORTED",
                                          "message": f"不支持的 Hugging Face 响应压缩编码：{content_encoding}。"}}
                    wire_cap = max_bytes + HF_COMPRESSED_WIRE_OVERHEAD_BYTES
                    raw, wire_bytes = _read_limited_stream(resp, wire_cap)
                    if wire_bytes > wire_cap:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "RESPONSE_TOO_LARGE",
                                          "message": "Hugging Face 压缩响应超过元数据大小上限。",
                                          "limit_bytes": max_bytes,
                                          "observed_bytes": wire_bytes,
                                          "decoded": False}}
                    if declared_length is not None and not chunked and wire_bytes != declared_length:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "HF_CONTENT_LENGTH_MISMATCH",
                                          "message": (f"Hugging Face 响应 Content-Length={declared_length} "
                                                      f"与实际接收 {wire_bytes} 字节不一致，拒绝使用。"),
                                          "declared_bytes": declared_length,
                                          "observed_bytes": wire_bytes}}
                    decoded, decoded_bytes, dec_error = _decompress_limited(raw, content_encoding, max_bytes)
                    if dec_error:
                        code = ("HF_ENCODING_UNSUPPORTED" if dec_error == "unsupported"
                                else "HF_RESPONSE_DECODE_FAILED")
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": code,
                                          "message": (f"Hugging Face 响应解压失败（{content_encoding}/{dec_error}），拒绝使用。")}}
                    if decoded is None:
                        return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                                "error": {"code": "RESPONSE_TOO_LARGE",
                                          "message": "Hugging Face 压缩响应解压后超过元数据大小上限。",
                                          "limit_bytes": max_bytes,
                                          "observed_bytes": decoded_bytes,
                                          "decoded": True}}
                    body = decoded
            if status in (200, 206):
                return {"ok": True, "status": status, "headers": resp_headers, "body": body, "error": {},
                        "wire_bytes": wire_bytes, "decoded_bytes": decoded_bytes}
            return {"ok": False, "status": status, "headers": resp_headers, "body": b"",
                    "error": _hf_error_from_body(body, status)}
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw = exc.read(65536)
            except Exception:  # noqa: BLE001
                raw = b""
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "status": status, "headers": {}, "body": raw,
                    "error": _hf_error_from_body(raw, status)}
        except _RedirectBlocked:
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_REDIRECT_BLOCKED", "message": "Hugging Face 请求被重定向到不允许的地址，已拒绝跟随。"}}
        except urllib.error.URLError as exc:
            if isinstance(getattr(exc, "reason", None), _RedirectBlocked):
                return {"ok": False, "status": 0, "headers": {}, "body": b"",
                        "error": {"code": "HF_REDIRECT_BLOCKED", "message": "Hugging Face 请求被重定向到不允许的地址，已拒绝跟随。"}}
            reason = getattr(exc, "reason", None)
            if isinstance(reason, http.client.IncompleteRead):
                return {"ok": False, "status": 0, "headers": {}, "body": b"",
                        "error": {"code": "HF_RESPONSE_INCOMPLETE", "message": "Hugging Face 响应传输中断（内容不完整）。"}}
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_UNAVAILABLE", "message": f"无法连接 Hugging Face 元数据服务（{type(exc).__name__}）。"}}
        except http.client.IncompleteRead:
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_RESPONSE_INCOMPLETE", "message": "Hugging Face 响应传输中断（内容不完整）。"}}
        except TimeoutError:
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_UNAVAILABLE", "message": "Hugging Face 元数据请求超时。"}}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": 0, "headers": {}, "body": b"",
                    "error": {"code": "HF_UNAVAILABLE", "message": f"Hugging Face 请求失败（{type(exc).__name__}）。"}}


def _hf_error_from_body(raw: bytes, status: int) -> dict[str, str]:
    body = {}
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        if isinstance(parsed, dict):
            body = parsed
    except Exception:  # noqa: BLE001
        body = {}
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    text = ""
    if err.get("message"):
        text = str(err.get("message"))
    elif isinstance(body.get("error"), str):
        text = str(body.get("error"))
    text = text or f"Hugging Face 返回 HTTP {status}"
    lower = text.lower()
    if status == 401 or status == 403:
        if "private" in lower or "private" in str(body).lower():
            return {"code": "PRIVATE_UNSUPPORTED", "message": "该模型为私有（private）模型；当前仅支持公开模型，暂不支持。"}
        return {"code": "GATED_UNSUPPORTED", "message": "该模型为受限（gated）或需要认证的模型；当前仅支持公开模型，暂不支持。"}
    if status == 404:
        return {"code": str(err.get("code") or "HF_NOT_FOUND"), "message": _safe_text(text, 300)}
    if status == 429 or 500 <= status <= 599:
        return {"code": "HF_UNAVAILABLE", "message": f"Hugging Face 服务暂时不可用（HTTP {status}）。"}
    return {"code": str(err.get("code") or "HF_METADATA_ERROR"), "message": _safe_text(text, 300)}


def _raise_hf_meta_error(resp: Mapping[str, Any]) -> None:
    err = resp.get("error") if isinstance(resp.get("error"), Mapping) else {}
    code = str(err.get("code") or "HF_METADATA_ERROR")
    message = _safe_text(err.get("message") or "Hugging Face 元数据请求失败。", 400)
    if code == "HF_REDIRECT_BLOCKED":
        raise _cm_error(message or "请求被重定向到不允许的地址，已拒绝跟随。", code="HF_REDIRECT_BLOCKED", status=502)
    if code in {"PRIVATE_UNSUPPORTED", "PRIVATE_UNSUPPORTED_RAW"}:
        raise _cm_error(message or "该模型为私有（private）模型；当前仅支持公开模型，暂不支持。",
                        code="PRIVATE_UNSUPPORTED", status=400)
    if code in {"GATED_UNSUPPORTED", "GATED_OR_PRIVATE", "GATED_OR_PRIVATE_RAW"}:
        raise _cm_error(message or "该模型为受限（gated）模型；当前仅支持公开模型，暂不支持。",
                        code="GATED_UNSUPPORTED", status=400)
    if code in {"HF_UNAVAILABLE", "HF_NOT_CONFIGURED"} or int(resp.get("status") or 0) == 0:
        raise _cm_error(message or "无法连接 Hugging Face 元数据服务。", code="HF_UNAVAILABLE", status=503)
    if code in {"RESPONSE_TOO_LARGE", "METADATA_TOO_LARGE"}:
        raise _cm_error(message or "Hugging Face 元数据响应超过大小上限。", code="HF_METADATA_ERROR", status=502)
    raise _cm_error(message, code="HF_METADATA_ERROR", status=502)


def _refresh_meta_error(resp: Mapping[str, Any], *, file_name: str = "", file_kind: str = "",
                        limit_bytes: int | None = None) -> None:
    """对元数据请求失败的统一映射（区分 gated/private/网络/大小/长度/压缩）。"""
    err = resp.get("error") if isinstance(resp.get("error"), Mapping) else {}
    code = str(err.get("code") or "HF_METADATA_ERROR")
    status = int(resp.get("status") or 0)
    message = _safe_text(err.get("message") or "Hugging Face 元数据请求失败。", 400)
    label = f"元数据文件 {file_name}（{file_kind or metadata_file_kind(file_name)}）" if file_name else "元数据响应"
    if code == "HF_REDIRECT_BLOCKED":
        raise _cm_error(message, code="HF_REDIRECT_BLOCKED", status=502)
    if code == "HF_UNAVAILABLE" or status == 0:
        raise _cm_error(message or "无法连接 Hugging Face 元数据服务。", code="HF_UNAVAILABLE", status=503)
    if code in {"RESPONSE_TOO_LARGE", "METADATA_TOO_LARGE"}:
        observed = err.get("observed_bytes")
        limit = err.get("limit_bytes", limit_bytes if limit_bytes is not None else MAX_METADATA_FILE_BYTES)
        detail = f"{label}超过大小上限：已读取/实际 {observed if observed is not None else '未知'} 字节，限制 {limit} 字节，拒绝继续。"
        raise _cm_error(detail, code="HF_METADATA_FILE_TOO_LARGE", status=502,
                        extra={"file": file_name, "file_type": file_kind or metadata_file_kind(file_name),
                               "observed_bytes": observed, "limit_bytes": limit})
    if code == "HF_CONTENT_LENGTH_MISMATCH":
        raise _cm_error(f"{label} Content-Length 与实际内容不一致：{message}", code="HF_METADATA_LENGTH_MISMATCH",
                        status=502, extra={"file": file_name, "file_type": file_kind or metadata_file_kind(file_name)})
    if code == "HF_CONTENT_LENGTH_INVALID":
        raise _cm_error(f"{label} 的 Content-Length 非法。", code="HF_METADATA_LENGTH_MISMATCH",
                        status=502, extra={"file": file_name, "file_type": file_kind or metadata_file_kind(file_name)})
    if code == "HF_RESPONSE_DECODE_FAILED":
        raise _cm_error(f"{label} 解压失败：{message}", code="HF_METADATA_DECODE_FAILED", status=502,
                        extra={"file": file_name, "file_type": file_kind or metadata_file_kind(file_name)})
    if code == "HF_ENCODING_UNSUPPORTED":
        raise _cm_error(f"{label} 使用了不支持的压缩编码：{message}", code="HF_METADATA_ENCODING_UNSUPPORTED",
                        status=502, extra={"file": file_name, "file_type": file_kind or metadata_file_kind(file_name)})
    if code == "HF_RESPONSE_INCOMPLETE":
        raise _cm_error(f"{label} 传输中断（内容不完整）。", code="HF_UNAVAILABLE", status=503)
    if code == "PRIVATE_UNSUPPORTED":
        raise _cm_error(message, code="PRIVATE_UNSUPPORTED", status=400)
    if code == "GATED_UNSUPPORTED" or status in (401, 403):
        raise _cm_error(message, code="GATED_UNSUPPORTED", status=400)
    raise _cm_error(message, code="HF_METADATA_ERROR", status=502)


def _truthy_meta(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in {"", "false", "0", "none", "no", "null"}
    return bool(value)


def _extract_size_sha(item: Mapping[str, Any]) -> tuple[int | None, str | None]:
    size = item.get("size")
    size = int(size) if type(size) is int and size >= 0 else None
    lfs = item.get("lfs") if isinstance(item.get("lfs"), Mapping) else {}
    if size is None and type(lfs.get("size")) is int and int(lfs["size"]) >= 0:
        size = int(lfs["size"])
    sha: str | None = None
    for candidate in (item.get("sha256"), lfs.get("sha256"), lfs.get("oid")):
        text = str(candidate or "").strip().lower()
        if _SHA256_RE.match(text):
            sha = text
            break
    return size, sha


def _valid_revision_ref(ref: str) -> bool:
    if _REVISION_RE.match(ref):
        return True
    if not ref or len(ref) > 160 or any(ord(ch) < 32 or ord(ch) == 127 for ch in ref):
        return False
    if ref.startswith(("/", ".")) or ref.endswith(("/", ".")) or ".." in ref or "//" in ref:
        return False
    if "\\" in ref or "@" in ref or "~" in ref or "^" in ref or ":" in ref or "?" in ref or "*" in ref:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._/-]+", ref))


def _parse_next_tree_path(link_header: str, *, repo: str, base_client: LiveHfClient) -> str | None:
    if not link_header:
        return None
    for part in str(link_header).split(","):
        if 'rel="next"' not in part and "rel=next" not in part:
            continue
        m = re.search(r"<([^>]+)>", part)
        if not m:
            continue
        url = urllib.parse.urljoin(base_client.base_url + "/", m.group(1))
        if not base_client._allowed(url):  # noqa: SLF001
            raise _cm_error("Hugging Face 文件树分页地址不在允许域内，拒绝继续。", code="HF_REDIRECT_BLOCKED", status=502)
        parsed = urllib.parse.urlsplit(url)
        expected_prefix = f"/api/models/{urllib.parse.quote(repo, safe='/')}/tree/"
        if not parsed.path.startswith(expected_prefix):
            raise _cm_error("Hugging Face 文件树分页路径异常，拒绝继续。", code="HF_METADATA_ERROR", status=502)
        return parsed.path + (("?" + parsed.query) if parsed.query else "")
    return None


def _fetch_tree_entries(client: LiveHfClient, repo: str, sha: str) -> tuple[list[dict[str, Any]], bool]:
    path = (f"/api/models/{urllib.parse.quote(repo, safe='/')}/tree/"
            f"{urllib.parse.quote(sha, safe='')}?recursive=true&expand=true")
    entries: list[dict[str, Any]] = []
    tree_available = True
    for page in range(_MAX_TREE_PAGES):
        resp = client.request(path, max_bytes=8 * 1024 * 1024, timeout=30.0)
        if not resp.get("ok"):
            if int(resp.get("status") or 0) == 404 and page == 0:
                tree_available = False
                break
            _refresh_meta_error(resp)
        try:
            doc = json.loads(resp["body"].decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise _cm_error("Hugging Face 文件树响应不是合法 JSON。", code="HF_METADATA_ERROR", status=502) from exc
        items = doc if isinstance(doc, list) else (doc.get("items") if isinstance(doc, dict) else None)
        if not isinstance(items, list):
            raise _cm_error("Hugging Face 文件树响应格式无效。", code="HF_METADATA_ERROR", status=502)
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("type") or "file").lower() != "file":
                continue
            rel = str(item.get("path") or "").strip()
            if not _safe_rel(rel):
                continue
            size, file_sha = _extract_size_sha(item)
            entries.append({"path": rel, "size": size, "sha256": file_sha})
        next_path = _parse_next_tree_path(resp.get("headers", {}).get("link", ""), repo=repo, base_client=client)
        if not next_path:
            break
        path = next_path
    else:
        raise _cm_error("Hugging Face 文件树分页超过安全上限，拒绝继续。", code="HF_METADATA_ERROR", status=502)
    return entries, tree_available


def _safe_rel(value: str) -> bool:
    if not value or len(value) > 500 or value.startswith(("/", "\\")) or "\\" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    parts = value.split("/")
    return not any(part in {"", ".", ".."} for part in parts)


def fetch_repository_metadata_live(repository_id: str, requested_revision: str) -> dict[str, Any]:
    state = live_state()
    if not state.get("live") or not state.get("metadata_ready") or not state.get("hf_base_url"):
        raise _cm_error("live 模式 Hugging Face 元数据适配器未就绪：" + "；".join(state.get("errors") or []),
                        code="HF_UNAVAILABLE", status=503)
    try:
        from utt import cloud_model_spec as cm_spec
        ok_repo, repo = cm_spec.validate_repo_id(repository_id)
    except Exception:  # noqa: BLE001
        ok_repo, repo = False, ""
    if not ok_repo:
        raise _cm_error("模型仓库 ID 非法（须为公开的 owner/name）。", code="INVALID_MODEL_INPUT", status=400)
    ref = str(requested_revision or "main").strip()
    try:
        from utt import cloud_model_spec as cm_spec  # noqa: F401
        ok_ref, ref_norm, ref_err = cm_spec.validate_revision_input(ref)
    except Exception:  # noqa: BLE001
        ok_ref, ref_norm, ref_err = _valid_revision_ref(ref), ref, "revision 输入非法。"
    if not ok_ref:
        raise _cm_error(ref_err or "revision 输入非法。", code="INVALID_MODEL_INPUT", status=400)
    ref = ref_norm or ref
    client = LiveHfClient(state["hf_base_url"], offline_substitute=bool(state["offline_substitute"]))
    meta_path = (f"/api/models/{urllib.parse.quote(repo, safe='/')}/revision/"
                 f"{urllib.parse.quote(ref, safe='/')}")
    resp = client.request(meta_path, max_bytes=4 * 1024 * 1024, timeout=25.0)
    if not resp.get("ok"):
        status = int(resp.get("status") or 0)
        if status == 404:
            # 区分模型不存在与 revision 不存在：额外只读查询仓库根
            root_resp = client.request(f"/api/models/{urllib.parse.quote(repo, safe='/')}",
                                       max_bytes=1024 * 1024, timeout=20.0)
            if root_resp.get("ok") or int(root_resp.get("status") or 0) == 200:
                raise _cm_error("revision 不存在或无法解析为固定 commit（不会静默改用 main 分支）。",
                                code="REVISION_NOT_FOUND", status=400)
            if int(root_resp.get("status") or 0) in (401, 403):
                _refresh_meta_error(root_resp)
            if int(root_resp.get("status") or 0) == 404:
                raise _cm_error("Hugging Face 中找不到该公开模型仓库。", code="MODEL_NOT_FOUND", status=404)
            if int(root_resp.get("status") or 0) == 0 or int(root_resp.get("status") or 0) >= 500:
                _refresh_meta_error(root_resp)
            raise _cm_error("无法确认模型或 revision 是否存在（Hugging Face 返回异常响应）。",
                            code="HF_METADATA_ERROR", status=502)
        _refresh_meta_error(resp)
    try:
        meta = json.loads(resp["body"].decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise _cm_error("Hugging Face 元数据响应不是合法 JSON。", code="HF_METADATA_INVALID", status=502) from exc
    if not isinstance(meta, dict) or meta.get("ok") is False:
        if isinstance(meta, dict):
            err = meta.get("error") if isinstance(meta.get("error"), Mapping) else {}
            code = str(err.get("code") or "")
            if code in {"MODEL_NOT_FOUND"}:
                raise _cm_error("Hugging Face 中找不到该公开模型仓库。", code="MODEL_NOT_FOUND", status=404)
            if code in {"REVISION_NOT_FOUND"}:
                raise _cm_error("revision 不存在或无法解析为固定 commit（不会静默改用 main 分支）。",
                                code="REVISION_NOT_FOUND", status=400)
        raise _cm_error("Hugging Face 元数据响应格式无效。", code="HF_METADATA_INVALID", status=502)
    sha = str(meta.get("sha") or "").strip().lower()
    if not _REVISION_RE.match(sha):
        raise _cm_error("无法解析到固定 commit revision（拒绝用可变化的分支名替代）。",
                        code="REVISION_UNRESOLVED", status=502)
    if _truthy_meta(meta.get("gated")):
        raise _cm_error("该模型为受限（gated）模型，需要认证授权；当前仅支持公开模型，暂不支持。",
                        code="GATED_UNSUPPORTED", status=400)
    if _truthy_meta(meta.get("private")):
        raise _cm_error("该模型为私有（private）模型；当前仅支持公开模型，暂不支持。",
                        code="PRIVATE_UNSUPPORTED", status=400)
    if meta.get("disabled") is True:
        raise _cm_error("该模型仓库在 Hugging Face 上已被禁用，拒绝继续。", code="MODEL_DISABLED", status=400)

    siblings_raw = meta.get("siblings") if isinstance(meta.get("siblings"), list) else []
    siblings: list[dict[str, Any]] = []
    by_path: dict[str, dict[str, Any]] = {}
    for item in siblings_raw:
        if not isinstance(item, Mapping):
            continue
        rel = str(item.get("path") or item.get("rfilename") or "").strip()
        if not _safe_rel(rel):
            continue
        size, file_sha = _extract_size_sha(item)
        entry = {"path": rel, "size": size, "sha256": file_sha}
        if rel not in by_path:
            siblings.append(entry)
            by_path[rel] = entry
    need_tree = (not siblings) or any(
        e["size"] is None or (e["path"].lower().endswith(".safetensors") and not e["sha256"])
        for e in siblings)
    tree_enriched = False
    if need_tree:
        tree_entries, tree_available = _fetch_tree_entries(client, repo, sha)
        if tree_entries or tree_available:
            tree_enriched = True
            tree_by_path = {e["path"]: e for e in tree_entries}
            for entry in siblings:
                te = tree_by_path.get(entry["path"])
                if te is None:
                    continue
                if entry["size"] is None and te["size"] is not None:
                    entry["size"] = te["size"]
                if not entry["sha256"] and te["sha256"]:
                    entry["sha256"] = te["sha256"]
            for te in tree_entries:
                if te["path"] not in by_path:
                    entry = {"path": te["path"], "size": te["size"], "sha256": te["sha256"]}
                    siblings.append(entry)
                    by_path[te["path"]] = entry

    if len(siblings) > HF_METADATA_MAX_FILES:
        raise _cm_error(
            f"Hugging Face 仓库文件数 {len(siblings)} 超过上限 {HF_METADATA_MAX_FILES}，拒绝继续。",
            code="HF_METADATA_TOO_MANY_FILES", status=502,
            extra={"file_count": len(siblings), "limit_files": HF_METADATA_MAX_FILES})
    planned_metadata_bytes = 0
    for _name in _HF_ALLOWED_RAW_FILES:
        _entry = by_path.get(_name)
        if _entry is None or _entry.get("size") is None:
            continue
        _size = int(_entry["size"])
        _limit = metadata_file_limit(_name)
        _kind = metadata_file_kind(_name)
        if _size < 0 or _size > _limit:
            raise _cm_error(
                f"Hugging Face 元数据文件 {_name}（{_kind}）声明大小 {_size} 字节超过限制 {_limit} 字节，拒绝继续。",
                code="HF_METADATA_FILE_TOO_LARGE", status=502,
                extra={"file": _name, "file_type": _kind, "observed_bytes": _size, "limit_bytes": _limit})
        planned_metadata_bytes += _size
    if planned_metadata_bytes > HF_METADATA_TOTAL_BYTES_LIMIT:
        raise _cm_error(
            f"Hugging Face 累计元数据声明大小 {planned_metadata_bytes} 字节超过总上限 "
            f"{HF_METADATA_TOTAL_BYTES_LIMIT} 字节，拒绝继续。",
            code="HF_METADATA_TOTAL_TOO_LARGE", status=502,
            extra={"total_bytes": planned_metadata_bytes, "limit_bytes": HF_METADATA_TOTAL_BYTES_LIMIT})

    raw_files: dict[str, bytes] = {}
    total_metadata_bytes = 0
    for name in _HF_ALLOWED_RAW_FILES:
        entry = by_path.get(name)
        if entry is None:
            continue
        file_kind = metadata_file_kind(name)
        file_limit = metadata_file_limit(name)
        file_path = (f"/{urllib.parse.quote(repo, safe='/')}/resolve/{urllib.parse.quote(sha, safe='')}/"
                     f"{urllib.parse.quote(name, safe='/')}")
        file_resp = client.request(file_path, max_bytes=file_limit, timeout=25.0)
        if not file_resp.get("ok"):
            if int(file_resp.get("status") or 0) == 404:
                raise _cm_error(f"Hugging Face 缺少元数据文件 {name}。", code="METADATA_FILE_MISSING", status=502)
            _refresh_meta_error(file_resp, file_name=name, file_kind=file_kind, limit_bytes=file_limit)
        raw = file_resp["body"]
        if len(raw) > file_limit:
            raise _cm_error(
                f"Hugging Face 元数据文件 {name}（{file_kind}）实际 {len(raw)} 字节超过限制 {file_limit} 字节，拒绝继续。",
                code="HF_METADATA_FILE_TOO_LARGE", status=502,
                extra={"file": name, "file_type": file_kind, "observed_bytes": len(raw), "limit_bytes": file_limit})
        if entry.get("size") is not None and len(raw) != int(entry["size"]):
            raise _cm_error(
                f"元数据文件 {name} 大小与清单不一致：声明 {entry.get('size')} 字节，实际 {len(raw)} 字节，拒绝使用。",
                code="METADATA_INTEGRITY_FAILED", status=502,
                extra={"file": name, "expected_bytes": int(entry["size"]), "observed_bytes": len(raw)})
        actual_sha = hashlib.sha256(raw).hexdigest()
        if entry.get("sha256") and entry["sha256"] != actual_sha:
            raise _cm_error(
                f"元数据文件 {name} 哈希与清单不一致，拒绝使用。",
                code="METADATA_INTEGRITY_FAILED", status=502,
                extra={"file": name, "expected_sha256": entry.get("sha256"), "observed_sha256": actual_sha})
        next_total = total_metadata_bytes + len(raw)
        if next_total > HF_METADATA_TOTAL_BYTES_LIMIT:
            raise _cm_error(
                f"累计元数据大小超过总上限：读取 {name} 后累计 {next_total} 字节，限制 "
                f"{HF_METADATA_TOTAL_BYTES_LIMIT} 字节，拒绝继续。",
                code="HF_METADATA_TOTAL_TOO_LARGE", status=502,
                extra={"file": name, "total_bytes": next_total,
                       "limit_bytes": HF_METADATA_TOTAL_BYTES_LIMIT})
        total_metadata_bytes = next_total
        entry["size"] = len(raw)
        entry["sha256"] = actual_sha
        raw_files[name] = raw

    expected_shards: list[str] = []
    index_entry = by_path.get("model.safetensors.index.json")
    if index_entry is not None and "model.safetensors.index.json" in raw_files:
        try:
            index_doc = json.loads(raw_files["model.safetensors.index.json"].decode("utf-8"))
            weight_map = index_doc.get("weight_map") if isinstance(index_doc, dict) else None
            if isinstance(weight_map, dict):
                expected_shards = sorted({str(v) for v in weight_map.values() if _safe_rel(str(v))})
        except Exception:  # noqa: BLE001
            expected_shards = []
    if not expected_shards:
        expected_shards = sorted(p for p in by_path if p.lower().endswith(".safetensors"))
    for shard in expected_shards:
        entry = by_path.get(shard)
        if entry is None:
            continue
        if entry.get("size") is None or not entry.get("sha256"):
            raise _cm_error(
                f"Hugging Face API 未提供权重文件 {shard} 的固定大小或 SHA-256/LFS 校验值；"
                "无法验证下载完整性，拒绝继续。", code="WEIGHT_HASH_UNAVAILABLE", status=502)
    headers: dict[str, bytes] = {}
    for shard in expected_shards:
        if shard not in by_path:
            continue
        header_path = (f"/{urllib.parse.quote(repo, safe='/')}/resolve/{urllib.parse.quote(sha, safe='')}/"
                       f"{urllib.parse.quote(shard, safe='/')}")
        hr = client.request(header_path, headers={"Range": f"bytes=0-{MAX_HEADER_RANGE_BYTES - 1}"},
                            max_bytes=MAX_HEADER_RANGE_BYTES + 65536, timeout=30.0)
        if hr.get("ok"):
            headers[shard] = hr["body"]
            continue
        status = int(hr.get("status") or 0)
        if status == 404:
            raise _cm_error(f"无法读取权重文件 {shard} 的 Safetensors 头部（文件不存在）。",
                            code="WEIGHT_HEADER_UNAVAILABLE", status=502)
        if status in (401, 403):
            _refresh_meta_error(hr)
        if status == 0 or status == 429 or status >= 500:
            _refresh_meta_error(hr)
        raise _cm_error(f"无法读取权重文件 {shard} 的 Safetensors 头部（HTTP {status}）。",
                        code="WEIGHT_HEADER_UNAVAILABLE", status=502)

    canonical_id = str(meta.get("id") or repo).strip()
    try:
        from utt import cloud_model_spec as cm_spec2
        if cm_spec2.validate_repo_id(canonical_id)[0]:
            repo = canonical_id
    except Exception:  # noqa: BLE001
        pass
    clean_siblings = [{"path": e["path"], "size": e["size"], "sha256": e["sha256"]} for e in siblings]
    manifest = {
        "provider": "huggingface", "repository_id": repo,
        "requested_revision": ref, "resolved_revision": sha,
        "files": clean_siblings, "raw_files": raw_files, "safetensors_headers": headers,
        "gated": False, "private": False, "metadata_source": METADATA_SOURCE_LIVE,
        "execution_environment": state["execution_environment"],
        "offline_substitute": bool(state["offline_substitute"]),
    }
    if _REVISION_RE.match(ref):
        resolved_from = "commit"
    elif ref == "main":
        resolved_from = "default_branch"
    else:
        resolved_from = "branch_or_tag"
    return {
        "ok": True, "manifest": manifest, "repository_id": repo,
        "resolved_revision": sha, "requested_revision": ref,
        "resolved_from": resolved_from,
        "metadata_source": METADATA_SOURCE_LIVE,
        "simulated": bool(state["offline_substitute"]),
        "execution_environment": state["execution_environment"],
        "offline_substitute": bool(state["offline_substitute"]),
        "files_count": len(clean_siblings),
        "tree_enriched": tree_enriched,
    }


# ---------------------------------------------------------------------------
# AUP 生产适配器（复用 vendored aup_auto 的所有权校验启停与受控 Jupyter 会话）
# ---------------------------------------------------------------------------

def _aup_jobs_dir() -> Path:
    path = cloud_accounts.root() / "cloud_models" / "aup_jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _envelope_error(resp: Mapping[str, Any] | None) -> dict[str, Any]:
    err = resp.get("error") if isinstance(resp, Mapping) and isinstance(resp.get("error"), Mapping) else {}
    details = err.get("details") if isinstance(err.get("details"), Mapping) else {}
    return {
        "code": str(err.get("code") or "AUP_ERROR"),
        "message": _safe_text(err.get("message") or "AUP 请求失败。", 400),
        "details": _safe_text(json.dumps(details, ensure_ascii=False, default=str), 500),
        "retryable": bool(err.get("retryable")),
    }


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _make_aup_client(model_name: str, model_revision: str, dtype: str, runtime_minutes: int,
                     gpu_selection: str = "r9700"):
    from . import aup_service
    mods = aup_service._aup()  # noqa: SLF001
    cfg = aup_service.build_model_management_config(
        model_name=model_name, model_revision=model_revision, dtype=dtype,
        runtime_minutes=runtime_minutes, gpu_selection=gpu_selection,
        jobs_dir=str(_aup_jobs_dir()))
    client = mods["pipeline"].AupCloudClient(cfg)
    return client, cfg


def _profile_from_state(state: Mapping[str, Any], checked_at: str) -> dict[str, Any]:
    offline = bool(state.get("offline_substitute"))
    exec_env = str(state.get("execution_environment") or (EXECUTION_OFFLINE if offline else EXECUTION_LIVE))
    return {
        "gpu_selection": "r9700",
        "name": "AMD Radeon AI PRO R9700（AUP 资源参考规格）",
        "gpu_name": "AMD Radeon AI PRO R9700",
        "count": 1,
        "vram_bytes": 32 * 1024 ** 3,
        "available_vram_bytes": 32 * 1024 ** 3,
        "torch_version": "2.9.1+rocm",
        "pytorch_version": "2.9.1+rocm",
        "rocm_version": "historical-rocm",
        "transformers_version": "4.51.3",
        "source": "aup_live_offline_substitute_reference" if offline else "aup_live_reference_environment",
        "reference_only": True,
        "simulated": offline,
        "execution_environment": exec_env,
        "observed_at": checked_at,
        "note": ("GPU 规格与依赖版本来自历史参考配置（AUP Hub 只读接口不返回这些字段），"
                 "仅用于只读兼容性估算；真实运行环境以受控实例验证结果为准。"),
    }


def _diag_text(value: Any, limit: int = 300) -> str:
    text = _safe_text(value, limit)
    # Never retain full URLs with query strings/signatures, user-info, cookies,
    # authorization headers, or Jupyter /user/<name>/ paths; diagnostics are
    # stored in operation records.
    text = re.sub(r"(?i)(set-cookie|cookie|authorization)\s*[:=]\s*[^\r\n]+",
                  lambda m: f"{m.group(1)}: <redacted>", text)
    text = re.sub(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+", r"\1 <redacted>", text)
    text = re.sub(r"https?://[^\s'\"<>]+", "<url-redacted>", text)
    text = re.sub(r"/user/[^/\s'\"<>]+/", "/user/***/", text)
    text = re.sub(r"(?i)\b[a-z]:\\[^\s'\"<>]+", "<redacted-path>", text)
    text = re.sub(r"\\\\[^\s'\"<>]+", "<redacted-path>", text)
    text = re.sub(r"(?<![A-Za-z0-9_])/(?:home|Users)/[^/\s'\"<>]+/[^\s'\"<>]*", "<redacted-path>", text)
    return text[:limit]


def _diag_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip().split("?", 1)[0].split("#", 1)[0]
    text = _diag_text(text, 400)
    if re.match(r"^[A-Za-z]:", text) or "\\" in value:
        return "<redacted-path>"
    parts = text.split("/")
    if ".." in parts:
        return "<redacted-path>"
    if text.startswith("/") and not text.startswith("/user/***/"):
        return "<redacted-path>"
    return text


def _diag_probe_summary(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {"found": False}
    writable = value.get("writable_field")
    out: dict[str, Any] = {
        "found": bool(value.get("found", True)),
        "type": str(value.get("type") or ""),
        "writable_state": "",
        "declared_writable": None,
    }
    if isinstance(writable, Mapping):
        out["writable_state"] = str(writable.get("state") or "")
        declared = writable.get("declared_writable")
        out["declared_writable"] = declared if isinstance(declared, bool) else None
    elif "declared_writable" in value:
        declared = value.get("declared_writable")
        out["declared_writable"] = declared if isinstance(declared, bool) else None
    return out


def _diag_root_resolution(details: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "configured_root" in details:
        out["configured_root"] = _diag_path(details.get("configured_root"))
    if "contents_root" in details:
        out["contents_root"] = _diag_probe_summary(details.get("contents_root"))
    if "home_jovyan" in details:
        out["home_jovyan"] = _diag_probe_summary(details.get("home_jovyan"))
    if "reason" in details:
        out["reason"] = _diag_text(details.get("reason"), 120)
    if "checked_home" in details:
        out["checked_home"] = _diag_path(details.get("checked_home"))
    return out


def _diag_from_exception(exc: BaseException, *, stage: str, substep: str = "",
                         remaining_seconds: float | None = None) -> dict[str, Any]:
    def _safe_attr(name: str, default: Any = None) -> Any:
        try:
            return getattr(exc, name, default)
        except Exception:  # noqa: BLE001
            return default

    try:
        details = _safe_attr("details", None)
    except Exception:  # noqa: BLE001
        details = None
    details = details if isinstance(details, Mapping) else {}
    status_raw = details.get("status")
    status = int(status_raw) if isinstance(status_raw, int) and not isinstance(status_raw, bool) else None
    error_code = str(_safe_attr("code", "") or "")
    exception_type = type(exc).__name__
    method = str(details.get("method") or "")
    request_path = _diag_path(details.get("request_path") or "")
    relative_path = _diag_path(details.get("path") or "")
    target = _diag_path(details.get("target_workdir") or "")
    sent_raw = details.get("request_sent")
    request_sent = sent_raw if isinstance(sent_raw, bool) else bool(method or status is not None or request_path)
    retry_raw = details.get("retryable")
    if isinstance(retry_raw, bool):
        retryable = retry_raw
    else:
        retryable = bool(status in {408, 425, 429, 500, 502, 503, 504}
                         or exception_type in {"NetworkError", "NetworkTimeoutError"}
                         or error_code in {"NETWORK_ERROR", "NETWORK_TIMEOUT", "TIMEOUT"})
    raw_message = _safe_attr("message", None)
    if not raw_message:
        try:
            raw_message = str(exc)
        except Exception:  # noqa: BLE001
            raw_message = exception_type
    result: dict[str, Any] = {
        "failed_stage": stage,
        "failed_substep": substep or stage,
        "error_code": error_code,
        "exception_type": exception_type,
        "message": _diag_text(raw_message, 300),
        "http_method": method.upper()[:16],
        "http_status": status,
        "relative_path": relative_path,
        "request_path": request_path,
        "target_workdir": target,
        "operation": str(details.get("operation") or "")[:80],
        "permission_category": str(details.get("permission_category") or "")[:80],
        "api_scope": str(details.get("api_scope") or "")[:80],
        "server_message": _diag_text(details.get("server_message") or "", 220),
        "reason": _diag_text(details.get("reason") or "", 120),
        "request_sent": request_sent,
        "retryable": retryable,
    }
    if remaining_seconds is not None:
        result["remaining_seconds"] = round(max(0.0, float(remaining_seconds)), 3)
    root_res = _diag_root_resolution(details)
    if root_res:
        result["root_resolution"] = root_res
    return result


def _billing_number(value: Any) -> float | int | None:
    """Strictly map a nested numeric billing field; never turn None/bool into 0."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return value if isinstance(value, int) and math.isfinite(number) else (number if math.isfinite(number) else None)
    return None


def _build_billing_summary(data: Mapping[str, Any] | None, op: Mapping[str, Any],
                           *, confirmed_at: str | None = None) -> dict[str, Any]:
    """Map pipeline stop_server job summary into an explicit settlement summary.

    Only a verified settlement or a revalidated terminal rejection can
    reduce the commitment. Legacy projections lack the rejection check.
    Observed balance deltas are reference-only.
    """
    summary = data if isinstance(data, Mapping) else {}
    quota = summary.get("quota") if isinstance(summary.get("quota"), Mapping) else {}
    ledger = summary.get("launch_ledger") if isinstance(summary.get("launch_ledger"), Mapping) else {}
    launches = ledger.get("launches") if isinstance(ledger.get("launches"), list) else []
    server = summary.get("server") if isinstance(summary.get("server"), Mapping) else {}
    launch_id = str(server.get("launch_id") or "")
    launch: Mapping[str, Any] | None = None
    for item in reversed(launches):
        if isinstance(item, Mapping):
            launch = item if (not launch_id or str(item.get("launch_id") or "") == launch_id) else launch
            if launch is not None and (not launch_id or str(item.get("launch_id") or "") == launch_id):
                break
    # launch_ledger from _job_summary uses summarized entries; raw job fallback
    # is also handled (no 'commitment' key, settlement_status is raw).
    estimated = None
    confirmed_max = _billing_number(summary.get("max_credits"))
    if confirmed_max is None:
        confirmed_max = _billing_number(op.get("max_credits"))
    if isinstance(launch, Mapping):
        estimated = _billing_number(launch.get("estimated_upper_bound"))
        if estimated is None:
            estimated = _billing_number(launch.get("estimated_cost"))
    if estimated is None:
        estimated = _billing_number(op.get("estimated_max_credits"))
    # A raw job or a legacy summary may report a settlement inferred from
    # absence. Only consume the pipeline's newly revalidated projection.
    launch = launch or {}
    evidence = launch.get("settlement_evidence")
    actual = _billing_number(launch.get("actual_cost"))
    commitment = _billing_number(launch.get("commitment"))
    settled = (launch.get("effective_status") == "settled"
               and launch.get("settlement_status") == "settled"
               and isinstance(evidence, Mapping) and evidence.get("evidence_version") == 3
               and isinstance(evidence.get("provider_evidence"), Mapping)
               and actual is not None and commitment == actual
               and estimated is not None and 0 <= actual <= estimated)
    if not settled:
        actual = None
        if not (launch.get("rejection_verified") is True and launch.get("outcome") == "rejected"
                and launch.get("effective_status") == launch.get("settlement_status") == "not_created"
                and commitment == 0):
            commitment = estimated
    unsettled_upper = 0.0 if settled else commitment
    balance_before = _billing_number(quota.get("before"))
    balance_after = _billing_number(quota.get("after"))
    delta = _billing_number(quota.get("observed_debit"))
    if delta is None and balance_before is not None and balance_after is not None:
        delta = round(float(balance_before) - float(balance_after), 6)
    evidence = launch.get("settlement_evidence") if isinstance(launch, Mapping) and isinstance(launch.get("settlement_evidence"), Mapping) else {}
    evidence_source = ""
    evidence_reference = ""
    if settled:
        evidence_source = str(evidence.get("source") or evidence.get("verification_mode") or "")[:80]
        evidence_reference = _diag_text(evidence.get("reference") or "", 160)
    observed_at = quota.get("after_at") or quota.get("before_at") or confirmed_at or _now()
    return {
        "currency": "credits",
        "settlement_status": "settled" if settled else "unsettled",
        "settlement_label": "已结算" if settled else "费用尚未结算",
        "estimated_max_credits": estimated,
        "confirmed_max_credits": confirmed_max,
        "committed_credits": commitment,
        "settled_actual_credits": actual,
        "confirmed_actual_credits": actual,
        "unsettled_upper_bound_credits": unsettled_upper,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "balance_delta_observed": delta,
        "balance_delta_is_reference_only": True,
        "settlement_evidence_source": evidence_source,
        "settlement_evidence_reference": evidence_reference,
        "observed_at": observed_at,
        "launch_id": str(launch.get("launch_id") or launch_id) if isinstance(launch, Mapping) else launch_id,
        "note": ("费用尚未结算：预计最高费用与已观测余额变化分开显示；余额变化仅作参考，不代表实际扣费，不用于释放预算。"
                 if not settled else "已按可追溯结算证据登记实际费用。"),
    }


def readonly_status(runtime_minutes: int = 20) -> dict[str, Any]:
    """只读查询 AUP 状态/配额/费率/余额（绝不启动实例）；返回与 Mock 状态兼容的结构。"""
    state = live_state()
    offline = bool(state.get("offline_substitute"))
    exec_env = str(state.get("execution_environment") or (EXECUTION_OFFLINE if offline else EXECUTION_LIVE))
    checked_at = _now()
    base = {"reachable": False, "connected": False, "http_status": 0, "data": None,
            "error": {"code": "CLOUD_AUP_NOT_CONFIGURED", "message": "AUP live 适配器未就绪。"},
            "simulated": offline, "execution_environment": exec_env, "offline_substitute": offline}
    if not state.get("live") or not state.get("aup_base_url") or state.get("errors"):
        base["error"] = {"code": "CLOUD_AUP_NOT_CONFIGURED",
                         "message": "AUP live 适配器未就绪：" + ("；".join(state.get("errors") or []) or "未配置")}
        return base
    try:
        rt = int(runtime_minutes)
    except (TypeError, ValueError):
        rt = 20
    if rt < 1 or rt > 240:
        rt = 20
    client = None
    try:
        client, _cfg = _make_aup_client("utt-probe/probe", "0" * 40, "float16", rt, "r9700")
        resp = client.estimate_cost(runtime_minutes=rt)
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            err = _envelope_error(resp if isinstance(resp, Mapping) else None)
            unreachable = err["code"] in {"NETWORK_ERROR", "NETWORK_TIMEOUT", "UNTRUSTED_ENDPOINT", "AUTH_FAILED"}
            return {**base, "reachable": not unreachable, "connected": False,
                    "error": {"code": err["code"] or "AUP_STATUS_FAILED",
                              "message": "AUP 只读状态查询失败：" + err["code"] + " " + err["message"]},
                    "checked_at": checked_at}
        data = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
        evaluation = data.get("evaluation") if isinstance(data.get("evaluation"), Mapping) else {}
        gpu_eval = evaluation.get("gpu") if isinstance(evaluation.get("gpu"), Mapping) else {}
        rate_raw = data.get("rate_per_minute")
        balance_raw = data.get("balance")
        rate = _finite(rate_raw) if not isinstance(rate_raw, bool) else None
        balance = _finite(balance_raw) if not isinstance(balance_raw, bool) else None
        rate_valid = rate is not None and 0 < rate <= _MAX_RATE_PER_MINUTE
        balance_valid = balance is not None and 0 <= balance <= _MAX_BALANCE
        gpu_available = bool(gpu_eval.get("available", True))
        gpu_reason = "" if gpu_available else "AUP 资源接口报告 GPU 资源不可用"
        reasons = list(data.get("reasons") or evaluation.get("reasons") or [])
        if type(data.get("existing_server")) is not bool:
            return {**base, "reachable": True, "checked_at": checked_at,
                    "error": {"code": "UNKNOWN_SERVER_STATE", "message": "AUP 未提供明确的实例运行状态。"}}
        existing_server = data["existing_server"]
        profile = _profile_from_state(state, checked_at)
        mode_label = "离线替代云端（非真实 AUP）" if offline else "真实 AUP 云端"
        rate_meta = {"per_minute": rate_raw if not isinstance(rate_raw, (bool, str)) else rate_raw,
                     "source": "aup_quota_rates",
                     "available": bool(rate_valid and "RATE_UNAVAILABLE" not in [str(x) for x in reasons]),
                     "mode": exec_env, "simulated": offline}
        bal_value = balance_raw if not isinstance(balance_raw, bool) else None
        if not isinstance(bal_value, (int, float)):
            bal_value = balance if balance is not None else None
        status_data = {
            "service": "aup_live_offline_substitute_adapter" if offline else "aup_live_adapter",
            "mode": "live", "simulated": offline, "offline_substitute": offline,
            "execution_environment": exec_env, "checked_at": checked_at,
            "username": str(data.get("username") or ""),
            "server": {"running": existing_server, "existing_server": existing_server,
                       "has_existing_server": existing_server},
            "rates": rate_meta,
            "balance": {"value": bal_value if balance_valid else balance_raw,
                        "observed_at": checked_at, "source": "aup_quota_me",
                        "unlimited": bool(data.get("unlimited")), "valid": balance_valid},
            "gpu": {
                "selection": "r9700", "name": profile["name"], "gpu_name": profile["gpu_name"],
                "count": 1, "vram_bytes": profile["vram_bytes"], "vram_gib": 32.0,
                "available": gpu_available if gpu_eval else True,
                "reason": gpu_reason, "reference_only": True, "source": profile["source"],
                "simulated": offline, "execution_environment": exec_env, "note": profile["note"],
            },
            "disk": {"free_bytes": None,
                     "note": "AUP Hub 只读接口不返回磁盘容量；下载/删除时在受控实例内实际检查。"},
            "environment": {"pytorch_version": profile["pytorch_version"],
                            "rocm_version": profile["rocm_version"],
                            "transformers_version": profile["transformers_version"],
                            "simulated": offline, "reference_only": True,
                            "execution_environment": exec_env,
                            "note": profile["note"]},
            "evaluation": {"estimated_cost": data.get("estimated_cost"),
                           "within_budget": data.get("within_budget"),
                           "can_start": data.get("can_start"), "reasons": reasons,
                           "runtime_minutes": data.get("runtime_minutes"),
                           "max_credits": data.get("max_credits"),
                           "gpu_available": bool(gpu_available if gpu_eval else True),
                           "source": "aup_estimate_readonly",
                           "mode_note": mode_label},
            "existing_server": existing_server, "server_running": existing_server,
            "can_start": data.get("can_start"), "within_budget": data.get("within_budget"),
            "reasons": reasons,
        }
        return {"reachable": True, "connected": True, "http_status": 200, "data": status_data,
                "error": {}, "simulated": offline, "execution_environment": exec_env,
                "offline_substitute": offline, "checked_at": checked_at, "mode_label": mode_label}
    except Exception as exc:  # noqa: BLE001
        return {**base, "error": {"code": "AUP_STATUS_FAILED",
                                  "message": _safe_text(f"AUP 只读状态查询异常：{type(exc).__name__}: {exc}", 300)},
                "checked_at": checked_at}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def start_session(op: Mapping[str, Any], *, model_name: str, model_revision: str, dtype: str,
                  runtime_minutes: int, max_credits: float, gpu_selection: str = "r9700") -> dict[str, Any]:
    """启动单次受控 AUP 实例；结果不确定时只读确认，绝不自动重发启动。"""
    state = live_state()
    offline = bool(state.get("offline_substitute"))
    exec_env = str(state.get("execution_environment") or (EXECUTION_OFFLINE if offline else EXECUTION_LIVE))
    result_base = {"offline_substitute": offline, "execution_environment": exec_env,
                   "simulated": offline, "observed_at": _now()}
    if not state.get("live") or not state.get("metadata_ready") or not state.get("aup_base_url") or state.get("errors"):
        return {**result_base, "ok": False, "code": "LIVE_NOT_READY", "ambiguous": False,
                "message": "AUP live 适配器未就绪：" + ("；".join(state.get("errors") or []) or "配置缺失")}
    if not state.get("token_configured"):
        return {**result_base, "ok": False, "code": "TOKEN_MISSING", "ambiguous": False,
                "message": "未配置服务端环境变量 AUP_API_TOKEN，拒绝启动云端实例。"}
    client = None
    resp: Mapping[str, Any]
    try:
        try:
            client, _cfg = _make_aup_client(model_name, model_revision, dtype,
                                            int(runtime_minutes), gpu_selection)
        except Exception as exc:  # noqa: BLE001
            return {**result_base, "ok": False, "code": "AUP_CONFIG_INVALID", "ambiguous": False,
                    "message": _safe_text(f"无法构造 AUP 受管配置：{type(exc).__name__}: {exc}", 300)}
        from . import gpu_launch_guard
        client.launch_guard = lambda: gpu_launch_guard.paid_status("model_pre_post")
        guard = gpu_launch_guard.paid_status("model_start_server")
        if guard.get("blocked") is not False:
            return {**result_base, "ok": False, "code": "GPU_LAUNCH_GUARD_BLOCKED",
                    "ambiguous": False, "message": guard.get("message")}
        try:
            resp = client.start_server(max_credits=float(max_credits), runtime_minutes=int(runtime_minutes),
                                       gpu_selection=gpu_selection)
        except Exception as exc:  # noqa: BLE001
            resp = {"ok": False, "error": {"code": "INTERNAL_ERROR",
                                           "message": f"启动调用异常：{type(exc).__name__}"}}
        if isinstance(resp, Mapping) and resp.get("ok") is True:
            data = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
            job_id = str(resp.get("job_id") or data.get("job_id") or "")
            if not job_id:
                return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                        "unconfirmed": True,
                        "message": "AUP 启动响应缺少任务 ID，无法确认实例所有权；保留账户锁待恢复检查，不重复启动。"}
            try:
                job = client.store.load_job(job_id)
            except Exception as exc:  # noqa: BLE001
                return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                        "unconfirmed": True, "job_id": job_id,
                        "message": f"实例已启动但无法读取本地所有权记录（{type(exc).__name__}）；"
                                   "保留账户锁待恢复检查，不重复启动。"}
            ownership = ((job.get("server") or {}).get("ownership") or {})
            if not ownership.get("acquired"):
                return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                        "unconfirmed": True, "job_id": job_id,
                        "message": "启动响应成功但所有权记录未确认；保留账户锁待人工恢复检查，不重复启动。"}
            username = str(job.get("username") or data.get("username") or "")
            session = {
                "live": True, "job_id": job_id, "session_id": job_id, "lease_id": job_id,
                "username": username, "operation_id": str(op.get("operation_id") or ""),
                "execution_environment": exec_env, "offline_substitute": offline,
                "mode": exec_env, "simulated": offline, "started_at": _now(),
                "job_state": str(job.get("state") or ""), "ownership_account": str(ownership.get("account") or ""),
                "deadline_source": "aup_job_ledger",
            }
            try:
                sess_server_deadline, sess_soft_deadline = _extract_ledger_deadlines(job.get("server") or {})
                session["server_deadline_epoch"] = sess_server_deadline
                session["soft_deadline_epoch"] = sess_soft_deadline
                # 记录与账本同一时刻的单调时钟锚点：后续即使墙钟回拨，剩余时间也不会被延长。
                anchor_wall = _wall_time()
                session["_deadline_mono_anchor"] = _mono_time()
                session["_deadline_mono_remaining"] = max(
                    0.0, min(sess_server_deadline, sess_soft_deadline) - anchor_wall)
            except _DeadlineViolation as dl_exc:
                session["deadline_error"] = dl_exc.code
                session["deadline_error_message"] = _safe_text(dl_exc.message, 300)
            return {**result_base, "ok": True, "session": session, "job_id": job_id,
                    "adopted": False, "warning": ""}
        # 启动失败
        err = _envelope_error(resp)
        data = resp.get("data") if isinstance(resp, Mapping) and isinstance(resp.get("data"), Mapping) else {}
        job_id = str((resp.get("job_id") if isinstance(resp, Mapping) else "") or data.get("job_id") or "")
        if job_id and client is not None:
            try:
                job = client.store.load_job(job_id)
                server = job.get("server") or {}
                ownership = server.get("ownership") or {}
                owned = bool(ownership.get("acquired"))
                stopped = bool(server.get("stopped"))
                stop_alert = bool(server.get("stop_alert"))
                if owned and not stopped:
                    return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                            "unconfirmed": True, "job_id": job_id, "owned_job_id": job_id,
                            "stop_alert": stop_alert, "error": err,
                            "message": ("启动请求失败（" + err["code"] + "：" + err["message"] +
                                        "），但本任务已取得实例所有权且尚未确认关闭；"
                                        "保留账户锁待恢复检查，绝不重复启动。")}
                if owned and stopped:
                    return {**result_base, "ok": False, "code": err["code"] or "START_FAILED",
                            "ambiguous": False, "cleanup_confirmed": True, "job_id": job_id,
                            "error": err,
                            "message": err["message"] + "；本次启动的实例已由 AUP 流程确认关闭。"}
            except Exception:  # noqa: BLE001
                return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                        "unconfirmed": True, "job_id": job_id, "error": err,
                        "message": ("启动请求失败且无法复核本地所有权记录（" + err["code"] +
                                    "）；保留账户锁待恢复检查，不重复启动。")}
        ambiguous = err["code"] in _AMBIGUOUS_START_CODES or err["retryable"]
        probe = readonly_status(1)
        probe_running = False
        probe_connected = bool(probe.get("connected"))
        if probe_connected:
            probe_data = probe.get("data") if isinstance(probe.get("data"), Mapping) else {}
            probe_server = probe_data.get("server") if isinstance(probe_data.get("server"), Mapping) else {}
            probe_running = bool(probe_server.get("running"))
        if ambiguous:
            if probe_connected and probe_running:
                return {**result_base, "ok": False, "code": "SERVER_OCCUPIED_BY_OTHER", "ambiguous": True,
                        "unconfirmed": True, "occupied_by_other": True, "error": err,
                        "job_id": job_id,
                        "message": ("启动结果不确定（" + err["code"] + "）；只读确认当前存在运行中的云端实例，"
                                    "但本任务没有可验证的所有权记录，无法确认归属；不触碰、不复用、不重复启动。")}
            if probe_connected and not probe_running:
                return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                        "unconfirmed": True, "instance_absent": True, "error": err, "job_id": job_id,
                        "message": ("启动结果不确定（" + err["code"] + "）；只读确认当前未检测到运行中的云端实例；"
                                    "不自动重发/重试启动，保留账户锁供人工核对。")}
            return {**result_base, "ok": False, "code": "START_UNCONFIRMED", "ambiguous": True,
                    "unconfirmed": True, "error": err, "job_id": job_id,
                    "message": ("启动请求结果不确定（" + err["code"] + "）且只读状态不可达，无法确认云端实例是否已创建；"
                                "不自动重发启动请求，保留账户锁待恢复检查。")}
        return {**result_base, "ok": False, "code": err["code"] or "START_FAILED", "ambiguous": False,
                "error": err, "job_id": job_id,
                "occupied_by_other": bool(probe_connected and probe_running),
                "instance_absent": (not probe_running) if probe_connected else None,
                "message": err["message"]}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def stop_session(op: Mapping[str, Any]) -> dict[str, Any]:
    """关闭本操作启动且所有权已确认的实例；失败时只读复核，不触碰其他实例。"""
    state = live_state()
    offline = bool(state.get("offline_substitute"))
    exec_env = str(state.get("execution_environment") or (EXECUTION_OFFLINE if offline else EXECUTION_LIVE))
    session = op.get("server_session") if isinstance(op.get("server_session"), Mapping) else {}
    job_id = str(op.get("aup_job_id") or session.get("job_id") or session.get("lease_id") or "")
    result: dict[str, Any] = {
        "confirmed": False, "attempts": 0, "errors": [], "confirmed_at": None,
        "billed_credits": None, "billing_minutes": None, "balance_after": None,
        "billing": None, "observed_balance_before": None, "observed_balance_after": None,
        "observed_debit": None, "settlement_status": "", "settlement_label": "",
        "note": "", "already_stopped": False, "job_id": job_id, "live": True,
        "execution_environment": exec_env, "offline_substitute": offline, "simulated": offline,
    }

    def _apply_billing(target: dict[str, Any], payload: Mapping[str, Any] | None) -> None:
        confirmed_at = str(target.get("confirmed_at") or _now())
        billing = _build_billing_summary(payload, op, confirmed_at=confirmed_at)
        target.update({
            "billing": billing,
            "billed_credits": billing.get("settled_actual_credits"),
            "billing_minutes": (_billing_number(payload.get("billing_minutes"))
                                if isinstance(payload, Mapping) else None),
            "balance_after": billing.get("balance_after"),
            "observed_balance_before": billing.get("balance_before"),
            "observed_balance_after": billing.get("balance_after"),
            "observed_debit": billing.get("balance_delta_observed"),
            "settlement_status": billing.get("settlement_status"),
            "settlement_label": billing.get("settlement_label"),
        })
    if not job_id:
        result["note"] = "本操作没有可验证的实例所有权记录（job_id），未发送停止请求，无法确认已关闭。"
        return result
    if not state.get("live") or not state.get("aup_base_url") or not state.get("token_configured"):
        result["errors"].append({"attempt": 0, "code": "LIVE_NOT_READY",
                                 "message": "AUP live 适配器未就绪，无法关闭实例。", "at": _now()})
        result["note"] = "AUP live 适配器未就绪，未确认关闭；保留账户锁待恢复检查。"
        return result
    client = None
    last_error = ""
    try:
        try:
            client, _cfg = _make_aup_client(
                str(op.get("repository_id") or "utt-probe/probe"),
                str(op.get("resolved_revision") or ("0" * 40)),
                str(op.get("dtype") or "float16"),
                int(op.get("runtime_minutes") or 1), "r9700")
        except Exception as exc:  # noqa: BLE001
            result["errors"].append({"attempt": 0, "code": "AUP_CONFIG_INVALID",
                                     "message": _safe_text(exc, 200), "at": _now()})
            result["note"] = "无法构造 AUP 配置以验证所有权并关闭实例；保留账户锁待恢复检查。"
            return result
        for attempt in range(1, 3):
            result["attempts"] = attempt
            try:
                resp = client.stop_server(job_id)
            except Exception as exc:  # noqa: BLE001
                resp = {"ok": False, "error": {"code": "STOP_EXCEPTION",
                                               "message": f"{type(exc).__name__}"}}
            if isinstance(resp, Mapping) and resp.get("ok") is True:
                data = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
                if data.get("stopped") is True or data.get("already_stopped") is True:
                    result.update({
                        "confirmed": True, "confirmed_at": _now(),
                        "already_stopped": bool(data.get("already_stopped")),
                        "note": "AUP 已确认关闭本次启动的实例（所有权校验通过）。",
                    })
                    payload = data
                    if data.get("already_stopped") is True and not isinstance(data.get("launch_ledger"), Mapping):
                        try:
                            payload = client.store.load_job(job_id)
                        except Exception:  # noqa: BLE001
                            payload = data
                    _apply_billing(result, payload)
                    return result
                # ok 但未明确 stopped：读取本地任务账本复核
                try:
                    job = client.store.load_job(job_id)
                    srv_block = job.get("server") or {}
                    if srv_block.get("stopped") and not srv_block.get("stop_alert"):
                        result.update({"confirmed": True, "confirmed_at": _now(),
                                       "note": "AUP 任务账本确认本次实例已停止。"})
                        _apply_billing(result, job)
                        return result
                except Exception:  # noqa: BLE001
                    pass
            err = _envelope_error(resp if isinstance(resp, Mapping) else None)
            last_error = f"{err['code']}：{err['message']}"
            result["errors"].append({"attempt": attempt, "code": err["code"],
                                     "message": err["message"], "at": _now()})
            if err["code"] in _NON_RETRY_STOP_CODES:
                break
            time.sleep(0.05)
        # 只读复核
        probe = readonly_status(1)
        if probe.get("connected"):
            data = probe.get("data") if isinstance(probe.get("data"), Mapping) else {}
            server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
            running = bool(server.get("running"))
            if not running:
                result.update({"confirmed": True, "confirmed_at": _now(),
                               "note": "停止请求未获明确响应，但只读状态确认当前无运行中的云端实例；按已关闭处理。"})
                try:
                    payload_after = client.store.load_job(job_id)
                except Exception:  # noqa: BLE001
                    payload_after = None
                _apply_billing(result, payload_after)
                return result
            result["note"] = ("自动关闭未确认，只读状态显示云端仍有运行中的实例；未确认本次关闭，"
                              "账户锁保留，请执行恢复检查（仅验证归属后安全关闭，不触碰其他实例）：" + (last_error or "未知错误"))
            result["server_running"] = True
            return result
        # 只读状态不可达时，再复核本地任务账本是否已明确 stopped
        try:
            job = client.store.load_job(job_id)
            srv_block = job.get("server") or {}
            if srv_block.get("stopped") and not srv_block.get("stop_alert"):
                result.update({"confirmed": True, "confirmed_at": _now(),
                               "note": "只读状态不可达，但 AUP 任务账本确认本次实例已停止。"})
                _apply_billing(result, job)
                return result
        except Exception:  # noqa: BLE001
            pass
        result["note"] = ("自动关闭未确认，云端实例可能仍在运行并计费；已保留账户锁并标记需人工恢复检查："
                          + (last_error or "只读状态不可达"))
        return result
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def recover_stop_owned(op: Mapping[str, Any]) -> dict[str, Any]:
    """恢复检查用：仅当本操作有 job_id 时按所有权安全关闭；否则只读确认不触碰其他实例。"""
    session = op.get("server_session") if isinstance(op.get("server_session"), Mapping) else {}
    job_id = str(op.get("aup_job_id") or session.get("job_id") or session.get("lease_id") or "")
    if job_id:
        result = stop_session(op)
        result["action"] = "safe_stop_confirmed" if result.get("confirmed") else "safe_stop_unconfirmed"
        result["read_only"] = False
        return result
    probe = readonly_status(1)
    offline = bool(probe.get("offline_substitute"))
    exec_env = str(probe.get("execution_environment") or EXECUTION_OFFLINE)
    base = {"confirmed": False, "attempts": 0, "errors": [], "confirmed_at": None,
            "job_id": "", "live": True, "offline_substitute": offline,
            "execution_environment": exec_env, "simulated": offline,
            "read_only": True}
    if not probe.get("connected"):
        return {**base, "action": "status_unavailable",
                "note": "只读状态不可达，无法确认本操作是否创建了云端实例；未做任何启动/停止/重试。"}
    data = probe.get("data") if isinstance(probe.get("data"), Mapping) else {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    if server.get("running"):
        return {**base, "action": "server_occupied_by_other", "occupied_by_other": True,
                "note": "当前运行实例不属于本操作（无所有权记录），拒绝关闭/触碰；不自动启动或重试，请人工核对。"}
    return {**base, "action": "confirmed_not_running", "confirmed": True, "already_stopped": True,
            "confirmed_at": _now(),
            "note": "只读检查确认当前无运行中的云端实例；本操作无实例所有权记录，无需关闭。"}


def run_remote_operation(op: Mapping[str, Any], record: Mapping[str, Any], *, mode: str,
                         progress_cb: Callable[[dict[str, Any]], None] | None = None,
                         cancel_check: Callable[[], bool] | None = None) -> dict[str, Any]:
    """在已启动并归属本操作的受控实例内执行云端 Worker（download/verify/delete）。

    v3.4.2 P2-1：所有远端阶段统一使用任务账本中已固定的 server_deadline_epoch /
    soft_deadline_epoch，不再在服务器就绪后重新获取整段 runtime_minutes；阶段等待与
    Kernel 执行均不得超过 soft_deadline，清理能力不受该截止时间阻断。
    """
    from . import aup_service
    from utt import cloud_model_registry as cm_registry
    started = _mono_time()
    state = live_state()
    offline = bool(state.get("offline_substitute"))
    exec_env = str(state.get("execution_environment") or (EXECUTION_OFFLINE if offline else EXECUTION_LIVE))
    out: dict[str, Any] = {
        "ok": False, "result": None, "cancelled": False, "timeout": False,
        "error_code": "REMOTE_EXECUTION_FAILED", "error_message": "",
        "kernel_cleaned": False, "kernel_cleanup_error": "",
        "execution_environment": exec_env, "offline_substitute": offline, "simulated": offline,
        "warnings": [], "elapsed_seconds": 0.0,
        "deadline_source": "aup_job_ledger",
        "server_deadline_epoch": None, "soft_deadline_epoch": None,
        "remaining_seconds_at_dispatch": None, "worker_time_budget_seconds": None,
        "deadline_error_code": "",
        "diagnostics": {
            "schema_version": 1,
            "operation_id": str(op.get("operation_id") or ""),
            "mode": mode,
            "stage_trace": [],
            "current_stage": "",
            "failed_stage": "",
            "failed_substep": "",
            "error_code": "",
            "underlying_error_code": "",
            "exception_type": "",
            "http_method": "",
            "http_status": None,
            "relative_path": "",
            "request_path": "",
            "target_workdir": "",
            "server_client_stage": "",
            "operation": "",
            "permission_category": "",
            "api_scope": "",
            "server_message": "",
            "reason": "",
            "root_resolution": {},
            "writable_metadata": {},
            "request_sent": None,
            "retryable": False,
            "remaining_seconds": None,
            "instance_started": False,
            "instance_ownership_confirmed": False,
            "entered_cleanup": False,
            "kernel_cleaned": False,
            "shutdown_confirmed": None,
        },
    }
    diag = out["diagnostics"]

    def _mark(stage: str, **extra: Any) -> None:
        diag["current_stage"] = stage
        entry: dict[str, Any] = {"stage": stage, "at": _now()}
        if extra:
            for key, value in extra.items():
                if key in {"resolved_root", "op_dir", "target_workdir", "failed_substep"}:
                    entry[key] = _diag_path(value)
                else:
                    entry[key] = _diag_text(value, 160)
        diag["stage_trace"].append(entry)

    def _early_fail(stage: str, code: str, message: str, *, substep: str = "",
                    request_sent: bool = False, retryable: bool = False,
                    exc: BaseException | None = None) -> None:
        _mark(stage)
        if exc is not None:
            details = _diag_from_exception(exc, stage=stage, substep=substep or stage)
            underlying = str(details.pop("error_code", "") or "")
            diag.update(details)
            diag["underlying_error_code"] = underlying or code
        diag.update({
            "current_stage": stage,
            "failed_stage": stage,
            "failed_substep": substep or stage,
            "error_code": code,
            "request_sent": bool(request_sent),
            "retryable": bool(retryable),
        })
        out.update({"error_code": code, "error_message": _safe_text(message, 400)})

    if mode not in {"download", "verify", "delete"}:
        _early_fail("validate_mode", "INVALID_MODE", f"不支持的远端操作模式：{mode}")
        return out
    if not state.get("live") or not state.get("metadata_ready") or not state.get("aup_base_url") or state.get("errors"):
        _early_fail("live_state", "LIVE_NOT_READY", "AUP live 适配器未就绪。")
        return out
    session = op.get("server_session") if isinstance(op.get("server_session"), Mapping) else {}
    job_id = str(op.get("aup_job_id") or session.get("job_id") or session.get("lease_id") or "")
    op_id = str(op.get("operation_id") or "")
    if not job_id:
        _early_fail("validate_ownership", "SERVER_NOT_STARTED",
                    "缺少本次操作启动的实例 job_id，拒绝执行远端操作。")
        return out
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", op_id):
        _early_fail("validate_operation_id", "INVALID_OPERATION_ID", "操作 ID 非法。")
        return out
    try:
        client, cfg = _make_aup_client(
            str(record.get("repository_id") or ""), str(record.get("resolved_revision") or ""),
            str(record.get("selected_dtype") or "float16"), int(op.get("runtime_minutes") or 20), "r9700")
    except Exception as exc:  # noqa: BLE001
        _early_fail("create_remote_client", "AUP_CONFIG_INVALID",
                    f"无法构造 AUP 受控配置：{type(exc).__name__}: {exc}", substep="build_config", exc=exc)
        return out
    kernel_id = ""
    srv = None
    try:
        try:
            job = client.store.load_job(job_id)
        except Exception as exc:  # noqa: BLE001
            _early_fail("verify_ownership", "JOB_NOT_FOUND",
                        f"找不到本次操作的实例所有权任务：{type(exc).__name__}",
                        request_sent=True, exc=exc)
            return out
        server_block = job.get("server") or {}
        ownership = server_block.get("ownership") or {}
        if not ownership.get("acquired") or server_block.get("stopped"):
            _early_fail("verify_ownership", "SERVER_NOT_OWNED",
                        "本次操作未取得实例所有权或实例已停止，拒绝在未知实例执行操作。",
                        request_sent=True)
            return out
        username = str(job.get("username") or "")
        if not username:
            _early_fail("verify_ownership", "SERVER_IDENTITY_UNKNOWN",
                        "缺少实例所属账号信息，拒绝执行。", request_sent=True)
            return out
        # ---- 统一绝对截止时间：只信任务账本，缺失/非法/过期/不足时在远端写入前拒绝 ----
        now_wall = _wall_time()
        now_mono = _mono_time()
        try:
            server_deadline, soft_deadline = _extract_ledger_deadlines(server_block)
            wall_remaining = min(soft_deadline, server_deadline) - now_wall
            anchor = session.get("_deadline_mono_anchor") if isinstance(session, Mapping) else None
            anchor_remaining = (session.get("_deadline_mono_remaining")
                                if isinstance(session, Mapping) else None)
            mono_anchor_deadline: float | None = None
            if (isinstance(anchor, (int, float)) and not isinstance(anchor, bool)
                    and math.isfinite(float(anchor))
                    and isinstance(anchor_remaining, (int, float)) and not isinstance(anchor_remaining, bool)
                    and math.isfinite(float(anchor_remaining)) and float(anchor_remaining) >= 0):
                mono_anchor_deadline = float(anchor) + float(anchor_remaining)
            remaining_start = wall_remaining
            if mono_anchor_deadline is not None:
                remaining_start = min(wall_remaining, mono_anchor_deadline - now_mono)
            if remaining_start <= 0.0:
                raise _DeadlineViolation(
                    "DEADLINE_EXCEEDED",
                    f"任务账本安全截止时间已过（剩余 {remaining_start:.3f}s），拒绝提交新的远端操作。")
            if remaining_start <= _MIN_DISPATCH_SECONDS:
                raise _DeadlineViolation(
                    "INSUFFICIENT_RUNTIME",
                    f"安全截止前仅剩 {remaining_start:.3f}s，仅够结果回收与实例关闭，拒绝提交模型加载/下载等远端操作。")
        except _DeadlineViolation as dl_exc:
            out.update({
                "error_code": dl_exc.code,
                "error_message": _safe_text(dl_exc.message, 400),
                "deadline_error_code": dl_exc.code,
            })
            diag.update({
                "current_stage": "deadline_check",
                "failed_stage": "deadline_check",
                "failed_substep": str(dl_exc.code or "deadline_check"),
                "error_code": str(dl_exc.code or ""),
                "request_sent": False,
                "retryable": False,
                "remaining_seconds": 0.0,
            })
            return out
        out["server_deadline_epoch"] = server_deadline
        out["soft_deadline_epoch"] = soft_deadline
        mono_deadline = (mono_anchor_deadline if mono_anchor_deadline is not None
                         else now_mono + max(0.0, wall_remaining))

        def _remaining() -> float:
            mono_remaining = mono_deadline - _mono_time()
            wall_remaining_now = min(soft_deadline, server_deadline) - _wall_time()
            return max(0.0, min(mono_remaining, wall_remaining_now))

        def _ensure_dispatch(stage: str) -> None:
            if cancel_check is not None:
                try:
                    cancelled_now = bool(cancel_check())
                except Exception:  # noqa: BLE001
                    cancelled_now = False
                if cancelled_now:
                    raise _DeadlineViolation(
                        "CANCELLED",
                        f"阶段 {stage} 开始前已收到取消请求，停止远端操作并保留安全缓存。")
            rem = _remaining()
            if rem <= 0.0:
                raise _DeadlineViolation(
                    "DEADLINE_EXCEEDED",
                    f"阶段 {stage} 开始前已超过统一安全截止时间（剩余 0s），拒绝继续远端操作。")
            if rem <= _MIN_DISPATCH_SECONDS:
                raise _DeadlineViolation(
                    "INSUFFICIENT_RUNTIME",
                    f"阶段 {stage} 开始前仅剩 {rem:.3f}s，不足以执行远端操作，保留时间用于清理。")

        diag["instance_started"] = True
        diag["instance_ownership_confirmed"] = True

        def _diag_fail(stage: str, substep: str, exc: BaseException | None, *,
                       code: str, message: str) -> None:
            remaining_now = round(_remaining(), 3)
            if exc is not None:
                details = _diag_from_exception(exc, stage=stage, substep=substep,
                                               remaining_seconds=remaining_now)
                underlying = str(details.pop("error_code", "") or "")
                diag.update(details)
                diag["underlying_error_code"] = underlying
            else:
                diag["failed_stage"] = stage
                diag["failed_substep"] = substep
                diag["remaining_seconds"] = remaining_now
            diag["failed_stage"] = stage
            diag["failed_substep"] = substep
            diag["error_code"] = code
            diag["remaining_seconds"] = remaining_now
            if srv is not None:
                try:
                    diag["server_client_stage"] = str(srv._diagnostic_context()[0] or "")  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
            out.update({"error_code": code, "error_message": message})

        def _update_root_diag(job_doc: Mapping[str, Any]) -> None:
            remote = job_doc.get("remote") if isinstance(job_doc.get("remote"), Mapping) else {}
            pr = remote.get("path_resolution") if isinstance(remote.get("path_resolution"), Mapping) else {}
            if not pr:
                return
            root_diag = {
                "selected_base": str(pr.get("selected_base") or ""),
                "resolved_root": _diag_path(pr.get("resolved_root") or ""),
                "resolution_reason": _diag_text(pr.get("resolution_reason") or "", 120),
                "verification_required": bool(pr.get("verification_required")),
                "write_verified_by_smoke_test": bool(pr.get("write_verified_by_smoke_test")),
            }
            if isinstance(pr.get("contents_root"), Mapping):
                root_diag["contents_root"] = _diag_probe_summary(pr.get("contents_root"))
            if isinstance(pr.get("home_jovyan"), Mapping):
                root_diag["home_jovyan"] = _diag_probe_summary(pr.get("home_jovyan"))
            diag["root_resolution"] = root_diag
            diag["writable_metadata"] = {
                "contents_root": root_diag.get("contents_root"),
                "home_jovyan": root_diag.get("home_jovyan"),
            }

        resolved_root = ""
        op_dir = ""
        remote_step = "prepare_remote_directory"
        worker_op_root = REMOTE_OP_ROOT

        try:
            manifest_entries, manifest_digest = cm_registry.record_trusted_manifest(record)
        except Exception:  # noqa: BLE001
            manifest_entries, manifest_digest = None, ""
        if manifest_entries is None or not manifest_digest:
            diag.update({
                "current_stage": "validate_manifest",
                "failed_stage": "validate_manifest",
                "failed_substep": "validate_manifest",
                "error_code": "MODEL_MANIFEST_INVALID",
                "request_sent": False,
                "retryable": False,
            })
            out.update({"error_code": "MODEL_MANIFEST_INVALID",
                        "error_message": "登记记录缺少可信文件清单/摘要，拒绝执行云端受管操作。"})
            return out
        _mark("create_remote_client")
        try:
            srv = client._make_server_client(job, cfg, username, guard=True)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            _diag_fail("create_remote_client", "create_remote_client", exc, code="REMOTE_CLIENT_FAILED",
                       message=_safe_text(f"无法建立受控实例客户端：{type(exc).__name__}: {exc}", 300))
            return out
        try:
            srv.transport.set_monotonic_deadline(mono_deadline)
        except Exception:  # noqa: BLE001
            pass

        # 1) 目录准备：复用批量 pipeline 已验证的可写根目录解析、受控目录创建与写入冒烟。
        remote_step = "resolve_remote_root"
        _mark("resolve_remote_root")
        try:
            _ensure_dispatch("resolve_remote_root")
            srv.set_diagnostic_context(stage="resolve_remote_root", target_workdir=None)
            resolved_root = client._resolve_remote_root(srv, cfg, job)  # noqa: SLF001
            _update_root_diag(job)
            if (not isinstance(resolved_root, str) or not resolved_root.strip()
                    or resolved_root.startswith("/") or "\\" in resolved_root
                    or ".." in resolved_root.split("/") or re.match(r"^[A-Za-z]:", resolved_root)):
                raise ValueError("解析得到的云端操作根路径不是安全的 Contents 相对路径")
            if cancel_check is not None:
                try:
                    cancelled_after_resolve = bool(cancel_check())
                except Exception:  # noqa: BLE001
                    cancelled_after_resolve = False
                if cancelled_after_resolve:
                    raise _DeadlineViolation(
                        "CANCELLED", "路径解析阶段收到取消请求，停止远端操作（未执行目录创建/上传/下载）。")
            _ensure_dispatch("prepare_remote_directory")
            remote_step = "prepare_remote_directory"
            _mark("prepare_remote_directory", resolved_root=resolved_root)
            srv.set_diagnostic_context(stage="create_operation_root", target_workdir=resolved_root)
            srv.create_directory(resolved_root)
            _ensure_dispatch("create_operation_directory")
            remote_step = "create_operation_directory"
            op_dir = f"{resolved_root}/{op_id}"
            if (op_dir.startswith("/") or "\\" in op_dir or ".." in op_dir.split("/")
                    or re.match(r"^[A-Za-z]:", op_dir)):
                raise ValueError("云端操作目录不是安全的 Contents 相对路径")
            _mark("create_operation_directory", op_dir=op_dir)
            srv.set_diagnostic_context(stage="create_operation_directory", target_workdir=op_dir)
            srv.create_directory(op_dir, must_not_exist=True)
            remote_step = "remote_write_smoke"
            _ensure_dispatch("remote_write_smoke")
            _mark("remote_write_smoke")
            smoke = client._run_filesystem_smoke_test(job, cfg, srv, op_dir)  # noqa: SLF001
            smoke_passed = str(smoke.get("status") or "") == "passed"
            remote_doc = job.get("remote") if isinstance(job.get("remote"), Mapping) else None
            if isinstance(remote_doc, dict) and isinstance(remote_doc.get("path_resolution"), dict):
                remote_doc["path_resolution"]["write_verified_by_smoke_test"] = smoke_passed
                remote_doc["path_resolution"]["filesystem_smoke_test_path"] = smoke.get("path")
                try:
                    client._safe_save_job(job, "path_resolution_smoke_verified")  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
            diag["remote_write_smoke"] = {
                "status": str(smoke.get("status") or ""),
                "path": _diag_path(smoke.get("path") or ""),
                "cleaned": bool((smoke.get("cleanup") or {}).get("cleaned")),
                "bytes": smoke.get("bytes"),
            }
            _update_root_diag(job)
            worker_op_root = posixpath.basename(resolved_root.rstrip("/")) or REMOTE_OP_ROOT
            if (not worker_op_root or "/" in worker_op_root or "\\" in worker_op_root
                    or worker_op_root in {".", ".."}):
                raise ValueError("云端操作根目录名非法")
        except _DeadlineViolation as dl_exc:
            failed_stage = remote_step if remote_step != "resolve_remote_root" else "resolve_remote_root"
            _diag_fail(failed_stage, remote_step, dl_exc, code=dl_exc.code, message=dl_exc.message)
            raise
        except Exception as exc:  # noqa: BLE001
            details = getattr(exc, "details", None)
            details = details if isinstance(details, Mapping) else {}
            if remote_step == "resolve_remote_root":
                failed_stage = "resolve_remote_root"
                ctx_stage = ""
                if srv is not None:
                    try:
                        ctx_stage = str(srv._diagnostic_context()[0] or "")  # noqa: SLF001
                    except Exception:  # noqa: BLE001
                        ctx_stage = ""
                failed_path = str(details.get("path") or details.get("target_workdir") or "")
                looks_home = (
                    ctx_stage == "probe_home_jovyan"
                    or "home_jovyan" in details
                    or "home" in str(details.get("reason") or "")
                    or failed_path.startswith("home/jovyan")
                    or failed_path == "home"
                )
                failed_substep = "probe_home" if looks_home else "probe_contents_root"
            elif remote_step == "remote_write_smoke":
                failed_stage, failed_substep = "prepare_remote_directory", "remote_write_smoke"
            else:
                failed_stage, failed_substep = "prepare_remote_directory", remote_step
            _diag_fail(failed_stage, failed_substep, exc, code="REMOTE_DIR_FAILED",
                       message=_safe_text(
                           f"无法准备云端操作目录（{failed_substep}）：{type(exc).__name__}: {exc}", 320))
            return out

        # 2) 上传 Worker 脚本
        worker_path = Path(__file__).with_name("cloud_model_worker.py")
        try:
            worker_bytes = worker_path.read_bytes()
        except OSError as exc:
            diag.update({"failed_stage": "upload_worker", "failed_substep": "load_worker_bytes",
                         "error_code": "WORKER_MISSING", "exception_type": type(exc).__name__,
                         "remaining_seconds": round(_remaining(), 3)})
            out.update({"error_code": "WORKER_MISSING", "error_message": f"无法读取远端 Worker 脚本：{type(exc).__name__}"})
            return out
        if len(worker_bytes) > 512 * 1024:
            diag.update({"failed_stage": "upload_worker", "failed_substep": "load_worker_bytes",
                         "error_code": "WORKER_TOO_LARGE", "remaining_seconds": round(_remaining(), 3)})
            out.update({"error_code": "WORKER_TOO_LARGE", "error_message": "远端 Worker 脚本超过安全大小上限。"})
            return out
        worker_sha = hashlib.sha256(worker_bytes).hexdigest()
        worker_name = f"worker-{worker_sha[:12]}.py"
        _mark("upload_worker")
        try:
            _ensure_dispatch("upload_worker")
            srv.set_diagnostic_context(stage="upload_worker", target_workdir=op_dir)
            up_w = srv.put_file_new(f"{op_dir}/{worker_name}", worker_bytes)
            if not isinstance(up_w, Mapping) or up_w.get("verified") is not True or up_w.get("sha256") != worker_sha:
                raise RuntimeError("worker upload not verified")
        except _DeadlineViolation as dl_exc:
            _diag_fail("upload_worker", "upload_worker", dl_exc, code=dl_exc.code, message=dl_exc.message)
            raise
        except Exception as exc:  # noqa: BLE001
            _diag_fail("upload_worker", "upload_worker", exc, code="REMOTE_UPLOAD_FAILED",
                       message=_safe_text(f"上传远端 Worker 失败：{type(exc).__name__}: {exc}", 300))
            return out

        # 3) 启动 Kernel
        _mark("start_kernel")
        try:
            _ensure_dispatch("start_kernel")
            srv.set_diagnostic_context(stage="start_kernel", target_workdir=op_dir)
            kernel = srv.start_kernel(op_dir)
            kernel_id = str(kernel.get("id") or "")
            if not kernel_id:
                raise RuntimeError("kernel id missing")
        except _DeadlineViolation as dl_exc:
            _diag_fail("start_kernel", "start_kernel", dl_exc, code=dl_exc.code, message=dl_exc.message)
            raise
        except Exception as exc:  # noqa: BLE001
            _diag_fail("start_kernel", "start_kernel", exc, code="KERNEL_START_FAILED",
                       message=_safe_text(f"无法启动受控远端 Kernel：{type(exc).__name__}: {exc}", 300))
            return out

        # 4) 在 Kernel 启动后按实际剩余时间构造并上传 Worker 配置（不再使用整段 runtime_minutes）
        _mark("upload_config")
        try:
            _ensure_dispatch("upload_config")
            remaining_config = _remaining()
            worker_config = {
                "schema": 1, "operation_id": op_id, "mode": mode,
                "repository_id": record.get("repository_id"),
                "resolved_revision": record.get("resolved_revision"),
                "dtype": record.get("selected_dtype") or "float16",
                "required_files": [dict(entry) for entry in manifest_entries],
                "manifest_digest": manifest_digest,
                "context_length": record.get("recommended_context_length") or 4096,
                "max_new_tokens": record.get("max_new_tokens") or 256,
                "hf_base_url": state.get("hf_base_url") or "",
                "offline_substitute": offline,
                "execution_environment": exec_env,
                "runtime_policy": "offline_substitute" if offline else "live_gpu",
                "cache_dir_name": REMOTE_CACHE_DIR_NAME, "op_root": worker_op_root,
                "remote_root": resolved_root,
                "deadline_source": "aup_job_ledger",
                "deadline_epoch": soft_deadline,
                "server_deadline_epoch": server_deadline,
                "soft_deadline_epoch": soft_deadline,
                "time_budget_seconds": round(remaining_config, 3),
            }
            out["worker_time_budget_seconds"] = round(remaining_config, 3)
            config_bytes = json.dumps(worker_config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            srv.set_diagnostic_context(stage="upload_config", target_workdir=op_dir)
            up_c = srv.put_file_new(f"{op_dir}/config.json", config_bytes)
            if not isinstance(up_c, Mapping) or up_c.get("verified") is not True:
                raise RuntimeError("config upload not verified")
        except _DeadlineViolation as dl_exc:
            _diag_fail("upload_config", "upload_config", dl_exc, code=dl_exc.code, message=dl_exc.message)
            raise
        except Exception as exc:  # noqa: BLE001
            _diag_fail("upload_config", "upload_config", exc, code="REMOTE_UPLOAD_FAILED",
                       message=_safe_text(f"上传远端配置失败：{type(exc).__name__}: {exc}", 300))
            return out

        def _worker_failure_stage(err_code: str, op_mode: str, result_doc: Mapping[str, Any]) -> str:
            code = str(err_code or "").upper()
            if code in {"INVALID_WORKDIR", "INVALID_CONFIG", "UNSAFE_CACHE_ROOT",
                        "UNSAFE_CACHE_STRUCTURE"}:
                return "execute_worker"
            if op_mode == "download":
                return "download_model"
            if code in {"GPU_UNAVAILABLE", "DEPENDENCY_MISSING", "INSUFFICIENT_VRAM", "MODEL_LOAD_FAILED"}:
                return "load_model"
            if code in {"INFERENCE_FAILED"}:
                return "minimal_inference"
            if code.startswith("MODEL_") or code in {"CACHE_NOT_READY", "INTEGRITY_CHECK_FAILED"}:
                return "verify_integrity"
            return "execute_worker"

        class _Collector:
            def __init__(self) -> None:
                self.buffers = {"stdout": "", "stderr": ""}
                self.result: dict[str, Any] | None = None
                self.ignored_lines = 0

            def _handle_line(self, name: str, line: str) -> None:
                line = line.rstrip("\r")
                if line.startswith("AUP_PROGRESS "):
                    try:
                        event = json.loads(line[len("AUP_PROGRESS "):])
                    except Exception:  # noqa: BLE001
                        return
                    if isinstance(event, dict):
                        phase = str(event.get("phase") or "")
                        target_stage = {
                            "DOWNLOADING": "download_model",
                            "VERIFYING_INTEGRITY": "verify_integrity",
                            "CHECKING_CACHE": "verify_integrity",
                            "LOADING_MODEL": "load_model",
                            "LOADING_WEIGHTS": "load_weights",
                            "MOVING_TO_GPU": "move_to_gpu",
                            "RECHECKING_MODEL": "recheck_model",
                            "RUNNING_INFERENCE": "minimal_inference",
                        }.get(phase)
                        if target_stage and diag.get("current_stage") != target_stage:
                            _mark(target_stage, phase=phase)
                        if progress_cb is not None:
                            try:
                                progress_cb(event)
                            except Exception:  # noqa: BLE001
                                pass
                    return
                if line.startswith("AUP_RESULT "):
                    try:
                        obj = json.loads(line[len("AUP_RESULT "):])
                    except Exception:  # noqa: BLE001
                        return
                    if isinstance(obj, dict):
                        self.result = obj
                    return
                if line.strip():
                    self.ignored_lines += 1

            def feed(self, name: str, text: str) -> None:
                key = "stderr" if name == "stderr" else "stdout"
                buf = self.buffers[key] + str(text or "")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    self._handle_line(key, line)
                self.buffers[key] = buf

            def flush(self) -> None:
                for key, buf in list(self.buffers.items()):
                    if buf:
                        self._handle_line(key, buf)
                        self.buffers[key] = ""

        collector = _Collector()
        jupyter_probe = aup_service._aup()["errors"].TaskCancelledError  # noqa: SLF001
        timeout_classes = (aup_service._aup()["errors"].InferenceTimeoutError,  # noqa: SLF001
                           aup_service._aup()["errors"].InferenceDeadlineError)  # noqa: SLF001
        code = (
            "import json, os, runpy, sys\n"
            f"JOB_ID = {op_id!r}\n"
            f"OP_ROOT = {worker_op_root!r}\n"
            "def _bad_workdir():\n"
            "    payload = {'ok': False, 'completed': False, 'state': 'FAILED',"
            " 'error_code': 'INVALID_WORKDIR',"
            " 'error': '远端 Kernel 工作目录不在预期的受管操作目录下，拒绝执行。',"
            " 'simulated': None}\n"
            "    print('AUP_RESULT ' + json.dumps(payload, ensure_ascii=False,"
            " separators=(',', ':')), flush=True)\n"
            "    raise SystemExit(1)\n"
            "cwd = os.path.abspath(os.getcwd())\n"
            "if os.path.basename(cwd) != JOB_ID or os.path.basename(os.path.dirname(cwd)) != OP_ROOT:\n"
            "    _bad_workdir()\n"
            f"sys.argv = [{worker_name!r}, 'config.json']\n"
            f"runpy.run_path({worker_name!r}, run_name='__main__')\n"
        )
        _mark("execute_worker")
        try:
            _ensure_dispatch("execute_worker")
            remaining_exec = _remaining()
            out["remaining_seconds_at_dispatch"] = round(remaining_exec, 3)
            srv.set_diagnostic_context(stage="execute_worker", target_workdir=op_dir)
            try:
                srv.execute_code(kernel_id, code, timeout=remaining_exec, hard_deadline=soft_deadline,
                                 on_stream=collector.feed, cancel_check=cancel_check,
                                 idle_grace_s=float(getattr(cfg.safety, "kernel_idle_grace_s", 2.5)))
                collector.flush()
            except jupyter_probe:
                out["cancelled"] = True
                out["error_code"] = "CANCELLED"
                out["error_message"] = "已按请求取消远端操作并中断 Kernel；已写入的 .utt_part 保留供安全续传。"
                _diag_fail("execute_worker", "cancel", None, code="CANCELLED", message=out["error_message"])
                try:
                    srv.interrupt_kernel(kernel_id)
                except Exception:  # noqa: BLE001
                    pass
            except timeout_classes as exc:
                out["timeout"] = True
                out["error_code"] = "RUNTIME_LIMIT_REACHED"
                out["error_message"] = ("达到本次操作运行时间上限，已中断远端 Kernel；"
                                        "已保留安全缓存与 .utt_part，不会标记完整。")
                _diag_fail("execute_worker", "timeout", exc, code="RUNTIME_LIMIT_REACHED", message=out["error_message"])
                try:
                    srv.interrupt_kernel(kernel_id)
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                code_name = str(getattr(exc, "code", "") or type(exc).__name__)
                if collector.result is None:
                    message = _safe_text(
                        f"受控实例执行失败（{code_name}）：{getattr(exc, 'message', str(exc))}", 400)
                    _diag_fail("execute_worker", "execute_code", exc,
                               code="REMOTE_EXECUTION_FAILED", message=message)
        except _DeadlineViolation as dl_exc:
            _diag_fail("execute_worker", "execute_worker", dl_exc, code=dl_exc.code, message=dl_exc.message)
            raise
        _mark("collect_results")
        if collector.result is not None and not out["cancelled"] and not out["timeout"]:
            result = dict(collector.result)
            out["result"] = result
            out["ok"] = result.get("ok") is True
            worker_summary = {
                "mode": mode, "ok": out["ok"], "state": str(result.get("state") or ""),
                "error_code": str(result.get("error_code") or ""),
                "cache_state": str(result.get("cache_state") or ""),
                "verification_state": str(result.get("verification_state") or ""),
            }
            diag["worker_result"] = worker_summary
            if out["ok"]:
                out["error_code"] = ""
                out["error_message"] = ""
            else:
                out["error_code"] = str(result.get("error_code") or "REMOTE_OPERATION_FAILED")
                out["error_message"] = _safe_text(result.get("error") or result.get("error_message") or "远端操作失败。", 400)
                worker_stage = _worker_failure_stage(out["error_code"], mode, result)
                diag.update({
                    "failed_stage": worker_stage,
                    "failed_substep": ("worker_context" if str(out["error_code"]).upper() == "INVALID_WORKDIR"
                                       else "worker_result"),
                    "error_code": out["error_code"],
                    "underlying_error_code": str(result.get("error_code") or out["error_code"]),
                    "exception_type": "",
                    "request_sent": True,
                    "retryable": False,
                    "remaining_seconds": round(_remaining(), 3),
                })
        elif out["error_message"] == "" and collector.result is not None:
            result = dict(collector.result)
            out["result"] = result
            out["error_message"] = _safe_text(result.get("error") or out["error_message"], 400)
            diag.setdefault("worker_result", {
                "mode": mode, "ok": False, "state": str(result.get("state") or ""),
                "error_code": str(result.get("error_code") or ""),
            })
        elif collector.result is None and not out["error_code"]:
            diag.setdefault("failed_stage", "execute_worker")
            diag.setdefault("failed_substep", "collect_results")
        return out
    except _DeadlineViolation as dl_exc:
        cancelled_deadline = str(dl_exc.code or "") == "CANCELLED"
        out.update({
            "cancelled": cancelled_deadline,
            "error_code": dl_exc.code,
            "error_message": _safe_text(dl_exc.message, 400),
            "deadline_error_code": "" if cancelled_deadline else dl_exc.code,
        })
        diag.update({
            "failed_stage": diag.get("failed_stage") or "deadline_check",
            "failed_substep": diag.get("failed_substep") or "deadline_check",
            "error_code": dl_exc.code,
            "underlying_error_code": diag.get("underlying_error_code") or dl_exc.code,
            "exception_type": type(dl_exc).__name__,
            "remaining_seconds": 0.0,
            "request_sent": False,
            "retryable": False,
        })
        return out
    finally:
        diag["entered_cleanup"] = True
        if diag.get("current_stage") != "cleanup":
            _mark("cleanup")
        if srv is not None:
            try:
                srv.transport.set_monotonic_deadline(None)
            except Exception:  # noqa: BLE001
                pass
        if kernel_id:
            try:
                srv.delete_kernel(kernel_id, retries=2)
                out["kernel_cleaned"] = True
            except Exception as exc:  # noqa: BLE001
                out["kernel_cleaned"] = False
                out["kernel_cleanup_error"] = _safe_text(f"{type(exc).__name__}: {exc}", 300)
                out["warnings"].append("远端 Kernel 清理失败（可能残留空闲 Kernel，不影响服务器自动关闭流程）。")
        diag["kernel_cleaned"] = bool(out.get("kernel_cleaned"))
        diag["cleanup"] = {
            "kernel_id": kernel_id,
            "kernel_cleaned": bool(out.get("kernel_cleaned")),
            "kernel_cleanup_error": _diag_text(out.get("kernel_cleanup_error") or "", 200),
        }
        out["elapsed_seconds"] = round(max(0.0, _mono_time() - started), 3)
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
