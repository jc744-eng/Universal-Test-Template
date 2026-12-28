"""AUP 云端 GPU 推理配置字段、验证与能力声明（模板侧共享，不联网）。

本模块只描述“已验证支持”的范围：
- GPU：r9700 × 1（AMD Radeon AI PRO R9700，单卡）；
- 模型：Qwen/Qwen2.5-Coder-7B-Instruct，固定 revision，FP16；
- 单轮批量推理（同一任务可在一次云端会话中执行多条独立请求）；
- 不自动重新启动、不自动续费、不自动关闭自动关机。

真实费率、余额、GPU 可用性与最终结算永远由云端只读接口/账本动态获取，
这里不硬编码任何实时平台状态或计费保证。
"""
from __future__ import annotations

import hashlib
import math
from typing import Any

VERIFIED_GPU_SELECTION = "r9700"
VERIFIED_GPU_NAME = "R9700"
VERIFIED_GPU_COUNT = 1
VERIFIED_MODEL_NAME = "Qwen/Qwen2.5-Coder-7B-Instruct"
VERIFIED_MODEL_REVISION = "c03e6d358207e414f1eca0bb1891e29f1db0e242"
VERIFIED_DTYPE = "float16"

DEFAULT_MAX_NEW_TOKENS = 4096
MIN_MAX_NEW_TOKENS = 1
# The legacy profile has no registered hardware or token envelope.
LEGACY_OUTPUT_CAP = 4096
LEGACY_CONTEXT_LIMIT = 8192
MAX_TOTAL_TOKENS = 10_000_000  # Reject tokenizer sentinel values, same as cloud_model_metadata.
MAX_NEW_TOKENS_CAP = MAX_TOTAL_TOKENS - 1
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TOP_P = 0.8
DEFAULT_TOP_K = 1
DEFAULT_RUNTIME_MINUTES = 20
MIN_RUNTIME_MINUTES = 1
MAX_RUNTIME_MINUTES = 240
DEFAULT_MAX_CREDITS = 80  # Backward compatibility for omitted values in old callers only.
MAX_CREDIT_VALUE = 10**12  # Same numeric sanity bound as the AUP balance reader.
DEFAULT_ALLOW_MODEL_DOWNLOAD = False
DEFAULT_AUTO_SHUTDOWN = True
DEFAULT_AUTO_RESTART = False
DEFAULT_RESERVE_SHUTDOWN_SECONDS = 45
MIN_TASK_TIMEOUT_OVERHEAD_SECONDS = 0
MAX_TASK_TIMEOUT_OVERHEAD_SECONDS = 900
DEFAULT_CACHE_STRATEGY = "reuse"
CACHE_STRATEGIES = ("reuse", "no_reuse")
DEFAULT_BATCH_MODE = "independent"
BATCH_MODES = ("independent", "merged")
MAX_BATCH_REQUESTS = 50
RESERVE_DOWNLOAD_SECONDS = 60
GENERATION_TPS_FLOOR = 8.0

AUP_KEYS = (
    "aup_gpu_selection",
    "aup_gpu_count",
    "aup_model_name",
    "aup_model_revision",
    "aup_dtype",
    "aup_max_new_tokens",
    "aup_do_sample",
    "aup_temperature",
    "aup_top_p",
    "aup_top_k",
    "aup_runtime_minutes",
    "aup_max_credits",
    "aup_batch_mode",
    "aup_cache_strategy",
    "aup_allow_model_download",
    "aup_auto_shutdown",
    "aup_auto_restart",
    "aup_task_timeout_seconds",
    "aup_reserve_shutdown_seconds",
    "aup_model_id",
    "aup_model_source",
    "aup_model_key",
    "aup_thinking_mode",
)

AUP_DEFAULTS: dict[str, Any] = {
    "aup_gpu_selection": VERIFIED_GPU_SELECTION,
    "aup_gpu_count": VERIFIED_GPU_COUNT,
    "aup_model_name": VERIFIED_MODEL_NAME,
    "aup_model_revision": VERIFIED_MODEL_REVISION,
    "aup_dtype": VERIFIED_DTYPE,
    "aup_max_new_tokens": DEFAULT_MAX_NEW_TOKENS,
    "aup_do_sample": False,
    "aup_temperature": DEFAULT_TEMPERATURE,
    "aup_top_p": DEFAULT_TOP_P,
    "aup_top_k": None,
    "aup_runtime_minutes": DEFAULT_RUNTIME_MINUTES,
    "aup_max_credits": DEFAULT_MAX_CREDITS,
    "aup_batch_mode": DEFAULT_BATCH_MODE,
    "aup_cache_strategy": DEFAULT_CACHE_STRATEGY,
    "aup_allow_model_download": DEFAULT_ALLOW_MODEL_DOWNLOAD,
    "aup_auto_shutdown": DEFAULT_AUTO_SHUTDOWN,
    "aup_auto_restart": DEFAULT_AUTO_RESTART,
    "aup_task_timeout_seconds": None,
    "aup_reserve_shutdown_seconds": DEFAULT_RESERVE_SHUTDOWN_SECONDS,
    "aup_model_id": "",
    "aup_model_source": "",
    "aup_model_key": "",
    "aup_thinking_mode": "off",
}

