"""v3.4.4 云端模型管理服务层（后端独占：注册表、元数据、兼容性、缓存、预算与受控生命周期）。

安全边界：
- 云端运行模式只来自服务端环境变量（复用 aup_service.runtime_mode）；
- 本版本仅允许本地回环 Mock HF 与本地回环 Mock AUP（HTTP 127.0.0.1/localhost/::1），
  不访问真实 Hugging Face/AUP，不接受前端传入 URL、路径、Token 或白名单；
- 任何可能产生费用的操作（下载/加载验证）复用 aup_service 的一次性 HMAC 费用确认令牌、
  单账户单飞锁与归属检查；页面只读状态/列表/缓存检查绝不启动服务器；
- 注册表与真实缓存分开；验证状态绑定模型+固定 revision+精度+GPU+关键环境；模拟验证
  明确标记 simulated 且永不用于真实云端模式；
- 安全删除只接受本地受管缓存中的固定 revision 快照，经独立哈希/链接/守卫检查，执行后
  以实际缓存检查确认状态并写审计；不删除其他模型/共享 blob。
"""
from __future__ import annotations

from . import cloud_accounts
import copy
import hashlib
import json
import math
import os
import queue
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from . import aup_service, cloud_runtime
from . import cloud_model_live as cm_live
from . import config as backend_config

from utt import aup_settings as utt_aup_settings  # noqa: E402
from utt import cloud_model_cache as cm_cache  # noqa: E402
from utt import cloud_model_compat as cm_compat  # noqa: E402
from utt import cloud_model_deletion as cm_deletion  # noqa: E402
from utt import cloud_model_metadata as cm_metadata  # noqa: E402
from utt import cloud_model_registry as cm_registry  # noqa: E402
from utt import cloud_model_spec as cm_spec  # noqa: E402
from utt.storage import atomic_write_json  # noqa: E402

OP_ACTIVE_STATUSES = ("pending", "running")
OP_TERMINAL_STATUSES = ("completed", "failed", "cancelled", "interrupted")
OP_ALL_STATUSES = OP_ACTIVE_STATUSES + OP_TERMINAL_STATUSES + ("needs_attention",)
STAGE_LABELS = {
    "PREFLIGHT": "费用与资源预检",
    "STARTING_SERVER": "正在启动受控云端实例",
    "WAITING_SERVER": "等待云端实例就绪",
    "CHECKING_CACHE": "检查云端缓存",
    "DOWNLOADING": "云端直接下载权重",
    "VERIFYING_INTEGRITY": "完整性校验与更新缓存",
    "LOADING_MODEL": "加载分词器和模型",
    "LOADING_WEIGHTS": "加载模型权重",
    "MOVING_TO_GPU": "将模型转入显存",
    "RECHECKING_MODEL": "复核加载后的快照身份",
    "RUNNING_INFERENCE": "最小推理验证",
    "STOPPING_SERVER": "自动关闭并确认云端实例",
    "COMPLETED": "已完成",
    "FAILED": "失败",
    "CANCELLED": "已取消",
    "INTERRUPTED": "已中断（保留部分缓存）",
    "NEEDS_ATTENTION": "需人工确认云端关机",
    "DELETING": "删除受管缓存",
}
STATUS_LABELS = {
    "pending": "等待执行",
    "running": "执行中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
    "needs_attention": "需人工处理",
}
KIND_LABELS = {"download": "云端模型下载", "verify": "模型加载与最小推理验证", "delete": "删除云端受管缓存"}
COMPAT_BLOCKING = {
    "INSUFFICIENT_VRAM", "INSUFFICIENT_DISK", "UNSUPPORTED_ARCHITECTURE", "DEPENDENCY_MISSING",
    "REMOTE_CODE_REJECTED", "UNSAFE_WEIGHTS", "GATED_UNSUPPORTED", "PRIVATE_UNSUPPORTED",
    "CONTEXT_EXCEEDS_LIMIT", "UNKNOWN",
}
MAX_CONFIRM_TTL = 600

_LOCK = threading.RLock()
_TASK_REFS: dict[str, dict[str, Any]] = {}
_RUNNING_OPS: set[str] = set()
_OP_THREADS: dict[str, threading.Thread] = {}
_OP_CANCEL_EVENTS: dict[str, threading.Event] = {}
_SHUTDOWN_HOLD_OPS: set[str] = set()
_DELETE_FAULT_STATE: dict[str, Any] = {}

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_SAFE_OP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,79}$")


class CloudModelError(Exception):
    def __init__(self, message: str, *, code: str = "CLOUD_MODEL_ERROR", status: int = 400,
                 errors: list[str] | None = None, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = str(message or "")
        self.code = str(code or "CLOUD_MODEL_ERROR")
        self.status = int(status or 400)
        self.errors = list(errors or [self.message])
        self.extra = dict(extra or {})


def error_payload(exc: CloudModelError) -> dict[str, Any]:
    payload = {
        "ok": False, "detail": exc.message, "errors": exc.errors,
        "error": {"code": exc.code, "message": exc.message},
    }
    payload.update(exc.extra)
    return payload


_REGISTRY_PUBLIC_MESSAGES = {
    "REGISTRY_IO_ERROR": "云端模型注册表暂时无法读取，请稍后重试；主文件与备份均保持不变，未执行任何模型状态修改。",
    "REGISTRY_READ_FAILED": "云端模型注册表暂时无法读取，请稍后重试；主文件与备份均保持不变，未执行任何模型状态修改。",
    "REGISTRY_RECOVERY_FAILED": "云端模型注册表损坏后的安全恢复未完成，已保留原始文件与证据，请稍后重试或人工检查。",
    "REGISTRY_CORRUPT": "云端模型注册表内容损坏且无法从有效备份恢复；已保留原始文件与隔离证据，未返回空模型列表。",
    "REGISTRY_UNSUPPORTED_SCHEMA": "云端模型注册表版本不受当前程序支持，未修改任何注册表文件；请升级程序或人工检查。",
    "REGISTRY_UNSAFE_PATH": "云端模型注册表路径不安全（链接/重解析点或非普通文件），已拒绝读取与修改。",
    "REGISTRY_LOCK_TIMEOUT": "云端模型注册表正被其他操作占用，请稍后重试。",
}


def registry_error_response(exc: cm_registry.RegistryError) -> tuple[dict[str, Any], int]:
    """将注册表读取/恢复错误转换为不泄露路径与堆栈的 API 响应。"""
    code = str(getattr(exc, "code", "REGISTRY_ERROR") or "REGISTRY_ERROR")
    state = str(getattr(exc, "state", "") or "")
    retryable = bool(getattr(exc, "retryable", False))
    if code in {"REGISTRY_IO_ERROR", "REGISTRY_READ_FAILED", "REGISTRY_RECOVERY_FAILED"}:
        status = 503
        retryable = True
    elif code == "REGISTRY_CORRUPT":
        status = 500
        retryable = False
    elif code in {"REGISTRY_UNSUPPORTED_SCHEMA", "REGISTRY_UNSAFE_PATH"}:
        status = 409
        retryable = False
    elif code == "REGISTRY_LOCK_TIMEOUT":
        status = 409
        retryable = True
    elif isinstance(exc, cm_registry.RegistryDefaultPolicyError):
        status = 409
    elif isinstance(exc, cm_registry.RegistryConflictError):
        status = 409
    elif isinstance(exc, cm_registry.RegistryNotFoundError):
        status = 404
    elif isinstance(exc, cm_registry.RegistryValidationError):
        status = 400
    else:
        status = 500
    message = _REGISTRY_PUBLIC_MESSAGES.get(code)
    if message is None:
        if isinstance(exc, (cm_registry.RegistryValidationError, cm_registry.RegistryDefaultPolicyError,
                            cm_registry.RegistryNotFoundError)):
            message = str(exc)
        elif isinstance(exc, cm_registry.RegistryConflictError) and code not in {"REGISTRY_LOCK_TIMEOUT"}:
            message = str(exc)
        else:
            message = "云端模型注册表操作失败（" + code + "），未修改注册表状态。"
    payload = {
        "ok": False, "detail": message, "errors": [message],
        "error": {"code": code, "message": message, "retryable": retryable, "state": state},
        "code": code, "retryable": retryable, "state": state,
    }
    return payload, status


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _round(value: Any, digits: int = 3) -> Any:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


# ---- 积分/数值有限性与范围校验（P2-1：NaN/Inf/字符串异常/布尔/越界一律视为无效） ----
MAX_RATE_PER_MINUTE = 1_000_000.0          # 明显异常的费率上限（模拟/真实费率远低于此值）
MAX_RUNTIME_MINUTES = 240                  # 单次运行时长硬上限（分钟）
MAX_BALANCE_CREDITS = utt_aup_settings.MAX_CREDIT_VALUE  # 异常超大余额上限（超过视为数据不可信）
MAX_ESTIMATED_CREDITS = 1_000_000_000.0    # 异常超大预计费用上限
BALANCE_OBSERVED_MAX_AGE_SECONDS = 300.0   # 余额观测时效（过期视为未知，拒绝付费启动）
BALANCE_OBSERVED_FUTURE_SKEW_SECONDS = 60.0


def _finite_number(value: Any) -> float | None:
    """把 int/float/数值字符串收敛为有限 float；bool、None、空串、NaN/Inf/非数值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 80:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    return None


def _strict_int_in_range(value: Any, *, default: int, minimum: int, maximum: int,
                         label: str, errors: list[str]) -> int:
    """严格解析整数参数：接受整数/整数值 float/整数值字符串；拒绝 bool、非有限、小数与越界。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        errors.append(f"{label} 必须为 {minimum}..{maximum} 的整数。")
        return default
    number: float | None = None
    if isinstance(value, int):
        number = float(value) if minimum <= value <= maximum else None
    elif isinstance(value, float):
        number = value if math.isfinite(value) else None
    elif isinstance(value, str):
        text = value.strip()
        if len(text) <= 40 and re.fullmatch(r"[+-]?\d+", text):
            try:
                number = float(int(text))
            except (ValueError, OverflowError):
                number = None
        elif len(text) <= 40:
            number = _finite_number(text)
    if number is None or not math.isfinite(number) or not float(number).is_integer():
        errors.append(f"{label} 必须为 {minimum}..{maximum} 的整数。")
        return default
    result = int(number)
    if result < minimum or result > maximum:
        errors.append(f"{label} 超出允许范围 {minimum}..{maximum}。")
        return default
    return result


def _parse_observed_at_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        if parsed.tzinfo is not None:
            return float(parsed.timestamp())
        return float(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _balance_freshness_error(observed_at: Any) -> str:
    """余额观测时效校验：缺失/不可解析/过期/明显未来时间均返回拒绝原因，否则空串。"""
    if observed_at is None or (isinstance(observed_at, str) and not observed_at.strip()):
        return "余额观测时间缺失，无法确认余额时效。"
    observed_ts = _parse_observed_at_seconds(observed_at)
    if observed_ts is None:
        return "余额观测时间格式无效，无法确认余额时效。"
    now_ts = time.time()
    age = now_ts - observed_ts
    if age > BALANCE_OBSERVED_MAX_AGE_SECONDS:
        return f"余额观测已过期（{int(age)} 秒前，超过 {int(BALANCE_OBSERVED_MAX_AGE_SECONDS)} 秒时效），请重新读取余额后再预检。"
    if age < -BALANCE_OBSERVED_FUTURE_SKEW_SECONDS:
        return "余额观测时间位于未来，数值不可信。"
    return ""


def _safe_text(value: Any, limit: int = 400) -> str:
    try:
        return aup_service._safe_redact_text(value, limit)
    except Exception:  # noqa: BLE001
        return str(value or "")[:limit]


# ---------------------------------------------------------------------------
# 路径/配置/就绪（只读环境与受管目录）
# ---------------------------------------------------------------------------

def _cloud_root() -> Path:
    path = cloud_accounts.scoped_dir("cloud_models")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise cm_registry.RegistryIOError("无法初始化云端模型存储目录，请稍后重试。",
                                          code="REGISTRY_IO_ERROR", retryable=True,
                                          state=cm_registry.RegistryReadState.IO_ERROR) from exc
    return path


def _ops_dir() -> Path:
    path = cloud_accounts.scoped_dir("cloud_models", "operations")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _audit_path() -> Path:
    return _cloud_root() / "audit.jsonl"


def _protected_paths() -> list[Path]:
    paths: list[Path] = []
    for value in (getattr(backend_config, "WEB_ROOT", ""), getattr(backend_config, "TEMPLATE_DIR", "")):
        if value:
            try:
                paths.append(Path(value).resolve())
            except Exception:  # noqa: BLE001
                pass
    if paths:
        try:
            paths.append(paths[0].parent)
        except Exception:  # noqa: BLE001
            pass
    return paths


def cache_root() -> Path:
    """后端控制的受管缓存根目录（前端不可指定）；拒绝根/Home/工作区根/链接。"""
    raw = os.getenv("UTT_CLOUD_MODEL_CACHE_ROOT", "").strip()
    path = (Path(raw).expanduser() / cloud_accounts.scope()) if raw else (_cloud_root() / "cloud_cache")
    try:
        info = cm_deletion.validate_cache_root(path, protected_paths=_protected_paths(), allow_create=True)
    except cm_deletion.CacheRootSafetyError as exc:
        raise CloudModelError(f"受管缓存根目录配置不安全：{exc}", code="CACHE_ROOT_UNSAFE", status=500) from exc
    if not info.get("ok"):
        raise CloudModelError(info.get("error") or "受管缓存根目录不可用。", code="CACHE_ROOT_UNSAFE", status=500)
    return Path(path).resolve()


def _store() -> cm_registry.RegistryStore:
    return cm_registry.RegistryStore(_cloud_root())


def _validate_loopback_base(raw: str, env_name: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme != "http" or not parsed.hostname or parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        return ""
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    if parsed.port is None:
        return ""
    return text.rstrip("/")


def hf_base_url() -> str:
    """仅允许本地回环 Mock HF；真实外网/非回环地址一律视为未配置。"""
    if aup_service.runtime_mode() != "mock":
        return ""
    return _validate_loopback_base(os.getenv("UTT_HF_MOCK_BASE_URL", ""), "UTT_HF_MOCK_BASE_URL")


def cloud_aup_base_url() -> str:
    if aup_service.runtime_mode() != "mock":
        return ""
    return _validate_loopback_base(os.getenv("UTT_CLOUD_MODEL_AUP_BASE_URL", ""),
                                   "UTT_CLOUD_MODEL_AUP_BASE_URL")


def _execution_mode() -> str:
    """当前云端模型执行模式：disabled / mock / live_offline_substitute / live。"""
    mode = aup_service.runtime_mode()
    if mode == "live":
        st = cm_live.live_state()
        return "live_offline_substitute" if st.get("live") and st.get("offline_substitute") else "live"
    if mode == "mock":
        return "mock"
    return "disabled"


def _registry_runtime_mode() -> str:
    """The disconnected registry is read-only. Never qualify test records for live use."""
    return _execution_mode()


def _is_live_runtime() -> bool:
    return _execution_mode() in {"live", "live_offline_substitute"}


def _is_offline_substitute() -> bool:
    return _execution_mode() == "live_offline_substitute"


def _execution_environment() -> str:
    em = _execution_mode()
    if em == "live_offline_substitute":
        return cm_live.EXECUTION_OFFLINE
    if em == "live":
        return cm_live.EXECUTION_LIVE
    if em == "mock":
        return cm_registry.MOCK_EXECUTION_ENVIRONMENT
    return "disabled"


def _service_simulated() -> bool:
    return _execution_mode() in {"mock", "live_offline_substitute"}


def readiness() -> dict[str, Any]:
    mode = aup_service.runtime_mode()
    token = aup_service.token_configured()
    messages: list[str] = []
    if mode == "live":
        st = cm_live.live_state()
        metadata_ready = bool(st.get("live") and st.get("metadata_ready"))
        paid_ready = bool(metadata_ready and st.get("aup_base_url") and token and st.get("deps_available"))
        offline = bool(st.get("offline_substitute"))
        messages.extend(list(st.get("errors") or []))
        if not token:
            messages.append("未配置服务端环境变量 AUP_API_TOKEN（仅由服务端读取，不返回/记录明文）。")
        if not st.get("deps_available"):
            messages.append("AUP 可选依赖不可用：" + str(st.get("deps_error") or "未知错误"))
        if metadata_ready and not st.get("errors"):
            if offline:
                messages.append("当前为离线替代云端执行环境（offline_substitute_cloud）：通过本地回环 Mock HF/AUP "
                                "复用生产 live 业务调用链进行离线验证；不代表真实云端/真实 GPU 验证，不访问真实网络。")
            else:
                site_desc = st.get("aup_base_url") or "未配置站点（需设置 UTT_AUP_BASE_URL）"
                messages.append(f"真实云端 live 模式：模型仓库仅访问公开元数据/文件；AUP 仅访问服务端配置的受信任站点 "
                                f"{site_desc}；所有付费操作仍需一次性确认令牌与预算/余额校验。")
        execution_environment = str(st.get("execution_environment") or (
            cm_live.EXECUTION_OFFLINE if offline else cm_live.EXECUTION_LIVE))
        simulated = offline
        return {
            "mode": mode, "simulated": simulated,
            "execution_environment": execution_environment,
            "offline_substitute": offline, "live_offline_substitute": offline,
            "live_network_disabled": offline,
            "hf_source_configured": bool(st.get("hf_base_url")),
            "mock_aup_configured": False,
            "token_configured": bool(token),
            "metadata_ready": metadata_ready,
            "paid_operations_ready": paid_ready,
            "ready": paid_ready,
            "local_registry_ready": True,
            "cache_root_configured": bool(os.getenv("UTT_CLOUD_MODEL_CACHE_ROOT", "").strip()) or True,
            "message": " ".join(messages),
            "messages": messages,
            "real_cloud_enabled": bool(paid_ready and not offline),
            "real_huggingface_enabled": bool(metadata_ready and not offline),
        }
    hf = hf_base_url()
    mock_aup = cloud_aup_base_url()
    if mode == "disabled":
        messages.append("云端未启用，仅显示本机登记记录。启用后可读取 AUP 资源与余额。")
    else:
        if not hf:
            messages.append("未配置合法的本地回环 Mock HF 地址 UTT_HF_MOCK_BASE_URL（仅允许 http://127.0.0.1:<port>）。")
        if not mock_aup:
            messages.append("未配置合法的本地回环 Mock AUP 地址 UTT_CLOUD_MODEL_AUP_BASE_URL（仅允许 http://127.0.0.1:<port>）。")
        if not token:
            messages.append("未配置服务端环境变量 AUP_API_TOKEN（仅由服务端读取，不返回/记录明文）。")
    metadata_ready = mode == "mock" and bool(hf)
    paid_ready = mode == "mock" and bool(hf) and bool(mock_aup) and token
    return {
        "mode": mode,
        "simulated": mode == "mock",
        "execution_environment": _execution_environment(),
        "offline_substitute": False, "live_offline_substitute": False,
        "live_network_disabled": True,
        "hf_source_configured": bool(hf),
        "mock_aup_configured": bool(mock_aup),
        "token_configured": bool(token),
        "metadata_ready": metadata_ready,
        "paid_operations_ready": paid_ready,
        "ready": paid_ready,
        "local_registry_ready": True,
        "cache_root_configured": bool(os.getenv("UTT_CLOUD_MODEL_CACHE_ROOT", "").strip()) or True,
        "message": " ".join(messages),
        "messages": messages,
        "real_cloud_enabled": False,
        "real_huggingface_enabled": False,
    }


def _require_metadata_ready() -> None:
    ready = readiness()
    if not ready["metadata_ready"]:
        if ready["mode"] == "live":
            raise CloudModelError("live 云端模型元数据适配器未就绪：" + (ready["message"] or "请检查 live 配置。"),
                                  code="LIVE_NOT_ENABLED", status=503)
        if ready["mode"] != "mock":
            raise CloudModelError("请先在云端模型管理中启用 AUP 云端。",
                                  code="CLOUD_MODEL_SOURCE_NOT_CONFIGURED", status=503)
        raise CloudModelError("未配置合法的本地回环 Mock HF 地址 UTT_HF_MOCK_BASE_URL，无法获取模型元数据。",
                              code="HF_MOCK_NOT_CONFIGURED", status=503)


def _require_paid_ready() -> None:
    ready = readiness()
    if not ready["paid_operations_ready"]:
        if ready["mode"] == "live":
            raise CloudModelError("live 云端模型管理操作未就绪：" + (ready["message"] or "配置缺失"),
                                  code="LIVE_NOT_ENABLED", status=503)
        raise CloudModelError(
            "云端模型服务未就绪：" + (ready["message"] or "请检查服务端配置。"),
            code="CLOUD_MODEL_SERVICE_NOT_CONFIGURED", status=503, extra={"readiness": ready})


# ---------------------------------------------------------------------------
# 回环 HTTP 客户端（不记录/返回 Token、不走系统代理、不访问任意 URL）
# ---------------------------------------------------------------------------

def _error_from_body(body: Any, default_code: str, default_message: str) -> dict[str, str]:
    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            return {"code": str(err.get("code") or default_code),
                    "message": _safe_text(err.get("message") or default_message, 400)}
        if isinstance(err, str) and err:
            return {"code": default_code, "message": _safe_text(err, 400)}
        if body.get("detail"):
            return {"code": default_code, "message": _safe_text(body.get("detail"), 400)}
    return {"code": default_code, "message": default_message}


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(base: str, method: str, path: str, payload: Mapping[str, Any] | None = None, *,
               timeout: float = 10.0, auth: bool = False, max_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
    if not base:
        return {"connected": False, "http_status": 0, "body": {}, "ok": False,
                "error": {"code": "SERVICE_NOT_CONFIGURED", "message": "本地 Mock 服务地址未配置。"}}
    if not path.startswith("/") or ".." in path:
        return {"connected": False, "http_status": 0, "body": {}, "ok": False,
                "error": {"code": "INVALID_PATH", "message": "内部请求路径非法。"}}
    url = base.rstrip("/") + path
    headers = {"Accept": "application/json", "X-UTT-Client": "cloud-model-manager"}
    data = None
    if payload is not None:
        data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if auth:
        token = os.getenv(cloud_accounts.credential_env(), "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener().open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            status = int(response.status)
        if len(raw) > max_bytes:
            return {"connected": True, "http_status": status, "body": {}, "ok": False,
                    "error": {"code": "RESPONSE_TOO_LARGE", "message": "Mock 服务响应超过大小上限。"}}
        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=aup_service._unique_fields) if raw else {}
        except Exception:  # noqa: BLE001
            body = {"raw": raw[:500].decode("utf-8", errors="replace")}
        ok = (200 <= status < 300 and isinstance(body, dict) and body.get("ok", not auth) is True
              and body.get("success", True) is True and not body.get("error") and "raw" not in body)
        error = {} if ok else _error_from_body(body, f"HTTP_{status}", f"Mock 服务返回 HTTP {status}")
        return {"connected": True, "http_status": status, "body": body if isinstance(body, dict) else {}, "ok": ok,
                "error": error}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(max_bytes + 1)
        except Exception:  # noqa: BLE001
            raw = b""
        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=aup_service._unique_fields) if raw else {}
        except Exception:  # noqa: BLE001
            body = {}
        status = int(exc.code)
        return {"connected": True, "http_status": status, "body": body if isinstance(body, dict) else {}, "ok": False,
                "error": _error_from_body(body, f"HTTP_{status}", f"Mock 服务返回 HTTP {status}")}
    except Exception as exc:  # noqa: BLE001
        return {"connected": False, "http_status": 0, "body": {}, "ok": False,
                "error": {"code": "CONNECTION_FAILED",
                          "message": _safe_text(f"无法连接本地回环 Mock 服务（{type(exc).__name__}）；未访问任何外部网络。", 300)}}


def _mock_aup_status_readonly() -> dict[str, Any]:
    base = cloud_aup_base_url()
    if not base:
        return {"reachable": False, "connected": False, "http_status": 0, "data": None,
                "error": {"code": "CLOUD_AUP_NOT_CONFIGURED", "message": "未配置本地回环 Mock AUP 地址。"}}
    resp = _http_json(base, "GET", "/mock-aup/status", timeout=3.0, auth=True)
    reachable = bool(resp["connected"])
    connected = bool(resp["connected"] and resp["ok"] and resp["http_status"] == 200)
    return {"reachable": reachable, "connected": connected, "http_status": resp["http_status"],
            "data": resp["body"] if connected else None,
            "error": {} if connected else (resp["error"] or {"code": "CLOUD_AUP_CONNECTION_FAILED",
                                                             "message": "无法连接本地回环 Mock AUP 服务。"})}


def _aup_status_readonly(runtime_minutes: int = 20) -> dict[str, Any]:
    """按当前运行模式读取云端只读状态：mock 走本地 Mock AUP；live 走生产 AUP 适配器。"""
    if aup_service.runtime_mode() == "live":
        return cm_live.readonly_status(runtime_minutes)
    if aup_service.runtime_mode() == "mock":
        return _mock_aup_status_readonly()
    return {"reachable": False, "connected": False, "data": None,
            "error": {"code": "CLOUD_DISABLED", "message": "云端未启用。"}}


def _gpu_profile_from_status(data: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(data, Mapping):
        return None
    gpu = data.get("gpu") if isinstance(data.get("gpu"), dict) else {}
    env = data.get("environment") if isinstance(data.get("environment"), dict) else {}
    vram = gpu.get("vram_bytes")
    if type(vram) is not int or vram <= 0 or vram > 10 ** 15:
        return None
    available = gpu.get("available_vram_bytes", vram)
    if type(available) is not int or not 0 < available <= vram:
        return None
    count_raw = gpu.get("count")
    gpu_count = count_raw if type(count_raw) is int and 1 <= count_raw <= 1024 else 1
    mode_name = str(data.get("mode") or "").lower()
    exec_env = str(gpu.get("execution_environment") or data.get("execution_environment") or "")
    is_live = mode_name == "live" or exec_env in {cm_live.EXECUTION_LIVE, cm_live.EXECUTION_OFFLINE}
    if isinstance(gpu.get("simulated"), bool):
        simulated = bool(gpu.get("simulated"))
    elif isinstance(env.get("simulated"), bool):
        simulated = bool(env.get("simulated"))
    elif isinstance(data.get("simulated"), bool):
        simulated = bool(data.get("simulated"))
    else:
        simulated = not is_live
    reference_only = bool(gpu.get("reference_only", False))
    source = str(gpu.get("source") or (
        "mock_aup_readonly" if not is_live else
        ("aup_live_offline_substitute_reference" if exec_env == cm_live.EXECUTION_OFFLINE
         else "aup_live_reference_environment")))
    default_name = "AMD Radeon AI PRO R9700（模拟）" if not is_live else "AMD Radeon AI PRO R9700（AUP 资源参考规格）"
    note = str(gpu.get("note") or env.get("note") or (
        "来自本地 Mock AUP 只读状态（模拟资源数据），不代表真实云端 GPU。" if not is_live else
        "来自 AUP 只读状态与历史参考环境规格（Hub 只读接口不返回 GPU/依赖版本实测值）；"
        "不代表真实 GPU 实测。"))
    return {
        "gpu_selection": str(gpu.get("selection") or gpu.get("gpu_selection") or "r9700"),
        "name": str(gpu.get("name") or gpu.get("gpu_name") or default_name),
        "gpu_name": str(gpu.get("gpu_name") or gpu.get("name") or ""),
        "count": gpu_count,
        "vram_bytes": vram, "available_vram_bytes": available,
        "available": bool(gpu.get("available", True)),
        "torch_version": str(env.get("pytorch_version") or env.get("torch_version") or ""),
        "pytorch_version": str(env.get("pytorch_version") or ""),
        "rocm_version": str(env.get("rocm_version") or ""),
        "transformers_version": str(env.get("transformers_version") or ""),
        "source": source,
        "reference_only": reference_only,
        "simulated": simulated,
        "execution_environment": exec_env,
        "observed_at": str(data.get("checked_at") or _now()),
        "note": note,
    }


def _unavailable_gpu_profile(note: str = "未获取当前 GPU 只读信息（Mock AUP 连接失败或未配置），无法可靠判断显存与依赖兼容性。") -> dict[str, Any]:
    return {"source": "unavailable", "reference_only": False, "available": False, "vram_bytes": None,
            "gpu_selection": "", "gpu_name": "", "name": "", "count": 0,
            "pytorch_version": "", "rocm_version": "", "transformers_version": "",
            "observed_at": "", "note": note}


def _disk_free_from_status(data: Mapping[str, Any] | None) -> int | None:
    if not isinstance(data, Mapping):
        return None
    disk = data.get("disk") if isinstance(data.get("disk"), dict) else {}
    value = disk.get("free_bytes")
    return int(value) if type(value) is int and value >= 0 else None


# ---------------------------------------------------------------------------
# Mock HF 元数据获取（只取配置与 Safetensors 头部，不下载权重，不执行代码）
# ---------------------------------------------------------------------------

_HF_ALLOWED_RAW_FILES = (
    "config.json", "tokenizer_config.json", "tokenizer.json", "generation_config.json",
    "model.safetensors.index.json",
)
MAX_METADATA_FILE_BYTES = 2 * 1024 * 1024
MAX_HEADER_RANGE_BYTES = 1024 * 1024


def _hf_request(path: str, *, headers: dict[str, str] | None = None, max_bytes: int = 2 * 1024 * 1024,
                timeout: float = 10.0) -> dict[str, Any]:
    base = hf_base_url()
    if not base:
        return {"ok": False, "http_status": 0, "body": b"", "headers": {},
                "error": {"code": "HF_MOCK_NOT_CONFIGURED", "message": "未配置本地回环 Mock HF 地址。"}}
    if not path.startswith("/") or ".." in path:
        return {"ok": False, "http_status": 0, "body": b"", "headers": {},
                "error": {"code": "INVALID_PATH", "message": "内部请求路径非法。"}}
    request_headers = {"X-UTT-Client": "cloud-model-manager"}
    request_headers.update(headers or {})
    request = urllib.request.Request(base + path, headers=request_headers, method="GET")
    try:
        with _opener().open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            status = int(response.status)
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
        if len(raw) > max_bytes:
            return {"ok": False, "http_status": status, "body": b"", "headers": resp_headers,
                    "error": {"code": "METADATA_TOO_LARGE", "message": "Mock HF 响应超过元数据大小上限。"}}
        if status not in {200, 206}:
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                body = {}
            return {"ok": False, "http_status": status, "body": b"", "headers": resp_headers,
                    "error": _error_from_body(body, f"HF_HTTP_{status}", f"Mock HF 返回 HTTP {status}")}
        return {"ok": True, "http_status": status, "body": raw, "headers": resp_headers, "error": {}}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(1024 * 1024)
        except Exception:  # noqa: BLE001
            raw = b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        return {"ok": False, "http_status": int(exc.code), "body": b"", "headers": {},
                "error": _error_from_body(body, f"HF_HTTP_{exc.code}", f"Mock HF 返回 HTTP {exc.code}")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "http_status": 0, "body": b"", "headers": {},
                "error": {"code": "HF_UNAVAILABLE",
                          "message": _safe_text(f"无法连接本地回环 Mock HF（{type(exc).__name__}）；不会访问真实外网。", 300)}}


def _map_hf_error(err: Mapping[str, Any]) -> CloudModelError:
    code = str(err.get("code") or "HF_ERROR")
    message = str(err.get("message") or "")
    if code in {"GATED_UNSUPPORTED", "GATED_OR_PRIVATE"}:
        return CloudModelError("该模型为受限（gated）模型，需要认证授权；当前仅支持公开模型，暂不支持。",
                               code="GATED_UNSUPPORTED", status=400)
    if code == "PRIVATE_UNSUPPORTED":
        return CloudModelError("该模型为私有（private）模型；当前仅支持公开模型，暂不支持。",
                               code="PRIVATE_UNSUPPORTED", status=400)
    if code == "REVISION_NOT_FOUND":
        return CloudModelError("revision 不存在或无法解析为固定 commit（不会静默改用 main 分支）。",
                               code="REVISION_NOT_FOUND", status=400)
    if code == "MODEL_NOT_FOUND":
        return CloudModelError("Mock HF 中找不到该公开模型仓库。", code="MODEL_NOT_FOUND", status=404)
    if code in {"HF_UNAVAILABLE", "HF_MOCK_NOT_CONFIGURED", "CONNECTION_FAILED"}:
        return CloudModelError(message or "无法连接本地 Mock HF 服务。", code="HF_UNAVAILABLE", status=503)
    if code in {"GATED_UNSUPPORTED_PUBLIC"}:
        return CloudModelError("仅支持公开模型。", code="GATED_UNSUPPORTED", status=400)
    return CloudModelError(message or "Mock HF 元数据请求失败。", code="HF_METADATA_ERROR", status=502)


def fetch_repository_metadata(repository_id: str, requested_revision: str) -> dict[str, Any]:
    """解析固定 revision 并读取元数据（live 走生产 HF 适配器；mock 仅回环 Mock HF）。"""
    _require_metadata_ready()
    if _is_live_runtime():
        return cm_live.fetch_repository_metadata_live(repository_id, requested_revision)
    ref = str(requested_revision or "main").strip()
    path = f"/api/models/{quote(repository_id, safe='/')}/revision/{quote(ref, safe='/')}"
    resp = _hf_request(path, max_bytes=4 * 1024 * 1024)
    if not resp["ok"]:
        raise _map_hf_error(resp["error"])
    try:
        meta = json.loads(resp["body"].decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise CloudModelError("Mock HF 元数据响应不是合法 JSON。", code="HF_METADATA_INVALID", status=502) from exc
    if not isinstance(meta, dict) or not meta.get("ok"):
        raise CloudModelError("Mock HF 元数据响应格式无效。", code="HF_METADATA_INVALID", status=502)
    sha = str(meta.get("sha") or "").strip().lower()
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        raise CloudModelError("无法解析到固定 commit revision（拒绝用可变化的分支名替代）。",
                              code="REVISION_UNRESOLVED", status=502)
    if meta.get("gated"):
        raise CloudModelError("该模型为受限（gated）模型，需要认证授权；当前仅支持公开模型，暂不支持。",
                              code="GATED_UNSUPPORTED", status=400)
    if meta.get("private"):
        raise CloudModelError("该模型为私有（private）模型；当前仅支持公开模型，暂不支持。",
                              code="PRIVATE_UNSUPPORTED", status=400)
    siblings_raw = meta.get("siblings") if isinstance(meta.get("siblings"), list) else []
    siblings: list[dict[str, Any]] = []
    by_path: dict[str, dict[str, Any]] = {}
    for item in siblings_raw:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or item.get("rfilename") or "").strip()
        if not cm_metadata.is_safe_relative_path(rel):
            continue
        size = item.get("size")
        size = int(size) if type(size) is int and size >= 0 else None
        declared_sha = str(item.get("sha256") or "").strip().lower() or None
        if declared_sha and (len(declared_sha) != 64 or any(c not in "0123456789abcdef" for c in declared_sha)):
            declared_sha = None
        entry = {"path": rel, "size": size, "sha256": declared_sha}
        siblings.append(entry)
        by_path.setdefault(rel, entry)
    if len(siblings) > cm_live.HF_METADATA_MAX_FILES:
        raise CloudModelError(
            f"模型仓库文件数量超过元数据检查上限（{len(siblings)} > {cm_live.HF_METADATA_MAX_FILES}），拒绝继续。",
            code="HF_METADATA_TOO_MANY_FILES", status=502)
    raw_files: dict[str, bytes] = {}
    total_metadata_bytes = 0
    for name in _HF_ALLOWED_RAW_FILES:
        entry = by_path.get(name)
        if entry is None:
            continue
        kind = cm_live.metadata_file_kind(name)
        limit_bytes = cm_live.metadata_file_limit(name)
        declared_size = entry.get("size")
        if isinstance(declared_size, int) and declared_size > limit_bytes:
            raise CloudModelError(
                f"元数据文件 {name}（{kind}）声明大小 {declared_size} 字节超过上限 {limit_bytes} 字节，拒绝继续。",
                code="HF_METADATA_FILE_TOO_LARGE", status=502,
                extra={"file": name, "file_type": kind, "declared_bytes": declared_size,
                       "limit_bytes": limit_bytes})
        if isinstance(declared_size, int) and total_metadata_bytes + declared_size > cm_live.HF_METADATA_TOTAL_BYTES_LIMIT:
            raise CloudModelError(
                f"元数据累计声明大小超过上限 {cm_live.HF_METADATA_TOTAL_BYTES_LIMIT} 字节，拒绝继续。",
                code="HF_METADATA_TOTAL_TOO_LARGE", status=502)
        file_path = f"/{quote(repository_id, safe='/')}/resolve/{sha}/{quote(name, safe='/')}"
        file_resp = _hf_request(file_path, max_bytes=limit_bytes)
        if not file_resp["ok"]:
            err_code = file_resp["error"].get("code")
            if err_code == "FILE_NOT_FOUND":
                raise CloudModelError(f"Mock HF 缺少元数据文件 {name}。", code="METADATA_FILE_MISSING", status=502)
            if err_code == "METADATA_TOO_LARGE":
                raise CloudModelError(
                    f"元数据文件 {name}（{kind}）超过大小上限 {limit_bytes} 字节，拒绝继续。",
                    code="HF_METADATA_FILE_TOO_LARGE", status=502,
                    extra={"file": name, "file_type": kind, "limit_bytes": limit_bytes})
            raise _map_hf_error(file_resp["error"])
        raw = file_resp["body"]
        if len(raw) > limit_bytes:
            raise CloudModelError(
                f"元数据文件 {name}（{kind}）实际大小 {len(raw)} 字节超过上限 {limit_bytes} 字节，拒绝继续。",
                code="HF_METADATA_FILE_TOO_LARGE", status=502,
                extra={"file": name, "file_type": kind, "observed_bytes": len(raw),
                       "limit_bytes": limit_bytes})
        if total_metadata_bytes + len(raw) > cm_live.HF_METADATA_TOTAL_BYTES_LIMIT:
            raise CloudModelError(
                f"元数据累计大小超过上限 {cm_live.HF_METADATA_TOTAL_BYTES_LIMIT} 字节，拒绝继续。",
                code="HF_METADATA_TOTAL_TOO_LARGE", status=502)
        total_metadata_bytes += len(raw)
        if entry.get("size") is not None and len(raw) != int(entry["size"]):
            raise CloudModelError(f"元数据文件 {name} 大小与清单不一致，拒绝使用。",
                                  code="METADATA_INTEGRITY_FAILED", status=502)
        if entry.get("sha256") and hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise CloudModelError(f"元数据文件 {name} 哈希与清单不一致，拒绝使用。",
                                  code="METADATA_INTEGRITY_FAILED", status=502)
        raw_files[name] = raw
    # Safetensors 头部（只按 Range 获取前 1 MiB，不下载完整权重）
    expected_shards: list[str] = []
    index_entry = by_path.get("model.safetensors.index.json")
    if index_entry is not None and "model.safetensors.index.json" in raw_files:
        try:
            index_doc = json.loads(raw_files["model.safetensors.index.json"].decode("utf-8"))
            weight_map = index_doc.get("weight_map") if isinstance(index_doc, dict) else None
            if isinstance(weight_map, dict):
                expected_shards = sorted({str(v) for v in weight_map.values()
                                          if cm_metadata.is_safe_relative_path(v)})
        except Exception:  # noqa: BLE001
            expected_shards = []
    if not expected_shards:
        expected_shards = sorted(p for p in by_path if p.lower().endswith(".safetensors"))
    headers: dict[str, bytes] = {}
    for shard in expected_shards:
        if shard not in by_path:
            continue
        header_path = f"/{quote(repository_id, safe='/')}/resolve/{sha}/{quote(shard, safe='/')}"
        hr = _hf_request(header_path, headers={"Range": f"bytes=0-{MAX_HEADER_RANGE_BYTES - 1}"},
                         max_bytes=MAX_HEADER_RANGE_BYTES + 64 * 1024)
        if hr["ok"]:
            headers[shard] = hr["body"]
    canonical_id = str(meta.get("id") or repository_id).strip()
    if cm_spec.validate_repo_id(canonical_id)[0]:
        repository_id = canonical_id
    manifest = {
        "provider": "huggingface", "repository_id": repository_id,
        "requested_revision": ref, "resolved_revision": sha,
        "files": siblings, "raw_files": raw_files, "safetensors_headers": headers,
        "gated": False, "private": False, "metadata_source": "mock_huggingface",
    }
    return {"ok": True, "manifest": manifest, "repository_id": repository_id,
            "resolved_revision": sha, "requested_revision": ref,
            "resolved_from": "commit" if cm_spec.is_commit_sha(ref) else ("default_branch" if ref == "main" else "branch_or_tag"),
            "metadata_source": "mock_huggingface", "simulated": True, "files_count": len(siblings),
            "execution_environment": cm_registry.MOCK_EXECUTION_ENVIRONMENT,
            "offline_substitute": False}


# ---------------------------------------------------------------------------
# 注册表记录与缓存
# ---------------------------------------------------------------------------

def _load_record(model_id: str) -> dict[str, Any]:
    record = _store().get_model(str(model_id or "").strip())
    if record is None:
        raise CloudModelError(f"找不到模型登记：{model_id}", code="MODEL_NOT_FOUND", status=404)
    return record


def _compat_meta_from_record(record: Mapping[str, Any]) -> dict[str, Any]:
    md = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    tokenizer = md.get("tokenizer") if isinstance(md.get("tokenizer"), Mapping) else {}
    has_tok = md.get("has_tokenizer")
    if has_tok is None:
        has_tok = tokenizer.get("present")
    return {
        "architecture": record.get("architecture"), "architectures": record.get("architectures") or [],
        "model_type": record.get("model_type"),
        "architecture_supported": md.get("architecture_supported"),
        "architecture_reason": md.get("architecture_reason") or "",
        "min_transformers_version": md.get("min_transformers_version") or "",
        "requires_remote_code": bool(md.get("requires_remote_code")),
        "auto_map_present": bool(md.get("auto_map_present")),
        "parameter_count": record.get("parameter_count"),
        "weight_format": record.get("weight_format"),
        "weight_bytes": record.get("weight_bytes"),
        "weight_bytes_source": record.get("weight_bytes_source"),
        "recommended_dtype": record.get("recommended_dtype"),
        "required_files": list(record.get("required_files") or []),
        "shards": list(record.get("shards") or []),
        "expected_shards": list(record.get("shards") or []),
        "missing_shards": list(md.get("missing_shards") or []),
        "header_failures": list(md.get("header_failures") or []),
        "safe_weights": md.get("safe_weights"),
        "unsafe_weight_files": list(md.get("unsafe_weight_files") or []),
        "has_tokenizer": has_tok,
        "tokenizer_type": md.get("tokenizer_type") or "",
        "kv_cache_geometry": md.get("kv_cache_geometry") or {},
        "context_limit": record.get("context_limit"),
        "output_limit": record.get("output_limit"),
        "quantization_config": md.get("quantization_config"),
        "gated": bool(md.get("gated")), "private": bool(md.get("private")),
        "warnings": list(record.get("metadata_warnings") or []),
    }


def _cache_manifest(record: Mapping[str, Any]) -> dict[str, Any]:
    return {"required_files": list(record.get("required_files") or [])}


def _live_record_cache_inspection(record: Mapping[str, Any]) -> dict[str, Any]:
    """live 模式读取持久化的云端实际检查结果（不把本地磁盘当成云端缓存）。"""
    state = cm_registry.validate_cache_state(str(record.get("cache_state") or "UNKNOWN"))
    summary = record.get("cache_summary") if isinstance(record.get("cache_summary"), Mapping) else {}
    offline = bool(summary.get("offline_substitute", _is_offline_substitute()))
    source = str(summary.get("source") or "live_remote_ledger")
    summary_exec = str(summary.get("execution_environment") or "")
    issues = list(summary.get("issues") or [])
    if state == "CACHED" and summary_exec and summary_exec != _execution_environment():
        state = "UNKNOWN"
        issues.append(f"最近缓存检查记录来自其他执行环境（{summary_exec}），不能作为当前环境缓存可用依据；"
                      "请在当前环境重新执行下载/检查。")
    inspection: dict[str, Any] = {
        "status": state, "cache_state": state,
        "label": cm_cache.CACHE_STATE_LABELS.get(state, state),
        "checked_at": str(record.get("cache_checked_at") or summary.get("checked_at") or ""),
        "source": source, "simulated": offline,
        "execution_environment": str(summary.get("execution_environment") or _execution_environment()),
        "remote_ledger": True, "authoritative": False,
        "snapshot_exists": bool(summary.get("snapshot_exists", state in {"CACHED", "CORRUPTED"})),
        "missing_files": list(summary.get("missing_files") or []),
        "mismatched_files": list(summary.get("mismatched_files") or []),
        "corrupt_files": list(summary.get("corrupt_files") or []),
        "partial_files": list(summary.get("partial_files") or []),
        "unexpected_files": list(summary.get("unexpected_files") or []),
        "verified_files": list(summary.get("verified_files") or []),
        "issues": issues,
        "warnings": list(summary.get("warnings") or []),
        "disk_usage": dict(summary.get("disk_usage") or {}),
        "files": list(summary.get("files") or []),
        "complete": state == "CACHED",
        "hashes_verified": bool(state == "CACHED"),
        "manifest_digest": str(summary.get("manifest_digest") or record.get("required_files_digest") or ""),
        "note": "来自最近一次云端受控实例实际检查的持久化记录（非本地文件系统，也不代表当前未经重新检查的实时状态）。",
    }
    return inspection


def _inspect_record_cache(record: Mapping[str, Any], *, download_state: str | None = None) -> dict[str, Any]:
    if aup_service.runtime_mode() != "mock":
        return _live_record_cache_inspection(record)
    return cm_cache.inspect_cache(
        cache_root(), record.get("repository_id"), record.get("resolved_revision"),
        _cache_manifest(record), download_state=download_state)


def _update_record_safe(model_id: str, compute_updates: Any) -> dict[str, Any]:
    """带乐观锁重试的局部记录更新（用于后台操作/缓存检查）。"""
    last_error: Exception | None = None
    for _attempt in range(4):
        record = _load_record(model_id)
        updates = compute_updates(dict(record))
        if not updates:
            return record
        try:
            return _store().update_model(model_id, updates,
                                         expected_row_version=int(record.get("row_version") or 1))
        except cm_registry.RegistryConflictError as exc:
            last_error = exc
            time.sleep(0.01)
    if last_error is not None:
        if str(getattr(last_error, "code", "") or "") == "REGISTRY_LOCK_TIMEOUT":
            raise last_error
        raise CloudModelError(str(last_error), code=last_error.code, status=409)
    return _load_record(model_id)


def _persist_cache_inspection(model_id: str, inspection: Mapping[str, Any], *,
                              active_download: bool = False) -> dict[str, Any]:
    status = str(inspection.get("status") or "UNKNOWN")
    checked_at = inspection.get("checked_at") or _now()
    error_text = ""
    if status in {"CORRUPTED", "ERROR"}:
        error_text = "；".join(list(inspection.get("issues") or [])[:2]) or (
            "缓存文件缺失或校验不一致：" + "、".join(list(inspection.get("mismatched_files") or [])[:4]))
        error_text = (error_text + "；请重新下载并重新验证该模型后再使用。")[:1200]
    elif status == "PARTIAL":
        error_text = "缓存不完整：" + "、".join(list(inspection.get("missing_files") or [])[:4])
        error_text = (error_text + "；请继续下载或重新下载并重新验证后再使用。")[:1200]

    def compute(record: dict[str, Any]) -> dict[str, Any]:
        summary_block = {
            "snapshot_exists": inspection.get("snapshot_exists"),
            "missing_files": list(inspection.get("missing_files") or [])[:50],
            "mismatched_files": list(inspection.get("mismatched_files") or [])[:50],
            "corrupt_files": list(inspection.get("corrupt_files") or [])[:50],
            "partial_files": list(inspection.get("partial_files") or [])[:50],
            "unexpected_files": list(inspection.get("unexpected_files") or [])[:50],
            "verified_files": list(inspection.get("verified_files") or [])[:100],
            "issues": list(inspection.get("issues") or [])[:20],
            "warnings": list(inspection.get("warnings") or [])[:20],
            "disk_usage": inspection.get("disk_usage") or {},
            "label": inspection.get("label") or "",
            "last_recorded_state": inspection.get("last_recorded_state") or "",
            "checked_at": checked_at,
            "source": str(inspection.get("source") or ""),
            "execution_environment": str(inspection.get("execution_environment") or _execution_environment()),
            "offline_substitute": bool(inspection.get("offline_substitute", _is_offline_substitute())),
            "manifest_digest": str(inspection.get("manifest_digest") or ""),
            "complete": bool(inspection.get("complete")),
            "integrity_verified": bool(status == "CACHED" and inspection.get("hashes_verified", True)),
            "error_code": str(inspection.get("error_code") or inspection.get("last_error_code") or ""),
        }
        files_view = inspection.get("files")
        if isinstance(files_view, list):
            summary_block["files"] = files_view[:40]
        updates: dict[str, Any] = {
            "cache_state": cm_registry.validate_cache_state(status),
            "cache_checked_at": checked_at,
            "cache_last_error": error_text,
            "cache_summary": summary_block,
        }
        if status != "CACHED":
            reason = f"实际缓存状态变为 {status}，旧验证失效；请重新下载并重新验证。"
            if str(inspection.get("error_code") or ""):
                reason = f"缓存完整性校验失败（{inspection.get('error_code')}），旧验证失效；请重新下载并重新验证。"
            should_invalidate = (record.get("verification_state") in {"VERIFIED", "VERIFYING"}
                                 or bool(record.get("verified_manifest_digest")))
            if should_invalidate:
                cm_registry.invalidate_verification(record, reason)
                updates.update({
                    "verification_state": record.get("verification_state"),
                    "verification_binding": record.get("verification_binding") or "",
                    "verification_level": record.get("verification_level") or "",
                    "verified_manifest": record.get("verified_manifest") or [],
                    "verified_manifest_digest": record.get("verified_manifest_digest") or "",
                    "verified_model_identity": record.get("verified_model_identity") or {},
                    "verification_stale_reason": record.get("verification_stale_reason") or "",
                    "task_ready": False,
                    "last_error": record.get("last_error") or "",
                })
        return updates

    return _update_record_safe(model_id, compute)


def _verification_effective(record: Mapping[str, Any], *, environment: Mapping[str, Any] | None = None,
                            runtime_mode: str | None = None) -> dict[str, Any]:
    state = str(record.get("verification_state") or "UNVERIFIED").upper()
    env = record.get("verification_environment") if isinstance(record.get("verification_environment"), dict) else {}
    summary = record.get("verification_summary") if isinstance(record.get("verification_summary"), dict) else {}
    level = str(record.get("verification_level") or "")
    category = cm_registry.verification_category(env, level=level)
    simulated = category != "real"
    offline = category == "offline_substitute"
    current_ok, reason = cm_registry.verification_is_current(
        record, runtime_mode=runtime_mode, environment=environment,
        dtype=str(record.get("selected_dtype") or "float16"))
    effective = state
    if state == "VERIFIED" and simulated and runtime_mode in {"disabled", "live"}:
        current_ok, reason = False, "缺少真实 GPU 验证记录"
    if state == "VERIFIED" and not current_ok:
        effective = "STALE"
    label = cm_registry.VERIFICATION_STATE_LABELS.get(effective, effective)
    if effective == "VERIFIED":
        if offline:
            label = "离线替代环境验证通过（非真实 GPU，仅离线生产路径验证）"
        elif simulated:
            label = "模拟验证通过（离线 Mock，非真实 GPU 验证）"
        else:
            label = "真实 GPU 验证通过"
    elif effective == "STALE":
        label = "验证已过期/失效" + (f"：{reason}" if reason else "")
    return {
        "state": state, "effective_state": effective, "label": label,
        "simulated": simulated, "real": bool(effective == "VERIFIED" and not simulated
                                              and env.get("attestation") == cm_registry.REAL_VERIFICATION_ATTESTATION),
        "offline_substitute": offline,
        "category": category,
        "execution_environment": str(env.get("execution_environment") or ""),
        "current": bool(state == "VERIFIED" and current_ok),
        "reason": reason,
        "stale_reason": str(record.get("verification_stale_reason") or "") or (reason if effective == "STALE" else ""),
        "environment": env, "timestamp": record.get("verification_timestamp"),
        "metrics": dict(summary.get("metrics") or {}),
        "output_preview": str(summary.get("output_preview") or ""),
        "attestation": env.get("attestation") or summary.get("attestation") or "",
    }


def _format_parameter_count(value: Any) -> str:
    if type(value) is not int or value <= 0:
        return "未知"
    if value >= 1e9:
        return f"{value / 1e9:.2f}B 参数"
    if value >= 1e6:
        return f"{value / 1e6:.1f}M 参数"
    return f"{value} 参数"


def _record_task_ready(record: Mapping[str, Any], cache_state: str, *, environment: Mapping[str, Any] | None = None) -> tuple[bool, str]:
    if aup_service.runtime_mode() == "disabled":
        return False, "请先启用云端"
    if not record.get("enabled", True):
        return False, "模型已停用"
    compat_status = str(record.get("compatibility_state") or "UNKNOWN")
    if compat_status in COMPAT_BLOCKING or compat_status not in {"COMPATIBLE", "COMPATIBLE_PENDING_VERIFICATION", "TIGHT_VRAM"}:
        return False, f"兼容性预检未通过（{compat_status}）"
    if environment is not None:
        issue = _task_capacity_issue(record, environment)
        if issue:
            return False, issue
    runtime_mode = _registry_runtime_mode()
    # mock 模式下使用当前只读环境指纹；live 模式使用已验证记录内绑定的实际云端环境指纹
    env_arg = None if _is_live_runtime() else environment
    verification = _verification_effective(record, environment=env_arg, runtime_mode=runtime_mode)
    if verification["effective_state"] != "VERIFIED":
        return False, verification["label"] or "未通过加载验证"
    if cache_state != "CACHED":
        return False, f"缓存状态为 {cache_state}，需先下载并保持完整"
    return True, ""


def _public_model(record: Mapping[str, Any], *, inspection: Mapping[str, Any] | None = None,
                  include_advanced: bool = False) -> dict[str, Any]:
    rec = dict(record)
    inspection = dict(inspection) if isinstance(inspection, Mapping) else None
    cache_state = str(inspection.get("status") if inspection else rec.get("cache_state") or "UNKNOWN")
    cache_label = cm_cache.CACHE_STATE_LABELS.get(cache_state, cache_state)
    verification = _verification_effective(rec, runtime_mode=_registry_runtime_mode())
    compat = rec.get("compatibility") if isinstance(rec.get("compatibility"), Mapping) else {}
    vram = compat.get("vram") if isinstance(compat.get("vram"), Mapping) else {}
    compat_status = str(rec.get("compatibility_state") or "UNKNOWN")
    task_ready, task_reason = _record_task_ready(rec, cache_state)
    if not task_ready and verification["effective_state"] == "VERIFIED" and cache_state == "CACHED":
        # 只在确实因其他原因不可用时保留原因
        pass
    required_files = list(rec.get("required_files") or [])
    transfer_bytes = 0
    for item in required_files:
        if isinstance(item, Mapping) and item.get("present", True) and type(item.get("size")) is int:
            transfer_bytes += int(item["size"])
    disk_usage = (inspection or {}).get("disk_usage") or (rec.get("cache_summary") or {}).get("disk_usage") or {}
    from .deploy_memory import registered_reference
    cache_actual = disk_usage.get("unique_disk_bytes") if isinstance(disk_usage, Mapping) else None
    result: dict[str, Any] = {
        "model_id": rec.get("model_id"),
        "display_name": rec.get("display_name") or "",
        "provider": rec.get("provider") or "huggingface",
        "repository_id": rec.get("repository_id"),
        "requested_revision": rec.get("requested_revision"),
        "resolved_revision": rec.get("resolved_revision"),
        "revision_short": str(rec.get("resolved_revision") or "")[:12],
        "requested_revision_provided": bool(rec.get("requested_revision_provided")),
        "revision_resolution": dict(rec.get("revision_resolution") or {}),
        "source_type": rec.get("source_type") or "repo_id",
        "metadata_source": rec.get("metadata_source") or "",
        "metadata_fetched_at": rec.get("metadata_fetched_at"),
        "architecture": rec.get("architecture"),
        "architectures": rec.get("architectures") or [],
        "model_type": rec.get("model_type"),
        "parameter_count": rec.get("parameter_count"),
        "parameter_display": _format_parameter_count(rec.get("parameter_count")),
        "weight_format": rec.get("weight_format"),
        "weight_bytes": rec.get("weight_bytes"),
        "weight_bytes_display": cm_compat.human_size(rec.get("weight_bytes")),
        "weight_bytes_source": rec.get("weight_bytes_source") or "",
        "download_transfer_bytes": transfer_bytes,
        "download_transfer_display": cm_compat.human_size(transfer_bytes),
        "recommended_dtype": rec.get("recommended_dtype"),
        "selected_dtype": rec.get("selected_dtype"),
        "dtype_label": _dtype_label(rec.get("selected_dtype")),
        "context_limit": rec.get("context_limit"),
        "output_limit": rec.get("output_limit"),
        "recommended_context_length": rec.get("recommended_context_length"),
        "max_prompt_chars": rec.get("max_prompt_chars"),
        "max_new_tokens": rec.get("max_new_tokens"),
        "purpose": rec.get("purpose") or "",
        "notes": rec.get("notes") or "",
        "lesson_vram_bytes": registered_reference(rec, transfer_bytes),
        "estimated_vram_bytes": rec.get("estimated_vram_bytes"),
        "estimated_vram_gib": vram.get("estimated_total_gib"),
        "estimated_vram_display": (f"{vram.get('estimated_total_gib')} GiB" if vram.get("estimated_total_gib") is not None else "未知"),
        "gpu_vram_gib": vram.get("gpu_vram_gib"),
        "compatibility_state": compat_status,
        "compatibility_label": rec.get("compatibility_label") or cm_compat.STATUS_LABELS.get(compat_status, compat_status),
        "compatibility_detail": rec.get("compatibility_detail") or "",
        "compatibility_checked_at": rec.get("compatibility_checked_at"),
        "cache_namespace": rec.get("cache_namespace"),
        "cache_key": rec.get("cache_key"),
        "cache_state": cm_registry.validate_cache_state(cache_state),
        "cache_label": cache_label,
        "cache_checked_at": rec.get("cache_checked_at"),
        "cache_last_error": rec.get("cache_last_error") or "",
        "cache_actual_bytes": cache_actual,
        "cache_actual_display": cm_compat.human_size(cache_actual) if cache_actual is not None else "未知",
        "cache_expected_files": len([f for f in required_files if f.get("present", True)]),
        "cache_disk_usage": dict(disk_usage) if isinstance(disk_usage, Mapping) else {},
        "missing_files": list((inspection or {}).get("missing_files") or []),
        "mismatched_files": list((inspection or {}).get("mismatched_files") or []),
        "verification_state": verification["effective_state"],
        "verification_raw_state": verification["state"],
        "verification_label": verification["label"],
        "verification_simulated": verification["simulated"],
        "verification_real": verification["real"],
        "verification_offline_substitute": bool(verification.get("offline_substitute")),
        "verification_execution_environment": str(verification.get("execution_environment") or ""),
        "verification_current": verification["current"],
        "verification_timestamp": verification["timestamp"],
        "verification_environment": verification["environment"],
        "verification_metrics": verification["metrics"],
        "verification_output_preview": verification["output_preview"],
        "verification_stale_reason": verification["stale_reason"],
        "verification_records_count": len(rec.get("verification_records") or []),
        "last_sync_time": rec.get("last_sync_time"),
        "last_used_time": rec.get("last_used_time"),
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
        "row_version": rec.get("row_version"),
        "enabled": bool(rec.get("enabled", True)),
        "is_default": bool(rec.get("is_default", False)),
        "allow_auto_download": bool(rec.get("allow_auto_download", False)),
        "last_error": rec.get("last_error") or "",
        "task_ready": bool(task_ready),
        "task_not_ready_reason": task_reason,
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(),
        "cache_inspection_source": str((inspection or {}).get("source") or (rec.get("cache_summary") or {}).get("source") or ""),
        "simulated": _service_simulated(),
    }
    if include_advanced:
        sanitized = cm_registry.sanitize_for_export(rec)
        result["advanced"] = {
            "record": sanitized,
            "metadata": dict(rec.get("metadata") or {}),
            "required_files": required_files,
            "shards": list(rec.get("shards") or []),
            "compatibility": compat,
            "cache_inspection": _public_cache_inspection(inspection) if inspection else None,
            "verification_records": list(rec.get("verification_records") or [])[-10:],
            "verification_summary": dict(rec.get("verification_summary") or {}),
        }
    return result


def _dtype_label(value: Any) -> str:
    return cm_spec.DTYPE_LABELS.get(str(value or ""), str(value or "未知"))


def _public_cache_inspection(inspection: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(inspection, Mapping):
        return None
    out = dict(inspection)
    files = out.get("files")
    if isinstance(files, list) and len(files) > 200:
        out["files"] = files[:200]
        out["files_truncated"] = True
    out.pop("path", None)
    return out


# ---------------------------------------------------------------------------
# 添加/检查/编辑/默认/移除/导入导出
# ---------------------------------------------------------------------------

def _extract_selected_defaults(payload: Mapping[str, Any], analysis: Mapping[str, Any],
                               data: Mapping[str, Any]) -> dict[str, Any]:
    raw = dict(payload or {})
    dtype_raw = raw.get("dtype") if raw.get("dtype") is not None else raw.get("selected_dtype")
    if dtype_raw is None or str(dtype_raw).strip() == "":
        selected_dtype = str(analysis.get("recommended_dtype") or "float16")
    else:
        selected_dtype = str(data.get("selected_dtype") or "float16")
    ctx_raw = raw.get("context_length") if raw.get("context_length") is not None else raw.get("recommended_context_length")
    if ctx_raw is None or str(ctx_raw).strip() == "":
        context_length = int(analysis.get("recommended_context_length") or 4096)
    else:
        context_length = int(data.get("recommended_context_length") or 4096)
    tok_raw = raw.get("max_new_tokens")
    if tok_raw is None or str(tok_raw).strip() == "":
        gen = analysis.get("generation_defaults") if isinstance(analysis.get("generation_defaults"), Mapping) else {}
        candidate = gen.get("max_new_tokens")
        max_new_tokens = int(candidate) if type(candidate) is int and 1 <= candidate <= utt_aup_settings.MAX_NEW_TOKENS_CAP else 4096
    else:
        max_new_tokens = int(data.get("max_new_tokens") or 4096)
    if tok_raw in (None, "") and analysis.get("output_limit"):
        max_new_tokens = min(max_new_tokens, analysis["output_limit"])
    limit = analysis.get("context_limit")
    if type(limit) is int and limit > 0:
        window = min(limit, utt_aup_settings.MAX_TOTAL_TOKENS)
        # Fill omitted defaults only. Explicit input and output are never silently reduced.
        if tok_raw is None or str(tok_raw).strip() == "":
            reserved_input = context_length if ctx_raw not in (None, "") else max(256, window // 2)
            max_new_tokens = min(max_new_tokens, max(1, window - reserved_input))
        if ctx_raw is None or str(ctx_raw).strip() == "":
            context_length = min(context_length, max(256, window - max_new_tokens))
    return {"selected_dtype": selected_dtype, "recommended_context_length": context_length,
            "max_new_tokens": max_new_tokens}


def _sequence_error(context: int, output: int, limit: Any, output_limit: Any = None) -> str:
    if output_limit is not None and (type(output_limit) is not int or output > output_limit):
        return f"最大输出 {output} 超过模型配置声明的输出上限 {output_limit}。"
    if type(limit) is not int or limit <= 0:
        return "未读取到模型总长度，无法核实长输出预算。" if output > utt_aup_settings.LEGACY_OUTPUT_CAP else ""
    window = min(limit, utt_aup_settings.MAX_TOTAL_TOKENS)
    if context + output > window:
        return (f"输入预算 {context} + 最大输出 {output} = {context + output}，超过总长度上限 {window}。"
                f"保留当前输入时，最大输出可填 {max(0, window - context)}。")
    return ""


def _task_capacity_issue(record: Mapping[str, Any], profile: Mapping[str, Any]) -> str:
    """Recheck the entire registered envelope against the current GPU before dispatch."""
    context = record.get("recommended_context_length")
    output = record.get("max_new_tokens")
    if (type(context) is not int or context < 256 or type(output) is not int
            or not 1 <= output <= utt_aup_settings.MAX_NEW_TOKENS_CAP):
        return "模型登记的输入或输出预算无效。"
    error = _sequence_error(context, output, record.get("context_limit"), record.get("output_limit"))
    if error:
        return error
    available = profile.get("available_vram_bytes", profile.get("vram_bytes"))
    if type(available) is not int or available <= 0:
        return "无法核实 GPU 显存预算。"
    estimate = cm_compat.estimate_vram(
        _compat_meta_from_record(record), gpu_profile=dict(profile), dtype=record["selected_dtype"],
        context_length=context, max_new_tokens=output, batch_size=1)
    if estimate["verdict"] not in {"COMPATIBLE", "COMPATIBLE_PENDING_VERIFICATION", "TIGHT_VRAM"}:
        return estimate["verdict_reason"]
    return ""


def _prepare_candidate(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw = dict(payload or {})
    validation = cm_spec.registration_input(raw)
    if not validation["ok"]:
        raise CloudModelError("；".join(validation["errors"]), code="INVALID_MODEL_INPUT",
                              errors=validation["errors"], status=400)
    data = dict(validation["data"])
    meta_resp = fetch_repository_metadata(data["repository_id"], data["requested_revision"])
    if meta_resp.get("repository_id"):
        data["repository_id"] = str(meta_resp["repository_id"])
    manifest = dict(meta_resp["manifest"])
    analysis = cm_metadata.analyze_repository(manifest)
    if analysis.get("gated"):
        raise CloudModelError("该模型为受限（gated）模型，需要认证授权；当前仅支持公开模型，暂不支持。",
                              code="GATED_UNSUPPORTED", status=400)
    if analysis.get("private"):
        raise CloudModelError("该模型为私有（private）模型；当前仅支持公开模型，暂不支持。",
                              code="PRIVATE_UNSUPPORTED", status=400)
    if analysis.get("errors"):
        raise CloudModelError("模型元数据解析失败：" + "；".join(analysis["errors"][:4]),
                              code="METADATA_INVALID", status=400, errors=analysis["errors"])
    defaults = _extract_selected_defaults(raw, analysis, data)
    dtype_ok, dtype, dtype_err = cm_spec.validate_dtype(defaults["selected_dtype"])
    if not dtype_ok:
        raise CloudModelError(dtype_err, code="INVALID_DTYPE", status=400)
    context_length = int(defaults["recommended_context_length"])
    model_ctx = analysis.get("context_limit")
    if type(model_ctx) is int and model_ctx > 0 and context_length > model_ctx:
        raise CloudModelError(
            f"推荐上下文长度 {context_length} 超过模型上限 {model_ctx}（CONTEXT_EXCEEDS_LIMIT）。",
            code="CONTEXT_EXCEEDS_LIMIT", status=400)
    max_new_tokens = int(defaults["max_new_tokens"])
    issue = _sequence_error(context_length, max_new_tokens, model_ctx, analysis.get("output_limit"))
    if issue:
        raise CloudModelError(issue, code="CONTEXT_EXCEEDS_LIMIT", status=400)
    data.update(selected_dtype=dtype, recommended_context_length=context_length, max_new_tokens=max_new_tokens)
    if not raw.get("display_name"):
        data["display_name"] = data["repository_id"].split("/")[-1]
    status_info = _aup_status_readonly()
    profile = _gpu_profile_from_status(status_info.get("data")) if status_info.get("connected") else None
    if profile is None:
        profile = _unavailable_gpu_profile()
    disk_free = _disk_free_from_status(status_info.get("data")) if status_info.get("connected") else None
    compat = cm_compat.evaluate_compatibility(
        analysis, gpu_profile=profile, dtype=dtype, context_length=context_length,
        max_new_tokens=max_new_tokens, batch_size=1, disk_free_bytes=disk_free)
    key = cm_cache.cache_key(data["repository_id"], meta_resp["resolved_revision"])
    namespace = cm_cache.cache_namespace(data["repository_id"], meta_resp["resolved_revision"])
    manifest_digest = cm_cache.compute_manifest_digest(analysis)
    if _is_live_runtime():
        # live：登记时不把本地磁盘当成云端缓存；等待云端受控实例实际下载/检查。
        cache_inspection = {
            "status": "UNKNOWN", "cache_state": "UNKNOWN",
            "label": cm_cache.CACHE_STATE_LABELS.get("UNKNOWN", ""),
            "checked_at": _now(), "snapshot_exists": False,
            "missing_files": [], "mismatched_files": [], "corrupt_files": [], "partial_files": [],
            "unexpected_files": [], "verified_files": [], "issues": ["尚未在云端受控实例中实际检查受管缓存"],
            "warnings": [], "disk_usage": {}, "files": [], "manifest_digest": manifest_digest,
            "manifest_entries": len(analysis.get("required_files") or []),
            "complete": False, "hashes_verified": False,
            "source": "live_remote_check_pending",
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(), "simulated": _service_simulated(),
            "remote_ledger": True, "authoritative": False,
            "note": "live 模式仅在云端受控实例内实际检查缓存；登记阶段未执行云端检查。",
        }
    else:
        root = cache_root()
        cache_inspection = cm_cache.inspect_cache(
            root, data["repository_id"], meta_resp["resolved_revision"],
            {"required_files": analysis.get("required_files") or []})
    record = cm_registry.build_model_record(
        repository_id=data["repository_id"], requested_revision=meta_resp["requested_revision"],
        resolved_revision=meta_resp["resolved_revision"], display_name=data["display_name"],
        provider=data["provider"], source_type=data["source_type"],
        metadata_source=meta_resp["metadata_source"], analysis=analysis, input_data=data,
        compatibility=compat, cache_inspection=cache_inspection, cache_namespace=namespace,
        cache_key=key, required_files_digest=manifest_digest)
    record["requested_revision_provided"] = bool(str(raw.get("revision") or raw.get("requested_revision") or "").strip())
    record["revision_resolution"] = {
        "input": data["requested_revision"], "resolved_revision": meta_resp["resolved_revision"],
        "resolved_from": meta_resp["resolved_from"],
        "note": "分支/标签输入已解析并固定到真实 commit；后续下载/验证/任务只使用该固定 revision。",
    }
    existing = next((item for item in _store().list_models()
                     if str(item.get("repository_id") or "").casefold() == data["repository_id"].casefold()
                     and str(item.get("resolved_revision") or "").lower() == meta_resp["resolved_revision"]), None)
    return {"input": data, "raw": raw, "meta_resp": meta_resp, "analysis": analysis,
            "compatibility": compat, "cache_inspection": cache_inspection, "record": record,
            "duplicate": existing, "status_info": status_info, "gpu_profile": profile,
            "disk_free_bytes": disk_free}


def check_connection(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Probe two independent read-only services without mutating a record or touching a GPU."""
    model_id = str(payload.get("model_id") or "").strip()
    record = _load_record(model_id) if model_id else {}
    raw = {"repository_input": record["repository_id"], "revision": record["resolved_revision"]} if record else {
        "repository_input": payload.get("repository_input"), "revision": payload.get("revision") or "main"}
    parsed = cm_spec.registration_input(raw)
    service = readiness()
    mode = service["mode"]
    simulated = bool(service.get("simulated"))
    result = {"ok": False, "mode": mode, "simulated": simulated, "offline_substitute": service.get("offline_substitute"),
              "checked_at": _now(), "gpu_started": False, "inference_called": False,
              "aup": {"ok": False, "message": "未检查"}, "repository": {"ok": False, "message": "未检查"}}
    if record:
        state = cm_registry.validate_cache_state(str(record.get("cache_state") or "UNKNOWN"))
        result["cache"] = {"label": cm_cache.CACHE_STATE_LABELS.get(state, state),
                           "checked_at": record.get("cache_checked_at") or "", "from_record": True}
    if not parsed["ok"]:
        result["repository"]["message"] = "仓库地址或版本无效，请填写公开仓库 ID 或规范 URL。"
        return result
    if mode == "disabled":
        result["aup"]["message"] = "AUP 未启用，未连接云端。"
        return result
    if not service["token_configured"]:
        result["aup"]["message"] = "服务端未配置 AUP 凭据。"
    else:
        try:
            status = _aup_status_readonly()
            if status.get("connected") is True:
                result["aup"] = {"ok": True, "message": "只读状态查询成功"}
            else:
                code = (status.get("error") or {}).get("code")
                result["aup"]["message"] = ("认证失败，请检查 AUP 凭据。" if code in {"AUTH_FAILED", "UNAUTHORIZED"}
                                           else "状态查询失败，请检查连接和服务配置。")
        except Exception:
            result["aup"]["message"] = "状态查询失败，请检查网络或配置。"
    data = parsed["data"]
    if not service["metadata_ready"]:
        result["repository"]["message"] = "仓库元数据服务未就绪。"
        return result
    try:
        metadata = fetch_repository_metadata(data["repository_id"], data["requested_revision"])
        revision = str(metadata.get("resolved_revision") or "")
        if (not metadata.get("ok") or not cm_spec.is_commit_sha(revision)
                or (cm_spec.is_commit_sha(data["requested_revision"]) and revision != data["requested_revision"].lower())
                or str(metadata.get("repository_id") or "").casefold() != data["repository_id"].casefold()):
            result["repository"]["message"] = "无法核对仓库或固定版本。"
        else:
            result["repository"] = {"ok": True, "message": "公开元数据可读取", "revision": revision}
    except CloudModelError as exc:
        result["repository"]["message"] = {
            "GATED_UNSUPPORTED": "仓库需要授权，当前仅支持公开模型。",
            "PRIVATE_UNSUPPORTED": "仓库为私有，当前仅支持公开模型。",
            "REVISION_UNRESOLVED": "无法解析所选版本。",
        }.get(exc.code, "元数据检查失败，请核对仓库、版本与网络。")
    except Exception:
        result["repository"]["message"] = "元数据检查失败，请核对仓库、版本与网络。"
    result["ok"] = result["aup"]["ok"] and result["repository"]["ok"]
    return result


# A registration preview grants only a local registry write. Keep the checked
# record server-side, never the raw request, credentials or live status response.
_REGISTRATION_TTL = 600
_MAX_REGISTRATION_CHECKS = 32
_registration_clock = time.monotonic
_registration_checks: dict[str, tuple[float, tuple, dict]] = {}
_registration_lock = threading.Lock()


def _registration_scope() -> tuple:
    return (aup_service.owner_id(), str(backend_config.DATA_DIR), _execution_environment(),
            cloud_runtime.revision())


def _remember_registration(candidate: dict) -> str:
    snapshot = copy.deepcopy({k: candidate[k] for k in ("record", "cache_inspection", "compatibility")})
    ref = uuid.uuid4().hex
    scope = _registration_scope()
    with _registration_lock:
        now = _registration_clock()
        for key, (deadline, _, _) in list(_registration_checks.items()):
            if deadline <= now:
                del _registration_checks[key]
        while len(_registration_checks) >= _MAX_REGISTRATION_CHECKS:
            del _registration_checks[next(iter(_registration_checks))]
        _registration_checks[ref] = (now + _REGISTRATION_TTL, scope, snapshot)
    return ref


def _take_registration(payload: Mapping[str, Any]) -> dict:
    # Do not accept a client-supplied manifest, revision, settings or verification
    # state alongside the reference. Never fall back to a fresh remote lookup.
    ref = payload.get("registration_check_id")
    if len(payload) == 1 and isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref):
        scope = _registration_scope()
        with _registration_lock:
            saved = _registration_checks.get(ref)
            if saved and saved[1] == scope:
                del _registration_checks[ref]
                if _registration_clock() < saved[0] and aup_service.runtime_mode() != "disabled":
                    return saved[2]
    raise CloudModelError("本次预检已失效、已使用或云端连接已变化。请重新检查元数据与兼容性后保存。",
                          code="REGISTRATION_CHECK_INVALID", status=409)


def check_model_registration(payload: Mapping[str, Any], *, preview_only: bool = False) -> dict[str, Any]:
    """干跑：校验输入→获取元数据→固定 revision→分析架构/权重→容量与兼容性预检；不保存注册表、不启动 GPU。"""
    candidate = _prepare_candidate(payload)
    compat = candidate["compatibility"]
    analysis = candidate["analysis"]
    record = candidate["record"]
    duplicate = candidate["duplicate"]
    warnings = list(dict.fromkeys(list(analysis.get("warnings") or []) + list(compat.get("warnings") or [])))
    return {
        "ok": True, "dry_run": True, "simulated": _service_simulated(),
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(),
        "repository_id": record["repository_id"],
        "requested_revision": candidate["meta_resp"]["requested_revision"],
        "resolved_revision": record["resolved_revision"],
        "resolved_from": candidate["meta_resp"]["resolved_from"],
        "metadata_source": record["metadata_source"],
        "would_duplicate": duplicate is not None,
        "existing_model_id": duplicate.get("model_id") if duplicate else "",
        "can_save": duplicate is None and not preview_only,
        "registration_check_id": _remember_registration(candidate) if duplicate is None and not preview_only else None,
        "registration_ttl_seconds": _REGISTRATION_TTL,
        "preview": {
            "display_name": record["display_name"], "architecture": record["architecture"],
            "architectures": record["architectures"], "model_type": record["model_type"],
            "parameter_count": record["parameter_count"],
            "parameter_display": _format_parameter_count(record["parameter_count"]),
            "weight_format": record["weight_format"],
            "weight_bytes": record["weight_bytes"],
            "weight_bytes_display": cm_compat.human_size(record["weight_bytes"]),
            "required_files_count": len([f for f in record["required_files"] if f.get("present", True)]),
            "shards": record["shards"],
            "missing_shards": analysis.get("missing_shards") or [],
            "recommended_dtype": record["recommended_dtype"],
            "selected_dtype": record["selected_dtype"],
            "selected_dtype_label": _dtype_label(record["selected_dtype"]),
            "context_limit": record["context_limit"],
            "output_limit": record.get("output_limit"),
            "recommended_context_length": record["recommended_context_length"],
            "max_new_tokens": record["max_new_tokens"],
            "max_prompt_chars": record.get("max_prompt_chars"),
            "cache_state": record["cache_state"],
            "cache_label": cm_cache.CACHE_STATE_LABELS.get(record["cache_state"], record["cache_state"]),
            "compatibility": compat,
            "metadata_warnings": warnings,
            "record_preview": cm_registry.sanitize_for_export(record),
        },
        "warnings": warnings,
        "note": "仅干跑预检，未保存注册表、未启动 GPU、未消耗积分。",
    }


def add_model(payload: Mapping[str, Any]) -> dict[str, Any]:
    # Legacy single-call API clients still receive a full preflight. The web form
    # submits only the opaque id and commits precisely the previewed revision.
    checked = "registration_check_id" in payload
    candidate = _take_registration(payload) if checked else _prepare_candidate(payload)
    record = candidate["record"]
    store = _store()
    try:
        saved = store.add_model(record)
    except cm_registry.RegistryConflictError as exc:
        if str(exc.code or "") == "REGISTRY_LOCK_TIMEOUT":
            # 保留锁超时的 retryable/state，由 API 包装层返回 409 可重试明确错误
            raise
        raise CloudModelError(str(exc), code=exc.code, status=409,
                              extra={"existing_model_id": exc.existing_model_id}) from exc
    except cm_registry.RegistryReadError:
        # 读取/恢复失败保留明确状态与可重试标记，由 API 包装层转换为 503/409 等明确错误
        raise
    except (cm_registry.RegistryValidationError, cm_registry.RegistryError) as exc:
        raise CloudModelError(str(exc), code=getattr(exc, "code", "REGISTRY_ERROR"), status=400) from exc
    store.append_audit("add_model", saved["model_id"], {
        "repository_id": saved["repository_id"], "resolved_revision": saved["resolved_revision"],
        "requested_revision": saved["requested_revision"], "is_default": saved.get("is_default"),
        "metadata_source": saved.get("metadata_source"), "simulated": _service_simulated(),
        "execution_environment": _execution_environment(),
    }, actor=aup_service.owner_id())
    inspection = candidate["cache_inspection"]
    return {"ok": True, "model": _public_model(saved, inspection=inspection, include_advanced=checked),
            "saved_from_check": checked,
            "compatibility": candidate["compatibility"], "simulated": _service_simulated(),
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "metadata_source": saved.get("metadata_source"),
            "note": ("已保存云端模型注册表（登记与下载分离）；尚未启动云端实例、未执行云端下载或消耗积分。"
                     if _is_live_runtime() else
                     "已保存本地注册表（登记与下载分离）；未启动 GPU、未消耗积分。")}


def _registry_summary(records, public_items) -> dict[str, Any]:
    """Counts for the full local registry, independent of filters or a remote status read."""
    counts = {
        "total": len(records),
        "enabled": sum(1 for r in records if r.get("enabled", True)),
        "downloaded": sum(1 for item in public_items if item["cache_state"] == "CACHED"),
        "cached": sum(1 for item in public_items if item["cache_state"] == "CACHED"),
        "not_downloaded": sum(1 for item in public_items if item["cache_state"] == "NOT_DOWNLOADED"),
        "partial": sum(1 for item in public_items if item["cache_state"] == "PARTIAL"),
        "corrupted": sum(1 for item in public_items if item["cache_state"] in {"CORRUPTED", "ERROR", "MISSING"}),
        "verified": sum(1 for item in public_items if item["verification_state"] == "VERIFIED"),
        "verified_simulated": sum(1 for item in public_items if item["verification_state"] == "VERIFIED" and item["verification_simulated"]),
        "verified_offline_substitute": sum(1 for item in public_items if item["verification_state"] == "VERIFIED" and item.get("verification_offline_substitute")),
        "verified_real": sum(1 for item in public_items if item["verification_state"] == "VERIFIED" and item["verification_real"]),
        "task_ready": sum(1 for item in public_items if item["task_ready"]),
        "compatibility_blocked": sum(1 for item in public_items if item["compatibility_state"] in COMPAT_BLOCKING),
        "cache_bytes_used": sum(int((item.get("cache_disk_usage") or {}).get("unique_disk_bytes") or 0) for item in public_items),
    }
    default_record = next((r for r in records if r.get("is_default")), None)
    return {
        "counts": counts,
        "default_model": ({"model_id": default_record.get("model_id"),
                           "display_name": default_record.get("display_name"),
                           "repository_id": default_record.get("repository_id"),
                           "resolved_revision": default_record.get("resolved_revision")}
                          if default_record else None),
    }


def list_models(*, q: str = "", cache_state: str = "", compatibility: str = "", verified: str = "",
                enabled: str = "", sort: str = "updated_at", order: str = "desc") -> dict[str, Any]:
    records = _store().list_models()
    items: list[dict[str, Any]] = []
    for record in records:
        try:
            inspection = _inspect_record_cache(record)
        except Exception as exc:  # noqa: BLE001
            inspection = {"status": "ERROR", "checked_at": _now(), "issues": [_safe_text(exc, 200)],
                          "disk_usage": {}}
        items.append(_public_model(record, inspection=inspection))
    summary = _registry_summary(records, items)
    query = str(q or "").strip().casefold()
    if query:
        items = [item for item in items if query in " ".join(str(item.get(k) or "") for k in (
            "display_name", "repository_id", "architecture", "model_type", "resolved_revision",
            "notes", "purpose", "selected_dtype")).casefold()]
    if cache_state:
        wanted = {part.strip().upper() for part in str(cache_state).split(",") if part.strip()}
        items = [item for item in items if item["cache_state"] in wanted]
    if compatibility:
        wanted_c = {part.strip().upper() for part in str(compatibility).split(",") if part.strip()}
        items = [item for item in items if item["compatibility_state"] in wanted_c]
    if verified:
        want = str(verified).strip().lower()
        if want in {"true", "1", "yes"}:
            items = [item for item in items if item["verification_state"] == "VERIFIED"]
        elif want in {"false", "0", "no"}:
            items = [item for item in items if item["verification_state"] != "VERIFIED"]
        elif want == "simulated":
            items = [item for item in items if item["verification_state"] == "VERIFIED" and item["verification_simulated"]]
        elif want == "real":
            items = [item for item in items if item["verification_state"] == "VERIFIED" and item["verification_real"]]
    if enabled:
        want_e = str(enabled).strip().lower() in {"true", "1", "yes"}
        items = [item for item in items if bool(item["enabled"]) is want_e]

    def sort_key(item: Mapping[str, Any]) -> Any:
        key = str(sort or "updated_at")
        mapping = {
            "name": lambda x: str(x.get("display_name") or "").casefold(),
            "repository": lambda x: str(x.get("repository_id") or "").casefold(),
            "updated_at": lambda x: str(x.get("updated_at") or ""),
            "created_at": lambda x: str(x.get("created_at") or ""),
            "size": lambda x: int(x.get("weight_bytes") or 0),
            "parameters": lambda x: int(x.get("parameter_count") or 0),
            "vram": lambda x: int(x.get("estimated_vram_bytes") or 0),
            "cache": lambda x: str(x.get("cache_state") or ""),
            "verification": lambda x: str(x.get("verification_state") or ""),
            "last_used": lambda x: str(x.get("last_used_time") or ""),
        }
        return mapping.get(key, mapping["updated_at"])(item)

    items.sort(key=sort_key, reverse=str(order or "desc").lower() != "asc")
    return {"ok": True, "items": items, "count": len(items), "total": len(records), **summary,
            "filters": {"q": q, "cache_state": cache_state, "compatibility": compatibility,
                        "verified": verified, "enabled": enabled},
            "sort": {"by": sort, "order": order}, "simulated": _service_simulated(), "generated_at": _now()}


def get_model_detail(model_id: str) -> dict[str, Any]:
    record = _load_record(model_id)
    active_op = _active_op_for_model(model_id)
    if active_op and not _is_live_runtime():
        inspection = cm_cache.inspect_cache(cache_root(), record["repository_id"], record["resolved_revision"],
                                            _cache_manifest(record), download_state="DOWNLOADING")
    else:
        inspection = _inspect_record_cache(record)
    public = _public_model(record, inspection=inspection, include_advanced=True)
    # 最新兼容性复核（只读 GPU 状态；不启动）
    status_info = _aup_status_readonly()
    profile = _gpu_profile_from_status(status_info.get("data")) if status_info.get("connected") else None
    env = profile or _unavailable_gpu_profile()
    compat = cm_compat.evaluate_compatibility(
        _compat_meta_from_record(record), gpu_profile=env,
        dtype=record.get("selected_dtype") or "float16",
        context_length=int(record.get("recommended_context_length") or 4096),
        max_new_tokens=int(record.get("max_new_tokens") or 0), batch_size=1,
        disk_free_bytes=_disk_free_from_status(status_info.get("data")) if status_info.get("connected") else None)
    audit = [item for item in _store().read_audit(100) if str(item.get("model_id") or "") == record["model_id"]][-10:]
    operations = [ _public_operation(op) for op in _list_operation_records(limit=100)
                  if op.get("model_id") == record["model_id"] ][:10]
    return {"ok": True, "model": public, "compatibility_live": compat, "simulated": _service_simulated(),
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "audit_recent": audit, "operations_recent": operations,
            "service": readiness(), "generated_at": _now()}


_EDITABLE_FIELDS = {
    "max_prompt_chars",
    "display_name", "notes", "purpose", "allow_auto_download", "enabled", "is_default",
    "selected_dtype", "dtype", "recommended_context_length", "context_length", "max_new_tokens",
    "expected_row_version",
}


def _apply_update_validation(record: Mapping[str, Any], payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = dict(payload or {})
    immutable_attempts = sorted(k for k in raw if k not in _EDITABLE_FIELDS and k in cm_registry.IMMUTABLE_RECORD_FIELDS)
    if immutable_attempts:
        raise CloudModelError(
            "模型来源/固定 revision/架构等不可修改字段被拒绝：" + "、".join(immutable_attempts),
            code="IMMUTABLE_FIELD", status=400)
    unknown = sorted(k for k in raw if k not in _EDITABLE_FIELDS)
    if unknown:
        raise CloudModelError("包含未知/不允许修改的字段：" + "、".join(unknown), code="UNKNOWN_FIELDS", status=400)
    errors: list[str] = []
    updates: dict[str, Any] = {}
    if "display_name" in raw:
        value = str(raw.get("display_name") or "").strip()
        if not value or len(value) > cm_spec.MAX_DISPLAY_NAME_LEN or any(ord(c) < 32 for c in value):
            errors.append(f"显示名称不能为空且不超过 {cm_spec.MAX_DISPLAY_NAME_LEN} 字符。")
        else:
            updates["display_name"] = value
    if "notes" in raw:
        value = str(raw.get("notes") or "").strip()
        if len(value) > cm_spec.MAX_NOTES_LEN:
            errors.append(f"备注不能超过 {cm_spec.MAX_NOTES_LEN} 字符。")
        else:
            updates["notes"] = value
    if "purpose" in raw:
        value = str(raw.get("purpose") or "").strip()
        if len(value) > cm_spec.MAX_PURPOSE_LEN:
            errors.append(f"用途说明不能超过 {cm_spec.MAX_PURPOSE_LEN} 字符。")
        else:
            updates["purpose"] = value
    for flag in ("allow_auto_download", "enabled", "is_default"):
        if flag in raw:
            if type(raw.get(flag)) is not bool:
                errors.append(f"{flag} 须为布尔值。")
            else:
                updates[flag] = raw[flag]
    if "selected_dtype" in raw or "dtype" in raw:
        dtype_raw = raw.get("selected_dtype") if "selected_dtype" in raw else raw.get("dtype")
        ok, dtype, err = cm_spec.validate_dtype(dtype_raw)
        if not ok:
            errors.append(err)
        else:
            updates["selected_dtype"] = dtype
    if "recommended_context_length" in raw or "context_length" in raw:
        ctx_raw = raw.get("recommended_context_length") if "recommended_context_length" in raw else raw.get("context_length")
        ok, ctx, err = cm_spec.normalize_context_length(ctx_raw)
        if not ok:
            errors.append(err)
        else:
            limit = record.get("context_limit")
            if type(limit) is int and limit > 0 and ctx > limit:
                errors.append(f"推荐上下文长度 {ctx} 超过模型上限 {limit}。")
            else:
                updates["recommended_context_length"] = ctx
    if "max_prompt_chars" in raw:
        chars = raw["max_prompt_chars"]
        if chars is not None and (type(chars) is not int or not 1 <= chars <= 2**53-1):
            errors.append("提示词字符上限须为正整数。")
        else:
            updates["max_prompt_chars"] = chars
    if "max_new_tokens" in raw:
        ok, tok, err = cm_spec.normalize_max_new_tokens(raw.get("max_new_tokens"))
        if not ok:
            errors.append(err)
        else:
            updates["max_new_tokens"] = tok
    if errors:
        raise CloudModelError("模型更新校验失败：" + "；".join(errors), code="INVALID_MODEL_UPDATE",
                              errors=errors, status=400)
    if not updates:
        raise CloudModelError("没有可更新的字段。", code="NO_UPDATE_FIELDS", status=400)
    effective_enabled = updates.get("enabled", record.get("enabled", True))
    effective_default = updates.get("is_default", record.get("is_default", False))
    if effective_default and not effective_enabled:
        raise CloudModelError("停用的模型不能设为默认模型。", code="INVALID_DEFAULT_MODEL", status=400)
    if updates.get("enabled") is False and record.get("is_default") and "is_default" not in updates:
        updates["is_default"] = False
        updates["_default_cleared_by_disable"] = True
    return updates, {}


def update_model(model_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    record = _load_record(model_id)
    updates, _ = _apply_update_validation(record, payload)
    default_cleared = bool(updates.pop("_default_cleared_by_disable", False))
    expected_version = payload.get("expected_row_version") if isinstance(payload, Mapping) else None
    if expected_version is not None:
        try:
            expected_version = int(expected_version)
        except (TypeError, ValueError) as exc:
            raise CloudModelError("expected_row_version 须为整数。", code="INVALID_UPDATE", status=400) from exc
    dtype_changed = "selected_dtype" in updates and updates["selected_dtype"] != record.get("selected_dtype")
    # 重新计算兼容性（只读 + 静态估算）
    new_dtype = updates.get("selected_dtype", record.get("selected_dtype") or "float16")
    new_ctx = updates.get("recommended_context_length", record.get("recommended_context_length") or 4096)
    new_tokens = updates.get("max_new_tokens", record.get("max_new_tokens") or 0)
    issue = _sequence_error(new_ctx, new_tokens, record.get("context_limit"), record.get("output_limit"))
    if issue:
        raise CloudModelError(issue, code="CONTEXT_EXCEEDS_LIMIT", status=400)
    status_info = _aup_status_readonly()
    profile = _gpu_profile_from_status(status_info.get("data")) if status_info.get("connected") else None
    env = profile or _unavailable_gpu_profile()
    compat = cm_compat.evaluate_compatibility(
        _compat_meta_from_record(record), gpu_profile=env, dtype=new_dtype,
        context_length=int(new_ctx), max_new_tokens=int(new_tokens), batch_size=1,
        disk_free_bytes=_disk_free_from_status(status_info.get("data")) if status_info.get("connected") else None)
    now = _now()
    updates.update({
        "compatibility": compat, "compatibility_state": compat["status"],
        "compatibility_label": compat["label"], "compatibility_detail": compat["detail"],
        "compatibility_checked_at": now,
        "estimated_vram_bytes": (compat.get("vram") or {}).get("estimated_total_bytes"),
    })
    if dtype_changed:
        rec_copy = dict(record)
        if rec_copy.get("verification_state") == "VERIFIED":
            cm_registry.invalidate_verification(rec_copy, "推理精度已修改；旧精度验证失效，需重新验证。")
            updates.update({
                "verification_state": rec_copy["verification_state"],
                "verification_binding": rec_copy.get("verification_binding") or "",
                "verification_level": "",
                "task_ready": False,
                "last_error": rec_copy.get("last_error") or "",
            })
    if compat["status"] in COMPAT_BLOCKING and record.get("verification_state") == "VERIFIED":
        rec_copy = dict(record)
        cm_registry.invalidate_verification(rec_copy, f"兼容性预检变为 {compat['status']}，旧验证失效。")
        updates.update({
            "verification_state": rec_copy["verification_state"], "verification_binding": "",
            "verification_level": "", "task_ready": False,
        })
    updates["updated_at"] = now
    if expected_version is not None:
        updates.pop("updated_at", None)
    # 去掉 registry 不允许修改的字段由 update_model 自行处理 row_version/updated_at
    updates.pop("updated_at", None)
    try:
        updated = _store().update_model(model_id, updates, expected_row_version=expected_version,
                                        actor=aup_service.owner_id())
    except cm_registry.RegistryNotFoundError as exc:
        raise CloudModelError(str(exc), code="MODEL_NOT_FOUND", status=404) from exc
    except cm_registry.RegistryConflictError as exc:
        if str(exc.code or "") == "REGISTRY_LOCK_TIMEOUT":
            raise
        raise CloudModelError(str(exc), code=exc.code, status=409) from exc
    except cm_registry.RegistryValidationError as exc:
        raise CloudModelError(str(exc), code=exc.code, status=400) from exc
    inspection = _inspect_record_cache(updated)
    cache_warning = ""
    try:
        updated = _persist_cache_inspection(model_id, inspection)
    except cm_registry.RegistryError:
        # 模型登记字段已提交；后续缓存检查状态写入失败不得反向伪装为“未修改/整笔失败”
        cache_warning = "模型登记已更新，但缓存检查状态未能持久化，请稍后刷新并重试缓存检查。"
    response = {"ok": True, "model": _public_model(updated, inspection=inspection),
                "default_cleared": default_cleared,
                "verification_invalidated": bool(dtype_changed or compat["status"] in COMPAT_BLOCKING),
                "compatibility": compat, "simulated": _service_simulated(),
                "execution_environment": _execution_environment()}
    if cache_warning:
        response["cache_inspection_persisted"] = False
        response["warnings"] = [cache_warning]
        response["cache_inspection_warning"] = cache_warning
    return response


def set_default_model(model_id: str) -> dict[str, Any]:
    try:
        updated = _store().set_default(model_id, actor=aup_service.owner_id())
    except cm_registry.RegistryNotFoundError as exc:
        raise CloudModelError(str(exc), code="MODEL_NOT_FOUND", status=404) from exc
    except cm_registry.RegistryValidationError as exc:
        raise CloudModelError(str(exc), code="INVALID_DEFAULT_MODEL", status=400) from exc
    inspection = _inspect_record_cache(updated)
    return {"ok": True, "model": _public_model(updated, inspection=inspection),
            "simulated": _service_simulated(), "execution_environment": _execution_environment()}


def remove_model(model_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw = dict(payload or {})
    record = _load_record(model_id)
    strategy = str(raw.get("default_strategy") or "").strip().lower()
    guard_reason = _active_reference_reason_for_model(record)
    if guard_reason:
        raise CloudModelError("模型正被运行中的云端任务/操作引用，禁止移除本地登记：" + guard_reason,
                              code="MODEL_IN_USE", status=409)
    inspection_before = _inspect_record_cache(record)
    store = _store()
    try:
        result = store.remove_model(model_id, default_strategy=strategy, actor=aup_service.owner_id())
    except cm_registry.RegistryDefaultPolicyError as exc:
        raise CloudModelError(str(exc), code="DEFAULT_POLICY_REQUIRED", status=409,
                              extra={"requires_default_strategy": True}) from exc
    except cm_registry.RegistryNotFoundError as exc:
        raise CloudModelError(str(exc), code="MODEL_NOT_FOUND", status=404) from exc
    # 确认受管缓存文件没有被触碰（登记移除与文件删除严格分离）
    if _is_live_runtime():
        cache_preserved = True
        still_exists = inspection_before.get("status") not in {"NOT_DOWNLOADED", "UNKNOWN"}
        note = "仅移除注册表登记；未触碰云端受管缓存文件，也不影响其他模型与历史任务配置快照（删除云端文件需另行安全删除）。"
    else:
        cache_root_path = cache_root()
        snap = cm_cache.snapshot_dir(cache_root_path, record["repository_id"], record["resolved_revision"])
        cache_preserved = snap.is_dir() or not cm_cache.repo_dir(cache_root_path, record["repository_id"]).exists()
        still_exists = bool(snap.is_dir())
        note = "仅移除本地注册表登记；云端受管缓存文件保留，不影响其他模型与历史任务配置快照。"
    return {
        "ok": True, "removed_model_id": model_id, "repository_id": record["repository_id"],
        "resolved_revision": record["resolved_revision"], "display_name": record.get("display_name"),
        "was_default": result["was_default"], "default_strategy": result["default_strategy"],
        "default_after": result.get("default_after"),
        "cloud_cache_preserved": True, "cache_files_untouched": bool(cache_preserved),
        "cloud_cache_state_before": inspection_before.get("status"),
        "cloud_cache_still_exists": bool(still_exists),
        "note": note,
        "simulated": _service_simulated(),
        "execution_environment": _execution_environment(),
    }


def check_model_cache(model_id: str) -> dict[str, Any]:
    record = _load_record(model_id)
    active_op = _active_op_for_model(model_id)
    if active_op and not _is_live_runtime():
        inspection = cm_cache.inspect_cache(cache_root(), record["repository_id"], record["resolved_revision"],
                                            _cache_manifest(record), download_state="DOWNLOADING")
        updated = record
    else:
        inspection = _inspect_record_cache(record)
        updated = record if _is_live_runtime() else _persist_cache_inspection(model_id, inspection)
    response = {"ok": True, "model_id": model_id, "cache_state": inspection.get("status"),
                "cache_label": cm_cache.CACHE_STATE_LABELS.get(str(inspection.get("status")), ""),
                "cache_checked_at": inspection.get("checked_at"),
                "inspection": _public_cache_inspection(inspection),
                "model": _public_model(updated, inspection=inspection),
                "download_active": bool(active_op), "simulated": _service_simulated(),
                "execution_environment": _execution_environment(),
                "cache_inspection_source": inspection.get("source") or ""}
    if _is_live_runtime():
        response["authoritative"] = False
        response["note"] = ("live 模式显示最近一次云端受控实例实际检查的持久化结果；重新实际检查缓存需执行受控下载/验证操作"
                            "（需一次性确认令牌）。")
    return response


def preflight_model_compatibility(model_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw = dict(payload or {})
    record = _load_record(model_id)
    dtype = raw.get("dtype") if raw.get("dtype") is not None else record.get("selected_dtype")
    ok, dtype_n, err = cm_spec.validate_dtype(dtype)
    if not ok:
        raise CloudModelError(err, code="INVALID_DTYPE", status=400)
    ctx_raw = raw.get("context_length") if raw.get("context_length") is not None else record.get("recommended_context_length")
    ok, ctx, err = cm_spec.normalize_context_length(ctx_raw)
    if not ok:
        raise CloudModelError(err, code="INVALID_CONTEXT", status=400)
    tok_raw = raw.get("max_new_tokens") if raw.get("max_new_tokens") is not None else record.get("max_new_tokens")
    ok, tokens, err = cm_spec.normalize_max_new_tokens(tok_raw)
    if not ok:
        raise CloudModelError(err, code="INVALID_MAX_TOKENS", status=400)
    try:
        batch = max(1, int(raw.get("batch_size") or 1))
    except (TypeError, ValueError):
        batch = 1
    status_info = _aup_status_readonly()
    profile = _gpu_profile_from_status(status_info.get("data")) if status_info.get("connected") else None
    env = profile or _unavailable_gpu_profile()
    inspection = _inspect_record_cache(record)
    compat = cm_compat.evaluate_compatibility(
        _compat_meta_from_record(record), gpu_profile=env, dtype=dtype_n, context_length=ctx,
        max_new_tokens=tokens, batch_size=batch,
        disk_free_bytes=_disk_free_from_status(status_info.get("data")) if status_info.get("connected") else None)
    return {"ok": True, "model_id": model_id, "compatibility": compat,
            "cache_state": inspection.get("status"),
            "cache_label": cm_cache.CACHE_STATE_LABELS.get(str(inspection.get("status")), ""),
            "gpu_source": env.get("source"), "gpu_connected": bool(status_info.get("connected")),
            "simulated": _service_simulated(), "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "note": "静态兼容性与容量预检（不启动 GPU、不扣费；通过不代表已验证）。"}


# ---------------------------------------------------------------------------
# 只读概览 / 服务状态
# ---------------------------------------------------------------------------

def _overview_server_state(status_info: Mapping[str, Any], ready: Mapping[str, Any]) -> dict[str, Any]:
    if ready.get("mode") == "disabled":
        return {"connected": False, "reachable": False, "state": "disabled", "label": "未查询",
                "running": None, "error": "", "message": "云端未启用，未查询账户实例。"}
    is_live = ready.get("mode") == "live"
    offline = bool(ready.get("offline_substitute"))
    if is_live:
        if not ready.get("hf_source_configured") or not ready.get("metadata_ready"):
            err = status_info.get("error") if isinstance(status_info.get("error"), Mapping) else {}
            return {"connected": False, "reachable": False, "state": "not_configured",
                    "label": "云端服务未就绪", "running": False, "error": str(err.get("message") or ""),
                    "message": "live 云端模型适配器未就绪：" + (ready.get("message") or "配置缺失")}
    elif not ready.get("mock_aup_configured"):
        return {"connected": False, "reachable": False, "state": "not_configured",
                "label": "云端服务未配置", "running": False, "error": "",
                "message": "未配置本地回环 Mock AUP 地址（不会访问真实云端）。"}
    if not status_info.get("connected"):
        err = status_info.get("error") or {}
        message = f"{err.get('code') or 'CONNECTION_FAILED'}：{err.get('message') or '无法连接云端服务。'}"
        return {"connected": False, "reachable": bool(status_info.get("reachable")),
                "state": "connection_failed", "label": "服务连接失败（未启动/不可达）",
                "running": False, "error": message, "message": "无法连接云端服务：" + message}
    data = status_info.get("data") or {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    exec_node = ("离线替代云端（非真实 AUP）" if offline else "AUP 真实云端") if is_live else "本地 Mock 模拟云端"
    if server.get("running") or server.get("running") is True:
        return {"connected": True, "reachable": True, "state": "running",
                "label": f"运行中（{exec_node}实例）",
                "running": True, "error": "",
                "session_id": server.get("session_id"), "operation": server.get("operation"),
                "model_id": server.get("model_id"), "started_at": server.get("started_at"),
                "runtime_minutes": server.get("runtime_minutes"), "max_credits": server.get("max_credits"),
                "ownership_acquired": bool(server.get("ownership_acquired")),
                "stop_alert": bool(server.get("stop_alert")),
                "message": ("云端实例运行中（AUP 账户已有服务器）。" if is_live else "云端实例运行中（模拟）。")}
    if server.get("stop_alert"):
        return {"connected": True, "reachable": True, "state": "stop_failed",
                "label": "关闭未确认（需人工处理）", "running": True, "error": str(server.get("stop_error") or ""),
                "message": "云端服务器关闭未确认，可能仍在运行并持续计费；请执行恢复检查。"}
    return {"connected": True, "reachable": True, "state": "not_started",
            "label": "云服务器未启动（按需启动，不自动创建）", "running": False, "error": "",
            "message": "云服务器当前未启动；打开/刷新页面不会自动启动。",
            "execution_environment": _execution_environment(), "offline_substitute": offline}


def overview() -> dict[str, Any]:
    ready = readiness()
    status_info = {} if ready["mode"] == "disabled" else _aup_status_readonly()
    data = status_info.get("data") if status_info.get("connected") else None
    is_live = ready.get("mode") == "live"
    offline = bool(ready.get("offline_substitute"))
    records = _store().list_models()
    inspections: list[dict[str, Any]] = []
    for record in records:
        try:
            inspections.append(_inspect_record_cache(record))
        except Exception as exc:  # noqa: BLE001
            inspections.append({"status": "ERROR", "issues": [_safe_text(exc, 200)], "disk_usage": {}})
    public_items = [_public_model(record, inspection=insp) for record, insp in zip(records, inspections)]
    summary = _registry_summary(records, public_items)
    counts = summary["counts"]
    ops = _list_operation_records(limit=20)
    active_ops = [_public_operation(op) for op in ops if op.get("status") in OP_ACTIVE_STATUSES or op.get("status") == "needs_attention"]
    active_aup = aup_service.active_run()
    gpu = None
    balance = {"value": None, "known": False, "display": "未知", "observed_at": None, "source": ""}
    rate = {"per_minute": None, "available": False, "source": "", "label": "未知", "unit": "积分/分钟"}
    disk = {"free_bytes": None, "free_gib": None, "known": False}
    environment = {}
    server = _overview_server_state(status_info, ready)
    if data:
        gpu_raw = data.get("gpu") if isinstance(data.get("gpu"), Mapping) else {}
        if gpu_raw:
            _vram = gpu_raw.get("vram_bytes")
            _vram_ok = type(_vram) is int and 0 <= _vram <= 10 ** 15
            gpu = {
                "selection": gpu_raw.get("selection"), "name": gpu_raw.get("name"),
                "gpu_name": gpu_raw.get("gpu_name") or gpu_raw.get("name"),
                "count": gpu_raw.get("count"), "vram_bytes": _vram if _vram_ok else None,
                "vram_gib": gpu_raw.get("vram_gib") if _vram_ok else None,
                "vram_gb": _round(_vram / 1e9, 3) if _vram_ok else None,
                "available": gpu_raw.get("available"), "reason": gpu_raw.get("reason") or "",
                "simulated": bool(gpu_raw.get("simulated", not is_live)),
                "reference_only": bool(gpu_raw.get("reference_only", False)),
                "source": str(gpu_raw.get("source") or ("mock_aup_readonly" if not is_live else "aup_live_reference_environment")),
                "execution_environment": str(gpu_raw.get("execution_environment") or _execution_environment()),
                "note": str(gpu_raw.get("note") or ""),
            }
        bal_raw = data.get("balance") if isinstance(data.get("balance"), Mapping) else {}
        _bal_num = _finite_number(bal_raw.get("value")) if "value" in bal_raw else None
        _bal_unit = ("积分（模拟）" if not is_live else ("积分（离线替代云端只读）" if offline else "积分（AUP 实时只读）"))
        _bal_source = bal_raw.get("source") or ("mock_ledger" if not is_live else "aup_quota_me")
        if _bal_num is not None and 0 <= _bal_num <= MAX_BALANCE_CREDITS:
            balance = {"value": _bal_num, "known": True,
                       "display": f"{_bal_num:g} {_bal_unit}",
                       "observed_at": bal_raw.get("observed_at"), "source": _bal_source}
        elif "value" in bal_raw and bal_raw.get("value") is not None:
            balance = {"value": None, "known": False, "display": "余额数值异常（未知）",
                       "observed_at": bal_raw.get("observed_at"), "source": _bal_source}
        rates_raw = data.get("rates") if isinstance(data.get("rates"), Mapping) else {}
        _rate_num = _finite_number(rates_raw.get("per_minute")) if "per_minute" in rates_raw else None
        _rate_unit = ("模拟积分/分钟" if not is_live else ("积分/分钟（离线替代云端）" if offline else "积分/分钟（AUP 只读）"))
        if (rates_raw.get("available", True) is not False and _rate_num is not None
                and 0 < _rate_num <= MAX_RATE_PER_MINUTE):
            rate = {"per_minute": _rate_num, "available": True,
                    "source": rates_raw.get("source") or ("mock_configured_rate" if not is_live else "aup_quota_rates"),
                    "label": (f"{_rate_num:g} {_rate_unit}" if is_live else f"{_rate_num} {_rate_unit}"),
                    "unit": _rate_unit}
        else:
            rate = {"per_minute": None if _rate_num is None else _rate_num, "available": False,
                    "source": rates_raw.get("source") or "", "label": "费率不可用", "unit": _rate_unit}
        disk_raw = data.get("disk") if isinstance(data.get("disk"), Mapping) else {}
        if type(disk_raw.get("free_bytes")) is int and 0 <= int(disk_raw["free_bytes"]) <= 10 ** 15:
            disk = {"free_bytes": int(disk_raw["free_bytes"]),
                    "free_gib": _round(int(disk_raw["free_bytes"]) / (1024 ** 3), 3), "known": True}
        environment = dict(data.get("environment") or {})
    last_sync_candidates = [str(r.get("last_sync_time") or "") for r in records] + [str(item.get("updated_at") or "") for item in ops]
    last_sync = max([c for c in last_sync_candidates if c], default="")
    if ready["mode"] == "disabled":
        notices = ["启用云端只核对连接，不启动 GPU。下载、加载验证和推理均需另行确认。"]
    elif offline:
        notices = [
            "打开/刷新页面只读取注册表与只读状态，不会自动启动 GPU、不会扣费。",
            "当前为离线替代云端执行环境（offline_substitute_cloud）：通过本地回环 Mock HF/AUP 复用生产 live 业务路径"
            "进行离线验证；不代表真实云端/真实 GPU 验证，不访问真实外网或真实 AUP。",
            "离线替代环境验证通过不会获得真实云端权限；真实 GPU 验证仅在真实 live 环境执行。",
        ]
    elif is_live:
        live_site_label = str(cm_live.live_state().get("aup_base_url") or "未配置站点（需设置 UTT_AUP_BASE_URL）")
        notices = [
            "打开/刷新页面只读取注册表与只读 AUP 状态，不会自动启动 GPU、不会扣费。",
            f"当前为真实云端 live 模式：模型仓库仅访问公开元数据/文件；AUP 仅访问服务端配置的受信任站点 {live_site_label}。",
            "只有真实 GPU 加载并最小推理成功的验证记录才可用于真实云端任务；付费操作仍需一次性确认令牌与预算校验。",
        ]
    else:
        notices = [
            "打开/刷新页面只读取本地注册表与只读 Mock 状态，不会自动启动 GPU、不会扣费。",
            "当前为本地 Mock 模拟模式：GPU、费率、余额、下载/验证/推理结果均为本地模拟，不代表真实云端结果。",
            "模拟验证通过不会获得真实云端权限；真实云端验证需 UTT_AUP_MODE=live 并在真实 GPU 环境执行。",
        ]
    if ready["mode"] != "mock":
        managed_label = "utt_cloud_model_cache"
    else:
        try:
            managed_label = cache_root().name if _cache_root_safe_ok() else "未知"
        except Exception:  # noqa: BLE001
            managed_label = "未知"
    return {
        "ok": True, "generated_at": _now(), "last_sync_time": last_sync,
        "mode": ready["mode"], "execution_mode": _execution_mode(),
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(),
        "simulated": bool(ready["simulated"]),
        "readiness": ready, "service": {
            "provider": "aup_cloud", "configured": bool(ready["paid_operations_ready"]),
            "metadata_configured": bool(ready["metadata_ready"]),
            "mode": ready["mode"], "token_configured": bool(ready["token_configured"]),
            "hf_source_configured": bool(ready["hf_source_configured"]),
            "mock": ready["mode"] == "mock", "message": ready["message"],
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "real_cloud_enabled": bool(ready.get("real_cloud_enabled")),
            "real_huggingface_enabled": bool(ready.get("real_huggingface_enabled")),
        },
        "server": server,
        "gpu": gpu,
        "balance": balance, "rate": rate, "disk": disk,
        "environment": environment,
        **summary,
        "active_operations": active_ops,
        "recent_operations": [_public_operation(op) for op in ops[:5]],
        "active_aup_task": {"active": bool(active_aup and active_aup.get("job_id")),
                            "job_id": (active_aup or {}).get("job_id"),
                            "model_name": (active_aup or {}).get("model_name") or ""},
        "cache": {"managed_root_label": managed_label,
                  "actual_bytes_used": counts["cache_bytes_used"],
                  "display": cm_compat.human_size(counts["cache_bytes_used"]),
                  "source": ("云端受控实例实际检查记录" if _is_live_runtime() else "本地受管缓存实际检查")},
        "safety_notices": notices,
        "logical_model_weight_note": "" if ready["mode"] == "disabled" else (
            "下载与缓存按云端实例检查记录统计，权重按文件大小与 SHA-256 校验。"
            + ("离线替代环境结果不代表真实 GPU 推理验证。" if offline else "") if is_live else
            "Mock 夹具权重载荷为人工小型文件；显示的逻辑权重/显存为按人工参数元数据估算，下载进度使用实际传输字节。"),
    }


def _cache_root_safe_ok() -> bool:
    try:
        cache_root()
        return True
    except CloudModelError:
        return False


# ---------------------------------------------------------------------------
# 任务侧：动态模型白名单/快照/引用（供 runner_bridge 与 aup_service 调用）
# ---------------------------------------------------------------------------

def _active_op_for_model(model_id: str) -> dict[str, Any] | None:
    for op in _list_operation_records(limit=200):
        if op.get("model_id") == model_id and op.get("status") in OP_ACTIVE_STATUSES:
            return op
    return None


def _task_ref_list() -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(item) for item in _TASK_REFS.values()]


def _active_reference_reason_for_model(record: Mapping[str, Any]) -> str:
    model_id = str(record.get("model_id") or "")
    repo = str(record.get("repository_id") or "")
    rev = str(record.get("resolved_revision") or "").lower()
    fatal = str(record.get("compatibility_state") or "UNKNOWN") in COMPAT_BLOCKING
    _ = fatal
    for op in _list_operation_records(limit=200):
        if op.get("status") not in OP_ACTIVE_STATUSES:
            continue
        if (op.get("model_id") == model_id or (str(op.get("repository_id") or "").casefold() == repo.casefold()
                                               and str(op.get("resolved_revision") or "").lower() == rev)):
            return f"云端操作 {op.get('operation_id')}（{op.get('kind')}）正在使用该模型"
    for ref in _task_ref_list():
        if (ref.get("model_id") == model_id or (str(ref.get("repository_id") or "").casefold() == repo.casefold()
                                                and str(ref.get("resolved_revision") or "").lower() == rev)):
            return f"测试任务 {ref.get('job_id')} 正在使用该模型"
    active = aup_service.active_run()
    if active and active.get("job_id"):
        a_model_id = str(active.get("model_id") or "")
        a_name = str(active.get("model_name") or "").casefold()
        a_rev = str(active.get("model_revision") or "").lower()
        if a_model_id == model_id or (a_name == repo.casefold() and (not a_rev or a_rev == rev)):
            return f"AUP 云端任务 {active.get('job_id')} 正在使用该模型"
    return ""


def acquire_task_reference(job_id: str, snapshot: Mapping[str, Any]) -> tuple[bool, str]:
    if not snapshot or snapshot.get("source") != "cloud_model_registry":
        return True, ""
    with _LOCK:
        for existing_id, ref in _TASK_REFS.items():
            if existing_id != job_id and ref.get("model_id") == snapshot.get("model_id"):
                # 单飞锁会进一步拒绝并发付费任务；这里不阻止相同模型的排队前登记，实际启动由 aup_service 锁保护
                pass
        _TASK_REFS[str(job_id)] = {
            "job_id": str(job_id), "kind": "aup_task", "model_id": snapshot.get("model_id"),
            "repository_id": snapshot.get("repository_id"), "resolved_revision": snapshot.get("resolved_revision"),
            "dtype": snapshot.get("selected_dtype"), "acquired_at": _now(),
        }
        return True, ""


def release_task_reference(job_id: str) -> None:
    with _LOCK:
        _TASK_REFS.pop(str(job_id), None)


def _active_refs_for_guard(*, exclude_job_id: str = "") -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for op in _list_operation_records(limit=200):
        if op.get("status") in OP_ACTIVE_STATUSES or op.get("status") == "needs_attention":
            refs.append({"kind": "cloud_" + str(op.get("kind") or "operation"), "model_id": op.get("model_id"),
                         "repository_id": op.get("repository_id"),
                         "resolved_revision": op.get("resolved_revision"),
                         "operation_id": op.get("operation_id")})
    refs.extend(_task_ref_list())
    active = aup_service.active_run()
    if active and active.get("job_id"):
        refs.append({"kind": "aup_task", "job_id": active.get("job_id"),
                     "model_id": active.get("model_id") or "",
                     "repository_id": active.get("model_name") or "",
                     "resolved_revision": active.get("model_revision") or ""})
    if exclude_job_id:
        refs = [r for r in refs if str(r.get("operation_id") or "") != exclude_job_id
                and str(r.get("job_id") or "") != exclude_job_id]
    return refs


def task_allowlist_for_validation() -> list[dict[str, Any]]:
    """返回后端校验/启动 AUP 任务时可用的动态模型白名单（固定 revision+精度+验证环境）。"""
    try:
        records = _store().list_models()
    except Exception:  # noqa: BLE001
        return []
    candidates = [r for r in records if r.get("enabled", True) and r.get("verification_state") == "VERIFIED"]
    if not candidates:
        return []
    mode = aup_service.runtime_mode()
    if mode not in {"mock", "live"}:
        return []
    status_info = _aup_status_readonly()
    if not status_info.get("connected"):
        return []
    profile = _gpu_profile_from_status(status_info.get("data"))
    if not profile:
        return []
    status_data = status_info.get("data") if isinstance(status_info.get("data"), Mapping) else {}
    live = mode == "live"
    offline = _is_offline_substitute()
    reg_mode = _registry_runtime_mode()
    if not live:
        if (status_data.get("environment") or {}).get("simulated") is not True:
            # 非模拟环境不能使用模拟验证记录
            return []
        env_arg: Mapping[str, Any] | None = profile
    else:
        data_exec = str(status_data.get("execution_environment") or "")
        if offline:
            if status_data.get("simulated") is not True or data_exec != cm_live.EXECUTION_OFFLINE:
                return []
        else:
            if status_data.get("simulated") is not False or data_exec != cm_live.EXECUTION_LIVE:
                return []
        env_arg = None
    allowed: list[dict[str, Any]] = []
    for record in candidates:
        ok, _reason = cm_registry.task_usable(
            record, runtime_mode=reg_mode, environment=env_arg,
            dtype=str(record.get("selected_dtype") or "float16"))
        if not ok:
            continue
        if str(record.get("compatibility_state") or "") in COMPAT_BLOCKING or _task_capacity_issue(record, profile):
            continue
        if live:
            inspection = _inspect_record_cache(record)
            if inspection.get("status") != "CACHED":
                continue
            summary = record.get("cache_summary") if isinstance(record.get("cache_summary"), Mapping) else {}
            summary_exec = str(summary.get("execution_environment") or inspection.get("execution_environment") or "")
            if summary_exec and summary_exec != _execution_environment():
                continue
        allowed.append({
            "model_id": record.get("model_id"), "model_name": record.get("repository_id"),
            "context_limit": record.get("context_limit"),
            "output_limit": record.get("output_limit"),
            "recommended_context_length": record.get("recommended_context_length"),
            "max_prompt_chars": record.get("max_prompt_chars"),
            "startup_reserve_seconds": utt_aup_settings.startup_reserve_seconds(record),
            "max_new_tokens": record.get("max_new_tokens"),
            "repository_id": record.get("repository_id"),
            "resolved_revision": record.get("resolved_revision"),
            "selected_dtype": record.get("selected_dtype"),
            "verification_level": record.get("verification_level") or "",
            "verified_manifest_digest": record.get("verified_manifest_digest"),
            "verification_binding": record.get("verification_binding"),
            "verification_timestamp": record.get("verification_timestamp"),
            "verification_simulated": not (reg_mode == "live"),
            "execution_environment": _execution_environment(),
            "attestation": str((record.get("verification_environment") or {}).get("attestation") or ""),
        })
    return allowed


def _legacy_baseline_snapshot() -> dict[str, Any]:
    return {
        "source": "historical_verified_baseline", "model_id": "",
        "display_name": "Qwen2.5-Coder-7B-Instruct（历史固定基线）",
        "provider": "huggingface", "repository_id": utt_aup_settings.VERIFIED_MODEL_NAME,
        "resolved_revision": utt_aup_settings.VERIFIED_MODEL_REVISION,
        "selected_dtype": utt_aup_settings.VERIFIED_DTYPE,
        "verification_level": "historical_baseline",
        "verification_environment": {
            "mode": "historical_reference", "simulated": True,
            "gpu_selection": utt_aup_settings.VERIFIED_GPU_SELECTION,
            "gpu_name": utt_aup_settings.VERIFIED_GPU_NAME,
        },
        "verification_state": "VERIFIED", "legacy": True, "snapshot_at": _now(),
        "note": "沿用历史固定 Qwen 基线兼容能力；不代表当前节点真实测量。",
    }


def _is_explicit_registry_selection(model_id: Any, model_source: Any) -> bool:
    src = str(model_source or "").strip().lower()
    return src in {"cloud_model_registry", "registry", "dynamic", "aup_registry_verified"} or bool(str(model_id or "").strip())


def _is_explicit_legacy_selection(model_id: Any, model_source: Any) -> bool:
    src = str(model_source or "").strip().lower()
    return src in {"legacy_baseline", "legacy", "historical_verified_baseline", "baseline"} \
        and not str(model_id or "").strip()


def task_model_snapshot(model_name: str, resolved_revision: str, dtype: str, *,
                        model_id: str = "", model_source: str = "") -> dict[str, Any] | None:
    """读取任务冻结的模型配置快照。

    v3.5.0：区分“显式选择动态登记模型”与“旧版固定基线”：
    - 提供 ``model_id`` 或 ``model_source=cloud_model_registry`` 时，即使仓库/revision/精度与历史固定
      Qwen 基线完全相同，也优先按注册表 model_id 返回可信动态快照（不进入旧版无清单绑定路径）；
    - 显式 ``model_source=legacy_baseline`` 且未提供 model_id 时，仅当三元组精确匹配历史基线才返回旧版快照；
    - 未提供显式标记时保持历史兼容：三元组等于历史基线 → 旧版快照；否则按注册表三元组查询。
    """
    model = str(model_name or "").strip()
    rev = str(resolved_revision or "").strip().lower()
    dt = str(dtype or "").strip().lower()
    mid = str(model_id or "").strip()
    legacy_triple = (model == utt_aup_settings.VERIFIED_MODEL_NAME
                     and rev == utt_aup_settings.VERIFIED_MODEL_REVISION.lower()
                     and dt == utt_aup_settings.VERIFIED_DTYPE)
    explicit_registry = _is_explicit_registry_selection(mid, model_source)
    explicit_legacy = _is_explicit_legacy_selection(mid, model_source)
    if explicit_legacy:
        return _legacy_baseline_snapshot() if legacy_triple else None
    if not explicit_registry and legacy_triple:
        return _legacy_baseline_snapshot()
    # 注册表读取失败必须向上抛出可识别错误（不得伪装成“模型未登记/无快照”）
    records = _store().list_models()
    if explicit_registry and mid:
        record = next((r for r in records if str(r.get("model_id") or "") == mid), None)
    else:
        record = next((r for r in records
                       if str(r.get("repository_id") or "").casefold() == model.casefold()
                       and str(r.get("resolved_revision") or "").lower() == rev
                       and str(r.get("selected_dtype") or "").lower() == dt), None)
        if record is None and not explicit_registry:
            # 兼容：model 参数直接传 model_id 形式（非显式动态标记，仅在非 legacy 三元组时）
            record = next((r for r in records if r.get("model_id") == model), None)
    if record is None:
        return None
    verification = _verification_effective(record, runtime_mode=_registry_runtime_mode())
    inspection = _inspect_record_cache(record)
    compat = record.get("compatibility") if isinstance(record.get("compatibility"), Mapping) else {}
    live_mode = _is_live_runtime()
    return {
        "source": "cloud_model_registry",
        "model_id": record.get("model_id"),
        "display_name": record.get("display_name"),
        "provider": record.get("provider") or "huggingface",
        "repository_id": record.get("repository_id"),
        "requested_revision": record.get("requested_revision"),
        "resolved_revision": record.get("resolved_revision"),
        "architecture": record.get("architecture"),
        "model_type": record.get("model_type"),
        "parameter_count": record.get("parameter_count"),
        "weight_bytes": record.get("weight_bytes"),
        "weight_format": record.get("weight_format"),
        "selected_dtype": record.get("selected_dtype"),
        "dtype_label": _dtype_label(record.get("selected_dtype")),
        "context_limit": record.get("context_limit"),
        "output_limit": record.get("output_limit"),
        "recommended_context_length": record.get("recommended_context_length"),
        "max_prompt_chars": record.get("max_prompt_chars"),
        "startup_reserve_seconds": utt_aup_settings.startup_reserve_seconds(record),
        "max_new_tokens": record.get("max_new_tokens"),
        "compatibility_state": record.get("compatibility_state"),
        "compatibility_label": record.get("compatibility_label"),
        "estimated_vram_bytes": record.get("estimated_vram_bytes"),
        "estimated_vram_gib": (compat.get("vram") or {}).get("estimated_total_gib")
        if isinstance(compat.get("vram"), Mapping) else None,
        "cache_namespace": record.get("cache_namespace"),
        "cache_key": record.get("cache_key"),
        "cache_state_at_submit": inspection.get("status"),
        "manifest_digest": (record.get("verified_manifest_digest")
                            or record.get("required_files_digest")
                            or cm_cache.compute_manifest_digest(record)),
        "verified_manifest": copy.deepcopy(record.get("verified_manifest") or []),
        "verified_manifest_digest": str(record.get("verified_manifest_digest") or ""),
        "verified_model_identity": copy.deepcopy(record.get("verified_model_identity") or {}),
        "verification_state": verification["effective_state"],
        "verification_level": record.get("verification_level") or "",
        "verification_environment": verification["environment"],
        "verification_timestamp": record.get("verification_timestamp"),
        "verification_binding": record.get("verification_binding"),
        "verification_simulated": verification["simulated"],
        "verification_offline_substitute": bool(verification.get("offline_substitute")),
        "verification_execution_environment": str(verification.get("execution_environment") or ""),
        "verification_metrics": verification["metrics"],
        "verification_label": verification["label"],
        "metadata_source": record.get("metadata_source"),
        "metadata_fetched_at": record.get("metadata_fetched_at"),
        "registry_row_version": record.get("row_version"),
        "snapshot_at": _now(),
        "simulated": _service_simulated(),
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(),
        "note": ("提交时冻结的模型配置快照（live 生产路径；固定 revision/精度/验证环境）；后续登记修改不改变历史任务配置。"
                 if live_mode else
                 "提交时冻结的模型配置快照（固定 revision/精度/验证环境）；后续登记修改不改变历史任务配置。"),
    }


def verify_task_model_ready(model_name: str, resolved_revision: Any, dtype: Any, *,
                            model_id: str = "", model_source: str = "") -> tuple[bool, str]:
    """AUP 任务校验/启动前独立复核：登记存在、启用、验证绑定有效、实际缓存完整、兼容性允许。

    v3.5.0：显式动态选择（model_id / cloud_model_registry）必须先通过注册表复核并走缓存/验证/环境检查，
    即使与历史固定基线同仓库/revision/dtype 也不得提前返回 True；显式旧版选择仅允许历史基线三元组。
    """
    model = str(model_name or "").strip()
    rev = str(resolved_revision or "").strip().lower()
    dt = str(dtype or "").strip().lower()
    mid = str(model_id or "").strip()
    legacy_triple = (model == utt_aup_settings.VERIFIED_MODEL_NAME
                     and rev == utt_aup_settings.VERIFIED_MODEL_REVISION.lower()
                     and dt == utt_aup_settings.VERIFIED_DTYPE)
    explicit_registry = _is_explicit_registry_selection(mid, model_source)
    explicit_legacy = _is_explicit_legacy_selection(mid, model_source)
    if explicit_legacy:
        if legacy_triple:
            return True, ""
        return False, ("显式选择旧版固定模型时仅支持已真实验证的 "
                       f"{utt_aup_settings.VERIFIED_MODEL_NAME} @ {utt_aup_settings.VERIFIED_MODEL_REVISION}"
                       f"（{utt_aup_settings.VERIFIED_DTYPE}）。")
    if not explicit_registry and legacy_triple:
        return True, ""
    service_mode = _execution_mode()
    if service_mode not in {"mock", "live", "live_offline_substitute"}:
        return False, "云端模型服务未启用（UTT_AUP_MODE=disabled），动态登记模型不可用于任务。"
    try:
        store = _store()
    except Exception as exc:  # noqa: BLE001
        return False, f"无法读取云端模型注册表：{_safe_text(exc, 200)}"
    records = store.list_models()
    if explicit_registry and mid:
        record = next((r for r in records if str(r.get("model_id") or "") == mid), None)
        if record is not None and (
                str(record.get("repository_id") or "").casefold() != model.casefold()
                or str(record.get("resolved_revision") or "").lower() != rev
                or str(record.get("selected_dtype") or "").lower() != dt):
            return False, "所选动态模型的注册表记录与任务配置（仓库/revision/精度）不一致，拒绝启动。"
    else:
        record = next((r for r in records
                       if str(r.get("repository_id") or "").casefold() == model.casefold()
                       and str(r.get("resolved_revision") or "").lower() == rev
                       and str(r.get("selected_dtype") or "").lower() == dt), None)
    if record is None:
        return False, (f"模型 {model} @ {rev[:12]}（精度 {dt}）未在云端模型管理中心登记或精度不匹配；"
                       "请先在“云端模型管理”添加登记并完成兼容性/加载验证。")
    if not record.get("enabled", True):
        return False, "模型在云端模型管理中心已停用，不能用于测试任务。"
    compat_state = str(record.get("compatibility_state") or "UNKNOWN")
    if compat_state in COMPAT_BLOCKING:
        return False, f"模型兼容性预检未通过（{compat_state}）：{record.get('compatibility_detail') or ''}"
    status_info = _aup_status_readonly()
    if not status_info.get("connected"):
        err = (status_info.get("error") or {}).get("message") or "无法连接云端只读状态服务"
        return False, "启动前无法读取云端环境只读状态：" + str(err)
    profile = _gpu_profile_from_status(status_info.get("data"))
    if not profile:
        return False, "无法获取云端 GPU 环境信息，拒绝启动动态模型任务。"
    status_data = status_info.get("data") if isinstance(status_info.get("data"), Mapping) else {}
    live = _is_live_runtime()
    reg_mode = _registry_runtime_mode()
    if live:
        data_exec = str(status_data.get("execution_environment") or "")
        if _is_offline_substitute():
            if status_data.get("simulated") is not True or data_exec != cm_live.EXECUTION_OFFLINE:
                return False, "云端只读状态与离线替代执行环境不一致，拒绝启动动态模型任务。"
        else:
            if status_data.get("simulated") is not False or data_exec != cm_live.EXECUTION_LIVE:
                return False, "云端只读状态不是真实 AUP 执行环境，拒绝启动动态模型任务。"
    else:
        if (status_data.get("environment") or {}).get("simulated") is not True:
            return False, "当前只读环境不是 Mock 模拟环境，拒绝使用模拟验证记录。"
    issue = _task_capacity_issue(record, profile)
    if issue:
        return False, issue
    env_arg: Mapping[str, Any] | None = None if live else profile
    ok, reason = cm_registry.task_usable(record, runtime_mode=reg_mode, environment=env_arg, dtype=dt)
    if not ok:
        return False, f"模型未通过可用性检查：{reason}"
    inspection = _inspect_record_cache(record)
    if live:
        summary = record.get("cache_summary") if isinstance(record.get("cache_summary"), Mapping) else {}
        summary_exec = str(summary.get("execution_environment") or inspection.get("execution_environment") or "")
        if summary_exec and summary_exec != _execution_environment():
            return False, ("模型缓存检查记录来自其他执行环境（" + summary_exec +
                           "），不能直接沿用到当前环境；请在当前环境重新下载并验证。")
    if inspection.get("status") != "CACHED":
        return False, (f"模型云端缓存状态为 {inspection.get('status')}（{cm_cache.CACHE_STATE_LABELS.get(str(inspection.get('status')), '')}），"
                       "启动前复核未通过；请先在云端模型管理中完成下载/修复并保持缓存完整。")
    return True, ""


def task_models() -> dict[str, Any]:
    ready = readiness()
    if ready["mode"] == "disabled":
        return {"ok": True, "mode": "disabled", "items": [], "count": 0, "legacy_default": None,
                "default_key": "", "default_source": "", "unavailable_models": [], "unavailable_count": 0,
                "warnings": ["云端未启用，请先在总览或云端模型管理中启用。"],
                "simulated": False, "execution_environment": "disabled", "offline_substitute": False,
                "readiness": ready}
    legacy = task_model_snapshot(utt_aup_settings.VERIFIED_MODEL_NAME,
                                 utt_aup_settings.VERIFIED_MODEL_REVISION,
                                 utt_aup_settings.VERIFIED_DTYPE) or {}
    legacy_item = {
        "source": "legacy", "key": "legacy:qwen", "model_id": "",
        "display_name": "Qwen2.5-Coder-7B-Instruct（历史固定基线）",
        "repository_id": utt_aup_settings.VERIFIED_MODEL_NAME,
        "resolved_revision": utt_aup_settings.VERIFIED_MODEL_REVISION,
        "revision_short": utt_aup_settings.VERIFIED_MODEL_REVISION[:12],
        "selected_dtype": utt_aup_settings.VERIFIED_DTYPE,
        "dtype_label": _dtype_label(utt_aup_settings.VERIFIED_DTYPE),
        "parameter_count": 7_615_616_000, "parameter_display": "7.62B 参数",
        "weight_bytes_display": "约 14.19 GiB（历史基线）",
        "cache_state": "LEGACY", "cache_label": "由历史 AUP 流程管理",
        "verification_state": "VERIFIED",
        "verification_label": "历史已验证基线（兼容沿用；不代表本次真实验证）",
        "verification_simulated": True,
        "compatibility_state": "COMPATIBLE", "compatibility_label": "历史固定基线（单卡 R9700 / FP16）",
        "task_ready": True, "task_not_ready_reason": "",
        "is_default": False, "enabled": True, "allow_auto_download": False,
        "context_limit": 32768, "recommended_context_length": 4096,
        "max_new_tokens": utt_aup_settings.DEFAULT_MAX_NEW_TOKENS,
        "estimated_vram_gib": 16.96,
        "note": "保留 v3.3.7 原有固定 Qwen 模型能力，默认仍可用。",
    }
    items = [legacy_item]
    unavailable: list[dict[str, Any]] = []
    status_info = _aup_status_readonly()
    profile = _gpu_profile_from_status(status_info.get("data")) if status_info.get("connected") else None
    live = _is_live_runtime()
    records = _store().list_models()
    for record in records:
        inspection = _inspect_record_cache(record)
        public = _public_model(record, inspection=inspection)
        verification = _verification_effective(
            record, environment=(None if live else profile),
            runtime_mode=_registry_runtime_mode() if profile else None)
        ready_ok = bool(public["task_ready"])
        reason = public["task_not_ready_reason"]
        if profile is None and ready_ok:
            # 环境只读状态不可用时不能保证动态验证有效
            ready_ok = False
            reason = "无法获取云端只读环境状态"
        if profile is not None:
            ok_task, env_reason = _record_task_ready(record, inspection.get("status"),
                                                     environment=profile)
            if not ok_task:
                ready_ok = False
                reason = env_reason
        item = {
            "source": "registry", "key": f"registry:{record.get('model_id')}",
            "model_id": record.get("model_id"),
            "display_name": record.get("display_name"),
            "repository_id": record.get("repository_id"),
            "resolved_revision": record.get("resolved_revision"),
            "revision_short": str(record.get("resolved_revision") or "")[:12],
            "selected_dtype": record.get("selected_dtype"),
            "dtype_label": _dtype_label(record.get("selected_dtype")),
            "parameter_count": record.get("parameter_count"),
            "parameter_display": public["parameter_display"],
            "weight_bytes_display": public["weight_bytes_display"],
            "cache_state": public["cache_state"], "cache_label": public["cache_label"],
            "verification_state": verification["effective_state"],
            "verification_label": verification["label"],
            "verification_simulated": verification["simulated"],
            "verification_real": verification["real"],
            "verification_offline_substitute": bool(verification.get("offline_substitute")),
            "verification_execution_environment": str(verification.get("execution_environment") or ""),
            "compatibility_state": public["compatibility_state"],
            "compatibility_label": public["compatibility_label"],
            "task_ready": bool(ready_ok), "task_not_ready_reason": reason,
            "is_default": bool(record.get("is_default")), "enabled": bool(record.get("enabled", True)),
            "allow_auto_download": bool(record.get("allow_auto_download", False)),
            "context_limit": record.get("context_limit"),
            "output_limit": record.get("output_limit"),
            "recommended_context_length": record.get("recommended_context_length"),
            "max_new_tokens": record.get("max_new_tokens"),
            "max_prompt_chars": record.get("max_prompt_chars"),
            "output_cap": utt_aup_settings.registered_output_cap(record),
            "startup_reserve_seconds": utt_aup_settings.startup_reserve_seconds(record),
            "estimated_vram_gib": public["estimated_vram_gib"],
            "simulated": _service_simulated(),
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "note": "登记模型：需已验证且缓存完整才可用于任务。",
        }
        if ready_ok:
            items.append(item)
        else:
            unavailable.append({"model_id": item["model_id"], "display_name": item["display_name"],
                                "repository_id": item["repository_id"], "reason": reason,
                                "cache_state": item["cache_state"],
                                "verification_state": item["verification_state"]})
    default_item = next((item for item in items if item["source"] == "registry" and item["is_default"]), None)
    if default_item is None:
        default_item = legacy_item
        legacy_item["is_default"] = True
    warnings: list[str] = []
    if not status_info.get("connected"):
        warnings.append(("无法读取 AUP 状态，暂时无法使用云端模型。"
                         if live else
                         "无法读取本地 Mock AUP 只读状态：动态登记模型暂不可用于任务（历史固定 Qwen 仍可用）。"))
    if live and _is_offline_substitute():
        warnings.append("当前为离线替代云端执行环境：动态模型验证仅标注为离线替代环境（非真实 GPU）；"
                        "不代表真实云端验证通过。")
    if unavailable:
        warnings.append(f"{len(unavailable)} 个登记模型未满足任务前置条件（未验证/缓存不完整/兼容性未通过/已停用）。")
    return {
        "ok": True, "items": items, "count": len(items),
        "generation_tps_floor": utt_aup_settings.GENERATION_TPS_FLOOR,
        "startup_reserve_seconds": utt_aup_settings.MIN_STARTUP_SECONDS,
        "reserve_download_seconds": utt_aup_settings.RESERVE_DOWNLOAD_SECONDS,
        "legacy_default": legacy_item,
        "default_key": default_item["key"],
        "default_source": default_item["source"],
        "unavailable_models": unavailable,
        "unavailable_count": len(unavailable),
        "warnings": warnings,
        "mode": ready["mode"], "simulated": _service_simulated(),
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(),
        "readiness": ready,
        "note": "动态云端模型来自云端模型注册表；未验证模型不会出现在可提交列表中，后端另有独立白名单校验。",
    }


def export_models() -> dict[str, Any]:
    manifest = _store().export_manifest()
    manifest["simulated"] = _service_simulated()
    manifest["execution_environment"] = _execution_environment()
    return manifest


def import_models(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw = dict(payload or {})
    manifest = raw.get("manifest") if isinstance(raw.get("manifest"), Mapping) else raw
    try:
        result = _store().import_manifest(manifest, dry_run=bool(raw.get("dry_run")))
    except cm_registry.RegistryValidationError as exc:
        raise CloudModelError(str(exc), code="IMPORT_INVALID", status=400) from exc
    result["ok"] = not result.get("errors")
    result["simulated"] = _service_simulated()
    result["execution_environment"] = _execution_environment()
    return result


# ---------------------------------------------------------------------------
# 费用预检（只读；不启动服务器）、一次性确认令牌与操作台账
# ---------------------------------------------------------------------------

def _normalize_paid_options(body: Mapping[str, Any]) -> dict[str, int]:
    raw = dict(body or {})
    errors: list[str] = []
    runtime = _strict_int_in_range(raw.get("runtime_minutes", 20), default=20, minimum=1,
                                    maximum=MAX_RUNTIME_MINUTES, label="runtime_minutes", errors=errors)
    if _is_live_runtime() and (raw.get("max_credits") is None or not str(raw["max_credits"]).strip()):
        errors.append("请先填写本次积分上限，真实云端不使用默认预算。")
    fallback = utt_aup_settings.DEFAULT_MAX_CREDITS  # Offline compatibility only.
    max_credits = _strict_int_in_range(raw.get("max_credits"), default=fallback, minimum=1,
                                       maximum=MAX_BALANCE_CREDITS, label="max_credits", errors=errors)
    if errors:
        raise CloudModelError("费用预检参数无效：" + "；".join(errors), code="INVALID_BUDGET_OPTIONS",
                              errors=errors, status=400)
    return {"runtime_minutes": int(runtime), "max_credits": int(max_credits)}


def _require_safe_launch(trigger: str) -> None:
    from . import gpu_launch_guard
    status = gpu_launch_guard.paid_status(trigger)
    if status.get("blocked") is not False:
        raise CloudModelError(status.get("message") or "账号启动安全状态未知。", status=409,
                              code="GPU_LAUNCH_GUARD_BLOCKED")


def _active_cloud_guard() -> str:
    _require_safe_launch("cloud_model_preflight")
    active = aup_service.active_run()
    if active and active.get("job_id"):
        return f"同一 AUP 账户已有云端任务/操作正在执行（{active.get('job_id')}）"
    with _LOCK:
        if _RUNNING_OPS:
            return f"云端操作 {sorted(_RUNNING_OPS)[0]} 正在执行"
    for op in _list_operation_records(limit=200):
        if op.get("status") in OP_ACTIVE_STATUSES:
            return f"云端操作 {op.get('operation_id')} 尚在执行中"
    return ""


def _plan_fingerprint(plan: Mapping[str, Any]) -> str:
    gpu = plan.get("gpu") if isinstance(plan.get("gpu"), Mapping) else {}
    material = {
        "v": 1, "kind": plan.get("kind"), "model_id": plan.get("model_id"),
        "repository_id": plan.get("repository_id"), "resolved_revision": plan.get("resolved_revision"),
        "requested_revision": plan.get("requested_revision"),
        "dtype": plan.get("dtype"), "context_length": plan.get("context_length"),
        "max_new_tokens": plan.get("max_new_tokens"),
        "runtime_minutes": plan.get("runtime_minutes"), "max_credits": plan.get("max_credits"),
        "estimated_max_credits": plan.get("estimated_max_credits"),
        "rate_per_minute": plan.get("rate_per_minute"), "rate_source": plan.get("rate_source"),
        "balance": plan.get("balance"),
        # 注意：余额观测时间戳不进入令牌指纹；时效性在预检与执行前分别按当前只读状态严格校验，
        # 若把秒级 observed_at 绑定指纹，用户在确认页停留跨秒后令牌会无故失效（P2-1 修复）。
        "gpu_selection": gpu.get("gpu_selection"), "gpu_count": gpu.get("count"),
        "gpu_name": gpu.get("name"), "gpu_vram_bytes": gpu.get("vram_bytes"),
        "server_running": bool(plan.get("server_running")),
        "already_cached": bool(plan.get("already_cached")),
        "verify_existing_cache_only": plan.get("verify_existing_cache_only") is True,
        "cache_state": plan.get("cache_state"),
        "manifest_digest": plan.get("manifest_digest"),
        "owner_id": plan.get("owner_id"), "mode": aup_service.runtime_mode(),
        "execution_environment": _execution_environment(),
        "service_mode": _execution_mode(),
        "offline_substitute": _is_offline_substitute(),
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compat_public(compat: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(compat, Mapping):
        return None
    vram = compat.get("vram") if isinstance(compat.get("vram"), Mapping) else {}
    disk = compat.get("disk") if isinstance(compat.get("disk"), Mapping) else {}
    return {
        "ok": compat.get("ok"), "status": compat.get("status"), "label": compat.get("label"),
        "detail": compat.get("detail"), "reasons": list(compat.get("reasons") or []),
        "blocking_issues": list(compat.get("blocking_issues") or []),
        "unknown_issues": list(compat.get("unknown_issues") or []),
        "warnings": list(compat.get("warnings") or []),
        "selected_dtype": compat.get("selected_dtype"), "selected_dtype_label": compat.get("selected_dtype_label"),
        "context_length": compat.get("context_length"), "max_new_tokens": compat.get("max_new_tokens"),
        "vram": dict(vram), "disk": dict(disk),
        "environment": dict(compat.get("environment") or {}),
        "checks": list(compat.get("checks") or []),
    }


def _plan_paid_operation(kind: str, record: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
    if kind not in {"download", "verify"}:
        raise CloudModelError("不支持的付费云端操作类型。", code="INVALID_OPERATION_KIND", status=400)
    options = _normalize_paid_options(body)
    runtime = options["runtime_minutes"]
    max_credits = options["max_credits"]
    model_id = str(record.get("model_id") or "")
    dtype = str(record.get("selected_dtype") or "float16")
    context_length = int(record.get("recommended_context_length") or 4096)
    max_new_tokens = int(record.get("max_new_tokens") or 0)
    inspection = _inspect_record_cache(record)
    cache_state = str(inspection.get("status") or "UNKNOWN")
    live = _is_live_runtime()
    offline = _is_offline_substitute()
    already_cached = kind == "download" and cache_state == "CACHED"
    cache_basis = ("remote_ledger_last_check" if live else "local_actual_check")
    if not already_cached:
        _require_safe_launch("model_plan")
    if kind == "download" and not already_cached:
        _require_paid_ready()
    elif kind == "verify":
        _require_paid_ready()

    status_info = _aup_status_readonly(runtime)
    connected = bool(status_info.get("connected"))
    data = status_info.get("data") if connected else None
    warnings: list[str] = []
    if not connected and not already_cached:
        err = status_info.get("error") or {}
        prefix = ("无法连接 AUP 只读状态服务" if live else "无法连接本地回环 Mock AUP 服务")
        raise CloudModelError(
            prefix + "，不能可靠判断云端状态/费用：" + str(err.get("message") or "连接失败"),
            code="CLOUD_AUP_UNAVAILABLE", status=503,
            extra={"simulated": _service_simulated(), "execution_environment": _execution_environment()})

    gpu: dict[str, Any] = {}
    rate_value: float | None = None
    rate_source = ""
    rate_available = False
    balance: float | None = None
    balance_observed_at: str | None = None
    disk_free: int | None = None
    server_running = False
    environment: dict[str, Any] = {}
    profile: dict[str, Any] | None = None
    compat: dict[str, Any] | None = None

    if connected and isinstance(data, Mapping):
        server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
        server_running = bool(server.get("running"))
        gpu_raw = data.get("gpu") if isinstance(data.get("gpu"), Mapping) else {}
        _gpu_count_raw = gpu_raw.get("count")
        _gpu_count = _gpu_count_raw if type(_gpu_count_raw) is int and 1 <= _gpu_count_raw <= 1024 else 1
        gpu = {
            "gpu_selection": str(gpu_raw.get("selection") or ""),
            "name": gpu_raw.get("gpu_name") or gpu_raw.get("name") or "",
            "gpu_name": gpu_raw.get("gpu_name") or gpu_raw.get("name") or "",
            "count": _gpu_count,
            "vram_bytes": gpu_raw.get("vram_bytes"),
            "vram_gib": gpu_raw.get("vram_gib"),
            "available": bool(gpu_raw.get("available", True)),
            "reason": str(gpu_raw.get("reason") or ""),
        }
        rates = data.get("rates") if isinstance(data.get("rates"), Mapping) else {}
        rate_raw = rates.get("per_minute")
        rate_value = _finite_number(rate_raw) if rate_raw is not None and not isinstance(rate_raw, bool) else None
        rate_source = str(rates.get("source") or "unknown")
        rate_available = (bool(rates.get("available", True)) and rate_value is not None
                          and 0 < rate_value <= MAX_RATE_PER_MINUTE)
        if rate_value is not None and not (0 < rate_value <= MAX_RATE_PER_MINUTE):
            warnings.append("云端费率数值异常（非正数、非有限或超出合理范围），已按不可用处理。")
        bal = data.get("balance") if isinstance(data.get("balance"), Mapping) else {}
        balance_raw = bal.get("value")
        balance_valid = False
        if balance_raw is not None and not isinstance(balance_raw, bool):
            balance_parsed = _finite_number(balance_raw)
            if (balance_parsed is not None and 0 <= balance_parsed <= MAX_BALANCE_CREDITS):
                balance = balance_parsed
                balance_valid = True
        balance_observed_at = bal.get("observed_at")
        disk_free = _disk_free_from_status(data)
        environment = dict(data.get("environment") or {})
        profile = _gpu_profile_from_status(data)
        compat = cm_compat.evaluate_compatibility(
            _compat_meta_from_record(record), gpu_profile=profile or _unavailable_gpu_profile(),
            dtype=dtype, context_length=context_length, max_new_tokens=max_new_tokens,
            batch_size=1, disk_free_bytes=disk_free)
        warnings.extend(list(compat.get("warnings") or []))

    if already_cached:
        if connected and compat is not None and compat.get("status") in COMPAT_BLOCKING:
            warnings.append(f"缓存完整，但当前兼容性预检为 {compat.get('status')}：{compat.get('label')}。")
        return {
            "kind": kind, "model_id": model_id, "display_name": record.get("display_name"),
            "repository_id": record.get("repository_id"),
            "resolved_revision": record.get("resolved_revision"),
            "requested_revision": record.get("requested_revision"),
            "dtype": dtype, "context_length": context_length, "max_new_tokens": max_new_tokens,
            "runtime_minutes": runtime, "max_credits": max_credits,
            "estimated_max_credits": 0.0, "rate_per_minute": rate_value, "rate_source": rate_source,
            "balance": balance, "balance_observed_at": balance_observed_at,
            "gpu": gpu, "disk_free_bytes": disk_free, "environment": environment,
            "compatibility": compat, "cache_state": cache_state,
            "cache_label": cm_cache.CACHE_STATE_LABELS.get(cache_state, cache_state),
            "already_cached": True, "needs_start": False, "server_running": server_running,
            "warnings": warnings, "owner_id": aup_service.owner_id(),
            "manifest_digest": record.get("required_files_digest") or cm_cache.compute_manifest_digest(record),
            "mode": aup_service.runtime_mode(),
            "execution_mode": _execution_mode(),
            "execution_environment": _execution_environment(),
            "offline_substitute": offline, "simulated": _service_simulated(),
            "cache_basis": cache_basis,
        }

    # 非已缓存：必须确认当前无运行中的云端实例/GPU 可用/费率可用
    if server_running:
        raise CloudModelError(
            "云端已有运行中的受控实例（可能属于其他操作/任务）；拒绝再次启动计费服务器（单账户单飞保护）。",
            code="EXISTING_SERVER", status=409,
            extra={"simulated": _service_simulated(), "execution_environment": _execution_environment()})
    if profile is None:
        raise CloudModelError("无法获取 GPU 配置信息，不能可靠估算显存与运行环境兼容性。",
                              code="GPU_INFO_UNAVAILABLE", status=503)
    if not gpu.get("available", False):
        raise CloudModelError("云端 GPU 资源当前不可用：" + (gpu.get("reason") or "资源被占用或不可用") +
                              "；预检失败，不会自动启动 GPU。", code="RESOURCE_UNAVAILABLE", status=409)
    compat_status = str((compat or {}).get("status") or "UNKNOWN")
    if complet_preflight_block(compat_status):
        label = (compat or {}).get("label") or compat_status
        detail = (compat or {}).get("detail") or "；".join((compat or {}).get("reasons") or [])
        raise CloudModelError(
            f"兼容性/容量预检未通过（{label}）：{detail}。不会启动 GPU/扣费。",
            code="COMPATIBILITY_BLOCKED", status=409,
            extra={"compatibility": _compat_public(compat), "simulated": _service_simulated(),
                   "execution_environment": _execution_environment()})
    if compat_status == "TIGHT_VRAM":
        warnings.append("显存较紧：预计可运行但接近 GPU 显存上限，建议降低上下文长度；估算通过不代表已真实验证。")
    # A fresh registry cannot see the persistent disk until its owner starts a GPU.
    # This opts into an inspection, never an assertion that the snapshot is ready.
    inspect_existing = body.get("verify_existing_cache_only") is True
    if inspect_existing:
        if (kind != "verify" or not live or cache_state != "UNKNOWN"
                or record.get("allow_auto_download") or not record.get("enabled")
                or not re.fullmatch(r"[a-f0-9]{40}", str(record.get("resolved_revision") or ""))
                or not record.get("required_files")
                or record.get("required_files_digest") != cm_cache.compute_manifest_digest(record)):
            raise CloudModelError("现有缓存核验需要启用的固定版本、完整清单且关闭自动下载。",
                                  code="CACHE_NOT_READY", status=409)
        warnings.append("本次将计费开机检查已有云端文件，缺失或损坏即终止并关机，不下载。")
    if kind == "verify":
        if cache_state != "CACHED" and not inspect_existing:
            state_reason = {
                "PARTIAL": "缓存不完整（缺少文件或仅有部分分片），禁止加载推理；请先重新下载/修复缓存。",
                "CORRUPTED": "缓存校验失败（文件损坏/哈希不一致），禁止加载推理；请先确认后重新下载。",
                "MISSING": "实际缓存文件已丢失（与历史状态不一致），禁止加载推理；请重新下载。",
                "NOT_DOWNLOADED": "模型尚未下载到云端受管缓存，禁止加载推理；请先下载模型。",
                "UNKNOWN": "无法确认缓存完整性，禁止加载推理。",
                "ERROR": "缓存检查失败，禁止加载推理。",
            }.get(cache_state, f"缓存状态为 {cache_state}，禁止加载推理。")
            raise CloudModelError(
                f"缓存检查未通过（{cache_state} / {cm_cache.CACHE_STATE_LABELS.get(cache_state, '')}）：{state_reason}",
                code="CACHE_NOT_READY", status=409,
                extra={"cache_state": cache_state, "simulated": _service_simulated(),
                       "execution_environment": _execution_environment()})
        if record.get("verification_state") == "VERIFYING":
            raise CloudModelError("该模型已有验证正在进行中。", code="VERIFY_IN_PROGRESS", status=409)

    if not rate_available or rate_value is None or not math.isfinite(rate_value):
        raise CloudModelError("当前无法获取有效费率（不可用、非有限数值、非正数或超出合理范围），拒绝估算与启动。",
                              code="RATE_UNAVAILABLE", status=409)
    executor_ok = True
    if not isinstance(data, Mapping) or not isinstance(profile, Mapping):
        executor_ok = False
    else:
        data_exec = str(data.get("execution_environment") or "")
        prof_exec = str(profile.get("execution_environment") or "")
        if live:
            if offline:
                if (data.get("simulated") is not True or profile.get("simulated") is not True
                        or data_exec != cm_live.EXECUTION_OFFLINE or prof_exec != cm_live.EXECUTION_OFFLINE):
                    executor_ok = False
            else:
                if (data.get("simulated") is not False or profile.get("simulated") is not False
                        or data_exec != cm_live.EXECUTION_LIVE or prof_exec != cm_live.EXECUTION_LIVE):
                    executor_ok = False
        else:
            if data.get("simulated") is not True or profile.get("simulated") is not True:
                executor_ok = False
    if not executor_ok:
        if live and not offline:
            raise CloudModelError("当前只读状态不是真实 AUP 云端执行环境（不得混入模拟/离线替代状态），拒绝继续。",
                                  code="EXECUTION_ENVIRONMENT_MISMATCH", status=409)
        if live and offline:
            raise CloudModelError("当前只读状态不是离线替代云端执行环境，拒绝继续。",
                                  code="EXECUTION_ENVIRONMENT_MISMATCH", status=409)
        raise CloudModelError("当前只读状态不是本地 Mock 模拟数据，本版本拒绝继续。",
                              code="NON_MOCK_ENVIRONMENT", status=409)
    estimated = round(rate_value * runtime, 6)
    if not math.isfinite(estimated) or estimated < 0 or estimated > MAX_ESTIMATED_CREDITS:
        raise CloudModelError("预计积分费用计算结果异常（非有限或超出合理范围），拒绝启动 GPU。",
                              code="INVALID_COST_ESTIMATE", status=409)
    if estimated > max_credits + 1e-9:
        raise CloudModelError(
            f"预计最高积分 {estimated:g} 超过单任务预算上限 {max_credits:g}（{rate_value:g} 积分/分钟 × {runtime} 分钟，"
            f"费率来源 {rate_source}）；预检拒绝，不会启动 GPU。", code="BUDGET_EXCEEDED", status=409,
            extra={"estimated_max_credits": estimated, "max_credits": max_credits,
                   "simulated": _service_simulated(), "execution_environment": _execution_environment()})
    if balance is None or not balance_valid:
        if balance_raw is None:
            raise CloudModelError("账户余额未知（未获取），不能确认最坏费用可承担；拒绝启动 GPU。",
                                  code="BALANCE_UNKNOWN", status=409)
        raise CloudModelError("账户余额数值无效（非有限、负数或超出合理范围），不能确认最坏费用可承担；拒绝启动 GPU。",
                              code="BALANCE_INVALID", status=409)
    freshness_error = _balance_freshness_error(balance_observed_at)
    if freshness_error:
        code = "BALANCE_STALE" if "过期" in freshness_error or "未来" in freshness_error else "BALANCE_UNKNOWN"
        raise CloudModelError(freshness_error + " 拒绝启动 GPU，请刷新云端状态后重试预检。",
                              code=code, status=409)
    if balance + 1e-9 < estimated:
        bal_word = ("（模拟）" if not live else ("（离线替代云端只读）" if offline else "（AUP 实时只读）"))
        raise CloudModelError(
            f"账户余额{bal_word}{balance:g} 积分不足以覆盖预计最高费用 {estimated:g} 积分；预检拒绝，不会启动 GPU。",
            code="INSUFFICIENT_QUOTA", status=402,
            extra={"balance": balance, "estimated_max_credits": estimated,
                   "simulated": _service_simulated(), "execution_environment": _execution_environment()})

    return {
        "kind": kind, "model_id": model_id, "display_name": record.get("display_name"),
        "repository_id": record.get("repository_id"), "resolved_revision": record.get("resolved_revision"),
        "requested_revision": record.get("requested_revision"),
        "dtype": dtype, "context_length": context_length, "max_new_tokens": max_new_tokens,
        "runtime_minutes": runtime, "max_credits": max_credits,
        "estimated_max_credits": estimated, "rate_per_minute": rate_value, "rate_source": rate_source,
        "rate_available": True, "balance": balance, "balance_observed_at": balance_observed_at,
        "gpu": gpu, "disk_free_bytes": disk_free, "environment": environment,
        "compatibility": compat, "cache_state": cache_state,
        "cache_label": cm_cache.CACHE_STATE_LABELS.get(cache_state, cache_state),
        "verify_existing_cache_only": inspect_existing,
        "already_cached": False, "needs_start": True, "server_running": False,
        "warnings": warnings, "owner_id": aup_service.owner_id(),
        "manifest_digest": record.get("required_files_digest") or cm_cache.compute_manifest_digest(record),
        "mode": aup_service.runtime_mode(),
        "execution_mode": _execution_mode(),
        "execution_environment": _execution_environment(),
        "offline_substitute": offline, "simulated": _service_simulated(),
        "cache_basis": cache_basis,
    }


def complet_preflight_block(status: str) -> bool:
    return status in COMPAT_BLOCKING or status not in {
        "COMPATIBLE", "COMPATIBLE_PENDING_VERIFICATION", "TIGHT_VRAM"}


def _preflight_public(plan: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(plan.get("kind") or "")
    already = bool(plan.get("already_cached"))
    warnings = list(plan.get("warnings") or [])
    _est_cost = _finite_number(plan.get("estimated_max_credits"))
    _cap_credits = _finite_number(plan.get("max_credits"))
    _bal_value = _finite_number(plan.get("balance"))
    live = _is_live_runtime()
    offline = _is_offline_substitute()
    simulated = bool(plan.get("simulated", _service_simulated()))
    if not live:
        rate_label = (f"{plan.get('rate_per_minute'):g} 模拟积分/分钟（{plan.get('rate_source')}）"
                      if plan.get("rate_per_minute") is not None else "未知")
        balance_display = (f"{plan.get('balance'):g} 积分（模拟）" if plan.get("balance") is not None else "未知")
        if already:
            note = "云端受管缓存已完整存在：无需重新启动 GPU 或扣费；可直接进行加载验证。"
        else:
            note = ("以上为本地只读模拟预检：确认后将按一次性确认令牌启动 1 次受控（模拟）云端实例，"
                    "完成后自动关闭；估算通过≠已验证。")
    elif offline:
        rate_label = (f"{plan.get('rate_per_minute'):g} 积分/分钟（离线替代云端费率，{plan.get('rate_source')}）"
                      if plan.get("rate_per_minute") is not None else "未知")
        balance_display = (f"{plan.get('balance'):g} 积分（离线替代云端只读）"
                           if plan.get("balance") is not None else "未知")
        if already:
            note = ("云端受管缓存按最近一次云端受控实例实际检查记录为完整：无需重新启动 CPU/GPU 或扣费；"
                    "重新验证时会在受控实例内再次实际检查缓存。")
        else:
            note = ("以上为离线替代云端只读预检（非真实 AUP/GPU）：确认后将按一次性确认令牌启动 1 次离线替代云端实例，"
                    "通过生产调用链执行实际文件操作，完成后自动关闭；结果明确标注离线替代环境，不代表真实云端验证。")
    else:
        rate_label = (f"{plan.get('rate_per_minute'):g} 积分/分钟（AUP 只读费率，{plan.get('rate_source')}）"
                      if plan.get("rate_per_minute") is not None else "未知")
        balance_display = (f"{plan.get('balance'):g} 积分（AUP 实时只读）"
                           if plan.get("balance") is not None else "未知")
        if already:
            note = ("云端受管缓存按最近一次云端受控实例实际检查记录为完整：本预检不启动 GPU 或扣费；"
                    "重新验证/删除会在受控实例内再次实际检查缓存。")
        else:
            note = ("以上为 AUP 实时只读预检：确认后将按一次性确认令牌启动 1 次受控真实云端 GPU 实例，"
                    "完成后自动关闭；估算通过≠已验证，实际费用以 AUP 结算为准。")
    response: dict[str, Any] = {
        "ok": True, "dry_run": True, "simulated": simulated, "operation": kind,
        "execution_environment": str(plan.get("execution_environment") or _execution_environment()),
        "offline_substitute": offline,
        "kind": kind, "needs_start": not already, "already_cached": already,
        "model_id": plan.get("model_id"), "display_name": plan.get("display_name"),
        "repository_id": plan.get("repository_id"), "resolved_revision": plan.get("resolved_revision"),
        "requested_revision": plan.get("requested_revision"),
        "dtype": plan.get("dtype"), "dtype_label": _dtype_label(plan.get("dtype")),
        "context_length": plan.get("context_length"), "max_new_tokens": plan.get("max_new_tokens"),
        "runtime_minutes": plan.get("runtime_minutes"), "max_credits": plan.get("max_credits"),
        "estimated_max_credits": plan.get("estimated_max_credits"),
        "rate_per_minute": plan.get("rate_per_minute"), "rate_source": plan.get("rate_source"),
        "rate_label": rate_label,
        "balance": plan.get("balance"), "balance_observed_at": plan.get("balance_observed_at"),
        "balance_display": balance_display,
        "gpu": dict(plan.get("gpu") or {}), "disk_free_bytes": plan.get("disk_free_bytes"),
        "cache_state": plan.get("cache_state"), "cache_label": plan.get("cache_label"),
        "cache_basis": str(plan.get("cache_basis") or ("remote_ledger_last_check" if live else "local_actual_check")),
        "server_running": bool(plan.get("server_running")),
        "compatibility": _compat_public(plan.get("compatibility")),
        "warnings": warnings, "mode": plan.get("mode"), "owner_id": plan.get("owner_id"),
        "worst_case_within_credits": bool(
            not already and _est_cost is not None and _cap_credits is not None
            and _est_cost <= _cap_credits + 1e-9),
        "balance_covers_estimate": bool(
            not already and _bal_value is not None and _est_cost is not None
            and _bal_value + 1e-9 >= _est_cost),
        "gpu_starts_on_open_or_refresh": 0,
        "note": note,
    }
    if already:
        response["confirm_token"] = ""
    else:
        response["confirm_token"] = ""
        response["_plan"] = dict(plan)
    return response


def _with_confirm_token(kind: str, plan: dict[str, Any]) -> dict[str, Any]:
    response = _preflight_public(plan)
    response.pop("_plan", None)
    if not plan.get("already_cached"):
        fp = _plan_fingerprint(plan)
        confirm = aup_service.issue_confirm_token(
            fp, estimated_cost=plan.get("estimated_max_credits"), max_credits=plan.get("max_credits"),
            runtime_minutes=plan.get("runtime_minutes"), warnings=list(plan.get("warnings") or []))
        response.update({
            "confirm_token": confirm["confirm_token"],
            "confirm_expires_at": confirm["confirm_expires_at"],
            "confirm_ttl_seconds": confirm["confirm_ttl_seconds"],
            "fingerprint": fp, "confirmation_required": True,
        })
    else:
        response.update({"confirmation_required": False, "confirm_token": "",
                         "confirm_expires_at": None, "confirm_ttl_seconds": 0})
    response["verify_existing_cache_only"] = plan.get("verify_existing_cache_only") is True
    response["kind"] = kind
    return response


def preflight_download(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    record = _load_record(model_id)
    body = dict(body or {})
    options = _normalize_paid_options(body)
    plan = _plan_paid_operation("download", record, {**body, **options})
    if not plan.get("already_cached"):
        guard = _active_cloud_guard()
        if guard:
            raise CloudModelError("当前无法启动新的云端下载（单账户单飞/并发保护）：" + guard,
                                  code="ACTIVE_CLOUD_OPERATION", status=409,
                                  extra={"simulated": _service_simulated(),
                                         "execution_environment": _execution_environment()})
    response = _with_confirm_token("download", plan)
    response["cache_state_live"] = plan.get("cache_state")
    response["cache_basis"] = plan.get("cache_basis")
    return response


def preflight_verify(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    record = _load_record(model_id)
    body = dict(body or {})
    options = _normalize_paid_options(body)
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("当前无法启动新的模型加载验证（单账户单飞/并发保护）：" + guard,
                              code="ACTIVE_CLOUD_OPERATION", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    plan = _plan_paid_operation("verify", record, {**body, **options})
    response = _with_confirm_token("verify", plan)
    response["verification_state"] = _verification_effective(
        record, runtime_mode=_registry_runtime_mode())["effective_state"]
    if _execution_mode() == "live_offline_substitute":
        response["note"] = ("以上为离线替代云端只读预检（非真实 AUP/GPU）：确认后将启动 1 次离线替代云端实例，"
                            "通过生产调用链加载模型并执行最小推理，完成后自动关闭；结果标记为离线替代环境验证"
                            "（非真实 GPU），不代表真实云端验证。")
    elif _execution_mode() == "live":
        response["note"] = ("以上为 AUP 实时只读预检：确认后将启动 1 次受控真实云端 GPU 实例加载模型并执行最小推理，"
                            "完成后自动关闭；仅真实加载与最小推理同时通过才标记为真实 GPU 验证。")
    else:
        response["note"] = ("以上为本地只读模拟预检：确认后将启动 1 次受控（模拟）云端实例加载模型并执行最小推理，"
                            "完成后自动关闭；结果标记为离线模拟验证，不代表真实 GPU 验证。")
    return response


# ---------------------------------------------------------------------------
# 操作台账（持久化、孤儿识别、进度公共视图）
# ---------------------------------------------------------------------------

def _validate_op_id(op_id: Any) -> str:
    text = str(op_id or "").strip()
    if not _SAFE_OP_ID_RE.match(text):
        raise CloudModelError("操作 ID 非法。", code="INVALID_OPERATION_ID", status=400)
    return text


def _op_path(op_id: str) -> Path:
    return _ops_dir() / f"{_validate_op_id(op_id)}.json"


def _read_op(op_id: str) -> dict[str, Any] | None:
    path = _op_path(op_id)
    # 工作线程会高频原子替换同一操作记录；Windows 上恰逢替换瞬间的读取可能瞬时失败
    # （共享冲突/短暂不可见），这里短暂重试而不是把瞬时错误当作“操作不存在”。
    attempts = 6
    for attempt in range(attempts):
        if not path.is_file():
            if attempt < 1:
                time.sleep(0.005)
                continue
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if attempt < attempts - 1:
                time.sleep(0.01 * (attempt + 1))
                continue
            return None
        if not isinstance(doc, dict) or doc.get("operation_id") != op_id:
            return None
        return doc
    return None


def _save_op(op: Mapping[str, Any], *, touch: bool = True) -> dict[str, Any]:
    data = dict(op)
    op_id = _validate_op_id(data.get("operation_id"))
    with _LOCK:
        existing = _read_op(op_id)
        event = _OP_CANCEL_EVENTS.get(op_id)
        if event is not None and event.is_set():
            data["cancel_requested"] = True
            if not data.get("cancel_requested_at"):
                data["cancel_requested_at"] = (existing or {}).get("cancel_requested_at") or _now()
        if existing and existing.get("cancel_requested"):
            data["cancel_requested"] = True
            data["cancel_requested_at"] = existing.get("cancel_requested_at") or data.get("cancel_requested_at")
        if touch:
            data["updated_at"] = _now()
        data["operation_id"] = op_id
        if data.get("simulated") is None:
            data["simulated"] = _service_simulated()
        else:
            data["simulated"] = bool(data.get("simulated"))
        atomic_write_json(_op_path(op_id), data)
    return data


def _reconcile_orphan(op: dict[str, Any]) -> dict[str, Any]:
    op_id = str(op.get("operation_id") or "")
    with _LOCK:
        if op_id in _RUNNING_OPS:
            return op
        # 调用方传入的记录可能读于工作线程终结之前；在锁内重新读取最新落盘记录，
        # 避免把“已由线程正常终结”的操作按陈旧快照误判为 orphan 并覆盖为 interrupted。
        fresh = _read_op(op_id) if op_id else None
        if fresh is None:
            # 无法确认最新记录时不臆断为 orphan，也不覆盖已有文件。
            return op
        if fresh.get("status") not in OP_ACTIVE_STATUSES:
            return fresh
        op = fresh
        op["primary_status"] = "interrupted"
        op["status"] = "interrupted"
        op["stage"] = "INTERRUPTED"
        op["error_code"] = "SERVICE_RESTARTED"
        op["error_message"] = ("网站后端重启/操作线程丢失：进行中的云端操作已中断；不自动重启/重试/重新计费。"
                               "已完成的缓存文件保留；请先只读确认云端实例状态（恢复检查），再重新预检提交。")
        op["attention"] = {
            "required": True, "kind": "operation_interrupted_service_restart",
            "message": "操作在后端重启期间中断；不会自动续跑或二次启动服务器。请执行恢复检查确认云端实例未遗留运行。",
            "detected_at": _now(),
        }
        op["interrupted_at"] = _now()
        op["needs_recovery"] = True
        op["finished_at"] = _now()
        try:
            _save_op(op, touch=False)
        except Exception:  # noqa: BLE001
            pass
    return op


def _list_operation_records(*, limit: int = 50, reconcile: bool = True) -> list[dict[str, Any]]:
    ops_dir = _ops_dir()
    try:
        paths = list(ops_dir.glob("*.json"))
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(doc, dict) or not doc.get("operation_id"):
            continue
        if reconcile:
            doc = _reconcile_orphan(doc)
        records.append(doc)
    records.sort(key=lambda o: (str(o.get("updated_at") or ""), str(o.get("created_at") or "")), reverse=True)
    if limit and limit > 0:
        records = records[: int(limit)]
    return records


def _progress_public(op: Mapping[str, Any]) -> dict[str, Any]:
    bytes_total = op.get("bytes_total")
    bytes_downloaded = op.get("bytes_downloaded")
    percent = None
    percent_known = False
    try:
        total_i = int(bytes_total) if bytes_total is not None else 0
        done_i = int(bytes_downloaded) if bytes_downloaded is not None else 0
        if total_i > 0 and bytes_downloaded is not None:
            percent = round(max(0.0, min(100.0, done_i * 100.0 / total_i)), 1)
            percent_known = True
    except (TypeError, ValueError):
        percent = None
        percent_known = False
    return {
        "percent": percent, "percent_known": percent_known,
        "percent_label": (f"{percent:.1f}%" if percent_known else "未知"),
        "current_file": op.get("current_file") or "",
        "files_total": op.get("files_total"),
        "files_completed": op.get("files_completed"),
        "bytes_downloaded": op.get("bytes_downloaded"),
        "bytes_total": op.get("bytes_total"),
        "bytes_label": (f"{cm_compat.human_size(op.get('bytes_downloaded'))} / {cm_compat.human_size(op.get('bytes_total'))}"
                        if bytes_total else _progress_bytes_label(op)),
        "speed_bytes_per_second": op.get("speed_bytes_per_second"),
        "speed_label": (f"{cm_compat.human_size(op.get('speed_bytes_per_second'))}/s"
                        if isinstance(op.get("speed_bytes_per_second"), (int, float)) else "未知"),
        "eta_seconds": op.get("eta_seconds"),
        "eta_label": (f"{int(op.get('eta_seconds'))} 秒" if isinstance(op.get("eta_seconds"), (int, float)) else "未知"),
        "elapsed_seconds": op.get("elapsed_seconds"),
        "available_runtime_seconds": op.get("available_runtime_seconds"),
        "resumed_files": op.get("resumed_files"),
        "resumed_bytes": op.get("resumed_bytes"),
        "unknown_metrics_note": "无法获取真实指标时显示“未知”，不伪造百分比/速度/ETA。",
    }


def _progress_bytes_label(op: Mapping[str, Any]) -> str:
    value = op.get("bytes_downloaded")
    if isinstance(value, (int, float)):
        return f"{cm_compat.human_size(value)}（总大小未知）"
    return "未知"


def _op_simulated(op: Mapping[str, Any]) -> bool:
    value = op.get("simulated")
    return _service_simulated() if value is None else bool(value)


def _op_execution_environment(op: Mapping[str, Any]) -> str:
    env = str(op.get("execution_environment") or "")
    if env:
        return env
    return "mock_loopback" if _op_simulated(op) else "live_aup_cloud"


def _op_offline_substitute(op: Mapping[str, Any]) -> bool:
    value = op.get("offline_substitute")
    if value is not None:
        return bool(value)
    return _op_execution_environment(op) == "offline_substitute_cloud"


def _public_billing(op: Mapping[str, Any], shutdown: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return an explicit fee/settlement summary; never turn None into 0 or
    treat an unsettled launch / zero balance delta as settled actual cost."""
    if isinstance(shutdown, Mapping) and isinstance(shutdown.get("billing"), Mapping):
        return dict(shutdown["billing"])
    if isinstance(op.get("billing"), Mapping):
        return dict(op["billing"])
    if not isinstance(shutdown, Mapping):
        return None
    sim = _op_simulated(op)
    billed = _finite_number(shutdown.get("billed_credits"))
    estimated = _finite_number(op.get("estimated_max_credits"))
    cap = _finite_number(op.get("max_credits"))
    if billed is not None:
        # Mock AUP explicitly returns simulated billed_credits; real live only
        # provides actual_cost through verified launch-ledger settlement.
        return {
            "currency": "credits",
            "settlement_status": "settled",
            "settlement_label": "本次模拟结算" if sim else "已结算",
            "estimated_max_credits": estimated,
            "confirmed_max_credits": cap,
            "committed_credits": billed,
            "settled_actual_credits": billed,
            "confirmed_actual_credits": billed,
            "unsettled_upper_bound_credits": 0.0,
            "balance_before": None,
            "balance_after": _finite_number(shutdown.get("balance_after")),
            "balance_delta_observed": None,
            "balance_delta_is_reference_only": True,
            "billing_minutes": _finite_number(shutdown.get("billing_minutes")),
            "settlement_evidence_source": "mock_simulated_settlement" if sim else "aup_stop_response",
            "settlement_evidence_reference": "",
            "observed_at": str(shutdown.get("confirmed_at") or _now()),
            "simulated": bool(sim),
            "note": ("本地 Mock 模拟结算（不代表真实积分）。" if sim
                     else "已取得服务端返回的实际结算字段。"),
        }
    lease = isinstance(op.get("server_session"), Mapping) and bool((op.get("server_session") or {}).get("lease_id"))
    if lease or op.get("aup_job_id"):
        confirmed = shutdown.get("confirmed") is True
        note = ("费用尚未结算：已观测余额变化与预计最高费用分开显示，余额变化仅作参考，不代表实际扣费，不用于释放预算。"
                if confirmed else
                "费用尚未结算：关机未确认，实例可能仍在运行并计费；按预计最高费用保守占用预算，余额变化仅作参考。")
        return {
            "currency": "credits",
            "settlement_status": "unsettled",
            "settlement_label": "费用尚未结算",
            "estimated_max_credits": estimated,
            "confirmed_max_credits": cap,
            "committed_credits": estimated,
            "settled_actual_credits": None,
            "confirmed_actual_credits": None,
            "unsettled_upper_bound_credits": estimated,
            "balance_before": None,
            "balance_after": None,
            "balance_delta_observed": None,
            "balance_delta_is_reference_only": True,
            "billing_minutes": None,
            "settlement_evidence_source": "",
            "settlement_evidence_reference": "",
            "observed_at": str(shutdown.get("confirmed_at") or _now()),
            "simulated": bool(sim),
            "note": note,
        }
    return None


def _enrich_operation_diagnostics(op: dict[str, Any], shutdown: Mapping[str, Any] | None) -> None:
    """Attach sanitized shutdown/cleanup indicators to structured diagnostics."""
    if not isinstance(shutdown, Mapping):
        return
    diag = op.get("diagnostics") if isinstance(op.get("diagnostics"), Mapping) else None
    if diag is None:
        result = op.get("result")
        if isinstance(result, Mapping) and isinstance(result.get("diagnostics"), Mapping):
            diag = result.get("diagnostics")
    if not isinstance(diag, dict):
        return
    diag["entered_cleanup"] = True
    diag["shutdown_attempted"] = True
    diag["shutdown_confirmed"] = bool(shutdown.get("confirmed"))
    diag["shutdown_attempts"] = int(shutdown.get("attempts") or 0)
    diag["shutdown_errors"] = len(list(shutdown.get("errors") or []))
    if not shutdown.get("confirmed"):
        if not diag.get("failed_stage"):
            diag["failed_stage"] = "stop_session"
            diag["failed_substep"] = "stop_session"
            diag["error_code"] = diag.get("error_code") or "SHUTDOWN_UNCONFIRMED"
    op["diagnostics"] = diag


def _public_operation(op: Mapping[str, Any]) -> dict[str, Any]:
    status = str(op.get("status") or "pending")
    stage = str(op.get("stage") or "")
    kind = str(op.get("kind") or "")
    result = op.get("result") if isinstance(op.get("result"), Mapping) else {}
    shutdown = op.get("shutdown") if isinstance(op.get("shutdown"), Mapping) else None
    op_simulated = _op_simulated(op)
    exec_env = _op_execution_environment(op)
    offline = _op_offline_substitute(op)
    if shutdown and shutdown.get("confirmed"):
        if exec_env == "mock_loopback":
            shutdown_label = "已确认关闭（模拟）"
        elif exec_env == "offline_substitute_cloud":
            shutdown_label = "已确认关闭（离线替代云端）"
        else:
            shutdown_label = "已确认关闭（真实 AUP）"
    else:
        shutdown_label = "关闭未确认" if shutdown else "未启动/无需关闭"
    if kind == "delete":
        if exec_env == "mock_loopback":
            note = "本地 Mock 受管缓存安全删除操作：不涉及真实文件/云端删除。"
        elif exec_env == "offline_substitute_cloud":
            note = "离线替代云端受管缓存安全删除操作：经生产 live 调用链在受控替代实例内执行；不代表真实云端结果。"
        else:
            note = "真实 AUP 云端受管缓存安全删除操作：在受控实例内实际删除该固定 revision，需成本确认与二次确认。"
    elif exec_env == "mock_loopback":
        note = "本地离线模拟操作：不涉及真实 AUP/GPU/模型下载或推理；费用/耗时/结果均为模拟。"
    elif exec_env == "offline_substitute_cloud":
        note = "离线替代云端受控操作：LiveHf/AUP 适配器经生产调用链在本机受控替代环境运行；非真实云端/GPU 结果。"
    else:
        note = "真实 AUP 云端受控操作：下载/加载推理在受控云端实例内实际执行；费用以 AUP 结算为准。"
    return {
        "operation_id": op.get("operation_id"), "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind), "model_id": op.get("model_id"),
        "display_name": op.get("display_name"), "repository_id": op.get("repository_id"),
        "resolved_revision": op.get("resolved_revision"), "revision_short": str(op.get("resolved_revision") or "")[:12],
        "dtype": op.get("dtype"), "dtype_label": _dtype_label(op.get("dtype")),
        "context_length": op.get("context_length"), "max_new_tokens": op.get("max_new_tokens"),
        "runtime_minutes": op.get("runtime_minutes"), "max_credits": op.get("max_credits"),
        "estimated_max_credits": op.get("estimated_max_credits"),
        "rate_per_minute": op.get("rate_per_minute"), "rate_source": op.get("rate_source"),
        "balance_at_preflight": op.get("balance_at_preflight"),
        "gpu": dict(op.get("gpu") or {}),
        "status": status, "status_label": STATUS_LABELS.get(status, status),
        "stage": stage, "stage_label": STAGE_LABELS.get(stage, stage or status),
        "progress": _progress_public(op),
        "error_code": op.get("error_code") or "", "error_message": op.get("error_message") or "",
        "cancel_requested": bool(op.get("cancel_requested")), "cancel_requested_at": op.get("cancel_requested_at"),
        "primary_status": op.get("primary_status") or "",
        "primary_ok": bool(op.get("primary_ok")) if op.get("primary_ok") is not None else None,
        "shutdown": dict(shutdown) if shutdown else None,
        "shutdown_label": shutdown_label,
        "billing": _public_billing(op, shutdown),
        "diagnostics": (dict(op.get("diagnostics")) if isinstance(op.get("diagnostics"), Mapping)
                        else (dict(result.get("diagnostics")) if isinstance(result.get("diagnostics"), Mapping) else None)),
        "attention": op.get("attention") if isinstance(op.get("attention"), Mapping) else None,
        "attention_message": (op.get("attention") or {}).get("message") if isinstance(op.get("attention"), Mapping) else "",
        "server_session": ({"session_id": (op.get("server_session") or {}).get("session_id"),
                            "lease_confirmed": bool((op.get("server_session") or {}).get("lease_id")),
                            "adopted": bool(op.get("server_adopted"))}
                           if isinstance(op.get("server_session"), Mapping) else None),
        "result": dict(result), "cache_state_after": op.get("cache_state_after") or "",
        "cache_state_after_label": cm_cache.CACHE_STATE_LABELS.get(str(op.get("cache_state_after") or ""), ""),
        "verification_state_after": op.get("verification_state_after") or "",
        "created_at": op.get("created_at"), "started_at": op.get("started_at"),
        "finished_at": op.get("finished_at"), "updated_at": op.get("updated_at"),
        "simulated": op_simulated, "execution_environment": exec_env,
        "offline_substitute": offline, "mode": op.get("mode") or ("mock" if exec_env == "mock_loopback" else "live"),
        "note": note,
    }


def list_operations(*, limit: int = 50, model_id: str = "", status: str = "") -> dict[str, Any]:
    ops = _list_operation_records(limit=0)
    if model_id:
        ops = [op for op in ops if op.get("model_id") == model_id]
    if status:
        wanted = {part.strip() for part in str(status).split(",") if part.strip()}
        ops = [op for op in ops if str(op.get("status") or "") in wanted]
    total = len(ops)
    if limit and limit > 0:
        ops = ops[: int(limit)]
    active = [op for op in ops if op.get("status") in OP_ACTIVE_STATUSES]
    attention = [op for op in ops if op.get("status") == "needs_attention"]
    return {"ok": True, "items": [_public_operation(op) for op in ops], "count": len(ops), "total": total,
            "active_count": len(active), "needs_attention_count": len(attention),
            "simulated": _service_simulated(), "execution_environment": _execution_environment(),
            "generated_at": _now()}


def get_operation(op_id: str) -> dict[str, Any]:
    op = _read_op(_validate_op_id(op_id))
    if op is None:
        raise CloudModelError(f"找不到云端操作：{op_id}", code="OPERATION_NOT_FOUND", status=404)
    op = _reconcile_orphan(op)
    response: dict[str, Any] = {"ok": True, "operation": _public_operation(op),
                                "simulated": _service_simulated(),
                                "execution_environment": _execution_environment(),
                                "generated_at": _now()}
    record = _store().get_model(str(op.get("model_id") or ""))
    if record is not None:
        try:
            inspection = _inspect_record_cache(record)
            response["model_cache_state"] = inspection.get("status")
        except Exception:  # noqa: BLE001
            response["model_cache_state"] = record.get("cache_state")
    return response


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------

def _audit_clean(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return None
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in ("token", "secret", "password", "cookie", "authorization", "credential", "api_key")):
                continue
            cleaned = _audit_clean(item, depth + 1)
            if cleaned is not None:
                out[str(key)] = cleaned
        return out
    if isinstance(value, (list, tuple)):
        return [c for c in (_audit_clean(x, depth + 1) for x in value[:50]) if c is not None]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value[:300] if isinstance(value, str) else value
    return None


def append_service_audit(event: str, details: Mapping[str, Any] | None = None) -> None:
    entry = {"timestamp": _now(), "event": str(event), "actor": aup_service.owner_id(),
             "simulated": _service_simulated(), "execution_environment": _execution_environment(),
             "details": _audit_clean(dict(details or {})) or {}}
    path = _audit_path()
    try:
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 受控（模拟）云端实例启动、下载/验证工作线程、自动关闭与恢复
# ---------------------------------------------------------------------------

def _start_mock_session(op: Mapping[str, Any]) -> dict[str, Any]:
    base = cloud_aup_base_url()
    op_id = str(op["operation_id"])
    plan_gpu = op.get("gpu") if isinstance(op.get("gpu"), Mapping) else {}
    payload = {
        "session_id": op_id, "runtime_minutes": int(op.get("runtime_minutes") or 20),
        "max_credits": float(op.get("max_credits") or 80), "gpu_selection": plan_gpu.get("gpu_selection") or "r9700",
        "gpu_count": int(plan_gpu.get("count") or 1), "operation": str(op.get("kind") or ""),
        "model_id": str(op.get("model_id") or ""), "repository_id": str(op.get("repository_id") or ""),
        "resolved_revision": str(op.get("resolved_revision") or ""),
        "owner_id": str(op.get("owner_id") or aup_service.owner_id()),
    }
    resp = _http_json(base, "POST", "/mock-aup/session/start", payload, timeout=15.0, auth=True)
    body = resp.get("body") if isinstance(resp.get("body"), dict) else {}
    if resp.get("connected") and resp.get("ok") and body.get("ok") and isinstance(body.get("session"), dict):
        session = dict(body["session"])
        if session.get("session_id") != op_id:
            return {"ok": False, "code": "SESSION_ID_MISMATCH",
                    "message": "Mock AUP 返回的会话标识与本次操作不一致；拒绝使用未知实例。"}
        return {"ok": True, "session": session, "adopted": False, "warning": ""}
    err_obj = (resp.get("error") or {}) if isinstance(resp.get("error"), dict) else {}
    body_err = body.get("error") if isinstance(body.get("error"), dict) else {}
    code = str(err_obj.get("code") or body_err.get("code") or "START_FAILED")
    message = str(err_obj.get("message") or body_err.get("message") or "启动模拟云端实例失败。")
    ambiguous = (not resp.get("connected")) or int(resp.get("http_status") or 0) == 504 or code == "START_AMBIGUOUS"
    if not ambiguous:
        return {"ok": False, "code": code, "message": message, "ambiguous": False}
    # 启动结果不确定：绝不重发 start；只用只读状态确认是否已创建
    status = _mock_aup_status_readonly()
    observed_at = _now()
    if not status.get("connected"):
        return {"ok": False, "code": "START_UNCONFIRMED", "unconfirmed": True,
                "message": ("启动请求结果不确定，且只读状态不可达，无法确认云端实例是否已创建；"
                            "不自动重发启动请求，保留账户锁并标记需人工恢复检查。"),
                "ambiguous": True, "observed_at": observed_at}
    data = status.get("data") or {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    if server.get("running"):
        if server.get("session_id") == op_id and server.get("lease_id"):
            session = {"session_id": op_id, "lease_id": server.get("lease_id"), "operation": op.get("kind"),
                       "model_id": op.get("model_id"), "repository_id": op.get("repository_id"),
                       "resolved_revision": op.get("resolved_revision"),
                       "runtime_minutes": op.get("runtime_minutes"), "max_credits": op.get("max_credits"),
                       "rate_per_minute": op.get("rate_per_minute"), "started_at": server.get("started_at"),
                       "adopted_after_ambiguous": True, "simulated": True}
            return {"ok": True, "session": session, "adopted": True,
                    "warning": "启动响应不确定，但只读确认同一操作会话已创建；未重复启动，继续使用该受控（模拟）实例。"}
        return {"ok": False, "code": "SERVER_OCCUPIED_BY_OTHER",
                "message": "只读确认云端实例正被其他会话占用；不触碰、不复用、不重试启动计费服务器。",
                "ambiguous": True, "observed_at": observed_at}
    return {"ok": False, "code": code if code != "CONNECTION_FAILED" else "START_AMBIGUOUS",
            "message": "启动结果不确定；只读确认云端实例未创建，不自动重发/不重试启动（避免重复计费）。",
            "ambiguous": True, "instance_absent": True, "observed_at": observed_at}


def _stop_mock_session(op: Mapping[str, Any]) -> dict[str, Any]:
    base = cloud_aup_base_url()
    session = op.get("server_session") if isinstance(op.get("server_session"), Mapping) else {}
    session_id = str(session.get("session_id") or "")
    lease_id = str(session.get("lease_id") or "")
    result: dict[str, Any] = {"confirmed": False, "attempts": 0, "errors": [], "confirmed_at": None,
                              "billed_credits": None, "billing_minutes": None, "balance_after": None,
                              "note": ""}
    if not session_id or not lease_id:
        result["confirmed"] = True
        result["note"] = "未取得本次启动的实例租约（实例未创建或启动结果由只读状态确认未创建）；无需关闭。"
        result["confirmed_at"] = _now()
        return result
    last_error = ""
    for attempt in range(1, 3):
        result["attempts"] = attempt
        resp = _http_json(base, "POST", "/mock-aup/session/stop",
                          {"session_id": session_id, "lease_id": lease_id}, timeout=10.0, auth=True)
        body = resp.get("body") if isinstance(resp.get("body"), dict) else {}
        if resp.get("connected") and resp.get("ok") and body.get("ok") and body.get("confirmed") is True:
            result.update({"confirmed": True, "confirmed_at": body.get("stopped_at") or _now(),
                           "billed_credits": body.get("billed_credits"),
                           "billing_minutes": body.get("billing_minutes"),
                           "balance_after": body.get("balance_after"),
                           "already_stopped": bool(body.get("already_stopped")),
                           "note": "已确认真实停止（本地 Mock API 明确返回 confirmed=true）。"})
            return result
        code = str((resp.get("error") or {}).get("code") or "")
        message = str((resp.get("error") or {}).get("message") or "")
        last_error = f"{code or 'STOP_FAILED'}：{message or '关闭请求失败'}"
        result["errors"].append({"attempt": attempt, "code": code or "STOP_FAILED",
                                 "message": message or "关闭请求失败", "at": _now()})
        if code == "SESSION_MISMATCH" or resp.get("http_status") in (401, 403):
            break
        time.sleep(0.03)
    # 关闭未确认：只读复核，不能把“请求已发送”当作已关闭
    status = _mock_aup_status_readonly()
    if status.get("connected"):
        data = status.get("data") or {}
        server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
        if not server.get("running") and not server.get("stop_alert"):
            result.update({"confirmed": True, "confirmed_at": _now(),
                           "note": "关闭请求失败，但只读状态确认云端服务器当前未运行；按已停止处理。"})
            return result
        if server.get("running") and server.get("session_id") and server.get("session_id") != session_id:
            result["note"] = "只读确认当前运行实例属于其他会话；未确认本次关闭，不触碰其他任务实例。"
            return result
    result["note"] = ("自动关闭未确认，云端（模拟）实例可能仍在运行并计费；已保留账户锁并标记需人工恢复检查："
                      + (last_error or "只读状态不可达"))
    return result


def _runtime_node_label() -> str:
    if not _is_live_runtime():
        return "Mock AUP"
    return "离线替代 AUP 云端" if _is_offline_substitute() else "真实 AUP 云端"


def _start_cloud_session(op: Mapping[str, Any]) -> dict[str, Any]:
    try:
        _require_safe_launch("model_start")
    except CloudModelError as exc:
        return {"ok": False, "code": exc.code, "message": str(exc), "ambiguous": False}
    if not _is_live_runtime():
        return _start_mock_session(op)
    plan_gpu = op.get("gpu") if isinstance(op.get("gpu"), Mapping) else {}
    credits = op.get("max_credits")
    if type(credits) not in (int, float) or not 0 < credits <= MAX_BALANCE_CREDITS:
        return {"ok": False, "code": "INVALID_BUDGET_OPTIONS", "message": "未确认有效积分上限。", "ambiguous": False}
    return cm_live.start_session(
        op, model_name=str(op.get("repository_id") or ""),
        model_revision=str(op.get("resolved_revision") or ""),
        dtype=str(op.get("dtype") or "float16"),
        runtime_minutes=int(op.get("runtime_minutes") or 20),
        max_credits=float(credits),
        gpu_selection=str(plan_gpu.get("gpu_selection") or "r9700"),
    )


def _stop_cloud_session(op: Mapping[str, Any]) -> dict[str, Any]:
    if not _is_live_runtime():
        return _stop_mock_session(op)
    return cm_live.stop_session(op)


def _lifecycle_thread_alive(op_id: str) -> bool:
    with _LOCK:
        return op_id in _RUNNING_OPS


def _finalize_operation(op: dict[str, Any], *, primary_status: str, primary_ok: bool,
                        error_code: str = "", error_message: str = "",
                        start_unconfirmed: bool = False) -> dict[str, Any]:
    op_id = str(op["operation_id"])
    node_label = _runtime_node_label()
    op["primary_status"] = primary_status
    op["primary_ok"] = bool(primary_ok)
    op["error_code"] = error_code
    op["error_message"] = error_message
    hold_lock = False
    if start_unconfirmed:
        hold_lock = True
        op["shutdown"] = {"confirmed": False, "attempts": 0, "errors": [],
                          "note": "启动结果无法确认且只读状态不可达；未释放账户锁。"}
        _enrich_operation_diagnostics(op, op["shutdown"])
        op["attention"] = {
            "required": True, "kind": "start_unconfirmed",
            "message": ("启动请求结果不确定且无法只读确认；未自动重试/二次启动。请等待 Mock AUP 可达后执行恢复检查。"
                        if node_label == "Mock AUP" else
                        f"启动请求结果不确定且无法只读确认；未自动重试/二次启动。请等待 {node_label} 可达后执行恢复检查。"),
            "detected_at": _now(),
        }
        op["needs_recovery"] = True
    elif isinstance(op.get("server_session"), Mapping) and (op.get("server_session") or {}).get("lease_id"):
        op["stage"] = "STOPPING_SERVER"
        op["status"] = "running"
        _save_op(op)
        shutdown = _stop_cloud_session(op)
        op["shutdown"] = shutdown
        _enrich_operation_diagnostics(op, shutdown)
        if not shutdown.get("confirmed"):
            hold_lock = True
            op["attention"] = {
                "required": True, "kind": "cloud_shutdown_unconfirmed",
                "message": ("操作主体已结束，但本次启动的云端（模拟）实例自动关闭未确认，可能仍运行并计费；"
                            "账户锁保留，禁止新付费启动。请执行恢复检查（仅只读确认/安全关闭本操作实例）。"
                            if node_label == "Mock AUP" else
                            f"操作主体已结束，但本次启动的{node_label}实例自动关闭未确认，可能仍运行并计费；"
                            "账户锁保留，禁止新付费启动。请执行恢复检查（仅只读确认/安全关闭本操作实例）。"),
                "detected_at": _now(), "shutdown": shutdown,
            }
            op["needs_recovery"] = True
    else:
        shutdown = op.get("shutdown") if isinstance(op.get("shutdown"), Mapping) else {
            "confirmed": True, "attempts": 0, "errors": [],
            "note": "本次未创建云端实例（只读确认无需关闭）；未产生关闭费用。", "confirmed_at": _now()}
        op["shutdown"] = dict(shutdown)
        _enrich_operation_diagnostics(op, op["shutdown"])
        if shutdown.get("confirmed") is False:
            hold_lock = True
            op["attention"] = {
                "required": True, "kind": "cloud_shutdown_unconfirmed",
                "message": "未能确认云端实例状态；账户锁保留，请执行恢复检查。",
                "detected_at": _now(),
            }
            op["needs_recovery"] = True

    with _LOCK:
        if hold_lock:
            op["status"] = "needs_attention"
            op["stage"] = "NEEDS_ATTENTION"
            op["needs_recovery"] = True
            op["error_code"] = op.get("error_code") or "SHUTDOWN_UNCONFIRMED"
            if not op.get("error_message"):
                op["error_message"] = (op.get("attention") or {}).get("message") or "云端实例关闭未确认。"
            _SHUTDOWN_HOLD_OPS.add(op_id)
            # 保留账户锁（aup_service._ACTIVE_RUN 仍指向本操作），阻止新计费启动
        else:
            _SHUTDOWN_HOLD_OPS.discard(op_id)
            if primary_status == "completed":
                op["stage"] = "COMPLETED"
            elif primary_status == "cancelled":
                op["stage"] = "CANCELLED"
            elif primary_status == "interrupted":
                op["stage"] = "INTERRUPTED"
            else:
                op["stage"] = "FAILED"
            op["status"] = primary_status
            op["attention"] = None
            op["needs_recovery"] = False
            aup_service.release_account(op_id)
        op["finished_at"] = _now()
        saved = _save_op(op)
    return saved


def _worker_entry(op_id: str) -> None:
    try:
        _worker_main(op_id)
    except Exception as exc:  # noqa: BLE001
        # 兜底：任何未预期异常都不能让服务器失管/锁泄漏
        try:
            op = _read_op(op_id) or {"operation_id": op_id}
            op.setdefault("operation_id", op_id)
            try:
                saved = _finalize_operation(op, primary_status="failed", primary_ok=False,
                                            error_code="OPERATION_INTERNAL_ERROR",
                                            error_message=f"云端操作内部错误：{_safe_text(exc, 200)}")
            except Exception:  # noqa: BLE001
                with _LOCK:
                    _SHUTDOWN_HOLD_OPS.add(op_id)
                    _RUNNING_OPS.discard(op_id)
                return
            append_service_audit("operation_internal_error", {"operation_id": op_id, "code": "OPERATION_INTERNAL_ERROR"})
            _ = saved
        except Exception:  # noqa: BLE001
            pass
    finally:
        with _LOCK:
            _RUNNING_OPS.discard(op_id)
            _OP_THREADS.pop(op_id, None)


def _worker_main(op_id: str) -> None:
    op = _read_op(op_id)
    if op is None:
        return
    if op.get("cancel_requested") or (_OP_CANCEL_EVENTS.get(op_id) is not None and _OP_CANCEL_EVENTS[op_id].is_set()):
        op["status"] = "running"
        op["stage"] = "CANCELLED"
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED_BEFORE_START", error_message="启动前已取消：未启动 GPU、未扣费。")
        return
    op["status"] = "running"
    op["stage"] = "STARTING_SERVER"
    op["started_at"] = _now()
    op["available_runtime_seconds"] = int(op.get("runtime_minutes") or 20) * 60
    if _is_live_runtime():
        op["execution_environment"] = _execution_environment()
        op["offline_substitute"] = _is_offline_substitute()
        op["simulated"] = bool(_is_offline_substitute())
        op["mode"] = "live"
    _save_op(op)
    start = _start_cloud_session(op)
    if not start.get("ok"):
        op["server_session"] = None
        if start.get("unconfirmed"):
            op["consume"] = False
            owned_job = str(start.get("owned_job_id") or "")
            if _is_live_runtime() and owned_job:
                op["aup_job_id"] = owned_job
            op["result"] = {"start_code": str(start.get("code") or "START_UNCONFIRMED"),
                            "start_unconfirmed": True, "owned_job_recorded": bool(owned_job)}
            _finalize_operation(op, primary_status="failed", primary_ok=False,
                                error_code=str(start.get("code") or "START_UNCONFIRMED"),
                                error_message=str(start.get("message") or ""), start_unconfirmed=True)
            append_service_audit("session_start_unconfirmed", {"operation_id": op_id,
                                                                 "owned_job_recorded": bool(owned_job)})
            return
        op["server_session"] = None
        if start.get("instance_absent"):
            op["shutdown"] = {"confirmed": True, "attempts": 0, "errors": [],
                              "note": "启动结果不确定，只读确认实例未创建；未启动计费服务器、不自动重发。",
                              "confirmed_at": start.get("observed_at") or _now()}
        elif start.get("code") == "SERVER_OCCUPIED_BY_OTHER" or start.get("occupied_by_other"):
            op["shutdown"] = {"confirmed": True, "attempts": 0, "errors": [],
                              "note": "云端实例属于其他会话；本操作未创建也未触碰实例，无需关闭。",
                              "confirmed_at": start.get("observed_at") or _now()}
        elif start.get("cleanup_confirmed"):
            op["shutdown"] = {"confirmed": True, "attempts": 0, "errors": [],
                              "note": "启动失败后由 AUP 受管流程确认本次实例已关闭；未遗留运行实例。",
                              "confirmed_at": _now()}
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code=str(start.get("code") or "START_FAILED"),
                            error_message=str(start.get("message") or "启动云端受管实例失败。"))
        append_service_audit("session_start_failed", {"operation_id": op_id, "code": start.get("code")})
        return
    session_doc = dict(start["session"])
    op["server_session"] = session_doc
    if _is_live_runtime():
        job_id = str(start.get("job_id") or session_doc.get("job_id") or session_doc.get("lease_id") or "")
        if job_id:
            op["aup_job_id"] = job_id
        op["execution_environment"] = str(start.get("execution_environment") or _execution_environment())
        op["offline_substitute"] = bool(start.get("offline_substitute", _is_offline_substitute()))
        op["simulated"] = bool(start.get("simulated", _is_offline_substitute()))
    # 可用运行时间仅由任务账本截止时间显示；缺失/非法时不伪造整段运行时间。
    op["deadline_source"] = "aup_job_ledger"
    soft_raw = session_doc.get("soft_deadline_epoch")
    server_raw = session_doc.get("server_deadline_epoch")
    if isinstance(soft_raw, (int, float)) and not isinstance(soft_raw, bool) and math.isfinite(float(soft_raw)):
        op["soft_deadline_epoch"] = float(soft_raw)
        op["available_runtime_seconds"] = max(0, int(float(soft_raw) - time.time()))
    if isinstance(server_raw, (int, float)) and not isinstance(server_raw, bool) and math.isfinite(float(server_raw)):
        op["server_deadline_epoch"] = float(server_raw)
    if session_doc.get("deadline_error"):
        op["deadline_error"] = str(session_doc.get("deadline_error"))
        op["available_runtime_seconds"] = 0
    op["server_adopted"] = bool(start.get("adopted"))
    if start.get("warning"):
        op["warnings"] = list(op.get("warnings") or []) + [str(start["warning"])]
    op["stage"] = "CHECKING_CACHE"
    _save_op(op)
    append_service_audit("session_started", {"operation_id": op_id, "kind": op.get("kind"),
                                             "adopted": bool(start.get("adopted")),
                                             "model_id": op.get("model_id"),
                                             "resolved_revision": op.get("resolved_revision")})
    try:
        if op.get("kind") == "download":
            _worker_download(op)
        else:
            _worker_verify(op)
    finally:
        pass


def _events_set(op_id: str) -> bool:
    event = _OP_CANCEL_EVENTS.get(op_id)
    return bool(event is not None and event.is_set())


INTEGRITY_FAILURE_CODES = frozenset({
    "MODEL_INTEGRITY_REQUIRED", "MODEL_MANIFEST_INVALID", "MODEL_MANIFEST_DIGEST_MISSING",
    "MODEL_MANIFEST_DIGEST_MISMATCH", "MODEL_IDENTITY_MISMATCH", "MODEL_PATH_UNSAFE",
    "MODEL_FILE_MISSING", "MODEL_SIZE_MISMATCH", "MODEL_SHA256_MISMATCH",
    "MODEL_WEIGHT_INDEX_INVALID", "MODEL_WEIGHT_INDEX_MISMATCH", "MODEL_SNAPSHOT_CHANGED",
    "MODEL_INTEGRITY_UNEXPECTED_FILE", "MODEL_INTEGRITY_TIMEOUT", "MODEL_INTEGRITY_FAILED",
    "INVALID_TIME_BUDGET", "MODEL_CACHE_MISSING",
})
_ERROR_STATE_CODES = frozenset({
    "MODEL_INTEGRITY_TIMEOUT", "INVALID_TIME_BUDGET", "MODEL_MANIFEST_INVALID",
    "MODEL_MANIFEST_DIGEST_MISSING", "MODEL_INTEGRITY_REQUIRED", "MODEL_INTEGRITY_FAILED",
})


def is_integrity_error_code(code: Any) -> bool:
    return str(code or "").strip().upper() in INTEGRITY_FAILURE_CODES


def _integrity_failure_cache_state(code: str) -> str:
    return "ERROR" if str(code or "").upper() in _ERROR_STATE_CODES else "CORRUPTED"


def _build_integrity_failure_inspection(record: Mapping[str, Any], code: str, message: str, *,
                                         execution_environment: str = "",
                                         offline_substitute: bool | None = None,
                                         simulated: bool | None = None,
                                         source: str = "live_aup_remote_worker") -> dict[str, Any]:
    state = _integrity_failure_cache_state(code)
    offline = _is_offline_substitute() if offline_substitute is None else bool(offline_substitute)
    sim = (offline or _service_simulated()) if simulated is None else bool(simulated)
    env_name = execution_environment or _execution_environment()
    issue = f"{code}: {_safe_text(message or '模型完整性校验失败', 500)}"
    digest = str(record.get("verified_manifest_digest") or record.get("required_files_digest") or "")
    return {
        "checked_at": _now(),
        "repository_id": record.get("repository_id"),
        "resolved_revision": record.get("resolved_revision"),
        "status": state, "cache_state": state,
        "label": cm_cache.CACHE_STATE_LABELS.get(state, state),
        "snapshot_exists": True, "path_safe": state == "ERROR",
        "files": [], "verified_files": [],
        "missing_files": [], "mismatched_files": [], "corrupt_files": [], "partial_files": [],
        "unexpected_files": [], "issues": [issue], "warnings": [],
        "disk_usage": {}, "manifest_digest": digest,
        "manifest_entries": len(record.get("required_files") or []),
        "complete": False, "hashes_verified": False,
        "error_code": str(code or ""),
        "source": source, "simulated": sim,
        "execution_environment": env_name, "offline_substitute": offline,
    }


def _record_integrity_failure(record: Mapping[str, Any], code: str, message: str, *,
                              execution_environment: str = "", offline_substitute: bool | None = None,
                              simulated: bool | None = None, source: str = "live_aup_remote_worker") -> dict[str, Any]:
    inspection = _build_integrity_failure_inspection(
        record, code, message, execution_environment=execution_environment,
        offline_substitute=offline_substitute, simulated=simulated, source=source)
    model_id = str(record.get("model_id") or "")
    if model_id:
        try:
            _persist_cache_inspection(model_id, inspection)
        except Exception as exc:  # noqa: BLE001
            inspection["persist_error"] = _safe_text(exc, 200)
        try:
            append_service_audit("model_integrity_failure", {
                "model_id": model_id, "repository_id": record.get("repository_id"),
                "resolved_revision": record.get("resolved_revision"), "error_code": code,
                "cache_state": inspection["status"],
                "execution_environment": inspection["execution_environment"],
                "offline_substitute": inspection["offline_substitute"],
                "simulated": inspection["simulated"],
            })
        except Exception:  # noqa: BLE001
            pass
    return inspection


def note_task_integrity_failure(snapshot: Mapping[str, Any] | None, error_code: str,
                                error_message: str = "", *, execution_environment: str = "",
                                offline_substitute: bool | None = None,
                                simulated: bool | None = None) -> dict[str, Any]:
    """任务推理完整性失败后使对应登记模型缓存/验证状态失效（不自动重新下载或切换模型）。"""
    code = str(error_code or "").strip().upper()
    if not is_integrity_error_code(code):
        return {"handled": False, "reason": "not_integrity_error"}
    if not isinstance(snapshot, Mapping):
        return {"handled": False, "reason": "missing_snapshot"}
    model_id = str(snapshot.get("model_id") or "")
    if not model_id:
        return {"handled": False, "reason": "legacy_or_no_model_id"}
    try:
        record = _store().get_model(model_id)
    except Exception as exc:  # noqa: BLE001
        return {"handled": False,
                "reason": f"registry_read_error:{getattr(exc, 'code', type(exc).__name__)}"}
    if record is None:
        return {"handled": False, "reason": "model_not_found"}
    if (str(record.get("repository_id") or "").casefold() != str(snapshot.get("repository_id") or "").casefold()
            or str(record.get("resolved_revision") or "").lower()
            != str(snapshot.get("resolved_revision") or "").lower()
            or str(record.get("selected_dtype") or "").lower()
            != str(snapshot.get("selected_dtype") or "").lower()):
        return {"handled": False, "reason": "snapshot_identity_mismatch"}
    snap_digest = str(snapshot.get("verified_manifest_digest") or snapshot.get("manifest_digest") or "").lower()
    _, trusted_digest = cm_registry.record_trusted_manifest(record)
    if snap_digest and trusted_digest and snap_digest != trusted_digest:
        return {"handled": False, "reason": "snapshot_manifest_digest_mismatch"}
    inspection = _record_integrity_failure(
        record, code, error_message, execution_environment=execution_environment,
        offline_substitute=offline_substitute, simulated=simulated,
        source="live_aup_offline_substitute_worker" if (offline_substitute or _is_offline_substitute()) else "live_aup_remote_worker")
    if inspection.get("persist_error"):
        return {"handled": False, "model_id": model_id, "error_code": code,
                "reason": "registry_persist_failed", "cache_state": inspection["status"],
                "verification_state": "", "task_ready": False}
    try:
        after = _store().get_model(model_id) or {}
    except Exception as exc:  # noqa: BLE001
        return {"handled": False, "model_id": model_id, "error_code": code,
                "reason": f"registry_read_error:{getattr(exc, 'code', type(exc).__name__)}",
                "cache_state": inspection["status"], "verification_state": "", "task_ready": False}
    if str(after.get("cache_state") or "") != str(inspection.get("status") or ""):
        return {"handled": False, "model_id": model_id, "error_code": code,
                "reason": "registry_persist_not_confirmed",
                "cache_state": str(after.get("cache_state") or ""),
                "verification_state": str(after.get("verification_state") or ""),
                "task_ready": bool(after.get("task_ready"))}
    return {"handled": True, "model_id": model_id, "error_code": code,
            "cache_state": after.get("cache_state"),
            "verification_state": after.get("verification_state") or "",
            "task_ready": bool(after.get("task_ready"))}


def _live_available_seconds(op: Mapping[str, Any], fallback_remaining: float) -> int:
    soft = op.get("soft_deadline_epoch")
    if isinstance(soft, (int, float)) and not isinstance(soft, bool) and math.isfinite(float(soft)):
        return max(0, int(round(float(soft) - time.time())))
    return max(0, int(round(fallback_remaining)))


def _worker_download_live(op: dict[str, Any]) -> None:
    """live 生产调用链：在受控 AUP 实例内核执行 Worker 实际下载/校验（不调用 Mock API）。"""
    op_id = str(op["operation_id"])
    record = _store().get_model(str(op.get("model_id") or ""))
    if record is None:
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code="MODEL_NOT_FOUND", error_message="模型登记已不存在，取消下载。")
        return
    if op.get("cancel_requested") or _events_set(op_id):
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="下载在开始前取消；未执行远端文件写入（实例将自动关闭）。")
        return
    trusted_entries, trusted_digest = cm_registry.record_trusted_manifest(record)
    started_mono = time.monotonic()
    runtime_seconds = int(op.get("runtime_minutes") or 20) * 60
    last_save = [0.0]

    def on_progress(event: Mapping[str, Any]) -> None:
        try:
            phase = str(event.get("phase") or "")
            if phase == "DOWNLOADING":
                op["stage"] = "DOWNLOADING"
            elif phase in {"VERIFYING_INTEGRITY", "COMPLETED"}:
                op["stage"] = "VERIFYING_INTEGRITY"
            for key in ("current_file", "files_total", "files_completed", "bytes_downloaded", "bytes_total",
                        "speed_bytes_per_second", "eta_seconds", "resumed_files", "resumed_bytes"):
                if key in event and event.get(key) is not None:
                    op[key] = event.get(key)
            elapsed = float(event.get("elapsed_seconds") or max(0.0, time.monotonic() - started_mono))
            op["elapsed_seconds"] = max(0.0, elapsed)
            op["available_runtime_seconds"] = _live_available_seconds(op, runtime_seconds - elapsed)
            now_mono = time.monotonic()
            if now_mono - last_save[0] >= 0.2 or phase in {"VERIFYING_INTEGRITY", "COMPLETED"}:
                last_save[0] = now_mono
                _save_op(op)
        except Exception:  # noqa: BLE001
            pass

    def cancel_check() -> bool:
        return bool(op.get("cancel_requested")) or _events_set(op_id)

    outcome = cm_live.run_remote_operation(op, record, mode="download",
                                           progress_cb=on_progress, cancel_check=cancel_check)
    outcome_diag = outcome.get("diagnostics") if isinstance(outcome.get("diagnostics"), Mapping) else {}
    if outcome_diag:
        op["diagnostics"] = dict(outcome_diag)
    deadline_meta = {key: outcome.get(key) for key in (
        "deadline_source", "server_deadline_epoch", "soft_deadline_epoch",
        "remaining_seconds_at_dispatch", "worker_time_budget_seconds", "deadline_error_code")}
    for key, value in deadline_meta.items():
        if value is not None:
            op[key] = value
    result_doc = outcome.get("result") if isinstance(outcome.get("result"), Mapping) else {}
    inspection = result_doc.get("cache_inspection") if isinstance(result_doc.get("cache_inspection"), Mapping) else None
    state_after = "UNKNOWN"
    if inspection is not None:
        state_after = str(inspection.get("status") or "UNKNOWN")
        try:
            _persist_cache_inspection(str(record["model_id"]), inspection)
        except Exception as exc:  # noqa: BLE001
            op["persist_warning"] = _safe_text(exc, 200)
    offline = bool(outcome.get("offline_substitute", _is_offline_substitute()))
    exec_env = str(outcome.get("execution_environment") or _execution_environment())
    mode_sim = bool(outcome.get("simulated", offline))
    primary_status = "failed"
    primary_ok = False
    error_code = "DOWNLOAD_FAILED"
    error_message = "云端下载失败。"
    result: dict[str, Any] = {
        "cache_state": state_after, "integrity_verified": False, "simulated": mode_sim,
        "execution_environment": exec_env, "offline_substitute": offline,
        "remote_execution_ok": outcome.get("ok") is True,
        "remote_error_code": str(outcome.get("error_code") or ""),
        "kernel_cleaned": bool(outcome.get("kernel_cleaned")),
        "diagnostics": dict(outcome_diag),
        **deadline_meta,
    }
    if outcome.get("cancelled"):
        primary_status = "cancelled"
        error_code = "CANCELLED"
        error_message = "下载已取消；已完成文件与 .utt_part 保留供安全续传（未标记完整）。"
    elif outcome.get("timeout"):
        primary_status = "failed"
        error_code = "RUNTIME_LIMIT_REACHED"
        error_message = (f"达到本次运行时上限（{int(op.get('runtime_minutes') or 0)} 分钟）："
                         "已中断远端下载并自动关闭受控实例（未标记完整）。")
    elif outcome.get("ok") is not True:
        primary_status = "failed"
        error_code = str(outcome.get("error_code") or result_doc.get("error_code") or "DOWNLOAD_FAILED")
        error_message = str(result_doc.get("error") or outcome.get("error_message") or "云端下载失败。")
        if inspection is not None and state_after != "CACHED":
            error_message += f"（实际缓存状态 {state_after}）"
    elif (state_after == "CACHED" and result_doc.get("completed") is True
          and result_doc.get("integrity_verified") is True
          and (not trusted_digest
               or str((inspection or {}).get("manifest_digest") or result_doc.get("manifest_digest") or "").lower() == trusted_digest)):
        primary_status, primary_ok = "completed", True
        error_code, error_message = "", ""
        result.update({
            "integrity_verified": True,
            "bytes_downloaded": result_doc.get("bytes_downloaded"),
            "bytes_total": result_doc.get("bytes_total"),
            "files_completed": result_doc.get("files_completed"),
            "files_total": result_doc.get("files_total"),
            "resumed_files": result_doc.get("resumed_files"),
            "resumed_bytes": result_doc.get("resumed_bytes"),
            "already_cached": bool(result_doc.get("already_cached")),
            "runtime_policy": result_doc.get("runtime_policy"),
            "worker_elapsed_seconds": result_doc.get("elapsed_seconds"),
        })
        for key in ("bytes_downloaded", "bytes_total", "files_completed", "files_total",
                    "resumed_files", "resumed_bytes"):
            if result_doc.get(key) is not None:
                op[key] = result_doc.get(key)
    elif (state_after == "CACHED" and result_doc.get("completed") is True
          and result_doc.get("integrity_verified") is True and trusted_digest
          and str((inspection or {}).get("manifest_digest") or result_doc.get("manifest_digest") or "").lower() != trusted_digest):
        error_code = "MODEL_MANIFEST_DIGEST_MISMATCH"
        error_message = "远端下载校验摘要与登记的可信清单摘要不一致，拒绝标记完整；请重新下载并重新验证。"
    elif inspection is None:
        error_code = str(result_doc.get("error_code") or "CACHE_CHECK_MISSING")
        error_message = "远端下载未返回实际缓存检查结果，拒绝标记完整。"
    elif state_after != "CACHED":
        error_code = str(result_doc.get("error_code") or "INTEGRITY_CHECK_FAILED")
        error_message = f"远端下载报告完成，但实际缓存检查未通过（{state_after}）；不标记完整，请检查后重新下载。"
    else:
        error_code = "DOWNLOAD_INCOMPLETE"
        error_message = "远端下载未确认完成/完整性校验，拒绝标记完整。"

    if (not primary_ok and is_integrity_error_code(error_code)
            and (inspection is None or state_after == "CACHED")):
        inv = _record_integrity_failure(
            record, error_code, error_message, execution_environment=exec_env,
            offline_substitute=offline, simulated=mode_sim,
            source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
        state_after = str(inv.get("status") or state_after)

    if record is not None and primary_ok:
        try:
            now = _now()
            def compute(rec: dict[str, Any]) -> dict[str, Any]:
                summary = dict(rec.get("cache_summary") or {})
                summary.update({
                    "integrity_verified": True, "verified_at": now, "last_download_operation": op_id,
                    "download_transfer_bytes": result_doc.get("bytes_total"),
                    "source": "live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker",
                    "execution_environment": exec_env, "offline_substitute": offline,
                    "simulated": mode_sim,
                })
                return {"cache_summary": summary, "cache_last_error": "", "last_sync_time": now,
                        "last_error": rec.get("last_error") or ""}
            _update_record_safe(str(record["model_id"]), compute)
        except Exception:  # noqa: BLE001
            pass
    result["cache_state"] = state_after
    op["result"] = result
    op["integrity_verified"] = bool(primary_ok)
    op["cache_state_after"] = state_after
    if primary_ok:
        op["stage"] = "VERIFYING_INTEGRITY"
    append_service_audit("download_finished", {
        "operation_id": op_id, "primary_status": primary_status, "error_code": error_code,
        "cache_state": state_after, "files_completed": op.get("files_completed"),
        "execution_environment": exec_env, "offline_substitute": offline,
        "simulated": mode_sim, "kernel_cleaned": bool(outcome.get("kernel_cleaned"))})
    _finalize_operation(op, primary_status=primary_status, primary_ok=primary_ok,
                        error_code=error_code, error_message=error_message)


def _validate_verify_worker_binding(record: Mapping[str, Any], result_doc: Mapping[str, Any]) -> tuple[str, str]:
    """校验远端验证结果的仓库/revision/精度/文件清单与登记的可信历史清单一致。"""
    trusted_entries, trusted_digest = cm_registry.record_trusted_manifest(record)
    if trusted_entries is None or not trusted_digest:
        return "MODEL_MANIFEST_INVALID", "登记记录缺少可信文件清单/摘要，无法应用验证结果。"
    entries = cm_registry.normalize_manifest_entries(result_doc.get("verified_manifest"), require_all_present=True)
    if entries is None:
        return "MODEL_MANIFEST_DIGEST_MISMATCH", "远端验证结果缺少完整已验证文件清单，拒绝标记通过。"
    calc = cm_registry.canonical_manifest_digest(entries)
    result_digest = str(result_doc.get("manifest_digest") or "").strip().lower()
    if result_digest != calc or calc != trusted_digest:
        return "MODEL_MANIFEST_DIGEST_MISMATCH", "远端验证结果的清单摘要与登记的可信历史清单不一致，拒绝标记通过。"
    if (str(result_doc.get("repository_id") or record.get("repository_id") or "").casefold()
            != str(record.get("repository_id") or "").casefold()
            or str(result_doc.get("resolved_revision") or record.get("resolved_revision") or "").lower()
            != str(record.get("resolved_revision") or "").lower()
            or str(result_doc.get("dtype") or record.get("selected_dtype") or "").lower()
            != str(record.get("selected_dtype") or "").lower()):
        return "MODEL_IDENTITY_MISMATCH", "远端验证结果的模型仓库/revision/精度与登记不一致，拒绝标记通过。"
    identity = result_doc.get("verified_model_identity")
    if isinstance(identity, Mapping):
        if (str(identity.get("repository_id") or "").casefold() != str(record.get("repository_id") or "").casefold()
                or str(identity.get("resolved_revision") or "").lower()
                != str(record.get("resolved_revision") or "").lower()
                or str(identity.get("dtype") or "").lower()
                != str(record.get("selected_dtype") or "").lower()
                or str(identity.get("manifest_digest") or "").lower() != trusted_digest):
            return "MODEL_IDENTITY_MISMATCH", "远端验证结果的已验证模型身份与登记不一致，拒绝标记通过。"
    return "", ""


def _worker_verify_live(op: dict[str, Any]) -> None:
    """live 生产调用链：在受控云端实例内实际检查缓存、加载模型并执行最小推理验证。"""
    op_id = str(op["operation_id"])
    record = _store().get_model(str(op.get("model_id") or ""))
    if record is None:
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code="MODEL_NOT_FOUND", error_message="模型登记已不存在，取消验证。")
        return
    if op.get("cancel_requested") or _events_set(op_id):
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="验证在加载前取消。")
        return
    started_mono = time.monotonic()
    runtime_seconds = int(op.get("runtime_minutes") or 20) * 60
    last_save = [0.0]
    last_phase = [""]

    def on_progress(event: Mapping[str, Any]) -> None:
        try:
            phase = str(event.get("phase") or "")
            if phase in {"CHECKING_CACHE", "LOADING_MODEL", "LOADING_WEIGHTS", "MOVING_TO_GPU",
                         "RECHECKING_MODEL", "RUNNING_INFERENCE"}:
                op["stage"] = phase
            elapsed = max(0.0, time.monotonic() - started_mono)
            op["elapsed_seconds"] = round(elapsed, 3)
            op["available_runtime_seconds"] = _live_available_seconds(op, runtime_seconds - elapsed)
            now_mono = time.monotonic()
            if phase != last_phase[0] or now_mono - last_save[0] >= 0.2:
                last_phase[0] = phase
                last_save[0] = now_mono
                _save_op(op)
        except Exception:  # noqa: BLE001
            pass

    def cancel_check() -> bool:
        return bool(op.get("cancel_requested")) or _events_set(op_id)

    outcome = cm_live.run_remote_operation(op, record, mode="verify",
                                           progress_cb=on_progress, cancel_check=cancel_check)
    outcome_diag = outcome.get("diagnostics") if isinstance(outcome.get("diagnostics"), Mapping) else {}
    if outcome_diag:
        op["diagnostics"] = dict(outcome_diag)
    deadline_meta = {key: outcome.get(key) for key in (
        "deadline_source", "server_deadline_epoch", "soft_deadline_epoch",
        "remaining_seconds_at_dispatch", "worker_time_budget_seconds", "deadline_error_code")}
    for key, value in deadline_meta.items():
        if value is not None:
            op[key] = value
    result_doc = outcome.get("result") if isinstance(outcome.get("result"), Mapping) else None
    inspection = result_doc.get("cache_inspection") if isinstance(result_doc, Mapping) and isinstance(
        result_doc.get("cache_inspection"), Mapping) else None
    state_after: str | None = None
    if inspection is not None:
        state_after = str(inspection.get("status") or "UNKNOWN")
        try:
            _persist_cache_inspection(str(record["model_id"]), inspection)
        except Exception as exc:  # noqa: BLE001
            op["persist_warning"] = _safe_text(exc, 200)
    offline = bool(outcome.get("offline_substitute", _is_offline_substitute()))
    exec_env = str(outcome.get("execution_environment") or _execution_environment())
    mode_sim = bool(outcome.get("simulated", offline))
    common: dict[str, Any] = {
        "cache_state": state_after or "UNKNOWN", "simulated": mode_sim,
        "execution_environment": exec_env, "offline_substitute": offline,
        "kernel_cleaned": bool(outcome.get("kernel_cleaned")),
        "diagnostics": dict(outcome_diag),
        **deadline_meta,
    }
    if outcome.get("cancelled"):
        op["result"] = {**common, "cancelled": True, "remote_error_code": str(outcome.get("error_code") or "CANCELLED")}
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="验证已取消；未应用本次验证结果。")
        return
    if outcome.get("timeout"):
        timeout_code = str(outcome.get("error_code") or "RUNTIME_LIMIT_REACHED")
        timeout_msg = (f"达到本次运行安全截止时间；"
                       f"已中断验证并自动关闭受控实例；未标记验证通过。")
        if is_integrity_error_code(timeout_code) or timeout_code == "RUNTIME_LIMIT_REACHED":
            # 验证未完成（超时）：不应用验证结果；若此前已有 VERIFIED，缓存可用性需按失败处理并重新验证。
            if record.get("verification_state") in {"VERIFIED", "VERIFYING"} or is_integrity_error_code(timeout_code):
                inv = _record_integrity_failure(
                    record, timeout_code if is_integrity_error_code(timeout_code) else "MODEL_INTEGRITY_TIMEOUT",
                    timeout_msg, execution_environment=exec_env, offline_substitute=offline,
                    simulated=mode_sim, source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
                common["cache_state"] = inv["status"]
        op["result"] = {**common, "timeout": True, "remote_error_code": timeout_code}
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code=timeout_code,
                            error_message=(timeout_msg))
        append_service_audit("verify_failed", {"operation_id": op_id, "model_id": op.get("model_id"),
                                               "code": timeout_code, "state": "FAILED",
                                               "simulated": mode_sim, "execution_environment": exec_env})
        return
    if result_doc is None:
        code = str(outcome.get("error_code") or "VERIFY_REMOTE_FAILED")
        msg = str(outcome.get("error_message") or "受控云端验证执行失败；未修改验证状态。")
        if is_integrity_error_code(code):
            inv = _record_integrity_failure(
                record, code, msg, execution_environment=exec_env, offline_substitute=offline,
                simulated=mode_sim, source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
            common["cache_state"] = inv["status"]
            msg = msg + "；请重新下载并重新验证该模型。"
        op["result"] = {**common, "error_code": code, "error": msg}
        _finalize_operation(op, primary_status="failed", primary_ok=False, error_code=code, error_message=msg)
        append_service_audit("verify_call_failed", {"operation_id": op_id, "code": code,
                                                    "simulated": mode_sim, "execution_environment": exec_env})
        return
    if op.get("cancel_requested") or _events_set(op_id):
        op["result"] = {**common, "cancelled": True}
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="验证已取消；未应用本次验证结果。")
        return
    if state_after != "CACHED":
        result_code = str(result_doc.get("error_code") or "").strip().upper()
        result_msg = str(result_doc.get("error") or "")
        env_for_failure = dict(result_doc.get("environment") or {})
        if is_integrity_error_code(result_code):
            code = result_code
            msg = result_msg or f"云端验证完整性校验失败（{code}），禁止加载模型或推理。"
        elif state_after is None:
            if result_code == "CACHE_NOT_READY":
                code = "CACHE_NOT_READY"
                msg = result_msg or "云端受管缓存检查未通过，禁止加载模型或推理。"
            else:
                code = result_code or "CACHE_CHECK_MISSING"
                msg = result_msg or "远端验证未返回实际缓存检查结果；拒绝应用验证通过结果。"
        elif result_code == "CACHE_NOT_READY":
            code = "CACHE_NOT_READY"
            msg = result_msg or f"实际云端受管缓存检查未通过（{state_after}），禁止加载推理。"
        else:
            code = "CACHE_CHANGED_DURING_VERIFY"
            msg = f"验证期间实际云端受管缓存状态为 {state_after}；拒绝应用验证通过结果。"
        if is_integrity_error_code(code):
            if inspection is None or state_after == "CACHED":
                inv = _record_integrity_failure(
                    record, code, msg, execution_environment=exec_env, offline_substitute=offline,
                    simulated=mode_sim, source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
                common["cache_state"] = inv["status"]
            msg = msg + "；请重新下载并重新验证该模型。"
        apply_doc = {
            "ok": False, "state": "FAILED", "error_code": code, "error": msg,
            "timestamp": _now(), "simulated": mode_sim, "execution_environment": exec_env,
            "offline_substitute": offline, "environment": env_for_failure,
        }
        recorded_state = _apply_verification_result_safe(str(record["model_id"]), apply_doc,
                                                         runtime_mode=_registry_runtime_mode())
        op["verification_state_after"] = recorded_state
        op["result"] = {**common, "verification_state": recorded_state, "error_code": code, "error": msg}
        _finalize_operation(op, primary_status="failed", primary_ok=False, error_code=code, error_message=msg)
        append_service_audit("verify_failed", {"operation_id": op_id, "model_id": op.get("model_id"),
                                               "code": code, "state": recorded_state,
                                               "simulated": mode_sim, "execution_environment": exec_env})
        return
    apply_doc = dict(result_doc)
    result_error_code = str(result_doc.get("error_code") or "").strip().upper()
    if is_integrity_error_code(result_error_code):
        inv = _record_integrity_failure(
            record, result_error_code, str(result_doc.get("error") or "云端模型完整性校验失败"),
            execution_environment=exec_env, offline_substitute=offline, simulated=mode_sim,
            source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
        common["cache_state"] = inv["status"]
        apply_doc["ok"] = False
        apply_doc["state"] = "FAILED"
    if str(result_doc.get("state") or "").upper() == "VERIFIED" and result_doc.get("ok") is not True:
        apply_doc = {**dict(result_doc), "ok": False, "state": "FAILED",
                     "error_code": "VERIFY_RESPONSE_INVALID", "error": "验证响应标记不一致，拒绝通过。"}
    if str(apply_doc.get("state") or "").upper() == "VERIFIED" and apply_doc.get("ok") is True:
        bind_code, bind_msg = _validate_verify_worker_binding(record, apply_doc)
        if bind_code:
            inv = _record_integrity_failure(
                record, bind_code, bind_msg, execution_environment=exec_env, offline_substitute=offline,
                simulated=mode_sim, source="live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker")
            common["cache_state"] = inv["status"]
            apply_doc = {
                "ok": False, "state": "FAILED", "error_code": bind_code, "error": bind_msg,
                "timestamp": _now(), "simulated": mode_sim, "execution_environment": exec_env,
                "offline_substitute": offline, "environment": dict(result_doc.get("environment") or {}),
            }
    recorded_state = _apply_verification_result_safe(str(record["model_id"]), apply_doc,
                                                     runtime_mode=_registry_runtime_mode())
    op["verification_state_after"] = recorded_state
    op["result"] = {
        "verification_state": recorded_state, "simulated": mode_sim,
        "execution_environment": exec_env, "offline_substitute": offline,
        "cache_state": state_after,
        "metrics": dict(result_doc.get("metrics") or {}),
        "environment": dict(result_doc.get("environment") or {}),
        "checks": list(result_doc.get("checks") or []),
        "minimal_inference": dict(result_doc.get("minimal_inference") or {}),
        "output_preview": str(result_doc.get("output_preview") or "")[:300],
        "error": str(apply_doc.get("error") or ""),
        "error_code": str(apply_doc.get("error_code") or ""),
        "timestamp": apply_doc.get("timestamp"),
        "attestation": str(apply_doc.get("attestation") or ""),
        "manifest_digest": str(apply_doc.get("manifest_digest") or ""),
        "verified_manifest_count": len(apply_doc.get("verified_manifest") or []),
        "diagnostics": dict(outcome_diag),
    }
    if recorded_state == "VERIFIED" and apply_doc.get("ok") is True:
        op["stage"] = "RUNNING_INFERENCE"
        audit_event = ("verify_passed_offline_substitute" if offline
                       else ("verify_passed_real" if not mode_sim else "verify_passed_simulated"))
        append_service_audit(audit_event, {"operation_id": op_id, "model_id": op.get("model_id"),
                                           "state": recorded_state, "simulated": mode_sim,
                                           "execution_environment": exec_env,
                                           "offline_substitute": offline})
        _finalize_operation(op, primary_status="completed", primary_ok=True, error_code="", error_message="")
    else:
        code = str(apply_doc.get("error_code") or recorded_state)
        msg = str(apply_doc.get("error") or "模型加载/最小推理验证未通过。")
        append_service_audit("verify_failed", {"operation_id": op_id, "model_id": op.get("model_id"),
                                               "state": recorded_state, "code": code,
                                               "simulated": mode_sim, "execution_environment": exec_env})
        _finalize_operation(op, primary_status="failed", primary_ok=False, error_code=code, error_message=msg)


def _worker_download(op: dict[str, Any]) -> None:
    if _is_live_runtime():
        _worker_download_live(op)
        return
    op_id = str(op["operation_id"])
    record = _store().get_model(str(op.get("model_id") or ""))
    session = op.get("server_session") or {}
    base = cloud_aup_base_url()
    started_mono = time.monotonic()
    runtime_seconds = int(op.get("runtime_minutes") or 20) * 60
    deadline = started_mono + runtime_seconds + 5.0
    primary_status = "failed"
    primary_ok = False
    error_code = "DOWNLOAD_FAILED"
    error_message = "云端模型下载失败。"
    result: dict[str, Any] = {"integrity_verified": False, "simulated": True}

    def persist_inspection() -> str:
        if record is None:
            return "UNKNOWN"
        try:
            fresh = _load_record(str(record["model_id"]))
        except CloudModelError:
            fresh = record
        inspection = _inspect_record_cache(fresh)
        try:
            updated = _persist_cache_inspection(str(fresh["model_id"]), inspection)
            op["cache_state_after"] = inspection.get("status")
            if inspection.get("status") != "CACHED" and updated.get("verification_state") == "VERIFIED":
                _update_record_safe(str(fresh["model_id"]), lambda rec: {
                    "verification_state": "STALE", "verification_binding": "", "verification_level": "",
                    "task_ready": False, "verification_stale_reason": "下载/缓存检查未保持完整，旧验证失效。",
                    "last_error": "验证已过期：缓存状态变为 " + str(inspection.get("status")),
                })
        except Exception as exc:  # noqa: BLE001
            op["persist_warning"] = _safe_text(exc, 200)
        return str(inspection.get("status") or "UNKNOWN")

    resp = _http_json(base, "POST", "/mock-aup/cache/download", {
        "operation_id": op_id, "session_id": session.get("session_id"),
        "lease_id": session.get("lease_id"), "repository_id": op.get("repository_id"),
        "resolved_revision": op.get("resolved_revision"),
    }, timeout=15.0, auth=True)
    body = resp.get("body") if isinstance(resp.get("body"), dict) else {}
    if not (resp.get("connected") and resp.get("ok")):
        # 下载请求结果不确定/失败：仍以实际缓存检查为准，且必须安全关机
        state_after = persist_inspection()
        code = str((resp.get("error") or {}).get("code") or "DOWNLOAD_START_FAILED")
        _finalize_operation(op, primary_status="failed", primary_ok=False, error_code=code,
                            error_message="无法开始云端下载：" + str((resp.get("error") or {}).get("message") or "") +
                                          f"（实际缓存状态 {state_after}）")
        append_service_audit("download_start_failed", {"operation_id": op_id, "code": code, "cache_state": state_after})
        return

    cancel_sent = False
    consecutive_poll_failures = 0
    mock_doc: dict[str, Any] | None = None
    last_save = 0.0
    last_progress_signature: tuple[Any, ...] | None = None
    terminal: dict[str, Any] | None = None
    while True:
        elapsed_wall = round(time.monotonic() - started_mono, 3)
        if not cancel_sent and (op.get("cancel_requested") or _events_set(op_id)):
            cancel_sent = True
            op["cancel_requested"] = True
            op["stage"] = "DOWNLOADING"
            _save_op(op)
            _http_json(base, "POST", f"/mock-aup/cache/download/{op_id}/cancel", {}, timeout=5.0, auth=True)
        poll = _http_json(base, "GET", f"/mock-aup/cache/download/{op_id}", timeout=5.0, auth=True)
        if not (poll.get("connected") and poll.get("ok")):
            consecutive_poll_failures += 1
            if consecutive_poll_failures >= 3:
                error_code = "DOWNLOAD_STATUS_UNAVAILABLE"
                error_message = "无法读取 Mock AUP 下载状态（连续失败）；不会自动重试下载。"
                break
            time.sleep(0.05)
            continue
        consecutive_poll_failures = 0
        mock_doc = (poll.get("body") or {}).get("operation") if isinstance((poll.get("body") or {}).get("operation"), dict) else None
        if mock_doc is None:
            error_code = "DOWNLOAD_STATUS_INVALID"
            error_message = "Mock AUP 下载状态响应无效。"
            break
        m_stage = str(mock_doc.get("stage") or "")
        op["stage"] = {"VERIFYING": "VERIFYING_INTEGRITY"}.get(m_stage, m_stage if m_stage in {
            "DOWNLOADING", "VERIFYING_INTEGRITY", "CHECKING_CACHE", "PREPARING", "FETCHING_METADATA"} else "DOWNLOADING")
        if m_stage not in {"DOWNLOADING", "VERIFYING"}:
            op["stage"] = "CHECKING_CACHE" if m_stage in {"PREPARING", "FETCHING_METADATA"} else op.get("stage")
        for key in ("current_file", "files_total", "files_completed", "bytes_downloaded", "bytes_total",
                    "speed_bytes_per_second", "eta_seconds", "elapsed_seconds", "resumed_files", "resumed_bytes",
                    "integrity_verified", "cache_state_hint"):
            if key in mock_doc:
                op[key] = mock_doc.get(key)
        op["elapsed_seconds"] = max(elapsed_wall, float(mock_doc.get("elapsed_seconds") or 0.0))
        op["available_runtime_seconds"] = max(0, int(runtime_seconds - elapsed_wall))
        m_status = str(mock_doc.get("status") or "")
        signature = (op.get("stage"), m_status, op.get("current_file"), op.get("files_completed"),
                     op.get("bytes_downloaded"), op.get("bytes_total"))
        now_mono = time.monotonic()
        if signature != last_progress_signature or now_mono - last_save >= 0.1 or m_status not in {"queued", "running"}:
            last_progress_signature = signature
            last_save = now_mono
            op = _save_op(op)
        if m_status in {"completed", "failed", "cancelled", "interrupted"}:
            terminal = mock_doc
            break
        if now_mono >= deadline:
            # 到期保护：取消下载并进入自动关机流程（不会搁置服务器）
            if not cancel_sent:
                _http_json(base, "POST", f"/mock-aup/cache/download/{op_id}/cancel", {}, timeout=5.0, auth=True)
            error_code = "RUNTIME_LIMIT_REACHED"
            error_message = f"达到本次运行时上限（{int(op.get('runtime_minutes') or 0)} 分钟）：已请求取消下载并自动关闭实例。"
            break
        time.sleep(0.05)

    state_after = persist_inspection()
    op["cache_state_after"] = state_after
    verified_flag = False
    if terminal is not None:
        t_status = str(terminal.get("status") or "")
        code = str(terminal.get("error_code") or "")
        msg = str(terminal.get("error_message") or "")
        if t_status == "completed":
            if state_after == "CACHED":
                primary_status, primary_ok = "completed", True
                error_code, error_message = "", ""
                verified_flag = True
                result.update({
                    "cache_state": state_after, "integrity_verified": True,
                    "bytes_downloaded": op.get("bytes_downloaded") or terminal.get("bytes_downloaded"),
                    "bytes_total": op.get("bytes_total") or terminal.get("bytes_total"),
                    "files_completed": op.get("files_completed") or terminal.get("files_completed"),
                    "files_total": op.get("files_total") or terminal.get("files_total"),
                    "resumed_files": terminal.get("resumed_files"), "resumed_bytes": terminal.get("resumed_bytes"),
                    "cache_bytes": (terminal.get("files_total") is not None),
                })
            else:
                primary_status, primary_ok = "failed", False
                error_code, error_message = "INTEGRITY_CHECK_FAILED", (
                    f"Mock 下载报告完成，但实际本地缓存检查为 {state_after}；不标记完整，请检查后重新下载。")
        elif t_status == "cancelled":
            primary_status, primary_ok = "cancelled", False
            error_code, error_message = "CANCELLED", "下载已取消；已完成文件与 .utt_part 保留供安全续传（未标记完整）。"
        elif t_status == "interrupted":
            primary_status, primary_ok = "interrupted", False
            error_code, error_message = code or "DOWNLOAD_INTERRUPTED", (msg or "下载中断；已完成文件与 .utt_part 保留供安全续传。") + \
                f"（实际缓存状态 {state_after}）"
        else:
            primary_status, primary_ok = "failed", False
            error_code, error_message = code or "DOWNLOAD_FAILED", (msg or "云端下载失败。") + f"（实际缓存状态 {state_after}）"
    else:
        primary_status, primary_ok = "failed", False

    if record is not None and primary_ok:
        # 成功后记录缓存完整性事实（不含敏感信息）
        try:
            now = _now()
            def compute(rec: dict[str, Any]) -> dict[str, Any]:
                summary = dict(rec.get("cache_summary") or {})
                summary.update({"integrity_verified": True, "verified_at": now, "last_download_operation": op_id,
                                "download_transfer_bytes": op.get("bytes_total")})
                return {"cache_summary": summary, "cache_last_error": "", "last_sync_time": now,
                        "last_error": rec.get("last_error") or ""}
            _update_record_safe(str(record["model_id"]), compute)
        except Exception:  # noqa: BLE001
            pass
    result["cache_state"] = state_after
    op["result"] = result
    op["integrity_verified"] = bool(primary_ok)
    if primary_ok:
        op["stage"] = "VERIFYING_INTEGRITY"
    append_service_audit("download_finished", {"operation_id": op_id, "primary_status": primary_status,
                                               "error_code": error_code, "cache_state": state_after,
                                               "files_completed": op.get("files_completed")})
    _finalize_operation(op, primary_status=primary_status, primary_ok=primary_ok,
                        error_code=error_code, error_message=error_message)


def _worker_verify(op: dict[str, Any]) -> None:
    if _is_live_runtime():
        _worker_verify_live(op)
        return
    op_id = str(op["operation_id"])
    record = _store().get_model(str(op.get("model_id") or ""))
    session = op.get("server_session") or {}
    base = cloud_aup_base_url()
    if record is None:
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code="MODEL_NOT_FOUND", error_message="模型登记已不存在，取消验证。")
        return
    if op.get("cancel_requested") or _events_set(op_id):
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="验证在加载前取消。")
        return
    # 调用前再次实际检查本地（受管）缓存：非 CACHED 一律禁止加载/推理
    inspection_before = _inspect_record_cache(record)
    if inspection_before.get("status") != "CACHED":
        _persist_cache_inspection(str(record["model_id"]), inspection_before)
        op["cache_state_after"] = inspection_before.get("status")
        op["result"] = {"cache_state": inspection_before.get("status"), "simulated": True,
                        "blocked_before_inference": True}
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code="CACHE_NOT_READY",
                            error_message=(f"缓存检查未通过（{inspection_before.get('status')}），"
                                           "禁止加载推理；未调用模型加载/最小推理。"))
        append_service_audit("verify_blocked_cache", {"operation_id": op_id,
                                                      "cache_state": inspection_before.get("status")})
        return
    op["stage"] = "LOADING_MODEL"
    _save_op(op)
    runtime_seconds = int(op.get("runtime_minutes") or 20) * 60
    timeout = max(10.0, min(120.0, float(runtime_seconds)))
    resp = _http_json(base, "POST", "/mock-aup/model/verify", {
        "operation_id": op_id, "session_id": session.get("session_id"), "lease_id": session.get("lease_id"),
        "repository_id": op.get("repository_id"), "resolved_revision": op.get("resolved_revision"),
        "dtype": op.get("dtype"), "context_length": op.get("context_length"),
    }, timeout=timeout, auth=True)
    body = resp.get("body") if isinstance(resp.get("body"), dict) else {}
    result_doc = body.get("result") if isinstance(body.get("result"), dict) else None
    state_after = str(_inspect_record_cache(record).get("status") or "UNKNOWN")
    op["cache_state_after"] = state_after
    if not (resp.get("connected") and resp.get("ok") and body.get("ok") and result_doc is not None):
        err = resp.get("error") or {}
        code = str(err.get("code") or "VERIFY_SERVICE_ERROR")
        msg = str(err.get("message") or "Mock 模型验证调用失败（未修改本地验证状态）。")
        op["result"] = {"error_code": code, "error": msg, "simulated": True}
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code=code, error_message=msg)
        append_service_audit("verify_call_failed", {"operation_id": op_id, "code": code})
        return
    if op.get("cancel_requested") or _events_set(op_id):
        _finalize_operation(op, primary_status="cancelled", primary_ok=False,
                            error_code="CANCELLED", error_message="验证已取消；未应用本次验证结果。")
        return
    if state_after != "CACHED":
        # 缓存在校验期间发生变化：不应用验证结果（防止对损坏/缺失缓存标记通过）
        synthetic = {"ok": False, "state": "FAILED", "error_code": "CACHE_CHANGED_DURING_VERIFY",
                     "error": f"验证期间实际缓存状态变为 {state_after}；拒绝应用验证通过结果。",
                     "timestamp": _now(), "simulated": True,
                     "environment": result_doc.get("environment") or {}}
        _apply_verification_to_registry(str(record["model_id"]), synthetic)
        op["result"] = {"verification_state": "FAILED", "error": synthetic["error"], "simulated": True}
        op["verification_state_after"] = "FAILED"
        _finalize_operation(op, primary_status="failed", primary_ok=False,
                            error_code="CACHE_CHANGED_DURING_VERIFY", error_message=synthetic["error"])
        return
    apply_input = dict(result_doc)
    trusted_entries, trusted_digest = cm_registry.record_trusted_manifest(record)
    if trusted_entries is not None and trusted_digest:
        apply_input["verified_manifest"] = trusted_entries
        apply_input["manifest_digest"] = trusted_digest
        apply_input.setdefault("repository_id", record.get("repository_id"))
        apply_input.setdefault("resolved_revision", record.get("resolved_revision"))
        apply_input.setdefault("dtype", record.get("selected_dtype"))
    recorded_state = _apply_verification_result_safe(str(record["model_id"]), apply_input)
    op["verification_state_after"] = recorded_state
    op["result"] = {
        "verification_state": recorded_state, "simulated": True,
        "metrics": dict(result_doc.get("metrics") or {}),
        "environment": dict(result_doc.get("environment") or {}),
        "checks": list(result_doc.get("checks") or []),
        "minimal_inference": dict(result_doc.get("minimal_inference") or {}),
        "output_preview": str(result_doc.get("output_preview") or "")[:300],
        "error": str(apply_input.get("error") or ""), "error_code": str(apply_input.get("error_code") or ""),
        "timestamp": result_doc.get("timestamp"),
        "attestation": result_doc.get("attestation") or "",
        "manifest_digest": str(apply_input.get("manifest_digest") or ""),
        "verified_manifest_count": len(apply_input.get("verified_manifest") or []),
    }
    if recorded_state == "VERIFIED":
        op["stage"] = "RUNNING_INFERENCE"
        append_service_audit("verify_passed_simulated", {"operation_id": op_id, "model_id": op.get("model_id"),
                                                         "state": recorded_state, "simulated": True})
        _finalize_operation(op, primary_status="completed", primary_ok=True, error_code="", error_message="")
    else:
        code = str(result_doc.get("error_code") or recorded_state)
        msg = str(result_doc.get("error") or "模型加载/最小推理验证未通过。")
        append_service_audit("verify_failed", {"operation_id": op_id, "model_id": op.get("model_id"),
                                               "state": recorded_state, "code": code})
        _finalize_operation(op, primary_status="failed", primary_ok=False, error_code=code, error_message=msg)


def _apply_verification_result_safe(model_id: str, result: Mapping[str, Any], *,
                                    runtime_mode: str | None = None) -> str:
    """将验证结果写入注册表（绑定模型+revision+精度+GPU+环境）；返回已持久化的验证状态。"""
    applied_state = "FAILED"
    computed_state = "FAILED"
    reg_mode = str(runtime_mode or _registry_runtime_mode())

    def compute(rec: dict[str, Any]) -> dict[str, Any]:
        nonlocal computed_state
        working = dict(rec)
        cm_registry.apply_verification_result(working, result, runtime_mode=reg_mode)
        computed_state = str(working.get("verification_state") or "FAILED")
        updates: dict[str, Any] = {
            "verification_state": working.get("verification_state"),
            "verification_environment": working.get("verification_environment"),
            "verification_timestamp": working.get("verification_timestamp"),
            "verification_level": working.get("verification_level") or "",
            "verification_binding": working.get("verification_binding") or "",
            "verification_summary": working.get("verification_summary"),
            "verification_records": working.get("verification_records"),
            "verified_manifest": working.get("verified_manifest") or [],
            "verified_manifest_digest": working.get("verified_manifest_digest") or "",
            "verified_model_identity": working.get("verified_model_identity") or {},
            "last_error": working.get("last_error") or "",
            "task_ready": False,
        }
        if computed_state == "VERIFIED":
            updates["last_sync_time"] = working.get("last_sync_time") or _now()
            updates["verification_stale_reason"] = ""
        return updates

    try:
        _update_record_safe(model_id, compute)
    except Exception:  # noqa: BLE001
        # 未成功持久化绝不返回计算出的 VERIFIED；操作层将按 FAILED 收尾
        return "FAILED"
    applied_state = computed_state
    return applied_state


def _apply_verification_to_registry(model_id: str, result: Mapping[str, Any], *,
                                    runtime_mode: str | None = None) -> str:
    return _apply_verification_result_safe(model_id, result, runtime_mode=runtime_mode)


# ---------------------------------------------------------------------------
# 启动/取消/恢复入口
# ---------------------------------------------------------------------------

def _start_paid_operation(kind: str, model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(body or {})
    record = _load_record(model_id)
    token = str(payload.get("confirm_token") or "").strip()
    if not token:
        raise CloudModelError(
            "缺少一次性费用确认令牌：请先执行费用预检，核对 GPU 型号/费率/运行时长/预计最高积分/预算/余额并由用户明确确认后再提交。",
            code="CONFIRM_TOKEN_REQUIRED", status=400)
    options = _normalize_paid_options(payload)
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("拒绝重复/并发启动计费服务器：" + guard, code="ACTIVE_CLOUD_OPERATION", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    plan = _plan_paid_operation(kind, record, {**payload, **options})
    if plan.get("already_cached"):
        raise CloudModelError("云端受管缓存已完整存在，无需重新下载/启动 GPU；可直接进行加载验证。",
                              code="ALREADY_CACHED", status=409, extra={"cache_state": plan.get("cache_state"),
                                                                        "simulated": _service_simulated(),
                                                                        "execution_environment": _execution_environment()})
    fp = _plan_fingerprint(plan)
    op_id = f"op-{'dl' if kind == 'download' else 'vf'}-{uuid.uuid4().hex[:12]}"
    locked, holder = aup_service.try_acquire_account(
        op_id, model_id=str(record["model_id"]), model_name=str(record["repository_id"]),
        model_revision=str(record["resolved_revision"]))
    if not locked:
        raise CloudModelError(
            f"同一 AUP 账户已被其他云端任务/操作占用（{str((holder or {}).get('job_id') or '')}）；拒绝重复启动计费服务器。",
            code="ACCOUNT_BUSY", status=409, extra={"holder": (holder or {}).get("job_id"),
                                                    "simulated": _service_simulated(),
                                                    "execution_environment": _execution_environment()})
    try:
        _require_safe_launch("model_account_acquired")
        ok, message = aup_service.verify_confirm_token(token, fp)
    except Exception:
        aup_service.release_account(op_id)
        raise
    if not ok:
        aup_service.release_account(op_id)
        raise CloudModelError(message, code="CONFIRM_TOKEN_INVALID", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    now = _now()
    op: dict[str, Any] = {
        "operation_id": op_id, "kind": kind, "status": "pending", "stage": "PREFLIGHT",
        "model_id": record["model_id"], "display_name": record.get("display_name"),
        "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
        "requested_revision": record.get("requested_revision"),
        "dtype": record.get("selected_dtype"), "context_length": record.get("recommended_context_length"),
        "max_new_tokens": record.get("max_new_tokens"),
        "runtime_minutes": options["runtime_minutes"], "max_credits": options["max_credits"],
        "estimated_max_credits": plan.get("estimated_max_credits"),
        "rate_per_minute": plan.get("rate_per_minute"), "rate_source": plan.get("rate_source"),
        "balance_at_preflight": plan.get("balance"), "gpu": dict(plan.get("gpu") or {}),
        "owner_id": plan.get("owner_id"), "manifest_digest": plan.get("manifest_digest"),
        "created_at": now, "updated_at": now, "started_at": None, "finished_at": None,
        "cancel_requested": False, "cancel_requested_at": None,
        "bytes_downloaded": None, "bytes_total": None, "files_total": None, "files_completed": None,
        "speed_bytes_per_second": None, "eta_seconds": None, "elapsed_seconds": 0.0,
        "available_runtime_seconds": int(options["runtime_minutes"]) * 60,
        "simulated": _service_simulated(), "mode": aup_service.runtime_mode(),
        "execution_mode": _execution_mode(), "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(), "aup_job_id": "",
    }
    with _LOCK:
        _RUNNING_OPS.add(op_id)
        _OP_CANCEL_EVENTS[op_id] = threading.Event()
    try:
        _save_op(op, touch=False)
    except Exception:
        with _LOCK:
            _RUNNING_OPS.discard(op_id)
            _OP_CANCEL_EVENTS.pop(op_id, None)
        aup_service.release_account(op_id)
        raise
    thread = threading.Thread(target=_worker_entry, args=(op_id,), name=f"cloud-model-{kind}-{op_id}", daemon=True)
    with _LOCK:
        _OP_THREADS[op_id] = thread
    append_service_audit("operation_started", {
        "operation_id": op_id, "kind": kind, "model_id": record["model_id"],
        "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
        "runtime_minutes": options["runtime_minutes"], "max_credits": options["max_credits"],
        "estimated_max_credits": plan.get("estimated_max_credits"), "rate_per_minute": plan.get("rate_per_minute"),
        "rate_source": plan.get("rate_source"), "balance_at_preflight": plan.get("balance"),
    })
    thread.start()
    if _is_live_runtime():
        start_note = ("已通过一次性费用确认令牌校验；将启动 1 次离线替代 AUP 受控实例（生产 live 调用链 + 本地替代执行环境），"
                      "完成后自动关闭；不会自动续费或重复启动。" if _is_offline_substitute() else
                      "已通过一次性费用确认令牌校验；将启动 1 次真实 AUP 受控实例执行下载/验证，完成后自动关闭；"
                      "费用以 AUP 实际结算为准，不会自动续费或重复启动。")
    else:
        start_note = "已通过一次性费用确认令牌校验；将启动 1 次受控（模拟）云端实例，完成后自动关闭；不会自动续费或重复启动。"
    return {"ok": True, "operation_id": op_id, "operation": _public_operation(op),
            "model_id": record["model_id"], "simulated": _service_simulated(),
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
            "note": start_note}


def start_download(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return _start_paid_operation("download", model_id, body)


def start_verify(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return _start_paid_operation("verify", model_id, body)


def cancel_operation(op_id: str) -> dict[str, Any]:
    safe_id = _validate_op_id(op_id)
    with _LOCK:
        op = _read_op(safe_id)
        if op is None:
            raise CloudModelError(f"找不到云端操作：{op_id}", code="OPERATION_NOT_FOUND", status=404)
        op = _reconcile_orphan(op)
        status = str(op.get("status") or "")
        if status not in OP_ACTIVE_STATUSES:
            return {"ok": True, "already_terminal": True, "operation": _public_operation(op),
                    "message": f"操作已处于 {status} 状态，无需取消（不会启动/关闭任何服务器）。",
                    "simulated": _op_simulated(op), "execution_environment": _op_execution_environment(op)}
        event = _OP_CANCEL_EVENTS.get(safe_id)
        if event is not None:
            event.set()
        op["cancel_requested"] = True
        op["cancel_requested_at"] = _now()
        saved = _save_op(op)
        running_here = safe_id in _RUNNING_OPS
    if event is not None:
        event.set()
    live_op = _is_live_runtime() or _op_execution_environment(saved) != "mock_loopback"
    target_external = (running_here and not live_op and saved.get("kind") == "download"
                       and saved.get("server_session"))
    if target_external:
        _http_json(cloud_aup_base_url(), "POST", f"/mock-aup/cache/download/{safe_id}/cancel", {},
                   timeout=5.0, auth=True)
    append_service_audit("operation_cancel_requested", {"operation_id": safe_id, "status": saved.get("status"),
                                                       "execution_environment": _op_execution_environment(saved),
                                                       "simulated": _op_simulated(saved)})
    if live_op:
        cancel_note = ("已请求取消：不会自动重试/新增计费启动；受控云端 Worker 将中断当前操作、"
                       "保留已完成的安全缓存文件与 .utt_part，并在收尾时自动关闭本次启动的受管实例。")
    else:
        cancel_note = ("已请求取消：不会自动重试/新增计费启动；将保留已完成的安全缓存文件，"
                       "并在收尾时自动关闭本次启动的（模拟）云端实例。")
    return {"ok": True, "operation": _public_operation(saved),
            "simulated": _op_simulated(saved), "execution_environment": _op_execution_environment(saved),
            "message": cancel_note}


def _recover_operation_live(safe_id: str, op: dict[str, Any]) -> dict[str, Any]:
    """live 恢复检查：绝不自动重启/续跑；仅对有所有权记录的实例执行安全关闭，否则只读确认。"""
    with _LOCK:
        if safe_id in _RUNNING_OPS:
            return {"ok": True, "operation": _public_operation(op), "action": "still_running",
                    "message": "操作线程仍在执行，无需恢复；不会重复启动服务器。",
                    "simulated": _service_simulated(), "execution_environment": _execution_environment()}
        op = _reconcile_orphan(op)
    status = str(op.get("status") or "")
    status_info = _aup_status_readonly()
    if not status_info.get("connected"):
        err = status_info.get("error") or {}
        raise CloudModelError(
            "只读状态不可达，无法确认云端实例状态；未做任何启动/停止/重试：" + str(err.get("message") or ""),
            code="CLOUD_AUP_UNAVAILABLE", status=503,
            extra={"operation": _public_operation(op), "simulated": _service_simulated(),
                   "execution_environment": _execution_environment()})
    data = status_info.get("data") or {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    running = bool(server.get("running"))
    shutdown = cm_live.recover_stop_owned(op)
    default_action = ("safe_stop_confirmed" if shutdown.get("confirmed") else "safe_stop_unconfirmed")
    action = str(shutdown.get("action") or default_action)
    message = ""
    if action in {"safe_stop_confirmed", "confirmed_not_running"} and shutdown.get("confirmed"):
        op["shutdown"] = shutdown
        _enrich_operation_diagnostics(op, shutdown)
        if status in {"needs_attention", "pending", "running"}:
            final = str(op.get("primary_status") or "failed")
            if final == "completed":
                op["stage"] = "COMPLETED"
            elif final == "cancelled":
                op["stage"] = "CANCELLED"
            elif final == "interrupted":
                op["stage"] = "INTERRUPTED"
            else:
                final = final or "failed"
                op["stage"] = "FAILED" if final == "failed" else op.get("stage")
            op["status"] = final
            op["attention"] = None
            op["needs_recovery"] = False
            op["finished_at"] = _now()
            if final in {"completed", "cancelled"} and op.get("error_code") in {"SHUTDOWN_UNCONFIRMED", "START_UNCONFIRMED"}:
                op["error_code"] = ""
                op["error_message"] = ""
                op["primary_ok"] = final == "completed"
        elif status == "interrupted":
            op["attention"] = None
            op["needs_recovery"] = False
            op["shutdown"] = shutdown
        with _LOCK:
            _SHUTDOWN_HOLD_OPS.discard(safe_id)
            saved = _save_op(op)
            aup_service.release_account(safe_id)
        if action == "safe_stop_confirmed":
            message = ("只读恢复检查：已按所有权安全关闭本操作启动的云端实例（confirmed=true），账户锁已释放；"
                       "不会自动重启/续跑。")
        else:
            message = "只读恢复检查：云端服务器当前未运行，无遗留实例；未启动/重启服务器，账户锁已释放。"
    elif action == "server_occupied_by_other":
        op["status"] = "needs_attention"
        op["attention"] = {
            "required": True, "kind": "server_occupied_by_other",
            "message": "当前运行实例不属于本操作（无所有权记录），拒绝关闭/触碰；账户锁保留，请人工核对。",
            "detected_at": _now(),
        }
        op["needs_recovery"] = True
        with _LOCK:
            saved = _save_op(op)
        message = "只读恢复检查：当前运行实例无法确认归属于本操作，未触碰、未关闭；不自动启动或重试。"
    elif action == "status_unavailable":
        raise CloudModelError("只读恢复复核时 AUP 状态不可达，无法确认实例状态；未启动/停止任何实例。",
                              code="CLOUD_AUP_UNAVAILABLE", status=503,
                              extra={"operation": _public_operation(op), "simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    else:
        op["status"] = "needs_attention"
        op["attention"] = {
            "required": True, "kind": "cloud_shutdown_unconfirmed",
            "message": "恢复检查尝试安全关闭本操作启动的实例但未确认；账户锁保留，请稍后重试恢复检查。",
            "detected_at": _now(), "shutdown": shutdown,
        }
        if shutdown:
            _enrich_operation_diagnostics(op, shutdown)
        op["needs_recovery"] = True
        with _LOCK:
            saved = _save_op(op)
        message = "恢复检查：安全关闭请求未确认；账户锁保留，未自动重试/二次启动。"
    append_service_audit("operation_recover_check", {
        "operation_id": safe_id, "action": action, "server_running": running,
        "status_before": status, "simulated": _op_simulated(saved),
        "execution_environment": _op_execution_environment(saved)})
    return {"ok": True, "action": action, "message": message, "operation": _public_operation(saved),
            "server": {"running": running, "session_id": str(op.get("aup_job_id") or ""),
                       "stop_alert": bool(server.get("stop_alert"))},
            "read_only": True, "simulated": _op_simulated(saved),
            "execution_environment": _op_execution_environment(saved),
            "offline_substitute": _op_offline_substitute(saved),
            "generated_at": _now()}


def recover_operation(op_id: str) -> dict[str, Any]:
    """只读恢复检查：绝不自动重启/续跑/再次下载；仅在确认需关闭且归属匹配时安全关闭本次实例。"""
    safe_id = _validate_op_id(op_id)
    existing = _read_op(safe_id)
    if existing is None:
        raise CloudModelError(f"找不到云端操作：{op_id}", code="OPERATION_NOT_FOUND", status=404)
    if _is_live_runtime() or _op_execution_environment(existing) != "mock_loopback":
        return _recover_operation_live(safe_id, existing)
    return _recover_operation_mock(safe_id)


def _recover_operation_mock(safe_id: str) -> dict[str, Any]:
    with _LOCK:
        op = _read_op(safe_id)
        if op is None:
            raise CloudModelError(f"找不到云端操作：{safe_id}", code="OPERATION_NOT_FOUND", status=404)
        if safe_id in _RUNNING_OPS:
            return {"ok": True, "operation": _public_operation(op), "action": "still_running",
                    "message": "操作线程仍在执行，无需恢复；不会重复启动服务器。", "simulated": True}
        op = _reconcile_orphan(op)
    status = str(op.get("status") or "")
    status_info = _mock_aup_status_readonly()
    if not status_info.get("connected"):
        err = status_info.get("error") or {}
        raise CloudModelError(
            "只读状态不可达，无法确认云端（模拟）实例状态；未做任何启动/停止/重试：" + str(err.get("message") or ""),
            code="CLOUD_AUP_UNAVAILABLE", status=503, extra={"operation": _public_operation(op), "simulated": True})
    data = status_info.get("data") or {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    running = bool(server.get("running"))
    action = "none"
    message = ""
    if running and server.get("session_id") == safe_id and server.get("lease_id"):
        op["server_session"] = {"session_id": safe_id, "lease_id": server.get("lease_id"),
                                "adopted_from_status": True}
        _save_op(op)
        shutdown = _stop_mock_session(op)
        op["shutdown"] = shutdown
        if shutdown.get("confirmed"):
            action = "safe_stop_confirmed"
            if status in {"needs_attention", "pending", "running"}:
                final_status = str(op.get("primary_status") or ("interrupted" if op.get("primary_status") == "interrupted" else "failed"))
                if op.get("primary_status") == "completed":
                    op["stage"] = "COMPLETED"
                    final_status = "completed"
                elif op.get("primary_status") == "cancelled":
                    op["stage"] = "CANCELLED"
                    final_status = "cancelled"
                elif final_status == "interrupted":
                    op["stage"] = "INTERRUPTED"
                else:
                    final_status = final_status or "failed"
                    op["stage"] = "FAILED" if final_status == "failed" else op.get("stage")
                op["status"] = final_status
                op["attention"] = None
                op["needs_recovery"] = False
                op["finished_at"] = _now()
                if final_status in {"completed", "cancelled"} and op.get("error_code") == "SHUTDOWN_UNCONFIRMED":
                    op["error_code"] = ""
                    op["error_message"] = ""
                    op["primary_ok"] = final_status == "completed"
            elif status == "interrupted":
                # 保留 interrupted 状态但记录安全关闭结果
                op["attention"] = None
                op["needs_recovery"] = False
            with _LOCK:
                _SHUTDOWN_HOLD_OPS.discard(safe_id)
                saved = _save_op(op)
                aup_service.release_account(safe_id)
            message = "只读恢复检查：确认运行中的实例属于本操作并已安全关闭（confirmed=true），账户锁已释放；不会自动重启/续跑。"
        else:
            action = "safe_stop_unconfirmed"
            op["status"] = "needs_attention"
            op["attention"] = {
                "required": True, "kind": "cloud_shutdown_unconfirmed",
                "message": "恢复检查尝试安全关闭本操作实例但未确认；账户锁保留，请稍后重试恢复检查。",
                "detected_at": _now(), "shutdown": shutdown,
            }
            op["needs_recovery"] = True
            with _LOCK:
                saved = _save_op(op)
            message = "恢复检查：安全关闭请求未确认；账户锁保留，未自动重试/二次启动。"
    elif running:
        action = "server_occupied_by_other"
        message = "只读恢复检查：当前运行实例不属于本操作，未触碰、未关闭其他任务实例；不自动启动或重试。"
        saved = op
        if status in {"needs_attention"}:
            op["attention"] = {
                "required": True, "kind": "server_occupied_by_other",
                "message": "当前云端实例属于其他会话，无法确认本操作实例状态；不触碰其他任务实例，请人工核对。",
                "detected_at": _now(),
            }
            op["needs_recovery"] = True
            with _LOCK:
                saved = _save_op(op)
    else:
        action = "confirmed_not_running"
        if status in {"needs_attention", "pending", "running"}:
            final = str(op.get("primary_status") or "interrupted")
            if final == "completed":
                op["stage"] = "COMPLETED"
            elif final == "cancelled":
                op["stage"] = "CANCELLED"
            elif final == "interrupted":
                op["stage"] = "INTERRUPTED"
            else:
                op["stage"] = "FAILED"
            op["status"] = final
            op["attention"] = None
            op["needs_recovery"] = False
            op["shutdown"] = {"confirmed": True, "attempts": 0, "errors": [], "confirmed_at": _now(),
                              "note": "只读恢复检查确认云端服务器未运行；无需关闭，未启动任何实例。"}
            op["finished_at"] = _now()
            if final in {"completed", "cancelled"} and op.get("error_code") == "SHUTDOWN_UNCONFIRMED":
                op["error_code"] = ""
                op["error_message"] = ""
                op["primary_ok"] = final == "completed"
            with _LOCK:
                _SHUTDOWN_HOLD_OPS.discard(safe_id)
                saved = _save_op(op)
                aup_service.release_account(safe_id)
            message = "只读恢复检查：云端服务器当前未运行，无遗留实例；未启动/重启服务器，账户锁已释放。"
        elif status == "interrupted":
            op["attention"] = None
            op["needs_recovery"] = False
            op["shutdown"] = {"confirmed": True, "attempts": 0, "errors": [], "confirmed_at": _now(),
                              "note": "只读恢复检查确认无遗留运行实例；不会自动续传/重试。"}
            with _LOCK:
                saved = _save_op(op)
                aup_service.release_account(safe_id)
            message = "只读恢复检查：无遗留运行实例；保留已下载缓存，不自动续传/重试/重启。"
        else:
            with _LOCK:
                aup_service.release_account(safe_id)
            saved = op
            message = "只读恢复检查：云端服务器未运行，无遗留实例；操作已处于终态，不做任何自动启动/重试。"
    append_service_audit("operation_recover_check", {"operation_id": safe_id, "action": action,
                                                     "server_running": running, "status_before": status})
    return {"ok": True, "action": action, "message": message, "operation": _public_operation(saved),
            "server": {"running": running, "session_id": server.get("session_id") or "",
                       "stop_alert": bool(server.get("stop_alert"))},
            "read_only": True, "simulated": True, "generated_at": _now()}


# ---------------------------------------------------------------------------
# 云端受管缓存安全删除（独立二次确认；不启动 GPU/不扣 GPU 启动费用）
# ---------------------------------------------------------------------------

def _require_mock_aup_ready() -> None:
    ready = readiness()
    if not (ready["mode"] == "mock" and ready["mock_aup_configured"] and ready["token_configured"]):
        if ready["mode"] == "live":
            raise CloudModelError("真实云端删除尚未授权启用（本版本仅 Mock 安全删除验证）。", code="LIVE_NOT_ENABLED", status=503)
        raise CloudModelError("云端受管缓存删除所需的本地 Mock AUP 服务未就绪：请检查服务端 Mock AUP 地址与 AUP_API_TOKEN。",
                              code="CLOUD_AUP_NOT_CONFIGURED", status=503)


def _delete_phrase(record: Mapping[str, Any]) -> str:
    return f"DELETE {record.get('repository_id')}@{str(record.get('resolved_revision') or '')[:12]}"


def _delete_fingerprint(plan: Mapping[str, Any]) -> str:
    material = {
        "v": 1, "kind": "delete_cache", "model_id": plan.get("model_id"),
        "repository_id": plan.get("repository_id"), "resolved_revision": plan.get("resolved_revision"),
        "cache_key": plan.get("cache_key"), "plan_digest": plan.get("plan_digest"),
        "runtime_minutes": plan.get("runtime_minutes"), "max_credits": plan.get("max_credits"),
        "owner_id": aup_service.owner_id(), "mode": aup_service.runtime_mode(),
        "execution_mode": _execution_mode(),
        "execution_environment": str(plan.get("execution_environment") or _execution_environment()),
        "offline_substitute": bool(plan.get("offline_substitute", _is_offline_substitute())),
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _live_delete_options(body: Mapping[str, Any] | None) -> dict[str, int]:
    """live 删除需启动受控实例：默认最短 1 分钟以降低费用；显式参数同样走严格整数范围校验。"""
    raw = dict(body or {})
    return _normalize_paid_options({
        "runtime_minutes": raw.get("runtime_minutes", 1),
        "max_credits": raw.get("max_credits"),
    })


def _live_delete_plan_draft(record: Mapping[str, Any], options: Mapping[str, Any], *,
                            allowed: bool = True, not_present: bool = False,
                            reasons: list[str] | None = None,
                            warnings: list[str] | None = None) -> dict[str, Any]:
    """构造 live 删除计划草稿：目标仅列出该固定 revision 清单内文件；共享 blob/异常以云端实际扫描为准。"""
    repo = str(record.get("repository_id") or "")
    rev = str(record.get("resolved_revision") or "")
    manifest = _cache_manifest(record)
    targets: list[dict[str, Any]] = []
    release_bytes = 0
    for item in manifest.get("required_files") or []:
        if not isinstance(item, Mapping) or item.get("present", True) is False:
            continue
        rel = str(item.get("path") or "")
        if not rel or not cm_live._safe_rel(rel):
            continue
        size = item.get("size") if type(item.get("size")) is int and int(item["size"]) >= 0 else 0
        release_bytes += size
        targets.append({"action": "unlink_snapshot_file",
                        "relative_path": f"snapshots/{rev}/{rel}", "size": size})
    key = cm_cache.cache_key(repo, rev)
    namespace = cm_cache.cache_namespace(repo, rev)
    snapshot_rel = f"{cm_cache.safe_repo_dirname(repo)}/snapshots/{rev}"
    plan_version = "live-cache-delete-v1"
    digest_material = {
        "plan_version": plan_version, "repository_id": repo, "resolved_revision": rev,
        "model_id": str(record.get("model_id") or ""), "cache_key": key,
        "runtime_minutes": int(options.get("runtime_minutes") or 1),
        "max_credits": int(options["max_credits"]),
        "targets": targets, "release_bytes": release_bytes,
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(), "not_present": bool(not_present),
    }
    digest = hashlib.sha256(
        json.dumps(digest_material, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "plan_version": plan_version, "plan_digest": digest,
        "model_id": str(record.get("model_id") or ""),
        "repository_id": repo, "resolved_revision": rev,
        "cache_key": key, "cache_namespace": namespace,
        "release_bytes": release_bytes, "release_gib": round(release_bytes / (1024 ** 3), 4),
        "file_count": len(targets), "shared_file_count": None,
        "targets": targets, "preserved_shared_blobs": [], "snapshot_relative": snapshot_rel,
        "allowed": bool(allowed), "not_present": bool(not_present),
        "requires_confirmation": not bool(not_present),
        "reasons": list(reasons or []), "warnings": list(warnings or []),
        "risk": ("仅删除该模型固定 revision 的云端受管缓存快照中属于该 revision 的文件及无其他引用的共享 blob；"
                 "其他模型、其他 revision、仍被其他快照/引用使用的共享 blob 保留；删除后不可恢复，需重新下载并验证。"),
        "runtime_minutes": int(options.get("runtime_minutes") or 1),
        "max_credits": int(options["max_credits"]),
        "simulated": _service_simulated(), "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(), "live_remote_actual_scan_required": True,
        "cache_basis": "remote_ledger_last_check",
    }


def _live_delete_cost_check(runtime_minutes: int, max_credits: int) -> dict[str, Any]:
    """live 删除启动实例前的严格费用/资源/环境校验（与预检相同的额度、余额、新鲜度与执行环境约束）。"""
    status_info = _aup_status_readonly(runtime_minutes)
    if not status_info.get("connected"):
        err = status_info.get("error") or {}
        raise CloudModelError(
            "无法连接 AUP 只读状态服务，不能可靠判断云端状态/费用：" + str(err.get("message") or "连接失败"),
            code="CLOUD_AUP_UNAVAILABLE", status=503,
            extra={"simulated": _service_simulated(), "execution_environment": _execution_environment()})
    data = status_info.get("data") if isinstance(status_info.get("data"), Mapping) else {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    if server.get("running"):
        raise CloudModelError(
            "云端已有运行中的受控实例（可能属于其他操作/任务）；拒绝再次启动计费服务器执行删除。",
            code="EXISTING_SERVER", status=409,
            extra={"simulated": _service_simulated(), "execution_environment": _execution_environment()})
    data_exec = str(data.get("execution_environment") or "")
    if _is_offline_substitute():
        if data.get("simulated") is not True or data_exec != cm_live.EXECUTION_OFFLINE:
            raise CloudModelError("当前只读状态不是离线替代云端执行环境（不得混入真实/Mock 状态），拒绝继续。",
                                  code="EXECUTION_ENVIRONMENT_MISMATCH", status=409)
    elif _is_live_runtime():
        if data.get("simulated") is not False or data_exec != cm_live.EXECUTION_LIVE:
            raise CloudModelError("当前只读状态不是真实 AUP 云端执行环境（不得混入模拟/离线替代状态），拒绝继续。",
                                  code="EXECUTION_ENVIRONMENT_MISMATCH", status=409)
    profile = _gpu_profile_from_status(data)
    if profile is None:
        raise CloudModelError("无法获取 GPU 配置信息，不能可靠估算费用/资源可用性。",
                              code="GPU_INFO_UNAVAILABLE", status=503)
    prof_exec = str(profile.get("execution_environment") or "")
    if prof_exec and prof_exec != _execution_environment():
        raise CloudModelError("当前 GPU 配置来源执行环境与当前运行模式不一致，拒绝继续。",
                              code="EXECUTION_ENVIRONMENT_MISMATCH", status=409)
    gpu_raw = data.get("gpu") if isinstance(data.get("gpu"), Mapping) else {}
    gpu = {
        "gpu_selection": str(gpu_raw.get("selection") or profile.get("gpu_selection") or ""),
        "name": str(profile.get("gpu_name") or ""),
        "gpu_name": str(profile.get("gpu_name") or ""),
        "count": 1,
        "vram_bytes": profile.get("vram_bytes"),
        "available": bool(gpu_raw.get("available", False)),
        "reason": str(gpu_raw.get("reason") or ""),
    }
    if not gpu["available"]:
        raise CloudModelError(
            "云端 GPU 资源当前不可用：" + (gpu["reason"] or "资源被占用或不可用") + "；删除预检失败，不会启动 GPU。",
            code="RESOURCE_UNAVAILABLE", status=409)
    rates = data.get("rates") if isinstance(data.get("rates"), Mapping) else {}
    rate_raw = rates.get("per_minute")
    rate_value = _finite_number(rate_raw) if rate_raw is not None and not isinstance(rate_raw, bool) else None
    rate_source = str(rates.get("source") or "unknown")
    rate_available = (bool(rates.get("available", True)) and rate_value is not None
                      and 0 < rate_value <= MAX_RATE_PER_MINUTE)
    if not rate_available or rate_value is None or not math.isfinite(rate_value):
        raise CloudModelError("当前无法获取有效费率（不可用、非有限数值、非正数或超出合理范围），拒绝估算与启动。",
                              code="RATE_UNAVAILABLE", status=409)
    bal = data.get("balance") if isinstance(data.get("balance"), Mapping) else {}
    balance_raw = bal.get("value")
    balance = _finite_number(balance_raw) if balance_raw is not None and not isinstance(balance_raw, bool) else None
    balance_valid = bool(balance is not None and 0 <= balance <= MAX_BALANCE_CREDITS)
    if bal.get("valid") is False:
        balance_valid = False
    balance_observed_at = bal.get("observed_at")
    if balance is None and balance_raw is None:
        raise CloudModelError("账户余额未知（未获取），不能确认最坏费用可承担；拒绝启动 GPU。",
                              code="BALANCE_UNKNOWN", status=409)
    if not balance_valid or balance is None:
        raise CloudModelError("账户余额数值无效（非有限、负数或超出合理范围），不能确认最坏费用可承担；拒绝启动 GPU。",
                              code="BALANCE_INVALID", status=409)
    freshness_error = _balance_freshness_error(balance_observed_at)
    if freshness_error:
        code = "BALANCE_STALE" if ("过期" in freshness_error or "未来" in freshness_error) else "BALANCE_UNKNOWN"
        raise CloudModelError(freshness_error + " 拒绝启动 GPU，请刷新云端状态后重试预检。", code=code, status=409)
    estimated = round(rate_value * runtime_minutes, 6)
    if not math.isfinite(estimated) or estimated < 0 or estimated > MAX_ESTIMATED_CREDITS:
        raise CloudModelError("预计积分费用计算结果异常（非有限或超出合理范围），拒绝启动 GPU。",
                              code="INVALID_COST_ESTIMATE", status=409)
    if estimated > max_credits + 1e-9:
        raise CloudModelError(
            f"预计最高积分 {estimated:g} 超过单任务预算上限 {max_credits:g}（{rate_value:g} 积分/分钟 × "
            f"{runtime_minutes} 分钟，费率来源 {rate_source}）；预检拒绝，不会启动 GPU。",
            code="BUDGET_EXCEEDED", status=409,
            extra={"estimated_max_credits": estimated, "max_credits": max_credits,
                   "simulated": _service_simulated(), "execution_environment": _execution_environment()})
    if balance + 1e-9 < estimated:
        bal_word = "（离线替代云端只读）" if _is_offline_substitute() else "（AUP 实时只读）"
        raise CloudModelError(
            f"账户余额{bal_word}{balance:g} 积分不足以覆盖预计最高费用 {estimated:g} 积分；预检拒绝，不会启动 GPU。",
            code="INSUFFICIENT_QUOTA", status=402,
            extra={"balance": balance, "estimated_max_credits": estimated,
                   "simulated": _service_simulated(), "execution_environment": _execution_environment()})
    return {
        "rate_per_minute": rate_value, "rate_source": rate_source, "balance": balance,
        "balance_observed_at": balance_observed_at, "estimated_max_credits": estimated,
        "gpu": gpu, "environment": dict(data.get("environment") or {}),
    }


def _deletion_plan(model_id: str, *, exclude_job_id: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    record = _load_record(model_id)
    registry_records = _store().list_models()
    refs = _active_refs_for_guard(exclude_job_id=exclude_job_id)
    plan = cm_deletion.plan_cache_deletion(
        cache_root(), record["repository_id"], record["resolved_revision"], _cache_manifest(record),
        registry_records=registry_records, active_refs=refs,
        protected_paths=[str(p) for p in _protected_paths()], model_id=str(record["model_id"]))
    return record, plan


def _public_delete_plan(plan: Mapping[str, Any], record: Mapping[str, Any] | None = None) -> dict[str, Any]:
    targets = [{"action": t.get("action"), "relative_path": t.get("relative_path"), "size": t.get("size")}
               for t in (plan.get("targets") or []) if isinstance(t, Mapping)]
    live = _is_live_runtime()
    return {
        "allowed": bool(plan.get("allowed")), "not_present": bool(plan.get("not_present")),
        "requires_confirmation": bool(plan.get("requires_confirmation", True)),
        "plan_version": plan.get("plan_version"), "plan_digest": plan.get("plan_digest"),
        "model_id": plan.get("model_id"), "repository_id": plan.get("repository_id"),
        "resolved_revision": plan.get("resolved_revision"), "cache_key": plan.get("cache_key"),
        "cache_namespace": plan.get("cache_namespace"),
        "display_name": record.get("display_name") if record else None,
        "selected_dtype": record.get("selected_dtype") if record else None,
        "release_bytes": plan.get("release_bytes"), "release_gib": plan.get("release_gib"),
        "release_display": cm_compat.human_size(plan.get("release_bytes") or 0),
        "file_count": plan.get("file_count"), "shared_file_count": plan.get("shared_file_count"),
        "targets": targets, "target_count": len(targets),
        "preserved_shared_blobs": list(plan.get("preserved_shared_blobs") or []),
        "snapshot_relative": plan.get("snapshot_relative"),
        "reasons": list(plan.get("reasons") or []), "warnings": list(plan.get("warnings") or []),
        "risk": plan.get("risk") or "",
        "simulated": bool(plan.get("simulated", _service_simulated())),
        "execution_environment": str(plan.get("execution_environment") or _execution_environment()),
        "offline_substitute": bool(plan.get("offline_substitute", _is_offline_substitute())),
        "cache_basis": str(plan.get("cache_basis") or ("remote_ledger_last_check" if live else "local_actual_check")),
        "live_remote_actual_scan_required": bool(plan.get("live_remote_actual_scan_required", False)),
        "gpu": dict(plan.get("gpu") or {}) if isinstance(plan.get("gpu"), Mapping) else {},
        "rate_per_minute": plan.get("rate_per_minute"),
        "estimated_max_credits": plan.get("estimated_max_credits"),
        "balance": plan.get("balance"),
        "runtime_minutes": plan.get("runtime_minutes"),
        "max_credits": plan.get("max_credits"),
    }


def _preflight_delete_cache_live(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    _require_paid_ready()
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("当前有云端操作/任务正在执行，禁止删除受管缓存（活动引用保护）：" + guard,
                              code="MODEL_IN_USE", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    record = _load_record(model_id)
    ref_reason = _active_reference_reason_for_model(record)
    if ref_reason:
        raise CloudModelError("模型仍被活动任务/操作引用，禁止删除受管缓存：" + ref_reason,
                              code="MODEL_IN_USE", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    options = _live_delete_options(body)
    inspection = _inspect_record_cache(record)
    cache_state = str(inspection.get("status") or "UNKNOWN")
    if cache_state == "NOT_DOWNLOADED":
        plan = _live_delete_plan_draft(
            record, options, allowed=True, not_present=True,
            reasons=["按最近一次云端受控实例实际检查记录，该固定 revision 受管缓存不存在。"],
            warnings=["NOT_DOWNLOADED 依据最近一次云端实际检查的持久化记录；如怀疑外部变化可重新执行检查。"])
        return {"ok": True, "not_present": True, "operation": "delete_cache", "needs_confirm": False,
                "confirmation_required": False, "confirmation_phrase": "", "confirm_token": "",
                "message": "按最近一次云端受控实例实际检查记录，该模型固定 revision 的受管缓存快照不存在，无需删除/启动实例。",
                "plan": _public_delete_plan(plan, record), "cache_basis": "remote_ledger_last_check",
                "cache_state": cache_state, "simulated": _service_simulated(),
                "execution_environment": _execution_environment(),
                "offline_substitute": _is_offline_substitute()}
    cost = _live_delete_cost_check(options["runtime_minutes"], options["max_credits"])
    warnings = ["实际共享引用/未登记文件/并发变化以云端受控实例内 Worker 的实时扫描为准；"
                "扫描不完整或异常将拒绝删除；仍被其他 revision/引用使用的共享 blob 保留。"]
    if cache_state == "UNKNOWN":
        warnings.append("最近一次云端缓存检查状态为 UNKNOWN：将在受控实例内实际扫描确认是否存在/可安全删除。")
    plan = _live_delete_plan_draft(record, options, allowed=True, not_present=False, warnings=warnings)
    plan.update({
        "rate_per_minute": cost["rate_per_minute"], "rate_source": cost["rate_source"],
        "balance": cost["balance"], "balance_observed_at": cost["balance_observed_at"],
        "estimated_max_credits": cost["estimated_max_credits"], "gpu": cost["gpu"],
    })
    public_plan = _public_delete_plan(plan, record)
    fp = _delete_fingerprint(plan)
    confirm = aup_service.issue_confirm_token(
        fp, estimated_cost=plan["estimated_max_credits"], max_credits=options["max_credits"],
        runtime_minutes=options["runtime_minutes"],
        warnings=["安全删除云端受管缓存需启动 1 次受控实例执行实际扫描/删除；不可恢复；需重新下载并验证；"
                  "实际费用以 AUP 结算为准。"])
    phrase = _delete_phrase(record)
    if _is_offline_substitute():
        note = ("离线替代云端安全删除：预检费用为离线替代只读估算（非真实扣费）；确认后将启动 1 次离线替代受控实例，"
                "通过生产 live 调用链在受控替代环境内实际扫描共享引用并删除，随后自动关闭；"
                "实际结果标注 offline_substitute_cloud，不代表真实云端验证。")
    else:
        note = ("真实 AUP 云端安全删除：确认后将启动 1 次受控云端 GPU 实例执行实际扫描/删除并自动关闭；"
                "预估费用以 AUP 实际结算为准，可能产生 GPU 启动/运行积分消耗；"
                "需二次确认（确认短语 + 一次性令牌）。")
    return {
        "ok": True, "not_present": False, "operation": "delete_cache", "needs_confirm": True,
        "requires_double_confirm": True, "confirmation_required": True,
        "confirmation_phrase": phrase,
        "confirm_token": confirm["confirm_token"], "confirm_expires_at": confirm["confirm_expires_at"],
        "confirm_ttl_seconds": confirm["confirm_ttl_seconds"], "fingerprint": fp,
        "plan": public_plan,
        "gpu_start_required": True,
        "estimated_max_credits": plan["estimated_max_credits"],
        "max_credits": options["max_credits"], "runtime_minutes": options["runtime_minutes"],
        "rate_per_minute": plan["rate_per_minute"], "rate_source": plan["rate_source"],
        "balance": plan["balance"], "balance_observed_at": plan["balance_observed_at"],
        "cache_basis": "remote_ledger_last_check", "cache_state": cache_state,
        "execution_environment": _execution_environment(),
        "offline_substitute": _is_offline_substitute(), "simulated": _service_simulated(),
        "message": note, "generated_at": _now(),
    }


def _execute_delete_cache_live(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(body or {})
    _require_paid_ready()
    record = _load_record(model_id)
    options = _live_delete_options(payload)
    inspection = _inspect_record_cache(record)
    cache_state = str(inspection.get("status") or "UNKNOWN")
    if cache_state == "NOT_DOWNLOADED":
        plan = _live_delete_plan_draft(
            record, options, allowed=True, not_present=True,
            reasons=["按最近一次云端受控实例实际检查记录，该固定 revision 受管缓存不存在。"])
        return {"ok": True, "not_present": True,
                "message": "按最近一次云端实际检查记录受管缓存快照不存在，无需启动实例/删除；未产生费用。",
                "cache_state": cache_state, "plan": _public_delete_plan(plan, record),
                "simulated": _service_simulated(), "execution_environment": _execution_environment(),
                "offline_substitute": _is_offline_substitute()}
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("当前有云端操作/任务正在执行，禁止删除受管缓存（活动引用保护）：" + guard,
                              code="MODEL_IN_USE", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    ref_reason = _active_reference_reason_for_model(record)
    if ref_reason:
        raise CloudModelError("模型仍被活动任务/操作引用，禁止删除受管缓存：" + ref_reason,
                              code="MODEL_IN_USE", status=409,
                              extra={"simulated": _service_simulated(),
                                     "execution_environment": _execution_environment()})
    if payload.get("confirm") is not True or payload.get("acknowledged") is not True:
        raise CloudModelError("删除云端受管缓存需要明确二次确认（confirm=true 且 acknowledged=true）。",
                              code="DELETE_CONFIRM_REQUIRED", status=400)
    phrase = _delete_phrase(record)
    if str(payload.get("confirm_text") or "").strip() != phrase:
        raise CloudModelError(f"删除确认短语不匹配：请输入 “{phrase}” 以确认删除该固定 revision 的受管缓存。",
                              code="CONFIRM_PHRASE_MISMATCH", status=400)
    token = str(payload.get("confirm_token") or "").strip()
    if not token:
        raise CloudModelError("缺少删除预检签发的一次性确认令牌；请先执行删除安全预检。",
                              code="CONFIRM_TOKEN_REQUIRED", status=400)
    # 执行前重新校验云端费用/资源/余额/执行环境（预检后状态变化则拒绝）
    cost = _live_delete_cost_check(options["runtime_minutes"], options["max_credits"])
    plan = _live_delete_plan_draft(record, options, allowed=True, not_present=False)
    plan.update({
        "rate_per_minute": cost["rate_per_minute"], "rate_source": cost["rate_source"],
        "balance": cost["balance"], "balance_observed_at": cost["balance_observed_at"],
        "estimated_max_credits": cost["estimated_max_credits"], "gpu": cost["gpu"],
    })
    fp = _delete_fingerprint(plan)
    op_id = f"op-del-{uuid.uuid4().hex[:12]}"
    locked, holder = aup_service.try_acquire_account(
        op_id, model_id=str(record["model_id"]), model_name=str(record["repository_id"]),
        model_revision=str(record["resolved_revision"]))
    if not locked:
        raise CloudModelError(
            f"同一 AUP 账户已有云端任务/操作占用（{str((holder or {}).get('job_id') or '')}），禁止并发删除。",
            code="ACCOUNT_BUSY", status=409,
            extra={"simulated": _service_simulated(), "execution_environment": _execution_environment()})
    with _LOCK:
        _RUNNING_OPS.add(op_id)
    finalize_release = True
    try:
        _require_safe_launch("cache_account_acquired")
        ok, message = aup_service.verify_confirm_token(token, fp)
        if not ok:
            raise CloudModelError(message, code="CONFIRM_TOKEN_INVALID", status=409,
                                  extra={"simulated": _service_simulated(),
                                         "execution_environment": _execution_environment()})
        now = _now()
        op: dict[str, Any] = {
            "operation_id": op_id, "kind": "delete", "status": "running", "stage": "STARTING_SERVER",
            "model_id": record["model_id"], "display_name": record.get("display_name"),
            "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
            "dtype": record.get("selected_dtype"), "plan_digest": plan.get("plan_digest"),
            "runtime_minutes": options["runtime_minutes"], "max_credits": options["max_credits"],
            "estimated_max_credits": plan.get("estimated_max_credits"),
            "rate_per_minute": plan.get("rate_per_minute"), "rate_source": plan.get("rate_source"),
            "balance_at_preflight": plan.get("balance"), "gpu": dict(plan.get("gpu") or {}),
            "owner_id": aup_service.owner_id(), "manifest_digest": record.get("required_files_digest"),
            "created_at": now, "updated_at": now, "started_at": now, "finished_at": None,
            "cancel_requested": False, "cancel_requested_at": None, "aup_job_id": "",
            "elapsed_seconds": 0.0, "available_runtime_seconds": int(options["runtime_minutes"]) * 60,
            "simulated": _service_simulated(), "mode": aup_service.runtime_mode(),
            "execution_mode": _execution_mode(), "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(),
        }
        _save_op(op)
        append_service_audit("delete_cache_started", {
            "operation_id": op_id, "model_id": record["model_id"],
            "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
            "plan_digest": plan.get("plan_digest"), "release_bytes": plan.get("release_bytes"),
            "file_count": plan.get("file_count"), "runtime_minutes": options["runtime_minutes"],
            "max_credits": options["max_credits"], "estimated_max_credits": plan.get("estimated_max_credits"),
            "execution_environment": _execution_environment(),
            "offline_substitute": _is_offline_substitute(), "simulated": _service_simulated()})
        start = _start_cloud_session(op)
        if not start.get("ok"):
            op["server_session"] = None
            if start.get("unconfirmed"):
                owned_job = str(start.get("owned_job_id") or "")
                if owned_job:
                    op["aup_job_id"] = owned_job
                op["status"] = "needs_attention"
                op["stage"] = "NEEDS_ATTENTION"
                op["needs_recovery"] = True
                op["error_code"] = str(start.get("code") or "START_UNCONFIRMED")
                op["error_message"] = str(start.get("message") or "受控实例启动结果不确定，未执行删除。")
                op["attention"] = {
                    "required": True, "kind": "start_unconfirmed",
                    "message": op["error_message"] + " 未自动重试/二次启动；保留账户锁待恢复检查后仅安全关闭本操作拥有的实例。",
                    "detected_at": _now(),
                }
                op["shutdown"] = {"confirmed": False, "attempts": 0, "errors": [],
                                  "note": "启动结果未确认/所有权未确认；保留账户锁待恢复检查。"}
                op["result"] = {"deleted_count": 0, "freed_bytes": 0, "completed": False,
                                "verified_absent": False, "cache_state_after": cache_state,
                                "simulated": _service_simulated(),
                                "execution_environment": _execution_environment(),
                                "offline_substitute": _is_offline_substitute()}
                op["finished_at"] = _now()
                saved = _save_op(op)
                with _LOCK:
                    _SHUTDOWN_HOLD_OPS.add(op_id)
                finalize_release = False
                append_service_audit("delete_cache_failed", {
                    "operation_id": op_id, "model_id": record["model_id"],
                    "code": op["error_code"], "stage": "start_unconfirmed",
                    "owned_job_recorded": bool(owned_job)})
                raise CloudModelError(
                    "受控云端实例启动结果不确定/所有权未确认，未执行删除；已保留账户锁待恢复检查，不重复启动。",
                    code=str(start.get("code") or "START_UNCONFIRMED"), status=503,
                    extra={"operation": _public_operation(saved),
                           "plan": _public_delete_plan(plan, record), "shutdown": op["shutdown"],
                           "simulated": _service_simulated(),
                           "execution_environment": _execution_environment(),
                           "offline_substitute": _is_offline_substitute()})
            error_code = str(start.get("code") or "DELETE_START_FAILED")
            error_message = "启动受控云端实例失败，未执行删除：" + str(start.get("message") or "")
            op["status"] = "failed"
            op["stage"] = "FAILED"
            op["error_code"] = error_code
            op["error_message"] = error_message
            op["shutdown"] = {
                "confirmed": True, "attempts": 0, "errors": [],
                "note": ("启动结果不确定，只读确认实例未创建；未执行删除、不自动重发。"
                         if start.get("instance_absent") else
                         "启动失败且已确认本次实例已关闭/未创建；未执行删除。"),
                "confirmed_at": start.get("observed_at") or _now(),
            }
            op["result"] = {"deleted_count": 0, "freed_bytes": 0, "completed": False,
                            "verified_absent": False, "cache_state_after": cache_state,
                            "simulated": _service_simulated(),
                            "execution_environment": _execution_environment(),
                            "offline_substitute": _is_offline_substitute()}
            op["finished_at"] = _now()
            saved = _save_op(op)
            append_service_audit("delete_cache_failed", {
                "operation_id": op_id, "model_id": record["model_id"], "code": error_code,
                "stage": "start_failed"})
            raise _deletion_failure(error_code, error_message + f"（实际缓存状态 {cache_state}；未执行任何删除）",
                                    saved, record, plan,
                                    status=503 if start.get("cleanup_confirmed") else 409,
                                    execution=op["result"],
                                    audit={"completed": False, "errors": [error_message],
                                           "cache_state_after": cache_state})
        session_doc = dict(start["session"])
        op["server_session"] = session_doc
        job_id = str(start.get("job_id") or session_doc.get("job_id") or "")
        if job_id:
            op["aup_job_id"] = job_id
        # v3.4.2：删除进度可用时间同样只以任务账本截止时间为准，不重新分配整段运行时间。
        op["deadline_source"] = "aup_job_ledger"
        soft_raw = session_doc.get("soft_deadline_epoch")
        server_raw = session_doc.get("server_deadline_epoch")
        if isinstance(soft_raw, (int, float)) and not isinstance(soft_raw, bool) and math.isfinite(float(soft_raw)):
            op["soft_deadline_epoch"] = float(soft_raw)
            op["available_runtime_seconds"] = max(0, int(round(float(soft_raw) - time.time())))
        if isinstance(server_raw, (int, float)) and not isinstance(server_raw, bool) and math.isfinite(float(server_raw)):
            op["server_deadline_epoch"] = float(server_raw)
        if session_doc.get("deadline_error"):
            op["deadline_error"] = str(session_doc.get("deadline_error"))
            op["available_runtime_seconds"] = 0
        op["stage"] = "DELETING"
        op["shutdown"] = None
        _save_op(op)
        started_mono = time.monotonic()
        last_save = [0.0]

        def on_progress(event: Mapping[str, Any]) -> None:
            try:
                elapsed = round(max(0.0, time.monotonic() - started_mono), 3)
                op["elapsed_seconds"] = elapsed
                op["available_runtime_seconds"] = _live_available_seconds(
                    op, float(options["runtime_minutes"] * 60) - elapsed)
                now_mono = time.monotonic()
                if now_mono - last_save[0] >= 0.2:
                    last_save[0] = now_mono
                    _save_op(op)
            except Exception:  # noqa: BLE001
                pass

        def cancel_check() -> bool:
            return bool(op.get("cancel_requested")) or _events_set(op_id)

        outcome = cm_live.run_remote_operation(op, record, mode="delete",
                                               progress_cb=on_progress, cancel_check=cancel_check)
        outcome_diag = outcome.get("diagnostics") if isinstance(outcome.get("diagnostics"), Mapping) else {}
        if outcome_diag:
            op["diagnostics"] = dict(outcome_diag)
        deadline_meta = {key: outcome.get(key) for key in (
            "deadline_source", "server_deadline_epoch", "soft_deadline_epoch",
            "remaining_seconds_at_dispatch", "worker_time_budget_seconds", "deadline_error_code")}
        for key, value in deadline_meta.items():
            if value is not None:
                op[key] = value
        result_doc = outcome.get("result") if isinstance(outcome.get("result"), Mapping) else {}
        inspection_after = (result_doc.get("cache_inspection")
                            if isinstance(result_doc.get("cache_inspection"), Mapping) else None)
        cache_state_after = cache_state
        if inspection_after is not None:
            cache_state_after = str(inspection_after.get("status") or "UNKNOWN")
            try:
                _persist_cache_inspection(str(record["model_id"]), inspection_after)
            except Exception as exc:  # noqa: BLE001
                op["persist_warning"] = _safe_text(exc, 200)
        # 无论主操作结果如何：按所有权安全关闭本次启动的实例
        op["stage"] = "STOPPING_SERVER"
        op["status"] = "running"
        _save_op(op)
        shutdown = _stop_cloud_session(op)
        op["shutdown"] = shutdown
        _enrich_operation_diagnostics(op, shutdown)
        shutdown_confirmed = bool(shutdown.get("confirmed"))
        if not shutdown_confirmed:
            with _LOCK:
                _SHUTDOWN_HOLD_OPS.add(op_id)
            finalize_release = False
        offline = bool(outcome.get("offline_substitute", _is_offline_substitute()))
        exec_env = str(outcome.get("execution_environment") or _execution_environment())
        mode_sim = bool(outcome.get("simulated", offline))
        deletion_ok = bool(
            not outcome.get("cancelled") and not outcome.get("timeout")
            and outcome.get("ok") is True and result_doc.get("ok") is True
            and result_doc.get("completed") is True
            and result_doc.get("verified_absent") is True
            and inspection_after is not None and cache_state_after != "CACHED")
        execution_view = {
            "ok": outcome.get("ok") is True,
            "cancelled": bool(outcome.get("cancelled")),
            "timeout": bool(outcome.get("timeout")),
            "error_code": str(outcome.get("error_code") or ""),
            "kernel_cleaned": bool(outcome.get("kernel_cleaned")),
            "warnings": list(outcome.get("warnings") or [])[:10],
            "elapsed_seconds": outcome.get("elapsed_seconds"),
            "offline_substitute": offline, "execution_environment": exec_env, "simulated": mode_sim,
            "diagnostics": dict(outcome_diag),
            **deadline_meta,
        }
        actual_preserved = list(result_doc.get("preserved_shared_blobs") or [])
        plan_for_audit = {**plan, "preserved_shared_blobs": actual_preserved}
        if deletion_ok:
            def compute_after(rec: dict[str, Any]) -> dict[str, Any]:
                updates: dict[str, Any] = {}
                if rec.get("verification_state") in {"VERIFIED", "VERIFYING", "STALE"}:
                    working = dict(rec)
                    cm_registry.invalidate_verification(working, "云端受管缓存已安全删除；旧验证失效，需重新下载并验证。")
                    updates.update({
                        "verification_state": working.get("verification_state"),
                        "verification_binding": "", "verification_level": "", "task_ready": False,
                        "verification_stale_reason": working.get("verification_stale_reason") or "受管缓存已删除。",
                        "last_error": working.get("last_error") or "",
                    })
                else:
                    updates["task_ready"] = False
                return updates
            registry_persist_warning = ""
            try:
                _update_record_safe(model_id, compute_after)
            except Exception:  # noqa: BLE001
                registry_persist_warning = "云端缓存已删除，但注册表状态更新失败；请刷新缓存检查并重新验证。"
                op["persist_warning"] = registry_persist_warning
            try:
                updated_record = _load_record(model_id)
            except Exception:  # noqa: BLE001
                if not registry_persist_warning:
                    registry_persist_warning = "云端缓存已删除，但注册表状态暂时无法读取；请稍后刷新并重新验证。"
                    op["persist_warning"] = registry_persist_warning
                updated_record = dict(record)
                updated_record["cache_state"] = cache_state_after
                if updated_record.get("verification_state") in {"VERIFIED", "VERIFYING"}:
                    updated_record["verification_state"] = "STALE"
                updated_record["task_ready"] = False
            op["result"] = {
                "completed": True, "interrupted": False,
                "not_present": bool(result_doc.get("not_present")),
                "deleted_count": int(result_doc.get("deleted_count") or 0),
                "freed_bytes": int(result_doc.get("freed_bytes") or 0),
                "deleted_targets": list(result_doc.get("deleted_targets") or [])[:200],
                "preserved_shared_blobs": actual_preserved,
                "remaining_files": list(result_doc.get("remaining_files") or [])[:50],
                "verified_absent": True, "cache_state_after": cache_state_after,
                "registry_persist_warning": registry_persist_warning,
                "execution": execution_view, "simulated": mode_sim,
                "execution_environment": exec_env, "offline_substitute": offline,
                "diagnostics": dict(outcome_diag),
            }
            op["cache_state_after"] = cache_state_after
            op["elapsed_seconds"] = outcome.get("elapsed_seconds") or op.get("elapsed_seconds")
            op["finished_at"] = _now()
            entry = cm_deletion.deletion_audit_entry(plan_for_audit, {
                "completed": True, "interrupted": False,
                "deleted_count": result_doc.get("deleted_count"),
                "deleted_targets": result_doc.get("deleted_targets"),
                "freed_bytes": result_doc.get("freed_bytes"), "errors": []},
                actor=aup_service.owner_id(), cache_state_after=cache_state_after)
            entry["operation_id"] = op_id
            entry["execution_environment"] = exec_env
            entry["offline_substitute"] = offline
            entry["simulated"] = mode_sim
            try:
                cm_deletion.append_deletion_audit(_audit_path(), _audit_clean(entry) or {})
            except Exception:  # noqa: BLE001
                pass
            try:
                _store().append_audit("delete_cloud_cache", model_id, {
                    "operation_id": op_id, "plan_digest": plan.get("plan_digest"),
                    "release_bytes": plan.get("release_bytes"),
                    "freed_bytes": result_doc.get("freed_bytes"),
                    "deleted_count": result_doc.get("deleted_count"),
                    "cache_state_after": cache_state_after,
                    "preserved_shared_blobs": len(actual_preserved),
                    "simulated": mode_sim, "execution_environment": exec_env,
                    "offline_substitute": offline}, actor=aup_service.owner_id())
            except Exception:  # noqa: BLE001
                pass
            append_service_audit("delete_cache_completed", {
                "operation_id": op_id, "model_id": record["model_id"],
                "plan_digest": plan.get("plan_digest"), "cache_state_after": cache_state_after,
                "deleted_count": result_doc.get("deleted_count"),
                "freed_bytes": result_doc.get("freed_bytes"),
                "preserved_shared_blob_count": len(actual_preserved),
                "execution_environment": exec_env, "offline_substitute": offline,
                "simulated": mode_sim})
            if not shutdown_confirmed:
                op["status"] = "needs_attention"
                op["stage"] = "NEEDS_ATTENTION"
                op["needs_recovery"] = True
                op["error_code"] = "SHUTDOWN_UNCONFIRMED"
                op["error_message"] = ("受管缓存已实际删除，但本次启动的受控实例自动关闭未确认，可能仍在运行并计费；"
                                       "账户锁保留，请执行恢复检查（仅安全关闭本操作实例）。")
                op["attention"] = {
                    "required": True, "kind": "cloud_shutdown_unconfirmed",
                    "message": op["error_message"], "detected_at": _now(), "shutdown": shutdown,
                }
                saved = _save_op(op)
                raise CloudModelError(
                    op["error_message"], code="SHUTDOWN_UNCONFIRMED", status=503,
                    extra={"operation": _public_operation(saved),
                           "plan": _public_delete_plan(plan, record),
                           "deletion_result": dict(op["result"]), "shutdown": shutdown,
                           "cache_state_after": cache_state_after, "audit": entry,
                           "simulated": mode_sim, "execution_environment": exec_env,
                           "offline_substitute": offline})
            op["status"] = "completed"
            op["stage"] = "COMPLETED"
            op["attention"] = None
            op["needs_recovery"] = False
            saved = _save_op(op)
            prefix = ("已通过离线替代受控云端实例安全删除该模型固定 revision 的受管缓存（生产 live 调用链离线验证；"
                      "不代表真实云端验证）" if offline else
                      "已在真实受控 AUP 云端实例安全删除该模型固定 revision 的受管缓存")
            return {
                "ok": True, "completed": True, "operation_id": op_id,
                "operation": _public_operation(saved),
                "deleted_count": result_doc.get("deleted_count"),
                "freed_bytes": result_doc.get("freed_bytes"),
                "freed_display": cm_compat.human_size(result_doc.get("freed_bytes") or 0),
                "preserved_shared_blobs": actual_preserved,
                "verified_absent": True, "not_present": bool(result_doc.get("not_present")),
                "cache_state": cache_state_after,
                "cache_label": cm_cache.CACHE_STATE_LABELS.get(cache_state_after, cache_state_after),
                "verification_state": updated_record.get("verification_state"),
                "model": _public_model(updated_record,
                                       inspection=_inspect_record_cache(updated_record)),
                "shutdown": shutdown, "execution": execution_view,
                "message": prefix + "；其他模型/共享 blob 保留；删除后经实际云端缓存检查确认。",
                "simulated": mode_sim, "execution_environment": exec_env,
                "offline_substitute": offline,
            }
        # 失败 / 取消 / 超时 / 未确认：不标记已删除，记录实际缓存检查结果
        if outcome.get("cancelled"):
            error_code = "CANCELLED"
            error_message = "删除已取消/中断；已保留未删除文件并按实际云端缓存检查结果更新状态，未标记已删除。"
            interrupted = True
        elif outcome.get("timeout"):
            error_code = "RUNTIME_LIMIT_REACHED"
            error_message = (f"达到本次运行时上限（{options['runtime_minutes']} 分钟）：已中断删除并自动关闭受控实例；"
                             "未标记已删除，请重新检查后在预算内重试。")
            interrupted = True
        else:
            error_code = str(outcome.get("error_code") or result_doc.get("error_code") or "DELETE_FAILED")
            error_message = str(result_doc.get("error_message") or result_doc.get("error") or outcome.get("error_message")
                                or "云端受管缓存删除失败。")
            interrupted = bool(result_doc.get("interrupted")) or error_code == "DELETE_INTERRUPTED"
            if inspection_after is None:
                error_code = error_code if error_code != "DELETE_FAILED" else "DELETE_NOT_CONFIRMED"
                error_message = error_message or "远端删除未返回实际缓存检查结果，未标记已删除。"
            elif outcome.get("ok") is True and cache_state_after == "CACHED":
                error_code = "DELETE_NOT_CONFIRMED"
                error_message = "删除响应完成但实际云端缓存检查仍为 CACHED；未标记已删除，请重新检查。"
        try:
            if cache_state_after != "CACHED":
                def compute_failed(rec: dict[str, Any]) -> dict[str, Any]:
                    if rec.get("verification_state") == "VERIFIED":
                        working = dict(rec)
                        cm_registry.invalidate_verification(
                            working, f"删除未完成/残留，实际云端缓存状态 {cache_state_after}，旧验证失效。")
                        return {"verification_state": working.get("verification_state"),
                                "verification_binding": "", "verification_level": "", "task_ready": False,
                                "verification_stale_reason": working.get("verification_stale_reason") or "缓存删除未完成。",
                                "last_error": working.get("last_error") or ""}
                    return {}
                _update_record_safe(model_id, compute_failed)
        except Exception:  # noqa: BLE001
            pass
        result_payload = {
            "completed": False,
            "interrupted": interrupted,
            "deleted_count": int(result_doc.get("deleted_count") or 0),
            "freed_bytes": int(result_doc.get("freed_bytes") or 0),
            "deleted_targets": list(result_doc.get("deleted_targets") or [])[:200],
            "preserved_shared_blobs": actual_preserved,
            "remaining_files": list(result_doc.get("remaining_files") or [])[:50],
            "verified_absent": bool(result_doc.get("verified_absent")),
            "cache_state_after": cache_state_after,
            "error_code": error_code, "error": error_message,
            "execution": execution_view, "simulated": mode_sim,
            "execution_environment": exec_env, "offline_substitute": offline,
            "diagnostics": dict(outcome_diag),
        }
        entry = cm_deletion.deletion_audit_entry(plan_for_audit, {
            "completed": False, "interrupted": interrupted,
            "deleted_count": result_doc.get("deleted_count"),
            "deleted_targets": result_doc.get("deleted_targets"),
            "freed_bytes": result_doc.get("freed_bytes"), "errors": [error_message]},
            actor=aup_service.owner_id(), cache_state_after=cache_state_after)
        entry["operation_id"] = op_id
        entry["execution_environment"] = exec_env
        entry["offline_substitute"] = offline
        entry["simulated"] = mode_sim
        try:
            cm_deletion.append_deletion_audit(_audit_path(), _audit_clean(entry) or {})
        except Exception:  # noqa: BLE001
            pass
        try:
            _store().append_audit("delete_cloud_cache", model_id, {
                "operation_id": op_id, "plan_digest": plan.get("plan_digest"),
                "freed_bytes": result_doc.get("freed_bytes"),
                "deleted_count": result_doc.get("deleted_count"),
                "cache_state_after": cache_state_after, "simulated": mode_sim,
                "execution_environment": exec_env, "offline_substitute": offline,
                "completed": False}, actor=aup_service.owner_id())
        except Exception:  # noqa: BLE001
            pass
        append_service_audit("delete_cache_failed", {
            "operation_id": op_id, "model_id": record["model_id"], "code": error_code,
            "interrupted": interrupted, "cache_state_after": cache_state_after,
            "execution_environment": exec_env, "offline_substitute": offline, "simulated": mode_sim})
        op["result"] = result_payload
        op["cache_state_after"] = cache_state_after
        op["elapsed_seconds"] = outcome.get("elapsed_seconds") or op.get("elapsed_seconds")
        op["finished_at"] = _now()
        if not shutdown_confirmed:
            op["status"] = "needs_attention"
            op["stage"] = "NEEDS_ATTENTION"
            op["needs_recovery"] = True
            op["error_code"] = "SHUTDOWN_UNCONFIRMED"
            op["error_message"] = (f"受管缓存删除未完成（{error_code}）；且本次启动的受控实例自动关闭未确认，"
                                   "可能仍在运行并计费；账户锁保留，请执行恢复检查。")
            op["attention"] = {
                "required": True, "kind": "cloud_shutdown_unconfirmed",
                "message": op["error_message"], "detected_at": _now(), "shutdown": shutdown,
            }
            saved = _save_op(op)
            raise CloudModelError(
                op["error_message"] + f"（实际云端缓存状态 {cache_state_after}；未标记已删除）",
                code="SHUTDOWN_UNCONFIRMED", status=503,
                extra={"operation": _public_operation(saved),
                       "plan": _public_delete_plan(plan, record),
                       "deletion_result": result_payload, "shutdown": shutdown,
                       "cache_state_after": cache_state_after, "audit": entry,
                       "simulated": mode_sim, "execution_environment": exec_env,
                       "offline_substitute": offline})
        op["status"] = "interrupted" if interrupted else "failed"
        op["stage"] = "INTERRUPTED" if interrupted else "FAILED"
        op["error_code"] = error_code
        op["error_message"] = error_message
        saved = _save_op(op)
        raise _deletion_failure(
            error_code, error_message + f"（实际云端缓存状态 {cache_state_after}；未标记已删除，"
                                       "需重新检查后重新预检）",
            saved, _load_record(model_id), plan, status=409,
            execution=result_payload, audit=entry)
    finally:
        with _LOCK:
            _RUNNING_OPS.discard(op_id)
        if finalize_release:
            with _LOCK:
                _SHUTDOWN_HOLD_OPS.discard(op_id)
            aup_service.release_account(op_id)


def preflight_delete_cache(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if _is_live_runtime():
        return _preflight_delete_cache_live(model_id, body)
    _require_mock_aup_ready()
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("当前有云端操作/任务正在执行，禁止删除受管缓存（活动引用保护）：" + guard,
                              code="MODEL_IN_USE", status=409, extra={"simulated": True})
    record, plan = _deletion_plan(model_id)
    public_plan = _public_delete_plan(plan, record)
    if plan.get("not_present"):
        # 快照已不存在（已删除或从未下载）：无需确认/令牌；不会启动 GPU，不做任何删除。
        return {"ok": True, "not_present": True, "operation": "delete_cache", "needs_confirm": False,
                "confirmation_required": False, "confirmation_phrase": "",
                "confirm_token": "", "message": "该模型固定 revision 的受管缓存快照不存在（可能已删除），无需删除。",
                "plan": public_plan, "simulated": True}
    if not plan.get("allowed"):
        code = "MODEL_IN_USE" if any("正在" in str(r) or "运行" in str(r) for r in plan.get("reasons") or []) else "DELETE_UNSAFE"
        raise CloudModelError(
            "安全删除计划被拒绝：" + "；".join(plan.get("reasons") or ["无法证明安全归属"]),
            code=code, status=409,
            extra={"plan": public_plan, "simulated": True})
    fp = _delete_fingerprint(plan)
    confirm = aup_service.issue_confirm_token(fp, estimated_cost=0, max_credits=0, runtime_minutes=0,
                                               warnings=["安全删除受管缓存：不可恢复，需重新下载并验证；不会启动 GPU。"])
    phrase = _delete_phrase(record)
    return {
        "ok": True, "not_present": False, "operation": "delete_cache", "needs_confirm": True,
        "requires_double_confirm": True, "confirmation_required": True,
        "confirmation_phrase": phrase,
        "confirm_token": confirm["confirm_token"], "confirm_expires_at": confirm["confirm_expires_at"],
        "confirm_ttl_seconds": confirm["confirm_ttl_seconds"], "fingerprint": fp,
        "plan": public_plan,
        "gpu_start_required": False, "gpu_start_credits_expected": 0,
        "message": ("安全删除仅针对该模型固定 revision 的受管缓存快照；不删除其他模型/其他 revision/共享 blob；"
                    "不可恢复；不会启动 GPU，也不会产生 GPU 启动费用。需二次确认（确认短语 + 一次性令牌）。"),
        "simulated": True, "generated_at": _now(),
    }


def _deletion_failure(code: str, message: str, op: Mapping[str, Any], record: Mapping[str, Any],
                      plan: Mapping[str, Any], *, status: int = 409, execution: Mapping[str, Any] | None = None,
                      audit: Mapping[str, Any] | None = None) -> CloudModelError:
    extra_result = dict(execution or {})
    return CloudModelError(message, code=code, status=status, extra={
        "operation": _public_operation(op),
        "plan": _public_delete_plan(plan, record),
        "deletion_result": extra_result,
        "audit": dict(audit or {}),
        "cache_state_after": op.get("cache_state_after"),
        "simulated": _op_simulated(op),
        "execution_environment": _op_execution_environment(op),
        "offline_substitute": _op_offline_substitute(op),
    })


def execute_delete_cache(model_id: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(body or {})
    if _is_live_runtime():
        return _execute_delete_cache_live(model_id, payload)
    _require_mock_aup_ready()
    record, plan = _deletion_plan(model_id)
    if plan.get("not_present"):
        current = _inspect_record_cache(record)
        try:
            _persist_cache_inspection(str(record["model_id"]), current)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "not_present": True, "message": "受管缓存快照不存在（可能已删除），无需再次删除；已按实际检查更新缓存状态。",
                "cache_state": current.get("status"), "plan": _public_delete_plan(plan, record), "simulated": True}
    if not plan.get("allowed"):
        code = "MODEL_IN_USE" if any("正在" in str(r) or "运行" in str(r) for r in plan.get("reasons") or []) else "DELETE_UNSAFE"
        raise CloudModelError("安全删除计划被拒绝：" + "；".join(plan.get("reasons") or ["无法证明安全归属"]),
                              code=code, status=409, extra={"plan": _public_delete_plan(plan, record), "simulated": True})
    if payload.get("confirm") is not True or payload.get("acknowledged") is not True:
        raise CloudModelError("删除受管缓存需要明确二次确认（confirm=true 且 acknowledged=true）。",
                              code="DELETE_CONFIRM_REQUIRED", status=400)
    phrase = _delete_phrase(record)
    if str(payload.get("confirm_text") or "").strip() != phrase:
        raise CloudModelError(f"删除确认短语不匹配：请输入 “{phrase}” 以确认删除该固定 revision 的受管缓存。",
                              code="CONFIRM_PHRASE_MISMATCH", status=400)
    token = str(payload.get("confirm_token") or "").strip()
    if not token:
        raise CloudModelError("缺少删除预检签发的一次性确认令牌；请先执行删除安全预检。",
                              code="CONFIRM_TOKEN_REQUIRED", status=400)
    guard = _active_cloud_guard()
    if guard:
        raise CloudModelError("当前有云端操作/任务正在执行，禁止删除受管缓存（活动引用保护）：" + guard,
                              code="MODEL_IN_USE", status=409, extra={"simulated": True})
    fp = _delete_fingerprint(plan)
    op_id = f"op-del-{uuid.uuid4().hex[:12]}"
    locked, holder = aup_service.try_acquire_account(
        op_id, model_id=str(record["model_id"]), model_name=str(record["repository_id"]),
        model_revision=str(record["resolved_revision"]))
    if not locked:
        raise CloudModelError(f"同一 AUP 账户已有云端任务/操作占用（{str((holder or {}).get('job_id') or '')}），禁止并发删除。",
                              code="ACCOUNT_BUSY", status=409, extra={"simulated": True})
    with _LOCK:
        _RUNNING_OPS.add(op_id)
    try:
        # 获取锁后重新生成计划（仍不把本次删除视为活动引用），防止计划生成与执行间缓存/引用变化
        record2, plan2 = _deletion_plan(model_id, exclude_job_id=op_id)
        if not plan2.get("allowed") or plan2.get("not_present") or plan2.get("plan_digest") != plan.get("plan_digest"):
            if plan2.get("not_present"):
                return {"ok": True, "not_present": True, "message": "缓存快照在删除前已不存在；未执行删除。",
                        "simulated": True}
            raise CloudModelError("删除计划在执行前发生变化，已拒绝（请重新预检并确认）：" +
                                  "；".join(plan2.get("reasons") or ["plan_digest 变化"]),
                                  code="PLAN_CHANGED", status=409,
                                  extra={"plan": _public_delete_plan(plan2, record2), "simulated": True})
        ok, message = aup_service.verify_confirm_token(token, fp)
        if not ok:
            raise CloudModelError(message, code="CONFIRM_TOKEN_INVALID", status=409, extra={"simulated": True})
        now = _now()
        op: dict[str, Any] = {
            "operation_id": op_id, "kind": "delete", "status": "running", "stage": "DELETING",
            "model_id": record["model_id"], "display_name": record.get("display_name"),
            "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
            "dtype": record.get("selected_dtype"), "plan_digest": plan.get("plan_digest"),
            "created_at": now, "updated_at": now, "started_at": now, "finished_at": None,
            "cancel_requested": False, "simulated": True,
        }
        _save_op(op)
        append_service_audit("delete_cache_started", {
            "operation_id": op_id, "model_id": record["model_id"], "repository_id": record["repository_id"],
            "resolved_revision": record["resolved_revision"], "plan_digest": plan.get("plan_digest"),
            "release_bytes": plan.get("release_bytes"), "file_count": plan.get("file_count")})
        resp = _http_json(cloud_aup_base_url(), "POST", "/mock-aup/cache/delete", {
            "repository_id": record["repository_id"], "resolved_revision": record["resolved_revision"],
            "plan_digest": plan.get("plan_digest"), "model_id": record["model_id"],
            "manifest": _cache_manifest(record),
        }, timeout=15.0, auth=True)
        body_doc = resp.get("body") if isinstance(resp.get("body"), dict) else {}
        del_doc = body_doc if ("deleted_count" in body_doc or "completed" in body_doc) else {}
        # 无论服务端返回什么，都以实际本地缓存检查结果为准更新记录（失败/中断时绝不标记 NOT_DOWNLOADED）
        fresh_record = _load_record(model_id)
        inspection = _inspect_record_cache(fresh_record)
        cache_state_after = str(inspection.get("status") or "UNKNOWN")
        snap_absent = not cm_cache.snapshot_dir(cache_root(), record["repository_id"], record["resolved_revision"]).exists()
        if resp.get("connected") and resp.get("ok") and body_doc.get("ok") is True and body_doc.get("completed") is True and snap_absent:
            if body_doc.get("verified_absent") is False or cache_state_after == "CACHED":
                raise CloudModelError("删除响应成功但本地实际缓存检查仍显示完整/存在残留，未更新为已删除；请重新检查。",
                                      code="DELETE_NOT_CONFIRMED", status=409,
                                      extra={"cache_state": cache_state_after, "simulated": True})
            _persist_cache_inspection(model_id, inspection)
            # 删除成功：旧验证必须失效（若仍为 VERIFIED/STALE 记录失效原因）
            def compute_after(rec: dict[str, Any]) -> dict[str, Any]:
                updates: dict[str, Any] = {}
                if rec.get("verification_state") in {"VERIFIED", "VERIFYING", "STALE"}:
                    working = dict(rec)
                    cm_registry.invalidate_verification(working, "受管缓存已安全删除；旧验证失效，需重新下载并验证。")
                    updates.update({
                        "verification_state": working.get("verification_state"),
                        "verification_binding": "", "verification_level": "", "task_ready": False,
                        "verification_stale_reason": working.get("verification_stale_reason") or "受管缓存已删除。",
                        "last_error": working.get("last_error") or "",
                    })
                else:
                    updates["task_ready"] = False
                return updates
            try:
                _update_record_safe(model_id, compute_after)
            except Exception:  # noqa: BLE001
                pass
            updated_record = _load_record(model_id)
            op["status"] = "completed"
            op["stage"] = "COMPLETED"
            op["result"] = {
                "deleted_count": del_doc.get("deleted_count"), "freed_bytes": del_doc.get("freed_bytes"),
                "deleted_targets": list(del_doc.get("deleted_targets") or [])[:200],
                "preserved_shared_blobs": list(del_doc.get("preserved_shared_blobs") or []),
                "verified_absent": bool(del_doc.get("verified_absent")), "cache_state_after": cache_state_after,
                "simulated": True,
            }
            op["cache_state_after"] = cache_state_after
            op["finished_at"] = _now()
            saved = _save_op(op)
            entry = cm_deletion.deletion_audit_entry(plan, {
                "completed": True, "interrupted": False, "deleted_count": del_doc.get("deleted_count"),
                "deleted_targets": del_doc.get("deleted_targets"), "freed_bytes": del_doc.get("freed_bytes"),
                "errors": []}, actor=aup_service.owner_id(), cache_state_after=cache_state_after)
            entry["operation_id"] = op_id
            try:
                cm_deletion.append_deletion_audit(_audit_path(), _audit_clean(entry) or {})
            except Exception:  # noqa: BLE001
                pass
            try:
                _store().append_audit("delete_cloud_cache", model_id, {
                    "operation_id": op_id, "plan_digest": plan.get("plan_digest"),
                    "release_bytes": plan.get("release_bytes"), "freed_bytes": del_doc.get("freed_bytes"),
                    "deleted_count": del_doc.get("deleted_count"), "cache_state_after": cache_state_after,
                    "preserved_shared_blobs": len(del_doc.get("preserved_shared_blobs") or []),
                    "simulated": True}, actor=aup_service.owner_id())
            except Exception:  # noqa: BLE001
                pass
            append_service_audit("delete_cache_completed", {
                "operation_id": op_id, "model_id": record["model_id"], "plan_digest": plan.get("plan_digest"),
                "cache_state_after": cache_state_after, "deleted_count": del_doc.get("deleted_count"),
                "freed_bytes": del_doc.get("freed_bytes")})
            return {"ok": True, "completed": True, "operation_id": op_id, "operation": _public_operation(saved),
                    "deleted_count": del_doc.get("deleted_count"), "freed_bytes": del_doc.get("freed_bytes"),
                    "freed_display": cm_compat.human_size(del_doc.get("freed_bytes") or 0),
                    "preserved_shared_blobs": list(del_doc.get("preserved_shared_blobs") or []),
                    "verified_absent": True, "cache_state": cache_state_after,
                    "cache_label": cm_cache.CACHE_STATE_LABELS.get(cache_state_after, cache_state_after),
                    "verification_state": updated_record.get("verification_state"),
                    "model": _public_model(updated_record, inspection=_inspect_record_cache(updated_record)),
                    "message": "已安全删除该模型固定 revision 的受管缓存；其他模型/共享 blob 保留；删除后经实际缓存检查确认。",
                    "simulated": True}
        # 失败 / 中断 / 服务不可用：不更新为已删除，保留/记录实际检查状态
        resp_err = (resp.get("error") or {}) if isinstance(resp.get("error"), dict) else {}
        body_err = body_doc.get("error") if isinstance(body_doc.get("error"), dict) else {}
        error_code = str(resp_err.get("code") or body_err.get("code") or "DELETE_FAILED")
        error_message = str(resp_err.get("message") or body_err.get("message") or "受管缓存删除失败。")
        if not resp.get("connected"):
            error_code = "CLOUD_AUP_UNAVAILABLE"
        interrupted = bool(del_doc.get("interrupted")) or error_code == "DELETE_INTERRUPTED"
        try:
            _persist_cache_inspection(model_id, inspection)
        except Exception:  # noqa: BLE001
            pass
        if cache_state_after != "CACHED":
            def compute_failed(rec: dict[str, Any]) -> dict[str, Any]:
                if rec.get("verification_state") == "VERIFIED":
                    working = dict(rec)
                    cm_registry.invalidate_verification(working, f"删除未完成/残留，实际缓存状态 {cache_state_after}，旧验证失效。")
                    return {"verification_state": working.get("verification_state"),
                            "verification_binding": "", "verification_level": "", "task_ready": False,
                            "verification_stale_reason": working.get("verification_stale_reason") or "缓存删除未完成。",
                            "last_error": working.get("last_error") or ""}
                return {}
            try:
                _update_record_safe(model_id, compute_failed)
            except Exception:  # noqa: BLE001
                pass
        op["status"] = "interrupted" if interrupted else "failed"
        op["stage"] = "INTERRUPTED" if interrupted else "FAILED"
        op["error_code"] = error_code
        op["error_message"] = error_message
        op["result"] = {
            "completed": bool(del_doc.get("completed")), "interrupted": interrupted,
            "deleted_count": del_doc.get("deleted_count"), "freed_bytes": del_doc.get("freed_bytes"),
            "deleted_targets": list(del_doc.get("deleted_targets") or [])[:200],
            "preserved_shared_blobs": list(del_doc.get("preserved_shared_blobs") or []),
            "remaining_files": list(del_doc.get("remaining_files") or [])[:20],
            "cache_state_after": cache_state_after, "simulated": True,
        }
        op["cache_state_after"] = cache_state_after
        op["finished_at"] = _now()
        saved = _save_op(op)
        entry = cm_deletion.deletion_audit_entry(plan, {
            "completed": False, "interrupted": interrupted, "deleted_count": del_doc.get("deleted_count"),
            "deleted_targets": del_doc.get("deleted_targets"), "freed_bytes": del_doc.get("freed_bytes"),
            "errors": [error_message]}, actor=aup_service.owner_id(), cache_state_after=cache_state_after)
        entry["operation_id"] = op_id
        try:
            cm_deletion.append_deletion_audit(_audit_path(), _audit_clean(entry) or {})
        except Exception:  # noqa: BLE001
            pass
        append_service_audit("delete_cache_failed", {
            "operation_id": op_id, "model_id": record["model_id"], "code": error_code,
            "interrupted": interrupted, "cache_state_after": cache_state_after})
        raise _deletion_failure(error_code if error_code != "DELETE_FAILED" else ("DELETE_INTERRUPTED" if interrupted else "DELETE_FAILED"),
                                error_message + f"（实际缓存状态 {cache_state_after}；未标记已删除，需重新检查后重新预检）",
                                saved, _load_record(model_id), plan, status=409 if resp.get("connected") else 503,
                                execution=del_doc, audit=entry)
    finally:
        with _LOCK:
            _RUNNING_OPS.discard(op_id)
            aup_service.release_account(op_id)


def safety_audit_tail(limit: int = 50) -> dict[str, Any]:
    """只读服务审计尾部（脱敏；不含 Token/认证头）。"""
    path = _audit_path()
    entries: list[dict[str, Any]] = []
    if path.is_file():
        try:
            with open(path, "r", encoding="utf-8") as stream:
                for line in stream.readlines()[-max(1, int(limit)) * 2:]:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        doc = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if isinstance(doc, dict):
                        entries.append(_audit_clean(doc) or {})
        except OSError:
            pass
    return {"ok": True, "items": entries[-max(1, int(limit)):], "count": len(entries[-max(1, int(limit)):]),
            "simulated": _service_simulated(), "execution_environment": _execution_environment()}

