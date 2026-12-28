"""v3.4.4 云端模型管理：独立持久化注册表（JSON 原子写 + 文件锁 + 备份恢复 + 审计）。

设计要点：
- 复用既有架构（无数据库；JSON 配置 + 原子替换），不把旧实验数据/真实凭据带入注册表；
- 注册表与真实缓存分离：登记不代表已下载，缓存检查以实际文件为准；
- 验证状态绑定 模型 + 固定 revision + 精度 + GPU + 关键环境；模拟验证不得升级为真实验证；
- 并发写入使用进程内锁 + 锁文件，写入前备份上一有效版本，损坏时可从备份恢复；
- 不保存任何 Token / Cookie / 认证头。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from .storage import atomic_write_bytes, atomic_write_json

REGISTRY_SCHEMA_VERSION = "1"
REGISTRY_VERSION = "3.5.0"
REGISTRY_DEFAULT_FILENAME = "registry.json"
REGISTRY_BACKUP_FILENAME = "registry.bak.json"
REGISTRY_LOCK_FILENAME = "registry.lock"
REGISTRY_AUDIT_FILENAME = "registry_audit.jsonl"
LOCK_STALE_SECONDS = 60.0
LOCK_TIMEOUT_SECONDS = 15.0
REGISTRY_READ_RETRY_ATTEMPTS = 5
LOCK_IO_RETRY_SECONDS = 2.0
SUPPORTED_REGISTRY_SCHEMAS = {"0.9", REGISTRY_SCHEMA_VERSION}

CACHE_STATES = (
    "UNKNOWN", "NOT_DOWNLOADED", "PARTIAL", "DOWNLOADING", "CACHED",
    "CORRUPTED", "MISSING", "DELETING", "ERROR",
)
VERIFICATION_STATES = (
    "UNVERIFIED", "PREFLIGHT_PASSED", "VERIFYING", "VERIFIED",
    "INCOMPATIBLE", "INSUFFICIENT_VRAM", "DEPENDENCY_MISSING", "FAILED", "STALE",
)
VERIFICATION_STATE_LABELS = {
    "UNVERIFIED": "未验证",
    "PREFLIGHT_PASSED": "预检通过（待加载验证）",
    "VERIFYING": "验证中",
    "VERIFIED": "验证通过（需查看验证环境）",
    "INCOMPATIBLE": "不兼容",
    "INSUFFICIENT_VRAM": "显存不足",
    "DEPENDENCY_MISSING": "依赖缺失",
    "FAILED": "验证失败",
    "STALE": "验证已过期",
}
REAL_VERIFICATION_ATTESTATION = "live_aup_real_gpu"
SIMULATED_VERIFICATION_ATTESTATION = "simulated_mock_no_real_gpu"
OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION = "live_path_offline_substitute_no_real_gpu"
MOCK_EXECUTION_ENVIRONMENT = "mock_loopback"
REAL_EXECUTION_ENVIRONMENT = "live_aup_cloud"
OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT = "offline_substitute_cloud"
TASK_READY_VERIFICATION_STATES = {"VERIFIED"}

MUTABLE_RECORD_FIELDS = {
    "display_name", "notes", "purpose", "selected_dtype", "recommended_context_length",
    "max_new_tokens", "max_prompt_chars", "allow_auto_download", "enabled", "is_default", "estimated_vram_bytes",
    "compatibility", "compatibility_state", "compatibility_label", "compatibility_detail",
    "compatibility_checked_at", "cache_state", "cache_checked_at", "cache_last_error",
    "cache_summary", "verification_state", "verification_environment", "verification_timestamp",
    "verification_level", "verification_binding", "verification_records", "verification_summary",
    "verification_stale_reason", "verified_manifest", "verified_manifest_digest",
    "verified_model_identity", "last_sync_time", "last_used_time", "last_error",
    "metadata_warnings", "metadata_complete", "metadata_complete_reason", "task_ready",
    "row_version", "updated_at",
}
IMMUTABLE_RECORD_FIELDS = {
    "model_id", "provider", "repository_id", "resolved_revision", "architecture", "model_type",
    "parameter_count", "weight_format", "weight_bytes", "recommended_dtype", "context_limit", "output_limit",
    "cache_namespace", "cache_key", "required_files", "required_files_digest", "shards",
    "created_at", "metadata_source", "metadata_fetched_at", "requested_revision", "source_type",
    "kv_cache_geometry", "tokenizer", "config_summary", "generation_config", "quantization_config",
    "requires_remote_code", "architecture_supported", "min_transformers_version",
}

SECRET_KEY_MARKERS = ("token", "secret", "password", "cookie", "authorization", "credential", "api_key", "apikey")


class RegistryError(Exception):
    """注册表错误基类。"""
    code = "REGISTRY_ERROR"
    retryable = False
    state = ""


class RegistryConflictError(RegistryError):
    """重复登记、版本冲突或并发修改冲突。"""

    def __init__(self, message: str, *, existing_model_id: str = "", code: str = "REGISTRY_CONFLICT",
                 retryable: bool = False):
        super().__init__(message)
        self.existing_model_id = existing_model_id
        self.code = code
        self.retryable = bool(retryable)


class RegistryNotFoundError(RegistryError):
    code = "MODEL_NOT_FOUND"


class RegistryValidationError(RegistryError):
    code = "REGISTRY_VALIDATION_ERROR"


class RegistryDefaultPolicyError(RegistryError):
    code = "DEFAULT_POLICY_REQUIRED"


class RegistryReadState:
    """读取结果状态（不得混用：暂时 I/O 失败不等于内容损坏）。"""
    READ_OK = "READ_OK"
    NOT_FOUND = "NOT_FOUND"
    IO_ERROR = "IO_ERROR"
    CORRUPT = "CORRUPT"
    UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"
    UNSAFE_PATH = "UNSAFE_PATH"


@dataclass
class RegistryReadResult:
    state: str
    data: dict[str, Any] | None = None
    message: str = ""
    retryable: bool = False
    attempts: int = 0
    retry_exhausted: bool = False
    transient_failures: int = 0
    cause: str = ""
    raw: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == RegistryReadState.READ_OK


READ_STATE_ERROR_CODES = {
    RegistryReadState.IO_ERROR: "REGISTRY_IO_ERROR",
    RegistryReadState.CORRUPT: "REGISTRY_CORRUPT",
    RegistryReadState.UNSUPPORTED_SCHEMA: "REGISTRY_UNSUPPORTED_SCHEMA",
    RegistryReadState.UNSAFE_PATH: "REGISTRY_UNSAFE_PATH",
}


class RegistryReadError(RegistryError):
    """注册表读取/恢复错误（保留状态、可重试标记与无敏感信息的内部信息）。"""
    code = "REGISTRY_READ_FAILED"
    retryable = False
    state = RegistryReadState.IO_ERROR

    def __init__(self, message: str = "", *, code: str | None = None, retryable: bool | None = None,
                 state: str | None = None, info: Mapping[str, Any] | None = None):
        super().__init__(message)
        if code is not None:
            self.code = str(code)
        if retryable is not None:
            self.retryable = bool(retryable)
        if state is not None:
            self.state = str(state)
        self.info = dict(info or {})


class RegistryIOError(RegistryReadError):
    code = "REGISTRY_IO_ERROR"
    retryable = True
    state = RegistryReadState.IO_ERROR


class RegistryCorruptError(RegistryReadError):
    code = "REGISTRY_CORRUPT"
    retryable = False
    state = RegistryReadState.CORRUPT


class RegistryUnsupportedSchemaError(RegistryReadError):
    code = "REGISTRY_UNSUPPORTED_SCHEMA"
    retryable = False
    state = RegistryReadState.UNSUPPORTED_SCHEMA


class RegistryUnsafePathError(RegistryReadError):
    code = "REGISTRY_UNSAFE_PATH"
    retryable = False
    state = RegistryReadState.UNSAFE_PATH


class RegistryRecoveryError(RegistryReadError):
    code = "REGISTRY_RECOVERY_FAILED"
    retryable = True
    state = RegistryReadState.CORRUPT


def _read_error_for(result: RegistryReadResult, message: str = "", *,
                    info: Mapping[str, Any] | None = None,
                    code: str | None = None, retryable: bool | None = None,
                    state: str | None = None) -> RegistryReadError:
    state_value = state or result.state
    code_value = code or READ_STATE_ERROR_CODES.get(state_value, "REGISTRY_READ_FAILED")
    retry_value = result.retryable if retryable is None else bool(retryable)
    cls = {
        RegistryReadState.IO_ERROR: RegistryIOError,
        RegistryReadState.CORRUPT: RegistryCorruptError,
        RegistryReadState.UNSUPPORTED_SCHEMA: RegistryUnsupportedSchemaError,
        RegistryReadState.UNSAFE_PATH: RegistryUnsafePathError,
    }.get(state_value, RegistryReadError)
    return cls(message or result.message or "注册表无法可靠读取。", code=code_value,
               retryable=retry_value, state=state_value, info=info)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_text(value: Any, limit: int = 1000) -> str:
    text = str(value or "")
    if len(text) > limit:
        text = text[:limit]
    return text


def _extract_secret_like(value: Any) -> bool:
    if isinstance(value, dict):
        for key in value:
            if any(marker in str(key).lower() for marker in SECRET_KEY_MARKERS):
                return True
    return False


def sanitize_for_export(record: Mapping[str, Any]) -> dict[str, Any]:
    """导出记录前移除任何疑似凭据字段（注册表本身禁止保存凭据）。"""
    out: dict[str, Any] = {}
    for key, value in dict(record or {}).items():
        if any(marker in str(key).lower() for marker in SECRET_KEY_MARKERS):
            continue
        if isinstance(value, dict):
            cleaned = sanitize_for_export(value)
            out[key] = cleaned
        elif isinstance(value, list):
            out[key] = [sanitize_for_export(item) if isinstance(item, dict) else item for item in value]
        else:
            out[key] = value
    return out


def validate_cache_state(value: Any) -> str:
    state = str(value or "UNKNOWN").strip().upper()
    return state if state in CACHE_STATES else "UNKNOWN"


def validate_verification_state(value: Any) -> str:
    state = str(value or "UNVERIFIED").strip().upper()
    return state if state in VERIFICATION_STATES else "UNVERIFIED"


def make_model_id(provider: str, repository_id: str, resolved_revision: str) -> str:
    digest = hashlib.sha256(
        f"{(provider or 'huggingface').lower()}:{repository_id.casefold()}@{resolved_revision.lower()}".encode("utf-8")
    ).hexdigest()[:12]
    return f"cm-{digest}"


def build_model_record(*, repository_id: str, requested_revision: str, resolved_revision: str,
                       display_name: str, provider: str = "huggingface",
                       source_type: str = "repo_id", metadata_source: str = "mock_huggingface",
                       analysis: Mapping[str, Any] | None = None,
                       input_data: Mapping[str, Any] | None = None,
                       compatibility: Mapping[str, Any] | None = None,
                       cache_inspection: Mapping[str, Any] | None = None,
                       cache_namespace: str = "", cache_key: str = "",
                       required_files_digest: str = "") -> dict[str, Any]:
    """根据元数据分析与兼容性预检结果构造一条注册表模型记录。"""
    analysis = dict(analysis or {})
    inputs = dict(input_data or {})
    compat = dict(compatibility or {})
    cache = dict(cache_inspection or {})
    now = _now()
    model_id = make_model_id(provider, repository_id, resolved_revision)
    selected_dtype = str(inputs.get("selected_dtype") or analysis.get("recommended_dtype") or "float16")
    context_length = inputs.get("recommended_context_length") or analysis.get("recommended_context_length") or 4096
    max_new_tokens = inputs.get("max_new_tokens")
    if not isinstance(max_new_tokens, int):
        max_new_tokens = 4096
    record: dict[str, Any] = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "model_id": model_id,
        "display_name": _safe_text(inputs.get("display_name") or repository_id.split("/")[-1], 120),
        "provider": provider,
        "repository_id": repository_id,
        "requested_revision": requested_revision,
        "resolved_revision": resolved_revision,
        "source_type": source_type,
        "metadata_source": metadata_source,
        "metadata_fetched_at": now,
        "architecture": analysis.get("architecture") or "unknown",
        "architectures": list(analysis.get("architectures") or []),
        "model_type": analysis.get("model_type") or "",
        "parameter_count": analysis.get("parameter_count"),
        "weight_format": analysis.get("weight_format") or "unknown",
        "weight_bytes": analysis.get("weight_bytes"),
        "weight_bytes_source": analysis.get("weight_bytes_source") or "",
        "weight_file_bytes": analysis.get("weight_file_bytes"),
        "recommended_dtype": analysis.get("recommended_dtype") or "float16",
        "selected_dtype": selected_dtype,
        "dtype_label": (compat.get("selected_dtype_label") or selected_dtype),
        "context_limit": analysis.get("context_limit"),
        "output_limit": analysis.get("output_limit"),
        "recommended_context_length": context_length,
        "max_new_tokens": max_new_tokens,
        "max_prompt_chars": inputs.get("max_prompt_chars"),
        "purpose": _safe_text(inputs.get("purpose"), 200),
        "notes": _safe_text(inputs.get("notes"), 1000),
        "estimated_vram_bytes": (compat.get("vram") or {}).get("estimated_total_bytes"),
        "compatibility_state": compat.get("status") or "UNKNOWN",
        "compatibility": compat,
        "compatibility_label": compat.get("label") or "",
        "compatibility_detail": compat.get("detail") or "",
        "compatibility_checked_at": now,
        "cache_namespace": cache_namespace,
        "cache_key": cache_key,
        "cache_state": validate_cache_state(cache.get("status") or "UNKNOWN"),
        "cache_checked_at": cache.get("checked_at") or now,
        "cache_last_error": "",
        "cache_summary": {
            "snapshot_exists": cache.get("snapshot_exists"),
            "missing_files": list(cache.get("missing_files") or [])[:50],
            "mismatched_files": list(cache.get("mismatched_files") or [])[:50],
            "disk_usage": cache.get("disk_usage") or {},
            "label": cache.get("label") or "",
        },
        "verification_state": "UNVERIFIED",
        "verification_environment": {},
        "verification_timestamp": None,
        "verification_level": "",
        "verification_binding": "",
        "verification_records": [],
        "verification_summary": {},
        "verified_manifest": [],
        "verified_manifest_digest": "",
        "verified_model_identity": {},
        "last_sync_time": now,
        "last_used_time": None,
        "created_at": now,
        "updated_at": now,
        "enabled": bool(inputs.get("enabled", True)),
        "is_default": bool(inputs.get("is_default", False)),
        "allow_auto_download": bool(inputs.get("allow_auto_download", False)),
        "last_error": "",
        "row_version": 1,
        "metadata": {
            key: analysis.get(key) for key in (
                "architecture_supported", "architecture_reason", "min_transformers_version",
                "requires_remote_code", "auto_map_present", "repo_python_files", "quantization_config",
                "quantized", "kv_cache_geometry", "config_summary", "generation_defaults",
                "generation_config", "tokenizer", "has_tokenizer", "tokenizer_type",
                "recommended_dtype_label", "config_torch_dtype", "safe_weights",
                "unsafe_weight_files", "missing_shards", "header_failures", "metadata_complete",
                "metadata_complete_reason", "hashes_available", "gated", "private",
            ) if key in analysis
        },
        "metadata_warnings": list(analysis.get("warnings") or [])[:30],
        "required_files": list(analysis.get("required_files") or []),
        "required_files_digest": required_files_digest,
        "shards": list(analysis.get("shards") or analysis.get("expected_shards") or []),
        "task_ready": False,
    }
    if record["is_default"] and not record["enabled"]:
        record["is_default"] = False
    return record


def _safe_manifest_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 500:
        return False
    if value.startswith(("/", "\\")) or "\\" in value or "\x00" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return True


def normalize_manifest_entries(raw: Any, *, require_all_present: bool = True) -> list[dict[str, Any]] | None:
    """严格规范化已验证清单；任意非法/不完整条目返回 None（fail-closed）。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        present = item.get("present", True)
        if present is not True:
            if require_all_present:
                return None
            continue
        path = item.get("path")
        if not _safe_manifest_path(path) or path in seen:
            return None
        size = item.get("size")
        if type(size) is not int or size < 0:
            return None
        sha = str(item.get("sha256") or "").strip().lower()
        if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            return None
        seen.add(path)
        out.append({"path": path, "role": str(item.get("role") or ""), "size": int(size),
                    "sha256": sha, "present": True})
    if not out:
        return None
    out.sort(key=lambda entry: entry["path"])
    return out