THINKING_MODES = ("off", "on")
MODEL_SOURCES = ("legacy_baseline", "cloud_model_registry")


def runtime_defaults() -> dict[str, Any]:
    """返回可被环境变量覆盖的云端默认字段（不硬编码绑定单一 GPU 或模型）。"""
    import os
    out = dict(AUP_DEFAULTS)
    gpu = os.getenv("UTT_AUP_DEFAULT_GPU", "").strip()
    model = os.getenv("UTT_AUP_DEFAULT_MODEL", "").strip()
    if gpu:
        out["aup_gpu_selection"] = gpu
    if model:
        out["aup_model_name"] = model
    return out


def normalize_batch_mode(value: Any) -> str:
    return str(value or DEFAULT_BATCH_MODE).strip().lower() or DEFAULT_BATCH_MODE


def plan_batch_requests(focus_files: Any, batch_mode: Any = DEFAULT_BATCH_MODE, *,
                        max_requests: int = MAX_BATCH_REQUESTS,
                        test_dir: Any = "tests", framework: Any = "") -> dict[str, Any]:
    """确定性请求计划：merged=所有目标合并为一条；independent=每个目标一条独立请求。

    请求 ID 唯一且稳定（按 target 顺序），独立请求附带平台确定的 allowed_output_path
    （request_id ↔ target ↔ 允许输出文件 的确定性映射）；空目标或超出上限由调用方拒绝。
    """
    from . import model_output as _model_output  # 局部导入以避免模块初始化循环

    mode = normalize_batch_mode(batch_mode)
    raw_items = focus_files if isinstance(focus_files, (list, tuple)) else []
    targets: list[str] = []
    for item in raw_items:
        text = str(item or "").strip()
        if text and text not in targets:
            targets.append(text)
    requests: list[dict[str, Any]] = []
    allowed_paths: dict[str, str] = {}
    if not targets:
        return {"mode": mode, "batch_mode": mode, "targets": [], "requests": [],
                "allowed_output_paths": {}, "request_count": 0,
                "max_requests": int(max_requests), "exceeds_limit": False}
    if mode == "merged":
        requests.append({
            "request_id": "batch-01", "request_index": 1, "target": ",".join(targets),
            "targets": list(targets), "batch_mode": "merged",
            "allowed_output_paths": list(targets),
        })
    else:
        base_paths = {
            target: _model_output.allowed_output_path_for_target(target, test_dir, framework)
            for target in targets
        }
        counts: dict[str, int] = {}
        for path in base_paths.values():
            counts[path.casefold()] = counts.get(path.casefold(), 0) + 1
        used: set[str] = set()
        for index, target in enumerate(targets, 1):
            digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:8]
            request_id = f"req-{index:02d}-{digest}"
            while request_id in used:
                digest = hashlib.sha256((target + "#" + str(index)).encode("utf-8")).hexdigest()[:8]
                request_id = f"req-{index:02d}-{digest}"
            used.add(request_id)
            base_path = base_paths[target]
            allowed_path = base_path
            if counts.get(base_path.casefold(), 0) > 1:
                disambiguator = hashlib.sha256(target.encode("utf-8")).hexdigest()[:8]
                allowed_path = _model_output.allowed_output_path_for_target(
                    target, test_dir, framework, disambiguator=disambiguator)
            allowed_paths[target] = allowed_path
            requests.append({
                "request_id": request_id, "request_index": index, "target": target,
                "targets": [target], "batch_mode": "independent",
                "allowed_output_path": allowed_path,
            })
    return {
        "mode": mode, "batch_mode": mode, "targets": targets, "requests": requests,
        "allowed_output_paths": allowed_paths,
        "request_count": len(requests), "max_requests": int(max_requests),
        "exceeds_limit": len(requests) > int(max_requests),
    }


# Server startup, kernel, environment, cache verification and model loading
# all consume the same wall clock as generation. Do not subtract this reserve
# from the worker deadline a second time after startup.
MIN_STARTUP_SECONDS = 70
SETUP_SECONDS = 60


def startup_reserve_seconds(record: dict[str, Any]) -> int:
    summary = record.get("verification_summary")
    metrics = summary.get("metrics") if isinstance(summary, dict) else None
    seconds = metrics.get("load_seconds") if isinstance(metrics, dict) else None
    if type(seconds) not in (float, int) or not 0 <= seconds <= 86400:
        return MIN_STARTUP_SECONDS
    return max(MIN_STARTUP_SECONDS, SETUP_SECONDS + math.ceil(seconds))


