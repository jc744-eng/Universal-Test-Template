"""Bridge layer（v3.3）：连接 Web 后端与 Baseline_Template_v3.6 核心服务（utt 包）。

约定：
- 所有模型调用走 utt.model_lab.call_model（预算预检、错误分类、有限重试、调用记录、模糊失败不自动重发）；
- Notebook/CLI/Web 共用 utt.practice 的生成、改进稿构造、终评归档与离线恢复；
- 本机认证须明确选择；临时输入密钥优先于环境变量；Web 后端绝不调用 getpass；
- 配置继承与单变量审计由 utt.config_schema 统一计算；
- 写入使用原子写；返回前统一脱敏，密钥不进入日志、实验 JSON、ZIP 或前端响应。
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .config import (
    ACCESS_TOKEN,
    DATA_DIR,
    DEFAULT_PORT,
    DEFAULT_RUNS_DIR,
    FRONTEND_DIST,
    JOBS_LOGS_DIR,
    MAX_COMPRESSION_RATIO,
    MAX_MODEL_REPLY_BYTES,
    MAX_SINGLE_FILE_BYTES,
    MAX_UNCOMPRESSED_BYTES,
    MAX_UPLOAD_BYTES,
    MAX_ZIP_FILES,
    MODEL_PRESETS_FILE,
    SERVER_MODE,
    TEMPLATE_DIR,
    UPLOADS_DIR,
    discover_preset_runs_dirs,
    ensure_workspace_active,
    history_lock,
    _project_identity,
    check_workspace_project,
    project_runs_dir,
    resolve_runs_dir,
    validate_local_project_path,
)
from .jobs import job_manager, kill_process_tree
from . import aup_service  # noqa: E402

import project_runner as runner  # noqa: E402
import run_experiment as rexp  # noqa: E402
from utt import aup_settings as utt_aup_settings  # noqa: E402
from utt import aup_status as utt_aup_status  # noqa: E402
from utt import aup_timing as utt_aup_timing  # noqa: E402
from utt import cancel as utt_cancel  # noqa: E402
from utt import cloud_import  # noqa: E402
from utt import cloud_model_registry as cm_registry  # noqa: E402
from utt import config_schema as cs  # noqa: E402
from utt import coverage_contribution as coverage  # noqa: E402
from utt import cross_platform  # noqa: E402
from utt import hardware_probe  # noqa: E402
from utt import languages as langs  # noqa: E402
from utt import model_lab as ml  # noqa: E402
from utt import practice as upractice  # noqa: E402
from utt import comparability, round_review  # noqa: E402
from utt import sanitize as san  # noqa: E402
from utt.errors import ConfigError, ModelCallError, ModelOutputError, PromptBudgetError  # noqa: E402
from utt.storage import atomic_write_bytes, atomic_write_json, atomic_write_text  # noqa: E402
from . import comparison_export
from . import experiment_organization as organization

_INITIAL_MAX_MODEL_REPLY_BYTES = int(MAX_MODEL_REPLY_BYTES)


def _effective_max_reply_bytes() -> int:
    """读取当前生效的模型回复大小限制（支持测试/部署动态修改 backend.config 或本模块常量）。"""
    current = int(MAX_MODEL_REPLY_BYTES)
    if current != _INITIAL_MAX_MODEL_REPLY_BYTES:
        return current
    try:
        from . import config as _config
        cfg_value = getattr(_config, "MAX_MODEL_REPLY_BYTES", None)
        if cfg_value is not None and int(cfg_value) != _INITIAL_MAX_MODEL_REPLY_BYTES:
            return int(cfg_value)
    except Exception:
        pass
    env_bytes = os.getenv("UTT_MAX_MODEL_REPLY_BYTES", "").strip()
    if env_bytes:
        try:
            value = int(env_bytes)
            if value > 0:
                return value
        except ValueError:
            pass
    env_mb = os.getenv("UTT_MAX_MODEL_REPLY_MB", "").strip()
    if env_mb:
        try:
            mb = float(env_mb)
            if mb > 0:
                return max(1, int(mb * 1024 * 1024))
        except ValueError:
            pass
    return current


def _read_json_record(path: Path) -> dict[str, Any]:
    """读取 JSON 并保留读取状态；不把缺失/损坏/非对象折叠成正常空对象。"""
    try:
        record = runner.read_json_with_status(path)
        if isinstance(record, dict):
            return record
    except Exception as exc:  # noqa: BLE001 - 记录读取失败原因供诊断
        return {"path": str(path), "status": "unreadable", "exists": True,
                "readable": False, "valid": False, "data": None,
                "reason": f"读取失败：{type(exc).__name__}: {exc}"}
    return {"path": str(path), "status": "unreadable", "exists": False,
            "readable": False, "valid": False, "data": None,
            "reason": "无法识别的 JSON 读取状态"}


def _safe_read_json(path: Path) -> dict[str, Any]:
    record = _read_json_record(path)
    data = record.get("data") if record.get("status") == "valid" else None
    return data if isinstance(data, dict) else {}


def _read_json_meta(record: dict[str, Any] | None) -> dict[str, Any]:
    return runner.json_read_metadata(record)


def _safe_read_list(path: Path) -> list[Any]:
    if not path.is_file():
        return []
    try:
        data = runner.read_json(path)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _safe_read_text(path: Path, limit: int = 400_000) -> str:
    if not path.is_file():
        return ""
    try:
        with open(runner.long_path(path), "r", encoding="utf-8-sig", errors="replace") as stream:
            return stream.read(limit)
    except Exception:
        try:
            return path.read_text(encoding="utf-8-sig", errors="replace")[:limit]
        except Exception:
            return ""


def execution_scope(value):
    return value if value in ("all", "generated_only") else None


def execution_scope_label(value):
    return {"generated_only": "仅生成文件", "all": "按项目命令"}.get(execution_scope(value), "范围未核实")


def _sanitize_for_api(value):
    """返回给前端之前脱敏/移除敏感键（只读结构，不写盘）。"""
    return san.strip_secrets(value)


def _tool_info() -> dict[str, Any]:
    return langs.tool_snapshot()


def get_environment_info() -> dict[str, Any]:
    fp = runner.template_fingerprint()
    snapshot = _tool_info()
    tools = snapshot["available"]
    versions = snapshot["versions"]
    upload_dirs = [p for p in UPLOADS_DIR.iterdir() if p.is_dir()] if UPLOADS_DIR.is_dir() else []
    uploads_bytes = sum(f.stat().st_size for d in upload_dirs for f in d.rglob("*") if f.is_file())
    presets = get_presets()["presets"]
    return {
        "template_version": fp.get("version", getattr(runner, "TEMPLATE_VERSION", "3.5.4")),
        "template_sha256": fp.get("sha256", "")[:16],
        "generation_drafts": True,
        "template_dir": str(TEMPLATE_DIR),
        "python_version": sys.version.split()[0],
        "tools": tools,
        "tool_versions": versions,
        "tool_status": snapshot["status"],
        "windows_long_paths": runner.windows_long_paths_enabled(),
        "effective_path_limit": runner.effective_path_limit(),
        "server_mode": SERVER_MODE,
        "auth_required": bool(ACCESS_TOKEN),
        "default_port": DEFAULT_PORT,
        "data_dir": str(DATA_DIR),
        "uploads_count": len(upload_dirs),
        "uploads_size_mb": round(uploads_bytes / (1024 * 1024), 2),
        "preset_runs_dirs": discover_preset_runs_dirs(),
        "capability_matrix": langs.capability_matrix(tools),
        "model_presets": presets,
        "limits": {
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "max_uncompressed_mb": MAX_UNCOMPRESSED_BYTES // (1024 * 1024),
            "max_zip_files": MAX_ZIP_FILES,
            "max_single_file_mb": MAX_SINGLE_FILE_BYTES // (1024 * 1024),
        },
    }


_uploads_lock = threading.Lock()


def submit_project_job(project_dir: str, **job):
    """Protect the whole upload, even when the project is nested in its ZIP."""
    root = UPLOADS_DIR.resolve()
    project = Path(project_dir).expanduser().resolve()
    if not project.is_relative_to(root):
        check_workspace_project(project_dir, job["runs_dir"], bind=True)
        return job_manager.submit(**job)
    # No gap between validating the uploaded folder and registering the job.
    with _uploads_lock:
        if project == root or not project.is_dir():
            raise ValueError("上传项目已清理或不可用，请重新上传。")
        owner = root / project.relative_to(root).parts[0]
        job["meta"] = {**job.get("meta", {}), "upload_key": _project_identity(str(owner))}
        check_workspace_project(project_dir, job["runs_dir"], bind=True)
        return job_manager.submit(**job)


def cleanup_uploads() -> dict[str, Any]:
    removed = freed = protected = 0
    with _uploads_lock:
        busy = {(job.get("meta") or {}).get("upload_key") for job in job_manager.blocking_jobs()}
        if UPLOADS_DIR.is_dir():
            for d in list(UPLOADS_DIR.iterdir()):
                if d.is_dir() and not runner._is_link_like(d) and not d.is_symlink():
                    if _project_identity(str(d)) in busy:
                        protected += 1
                        continue
                    freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                    runner.remove_tree(d)
                    removed += 1
    return {"removed": removed, "protected": protected, "freed_mb": round(freed / (1024 * 1024), 2)}


# ---------------------------------------------------------------------------
# 项目扫描与安全上传
# ---------------------------------------------------------------------------

def scan_project_dir(project_path: str) -> dict[str, Any]:
    p = validate_local_project_path(project_path)
    framework, test_dirs, test_cmd, module_roots = runner.detect_build(p)
    inventory = runner.inspect_project(p, exclude=runner.SCAN_EXCLUDE)
    files = []
    for rel, rec in sorted((inventory.get("files") or {}).items()):
        files.append({
            "path": rel,
            "language": rec.get("language", ""),
            "lines": rec.get("lines", 0),
            "symbols": [s.get("name", "") for s in (rec.get("symbols") or [])[:8]],
        })
    language_info = langs.detect_project_languages(p, framework=framework, inventory=inventory)
    return {
        "project_dir": str(p),
        "project_key": _project_identity(str(p)),
        "project_name": p.name,
        "framework": framework or "",
        "framework_label": framework or "未自动识别（可手动填写框架与测试命令）",
        "test_dirs": test_dirs or [],
        "module_roots": module_roots or [],
        "test_command_preview": test_cmd or [],
        "file_count": len(files),
        "files": files,
        "languages": language_info,
        "capabilities": language_info.get("capabilities") or [],
        "missing_tools": language_info.get("missing_tools") or [],
        "mutation_tool_hint": language_info.get("mutation_tool_hint") or "",
        "coverage_tool_hint": language_info.get("coverage_tool_hint") or "",
        "build_tools": language_info.get("build_tools") or [],
        "tool_versions": language_info["tool_versions"],
        "unverified_tools": language_info["unverified_tools"],
        "dependency_manifest": runner.dependency_manifest(p),
    }


def _zip_member_name(info: zipfile.ZipInfo) -> str:
    raw = info.filename
    if "\x00" in raw:
        raise ValueError("压缩包包含非法文件名（NUL 字符）。")
    name = raw.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValueError(f"压缩包包含绝对路径条目：{raw!r}")
    parts = [part for part in name.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise ValueError(f"压缩包包含路径穿越条目：{raw!r}")
    return "/".join(parts)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return bool(mode) and stat.S_ISLNK(mode)


def extract_uploaded_project(zip_bytes: bytes, filename: str) -> dict[str, Any]:
    with _uploads_lock:
        return _extract_uploaded_project(zip_bytes, filename)


def _extract_uploaded_project(zip_bytes: bytes, filename: str) -> dict[str, Any]:
    if len(zip_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(f"压缩包不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB。")
    if zip_bytes[:4] != b"PK\x03\x04" and zip_bytes[:4] != b"PK\x05\x06":
        raise ValueError("上传文件不是有效的 ZIP 压缩包。")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as probe:
            probe.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise ValueError("上传文件不是有效的 ZIP 压缩包（文件损坏或被截断）。") from exc
    stem = Path(filename or "project").stem
    clean = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in stem)[:24] or "project"
    target = UPLOADS_DIR / f"{clean}_{uuid.uuid4().hex[:6]}"
    target.mkdir(parents=True, exist_ok=False)
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_FILES:
                raise ValueError(f"压缩包文件条目过多（{len(infos)} > {MAX_ZIP_FILES}）。")
            total_declared = sum(max(0, info.file_size) for info in infos if not info.is_dir())
            if total_declared > MAX_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"压缩包解压后总大小超过限制（{total_declared / 1024 / 1024:.1f}MB > "
                    f"{MAX_UNCOMPRESSED_BYTES // (1024 * 1024)}MB）。")
            seen: set[str] = set()
            written_total = 0
            for info in infos:
                rel = _zip_member_name(info)
                if not rel:
                    continue
                if info.is_dir():
                    continue
                if _is_symlink(info):
                    raise ValueError(f"压缩包不允许包含符号链接条目：{info.filename!r}")
                lowered = rel.casefold()
                if lowered in seen:
                    raise ValueError(f"压缩包包含重复路径：{rel!r}")
                seen.add(lowered)
                top = rel.split("/", 1)[0]
                if top == "__MACOSX" or rel.endswith("/.DS_Store"):
                    continue
                if info.file_size > MAX_SINGLE_FILE_BYTES:
                    raise ValueError(f"单个文件超过大小限制：{rel}")
                if info.file_size > 1024 * 1024 and info.compress_size > 0:
                    ratio = info.file_size / max(1, info.compress_size)
                    if ratio > MAX_COMPRESSION_RATIO:
                        raise ValueError(f"压缩包条目压缩比异常（疑似 ZIP 炸弹）：{rel} ({ratio:.0f}:1)")
                parts = rel.split("/")
                if any(part in {".git", "node_modules", "__pycache__"} for part in parts):
                    continue
                dest = (target / rel).resolve()
                if target.resolve() not in dest.parents:
                    raise ValueError(f"解压目标越界：{rel}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as source, open(runner.long_path(dest), "wb") as sink:
                    while True:
                        chunk = source.read(1024 * 256)
                        if not chunk:
                            break
                        written_total += len(chunk)
                        if written_total > MAX_UNCOMPRESSED_BYTES:
                            raise ValueError("解压后的实际总大小超过限制，已中止。")
                        sink.write(chunk)
        entries = [p for p in target.iterdir() if p.name != "__MACOSX"]
        project_root = entries[0] if len(entries) == 1 and entries[0].is_dir() else target
        result = scan_project_dir(str(project_root))
        result["upload_dir"] = str(project_root)
        return result
    except Exception:
        try:
            runner.remove_tree(target)
        except Exception:
            pass
        raise


# ---------------------------------------------------------------------------
# 模型预设、本地模型发现、配置预检与继承预览
# ---------------------------------------------------------------------------

EXAMPLE_ENDPOINT_MESSAGE = "这是文档示例地址，请填写服务商提供的接口地址和模型 ID。"


def is_example_endpoint(endpoint: Any) -> bool:
    """Only match reserved documentation domains, never profile IDs or labels."""
    try:
        host = (urlsplit(str(endpoint or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False  # the regular URL validator handles malformed inputs
    return any(host == domain or host.endswith("." + domain)
               for domain in ("example", "example.com", "example.net", "example.org"))


def get_presets() -> dict[str, Any]:
    presets = [item for item in ml.load_model_presets(MODEL_PRESETS_FILE)
               if not is_example_endpoint(item.get("endpoint"))]
    return {"presets": presets, "source": str(MODEL_PRESETS_FILE)}


def discover_local_models(endpoint: str = "", *, inspect_model: str = "", protocol: str = "ollama") -> dict[str, Any]:
    from utt.local_catalog import discover
    return discover(endpoint, protocol, inspect_model=inspect_model)


def _selected_preset(payload):
    preset_id = str(payload.get("model_preset") or payload.get("preset") or "").strip()
    if not preset_id:
        return None
    presets = get_presets()["presets"]
    preset = next((p for p in presets if p["id"] == preset_id), None)
    if preset is None:
        raise ConfigError(f"未知的模型预设：{preset_id}")
    return preset


def _apply_preset(payload: dict[str, Any]) -> dict[str, Any]:
    preset = _selected_preset(payload)
    if not preset:
        return dict(payload)
    return _merge_preset(payload, preset, defer_credentials=False)


def _request_endpoint(payload, mode):
    """Resolve both spellings before applying any preset or binding its credential."""
    field = "local_endpoint" if mode == "local" else "api_endpoint"
    generic = str(payload.get("endpoint") or "").strip()
    specific = str(payload.get(field) or "").strip()
    if generic and specific and generic != specific:
        raise ConfigError(f"endpoint 与 {field} 指向不同地址，请只指定一个模型服务。")
    return generic or specific


def _merge_preset(payload, preset, *, defer_credentials):
    merged = dict(payload)
    if preset["model_mode"] == "local":
        merged.setdefault("local_protocol", preset.get("local_protocol"))
        merged.setdefault("api_auth", preset.get("api_auth","none"))
    if preset["model_mode"] == "api":
        merged.setdefault("api_protocol", preset.get("api_protocol"))
        merged.setdefault("api_mapping", preset.get("api_mapping"))
        if preset.get("api_headers") is not None:
            merged.setdefault("api_headers", dict(preset.get("api_headers")))
        merged.setdefault("api_auth", preset.get("api_auth", "bearer"))
    if not str(merged.get("model_mode") or "").strip():
        merged["model_mode"] = preset["model_mode"]
    if not str(merged.get("model") or "").strip():
        merged["model"] = preset.get("model") or ""
    mode = str(merged["model_mode"]).strip().lower()
    target = ""
    if mode in ("api", "local"):
        target = _request_endpoint(payload, mode)
        if not target and mode == preset["model_mode"]:
            target = preset.get("endpoint") or ""
        if target:
            merged["local_endpoint" if mode == "local" else "api_endpoint"] = target
    if not defer_credentials:
        merged.setdefault("api_key_env", cs.preset_credential(preset, dict(merged, endpoint=target)))
    if str(merged.get("api_key_env") or "").strip():
        policy_error = san.credential_env_policy_error(merged.get("api_key_env"))
        if policy_error:
            raise ConfigError("模型预设包含不允许的认证环境变量：" + policy_error)
        merged["api_key_env"] = str(merged.get("api_key_env")).strip()
    for key in ("max_tokens", "temperature", "context_window"):
        if merged.get(key) is None and preset.get(key) is not None:
            merged[key] = preset[key]
    return merged


def _merge_requirements(payload: dict[str, Any], base: str = "") -> tuple[str, dict[str, Any]]:
    """合并需求正文与需求文件；返回最终需求文本与来源记录。"""
    raw_text = str(payload.get("requirements") or "").strip()
    text = raw_text or str(base or "").strip()
    req_file = str(payload.get("requirements_file") or "").strip()
    sources: dict[str, Any] = {
        "requirements_text_present": bool(raw_text),
        "requirements_file": req_file,
        "requirements_file_used": False,
        "requirements_file_path": "",
        "requirements_file_chars": 0,
        "requirements_file_sha256": "",
    }
    if req_file:
        candidate = Path(req_file).expanduser().resolve()
        if SERVER_MODE and (candidate != UPLOADS_DIR and UPLOADS_DIR not in candidate.parents):
            raise ValueError("服务器模式下需求文件必须位于上传项目目录内。")
        if not candidate.is_file():
            raise ValueError(f"找不到需求文件：{candidate}")
        file_text = runner.read_source(candidate)[0].strip()
        text = (file_text + "\n" + text).strip()
        sources.update({
            "requirements_file_used": True,
            "requirements_file_path": str(candidate),
            "requirements_file_chars": len(file_text),
            "requirements_file_sha256": hashlib.sha256(file_text.encode("utf-8")).hexdigest(),
        })
    sources["effective_chars"] = len(text)
    return text, sources


def _read_requirements_text(payload: dict[str, Any], base: str = "") -> str:
    return _merge_requirements(payload, base)[0]


def _normalize_endpoint(endpoint: str) -> str:
    raw = str(endpoint or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ConfigError("模型接口地址须为 http/https 完整 URL。")
    return parsed._replace(path=parsed.path.rstrip("/")).geturl()


def _collect_explicit_overrides(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """收集显式覆盖：overrides 字典优先，其次顶层可继承字段（保留 ""/0/False/[]）。"""
    raw = dict(payload.get("overrides") or {})
    explicit_unknown = sorted(k for k in raw if k not in cs.INHERITABLE_KEYS)
    auto_fields = set(payload.get("_auto_fields") or [])
    for key in cs.INHERITABLE_KEYS:
        if key in raw or key in auto_fields:
            continue
        if key not in payload:
            continue
        value = payload[key]
        if value is None:
            continue
        raw[key] = value
    if "endpoint" not in raw:
        mode = str(raw.get("model_mode") or payload.get("model_mode") or "api").strip().lower()
        endpoint = payload.get("endpoint")
        if endpoint is None:
            endpoint = payload.get("local_endpoint") if mode == "local" else payload.get("api_endpoint")
        if endpoint is not None and str(endpoint).strip() != "":
            raw["endpoint"] = endpoint
    clean = {key: value for key, value in raw.items() if key in cs.INHERITABLE_KEYS}
    return clean, explicit_unknown


def _v35_flag(value: Any, default: bool, *, present: bool = False, name: str = "v35 修复开关") -> bool:
    if not present and value is None:
        return default
    if type(value) is bool:
        return value
    raise ConfigError(f"{name} 必须为严格 JSON 布尔值（true/false），不接受 null、字符串或数字。")


def _strict_optional_bool(mapping: Mapping[str, Any], key: str, default: bool, *, allow_none: bool = True) -> bool:
    if key not in mapping:
        return default
    val = mapping[key]
    if val is None and allow_none:
        return default
    if type(val) is bool:
        return val
    raise ConfigError(f"{key} 必须为严格 JSON 布尔值（true/false）。")


def _v35_repair_settings(effective: Mapping[str, Any], mode: str) -> dict[str, Any]:
    """默认仅确定性修复。额外的推理必须由本次提交显式开启。"""
    enabled = _v35_flag(
        effective.get("v35_repair_enabled"), True,
        present=("v35_repair_enabled" in effective and effective.get("v35_repair_enabled") is not None),
        name="v35_repair_enabled",
    )
    deterministic = _v35_flag(
        effective.get("v35_deterministic_repair"), True,
        present=("v35_deterministic_repair" in effective and effective.get("v35_deterministic_repair") is not None),
        name="v35_deterministic_repair",
    )
    assertion_repair = _v35_flag(
        effective.get("v35_model_repair_assertion_failures"), False,
        present=("v35_model_repair_assertion_failures" in effective and effective.get("v35_model_repair_assertion_failures") is not None),
        name="v35_model_repair_assertion_failures",
    )
    raw_rounds = effective.get("v35_model_repair_rounds")
    if raw_rounds is None:
        rounds = 0
    elif type(raw_rounds) is int:
        rounds = raw_rounds
    elif isinstance(raw_rounds, str) and raw_rounds.strip().isdigit():
        rounds = int(raw_rounds.strip())
    else:
        raise ConfigError("v35_model_repair_rounds 须为 0..3 的整数。")
    if not 0 <= rounds <= 3:
        raise ConfigError("v35_model_repair_rounds 须为 0..3 的整数（默认 0，硬上限 3）。")
    if mode == "aup" or effective.get("draft_only") or not enabled:
        # AUP 云端单轮会话不自动启动第二次收费推理；确定性修复仍执行。
        rounds_effective = 0
    else:
        rounds_effective = rounds
    raw_time = effective.get("v35_repair_time_budget_seconds")
    if raw_time is None:
        time_budget = 600.0
    elif isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool) and math.isfinite(float(raw_time)) and float(raw_time) > 0:
        time_budget = float(raw_time)
    else:
        raise ConfigError("v35_repair_time_budget_seconds 须为正数。")
    raw_tokens = effective.get("v35_repair_token_budget")
    if raw_tokens is None:
        token_budget = 16384
    elif type(raw_tokens) is int and raw_tokens > 0:
        token_budget = raw_tokens
    else:
        raise ConfigError("v35_repair_token_budget 须为正整数。")
    return {"v35_repair_enabled": enabled, "v35_deterministic_repair": deterministic,
            "v35_model_repair_assertion_failures": assertion_repair,
            "v35_model_repair_rounds": rounds_effective,
            "v35_model_repair_rounds_requested": rounds,
            "v35_model_repair_rounds_note": (
                "AUP 云端单轮任务不自动重新启动收费实例进行模型修复；仅执行零成本确定性修复。"
                if mode == "aup" and rounds > 0 else ""),
            "v35_repair_time_budget_seconds": time_budget,
            "v35_repair_token_budget": token_budget}


_AUP_STRICT_BOOL_KEYS = frozenset({
    "aup_allow_model_download", "aup_auto_shutdown", "aup_auto_restart", "aup_do_sample",
})


def _collect_aup_fields(payload: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else {}
    for key in utt_aup_settings.AUP_KEYS:
        if key in payload and (payload.get(key) is not None or key in _AUP_STRICT_BOOL_KEYS):
            fields[key] = payload[key]
        elif key in overrides and (overrides.get(key) is not None or key in _AUP_STRICT_BOOL_KEYS):
            fields[key] = overrides[key]
    return fields


def _aup_allowed_models() -> list[dict[str, Any]]:
    """由后端从本地云端模型注册表读取已验证动态模型白名单（不信任前端）。"""
    try:
        from . import cloud_model_service  # noqa: WPS433
        return cloud_model_service.task_allowlist_for_validation()
    except Exception:  # noqa: BLE001
        return []


def _registered_approval(state):
    """Tie a website confirmation to the same locally verified model, not only its name."""
    if state.get("aup_transport") == "attended_session":
        bound = [state.get(k) for k in ("aup_session_id", "model", "aup_model_revision", "aup_dtype")]
        return hashlib.sha256(json.dumps(bound, ensure_ascii=False).encode("utf-8")).hexdigest()
    snapshot = state.get("aup_model_snapshot") or {}
    if snapshot.get("source") != "cloud_model_registry":
        return None
    bound = {k: snapshot.get(k) for k in (
        "model_id", "repository_id", "resolved_revision", "selected_dtype",
        "verified_manifest_digest", "verification_binding", "verification_timestamp",
        "verification_simulated", "verification_execution_environment", "verification_level",
        "context_limit", "max_new_tokens", "max_prompt_chars", "recommended_context_length")}
    encoded = json.dumps(bound, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _aup_dynamic_model_snapshot(checks: Mapping[str, Any]) -> dict[str, Any]:
    """读取当次固定模型配置快照并在正式校验/启动时复核下载与验证状态。

    v3.5.0：显式动态选择（aup_model_id / aup_model_source=cloud_model_registry / aup_model_key=registry:*）
    优先按注册表 model_id 取可信快照 —— 即使仓库/revision/精度与历史固定 Qwen 基线一致也绝不回退旧版路径；
    显式旧版选择（legacy:qwen / legacy_baseline）与未提供显式标记且三元组等于历史基线时保留旧版兼容行为。
    """
    model = str(checks.get("model") or "").strip() or str(checks.get("aup_model_name") or "").strip()
    revision = str(checks.get("aup_model_revision") or "").strip().lower()
    dtype = str(checks.get("aup_dtype") or "").strip().lower()
    model_id = str(checks.get("aup_model_id") or "").strip()
    source = str(checks.get("aup_model_source") or "").strip().lower()
    model_key = str(checks.get("aup_model_key") or "").strip()
    if model_key == "legacy:qwen":
        source = "legacy_baseline"
    elif model_key.startswith("registry:") and not model_id:
        model_id = model_key.split(":", 1)[1].strip()
    explicit_dynamic = source in {"cloud_model_registry", "registry", "dynamic", "aup_registry_verified"} or bool(model_id)
    explicit_legacy = source in {"legacy_baseline", "legacy"} and not explicit_dynamic
    legacy_triple = (model == utt_aup_settings.VERIFIED_MODEL_NAME
                     and revision == utt_aup_settings.VERIFIED_MODEL_REVISION.lower()
                     and dtype == utt_aup_settings.VERIFIED_DTYPE)
    legacy_snapshot = {
        "source": "historical_verified_baseline", "model_id": "",
        "display_name": "Qwen2.5-Coder-7B-Instruct（历史固定基线）",
        "provider": "huggingface", "repository_id": utt_aup_settings.VERIFIED_MODEL_NAME,
        "resolved_revision": utt_aup_settings.VERIFIED_MODEL_REVISION,
        "selected_dtype": utt_aup_settings.VERIFIED_DTYPE,
        "verification_level": "historical_baseline",
        "verification_environment": {"mode": "historical_reference", "simulated": True,
                                     "gpu_selection": utt_aup_settings.VERIFIED_GPU_SELECTION,
                                     "gpu_name": utt_aup_settings.VERIFIED_GPU_NAME},
        "verification_state": "VERIFIED", "legacy": True,
        "selection_source": "legacy_baseline",
    }
    if explicit_legacy:
        if not legacy_triple:
            raise ConfigError("显式选择旧版固定模型时仅支持已真实验证的历史基线三元组"
                              f"（{utt_aup_settings.VERIFIED_MODEL_NAME} @ {utt_aup_settings.VERIFIED_MODEL_REVISION} / "
                              f"{utt_aup_settings.VERIFIED_DTYPE}）。")
        return legacy_snapshot
    try:
        from . import cloud_model_service  # noqa: WPS433
    except Exception:  # noqa: BLE001
        cloud_model_service = None  # type: ignore[assignment]
    if cloud_model_service is not None:
        try:
            snapshot = cloud_model_service.task_model_snapshot(
                model, revision, dtype, model_id=model_id,
                model_source="cloud_model_registry" if explicit_dynamic else "")
        except Exception as exc:  # noqa: BLE001
            if explicit_dynamic or not legacy_triple:
                # 动态登记模型依赖注册表；读取失败必须 fail-closed，不能当作“无快照”继续启动流程
                raise ValueError("无法读取动态模型可信快照，拒绝启动云端任务：" +
                                 san.redact_text(str(exc))[:200]) from exc
            snapshot = None
        if snapshot:
            if explicit_dynamic and str(snapshot.get("source") or "") != "cloud_model_registry":
                raise ConfigError("显式选择了动态云端模型，但未取得云端模型管理中心的可信验证快照；拒绝启动。")
            if explicit_dynamic and snapshot.get("model_id") != model_id:
                raise ConfigError("动态模型可信快照的 model_id 与所选模型不一致，拒绝启动。")
            if explicit_dynamic:
                snapshot = {**snapshot, "selection_source": "cloud_model_registry"}
            return snapshot
    if explicit_dynamic:
        raise ConfigError(
            "显式选择的动态云端模型未在云端模型管理中心登记、未通过加载验证或已失效；"
            "请先在“云端模型管理”完成下载与加载验证，或改选历史固定基线 legacy:qwen。")
    if legacy_triple:
        return legacy_snapshot
    return {}


def _verify_cloud_ready(checks):
    # 启动/校验时复核动态模型：登记仍存在、验证绑定有效、实际缓存完整（后端独立保护）。
    try:
        from . import cloud_model_service  # noqa: WPS433
        ready_ok, ready_error = cloud_model_service.verify_task_model_ready(
            checks["model"], checks.get("aup_model_revision"), checks.get("aup_dtype"),
            model_id=str(checks.get("aup_model_id") or ""),
            model_source=str(checks.get("aup_model_source") or ""))
    except cm_registry.RegistryError as exc:
        raise ConfigError("无法读取云端模型注册表，拒绝启动云端 GPU：" +
                          san.redact_text(str(exc))[:200]) from exc
    except Exception as exc:  # noqa: BLE001
        # fail-closed：启动前复核异常（包括注册表读取/恢复失败）不得视为通过
        raise ConfigError("动态模型启动前复核异常，拒绝启动云端 GPU：" +
                          san.redact_text(str(exc))[:200]) from exc
    if not ready_ok:
        raise ConfigError(ready_error or "动态云端模型未通过启动前复核，后端拒绝启动云端 GPU。")


def _selected_target_unit(resolved_selection, raw_selection, raw_ctx_budget):
    r_targets = list(resolved_selection.get("targets") or [])
    if len(r_targets) == 1:
        rt = r_targets[0]
        return {
            "target_kind": rt.get("kind") or rt.get("target_kind") or "file",
            "target": rt.get("target") or rt.get("file") or "",
            "symbol": rt.get("symbol") or "",
            "parent_class": rt.get("parent_class") or "",
            "line": rt.get("line"),
            "end_line": rt.get("end_line"),
            "span": rt.get("span"),
            "budget_tokens": raw_ctx_budget,
        }
    elif isinstance(raw_selection, Mapping) and str(raw_selection.get("kind") or "") in {"whole_project", "module", "directory"}:
        return {
            "target_kind": str(raw_selection.get("kind")),
            "target": str(raw_selection.get("value") or "."),
            "symbol": "",
            "budget_tokens": raw_ctx_budget,
        }


def _list_or_default(value, default):
    if value is None:
        return list(default)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    raise ConfigError("列表字段须为数组或 null。")


def _test_directories(value, detected):
    if value is None or value == "":
        value = detected or ["tests"]
    dirs = [value] if isinstance(value, str) else list(value)
    for directory in dirs:
        runner.relative_path(directory)
    return dirs


def _prompt_limit(payload):
    value = payload.get("max_prompt_chars")
    if value is None:
        return 60000
    if type(value) is not int or value <= 0:
        raise ConfigError("max_prompt_chars 必须为正整数。")
    return value


def _use_attended_aup(payload: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    from . import attended
    sess = attended.active_inference_session()
    explicit = (str(payload.get("aup_transport") or "").strip().lower() == "attended_session"
                or str(payload.get("aup_model_source") or "").strip().lower() == "attended_session")
    legacy_explicit = (str(payload.get("aup_model_source") or "").strip().lower() in
                       {"cloud_model_registry", "registry", "dynamic", "aup_registry_verified", "legacy_baseline", "legacy"}
                       or str(payload.get("aup_model_key") or "").startswith(("registry:", "legacy:")))
    if explicit:
        return True, sess
    if sess.get("ready") and not legacy_explicit and not aup_service.readiness().get("ready"):
        return True, sess
    return False, sess


def check_attended_version(expected, sess):
    commit = str(expected.get("aup_model_revision") or "").strip()
    if re.fullmatch(r"[a-fA-F0-9]{40,64}", commit) and commit.lower() != str(sess.get("commit") or "").lower():
        raise ConfigError(f"当前云端模型的提交版本已变化，请加载原版本 {commit} 后重试，或重新建立基线。")
    dtype = expected.get("aup_dtype")
    if dtype and dtype != sess.get("dtype"):
        raise ConfigError(f"当前云端模型精度与所选配置不一致，请加载 {dtype} 后重试，或重新建立基线。")


def _build_aup_request_config(payload: dict[str, Any], *, validate: bool = True) -> dict[str, Any]:
    use_attended, sess = _use_attended_aup(payload)
    if use_attended:
        if validate and not sess.get("ready"):
            raise ConfigError("AUP 云端推理会话尚未就绪：请先在「云端模型管理」连接本人 AUP 并加载模型。")
        model = str(payload.get("model") or payload.get("aup_model_name") or sess.get("repo") or "").strip()
        if validate and sess.get("repo") and model and model != sess.get("repo"):
            raise ConfigError(f"当前已加载的云端模型为 {sess.get('repo')}，与请求的 {model} 不一致。")
        if validate:
            check_attended_version(payload, sess)
        model = model or str(sess.get("repo") or "")
        max_new = payload.get("max_tokens")
        if max_new is None:
            max_new = payload.get("aup_max_new_tokens")
        if max_new is None:
            max_new = 2048
        temp_val = payload.get("temperature")
        if temp_val is None:
            temp_val = payload.get("aup_temperature")
        temp = float(temp_val if temp_val is not None else 0.7)
        ctx_limit = int(sess.get("context_limit") or 8192)
        ctx_win = payload.get("context_window")
        if ctx_win is None:
            ctx_win = ctx_limit
        commit = str(sess.get("commit") or payload.get("aup_model_revision") or "")
        dtype = str(sess.get("dtype") or payload.get("aup_dtype") or "bfloat16")
        boot_card = sess.get("boot_card") if isinstance(sess.get("boot_card"), Mapping) else {}
        gpu_sel = " / ".join(x for x in (
            str(boot_card.get("resource") or "").strip(),
            str(boot_card.get("accelerator") or "").strip(),
        ) if x) or str(sess.get("device") or "")
        boot_minutes = sess.get("boot_minutes")
        session_id = str(sess.get("session_id") or "")
        settings = {
            "model_mode": "aup",
            "aup_transport": "attended_session",
            "aup_session_id": session_id,
            "model": model,
            "endpoint": "",
            "api_key_env": "",
            "_model_api_key": "",
            "temperature": temp,
            "max_tokens": max_new,
            "max_prompt_chars": _prompt_limit(payload),
            "api_timeout": int(payload.get("api_timeout") if payload.get("api_timeout") is not None else 450),
            "context_depth": int(payload.get("context_depth") if payload.get("context_depth") is not None else 1),
            "context_window": int(ctx_win),
            "aup_context_limit": ctx_limit,
            "model_retries": 0,
            "retry_ambiguous": False,
            "retry_invalid_reply": False,
            "stream": False,
            "defect_limit": int(payload.get("defect_limit") if payload.get("defect_limit") is not None else 20),
            "defect_seed": int(payload.get("defect_seed") if payload.get("defect_seed") is not None else 0),
            "requirements_mode": str(payload.get("requirements_mode") or "spec"),
            "model_tag": str(payload.get("model_tag") or "").strip(),
            "variant": str(payload.get("variant") or "P1-Base").strip(),
            "design_id": str(payload.get("design_id") or "").strip(),
            "design_role": str(payload.get("design_role") or "baseline").strip(),
            "pair_id": str(payload.get("pair_id") or "").strip(),
            "expected_n": int(payload.get("expected_n") or 0),
            "aup_model_name": model,
            "aup_model_revision": commit,
            "aup_dtype": dtype,
            "aup_gpu_selection": gpu_sel or None,
            "aup_gpu_count": 1,
            "aup_runtime_minutes": int(boot_minutes) if isinstance(boot_minutes, int) and boot_minutes > 0 else None,
            "aup_batch_mode": str(payload.get("aup_batch_mode") or "merged"),
            "aup_model_source": "attended_session",
            "aup_model_id": ("attended:" + commit[:12]) if commit else "attended:session",
            "aup_auto_shutdown": False,
            "aup_auto_restart": False,
        }
        if validate:
            report = ml.validate_model_configuration(settings)
            if report["errors"]:
                raise ConfigError("AUP 云端会话配置无效：" + "；".join(report["errors"]))
        return settings
    raw_fields = _collect_aup_fields(payload)
    raw_fields["context_window"] = payload.get("context_window")
    raw_fields["max_prompt_chars"] = payload.get("max_prompt_chars")
    allowed = _aup_allowed_models()
    errors, warnings, norm = utt_aup_settings.validate_aup_settings(raw_fields, allowed_models=allowed)
    if validate and errors:
        raise ConfigError("AUP 模型配置无效：" + "；".join(errors))
    model = str(payload.get("model") or "").strip() or str(norm.get("aup_model_name") or "")
    settings = {
        "model_mode": "aup",
        "model": model,
        "endpoint": "",
        "api_key_env": "",
        "_model_api_key": "",
        "temperature": float(norm.get("aup_temperature") if norm.get("aup_temperature") is not None else 0.7),
        "max_tokens": int(norm.get("aup_max_new_tokens") or 4096),
        "max_prompt_chars": _prompt_limit(payload),
        "api_timeout": int(payload.get("api_timeout") if payload.get("api_timeout") is not None else 900),
        "context_depth": int(payload.get("context_depth") if payload.get("context_depth") is not None else 1),
        "context_window": payload.get("context_window"),
        "model_retries": 0,
        "retry_ambiguous": False,
        "retry_invalid_reply": False,
        "stream": False,
        "defect_limit": int(payload.get("defect_limit") if payload.get("defect_limit") is not None else 20),
        "defect_seed": int(payload.get("defect_seed") if payload.get("defect_seed") is not None else 0),
        "requirements_mode": str(payload.get("requirements_mode") or "spec"),
        "model_tag": str(payload.get("model_tag") or "").strip(),
        "variant": str(payload.get("variant") or "P1-Base").strip(),
        "design_id": str(payload.get("design_id") or "").strip(),
        "design_role": str(payload.get("design_role") or "baseline").strip(),
        "pair_id": str(payload.get("pair_id") or "").strip(),
        "expected_n": int(payload.get("expected_n") or 0),
    }
    for key in utt_aup_settings.AUP_KEYS:
        settings[key] = norm.get(key)
    if validate:
        report = ml.validate_model_configuration(settings, allowed_aup_models=allowed)
        errs = list(report["errors"])
        if errs:
            raise ConfigError("AUP 模型配置无效：" + "；".join(errs))
    return settings


def build_request_config(payload: dict[str, Any], *, allow_missing_auth: bool = False,
                         validate: bool = True) -> dict[str, Any]:
    """把 Web 请求转换为规范化设置（不创建目录、不访问网络）。"""
    payload = _apply_preset(payload)
    mode = str(payload.get("model_mode") or "api").strip().lower()
    if mode not in {"local", "api", "aup"} and validate:
        raise ConfigError("model_mode 只能是 local、api 或 aup。")
    if mode == "aup":
        return _build_aup_request_config(payload, validate=validate)
    endpoint = _request_endpoint(payload, mode)
    if is_example_endpoint(endpoint):
        raise ConfigError(EXAMPLE_ENDPOINT_MESSAGE)
    api_proto = payload.get("api_protocol") if mode == "api" else None
    native_ext = api_proto in ("anthropic-messages", "gemini-generate-content")
    if endpoint and mode == "api" and payload.get("api_mapping") is None and not native_ext:
        endpoint = _normalize_endpoint(endpoint)
    if mode == "api" and payload.get("api_mapping") is None and payload.get("context_window") is None:
        limits = ml.provider_limits(endpoint, str(payload.get("model") or ""), protocol=api_proto)
        if limits:
            payload = {**payload, "context_window": limits["context_limit"]}
    api_key_env = str(payload.get("api_key_env") or "").strip()
    inline_key = str(payload.get("api_key") or "").strip()
    settings = {
        "model_mode": mode,
        "model": str(payload.get("model") or "").strip(),
        "endpoint": endpoint,
        "api_key_env": api_key_env,
        "local_protocol": payload.get("local_protocol") if mode == "local" else None,
        "api_protocol": api_proto,
        "api_policy": payload.get("api_policy"),
        "api_mapping": payload.get("api_mapping"),
        "api_headers": payload.get("api_headers") if mode == "api" else None,
        "disable_thinking": payload.get("disable_thinking", False),
        "api_auth": payload.get("api_auth", "none" if mode == "local" else "bearer"),
        "_model_api_key": inline_key,
        "temperature": float(payload.get("temperature") if payload.get("temperature") is not None else 0),
        "max_tokens": int(payload.get("max_tokens") if payload.get("max_tokens") is not None else 4096),
        "max_prompt_chars": _prompt_limit(payload),
        "api_timeout": int(payload.get("api_timeout") if payload.get("api_timeout") is not None else 900),
        "context_depth": int(payload.get("context_depth") if payload.get("context_depth") is not None else 1),
        "context_window": payload.get("context_window"),
        "model_retries": int(payload.get("model_retries") if payload.get("model_retries") is not None else (0 if mode=="local" else 2)),
        "retry_ambiguous": (_strict_optional_bool(payload, "retry_ambiguous", False)
                            if validate else bool(payload.get("retry_ambiguous") if payload.get("retry_ambiguous") is not None else False)),
        "retry_invalid_reply": _strict_optional_bool(payload, "retry_invalid_reply", True),
        "stream": (_strict_optional_bool(payload, "stream", False if native_ext else True)
                   if validate else bool(payload.get("stream") if payload.get("stream") is not None else (not native_ext))),
        "defect_limit": int(payload.get("defect_limit") if payload.get("defect_limit") is not None else 20),
        "defect_seed": int(payload.get("defect_seed") if payload.get("defect_seed") is not None else 0),
        "requirements_mode": str(payload.get("requirements_mode") or "spec"),
        "model_tag": str(payload.get("model_tag") or "").strip(),
        "variant": str(payload.get("variant") or "P1-Base").strip(),
        "design_id": str(payload.get("design_id") or "").strip(),
        "design_role": str(payload.get("design_role") or "baseline").strip(),
        "pair_id": str(payload.get("pair_id") or "").strip(),
        "expected_n": int(payload.get("expected_n") or 0),
    }
    if validate:
        report = ml.validate_model_configuration(settings)
        errs = list(report["errors"])
        if allow_missing_auth:
            errs = [item for item in errs if not item.startswith("未设置认证环境变量")]
        if errs:
            raise ConfigError("模型配置无效：" + "；".join(errs))
        if mode=="api" and settings.get("api_mapping") is None and not native_ext and endpoint and not endpoint.rstrip("/").endswith("/chat/completions"):
            raise ConfigError("模型接口地址应以 /chat/completions 结尾。")
    return settings


def _baseline_dir_from_ref(baseline_ref: str, runs_dir_str: str | None) -> Path:
    ref = str(baseline_ref or "").strip()
    if not ref:
        raise ValueError("缺少基线实验。")
    candidate = Path(ref).expanduser()
    if candidate.is_dir():
        resolved = candidate.resolve()
        if SERVER_MODE and resolved != DATA_DIR and DATA_DIR not in resolved.parents:
            raise ValueError("服务器模式下基线实验必须位于受控 DATA_DIR 内。")
        return resolved
    return _resolve_experiment_dir(runs_dir_str, ref)


def baseline_digest(raw):
    data = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str).encode("utf8")
    return hashlib.sha256(data).hexdigest()


def _baseline_info(baseline_dir: Path, baseline_raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": baseline_dir.name,
        "path": str(baseline_dir),
        "role": cs.classify_baseline_role(baseline_raw),
        "variant": baseline_raw.get("variant") or "",
        "model": baseline_raw.get("model") or "",
        "model_mode": cs.normalize_settings(baseline_raw).get("model_mode"),
        "design_role": baseline_raw.get("design_role") or "",
        "has_attempt": _latest_attempt_dir(baseline_dir) is not None,
    }


def _diff_payload(diff: dict[str, Any]) -> dict[str, Any]:
    return {
        "rows": diff["rows"],
        "changed_rows": diff.get("changed_rows", [row for row in diff["rows"] if row.get("changed")]),
        "changed_primary": diff["changed_primary"],
        "changed_primary_labels": diff["changed_primary_labels"],
        "changed_run_control": diff.get("changed_run_control", []),
        "changed_run_control_labels": diff.get("changed_run_control_labels", []),
        "changed_derived": diff.get("changed_derived", []),
        "changed_metadata": diff.get("changed_metadata", []),
        "changed_metadata_labels": diff.get("changed_metadata_labels", []),
        "changed_behavior": diff.get("changed_behavior", diff["changed_primary"]),
        "unknown_baseline_fields": diff.get("unknown_baseline_fields", []),
        "warnings": diff["warnings"],
        "changed_count": len(diff.get("changed_rows") or [row for row in diff["rows"] if row.get("changed")]),
        "before_normalized": diff["before_normalized"],
        "after_normalized": diff["after_normalized"],
    }


def _single_audit_payload(audit: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": audit["ok"], "strict": audit["strict"], "expected_variable": audit["expected_variable"],
        "changed_primary": audit["changed_primary"],
        "changed_primary_labels": audit["changed_primary_labels"],
        "changed_run_control": audit.get("changed_run_control", []),
        "changed_run_control_labels": audit.get("changed_run_control_labels", []),
        "changed_derived": audit.get("changed_derived", []),
        "changed_metadata": audit.get("changed_metadata", []),
        "changed_behavior": audit.get("changed_behavior", audit["changed_primary"]),
        "unknown_baseline_fields": audit.get("unknown_baseline_fields", []),
        "violations": audit["violations"], "warnings": audit["warnings"],
    }


def _inheritance_payload(extra: dict[str, Any]) -> dict[str, Any]:
    baseline_dir = extra.get("baseline_dir")
    baseline_raw = extra.get("baseline_raw") or {}
    audit = extra.get("audit") or {}
    return {
        "baseline": _baseline_info(baseline_dir, baseline_raw) if baseline_dir else {},
        "overrides": extra.get("overrides") or {},
        "ignored_overrides": extra.get("ignored_overrides") or [],
        "resolved": extra.get("effective_config") or {},
        "provenance": extra.get("provenance") or {},
        "diff": _diff_payload(extra.get("diff") or audit.get("diff") or cs.diff_configuration(baseline_raw, extra.get("effective_config") or {})),
        "audit": _single_audit_payload(audit.get("single_variable_audit") or extra.get("audit_result") or {}),
        "requirements_sources": extra.get("requirements_sources") or {},
    }


def _apply_resolved_to_payload(payload: dict[str, Any], resolved: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    for key in cs.INHERITABLE_KEYS:
        if key in resolved:
            out[key] = resolved.get(key)
    mode = str(resolved.get("model_mode") or "api").strip().lower()
    endpoint = str(resolved.get("endpoint") or "")
    out["model_mode"] = mode
    out["model"] = str(resolved.get("model") or "")
    out["endpoint"] = endpoint
    out["api_key_env"] = str(resolved.get("api_key_env") or "")
    out["api_key"] = payload.get("api_key", "")
    out["local_endpoint"] = endpoint if mode == "local" else payload.get("local_endpoint", "")
    out["api_endpoint"] = endpoint if mode == "api" else ""
    out["requirements"] = resolved.get("requirements") or ""
    return out


def _preview_fallback_snapshot(resolved: dict[str, Any], baseline_raw: dict[str, Any]) -> dict[str, Any]:
    """预览在项目路径不可用等情况下仍可离线比较继承配置（不虚构历史字段）。"""
    norm = cs.normalize_settings(baseline_raw)
    snap = dict(resolved)
    for key in cs.INHERITABLE_KEYS:
        if key not in snap:
            snap[key] = norm.get(key)
    snapshot = cs.normalize_settings({**snap, "requirements": resolved.get("requirements") or ""})
    snapshot["requirements"] = resolved.get("requirements") or ""
    snapshot["template"] = runner.template_fingerprint()
    snapshot["prompt_sha256"] = None
    return snapshot


def preview_inheritance(baseline_ref: str, runs_dir: str | None, overrides: dict | None,
                        strict: bool = True, expected_variable: str = "",
                        requirements_file: str | None = None,
                        requirements: str | None = None) -> dict[str, Any]:
    baseline_dir = _baseline_dir_from_ref(baseline_ref, runs_dir)
    baseline_raw = cs.read_experiment_config(baseline_dir)
    if not baseline_raw:
        raise ValueError("基线实验缺少 run.json，无法继承配置。")
    payload: dict[str, Any] = {
        "overrides": dict(overrides or {}),
        "strict_single_variable": bool(strict),
        "expected_variable": str(expected_variable or ""),
    }
    if requirements is not None and "requirements" not in payload["overrides"]:
        payload["overrides"]["requirements"] = requirements
    if requirements_file:
        payload["requirements_file"] = str(requirements_file)
    clean_overrides, unknown = _collect_explicit_overrides(payload)
    resolved_base, provenance = cs.resolve_inheritance(baseline_raw, clean_overrides)
    payload_model = _apply_resolved_to_payload(payload, resolved_base)
    merged_req, req_sources = _merge_requirements(payload_model, resolved_base.get("requirements") or "")
    resolved_base["requirements"] = merged_req
    if "requirements" in provenance:
        provenance["requirements"] = {**provenance["requirements"], "value": merged_req,
                                      "requirements_file_merged": bool(req_sources.get("requirements_file_used"))}
    payload_model["requirements"] = merged_req
    payload_model.pop("requirements_file", None)
    payload_model["variant"] = payload_model.get("variant") or baseline_raw.get("variant") or "P3-Preview"
    payload_model["design_role"] = "comparison"
    try:
        state, extra = _prepare_state(
            payload_model, baseline_dir=baseline_dir, enforce_audit=False, preview=True,
            baseline_raw=baseline_raw, overrides=clean_overrides, ignored_overrides=unknown,
            resolved=resolved_base, provenance=provenance, requirements_sources=req_sources)
        effective_snapshot = extra.get("effective_config") or _preview_fallback_snapshot(resolved_base, baseline_raw)
        audit_result = extra.get("audit_result")
        diff = extra.get("diff")
    except ContextDepthError:
        raise
    except Exception:  # noqa: BLE001
        # Older experiments may lack provider snapshots. A configuration-only
        # preview may still be useful but must never approve an unchecked depth.
        if "context_depth" in clean_overrides:
            try:
                profile = context_depth_profile(payload_model)
            except (OSError, ValueError, ConfigError) as exc:
                raise ContextDepthError("未能核对项目依赖，无法调整上下文深度。") from exc
            limit = profile["scope_max"] if profile["scope_max"] is not None else profile["project_max"]
            _validate_depth_value(clean_overrides["context_depth"], limit, profile["automatic"])
        effective_snapshot = _preview_fallback_snapshot(resolved_base, baseline_raw)
        diff = cs.diff_configuration(baseline_raw, effective_snapshot,
                                     explicit_overrides=set(clean_overrides), after_provenance=provenance)
        audit_result = cs.audit_single_variable(
            baseline_raw, effective_snapshot, strict=bool(strict), expected_variable=str(expected_variable or ""),
            explicit_overrides=set(clean_overrides), after_provenance=provenance)
    audit_payload = _single_audit_payload(audit_result)
    return _sanitize_for_api({
        "baseline": _baseline_info(baseline_dir, baseline_raw),
        "overrides": clean_overrides,
        "ignored_overrides": unknown,
        "resolved": effective_snapshot,
        "provenance": provenance,
        "diff": _diff_payload(diff),
        "audit": audit_payload,
        "requirements_sources": req_sources,
    })


def config_diff(before: dict, after: dict, strict: bool = True, expected_variable: str = "") -> dict[str, Any]:
    diff = cs.diff_configuration(before or {}, after or {})
    audit = cs.audit_single_variable(before or {}, after or {}, strict=strict,
                                     expected_variable=expected_variable)
    payload = _diff_payload(diff)
    payload["audit"] = _single_audit_payload(audit)
    return _sanitize_for_api(payload)


def _effective_snapshot_from_state(state: dict[str, Any]) -> dict[str, Any]:
    """从实际执行 state 提取与 run.json 同口径的有效配置，审计对象即真实执行参数。"""
    snapshot: dict[str, Any] = {}
    for key in cs.INHERITABLE_KEYS:
        if key == "test_dirs":
            snapshot[key] = list(state.get("test_dirs") or [])
        elif key == "project_dir":
            snapshot[key] = str(state.get("project_dir") or "")
        elif key == "plan_source":
            snapshot[key] = "手动 focus_files" if state.get("focus_files") else "模型计划"
        elif key in state:
            snapshot[key] = state.get(key)
        else:
            snapshot[key] = None
    snapshot["requirements"] = state.get("requirements") or ""
    snapshot["model_tag"] = state.get("model_tag") or ""
    snapshot["planning_batches"] = list(state.get("planning_batches") or [])
    snapshot["model_selection"] = state.get("model_selection") or {}
    snapshot["dependencies"] = state.get("dependencies") or []
    snapshot["source_encoding"] = state.get("source_encoding") or ""
    snapshot["template"] = runner.template_fingerprint()
    snapshot["prompt_sha256"] = None
    return snapshot


def _prepare_state(payload: dict[str, Any], *, baseline_dir: Path | None = None,
                   audit: dict | None = None, provenance: dict | None = None,
                   enforce_audit: bool = True, preview: bool = False,
                   baseline_raw: dict[str, Any] | None = None,
                   overrides: dict[str, Any] | None = None,
                   ignored_overrides: list[str] | None = None,
                   resolved: dict[str, Any] | None = None,
                   requirements_sources: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """由 payload（已含继承结果，如适用）构造执行 state，并统一做离线配置预检与严格审计。"""
    ml.call_evidence.check_policy_sources(payload or {})
    payload = dict(payload or {})
    preset = _selected_preset(payload)
    if preset:
        payload = _merge_preset(payload, preset, defer_credentials=baseline_dir is not None)
        # The resolved payload must never expand a preset again in build_request_config.
        payload.pop("model_preset", None)
        payload.pop("preset", None)
    overrides = dict(overrides or {})
    ignored_overrides = list(ignored_overrides or [])
    if resolved is None and baseline_dir is not None:
        baseline_raw = cs.read_experiment_config(baseline_dir)
        if not baseline_raw:
            raise ValueError("基线实验缺少 run.json，无法继承配置。")
        overrides, ignored_overrides = _collect_explicit_overrides(payload)
        resolved, provenance = cs.resolve_inheritance(baseline_raw, overrides, credential_preset=preset)
        payload_model = _apply_resolved_to_payload(payload, resolved)
        merged_req, req_sources = _merge_requirements(payload_model, resolved.get("requirements") or "")
        resolved["requirements"] = merged_req
        if "requirements" in provenance:
            provenance["requirements"] = {
                **provenance["requirements"], "value": merged_req,
                "requirements_file_merged": bool(req_sources.get("requirements_file_used")),
            }
        payload_model["requirements"] = merged_req
        effective = payload_model
    elif resolved is not None and baseline_dir is not None:
        provenance = provenance or {}
        if baseline_raw is None:
            baseline_raw = cs.read_experiment_config(baseline_dir)
        effective = _apply_resolved_to_payload(payload, resolved)
        merged_req = str(resolved.get("requirements") or "")
        effective["requirements"] = merged_req
        req_sources = dict(requirements_sources or {})
        req_sources["effective_chars"] = len(merged_req)
    else:
        payload = dict(payload)
        merged_req, req_sources = _merge_requirements(payload, str(payload.get("requirements") or ""))
        effective = payload
        effective["requirements"] = merged_req

    if baseline_dir is not None:
        runner.verify_api_origin(baseline_raw, _latest_attempt_dir(baseline_dir))
    if baseline_dir is not None and str(effective.get("model_mode") or "").strip().lower() == "aup":
        if payload.get("_baseline_digest") and payload["_baseline_digest"] != baseline_digest(baseline_raw):
            raise ConfigError("实践 3 基线发生变化，请重新预检。")
        is_att = (effective.get("aup_transport") == "attended_session"
                  or baseline_raw.get("aup_transport") == "attended_session")
        if is_att:
            effective["aup_transport"] = "attended_session"
            effective["aup_model_source"] = "attended_session"
        elif not all(effective.get(k) for k in ("aup_model_id", "aup_model_name", "aup_model_revision")):
            raise ConfigError("实践 3 请从已验证云端模型选择完整模型和版本，再单独预检。")
        effective["api_key"] = ""
        effective["api_key_env"] = ""
        effective["endpoint"] = ""
    mode = str(effective.get("model_mode") or "api").strip().lower()
    project_root = str(effective.get("project_dir") or "").strip()
    project_dir = validate_local_project_path(project_root)
    # v3.5.1：target_selection（whole_project/module/directory/file/class/function）与 target_unit 完整保留，
    # 严禁在后端退化为仅文件级 focus_files！
    raw_selection = effective.get("target_selection")
    resolved_target_unit = copy.deepcopy(effective.get("target_unit")) if isinstance(effective.get("target_unit"), dict) else None
    raw_ctx_budget = effective.get("context_budget_tokens")
    if raw_ctx_budget is not None:
        if type(raw_ctx_budget) is not int or not (200 <= raw_ctx_budget <= 1_000_000):
            raise ConfigError("context_budget_tokens 须为 200..1000000 的整数。")
    if raw_selection:
        try:
            from utt import project_scale as _project_scale
            resolved_selection = _project_scale.resolve_selection(project_dir, raw_selection)
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("测试目标选择 target_selection 无效：" + san.redact_text(str(exc))[:240]) from exc
        selector_files = list(resolved_selection.get("files") or [])
        if not selector_files:
            raise ConfigError("测试目标选择 target_selection 未解析到任何源码文件。")
        explicit_focus = [str(x).strip() for x in (effective.get("focus_files") or []) if str(x).strip()]
        if explicit_focus and set(explicit_focus) != set(selector_files):
            raise ConfigError("目标源码与测试范围不一致，请重新选择目标。")
        if not explicit_focus:
            if (len(selector_files) > utt_aup_settings.MAX_BATCH_REQUESTS and mode == "aup"
                    and utt_aup_settings.normalize_batch_mode(effective.get("aup_batch_mode")) == "independent"):
                raise ConfigError(
                    f"测试目标选择解析出 {len(selector_files)} 个源码文件，超过 AUP 独立请求上限 50；"
                    "请缩小选择范围或改用 task 拆分/批量计划。")
            if len(selector_files) > 200:
                raise ConfigError(
                    f"测试目标选择解析出 {len(selector_files)} 个源码文件，超过单次运行上限 200；"
                    "请缩小选择范围（目录/模块/文件/符号），或改用任务拆分/批量计划分批覆盖。")
            effective["focus_files"] = selector_files
        if resolved_target_unit is None:
            resolved_target_unit = _selected_target_unit(resolved_selection, raw_selection, raw_ctx_budget)
    focus_files = [str(x) for x in (effective.get("focus_files") or [])]
    if mode == "aup":
        focus_files = list(dict.fromkeys(f.strip() for f in focus_files if f.strip()))
    if focus_files:
        runner.validate_focus_files(project_dir, focus_files)
    scan_exclude = _list_or_default(effective.get("scan_exclude"), runner.SCAN_EXCLUDE)
    inventory = runner.inspect_project(project_dir, exclude=scan_exclude)
    inherited = baseline_dir is not None and "context_depth" not in overrides
    if not inherited or effective.get("context_files") is None:
        if "context_depth" in overrides and overrides["context_depth"] is None:
            raise ContextDepthError("上下文深度须为非负整数。")
        if inherited and (baseline_raw or {}).get("context_depth") is None:
            effective.pop("context_depth", None)
        try:
            effective["context_depth"] = _checked_context_depth(effective, inventory["files"], focus_files)
        except ContextDepthError:
            # The original value must remain viewable even after a change to the project.
            if not (preview and inherited and not overrides):
                raise
    checks = build_request_config(effective, allow_missing_auth=preview, validate=True)
    mode = checks["model_mode"]
    endpoint = checks["endpoint"]
    if mode == "aup":
        if not focus_files:
            raise ConfigError(
                "AUP 云端当前仅支持单轮批量推理：请先选择至少一个目标源码文件（focus_files）；"
                "模型自动规划批次暂不支持，后端不会为规划与生成重复启动收费 GPU 实例。")
        planned = list(effective.get("planning_batches") or [])
        if planned and (len(set(planned)) != 1 or list(set(planned)) != [1]):
            raise ConfigError("AUP 云端单轮模式仅支持单个生成批次（planning_batches 为空或 [1]）。")
        aup_batch_mode = str(checks.get("aup_batch_mode") or utt_aup_settings.DEFAULT_BATCH_MODE).strip().lower()
        unique_targets = list(dict.fromkeys(str(item).strip() for item in focus_files if str(item).strip()))
        if aup_batch_mode == "merged" and not unique_targets:
            raise ConfigError("AUP 云端批量模式 merged 需要至少一个有效目标源码文件（focus_files）。")
        if aup_batch_mode == "independent" and len(unique_targets) > int(utt_aup_settings.MAX_BATCH_REQUESTS):
            raise ConfigError(
                f"AUP 独立请求数量 {len(unique_targets)} 超过上限 {utt_aup_settings.MAX_BATCH_REQUESTS}；"
                "请减少目标源码文件，或显式选择 aup_batch_mode=merged 合并为一条请求。")
    requirements = str(effective.get("requirements") or "")
    requirements_mode = checks["requirements_mode"]
    if requirements_mode not in {"spec", "exploratory"}:
        raise ConfigError("requirements_mode 只能是 spec 或 exploratory。")
    if not requirements:
        if preview:
            requirements = ""
        elif requirements_mode == "exploratory":
            requirements = "请测试这个项目。"
        else:
            raise ConfigError("请填写需求正文或需求文件（探索式模式可留空）。")
    test_origin = str(effective.get("test_origin") or "").strip().casefold().replace("-", "_")
    if test_origin and test_origin not in {"requirement", "source_inferred", "regression"}:
        raise ConfigError("test_origin 只能是 requirement、source_inferred 或 regression。")
    if not test_origin:
        test_origin = "source_inferred" if requirements_mode == "exploratory" else "requirement"

    framework, module_dirs, module_command, module_roots = runner.detect_build(project_dir)
    if str(effective.get("framework") or "").strip():
        framework = str(effective["framework"]).strip()
    test_dir = _test_directories(effective.get("test_dir"), module_dirs)
    custom_test_command = effective.get("test_command") if effective.get("test_command") is not None else None
    test_command = custom_test_command if custom_test_command is not None else module_command
    if not framework or not runner.command_steps(test_command):
        raise ConfigError("未能识别项目测试框架或测试命令；请手动填写框架（framework）与测试命令（test_command）。")
    directories = list(test_dir)
    coverage_default, mutation_default = runner.default_quality_commands(
        framework, test_command, project_dir, focus_files)
    if custom_test_command and framework == "Python / pytest":
        coverage_default = []
    baseline_command = effective.get("baseline_command")
    coverage_command = effective.get("coverage_command")
    mutation_command = effective.get("mutation_command")
    if coverage_command is None:
        coverage_command = coverage_default
    if mutation_command is None:
        mutation_command = mutation_default
    if framework == "Java / Maven / JUnit":
        test_command = runner.maven_policy_command(test_command)
        baseline_command = runner.maven_policy_command(baseline_command or [])
        coverage_command = runner.maven_policy_command(coverage_command or [])
        mutation_command = runner.maven_policy_command(mutation_command or [])
    if baseline_command is None:
        baseline_command = []

    run_exclude = _list_or_default(effective.get("run_exclude"), runner.RUN_EXCLUDE)
    raw_report_patterns = effective.get("report_patterns")
    if raw_report_patterns is None:
        report_patterns = list(runner.DEFAULT_REPORTS)
    elif isinstance(raw_report_patterns, (list, tuple)):
        report_patterns = list(raw_report_patterns)
        runner.checked_report_patterns(report_patterns)
    else:
        raise ConfigError("report_patterns 须为数组或 null。")
    timeout_seconds = int(effective.get("timeout_seconds") if effective.get("timeout_seconds") is not None else 300)
    if timeout_seconds <= 0:
        raise ConfigError("timeout_seconds 须为正整数。")
    coverage_timeout = int(effective.get("coverage_timeout_seconds") if effective.get("coverage_timeout_seconds") is not None else 900)
    mutation_timeout = int(effective.get("mutation_timeout_seconds") if effective.get("mutation_timeout_seconds") is not None else 1800)
    if coverage_timeout <= 0 or mutation_timeout <= 0:
        raise ConfigError("覆盖率/变异超时须为正整数。")
    mutation_threads = effective.get("mutation_threads")
    if mutation_threads is not None:
        try:
            mutation_threads = int(mutation_threads)
        except (TypeError, ValueError) as exc:
            raise ConfigError("mutation_threads 须为正整数或 null。") from exc
        if mutation_threads <= 0:
            raise ConfigError("mutation_threads 须为正整数或 null。")
    mutation_timeout_constant = effective.get("mutation_timeout_constant")
    if mutation_timeout_constant is None:
        mutation_timeout_constant = 3000
    else:
        try:
            mutation_timeout_constant = int(mutation_timeout_constant)
        except (TypeError, ValueError) as exc:
            raise ConfigError("mutation_timeout_constant 须为正整数。") from exc
        if mutation_timeout_constant <= 0:
            raise ConfigError("mutation_timeout_constant 须为正整数。")
    mutmut_workers = effective.get("mutmut_workers")
    if mutmut_workers is not None:
        try:
            mutmut_workers = int(mutmut_workers)
        except (TypeError, ValueError) as exc:
            raise ConfigError("mutmut_workers 须为正整数或 null。") from exc
        if mutmut_workers <= 0:
            raise ConfigError("mutmut_workers 须为正整数或 null。")

    local = mode == "local"
    ollama_json = local and checks.get("local_protocol") == "ollama"
    model_selection = {"model": checks["model"], "reason": "Web 平台显式配置", "mode": "manual"}
    variant = str(payload.get("variant") or effective.get("variant") or "P1-Base").strip()
    design_role = str(effective.get("design_role") or ("comparison" if baseline_dir is not None else "baseline")).strip()
    if design_role not in {"baseline", "revision", "sample", "comparison"}:
        design_role = "baseline"
    design_id = str(effective.get("design_id") or variant or project_dir.name).strip()
    runs_dir_str = str(effective.get("runs_dir") or "").strip()
    if runs_dir_str:
        check_workspace_project(str(project_dir), runs_dir_str)
    runs_dir = (resolve_runs_dir(runs_dir_str) if runs_dir_str else
                project_runs_dir(str(project_dir), create=not preview))
    if not preview and os.name == "nt":
        runner.preflight_paths(project_dir, runs_dir / runner.experiment_folder_name(effective), {
            "focus_files": focus_files, "context_files": effective.get("context_files"),
            "test_dir": test_dir, "test_dirs": directories, "framework": framework,
            "run_exclude": run_exclude, "model_mode": mode, "aup_batch_mode": checks.get("aup_batch_mode"),
        })
    if not preview:
        runs_dir.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {
        "project_dir": project_dir, "framework": framework, "test_dir": test_dir, "test_dirs": directories,
        "module_roots": module_roots, "dependencies": runner.dependency_manifest(project_dir),
        "test_command": test_command, "baseline_command": baseline_command,
        "coverage_command": coverage_command, "mutation_command": mutation_command,
        "report_patterns": report_patterns,
        "scan_exclude": scan_exclude,
        "run_exclude": run_exclude,
        "timeout_seconds": timeout_seconds, "coverage_timeout_seconds": coverage_timeout,
        "mutation_timeout_seconds": mutation_timeout, "mutmut_workers": mutmut_workers,
        "mutation_threads": mutation_threads,
        "mutation_timeout_constant": mutation_timeout_constant,
        "endpoint": endpoint, "model": checks["model"], "model_mode": mode,
        "local_protocol": checks.get("local_protocol"), "api_protocol": checks.get("api_protocol"), "api_policy": checks.get("api_policy"),
        "api_mapping": checks.get("api_mapping"), "api_headers": checks.get("api_headers"), "api_auth": checks.get("api_auth", "bearer"), "api_key_env": checks["api_key_env"], "_model_api_key": checks["_model_api_key"],
        "hardware_evidence": hardware_probe.probe_local_hardware() if mode == "local" else None,
        "ollama_json": ollama_json, "model_selection": model_selection,
        "disable_thinking": mode != "aup" and _strict_optional_bool(effective, "disable_thinking", False),
        "temperature": checks["temperature"], "max_tokens": checks["max_tokens"],
        "max_prompt_chars": checks["max_prompt_chars"], "api_timeout": checks["api_timeout"],
        "context_depth": checks["context_depth"], "context_window": checks["context_window"],
        "model_retries": checks["model_retries"], "retry_ambiguous": checks["retry_ambiguous"],
        "retry_invalid_reply": checks["retry_invalid_reply"],
        "stream": checks["stream"], "focus_files": focus_files,
        "context_files": effective.get("context_files"),
        "requirements": requirements, "requirements_mode": requirements_mode,
        "guidance": str(effective.get("guidance") or ""),
        "defect_limit": checks["defect_limit"], "defect_seed": checks["defect_seed"],
        "test_origin": test_origin, "source_encoding": str(effective.get("source_encoding") or "").strip(),
        "variant": variant, "design_id": design_id, "design_role": design_role,
        "model_tag": checks["model_tag"], "pair_id": str(effective.get("pair_id") or "").strip(),
        "expected_n": checks["expected_n"],
        "runs_dir": str(runs_dir).replace("\\", "/"),
        "planning_batches": list(effective.get("planning_batches") or []),
        "test_version": "original",
        "project_plan_file": str(effective.get("project_plan_file") or ""),
        "scope_mode": "manual_focus" if focus_files else "model_plan",
        "max_reply_bytes": int(_effective_max_reply_bytes()),
        "target_selection": copy.deepcopy(raw_selection) if raw_selection is not None else None,
        "target_unit": resolved_target_unit,
        "context_budget_tokens": raw_ctx_budget,
        "parameter_resolution": copy.deepcopy(effective.get("parameter_resolution")) if isinstance(effective.get("parameter_resolution"), dict) else None,
    }
    if not state["source_encoding"]:
        state["source_encoding"] = runner.project_source_encoding(project_dir)
    state.update(_v35_repair_settings(effective, mode))
    if mode == "aup":
        for key in utt_aup_settings.AUP_KEYS:
            state[key] = checks.get(key)
        state["stream"] = False
        state["model_retries"] = 0
        state["retry_ambiguous"] = False
        state["retry_invalid_reply"] = False
        state["ollama_json"] = False
        if checks.get("aup_transport") == "attended_session":
            from . import attended, attended_session
            sess = attended.active_inference_session()
            if (not sess.get("ready") or str(sess.get("session_id") or "") != checks["aup_session_id"]
                    or sess.get("repo") != checks["model"]):
                raise ConfigError("云端会话已变化，请重新预检。")
            check_attended_version(checks, sess)
            state["aup_transport"] = "attended_session"
            state["aup_context_limit"] = checks["aup_context_limit"]
            state["aup_session_id"] = str(sess.get("session_id") or "")
            state["aup_model_source"] = "attended_session"
            state["platform_kind"] = "cloud"
            state["cloud_simulated"] = bool(sess.get("simulated", False))
            state["hardware_evidence"] = attended_session.hardware_evidence_from_session(sess)
            state["model_selection"] = {
                "model": checks["model"],
                "reason": "本人 AUP 官网专用窗口已就绪模型（普通用户单卡推理会话）",
                "mode": "attended_session",
                "commit": sess.get("commit") or "",
                "device": sess.get("device") or "",
                "simulated": bool(sess.get("simulated", False)),
            }
        else:
            snapshot = _aup_dynamic_model_snapshot(checks)
            if snapshot:
                state["aup_model_snapshot"] = snapshot
                if snapshot.get("source") == "cloud_model_registry":
                    state["model_selection"] = {
                        "model": checks["model"],
                        "reason": "云端模型管理中心已登记且验证有效的固定版本模型",
                        "mode": "aup_registry_verified",
                        "model_id": snapshot.get("model_id") or "",
                        "selection_source": "cloud_model_registry",
                        "verification_level": snapshot.get("verification_level") or "",
                        "simulated": bool(snapshot.get("verification_environment", {}).get("simulated"))
                        if isinstance(snapshot.get("verification_environment"), dict) else None,
                    }
                else:
                    state["model_selection"] = {"model": checks["model"], "reason": "AUP 已验证模型",
                                                "mode": "aup_verified", "selection_source": "legacy_baseline"}
            else:
                state["model_selection"] = {"model": checks["model"], "reason": "AUP 已验证模型", "mode": "aup_verified"}
            _verify_cloud_ready(checks)
    if baseline_dir is not None:
        state["baseline"] = runner.baseline_pointer(baseline_dir, source="Web 平台实践 3 继承基线")
        if not state["pair_id"]:
            state["pair_id"] = runner.baseline_pair_id(state["baseline"])
    if baseline_dir is not None and baseline_raw is not None:
        candidate_snapshot = _effective_snapshot_from_state(state)
        strict = bool(effective.get("strict_single_variable")
                      if effective.get("strict_single_variable") is not None else True)
        expected_variable = str(effective.get("expected_variable") or "")
        audit_result = cs.audit_single_variable(
            baseline_raw, candidate_snapshot, strict=strict, expected_variable=expected_variable,
            explicit_overrides=set(overrides), after_provenance=provenance)
        if strict and not audit_result["ok"] and enforce_audit:
            raise ConfigError("实践 3 严格单变量审计未通过：" + "；".join(audit_result["violations"]))
        audit = {
            "inherited_from": {"experiment": baseline_dir.name, "path": str(baseline_dir)},
            "provenance": provenance,
            "strict_single_variable": strict,
            "expected_variable": expected_variable,
            "overrides": overrides,
            "ignored_overrides": ignored_overrides,
            "single_variable_audit": _single_audit_payload(audit_result),
            "diff": _diff_payload(audit_result["diff"]),
            "baseline_config": san.strip_secrets(cs.normalize_settings(baseline_raw)),
            "resolved_config": san.strip_secrets(resolved),
            "effective_config": san.strip_secrets(cs.normalize_settings(candidate_snapshot)),
            "requirements_sources": req_sources,
        }
        audit = san.strip_secrets(audit)
        state["_config_audit"] = audit
        extra = {
            "baseline_dir": baseline_dir, "audit": audit, "provenance": provenance,
            "diff": audit_result["diff"], "audit_result": audit_result, "resolved": resolved,
            "effective_config": candidate_snapshot, "baseline_raw": baseline_raw,
            "requirements_sources": req_sources, "overrides": overrides,
            "ignored_overrides": ignored_overrides,
        }
    else:
        extra = {
            "baseline_dir": baseline_dir, "audit": audit, "provenance": provenance,
            "diff": None, "audit_result": None, "resolved": resolved,
            "effective_config": _effective_snapshot_from_state(state),
            "baseline_raw": baseline_raw, "requirements_sources": req_sources,
            "overrides": overrides, "ignored_overrides": ignored_overrides,
        }
    if payload.get("draft_only") is True and state.get("model_mode") not in ("api", "local") and not (
            state.get("model_mode") == "aup" and state.get("aup_transport") == "attended_session"):
        raise ConfigError("仅生成草稿适用于本地模型、外部 API 和已加载的 AUP 工作区模型。")
    extra["context_index"] = inventory
    return state, extra


def preflight_config(payload: dict[str, Any], runs_dir: str | None = None) -> dict[str, Any]:
    errors, warnings, info = [], [], {}
    try:
        baseline_dir = None
        if str(payload.get("baseline_run") or "").strip():
            baseline_dir = _baseline_dir_from_ref(str(payload["baseline_run"]), runs_dir or payload.get("runs_dir"))
        state, extra = _prepare_state(payload, baseline_dir=baseline_dir, enforce_audit=False)
        info = {
            "framework": state["framework"], "test_dirs": state["test_dirs"],
            "module_roots": state["module_roots"], "requirements_mode": state["requirements_mode"],
            "test_command": san.redact_text(str(state["test_command"])),
            "baseline_command": state["baseline_command"],
            "coverage_command": state["coverage_command"], "mutation_command": state["mutation_command"],
            "model_mode": state["model_mode"], "aup_transport": state.get("aup_transport"), "endpoint": state["endpoint"], "model": state["model"],
            "local_protocol": state.get("local_protocol"), "api_protocol": state.get("api_protocol"), "api_headers": state.get("api_headers"), "api_policy": state.get("api_policy"), "api_mapping": state.get("api_mapping"), "api_auth": state.get("api_auth", "bearer"), "api_key_env": state["api_key_env"],
            "auth_source": ("本机免认证" if state["model_mode"] == "local" and state["api_auth"] == "none" else
                            ("本人 AUP 官网专用窗口推理会话（普通用户）" if state["model_mode"] == "aup" and state.get("aup_transport") == "attended_session" else
                             ("服务端环境变量 AUP_API_TOKEN（不返回前端）" if state["model_mode"] == "aup" else
                              ("临时输入密钥" if state["_model_api_key"] else
                               (f"环境变量 {state['api_key_env']}" if state["api_key_env"] else "无认证"))))),
            "focus_files": state["focus_files"], "context_depth": state["context_depth"],
            "missing_tools": [], "languages": [],
        }
        language_info = langs.detect_project_languages(state["project_dir"], framework=state["framework"])
        info["languages"] = language_info.get("languages") or []
        info["capabilities"] = language_info.get("capabilities") or []
        info["missing_tools"] = language_info.get("missing_tools") or []
        info["unverified_tools"] = language_info.get("unverified_tools") or []
        if info["unverified_tools"]:
            warnings.append("工具启动失败或无法验证：" + "、".join(info["unverified_tools"]))
        warnings.extend(language_info.get("missing_tools") and
                        ["缺少本地工具：" + "、".join(language_info["missing_tools"])] or [])
        if state["model_mode"] == "api" and not state["api_key_env"] and not state["_model_api_key"]:
            warnings.append("未配置认证变量或临时密钥：仅适用于免认证端点。")
        # 提示词预算预检（只读；不创建实验目录）
        try:
            focus = list(state["focus_files"])
            inventory = extra["context_index"]
            context_files = state.get("context_files")
            if focus and state["model_mode"] == "aup" and state.get("aup_transport") != "attended_session":
                summary = _aup_prompt_preview(state)
                info["prompt_preview"] = summary["prompt"][:4000]
                info["prompt_chars"] = summary["chars"]
                info["budget"] = summary["budget"]
                info["context_capacity"] = summary["context_capacity"]
                errors.extend(summary["budget"]["violations"])
                warnings.extend(summary["budget"]["warnings"])
            elif focus:
                _, selected_context, relations = rexp.prompt_context(
                    inventory["files"], focus, state["context_depth"], context_files)
                prompt = runner.build_prompt(
                    state["project_dir"], focus, state["requirements"],
                    state["framework"], state["test_dir"], state["guidance"], 10 ** 9,
                    context_files=selected_context, relations="\n".join(relations),
                    requirements_mode=state["requirements_mode"],
                    target_unit=state.get("target_unit"),
                    context_budget_tokens=state.get("context_budget_tokens"))
                budget = ml.prompt_budget(prompt, max_prompt_chars=state["max_prompt_chars"],
                                          max_tokens=state["max_tokens"], context_window=state["context_window"])
                info["prompt_preview"] = prompt[:4000]
                info["prompt_chars"] = len(prompt)
                info["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
                info["budget"] = budget
                if not budget["ok"]:
                    errors.extend(budget["violations"])
                warnings.extend(budget["warnings"])
            else:
                info["budget"] = ml.prompt_budget("", max_prompt_chars=state["max_prompt_chars"],
                                                  max_tokens=state["max_tokens"],
                                                  context_window=state["context_window"])
                warnings.append("未指定 focus_files：将由模型规划批次，实际提示词预算在规划后逐批校验。")
        except PromptBudgetError as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001
            text = san.redact_text(str(exc))[:300]
            if "超过" in text or "max_prompt_chars" in text or "预算" in text:
                errors.append(text)
            else:
                warnings.append(f"提示词预览未完成：{text}")
        audit = extra.get("audit")
        if audit:
            inheritance = _inheritance_payload(extra)
            info["inheritance"] = inheritance
            single = inheritance["audit"]
            strict = bool(payload.get("strict_single_variable")
                          if payload.get("strict_single_variable") is not None else True)
            if strict and not single["ok"]:
                errors.extend(single["violations"])
            warnings.extend(single.get("warnings") or [])
        elif payload.get("_preview_inheritance"):
            info["inheritance"] = payload["_preview_inheritance"]
    except (ConfigError, ValueError, PromptBudgetError) as exc:
        errors.append(san.redact_text(str(exc)))
    return {"ok": not errors, "errors": errors, "warnings": warnings, "info": _sanitize_for_api(info)}


def _context_targets(project, payload):
    from utt import project_scale
    selection = payload.get("target_selection")
    explicit = payload.get("focus_files") or []
    if not isinstance(explicit, list) or not all(isinstance(f, str) for f in explicit):
        raise ValueError("目标文件应为路径列表。")
    files = list(dict.fromkeys(f.strip() for f in explicit if f.strip()))
    if selection:
        resolved = project_scale.resolve_selection(project, selection)
        targets = list(dict.fromkeys(resolved.get("files") or []))
        if files and set(files) != set(targets):
            raise ValueError("目标源码与测试范围不一致，请重新选择目标。")
        files = targets
    if files:
        runner.validate_focus_files(project, files)
    return files


class ContextDepthError(ConfigError):
    """Do not turn an invalid explicit override into a successful offline preview."""


def _independent_context(payload):
    if str(payload.get("model_mode") or "").strip().lower() != "aup":
        return False
    mode = payload.get("aup_batch_mode")
    if not mode and "attended_session" in (payload.get("aup_transport"), payload.get("aup_model_source")):
        return False
    return utt_aup_settings.normalize_batch_mode(mode) == "independent"


def _checked_context_depth(payload, records, files):
    automatic = payload.get("context_files") is None
    limit = 0
    if automatic:
        limit = (len(runner.context_layer_counts(records, files, independent=_independent_context(payload)))
                 if files else max(0, len(runner.project_dependency_path(records)) - 1))
    return _validate_depth_value(payload.get("context_depth", min(1, limit)), limit, automatic)


def _validate_depth_value(depth, limit, automatic):
    if type(depth) is not int or depth < 0:
        raise ContextDepthError("上下文深度须为非负整数。")
    if not automatic and depth:
        raise ContextDepthError("当前未按深度自动附带文件，上下文深度只能设为 0。")
    if depth > limit:
        raise ContextDepthError(f"当前范围的上下文深度最多为 {limit} 层，请选择 0 到 {limit} 的整数。")
    return depth


def context_depth_profile(payload):
    """Read-only local index. No provider, credentials, or job creation."""
    if payload.get("baseline_run"):
        folder = _baseline_dir_from_ref(str(payload["baseline_run"]), payload.get("runs_dir"))
        raw = cs.read_experiment_config(folder)
        if not raw:
            raise ValueError("未找到基线实验配置。")
        allowed = {"focus_files", "target_selection", "context_files", "scan_exclude", "aup_batch_mode", "model_mode"}
        changes = {k: v for k, v in (payload.get("overrides") or {}).items() if k in allowed}
        payload, _ = cs.resolve_inheritance(raw, changes)
    project = validate_local_project_path(str(payload.get("project_dir") or ""))
    files = _context_targets(project, payload)
    exclude = _list_or_default(payload.get("scan_exclude"), runner.SCAN_EXCLUDE)
    records = runner.inspect_project(project, exclude=exclude)["files"]
    path = runner.project_dependency_path(records)
    independent = _independent_context(payload)
    layers = runner.context_layer_counts(records, files, independent=independent)
    manual = payload.get("context_files")
    return {"project_max": max(0, len(path) - 1), "project_path": path,
            "independent": independent and len(set(files)) > 1,
            "automatic": manual is None, "manual_count": len(set(manual or []) - set(files)),
            "scope_max": len(layers) if files else None, "layer_counts": layers}


def resolve_aup_requests(payload):
    """Resolve the target set locally, without model lookup, cloud preflight or job creation."""
    project = validate_local_project_path(str(payload.get("project_dir") or ""))
    files = _context_targets(project, payload)
    if not files:
        raise ValueError("请选择至少一个有效的测试目标。")
    plan = utt_aup_settings.plan_batch_requests(files, payload.get("aup_batch_mode"))
    return {"ok": True, "files": plan["targets"], "request_count": plan["request_count"],
            "exceeds_limit": plan["exceeds_limit"], "batch_mode": plan["batch_mode"]}


def _aup_prompt_preview(state):
    previews = {}
    stats = _measure_aup_prompts(state, previews=previews)
    capacity = evaluate_aup_context_capacity(stats, payload=state)
    if not previews:
        raise ConfigError("无法组装选定目标的提示词。")
    # The first prompt remains available to old callers. The full matrix is authoritative.
    rid, (prompt, context) = next(iter(previews.items()))
    row = capacity["requests"][rid]
    output = row["max_new_tokens"]
    tokens = row["conservative_total_tokens"] - output
    budget = {"ok": capacity["ok"], "violations": capacity["errors"], "warnings": capacity["warnings"],
              "chars": len(prompt), "max_chars": state["max_prompt_chars"], "estimated_tokens": tokens,
              "max_tokens": output, "total_estimated_tokens": tokens + output,
              "context_window": row["max_total_tokens"], "count_method": row["count_method"]}
    return _sanitize_for_api({
        "prompt": prompt, "chars": len(prompt), "estimated_tokens": tokens, "budget": budget,
        "request_id": rid, "request_count": len(previews), "context_capacity": capacity,
        "selected_context": context, "focus_files": state["focus_files"],
        "target_unit": state.get("target_unit"), "context_budget_tokens": state.get("context_budget_tokens"),
        "max_tokens": output, "framework": state["framework"], "test_dir": state["test_dir"]})


def preview_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    project_dir = validate_local_project_path(str(payload.get("project_dir") or ""))
    raw_selection = payload.get("target_selection")
    target_unit = copy.deepcopy(payload.get("target_unit")) if isinstance(payload.get("target_unit"), dict) else None
    ctx_budget = payload.get("context_budget_tokens")
    if ctx_budget is not None and (type(ctx_budget) is not int or not (200 <= ctx_budget <= 1_000_000)):
        raise ValueError("context_budget_tokens 须为 200..1000000 的整数。")
    focus = [str(x) for x in (payload.get("focus_files") or []) if str(x).strip()]
    if raw_selection:
        from utt import project_scale as _project_scale
        resolved_sel = _project_scale.resolve_selection(project_dir, raw_selection)
        selected = list(resolved_sel.get("files") or [])
        if focus and set(focus) != set(selected):
            raise ValueError("目标源码与测试范围不一致，请重新选择目标。")
        focus = focus or selected
        if target_unit is None:
            target_unit = _selected_target_unit(resolved_sel, raw_selection, ctx_budget)
    if not focus:
        raise ValueError("请选择至少一个目标源码文件（focus_files 或 target_selection）以生成提示词预览。")
    runner.validate_focus_files(project_dir, focus)
    requirements = _read_requirements_text(payload)
    requirements_mode = str(payload.get("requirements_mode") or "spec")
    if not requirements:
        if requirements_mode == "exploratory":
            requirements = "请测试这个项目。"
        else:
            raise ValueError("请填写需求正文或需求文件。")
    detected, module_dirs, _, _ = runner.detect_build(project_dir)
    framework = str(payload.get("framework") or "").strip() or detected
    test_dir = _test_directories(payload.get("test_dir"), module_dirs)
    exclude = _list_or_default(payload.get("scan_exclude"), runner.SCAN_EXCLUDE)
    inventory = runner.inspect_project(project_dir, exclude=exclude)
    context_depth = _checked_context_depth(payload, inventory["files"], focus)
    max_prompt_chars = _prompt_limit(payload)
    max_tokens = int(payload.get("max_tokens") if payload.get("max_tokens") is not None else 4096)
    context_window = payload.get("context_window")
    if payload.get("model_mode") == "aup" and not _use_attended_aup(payload):
        # Do not call the live status/allowlist endpoint from a prompt preview.
        # Only accept locally recorded model identity and capability metadata.
        fields = _collect_aup_fields(payload)
        if fields.get("aup_max_new_tokens") is None:
            fields["aup_max_new_tokens"] = max_tokens
        state = utt_aup_settings.normalize_aup_settings(fields)
        state.update(project_dir=project_dir, focus_files=focus, framework=framework, test_dir=test_dir,
                     requirements=requirements, requirements_mode=requirements_mode,
                     guidance=payload.get("guidance") or "", max_prompt_chars=max_prompt_chars,
                     max_tokens=state["aup_max_new_tokens"], context_window=context_window,
                     context_depth=context_depth, context_files=payload.get("context_files"),
                     scan_exclude=exclude,
                     target_unit=target_unit, context_budget_tokens=ctx_budget, model_mode="aup")
        state["aup_model_snapshot"] = _aup_dynamic_model_snapshot(state)
        return _aup_prompt_preview(state)
    context_files = payload.get("context_files")
    _, selected_context, relations = rexp.prompt_context(
        inventory["files"], focus, context_depth, context_files)
    prompt = runner.build_prompt(
        project_dir, focus, requirements, framework, test_dir, str(payload.get("guidance") or ""),
        10 ** 9, context_files=selected_context, relations="\n".join(relations),
        requirements_mode=requirements_mode,
        target_unit=target_unit, context_budget_tokens=ctx_budget)
    budget = ml.prompt_budget(prompt, max_prompt_chars=max_prompt_chars, max_tokens=max_tokens,
                              context_window=context_window)
    return _sanitize_for_api({
        "prompt": prompt, "chars": len(prompt), "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "estimated_tokens": budget["estimated_tokens"],
        "budget": budget, "selected_context": selected_context, "focus_files": focus,
        "target_unit": target_unit, "context_budget_tokens": ctx_budget,
        "max_tokens": max_tokens, "framework": framework, "test_dir": test_dir,
    })


# ---------------------------------------------------------------------------
# 实验列表 / 详情 / 保存核验稿 / 基线分类
# ---------------------------------------------------------------------------

def _latest_attempt_dir(exp_dir: Path) -> Path | None:
    try:
        att = runner.latest_attempt(exp_dir)
        if att is not None and att.is_dir():
            return att
    except Exception:
        pass
    attempts_root = exp_dir / "attempts"
    if not attempts_root.is_dir():
        return None
    try:
        return round_review.latest_execution(p for p in attempts_root.iterdir() if p.is_dir())
    except FileNotFoundError:
        return None


def _mutation_summary(sc: dict[str, Any]) -> list[dict[str, Any]]:
    """按变异工具汇总多模块/多报告（与模板 mutation_totals 同一口径）。"""
    tools = []
    scores = [item for item in (sc.get("mutation_scores") or []) if isinstance(item, dict)]
    if scores:
        try:
            totals = runner.mutation_totals(scores)
        except Exception:  # noqa: BLE001 - 旧格式/异常数据降级为逐报告展示
            totals = {}
        if totals:
            for tool, bucket in totals.items():
                tools.append({
                    "tool": tool,
                    "measured": int(bucket.get("killed") or 0) + int(bucket.get("survived") or 0),
                    "total": bucket.get("total"),
                    "killed": bucket.get("killed"),
                    "survived": bucket.get("survived"),
                    "no_coverage": bucket.get("no_coverage"),
                    "timeout": bucket.get("timeout"),
                    "suspicious": bucket.get("suspicious"),
                    "skipped": bucket.get("skipped"),
                    "segfault": bucket.get("segfault"),
                    "caught_by_type_check": bucket.get("caught_by_type_check"),
                    "check_was_interrupted_by_user": bucket.get("check_was_interrupted_by_user"),
                    "not_checked": bucket.get("not_checked"),
                    "other_statuses": bucket.get("other_statuses") or {},
                    "raw_statuses": bucket.get("raw_statuses") or {},
                    "statuses": bucket.get("statuses") or {},
                    "undetermined": bucket.get("undetermined"),
                    "effective_denominator": bucket.get("effective_denominator"),
                    "effective_rate": bucket.get("effective_rate"),
                    "reports": bucket.get("reports"),
                })
            return tools
        for item in scores:
            effective = item.get("effective_rate")
            if effective is None:
                effective = item.get("killed_percentage")
            tools.append({
                "tool": item.get("type") or "变异测试",
                "measured": item.get("measured") if item.get("measured") is not None else (
                    int(item.get("killed") or 0) + int(item.get("survived") or 0)),
                "total": item.get("total"),
                "killed": item.get("killed"),
                "survived": item.get("survived"),
                "no_coverage": item.get("no_coverage"),
                "timeout": item.get("timeout"),
                "suspicious": item.get("suspicious"),
                "skipped": item.get("skipped"),
                "segfault": item.get("segfault"),
                "caught_by_type_check": item.get("caught_by_type_check"),
                "check_was_interrupted_by_user": item.get("check_was_interrupted_by_user"),
                "not_checked": item.get("not_checked"),
                "other_statuses": item.get("other_statuses") or {},
                "raw_statuses": item.get("raw_statuses") or {},
                "undetermined": item.get("undetermined"),
                "effective_denominator": item.get("effective_denominator"),
                "effective_rate": effective,
                "statuses": item.get("statuses") or {},
            })
    elif isinstance(sc.get("mutation_rates"), dict):
        for tool, rate in sc["mutation_rates"].items():
            tools.append({"tool": tool, "effective_rate": rate})
    return tools


def _reply_content_state(root: Path) -> bool | None:
    """Missing/blank is False. Unsafe or unreadable is unknown, never proof of no generation."""
    from .offline_replies import _file
    if not os.path.lexists(root / "model_reply.txt"):
        return False
    try:
        reply = _file(root, "model_reply.txt")
        if reply.stat().st_size > _effective_max_reply_bytes():
            return None
        raw = reply.read_bytes()
        if not raw.decode("utf-8-sig").strip():
            return False
        digest = hashlib.sha256(raw).hexdigest()
        batch = _safe_read_json(root / "batch_results.json")
        rows = batch.get("requests")
        if batch.get("batch_mode") == "merged" and isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and any(row.get(k) and row[k] != digest
                                                for k in ("raw_reply_sha256", "output_sha256")):
                    return None
        if (root / "model_calls.json").is_file():
            for call in reversed(ml.load_call_log(root / "model_calls.json")["calls"]):
                if not ml.readable_call(call):
                    continue
                if (Path(str(call.get("raw_reply_path") or "")).name == reply.name
                        and call.get("raw_reply_sha256")):
                    return call["raw_reply_sha256"] == digest or None
        return True
    except (OSError, ValueError, RuntimeError):
        return None


def _draft_issue(root):
    from .offline_replies import _record
    if any(os.path.lexists(root / tree) for tree in ("generated_tests", "reviewed_tests")):
        return "已有测试目录但缺少生成清单，请核查原件，不能覆盖恢复。"
    try:
        settings = _record(root, "run.json")
        if not settings:
            raise ValueError("empty configuration")
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, AttributeError, OverflowError):
        return "实验配置、项目快照或提示词校验失败，请核对原始输入。"
    return ""


def _generated_issue(root):
    """Validate both test trees read by run_attempt, before changing execution status."""
    try:
        runner.preflight_attempt(root)
    except (OSError, ValueError, TypeError, RuntimeError):
        return "执行输入校验失败，请核对 run.json、项目快照、提示词、generated_files.json、生成稿和核验稿。"
    return ""


def _recovery_options(root, generation, deadline):
    from .offline_replies import choices, can_rename
    blocked = bool(generation.get("materialization_integrity_state") in {"incomplete", "failed"}
                   or generation.get("missing_generated_files") or generation.get("missing_reviewed_files")
                   or generation.get("generated_files_complete") is False
                   or generation.get("reviewed_tests_complete") is False)
    saved = _has_saved_reply(root)
    generated = os.path.lexists(root / "generated_files.json")
    issue = _generated_issue(root) if generated else (_draft_issue(root) if saved else "")
    candidates = [] if deadline else choices(root)
    blocked = bool(blocked or issue)
    rename = saved and not generated and not deadline and not issue and can_rename(root)
    options = {"can_rename": bool(rename), "has_saved_reply": saved, "has_generated_files": generated, "batch_replies": candidates,
               "execution_blocked": blocked, "can_resume_reply": saved and not generated and not deadline and not issue and not rename,
               "can_execute": generated and not blocked and not deadline}
    if not issue and not _recoverable(options) and not deadline:
        if blocked:
            issue = "测试文件不完整，无法执行。"
        elif (root / "batch_results.json").exists() or (root / "model_reply.txt").exists():
            issue = "没有可核实的非空回复，请检查原文、批次记录和内容摘要。"
    options["unavailable_reason"] = issue
    return options


def _recoverable(options):
    return bool(options.get("can_rename") or options["batch_replies"] or options["can_resume_reply"] or options["can_execute"])


def _has_saved_reply(root: Path) -> bool:
    return _reply_content_state(root) is True


def _unstarted_deadline(root):
    """Do not classify missing/corrupt execution summaries for actual runs as timeouts."""
    if any(os.path.lexists(root / name) for name in (
            "attempts", "generated_tests", "reviewed_tests", "generated_files.json")):
        return False
    if _reply_content_state(root) is not False:
        return False
    from .offline_replies import _record
    try:
        replies = root / "batch_replies"
        if os.path.lexists(replies):
            if runner._is_link_like(replies) or not replies.is_dir() or next(replies.iterdir(), None) is not None:
                return False
        cloud = _record(root, "aup_execution.json")
        stats = cloud.get("stats") or {}
        attempts = cloud.get("attempts") or []
        if (cloud.get("accepted_request_count") or cloud.get("cloud_inference_ok_count")
                or any(a.get("ok_count") or a.get("inference_seconds_total") for a in attempts)
                or any(r.get("status") == "ok" or r.get("chars") or r.get("output_tokens")
                       for r in cloud.get("request_results") or [])):
            return False
        if os.path.lexists(root / "batch_results.json"):
            batch = _record(root, "batch_results.json")
            if (batch.get("accepted_request_count") or batch.get("accepted_files")
                    or any(r.get("ok") or r.get("status") == "ok" or r.get("accepted_files")
                           for r in batch.get("requests") or [])):
                return False
        return (cloud.get("state") == "PARTIAL" and type(stats.get("total")) is int
                and stats["total"] > 0 and type(stats.get("pending")) is int
                and stats.get("pending") == stats["total"]
                and type(stats.get("ok")) is int and stats["ok"] == 0
                and type(stats.get("inference_seconds")) in (int, float) and stats["inference_seconds"] == 0
                and bool(attempts) and attempts[-1].get("manifest_status") == "deadline")
    except (ValueError, OSError, TypeError, AttributeError, KeyError, RecursionError):
        return False


def _experiment_metrics(root, attempt, sc, es, es_read, run_status):
    """A failed generation has no local command result. Never change actual attempts."""
    summary = {**es, "run_status": run_status}
    card, counts, audit = _scorecard_with_metrics(sc, summary, es_read)
    if (attempt is None and run_status in {"failed", "cancelled", "needs_attention", "finished"}
            and not sc and not es and es_read.get("status") == "missing"):
        from .offline_replies import rejected_before_execution, single_reply_rejected, stopped_before_reply
        deadline = run_status != "cancelled" and _unstarted_deadline(root)
        single = run_status == "failed" and single_reply_rejected(root)
        stopped = stopped_before_reply(root, run_status)
        from .offline_replies import can_rename
        collision = run_status == "failed" and can_rename(root)
        if collision or deadline or stopped or single or (run_status == "failed" and rejected_before_execution(root)):
            reason = ("云端剩余时间不足，请求未开始生成，未执行本地测试。"
                      if deadline else "模型回复未通过格式或完整性检查，未生成测试文件，未执行本地测试。")
            source = "aup_execution" if deadline else "model_reply_parse" if single else "batch_results"
            if collision:
                reason = "目标文件重名，未写入生成稿，未执行测试、覆盖率或变异。"
                source = "model_reply_parse"
            if stopped:
                reason = "模型生成阶段已取消，未执行本地测试。" if run_status == "cancelled" else "模型调用未产生可用回复，未执行本地测试。"
                source = "run_status_history" if run_status == "cancelled" else "model_calls"
            for key in ("tests", "line_coverage", "branch_coverage", "mutation"):
                if card["metric_states"].get(key) == "execution_failed" or (deadline and key == "tests") or stopped or collision:
                    card["metric_states"][key] = "not_executed"
                    card["metric_details"][key].update(state="not_executed", reason=reason, source=source)
            card["evidence_status"] = "not_executed"
    return card, counts, audit


def _deadline_before_generation(card, attempt):
    tests = (card.get("metric_details") or {}).get("tests") or {}
    return (attempt is None and card.get("evidence_status") == "not_executed"
            and tests.get("source") == "aup_execution" and tests.get("state") == "not_executed")


def _report_status(status, deadline, needs_attention):
    # Older templates stored "finished" for an unknown needs_attention label.
    # Correct the presentation only, without changing the job or cleanup state.
    if deadline and needs_attention:
        return "needs_attention", "待人工处理"
    return status, runner.STATUS_LABELS.get(status, status)


def _scorecard_with_metrics(sc, es, execution_read=None):
    """以 execution_summary 中的当前报告为权威解析各指标，隔离过期评分卡缓存。

    委托模板核心 resolve_scorecard，使 CLI/Notebook/Web/导出共享同一套状态与缓存有效性规则：
    读取状态（缺失/不可读/空/语法错误/截断/非对象/有效）一并传入；当前摘要损坏、metrics
    类型非法或缺失可信旧格式证据时清空全部旧指标派生值并保留原因；覆盖率/变异按各自报告
    独立判断；只有可信旧格式评分卡按 legacy 来源标注保留。返回三元组以兼容既有调用。
    """
    try:
        try:
            resolved, summary, audit = runner.resolve_scorecard(
                sc, es, execution_read=execution_read)
        except TypeError:
            # 兼容仅接受两个位置参数的外部包装/测试替身；正式解析器始终接收读取状态。
            import inspect
            try:
                parameters = inspect.signature(runner.resolve_scorecard).parameters.values()
            except (TypeError, ValueError):
                raise
            accepts_read = any(
                item.name == "execution_read" or item.kind == inspect.Parameter.VAR_KEYWORD
                for item in parameters)
            if accepts_read:
                raise
            resolved, summary, audit = runner.resolve_scorecard(sc, es)
        return resolved, summary, audit
    except Exception as exc:  # noqa: BLE001 - 解析器异常也不能回退旧成功缓存
        cleaned = dict(sc) if isinstance(sc, dict) else {}
        read_meta = _read_json_meta(execution_read)
        reason = f"指标重算异常，旧缓存已隔离：{exc}"
        audit = {"partial": True, "warnings": [reason], "unparsed_reports": [],
                 "integrity_issues": [], "excluded_stage_reports": [], "reports": [],
                 "conflicts": [], "summary_read_status": read_meta.get("status") or "",
                 "summary_read_reason": read_meta.get("reason") or ""}
        cleaned["test_counts"] = None
        cleaned["use_cases"] = None
        cleaned["passed"] = None
        cleaned["assertions"] = None
        cleaned["assertions_per_case"] = None
        cleaned["generated_use_cases"] = None
        cleaned["generated_assertions_per_case"] = None
        cleaned["coverage_scope"] = None
        cleaned["test_origin"] = None
        for key in ("failed", "errors", "skipped", "pass_rate"):
            cleaned.pop(key, None)
        for key in ("line_covered", "line_total", "line_ratio", "branch_covered",
                    "branch_total", "branch_ratio", "coverage_gaps", "mutation_gaps"):
            cleaned[key] = None
        cleaned["mutation_scores"] = []
        cleaned["mutation_rates"] = {}
        cleaned["valid"] = False
        cleaned["provenance"] = {}
        cleaned["scorecard_source"] = "recompute_exception"
        cleaned["cache_provenance"] = "recompute_exception"
        states = dict(cleaned.get("metric_states") or {}) if isinstance(cleaned.get("metric_states"), dict) else {}
        states.update({"tests": "stale", "line_coverage": "stale",
                       "branch_coverage": "stale", "mutation": "stale"})
        cleaned["metric_states"] = states
        details = dict(cleaned.get("metric_details") or {}) if isinstance(cleaned.get("metric_details"), dict) else {}
        for key, stage, definition in (
                ("tests", "test", "ordinary_stage_unique_identity_counts (mutation excluded)"),
                ("line_coverage", "coverage", "covered_lines / executable_lines"),
                ("branch_coverage", "coverage", "covered_branches / total_branches"),
                ("mutation", "mutation", "killed / (killed + survived) per mutation tool")):
            details[key] = {
                "state": "stale", "value": None, "source": "execution_summary.metrics",
                "stage": stage, "definition": definition,
                "numerator": None, "denominator": None, "reports": [], "completeness": "unavailable",
                "uncertainty": "", "reason": reason,
                "cache_used": False, "cache_provenance": "recompute_exception", "conflicts": [],
            }
        cleaned["metric_details"] = details
        cleaned["test_count_audit"] = audit
        cleaned["partial_reasons"] = [reason]
        cleaned["evidence_status"] = "invalid"
        return cleaned, None, audit


def _canonical_aup_status(exp_dir: Path, att: Path | None = None) -> dict[str, Any]:
    """读取实验目录真实产物生成统一 AUP 阶段状态（兼容历史缺失字段，不推断成功）。

    构建异常时返回安全降级状态（不回退旧云端计数冒充模板接受口径）。
    """
    try:
        candidate = utt_aup_status.build_from_directory(exp_dir, att)
        if not utt_aup_status.status_is_usable(candidate):
            shape_errors = utt_aup_status.status_shape_errors(candidate)
            return utt_aup_status.error_status(
                "统一 AUP 状态结构校验失败：" + ",".join(shape_errors))
        return candidate
    except Exception as exc:  # noqa: BLE001 - 状态读取失败不阻断实验列表/详情
        return utt_aup_status.error_status(f"统一 AUP 状态读取失败：{type(exc).__name__}: {exc}")


def _merge_aup_canonical(raw: Any, canonical: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """保留云端原始字段/request_results，同时以模板统一口径覆盖接受/失败计数与文件保留声明。"""
    if not isinstance(raw, Mapping):
        return None
    merged = dict(raw)
    status = canonical if isinstance(canonical, Mapping) else {}
    gen = status.get("generation") if isinstance(status.get("generation"), Mapping) else {}
    files = status.get("files_preserved") if isinstance(status.get("files_preserved"), Mapping) else {}
    if gen:
        raw_accepted = raw.get("accepted_request_count")
        raw_failed = raw.get("failed_request_count")
        merged.update({
            "acceptance_scope": "template_accepted_requests_with_cloud_inference_stats",
            "request_count": gen.get("request_count") if gen.get("request_count") is not None
            else raw.get("request_count"),
            "accepted_request_count": gen.get("accepted_request_count"),
            "failed_request_count": gen.get("failed_request_count"),
            "partial_failure": gen.get("partial_failure"),
            "cloud_inference_ok_count": gen.get("cloud_inference_ok_count",
                                                raw.get("cloud_inference_ok_count", raw_accepted)),
            "cloud_inference_failed_count": gen.get("cloud_inference_failed_count",
                                                    raw.get("cloud_inference_failed_count", raw_failed)),
            "raw_cloud_accepted_request_count": raw_accepted,
            "raw_cloud_failed_request_count": raw_failed,
            "conflict_count": gen.get("conflict_count"),
            "materialized_file_count": gen.get("materialized_file_count"),
            "materialized_files": list(gen.get("materialized_files") or []),
            "files_preserved_claim": bool(files.get("claim_allowed")),
            "files_preserved_text": str(files.get("text") or ""),
            "generation_state": gen.get("state"),
            "generation_state_label": gen.get("state_label"),
            "data_completeness": gen.get("data_completeness"),
            "missing_fields": list(gen.get("missing_fields") or []),
            "inconsistent_fields": list(gen.get("inconsistent_fields") or []),
            "accepted_request_count_state": gen.get("accepted_request_count_state"),
            "failed_request_count_state": gen.get("failed_request_count_state"),
            "outcome_state": (status.get("outcome") or {}).get("state"),
            "outcome_label": (status.get("outcome") or {}).get("label"),
            "validated_request_count": gen.get("validated_request_count"),
            "cloud_state": gen.get("cloud_state"),
            "cloud_data_quality": gen.get("cloud_data_quality"),
            "cloud_complete": gen.get("cloud_complete"),
            "cloud_missing_record_count": gen.get("cloud_missing_record_count"),
            "materialization_integrity_state": gen.get("materialization_integrity_state"),
            "generated_files_complete": gen.get("generated_files_complete"),
            "reviewed_tests_complete": gen.get("reviewed_tests_complete"),
            "reviewed_tests_missing": gen.get("reviewed_tests_missing"),
            "missing_generated_files": list(gen.get("missing_generated_files") or []),
            "missing_reviewed_files": list(gen.get("missing_reviewed_files") or []),
            "reviewed_modified_files": list(gen.get("reviewed_modified_files") or []),
            "materialization_recovery_hint": gen.get("materialization_recovery_hint") or "",
            "contradiction_fields": list(gen.get("contradiction_fields") or []),
        })
    return merged


def _attended_revision(record):
    """Project just an immutable revision from an existing real AUP run for local cache matching."""
    if (record.get("model_mode") != "aup" or record.get("aup_transport") != "attended_session"
            or record.get("cloud_simulated")):
        return ""
    hardware = record.get("hardware_evidence")
    evidence = hardware.get("model_commit") if isinstance(hardware, dict) else None
    revisions = {value for value in (record.get("aup_model_revision"), evidence)
                 if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value)}
    return revisions.pop() if len(revisions) == 1 else ""


def list_experiments(runs_dir_str: str | None = None, only_names: set[str] | None = None,
                     cards_out: dict[str, Any] | None = None) -> dict[str, Any]:
    runs_dir = resolve_runs_dir(runs_dir_str)
    with history_lock(runs_dir):
        ensure_workspace_active(runs_dir)
        return _list_history(runs_dir, only_names, cards_out)


def _entries_by_time(folder, *, reverse):
    # An external cleanup can remove a directory after enumeration.
    entries = []
    for entry in folder.iterdir():
        try:
            entries.append((entry.stat().st_mtime, entry))
        except FileNotFoundError:
            continue
    return (p for _, p in sorted(entries, key=lambda row: row[0], reverse=reverse))


def _defect_counts(scorecard):
    """Only return validated counts from this execution, never the injected code."""
    data = scorecard.get("defect") if isinstance(scorecard, dict) else None
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in ("detected", "judged", "injected")
            if type(data.get(key)) is int and 0 <= data[key] <= 9007199254740991}


def _list_history(runs_dir, only_names, cards_out):
    items = []
    if runs_dir.is_dir():
        for entry in _entries_by_time(runs_dir, reverse=True):
            if not entry.is_dir() or entry.name in {"derived", "revision-drafts", "__pycache__"}:
                continue
            if only_names is not None and entry.name not in only_names:
                continue
            if not (entry / "run.json").is_file() and not (entry / "attempts").is_dir():
                continue
            rj = _safe_read_json(entry / "run.json")
            att = _latest_attempt_dir(entry)
            sc_read = _read_json_record(att / "scorecard.json") if att else {
                "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
            es_read = _read_json_record(att / "execution_summary.json") if att else {
                "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
            sc = sc_read["data"] if sc_read.get("status") == "valid" else {}
            es = es_read["data"] if es_read.get("status") == "valid" else {}
            bl = _safe_read_json(entry / "baseline.json")
            cp = _safe_read_json(att / "comparison.json") if att else {}
            run_status = str(rj.get("status") or "")
            sc, test_counts, test_audit = _experiment_metrics(
                entry, att, sc, es, es_read, run_status)
            summary_read = _read_json_meta(es_read)
            if isinstance(cards_out, dict):
                cards_out[entry.name] = sc
            review_label, review_required = round_review.archive_summary(att)
            mutation_tools = _mutation_summary(sc)
            role = cs.classify_baseline_role(rj)
            status = rj.get("status") or ("finished" if sc else "created")
            aup_execution = _safe_read_json(entry / "aup_execution.json") if (entry / "aup_execution.json").is_file() else {}
            aup_attention = aup_execution.get("attention") if isinstance(aup_execution.get("attention"), dict) else None
            if not aup_attention:
                aup_attention = rj.get("aup_attention") if isinstance(rj.get("aup_attention"), dict) else {}
            if not aup_attention and aup_execution:
                aup_attention = aup_service.attention_for_summary(aup_execution)
            aup_needs_attention = bool(
                rj.get("aup_needs_attention") or (aup_attention or {}).get("required")
                or aup_execution.get("needs_attention"))
            deadline = _deadline_before_generation(sc, att)
            status, status_label = _report_status(status, deadline, aup_needs_attention)
            aup_shutdown = rj.get("aup_shutdown") if isinstance(rj.get("aup_shutdown"), dict) else {}
            if not aup_shutdown and isinstance(aup_execution.get("shutdown"), dict):
                aup_shutdown = aup_execution.get("shutdown") or {}
            has_aup_evidence = bool(
                aup_execution or (entry / "batch_results.json").is_file()
                or str(rj.get("model_mode") or "").lower() == "aup" or rj.get("aup_batch_mode"))
            aup_timing_view = (utt_aup_timing.normalize_aup_summary_timing(aup_execution)
                               if isinstance(aup_execution, dict) and aup_execution else {})
            list_model_load = ((aup_timing_view.get("timing") or {}).get("model_load_seconds")
                               if isinstance(aup_timing_view.get("timing"), dict) else {}) or {}
            canonical_status = _canonical_aup_status(entry, att) if has_aup_evidence else {}
            canonical_gen = canonical_status.get("generation") if isinstance(
                canonical_status.get("generation"), Mapping) else {}
            if canonical_gen:
                list_request_count = (canonical_gen.get("request_count")
                                      if canonical_gen.get("request_count") is not None
                                      else (rj.get("aup_request_count") if rj.get("aup_request_count") is not None
                                            else aup_execution.get("request_count")))
                list_accepted_count = canonical_gen.get("accepted_request_count")
                list_failed_count = canonical_gen.get("failed_request_count")
                list_partial = canonical_gen.get("partial_failure")
            else:
                list_request_count = (rj.get("aup_request_count") if rj.get("aup_request_count") is not None
                                      else aup_execution.get("request_count"))
                list_accepted_count = (rj.get("aup_accepted_request_count")
                                       if rj.get("aup_accepted_request_count") is not None
                                       else aup_execution.get("accepted_request_count"))
                list_failed_count = (rj.get("aup_failed_request_count")
                                     if rj.get("aup_failed_request_count") is not None
                                     else aup_execution.get("failed_request_count"))
                list_partial = (rj.get("aup_partial_failure") if rj.get("aup_partial_failure") is not None
                                else aup_execution.get("partial_failure"))
            recovery = _recovery_options(entry, canonical_gen, deadline)
            items.append({
                "name": entry.name,
                "path": str(entry),
                "display_name": rj.get("display_name") or entry.name,
                "automatic_title": organization.auto_title(rj),
                "variant": rj.get("variant") or "",
                "design_id": rj.get("design_id") or "",
                "design_role": rj.get("design_role") or "baseline",
                "role": role,
                "role_category": role["category"],
                "role_label": role["label"],
                "revision_round": int(rj.get("revision_round") or 0),
                "round_state": rj.get("round_state") or "",
                "project_name": Path(str(rj.get("project_dir") or "")).name,
                "project_dir": rj.get("project_dir") or "",
                "model": rj.get("model") or "",
                "model_mode": rj.get("model_mode") or cs.infer_model_mode(rj),
                "retry_invalid_reply": rj.get("retry_invalid_reply") if type(rj.get("retry_invalid_reply")) is bool else None,
                "aup_transport": rj.get("aup_transport") or "",
                "aup_session_id": rj.get("aup_session_id") or "",
                "aup_model_revision": _attended_revision(rj),
                "aup_dtype": rj.get("aup_dtype") if rj.get("aup_transport") == "attended_session" else None,
                "has_cloud_billing": bool(rj.get("cloud_billing")),
                "aup_job_id": rj.get("aup_job_id") or aup_execution.get("aup_job_id") or "",
                "aup_state": aup_execution.get("state") or rj.get("aup_state") or "",
                "aup_mock": str(rj.get("model_mode") or "").lower() == "aup",
                "aup_attention": aup_attention or {},
                "aup_needs_attention": aup_needs_attention,
                "aup_shutdown": aup_shutdown,
                "aup_batch_mode": rj.get("aup_batch_mode") or aup_execution.get("batch_mode") or "",
                "aup_request_count": list_request_count,
                "aup_accepted_request_count": list_accepted_count,
                "aup_failed_request_count": list_failed_count,
                "aup_partial_failure": list_partial,
                "aup_cloud_inference_ok_count": (canonical_gen.get("cloud_inference_ok_count")
                                                 if canonical_gen else aup_execution.get("accepted_request_count")),
                "aup_cloud_inference_failed_count": (canonical_gen.get("cloud_inference_failed_count")
                                                     if canonical_gen else aup_execution.get("failed_request_count")),
                "aup_conflict_count": canonical_gen.get("conflict_count") if canonical_gen else None,
                "aup_materialized_file_count": canonical_gen.get("materialized_file_count")
                if canonical_gen else None,
                "aup_data_completeness": canonical_gen.get("data_completeness") if canonical_gen else None,
                "aup_files_preserved_claim": bool((canonical_status.get("files_preserved") or {}).get("claim_allowed"))
                if canonical_status else None,
                "aup_generation_state": canonical_gen.get("state") if canonical_gen else None,
                "aup_generation_state_label": canonical_gen.get("state_label") if canonical_gen else None,
                "aup_outcome_state": (canonical_status.get("outcome") or {}).get("state") if canonical_status else None,
                "aup_outcome_label": (canonical_status.get("outcome") or {}).get("label") if canonical_status else None,
                "aup_test_execution_state": ((canonical_status.get("stages") or {}).get("test_execution") or {}).get("status")
                if canonical_status and isinstance(canonical_status.get("stages"), dict) else None,
                "aup_test_execution_data_quality": ((canonical_status.get("stages") or {}).get("test_execution") or {}).get("data_quality")
                if canonical_status and isinstance(canonical_status.get("stages"), dict) else None,
                "aup_status_summary": utt_aup_status.compact_summary(canonical_status) if canonical_status else None,
                "aup_files_preserved_text": (canonical_status.get("files_preserved") or {}).get("text")
                if canonical_status else None,
                "aup_validated_request_count": canonical_gen.get("validated_request_count"),
                "aup_cloud_state": canonical_gen.get("cloud_state"),
                "aup_cloud_data_quality": canonical_gen.get("cloud_data_quality"),
                "aup_cloud_complete": canonical_gen.get("cloud_complete"),
                "aup_cloud_missing_record_count": canonical_gen.get("cloud_missing_record_count"),
                "aup_cloud_missing_status_count": canonical_gen.get("cloud_missing_status_count"),
                "aup_cloud_unknown_count": canonical_gen.get("cloud_unknown_count"),
                "aup_cloud_excess_record_count": canonical_gen.get("cloud_excess_record_count"),
                "aup_cloud_duplicate_count": canonical_gen.get("cloud_duplicate_count"),
                "aup_integrity_state": canonical_gen.get("materialization_integrity_state"),
                "aup_generated_files_complete": canonical_gen.get("generated_files_complete"),
                "aup_reviewed_tests_complete": canonical_gen.get("reviewed_tests_complete"),
                "aup_reviewed_tests_missing": canonical_gen.get("reviewed_tests_missing"),
                "aup_missing_generated_files": list(canonical_gen.get("missing_generated_files") or []),
                "aup_missing_reviewed_files": list(canonical_gen.get("missing_reviewed_files") or []),
                "aup_reviewed_modified_files": list(canonical_gen.get("reviewed_modified_files") or []),
                "aup_materialization_recovery_hint": canonical_gen.get("materialization_recovery_hint") or "",
                "aup_contradiction_fields": list(canonical_gen.get("contradiction_fields") or []),
                "aup_model_load_seconds": list_model_load.get("value"),
                "aup_model_load_seconds_state": list_model_load.get("state"),
                "aup_model_load_seconds_source": list_model_load.get("source"),
                "aup_model_load_attempts": list_model_load.get("by_attempt") or [],
                "aup_timing": aup_timing_view.get("timing") if isinstance(aup_timing_view, dict) else None,
                "framework": rj.get("framework") or "",
                "language": langs.detect_project_languages(entry)["primary_language"] if False else (es.get("language") or ""),
                "focus_files": rj.get("focus_files") or [],
                "status": status,
                "status_label": status_label,
                "failure_stage": rj.get("failure_stage") or "",
                "failure_reason": rj.get("failure_reason") or "",
                "created_at": rj.get("created_at") or "",
                "finished_at": rj.get("finished_at") or "",
                "baseline_experiment": bl.get("experiment") or "",
                "baseline_path": bl.get("experiment_path") or "",
                "attempt": att.name if att else "",
                "test_version": es.get("test_version") if att else None,
                "executed_modified_file_count": runner.executed_modified_count(es) if att else None,
                "saved_review_label": review_label,
                "saved_review_required": review_required,
                "has_comparison": bool(cp),
                "recoverable": _recoverable(recovery),
                "recovery_unavailable_reason": recovery["unavailable_reason"],
                "metric_states": sc.get("metric_states") or {},
                "metric_details": sc.get("metric_details") or {},
                "metric_state_labels": runner.METRIC_STATE_LABELS,
                "execution_summary_read": summary_read,
                "execution_summary_status": summary_read.get("status") or "",
                "execution_summary_reason": summary_read.get("reason") or "",
                "scorecard_read": _read_json_meta(sc_read),
                "scorecard_source": sc.get("scorecard_source") or "",
                "cache_provenance": sc.get("cache_provenance") or "",
                "evidence_status": sc.get("evidence_status") or "",
                "partial_reasons": sc.get("partial_reasons") or [],
                "test_counts": test_counts,
                "test_count_audit": test_audit,
                "test_scope": execution_scope(es.get("test_scope")),
                "mutation_tools": mutation_tools,
                # A missing historical setting says nothing about the command used.
                # Never expose command text to the list or infer from current run.json.
                "mutation_skipped": (isinstance(es.get("stages"), dict)
                                     and isinstance(es["stages"].get("变异测试"), dict)
                                     and es["stages"]["变异测试"].get("status") == "已跳过"),
                "mutation_command_empty": (isinstance(es.get("settings"), dict)
                                           and es["settings"].get("mutation_command") == []),
                "evaluation_sha256": round_review.evaluation_identity(es),
                "defect_sample_sha256": runner.defect_sample_id(sc.get("defect")),
                "defect_counts": _defect_counts(sc),
                "metrics": {
                    "coverage_scope": sc.get("coverage_scope"),
                    "use_cases": sc.get("use_cases"),
                    "passed": sc.get("passed"),
                    "test_counts": test_counts,
                    "assertions": sc.get("assertions"),
                    "coverage_unit": sc.get("coverage_unit", "unknown"),
                    "line_covered": sc.get("line_covered"),
                    "line_total": sc.get("line_total"),
                    "line_ratio": sc.get("line_ratio"),
                    "branch_covered": sc.get("branch_covered"),
                    "branch_total": sc.get("branch_total"),
                    "branch_ratio": sc.get("branch_ratio"),
                    "mutation_rate": mutation_tools[0]["effective_rate"] if mutation_tools else None,
                    "mutation_tools": mutation_tools,
                    "coverage_gaps": sc.get("coverage_gaps"),
                    "mutation_gaps": sc.get("mutation_gaps"),
                    "defect_rate": (sc.get("defect") or {}).get("rate") if isinstance(sc.get("defect"), dict) else None,
                    "provenance_ratio": (sc.get("provenance") or {}).get("ratio") if isinstance(sc.get("provenance"), dict) else None,
                    "valid": sc.get("valid"),
                    "test_scope": execution_scope(es.get("test_scope")),
                    "token_total": runner.experiment_token_total(rj),
                    "wall_seconds": es.get("wall_seconds"),
                },
            })
    grouping_error = ""
    try:
        display = organization.listing(runs_dir)
    except (ValueError, OSError):
        display = {}
        grouping_error = "暂时无法读取实验分组。原始报告仍可查看，请检查空间内的分组文件。"
    for item in items:
        item["organization"] = display.get(item["name"])
    _, reports, _ = _aggregation_snapshot(runs_dir)
    return {
        "runs_dir": str(runs_dir),
        "organization_error": grouping_error,
        "count": len(items),
        "experiments": items,
        "has_summary": bool(reports.get("Summary.md")),
        "has_index": bool(reports.get("实验索引.md")),
        "baseline_groups": {
            "baseline": [i["name"] for i in items if i["role_category"] == "baseline"],
            "revision": [i["name"] for i in items if i["role_category"] == "revision"],
            "comparison": [i["name"] for i in items if i["role_category"] == "comparison"],
            "sample": [i["name"] for i in items if i["role_category"] == "sample"],
        },
    }


def _resolve_experiment_dir(runs_dir_str: str | None, exp_name: str) -> Path:
    runs_dir = resolve_runs_dir(runs_dir_str)
    if not exp_name or "/" in exp_name or "\\" in exp_name or ".." in exp_name or exp_name in {".", ".."}:
        raise ValueError("非法的实验目录名。")
    target = (runs_dir / exp_name).resolve()
    if runs_dir.resolve() not in target.parents or not target.is_dir():
        raise FileNotFoundError(f"找不到实验目录：{exp_name}")
    return target


def _read_test_files(root: Path, limit: int = 200_000, *, digests=None) -> list[dict[str, Any]]:
    result = []
    if root.is_dir() and root.resolve() == root:
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.resolve() == p and p.stat().st_nlink == 1:
                rel = p.relative_to(root).as_posix()
                # Read text and its edit precondition from the same bytes. Keep oversized
                # files read-only even when the visible prefix matches another version.
                try:
                    with open(runner.long_path(p), "rb") as stream:
                        raw = stream.read(limit * 4 + 4)
                        if digests is not None:
                            digest = hashlib.sha256(raw)
                            while block := stream.read(256 * 1024):
                                digest.update(block)
                            digests[rel] = digest.hexdigest()
                    sample = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                    preview = len(raw) >= limit * 4 + 4 or len(sample) > limit or "\ufffd" in sample or "\x00" in sample
                except OSError:
                    raw, sample, preview = b"", "", True
                result.append({"path": rel, "content": sample[:limit], "preview_only": preview,
                               "content_sha256": None if preview else hashlib.sha256(raw).hexdigest()})
    return result


def _test_snapshots(root, generated, reviewed):
    """Bind just the manifest entries the runner consumes, not unlisted editor files."""
    try:
        names = runner._attempt_json(root, "generated_files.json")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            return {}, None
        original = {n: generated[n] for n in names}
        edited = {n: reviewed[n] for n in names}
    except (OSError, KeyError, ValueError, RuntimeError, TypeError):
        return {}, None
    return {
        "original": runner.test_input_fingerprint("original", original, original),
        "reviewed": runner.test_input_fingerprint("reviewed", original, edited),
    }, original != edited


def _revision_unchanged(exp_dir: Path) -> bool | None:
    """Compare complete generated files with the previous execution used for feedback."""
    from .offline_replies import _file
    if not (exp_dir / "revision_meta.json").is_file():
        return None
    try:
        previous = _safe_read_json(_file(exp_dir, "base_tests.json"))
        if not previous or not all(isinstance(v, str) for v in previous.values()):
            return None
        root = exp_dir / "generated_tests"
        if root.resolve() != root or not root.is_dir():
            return None
        files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
        if not files:
            return None
        if files != set(previous):
            return False
        for name in files:
            path = _file(root, runner.relative_path(name))
            expected = previous[name].encode("utf-8")
            if path.stat().st_size != len(expected) or path.read_bytes() != expected:
                return False
        return True
    except (OSError, ValueError, RuntimeError, TypeError):
        return None


def external_evidence(exp_dir):
    from .offline_replies import _file
    log = ml.load_call_log(_file(exp_dir, "model_calls.json"))
    trusted, counts = ml.call_log_view(log)
    calls = [entry for row in trusted if (entry := ml.call_evidence.project(row))]
    return {"schema": "utt.external-evidence/1", "calls": calls, "retained": len(calls),
            "retained_rows": counts["retained_rows"], "duplicate_ids": counts["duplicate_ids"],
            "disputed_ids": counts["disputed_ids"], "warning": counts["warning"],
            "omitted": counts["count"] - len(calls), "total_calls": counts["total_count"],
            "scope": "仅本实验留存的本机与外部 API 结构化证据。旧记录、缺失记录不补推。估算不代表账单。"}


def _call_log_summary(exp_dir: Path, *, deadline_hint: str = "") -> dict[str, Any]:
    log = ml.load_call_log(exp_dir / "model_calls.json")
    calls, counts = ml.call_log_view(log)

    def project(call):
        zero_generation = bool(deadline_hint and call.get("error_kind") == "aup_partial_failure")
        hint = call.get("recovery_hint")
        if zero_generation:
            hint = deadline_hint
        elif call.get("error_kind") == "http_5xx" and call.get("ambiguous") is True:
            # Older logs suggested retrying an uncertain charge. Leave the recorded log intact.
            hint = ml.recovery_hint("http_5xx")
        evidence = ml.call_evidence.project(call)
        usage = call.get("usage")
        if evidence and evidence["evidence_conflict"]:
            call = dict(call, params=None, attempts=[])
            for field in ("requested_model", "response_model"):
                if field in evidence["conflict_fields"]:
                    call[field] = None
            if not evidence["endpoint_sha256"]:
                call["endpoint_host"] = None
            # Do not expose the unchecked duplicate amount or counters through the detail view.
            cost = evidence["cost"]
            usage = {**evidence["tokens"], "cost": {
                "actual_charge": cost["actual"], "currency": cost["currency"],
                "knowledge": ml.COST_REPORTED if cost["actual"] is not None else ml.COST_UNKNOWN,
            }}
        return {
            "call_id": call.get("call_id"), "phase": call.get("phase"), "status": call.get("status"),
            "request_label": call.get("request_label"),
            "requested_model": call.get("requested_model"), "response_model": call.get("response_model"),
            "endpoint_host": call.get("endpoint_host"),
            "attempt_no": call.get("attempt_no"), "total_attempts": call.get("total_attempts"),
            "error_kind": call.get("error_kind"), "error_message": call.get("error_message"),
            "recovery_status": call.get("recovery_status"),
            "recovery_hint": hint,
            "ambiguous": call.get("ambiguous"),
            "response_saved": False if zero_generation else call.get("response_saved"),
            "raw_reply_path": call.get("raw_reply_path"), "finish_reason": call.get("finish_reason"),
            "usage": usage, "duration_seconds": call.get("duration_seconds"),
            "started_at": call.get("started_at"), "finished_at": call.get("finished_at"),
            "api_evidence": evidence,
            "params": call.get("params"), "prompt_chars": call.get("prompt_chars"),
            "estimated_prompt_tokens": call.get("estimated_prompt_tokens"), "budget": call.get("budget"),
            "attempts": call.get("attempts") or [],
        }

    latest = next((c for c in reversed(calls) if c.get("status") != "ok"), None)
    return {"calls": [project(call) for call in calls[-40:]], **counts,
            "updated_at": log.get("updated_at", ""),
            "latest_error": project(latest) if latest is not None else None}


def contribution_inputs(root, name):
    """Pin extra local executions to the exact saved attempt, including edited test bytes."""
    from .offline_replies import _file, _record, _snapshot_digest

    att = root / "attempts" / name
    if (not re.fullmatch(r"run-[\w.-]+", name) or att.resolve() != att or not att.is_dir()
            or runner._is_link_like(att) or runner._is_link_like(att.parent)):
        raise ValueError("请选择有效的执行批次。")
    source = runner.require_revision_snapshot(root)
    summary = _record(att, "execution_summary.json")
    cfg = _record(att / "inputs", "run.json")
    recorded = summary.get("executed_sha256")
    if not isinstance(recorded, dict) or not recorded:
        raise ValueError("没有可核对的实际执行稿，不能计算覆盖贡献。")
    if not runner.command_steps(cfg.get("coverage_command")):
        raise ValueError("此批次未配置覆盖率命令，无法计算覆盖贡献。")
    files = {}
    for rel, digest in recorded.items():
        src = _file(att / "executed_tests", runner.relative_path(rel))
        if hashlib.sha256(src.read_bytes()).hexdigest() != digest:
            raise ValueError("执行稿与记录不一致，请核对批次。")
        files[rel] = src
    artifacts = {}
    for rel in summary.get("artifacts") or []:
        if not isinstance(rel, str) or not rel.replace("\\", "/").startswith("coverage/"):
            continue
        src = _file(att, runner.relative_path(rel))
        with src.open("rb") as stream:
            artifacts[rel] = hashlib.file_digest(stream, "sha256").hexdigest()
    if not artifacts:
        raise ValueError("所选批次缺少覆盖率报告，请先核对执行阶段。")
    if (att / "coverage/command.log").is_file():
        logfile = _file(att, "coverage/command.log")
        with logfile.open("rb") as stream:
            artifacts["coverage/command.log"] = hashlib.file_digest(stream, "sha256").hexdigest()
    binding = {"attempt": name, "snapshot": _snapshot_digest(root), "summary": baseline_digest(summary),
               "inputs": baseline_digest(cfg), "artifacts": artifacts}
    return binding, source, cfg, files


def _contribution_path(root, name):
    path = root / "contributions" / (name + ".json")
    if (path.resolve() != path or runner._is_link_like(path.parent) or runner._is_link_like(path)
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))):
        raise ValueError("覆盖贡献存放路径异常。")
    return path


def _checked_counts(raw):
    if not isinstance(raw, dict):
        return None
    counts = {k: raw.get(k) for k in ("passed", "failed", "errors", "skipped")}
    if not all(type(v) is int and 0 <= v < 2**53 for v in counts.values()):
        return None
    total = sum(counts.values())
    if total >= 2**53 or ("total" in raw and (type(raw["total"]) is not int or raw["total"] != total)):
        return None
    return {**counts, "total": total}


def generated_counts(detail):
    return _checked_counts(runner.observed_generated_counts(detail))


def _contribution_view(report):
    """Counters only. No source paths, trace data, test names or command output."""
    def obj(value):
        return value if isinstance(value, dict) else {}

    def counts(value):
        data = obj(value)
        checked = _checked_counts(data.get("test_counts")) if data.get("counts_reliable") is True else None
        return {"counts_reliable": checked is not None, "test_counts": checked}

    generated = obj(report.get("generated"))
    project = obj(obj(report.get("scopes")).get("project"))
    comparable = report.get("comparable") is True and project.get("comparable") is True

    def metric(key):
        item = obj(project.get(key))
        denom = item.get("denominator")
        if type(denom) is not int or not 0 < denom < 2**53:
            return None
        ok = comparable and item.get("comparable") is True
        result = {"denominator": denom, "comparable": ok}
        for name in ("baseline_covered_count", "combined_covered_count", "generated_only_covered_count", "added_count"):
            value = item.get(name)
            if name == "added_count" and not ok:
                value = None
            result[name] = value if type(value) is int and 0 <= value <= denom else None
        return result

    return {"available": report.get("available") is True, "comparable": comparable,
            "coverage_scope": "indexed_project_sources",
            "unit": "statement" if report.get("unit") == "statement" else "line",
            "scopes": {"project": {"line": metric("line"), "branch": metric("branch"),
                                   "statement": metric("statement")}},
            "baseline": counts(report.get("baseline")), "combined": counts(report.get("combined")),
            "generated": {"generated_only_comparable": generated.get("generated_only_comparable") is True,
                          "generated_only_execution": counts(generated.get("generated_only_execution"))}}


def contribution_totals(report):
    if isinstance(report, dict) and report.get("comparable") is True:
        project = (report.get("scopes") or {}).get("project") or {}
        totals = {}
        for scope, key in (("line", "lines_added"), ("branch", "branches_added"),
                           ("statement", "statements_added")):
            value = project.get(scope) or {}
            count, denominator = value.get("added_count"), value.get("denominator")
            if (value.get("comparable") is True and type(count) is int and type(denominator) is int
                    and 0 <= count <= denominator < 2**53 and denominator > 0):
                totals[key] = count
        return totals or None
    return None


def metric_basis(detail):
    """Allowlisted source statistics and denominators, without paths or test names."""
    card = detail.get("scorecard") if isinstance(detail.get("scorecard"), dict) else {}
    scope = card.get("coverage_scope")
    columns = runner.static_test_counts(card)
    columns["coverage_scope"] = scope if scope in ("focus_files", "report_totals") else None
    contribution = detail.get("coverage_contribution")
    added = contribution_totals(contribution) or {}
    for key in ("line", "statement", "branch"):
        name = "branches" if key == "branch" else key + "s"
        columns["project_" + name + "_total"] = (
            contribution["scopes"]["project"][key]["denominator"] if name + "_added" in added else None)
    return columns


def result_columns(detail):
    generated = generated_counts(detail) or {}
    contribution = contribution_totals(detail.get("coverage_contribution")) or {}
    return {"generated_test_" + k: generated.get(k) for k in ("total", "passed", "failed", "errors", "skipped")} | {
        "project_lines_added": contribution.get("lines_added"),
        "project_statements_added": contribution.get("statements_added"),
        "project_branches_added": contribution.get("branches_added"),
        "executed_modified_file_count": detail.get("executed_modified_file_count"), **metric_basis(detail)}


def _bound_contribution(root, att):
    if not att:
        return None
    try:
        path = _contribution_path(root, att.name)
        if not path.is_file():
            return None
        report = _safe_read_json(path)
        if report.get("binding") == contribution_inputs(root, att.name)[0]:
            return _contribution_view(report)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def run_contribution(root, name, binding, log, stage):
    """Re-use the shared collector without changing attempt mtimes or the root CLI report."""
    stage("校验项目快照与实际执行稿")
    current, source, settings, files = contribution_inputs(root, name)
    if current != binding:
        raise ValueError("执行证据在排队期间已变化，请重新核对。")
    path = _contribution_path(root, name)
    with tempfile.TemporaryDirectory(prefix="utt-check-") as scratch:
        box = Path(scratch).resolve()
        run = box / "attempt"
        for rel, src in files.items():
            dest = run / "executed_tests" / runner.relative_path(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        for rel in binding["artifacts"]:
            dest = run / runner.relative_path(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / "attempts" / name / rel, dest)
        atomic_write_json(box / "generated_files.json", list(files))
        summary = _safe_read_json(root / "attempts" / name / "execution_summary.json")
        if baseline_digest(summary) != binding["summary"]:
            raise ValueError("所选执行摘要已经变化，请重新核对。")
        atomic_write_json(run / "execution_summary.json", {"stages": {
            "生成后测试": {"generated_test_evidence": (
                (summary.get("stages") or {}).get("生成后测试") or {}).get("generated_test_evidence")}
        }})
        staged = box / "source"
        runner.unpack_project_snapshot(source, staged, exclude=())
        dependency_project = settings.get("project_dir")
        settings["project_dir"] = str(staged)
        utt_cancel.check_cancelled()
        stage("在独立副本核算测试与项目覆盖差集")
        report = coverage.collect_experiment_coverage_contribution(
            box, staged_dir=staged, settings=settings, original_attempt=run, final_attempt=run,
            dependency_project=dependency_project)
        # The test command can cover a different selection. Only use the
        # archived coverage command's own output to label its suite.
        cov = (summary.get("stages") or {}).get("覆盖率") or {}
        if str(settings.get("framework", "")).startswith("JVM / Gradle") and cov.get("exit_code") == 0:
            reports = [f for f in binding["artifacts"] if f.startswith("coverage/surefire/")
                       and Path(f).match("TEST-*.xml")]
            counts = coverage.gradle_test_counts(run, reports)
            if _checked_counts(counts) and summary.get("test_scope") == "all":
                report["combined"] = {"counts_reliable": True, "test_counts": counts}
                if report["baseline"]["empty_baseline"]:
                    report["generated"]["generated_only_execution"] = report["combined"]
        elif "coverage/command.log" in binding["artifacts"] and cov.get("exit_code") == 0:
            with (run / "coverage/command.log").open("rb") as stream:
                stream.seek(max(0, stream.seek(0, 2) - 1024 * 1024))
                parsed = runner.analyze_text_test_counts(stream.read().decode("utf-8", errors="replace"))
            if parsed.get("status") == "ok" and _checked_counts(parsed.get("counts")):
                suite = {"counts_reliable": True, "test_counts": parsed["counts"]}
                if summary.get("test_scope") == "generated_only":
                    report["generated"]["generated_only_execution"] = suite
                    if report["baseline"]["empty_baseline"]:
                        report["combined"] = suite
                elif summary.get("test_scope") == "all" and not report.get("combined"):
                    report["combined"] = suite
                    if report["baseline"]["empty_baseline"] and not report["generated"].get("generated_only_execution"):
                        report["generated"]["generated_only_execution"] = suite
        utt_cancel.check_cancelled()
        if contribution_inputs(root, name)[0] != binding:
            raise ValueError("执行证据在核算期间已变化，未保存本次结果。")
        report["binding"] = binding
        atomic_write_json(path, report)
    log("覆盖贡献已核算。" if report.get("comparable") else "覆盖证据不足或基线异常，未计算可靠增量。")
    return {"experiment": root.name, "attempt": name, "comparable": report.get("comparable"),
            "available": report.get("available")}


def get_experiment_detail(runs_dir_str: str | None, exp_name: str, attempt_name: str | None = None) -> dict[str, Any]:
    root = resolve_runs_dir(runs_dir_str)
    with history_lock(root):
        exp_dir = _resolve_experiment_dir(str(root), exp_name)
        return _read_experiment_detail(exp_dir, exp_name, attempt_name)


def _read_experiment_detail(exp_dir, exp_name, attempt_name):
    rj = _safe_read_json(exp_dir / "run.json")
    bl = _safe_read_json(exp_dir / "baseline.json")
    attempts_root = exp_dir / "attempts"
    all_attempts = (
        [p.name for p in reversed(round_review.ordered_attempts(
            p for p in attempts_root.iterdir() if p.is_dir()))]
        if attempts_root.is_dir()
        else []
    )
    if attempt_name:
        if attempt_name not in all_attempts:
            raise FileNotFoundError(f"找不到执行记录：{attempt_name}")
        att = attempts_root / attempt_name
    else:
        att = _latest_attempt_dir(exp_dir)
    sc_read = _read_json_record(att / "scorecard.json") if att else {
        "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
    es_read = _read_json_record(att / "execution_summary.json") if att else {
        "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
    sc = sc_read["data"] if sc_read.get("status") == "valid" else {}
    es = es_read["data"] if es_read.get("status") == "valid" else {}
    run_status = str(rj.get("status") or "")
    sc, test_counts_view, test_audit = _experiment_metrics(
        exp_dir, att, sc, es, es_read, run_status)
    summary_read = _read_json_meta(es_read)
    cp = _safe_read_json(att / "comparison.json") if att else {}
    di = _safe_read_json(att / "defect_injection.json") if att else {}
    fb = _safe_read_json(att / "feedback.json") if att else {}
    config_audit = _safe_read_json(exp_dir / "config_audit.json")

    generated_hashes, reviewed_hashes = {}, {}
    tests = _read_test_files(exp_dir / "generated_tests", digests=generated_hashes)
    reviewed_tests_read = _read_test_files(exp_dir / "reviewed_tests", digests=reviewed_hashes)
    reviewed_tests_missing = not reviewed_tests_read and bool(tests)
    reviewed_tests = reviewed_tests_read if reviewed_tests_read else [dict(t, content_sha256="absent") for t in tests]
    reviewed_tests_recovery_hint = (
        "核验稿副本 reviewed_tests/ 缺失或为空；当前展示的是生成稿副本，不代表已完成核验稿恢复或幂等复用。"
        "请检查 generated_files.json 与 reviewed_tests/ 后重新保存/恢复核验稿。"
        if reviewed_tests_missing else "")
    snapshots, has_reviewed_diff = _test_snapshots(exp_dir, generated_hashes, reviewed_hashes)
    executed_tests = _read_test_files(att / "executed_tests") if att else []
    review = round_review.analyze_attempt(att, es, sc, parameters=_temperature_evidence) if att else None
    draft_check = round_review.draft_review(exp_dir, hashes=generated_hashes) if tests else None
    edited_check = (round_review.draft_review(exp_dir, "reviewed", reviewed_hashes)
                    if has_reviewed_diff else None)

    logs: dict[str, str] = {}
    phase_titles = {"baseline": "原项目基线", "test": "生成后测试", "coverage": "覆盖率", "mutation": "变异测试"}
    for key in ("baseline", "test", "coverage", "mutation"):
        if att and (att / key / "command.log").is_file():
            lines = _safe_read_text(att / key / "command.log", limit=400_000).splitlines()
            logs[key] = "\n".join(lines[-200:])
    test_log_tail = "\n".join(logs.get("test", "").splitlines()[-100:])
    stages = es.get("stages") or {}
    stage_cards = []
    for key, title in phase_titles.items():
        item = stages.get(title)
        if item:
            stage_cards.append({
                "key": key, "title": title, "status": item.get("status"),
                "diagnosis": item.get("diagnosis"), "exit_code": item.get("exit_code"),
                "log": item.get("log"), "wall_seconds": item.get("wall_seconds"),
                "detail": item.get("key_error") or item.get("detail") or "",
                "skipped": item.get("status") == "已跳过",
                "subtest_reports": [
                    report["pytest_subtests"] for path, report in (es.get("metrics") or {}).items()
                    if str(path).startswith(key + "/") and isinstance(report, dict)
                    and isinstance(report.get("pytest_subtests"), dict)
                ] if isinstance(es.get("metrics"), dict) else [],
            })

    native_reports = []
    if att:
        if (att / "index.html").is_file():
            native_reports.append({"path": f"attempts/{att.name}/index.html",
                                   "label": "本轮执行汇总 (index.html)"})
        artifacts = es.get("artifacts") or []
        for rel, label in runner.native_report_links(artifacts):
            native_reports.append({"path": f"attempts/{att.name}/{rel}", "label": label})

    # 配置差异（相对基线）与继承审计
    baseline_diff = None
    if bl.get("experiment_path"):
        base_dir = Path(bl["experiment_path"])
        if base_dir.is_dir():
            base_raw = cs.read_experiment_config(base_dir)
            current_raw = cs.read_experiment_config(exp_dir)
            if base_raw:
                full_diff = cs.diff_configuration(base_raw, current_raw)
                baseline_diff = _diff_payload(full_diff)
                # 旧接口的 rows 表示“发生变化的行”（前端/报告直接渲染）
                baseline_diff["rows"] = baseline_diff["changed_rows"]
    status = rj.get("status") or ("finished" if sc else "created")
    usage = runner.experiment_usage(rj)
    usage = {**usage, "total_tokens": runner.ledger_token_total(usage)} if usage else {}
    aup_execution = _safe_read_json(exp_dir / "aup_execution.json") if (exp_dir / "aup_execution.json").is_file() else {}
    aup_attention = aup_execution.get("attention") if isinstance(aup_execution.get("attention"), dict) else None
    if not aup_attention:
        aup_attention = rj.get("aup_attention") if isinstance(rj.get("aup_attention"), dict) else {}
    if not aup_attention and aup_execution:
        aup_attention = aup_service.attention_for_summary(aup_execution)
    aup_needs_attention = bool(
        (aup_attention or {}).get("required") or rj.get("aup_needs_attention")
        or aup_execution.get("needs_attention"))
    aup_shutdown = aup_execution.get("shutdown") if isinstance(aup_execution.get("shutdown"), dict) else {}
    if not aup_shutdown and isinstance(rj.get("aup_shutdown"), dict):
        aup_shutdown = rj.get("aup_shutdown") or {}
    aup_batch = _safe_read_json(exp_dir / "batch_results.json") if (exp_dir / "batch_results.json").is_file() else {}
    aup_batch_requests = _safe_read_json(exp_dir / "batch_requests.json") if (exp_dir / "batch_requests.json").is_file() else {}
    has_aup_evidence = bool(
        aup_execution or aup_batch or str(rj.get("model_mode") or "").lower() == "aup"
        or run_status == "cancelled" and rj.get("aup_batch_mode"))
    canonical_status = _canonical_aup_status(exp_dir, att) if has_aup_evidence else {}
    effective_aup = _merge_aup_canonical(aup_execution, canonical_status) if aup_execution else None
    if isinstance(effective_aup, dict):
        # Idempotent read-time normalization keeps legacy/raw aup_execution.json
        # records consistent with newly written summaries and exports.
        effective_aup = utt_aup_status.attended_settlement(effective_aup, rj)
        effective_aup = utt_aup_timing.normalize_aup_summary_timing(effective_aup)
    canonical_gen = canonical_status.get("generation") if isinstance(
        canonical_status.get("generation"), Mapping) else {}
    canonical_missing_gen = list(canonical_gen.get("missing_generated_files") or [])
    canonical_missing_rev = list(canonical_gen.get("missing_reviewed_files") or [])
    if canonical_missing_rev or canonical_gen.get("reviewed_tests_missing"):
        reviewed_tests_missing = True
        canonical_hint = str(canonical_gen.get("materialization_recovery_hint") or "")
        extra_hint = ("审阅副本缺失文件：" + "、".join(canonical_missing_rev)
                      if canonical_missing_rev else "审阅副本不完整")
        if canonical_hint:
            extra_hint += "；" + canonical_hint
        if reviewed_tests_recovery_hint:
            if canonical_hint and canonical_hint not in reviewed_tests_recovery_hint:
                reviewed_tests_recovery_hint = reviewed_tests_recovery_hint + " " + extra_hint
        else:
            reviewed_tests_recovery_hint = extra_hint
    materialization_integrity = str(canonical_gen.get("materialization_integrity_state") or "")
    no_local_execution = (not att and not all_attempts and es_read.get("status") == "missing"
                          and sc.get("evidence_status") == "not_executed")
    deadline = no_local_execution and _deadline_before_generation(sc, att)
    options = _recovery_options(exp_dir, canonical_gen, deadline)
    execution_blocked = options["execution_blocked"]
    execution_block_reason = ""
    if execution_blocked:
        execution_block_reason = str(
            canonical_gen.get("materialization_recovery_hint")
            or "测试文件材料化不完整或缺失，已阻止本地测试执行；请人工核对生成/审阅副本后重试。")
        if canonical_missing_gen:
            execution_block_reason += " 缺失生成文件：" + "、".join(canonical_missing_gen)
        if canonical_missing_rev:
            execution_block_reason += " 缺失审阅文件：" + "、".join(canonical_missing_rev)
    archive_zip = (att.with_suffix(".zip") if att else None)
    status, status_label = _report_status(status, deadline, aup_needs_attention)
    hint = ""
    if deadline:
        if aup_needs_attention:
            hint = aup_attention.get("recovery_hint") or aup_service.recovery_hint("STOP_FAILED", "STOP")
        else:
            hint = aup_service.recovery_hint("PARTIAL", "DEADLINE", aup_execution["stats"])
        if effective_aup is not None:
            effective_aup["recovery"] = {"hint": hint}
        for row in canonical_status.get("requests") or []:
            if row.get("error_kind") == "aup_partial_failure":
                row["recovery_hint"] = hint
    model_calls = _call_log_summary(exp_dir, deadline_hint=hint)
    recovery = {
        **options, "no_local_execution": no_local_execution, "deadline_before_generation": deadline,
        "execution_block_reason": execution_block_reason,
        "materialization_integrity_state": materialization_integrity or "not_recorded",
        "failure_stage": ("测试文件重名" if options["can_rename"] else "模型生成" if no_local_execution and not deadline else rj.get("failure_stage") or ""),
        "failure_reason": san.redact_text(str(rj.get("failure_reason") or (
            "任务已在模型生成阶段取消。如果请求已发出，请核实服务端状态及计费。" if no_local_execution and run_status == "cancelled" else ""))),
        "latest_model_error": model_calls.get("latest_error"),
    }
    return _sanitize_for_api({
        "name": exp_dir.name,
        "path": str(exp_dir),
        "runs_dir": str(exp_dir.parent),
        "run_json": rj,
        "role": cs.classify_baseline_role(rj),
        "status": status,
        "status_label": status_label,
        "status_history": rj.get("status_history") or [],
        "baseline": bl,
        "attempt": att.name if att else "",
        "attempts": all_attempts,
        "execution_summary": es,
        "execution_summary_read": summary_read,
        "execution_summary_status": summary_read.get("status") or "",
        "execution_summary_reason": summary_read.get("reason") or "",
        "scorecard_read": _read_json_meta(sc_read),
        "scorecard": sc,
        "scorecard_source": sc.get("scorecard_source") or "",
        "static_tests": runner.static_test_counts(sc),
        "cache_provenance": sc.get("cache_provenance") or "",
        "test_counts": test_counts_view,
        "test_scope": execution_scope(es.get("test_scope")),
        "test_count_audit": test_audit,
        "coverage_contribution": _bound_contribution(exp_dir, att),
        "metric_states": sc.get("metric_states") or {},
        "metric_details": sc.get("metric_details") or {},
        "metric_state_labels": runner.METRIC_STATE_LABELS,
        "comparison": cp,
        "defect_injection": di,
        "feedback": {
            "project_coverage_risk": coverage.project_coverage_risk(
                fb, _safe_read_json(exp_dir / "coverage_contribution.json")),
            "coverage_gap_count": len(fb.get("coverage_gaps") or []),
            "mutation_gap_count": len(fb.get("mutation_gaps") or []),
            "warnings": fb.get("warnings") or [],
            "mutation_scores": fb.get("mutation_scores") or [],
        },
        "config": {
            "normalized": cs.normalize_settings(cs.read_experiment_config(exp_dir) or rj),
            "inheritance": config_audit or None,
            "baseline_diff": baseline_diff,
            "changes_vs_baseline": baseline_diff["rows"] if baseline_diff else [],
        },
        "mutation_tools": _mutation_summary(sc),
        "stages": stage_cards,
        "logs": logs,
        "test_log_tail": test_log_tail,
        "quality_markdown": _safe_read_text(att / "Quality_Analysis.md") if att else "",
        "comparison_markdown": _safe_read_text(att / "Comparison_Analysis.md") if att else "",
        "defect_markdown": _safe_read_text(att / "Defect_Injection.md") if att else "",
        "candidate_defects_markdown": _safe_read_text(att / "candidate_defects.md") if att else "",
        "generated_tests": tests,
        "revision_unchanged": _revision_unchanged(exp_dir),
        "round_review": review,
        "recheck": round_review.recheck_option(exp_dir, att, es, snapshots),
        "draft_review": draft_check,
        "edited_review": edited_check,
        "reviewed_tests": reviewed_tests,
        "reviewed_tests_missing": reviewed_tests_missing,
        "reviewed_tests_source": ("reviewed_tests" if reviewed_tests_read else
                                  ("synthesized_from_generated" if tests else "empty")),
        "reviewed_tests_recovery_hint": reviewed_tests_recovery_hint,
        "executed_tests": executed_tests,
        "executed_versions": es.get("executed_versions") or {},
        "test_snapshots": snapshots,
        "executed_modified_file_count": runner.executed_modified_count(es),
        "has_reviewed_diff": has_reviewed_diff,
        "native_reports": native_reports,
        "has_archive": bool(archive_zip and archive_zip.is_file()),
        "prompt_preview": _safe_read_text(exp_dir / "prompt.txt", limit=80_000),
        "requirements_text": _safe_read_text(exp_dir / "requirements.txt", limit=80_000),
        "model_calls": model_calls,
        "usage": usage,
        "aup": _sanitize_for_api(effective_aup) if effective_aup else None,
        "aup_status": _sanitize_for_api(canonical_status) if canonical_status else None,
        "aup_status_summary": utt_aup_status.compact_summary(canonical_status) if canonical_status else None,
        "aup_stage_rows": utt_aup_status.stage_table_rows(canonical_status) if canonical_status else [],
        "aup_attention": aup_attention or {},
        "aup_needs_attention": aup_needs_attention,
        "aup_shutdown": aup_shutdown or {},
        "aup_batch": _sanitize_for_api(aup_batch) if aup_batch else None,
        "aup_batch_requests": _sanitize_for_api(aup_batch_requests) if aup_batch_requests else None,
        "recovery": recovery,
        "recoverable": _recoverable(recovery),
        "artifacts": es.get("artifacts") or [],
        "metrics": es.get("metrics") or {},
    })


def save_reviewed_tests(runs_dir_str: str | None, exp_name: str, files: list[dict[str, Any]]) -> dict[str, Any]:
    root = resolve_runs_dir(runs_dir_str)
    with history_lock(root):
        return _save_reviewed_tests(str(root), exp_name, files)


def _save_reviewed_tests(runs_dir_str, exp_name, files):
    """保存人工修改稿到 reviewed_tests/（generated_tests 原稿与执行稿保持不变）。"""
    exp_dir = _resolve_experiment_dir(runs_dir_str, exp_name)
    rev_root = exp_dir / "reviewed_tests"
    if rev_root.resolve() != rev_root or runner._is_link_like(rev_root):
        raise ValueError("核验稿目录异常，已取消保存。")
    rev_root.mkdir(parents=True, exist_ok=True)
    settings = _safe_read_json(exp_dir / "run.json")
    encoding = str(settings.get("source_encoding") or "").strip()
    if not encoding:
        encoding = "utf-8"
        project_raw = str(settings.get("project_dir") or "").strip()
        if project_raw and Path(project_raw).is_dir():
            try:
                encoding = runner.project_source_encoding(Path(project_raw))
            except Exception:
                encoding = "utf-8"
    pending = {}
    for item in files:
        rel = runner.relative_path(item.get("path") or "")
        target = (rev_root / rel).resolve()
        if (rev_root not in target.parents or target != rev_root / rel or target in pending or
                runner._is_link_like(target) or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))):
            raise ValueError(f"非法的测试文件路径：{rel}")
        expected = item.get("expected_sha256")
        if expected is not None:
            actual = "absent"
            if target.is_file():
                with open(runner.long_path(target), "rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected != actual:
                raise ValueError(f"{rel.as_posix()} 已被修改或移除。未保存本批内容，请先复制草稿并刷新详情。")
        content = str(item.get("content") or "")
        try:
            raw = content.encode(encoding)
        except Exception:
            raw = content.encode("utf-8")
        pending[target] = raw
    # A conflict in the last file must not overwrite an earlier file in this batch.
    saved = []
    for target, raw in pending.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, raw)
        saved.append(target.relative_to(rev_root).as_posix())
    return {"saved": saved, "encoding": encoding}


_STALE_REVISION = "源实验、执行批次或证据已变化，请刷新反馈预览后重新确认。"


def _revision_source(output, attempt, settings, summary, requirements, feedback):
    """Bind the exact preview, including test bytes, to one resolved experiment."""
    from .offline_replies import _file, _snapshot_digest

    if attempt.resolve() != attempt or attempt.parent != output / "attempts":
        raise ValueError(_STALE_REVISION)
    tests = {}
    for name, expected in (summary.get("executed_sha256") or {}).items():
        path = _file(attempt / "executed_tests", runner.relative_path(name))
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(_STALE_REVISION)
        tests[name] = raw.decode("utf-8", errors="replace")
    runner.require_revision_snapshot(output)
    fingerprint = baseline_digest({
        "directory": str(output.resolve()), "attempt": attempt.name,
        "settings": settings, "summary": summary, "requirements": requirements,
        "snapshot": _snapshot_digest(output),
        "feedback": feedback,
    })
    if _latest_attempt_dir(output) != attempt:
        raise ValueError(_STALE_REVISION)
    return fingerprint, tests


def _check_preview(payload, attempt, fingerprint):
    source = payload.get("source_attempt")
    digest = payload.get("preview_sha256")
    if (source, digest) != (None, None) and (source, digest) != (attempt.name, fingerprint):
        raise ValueError(_STALE_REVISION)


def bind_revision_submission(output, payload):
    """Also pin direct API calls without a UI preview at enqueue time."""
    attempt = _latest_attempt_dir(output)
    if attempt is None:
        raise ValueError("所选实验尚未执行，无法进行实践 2 改进。请先完成测试执行。")
    source = _read_revision_source(output, attempt)
    _check_preview(payload, attempt, source["fingerprint"])
    payload.update(source_attempt=attempt.name, preview_sha256=source["fingerprint"])


def _read_revision_source(output, attempt, *, preview=False):
    summary = _safe_read_json(attempt / "execution_summary.json")
    settings = _safe_read_json(output / "run.json")
    requirements = _safe_read_text(output / "requirements.txt").strip() or "请测试这个项目。"
    try:
        staged = runner.require_revision_snapshot(output)
    except runner.RevisionSnapshotError as exc:
        if not preview:
            raise
        # Never regenerate historical evidence from mutable source files.
        from .offline_replies import _file
        try:
            cached = _safe_read_json(_file(attempt, "feedback.json"))
        except (ValueError, OSError, RuntimeError):
            cached = {}
        return dict(summary=summary, settings=settings, feedback=cached,
                    fingerprint=None, read_only_reason=str(exc))
    focus = settings.get("focus_files") or (summary.get("settings") or {}).get("focus_files") or []
    # Historical previews with only a saved report remain readable. Never dispatch
    # using a cached report instead of the actual attempt's evidence.
    if preview and not summary.get("executed_sha256") and (attempt / "feedback.json").is_file():
        feedback = _safe_read_json(attempt / "feedback.json")
    else:
        feedback = runner.feedback_evidence(attempt, staged, focus)
    fingerprint, tests = _revision_source(output, attempt, settings, summary, requirements, feedback)
    return dict(summary=summary, settings=settings, requirements=requirements, staged=staged,
                feedback=feedback, fingerprint=fingerprint, tests=tests)


def preview_feedback(runs_dir_str: str | None, exp_name: str, *,
                     coverage_start: int = 0, mutation_start: int = 0) -> dict[str, Any]:
    exp_dir = _resolve_experiment_dir(runs_dir_str, exp_name)
    att = _latest_attempt_dir(exp_dir)
    if att is None:
        raise ValueError("该实验尚未执行，无法提取反馈证据。")
    source = _read_revision_source(exp_dir, att, preview=True)
    es, rj, fb = source["summary"], source["settings"], source["feedback"]
    cov_gaps = fb.get("coverage_gaps") or []
    mut_gaps = fb.get("mutation_gaps") or []
    survived = [m for m in mut_gaps if m.get("status") == "SURVIVED"]
    no_cov = [m for m in mut_gaps if m.get("status") in {"NO_COVERAGE", "NO_TESTS"}]
    # Same ordering and report-field exclusion as a supplemental prompt.
    page, _, _ = upractice.select_revision_evidence(
        fb, repair_mode=False, coverage_start=coverage_start, mutation_start=mutation_start,
        evidence_page_size=120, mutation_page_size=120)
    test_stage = (es.get("stages") or {}).get("生成后测试") or {}
    return _sanitize_for_api({
        "experiment": exp_dir.name,
        "attempt": att.name,
        "preview_sha256": source["fingerprint"],
        "read_only_reason": source.get("read_only_reason"),
        # Give the editor just enough information to match a browser profile.
        # Never merge the profile into the parent run or its evidence.
        "revision_parameters": True,
        "prompt_source": {
            "model_mode": rj.get("model_mode") or cs.infer_model_mode(rj),
            **({"aup_model_revision": rj.get("aup_model_revision"), "aup_dtype": rj.get("aup_dtype")}
               if rj.get("aup_transport") == "attended_session" else {}),
            "model": rj.get("model"), "endpoint": rj.get("endpoint"),
            "api_protocol": rj.get("api_protocol"), "local_protocol": rj.get("local_protocol"),
            "ollama_json": bool(rj.get("ollama_json")),
            "temperature": rj.get("temperature"), "stream": rj.get("stream"),
            "capabilities": (rj.get("api_policy") or {}).get("capabilities", {}),
            "mapped": bool(rj.get("api_mapping")), "max_prompt_chars": rj.get("max_prompt_chars"),
        },
        "variant": rj.get("variant") or "",
        "revision_round": int(rj.get("revision_round") or 0),
        "context_window": rj.get("context_window"),
        "max_tokens": rj.get("max_tokens"),
        "disable_thinking": bool(rj.get("disable_thinking", False)),
        "repair_mode": test_stage.get("exit_code", 0) != 0,
        "coverage_available": bool(cov_gaps or fb.get("coverage_totals")),
        "mutation_available": bool(mut_gaps or fb.get("mutation_results") or fb.get("mutation_scores")),
        "warnings": fb.get("warnings") or [],
        "coverage_gap_count": len(cov_gaps),
        # This page and the prompt may select only actual, in-scope records.
        # Display the whole-report total independently, including summary-only tools.
        "mutation_report": runner.mutation_gap_summary(fb.get("mutation_scores")),
        "mutation_gap_count": len(mut_gaps),
        "survived_count": len(survived),
        "no_coverage_count": len(no_cov),
        "coverage_start": coverage_start,
        "mutation_start": mutation_start,
        "coverage_gaps": page["coverage_gaps"],
        "mutation_gaps": page["mutation_gaps"],
        "mutation_scores": fb.get("mutation_scores") or [],
        "scores_by_tool": {item["tool"]: item for item in _mutation_summary(fb)},
    })


# ---------------------------------------------------------------------------
# 实践 1 / 实践 3 执行
# ---------------------------------------------------------------------------

def _aup_attention_for_output(output_dir, aup_backend=None):
    """读取实验 aup_execution.json（或后端最近摘要），返回 (summary, attention)。"""
    summary: dict[str, Any] = {}
    if output_dir is not None:
        path = Path(output_dir) / "aup_execution.json"
        if path.is_file():
            summary = _safe_read_json(path)
    if not isinstance(summary, dict) or not summary:
        last = getattr(aup_backend, "last_summary", None) if aup_backend is not None else None
        if isinstance(last, dict):
            summary = last
    return summary if isinstance(summary, dict) else {}, aup_service.attention_for_summary(summary)


def _attention_job_outcome(attention: Mapping[str, Any], result_hint: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": "needs_attention",
        "error": str(attention.get("message") or "AUP 云端服务器关闭未确认，需人工处理。"),
        "stage": str(attention.get("stage") or "待人工处理：云端服务器关闭未确认"),
        "error_kind": str(attention.get("kind") or "aup_shutdown_unconfirmed"),
        "recovery_hint": str(attention.get("recovery_hint") or ""),
        "result": result_hint or None,
    }


def _attach_aup_attention_to_experiment(output_dir, attention: Mapping[str, Any], summary: Mapping[str, Any],
                                        *, status: str | None = None, note: str = "") -> None:
    if output_dir is None:
        return
    try:
        current = _safe_read_json(Path(output_dir) / "run.json")
        target_status = status or str(current.get("status") or "finished")
        if target_status not in runner.STATUS_LABELS:
            target_status = "finished"
        canonical = _canonical_aup_status(Path(output_dir))
        gen = canonical.get("generation") if isinstance(canonical.get("generation"), Mapping) else {}
        if gen:
            request_count = gen.get("request_count")
            accepted_count = gen.get("accepted_request_count")
            failed_count = gen.get("failed_request_count")
            partial_failure = gen.get("partial_failure")
        else:
            request_count = (summary or {}).get("request_count")
            accepted_count = (summary or {}).get("accepted_request_count")
            failed_count = (summary or {}).get("failed_request_count")
            partial_failure = (summary or {}).get("partial_failure")
        extra = {}
        if gen:
            extra = {
                "aup_cloud_inference_ok_count": gen.get("cloud_inference_ok_count"),
                "aup_cloud_inference_failed_count": gen.get("cloud_inference_failed_count"),
                "aup_conflict_count": gen.get("conflict_count"),
                "aup_materialized_file_count": gen.get("materialized_file_count"),
                "aup_data_completeness": gen.get("data_completeness"),
                "aup_files_preserved_claim": bool((canonical.get("files_preserved") or {}).get("claim_allowed")),
                "aup_generation_state": gen.get("state") or "",
                "aup_outcome_state": (canonical.get("outcome") or {}).get("state") or "",
                "aup_validated_request_count": gen.get("validated_request_count"),
                "aup_integrity_state": gen.get("materialization_integrity_state"),
                "aup_generated_files_complete": gen.get("generated_files_complete"),
                "aup_reviewed_tests_complete": gen.get("reviewed_tests_complete"),
                "aup_reviewed_tests_missing": gen.get("reviewed_tests_missing"),
                "aup_missing_generated_files": list(gen.get("missing_generated_files") or []),
                "aup_missing_reviewed_files": list(gen.get("missing_reviewed_files") or []),
                "aup_reviewed_modified_files": list(gen.get("reviewed_modified_files") or []),
                "aup_materialization_recovery_hint": gen.get("materialization_recovery_hint") or "",
                "aup_cloud_data_quality": gen.get("cloud_data_quality"),
                "aup_cloud_complete": gen.get("cloud_complete"),
                "aup_contradiction_fields": list(gen.get("contradiction_fields") or []),
            }
        runner.update_experiment_status(
            Path(output_dir), target_status, note=note,
            aup_attention=dict(attention or {}),
            aup_needs_attention=bool((attention or {}).get("required")),
            aup_state=str((summary or {}).get("state") or ""),
            aup_job_id=str((summary or {}).get("aup_job_id") or ""),
            aup_shutdown=dict((summary or {}).get("shutdown") or {}),
            aup_batch_mode=str((summary or {}).get("batch_mode") or ""),
            aup_request_count=request_count,
            aup_accepted_request_count=accepted_count,
            aup_failed_request_count=failed_count,
            aup_partial_failure=partial_failure,
            **extra,
        )
    except Exception:  # noqa: BLE001
        pass


def execute_practice_1_or_3(
    payload: dict[str, Any],
    log: Callable[[str], None],
    set_stage: Callable[[str], None],
    *,
    pinned_output: str | Path | None = None,
    prefetched_results: Mapping[str, Any] | None = None,
    session_prepare_holder: dict[str, Any] | None = None,
    batch_dispatch: aup_service.BatchDispatch | None = None,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """执行实践 1/3。

    v3.5.4 共享 GPU 会话扩展（仅内部会话编排调用，HTTP 入口不暴露这些参数）：
    - session_prepare_holder：阶段 1（prepare），只创建实验并组装/保存独立请求提示词后暂停返回；
    - pinned_output + prefetched_results：阶段 2（complete），复用已准备实验目录，将会话保存的独立请求回答
      注入现有解析/落盘/测试/修复/覆盖率链路，不再次调用或启动云端。
    """
    from utt import gpu_session as _gpu_session  # noqa: WPS433
    if batch_dispatch is not None:
        batch_dispatch.checking = True
    set_stage("配置校验")
    payload = dict(payload or {})
    baseline_dir = None
    if str(payload.get("baseline_run") or "").strip():
        baseline_dir = _baseline_dir_from_ref(str(payload["baseline_run"]), payload.get("runs_dir"))
    state, extra = _prepare_state(payload, baseline_dir=baseline_dir)

    def failure_target():
        # Even reading a summary or recording failure requires a still-owned store.
        if batch_dispatch is not None or session_prepare_holder is not None or prefetched_results is not None:
            from . import v35_service
            try:
                v35_service._verify_batch_store(payload)
            except ValueError:
                return None
        return state.get("output")

    if "_approved_mode" in payload and payload.get("_registered_approval") != _registered_approval(state):
        raise ConfigError("云端模型或会话已变化，请重新预检。")
    if "_approved_mode" in payload and state["model_mode"] != payload["_approved_mode"]:
        raise ConfigError("模型来源发生变化，请重新预检。")
    if "_approved_requests" in payload:
        actual = evaluate_aup_context_capacity(_measure_aup_prompts(state), payload=state)
        if aup_service.approved_requests(actual) != payload["_approved_requests"]:
            raise ConfigError("排队期间请求内容发生变化，请重新预检。")
        state["_approved_requests"] = payload["_approved_requests"]
    project_dir = state["project_dir"]
    runs_dir = Path(state["runs_dir"])
    if session_prepare_holder is not None and prefetched_results is not None:
        raise ConfigError("会话成员 prepare 与 complete 阶段不能同时设置。")
    if pinned_output is not None:
        pinned_path = Path(pinned_output).resolve()
        if not (pinned_path / "run.json").is_file():
            raise ConfigError(f"共享会话成员实验目录不存在或缺少 run.json：{pinned_path}")
        state["output"] = pinned_path
        state["staged"] = runner.project_snapshot_path(pinned_path)
    if prefetched_results is not None:
        state["_aup_prefetched_results"] = dict(prefetched_results)
    audit = extra.get("audit")
    if audit:
        log(f"实践 3 继承基线 {baseline_dir.name} · 主变量变更："
            + ("、".join(audit["single_variable_audit"]["changed_primary_labels"]) or "无")
            + " · 运行参数变更："
            + ("、".join(audit["single_variable_audit"].get("changed_run_control_labels") or []) or "无"))
        for warning in audit["single_variable_audit"].get("warnings") or []:
            log("提示：" + warning)
    is_aup = state["model_mode"] == "aup"
    is_attended_aup = is_aup and state.get("aup_transport") == "attended_session"
    if is_attended_aup:
        hw = state.get("hardware_evidence") or {}
        log(f"模型模式 aup（本人 AUP 官网推理会话）· 模型 {state['model']} · 设备 {hw.get('device') or 'AUP GPU'}")
        log("认证方式：本人 AUP 官网专用窗口已就绪推理内核（不提取 Cookie/Token，全部实验完成后请回云端模型管理卸载内核并停机核账）")
    elif is_aup:
        log(f"模型模式 aup · 模型 {state['model']} · 接口 AUP 云端（服务端配置；单轮批量推理）")
        log("认证方式：服务端环境变量 AUP_API_TOKEN（仅使用，不返回前端、不进入日志/产物）")
        log("已选择目标源码，单次会话结束后自动关机。实践 2 每轮需重新确认，不自动重启或重复采样。")
        if state.get("aup_allow_model_download"):
            log("提示：本次允许首次下载模型权重（可能显著增加启动耗时与费用）；默认关闭")
    else:
        log(f"模型模式 {state['model_mode']} · 模型 {state['model']} · 接口 {state['endpoint']}")
        log(f"本机免认证" if state["model_mode"] == "local" and state["api_auth"] == "none" else
            ("认证方式：临时输入密钥（优先于环境变量）" if state["_model_api_key"] else
             (f"认证方式：环境变量 {state['api_key_env']}" if state["api_key_env"] else "认证方式：无认证")))

    platform_job_id = ""
    aup_backend = None
    account_locked = False
    task_ref_acquired = False
    try:
        if is_aup and session_prepare_holder is not None:
            # 阶段 1：只准备实验与独立请求提示词；由 SessionPrepareBackend 捕获请求后暂停，不启动云端/不占账户锁
            state["aup_backend"] = _gpu_session.SessionPrepareBackend(session_prepare_holder)
        elif is_attended_aup and prefetched_results is None:
            from .attended_session import AttendedSessionAupBackend
            aup_backend = AttendedSessionAupBackend(state, log=log, set_stage=set_stage)
            state["aup_backend"] = aup_backend
        elif is_aup and prefetched_results is None:
            platform_job_id = job_manager.current_job_id() or f"aup-{uuid.uuid4().hex[:10]}"
            snapshot = state.get("aup_model_snapshot") if isinstance(state.get("aup_model_snapshot"), dict) else {}
            if snapshot.get("source") == "cloud_model_registry":
                try:
                    from . import cloud_model_service  # noqa: WPS433
                    acquired, acquire_error = cloud_model_service.acquire_task_reference(platform_job_id, snapshot)
                except Exception as exc:  # noqa: BLE001
                    acquired, acquire_error = False, f"云端模型引用登记失败：{san.redact_text(str(exc))[:200]}"
                if not acquired:
                    raise ConfigError(acquire_error or "模型正被其他任务占用，拒绝启动云端任务。")
                task_ref_acquired = True
            locked, holder = aup_service.try_acquire_account(
                platform_job_id,
                model_id=str(snapshot.get("model_id") or ""),
                model_name=str(snapshot.get("repository_id") or state.get("model") or ""),
                model_revision=str(snapshot.get("resolved_revision") or ""),
            )
            if not locked:
                raise ConfigError(
                    "同一 AUP 账户同时仅允许一个云端 GPU 任务：已有平台任务 "
                    f"{str((holder or {}).get('job_id') or '未知')} 正在执行；后端拒绝并发启动第二个收费实例。")
            account_locked = True
            aup_backend = aup_service.AupRunBackend(
                state, platform_job_id=platform_job_id, log=log, set_stage=set_stage)
            state["aup_backend"] = batch_dispatch.bind(aup_backend) if batch_dispatch else aup_backend
            state["platform_job_id"] = platform_job_id

        set_stage("扫描项目")
        inventory = extra["context_index"]
        state["inventory"] = inventory
        state["environment"] = runner.environment_snapshot(project_dir)
        language_info = langs.detect_project_languages(project_dir, framework=state["framework"], inventory=inventory)
        log(f"扫描完成：索引文件 {len(inventory['files'])} 个 · 框架 {state['framework']} · 主语言 {language_info.get('primary_language') or '未知'}")
        if language_info.get("unverified_tools"):
            log("工具启动失败或无法验证：" + "、".join(language_info["unverified_tools"]))
        if language_info.get("missing_tools"):
            log("缺少本地工具（对应阶段会给出明确提示）：" + "、".join(language_info["missing_tools"]))

        set_stage("规划与提示词准备")
        if not state["focus_files"] and pinned_output is None:
            output, _ = rexp.create_experiment(state, project_dir)
            job_manager.bind_created_experiment(output)
            organization.register(runs_dir, Path(output), labels, baseline_dir)
            runner.update_experiment_status(output, "planning", note="Web 平台准备测试计划")
        plan, _, _ = rexp.plan_for_run(state, inventory, {})
        if state.get("output") is not None:
            atomic_write_json(state["output"] / "project_plan.json", plan)
            runner.update_experiment_status(state["output"], "planned", note="测试计划已保存")
        if state.get("output") is None:
            rexp.create_experiment(state, project_dir)
            job_manager.bind_created_experiment(state["output"])
            organization.register(runs_dir, Path(state["output"]), labels, baseline_dir)
        output = Path(state["output"])
        if platform_job_id:
            aup_service.update_run_record(
                platform_job_id, experiment=output.name, experiment_output_dir=str(output),
                owner_id=aup_service.owner_id(), mode=aup_service.runtime_mode(), status="running")
        if baseline_dir is not None:
            runner.save_baseline(output, state["baseline"])
        if audit:
            atomic_write_json(output / "config_audit.json", audit)
        log("计划批次：" + "；".join(f"{i}. {b.get('title', '')}" for i, b in enumerate(plan.get("batches") or [], 1)))

        set_stage("AUP 云端批量推理生成测试（单轮）" if is_aup else "调用大模型生成测试（含流式/重试/调用记录）")
        output, staged = rexp.run_batches(state, plan)
        if batch_dispatch is not None and not batch_dispatch.dispatched:
            raise ConfigError("AUP 请求在本地校验阶段终止，未启动云端任务。")

        if payload.get("draft_only") is True:
            set_stage("已保存测试草稿，等待核验")
            log(f"已生成 {output.name}，尚未执行。请在「实验与报告」核验测试代码后再执行。")
            return {"experiment": output.name, "draft_only": True, "runs_dir": str(runs_dir)}

        set_stage("执行测试、覆盖率、变异测试与缺陷注入")
        attempt = rexp.finalize(state, output, staged)
        result = {
            "experiment": output.name,
            "attempt": attempt.name,
            "runs_dir": str(runs_dir),
        }
        if is_attended_aup:
            from . import attended, attended_session
            latest_sess = attended.active_inference_session()
            if (latest_sess.get("active") and
                    str(latest_sess.get("session_id") or "") == state.get("aup_session_id")):
                rj_now = _safe_read_json(output / "run.json")
                rj_now["platform_kind"] = "cloud"
                rj_now["aup_transport"] = "attended_session"
                if latest_sess.get("session_id"):
                    rj_now["aup_session_id"] = str(latest_sess["session_id"])
                if latest_sess.get("context_limit"):
                    rj_now["aup_context_limit"] = int(latest_sess["context_limit"])
                rj_now["cloud_simulated"] = bool(latest_sess.get("simulated", False))
                rj_now["hardware_evidence"] = attended_session.hardware_evidence_from_session(latest_sess)
                runner.save_experiment_settings(output, rj_now)
            result["aup"] = dict(getattr(aup_backend, "last_summary", None) or {"mode": "attended_session", "ok": True})
        elif is_aup:
            aup_job_id = (aup_backend.aup_job_id if aup_backend is not None else "") or ""
            summary, attention = _aup_attention_for_output(output, aup_backend)
            # v3.5.5 问题一：按终态摘要记录账号级 GPU 启动安全守卫（关机失败/未确认/状态未知 → 阻塞后续付费启动）
            if platform_job_id and getattr(aup_backend, "cloud_call_started", False):
                aup_service.note_gpu_launch_outcome(
                    summary, scope="runner_bridge", platform_job_id=platform_job_id,
                    aup_job_id=str(aup_job_id or summary.get("aup_job_id") or ""),
                    reserved_upper_bound=state.get("aup_max_credits") or 0,
                    fallback_needs_attention=bool(attention.get("required")))
            _attach_aup_attention_to_experiment(
                output, attention, summary, status="finished",
                note=("AUP 云端服务器关闭未确认，需人工处理；测试与报告已保留"
                      if attention.get("required") else "评分、缺陷注入、报告与账本完成"))
            canonical_status = _canonical_aup_status(output, attempt)
            gen = canonical_status.get("generation") if isinstance(canonical_status.get("generation"), Mapping) else {}
            files_info = canonical_status.get("files_preserved") if isinstance(
                canonical_status.get("files_preserved"), Mapping) else {}
            needs_attention = bool(attention.get("required"))
            aup_job_id = aup_job_id or str(summary.get("aup_job_id") or "")
            result["aup"] = {
                "provider": "aup_cloud", "aup_job_id": aup_job_id, "platform_job_id": platform_job_id,
                "state": summary.get("state") or "", "ok": summary.get("ok"),
                "mode": summary.get("mode") or aup_service.runtime_mode(),
                "attention": attention, "needs_attention": needs_attention,
                "shutdown": summary.get("shutdown") or {},
                "batch_mode": summary.get("batch_mode") or gen.get("batch_mode") or "",
                "acceptance_scope": "template_accepted_requests_with_cloud_inference_stats",
                "request_count": (gen.get("request_count") if gen.get("request_count") is not None
                                  else summary.get("request_count")),
                "accepted_request_count": gen.get("accepted_request_count") if gen else summary.get("accepted_request_count"),
                "failed_request_count": gen.get("failed_request_count") if gen else summary.get("failed_request_count"),
                "partial_failure": gen.get("partial_failure") if gen else summary.get("partial_failure"),
                "cloud_inference_ok_count": gen.get("cloud_inference_ok_count") if gen else summary.get("cloud_inference_ok_count", summary.get("accepted_request_count")),
                "cloud_inference_failed_count": gen.get("cloud_inference_failed_count") if gen else summary.get("cloud_inference_failed_count", summary.get("failed_request_count")),
                "conflict_count": gen.get("conflict_count") if gen else None,
                "materialized_file_count": gen.get("materialized_file_count") if gen else None,
                "materialized_files": list(gen.get("materialized_files") or []) if gen else [],
                "data_completeness": gen.get("data_completeness") if gen else None,
                "files_preserved_claim": bool(files_info.get("claim_allowed")),
                "files_preserved_text": str(files_info.get("text") or ""),
                "generation_state": gen.get("state"),
                "generation_state_label": gen.get("state_label"),
                "outcome_state": (canonical_status.get("outcome") or {}).get("state"),
                "outcome_label": (canonical_status.get("outcome") or {}).get("label"),
                "validated_request_count": gen.get("validated_request_count"),
                "cloud_state": gen.get("cloud_state"),
                "cloud_data_quality": gen.get("cloud_data_quality"),
                "cloud_complete": gen.get("cloud_complete"),
                "cloud_missing_record_count": gen.get("cloud_missing_record_count"),
                "materialization_integrity_state": gen.get("materialization_integrity_state"),
                "generated_files_complete": gen.get("generated_files_complete"),
                "reviewed_tests_complete": gen.get("reviewed_tests_complete"),
                "reviewed_tests_missing": gen.get("reviewed_tests_missing"),
                "missing_generated_files": list(gen.get("missing_generated_files") or []),
                "missing_reviewed_files": list(gen.get("missing_reviewed_files") or []),
                "reviewed_modified_files": list(gen.get("reviewed_modified_files") or []),
                "materialization_recovery_hint": gen.get("materialization_recovery_hint") or "",
                "contradiction_fields": list(gen.get("contradiction_fields") or []),
            }
            result["aup_status"] = _sanitize_for_api(canonical_status)
            result["aup_status_summary"] = utt_aup_status.compact_summary(canonical_status)
            result["aup_stage_rows"] = utt_aup_status.stage_table_rows(canonical_status)
            if platform_job_id:
                if needs_attention:
                    aup_service.update_run_record(
                        platform_job_id, experiment=output.name, attempt=attempt.name,
                        status="needs_attention", stage=str(attention.get("stage") or "待人工处理：云端服务器关闭未确认"),
                        aup_job_id=aup_job_id, aup_state=summary.get("state") or "", ok=summary.get("ok"),
                        attention=attention, needs_attention=True,
                        shutdown=summary.get("shutdown") or {},
                        error=str(attention.get("message") or ""))
                    result["_job_outcome"] = _attention_job_outcome(attention, result)
                else:
                    aup_service.update_run_record(
                        platform_job_id, experiment=output.name, attempt=attempt.name,
                        status="completed", stage="已完成", aup_job_id=aup_job_id,
                        aup_state=summary.get("state") or "", ok=summary.get("ok"),
                        attention=attention, needs_attention=False,
                        shutdown=(summary.get("shutdown") or {}))
            if needs_attention:
                log("AUP 云端服务器关闭未确认：" + str(attention.get("message") or "需人工处理。"))
        return result
    except _gpu_session.SessionPreparedPause as pause:
        # 阶段 1 正常暂停：实验目录/提示词已落盘，等待共享 GPU 会话完成推理；不标记失败、不释放任何云端资源。
        output_now = state.get("output")
        exp_name = Path(output_now).name if output_now is not None else ""
        captured = list(getattr(pause.backend, "captured", []) or [])
        try:
            if output_now is not None:
                runner.update_experiment_status(
                    Path(output_now), "generating",
                    note=f"共享 GPU 会话成员请求已准备（{len(captured)} 条独立请求），等待会话推理结果")
        except Exception:  # noqa: BLE001
            pass
        aup_runtime_config = {
            k: state.get(k) for k in (
                "model", "model_mode", "aup_model_snapshot", "model_selection", "runs_dir", "endpoint",
                "max_prompt_chars", "context_window", *utt_aup_settings.AUP_KEYS) if k in state
        }
        return {
            "session_prepared": True,
            "experiment": exp_name,
            "runs_dir": str(runs_dir),
            "experiment_dir": str(output_now or ""),
            "staged": str(state.get("staged") or ""),
            "model_mode": "aup",
            "captured": captured,
            "aup_runtime_config": aup_runtime_config,
        }
    except utt_cancel.CancelledError as exc:
        target = failure_target()
        summary, attention = (({}, {}) if not is_aup else _aup_attention_for_output(target, aup_backend))
        needs_attention = bool(is_aup and attention.get("required"))
        if is_aup and platform_job_id and getattr(aup_backend, "cloud_call_started", False):
            aup_service.note_gpu_launch_outcome(
                summary, scope="runner_bridge", platform_job_id=platform_job_id,
                aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None) or summary.get("aup_job_id"),
                reserved_upper_bound=state.get("aup_max_credits") or 0,
                fallback_needs_attention=needs_attention, error=f"CancelledError: {str(exc)[:250]}")
        if target is not None:
            if is_aup and not is_attended_aup:
                _attach_aup_attention_to_experiment(
                    target, attention, summary, status="cancelled",
                    note=("AUP 云端服务器关闭未确认，需人工处理" if needs_attention else f"任务被取消：{exc}"))
            else:
                runner.update_experiment_status(target, "cancelled", note=f"任务被取消：{exc}")
        if platform_job_id:
            if needs_attention:
                aup_service.update_run_record(
                    platform_job_id, status="needs_attention",
                    stage=str(attention.get("stage") or "待人工处理：云端服务器关闭未确认"),
                    error=str(attention.get("message") or ""), attention=attention, needs_attention=True,
                    shutdown=summary.get("shutdown") or {},
                    aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None) or summary.get("aup_job_id"),
                    aup_state=summary.get("state") or "", ok=summary.get("ok"),
                    experiment=(Path(target).name if target is not None else ""),
                    error_detail=san.redact_text(str(exc))[:300])
            else:
                aup_service.update_run_record(
                    platform_job_id, status="cancelled", stage="已取消",
                    aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None),
                    attention=attention, needs_attention=False,
                    shutdown=summary.get("shutdown") or {})
        if needs_attention:
            hint = {"experiment": Path(target).name, "runs_dir": str(runs_dir)} if target is not None else None
            try:
                exc.job_outcome = _attention_job_outcome(attention, hint)
            except Exception:  # noqa: BLE001
                pass
        raise
    except Exception as exc:
        target = failure_target()
        summary, attention = (({}, {}) if not is_aup else _aup_attention_for_output(target, aup_backend))
        needs_attention = bool(is_aup and attention.get("required"))
        if is_aup and platform_job_id and getattr(aup_backend, "cloud_call_started", False):
            aup_service.note_gpu_launch_outcome(
                summary, scope="runner_bridge", platform_job_id=platform_job_id,
                aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None) or summary.get("aup_job_id"),
                reserved_upper_bound=state.get("aup_max_credits") or 0,
                fallback_needs_attention=needs_attention, error=f"{type(exc).__name__}: {str(exc)[:250]}")
        if target is not None:
            runner.mark_experiment_failed(target, "实验执行", exc)
            if is_aup and not is_attended_aup:
                _attach_aup_attention_to_experiment(
                    target, attention, summary, status="failed",
                    note=("AUP 云端服务器关闭未确认，需人工处理" if needs_attention else f"实验失败：{san.redact_text(str(exc))[:300]}"))
        if platform_job_id:
            if needs_attention:
                aup_service.update_run_record(
                    platform_job_id, status="needs_attention",
                    stage=str(attention.get("stage") or "待人工处理：云端服务器关闭未确认"),
                    error=str(attention.get("message") or ""), attention=attention, needs_attention=True,
                    shutdown=summary.get("shutdown") or {},
                    aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None) or summary.get("aup_job_id"),
                    aup_state=summary.get("state") or "", ok=summary.get("ok"),
                    experiment=(Path(target).name if target is not None else ""),
                    error_detail=san.redact_text(str(exc))[:300])
            else:
                aup_service.update_run_record(
                    platform_job_id, status="failed", stage="执行失败",
                    aup_job_id=(aup_backend.aup_job_id if aup_backend is not None else None),
                    attention=attention, needs_attention=False,
                    shutdown=summary.get("shutdown") or {},
                    error=san.redact_text(str(exc))[:300])
        if needs_attention:
            hint = {"experiment": Path(target).name, "runs_dir": str(runs_dir)} if target is not None else None
            try:
                exc.job_outcome = _attention_job_outcome(attention, hint)
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        if batch_dispatch is not None:
            batch_dispatch.finish_local(platform_job_id)
        if account_locked and platform_job_id:
            aup_service.release_account(platform_job_id)
        if task_ref_acquired and platform_job_id:
            try:
                from . import cloud_model_service  # noqa: WPS433
                cloud_model_service.release_task_reference(platform_job_id)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# 实践 2 执行（共享 utt.practice）
# ---------------------------------------------------------------------------

def _state_from_saved_settings(raw_settings: dict[str, Any], requirements: str, *, payload: dict[str, Any],
                               inline_key: str, api_timeout: int | None = None) -> dict[str, Any]:
    normalized = cs.normalize_settings(raw_settings)
    normalized["requirements"] = requirements
    if payload.get("context_window") is not None:
        normalized["context_window"] = payload["context_window"]
    mode = normalized.get("model_mode", "api")
    if mode == "aup":
        if any(payload.get(k) is not None for k in ("temperature", "stream")):
            raise ConfigError("云端改进沿用已确认的推理配置，不能覆盖外部接口参数。")
        # One independently confirmed request covers the feedback and executed
        # tests together. Never plan, download, relaunch or retry another model.
        if inline_key:
            raise ConfigError("AUP 改进不接受外部 API 密钥。")
        if raw_settings.get("aup_transport") == "attended_session" or normalized.get("aup_transport") == "attended_session":
            from . import attended, attended_session
            sess = attended.active_inference_session()
            if not sess.get("ready"):
                raise ConfigError("AUP 云端推理会话未就绪，请先在「云端模型管理」加载同一模型后再运行实践 2。")
            parent_model = str(normalized.get("model") or raw_settings.get("model") or "").strip()
            if parent_model and sess.get("repo") and str(sess["repo"]) != parent_model:
                raise ConfigError(f"当前已加载的云端模型（{sess['repo']}）与源实验（{parent_model}）不一致。")
            check_attended_version(raw_settings, sess)
            if "_approved_session" in payload and payload["_approved_session"] != sess.get("session_id"):
                raise ConfigError("改进任务排队期间云端场次已变化，请重新预检。")
            boot_card = sess.get("boot_card") if isinstance(sess.get("boot_card"), Mapping) else {}
            gpu_sel = " / ".join(x for x in (
                str(boot_card.get("resource") or "").strip(),
                str(boot_card.get("accelerator") or "").strip(),
            ) if x) or str(sess.get("device") or normalized.get("aup_gpu_selection") or "")
            boot_minutes = sess.get("boot_minutes")
            config = {
                **normalized,
                "model_mode": "aup",
                "aup_transport": "attended_session",
                "aup_session_id": str(sess.get("session_id") or ""),
                "aup_model_source": "attended_session",
                "model": parent_model or str(sess.get("repo") or ""),
                "aup_model_name": parent_model or str(sess.get("repo") or ""),
                "aup_model_revision": str(sess.get("commit") or normalized.get("aup_model_revision") or ""),
                "aup_dtype": str(sess.get("dtype") or normalized.get("aup_dtype") or "bfloat16"),
                "aup_gpu_selection": gpu_sel or None,
                "aup_gpu_count": 1,
                "aup_runtime_minutes": (int(boot_minutes) if isinstance(boot_minutes, int) and boot_minutes > 0
                                        else normalized.get("aup_runtime_minutes")),
                "aup_context_limit": int(sess["context_limit"]) if sess.get("context_limit") else normalized.get("aup_context_limit"),
                "aup_batch_mode": "merged", "model_retries": 0, "retry_ambiguous": False, "retry_invalid_reply": False, "aup_auto_shutdown": False,
                "stream": False, "api_key_env": "", "endpoint": "",
                "platform_kind": "cloud", "cloud_simulated": bool(sess.get("simulated", False)),
                "hardware_evidence": attended_session.hardware_evidence_from_session(sess),
            }
            for key in ("max_prompt_chars", "context_window", "defect_limit", "defect_seed"):
                if payload.get(key) is not None:
                    config[key] = payload[key]
            if payload.get("max_tokens") is not None:
                config["max_tokens"] = int(payload["max_tokens"])
            config["api_timeout"] = int(api_timeout or normalized.get("api_timeout") or 450)
            config["max_reply_bytes"] = _effective_max_reply_bytes()
            report = ml.validate_model_configuration(config)
            if report["errors"]:
                raise ConfigError("AUP 云端改进配置无效：" + "；".join(report["errors"]))
            config["target_unit"] = raw_settings.get("target_unit")
            config["guidance"] = normalized.get("guidance") or ""
            return config
        if not normalized.get("aup_model_id") or not normalized.get("aup_model_revision"):
            raise ConfigError("实践 2 需要源实验绑定已验证的云端登记模型，请勿使用历史固定基线。")
        config = {**normalized, "aup_batch_mode": "merged", "aup_allow_model_download": False,
                  "aup_auto_restart": False, "aup_auto_shutdown": True, "model_retries": 0,
                  "retry_ambiguous": False, "stream": False, "api_key_env": "", "endpoint": ""}
        for key in ("aup_runtime_minutes", "aup_max_credits", "max_prompt_chars", "context_window", "defect_limit", "defect_seed"):
            if payload.get(key) is not None:
                config[key] = payload[key]
        if payload.get("max_tokens") is not None:
            config["aup_max_new_tokens"] = payload["max_tokens"]
        if payload.get("aup_runtime_minutes") is not None:
            config["aup_task_timeout_seconds"] = None
        config["project_dir"] = str(payload["_snapshot"])
        checks = _build_aup_request_config(config)
        snapshot = _aup_dynamic_model_snapshot(checks)
        _verify_cloud_ready(checks)
        return {**config, **checks, "aup_model_snapshot": snapshot,
                "target_unit": raw_settings.get("target_unit"), "max_reply_bytes": _effective_max_reply_bytes(),
                "guidance": normalized.get("guidance") or ""}
    endpoint = str(normalized.get("endpoint") or "").strip()
    if not endpoint:
        raise ConfigError("源实验 run.json 缺少 endpoint，无法调用模型。")
    api_key_env = str(normalized.get("api_key_env") or "")
    state = dict(normalized)
    state.update({
        "endpoint": endpoint, "model": str(normalized.get("model") or "").strip(),
        "local_protocol": normalized.get("local_protocol"), "api_protocol": normalized.get("api_protocol") if mode == "api" else None,
        "api_policy": normalized.get("api_policy"),
        "api_mapping": normalized.get("api_mapping") if mode == "api" else None,
        "api_headers": normalized.get("api_headers") if mode == "api" else None,
        "api_auth": normalized.get("api_auth", "bearer"),
        "model_mode": mode, "api_key_env": api_key_env,
        "ollama_json": mode == "local" and normalized.get("local_protocol") == "ollama",
        "max_reply_bytes": int(_effective_max_reply_bytes()),
        "max_tokens": int(normalized.get("max_tokens") or 4096),
        "max_prompt_chars": int(normalized.get("max_prompt_chars") or 60000),
        "api_timeout": int(api_timeout or normalized.get("api_timeout") or 900),
        "temperature": float(normalized.get("temperature") or 0),
        "test_dir": normalized.get("test_dir") or "tests",
        "framework": normalized.get("framework") or "",
        "guidance": normalized.get("guidance") or "",
        "requirements_mode": normalized.get("requirements_mode") or "spec",
        "focus_files": list(normalized.get("focus_files") or []),
        "context_files": normalized.get("context_files"),
        "test_origin": normalized.get("test_origin") or "",
        "defect_limit": int(normalized.get("defect_limit") if normalized.get("defect_limit") is not None else 20),
        "defect_seed": int(normalized.get("defect_seed") or 0),
        "context_window": normalized.get("context_window"),
        "model_retries": int(normalized.get("model_retries") if normalized.get("model_retries") is not None else 2),
        "retry_ambiguous": bool(normalized.get("retry_ambiguous") or False),
        "retry_invalid_reply": normalized.get("retry_invalid_reply", True) is True,
        "stream": bool(normalized.get("stream") if normalized.get("stream") is not None else True),
        "_model_api_key": inline_key,
    })
    state = upractice.revision_generation(state, payload)
    if payload.get("defect_limit") is not None:
        state["defect_limit"] = int(payload["defect_limit"])
    if payload.get("defect_seed") is not None:
        state["defect_seed"] = int(payload["defect_seed"])
    if is_example_endpoint(state.get("endpoint")):
        raise ConfigError(EXAMPLE_ENDPOINT_MESSAGE)
    check = ml.validate_model_configuration(state)
    if not check["ok"]:
        raise ConfigError("源实验继承的模型配置无效：" + "；".join(check["errors"]))
    if mode=="api" and state.get("api_mapping") is None and state.get("api_protocol") not in ("anthropic-messages", "gemini-generate-content") and not endpoint.rstrip("/").endswith("/chat/completions"):
        raise ConfigError("源实验 endpoint 应以 /chat/completions 结尾。")
    return state


def prepare_revision(runs_dir_str, exp_name, payload, *, for_preflight=False):
    """Build the exact feedback prompt without modifying the parent or calling a model."""
    runs_dir = resolve_runs_dir(runs_dir_str)
    output = _resolve_experiment_dir(runs_dir_str, exp_name)
    attempt = _latest_attempt_dir(output)
    if attempt is None:
        raise ValueError("所选实验尚未执行，无法进行实践 2 改进。")
    source = _read_revision_source(output, attempt)
    _check_preview(payload, attempt, source["fingerprint"])
    ml.call_evidence.check_policy_sources(payload, revision=True)
    raw_settings = source["settings"]
    runner.verify_api_origin(raw_settings, attempt)
    if raw_settings.get("offline_recovery"):
        raise ValueError("离线恢复稿没有继承推理服务。请在新实验中明确选择模型。")
    requirements, summary, staged = source["requirements"], source["summary"], source["staged"]
    inline_key = str(payload.get("api_key") or "").strip()
    api_timeout = payload.get("api_timeout")
    state = _state_from_saved_settings(raw_settings, requirements, payload={**payload, "_snapshot": staged},
                                       inline_key=inline_key, api_timeout=api_timeout)
    if isinstance(raw_settings.get("target_unit"), dict):
        state["target_unit"] = copy.deepcopy(raw_settings["target_unit"])
    selected_focus = list(state.get("focus_files") or [])
    test_dir = state.get("test_dir") or "tests"
    feedback = source["feedback"]
    prior_variant = str(raw_settings.get("variant") or "")
    prior_round = int(raw_settings.get("revision_round") or 0)
    test_result = (summary.get("stages") or {}).get("生成后测试") or {}
    repair_mode = test_result.get("exit_code", 0) != 0
    if repair_mode and prior_round >= 1:
        revision_round = prior_round
        default_var = f"{prior_variant}-Fix" if prior_variant else f"P2-Rev{revision_round}-Fix"
    else:
        revision_round = prior_round + 1
        default_var = f"P2-Rev{revision_round}"
    round_variant = str(payload.get("revision_variant") or "").strip() or default_var
    previous_tests = source["tests"]
    if os.name == "nt":
        runner.preflight_paths(staged, runs_dir / runner.experiment_folder_name(state), state,
                               generated=previous_tests)
    measuring_cloud = for_preflight and state["model_mode"] == "aup"
    initial_prompt = runner.build_prompt(
        staged, selected_focus, requirements, state["framework"], test_dir,
        state["guidance"], sys.maxsize if measuring_cloud else state["max_prompt_chars"],
        context_files=state.get("context_files") or (),
        requirements_mode=state["requirements_mode"], target_unit=state.get("target_unit"),
        context_budget_tokens=state.get("context_budget_tokens"))
    evidence_page, mutation_page, coverage_page = upractice.select_revision_evidence(
        feedback, repair_mode=repair_mode,
        coverage_start=payload.get("coverage_start", 0),
        mutation_start=payload.get("mutation_start", 0),
        mutation_page_size=payload.get("mutation_page_size"),
        evidence_page_size=payload.get("evidence_page_size"))
    if not repair_mode and not mutation_page and not coverage_page:
        raise ValueError("当前证据页没有可用于补充测试的记录，请检查报告、目标范围及分页设置。")
    editable = list(previous_tests)
    revision_prompt = upractice.build_revision_prompt(
        repair_mode=repair_mode, group_tests=previous_tests, evidence_page=evidence_page,
        initial_prompt=initial_prompt, revision_goal=str(payload.get("revision_goal") or ""))
    revision_bytes = revision_prompt.encode("utf-8")
    digest = hashlib.sha256(revision_bytes).hexdigest()
    if not previous_tests:
        raise ConfigError("未找到上轮实际执行的测试，请核对源实验。")
    if len(revision_prompt) > state["max_prompt_chars"] and not measuring_cloud:
        raise ConfigError(f"改进提示词超出字符预算，实际 {len(revision_prompt)} 字符，上限 {state['max_prompt_chars']} 字符。请缩小本轮证据范围。")
    binding = {"source": output.name, "attempt": attempt.name, "prompt": digest,
               "preview_sha256": source["fingerprint"],
               "parent": baseline_digest(raw_settings), "variant": round_variant,
               "draft": bool(payload.get("draft_only")), "goal": payload.get("revision_goal") or "",
               "defect_limit": state.get("defect_limit"), "defect_seed": state.get("defect_seed")}
    return dict(state=state, output=output, attempt=attempt, raw_settings=raw_settings,
                staged=staged, feedback=feedback, previous_tests=previous_tests,
                initial_prompt=initial_prompt, revision_prompt=revision_prompt, digest=digest,
                repair_mode=repair_mode, revision_round=revision_round, round_variant=round_variant,
                evidence_selection=upractice.revision_selection(payload, repair_mode=repair_mode,
                    coverage_count=len(coverage_page), mutation_count=len(mutation_page)),
                binding=binding, coverage_count=len(coverage_page), mutation_count=len(mutation_page))


def revision_cloud_request(plan):
    state = plan["state"]
    if state["model_mode"] != "aup":
        raise ConfigError("所选源实验没有使用 AUP 登记模型。")
    keys = (*utt_aup_settings.AUP_KEYS, "model_mode", "model", "focus_files", "framework",
            "test_dir", "target_selection", "context_budget_tokens", "max_prompt_chars", "context_window")
    return {**{k: state.get(k) for k in keys}, "_revision_binding": plan["binding"],
            "_registered_approval": _registered_approval(state)}


def revision_preflight(plan, runs_dir):
    from . import context_capacity as cc
    state = plan["state"]
    # An existing interactive GPU session needs the prompt check, not a new server quote.
    if state["model_mode"] in ("api", "local") or (
            state["model_mode"] == "aup" and state.get("aup_transport") == "attended_session"):
        budget = ml.prompt_budget(plan["revision_prompt"], max_prompt_chars=state["max_prompt_chars"],
                                  max_tokens=state["max_tokens"], context_window=state.get("context_window"))
        return {"ok": budget["ok"], "errors": budget["violations"], "warnings": budget["warnings"],
                "budget": budget, "source_attempt": plan["attempt"].name, "prompt_sha256": plan["digest"],
                "prompt_chars": len(plan["revision_prompt"]),
                "evidence_selection": plan["evidence_selection"],
                "model": state["model"], "temperature": state["temperature"], "stream": state["stream"]}
    request = revision_cloud_request(plan)
    budget = cc.resolve_context_budget(state)
    stats = _context_capacity_fields(plan["revision_prompt"], state, budget, target="revision")
    capacity = evaluate_aup_context_capacity(
        {"context_budget": budget, "requests": {"revision": stats}}, payload=state)
    if not capacity["ok"]:
        # No price probe or confirmation token on a rejected revision.
        report = {"ok": False, "errors": capacity["errors"], "warnings": capacity["warnings"]}
    else:
        report = aup_service.preflight_payload(request, str(runs_dir), check_context_capacity=False)
    report.update(context_capacity=capacity, model=state["model"], prompt_chars=len(plan["revision_prompt"]),
                  evidence_selection=plan["evidence_selection"],
                  prompt_sha256=plan["digest"], source_attempt=plan["attempt"].name)
    return _sanitize_for_api(report)


def execute_practice_2(runs_dir_str, exp_name, payload, log, set_stage, *, approved_fingerprint=None, labels=None):
    set_stage("提取覆盖缺口与存活变异体")
    runs_dir = resolve_runs_dir(runs_dir_str)
    if approved_fingerprint is None:
        parent = _resolve_experiment_dir(runs_dir_str, exp_name)
        parent_rj = _safe_read_json(parent / "run.json")
        if cs.infer_model_mode(parent_rj) == "aup" and parent_rj.get("aup_transport") != "attended_session":
            raise ConfigError("实践 2 云端反馈改进需要单独预检和费用确认。")
    plan = prepare_revision(runs_dir_str, exp_name, payload)
    state = plan["state"]
    cloud = state["model_mode"] == "aup"
    attended_cloud = cloud and state.get("aup_transport") == "attended_session"
    if (cloud and not attended_cloud) or approved_fingerprint is not None:
        fp = aup_service.request_fingerprint(revision_cloud_request(plan), str(runs_dir))
        if fp != approved_fingerprint:
            raise ConfigError("源实验、证据或模型配置变化，请重新确认本轮费用。")
    output, attempt = plan["output"], plan["attempt"]
    staged, raw_settings = plan["staged"], plan["raw_settings"]
    previous_tests, feedback = plan["previous_tests"], plan["feedback"]
    revision_round, round_variant = plan["revision_round"], plan["round_variant"]
    initial_prompt, revision_prompt = plan["initial_prompt"], plan["revision_prompt"]
    repair_mode, digest = plan["repair_mode"], plan["digest"]
    test_dir, editable = state["test_dir"], list(previous_tests)
    # create_revision_experiment saves the selected feedback and prompt in
    # the child. Leave every byte of the prior attempt intact.
    log(f"覆盖缺口 {plan['coverage_count']} 条 · 变异体 {plan['mutation_count']} 条")
    set_stage("调用大模型生成改进稿")
    draft_only = bool(payload.get("draft_only"))
    new_output, new_staged, new_settings = upractice.create_revision_experiment(
        source_output=output, source_attempt=attempt, staged=staged, runs_dir=runs_dir,
        prior_settings=raw_settings, revision_round=revision_round, round_variant=round_variant,
        page=1, prompt_text=revision_prompt, initial_prompt=initial_prompt, feedback=feedback,
        prompt_sha256=digest, keep_prior_baseline=repair_mode, round_state="current",
        baseline_source="Web 平台实践 2 改进链", draft_only=draft_only,
        parent_extra={"evidence_selection": plan["evidence_selection"]})
    job_manager.bind_created_experiment(new_output)
    organization.register(runs_dir, new_output, labels, output)
    new_settings.update({
        "requirements": state["requirements"],
        "temperature": state.get("temperature", 0),
        "stream": state["stream"],
        "disable_thinking": state.get("disable_thinking") is True,
        "api_timeout": state["api_timeout"],
        "defect_limit": state["defect_limit"],
        "defect_seed": state["defect_seed"],
        "max_tokens": state["max_tokens"],
        "max_prompt_chars": state["max_prompt_chars"],
        "context_window": state.get("context_window"),
        "local_protocol": state.get("local_protocol"), "api_protocol": state.get("api_protocol"), "api_policy": state.get("api_policy"), "api_mapping": state.get("api_mapping"), "api_headers": state.get("api_headers"), "api_auth": state.get("api_auth", "bearer"), "api_key_env": state["api_key_env"],
    })
    if cloud:
        for key in (*utt_aup_settings.AUP_KEYS, "aup_transport", "aup_session_id", "aup_context_limit", "platform_kind", "cloud_simulated",
                    "hardware_evidence", "aup_model_snapshot", "target_selection", "target_unit",
                    "context_budget_tokens", "model_selection", "model_retries", "retry_ambiguous", "retry_invalid_reply", "disable_thinking"):
            if state.get(key) is not None or key in utt_aup_settings.AUP_KEYS:
                new_settings[key] = state.get(key)
    runner.save_experiment_settings(new_output, new_settings)
    atomic_write_json(new_output / "base_tests.json", previous_tests)
    atomic_write_json(new_output / "revision_meta.json", {
        "repair_mode": repair_mode, "allow_new": not repair_mode, "editable": editable,
        "source_experiment": output.name, "source_attempt": attempt.name,
        "preview_sha256": plan["binding"]["preview_sha256"], "prompt_sha256": digest,
    })
    usage: dict[str, Any] = {}
    telemetry: dict[str, Any] = {}
    retry_state = {"retries": 0}
    names = []
    try:
        response = None
        if (_latest_attempt_dir(output) != attempt or
                _read_revision_source(output, attempt)["fingerprint"] != plan["binding"]["preview_sha256"]):
            raise ValueError(_STALE_REVISION)
        if cloud:
            from .revision_cloud import generate_revision, record_revision_output
            response, summary, attention = generate_revision(state, new_output, revision_prompt, digest,
                                                              round_variant, log, set_stage)
            if attention.get("required"):
                outcome = {"experiment": new_output.name, "runs_dir": str(runs_dir),
                           "aup": _sanitize_for_api(summary)}
                return {**outcome, "_job_outcome": _attention_job_outcome(attention, outcome)}
        names, result, usage, telemetry = upractice.generate_with_model(
            cloud_result=response, state=state, output=new_output, staged=new_staged, prompt=revision_prompt,
            call_log_path=new_output / "model_calls.json", phase="revision",
            request_label=round_variant, usage=usage, telemetry=telemetry, retry_state=retry_state,
            base_tests=previous_tests, editable_tests=editable, allow_new=not repair_mode,
            test_dir=test_dir, max_prompt_chars=state["max_prompt_chars"],
            max_retries=state.get("model_retries"), retry_ambiguous=bool(state.get("retry_ambiguous")))
        if cloud:
            record_revision_output(new_output, names=names)
        if usage:
            new_settings["token_usage"] = usage
        telemetry["retry_count"] = retry_state["retries"]
        new_settings["model_telemetry"] = telemetry
        runner.save_experiment_settings(new_output, new_settings)
        runner.update_experiment_status(new_output, "generated", note="实践 2 改进稿已生成")
        if _revision_unchanged(new_output):
            log("实践 2 的模型原稿与上一轮实际执行稿完全相同。已保留本次调用，不能据此判定改进。")
        if cloud:
            rexp._write_aup_status(new_output)
    except Exception as exc:
        if cloud:
            if (response is not None and not isinstance(exc, utt_cancel.CancelledError)
                    and not (new_output / "batch_results.json").exists()):
                try:
                    record_revision_output(new_output, names=names, error=exc)
                except (OSError, ValueError, KeyError) as record_error:
                    log(f"未能保存改进批次记录：{type(record_error).__name__}")
            saved, alert = _aup_attention_for_output(new_output)
            if alert.get("required"):
                exc.job_outcome = _attention_job_outcome(alert, {
                    "experiment": new_output.name, "runs_dir": str(runs_dir),
                    "aup": _sanitize_for_api(saved)})
                raise
        if isinstance(exc, utt_cancel.CancelledError):
            runner.update_experiment_status(new_output, "cancelled", note=f"任务被取消：{exc}")
        else:
            runner.mark_experiment_failed(new_output, "实践 2 改进", exc)
        raise

    draft_check = round_review.draft_review(new_output)
    if draft_check["hold_auto"] and not draft_only:
        set_stage("改进稿需要核对旧用例")
        log("自动执行已暂停。检测到改动旧用例或测试质量风险，请核对草稿后手动执行。")
    if draft_only or draft_check["hold_auto"]:
        log(f"草稿已保存（未执行）：{new_output.name}。可在「实验与报告」中审阅生成测试代码后点击「执行测试与评估」。")
        outcome = {"experiment": new_output.name, "draft_only": True, "parent": output.name,
                   "review_required": draft_check["hold_auto"], "runs_dir": str(runs_dir)}
    else:
        outcome = execute_draft_experiment(str(runs_dir), new_output.name, payload, log, set_stage)
    if cloud:
        outcome["aup"] = _sanitize_for_api(summary)
    return outcome


def validate_recheck(exp_dir, payload):
    version = payload.get("test_version", "original")
    settings, _ = runner.preflight_attempt(exp_dir, version)
    if settings.get("framework") == "Java / Maven / JUnit":
        for key in ("baseline_command", "test_command", "coverage_command", "mutation_command"):
            settings[key] = runner.maven_policy_command(settings.get(key) or [])
    return round_review.check_recheck(
        exp_dir, version, payload.get("expected_test_snapshot"), payload["recheck_of"], settings,
        round_review.snapshot_identity(runner.project_snapshot_path(exp_dir)),
        round_review.file_identity(exp_dir / "requirements.txt"))


def execute_draft_experiment(
    runs_dir_str: str | None,
    exp_name: str,
    payload: dict[str, Any],
    log: Callable[[str], None],
    set_stage: Callable[[str], None],
) -> dict[str, Any]:
    """执行已生成测试（原稿或人工修改稿）并统一终评、对比与归档。"""
    test_version = runner.checked_test_version(payload.get("test_version", "original"))
    runs_dir = resolve_runs_dir(runs_dir_str)
    exp_dir = _resolve_experiment_dir(runs_dir_str, exp_name)
    issue = _generated_issue(exp_dir)
    if issue:
        raise ValueError(issue)
    expected_snapshot = payload.get("expected_test_snapshot")
    runner.check_test_snapshot(exp_dir, test_version, expected_snapshot)
    recheck = payload.get("recheck_of")
    if recheck is not None:
        validate_recheck(exp_dir, payload)
        log("同稿复测已绑定 " + recheck["attempt"] + "，不重新请求模型。")
    staged = runner.project_snapshot_path(exp_dir)
    from .offline_replies import _record
    settings = _record(exp_dir, "run.json")
    requirements = _safe_read_text(exp_dir / "requirements.txt").strip() or "请测试这个项目。"
    defect_limit = int(payload["defect_limit"]) if payload.get("defect_limit") is not None else int(settings.get("defect_limit", 20))
    defect_seed = int(payload["defect_seed"]) if payload.get("defect_seed") is not None else int(settings.get("defect_seed", 0))
    try:
        runner.update_experiment_status(exp_dir, "generated", note=f"准备执行 ({test_version})", round_state="current")
        set_stage(f"执行测试、覆盖率与变异测试 ({test_version})")
        new_attempt, stages, artifacts, metrics = runner.run_attempt(
            exp_dir, test_version, expected_test_snapshot=expected_snapshot,
            **({"recheck_of": recheck} if recheck is not None else {}))
        for label, res in stages.items():
            log(f"  {label} · {res.get('diagnosis') or res['status']} · 退出码 {res.get('exit_code')}")
        set_stage("缺陷注入、评分、对比与归档")
        result = upractice.finalize_attempt(
            exp_dir, new_attempt, staged=staged, settings=settings,
            defect_limit=defect_limit, defect_seed=defect_seed,
            requirements=requirements, requirements_mode=settings.get("requirements_mode") or "spec",
            test_origin=settings.get("test_origin"), progress=log, test_version=test_version)
        if (exp_dir / "aup_execution.json").is_file():
            rexp._update_batch_after_execution(exp_dir, new_attempt)
        if result.get("comparison"):
            log(runner.comparison_console(result["comparison"]))
        return {"experiment": exp_dir.name, "attempt": new_attempt.name, "runs_dir": str(runs_dir)}
    except utt_cancel.CancelledError as exc:
        runner.update_experiment_status(exp_dir, "cancelled", note=f"任务被取消：{exc}")
        raise
    except Exception as exc:
        runner.mark_experiment_failed(exp_dir, "执行测试与终评", exc)
        raise


def execute_resume_reply(
    runs_dir_str: str | None,
    exp_name: str,
    payload: dict[str, Any],
    log: Callable[[str], None],
    set_stage: Callable[[str], None],
) -> dict[str, Any]:
    """离线恢复：从已保存的原始回复（model_reply.txt）重新解析测试，不重新调用模型。"""
    runner.checked_test_version(payload.get("test_version", "original"))
    set_stage("从已保存原始回复离线恢复")
    exp_dir = _resolve_experiment_dir(runs_dir_str, exp_name)
    from .offline_replies import can_rename
    if can_rename(exp_dir):
        raise ValueError("测试文件重名，请打开关联实验预览并重命名另存。")
    reply_state = _reply_content_state(exp_dir)
    if reply_state is None:
        raise ValueError("原始回复完整性无法核实，请检查文件、大小及记录摘要，禁止替换原件。")
    if not reply_state:
        raise ValueError("该实验没有已保存的模型原始回复 model_reply.txt，无法离线恢复。")
    if not os.path.lexists(exp_dir / "generated_files.json"):
        issue = _draft_issue(exp_dir)
        if issue:
            raise ValueError(issue)
        from .offline_replies import _record
        settings = _record(exp_dir, "run.json")
        base_tests = _safe_read_json(exp_dir / "base_tests.json") or None
        meta = _safe_read_json(exp_dir / "revision_meta.json")
        names = upractice.resume_from_saved_reply(
            exp_dir, reply_name="model_reply.txt", test_dir=settings.get("test_dir") or "tests",
            base_tests=base_tests, editable_tests=meta.get("editable") or (list(base_tests) if base_tests else ()),
            allow_new=bool(meta.get("allow_new", True)))
        log("已离线恢复测试文件：" + "、".join(names))
    else:
        issue = _generated_issue(exp_dir)
        if issue:
            raise ValueError(issue)
        log("实验已存在 generated_files.json，跳过解析恢复。")
    if payload.get("execute"):
        return execute_draft_experiment(str(resolve_runs_dir(runs_dir_str)), exp_name, payload, log, set_stage)
    return {"experiment": exp_dir.name, "resumed": True}


# ---------------------------------------------------------------------------
# 重复采样 / 聚合 / 删除
# ---------------------------------------------------------------------------

def _stream_subprocess(cmd: list[str], cwd: Path, env: dict[str, str], log: Callable[[str], None]):
    log("$ " + " ".join(cmd))
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        start_new_session=(os.name == "posix"),
    )
    job_manager.register_proc(proc)
    lines: queue.Queue = queue.Queue()

    def reader():
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line.rstrip("\r\n"))
        finally:
            lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    try:
        finished = False
        while not finished:
            token = job_manager.current_token()
            if token is not None and token.is_cancelled():
                kill_process_tree(proc)
                raise utt_cancel.CancelledError(token.reason or "任务已被用户取消。")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    break
                continue
            if line is None:
                finished = True
                break
            log(line)
        rc = proc.wait(timeout=10)
        job_manager.check_cancelled()
        if rc != 0:
            raise RuntimeError(f"子进程退出码 {rc}")
    except BaseException:
        if proc.poll() is None:
            kill_process_tree(proc)
        raise
    finally:
        job_manager.unregister_proc(proc)


def _settle_sampling_job(exp_dir, ref, cancelled, log):
    """A killed child cannot run its exception handler. Never infer ownership from time or name."""
    root = runner.experiment_runs_root(exp_dir)
    for folder in root.iterdir():
        record = folder / "run.json"
        try:
            if not record.is_file() or record.resolve() != record:
                continue
            data = _safe_read_json(record)
            if (not isinstance(data, dict) or data.get("sample_job_ref") != ref
                    or data.get("design_role") != "sample" or data.get("parent_experiment") != exp_dir.name
                    or data.get("experiment_name") != folder.name or data.get("runs_root") != str(root)
                    or data.get("status") in {"finished", "failed", "cancelled", "abandoned"}):
                continue
            runner.settle_unfinished_sample(folder, cancelled=cancelled)
        except (OSError, ValueError, TypeError) as exc:
            log(f"采样终态核对失败：{type(exc).__name__}")


def execute_repeat_sampling(
    runs_dir_str: str | None,
    exp_name: str,
    payload: dict[str, Any],
    log: Callable[[str], None],
    set_stage: Callable[[str], None],
) -> dict[str, Any]:
    set_stage("执行重复采样")
    exp_dir = _resolve_experiment_dir(runs_dir_str, exp_name)
    if _safe_read_json(exp_dir / "run.json").get("offline_recovery"):
        raise ValueError("离线恢复稿不继承模型，不能重复采样。")
    times = payload.get("times", 3)
    if type(times) is not int or times < 1 or times > 100:
        raise ValueError("采样次数须在 1–100 之间。")
    variant = str(payload.get("variant") or "").strip()
    baseline = str(payload.get("baseline") or "").strip()
    defect_limit = payload["defect_limit"] if payload.get("defect_limit") is not None else 20
    if type(defect_limit) is not int or defect_limit < 0:
        raise ValueError("缺陷注入条数须为非负整数，0 表示关闭。")
    settings = _safe_read_json(exp_dir / "run.json")
    normalized = cs.normalize_settings(settings)
    if normalized.get("model_mode") == "aup":
        raise ConfigError(
            "AUP 云端不支持重复采样：每次采样都可能启动收费 GPU 实例，且平台禁止自动重启/循环启动云端实例。"
            "请改用本地模型或外部 API。")
    secret_name = ""
    secret_value = ""
    if normalized.get("model_mode") == "local" and not normalized.get("local_protocol"):
        raise ConfigError("原实验缺少本机推理协议，请先明确配置并新建实验。")
    if normalized.get("model_mode") in {"local","api"}:
        secret_name = str(normalized.get("api_key_env") or "").strip()
        policy_error = san.credential_env_policy_error(secret_name)
        if policy_error:
            raise ConfigError(policy_error)
        if secret_name and os.getenv(secret_name):
            secret_value = os.getenv(secret_name, "")
        elif payload.get("api_key"):
            raise ValueError("重复采样通过独立子进程执行，不接受仅内存临时密钥；请设置环境变量 "
                             f"{secret_name or 'API_KEY'} 后重试。")
        elif secret_name:
            raise ValueError(f"未设置认证环境变量 {secret_name}，无法重复采样。")
    cmd = [sys.executable, str(TEMPLATE_DIR / "repeat_sampling.py"), str(exp_dir),
           "--times", str(times), "--defect-limit", str(defect_limit)]
    if variant:
        cmd += ["--variant", variant]
    if baseline:
        cmd += ["--baseline", baseline]
    env = san.clean_subprocess_env(extra={
        "PYTHONIOENCODING": "utf-8",
        "UTT_MAX_MODEL_REPLY_BYTES": str(int(_effective_max_reply_bytes())),
    }, keep_secret_variable=secret_name, secret_value=secret_value)
    ref = uuid.uuid4().hex
    env["UTT_SAMPLE_JOB_REF"] = ref
    try:
        _stream_subprocess(cmd, TEMPLATE_DIR, env, log)
    except BaseException as exc:
        try:
            _settle_sampling_job(exp_dir, ref, isinstance(exc, utt_cancel.CancelledError), log)
        except (OSError, ValueError, TypeError) as status_error:
            log(f"无法核对采样任务终态：{type(status_error).__name__}")
        raise
    organization.register(exp_dir.parent)
    return {"experiment": exp_dir.name, "times": times}


# An unavailable output lock cannot be used to overwrite a concurrent writer.
# Revoke only the previously visible generation, with a memory fallback for read-only stores.
_rejected_aggregations = {}


def _reject_previous(root, previous):
    if previous:
        _rejected_aggregations[root] = previous
        note = root / "derived" / ".aggregation-rejected"
        try:
            if note.resolve() == note:
                runner.save_json(note, {"aggregation_id": previous})
        except OSError:
            pass


def has_aggregation_attempts(root: Path) -> bool:
    """Use the same experiment scope as aggregate.scan, including nested batches.

    This checks for execution records only. Sample eligibility, exclusions and
    missing metrics are evaluated by the aggregator, never by the list view.
    """
    import aggregate
    for experiment in aggregate.experiment_dirs(root):
        attempts = experiment / "attempts"
        if attempts.resolve() != attempts:
            continue
        for path in attempts.glob("run-*"):
            if path.is_dir() and path.resolve() == path:
                return True
    return False


def require_aggregation_attempts(root: Path) -> None:
    if not has_aggregation_attempts(root):
        raise ValueError("当前实验空间没有执行记录。请先完成一次测试，再运行聚合。")


def execute_aggregate(
    runs_dir_str: str | None,
    baseline_variant: str | None,
    log: Callable[[str], None],
    set_stage: Callable[[str], None],
) -> dict[str, Any]:
    set_stage("运行跨实验聚合")
    runs_dir = resolve_runs_dir(runs_dir_str)
    # A queued job may have lost its inputs. Check again before writing a marker.
    require_aggregation_attempts(runs_dir)
    import aggregate
    out = runs_dir / "derived"
    marker = out / "aggregation.json"
    if any(p.resolve() != p for p in (out, marker)):
        raise ValueError("拒绝重定向的聚合路径。")
    previous = _safe_read_json(marker)
    generation = uuid.uuid4().hex
    state = {"aggregation_id": generation, "status": "running", "files": {}, "source": "scan"}
    try:
        out.mkdir(exist_ok=True)
        lock = out / ".aggregation.lock"
        if lock.resolve() != lock:
            raise ValueError("拒绝重定向的聚合锁。")
        with aggregate.aggregation_lock(out):
            runner.save_json(marker, state)
    except (SystemExit, OSError, ValueError) as exc:
        if previous.get("status") == "ok":
            _reject_previous(runs_dir, previous.get("aggregation_id"))
        raise RuntimeError(str(exc)) from exc
    try:
        cmd = [sys.executable, str(TEMPLATE_DIR / "aggregate.py"), str(runs_dir),
               "--aggregation-id=" + generation]
        if baseline_variant and baseline_variant.strip():
            cmd.append("--baseline=" + baseline_variant.strip())
        env = san.clean_subprocess_env(extra={"PYTHONIOENCODING": "utf-8"})
        _stream_subprocess(cmd, TEMPLATE_DIR, env, log)
        result = get_aggregation_reports(str(runs_dir))
        if result.get("aggregation_id") != generation:
            raise ValueError("聚合输出未完成或已被其他任务取代。")
        return result
    except BaseException:
        try:
            with aggregate.aggregation_lock(out):
                if _safe_read_json(marker).get("aggregation_id") == generation:
                    runner.save_json(marker, {**state, "status": "failed"})
        except (OSError, SystemExit):
            log("无法更新聚合状态，请核对当前任务后再重新聚合。")
        raise


def _aggregation_snapshot(root):
    """Return only verified bytes from a single completed aggregation, never reopen for download."""
    derived = root / "derived"
    marker = derived / "aggregation.json"
    files = {"results.csv": derived / "results.csv", "results_wide.csv": derived / "results_wide.csv",
             "Summary.md": derived / "Summary.md", "实验索引.md": root / "实验索引.md"}
    excluded = root / "excluded.json"
    try:
        for path in (derived, marker, excluded, *files.values()):
            if path.resolve() != path:
                raise ValueError("拒绝重定向的聚合路径")
        if derived.exists():
            import aggregate
            if aggregate.pending_deletions(derived):
                return "", {}, "存在未完成的删除，旧报告已停用。请重新聚合，若仍失败请核查暂存原件与账本。"
        if not marker.exists() and not any(p.exists() for p in files.values()):
            return "", {}, ""
        start = marker.read_bytes()
        record = json.loads(start)
        if (not isinstance(record, dict) or record.get("status") != "ok"
                or not isinstance(record.get("files"), dict) or not record.get("aggregation_id")):
            raise ValueError("尚未完成聚合")
        note = derived / ".aggregation-rejected"
        if (note.resolve() != note or _rejected_aggregations.get(root) == record["aggregation_id"]
                or (note.exists() and _safe_read_json(note).get("aggregation_id") in (None, record["aggregation_id"]))):
            raise ValueError("旧报告已失效")
        data = {}
        for key, path in files.items():
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != record["files"].get(key):
                raise ValueError("文件不匹配")
            data[key] = raw
        exclusion_digest = hashlib.sha256(excluded.read_bytes()).hexdigest() if excluded.exists() else ""
        if (record.get("exclusions_sha256") != exclusion_digest
                or record.get("inputs_sha256") != aggregate.aggregation_inputs_digest(root, record.get("source"))
                or marker.read_bytes() != start):
            raise ValueError("聚合范围已变化")
        return record["aggregation_id"], data, ""
    except (OSError, ValueError, RuntimeError):
        return "", {}, "聚合未完成、已过期或无法验证。请核对执行记录和任务日志后重新聚合。"


def get_aggregation_reports(runs_dir_str: str | None = None) -> dict[str, Any]:
    root = resolve_runs_dir(runs_dir_str)
    generation, files, warning = _aggregation_snapshot(root)
    has_attempts = has_aggregation_attempts(root)
    def text(key):
        return files.get(key, b"").decode("utf-8-sig")
    rows = csv.DictReader(io.StringIO(text("results.csv"), newline=""))
    from itertools import islice
    return _sanitize_for_api({
        "runs_dir": str(root), "aggregation_id": generation, "stale": bool(warning), "warning": warning,
        "has_attempts": has_attempts,
        "summary_markdown": text("Summary.md")[:400_000], "index_markdown": text("实验索引.md")[:400_000],
        "results_csv_exists": "results.csv" in files, "results_rows": list(islice(rows, 500)),
    })


def _active_jobs_for(exp_name: str, runs_dir: str) -> list[dict[str, Any]]:
    active = []
    for job in job_manager.list_jobs():
        if job.get("status") not in {"queued", "running", "cancelling"}:
            continue
        meta = job.get("meta") or {}
        if meta.get("experiment") == exp_name or meta.get("parent") == exp_name:
            if not runs_dir or str(job.get("runs_dir") or "") == str(runs_dir):
                active.append(job)
    return active


def _deletion_ledger(ledger: Path, name: str):
    """Use the same validated relative identities as aggregation. Keep untouched bytes."""
    if not os.path.lexists(ledger):
        return None, None
    if (runner._is_link_like(ledger) or not ledger.is_file()
            or ledger.stat().st_nlink != 1 or ledger.resolve() != ledger):
        raise ValueError("实验账本路径异常，已停止删除。")
    from .offline_replies import _unique
    raw = ledger.read_bytes()
    rows = iter(runner.ledger_rows(ledger))
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    kept = [bom]
    for line in io.BytesIO(raw[len(bom):]):
        if line.strip():
            # Reject ambiguous path fields even when the standard JSON reader accepts the last one.
            json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
            row = next(rows)
            rel = Path(row["path"])
            if rel == Path("."):
                raise ValueError("无法确认账本记录所属目录。")
            if rel.is_relative_to(Path(name)):
                continue
        kept.append(line)
    if next(rows, None) is not None or ledger.read_bytes() != raw:
        raise ValueError("账本已变化，请重新核对。")
    return raw, b"".join(kept)


def _deletion_target(root, name):
    target = root / name
    if (not name or name in (".", "..") or Path(name).name != name
            or any(c in name for c in ("/", "\\", ":")) or name.rstrip(" .") != name
            or name.casefold() in {"derived", "revision-drafts", "research", "experiment", "data"}
            or target.resolve() != target or runner._is_link_like(target)):
        raise ValueError("不能删除受保护或重定向的目录。")
    if not target.is_dir():
        raise FileNotFoundError("找不到实验目录。")
    record = target / "run.json"
    if runner._is_link_like(record) or not record.is_file() or not _safe_read_json(record):
        raise ValueError("缺少有效实验配置，无法确认删除对象。")
    variant = _safe_read_json(record).get("variant")
    for job in job_manager.blocking_jobs():
        meta = job.get("meta") or {}
        location = job.get("runs_dir") or meta.get("runs_dir")
        folder = Path(location) if location else None
        if folder and folder.is_relative_to(target):
            raise ValueError("子目录仍有活动任务，不能删除。")
        refs = [meta.get(k) for k in ("experiment", "parent", "baseline_run", "source")]
        if isinstance(job.get("result"), dict):
            refs.append(job["result"].get("experiment"))
        if ((folder == root and variant and variant == meta.get("variant")) or
                any(((folder or root) / str(ref)).is_relative_to(target) for ref in refs if ref)):
            raise ValueError("该实验有正在运行、排队或待处理的任务，不能删除。")
    _verify_deletion_owner(root, target)
    return target


def _verify_deletion_owner(root: Path, target: Path) -> None:
    """Check every descendant before moving anything. Never follow a declared root."""
    import stat
    from .offline_replies import _unique
    todo = [target]
    while todo:
        folder = todo.pop()
        names = set()
        for path in folder.iterdir():
            info = path.lstat()
            key = path.name.casefold()
            names.add(key)
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                raise ValueError("实验子树路径重定向，已停止删除。")
            if key in {"runs.jsonl", ".runs-ledger.lock"}:
                raise ValueError("实验子树包含其他运行根，已停止删除。")
            if stat.S_ISDIR(info.st_mode):
                if key in {"research", "experiment", "data", "run.json"}:
                    raise ValueError("实验子树包含受保护或异常目录。")
                todo.append(path)
            elif key == "run.json":
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("无法验证实验归属。")
                record = json.loads(path.read_bytes(), object_pairs_hook=_unique)
                owner = record.get("runs_root") if isinstance(record, dict) else None
                if not isinstance(owner, str) or not Path(owner).is_absolute() or Path(owner) != root:
                    raise ValueError("无法确认实验属于当前运行根目录，请从所属根目录操作。")
        if "attempts" in names and "run.json" not in names:
            raise ValueError("子实验配置缺失，无法确认运行根目录。")


def _stage_deletion(target, pending, identity, config_bytes, ledger, before):
    """Windows denies a directory rename while even a child file is being read."""
    import time
    root = target.parent
    stage = pending.parent
    stage_identity = stage.stat()
    deadline = time.monotonic() + 1.5
    for attempt in range(25):
        if attempt:
            time.sleep(min(0.005 * attempt, 0.05))
            ensure_workspace_active(root)
            if (stage.resolve() != stage or runner._is_link_like(stage)
                    or not os.path.samestat(stage_identity, stage.stat()) or os.path.lexists(pending)):
                raise ValueError("删除暂存目录已变化，请重新聚合核查。")
            current = _deletion_target(root, target.name)
            if (not os.path.samestat(identity, current.stat())
                    or (current / "run.json").read_bytes() != config_bytes
                    or (ledger.read_bytes() if ledger.exists() else None) != before):
                raise ValueError("实验或账本在等待期间发生变化，已停止删除。请刷新并重新聚合。")
        try:
            target.rename(pending)
            return
        except PermissionError as exc:
            # A retry must never turn a refusal into a deletion of a different
            # object. Never retry an ambiguous move or a non-sharing error.
            if os.path.lexists(pending) or not target.is_dir():
                raise ValueError("无法确认移动结果，已停止删除。请重新聚合核查。") from None
            if (getattr(exc, "winerror", None) not in (5, 32, 33)
                    or attempt == 24 or time.monotonic() >= deadline):
                raise ValueError("实验文件被占用或无移动权限，未执行删除。请检查后重试，旧报告需重新聚合。") from None


def delete_experiment(runs_dir_str: str | None, exp_name: str) -> dict[str, Any]:
    root = resolve_runs_dir(runs_dir_str)
    with history_lock(root):
        ensure_workspace_active(root)
        return _delete_history_entry(root, exp_name)


def _delete_history_entry(root, exp_name):
    import aggregate
    target = _deletion_target(root, exp_name)
    # Freeze historical numbers before the folder disappears, even on the first change.
    organization.register(root)
    initial = target.stat()
    config_bytes = (target / "run.json").read_bytes()
    out = root / "derived"
    marker = out / "aggregation.json"
    for path in (out, marker, out / ".aggregation.lock"):
        if path.resolve() != path or runner._is_link_like(path):
            raise ValueError("聚合路径重定向，拒绝删除。")
    out.mkdir(exist_ok=True)
    ledger = root / "runs.jsonl"
    try:
        with aggregate.aggregation_lock(out), runner.ledger_transaction(root):
            if aggregate.pending_deletions(out):
                raise ValueError("存在未完成的删除，请先重新聚合核查。")
            before, after = _deletion_ledger(ledger, exp_name)
            ensure_workspace_active(root)
            if (not os.path.samestat(initial, _deletion_target(root, exp_name).stat())
                    or (target / "run.json").read_bytes() != config_bytes):
                raise ValueError("删除对象已变化。")
            # Revoke first. A failed transaction may require reaggregation, but
            # cannot expose old downloads. A running child also loses its lease.
            atomic_write_json(marker, {"status": "invalidated", "aggregation_id": uuid.uuid4().hex,
                                       "reason": "experiment_deletion", "files": {}})
            staging = out / (".deleting-" + uuid.uuid4().hex)
            staging.mkdir()
            # Both aggregation scanners skip the project segment of a snapshot.
            pending = staging / "project"
            try:
                atomic_write_json(staging / "operation.json", {
                    "target": exp_name, "root": str(root), "stage": staging.name,
                    "identity": [initial.st_dev, initial.st_ino],
                    "config": aggregate.deletion_stamp(config_bytes),
                    "before": aggregate.deletion_stamp(before),
                    "after": aggregate.deletion_stamp(after),
                })
                _stage_deletion(target, pending, initial, config_bytes, ledger, before)
                try:
                    _verify_deletion_owner(root, pending)
                    if (not os.path.samestat(initial, pending.stat())
                            or (pending / "run.json").read_bytes() != config_bytes):
                        raise ValueError("实验在移动期间发生变化，已停止删除。请重新聚合核查。")
                    current = ledger.read_bytes() if ledger.exists() else None
                    if current != before:
                        raise ValueError("账本在删除期间发生变化。")
                    if before != after:
                        try:
                            atomic_write_bytes(ledger, after)
                        except PermissionError:
                            raise ValueError("账本被占用或无写入权限，已停止删除。请检查后重试，旧报告需重新聚合。") from None
                except BaseException:
                    if (ledger.read_bytes() if ledger.exists() else None) != before:
                        raise RuntimeError("账本已变化，保留暂存原件，请重新聚合核查。")
                    if os.path.lexists(target):
                        raise RuntimeError(f"目录已被占用，已保留待恢复副本 {staging.name}。")
                    pending.rename(target)
                    raise
            except BaseException:
                if not pending.exists():
                    runner.remove_tree(staging)
                raise
            if not runner.remove_tree(pending) or not runner.remove_tree(staging):
                raise RuntimeError(f"实验已移出，隔离目录清理未完成，请核查 {staging.name}。")
    except SystemExit as exc:
        raise ValueError("正在聚合或无法取得锁，未执行删除。") from exc
    try:
        organization.register(root)
    except (OSError, ValueError):
        # The experiment and ledger are already committed. Listing recomputes
        # the view and the next registration will prune this stale entry.
        return {"deleted": exp_name, "warning": "实验已删除，分组索引暂未更新。请刷新列表并重新聚合。"}
    return {"deleted": exp_name}


# ---------------------------------------------------------------------------
# 仪表盘与实验对比
# ---------------------------------------------------------------------------

def _mutation_sample(rows):
    """Describe the samples in an unweighted mean, retaining provisional evidence."""
    selected = [row for row in rows if type(row.get("effective_rate")) in (int, float)]
    denominators = [row["effective_denominator"] for row in selected
                    if runner.metric_count(row.get("effective_denominator")) and row["effective_denominator"]]
    return {
        "samples": len(selected),
        "inconclusive": sum(bool(row.get("timeout") or row.get("undetermined")) for row in selected),
        "denominator_min": min(denominators, default=None),
        "denominator_max": max(denominators, default=None),
        "missing_denominator": len(selected) - len(denominators),
    }


def get_dashboard(runs_dir_str: str | None = None) -> dict[str, Any]:
    runs_dir = resolve_runs_dir(runs_dir_str)
    listing = list_experiments(str(runs_dir))
    exps = listing["experiments"]
    finished = [e for e in exps if e["status"] == "finished" and e.get("attempt")]
    failed = [e for e in exps if e["status"] in {"failed", "cancelled", "interrupted"}]

    def avg_ratio(values):
        vals = [v for v in values if isinstance(v, (int, float))]
        return round(sum(vals) / len(vals), 4) if vals else None

    coverage_rows = [{**e["metrics"], "metric_states": e.get("metric_states")} for e in finished]
    unit = _aggregate_coverage_unit(coverage_rows)
    line_ratios = [n / 100 for row in coverage_rows if (n := _line_coverage_percent(row)) is not None]
    mutation_by_tool: dict[str, list[dict[str, Any]]] = {}
    for e in finished:
        for tool in e.get("mutation_tools") or []:
            if type(tool.get("effective_rate")) in (int, float):
                mutation_by_tool.setdefault(tool["tool"], []).append(tool)
    defect_rates = [e["metrics"].get("defect_rate") for e in finished
                    if isinstance(e["metrics"].get("defect_rate"), (int, float))]
    token_counts = [e["metrics"].get("token_total") for e in exps]
    total_tokens = (sum(token_counts) if token_counts and all(
        runner.metric_count(count) for count in token_counts) else None)
    languages: dict[str, int] = {}
    frameworks: dict[str, int] = {}
    for e in exps:
        if e.get("framework"):
            frameworks[e["framework"]] = frameworks.get(e["framework"], 0) + 1
        lang = (e.get("model_mode") or "") and (e.get("language") or "")
        if lang:
            languages[lang] = languages.get(lang, 0) + 1
    jobs = job_manager.list_jobs()
    tools = _tool_info()
    return _sanitize_for_api({
        "runs_dir": str(runs_dir),
        "runs_dir_options": discover_preset_runs_dirs(),
        "counts": {
            "experiments": len(exps), "finished": len(finished), "failed": len(failed),
            "active_jobs": len([j for j in jobs if j.get("status") in {"queued", "running", "cancelling"}]),
            "succeeded_jobs": len([j for j in jobs if j.get("status") == "succeeded"]),
        },
        "averages": {
            "line_ratio": avg_ratio(line_ratios) if unit in {"line", "statement"} else None,
            "coverage_unit": unit,
            "use_cases": avg_ratio([e["metrics"].get("use_cases") for e in finished]),
            "defect_rate": avg_ratio(defect_rates),
            "total_tokens": total_tokens,
            "mutation_by_tool": {tool: avg_ratio(row["effective_rate"] for row in rows)
                                 for tool, rows in mutation_by_tool.items()},
            "mutation_samples": {tool: _mutation_sample(rows) for tool, rows in mutation_by_tool.items()},
        },
        "frameworks": frameworks,
        "languages": languages,
        "recent_experiments": exps[:12],
        "failures": [
            {"name": e["name"], "variant": e["variant"], "status": e["status"],
             "status_label": e["status_label"], "failure_stage": e["failure_stage"],
             "failure_reason": e["failure_reason"], "recoverable": e.get("recoverable"),
             "created_at": e["created_at"]}
            for e in (failed + [x for x in exps if x["status"] == "finished" and x["failure_stage"]])[:20]
        ],
        "active_jobs": [j for j in jobs if j.get("status") in {"queued", "running", "cancelling"}][:20],
        "recent_jobs": jobs[:10],
        "toolchain": {
            "available": tools["available"], "versions": tools["versions"],
            "capability_matrix": langs.capability_matrix(),
        },
        "has_summary": listing["has_summary"],
        "has_index": listing["has_index"],
    })


_PARAMETER_COLUMNS = round_review.PARAMETER_COLUMNS


def _temperature_evidence(exp_dir, attempt_name):
    from .offline_replies import _file
    return round_review.parameter_evidence(
        exp_dir, attempt_name, reader=lambda path: _safe_read_json(_file(exp_dir, path)))


def _compare_items(runs_dir: Path, names: list[str], index: dict[str, dict[str, Any]] | None = None,
                   *, cards_out: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    rows = []
    cards = {}
    if index is None:
        listing = list_experiments(str(runs_dir), only_names=set(names), cards_out=cards)
        index = {item["name"]: item for item in listing["experiments"]}
        if cards_out is not None:
            cards_out.update(cards)
    for name in names:
        exp_dir = _resolve_experiment_dir(str(runs_dir), name)
        rj = _safe_read_json(exp_dir / "run.json")
        item = index.get(name)
        if isinstance(item, dict):
            # 复用 list_experiments 已按当前 metrics 解析的结果，避免同一 API 请求重复解析大报告。
            metrics_map = item.get("metrics") or {}
            summary_read = item.get("execution_summary_read") or {}
            sc = {
                "use_cases": metrics_map.get("use_cases"),
                "passed": metrics_map.get("passed"),
                "test_counts": item.get("test_counts"),
                "test_count_audit": item.get("test_count_audit"),
                "assertions": metrics_map.get("assertions"),
                "coverage_unit": metrics_map.get("coverage_unit", "unknown"),
                "coverage_scope": metrics_map.get("coverage_scope"),
                "line_covered": metrics_map.get("line_covered"),
                "line_total": metrics_map.get("line_total"),
                "line_ratio": metrics_map.get("line_ratio"),
                "branch_covered": metrics_map.get("branch_covered"),
                "branch_total": metrics_map.get("branch_total"),
                "branch_ratio": metrics_map.get("branch_ratio"),
                "coverage_gaps": metrics_map.get("coverage_gaps"),
                "mutation_tools": {t.get("tool"): t for t in (item.get("mutation_tools") or [])},
                "mutation_gaps": metrics_map.get("mutation_gaps"),
                "defect_rate": metrics_map.get("defect_rate"),
                "provenance_ratio": metrics_map.get("provenance_ratio"),
                "valid": metrics_map.get("valid"),
                "metric_states": item.get("metric_states") or {},
                "metric_details": item.get("metric_details") or {},
                "scorecard_source": item.get("scorecard_source") or "",
                "cache_provenance": item.get("cache_provenance") or "",
                "evidence_status": item.get("evidence_status") or "",
                "partial_reasons": item.get("partial_reasons") or [],
                "execution_summary_read": summary_read,
                "wall_seconds": metrics_map.get("wall_seconds"),
            }
            test_counts = item.get("test_counts")
            test_audit = item.get("test_count_audit")
            attempt_name = item.get("attempt") or ""
            test_version = item.get("test_version")
            scope = item.get("test_scope") or metrics_map.get("test_scope")
            changed_files = item.get("executed_modified_file_count")
            status = item.get("status") or "created"
        else:
            att = _latest_attempt_dir(exp_dir)
            sc_read = _read_json_record(att / "scorecard.json") if att else {
                "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
            es_read = _read_json_record(att / "execution_summary.json") if att else {
                "status": "missing", "reason": "实验尚未执行", "valid": False, "data": None}
            sc = sc_read["data"] if sc_read.get("status") == "valid" else {}
            es = es_read["data"] if es_read.get("status") == "valid" else {}
            summary_read = _read_json_meta(es_read)
            run_status = str(rj.get("status") or "")
            sc, test_counts, test_audit = _experiment_metrics(
                exp_dir, att, sc, es, es_read, run_status)
            att_obj = att
            attempt_name = att_obj.name if att_obj else ""
            test_version = es.get("test_version")
            scope = es.get("test_scope")
            changed_files = runner.executed_modified_count(es)
            status = rj.get("status") or ("finished" if sc else "created")
            sc = {
                **sc,
                "mutation_tools": {tool.get("tool"): tool for tool in _mutation_summary(sc)},
                "defect_rate": (sc.get("defect") or {}).get("rate") if isinstance(sc.get("defect"), dict) else None,
                "provenance_ratio": (sc.get("provenance") or {}).get("ratio") if isinstance(sc.get("provenance"), dict) else None,
                "execution_summary_read": summary_read,
                "wall_seconds": es.get("wall_seconds") if isinstance(es, dict) else None,
            }
        bound = _temperature_evidence(exp_dir, attempt_name)
        executed_model = bound.pop("execution_model", None)
        api_ev = bound.pop("_api_evidence", None)
        # 静态测试块要核对执行稿的来源计数。列表省略了这些字段，复用本次同轮解析的完整评分卡。
        # result_columns 仅公开核实后的统计值。不能拿运行用例数代替静态测试块。
        basis = cards.get(name, sc)
        split = result_columns({"scorecard": basis, "metric_states": sc.get("metric_states"), "test_count_audit": test_audit,
                                "executed_modified_file_count": changed_files,
                                "coverage_contribution": _bound_contribution(
                                    exp_dir, exp_dir / "attempts" / attempt_name if attempt_name else None)})
        rows.append(cross_platform.enrich_comparison_row({
            **split,
            **bound,
            "name": name,
            "organization": {k: v for k, v in ((item or {}).get("organization") or {}).items()
                             if k in {"number", "group", "title", "source_number"}},
            "automatic_title": (item or {}).get("automatic_title", ""),
            "saved_review_required": bool((item or {}).get("saved_review_required")),
            "variant": rj.get("variant") or name,
            "role": cs.classify_baseline_role(rj),
            "status": status,
            "model": executed_model or rj.get("model") or "",
            "model_mode": rj.get("model_mode") or cs.infer_model_mode(rj),
            "framework": rj.get("framework") or "",
            "design_id": rj.get("design_id") or "",
            "revision_round": int(rj.get("revision_round") or 0),
            "sample_index": rj.get("sample_index"),
            "attempt": attempt_name,
            "test_version": test_version,
            "test_scope": execution_scope(scope),
            "evaluation_sha256": (comparability.digest_field(item, "evaluation_sha256") if isinstance(item, dict)
                                  else round_review.evaluation_identity(es)),
            "defect_sample_sha256": (comparability.digest_field(item, "defect_sample_sha256") if isinstance(item, dict)
                                     else runner.defect_sample_id(sc.get("defect"))),
            "use_cases": sc.get("use_cases"),
            "passed": sc.get("passed"),
            "test_counts": test_counts,
            "test_count_audit": test_audit,
            "assertions": sc.get("assertions"),
            "coverage_unit": sc.get("coverage_unit", "unknown"),
            "line_covered": sc.get("line_covered"),
            "line_total": sc.get("line_total"),
            "line_ratio": sc.get("line_ratio"),
            "branch_covered": sc.get("branch_covered"),
            "branch_total": sc.get("branch_total"),
            "branch_ratio": sc.get("branch_ratio"),
            "coverage_gaps": sc.get("coverage_gaps"),
            "mutation_tools": sc.get("mutation_tools") or {},
            "mutation_gaps": sc.get("mutation_gaps"),
            "defect_rate": sc.get("defect_rate"),
            "defect_counts": (item.get("defect_counts") or {}) if isinstance(item, dict) else _defect_counts(sc),
            "provenance_ratio": sc.get("provenance_ratio"),
            "valid": sc.get("valid"),
            "metric_states": sc.get("metric_states") or {},
            "metric_details": sc.get("metric_details") or {},
            "execution_summary_read": summary_read,
            "execution_summary_status": (summary_read or {}).get("status") or "",
            "execution_summary_reason": (summary_read or {}).get("reason") or "",
            "scorecard_source": sc.get("scorecard_source") or "",
            "cache_provenance": sc.get("cache_provenance") or "",
            "evidence_status": sc.get("evidence_status") or "",
            "partial_reasons": sc.get("partial_reasons") or [],
            "token_total": runner.experiment_token_total(rj),
            "wall_seconds": sc.get("wall_seconds"),
            "has_comparison": bool(item.get("has_comparison")) if isinstance(item, dict) else bool(
                _safe_read_json(_latest_attempt_dir(exp_dir) / "comparison.json")),
            "failure_reason": rj.get("failure_reason") or "",
            "listing": {k: v for k, v in (item or {}).items() if k != "organization"},
        }, rj, api_evidence=api_ev, exp_dir=exp_dir))
    cross_platform.group_session_costs(rows)
    return rows


def _line_coverage_percent(row):
    """One equally weighted sample per measured experiment, before display rounding."""
    state = (row.get("metric_states") or {}).get("line_coverage")
    covered, total = row.get("line_covered"), row.get("line_total")
    if state not in ("measured", "zero") or type(covered) is not int or type(total) is not int:
        return None
    if total <= 0 or not 0 <= covered <= total or (state == "zero" and covered != 0):
        return None
    return (100 * covered) / total


def _aggregate_coverage_unit(rows):
    units = {row.get("coverage_unit") or "unknown" for row in rows if _line_coverage_percent(row) is not None}
    return "mixed" if len(units) > 1 else next(iter(units), "unknown")


def _comparison_notes(items, *, same_group):
    """Keep descriptive summaries, but distinguish them from controlled comparisons."""
    if len(items) < 2:
        return []
    rows = []
    for item in items:
        measured = _line_coverage_percent(item)
        metric = "statement_ratio" if item.get("coverage_unit") == "statement" else "line_ratio"
        rows.append({**item, "temperature": item.get("configured_temperature"),
                     "values": {metric: measured, "defect_rate": item.get("defect_rate")}})
    notes = []
    if len({r["test_scope"] for r in rows if r.get("test_scope") in ("all", "generated_only")}) > 1:
        notes.append("测试执行范围不同，注意区分仅生成文件和项目命令")
    notes.append(comparability.group_conditions(rows) if same_group else comparability.evaluation_limit(rows))
    observed = [r for r in rows if _line_coverage_percent(r) is not None]
    if len(observed) > 1:
        if len({r.get("line_total") for r in observed}) > 1:
            notes.append("覆盖分母不同，均值按每份记录等权计算")
        if len({str(r.get("coverage_unit")) for r in observed}) > 1:
            notes.append("行与语句口径不同，不合并覆盖率")
        else:
            key = "statement_ratio" if observed[0].get("coverage_unit") == "statement" else "line_ratio"
            if len({r.get("line_total") for r in observed}) == 1:
                notes.append(comparability.metric_limit(observed, key))
    measured_defect = [r for r in rows if r.get("defect_rate") is not None]
    if len(measured_defect) > 1:
        notes.append(comparability.metric_limit(measured_defect, "defect_rate"))
    return list(dict.fromkeys(note for note in notes if note))


def compare_experiments_data(runs_dir_str: str | None, names: list[str]) -> dict[str, Any]:
    runs_dir = resolve_runs_dir(runs_dir_str)
    clean_names = []
    for name in names or []:
        name = str(name or "").strip()
        if name and name not in clean_names:
            clean_names.append(name)
    if not clean_names:
        raise ValueError("请选择至少一个实验进行对比。")
    cards: dict[str, Any] = {}
    rows = _compare_items(runs_dir, clean_names, cards_out=cards)
    # 按配置组/设计分组的多采样统计
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(row.get("variant") or row.get("design_id") or row["name"])
        groups.setdefault(key, []).append(row)

    def stats(values):
        vals = [float(v) for v in values if runner.metric_number(v) and v < 2**53]
        if not vals:
            return {"n": 0, "mean": None, "median": None, "min": None, "max": None}
        ordered = sorted(vals)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
        return {"n": len(vals), "mean": round(sum(vals) / len(vals), 4), "median": round(median, 4),
                "min": round(ordered[0], 4), "max": round(ordered[-1], 4)}

    group_stats = []
    for key, items in groups.items():
        tool_names = sorted({t for i in items for t in (i.get("mutation_tools") or {})})
        unit = _aggregate_coverage_unit(items)
        group_stats.append({
            "group": key, "count": len(items), "experiments": [i["name"] for i in items],
            "comparison_notes": _comparison_notes(items, same_group=True),
            "use_cases": stats([i.get("use_cases") for i in items]),
            "generated_test_total": stats(i.get("generated_test_total") for i in items),
            "generated_test_passed": stats(i.get("generated_test_passed") for i in items),
            "coverage_unit": unit,
            "line_ratio": {**stats(_line_coverage_percent(i) for i in items if unit in {"line", "statement"}), "unit": "%"},
            "defect_rate": stats([i.get("defect_rate") for i in items]),
            "assertions": stats([i.get("assertions") for i in items]),
            "token_total": stats([i.get("token_total") for i in items]),
            "mutation": {tool: {**stats([(i["mutation_tools"].get(tool) or {}).get("effective_rate")
                                         for i in items]),
                                **_mutation_sample([i["mutation_tools"].get(tool) or {} for i in items])}
                         for tool in tool_names},
        })
    pairwise = None
    if len(clean_names) == 2:
        try:
            att1 = _latest_attempt_dir(_resolve_experiment_dir(str(runs_dir), clean_names[0]))
            att2 = _latest_attempt_dir(_resolve_experiment_dir(str(runs_dir), clean_names[1]))
            if any((row.get("attempt") or "") != (att.name if att else "")
                   for row, att in zip(rows, (att1, att2))):
                raise ValueError("生成逐轮核对期间出现了新的执行记录，请重新对比。")
            if att1 and att2 and (att1 / "execution_summary.json").is_file() and (att2 / "execution_summary.json").is_file():
                before_card = cards.get(clean_names[0])
                after_card = cards.get(clean_names[1])
                if isinstance(before_card, dict) and isinstance(after_card, dict):
                    before_card = {**before_card, "reconstructed": False}
                    after_card = {**after_card, "reconstructed": False}
                else:
                    before_card = after_card = None
                cmp = runner.compare_experiments(att1, att2, before_card=before_card, after_card=after_card)
                review = round_review.compare_attempts(att1, att2, parameters=_temperature_evidence)
                review_text = round_review.digest_text(review)
                pairwise = {
                    "base": clean_names[0], "target": clean_names[1],
                    "round_review": review,
                    "console": runner.comparison_console(cmp) + ("\n" + review_text if review_text else ""),
                    "markdown": runner.comparison_markdown(cmp) + (
                        "\n\n## 逐例核对\n\n" + review_text if review_text else ""),
                }
        except Exception as exc:  # noqa: BLE001
            pairwise = {"error": f"逐轮对比未生成：{san.redact_text(str(exc))[:200]}"}
    cross_audit = cross_platform.audit_cross_platform(rows)
    shown = _sanitize_for_api({
        "runs_dir": str(runs_dir), "experiments": rows, "groups": group_stats,
        "pairwise": pairwise, "count": len(rows), "cross_platform_audit": cross_audit,
        "comparison_notes": _comparison_notes(rows, same_group=False),
    })
    # Name-only exports can otherwise silently point to a newer rerun. Cover
    # the ordered response, including actual attempt names and metric states.
    shown["comparison_sha256"] = hashlib.sha256(json.dumps(
        shown, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
    return shown


def import_cloud_experiment(runs_dir_str: str | None, raw_bytes: bytes, *,
                            points_row: dict[str, Any] | None = None,
                            label: str = "") -> dict[str, Any]:
    """Import a cloud 3-practice record.json or UTT-Project-Result.json into runs_dir."""
    runs_dir = resolve_runs_dir(runs_dir_str)
    runs_dir.mkdir(parents=True, exist_ok=True)
    organization.register(runs_dir)
    result = cloud_import.import_cloud_record(raw_bytes, runs_dir, points_row=points_row, label=label)
    organization.register(runs_dir)
    return _sanitize_for_api(result)


def _comparison_labels(row, markdown=False):
    labels = row.get("organization") or {}
    def number(key):
        return f"{labels[key]:03d}" if labels.get(key) else ""

    def text(value):
        # Protect user-entered labels in spreadsheets and Markdown tables.
        value = str(value or "").replace("\r", " ").replace("\n", " ")
        if markdown:
            return re.sub(r"([\\\[\]<>*_!\x60])", r"\\\1", value)
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) else value
    return [number("number"), text(labels.get("title") or row.get("automatic_title")),
            text(labels.get("group")), number("source_number")]


def export_comparison(runs_dir_str: str | None, names: list[str], fmt: str = "csv", *,
                      checked_data=None) -> tuple[str, str, str]:
    data = checked_data if checked_data is not None else compare_experiments_data(runs_dir_str, names)
    data = comparison_export.shareable(data)
    fmt = (fmt or "csv").lower()
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if fmt == "json":
        return "application/json; charset=utf-8", f"experiment_comparison_{timestamp}.json", \
            json.dumps(data, ensure_ascii=False, indent=2)
    def _state_text(row, key, fallback="未测得"):
        states = row.get("metric_states") or {}
        state = states.get(key)
        labels = runner.METRIC_STATE_LABELS
        if state and state not in {"measured", "zero"} and labels.get(state):
            return f"{fallback}（{labels[state]}）"
        return fallback

    if fmt in {"md", "markdown"}:
        lines = ["# 实验对比报告", "", f"- 实验数量：{data['count']}",
                 f"- 对比版本：{data.get('comparison_sha256') or '未记录'}", ""]
        lines += comparison_export.overview(data["experiments"], runner.mutation_effective_text)
        lines += ["<details>", "<summary>查看每次执行的完整指标、来源和参数</summary>", ""]
        headers = ["实验", "配置组", "角色", "状态", "执行稿", "模型", "用例数", "通过", "失败", "错误", "跳过",
                   "通过率(%)", "断言数", "覆盖率（分子/分母）", "分支覆盖率", "变异工具/有效率", "缺陷检出率",
                   "Token 总量", "耗时(s)", "指标状态", "指标来源", "指标原因", "缓存来源", *_PARAMETER_COLUMNS.values()]
        headers.extend(["生成用例数", "生成通过", "生成失败", "生成错误", "生成跳过", "项目新增覆盖行", "项目新增覆盖语句", "项目新增覆盖分支",
                        "相对原稿改动文件数", "静态断言", "静态测试块", "每块断言", "覆盖范围", "项目行分母",
                        "项目语句分母", "项目分支分母", "实验编号", "实验名称", "实验分组", "来源编号"])
        headers.extend(["执行轮次", "对比位置", "比较方向", "执行范围"])
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
        for row in data["experiments"]:
            mut = "；".join(f"{tool} {runner.mutation_effective_text(info)}" for tool, info in
                           (row.get("mutation_tools") or {}).items()) or row.get("mutation_note") or "未测得"
            cells = [
                row["name"], row.get("variant") or "", (row.get("role") or {}).get("label", ""),
                row.get("status") or "", row.get("test_version") or "未记录", row.get("model") or "",
                str(row.get("use_cases") if row.get("use_cases") is not None else _state_text(row, "tests", "未测得")),
                str(row.get("passed") if row.get("passed") is not None else _state_text(row, "tests", "未测得")),
                str((row.get("test_counts") or {}).get("failed") if row.get("test_counts") else _state_text(row, "tests", "未测得")),
                str((row.get("test_counts") or {}).get("errors") if row.get("test_counts") else _state_text(row, "tests", "未测得")),
                str((row.get("test_counts") or {}).get("skipped") if row.get("test_counts") else _state_text(row, "tests", "未测得")),
                str((row.get("test_counts") or {}).get("pass_rate")
                    if (row.get("test_counts") or {}).get("pass_rate") is not None else _state_text(row, "tests", "未测得")),
                str(row.get("assertions") if row.get("assertions") is not None else "未执行"),
                ({"statement": "语句 ", "line": "行 ", "mixed": "混合口径 "}.get(row.get("coverage_unit"), "口径未知 ")
                 + f"{row.get('line_covered')}/{row.get('line_total')}")
                if row.get("line_total") else _state_text(row, "line_coverage", "未测得"),
                f"{row.get('branch_covered')}/{row.get('branch_total')}"
                if row.get("branch_total") else _state_text(row, "branch_coverage", "未测得"),
                mut,
                str(row.get("defect_rate")) if row.get("defect_rate") is not None else "未测得",
                str(row.get("token_total")) if row.get("token_total") is not None else "未记录",
                str(row.get("wall_seconds")) if row.get("wall_seconds") is not None else "未记录",
                "; ".join(f"{k}={v}" for k, v in (row.get("metric_states") or {}).items()),
                "; ".join(f"{k}={v.get('source')}" for k, v in (row.get("metric_details") or {}).items()
                          if isinstance(v, dict) and v.get("source")),
                "; ".join(f"{k}: {v.get('reason')}" for k, v in (row.get("metric_details") or {}).items()
                          if isinstance(v, dict) and v.get("reason")),
                (f"source={row.get('scorecard_source') or ''}; "
                 f"provenance={row.get('cache_provenance') or ''}; "
                 f"summary={(row.get('execution_summary_read') or {}).get('status') or ''}"
                 + (f"; summary_reason={(row.get('execution_summary_read') or {}).get('reason')}"
                    if (row.get("execution_summary_read") or {}).get("reason") else "")),
            ]
            cells.extend(row.get(key) if row.get(key) is not None else "未核实"
                         for key in _PARAMETER_COLUMNS)
            cells.extend(row.get(k) if row.get(k) is not None else "未核实" for k in result_columns({}))
            cells.extend(_comparison_labels(row, markdown=True))
            cells.extend([row.get("attempt") or "未执行", row["comparison_position"],
                          {"base": "基准", "target": "对照"}.get(row["comparison_role"], "—"),
                          execution_scope_label(row.get("test_scope"))])
            lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |")
        lines += ["", "</details>", "", "配置和请求差异不能证明参数生效。仅列出与执行唯一匹配的调用，服务端确认值相同时不能据此认定该参数发生变化。"]
        if data.get("cross_platform_audit"):
            lines.extend(cross_platform.format_cross_platform_markdown(
                data["cross_platform_audit"], data["experiments"]))
        if data.get("groups"):
            lines += ["", "## 多采样/分组统计", "",
                      "按所选实验展示描述性统计。实验数与独立样本数可能不同。各指标只统计有记录的实验。", ""]
            lines += ["- " + note for note in data.get("comparison_notes") or []]
            for group in data["groups"]:
                lines.append(f"### {group['group']}（实验数 {group['count']}）")
                lines += ["- " + note for note in group.get("comparison_notes") or []]
                for metric in ("use_cases", "generated_test_total", "generated_test_passed",
                               "line_ratio", "defect_rate", "assertions", "token_total"):
                    s = group[metric]
                    if not s["n"]:
                        lines.append(f"- {metric}: 未测得 (n=0)")
                        continue
                    unit = s.get("unit", "")
                    if metric == "line_ratio" and group.get("coverage_unit") == "statement":
                        metric = "statement_ratio"
                    summary = " ".join(f"{key}={s[key]}{unit}" for key in ("mean", "median", "min", "max"))
                    lines.append(f"- {metric}: {summary} (n={s['n']})")
                for tool, s in (group.get("mutation") or {}).items():
                    lines.append(f"- 变异 {tool}: mean={s['mean']} median={s['median']} (n={s['n']})")
                lines.append("")
        if data.get("pairwise") and data["pairwise"].get("markdown"):
            lines += ["", "## 两两逐轮对比", "", data["pairwise"]["markdown"]]
        return "text/markdown; charset=utf-8", f"experiment_comparison_{timestamp}.md", "\n".join(lines) + "\n"
    # CSV（默认）
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["experiment", "variant", "role", "status", "test_version", "model", "model_mode", "framework",
                     "use_cases", "passed", "test_total", "test_failed", "test_errors", "test_skipped",
                     "test_pass_rate", "assertions", "coverage_unit", "line_covered", "line_total", "line_ratio",
                     "branch_covered", "branch_total", "branch_ratio", "coverage_gaps",
                     "mutation_tools", "mutation_gaps", "defect_rate", "provenance_ratio", "valid",
                     "token_total", "wall_seconds", "failure_reason", "metric_states",
                     "test_state", "line_state", "mutation_state", "metric_details",
                     "scorecard_source", "cache_provenance", "summary_status", "summary_reason",
                     *_PARAMETER_COLUMNS,
                     "platform_kind", "platform_label", "protocol_summary", "hardware_summary",
                     "simulated_evidence", "cost_unit", "cost_display", "mutation_counts",
                     *result_columns({}), "experiment_number", "experiment_title", "experiment_group", "source_number",
                     *comparison_export.EXTRA_COLUMNS])
    for row in data["experiments"]:
        mut = ";".join(f"{tool}:{info['effective_rate'] if info.get('effective_rate') is not None else ''}" for tool, info in
                       (row.get("mutation_tools") or {}).items())
        cells = [
            row["name"], row.get("variant") or "", (row.get("role") or {}).get("label", ""),
            row.get("status") or "", row.get("test_version") or "", row.get("model") or "", row.get("model_mode") or "",
            row.get("framework") or "", row.get("use_cases"), row.get("passed"),
            (row.get("test_counts") or {}).get("total"),
            (row.get("test_counts") or {}).get("failed"),
            (row.get("test_counts") or {}).get("errors"),
            (row.get("test_counts") or {}).get("skipped"),
            (row.get("test_counts") or {}).get("pass_rate"),
            row.get("assertions"),
            row.get("coverage_unit"), row.get("line_covered"), row.get("line_total"), row.get("line_ratio"),
            row.get("branch_covered"), row.get("branch_total"), row.get("branch_ratio"),
            row.get("coverage_gaps"), mut, row.get("mutation_gaps"), row.get("defect_rate"),
            row.get("provenance_ratio"), row.get("valid"), row.get("token_total"),
            row.get("wall_seconds"), row.get("failure_reason") or "",
            json.dumps(row.get("metric_states") or {}, ensure_ascii=False),
            (row.get("metric_states") or {}).get("tests") or "",
            (row.get("metric_states") or {}).get("line_coverage") or "",
            (row.get("metric_states") or {}).get("mutation") or "",
            json.dumps(row.get("metric_details") or {}, ensure_ascii=False),
            row.get("scorecard_source") or "",
            row.get("cache_provenance") or "",
            (row.get("execution_summary_read") or {}).get("status") or "",
            (row.get("execution_summary_read") or {}).get("reason") or "",
            *(row.get(key) for key in _PARAMETER_COLUMNS),
            row.get("platform_kind") or "",
            row.get("platform_label") or "",
            row.get("protocol_summary") or "",
            row.get("hardware_summary") or "",
            "" if row.get("simulated_evidence") is None else ("true" if row.get("simulated_evidence") else "false"),
            (row.get("cost_summary") or {}).get("unit") or "",
            (row.get("cost_summary") or {}).get("display") or "",
            json.dumps({tool: {key: info.get(key) for key in (
                "killed", "survived", "effective_denominator", "total", "timeout", "undetermined", "no_coverage")}
                        for tool, info in (row.get("mutation_tools") or {}).items()}, ensure_ascii=False),
            *(row.get(k) for k in result_columns({})),
            *_comparison_labels(row),
            *comparison_export.additional_cells(data, row),
        ]
        writer.writerow(comparison_export.spreadsheet_cell(value) for value in cells)
    return "text/csv; charset=utf-8-sig", f"experiment_comparison_{timestamp}.csv", buffer.getvalue()


def _context_capacity_fields(prompt: str, state: Mapping[str, Any], budget: Mapping[str, Any],
                             *, target: str = "") -> dict[str, Any]:
    """为单条请求附加精确/估算输入 token 与模型上下文预算（不联网；本地已有 tokenizer 时精确计数）。"""
    from . import context_capacity as _cc
    from utt import gpu_session as gs
    est = gs.estimate_prompt_tokens_from_chars(len(prompt))
    exact_tokens = None
    count_method = "estimate_chars_ratio"
    exact_detail: dict[str, Any] = {}
    try:
        exact = _cc.count_input_tokens_exact(prompt, state, budget)
    except Exception as exc:  # noqa: BLE001
        exact = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    if isinstance(exact, Mapping):
        if exact.get("available"):
            exact_tokens = int(exact["exact_input_tokens"])
            count_method = str(exact.get("count_method") or "exact_local_tokenizer")
            exact_detail = {k: exact.get(k) for k in ("tokenizer_source", "template_mode") if exact.get(k) is not None}
        elif exact.get("error"):
            count_method = "estimate_chars_ratio(local_tokenizer_failed)"
            exact_detail = {"tokenizer_error": str(exact.get("error"))[:160],
                            "tokenizer_source": exact.get("tokenizer_source")}
    out = dict(est)
    out["prompt_sha256"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    out["estimated_output_tokens"] = int(state.get("aup_max_new_tokens") or state.get("max_tokens") or 4096)
    out["method"] = "full_prompt(build_prompt)/3.5+template_overhead"
    out["prompt_char_limit"] = _prompt_limit(state)
    out["prompt_truncated_by_max_chars"] = len(prompt) > out["prompt_char_limit"]
    out["context_budget"] = dict(budget) if isinstance(budget, Mapping) else budget
    out["exact_input_tokens"] = exact_tokens
    out["input_token_count_method"] = count_method
    out["exact_count_detail"] = exact_detail
    # v3.5.5 INDEP-03：脚本感知保守估算（非 ASCII/中文按 >=1 token/字符），避免扁平 chars/3.5 低估 CJK 长提示词
    try:
        cons = gs.estimate_prompt_tokens_conservative(prompt)
    except Exception:  # noqa: BLE001
        cons = {"conservative_input_tokens": None, "method": "unavailable"}
    out["conservative_input_tokens"] = cons.get("conservative_input_tokens")
    out["conservative_estimate_method"] = cons.get("method") or ""
    out["non_ascii_chars"] = cons.get("non_ascii_chars")
    if target:
        out["target"] = target
    return out


def _measure_aup_prompts(state, *, previews=None):
    """Measure the actual per-target prompts. Only the explicit preview may return their text."""
    from . import context_capacity as cc
    budget = cc.resolve_context_budget(state)
    # The planner measures each complete prompt before applying its own limit.
    # Keep the submitted character cap in state for the report and actual execution.
    measure = {**state, "max_prompt_chars": sys.maxsize}
    targets = list(dict.fromkeys(str(x).strip() for x in state["focus_files"] if str(x).strip()))
    if not targets:
        return {"requests": {}, "estimated_input_tokens": None, "prompt_chars": None,
                "method": "no_focus_files", "context_budget": budget}
    test_dirs = rexp._aup_test_dirs(state)
    primary_test_dir = test_dirs[0] if len(test_dirs) == 1 else test_dirs
    inventory = runner.inspect_project(state["project_dir"], exclude=state["scan_exclude"])
    records = inventory.get("files", {})
    target_set = set(targets)
    out: dict[str, Any] = {}
    batch_mode = utt_aup_settings.normalize_batch_mode(state.get("aup_batch_mode"))
    if batch_mode == "merged":
        # 与 run_experiment merged 单批（build_batch，focus_files 非空）相同的完整提示词组装
        dependency_paths = runner.select_context(records, targets, state["context_depth"])
        selected_context = list(dict.fromkeys(
            path for path in (dependency_paths if state.get("context_files") is None else state["context_files"])
            if path not in target_set))
        relations = []
        for target in targets:
            if target not in records:
                continue
            for clue in records.get(target, {}).get("relations", [])[:24]:
                relations.append(f"{target}:{clue['line']} {clue.get('owner', '')} {clue['kind']} "
                                 f"{clue['expr']} → {clue['candidate_files']}")
        prompt = runner.build_prompt(
            state["project_dir"], targets, state.get("requirements") or "", state["framework"], state["test_dir"],
            state.get("guidance") or "", measure["max_prompt_chars"], context_files=selected_context,
            relations="\n".join(relations), requirements_mode=state.get("requirements_mode") or "spec",
            target_unit=state.get("target_unit"), context_budget_tokens=state.get("context_budget_tokens"))
        if previews is not None:
            previews["batch-01"] = (prompt, selected_context)
        out["batch-01"] = _context_capacity_fields(prompt, state, budget, target=",".join(targets))
    else:
        request_plan = utt_aup_settings.plan_batch_requests(
            targets, "independent", test_dir=primary_test_dir, framework=state.get("framework") or "")
        allowed_paths = {str(r["target"]): str(r["allowed_output_path"]) for r in request_plan["requests"]}
        for entry in request_plan["requests"]:
            rid = str(entry["request_id"])
            target = str(entry["target"])
            allowed_path = str(entry["allowed_output_path"])
            if target not in records:
                out[rid] = {"target": target, "isolation_error": "目标未包含在项目清单，无法核对提示词。"}
                continue
            dependency_paths = runner.select_context(records, [target], state["context_depth"])
            selected_context = list(dict.fromkeys(
                path for path in (dependency_paths if state.get("context_files") is None else state["context_files"])
                if path not in target_set and path != target))
            prompt, *_, error = rexp.inspect_aup_target_prompt(
                measure, state["project_dir"], records, targets, target, allowed_paths, selected_context)
            if previews is not None:
                previews[rid] = (prompt, selected_context)
            out[rid] = _context_capacity_fields(prompt, state, budget, target=target)
            out[rid]["allowed_output_path"] = allowed_path
            if error:
                out[rid]["isolation_error"] = san.redact_text(error)[:240]
    total_chars = sum(int(v.get("prompt_chars") or 0) for v in out.values())
    total_tokens = sum(int(v.get("estimated_input_tokens") or 0) for v in out.values())
    return {"requests": out, "prompt_chars": total_chars, "estimated_input_tokens": total_tokens,
            "method": "full_prompt(build_prompt)/3.5+template_overhead",
            "batch_mode": batch_mode, "context_budget": budget}


def estimate_aup_prompt_stats(payload: dict[str, Any], runs_dir: str | None = None) -> dict[str, Any]:
    """v3.5.4/3.5.5：按真实 build_prompt 组装完整 Prompt 后估算输入 token（只读，不创建实验/不联网/不下载）。

    与 run_experiment._run_aup_independent_batches（independent）及 merged 单批组装使用相同的目标作用域、
    上下文选择、允许输出路径与模板拼接；v3.5.5 额外附带：
    - context_budget：与 aup_service._runtime_adaptation / cloud_worker 同源的实际上下文/输出预算；
    - exact_input_tokens（仅当本地已有可用 tokenizer 时；count_method 标明精确或估算）；
    - estimated_output_tokens / prompt_truncated_by_max_chars。
    返回 {requests: {local_request_id: {...}}}，与 v3.5.4 兼容。
    """
    from . import context_capacity as cc
    try:
        baseline_dir = None
        if str(payload.get("baseline_run") or "").strip():
            baseline_dir = _baseline_dir_from_ref(str(payload["baseline_run"]), runs_dir or payload.get("runs_dir"))
        state, _ = _prepare_state(payload, baseline_dir=baseline_dir, enforce_audit=False)
        return _measure_aup_prompts(state)
    except Exception as exc:  # noqa: BLE001
        try:
            fallback_budget = cc.resolve_context_budget(payload)
        except Exception:  # noqa: BLE001
            fallback_budget = {"available": False, "error": "resolve_context_budget_failed"}
        return {"requests": {}, "estimated_input_tokens": None, "prompt_chars": None,
                "method": "estimate_failed", "error": san.redact_text(str(exc))[:200],
                "context_budget": fallback_budget}


def evaluate_aup_context_capacity(stats: Mapping[str, Any], *,
                                  payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """对 estimate_aup_prompt_stats 的结果逐请求做上下文容量核对（纯函数；不读盘/不联网）。"""
    from utt import gpu_session as gs
    data = stats if isinstance(stats, Mapping) else {}
    budget = data.get("context_budget")
    if budget is None and isinstance(payload, Mapping):
        try:
            from . import context_capacity as cc
            budget = cc.resolve_context_budget(payload)
        except Exception as exc:  # noqa: BLE001
            budget = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    reqs = data.get("requests") if isinstance(data.get("requests"), Mapping) else {}
    if not reqs:
        err = str(data.get("error") or "无法构建完整提示词，不能核对上下文容量")
        return {"ok": False, "status": "blocked", "code": "context_estimate_unavailable",
                "errors": [f"上下文容量核对失败：{err}"], "warnings": [], "requests": {},
                "context_budget": budget if isinstance(budget, Mapping) else {"available": False}}
    out: dict[str, Any] = {}
    errors: list[str] = []
    warnings: list[str] = []
    worst = "ok"
    for rid, est in reqs.items():
        e = est if isinstance(est, Mapping) else {}
        max_new = e.get("estimated_output_tokens")
        if max_new is None and isinstance(payload, Mapping):
            max_new = (payload.get("aup_max_new_tokens") or payload.get("max_tokens"))
        cap = gs.evaluate_context_capacity(
            estimated_input_tokens=e.get("estimated_input_tokens"),
            max_new_tokens=max_new, budget_raw=budget,
            prompt_chars=e.get("prompt_chars"),
            exact_input_tokens=e.get("exact_input_tokens"),
            count_method=e.get("input_token_count_method"),
            conservative_input_tokens=e.get("conservative_input_tokens"),
            prompt_truncated_by_max_chars=bool(e.get("prompt_truncated_by_max_chars")))
        gs.apply_prompt_char_limit(cap, e.get("prompt_chars"), e.get("prompt_char_limit"))
        if e.get("isolation_error"):
            cap.update(status="blocked", blocking=True, code="prompt_isolation",
                       message=e["isolation_error"], suggestions=["请拆分为单文件任务后重新规划。"])
        cap["request_id"] = rid
        cap["prompt_sha256"] = e.get("prompt_sha256")
        cap["allowed_output_path"] = e.get("allowed_output_path") or ""
        if e.get("target"):
            cap["target_file"] = e.get("target")
        out[rid] = cap
        if cap.get("blocking"):
            errors.append(f"{cap.get('code')}: {cap.get('message')}")
            worst = "blocked"
        elif cap.get("status") == "risk":
            warnings.append(str(cap.get("message") or "估算接近上下文上限（非精确）"))
            if worst == "ok":
                worst = "risk"
    return {"ok": not errors, "status": worst, "errors": errors, "warnings": warnings,
            "requests": out, "context_budget": budget if isinstance(budget, Mapping) else {"available": False}}


def check_aup_context_capacity(payload: Mapping[str, Any], runs_dir: str | None = None) -> dict[str, Any]:
    """规划/预检/派发前上下文容量核对：真实 build_prompt 估算（或本地精确计数）+ 实际模型上下文预算。"""
    stats = estimate_aup_prompt_stats(dict(payload or {}), runs_dir)
    return evaluate_aup_context_capacity(stats, payload=payload)


def validate_start_payload(payload: dict[str, Any], runs_dir: str | None = None) -> tuple[bool, list[str], dict[str, Any]]:
    """提交前预检：继承审计 + 模型配置 + 需求/命令。"""
    errors, warnings, meta = [], [], {}
    baseline_dir = None
    try:
        if str(payload.get("baseline_run") or "").strip():
            baseline_dir = _baseline_dir_from_ref(str(payload["baseline_run"]), runs_dir or payload.get("runs_dir"))
        state, extra = _prepare_state(payload, baseline_dir=baseline_dir, enforce_audit=False)
        audit = extra.get("audit")
        if audit:
            meta["inheritance"] = _inheritance_payload(extra)
            single = meta["inheritance"]["audit"]
            strict = bool(payload.get("strict_single_variable")
                          if payload.get("strict_single_variable") is not None else True)
            if strict and not single["ok"]:
                errors.extend(single["violations"])
            warnings.extend(single.get("warnings") or [])
        meta["framework"] = state["framework"]
        meta["model"] = state["model"]
        meta["model_mode"] = state["model_mode"]
        meta["registered_approval"] = _registered_approval(state)
        if state.get("target_selection"):
            meta["selected_files"] = list(state.get("focus_files") or [])
        meta["test_commands"] = {"test": san.redact_text(str(state["test_command"]))}
        if state["model_mode"] == "aup":
            if state.get("aup_transport") == "attended_session":
                from . import attended
                sess = attended.active_inference_session()
                meta["aup"] = {
                    "provider": "aup_cloud", "mode": "attended_session", "ready": bool(sess.get("ready")),
                    "token_configured": False, "mock": False,
                    "simulated": bool(sess.get("simulated", False)),
                    "device": sess.get("device") or "", "model": sess.get("repo") or "",
                    "commit": sess.get("commit") or "",
                    "message": "已连接本人 AUP 官网云端推理会话（普通用户单卡）" if sess.get("ready") else "云端模型会话未就绪",
                }
                if not sess.get("ready"):
                    errors.append("AUP 云端推理会话未就绪，请先在「云端模型管理」加载模型。")
            else:
                ready = aup_service.readiness()
                meta["aup"] = {
                    "provider": "aup_cloud", "mode": ready["mode"], "ready": ready["ready"],
                    "token_configured": ready["token_configured"], "mock": ready["mock"],
                    "message": ready["message"],
                }
                if not ready["ready"]:
                    errors.append(ready["message"])
            warnings.append("云端推理会把所选源码与提示词发送到 AUP 云端；不会上传整个项目、.env 或历史数据。")
    except (ConfigError, ValueError, PromptBudgetError) as exc:
        errors.append(san.redact_text(str(exc)))
    return (not errors), errors, _sanitize_for_api({"warnings": warnings, **meta})


_billing_lock = threading.Lock()


def _billing_record(path):
    from .deploy_spec import unique
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError("实验记录路径异常，拒绝关联。")
    before = path.read_bytes()
    record = json.loads(before, object_pairs_hook=unique)
    if not isinstance(record, dict):
        raise ValueError("实验记录格式无效，拒绝关联。")
    return before, record


def _commit_billing(changes):
    """Reject concurrent edits and restore committed bytes on a later write failure."""
    from utt.storage import atomic_write_bytes
    written = []
    try:
        for path, before, after in changes:
            if _billing_record(path)[0] != before:
                raise ValueError("实验记录已变更，请刷新后重试。")
            atomic_write_bytes(path, after)
            written.append((path, before, after))
    except Exception:
        failed = []
        for path, before, after in reversed(written):
            try:
                if _billing_record(path)[0] != after:
                    raise ValueError("记录已发生并发变化")
                atomic_write_bytes(path, before)
            except Exception:
                failed.append(path.parent.name + "/" + path.name)
        if failed:
            raise RuntimeError("账单回滚未完成，请人工核查：" + "、".join(failed)) from None
        raise


def attach_cloud_billing(runs_dir_str: str | None, exp_names: list[str], points_row: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and serialize the complete batch before changing either record."""
    from utt import cloud_import
    raw_row = dict(points_row or {})
    if cloud_import._SECRET_RE.search(json.dumps(raw_row, ensure_ascii=False, allow_nan=False)):
        raise ValueError("积分记录中检测到疑似敏感凭据，已拒绝写入。")
    row_id = raw_row.get("id")
    if type(row_id) is not str or not row_id or row_id.strip() != row_id or not exp_names:
        raise ValueError("请选择实验并提供有效的积分场次 ID。")
    billing = cloud_import._normalize_billing(raw_row) or {}
    if raw_row.get("unit"):
        billing["unit"] = str(raw_row["unit"])[:24]
    if raw_row.get("gpu") and not billing.get("accelerator"):
        billing["accelerator"] = str(raw_row["gpu"])[:96]
    closing = billing.get("closing")
    is_closed = type(closing) is int and closing >= 0
    if raw_row.get("closing") is not None and not is_closed:
        raise ValueError("核账余额必须为有效的非负整数。")
    shutdown = {
        "managed_by": "user_attended_session", "confirmed": True,
        "reconciled_row_id": row_id,
        "reconciled_at": datetime.now().isoformat(timespec="seconds"),
        "note": "官网已确认停机，本机账本已记录余额变化。实际费用以官网账单为准。",
    }
    updated, changes = [], []

    def stage(path, before, record):
        payload = json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        changes.append((path, before, payload.encode("utf-8")))

    with _billing_lock:
        for name in exp_names:
            folder = _resolve_experiment_dir(runs_dir_str, name)
            if folder.name != name or name in updated:
                raise ValueError("实验名称重复或路径异常。")
            path = folder / "run.json"
            before, run = _billing_record(path)
            if (run.get("model_mode") != "aup" or run.get("platform_kind", "cloud") != "cloud"
                    or run.get("aup_transport") != "attended_session" or run.get("aup_session_id") != row_id):
                raise ValueError(f"实验 {name} 不属于本场专用窗口，拒绝关联。")
            if not is_closed and (run.get("cloud_billing") or {}).get("closing") is not None:
                raise ValueError("不能以未核账记录覆盖已核账余额。")
            execution = folder / "aup_execution.json"
            if os.path.lexists(execution):
                old, detail = _billing_record(execution)
                if detail.get("mode") != "attended_session" or detail.get("session_id") != row_id:
                    raise ValueError(f"实验 {name} 的执行记录与本场不符。")
                if is_closed:
                    detail["shutdown"] = shutdown
                    stage(execution, old, detail)
            run["cloud_billing"] = billing
            if is_closed:
                run["aup_shutdown"] = shutdown
            stage(path, before, run)
            updated.append(name)
        _commit_billing(changes)
    return {"ok": True, "updated": updated, "cloud_billing": billing, "shutdown_confirmed": is_closed}