def canonical_manifest_digest(entries: Any) -> str:
    """与 Worker `_manifest_digest` / `cloud_model_cache.compute_manifest_digest` 等价的规范摘要。"""
    normalized = normalize_manifest_entries(entries, require_all_present=False)
    material = normalized or []
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def record_trusted_manifest(record: Mapping[str, Any]) -> tuple[list[dict[str, Any]] | None, str]:
    """返回登记记录中来自仓库元数据的可信文件清单与摘要；缺失/非法时返回 (None, "")。"""
    entries = normalize_manifest_entries(record.get("required_files"), require_all_present=True)
    if entries is None:
        return None, ""
    return entries, canonical_manifest_digest(entries)


def _manifest_digest_for_binding(record: Mapping[str, Any]) -> str:
    stored = str(record.get("verified_manifest_digest") or "").strip().lower()
    if len(stored) == 64 and all(ch in "0123456789abcdef" for ch in stored):
        return stored
    _, trusted = record_trusted_manifest(record)
    return trusted


def verification_binding_key(record: Mapping[str, Any], *, dtype: str | None = None,
                             gpu_profile: Mapping[str, Any] | None = None,
                             environment: Mapping[str, Any] | None = None) -> str:
    """验证绑定指纹：模型 + 固定 revision + 精度 + GPU/环境 + 已验证文件清单摘要。"""
    env = dict(gpu_profile or environment or {})
    # 验证环境标识（模式/执行环境/证明）始终以持久化验证环境为准；
    # 调用方仅传入资源 profile 时沿用记录中的环境值，避免把缺失字段误判为变化。
    record_env = record.get("verification_environment") if isinstance(record.get("verification_environment"), Mapping) else {}
    def _env_or_record(key: str) -> str:
        value = str(env.get(key) or "").strip()
        if value:
            return value
        return str(record_env.get(key) or "").strip()
    material = {
        "model_id": str(record.get("model_id") or ""),
        "repository_id": str(record.get("repository_id") or "").casefold(),
        "resolved_revision": str(record.get("resolved_revision") or "").lower(),
        "dtype": str(dtype or record.get("selected_dtype") or "float16").lower(),
        "manifest_digest": _manifest_digest_for_binding(record),
        "execution_environment": _env_or_record("execution_environment"),
        "attestation": _env_or_record("attestation"),
        "verification_mode": _env_or_record("mode"),
        "gpu_selection": str(env.get("gpu_selection") or record_env.get("gpu_selection") or ""),
        "gpu_name": str(env.get("gpu_name") or env.get("name") or record_env.get("gpu_name") or ""),
        "vram_bytes": env.get("vram_bytes", record_env.get("vram_bytes")),
        "gpu_count": env.get("count", env.get("gpu_count", record_env.get("gpu_count", 1))),
        "pytorch_version": str(env.get("pytorch_version") or env.get("torch_version")
                               or record_env.get("pytorch_version") or ""),
        "rocm_version": str(env.get("rocm_version") or record_env.get("rocm_version") or ""),
        "transformers_version": str(env.get("transformers_version")
                                    or record_env.get("transformers_version") or ""),
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _env_claims_offline(env: Mapping[str, Any]) -> bool:
    mode = str(env.get("mode") or "").strip().lower()
    exec_env = str(env.get("execution_environment") or "").strip().lower()
    att = str(env.get("attestation") or "").strip()
    return (mode in {"live_offline_substitute", "offline_substitute", OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT}
            or exec_env == OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT
            or att == OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
            or bool(env.get("offline_substitute") is True))


def verification_category(environment: Mapping[str, Any] | None, *, level: str | None = None) -> str:
    """分类持久化验证环境：real / offline_substitute / simulated / invalid。"""
    env = dict(environment or {})
    if not env:
        return "invalid"
    mode = str(env.get("mode") or "").strip().lower()
    exec_env = str(env.get("execution_environment") or "").strip().lower()
    att = str(env.get("attestation") or "").strip()
    simulated = env.get("simulated") is True
    lvl = str(level if level is not None else env.get("level") or "").strip().lower()
    if (_env_claims_offline(env) or mode == "live_offline_substitute"):
        if (simulated and att == OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
                and mode == "live_offline_substitute"
                and exec_env == OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT
                and (not lvl or lvl == "offline_substitute")):
            return "offline_substitute"
        return "invalid"
    if mode == "mock" and simulated and att != REAL_VERIFICATION_ATTESTATION and (not lvl or lvl in {"simulated"}):
        return "simulated"
    if (mode == "live" and not simulated and att == REAL_VERIFICATION_ATTESTATION
            and exec_env in {REAL_EXECUTION_ENVIRONMENT, ""} and (not lvl or lvl == "real")):
        return "real"
    return "invalid"


def normalize_verification_environment(environment: Mapping[str, Any] | None, *,
                                       runtime_mode: str = "mock", simulated: bool | None = None) -> dict[str, Any]:
    """规范化验证环境标记；模拟/离线替代验证强制标注非真实证明，绝不升级为真实 GPU 验证。"""
    env = dict(environment or {})
    requested_mode = str(runtime_mode or "mock").strip().lower()
    env_mode = str(env.get("mode") or "").strip().lower()
    claimed_offline = _env_claims_offline(env)
    extra_simulated = bool(simulated) if simulated is not None else False
    if requested_mode == "mock":
        # 非真实运行模式（mock）下，绝不接受结果/环境自带的 live/真实声明升级
        mode = "mock"
        exec_env = MOCK_EXECUTION_ENVIRONMENT
        is_simulated = True
        attestation = SIMULATED_VERIFICATION_ATTESTATION
        default_source = "mock_aup_simulated"
    elif requested_mode in {"live_offline_substitute", "offline_substitute"}:
        # 离线替代环境：走同一生产路径，但明确标注非真实 GPU/云端。
        mode = "live_offline_substitute"
        exec_env = OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT
        is_simulated = True
        attestation = OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
        default_source = "live_aup_offline_substitute_worker"
    elif requested_mode == "live":
        if claimed_offline or env_mode in {"live_offline_substitute", "offline_substitute"}:
            mode = "live_offline_substitute"
            exec_env = OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT
            is_simulated = True
            attestation = OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
            default_source = "live_aup_offline_substitute_worker"
        elif env_mode == "mock" or extra_simulated:
            # 结果/环境自称模拟时：绝不视为真实 GPU 验证
            mode = "mock" if env_mode == "mock" else "live"
            exec_env = MOCK_EXECUTION_ENVIRONMENT
            is_simulated = True
            attestation = SIMULATED_VERIFICATION_ATTESTATION
            default_source = "mock_aup_simulated"
        else:
            mode = "live"
            exec_env = REAL_EXECUTION_ENVIRONMENT
            is_simulated = bool(env.get("simulated", False)) or extra_simulated
            if is_simulated:
                attestation = SIMULATED_VERIFICATION_ATTESTATION
                exec_env = MOCK_EXECUTION_ENVIRONMENT
                default_source = "mock_aup_simulated"
            else:
                raw_att = str(env.get("attestation") or "").strip()
                attestation = raw_att if raw_att else REAL_VERIFICATION_ATTESTATION
                if raw_att == OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION:
                    attestation = OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
                default_source = "live_aup_real_gpu"
    else:
        # 其他未知运行模式一律降级为模拟，避免意外获得真实权限
        mode = "mock"
        exec_env = MOCK_EXECUTION_ENVIRONMENT
        is_simulated = True
        attestation = SIMULATED_VERIFICATION_ATTESTATION
        default_source = "mock_aup_simulated"
    if extra_simulated and attestation == REAL_VERIFICATION_ATTESTATION:
        attestation = (OFFLINE_SUBSTITUTE_VERIFICATION_ATTESTATION
                       if exec_env == OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT
                       else SIMULATED_VERIFICATION_ATTESTATION)
    source_default = default_source
    if requested_mode == "mock":
        source_value = str(env.get("source") or source_default)
    elif exec_env == OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT:
        source_value = str(env.get("source") or source_default)
    elif exec_env == MOCK_EXECUTION_ENVIRONMENT:
        source_value = str(env.get("source") or source_default)
    else:
        source_value = str(env.get("source") or source_default)
    out = {
        "mode": mode,
        "simulated": bool(is_simulated),
        "execution_environment": exec_env,
        "offline_substitute": bool(exec_env == OFFLINE_SUBSTITUTE_EXECUTION_ENVIRONMENT),
        "gpu_selection": str(env.get("gpu_selection") or ""),
        "gpu_name": str(env.get("gpu_name") or env.get("name") or ""),
        "gpu_count": int(env.get("count") or env.get("gpu_count") or 1),
        "vram_bytes": env.get("vram_bytes"),
        "pytorch_version": str(env.get("pytorch_version") or env.get("torch_version") or ""),
        "rocm_version": str(env.get("rocm_version") or ""),
        "transformers_version": str(env.get("transformers_version") or ""),
        "environment_source": source_value,
        "attestation": attestation,
        "observed_at": str(env.get("observed_at") or _now()),
    }
    return out


def map_verification_result_state(result: Mapping[str, Any]) -> str:
    """把验证结果映射为验证状态；只有真实加载 + 最小推理成功才可能为 VERIFIED。"""
    raw_state = str(result.get("state") or result.get("verification_state") or "").strip().upper()
    if raw_state in {"INCOMPATIBLE", "INSUFFICIENT_VRAM", "DEPENDENCY_MISSING"}:
        return raw_state
    if raw_state == "STALE":
        return "STALE"
    ok = bool(result.get("ok"))
    minimal = result.get("minimal_inference") if isinstance(result.get("minimal_inference"), Mapping) else {}
    checks = result.get("checks") if isinstance(result.get("checks"), list) else []
    check_map = {str(item.get("id") or ""): str(item.get("status") or "") for item in checks if isinstance(item, Mapping)}
    required_ok = (
        check_map.get("load_to_gpu", "pass" if ok else "fail") in {"pass", "skipped_mock"}
        and check_map.get("inference", "pass" if ok else "fail") in {"pass", "skipped_mock"}
    )
    output_non_empty = bool(str(minimal.get("output_text") or minimal.get("output_preview") or "").strip())
    if ok and required_ok and output_non_empty:
        return "VERIFIED"
    return "FAILED"


def apply_verification_result(record: dict[str, Any], result: Mapping[str, Any], *,
                              environment: Mapping[str, Any] | None = None,
                              runtime_mode: str = "mock",
                              timestamp: str | None = None) -> dict[str, Any]:
    """把验证结果写入记录（绑定环境 + 可信文件清单摘要）；模拟/离线替代结果永不获得真实验证证明。"""
    result = dict(result or {})
    env = normalize_verification_environment(environment or result.get("environment"), runtime_mode=runtime_mode,
                                             simulated=result.get("simulated"))
    category = verification_category(env)
    if category == "real":
        level = "real"
    elif category == "offline_substitute":
        level = "offline_substitute"
    else:
        level = "simulated"
        if not env.get("simulated"):
            env["simulated"] = True
    # ---- 可信文件清单绑定校验：验证结果必须对应当前登记清单，不能自算基线 ----
    trusted_entries, trusted_digest = record_trusted_manifest(record)
    has_record_manifest = bool(record.get("required_files"))
    result_entries_raw = result.get("verified_manifest")
    result_entries = None
    manifest_error = ""
    if result_entries_raw is not None:
        result_entries = normalize_manifest_entries(result_entries_raw, require_all_present=True)
        if result_entries is None:
            manifest_error = "验证结果携带的文件清单格式非法或不完整"
    result_digest = str(result.get("manifest_digest") or "").strip().lower()
    if result_digest and (len(result_digest) != 64 or any(ch not in "0123456789abcdef" for ch in result_digest)):
        manifest_error = "验证结果携带的文件清单摘要非法"
    if not manifest_error and result_entries is not None:
        actual_digest = canonical_manifest_digest(result_entries)
        if result_digest and result_digest != actual_digest:
            manifest_error = "验证结果声明的清单摘要与实际文件清单不一致"
        elif trusted_entries is None and has_record_manifest:
            manifest_error = "登记记录缺少可信文件清单，无法核对验证结果"
        elif trusted_entries is not None and trusted_digest != actual_digest:
            manifest_error = "验证结果的文件清单与登记的可信清单不一致"
    elif not manifest_error and result_digest:
        if trusted_entries is None:
            if has_record_manifest:
                manifest_error = "登记记录缺少可信文件清单，无法核对验证摘要"
        elif result_digest != trusted_digest:
            manifest_error = "验证结果摘要与登记的可信清单摘要不一致"
    elif not manifest_error and result_entries is None and not result_digest:
        # 旧结果未携带清单：仅在记录本身具备可信清单时绑定该清单；否则保持旧测试/历史记录兼容。
        if trusted_entries is None and has_record_manifest:
            manifest_error = "登记记录缺少可信文件清单，无法绑定验证结果"
    state = map_verification_result_state(result)
    if manifest_error:
        state = "FAILED"
        result = {**result, "ok": False, "state": "FAILED",
                  "error_code": "MODEL_MANIFEST_DIGEST_MISMATCH", "error": manifest_error}
    verified_manifest: list[dict[str, Any]] = []
    verified_manifest_digest = ""
    if state == "VERIFIED":
        chosen = result_entries if result_entries is not None else trusted_entries
        if chosen is not None:
            verified_manifest = [dict(entry) for entry in chosen]
            verified_manifest_digest = canonical_manifest_digest(verified_manifest)
            if result_digest and result_digest != verified_manifest_digest:
                state = "FAILED"
                result = {**result, "ok": False, "state": "FAILED",
                          "error_code": "MODEL_MANIFEST_DIGEST_MISMATCH",
                          "error": "验证结果摘要与绑定清单摘要不一致"}
                verified_manifest = []
                verified_manifest_digest = ""
    simulated = bool(level != "real")
    recorded_state = state
    ts = timestamp or str(result.get("timestamp") or _now())
    record["verified_manifest"] = verified_manifest
    record["verified_manifest_digest"] = verified_manifest_digest
    if recorded_state == "VERIFIED":
        record["verified_model_identity"] = {
            "model_id": str(record.get("model_id") or ""),
            "repository_id": str(record.get("repository_id") or ""),
            "resolved_revision": str(record.get("resolved_revision") or "").lower(),
            "dtype": str(record.get("selected_dtype") or "float16").lower(),
            "manifest_digest": verified_manifest_digest,
            "verification_environment": dict(env),
        }
    else:
        record["verified_model_identity"] = {}
    binding = verification_binding_key(
        record, dtype=str(record.get("selected_dtype") or "float16"),
        gpu_profile=env, environment=env)
    record["verification_environment"] = env
    record["verification_timestamp"] = ts
    record["verification_level"] = level if recorded_state == "VERIFIED" else ""
    record["verification_binding"] = binding
    record["verification_state"] = recorded_state
    record["task_ready"] = False  # 由 task_usable 动态判断，禁止持久化静态 True 绕过
    summary = {
        "state": recorded_state, "level": level, "simulated": simulated,
        "execution_environment": env.get("execution_environment") or "",
        "offline_substitute": bool(env.get("offline_substitute")),
        "manifest_digest": verified_manifest_digest,
        "timestamp": ts, "error": str(result.get("error") or ""),
        "error_code": str(result.get("error_code") or ""),
        "metrics": dict(result.get("metrics") or {}),
        "output_preview": str(result.get("output_preview") or "")[:300],
        "environment": env,
        "minimal_inference": dict(result.get("minimal_inference") or {}),
        "checks": list(result.get("checks") or []),
        "attestation": env.get("attestation"),
    }
    history = list(record.get("verification_records") or [])
    history.append({"result_state": recorded_state, "timestamp": ts, "level": level,
                    "simulated": simulated, "environment": env,
                    "manifest_digest": verified_manifest_digest,
                    "metrics": summary["metrics"], "error": summary["error"],
                    "output_preview": summary["output_preview"]})
    record["verification_records"] = history[-20:]
    record["verification_summary"] = summary
    if recorded_state == "VERIFIED":
        record["last_error"] = ""
        record["last_sync_time"] = ts
    elif recorded_state in {"FAILED", "INCOMPATIBLE", "INSUFFICIENT_VRAM", "DEPENDENCY_MISSING"}:
        record["last_error"] = summary["error"] or ("模型加载验证未通过：" + recorded_state)
    return record


def invalidate_verification(record: dict[str, Any], reason: str) -> dict[str, Any]:
    """精度/关键环境/缓存变化使旧验证失效。"""
    previous = str(record.get("verification_state") or "UNVERIFIED")
    if previous == "VERIFIED":
        record["verification_state"] = "STALE"
    elif previous == "VERIFYING":
        record["verification_state"] = "STALE"
    record["verification_binding"] = ""
    record["verification_level"] = ""
    record["verified_manifest"] = []
    record["verified_manifest_digest"] = ""
    record["verified_model_identity"] = {}
    record["task_ready"] = False
    record["verification_stale_reason"] = _safe_text(reason, 300)
    if previous in {"VERIFIED", "STALE", "VERIFYING"}:
        record["last_error"] = "验证已过期：" + _safe_text(reason, 300)
    return record


def verification_is_current(record: Mapping[str, Any], *, runtime_mode: str | None = None,
                            environment: Mapping[str, Any] | None = None,
                            dtype: str | None = None) -> tuple[bool, str]:
    """检查验证状态是否匹配当前模型/精度/GPU/环境；返回 (是否有效, 原因)。"""
    state = str(record.get("verification_state") or "UNVERIFIED").upper()
    if state != "VERIFIED":
        return False, f"模型验证状态为 {state}，尚未通过加载验证。"
    summary = record.get("verification_summary") if isinstance(record.get("verification_summary"), dict) else {}
    env = record.get("verification_environment") if isinstance(record.get("verification_environment"), dict) else {}
    if not env:
        return False, "缺少验证环境记录，验证无效。"
    if str(env.get("mode") or "") != "live" and not env.get("simulated"):
        return False, "模拟环境验证记录必须显式标注 simulated。"
    level = str(record.get("verification_level") or "")
    attestation = str(env.get("attestation") or summary.get("attestation") or "")
    category = verification_category(env, level=level)
    mode_name = str(env.get("mode") or "").lower()
    if category == "invalid":
        if str(env.get("offline_substitute") is True) or "offline_substitute" in mode_name:
            return False, "离线替代环境验证记录标记不完整或伪造，不能视为有效验证。"
        if not env.get("simulated") and mode_name != "live":
            return False, "模拟环境验证记录必须显式标注 simulated。"
        if not env.get("simulated"):
            return False, "缺少真实验证证明，不能视为真实验证。"
        return False, "验证环境标记无效或自相矛盾，不能作为可用验证。"
    if category == "real" and (env.get("simulated") or level != "real" or attestation != REAL_VERIFICATION_ATTESTATION):
        return False, "缺少真实验证证明，不能视为真实验证。"
    if runtime_mode:
        mode = str(runtime_mode).lower()
        if mode == "live":
            if category != "real":
                return False, "离线模拟/离线替代验证不能用于真实云端任务；请在真实 GPU 环境重新验证。"
        elif mode in {"live_offline_substitute", "offline_substitute"}:
            if category != "offline_substitute":
                return False, "当前离线替代环境需要由离线替代路径产生的验证结果；不能沿用 Mock 或真实环境验证。"
        elif mode == "mock":
            if category != "simulated" or mode_name != "mock":
                return False, "验证环境与当前 Mock 运行环境不一致。"
        elif mode != "live":
            if category == "real":
                return False, "当前运行模式不是真实 live，不能使用真实验证记录。"
    if dtype and str(record.get("selected_dtype") or "") != str(dtype):
        return False, "推理精度变化使旧验证失效。"
    # 文件清单必须与登记的可信历史清单一致，且持久化已验证清单/身份完整。
    trusted_entries, trusted_digest = record_trusted_manifest(record)
    has_manifest_fields = bool(record.get("verified_manifest") or record.get("verified_manifest_digest")
                               or record.get("verified_model_identity"))
    if record.get("required_files") or has_manifest_fields:
        if trusted_entries is None:
            return False, "登记记录缺少可信文件清单或清单不完整，无法确认已验证模型身份。"
        stored_digest = str(record.get("verified_manifest_digest") or "").strip().lower()
        if stored_digest != trusted_digest:
            return False, "已验证文件清单摘要与登记的可信清单不一致，旧验证失效。"
        stored_manifest = normalize_manifest_entries(record.get("verified_manifest"), require_all_present=True)
        if stored_manifest is None or canonical_manifest_digest(stored_manifest) != stored_digest:
            return False, "已验证文件清单缺失或与摘要不一致，旧验证失效。"
        identity = record.get("verified_model_identity")
        if not isinstance(identity, Mapping):
            return False, "缺少已验证模型身份记录，旧验证失效。"
        if (str(identity.get("repository_id") or "").casefold() != str(record.get("repository_id") or "").casefold()
                or str(identity.get("resolved_revision") or "").lower()
                != str(record.get("resolved_revision") or "").lower()
                or str(identity.get("dtype") or "").lower()
                != str(dtype or record.get("selected_dtype") or "float16").lower()
                or str(identity.get("manifest_digest") or "").lower() != stored_digest):
            return False, "已验证模型身份（仓库/revision/精度/清单摘要）与登记不一致，旧验证失效。"
        if str(identity.get("model_id") or "") != str(record.get("model_id") or ""):
            return False, "已验证模型 ID 与登记不一致，旧验证失效。"
    stored_binding = str(record.get("verification_binding") or "")
    if not stored_binding:
        return False, "缺少验证绑定指纹。"
    if environment:
        expected = verification_binding_key(record, dtype=dtype or record.get("selected_dtype"),
                                             environment=environment)
        if stored_binding != expected:
            return False, "GPU/推理环境或精度已变化，旧验证失效。"
    else:
        # 至少核对记录的绑定与持久化的验证环境一致
        expected = verification_binding_key(record, dtype=dtype or record.get("selected_dtype"),
                                             environment=env)
        if stored_binding != expected:
            return False, "模型/精度/验证环境绑定不一致，旧验证失效。"
    return True, ""


def task_usable(record: Mapping[str, Any], *, runtime_mode: str = "mock",
                environment: Mapping[str, Any] | None = None,
                dtype: str | None = None) -> tuple[bool, str]:
    """判断登记模型是否可用于测试任务：启用、验证有效、兼容性不阻塞；模拟验证仅限 Mock 模式。"""
    if not record:
        return False, "模型记录不存在。"
    if not record.get("enabled", True):
        return False, "模型已停用。"
    compat_status = str(record.get("compatibility_state") or "UNKNOWN")
    if compat_status in {
        "INSUFFICIENT_VRAM", "UNSUPPORTED_ARCHITECTURE", "DEPENDENCY_MISSING",
        "REMOTE_CODE_REJECTED", "UNSAFE_WEIGHTS", "GATED_UNSUPPORTED", "PRIVATE_UNSUPPORTED",
        "CONTEXT_EXCEEDS_LIMIT", "UNKNOWN", "INSUFFICIENT_DISK",
    }:
        return False, f"兼容性预检未通过（{compat_status}）。"
    ok, reason = verification_is_current(record, runtime_mode=runtime_mode,
                                         environment=environment, dtype=dtype)
    if not ok:
        return False, reason
    return True, ""


class RegistryFileLock:
    """简单的跨进程锁文件（Windows/POSIX 通用；异常退出后可清理过期锁）。"""

    def __init__(self, path: Path, *, timeout: float = LOCK_TIMEOUT_SECONDS,
                 stale_seconds: float = LOCK_STALE_SECONDS):
        self.path = Path(path)
        self.timeout = timeout
        self.stale_seconds = stale_seconds
        self.acquired = False

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RegistryIOError(f"无法创建注册表锁目录（{type(exc).__name__}），请稍后重试。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR) from exc
        started_io = time.monotonic()
        deadline = started_io + max(0.0, float(self.timeout))
        io_deadline = min(deadline, started_io + LOCK_IO_RETRY_SECONDS)
        permission_retries = 0
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                try:
                    os.write(fd, f"{os.getpid()} {time.time()}".encode("ascii"))
                except BaseException:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    raise
                try:
                    os.close(fd)
                except OSError:
                    # 关闭失败时清理本次刚创建的锁文件，避免留下无主新鲜锁阻塞后续请求
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    raise
                self.acquired = True
                return
            except FileExistsError:
                now = time.monotonic()
                stale_removed = False
                age: float | None = None
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    age = None
                if age is not None and age > self.stale_seconds:
                    try:
                        self.path.unlink()
                        stale_removed = True
                    except OSError:
                        stale_removed = False
                if now >= deadline:
                    raise RegistryConflictError("注册表正被其他操作写入（获取锁超时），请稍后重试。",
                                                code="REGISTRY_LOCK_TIMEOUT", retryable=True)
                if not stale_removed:
                    time.sleep(min(0.02, max(0.0, deadline - now)))
            except PermissionError as exc:
                # Windows 上并发删除/重建锁文件时可短暂报 PermissionError（删除挂起/共享冲突）；
                # 在有限时间窗（且不超过总期限）内重试，持续失败后明确返回可重试 IO 错误，绝不无限循环。
                permission_retries += 1
                now = time.monotonic()
                if now >= io_deadline or now >= deadline:
                    raise RegistryIOError(f"无法创建注册表锁文件（{type(exc).__name__}），请稍后重试。",
                                          code="REGISTRY_IO_ERROR", retryable=True,
                                          state=RegistryReadState.IO_ERROR) from exc
                time.sleep(min(0.02, max(0.0, min(io_deadline, deadline) - now)))
            except OSError as exc:
                raise RegistryIOError(f"无法创建注册表锁文件（{type(exc).__name__}），请稍后重试。",
                                      code="REGISTRY_IO_ERROR", retryable=True,
                                      state=RegistryReadState.IO_ERROR) from exc

    def release(self) -> None:
        if self.acquired:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.acquired = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


class RegistryStore:
    """独立云端模型注册表持久化存储。"""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RegistryIOError("无法初始化注册表目录，请稍后重试。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR) from exc
        self.path = self.root / REGISTRY_DEFAULT_FILENAME
        self.backup_path = self.root / REGISTRY_BACKUP_FILENAME
        self.lock_path = self.root / REGISTRY_LOCK_FILENAME
        self.audit_path = self.root / REGISTRY_AUDIT_FILENAME
        self.quarantine_dir = self.root / "corrupt"
        self._thread_lock = threading.RLock()
        self.last_load_info: dict[str, Any] = {}

    # ---- 读取/校验 --------------------------------------------------------
    def empty_document(self) -> dict[str, Any]:
        now = _now()
        return {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "registry_version": REGISTRY_VERSION,
            "revision": 0,
            "created_at": now,
            "updated_at": now,
            "models": [],
        }

    def _classify_document(self, data: Any) -> tuple[str, str]:
        """区分内容结构非法（CORRUPT）与 schema 版本不受支持（UNSUPPORTED_SCHEMA）。"""
        if not isinstance(data, dict):
            return RegistryReadState.CORRUPT, "注册表根节点须为对象"
        raw_schema = data.get("schema_version")
        if raw_schema is None or (isinstance(raw_schema, str) and not raw_schema.strip()):
            return RegistryReadState.CORRUPT, "注册表缺少 schema_version"
        if not isinstance(raw_schema, str):
            return RegistryReadState.CORRUPT, "schema_version 字段须为字符串"
        schema = str(raw_schema)
        if schema not in SUPPORTED_REGISTRY_SCHEMAS:
            return RegistryReadState.UNSUPPORTED_SCHEMA, f"不支持的注册表 schema_version：{schema!r}"
        raw_revision = data.get("revision")
        if raw_revision is not None:
            if isinstance(raw_revision, bool) or not isinstance(raw_revision, int) or raw_revision < 0:
                return RegistryReadState.CORRUPT, "revision 字段须为非负整数"
        models = data.get("models")
        if not isinstance(models, list):
            return RegistryReadState.CORRUPT, "models 字段须为数组"
        seen_ids: set[str] = set()
        seen_keys: set[tuple[str, str]] = set()
        defaults = 0
        for index, item in enumerate(models):
            if not isinstance(item, dict):
                return RegistryReadState.CORRUPT, f"models[{index}] 须为对象"
            model_id = str(item.get("model_id") or "")
            repo = str(item.get("repository_id") or "")
            rev = str(item.get("resolved_revision") or "").lower()
            if not model_id or not repo or len(rev) != 40:
                return RegistryReadState.CORRUPT, f"models[{index}] 缺少 model_id/repository_id/固定 resolved_revision"
            if model_id in seen_ids:
                return RegistryReadState.CORRUPT, f"重复 model_id：{model_id}"
            key = (repo.casefold(), rev)
            if key in seen_keys:
                return RegistryReadState.CORRUPT, f"重复登记模型+revision：{repo}@{rev}"
            seen_ids.add(model_id)
            seen_keys.add(key)
            if item.get("is_default"):
                defaults += 1
        if defaults > 1:
            return RegistryReadState.CORRUPT, "存在多个默认模型"
        return RegistryReadState.READ_OK, ""

    def _validate_document(self, data: Any) -> tuple[bool, str]:
        state, message = self._classify_document(data)
        return state == RegistryReadState.READ_OK, message

    def _migrate_document(self, data: dict[str, Any]) -> dict[str, Any]:
        """旧 schema 迁移：补齐新字段默认值（保留已有登记）。"""
        doc = dict(data)
        if str(doc.get("schema_version") or "") != REGISTRY_SCHEMA_VERSION:
            doc["schema_version"] = REGISTRY_SCHEMA_VERSION
        doc.setdefault("registry_version", REGISTRY_VERSION)
        doc.setdefault("revision", len(doc.get("models") or []))
        now = _now()
        doc.setdefault("created_at", now)
        doc.setdefault("updated_at", now)
        fixed_models = []
        for item in doc.get("models") or []:
            rec = dict(item)
            rec.setdefault("schema_version", REGISTRY_SCHEMA_VERSION)
            rec.setdefault("provider", "huggingface")
            rec.setdefault("cache_state", "UNKNOWN")
            rec.setdefault("verification_state", "UNVERIFIED")
            rec.setdefault("verification_environment", {})
            rec.setdefault("verification_records", [])
            rec.setdefault("enabled", True)
            rec.setdefault("is_default", False)
            rec.setdefault("row_version", 1)
            rec.setdefault("created_at", now)
            rec.setdefault("updated_at", rec.get("created_at") or now)
            rec["cache_state"] = validate_cache_state(rec.get("cache_state"))
            rec["verification_state"] = validate_verification_state(rec.get("verification_state"))
            fixed_models.append(rec)
        doc["models"] = fixed_models
        return doc

    @staticmethod
    def _is_unsafe_stat(st: os.stat_result) -> bool:
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if isinstance(attrs, int) and attrs & reparse_flag:
            return True
        return not stat.S_ISREG(st.st_mode)

    @staticmethod
    def _file_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
        return (int(getattr(st, "st_dev", 0) or 0), int(getattr(st, "st_ino", 0) or 0),
                int(getattr(st, "st_size", 0) or 0), int(getattr(st, "st_mtime_ns", 0) or 0),
                int(getattr(st, "st_ctime_ns", 0) or 0))

    def _probe_once(self, path: Path) -> RegistryReadResult:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return RegistryReadResult(RegistryReadState.NOT_FOUND, message="文件不存在", cause="FileNotFoundError")
        except NotADirectoryError:
            return RegistryReadResult(RegistryReadState.UNSAFE_PATH,
                                      message="注册表路径包含非目录组件（不安全路径）", cause="NotADirectoryError")
        except OSError as exc:
            return RegistryReadResult(RegistryReadState.IO_ERROR,
                                      message=f"无法检查注册表文件状态（{type(exc).__name__}）",
                                      retryable=True, cause=type(exc).__name__)
        if self._is_unsafe_stat(st):
            return RegistryReadResult(RegistryReadState.UNSAFE_PATH,
                                      message="注册表路径是符号链接/重解析点/非普通文件（不安全路径）",
                                      cause="unsafe_stat")
        return RegistryReadResult(RegistryReadState.READ_OK)

    def _probe_file(self, path: Path) -> RegistryReadResult:
        """用 lstat 显式区分不存在、I/O 访问失败与不安全路径；不把状态检查异常当作不存在。

        单次 lstat 的 FileNotFoundError/临时 OSError 可能是过滤器/并发替换等瞬时现象，
        因此做有界重复探测：多次独立 lstat 均确认不存在才返回 NOT_FOUND；访问异常耗尽后
        返回可重试 IO_ERROR；不安全路径直接拒绝。
        """
        last: RegistryReadResult | None = None
        for attempt in range(1, REGISTRY_READ_RETRY_ATTEMPTS + 1):
            result = self._probe_once(path)
            if result.state == RegistryReadState.READ_OK:
                return result
            if result.state == RegistryReadState.UNSAFE_PATH:
                return result
            last = result
            if attempt < REGISTRY_READ_RETRY_ATTEMPTS:
                time.sleep(0.01 * attempt)
        assert last is not None
        if last.state == RegistryReadState.IO_ERROR:
            last.attempts = REGISTRY_READ_RETRY_ATTEMPTS
            last.retry_exhausted = True
            last.transient_failures = REGISTRY_READ_RETRY_ATTEMPTS
            last.retryable = True
            last.message = f"{last.message}，探测重试 {REGISTRY_READ_RETRY_ATTEMPTS} 次后仍失败"
        return last

    def _read_file(self, path: Path) -> RegistryReadResult:
        path = Path(path)
        probe = self._probe_file(path)
        if not probe.ok:
            return probe
        try:
            st_before = os.lstat(path)
        except FileNotFoundError:
            recheck = self._probe_file(path)
            if recheck.state == RegistryReadState.NOT_FOUND:
                return RegistryReadResult(RegistryReadState.NOT_FOUND, message="文件不存在", cause="FileNotFoundError")
            if recheck.state in {RegistryReadState.IO_ERROR, RegistryReadState.UNSAFE_PATH}:
                return recheck
            return RegistryReadResult(RegistryReadState.IO_ERROR,
                                      message="无法可靠确认注册表文件状态（读取前短暂状态变化）",
                                      retryable=True, attempts=1, transient_failures=1,
                                      cause="TransientFileNotFound")
        except NotADirectoryError:
            return RegistryReadResult(RegistryReadState.UNSAFE_PATH,
                                      message="注册表路径包含非目录组件（不安全路径）", cause="NotADirectoryError")
        except OSError as exc:
            return RegistryReadResult(RegistryReadState.IO_ERROR,
                                      message=f"无法检查注册表文件状态（{type(exc).__name__}）",
                                      retryable=True, attempts=1, transient_failures=1,
                                      cause=type(exc).__name__)
        attempts = 0
        transient_failures = 0
        last_message = ""
        last_cause = ""
        raw: str | None = None
        while attempts < REGISTRY_READ_RETRY_ATTEMPTS:
            attempts += 1
            raw = None
            unicode_error: UnicodeError | None = None
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                # 读取时报告不存在：立即用 lstat 复核，避免把“存在性检查/读取间状态变化”或
                # 短暂访问失败误当作确定不存在（后者会触发备份恢复并覆盖主文件）。
                recheck = self._probe_file(path)
                if recheck.state == RegistryReadState.NOT_FOUND:
                    return RegistryReadResult(RegistryReadState.NOT_FOUND, message="文件不存在（读取前被移除）",
                                              attempts=attempts, transient_failures=transient_failures,
                                              cause="FileNotFoundError")
                if recheck.state in {RegistryReadState.IO_ERROR, RegistryReadState.UNSAFE_PATH}:
                    return RegistryReadResult(recheck.state,
                                              message=f"读取失败后无法可靠复核文件状态：{recheck.message}",
                                              retryable=bool(recheck.retryable), attempts=attempts,
                                              retry_exhausted=bool(recheck.retry_exhausted),
                                              transient_failures=transient_failures + max(1, int(recheck.transient_failures)),
                                              cause=recheck.cause or "FileNotFoundError")
                last_message = "读取时短暂报告文件不存在，但复核时文件仍存在"
                last_cause = "TransientFileNotFound"
                transient_failures += 1
                raw = None
            except PermissionError as exc:
                last_message = f"暂时无法读取（{type(exc).__name__}/文件共享冲突）"
                last_cause = type(exc).__name__
                transient_failures += 1
                raw = None
            except UnicodeError as exc:
                # 不立即判损坏：先完成读取后身份/类型复核；并发非原子重写导致的半截解码
                # 会表现为身份变化，应重试为 IO_ERROR/UNSAFE_PATH，而不是隔离并回滚。
                unicode_error = exc
                raw = None
            except OSError as exc:
                last_message = f"暂时无法读取（{type(exc).__name__}）"
                last_cause = type(exc).__name__
                transient_failures += 1
                raw = None
            if unicode_error is not None or raw is not None:
                try:
                    st_after = os.lstat(path)
                except FileNotFoundError:
                    last_message = "读取期间文件被移除，读取结果不可信"
                    last_cause = "FileNotFoundErrorDuringRead"
                    transient_failures += 1
                    raw = None
                    unicode_error = None
                except OSError as exc:
                    last_message = f"读取后无法复核文件状态（{type(exc).__name__}）"
                    last_cause = type(exc).__name__
                    transient_failures += 1
                    raw = None
                    unicode_error = None
                else:
                    if self._is_unsafe_stat(st_after):
                        return RegistryReadResult(RegistryReadState.UNSAFE_PATH,
                                                  message="读取期间注册表路径变为符号链接/重解析点/非普通文件",
                                                  attempts=attempts, transient_failures=transient_failures,
                                                  cause="unsafe_stat_after_read")
                    if self._file_identity(st_after) != self._file_identity(st_before):
                        last_message = "读取期间注册表文件发生变化，读取结果不可信"
                        last_cause = "ConcurrentChange"
                        transient_failures += 1
                        raw = None
                        unicode_error = None
                        # 已观察到的新文件身份作为下一次读取前的基线；若后续读取稳定则允许正常恢复
                        st_before = st_after
                    elif unicode_error is not None:
                        return RegistryReadResult(RegistryReadState.CORRUPT,
                                                  message="注册表文件不是有效 UTF-8 文本",
                                                  attempts=attempts, transient_failures=transient_failures,
                                                  cause="UnicodeDecodeError")
                    else:
                        break
            if attempts < REGISTRY_READ_RETRY_ATTEMPTS:
                time.sleep(0.01 * attempts)
        if raw is None:
            return RegistryReadResult(
                RegistryReadState.IO_ERROR,
                message=f"{last_message or '暂时无法读取'}，重试 {attempts} 次后仍失败",
                retryable=True, attempts=attempts, retry_exhausted=True,
                transient_failures=max(1, transient_failures),
                cause=last_cause or "OSError")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            return RegistryReadResult(RegistryReadState.CORRUPT, message=f"JSON 解析失败：{exc}",
                                      attempts=attempts, transient_failures=transient_failures,
                                      cause=type(exc).__name__)
        state, message = self._classify_document(data)
        if state != RegistryReadState.READ_OK:
            return RegistryReadResult(state, message=message, attempts=attempts,
                                      transient_failures=transient_failures, cause=state)
        return RegistryReadResult(RegistryReadState.READ_OK, data=data, attempts=attempts,
                                  transient_failures=transient_failures, raw=raw)

    def _quarantine_corrupt(self, path: Path) -> str:
        """仅在已确证内容损坏时保留原始证据；返回相对路径，失败返回空字符串。

        使用已复核身份的稳定字节快照写入；相同损坏内容已有隔离副本时复用，避免重复加载时
        无界复制同一损坏文件占满磁盘。
        """
        try:
            stat_result = os.lstat(path)
            if self._is_unsafe_stat(stat_result):
                return ""
            source_bytes = path.read_bytes()
            st_after = os.lstat(path)
            if (self._is_unsafe_stat(st_after)
                    or self._file_identity(st_after) != self._file_identity(stat_result)):
                return ""
            qdir = self.quarantine_dir
            try:
                qst = os.lstat(qdir)
            except FileNotFoundError:
                qdir.mkdir(parents=True, exist_ok=True)
                qst = os.lstat(qdir)
            if stat.S_ISLNK(qst.st_mode):
                return ""
            attrs = getattr(qst, "st_file_attributes", 0)
            if isinstance(attrs, int) and attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return ""
            if not stat.S_ISDIR(qst.st_mode):
                return ""
            digest = hashlib.sha256(source_bytes).hexdigest()
            for existing in sorted(qdir.glob(f"{path.name}.corrupt.*.json")):
                try:
                    est = os.lstat(existing)
                    if self._is_unsafe_stat(est) or int(est.st_size) != len(source_bytes):
                        continue
                    if hashlib.sha256(existing.read_bytes()).hexdigest() == digest:
                        return str(existing.relative_to(self.root).as_posix())
                except OSError:
                    continue
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = qdir / f"{path.name}.corrupt.{stamp}.{uuid.uuid4().hex[:6]}.json"
            atomic_write_bytes(target, source_bytes)
            tst = os.lstat(target)
            if self._is_unsafe_stat(tst) or int(tst.st_size) != len(source_bytes):
                return ""
            return str(target.relative_to(self.root).as_posix())
        except OSError:
            return ""

    @staticmethod
    def _base_load_info() -> dict[str, Any]:
        return {
            "source": "", "state": "", "read_state": "", "backup_state": "",
            "recovered": False, "recovery_attempted": False, "recovery_succeeded": False,
            "quarantined": "", "quarantine_files": [], "warnings": [], "error": "",
            "error_code": "", "retryable": False, "initialized": False,
            "read_attempts": 0, "backup_read_attempts": 0,
            "transient_read_failures": 0, "retry_exhausted": False, "events": [],
        }

    @staticmethod
    def _note_events(info: dict[str, Any], *events: str) -> None:
        for event in events:
            if event and event not in info["events"]:
                info["events"].append(event)

    def _load_unlocked(self, *, recover: bool = True) -> dict[str, Any]:
        info = self._base_load_info()
        main = self._read_file(self.path)
        info["read_state"] = main.state
        info["read_attempts"] = int(main.attempts)
        info["transient_read_failures"] = int(main.transient_failures)
        info["retry_exhausted"] = bool(main.retry_exhausted)
        if main.ok and main.data is not None:
            info.update(source="main", state=RegistryReadState.READ_OK)
            self._note_events(info, "read_ok", "retry_recovered" if main.attempts > 1 else "")
            self.last_load_info = info
            return self._migrate_document(main.data)

        if main.state in {RegistryReadState.IO_ERROR, RegistryReadState.UNSUPPORTED_SCHEMA,
                          RegistryReadState.UNSAFE_PATH}:
            info.update(source="main", state=main.state, error=main.message,
                        error_code=READ_STATE_ERROR_CODES.get(main.state, "REGISTRY_READ_FAILED"),
                        retryable=bool(main.retryable), recovery_attempted=False)
            self._note_events(info, "read_io_error" if main.state == RegistryReadState.IO_ERROR else
                              ("unsupported_schema" if main.state == RegistryReadState.UNSUPPORTED_SCHEMA else "unsafe_path"),
                              "retry_exhausted" if main.retry_exhausted else "")
            if main.retry_exhausted:
                info["warnings"].append("注册表主文件暂时无法读取（重试耗尽）；保留主文件与备份，不隔离、不恢复旧备份。")
            elif main.state == RegistryReadState.UNSUPPORTED_SCHEMA:
                info["warnings"].append("注册表主文件 schema 版本不受支持；保留原始文件，不隔离、不恢复旧备份。")
            elif main.state == RegistryReadState.UNSAFE_PATH:
                info["warnings"].append("注册表主文件路径不安全（链接/重解析点/非普通文件）；拒绝读取与修改。")
            self.last_load_info = info
            raise _read_error_for(main, info=info)

        if main.state == RegistryReadState.NOT_FOUND:
            backup = self._read_file(self.backup_path)
            info["backup_state"] = backup.state
            info["backup_read_attempts"] = int(backup.attempts)
            if backup.ok and backup.data is not None:
                migrated = self._migrate_document(backup.data)
                info["recovery_attempted"] = True
                self._note_events(info, "main_not_found", "backup_valid", "retry_recovered" if backup.attempts > 1 else "")
                try:
                    atomic_write_json(self.path, migrated)
                except Exception as exc:  # noqa: BLE001
                    info.update(source="backup_restore", state=RegistryReadState.NOT_FOUND,
                                recovered=False, recovery_succeeded=False,
                                error=f"主注册表缺失，备份有效，但恢复写入失败（{type(exc).__name__}）",
                                error_code="REGISTRY_RECOVERY_FAILED", retryable=True)
                    info["warnings"].append("注册表主文件缺失且备份有效，但写回主文件失败；未覆盖任何有效数据，备份保持原样。")
                    self._note_events(info, "recovery_failed")
                    self.last_load_info = info
                    raise RegistryRecoveryError("注册表主文件缺失，备份有效但恢复写入失败；已保留备份与原始状态。",
                                                code="REGISTRY_RECOVERY_FAILED", retryable=True,
                                                state=RegistryReadState.NOT_FOUND, info=info) from exc
                info.update(source="backup_restore", state=RegistryReadState.READ_OK,
                            recovered=True, recovery_succeeded=True, error="", error_code="",
                            retryable=False)
                info["warnings"].append("注册表主文件缺失，已从备份恢复。")
                self._note_events(info, "backup_recovered")
                self.last_load_info = info
                return migrated
            if backup.state == RegistryReadState.NOT_FOUND:
                info.update(source="initialize", state=RegistryReadState.READ_OK, initialized=True,
                            error="", error_code="", retryable=False)
                self._note_events(info, "read_not_found", "initialized")
                self.last_load_info = info
                return self.empty_document()
            info.update(source="backup", state=backup.state, error=backup.message,
                        error_code=READ_STATE_ERROR_CODES.get(backup.state, "REGISTRY_READ_FAILED"),
                        retryable=bool(backup.retryable), recovery_attempted=False)
            self._note_events(info, "main_not_found", "backup_" + backup.state.lower())
            if backup.state == RegistryReadState.CORRUPT:
                if recover:
                    qb = self._quarantine_corrupt(self.backup_path)
                    if qb:
                        info["quarantined"] = qb
                        info["quarantine_files"].append(qb)
                        self._note_events(info, "backup_corrupt", "quarantined")
                    else:
                        self._note_events(info, "backup_corrupt", "quarantine_failed")
                info["warnings"].append("注册表主文件缺失且备份已确证损坏；保留原始证据，拒绝初始化空注册表。")
                self._note_events(info, "recovery_failed")
                self.last_load_info = info
                raise RegistryCorruptError("注册表主文件缺失且备份内容损坏，无法可靠恢复；未返回空注册表。",
                                            code="REGISTRY_CORRUPT", retryable=False,
                                            state=RegistryReadState.CORRUPT, info=info)
            if backup.state == RegistryReadState.IO_ERROR:
                info["warnings"].append("注册表主文件缺失且备份暂时无法读取；拒绝初始化空注册表，保留备份。")
                self.last_load_info = info
                raise RegistryIOError("注册表主文件缺失且备份暂时无法读取，无法确认注册表是否为空；未执行初始化。",
                                      code="REGISTRY_IO_ERROR", retryable=True,
                                      state=RegistryReadState.IO_ERROR, info=info)
            if backup.state == RegistryReadState.UNSUPPORTED_SCHEMA:
                info["warnings"].append("注册表主文件缺失且备份 schema 版本不受支持；保留原始文件，拒绝初始化。")
                self.last_load_info = info
                raise RegistryUnsupportedSchemaError("注册表主文件缺失且备份 schema 版本不受支持，拒绝初始化空注册表。",
                                                     code="REGISTRY_UNSUPPORTED_SCHEMA", retryable=False,
                                                     state=RegistryReadState.UNSUPPORTED_SCHEMA, info=info)
            info["warnings"].append("注册表主文件缺失且备份路径不安全；拒绝读取/初始化。")
            self.last_load_info = info
            raise RegistryUnsafePathError("注册表主文件缺失且备份路径不安全，拒绝读取或修改。",
                                          code="REGISTRY_UNSAFE_PATH", retryable=False,
                                          state=RegistryReadState.UNSAFE_PATH, info=info)

        # 仅此处进入确证内容损坏的恢复流程（主文件已成功读取但 JSON/结构非法）。
        info.update(source="main", state=RegistryReadState.CORRUPT, error=main.message,
                    error_code="REGISTRY_CORRUPT", retryable=False, recovery_attempted=bool(recover))
        self._note_events(info, "main_corrupt")
        if not recover:
            self.last_load_info = info
            raise RegistryCorruptError("注册表主文件内容损坏。", code="REGISTRY_CORRUPT",
                                       retryable=False, state=RegistryReadState.CORRUPT, info=info)
        q = self._quarantine_corrupt(self.path)
        if not q:
            info.update(error_code="REGISTRY_RECOVERY_FAILED", retryable=True,
                        error="注册表主文件已确证损坏，但保留隔离副本失败")
            info["warnings"].append("主注册表已确证损坏但隔离副本写入失败；为避免丢失原始证据未覆盖主文件、未恢复备份。")
            self._note_events(info, "quarantine_failed", "recovery_failed")
            self.last_load_info = info
            raise RegistryRecoveryError("注册表主文件损坏且无法保留隔离副本，未执行备份恢复。",
                                        code="REGISTRY_RECOVERY_FAILED", retryable=True,
                                        state=RegistryReadState.CORRUPT, info=info)
        info["quarantined"] = q
        info["quarantine_files"].append(q)
        self._note_events(info, "quarantined")

        backup = self._read_file(self.backup_path)
        info["backup_state"] = backup.state
        info["backup_read_attempts"] = int(backup.attempts)
        if backup.ok and backup.data is not None:
            migrated = self._migrate_document(backup.data)
            self._note_events(info, "backup_valid")
            try:
                atomic_write_json(self.path, migrated)
            except Exception as exc:  # noqa: BLE001
                info.update(source="backup", state=RegistryReadState.CORRUPT, recovered=False,
                            recovery_succeeded=False,
                            error=f"主注册表损坏，备份有效，但恢复写入失败（{type(exc).__name__}）",
                            error_code="REGISTRY_RECOVERY_FAILED", retryable=True)
                info["warnings"].append("主注册表损坏且备份有效，但写回主文件失败；损坏主文件与有效备份均保留。")
                self._note_events(info, "recovery_failed")
                self.last_load_info = info
                raise RegistryRecoveryError("注册表主文件损坏，备份有效但恢复写入失败；未覆盖有效备份。",
                                            code="REGISTRY_RECOVERY_FAILED", retryable=True,
                                            state=RegistryReadState.CORRUPT, info=info) from exc
            info.update(source="backup", state=RegistryReadState.READ_OK,
                        recovered=True, recovery_attempted=True, recovery_succeeded=True,
                        error="", error_code="", retryable=False)
            info["warnings"].append(f"注册表主文件损坏（{main.message}），已从有效备份恢复。")
            self._note_events(info, "backup_recovered")
            self.last_load_info = info
            return migrated
        if backup.state == RegistryReadState.NOT_FOUND:
            info.update(error_code="REGISTRY_CORRUPT", retryable=False,
                        error="注册表主文件内容损坏且备份不存在")
            info["warnings"].append("注册表主文件损坏且无备份；已保留损坏主文件与隔离副本，拒绝返回空注册表。")
            self._note_events(info, "backup_not_found", "recovery_failed")
            self.last_load_info = info
            raise RegistryCorruptError("注册表主文件内容损坏且无可用备份，无法可靠恢复。",
                                        code="REGISTRY_CORRUPT", retryable=False,
                                        state=RegistryReadState.CORRUPT, info=info)
        if backup.state == RegistryReadState.CORRUPT:
            if recover:
                qb = self._quarantine_corrupt(self.backup_path)
                if qb:
                    info["quarantine_files"].append(qb)
                    self._note_events(info, "backup_corrupt", "quarantined")
                else:
                    self._note_events(info, "backup_corrupt", "quarantine_failed")
            info.update(error_code="REGISTRY_CORRUPT", retryable=False,
                        error="注册表主文件与备份均已确证损坏")
            info["warnings"].append("注册表主文件与备份均已确证损坏；保留原始文件与隔离副本，拒绝返回空注册表。")
            self._note_events(info, "recovery_failed")
            self.last_load_info = info
            raise RegistryCorruptError("注册表主文件与备份均已损坏，无法可靠恢复；未返回空注册表。",
                                        code="REGISTRY_CORRUPT", retryable=False,
                                        state=RegistryReadState.CORRUPT, info=info)
        if backup.state == RegistryReadState.IO_ERROR:
            info.update(source="backup", state=backup.state,
                        error_code="REGISTRY_IO_ERROR", retryable=True, error=backup.message)
            info["warnings"].append("注册表主文件损坏，备份暂时无法读取；未使用未验证备份覆盖主文件。")
            self._note_events(info, "backup_io_error", "recovery_failed")
            self.last_load_info = info
            raise RegistryIOError("注册表主文件损坏且备份暂时无法读取，无法确认备份有效性；已保留原始文件。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR, info=info)
        if backup.state == RegistryReadState.UNSUPPORTED_SCHEMA:
            info.update(source="backup", state=backup.state,
                        error_code="REGISTRY_UNSUPPORTED_SCHEMA", retryable=False, error=backup.message)
            info["warnings"].append("注册表主文件损坏，备份 schema 版本不受支持；未覆盖主文件，未隔离备份。")
            self._note_events(info, "backup_unsupported_schema", "recovery_failed")
            self.last_load_info = info
            raise RegistryUnsupportedSchemaError("注册表主文件损坏且备份 schema 版本不受支持，无法可靠恢复。",
                                                  code="REGISTRY_UNSUPPORTED_SCHEMA", retryable=False,
                                                  state=RegistryReadState.UNSUPPORTED_SCHEMA, info=info)
        info.update(source="backup", state=backup.state,
                    error_code="REGISTRY_UNSAFE_PATH", retryable=False, error=backup.message)
        info["warnings"].append("注册表主文件损坏，备份路径不安全；未覆盖主文件，未使用备份。")
        self._note_events(info, "backup_unsafe_path", "recovery_failed")
        self.last_load_info = info
        raise RegistryUnsafePathError("注册表主文件损坏且备份路径不安全，无法可靠恢复。",
                                      code="REGISTRY_UNSAFE_PATH", retryable=False,
                                      state=RegistryReadState.UNSAFE_PATH, info=info)

    def load(self) -> dict[str, Any]:
        # 与写入事务保持同一加锁顺序（线程锁→文件锁），避免读到替换瞬间的半状态并触发误隔离/旧备份覆盖。
        with self._thread_lock:
            with RegistryFileLock(self.lock_path):
                return self._load_unlocked(recover=True)

    def _save_unlocked(self, doc: dict[str, Any]) -> dict[str, Any]:
        doc = self._migrate_document(dict(doc))
        # 写入前校验，拒绝把非法文档落盘
        ok, message = self._validate_document(doc)
        if not ok:
            raise RegistryValidationError(message)
        now = _now()
        doc["schema_version"] = REGISTRY_SCHEMA_VERSION
        doc["registry_version"] = REGISTRY_VERSION
        try:
            doc["revision"] = int(doc.get("revision") or 0) + 1
        except (TypeError, ValueError) as exc:
            raise RegistryValidationError("注册表 revision 字段非法，拒绝写入。") from exc
        doc["updated_at"] = now
        # 保存前重新确认当前主文件状态：仅有效主文件（或首次初始化缺失）允许继续写入，
        # 访问失败/不安全路径/不支持版本/内容损坏时中止事务，绝不基于不可信状态覆盖。
        current = self._read_file(self.path)
        if current.state == RegistryReadState.READ_OK:
            try:
                # 使用本次已成功读取并复核身份的快照内容写备份，避免再次读取产生额外竞态/失败点
                raw_snapshot = (current.raw if current.raw is not None
                                else self.path.read_bytes().decode("utf-8")).encode("utf-8")
                atomic_write_bytes(self.backup_path, raw_snapshot)
            except (OSError, UnicodeError) as exc:
                info = self._base_load_info()
                info.update(source="save", read_state=current.state, state=RegistryReadState.IO_ERROR,
                            error="保存前无法可靠写入注册表备份", retryable=True,
                            error_code="REGISTRY_IO_ERROR", read_attempts=int(current.attempts))
                self._note_events(info, "save_aborted_backup_io_error")
                info["warnings"].append("保存前刷新注册表备份失败；为避免丢失有效备份，未覆盖主文件，事务已中止。")
                self.last_load_info = info
                raise RegistryIOError("保存前无法可靠写入注册表备份，事务已中止；主文件未修改。",
                                      code="REGISTRY_IO_ERROR", retryable=True,
                                      state=RegistryReadState.IO_ERROR, info=info) from exc
        elif current.state != RegistryReadState.NOT_FOUND:
            info = self._base_load_info()
            info.update(read_state=current.state, backup_state="", state=current.state,
                        error=current.message, retryable=bool(current.retryable),
                        error_code=READ_STATE_ERROR_CODES.get(current.state, "REGISTRY_READ_FAILED"),
                        retry_exhausted=bool(current.retry_exhausted),
                        read_attempts=int(current.attempts),
                        transient_read_failures=int(current.transient_failures))
            self._note_events(info, "save_aborted_" + current.state.lower(),
                              "retry_exhausted" if current.retry_exhausted else "")
            self.last_load_info = info
            raise _read_error_for(current, "保存前无法可靠读取当前注册表主文件，事务已中止：" + current.message,
                                  info=info)
        try:
            atomic_write_json(self.path, doc)
        except OSError as exc:
            info = self._base_load_info()
            info.update(source="save", read_state=current.state, state=RegistryReadState.IO_ERROR,
                        error="写入注册表主文件失败", retryable=True,
                        error_code="REGISTRY_IO_ERROR", read_attempts=int(current.attempts))
            self._note_events(info, "save_aborted_write_io_error")
            info["warnings"].append("写入注册表主文件失败；未确认落盘，事务未提交，请稍后重试。")
            self.last_load_info = info
            raise RegistryIOError("写入注册表主文件失败，事务未提交；请稍后重试。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR, info=info) from exc
        return doc

    # ---- 事务修改 ---------------------------------------------------------
    def _tx(self, fn: Callable[[dict[str, Any]], Any], *, audit: Callable[[dict[str, Any], str | None], None] | None = None) -> Any:
        with self._thread_lock:
            lock = RegistryFileLock(self.lock_path)
            with lock:
                doc = self._load_unlocked(recover=True)
                load_info = dict(self.last_load_info)
                working = json.loads(json.dumps(doc, ensure_ascii=False))
                result, changed = fn(working)
                if changed:
                    saved = self._save_unlocked(working)
                    save_info = self._base_load_info()
                    save_info.update({
                        "source": "save", "state": RegistryReadState.READ_OK,
                        "read_state": load_info.get("read_state") or RegistryReadState.READ_OK,
                        "backup_state": load_info.get("backup_state") or "",
                        "recovered": bool(load_info.get("recovered")),
                        "recovery_attempted": bool(load_info.get("recovery_attempted")),
                        "recovery_succeeded": bool(load_info.get("recovery_succeeded")),
                        "quarantined": load_info.get("quarantined") or "",
                        "quarantine_files": list(load_info.get("quarantine_files") or []),
                        "warnings": list(load_info.get("warnings") or []),
                        "events": list(load_info.get("events") or []) + ["save_committed"],
                        "read_attempts": int(load_info.get("read_attempts") or 0),
                        "backup_read_attempts": int(load_info.get("backup_read_attempts") or 0),
                    })
                    save_info["revision"] = saved.get("revision")
                    self.last_load_info = save_info
                    if audit is not None:
                        audit(saved, result)
                return result

    def _find(self, doc: dict[str, Any], model_id: str) -> tuple[int, dict[str, Any] | None]:
        for index, item in enumerate(doc.get("models") or []):
            if str(item.get("model_id") or "") == str(model_id):
                return index, item
        return -1, None

    def _clear_default(self, doc: dict[str, Any], except_id: str = "") -> None:
        for item in doc.get("models") or []:
            if str(item.get("model_id") or "") != except_id:
                item["is_default"] = False

    # ---- 审计 -------------------------------------------------------------
    def append_audit(self, event: str, model_id: str, detail: Mapping[str, Any] | None = None,
                     *, actor: str = "") -> None:
        entry = {
            "timestamp": _now(),
            "event": str(event)[:80],
            "model_id": str(model_id)[:80],
            "actor": str(actor or "")[:80],
            "detail": sanitize_for_export(dict(detail or {})),
        }
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                audit_st = os.lstat(self.audit_path)
            except FileNotFoundError:
                audit_st = None
            if audit_st is not None and self._is_unsafe_stat(audit_st):
                return
            with self._thread_lock:
                with RegistryFileLock(self.lock_path):
                    with open(self.audit_path, "a", encoding="utf-8", newline="\n") as stream:
                        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
                        stream.flush()
                        try:
                            os.fsync(stream.fileno())
                        except OSError:
                            pass
        except (OSError, RegistryError):
            # 审计写入为提交后的尽力记录；读取/锁异常不得反向改变已提交事务的 API 结果
            pass

    def read_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        probe = self._probe_once(self.audit_path)
        if probe.state == RegistryReadState.NOT_FOUND:
            return rows
        if probe.state == RegistryReadState.IO_ERROR:
            raise RegistryIOError("无法读取注册表审计记录，请稍后重试。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR)
        if probe.state == RegistryReadState.UNSAFE_PATH:
            raise RegistryUnsafePathError("注册表审计路径不安全，拒绝读取。",
                                          code="REGISTRY_UNSAFE_PATH", retryable=False,
                                          state=RegistryReadState.UNSAFE_PATH)
        try:
            audit_text = self.audit_path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise RegistryIOError("无法读取注册表审计记录，请稍后重试。",
                                  code="REGISTRY_IO_ERROR", retryable=True,
                                  state=RegistryReadState.IO_ERROR) from exc
        for line in audit_text.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows[-max(1, int(limit)):]

    # ---- 查询 -------------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        return [dict(item) for item in (self.load().get("models") or [])]

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        _index, item = self._find(self.load(), model_id)
        return dict(item) if item is not None else None

    # ---- 登记 -------------------------------------------------------------
    def add_model(self, record: Mapping[str, Any], *, actor: str = "") -> dict[str, Any]:
        rec = dict(record or {})
        repo = str(rec.get("repository_id") or "").strip()
        rev = str(rec.get("resolved_revision") or "").strip().lower()
        if not repo or len(rev) != 40:
            raise RegistryValidationError("模型记录缺少 repository_id 或固定 resolved_revision。")
        expected_id = make_model_id(str(rec.get("provider") or "huggingface"), repo, rev)
        rec["model_id"] = expected_id
        rec["resolved_revision"] = rev
        rec.setdefault("row_version", 1)
        rec.setdefault("created_at", _now())
        rec["updated_at"] = _now()
        rec.setdefault("cache_state", "UNKNOWN")
        rec.setdefault("verification_state", "UNVERIFIED")
        rec.setdefault("enabled", True)
        rec.setdefault("is_default", False)
        if rec.get("is_default") and not rec.get("enabled"):
            raise RegistryValidationError("停用的模型不能设为默认模型。")

        def mutate(doc: dict[str, Any]):
            models = doc.setdefault("models", [])
            for item in models:
                if (str(item.get("repository_id") or "").casefold() == repo.casefold()
                        and str(item.get("resolved_revision") or "").lower() == rev):
                    raise RegistryConflictError(
                        f"模型 {repo} @ {rev} 已登记（model_id={item.get('model_id')}），禁止重复登记。",
                        existing_model_id=str(item.get("model_id") or ""), code="DUPLICATE_MODEL")
            if rec.get("is_default"):
                self._clear_default(doc)
            models.append(rec)
            return dict(rec), True

        return self._tx(mutate)

    # ---- 编辑 -------------------------------------------------------------
    def update_model(self, model_id: str, updates: Mapping[str, Any], *,
                     expected_row_version: int | None = None, actor: str = "") -> dict[str, Any]:
        updates = dict(updates or {})
        for key in updates:
            if key in IMMUTABLE_RECORD_FIELDS or key in {"model_id", "repository_id", "resolved_revision", "created_at"}:
                raise RegistryValidationError(f"字段 {key} 不可修改（模型来源与固定 revision 必须保持不变）。")
            if key not in MUTABLE_RECORD_FIELDS:
                raise RegistryValidationError(f"不允许修改字段：{key}")

        def mutate(doc: dict[str, Any]):
            index, item = self._find(doc, model_id)
            if item is None:
                raise RegistryNotFoundError(f"找不到模型登记：{model_id}")
            if expected_row_version is not None and int(item.get("row_version") or 1) != int(expected_row_version):
                raise RegistryConflictError(
                    f"模型记录已被其他操作修改（当前版本 {item.get('row_version')}，期望 {expected_row_version}），请刷新后重试。",
                    code="ROW_VERSION_CONFLICT")
            merged = dict(item)
            merged.update(updates)
            if "cache_state" in updates:
                merged["cache_state"] = validate_cache_state(updates["cache_state"])
            if "verification_state" in updates:
                merged["verification_state"] = validate_verification_state(updates["verification_state"])
            if merged.get("is_default") and not merged.get("enabled", True):
                raise RegistryValidationError("停用的模型不能设为默认模型。")
            if updates.get("is_default") is True:
                self._clear_default(doc, except_id=model_id)
            merged["row_version"] = int(item.get("row_version") or 1) + 1
            merged["updated_at"] = _now()
            doc["models"][index] = merged
            return dict(merged), True

        result = self._tx(mutate)
        self.append_audit("update", model_id, {"fields": sorted(updates.keys())}, actor=actor)
        return result

    def set_default(self, model_id: str, *, actor: str = "") -> dict[str, Any]:
        def mutate(doc: dict[str, Any]):
            index, item = self._find(doc, model_id)
            if item is None:
                raise RegistryNotFoundError(f"找不到模型登记：{model_id}")
            if not item.get("enabled", True):
                raise RegistryValidationError("停用的模型不能设为默认模型。")
            self._clear_default(doc)
            updated = dict(item)
            updated["is_default"] = True
            updated["row_version"] = int(item.get("row_version") or 1) + 1
            updated["updated_at"] = _now()
            doc["models"][index] = updated
            return dict(updated), True

        result = self._tx(mutate)
        self.append_audit("set_default", model_id, {}, actor=actor)
        return result

    # ---- 移除本地登记 ------------------------------------------------------
    def remove_model(self, model_id: str, *, default_strategy: str = "",
                     actor: str = "") -> dict[str, Any]:
        strategy = str(default_strategy or "").strip().lower()

        def mutate(doc: dict[str, Any]):
            index, item = self._find(doc, model_id)
            if item is None:
                raise RegistryNotFoundError(f"找不到模型登记：{model_id}")
            was_default = bool(item.get("is_default"))
            default_after: dict[str, Any] | None = None
            if was_default:
                if strategy not in {"promote_next", "clear"}:
                    raise RegistryDefaultPolicyError(
                        "该模型当前为默认模型：移除前必须明确选择默认模型处理策略（promote_next=指定下一个启用模型为默认，clear=暂时不设默认）。")
            doc["models"].pop(index)
            if was_default:
                if strategy == "promote_next":
                    remaining = [m for m in doc.get("models") or [] if m.get("enabled", True)]
                    remaining.sort(key=lambda m: (str(m.get("created_at") or ""), str(m.get("model_id") or "")))
                    if remaining:
                        chosen = remaining[0]
                        for m in doc.get("models") or []:
                            m["is_default"] = str(m.get("model_id")) == str(chosen.get("model_id"))
                        chosen["row_version"] = int(chosen.get("row_version") or 1) + 1
                        chosen["updated_at"] = _now()
                        default_after = {"model_id": chosen.get("model_id"),
                                         "display_name": chosen.get("display_name")}
                # clear: 所有 is_default 保持 false
            return {
                "removed": dict(item), "was_default": was_default,
                "default_strategy": strategy or ("none" if not was_default else ""),
                "default_after": default_after,
            }, True

        result = self._tx(mutate)
        self.append_audit("remove_registration", model_id, {
            "repository_id": result["removed"].get("repository_id"),
            "resolved_revision": result["removed"].get("resolved_revision"),
            "was_default": result["was_default"],
            "default_strategy": result["default_strategy"],
            "default_after": result["default_after"],
            "cloud_cache_preserved": True,
        }, actor=actor)
        return result

    # ---- 导出/导入（不含凭据） ---------------------------------------------
    def export_manifest(self) -> dict[str, Any]:
        doc = self.load()
        models = []
        for item in doc.get("models") or []:
            cleaned = sanitize_for_export(item)
            cleaned.pop("verification_records", None)
            models.append(cleaned)
        return {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "registry_version": REGISTRY_VERSION,
            "exported_at": _now(),
            "contains_credentials": False,
            "models": models,
        }

    def import_manifest(self, manifest: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        if not isinstance(manifest, Mapping) or not isinstance(manifest.get("models"), list):
            raise RegistryValidationError("导入清单格式无效：缺少 models 数组。")
        incoming = list(manifest.get("models") or [])
        outcome: dict[str, Any] = {"added": [], "skipped_duplicates": [], "errors": [], "dry_run": bool(dry_run)}

        def mutate(doc: dict[str, Any]):
            models = doc.setdefault("models", [])
            for raw in incoming:
                if not isinstance(raw, Mapping):
                    outcome["errors"].append("清单条目不是对象")
                    continue
                repo = str(raw.get("repository_id") or "")
                rev = str(raw.get("resolved_revision") or "").lower()
                if not repo or len(rev) != 40 or _extract_secret_like(dict(raw)):
                    outcome["errors"].append(f"条目缺少有效仓库/固定 revision 或包含凭据类字段：{repo or '?'}")
                    continue
                duplicate = next((m for m in models
                                  if str(m.get("repository_id") or "").casefold() == repo.casefold()
                                  and str(m.get("resolved_revision") or "").lower() == rev), None)
                if duplicate is not None:
                    outcome["skipped_duplicates"].append({"repository_id": repo, "resolved_revision": rev,
                                                          "existing_model_id": duplicate.get("model_id")})
                    continue
                cleaned = sanitize_for_export(dict(raw))
                cleaned["model_id"] = make_model_id(str(cleaned.get("provider") or "huggingface"), repo, rev)
                cleaned["resolved_revision"] = rev
                cleaned["row_version"] = 1
                cleaned["is_default"] = False  # 导入不改变现有默认模型
                cleaned.setdefault("enabled", True)
                cleaned.setdefault("verification_state", "UNVERIFIED")
                cleaned.setdefault("cache_state", "UNKNOWN")
                cleaned.setdefault("created_at", _now())
                cleaned["updated_at"] = _now()
                if not dry_run:
                    models.append(cleaned)
                outcome["added"].append(cleaned["model_id"])
            return outcome, (not dry_run and bool(outcome["added"]))

        result = self._tx(mutate)
        if not dry_run and result.get("added"):
            self.append_audit("import_manifest", "", {"added": result["added"]})
        return result