def estimate_batch_capacity(*, runtime_minutes: Any, reserve_shutdown_seconds: Any,
                            request_count: Any, max_new_tokens: Any,
                            startup_seconds: int = MIN_STARTUP_SECONDS) -> dict[str, Any]:
    """Budget one cold start and the sum of all request ceilings before billing."""
    runtime = runtime_minutes if _is_int(runtime_minutes) and 1 <= runtime_minutes <= MAX_RUNTIME_MINUTES else 0
    reserve = reserve_shutdown_seconds if _is_int(reserve_shutdown_seconds) and 1 <= reserve_shutdown_seconds <= 300 else DEFAULT_RESERVE_SHUTDOWN_SECONDS
    count = request_count if _is_int(request_count) and 0 < request_count <= MAX_BATCH_REQUESTS else 0
    max_new = max_new_tokens if _is_int(max_new_tokens) and 0 < max_new_tokens <= MAX_NEW_TOKENS_CAP else 0
    startup = max(MIN_STARTUP_SECONDS, startup_seconds) if _is_int(startup_seconds) else MIN_STARTUP_SECONDS
    overhead = RESERVE_DOWNLOAD_SECONDS + reserve + startup
    usable_seconds = max(0, runtime * 60 - overhead)
    per_request_seconds = max_new / GENERATION_TPS_FLOOR
    total_estimate = count * per_request_seconds
    cap = math.floor(usable_seconds * GENERATION_TPS_FLOOR / count) if count else 0
    minimum = math.ceil((total_estimate + overhead) / 60)
    fits = bool(count and 0 < max_new <= cap)
    warning = ""
    if count and max_new and not fits:
        suggestion = (f"保持当前输出至少需要 {minimum} 分钟，请同时核对积分上限。"
                      if minimum <= MAX_RUNTIME_MINUTES else "需要降低每条输出或拆分请求。")
        warning = (f"输出预留时间不足，已阻止启动。启动和加载预留 {startup} 秒，"
                   f"回传及关机预留 {RESERVE_DOWNLOAD_SECONDS + reserve} 秒，"
                   f"剩余 {usable_seconds} 秒。按 {count} 条请求、{GENERATION_TPS_FLOOR:g} Token/秒估算，"
                   f"每条最多 {cap} Token。{suggestion}" if cap else
                   f"启动、加载、回传和关机需预留 {overhead} 秒，没有可用推理时间。{suggestion}")
    return {
        "request_count": count, "usable_inference_seconds": usable_seconds,
        "per_request_token_budget": cap, "startup_reserve_seconds": startup,
        "minimum_runtime_minutes": minimum, "output_blocked": not fits,
        "long_output_blocked": max_new > LEGACY_OUTPUT_CAP and not fits,
        "reserve_download_seconds": RESERVE_DOWNLOAD_SECONDS,
        "reserve_shutdown_seconds": reserve, "generation_tps_floor": GENERATION_TPS_FLOOR,
        "per_request_estimated_seconds": round(per_request_seconds, 3),
        "total_estimated_seconds": round(total_estimate, 3),
        "fits_estimate": fits, "warning": warning,
    }


def default_task_timeout_seconds(runtime_minutes: int) -> int:
    return int(runtime_minutes) * 60 + 180


