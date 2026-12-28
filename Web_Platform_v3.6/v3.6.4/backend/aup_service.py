"""AUP 云端 GPU 全自动推理服务层（v3.3，后端独占云端生命周期与计费保护）。

职责：
- 懒加载 vendored `integrations/aup_cloud`（未安装 AUP 可选依赖时网站仍可启动，本地/外部模型不受影响）；
- 本机网站按进程启用或关闭 AUP，初始状态由启动环境决定，默认关闭。
- `AUP_API_TOKEN` 仅由服务端环境读取（AUP 模块内部 load_token），本模块只返回“是否已配置”布尔值；
- 真实云端只允许服务端配置的 HTTPS 地址与白名单主机；Mock 模式只允许 127.0.0.1/localhost/::1 的 HTTP 回环地址；
- 只读预检（状态/额度/费用估算）绝不触发服务器启动；任何付费操作必须经过后端一次性费用确认令牌；
- 同一 AUP 账户并发控制（单飞）、任务归属、运行记录持久化、取消与恢复（绝不自动重新启动或自动续费）。

安全红线：不读取/打印/返回 Token 明文；不把 Token 写入日志、响应、实验产物、导出或前端；
不自动重启/续费；不自动关闭自动关机；不虚构余额或结算。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import importlib
import json
import os
import queue
import secrets
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from . import config as backend_config, cloud_runtime, cloud_accounts
from utt import aup_timing as utt_aup_timing  # noqa: E402


def _load_template_modules():
    """延迟读取模板共享模块（aup_settings / sanitize），避免循环导入。"""
    from utt import aup_settings as utt_aup_settings  # noqa: WPS433
    from utt import sanitize as utt_sanitize  # noqa: WPS433
    return utt_aup_settings, utt_sanitize


def _aup_settings():
    return _load_template_modules()[0]


def _sanitize():
    return _load_template_modules()[1]


def _allowed_aup_models() -> list[dict[str, Any]]:
    """从本地云端模型注册表读取验证有效的动态模型白名单（失败时仅保留历史固定 Qwen）。"""
    try:
        from . import cloud_model_service  # noqa: WPS433 - 延迟导入避免循环
        return cloud_model_service.task_allowlist_for_validation()
    except Exception:  # noqa: BLE001
        return []


def _data_dir() -> Path:
    return cloud_accounts.root()


def _aup_data_dir() -> Path:
    path = cloud_accounts.scoped_dir("aup")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _jobs_dir() -> Path:
    path = cloud_accounts.scoped_dir("aup", "jobs")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _runs_dir() -> Path:
    path = cloud_accounts.scoped_dir("aup", "runs")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _mock_cache_dir() -> Path:
    path = _aup_data_dir() / "mock_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# 可选依赖懒加载
# ---------------------------------------------------------------------------

_AUP_MODS: dict[str, Any] | None = None


def _aup():
    """懒加载 vendored AUP 模块；失败时抛出带中文说明的 RuntimeError（不缓存失败）。"""
    global _AUP_MODS
    if _AUP_MODS is not None:
        return _AUP_MODS
    root = Path(backend_config.WEB_ROOT) / "integrations" / "aup_cloud"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        config_mod = importlib.import_module("aup_auto.config")
        errors_mod = importlib.import_module("aup_auto.errors")
        pipeline_mod = importlib.import_module("aup_auto.pipeline")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "AUP 云端可选依赖未安装或不可用（不影响本地模型与外部 API）："
            f"{type(exc).__name__}: {_sanitize().redact_text(str(exc))[:200]}"
        ) from exc
    _AUP_MODS = {"config": config_mod, "errors": errors_mod, "pipeline": pipeline_mod}
    return _AUP_MODS


# ---------------------------------------------------------------------------
# 运行模式与就绪检查（只读环境变量，不访问网络）
# ---------------------------------------------------------------------------

VALID_MODES = {"disabled", "live"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def runtime_mode() -> str:
    return cloud_runtime.mode()


def mock_base_url() -> str:
    raw = os.getenv("UTT_AUP_MOCK_BASE_URL", "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme != "http" or not parsed.hostname or parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        return ""
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    return raw.rstrip("/")


def token_configured() -> bool:
    """仅返回服务端是否设置了 AUP_API_TOKEN（绝不返回值或长度）。"""
    return cloud_accounts.verified()


def deps_status() -> dict[str, Any]:
    try:
        _aup()
        return {"available": True, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": _sanitize().redact_text(str(exc))[:250]}


def readiness() -> dict[str, Any]:
    mode = runtime_mode()
    deps = deps_status()
    token = token_configured()
    message = ""
    ready = False
    if mode == "disabled":
        message = "请在云端模型管理中核验连接档案。稳定身份未核实时仅可查看本地信息。"
    elif not deps["available"]:
        message = deps["error"] or "AUP 可选依赖不可用（不影响本地模型与外部 API）。"
    elif mode == "mock" and not mock_base_url():
        message = "AUP Mock 模式缺少合法的本地回环地址 UTT_AUP_MOCK_BASE_URL（仅允许 http://127.0.0.1:<port>）。"
    elif not token:
        message = "未配置服务端环境变量 AUP_API_TOKEN：AUP 云端未配置，Token 不会从浏览器或请求体读取。"
    else:
        ready = True
    offline_substitute = False
    execution_environment = "mock_loopback" if mode == "mock" else ""
    if mode == "live":
        try:
            from . import cloud_model_live  # noqa: WPS433 - 延迟导入避免循环
            live_st = cloud_model_live.live_state()
            offline_substitute = bool(live_st.get("offline_substitute"))
            execution_environment = str(live_st.get("execution_environment") or "")
        except Exception:  # noqa: BLE001
            execution_environment = execution_environment or ""
    return {
        "mode": mode,
        "enabled": mode in {"mock", "live"},
        "ready": ready,
        "configured": bool(ready),
        "token_configured": token,
        "deps_available": bool(deps["available"]),
        "deps_error": deps["error"],
        "message": message,
        "mock": mode == "mock",
        "simulated": mode == "mock" or offline_substitute,
        "execution_environment": execution_environment,
        "offline_substitute": offline_substitute,
    }


# ---------------------------------------------------------------------------
# 配置构造（仅使用后端校验过的设置；不信任前端传入的 URL/Token）
# ---------------------------------------------------------------------------

def _ensure_mock_cache(snapshot_root: Path, model_name: str, revision: str) -> Path:
    snap = snapshot_root / ("models--" + model_name.replace("/", "--")) / "snapshots" / revision
    snap.mkdir(parents=True, exist_ok=True)
    files = {
        "config.json": b'{"model_type":"qwen2"}\n',
        "tokenizer.json": b'{"version":"1.0"}\n',
        "model.safetensors": b"fake-weight-bytes" * 512,
    }
    for name, content in files.items():
        target = snap / name
        if not target.is_file():
            target.write_bytes(content)
    return snap


def _dynamic_runtime_binding(settings: Mapping[str, Any], norm: Mapping[str, Any]) -> dict[str, Any] | None:
    """解析动态登记模型的已验证文件清单/模型身份；legacy 固定 Qwen 返回 None。

    v3.5.0 修复：显式选择动态模型（aup_model_id / aup_model_source=cloud_model_registry /
    aup_model_key=registry:<id>）时，即使仓库、revision 与 float16 精度与历史固定 Qwen 7B 基线完全相同，
    也必须返回动态验证绑定（可信清单 + 模型身份 + 受管缓存），不得进入旧版固定路径。
    仅当未显式选择动态模型（旧版 legacy:qwen、显式 legacy_baseline 或未提供动态标记且三元组等于历史基线）
    时才保留旧版固定路径。
    """
    aset = _aup_settings()
    from utt import cloud_model_registry as cm_registry
    name = str(norm.get("aup_model_name") or "")
    rev = str(norm.get("aup_model_revision") or "").lower()
    dtype = str(norm.get("aup_dtype") or "").lower()
    source = str(norm.get("aup_model_source") or settings.get("aup_model_source") or "").strip().lower()
    model_id = str(norm.get("aup_model_id") or settings.get("aup_model_id") or "").strip()
    model_key = str(norm.get("aup_model_key") or settings.get("aup_model_key") or "").strip()
    if model_key == "legacy:qwen":
        source = "legacy_baseline"
    elif model_key.startswith("registry:") and not model_id:
        model_id = model_key.split(":", 1)[1].strip()
    explicit_dynamic = source in {"cloud_model_registry", "registry", "dynamic", "aup_registry_verified"} or bool(model_id)
    explicit_legacy = source in {"legacy_baseline", "legacy"} and not explicit_dynamic
    is_legacy = (name == aset.VERIFIED_MODEL_NAME
                 and rev == aset.VERIFIED_MODEL_REVISION.lower()
                 and dtype == aset.VERIFIED_DTYPE.lower())
    if explicit_legacy:
        if not is_legacy:
            raise ValueError("显式选择旧版固定模型时仅支持已真实验证的历史基线三元组，拒绝启动。")
        return None
    if is_legacy and not explicit_dynamic:
        # 未显式选择动态模型：保留历史固定 Qwen 7B 兼容路径（旧版无清单绑定）。
        return None
    snapshot: Any = settings.get("aup_model_snapshot")
    if not isinstance(snapshot, Mapping) or not snapshot:
        try:
            from . import cloud_model_service  # noqa: WPS433
            snapshot = cloud_model_service.task_model_snapshot(
                name, rev, dtype, model_id=model_id,
                model_source="cloud_model_registry" if explicit_dynamic else "")
        except Exception as exc:  # noqa: BLE001
            raise ValueError("无法读取动态模型可信验证绑定：" + _safe_redact_text(exc, 200)) from exc
    if not isinstance(snapshot, Mapping) or snapshot.get("source") != "cloud_model_registry":
        raise ValueError("动态云端模型未在云端模型管理中心登记并完成验证，拒绝用于任务。")
    if explicit_dynamic and model_id and str(snapshot.get("model_id") or "") != model_id:
        raise ValueError("动态模型快照 model_id 与所选模型不一致，拒绝启动。")
    if (str(snapshot.get("repository_id") or "").casefold() != name.casefold()
            or str(snapshot.get("resolved_revision") or "").lower() != rev
            or str(snapshot.get("selected_dtype") or "").lower() != dtype):
        raise ValueError("动态模型快照的仓库/revision/精度与任务配置不一致，拒绝启动。")
    if str(snapshot.get("verification_state") or "").upper() != "VERIFIED":
        raise ValueError("动态模型当前验证状态不是 VERIFIED（可能已失效），请重新下载并重新验证。")
    manifest = cm_registry.normalize_manifest_entries(snapshot.get("verified_manifest"), require_all_present=True)
    digest = str(snapshot.get("verified_manifest_digest") or "").strip().lower()
    if manifest is None or len(digest) != 64 or cm_registry.canonical_manifest_digest(manifest) != digest:
        raise ValueError("动态模型缺少可信已验证文件清单/摘要绑定，请重新验证后再用于任务。")
    identity = snapshot.get("verified_model_identity")
    if not isinstance(identity, Mapping):
        raise ValueError("动态模型缺少已验证模型身份绑定，请重新验证后再用于任务。")
    if (str(identity.get("repository_id") or "").casefold() != name.casefold()
            or str(identity.get("resolved_revision") or "").lower() != rev
            or str(identity.get("dtype") or "").lower() != dtype
            or str(identity.get("manifest_digest") or "").lower() != digest):
        raise ValueError("动态模型已验证身份与任务配置不一致（仓库/revision/精度/清单摘要），拒绝启动。")
    identity_doc = dict(identity)
    identity_doc.setdefault("model_id", snapshot.get("model_id") or "")
    identity_doc.setdefault("verification_binding", snapshot.get("verification_binding") or "")
    if isinstance(snapshot.get("verification_environment"), Mapping):
        identity_doc.setdefault("verification_environment", dict(snapshot["verification_environment"]))
    elif isinstance(identity_doc.get("verification_environment"), Mapping):
        identity_doc["verification_environment"] = dict(identity_doc["verification_environment"])
    return {
        "require_verified_manifest": True,
        "verified_manifest_json": json.dumps([dict(e) for e in manifest], separators=(",", ":"),
                                             ensure_ascii=False, sort_keys=True),
        "verified_manifest_digest": digest,
        "verified_model_identity_json": json.dumps(identity_doc, separators=(",", ":"),
                                                   ensure_ascii=False, sort_keys=True),
    }


def _catalog_profile_for_model(name: str) -> dict[str, Any] | None:
    try:
        from utt import large_model_catalog as _catalog  # noqa: WPS433
        return _catalog.get_model(name)
    except Exception:  # noqa: BLE001 - 离线目录不可用时退化为安全默认值
        return None


def _runtime_adaptation(*, name: str, snapshot: Mapping[str, Any] | None, norm: Mapping[str, Any],
                        dynamic: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """按模型目录/注册表快照适配生成参数（聊天模板、思考模式、停止词、重复控制、上下文预算）。

    返回 (generation_kwargs, model_kwargs, profile_info)。
    旧版固定 Qwen 基线保持历史默认（max_total_tokens=8192 等）以确保兼容性；动态模型按目录配置。
    """
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    if not dynamic:
        limit = _aup_settings().LEGACY_CONTEXT_LIMIT
        window = norm.get("context_window")
        if window is not None:
            if type(window) is not int or not norm["aup_max_new_tokens"] < window <= _aup_settings().MAX_TOTAL_TOKENS:
                raise ValueError("本次上下文必须大于最大输出，且在平台支持范围内。")
            limit = min(window, limit)
        return ({"max_total_tokens": limit, "repetition_penalty": 1.0, "no_repeat_ngram_size": 0,
                 "stop_sequences": (), "eos_token": "", "chat_template": "",
                 "chat_template_kwargs_json": "{}", "thinking_enabled": False,
                 "parse_thinking": False, "model_family": ""},
                {}, {"profile_id": "", "profile_source": "legacy_defaults", "thinking_supported": False})
    profile = _catalog_profile_for_model(name)
    context_limit = None
    for candidate in (snap.get("context_limit"), profile.get("context_window") if profile else None):
        if type(candidate) is int and candidate > 0:
            context_limit = candidate
            break
    recommended = None
    for candidate in (snap.get("recommended_context_length"),
                      profile.get("recommended_context_tokens") if profile else None):
        if type(candidate) is int and candidate > 0:
            recommended = candidate
            break
    context_limit = context_limit or 8192
    recommended = recommended or min(context_limit, 4096)
    max_new = int(norm.get("aup_max_new_tokens") or 4096)
    # A smaller request can reallocate the saved output space to its input.
    # The registered envelope and the model's own window are both authoritative.
    requested = norm.get("context_window")
    envelope = int(recommended) + int(snap.get("max_new_tokens") or max_new)
    if requested is not None and (type(requested) is not int or not max_new < requested <= min(context_limit, envelope)):
        raise ValueError("本次上下文须大于最大输出且在模型与登记总预算以内。")
    max_total = min(_aup_settings().MAX_TOTAL_TOKENS, int(context_limit),
                    requested if requested is not None else int(recommended) + max_new)
    thinking_requested = str(norm.get("aup_thinking_mode") or "off").strip().lower() == "on"
    profile_thinking = dict(profile.get("thinking_mode") or {}) if profile else {}
    thinking_supported = bool(profile_thinking.get("supported"))
    if thinking_requested and not thinking_supported:
        raise ValueError(f"模型 {name} 不支持思考模式（aup_thinking_mode=on 被拒绝）；请使用 off。")
    rec_gen = dict(profile.get("recommended_generation") or {}) if profile else {}
    try:
        repetition_penalty = float(rec_gen.get("repetition_penalty", 1.0))
    except (TypeError, ValueError):
        repetition_penalty = 1.0
    try:
        no_repeat = int(rec_gen.get("no_repeat_ngram_size", 0))
    except (TypeError, ValueError):
        no_repeat = 0
    stops = tuple(str(x) for x in (profile.get("stop_sequences") or []) if isinstance(x, str) and x) if profile else ()
    eos = str(profile.get("eos_token") or "") if profile else ""
    family = str(profile.get("family") or "") if profile else ""
    chat_tmpl = dict(profile.get("chat_template") or {}) if profile else {}
    template_family = str(chat_tmpl.get("family") or family or "")
    tmpl_kwargs = dict(chat_tmpl.get("default_kwargs") or {}) if isinstance(chat_tmpl.get("default_kwargs"), Mapping) else {}
    parse_thinking = bool(profile_thinking.get("parse_output", False)) if thinking_supported else False
    thinking_enabled = bool(thinking_requested and thinking_supported)
    if thinking_supported:
        if thinking_requested:
            tmpl_kwargs.pop("enable_thinking", None)
            tmpl_kwargs["enable_thinking"] = True
        else:
            disable_kwargs = profile_thinking.get("disable_kwargs") or {"enable_thinking": False}
            if isinstance(disable_kwargs, Mapping):
                tmpl_kwargs.update(dict(disable_kwargs))
    gen_kwargs = {
        "max_total_tokens": int(max_total),
        "repetition_penalty": max(0.01, min(5.0, repetition_penalty)),
        "no_repeat_ngram_size": max(0, min(32, no_repeat)),
        "stop_sequences": stops,
        "eos_token": eos,
        "chat_template": template_family,
        "chat_template_kwargs_json": json.dumps(tmpl_kwargs, ensure_ascii=False, sort_keys=True,
                                                separators=(",", ":")),
        "thinking_enabled": thinking_enabled,
        "parse_thinking": parse_thinking,
        "model_family": family,
    }
    model_kwargs = {
        "model_profile_id": str(profile.get("model_id") or "") if profile else "",
        "registry_model_id": str(snap.get("model_id") or ""),
    }
    info = {
        "profile_id": str(profile.get("model_id") or "") if profile else "",
        "profile_source": "large_model_catalog" if profile else "snapshot_defaults",
        "catalog_status": str(profile.get("status") or "") if profile else "",
        "pending_cloud_validation": bool(profile is not None),
        "context_limit": int(context_limit), "recommended_context_tokens": int(recommended),
        "max_total_tokens": int(max_total), "thinking_supported": thinking_supported,
        "thinking_enabled": thinking_enabled, "thinking_mode_requested": "on" if thinking_requested else "off",
        "chat_template_family": template_family, "repetition_penalty": gen_kwargs["repetition_penalty"],
        "no_repeat_ngram_size": gen_kwargs["no_repeat_ngram_size"],
        "stop_sequences": list(stops), "eos_token": eos,
    }
    return gen_kwargs, model_kwargs, info


def build_runtime_config(settings: Mapping[str, Any] | None = None):
    """按后端已验证的 AUP 设置构造 vendored AupConfig；不合法时抛出中文 ValueError。"""
    mods = _aup()
    config_mod = mods["config"]
    aset = _aup_settings()
    settings = dict(settings or {})
    allowed = _allowed_aup_models()
    errors, warnings, norm = aset.validate_aup_settings(settings, allowed_models=allowed)
    if errors:
        raise ValueError("AUP 配置无效：" + "；".join(errors))
    mode = runtime_mode()
    if mode not in {"mock", "live"}:
        raise ValueError("AUP 云端未启用。请先启用云端。")
    runtime_minutes = int(norm["aup_runtime_minutes"])
    do_sample = bool(norm["aup_do_sample"])
    reserve_shutdown = int(norm["aup_reserve_shutdown_seconds"])
    jobs_dir = _jobs_dir()
    dynamic_binding = _dynamic_runtime_binding(settings, norm)
    is_dynamic = dynamic_binding is not None
    snapshot_for_runtime = settings.get("aup_model_snapshot") if isinstance(settings.get("aup_model_snapshot"), Mapping) else {}
    if is_dynamic:
        current = next((item for item in allowed if item.get("model_id") == norm.get("aup_model_id")), {})
        # Never let a submitted/stale snapshot expand the server's checked input envelope.
        if current.get("context_limit") and current.get("recommended_context_length"):
            snapshot_for_runtime = {**snapshot_for_runtime,
                                    "context_limit": current["context_limit"],
                                    "max_new_tokens": current.get("max_new_tokens"),
                                    "recommended_context_length": current["recommended_context_length"]}
    gen_adapt, model_adapt, profile_info = _runtime_adaptation(
        name=str(norm["aup_model_name"]), snapshot=snapshot_for_runtime, norm=norm, dynamic=is_dynamic)

    if mode == "mock":
        base_url = mock_base_url()
        if not base_url:
            raise ValueError("AUP Mock 模式缺少合法的本地回环地址 UTT_AUP_MOCK_BASE_URL。")
        host = urlsplit(base_url).hostname or "127.0.0.1"
        if dynamic_binding is None:
            cache_root = _mock_cache_dir()
            _ensure_mock_cache(cache_root, norm["aup_model_name"], norm["aup_model_revision"])
            model_kwargs: dict[str, Any] = dict(
                cache_dirs=(str(cache_root),), min_disk_free_gib=0.0,
                download_min_disk_free_gib=0.0, min_model_size_gib=0.000001,
            )
        else:
            try:
                from . import cloud_model_service  # noqa: WPS433
                cache_root = cloud_model_service.cache_root()
            except Exception as exc:  # noqa: BLE001
                raise ValueError("动态模型受管缓存根目录不可用：" + _safe_redact_text(exc, 200)) from exc
            model_kwargs = dict(
                cache_dirs=(str(cache_root),), min_free_vram_gib=0.0, min_disk_free_gib=0.0,
                download_min_disk_free_gib=0.0, min_model_size_gib=0.0, **dynamic_binding, **model_adapt,
            )
        cloud = config_mod.CloudConfig(
            base_url=base_url, trusted_hosts=(host,), token_env=cloud_accounts.credential_env(),
            gpu_selection=norm["aup_gpu_selection"], gpu_count=int(norm["aup_gpu_count"]),
            runtime_minutes=runtime_minutes, expected_gpu_name="R9700",
            allow_insecure_localhost=True,
        )
        model = config_mod.ModelConfig(
            name=norm["aup_model_name"], revision=norm["aup_model_revision"], dtype=norm["aup_dtype"],
            model_load_estimate_cached_seconds=1, model_download_estimate_seconds=1,
            **model_kwargs,
        )
        safety = config_mod.SafetyConfig(
            reserve_download_seconds=aset.RESERVE_DOWNLOAD_SECONDS, reserve_shutdown_seconds=reserve_shutdown,
            min_inference_seconds=1, server_ready_timeout_s=20.0, kernel_start_timeout_s=20.0,
            kernel_stop_timeout_s=10.0, http_timeout_s=10.0, poll_interval_s=0.05,
            stop_timeout_s=5.0, stop_retries=2, stop_retry_backoff_s=0.1,
            kernel_idle_grace_s=1.0, max_runtime_minutes=240, min_runtime_minutes=1,
            allow_auto_renew=False, allow_auto_restart=False,
        )
    else:
        from . import cloud_model_live  # noqa: WPS433 - 延迟导入避免循环
        live_st = cloud_model_live.live_state()
        if live_st.get("offline_substitute"):
            base_url = str(live_st.get("aup_base_url") or "")
            if not base_url:
                raise ValueError("AUP live 离线替代模式地址未配置或不合法（UTT_CLOUD_MODEL_AUP_LIVE_BASE_URL）。")
            host = urlsplit(base_url).hostname or "127.0.0.1"
            trusted_hosts = (host,)
            allow_insecure_localhost = True
        else:
            # 真实云端：地址与主机白名单仅来自服务端环境变量 UTT_AUP_BASE_URL，不内置特定站点、不接受前端覆盖。
            base_url = str(live_st.get("aup_base_url") or "")
            parsed_live = urlsplit(base_url) if base_url else None
            if not base_url or not parsed_live or parsed_live.scheme != "https" or not parsed_live.hostname:
                raise ValueError("未配置受信任的 AUP 站点地址（请设置服务端环境变量 UTT_AUP_BASE_URL，仅允许 HTTPS 根地址）。")
            trusted_hosts = (parsed_live.hostname.lower(),)
            allow_insecure_localhost = False
        cloud = config_mod.CloudConfig(
            base_url=base_url, trusted_hosts=trusted_hosts,
            token_env=cloud_accounts.credential_env(), gpu_selection=norm["aup_gpu_selection"],
            gpu_count=int(norm["aup_gpu_count"]), runtime_minutes=runtime_minutes,
            expected_gpu_name="R9700", allow_insecure_localhost=allow_insecure_localhost,
        )
        if dynamic_binding is None:
            model = config_mod.ModelConfig(
                name=norm["aup_model_name"], revision=norm["aup_model_revision"], dtype=norm["aup_dtype"],
            )
        else:
            # 动态登记模型必须只使用受管云缓存目录，并携带可信历史清单/身份绑定进行云端口令复核；
            # 即使与历史固定基线同仓库/revision/float16，也在此走动态路径（v3.5.0 根因修复）。
            managed_cache = str(live_st.get("managed_cache_dir") or "/home/jovyan/utt_cloud_model_cache")
            model = config_mod.ModelConfig(
                name=norm["aup_model_name"], revision=norm["aup_model_revision"], dtype=norm["aup_dtype"],
                cache_dirs=(managed_cache,), min_free_vram_gib=0.0, min_disk_free_gib=0.0,
                download_min_disk_free_gib=0.0, min_model_size_gib=0.0,
                model_load_estimate_cached_seconds=1, model_download_estimate_seconds=1,
                **dynamic_binding, **model_adapt,
            )
        safety = config_mod.SafetyConfig(
            reserve_shutdown_seconds=reserve_shutdown, allow_auto_renew=False, allow_auto_restart=False,
        )
    generation = config_mod.GenerationConfig(
        do_sample=do_sample, num_beams=1,
        max_total_tokens=int(gen_adapt.get("max_total_tokens", 8192)),
        max_new_tokens_cap=int(norm["aup_max_new_tokens"]),
        generation_tps_floor=aset.GENERATION_TPS_FLOOR,
        temperature=float(norm["aup_temperature"]) if do_sample else None,
        top_p=float(norm["aup_top_p"]) if do_sample else None,
        top_k=(int(norm["aup_top_k"]) if do_sample and norm.get("aup_top_k") is not None else None),
        repetition_penalty=float(gen_adapt.get("repetition_penalty", 1.0)),
        no_repeat_ngram_size=int(gen_adapt.get("no_repeat_ngram_size", 0)),
        stop_sequences=tuple(gen_adapt.get("stop_sequences") or ()),
        eos_token=str(gen_adapt.get("eos_token") or ""),
        chat_template=str(gen_adapt.get("chat_template") or ""),
        chat_template_kwargs_json=str(gen_adapt.get("chat_template_kwargs_json") or "{}"),
        thinking_enabled=bool(gen_adapt.get("thinking_enabled", False)),
        parse_thinking=bool(gen_adapt.get("parse_thinking", False)),
        model_family=str(gen_adapt.get("model_family") or ""),
    )
    config = config_mod.AupConfig(cloud=cloud, model=model, generation=generation,
                                  safety=safety, jobs_dir=jobs_dir)
    try:
        config = config_mod._validate_config(config)  # noqa: SLF001 - vendored 官方校验入口
    except Exception as exc:  # noqa: BLE001
        message = _sanitize().redact_text(str(exc))[:500]
        if "runtime_minutes" in message:
            message = "AUP 运行时间过短或无效（扣除下载/关机预留后不足以完成最短推理）：" + message
        raise ValueError(message) from exc
    return config


def build_model_management_config(*, model_name: str, model_revision: str, dtype: str,
                                  runtime_minutes: int, gpu_selection: str = "r9700",
                                  jobs_dir: str | None = None):
    """v3.4.2：构造云端模型管理操作（下载/验证/安全删除）的受控 AupConfig。

    与任务批量推理共用同一 AUP 地址、Token 与所有权校验基础设施，但使用独立的本地任务账本目录，
    并强制受管缓存目录与零下载阈值；真实 live 固定 HTTPS 官方地址，离线替代模式仅允许显式配置的
    本地回环地址（结果明确标注 offline_substitute，不冒充真实云端）。不访问网络、不读取 Token 明文。
    """
    mods = _aup()
    config_mod = mods["config"]
    if runtime_mode() != "live":
        raise ValueError("云端模型管理 live 适配器仅在 UTT_AUP_MODE=live 时启用。")
    from . import cloud_model_live  # noqa: WPS433 - 延迟导入避免循环
    state = cloud_model_live.live_state()
    if not state.get("live") or not state.get("metadata_ready") or not state.get("aup_base_url") or state.get("errors"):
        raise ValueError("云端模型管理 live 适配器未就绪：" + ("；".join(state.get("errors") or []) or "配置缺失"))
    try:
        rt = int(runtime_minutes)
    except (TypeError, ValueError) as exc:
        raise ValueError("runtime_minutes 必须为整数。") from exc
    if rt < 1 or rt > 240:
        raise ValueError("runtime_minutes 必须在 1..240 分钟范围内。")
    dtype_norm = str(dtype or "").strip().lower()
    if dtype_norm not in {"float16", "bfloat16", "float32"}:
        raise ValueError("不支持的推理精度（仅允许 float16/bfloat16/float32）。")
    rev_norm = str(model_revision or "").strip().lower()
    if len(rev_norm) != 40 or any(ch not in "0123456789abcdef" for ch in rev_norm):
        raise ValueError("模型 revision 必须是固定 40 位 commit SHA（小写十六进制）。")
    name_norm = str(model_name or "").strip()
    if not name_norm or "/" not in name_norm or len(name_norm) > 200 or any(ord(ch) < 32 for ch in name_norm):
        raise ValueError("模型仓库 ID 非法。")
    offline_substitute = bool(state.get("offline_substitute"))
    aup_base = str(state.get("aup_base_url") or "")
    parsed_aup = urlsplit(aup_base) if aup_base else None
    host = (parsed_aup.hostname or "127.0.0.1") if parsed_aup else "127.0.0.1"
    if not offline_substitute and (not parsed_aup or parsed_aup.scheme != "https" or not parsed_aup.hostname):
        raise ValueError("真实 live 模式须通过 UTT_AUP_BASE_URL 配置合法的 HTTPS AUP 站点根地址。")
    jdir = Path(jobs_dir) if jobs_dir else (_data_dir() / "cloud_models" / "aup_jobs")
    jdir.mkdir(parents=True, exist_ok=True)
    cloud = config_mod.CloudConfig(
        base_url=aup_base, trusted_hosts=(host,), token_env=cloud_accounts.credential_env(),
        gpu_selection=str(gpu_selection or "r9700"), gpu_count=1, runtime_minutes=rt,
        expected_gpu_name="R9700", allow_insecure_localhost=offline_substitute,
        remote_root="aup_model_ops",
    )
    managed_cache = str(state.get("managed_cache_dir") or "/home/jovyan/utt_cloud_model_cache")
    model = config_mod.ModelConfig(
        name=name_norm, revision=rev_norm, dtype=dtype_norm, cache_dirs=(managed_cache,),
        min_free_vram_gib=0.0, min_disk_free_gib=0.0, download_min_disk_free_gib=0.0,
        min_model_size_gib=0.0, attn_implementation="sdpa", trust_remote_code=False,
        use_safetensors=True, model_load_estimate_cached_seconds=1, model_download_estimate_seconds=1,
    )
    safety = config_mod.SafetyConfig(
        # v3.4.2：为结果回收与实例关闭预留固定安全时间；任务账本 soft_deadline 由此扣除一次，
        # 所有远端阶段只使用该绝对截止时间，不在操作开始后重复扣减或重新获取整段运行时间。
        reserve_download_seconds=0, reserve_shutdown_seconds=15, min_inference_seconds=1,
        server_ready_timeout_s=30.0, kernel_start_timeout_s=20.0, kernel_stop_timeout_s=10.0,
        http_timeout_s=15.0, poll_interval_s=0.2, stop_timeout_s=10.0, stop_retries=2,
        stop_retry_backoff_s=0.2, kernel_idle_grace_s=1.0, max_runtime_minutes=240,
        min_runtime_minutes=1, allow_auto_renew=False, allow_auto_restart=False,
    )
    config = config_mod.AupConfig(cloud=cloud, model=model, generation=config_mod.GenerationConfig(),
                                  safety=safety, jobs_dir=jdir)
    try:
        return config_mod._validate_config(config)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(_sanitize().redact_text(str(exc))[:400]) from exc


def make_client(settings: Mapping[str, Any] | None = None, progress_callback=None):
    mods = _aup()
    cfg = build_runtime_config(settings)
    return mods["pipeline"].AupCloudClient(cfg, progress_callback=progress_callback)


def _safe_redact_text(value: Any, limit: int = 600) -> str:
    text = _sanitize().redact_text(str(value or ""))
    return text[:limit]


def _safe_error(env: Mapping[str, Any] | None) -> dict[str, Any]:
    err = (env or {}).get("error") or {}
    if not isinstance(err, Mapping):
        return {"code": "", "message": _safe_redact_text(err)}
    return {
        "code": str(err.get("code") or ""),
        "message": _safe_redact_text(err.get("message") or ""),
        "details": _safe_redact_text(json.dumps(err.get("details") or {}, ensure_ascii=False, default=str), 600),
    }


def _envelope_data(env: Mapping[str, Any] | None) -> dict[str, Any]:
    data = (env or {}).get("data")
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 只读状态 / 费用预检（绝不启动服务器）
# ---------------------------------------------------------------------------

def _probe_readonly(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """只读探测：调用 get_status / estimate_cost（GET），不创建服务器、不写任务。"""
    result: dict[str, Any] = {
        "checked": True, "connected": False, "error": "",
        "username": "", "has_existing_server": False, "pending": None,
        "gpu": {"selection": "r9700", "expected_name": "R9700", "available": None, "reason": ""},
        "balance": None, "estimated_cost": None, "rate_per_minute": None,
        "within_budget": None, "can_start": None, "reasons": [],
        "existing_server": False, "unsettled_jobs": [], "local_jobs_error": "",
        "mock": runtime_mode() == "mock",
    }
    client = None
    try:
        client = make_client(settings)
        status = client.get_status()
        if status.get("ok") is not True:
            err = _safe_error(status)
            result["error"] = f"只读连接失败：{err['code']} {err['message']}".strip()
            return result
        data = _envelope_data(status)
        result["connected"] = True
        result["username"] = str(data.get("username") or "")
        server = data.get("server") or {}
        if isinstance(server, dict):
            result["has_existing_server"] = bool(server.get("has_existing_server"))
            result["existing_server"] = result["has_existing_server"]
        result["unsettled_jobs"] = list(data.get("local_unsettled_jobs") or [])
        max_credits = settings.get("aup_max_credits") if settings else None
        est = client.estimate_cost(max_credits=max_credits)
        if est.get("ok") is True:
            ed = _envelope_data(est)
            evaluation = ed.get("evaluation") or {}
            gpu = evaluation.get("gpu") if isinstance(evaluation, dict) else {}
            result["estimated_cost"] = ed.get("estimated_cost")
            result["rate_per_minute"] = ed.get("rate_per_minute")
            result["within_budget"] = ed.get("within_budget")
            result["can_start"] = ed.get("can_start")
            result["reasons"] = list(ed.get("reasons") or [])
            result["balance"] = ed.get("balance")
            result["existing_server"] = bool(ed.get("existing_server"))
            if isinstance(gpu, dict):
                result["gpu"] = {
                    "selection": "r9700", "expected_name": "R9700",
                    "available": gpu.get("available"), "reason": str(gpu.get("reason") or ""),
                }
        else:
            err = _safe_error(est)
            result["error"] = f"费用只读预检失败：{err['code']} {err['message']}".strip()
        return result
    except Exception as exc:  # noqa: BLE001
        result["error"] = _safe_redact_text(f"只读连接失败：{type(exc).__name__}: {exc}", 300)
        return result
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def _budget_occupied_readonly() -> dict[str, Any]:
    """本地 AUP 账本预算占用摘要（只读；不等同于已核实结算）。"""
    info: dict[str, Any] = {"available": False, "jobs": [], "unsettled": [], "error": "", "note": ""}
    if runtime_mode() == "disabled":
        info["note"] = "AUP 未启用，无预算占用记录。"
        return info
    client = None
    try:
        mods = _aup()
        cfg = build_runtime_config(None)
        # 构造只读检查不需要 Token 的 store 视图；但 AupCloudClient 构造需要 Token。
        if not token_configured():
            info["note"] = "未配置 AUP_API_TOKEN，无法读取本地任务账本。"
            return info
        client = mods["pipeline"].AupCloudClient(cfg)
        jobs, bad = client.store.load_all_jobs()
        info["available"] = True
        info["corrupt_jobs"] = list(bad or [])
        for job in jobs:
            ledger = client._ledger_summary_for_output(job)  # noqa: SLF001
            item = {
                "aup_job_id": job.get("job_id"),
                "state": job.get("state"),
                "unsettled": bool(mods["pipeline"].is_job_unsettled(job)),
                "stop_alert": mods["pipeline"].stop_alert_active(job, client.store),
                "max_credits": job.get("max_credits"),
                "created_at": job.get("created_at"),
                "launch_ledger": ledger,
            }
            info["jobs"].append(item)
            if item["unsettled"] or item["stop_alert"]:
                info["unsettled"].append(item)
        info["jobs"] = info["jobs"][-20:]
        info["note"] = "预算占用来自本地任务账本上限，不是扣费或结算凭证。"
        return info
    except Exception as exc:  # noqa: BLE001
        info["error"] = _safe_redact_text(str(exc), 250)
        return info
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def status_payload(*, probe: bool = False, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ready = readiness()
    aset = _aup_settings()
    payload: dict[str, Any] = {
        "provider": "aup_cloud",
        "provider_label": "AUP 云端 GPU 全自动推理",
        **ready,
        "capabilities": aset.aup_capabilities(_allowed_aup_models()),
        "connection": {"checked": False, "connected": False, "probed": False, "error": ""},
        "resource": None,
        "budget_occupied": _budget_occupied_readonly() if ready["enabled"] else {
            "available": False, "jobs": [], "unsettled": [], "error": "", "note": "AUP 未启用。"},
        "labels": {
            "estimated_cost": "预计费用（只读预检）",
            "budget_occupied": "预算占用（本地账本上限）",
            "balance_change": "余额变化（任务前后观测）",
            "verified_settlement": "已核实结算（需账单/人工确认）",
        },
        "warnings": [
            "云端推理会把所选源码片段与提示词发送到 AUP 云端服务器，不会上传整个项目、.env、密钥、数据库或历史实验。",
            "预计费用与预算占用都不是结算；余额未变化不等于免费；任务完成后需通过平台账单/人工核验结算。",
            "云端推理需先启用 AUP 并单独确认费用。切换连接不会启动 GPU。",
        ],
    }
    if runtime_mode() == "mock":
        payload["warnings"].append("当前为本地 Mock 模拟模式：所有云端响应来自 127.0.0.1 Mock 服务，不消耗真实积分，不代表真实 GPU 验证。")
    elif runtime_mode() == "live" and ready.get("offline_substitute"):
        payload["warnings"].append("当前为离线替代云端执行环境（offline_substitute_cloud）：经生产 live 调用链在本地回环替代实例运行，不访问真实网络/真实云端，不代表真实 GPU 验证。")
    if not probe:
        return payload
    if not ready["ready"]:
        payload["connection"] = {"checked": True, "connected": False, "probed": False,
                                 "error": ready["message"]}
        return payload
    probe_data = _probe_readonly(settings)
    payload["connection"] = {
        "checked": True, "connected": probe_data["connected"], "probed": True,
        "error": probe_data["error"], "username": probe_data["username"],
        "has_existing_server": probe_data["has_existing_server"],
        "unsettled_jobs": probe_data["unsettled_jobs"],
        "mock": probe_data["mock"],
    }
    payload["resource"] = {
        "gpu": probe_data["gpu"],
        "balance": probe_data["balance"],
        "estimated_cost": probe_data["estimated_cost"],
        "rate_per_minute": probe_data["rate_per_minute"],
        "within_budget": probe_data["within_budget"],
        "can_start": probe_data["can_start"],
        "reasons": probe_data["reasons"],
        "balance_change": {"state": "unavailable", "text": "未获取（尚未执行云端任务，无余额变化数据）"},
        "budget_occupied": payload["budget_occupied"],
        "verified_settlement": {
            "state": "unverified",
            "text": "未核实（需平台账单/人工确认；本地账本上限与余额观测均不能替代结算）",
        },
        "display_labels": payload["labels"],
        "note": "只读预检未启动任何 GPU 服务器、未消耗积分。" + (
            "（Mock 模拟资源数据，不代表真实云端）" if probe_data["mock"] else ""),
    }
    return payload


# ---------------------------------------------------------------------------
# 费用确认令牌（后端 HMAC 签名 + 一次性使用 + 绑定请求指纹 + 过期时间）
# ---------------------------------------------------------------------------

_CONFIRM_SECRET = os.getenv("UTT_CONFIRM_SECRET", "").encode("utf-8") or secrets.token_bytes(32)
_CONFIRM_TTL_SECONDS = 600
_CONFIRM_LOCK = threading.Lock()
_CONFIRM_USED: dict[str, float] = {}

FINGERPRINT_FIELDS = (
    "model_mode", "model", "project_dir", "runs_dir", "focus_files", "context_files",
    "requirements", "requirements_file", "requirements_mode", "framework", "test_dir", "guidance",
    "variant", "design_id", "design_role", "pair_id", "expected_n", "baseline_run",
    "max_prompt_chars", "max_tokens", "context_window", "temperature", "context_depth", "scan_exclude", "run_exclude",
    "test_origin", "planning_batches", "strict_single_variable", "expected_variable",
    "target_selection", "context_budget_tokens", "overrides", "_revision_binding", "_baseline_digest", "_registered_approval", "_approved_requests",
)


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        # 统一 80 与 80.0（JSON/表单/Pydantic 反序列化差异），避免误报配置变化
        return float(value)
    return value


def approved_requests(capacity):
    """Freeze the ordered, per-request scope measured by the same preflight."""
    rows = (capacity or {}).get("requests") or {}
    if not capacity or not capacity.get("ok") or not rows:
        raise ValueError("无法核对付费请求，请重新预检。")
    scope = []
    for rid, row in rows.items():
        if not rid or not row.get("prompt_sha256") or not row.get("target_file"):
            raise ValueError("请求凭据不完整，请重新预检。")
        scope.append([rid, row["target_file"], row.get("allowed_output_path") or "", row["prompt_sha256"]])
    return scope


def _check_dispatch_scope(approved, requests):
    observed = []
    for request in requests:
        meta = request.metadata or {}
        observed.append([request.request_id, meta.get("target"), meta.get("allowed_output_path") or "",
                         hashlib.sha256(request.prompt.encode("utf-8")).hexdigest()])
    if observed != approved:
        raise ValueError("待派发的提示词、目标或输出路径已变化，请重新预检。")


def request_fingerprint(payload: Mapping[str, Any], runs_dir: str | None = None) -> str:
    aset = _aup_settings()
    fields: dict[str, Any] = {}
    for key in FINGERPRINT_FIELDS:
        if key in payload and payload.get(key) is not None:
            fields[key] = payload.get(key)
    for key in aset.AUP_KEYS:
        if key in payload and payload.get(key) is not None:
            fields[key] = payload.get(key)
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), Mapping) else {}
    for key in aset.AUP_KEYS:
        if key not in fields and key in overrides and overrides.get(key) is not None:
            fields[key] = overrides.get(key)
    if runs_dir:
        fields["runs_dir"] = str(runs_dir)
    fields["model_mode"] = str(fields.get("model_mode") or payload.get("model_mode") or "aup").lower()
    normalized = aset.normalize_aup_settings(fields)
    for key in aset.AUP_KEYS:
        fields[key] = normalized.get(key)
    raw = json.dumps(_canonical(fields), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def issue_confirm_token(fingerprint: str, *, estimated_cost: Any, max_credits: Any,
                        runtime_minutes: Any, warnings: list[str] | None = None) -> dict[str, Any]:
    with cloud_accounts.identity_lock:
        if not cloud_accounts.verified():
            raise cloud_accounts.IdentityError("云端身份未核实，无法签发预检凭证。")
        revision = cloud_runtime.revision()
        mode = runtime_mode()
    now = time.time()
    payload = {
        "v": 1, "jti": uuid.uuid4().hex, "fp": fingerprint, "runtime_revision": revision,
        "iat": int(now), "exp": int(now + _CONFIRM_TTL_SECONDS),
        "estimated_cost": estimated_cost, "max_credits": max_credits,
        "runtime_minutes": runtime_minutes, "mode": mode,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(_CONFIRM_SECRET, raw, hashlib.sha256).digest()
    token = f"{_b64e(raw)}.{_b64e(sig)}"
    return {
        "confirm_token": token,
        "confirm_expires_at": datetime.fromtimestamp(payload["exp"]).isoformat(timespec="seconds"),
        "confirm_ttl_seconds": _CONFIRM_TTL_SECONDS,
        "mode": mode,
        "warnings": list(warnings or []),
    }


def verify_confirm_token(token: str, fingerprint: str) -> tuple[bool, str]:
    """校验一次性费用确认令牌；成功即标记已用（防重放）。返回 (ok, message)。"""
    raw_token = str(token or "").strip()
    if not raw_token or "." not in raw_token:
        return False, "缺少费用确认令牌：请先执行 AUP 只读预检并由用户确认预计费用后再提交。"
    try:
        body_b64, sig_b64 = raw_token.split(".", 1)
        raw = _b64d(body_b64)
        sig = _b64d(sig_b64)
    except Exception:  # noqa: BLE001
        return False, "费用确认令牌格式无效。"
    expected = hmac.new(_CONFIRM_SECRET, raw, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return False, "费用确认令牌签名无效（可能被篡改或来自其他服务实例）。"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False, "费用确认令牌内容无法解析。"
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return False, "费用确认令牌版本无效。"
    now = time.time()
    with cloud_accounts.identity_lock, _CONFIRM_LOCK:
        if not cloud_accounts.verified():
            return False, "云端身份未核实，请重新核验并预检。"
        if float(payload.get("exp") or 0) <= now:
            return False, "费用确认令牌已过期，请重新执行只读预检并确认。"
        jti = str(payload.get("jti") or "")
        if not jti:
            return False, "费用确认令牌缺少唯一标识。"
        # 清理过期记录
        for used_jti, exp in list(_CONFIRM_USED.items()):
            if exp <= now:
                _CONFIRM_USED.pop(used_jti, None)
        if jti in _CONFIRM_USED:
            return False, "费用确认令牌已使用（一次性），拒绝重复提交；请重新预检并确认。"
        if not hmac.compare_digest(str(payload.get("fp") or ""), str(fingerprint or "")):
            return False, "费用确认令牌与当前提交配置不一致（项目/范围/AUP 参数/积分上限已变化），请重新预检并确认。"
        if str(payload.get("mode") or "") != runtime_mode() or payload.get("runtime_revision") != cloud_runtime.revision():
            return False, "费用确认令牌的运行模式与当前服务端不一致，请重新预检。"
        _CONFIRM_USED[jti] = float(payload.get("exp") or now + _CONFIRM_TTL_SECONDS)
    return True, ""


# ---------------------------------------------------------------------------
# 预检汇总（由 app 注入 bridge 校验后调用）
# ---------------------------------------------------------------------------

def _current_model(settings, allowed):
    """A missing registry record must never imply a legacy allowance."""
    aset = _aup_settings()
    errors, _, norm = aset.validate_aup_settings(dict(settings), allowed_models=allowed)
    if errors:
        raise AupLaunchGuardBlocked("；".join(errors))
    snapshot = settings.get("aup_model_snapshot") or {}
    if not isinstance(snapshot, Mapping):
        raise AupLaunchGuardBlocked("模型快照不可用，请重新预检。")
    if norm["aup_model_source"] == "legacy_baseline":
        if snapshot.get("model_id") or snapshot.get("source") not in (None, "historical_verified_baseline", "legacy_baseline"):
            raise AupLaunchGuardBlocked("模型来源与历史兼容配置不一致，请重新预检。")
        return {}
    mid = norm.get("aup_model_id")
    matches = [m for m in allowed if isinstance(m, Mapping) and mid and m.get("model_id") == mid]
    if len(matches) != 1:
        raise AupLaunchGuardBlocked("模型登记不可用或不唯一，请重新预检。")
    current = matches[0]
    if (current.get("verification_state", "VERIFIED") != "VERIFIED"
            or current.get("enabled") is False
            or current.get("source", "cloud_model_registry") != "cloud_model_registry"):
        raise AupLaunchGuardBlocked("动态模型验证状态已变化，请重新预检。")
    if snapshot:
        if (snapshot.get("source") != "cloud_model_registry" or snapshot.get("model_id") != mid
                or snapshot.get("verification_state") != "VERIFIED"):
            raise AupLaunchGuardBlocked("模型验证身份不一致，请重新预检。")
        for key in ("resolved_revision", "selected_dtype", "repository_id", "verified_manifest_digest",
                    "verification_binding", "verification_timestamp", "verification_simulated"):
            if key in current and current[key] != snapshot.get(key):
                raise AupLaunchGuardBlocked("模型登记或验证绑定已变化，请重新预检。")
    reserve = current.get("startup_reserve_seconds")
    if reserve is not None and (type(reserve) is not int or reserve < aset.MIN_STARTUP_SECONDS):
        raise AupLaunchGuardBlocked("登记模型加载预留无效，请重新预检。")
    return current


def _capacity(settings, model, count, output):
    aset = _aup_settings()
    return aset.estimate_batch_capacity(
        runtime_minutes=settings.get("aup_runtime_minutes", aset.DEFAULT_RUNTIME_MINUTES),
        reserve_shutdown_seconds=settings.get("aup_reserve_shutdown_seconds", aset.DEFAULT_RESERVE_SHUTDOWN_SECONDS),
        startup_seconds=model.get("startup_reserve_seconds", aset.MIN_STARTUP_SECONDS),
        request_count=count, max_new_tokens=output)


def check_launch_limits(settings, requests):
    """Final guard on materialized prompts, ahead of writing inputs or starting a GPU."""
    aset = _aup_settings()
    try:
        model = _current_model(settings, _allowed_aup_models())
    except AupLaunchGuardBlocked:
        raise
    except Exception as exc:
        raise AupLaunchGuardBlocked("模型登记读取失败，请重新预检。") from exc
    if model and (model.get("startup_reserve_seconds") is None or not settings.get("aup_model_snapshot")):
        raise AupLaunchGuardBlocked("登记模型缺少已核验的加载预留或验证快照，请重新预检。")
    chars = [limit for limit in (model.get("max_prompt_chars"), settings.get("max_prompt_chars"))
             if limit is not None]
    if any(type(n) is not int or not 1 <= n <= 2**53-1 for n in chars):
        raise AupLaunchGuardBlocked("提示词字符上限无效。")
    registered = aset.registered_output_cap(model) if model else aset.LEGACY_OUTPUT_CAP
    requested = settings.get("aup_max_new_tokens", aset.DEFAULT_MAX_NEW_TOKENS)
    if type(requested) is not int or not 1 <= requested <= registered:
        raise AupLaunchGuardBlocked(f"最大输出应为 1 至 {registered} Token，请重新核对模型和本次配置。")
    outputs = []
    for req in requests:
        size = len(str(getattr(req, "prompt", "") or ""))
        if chars and size > min(chars):
            raise AupLaunchGuardBlocked(f"实际提示词 {size} 字符，超过上限 {min(chars)} 字符，已阻止启动。")
        output = getattr(req, "max_tokens", None)
        if output is None:
            output = requested
        if type(output) is not int or not 1 <= output <= requested:
            raise AupLaunchGuardBlocked("每条请求最大输出超出模型或本次确认的上限。")
        outputs.append(output)
    capacity = _capacity(settings, model, len(requests), max(outputs, default=0))
    if capacity["output_blocked"]:
        raise AupLaunchGuardBlocked(capacity["warning"] or "输出时间预算无效，已阻止启动。")
    return capacity


def preflight_payload(payload: Mapping[str, Any], runs_dir: str, *, validation: dict[str, Any] | None = None,
                      session_request_count: int | None = None,
                      check_context_capacity: bool = True) -> dict[str, Any]:
    """只读预检：校验 + 读取云端费用/资源（不启动服务器）+ 签发一次性确认令牌。

    v3.5.4：session_request_count 非空时用于共享 GPU 会话（多条跨任务独立请求）的请求数与容量估算/显示；
    普通单任务预检不传该参数，行为保持不变。
    v3.5.5（问题一/问题四）：
    - 账号级 GPU 启动安全守卫处于阻塞状态时，预检直接给出错误（不因云端只读预检显示可用而放行）；
    - 普通单任务预检（非共享会话）核对完整提示词输入 + 输出上限 vs 模型实际 max_total_tokens；
      共享会话由会话服务在成员 prepare 后以实际提示词/会话配置复核（此处跳过，避免用首个成员上下文误判）。
    """
    ready = readiness()
    aset = _aup_settings()
    aset_errors: list[str] = []
    aset_warnings: list[str] = []
    settings: dict[str, Any] = {}
    allowed = _allowed_aup_models()
    if str(payload.get("model_mode") or "").strip().lower() != "aup":
        aset_errors.append("预检请求的 model_mode 必须为 aup。")
    else:
        for key in (*aset.AUP_KEYS, "context_window", "max_prompt_chars"):
            if key in payload and payload.get(key) is not None:
                settings[key] = payload.get(key)
        aset_errors, aset_warnings, settings = aset.validate_aup_settings(
            settings, allowed_models=allowed)
        if runtime_mode() == "live" and payload.get("aup_max_credits") is None:
            aset_errors.append("真实云端须明确填写或从已确认的实践配置继承积分上限。")
    probe: dict[str, Any] | None = None
    if ready["ready"] and not aset_errors:
        probe = _probe_readonly(settings)
    else:
        if not ready["ready"]:
            aset_errors.append(ready["message"])
    errors = list(aset_errors)
    warnings = list(aset_warnings)
    # 批量请求计划：空目标/超上限拒绝；多条独立请求共享一次 GPU 启动/模型加载
    raw_focus = payload.get("focus_files")
    if raw_focus is None:
        overrides = payload.get("overrides") if isinstance(payload.get("overrides"), Mapping) else {}
        raw_focus = overrides.get("focus_files")
    focus_files = []
    if isinstance(raw_focus, (list, tuple)):
        for item in raw_focus:
            text = str(item or "").strip()
            if text and text not in focus_files:
                focus_files.append(text)
    elif raw_focus:
        focus_files = [str(raw_focus).strip()]
    batch_mode = aset.normalize_batch_mode(settings.get("aup_batch_mode"))
    overrides_view = payload.get("overrides") if isinstance(payload.get("overrides"), Mapping) else {}
    plan_test_dir = str(payload.get("test_dir") or overrides_view.get("test_dir") or "tests").strip() or "tests"
    plan_framework = str(payload.get("framework") or overrides_view.get("framework") or "").strip()
    plan = aset.plan_batch_requests(
        focus_files, batch_mode, test_dir=plan_test_dir, framework=plan_framework)
    effective_request_count = int(plan.get("request_count") or 0)
    if session_request_count is not None:
        if type(session_request_count) is not int or session_request_count < 1:
            errors.append("共享 GPU 会话请求数量非法（须为正整数）。")
        elif session_request_count > aset.MAX_BATCH_REQUESTS:
            errors.append(
                f"共享 GPU 会话请求数量 {session_request_count} 超过上限 {aset.MAX_BATCH_REQUESTS}；"
                "请减少目标或拆分会话。")
        else:
            effective_request_count = int(session_request_count)
    try:
        model = _current_model(settings, allowed) if not aset_errors else {}
    except AupLaunchGuardBlocked as exc:
        errors.append(str(exc))
        model = {}
    capacity = _capacity(settings, model, effective_request_count, settings.get("aup_max_new_tokens"))
    if not focus_files or not effective_request_count:
        errors.append(
            "AUP 云端批量推理需要至少一个有效目标源码文件（focus_files）；空目标列表被拒绝，不会启动 GPU。")
    if plan.get("exceeds_limit") and session_request_count is None:
        errors.append(
            f"AUP 独立请求数量 {plan.get('request_count')} 超过上限 {aset.MAX_BATCH_REQUESTS}；"
            "请减少目标源码文件，或显式选择 aup_batch_mode=merged 合并为一条请求。")
    if capacity["output_blocked"] and effective_request_count:
        errors.append(capacity["warning"] or "请求数量或最大输出无效，已阻止启动。")
    # v3.5.5 问题一：账号级 GPU 启动安全守卫（持久化）。只读预检也必须反映该阻塞，不得仅凭云端只读结果放行。
    guard_status: dict[str, Any] = {"blocked": False, "entries": []}
    try:
        from . import gpu_launch_guard  # noqa: WPS433
        # v3.5.5 INDEP-01：只读预检前对账崩溃/重启遗留的已派发无终态尝试（fail-closed 写守卫）
        guard_status = gpu_launch_guard.paid_status("preflight")
    except Exception as exc:  # noqa: BLE001 - 守卫不可读时 fail-closed
        guard_status = {"blocked": True, "entries": [], "summary": f"guard_unavailable:{type(exc).__name__}",
                        "message": "GPU 启动安全守卫不可用，按 fail-closed 拒绝新的付费启动：" + str(exc)[:200],
                        "recovery_hint": ""}
    if guard_status.get("blocked"):
        errors.append(str(guard_status.get("message") or "账号级 GPU 启动安全守卫处于阻塞状态。")
                      + (" 恢复路径：" + str(guard_status.get("recovery_hint") or "") if guard_status.get("recovery_hint") else ""))
    # v3.5.5 问题四：普通单任务预检核对上下文容量（完整提示词 + 输出上限 vs 实际模型 max_total_tokens）
    context_capacity: dict[str, Any] | None = None
    if check_context_capacity and session_request_count is None and not errors and focus_files and effective_request_count:
        try:
            from . import runner_bridge as _bridge  # noqa: WPS433
            context_capacity = _bridge.check_aup_context_capacity(dict(payload), runs_dir)
        except Exception as exc:  # noqa: BLE001 - 无法核对时 fail-closed
            context_capacity = {"ok": False, "status": "blocked", "code": "context_capacity_check_failed",
                                "errors": [f"上下文容量核对异常：{type(exc).__name__}: {str(exc)[:200]}"],
                                "requests": {}}
        if not context_capacity.get("ok"):
            for item in (context_capacity.get("errors") or ["上下文容量预检未通过"])[:6]:
                errors.append("上下文容量预检未通过：" + str(item))
        else:
            warnings.extend(context_capacity.get("warnings") or [])
    ok = not errors
    result: dict[str, Any] = {
        "ok": ok, "errors": errors, "warnings": warnings,
        "mode": ready["mode"], "mock": ready["mock"],
        "token_configured": ready["token_configured"],
        "estimated_cost": None, "max_credits": settings.get("aup_max_credits"),
        "runtime_minutes": settings.get("aup_runtime_minutes"),
        "batch_mode": batch_mode,
        "request_count": effective_request_count,
        "session_request_count": session_request_count,
        "targets": list(plan.get("targets") or []),
        "request_plan": list(plan.get("requests") or []),
        "capacity": capacity,
        "gpu_launch_guard": {k: guard_status.get(k) for k in
                             ("blocked", "summary", "message", "recovery_hint", "state_file", "audit_file")},
        **({"context_capacity": context_capacity} if context_capacity is not None else {}),
        "rate_per_minute": None, "balance": None, "within_budget": None, "can_start": None,
        "reasons": [], "gpu": None, "existing_server": None, "connected": False,
        "display": {
            "estimated_cost": {"label": "预计费用（只读预检）", "value": None},
            "budget_occupied": {"label": "预算占用（本地账本上限）", "value": "提交后由后端账本保护，不超过积分上限"},
            "balance_change": {"label": "余额变化（任务前后观测）", "value": "未执行（未获取）"},
            "verified_settlement": {"label": "已核实结算（需账单/人工确认）", "value": "未核实"},
            "request_count": {"label": "请求数量（单轮批量）", "value": effective_request_count},
        },
        "note": "只读预检，未启动 GPU、未消耗积分。" + ("当前为本地 Mock 模拟，不代表真实云端。" if ready["mock"] else ""),
    }
    if capacity.get("warning"):
        result["capacity_warning"] = str(capacity["warning"])
    if probe is not None:
        result.update({
            "connected": probe["connected"], "rate_per_minute": probe["rate_per_minute"],
            "balance": probe["balance"], "estimated_cost": probe["estimated_cost"],
            "within_budget": probe["within_budget"], "can_start": probe["can_start"],
            "reasons": probe["reasons"], "gpu": probe["gpu"],
            "existing_server": probe["existing_server"],
        })
        if probe["error"]:
            errors.append(probe["error"])
        if probe.get("unsettled_jobs"):
            errors.append("存在未收尾的 AUP 本地任务（可能仍在运行或未确认关机），请先到“任务/云端记录”执行只读恢复检查，后端拒绝启动新任务。")
        if probe["connected"] and probe["existing_server"]:
            errors.append("AUP 账户已存在运行中的服务器实例；后端拒绝自动启动/抢占新实例，请先确认并停止已有实例。")
        if probe["connected"] and probe["within_budget"] is False:
            errors.append("积分上限不足以覆盖预计费用（within_budget=false），后端拒绝启动。")
        if probe["connected"] and probe["can_start"] is False:
            reason_labels = {
                "INSUFFICIENT_QUOTA": "账户余额/额度不足",
                "MINIMUM_BALANCE_NOT_MET": "账户余额低于云端最低启动门槛",
                "RATE_UNAVAILABLE": "云端费率不可用",
                "RESOURCE_UNAVAILABLE": "云端 GPU 资源不可用",
                "GPU_MODEL_UNAVAILABLE": "指定 GPU 型号当前不可用",
                "GPU_COUNT_MISMATCH": "可用 GPU 数量不匹配",
                "BUDGET_EXCEEDED": "预计费用超过积分上限/预算",
            }
            tagged = [
                f"{r}（{reason_labels[r]}）" if r in reason_labels else str(r)
                for r in (probe["reasons"] or [])
            ]
            errors.append("云端只读预检判定当前不可启动：" + "、".join(tagged))
        result["ok"] = not errors
        result["errors"] = errors
        cost = probe["estimated_cost"]
        result["display"]["estimated_cost"]["value"] = cost
        result["display"]["balance_change"]["value"] = "未执行（未获取）"
        if probe["connected"]:
            warnings.append("请确认预计费用与预算占用含义：预计费用为只读估算，预算占用为本地账本上限，两者都不是已核实结算；余额未变化不等于免费。")
    if result["ok"]:
        signed = dict(payload)
        if context_capacity is not None:
            signed["_approved_requests"] = approved_requests(context_capacity)
        fp = request_fingerprint(signed, runs_dir)
        result.update(issue_confirm_token(
            fp, estimated_cost=result.get("estimated_cost"),
            max_credits=result.get("max_credits"), runtime_minutes=result.get("runtime_minutes"),
            warnings=warnings))
        result["fingerprint"] = fp
    return result


# ---------------------------------------------------------------------------
# 平台侧运行记录 / 归属 / 单飞并发控制
# ---------------------------------------------------------------------------

_ACCOUNT_LOCK = threading.Lock()
_ACTIVE_RUN: dict[str, Any] = {
    "job_id": None, "aup_job_id": None, "started_at": None,
    "model_id": "", "model_name": "", "model_revision": "",
}


def legacy_owner_id() -> str:
    token = str(getattr(backend_config, "ACCESS_TOKEN", "") or "").strip()
    server_mode = bool(getattr(backend_config, "SERVER_MODE", False))
    material = token if (server_mode or token) else "local-trusted"
    return hashlib.sha256(f"utt-aup-owner:{material}".encode("utf-8")).hexdigest()[:16]


def owner_id() -> str:
    return hashlib.sha256((legacy_owner_id() + ":" + cloud_accounts.scope()).encode()).hexdigest()


def active_run() -> dict[str, Any] | None:
    with _ACCOUNT_LOCK:
        if _ACTIVE_RUN.get("job_id"):
            return dict(_ACTIVE_RUN)
    return None


def try_acquire_account(job_id: str, *, model_id: str = "", model_name: str = "",
                        model_revision: str = "") -> tuple[bool, dict[str, Any] | None]:
    with _ACCOUNT_LOCK:
        if _ACTIVE_RUN.get("job_id") and _ACTIVE_RUN.get("job_id") != job_id:
            return False, dict(_ACTIVE_RUN)
        same_job = _ACTIVE_RUN.get("job_id") == job_id
        _ACTIVE_RUN.update({
            "job_id": job_id,
            "aup_job_id": _ACTIVE_RUN.get("aup_job_id") if same_job else None,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "model_id": str(model_id or (_ACTIVE_RUN.get("model_id") if same_job else "") or ""),
            "model_name": str(model_name or (_ACTIVE_RUN.get("model_name") if same_job else "") or ""),
            "model_revision": str(model_revision or (_ACTIVE_RUN.get("model_revision") if same_job else "") or ""),
        })
        return True, None


def release_account(job_id: str | None = None) -> None:
    with _ACCOUNT_LOCK:
        if job_id is None or _ACTIVE_RUN.get("job_id") == job_id:
            _ACTIVE_RUN.update({"job_id": None, "aup_job_id": None, "started_at": None,
                                "model_id": "", "model_name": "", "model_revision": ""})


def _record_path(platform_job_id: str) -> Path:
    safe = "".join(ch for ch in str(platform_job_id) if ch.isalnum() or ch in "-_")[:80]
    if not safe or safe != platform_job_id:
        raise ValueError("无效的平台任务 ID")
    return cloud_accounts._safe(_runs_dir() / f"{safe}.json")


def save_run_record(record: Mapping[str, Any]) -> None:
    platform_job_id = str(record.get("platform_job_id") or "")
    if not platform_job_id:
        return
    path = _record_path(platform_job_id)
    try:
        from utt.storage import atomic_write_json  # noqa: WPS433
        atomic_write_json(path, dict(record))
    except Exception:  # noqa: BLE001
        try:
            path.write_text(json.dumps(dict(record), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass


def load_run_record(platform_job_id: str) -> dict[str, Any] | None:
    try:
        path = _record_path(platform_job_id)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("platform_job_id") == platform_job_id else None
    except Exception:  # noqa: BLE001
        return None


def update_run_record(platform_job_id: str, **updates: Any) -> dict[str, Any] | None:
    record = load_run_record(platform_job_id) or {"platform_job_id": platform_job_id}
    record.update(updates)
    record["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_run_record(record)
    return record


def list_run_records(owner: str | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    if strict:
        from .gpu_launch_guard import _records
        return [rec for rec in _records(_runs_dir(), "platform_job_id")
                if not owner or rec.get("owner_id") == owner]
    root = _runs_dir()
    items: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        if owner and data.get("owner_id") != owner:
            continue
        items.append(data)
    return items


def check_record_owner(record: Mapping[str, Any] | None) -> bool:
    if not record:
        return False
    expected = str(record.get("owner_id") or "")
    return bool(expected and expected == owner_id())


# ---------------------------------------------------------------------------
# 云端执行后端（供模板 AUPCloudProvider 调用）
# ---------------------------------------------------------------------------

_EVENT_STAGES: dict[str, str] = {
    "job_created": "AUP 云端任务已创建（本地账本已登记）",
    "preflight_start": "AUP 云端：提交前安全预检",
    "preflight_passed": "AUP 云端：安全预检通过",
    "start_request_sending": "AUP 云端：申请启动 GPU 服务器（预计费用受积分上限保护）",
    "start_request_resolved": "AUP 云端：GPU 服务器启动请求已返回",
    "start_request_ambiguous": "AUP 云端：启动请求结果不确定（等待受控确认，不盲目重发）",
    "server_ownership_acquired": "AUP 云端：服务器归属确认",
    "server_ready": "AUP 云端：GPU 服务器已就绪",
    "remote_dir_ready": "AUP 云端：远程任务目录已就绪",
    "kernel_started": "AUP 云端：内核已启动",
    "model_load_start": "AUP 云端：加载模型权重",
    "model_loaded": "AUP 云端：模型加载完成",
    "infer_starting": "AUP 云端：开始推理",
    "request_done": "AUP 云端：请求完成",
    "attempt_completed": "AUP 云端：推理尝试完成",
    "kernel_released": "AUP 云端：内核已释放",
    "server_stopped_confirmed": "AUP 云端：服务器已关闭并确认",
    "stop_failed_alert": "AUP 云端：关闭服务器失败（需人工确认）",
    "cleanup_stop_error": "AUP 云端：清理阶段关机出错（需人工确认）",
    "job_finalized": "AUP 云端：任务收尾",
    "cancel_requested": "AUP 云端：已请求取消，等待安全关机",
}

_ERROR_KIND_MAP = {
    "TOKEN_MISSING": "aup_token_missing",
    "TOKEN_INVALID": "aup_token_invalid",
    "AUTH_FAILED": "aup_auth_failed",
    "BUDGET_EXCEEDED": "aup_budget_exceeded",
    "RATE_CHANGED": "aup_rate_changed",
    "GPU_UNAVAILABLE": "aup_gpu_unavailable",
    "GPU_MISMATCH": "aup_gpu_unavailable",
    "GPU_NOT_FOUND": "aup_gpu_unavailable",
    "EXISTING_SERVER": "aup_existing_server",
    "SERVER_ALREADY_RUNNING": "aup_existing_server",
    "ACTIVE_JOB": "aup_active_job",
    "TASK_CANCELLED": "cancelled",
    "CANCELLED": "cancelled",
    "STOP_FAILED": "aup_stop_failed",
    "SERVER_STOP_FAILED": "aup_stop_failed",
    "MODEL_LOAD_ERROR": "aup_model_load_failed",
    "MODEL_DOWNLOAD_FAILED": "aup_model_download_failed",
    "CACHE_MISSING": "aup_cache_missing",
    "INFERENCE_TIMEOUT": "aup_inference_timeout",
    "INFERENCE_ERROR": "aup_inference_error",
    "KERNEL_START_FAILED": "aup_kernel_failed",
    "KERNEL_ERROR": "aup_kernel_failed",
    "WORKER_ERROR": "aup_worker_error",
    "GENERATION_ERROR": "aup_inference_error",
    "CUDA_OOM": "aup_inference_error",
    "INPUT_TOO_LONG": "aup_input_too_long",
    "INFERENCE_DEADLINE_REACHED": "aup_inference_timeout",
    "LOCAL_PERSISTENCE_ERROR": "aup_local_persistence",
    "START_TIMEOUT": "aup_start_timeout",
    "START_AMBIGUOUS": "aup_start_ambiguous",
    "RATE_LIMITED": "aup_rate_limited",
    "NETWORK_ERROR": "aup_network_error",
    "CONFIG_ERROR": "aup_config_error",
}


def error_kind_from_code(code: str | None) -> str:
    raw = str(code or "").strip().upper()
    if raw in _ERROR_KIND_MAP:
        return _ERROR_KIND_MAP[raw]
    return "aup_error"


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _batch_rows(env, requests, output_dir, sent):
    """Validate wire types before indexing. AUP hashes canonical JSON strings."""
    import math
    data = _envelope_data(env)
    partial = data.get("state") in ("PARTIAL", "COMPLETED_WITH_ERRORS", "CANCELLED", "STOP_FAILED")
    if type(env.get("ok")) is not bool or (not partial and (
            env["ok"] is not True or data.get("state") != "COMPLETED" or env.get("error"))):
        raise ValueError("invalid outcome")
    expected = {r.request_id for r in requests}
    if len(expected) != len(requests):
        raise ValueError("ambiguous input")
    seen = set()
    tables = ({}, {})
    for key, table, status in zip(("answers_path", "errors_path"), tables, ("ok", "error")):
        if not data.get(key):
            if sent is not None and key == "answers_path":
                raise ValueError("missing answer source")
            continue
        path = Path(data[key])
        allowed = [output_dir]
        job = env.get("job_id")
        if isinstance(job, str) and job and job not in (".", "..") and Path(job).name == job:
            allowed.append(_jobs_dir() / job)
        if (path.resolve() != path.absolute() or path.parent.resolve() not in
                [root.absolute() for root in allowed] or path.name != key.split("_")[0] + ".jsonl"):
            raise ValueError("unbound result")
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line, object_pairs_hook=_unique_fields)
                if not isinstance(row, dict):
                    raise ValueError("invalid row")
                rid = row.get("id")
                if type(rid) is not str or rid not in expected or rid in seen:
                    raise ValueError("ambiguous id")
                seen.add(rid)
                if sent is not None and (rid not in sent or row.get("request_sha256") != sent[rid]):
                    raise ValueError("request digest mismatch")
                if row.get("success", status == "ok") is not (status == "ok"):
                    raise ValueError("inconsistent success")
                if row.get("status") != status or row.get("ok", status == "ok") is not (status == "ok"):
                    raise ValueError("inconsistent status")
                if status == "ok":
                    text = row.get("text")
                    if type(text) is not str or not text.strip() or row.get("error") or row.get("error_code"):
                        raise ValueError("invalid answer")
                    digest = hashlib.sha256(json.dumps(text, ensure_ascii=False).encode()).hexdigest()
                    if row.get("text_sha256", digest if sent is None else None) != digest:
                        raise ValueError("digest mismatch")
                    for name in ("input_tokens", "output_tokens", "seconds", "tokens_per_second"):
                        value = row.get(name)
                        types = (int,) if name.endswith("_tokens") else (int, float)
                        if value is not None and (type(value) not in types or not math.isfinite(value) or value < 0):
                            raise ValueError("invalid usage")
                    if type(row.get("truncated", False)) is not bool:
                        raise ValueError("invalid truncation")
                table[rid] = row
    return tables


def _compute_attention(state: str, server: Mapping[str, Any] | None, alerts: Any = None) -> dict[str, Any]:
    """计算云端关机/所有权是否仍需人工处理；已确认停止且无告警时不得误报。"""
    srv = dict(server or {})
    alert_list = [a for a in alerts if isinstance(a, Mapping)] if isinstance(alerts, (list, tuple)) else []
    ownership = bool(srv.get("ownership_acquired"))
    stopped = srv.get("stopped")
    stop_alert = bool(srv.get("stop_alert"))
    start_ambiguous = bool(srv.get("start_ambiguous"))
    stop_attempts = srv.get("stop_attempts")
    raw_stop_error = srv.get("stop_error")
    if isinstance(raw_stop_error, Mapping):
        stop_error_text = str(raw_stop_error.get("message") or raw_stop_error.get("code") or "")
    else:
        stop_error_text = str(raw_stop_error or "")
    alert_types = {str(item.get("type") or "") for item in alert_list}
    reasons: list[str] = []
    if state == "STOP_FAILED" or stop_alert or "stop_failed" in alert_types:
        reasons.append("云端服务器关闭失败或未确认（STOP_FAILED / stop_alert）")
    if ownership and stopped is not True:
        reasons.append("任务已取得云端服务器所有权，但未确认服务器已停止")
    if "ownership_alert" in alert_types:
        reasons.append("检测到云端服务器所有权异常告警")
    if start_ambiguous and stopped is not True and not ownership:
        reasons.append("云端服务器启动请求结果不确定，可能已创建实例")
    if stopped is True and not stop_alert and "ownership_alert" not in alert_types and state != "STOP_FAILED":
        reasons = []
    required = bool(reasons)
    server_started_or_owned = bool(ownership or start_ambiguous or state == "STOP_FAILED")
    billing_risk = bool(required and (server_started_or_owned or stopped is not True))
    return {
        "required": required,
        "needs_attention": required,
        "kind": "aup_shutdown_unconfirmed" if required else "",
        "kind_label": "云端关机未确认（需人工处理）" if required else "",
        "severity": "danger" if required else "",
        "billing_risk": billing_risk,
        "manual_action_required": required,
        "server_started_or_owned": server_started_or_owned,
        "stop_confirmed": bool(stopped is True and not stop_alert and not required),
        "stop_attempts": stop_attempts,
        "last_stop_error": _safe_redact_text(stop_error_text, 300) if stop_error_text else "",
        "reasons": reasons,
        "message": (
            "AUP 云端服务器关闭失败或未确认：服务器可能仍在运行并持续消耗积分，需立即人工核实/处理；"
            "本地已生成的测试与报告已保留，但不能视为任务成功完成。"
            if required else ""
        ),
        "stage": "待人工处理：云端服务器关闭未确认" if required else "",
        "recovery_hint": (
            "请立即在“AUP 云端记录”执行只读恢复检查并确认服务器状态，必要时人工关机；"
            "不会自动重启，也不会自动重试关闭。"
            if required else ""
        ),
    }


def attention_for_summary(summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """从已保存的 AUP 摘要读取 attention；旧摘要缺少该字段时按同等规则重新推导。"""
    data = summary if isinstance(summary, Mapping) else {}
    existing = data.get("attention")
    if isinstance(existing, Mapping) and existing.get("required") is not None:
        return dict(existing)
    state = str(data.get("state") or "")
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    alerts = data.get("alerts") if isinstance(data.get("alerts"), (list, tuple)) else []
    return _compute_attention(state, server, alerts)


class AupContextCapacityError(RuntimeError):
    """v3.5.5 上下文容量预检未通过：在调用云端前拒绝（未启动 GPU、未产生费用、未截断内容）。"""


class AupLaunchGuardBlocked(RuntimeError):
    """v3.5.5 账号级 GPU 启动安全守卫阻塞：在调用云端前拒绝新的付费启动（未启动 GPU）。"""


def note_gpu_launch_outcome(summary: Mapping[str, Any] | None, *, scope: str, platform_job_id: str = "",
                            aup_job_id: str = "", reserved_upper_bound: Any = 0.0,
                            fallback_needs_attention: bool | None = None,
                            error: str = "", extra_detail: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """把一次 AUP 尝试的终态摘要写入账号级 GPU 启动安全守卫（执行层/编排层共用；离线持久化）。"""
    try:
        from . import gpu_launch_guard  # noqa: WPS433
        return gpu_launch_guard.record_launch_outcome(
            summary, scope=scope, platform_job_id=platform_job_id, aup_job_id=aup_job_id,
            reserved_upper_bound=reserved_upper_bound, fallback_needs_attention=fallback_needs_attention,
            error=error, extra_detail=extra_detail)
    except Exception as exc:  # noqa: BLE001
        gpu_launch_guard.latch_failure(scope=scope, platform_job_id=platform_job_id)
        return {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}


def recovery_hint(state: str, code: str, stats=None) -> str:
    if state == "STOP_FAILED" or code.upper().startswith("STOP"):
        return "关闭云端服务器失败或未确认：请立即在“AUP 云端记录”执行只读恢复检查并确认服务器状态，必要时人工关机。不会自动重启。"
    if state == "PARTIAL":
        counts = stats if isinstance(stats, Mapping) else {}
        ok = counts.get("ok")
        if type(ok) is int and ok > 0:
            return f"云端已返回 {ok} 条成功结果，请核对测试文件接受情况。未完成请求不会自动重试。"
        if type(ok) is int and ok == 0:
            if (counts.get("pending") == counts.get("total") and counts.get("pending")
                    and counts.get("inference_seconds") == 0 and "DEADLINE" in code.upper()):
                return "全部请求均未开始生成。请降低每条最大输出或增加运行时间后重新预检，不会自动重试。"
            return "没有成功的推理结果，请核对剩余时间和请求明细，不会自动重试。"
        return "请核对已返回的请求及文件记录，未完成请求不会自动重试。"
    if state == "CANCELLED":
        return "任务已取消并尝试安全关机；浏览器可关闭，后端与 AUP 模块会继续执行受控关机。"
    return "可在“AUP 云端记录”查看任务摘要与只读恢复检查。"


class BatchDispatch:
    """One reservation, transferred to a single paid call after local checks.

    Only a cooperating executor can prove it is still in local validation. If an
    opaque executor returns or fails without this handshake, keep the charge
    pending for reconciliation, including when the response was lost.
    """
    def __init__(self, record: Callable[[], None]):
        self._record = record
        self.checking = False
        self.dispatched = False
        self._backend: AupRunBackend | None = None

    def bind(self, backend: AupRunBackend) -> BatchDispatch:
        self._backend = backend
        backend.batch_dispatch = self
        return self

    def generate_batch(self, requests: list[Any], **kwargs: Any) -> list[Any]:
        if self._backend is None or self.dispatched:
            raise RuntimeError("付费任务缺少可用的预留。")
        return self.invoke(self._backend.generate_batch, requests, **kwargs)

    def invoke(self, executor: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        self.checking = False
        try:
            return executor(*args, **kwargs)
        finally:
            if not self.checking and not self.dispatched:
                self.commit()

    def commit(self) -> None:
        if self.dispatched:
            raise RuntimeError("同一笔预留不得重复派发。")
        self._record()
        self.dispatched = True

    def finish_local(self, platform_job_id: str) -> None:
        """A local 'running' record must not look like a lost launch on restart."""
        if not self.checking or self.dispatched or not platform_job_id:
            return
        record = load_run_record(platform_job_id)
        if record and not record.get("aup_job_id"):
            record.update(status="cancelled" if record.get("status") == "cancelled" else "failed",
                          stage="本地校验未通过，未启动云端任务", needs_attention=False,
                          summary={"state": "NOT_STARTED", "shutdown": {
                              "server_started": False, "ownership_acquired": False}})
            save_run_record(record)


class AupRunBackend:
    """单次平台任务内受控调用 AUP run_batch(execute=True) 的后端执行器。"""

    def __init__(self, settings: Mapping[str, Any], *, platform_job_id: str, log: Callable[[str], None],
                 set_stage: Callable[[str], None], output_dir: str | None = None):
        self.settings = dict(settings or {})
        self.platform_job_id = platform_job_id
        self.log = log
        self.set_stage = set_stage
        self.output_dir = output_dir
        self.owner = owner_id()
        self.aup_job_id: str | None = None
        self.events: list[dict[str, Any]] = []
        self.last_event: dict[str, Any] | None = None
        self.envelope: dict[str, Any] | None = None
        self._event_lock = threading.Lock()
        self._cancel_sent = False
        self._client = None
        self.last_stats: dict[str, Any] = {}
        self.last_summary: dict[str, Any] = {}
        self.attention: dict[str, Any] = {}
        # v3.5.5：标记是否已真正进入云端调用（用于异常时区分“未启动”与“启动状态未知”）
        self.cloud_call_started: bool = False
        self.batch_dispatch: BatchDispatch | None = None

    # -- 进度事件 -----------------------------------------------------------
    def _on_progress(self, event: Mapping[str, Any] | None) -> None:
        if not isinstance(event, Mapping):
            return
        safe = {}
        for key, value in event.items():
            if isinstance(value, str):
                safe[key] = _safe_redact_text(value, 500)
            elif isinstance(value, (int, float, bool)) or value is None:
                safe[key] = value
            elif isinstance(value, (dict, list)):
                try:
                    safe[key] = json.loads(_safe_redact_text(json.dumps(value, ensure_ascii=False, default=str), 1000))
                except Exception:  # noqa: BLE001
                    pass
        etype = str(safe.get("type") or "event")
        name = str(safe.get("event") or "")
        job_id = str(safe.get("job_id") or safe.get("job_id") or "")
        if job_id and not self.aup_job_id:
            self.aup_job_id = job_id
            with _ACCOUNT_LOCK:
                if _ACTIVE_RUN.get("job_id") == self.platform_job_id:
                    _ACTIVE_RUN["aup_job_id"] = job_id
        stage = _EVENT_STAGES.get(name)
        with self._event_lock:
            self.events.append({"t": datetime.now().strftime("%H:%M:%S"), "type": etype, "event": name,
                                "job_id": job_id, "detail": {k: v for k, v in safe.items() if k not in {"type", "event", "job_id"}}})
            if len(self.events) > 400:
                self.events = self.events[-400:]
            self.last_event = {"type": etype, "event": name, "job_id": job_id}
        if stage:
            try:
                self.set_stage(stage)
            except Exception:  # noqa: BLE001
                pass
        if etype == "worker":
            if name == "request_done":
                self.log(f"AUP 云端请求 {safe.get('id', '')} 完成：status={safe.get('status', '')} "
                         f"输出 token={safe.get('output_tokens', '未获取')}")
            elif name == "model_loaded":
                self.log(f"AUP 云端模型加载完成，耗时 {safe.get('load_seconds', '未获取')} 秒")
            elif name in {"model_load_error", "worker_error", "deadline_reached", "cancelled"}:
                self.log(f"AUP 云端 worker 事件：{name} {safe.get('error', '') or ''}".strip())
        elif name in {"stop_failed_alert", "cleanup_stop_error", "start_request_ambiguous", "preflight_failed", "start_rejected",
                      "server_ownership_acquired", "server_ready", "server_stopped_confirmed"}:
            self.log(f"AUP 云端事件：{name}")
        try:
            record = load_run_record(self.platform_job_id) or {}
            record.update({
                "platform_job_id": self.platform_job_id, "owner_id": self.owner, "mode": runtime_mode(),
                "aup_job_id": self.aup_job_id or record.get("aup_job_id"),
                "status": record.get("status") or "running",
                "stage": stage or record.get("stage") or "AUP 云端执行中",
                "last_event": self.last_event,
                "events": self.events[-120:],
            })
            save_run_record(record)
        except Exception:  # noqa: BLE001
            pass

    # -- 上下文容量最终复核（v3.5.5） --------------------------------------
    def _assert_context_capacity(self, requests: list[Any]) -> None:
        """调用云端前的上下文容量最终校验：实际请求提示词 + 已解析运行时配置；超限直接拒绝（不截断）。"""
        from . import context_capacity as cc  # noqa: WPS433
        from utt import gpu_session as gs  # noqa: WPS433
        budget = cc.resolve_context_budget(self.settings)
        problems: list[str] = []
        for req in requests:
            prompt = str(getattr(req, "prompt", "") or "")
            max_new = int(getattr(req, "max_tokens", 0) or self.settings.get("aup_max_new_tokens") or 4096)
            est = gs.estimate_prompt_tokens_from_chars(len(prompt))
            exact_tokens = None
            count_method = "estimate_chars_ratio"
            try:
                exact = cc.count_input_tokens_exact(prompt, self.settings, budget)
            except Exception:  # noqa: BLE001
                exact = None
            if isinstance(exact, Mapping):
                if exact.get("available"):
                    exact_tokens = int(exact.get("exact_input_tokens"))
                    count_method = str(exact.get("count_method") or "exact_local_tokenizer")
                elif exact.get("error"):
                    count_method = "estimate_chars_ratio(local_tokenizer_failed)"
            try:
                cons = gs.estimate_prompt_tokens_conservative(prompt)
            except Exception:  # noqa: BLE001
                cons = {"conservative_input_tokens": None}
            cap = gs.evaluate_context_capacity(
                estimated_input_tokens=est.get("estimated_input_tokens"),
                max_new_tokens=max_new, budget_raw=budget, prompt_chars=len(prompt),
                exact_input_tokens=exact_tokens, count_method=count_method,
                conservative_input_tokens=cons.get("conservative_input_tokens"))
            if cap.get("blocking"):
                problems.append(f"{getattr(req, 'request_id', '')}: {cap.get('message') or cap.get('code')}")
        if problems:
            raise AupContextCapacityError(
                "上下文容量预检未通过（未启动云端 GPU、未产生费用；未截断任何内容）："
                + "；".join(problems[:4])[:900])

    # -- 执行 ---------------------------------------------------------------
    def _write_input(self, requests: list[Any], context: Mapping[str, Any] | None) -> Path:
        run_dir = _runs_dir() / self.platform_job_id
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "requests.jsonl"
        seen: set[str] = set()
        lines: list[str] = []
        self._sent_digests = {}
        for req in requests:
            rid = getattr(req, "request_id", "")
            if type(rid) is not str or not rid.strip() or rid in seen:
                raise ValueError(f"AUP 请求 ID 必须存在且唯一：{rid!r}")
            seen.add(rid)
            prompt = str(getattr(req, "prompt", "") or "")
            row = {
                "id": rid,
                "messages": [{"role": "user", "content": prompt}],
                "max_new_tokens": int(getattr(req, "max_tokens", 0) or self.settings.get("aup_max_new_tokens") or 4096),
            }
            canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            self._sent_digests[rid] = hashlib.sha256(canonical.encode()).hexdigest()
            lines.append(json.dumps(row, ensure_ascii=False))
        from utt.storage import atomic_write_bytes  # noqa: WPS433
        atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"))
        return path

    def generate_batch(self, requests: list[Any], *, progress=None, cancel_check=None,
                       context: Mapping[str, Any] | None = None) -> list[Any]:
        """执行批量推理并返回与输入请求一一对应的模板 ModelResult 列表。"""
        if self.batch_dispatch is not None:
            self.batch_dispatch.checking = True
        from utt import cancel as utt_cancel  # noqa: WPS433
        from utt.model_providers import ModelResult  # noqa: WPS433

        context = dict(context or {})
        requests = list(requests)
        if not requests:
            return []
        # v3.5.5 问题一：实际调用云端前的安全守卫复核（手动单次/独立/会话路径共用同一入口）
        try:
            from . import gpu_launch_guard  # noqa: WPS433
            # v3.5.5 INDEP-01：实际云端调用前对账崩溃/重启遗留的已派发无终态尝试（活动批次/活动账户锁不会被误报）
            guard_status = gpu_launch_guard.paid_status("generate_batch")
        except Exception as exc:  # noqa: BLE001 - 守卫不可读时 fail-closed
            raise AupLaunchGuardBlocked(
                "GPU 启动安全守卫不可用，按 fail-closed 拒绝新的付费启动：" + _safe_redact_text(str(exc), 200)) from exc
        if guard_status.get("blocked"):
            raise AupLaunchGuardBlocked(
                str(guard_status.get("message") or "账号级 GPU 启动安全守卫处于阻塞状态。")
                + (" 恢复路径：" + str(guard_status.get("recovery_hint") or "") if guard_status.get("recovery_hint") else ""))
        # v3.5.5 问题四：调用云端前最后一次上下文容量复核（实际请求提示词 + 已解析运行时配置；不截断）
        if "_approved_requests" in self.settings:
            _check_dispatch_scope(self.settings["_approved_requests"], requests)
        self._assert_context_capacity(requests)
        check_launch_limits(self.settings, requests)
        check_cancel = cancel_check or utt_cancel.check_cancelled
        input_path = self._write_input(requests, context)
        aup_output_dir = _runs_dir() / self.platform_job_id / "out"
        aup_output_dir.mkdir(parents=True, exist_ok=True)
        # AUP 的 output_dir 必须是空目录（存放 answers.jsonl / run_report.* 等原始云端结果）；
        # 实验结果由后端另行写入 aup_execution.json，避免与已存在实验产物冲突。
        experiment_output_dir = Path(str(context.get("output_dir") or "")) if context.get("output_dir") else None
        started_at = time.time()
        save_run_record({
            "platform_job_id": self.platform_job_id, "owner_id": self.owner, "mode": runtime_mode(),
            "status": "running", "stage": "AUP 云端任务准备中",
            "experiment_output_dir": str(experiment_output_dir or ""), "aup_output_dir": str(aup_output_dir),
            "request_ids": [getattr(r, "request_id", "") for r in requests],
            "aup_job_id": None, "started_at": datetime.fromtimestamp(started_at).isoformat(timespec="seconds"),
            "events": [], "last_event": None,
        })
        self.log(f"AUP 云端批量推理：请求 {len(requests)} 条，积分上限 {self.settings.get('aup_max_credits')}，"
                 f"运行时间 {self.settings.get('aup_runtime_minutes')} 分钟，自动关机开启，自动重启关闭")
        if runtime_mode() == "mock":
            self.log("当前为本地 Mock 模拟模式（仅 127.0.0.1 回环，无真实积分消耗）")
        allow_model_download = bool(self.settings.get("aup_allow_model_download"))
        if runtime_mode() == "live":
            aset = _aup_settings()
            dyn_name = str(self.settings.get("aup_model_name") or aset.VERIFIED_MODEL_NAME)
            dyn_rev = str(self.settings.get("aup_model_revision") or aset.VERIFIED_MODEL_REVISION).lower()
            dyn_dtype = str(self.settings.get("aup_dtype") or aset.VERIFIED_DTYPE).lower()
            _snap_sel = self.settings.get("aup_model_snapshot") if isinstance(self.settings.get("aup_model_snapshot"), Mapping) else {}
            _model_src = str(self.settings.get("aup_model_source") or "").strip().lower()
            _model_mid = str(self.settings.get("aup_model_id") or "").strip()
            is_dynamic_selected = (
                _model_src in {"cloud_model_registry", "registry", "dynamic", "aup_registry_verified"}
                or bool(_model_mid)
                or str(_snap_sel.get("source") or "") == "cloud_model_registry")
            is_legacy_model = (dyn_name == aset.VERIFIED_MODEL_NAME
                               and dyn_rev == aset.VERIFIED_MODEL_REVISION.lower()
                               and dyn_dtype == aset.VERIFIED_DTYPE.lower()
                               and not is_dynamic_selected)
            if not is_legacy_model:
                # 动态登记模型（含与历史基线同仓库/revision/精度但显式动态选择的模型）只能读取受管缓存中
                # 已校验的权重；禁止由任务路径触发未经校验的远程下载。
                allow_model_download = False
        holder: dict[str, Any] = {}
        box: "queue.Queue[dict[str, Any]]" = queue.Queue()

        def worker() -> None:
            client = None
            try:
                client = make_client(self.settings, progress_callback=self._on_progress)
                client.launch_guard = lambda: gpu_launch_guard.paid_status("inference_pre_post")
                self._client = client
                cache_strategy = str(self.settings.get("aup_cache_strategy") or "reuse").strip().lower()
                if cache_strategy == "no_reuse":
                    # 仅在本会话实例上禁用历史答案复用（不修改 vendored 源码/全局状态）。
                    client._collect_reused = lambda *_a, **_k: ([], [], [], [])  # noqa: SLF001
                credits = float(self.settings.get("aup_max_credits", _aup_settings().DEFAULT_MAX_CREDITS))
                run_batch = client.run_batch
                if self.batch_dispatch is not None:
                    self.batch_dispatch.commit()
                self.cloud_call_started = True
                env = run_batch(
                    input_path, credits,
                    execute=True,
                    allow_model_download=allow_model_download,
                    allow_dependency_install=False,
                    output_dir=aup_output_dir,
                )
                holder["client"] = client
                if type(env) is not dict or type(env.get("data")) is not dict:
                    env = {"ok": False, "data": {}, "error": {"code": "INVALID_RESPONSE", "message": "云端响应结构异常。"}}
                box.put(env)
            except Exception as exc:  # noqa: BLE001
                holder["exc"] = exc
                box.put({"ok": False, "command": "run", "job_id": None, "data": {},
                         "error": {"code": type(exc).__name__, "message": _safe_redact_text(str(exc), 400)}})
            finally:
                if client is not None and "client" not in holder:
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass

        thread = threading.Thread(target=worker, name=f"aup-run-{self.platform_job_id}", daemon=True)
        thread.start()
        env: dict[str, Any] | None = None
        cancel_requested = False
        while True:
            try:
                env = box.get_nowait()
                break
            except queue.Empty:
                pass
            if not cancel_requested:
                try:
                    check_cancel()
                except utt_cancel.CancelledError:
                    cancel_requested = True
                except Exception:  # noqa: BLE001
                    pass
            if cancel_requested and not self._cancel_sent:
                target_job = self.aup_job_id or holder.get("job_id")
                if target_job:
                    self._cancel_sent = True
                    cancel_job_id = target_job

                    def send_cancel(client=holder.get("client"), jid=cancel_job_id) -> None:
                        try:
                            if client is None:
                                client = getattr(self, "_client", None)
                            if client is not None:
                                res = client.cancel_task(jid)
                                self.log(("AUP 取消请求已写入：" if res.get("ok") is True else "AUP 取消请求返回：")
                                         + str((res.get("data") or {}).get("state") or (res.get("error") or {}).get("code") or ""))
                        except Exception as exc:  # noqa: BLE001
                            self.log(f"AUP 取消请求发送失败（仍等待安全关机）：{_safe_redact_text(exc, 200)}")

                    threading.Thread(target=send_cancel, name="aup-cancel", daemon=True).start()
                    try:
                        self.set_stage("取消请求中（等待 AUP 云端安全关机）")
                    except Exception:  # noqa: BLE001
                        pass
                    self.log("收到取消请求：已通知 AUP 云端取消并等待安全关机，不自动重启")
            time.sleep(0.05)
        try:
            thread.join(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        if self.batch_dispatch is not None and not self.batch_dispatch.dispatched:
            # Client construction and the ledger write both precede run_batch.
            # Do not convert these local failures into an unknown cloud outcome.
            raise holder.get("exc") or RuntimeError("AUP 客户端在派发前终止。")
        self.envelope = env or {}
        try:
            client = holder.get("client")
            if client is not None:
                client.close()
        except Exception:  # noqa: BLE001
            pass
        task_error = _safe_error(env or {})
        integrity_failure: dict[str, Any] | None = None
        if str(task_error.get("code") or "").strip():
            try:
                from . import cloud_model_service  # noqa: WPS433
                raw_snap = self.settings.get("aup_model_snapshot")
                snap = raw_snap if isinstance(raw_snap, Mapping) else {}
                integrity_failure = cloud_model_service.note_task_integrity_failure(
                    snap, str(task_error.get("code") or ""), str(task_error.get("message") or ""),
                    execution_environment=str(snap.get("execution_environment") or ""),
                    offline_substitute=(snap.get("offline_substitute")
                                        if "offline_substitute" in snap else None),
                    simulated=(snap.get("simulated") if "simulated" in snap else None),
                )
                if integrity_failure.get("handled"):
                    self.log("模型完整性校验失败（" + str(integrity_failure.get("error_code") or "") +
                             "）：已拒绝加载/推理并使缓存与验证状态失效，请在云端模型管理中重新下载并重新验证。")
            except Exception as exc:  # noqa: BLE001
                self.log("记录模型完整性失败状态时出现异常：" + _safe_redact_text(exc, 200))
        summary_output_dir = experiment_output_dir or aup_output_dir
        results = self._normalize_results(env or {}, requests, aup_output_dir, started_at, ModelResult)
        state = str(_envelope_data(env).get("state") or "")
        final_ok = (env or {}).get("ok") is True and state == "COMPLETED" and all(r.ok for r in results)
        if not final_ok:
            env["ok"] = False
            if not env.get("error"):
                failure = next((r for r in results if not r.ok), None)
                env["error"] = {"code": failure.error_kind if failure else "AUP_NOT_COMPLETED",
                                "message": failure.error_message if failure else "云端任务未完整成功。"}
        summary = self._summary(env or {}, results, aup_output_dir)
        if integrity_failure is not None and integrity_failure.get("handled"):
            summary["integrity_failure"] = integrity_failure
        attention = attention_for_summary(summary)
        needs_attention = bool(attention.get("required"))
        self.last_summary = summary
        self.attention = attention
        # v3.5.5 问题一：按终态摘要持久化账号级 GPU 启动安全守卫（关机失败/未确认/状态未知 → 阻塞后续付费启动）
        try:
            from . import gpu_launch_guard  # noqa: WPS433
            gpu_launch_guard.record_launch_outcome(
                summary, scope="aup_run_backend", platform_job_id=self.platform_job_id,
                aup_job_id=str((env or {}).get("job_id") or self.aup_job_id or ""),
                reserved_upper_bound=self.settings.get("aup_max_credits") or 0.0,
                extra_detail={"mode": runtime_mode(), "request_count": len(requests),
                              "cancel_requested": bool(cancel_requested)})
        except Exception as exc:  # noqa: BLE001
            gpu_launch_guard.latch_failure(scope="aup_run_backend", platform_job_id=self.platform_job_id)
            needs_attention = True
            try:
                self.log("GPU 启动安全守卫状态写入失败（请人工核对云端实例/关机状态）：" + _safe_redact_text(str(exc), 200))
            except Exception:  # noqa: BLE001
                pass
        record = load_run_record(self.platform_job_id) or {}
        if needs_attention:
            record_status = "needs_attention"
            record_stage = attention.get("stage") or "待人工处理：云端服务器关闭未确认"
        elif cancel_requested or state == "CANCELLED":
            record_status = "cancelled"
            record_stage = _EVENT_STAGES.get(str((self.last_event or {}).get("event") or ""), "") or "已取消"
        elif final_ok:
            record_status = "completed"
            record_stage = _EVENT_STAGES.get(str((self.last_event or {}).get("event") or ""), "") or "已完成"
        else:
            record_status = "failed"
            record_stage = _EVENT_STAGES.get(str((self.last_event or {}).get("event") or ""), "") or "失败"
        record_error = ""
        if needs_attention:
            record_error = str(attention.get("message") or "")
        elif not final_ok:
            record_error = str((summary.get("error") or {}).get("message") or "")
        record.update({
            "platform_job_id": self.platform_job_id, "owner_id": self.owner, "mode": runtime_mode(),
            "aup_job_id": (env or {}).get("job_id") or self.aup_job_id,
            "status": record_status,
            "aup_state": state, "ok": final_ok,
            "stage": record_stage,
            "experiment_output_dir": str(experiment_output_dir or ""), "aup_output_dir": str(aup_output_dir),
            "summary": summary,
            "attention": attention, "needs_attention": needs_attention,
            "shutdown": summary.get("shutdown") or {},
            "error": record_error,
            "events": self.events[-200:], "finished_at": datetime.now().isoformat(timespec="seconds"),
        })
        save_run_record(record)
        try:
            from utt.storage import atomic_write_json  # noqa: WPS433
            (summary_output_dir).mkdir(parents=True, exist_ok=True)
            atomic_write_json(summary_output_dir / "aup_execution.json", summary)
        except Exception:  # noqa: BLE001
            pass
        if needs_attention:
            try:
                self.log(str(attention.get("message") or "AUP 云端服务器关闭未确认，需人工处理。"))
            except Exception:  # noqa: BLE001
                pass
        return results

    # -- 结果整理 -----------------------------------------------------------
    def _normalize_results(self, env: Mapping[str, Any], requests: list[Any], output_dir: Path,
                           started_at: float, ModelResult) -> list[Any]:
        data = _envelope_data(env)
        err_info = _safe_error(env)
        try:
            job = env.get("job_id", self.aup_job_id)
            if (self.aup_job_id and job != self.aup_job_id) or data.get("job_id", job) != job:
                raise ValueError("job mismatch")
            answers, error_rows = _batch_rows(env, requests, output_dir, getattr(self, "_sent_digests", None))
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            self.last_stats = {}
            reason = err_info.get("code")
            return [ModelResult(request_id=req.request_id, ok=False,
                                error_kind=error_kind_from_code(reason) if reason else "aup_invalid_response",
                                error_message=err_info.get("message") or "云端响应或结果归属校验失败。")
                    for req in requests]
        state = str(data.get("state") or "")
        server = data.get("server") if isinstance(data.get("server"), dict) else {}
        stats = (data.get("results") or {}).get("stats") if isinstance(data.get("results"), dict) else {}
        reuse_info = data.get("reuse") if isinstance(data.get("reuse"), dict) else {}
        reused_ids = {str(x) for x in (reuse_info.get("ids") or []) if str(x)}
        cache_mode_env = str(((data.get("environment") or {}).get("cache_mode") if isinstance(data.get("environment"), dict) else "") or "")
        results: list[Any] = []
        for req in requests:
            rid = str(req.request_id)
            metadata = dict(getattr(req, "metadata", None) or {})
            base_extra: dict[str, Any] = {
                "target": str(metadata.get("target") or ""),
                "targets": list(metadata.get("targets") or ([metadata.get("target")] if metadata.get("target") else [])),
                "prompt_sha256": str(metadata.get("prompt_sha256") or ""),
                "request_index": metadata.get("request_index"),
                "batch_mode": str(metadata.get("batch_mode") or ""),
                "reused": rid in reused_ids,
            }
            rec = answers.get(rid)
            extra: dict[str, Any] = {
                "call_id": f"aup-{self.platform_job_id}-{rid}", "aup_job_id": env.get("job_id") or self.aup_job_id,
                "provider": "aup_cloud", "aup_state": state, "request_id": rid,
                **base_extra,
            }
            if rec is not None and rec["status"] == "ok":
                text = str(rec.get("text") or "")
                usage = {
                    "prompt_tokens": rec.get("input_tokens"),
                    "completion_tokens": rec.get("output_tokens"),
                    "total_tokens": (int(rec.get("input_tokens") or 0) + int(rec.get("output_tokens") or 0))
                    if rec.get("input_tokens") is not None or rec.get("output_tokens") is not None else None,
                    "tokens_per_second": rec.get("tokens_per_second"),
                    "seconds": rec.get("seconds"),
                }
                if usage["total_tokens"] is None:
                    usage.pop("total_tokens")
                extra.update({
                    "finish_reason": rec.get("finish"), "truncated": bool(rec.get("truncated")),
                    "model": rec.get("model"), "dtype": rec.get("dtype"), "gpu": rec.get("gpu"),
                    "cache_mode": rec.get("cache_mode") or cache_mode_env or "",
                    "output_sha256": str(rec.get("text_sha256") or hashlib.sha256(text.encode("utf-8")).hexdigest()),
                    "chars": len(text),
                })
                results.append(ModelResult(
                    request_id=rid, ok=True, text=text, error_kind="", error_message="",
                    usage=usage, latency_seconds=float(rec.get("seconds") or 0.0), extra=extra))
                continue
            err_rec = error_rows.get(rid)
            if rec is not None and str(rec.get("status") or "") == "error":
                err_rec = err_rec or rec
            if err_rec is not None:
                code = str(err_rec.get("error_code") or err_rec.get("code") or "AUP_REQUEST_ERROR")
                message = _safe_redact_text(err_rec.get("error") or err_rec.get("message") or f"AUP 云端请求失败：{code}", 400)
                err_extra = {**extra, "error_code": code,
                             "recovery_hint": self._recovery_hint(state, code, stats)}
                results.append(ModelResult(
                    request_id=rid, ok=False, text="", error_kind=error_kind_from_code(code),
                    error_message=message, usage={}, latency_seconds=0.0,
                    extra=err_extra))
                continue
            # 无逐条结果：归因于任务级错误/取消/部分失败
            code = err_info.get("code") or ("TASK_CANCELLED" if state == "CANCELLED" else "")
            kind = error_kind_from_code(code) if code else "aup_missing_result"
            if state == "CANCELLED" or kind == "cancelled":
                kind = "cancelled"
            base_msg = err_info.get("message") or {
                "CANCELLED": "AUP 云端任务已被取消，已完成的部分结果已保留。",
                "PARTIAL": "该请求未返回结果，请核对云端运行记录。",
                "COMPLETED_WITH_ERRORS": "AUP 云端任务完成但该请求未返回结果。",
                "STOP_FAILED": "AUP 云端任务未正常收尾（关闭服务器可能失败，需人工确认），该请求未返回结果。",
            }.get(state, "AUP 云端任务未返回该请求的结果（可能失败/取消/超时）。")
            if state == "PARTIAL" and any(isinstance(a, Mapping) and a.get("manifest_status") == "deadline"
                                           for a in (data.get("attempts") or [])):
                code = "DEADLINE"
            if state == "PARTIAL" or (state == "COMPLETED_WITH_ERRORS" and not code):
                kind = "aup_partial_failure"
            results.append(ModelResult(
                request_id=rid, ok=False, text="", error_kind=kind, error_message=_safe_redact_text(base_msg, 400),
                usage={}, latency_seconds=max(0.0, time.time() - started_at),
                extra={**extra, "ambiguous": bool(server.get("start_ambiguous")),
                       "recovery_hint": self._recovery_hint(state, code or "", stats)}))
        self.last_stats = stats if isinstance(stats, dict) else {}
        return results

    _recovery_hint = staticmethod(recovery_hint)

    def _summary(self, env: Mapping[str, Any], results: list[Any], output_dir: Path) -> dict[str, Any]:
        data = _envelope_data(env)
        server = data.get("server") if isinstance(data.get("server"), dict) else {}
        quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}
        attempts = []
        for a in (data.get("attempts") or []):
            if not isinstance(a, Mapping):
                continue
            timed = utt_aup_timing.normalize_attempt_timing(a)
            attempts.append({
                "attempt_id": a.get("attempt_id"), "request_count": a.get("request_count"),
                "client_outcome": a.get("client_outcome"), "manifest_status": a.get("manifest_status"),
                "ok_count": a.get("ok_count"), "error_count": a.get("error_count"),
                "cache_mode": timed.get("cache_mode"),
                "load_seconds": timed.get("load_seconds"),
                "gpu_device": timed.get("gpu_device"),
                "model_load_seconds": timed.get("model_load_seconds"),
                "load_seconds_state": timed.get("load_seconds_state"),
                "load_seconds_source": timed.get("load_seconds_source"),
                "load_seconds_conflict": timed.get("load_seconds_conflict", False),
                "load_seconds_conflicting_values": timed.get("load_seconds_conflicting_values") or [],
                "load_seconds_raw_sources": timed.get("load_seconds_raw_sources") or [],
                "inference_seconds_total": timed.get("inference_seconds_total"),
                "inference_seconds_total_source": timed.get("inference_seconds_total_source"),
                "environment_setup_seconds": timed.get("environment_setup_seconds"),
                "environment_setup_seconds_source": timed.get("environment_setup_seconds_source"),
                "model_download_seconds": timed.get("model_download_seconds"),
                "model_download_seconds_source": timed.get("model_download_seconds_source"),
                "file_transfer_seconds": timed.get("file_transfer_seconds"),
                "file_transfer_seconds_source": timed.get("file_transfer_seconds_source"),
                "manifest_elapsed_seconds": timed.get("manifest_elapsed_seconds"),
                "timing_schema": timed.get("timing_schema"),
            })
        request_results = []
        for r in results:
            extra = dict(getattr(r, "extra", None) or {})
            record = {"id": r.request_id, "status": "ok" if r.ok else "error",
                      "error_kind": r.error_kind, "error": r.error_message,
                      "target": str(extra.get("target") or ""),
                      "targets": list(extra.get("targets") or []),
                      "request_index": extra.get("request_index"),
                      "prompt_sha256": str(extra.get("prompt_sha256") or ""),
                      "output_sha256": str(extra.get("output_sha256") or ""),
                      "reused": bool(extra.get("reused")),
                      "recovery_hint": str(extra.get("recovery_hint") or "")}
            if r.ok:
                record.update({
                    "input_tokens": r.usage.get("prompt_tokens"), "output_tokens": r.usage.get("completion_tokens"),
                    "seconds": r.usage.get("seconds"), "tokens_per_second": r.usage.get("tokens_per_second"),
                    "finish": extra.get("finish_reason"), "truncated": extra.get("truncated"),
                    "chars": extra.get("chars") if extra.get("chars") is not None else len(r.text or ""),
                    "cache_mode": extra.get("cache_mode") or "",
                })
            request_results.append(record)
        state = str(data.get("state") or "")
        err = _safe_error(env)
        ownership = bool(server.get("ownership_acquired"))
        stopped = server.get("stopped")
        stop_alert = bool(server.get("stop_alert"))
        stop_attempts = server.get("stop_attempts")
        start_ambiguous = bool(server.get("start_ambiguous"))
        raw_stop_err = server.get("stop_error")
        stop_err_text = _safe_redact_text(
            raw_stop_err if isinstance(raw_stop_err, str)
            else (json.dumps(raw_stop_err, ensure_ascii=False, default=str) if raw_stop_err else ""), 300)
        alerts = data.get("alerts") if isinstance(data.get("alerts"), list) else []
        server_view = {
            "ownership_acquired": ownership,
            "stopped": stopped,
            "stop_confirmed": bool(stopped is True and not stop_alert),
            "stop_alert": stop_alert,
            "stop_attempts": stop_attempts,
            "start_ambiguous": start_ambiguous,
            "stop_confirmed_at": server.get("stop_confirmed_at"),
            "stop_error": stop_err_text,
            "started_at": server.get("started_at"),
            "start_requested_at": server.get("start_requested_at"),
            "start_requested_iso": server.get("start_requested_iso"),
            "ready_at": server.get("ready_at"),
            "ready_iso": server.get("ready_iso"),
            "stopped_at_epoch": server.get("stopped_at_epoch"),
            "stop_started_at": server.get("stop_started_at"),
            "shutdown_seconds": server.get("shutdown_seconds"),
            "start_seconds": server.get("start_seconds"),
            "identity": server.get("identity") if isinstance(server.get("identity"), dict) else None,
        }
        attention = _compute_attention(state, server_view, alerts)
        if attention["required"]:
            shutdown_text = "关闭服务器失败/未确认，需立即人工处理（服务器可能仍在运行并持续计费）"
        elif stopped is True and not stop_alert:
            shutdown_text = "已确认安全关机"
        elif not ownership and not start_ambiguous and state != "STOP_FAILED":
            shutdown_text = "未启动云端服务器（未产生关机需求）"
        else:
            shutdown_text = "关机状态未获取"
        try:
            batch_mode = str(_aup_settings().normalize_aup_settings(self.settings).get("aup_batch_mode") or "independent")
        except Exception:  # noqa: BLE001
            batch_mode = str(self.settings.get("aup_batch_mode") or "independent")
        targets: list[str] = []
        for item in request_results:
            for target in (item.get("targets") or ([item.get("target")] if item.get("target") else [])):
                if target and target not in targets:
                    targets.append(target)
        if batch_mode == "merged":
            targets = []
            for item in request_results:
                for target in (item.get("targets") or []):
                    if target and target not in targets:
                        targets.append(target)
        ok_count = sum(1 for r in results if r.ok)
        failed_count = len(results) - ok_count
        partial_failure = bool(failed_count > 0 or state in {"PARTIAL", "COMPLETED_WITH_ERRORS"})
        summary = {
            "provider": "aup_cloud", "mode": runtime_mode(),
            "platform_job_id": self.platform_job_id, "aup_job_id": env.get("job_id") or self.aup_job_id,
            "start_response_status": data.get("start_response_status"),
            "ok": env.get("ok") is True and state == "COMPLETED" and not failed_count, "state": state,
            "cache_strategy": str(self.settings.get("aup_cache_strategy") or "reuse").strip().lower(),
            "batch_mode": batch_mode,
            "acceptance_scope": "cloud_inference_only",
            "request_count": len(results),
            "accepted_request_count": ok_count,
            "failed_request_count": failed_count,
            "cloud_inference_ok_count": ok_count,
            "cloud_inference_failed_count": failed_count,
            "partial_failure": partial_failure,
            "targets": targets,
            "stats": self.last_stats,
            "request_results": request_results,
            "server": server_view,
            "shutdown": {
                "auto_shutdown": True, "auto_restart": False,
                "ownership_acquired": ownership,
                "server_started": bool(ownership or start_ambiguous or state == "STOP_FAILED"),
                "stopped": stopped, "stop_confirmed": bool(stopped is True and not stop_alert and not attention["required"]),
                "stop_alert": stop_alert, "stop_attempts": stop_attempts,
                "confirmed_at": server.get("stop_confirmed_at"),
                "last_error": stop_err_text,
                "text": shutdown_text,
                "attention_required": attention["required"],
            },
            "attention": attention,
            "needs_attention": attention["required"],
            "quota": {
                "before": quota.get("before"), "after": quota.get("after"),
                "observed_debit": quota.get("observed_debit"),
                "estimated_upper_bound": quota.get("estimated_upper_bound"),
                "rate_confirmed": quota.get("rate_confirmed"),
                "verified_settlement": "未核实（需平台账单/人工确认）",
            },
            "budget": {
                "max_credits": data.get("max_credits"),
                "estimated_upper_bound": quota.get("estimated_upper_bound"),
                "observed_debit": quota.get("observed_debit"),
                "launch_ledger": data.get("launch_ledger"),
                "note": "预算占用/余额变化不等于已核实结算。",
            },
            "launch_ledger": data.get("launch_ledger"),
            "rate_confirmation": data.get("rate_confirmation"),
            "attempts": attempts,
            "created_at": data.get("created_at"),
            "completed_at": data.get("completed_at"),
            "task_elapsed_seconds": data.get("task_elapsed_seconds"),
            "environment": data.get("environment") if isinstance(data.get("environment"), dict) else None,
            "error": err,
            "alerts": alerts,
            "reuse": data.get("reuse") if isinstance(data.get("reuse"), dict) else None,
            "recovery": {"hint": attention["recovery_hint"] or self._recovery_hint(state, err.get("code") or "", self.last_stats)},
            "events": self.events[-120:],
            "answers_path": str(data.get("answers_path") or ""),
            "report_markdown_path": str(data.get("report_markdown_path") or ""),
            "output_dir": str(data.get("output_dir") or output_dir),
            "labels": {
                "estimated_cost": "预计费用", "budget_occupied": "预算占用",
                "balance_change": "余额变化", "verified_settlement": "已核实结算",
            },
            "note": "Mock 模拟结果不代表真实云端验证。" if runtime_mode() == "mock" else "",
        }
        # Single authoritative normalization for attempts/timing block (also
        # fills the nine distinct timing measures with explicit state/source).
        summary = utt_aup_timing.normalize_aup_summary_timing(summary)
        return summary


# ---------------------------------------------------------------------------
# 恢复（只读恢复检查；禁止 restart=true 自动重新启动）
# ---------------------------------------------------------------------------

def read_only_recover(*, aup_job_id: str = "", platform_job_id: str = "") -> dict[str, Any]:
    ready = readiness()
    if not ready["ready"]:
        return {"ok": False, "error": {"code": "AUP_NOT_READY", "message": ready["message"]}}
    client = None
    try:
        target = aup_job_id
        if platform_job_id:
            rec = load_run_record(platform_job_id)
            if not check_record_owner(rec) or (target and target != rec.get("aup_job_id")):
                return {"ok": False, "error": {"code": "AUP_FORBIDDEN", "message": "无权恢复其他会话的 AUP 任务。"}}
            target = str((rec or {}).get("aup_job_id") or "")
        if not target:
            return {"ok": False, "error": {"code": "AUP_JOB_ID_REQUIRED", "message": "缺少 AUP 云端任务 ID（aup_job_id）。"}}
        if not platform_job_id and not any(r.get("aup_job_id") == target for r in list_run_records(owner=owner_id())):
            return {"ok": False, "error": {"code": "AUP_FORBIDDEN", "message": "无法核实任务归属。"}}
        client = make_client(None)
        env = client.recover_job(target, restart=False)
        data = _envelope_data(env)
        out = {
            "ok": env.get("ok") is True, "aup_job_id": target, "restart": False,
            "state": data.get("state") or "", "server": data.get("server") or {},
            "quota": data.get("quota") or {}, "recovered": bool(data.get("recovered")),
            "note": str(data.get("note") or ""),
            "error": _safe_error(env) if env.get("ok") is not True else None,
        }
        if platform_job_id:
            update_run_record(platform_job_id, recovered_at=datetime.now().isoformat(timespec="seconds"),
                              recovered_state=out["state"], recover_ok=out["ok"], recover_error=out.get("error"))
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": {"code": "AUP_RECOVER_FAILED", "message": _safe_redact_text(exc, 300)}}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