def normalize_aup_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Fill missing/None AUP keys with safe defaults (explicit False/0 preserved)."""
    raw = dict(raw or {})
    out: dict[str, Any] = {}
    for key, default in AUP_DEFAULTS.items():
        value = raw.get(key)
        out[key] = default if value is None else value
    if raw.get("context_window") is not None:
        out["context_window"] = raw["context_window"]
    if out.get("aup_task_timeout_seconds") is None:
        runtime = out.get("aup_runtime_minutes")
        if _is_int(runtime):
            out["aup_task_timeout_seconds"] = default_task_timeout_seconds(runtime)
    cache_strategy = out.get("aup_cache_strategy")
    if isinstance(cache_strategy, str):
        out["aup_cache_strategy"] = cache_strategy.strip().lower() or DEFAULT_CACHE_STRATEGY
    batch_mode = out.get("aup_batch_mode")
    if isinstance(batch_mode, str):
        out["aup_batch_mode"] = batch_mode.strip().lower() or DEFAULT_BATCH_MODE
    for key in ("aup_model_id", "aup_model_source", "aup_model_key", "aup_thinking_mode"):
        value = out.get(key)
        if value is None:
            out[key] = ""
        elif isinstance(value, str):
            out[key] = value.strip()
    source_raw = str(out.get("aup_model_source") or "").strip().lower()
    if source_raw in {"registry", "cloud_model_registry", "dynamic", "aup_registry_verified"}:
        out["aup_model_source"] = "cloud_model_registry"
    elif source_raw in {"legacy", "legacy_baseline", "historical_verified_baseline",
                        "historical_verified", "baseline", "aup_verified"}:
        out["aup_model_source"] = "legacy_baseline"
    else:
        out["aup_model_source"] = source_raw
    key_raw = str(out.get("aup_model_key") or "").strip()
    if key_raw.lower() == "legacy:qwen":
        out["aup_model_key"] = "legacy:qwen"
    thinking = str(out.get("aup_thinking_mode") or "off").strip().lower()
    out["aup_thinking_mode"] = thinking or "off"
    return out


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _normalize_allowed_models(allowed_models: Any) -> list[tuple[str, str, str]]:
    """规范化后端云端模型管理中心传入的已验证模型白名单。

    仅接受显式传入的已登记且验证有效的条目；空列表保持历史固定 Qwen 唯一可用的原有行为。
    条目字段：model_name/repository_id、resolved_revision/revision、selected_dtype/dtype。
    """
    entries: list[tuple[str, str, str]] = []
    if not isinstance(allowed_models, (list, tuple, set)):
        return entries
    for raw in allowed_models:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("model_name") or raw.get("repository_id") or raw.get("name") or "").strip()
        revision = str(raw.get("resolved_revision") or raw.get("revision") or "").strip().lower()
        dtype = str(raw.get("selected_dtype") or raw.get("dtype") or "").strip().lower()
        if not name or len(revision) != 40 or not dtype:
            continue
        entry = (name, revision, dtype)
        if entry not in entries:
            entries.append(entry)
    return entries


def registered_output_cap(entry: dict[str, Any]) -> int:
    """Only use server-side registry limits. Old allowlists cannot grant long generation."""
    output = entry.get("max_new_tokens")
    context = entry.get("recommended_context_length")
    limit = entry.get("context_limit")
    if output is None:
        return LEGACY_OUTPUT_CAP
    if not _is_int(output) or not 1 <= output <= MAX_NEW_TOKENS_CAP:
        return 0
    if not _is_int(context) or context < 256 or not _is_int(limit) or limit <= 0:
        return min(output, LEGACY_OUTPUT_CAP)
    declared = entry.get("output_limit")
    if declared is not None and (type(declared) is not int or declared <= 0):
        return 0
    return max(0, min(output, declared or output, min(MAX_TOTAL_TOKENS, limit) - context))


def _normalize_allowed_entries(allowed_models: Any) -> list[dict[str, Any]]:
    """保留 model_id 的已验证动态模型白名单条目（后端注册表提供，不信任前端）。"""
    entries: list[dict[str, Any]] = []
    if not isinstance(allowed_models, (list, tuple, set)):
        return entries
    for raw in allowed_models:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("model_name") or raw.get("repository_id") or raw.get("name") or "").strip()
        revision = str(raw.get("resolved_revision") or raw.get("revision") or "").strip().lower()
        dtype = str(raw.get("selected_dtype") or raw.get("dtype") or "").strip().lower()
        model_id = str(raw.get("model_id") or "").strip()
        if not name or len(revision) != 40 or not dtype:
            continue
        entry = {"model_id": model_id, "model_name": name, "resolved_revision": revision,
                 "selected_dtype": dtype, "output_cap": registered_output_cap(raw),
                 "registered_input": raw.get("recommended_context_length"),
                 "max_prompt_chars": raw.get("max_prompt_chars")}
        if entry not in entries:
            entries.append(entry)
    return entries


def is_allowed_aup_model(model_name: Any, revision: Any, dtype: Any, allowed_models: Any = None) -> bool:
    """检查模型组合是否为历史固定基线或后端白名单中已验证的登记模型。"""
    name = str(model_name or "").strip()
    rev = str(revision or "").strip().lower()
    dt = str(dtype or "").strip().lower()
    if name == VERIFIED_MODEL_NAME and rev == VERIFIED_MODEL_REVISION.lower() and dt == VERIFIED_DTYPE:
        return True
    for allowed_name, allowed_rev, allowed_dtype in _normalize_allowed_models(allowed_models):
        if allowed_name.casefold() == name.casefold() and allowed_rev == rev and allowed_dtype == dt:
            return True
    return False


def validate_aup_settings(settings: dict[str, Any], *,
                          max_credits_ceiling: int | None = None,
                          allowed_models: Any = None) -> tuple[list[str], list[str], dict[str, Any]]:
    """Validate AUP cloud settings. Returns (errors, warnings, normalized).

    allowed_models 仅由后端从本地云端模型注册表读取并校验（模型验证状态/固定 revision/精度/环境），
    不信任前端直接传入的白名单。默认不传时保持历史固定 Qwen + FP16 唯一可用。
    """
    raw_settings = dict(settings or {})
    normalized = normalize_aup_settings(raw_settings)
    errors: list[str] = []
    for strict_bool_key, label in (
        ("aup_allow_model_download", "AUP 是否允许模型下载（aup_allow_model_download）"),
        ("aup_auto_shutdown", "AUP 自动关机（aup_auto_shutdown）"),
        ("aup_auto_restart", "AUP 自动重启（aup_auto_restart）"),
        ("aup_do_sample", "AUP 采样开关（aup_do_sample）"),
    ):
        if strict_bool_key in raw_settings and type(raw_settings[strict_bool_key]) is not bool:
            errors.append(f"{label} 必须为严格 JSON 布尔值（true/false），不接受 null、字符串或数字。")
    warnings: list[str] = []
    ceiling = max_credits_ceiling
    allowed = _normalize_allowed_models(allowed_models)

    gpu = normalized.get("aup_gpu_selection")
    if not isinstance(gpu, str) or gpu.strip().lower() != VERIFIED_GPU_SELECTION:
        errors.append(
            f"AUP GPU 型号“{gpu}”未经验证；当前仅支持已真实验证的单卡 {VERIFIED_GPU_SELECTION}（AMD Radeon AI PRO R9700）。")
    elif gpu != VERIFIED_GPU_SELECTION:
        normalized["aup_gpu_selection"] = VERIFIED_GPU_SELECTION

    count = normalized.get("aup_gpu_count")
    if not _is_int(count) or count != VERIFIED_GPU_COUNT:
        errors.append(f"AUP GPU 数量“{count}”未经验证；当前仅支持单卡（gpu_count=1），不支持多卡。")

    model_name = normalized.get("aup_model_name")
    revision = normalized.get("aup_model_revision")
    dtype = normalized.get("aup_dtype")
    model_name_text = model_name.strip() if isinstance(model_name, str) else ""
    revision_text = str(revision or "").strip().lower()
    dtype_text = str(dtype or "").strip().lower()
    source = str(normalized.get("aup_model_source") or "")
    model_id = str(normalized.get("aup_model_id") or "")
    model_key = str(normalized.get("aup_model_key") or "")
    if source and source not in MODEL_SOURCES:
        errors.append("aup_model_source 仅支持 legacy_baseline 或 cloud_model_registry（留空按模型三元组自动判定）。")
    if model_key == "legacy:qwen":
        if source and source != "legacy_baseline":
            errors.append("模型选择字段不一致：aup_model_key=legacy:qwen 与 aup_model_source 冲突。")
        source = "legacy_baseline"
    elif model_key.startswith("registry:") and model_key != "legacy:qwen":
        if model_id and model_id != model_key.split(":", 1)[1].strip():
            errors.append("动态模型标识与登记键不一致，请重新选择模型。")
        if not model_id:
            model_id = model_key.split(":", 1)[1].strip()
            normalized["aup_model_id"] = model_id
        if source and source != "cloud_model_registry":
            errors.append("模型选择字段不一致：aup_model_key=registry:* 与 aup_model_source 冲突。")
        source = "cloud_model_registry"
    if model_id and source == "legacy_baseline":
        errors.append("模型选择字段不一致：aup_model_source=legacy_baseline 与 aup_model_id 冲突。")
    explicit_dynamic = (source == "cloud_model_registry") or bool(model_id)
    explicit_legacy = (source == "legacy_baseline") and not model_id
    allowed_entries = _normalize_allowed_entries(allowed_models)
    legacy_triple = (model_name_text == VERIFIED_MODEL_NAME
                     and revision_text == VERIFIED_MODEL_REVISION.lower()
                     and dtype_text == VERIFIED_DTYPE)
    dynamic_exact = next(
        (entry for entry in allowed_entries
         if entry["model_name"].casefold() == model_name_text.casefold()
         and entry["resolved_revision"] == revision_text and entry["selected_dtype"] == dtype_text),
        None,
    )
    if explicit_dynamic:
        if not model_name_text:
            errors.append("动态云端模型缺少仓库名称（aup_model_name）。")
        if not model_id:
            errors.append("显式选择动态云端模型时必须提供 aup_model_id（来自云端模型管理中心的已登记已验证模型）。")
        match = next((entry for entry in allowed_entries if entry["model_id"] == model_id), None) if model_id else None
        if model_id and match is None:
            errors.append(
                f"动态模型 {model_id} 不在后端已验证白名单中（未登记、验证未通过或已失效）；"
                "请先在云端模型管理中心完成下载与加载验证。")
        elif match is not None:
            if (match["model_name"].casefold() != model_name_text.casefold()
                    or match["resolved_revision"] != revision_text
                    or match["selected_dtype"] != dtype_text):
                errors.append(
                    "所选动态模型的仓库/revision/精度与任务配置不一致（模型管理中心的固定版本绑定校验失败），拒绝启动。")
            else:
                normalized["aup_model_source"] = "cloud_model_registry"
                normalized["aup_model_id"] = model_id
                normalized["aup_model_key"] = f"registry:{model_id}"
                normalized["aup_model_name"] = match["model_name"]
                normalized["aup_model_revision"] = match["resolved_revision"]
                normalized["aup_dtype"] = match["selected_dtype"]
                # 动态模型即使与历史固定基线同仓库/同 revision/同精度，也绝不进入旧版固定路径。
    elif explicit_legacy:
        if not legacy_triple:
            errors.append(
                f"显式选择旧版固定模型时仅支持已真实验证的 {VERIFIED_MODEL_NAME} @ {VERIFIED_MODEL_REVISION}（{VERIFIED_DTYPE}）；"
                "其他模型请通过云端模型管理中心登记、验证并使用动态选择。")
        else:
            normalized["aup_model_source"] = "legacy_baseline"
            normalized["aup_model_id"] = ""
            normalized["aup_model_key"] = "legacy:qwen"
            normalized["aup_model_name"] = VERIFIED_MODEL_NAME
            normalized["aup_model_revision"] = VERIFIED_MODEL_REVISION
            normalized["aup_dtype"] = VERIFIED_DTYPE
    elif not isinstance(model_name, str) or not model_name_text:
        errors.append(f"AUP 模型“{model_name}”未经验证；当前仅支持已真实验证的 {VERIFIED_MODEL_NAME}。")
    else:
        if not legacy_triple and dynamic_exact is None:
            name_known = (model_name_text == VERIFIED_MODEL_NAME
                          or any(entry["model_name"].casefold() == model_name_text.casefold() for entry in allowed_entries))
            if not name_known:
                errors.append(
                    f"AUP 模型“{model_name}”未经验证；当前仅支持已真实验证的 {VERIFIED_MODEL_NAME}"
                    " 或已在云端模型管理中心完成加载验证并登记的模型。")
            else:
                rev_ok = (revision_text == VERIFIED_MODEL_REVISION.lower()
                          or any(entry["model_name"].casefold() == model_name_text.casefold()
                                 and entry["resolved_revision"] == revision_text for entry in allowed_entries))
                if not rev_ok:
                    errors.append("AUP 模型 revision 未经验证；当前仅支持固定 revision " + VERIFIED_MODEL_REVISION
                                  + " 或登记时解析并固定的 commit。")
                dtype_ok = (dtype_text == VERIFIED_DTYPE
                            or any(entry["model_name"].casefold() == model_name_text.casefold()
                                   and entry["resolved_revision"] == revision_text
                                   and entry["selected_dtype"] == dtype_text for entry in allowed_entries))
                if not dtype_ok:
                    errors.append(f"AUP 推理精度“{dtype}”未经验证；当前仅支持已真实验证的 FP16（float16）"
                                  "或登记模型验证通过的精度。")
        else:
            normalized["aup_gpu_selection"] = VERIFIED_GPU_SELECTION
            normalized["aup_model_name"] = model_name_text
            normalized["aup_model_revision"] = revision_text
            normalized["aup_dtype"] = dtype_text
            if legacy_triple:
                if not source:
                    # 未显式指定来源且三元组与历史基线一致：沿用旧版固定路径（兼容行为）
                    normalized["aup_model_source"] = "legacy_baseline"
                    normalized["aup_model_id"] = ""
                    normalized["aup_model_key"] = "legacy:qwen"
            elif dynamic_exact is not None:
                normalized["aup_model_source"] = "cloud_model_registry"
                normalized["aup_model_id"] = dynamic_exact["model_id"]
                normalized["aup_model_key"] = (f"registry:{dynamic_exact['model_id']}"
                                               if dynamic_exact["model_id"] else "")
    thinking_mode = normalized.get("aup_thinking_mode")
    if not isinstance(thinking_mode, str) or thinking_mode.strip().lower() not in THINKING_MODES:
        errors.append("AUP 思考模式 aup_thinking_mode 仅支持 off（默认，关闭）或 on（仅支持思考的模型）。")
    else:
        normalized["aup_thinking_mode"] = thinking_mode.strip().lower()

    selected = match if explicit_dynamic else (None if legacy_triple else dynamic_exact)
    cap = selected["output_cap"] if selected else LEGACY_OUTPUT_CAP
    if selected and raw_settings.get("aup_max_new_tokens") is None:
        normalized["aup_max_new_tokens"] = min(DEFAULT_MAX_NEW_TOKENS, cap)
    max_new = normalized.get("aup_max_new_tokens")
    if cap <= 0:
        errors.append("AUP 模型未留出可用输出空间，请检查登记的输入预算和模型总长度。")
    elif not _is_int(max_new) or not (MIN_MAX_NEW_TOKENS <= max_new <= cap):
        errors.append(f"AUP 最大输出 Token 须为 {MIN_MAX_NEW_TOKENS}..{cap} 的整数（受模型登记及总长度限制）。")

    chars = raw_settings.get("max_prompt_chars")
    char_limit = selected.get("max_prompt_chars") if selected else None
    if chars is not None and (not _is_int(chars) or not 1 <= chars <= 2**53 - 1):
        errors.append("提示词字符上限须为正整数。")
    elif char_limit is not None and (not _is_int(char_limit) or char_limit < 1 or
                                     (chars is not None and chars > char_limit)):
        errors.append(f"提示词字符上限不能超过所选模型登记的 {char_limit} 字符。")
    window = normalized.get("context_window")
    if window is not None and not selected and _is_int(max_new):
        if not _is_int(window) or not max_new < window <= MAX_TOTAL_TOKENS:
            errors.append("本次上下文须为大于最大输出的正整数，且不超过平台上限。")
    if window is not None and selected and _is_int(max_new):
        registered_input = selected.get("registered_input")
        if not _is_int(registered_input) or not _is_int(window) or not max_new < window <= registered_input + cap:
            errors.append("本次上下文必须大于最大输出且不超过云端登记的输入与输出总预算。")
    do_sample = normalized.get("aup_do_sample")
    if type(do_sample) is not bool:
        errors.append("AUP 采样开关 aup_do_sample 须为布尔值。")
    else:
        if do_sample:
            temp = normalized.get("aup_temperature")
            if not _is_number(temp) or not (0 < float(temp) <= 5):
                errors.append("AUP 采样模式（do_sample=true）要求 temperature 大于 0 且不超过 5。")
            top_p = normalized.get("aup_top_p")
            if not _is_number(top_p) or not (0 < float(top_p) <= 1):
                errors.append("AUP 采样模式（do_sample=true）要求 0 < top_p <= 1。")
            top_k = normalized.get("aup_top_k")
            if top_k is not None and (not _is_int(top_k) or top_k < 0):
                errors.append("AUP top_k 须为非负整数或留空。")
            elif top_k == 0:
                warnings.append("AUP top_k=0 表示关闭 top_k 过滤（取决于推理库语义）。")
        else:
            # Greedy decoding: temperature/top_p are kept for record but not sent.
            if normalized.get("aup_top_k") is not None and not _is_int(normalized.get("aup_top_k")):
                errors.append("AUP top_k 须为非负整数或留空。")

    runtime = normalized.get("aup_runtime_minutes")
    if not _is_int(runtime) or not (MIN_RUNTIME_MINUTES <= runtime <= MAX_RUNTIME_MINUTES):
        errors.append(f"AUP 运行时间须为 {MIN_RUNTIME_MINUTES}..{MAX_RUNTIME_MINUTES} 分钟的整数。")
    else:
        if runtime < 3:
            warnings.append("实时云端默认预留下载/关机时间，运行时间少于 3 分钟可能无法通过 AUP 配置校验；建议 20 分钟。")

    max_credits = normalized.get("aup_max_credits")
    if not _is_number(max_credits) or not 0 < max_credits <= MAX_CREDIT_VALUE:
        errors.append("AUP 单次任务积分上限须为有效的正数，不能超过可核实的账户数值范围。")
    elif ceiling is not None and (not _is_number(ceiling) or not 0 < max_credits <= ceiling):
        errors.append(f"AUP 单次任务积分上限 {max_credits} 超过服务端硬上限 {ceiling}，后端拒绝。")

    allow_download = normalized.get("aup_allow_model_download")
    if type(allow_download) is not bool:
        errors.append("AUP 是否允许模型下载须为布尔值（默认关闭）。")

    cache_strategy = normalized.get("aup_cache_strategy")
    if not isinstance(cache_strategy, str) or cache_strategy.strip().lower() not in CACHE_STRATEGIES:
        errors.append(
            "AUP 缓存策略 aup_cache_strategy 仅支持 reuse（复用同模型/同生成配置的历史成功结果，默认）"
            "或 no_reuse（不复用历史结果，全部请求重新推理）。")

    batch_mode = normalized.get("aup_batch_mode")
    if not isinstance(batch_mode, str) or batch_mode.strip().lower() not in BATCH_MODES:
        errors.append(
            "AUP 批量模式 aup_batch_mode 仅支持 independent（每个目标源码一条独立请求，默认）"
            "或 merged（所有目标合并为一条请求）。")

    auto_shutdown = normalized.get("aup_auto_shutdown")
    if auto_shutdown is not True:
        errors.append("安全策略要求 AUP 自动关机始终开启（aup_auto_shutdown 必须为 true）。")
    auto_restart = normalized.get("aup_auto_restart")
    if auto_restart is not False:
        errors.append("安全策略禁止 AUP 自动重新启动/续费（aup_auto_restart 必须为 false）。")

    reserve = normalized.get("aup_reserve_shutdown_seconds")
    if not _is_int(reserve) or not (1 <= reserve <= 300):
        errors.append("AUP 预留关机时间须为 1..300 秒的整数（默认 45 秒）。")

    task_timeout = normalized.get("aup_task_timeout_seconds")
    if _is_int(runtime):
        min_timeout = runtime * 60
        max_timeout = runtime * 60 + MAX_TASK_TIMEOUT_OVERHEAD_SECONDS
        if not _is_int(task_timeout) or not (min_timeout <= task_timeout <= max_timeout):
            errors.append(
                f"AUP 任务超时须在运行时间 {runtime * 60} 秒到 {max_timeout} 秒之间（默认 {default_task_timeout_seconds(runtime)} 秒）。")
    elif not _is_int(task_timeout) or task_timeout <= 0:
        errors.append("AUP 任务超时须为正整数秒。")

    return errors, warnings, normalized


def aup_capabilities(allowed_models: Any = None) -> dict[str, Any]:
    """Machine-readable capability declaration used by API responses and UI."""
    verified_models = [
        {"name": VERIFIED_MODEL_NAME, "revision": VERIFIED_MODEL_REVISION, "dtype": VERIFIED_DTYPE,
         "source": "historical_verified_baseline"}
    ]
    extra = []
    for entry in _normalize_allowed_entries(allowed_models):
        item = {"name": entry["model_name"], "revision": entry["resolved_revision"],
                "dtype": entry["selected_dtype"], "source": "cloud_model_registry",
                "model_id": entry["model_id"], "model_key": (f"registry:{entry['model_id']}"
                                                             if entry["model_id"] else "")}
        extra.append(item)
    verified_models.extend(extra)
    limitations = [
        "当前仅支持单轮批量推理：同一受控云端会话内可执行多条独立请求（默认按 focus_files 每个目标一条，最多 50 条；也可显式选择 merged 合并为一条），但需显式选择目标源码（focus_files），不支持模型自动规划批次。",
        "实践 2 可对已登记的云端模型逐轮反馈，实践 3 可继承云端基线。每轮均需单独预检并确认费用，不自动重复采样。",
        "单卡 R9700，网站仅可选择已验证且可执行的登记模型，历史固定基线保留兼容记录。",
        "自动关机始终开启，禁止自动重启/续费；最终结算需平台账单或人工核验，模块不会用余额差释放预算占用。",
    ]
    if extra:
        limitations.append(
            "已在云端模型管理中心完成加载验证并登记的模型可在验证有效期内选择；固定 revision、精度与验证环境绑定，"
            "未验证或验证过期的模型由后端拒绝；离线 Mock 模拟验证不代表真实 GPU 验证。")
    limitations.append(
        "v3.5.0 显式动态模型选择需同时提供 aup_model_id 与 aup_model_source=cloud_model_registry（或 aup_model_key=registry:<id>）；"
        "即使动态模型与历史固定基线同仓库/revision/精度，也走动态验证绑定与受管缓存路径；显式选择旧版固定模型（legacy:qwen；或未提供动态标记且三元组与基线一致）保留兼容行为。")
    limitations.append(
        "v3.5.0 新增 7B+ 中大型模型离线配置目录（Qwen2.5-Coder-7B/14B、Qwen3-8B、Mistral-7B-Instruct-v0.3）："
        "均为离线适配、待真实云端验证；14B FP16/BF16 在 R9700 31.86GiB 显存与 24GiB 宿主内存限制下属于高风险，未通过真实验证前不可调度。")
    return {
        "mode": "aup",
        "provider_id": "aup_cloud",
        "display_name": "AUP 云端 GPU 全自动推理",
        "verified": True,
        "supports_batch": True,
        "supports_single_round": True,
        "supports_multi_round": False,
        "supports_auto_plan": False,
        "requires_manual_focus": True,
        "supports_stream": False,
        "supports_temperature": "仅在 do_sample=true 时生效",
        "verified_models": verified_models,
        "verified_gpus": [
            {"selection": VERIFIED_GPU_SELECTION, "expected_name": VERIFIED_GPU_NAME, "gpu_count": VERIFIED_GPU_COUNT}
        ],
        "defaults": {
            "gpu_selection": VERIFIED_GPU_SELECTION,
            "gpu_count": VERIFIED_GPU_COUNT,
            "model_name": VERIFIED_MODEL_NAME,
            "model_revision": VERIFIED_MODEL_REVISION,
            "dtype": VERIFIED_DTYPE,
            "runtime_minutes": DEFAULT_RUNTIME_MINUTES,
            "max_credits": DEFAULT_MAX_CREDITS,
            "max_credits_ceiling": None,
            "max_new_tokens": DEFAULT_MAX_NEW_TOKENS,
            "do_sample": False,
            "batch_mode": DEFAULT_BATCH_MODE,
            "batch_modes": list(BATCH_MODES),
            "max_batch_requests": MAX_BATCH_REQUESTS,
            "cache_strategy": DEFAULT_CACHE_STRATEGY,
            "cache_strategies": list(CACHE_STRATEGIES),
            "allow_model_download": DEFAULT_ALLOW_MODEL_DOWNLOAD,
            "auto_shutdown": DEFAULT_AUTO_SHUTDOWN,
            "auto_restart": DEFAULT_AUTO_RESTART,
            "reserve_shutdown_seconds": DEFAULT_RESERVE_SHUTDOWN_SECONDS,
            "model_id": "",
            "model_source": "legacy_baseline",
            "thinking_mode": "off",
            "thinking_modes": list(THINKING_MODES),
        },
        "limitations": limitations,
    }
