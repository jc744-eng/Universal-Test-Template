"""v3.4.4 云端模型管理：静态兼容性与显存 / 磁盘估算（纯计算，不联网、不启动 GPU）。

单位约定：
- 字节换算区分 GiB（1024^3）与 GB（1000^3），响应中同时给出数值与单位；
- 估算基于元数据（参数量、架构 KV 维度、所选精度、上下文长度、批量）与只读 GPU 概况，
  是保守的静态预检，不等同于实际加载验证，通过也不代表已真实验证。
- 历史参考环境仅用于离线估算对照，不会被硬编码成其他节点真实环境。
"""
from __future__ import annotations

import math
from typing import Any

from .cloud_model_metadata import version_at_least
from .cloud_model_spec import (
    DTYPE_BYTES, DTYPE_LABELS, SUPPORTED_DTYPES, normalize_context_length, validate_dtype,
)

ESTIMATE_VERSION = "vram-estimator-v1"
MIB = 1024 ** 2
GIB = 1024 ** 3
GB = 1000 ** 3

WEIGHTS_OVERHEAD_RATIO = 0.07
FRAMEWORK_FIXED_BYTES = 350 * MIB
SAFETY_MARGIN_RATIO = 0.07
MIN_SAFETY_MARGIN_BYTES = 128 * MIB
DISK_TEMP_MARGIN_RATIO = 0.05
METADATA_DISK_OVERHEAD_BYTES = 8 * MIB
PER_EXTRA_BATCH_OVERHEAD_BYTES = 128 * MIB

# 判定阈值（占 GPU 名义显存比例）
RATIO_COMPATIBLE = 0.85
RATIO_FIT = 0.93
RATIO_TIGHT = 0.985

# 仅用于离线估算对照的历史参考环境（非实时测量，不代表任何当前节点的真实状态）。
REFERENCE_ENVIRONMENT: dict[str, Any] = {
    "gpu_selection": "r9700",
    "name": "AMD Radeon AI PRO R9700（历史参考）",
    "gpu_name": "AMD Radeon AI PRO R9700",
    "count": 1,
    "vram_bytes": 32 * GIB,
    "vram_gib": 32.0,
    "vram_gb": round(32 * GIB / GB, 3),
    "torch_version": "2.9.1+rocm",
    "pytorch_version": "2.9.1+rocm",
    "rocm_version": "historical-rocm",
    "transformers_version": "4.51.3",
    "available_vram_bytes": 32 * GIB,
    "source": "reference_history",
    "reference_only": True,
    "simulated": False,
    "observed_at": "",
    "note": "历史参考环境（AMD Radeon AI PRO R9700 约 32 GiB、PyTorch 2.9.1+ROCm、Transformers 4.51.3）仅作估算参考，不代表当前节点实时环境。",
}
REFERENCE_R9700 = REFERENCE_ENVIRONMENT

STATUS_LABELS = {
    "COMPATIBLE": "适合当前 GPU（预计可运行，待实际加载验证）",
    "COMPATIBLE_PENDING_VERIFICATION": "预计可运行（待实际加载验证）",
    "TIGHT_VRAM": "显存较紧，建议降低上下文长度或使用更低精度",
    "INSUFFICIENT_VRAM": "预计显存不足",
    "INSUFFICIENT_DISK": "磁盘空间不足",
    "UNSUPPORTED_ARCHITECTURE": "架构暂不支持",
    "DEPENDENCY_MISSING": "环境依赖不足",
    "REMOTE_CODE_REJECTED": "需要远程代码，默认拒绝",
    "UNSAFE_WEIGHTS": "仅含不安全权重格式，已拒绝",
    "GATED_UNSUPPORTED": "受限模型需认证，暂不支持",
    "PRIVATE_UNSUPPORTED": "私有模型暂不支持",
    "CONTEXT_EXCEEDS_LIMIT": "上下文长度超过模型上限",
    "UNKNOWN": "无法可靠判断",
}
STATUS_ORDER_BLOCKS_TASK = {
    "TIGHT_VRAM", "INSUFFICIENT_VRAM", "INSUFFICIENT_DISK", "UNSUPPORTED_ARCHITECTURE",
    "DEPENDENCY_MISSING", "REMOTE_CODE_REJECTED", "UNSAFE_WEIGHTS", "GATED_UNSUPPORTED",
    "PRIVATE_UNSUPPORTED", "CONTEXT_EXCEEDS_LIMIT", "UNKNOWN",
}


def _round3(value: float) -> float:
    return round(float(value), 3)


def _bytes_view(value: int | float | None) -> dict[str, Any]:
    if value is None:
        return {"bytes": None, "gib": None, "gb": None}
    value = int(max(0, value))
    return {"bytes": value, "gib": _round3(value / GIB), "gb": _round3(value / GB)}


def human_size(value: Any) -> str:
    if value is None or not isinstance(value, (int, float)):
        return "未知"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024.0 or unit == "TiB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.2f} TiB"


def normalize_gpu_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """规范化只读 GPU 概况；缺省时返回明确标记为“历史参考”的环境。"""
    if not isinstance(profile, dict) or not profile:
        return dict(REFERENCE_ENVIRONMENT)
    unavailable = (str(profile.get("source") or "") == "unavailable"
                   or (profile.get("available") is False and not profile.get("vram_bytes")))
    if unavailable:
        out = {
            "gpu_selection": str(profile.get("gpu_selection") or ""),
            "name": str(profile.get("name") or ""),
            "gpu_name": str(profile.get("gpu_name") or ""),
            "count": int(profile.get("count") or profile.get("gpu_count") or 0),
            "vram_bytes": None, "vram_gib": None, "vram_gb": None,
            "available_vram_bytes": None,
            "torch_version": str(profile.get("torch_version") or profile.get("pytorch_version") or ""),
            "pytorch_version": str(profile.get("pytorch_version") or profile.get("torch_version") or ""),
            "rocm_version": str(profile.get("rocm_version") or ""),
            "transformers_version": str(profile.get("transformers_version") or ""),
            "source": "unavailable", "reference_only": False, "simulated": False,
            "observed_at": str(profile.get("observed_at") or ""),
            "note": str(profile.get("note") or "未获取当前节点 GPU 信息，无法可靠判断显存与依赖兼容性。"),
        }
        return out
    out = dict(REFERENCE_ENVIRONMENT)
    source = str(profile.get("source") or profile.get("gpu_source") or "current_readonly")
    out["source"] = source
    out["reference_only"] = bool(profile.get("reference_only", source == "reference_history"))
    out["simulated"] = bool(profile.get("simulated", False))
    for key in ("gpu_selection", "name", "gpu_name", "count", "torch_version", "pytorch_version",
                "rocm_version", "transformers_version", "observed_at", "note"):
        if profile.get(key) is not None:
            out[key] = profile.get(key)
    if not out.get("gpu_name") and profile.get("name"):
        out["gpu_name"] = profile.get("name")
    vram_bytes = profile.get("vram_bytes")
    if vram_bytes is None and profile.get("vram_gib") is not None:
        try:
            vram_bytes = int(float(profile["vram_gib"]) * GIB)
        except (TypeError, ValueError):
            vram_bytes = None
    if type(vram_bytes) is int and vram_bytes > 0:
        out["vram_bytes"] = vram_bytes
        out["vram_gib"] = _round3(vram_bytes / GIB)
        out["vram_gb"] = _round3(vram_bytes / GB)
        out["available_vram_bytes"] = int(profile.get("available_vram_bytes") or vram_bytes)
    else:
        out["vram_bytes"] = None
        out["vram_gib"] = None
        out["vram_gb"] = None
        out["available_vram_bytes"] = None
    return out


def _weights_bytes(meta: dict[str, Any], dtype: str) -> tuple[int | None, str]:
    parameter_count = meta.get("parameter_count")
    if type(parameter_count) is int and parameter_count > 0:
        dtype_size = DTYPE_BYTES.get(dtype)
        if dtype_size is None:
            return None, "unsupported_dtype"
        return int(math.ceil(parameter_count * dtype_size)), "parameter_count_x_dtype"
    declared = meta.get("weight_bytes")
    if type(declared) is int and declared > 0:
        recommended = meta.get("recommended_dtype") or "float16"
        src_size = DTYPE_BYTES.get(recommended, 2.0)
        dst_size = DTYPE_BYTES.get(dtype, src_size)
        if src_size == dst_size:
            return declared, "declared_weight_bytes"
        return int(math.ceil(declared * dst_size / src_size)), "declared_weight_bytes_scaled"
    return None, "unknown"


def estimate_vram(meta: dict[str, Any], *, gpu_profile: dict[str, Any] | None = None,
                  dtype: str = "float16", context_length: int = 4096,
                  max_new_tokens: int = 0, batch_size: int = 1) -> dict[str, Any]:
    """分解估算显存：权重、KV Cache、框架运行开销、安全余量、预计总显存与 GPU 可用显存。"""
    meta = meta if isinstance(meta, dict) else {}
    gpu = normalize_gpu_profile(gpu_profile)
    weights, weights_source = _weights_bytes(meta, dtype)
    geometry = meta.get("kv_cache_geometry") if isinstance(meta.get("kv_cache_geometry"), dict) else {}
    dtype_size = DTYPE_BYTES.get(dtype)
    kv_per_token = None
    if geometry.get("complete") and dtype_size is not None:
        kv_per_token = int(
            2 * int(geometry["num_layers"]) * int(geometry["num_key_value_heads"])
            * int(geometry["head_dim"]) * int(dtype_size)
        )
    sequence_tokens = int(max(0, context_length) + max(0, max_new_tokens))
    kv_cache = kv_per_token * sequence_tokens * max(1, int(batch_size)) if kv_per_token is not None else None
    overhead = None
    safety = None
    total = None
    if weights is not None:
        overhead = int(weights * WEIGHTS_OVERHEAD_RATIO + FRAMEWORK_FIXED_BYTES
                       + max(0, int(batch_size) - 1) * PER_EXTRA_BATCH_OVERHEAD_BYTES)
        subtotal = weights + (kv_cache or 0) + overhead
        safety = max(int(subtotal * SAFETY_MARGIN_RATIO), MIN_SAFETY_MARGIN_BYTES)
        total = subtotal + safety
    available = gpu.get("available_vram_bytes") or gpu.get("vram_bytes")
    ratio = (total / available) if (total is not None and available) else None
    if kv_per_token is None:
        verdict = "UNKNOWN"
        verdict_reason = "缺少架构 KV Cache 维度（层数/头数/隐藏维度），无法可靠估算显存。"
    elif total is None:
        verdict = "UNKNOWN"
        verdict_reason = "缺少参数量或权重文件大小，无法可靠估算显存。"
    elif not available:
        verdict = "UNKNOWN"
        verdict_reason = "未获取当前 GPU 可用显存，无法可靠判断。"
    elif ratio > RATIO_TIGHT:
        verdict = "INSUFFICIENT_VRAM"
        verdict_reason = f"预计需 {_round3(total / GIB)} GiB，超过 GPU 可用显存 {_round3(available / GIB)} GiB（或安全余量不足）。"
    elif ratio > RATIO_FIT:
        verdict = "TIGHT_VRAM"
        verdict_reason = f"预计需 {_round3(total / GIB)} GiB，占可用显存 {_round3(available / GIB)} GiB 的 {round(ratio * 100, 1)}%，余量较紧。"
    elif ratio > RATIO_COMPATIBLE:
        verdict = "COMPATIBLE_PENDING_VERIFICATION"
        verdict_reason = f"预计需 {_round3(total / GIB)} GiB，可用显存 {_round3(available / GIB)} GiB，预计可运行但需实际加载验证。"
    else:
        verdict = "COMPATIBLE"
        verdict_reason = f"预计需 {_round3(total / GIB)} GiB，可用显存 {_round3(available / GIB)} GiB，预计适合当前 GPU，仍需实际加载验证。"
    return {
        "estimate_version": ESTIMATE_VERSION,
        "dtype": dtype, "dtype_label": DTYPE_LABELS.get(dtype, dtype),
        "context_length": int(context_length), "max_new_tokens": int(max_new_tokens),
        "batch_size": max(1, int(batch_size)),
        "weights_bytes": weights, "weights_source": weights_source,
        "kv_cache_per_token_bytes": kv_per_token,
        "sequence_tokens_for_kv_cache": sequence_tokens,
        "kv_cache_bytes": kv_cache,
        "overhead_bytes": overhead,
        "safety_margin_bytes": safety,
        "estimated_total_bytes": total,
        "estimated_total_gib": _round3(total / GIB) if total is not None else None,
        "estimated_total_gb": _round3(total / GB) if total is not None else None,
        "gpu_vram_bytes": gpu.get("vram_bytes"),
        "gpu_vram_gib": gpu.get("vram_gib"),
        "gpu_vram_gb": gpu.get("vram_gb"),
        "gpu_available_vram_bytes": available,
        "utilization_ratio": round(ratio, 4) if ratio is not None else None,
        "utilization_percent": round(ratio * 100, 1) if ratio is not None else None,
        "verdict": verdict,
        "verdict_label": STATUS_LABELS.get(verdict, verdict),
        "verdict_reason": verdict_reason,
        "components": {
            "weights": _bytes_view(weights),
            "kv_cache": _bytes_view(kv_cache),
            "overhead": _bytes_view(overhead),
            "safety_margin": _bytes_view(safety),
            "estimated_total": _bytes_view(total),
            "gpu_vram": _bytes_view(gpu.get("vram_bytes")),
            "gpu_available_vram": _bytes_view(available),
        },
        "formula": {
            "weights": "parameter_count × bytes_per_element(dtype)",
            "kv_cache": "2(K+V) × layers × kv_heads × head_dim × bytes_per_element(dtype) × (context_length + max_new_tokens) × batch_size",
            "overhead": "weights × 7% + 350 MiB (+ 128 MiB × (batch_size-1))",
            "safety_margin": "max((weights + kv_cache + overhead) × 7%, 128 MiB)",
            "notation": "GiB = 1024^3 bytes；GB = 1000^3 bytes；估算为静态预检，不代表已验证通过。",
        },
        "environment": gpu,
    }


def estimate_disk(meta: dict[str, Any], *, dtype: str = "float16",
                  disk_free_bytes: int | None = None) -> dict[str, Any]:
    meta = meta if isinstance(meta, dict) else {}
    required_files = meta.get("required_files") if isinstance(meta.get("required_files"), list) else []
    download_bytes = 0
    missing_size = False
    for item in required_files:
        if not isinstance(item, dict) or not item.get("present", True):
            continue
        size = item.get("size")
        if type(size) is int and size >= 0:
            download_bytes += size
        else:
            missing_size = True
    weights, weights_source = _weights_bytes(meta, dtype)
    metadata_bytes = METADATA_DISK_OVERHEAD_BYTES
    logical_weight_bytes = weights
    base = logical_weight_bytes if logical_weight_bytes is not None else (download_bytes if download_bytes > 0 else None)
    temp_margin = int(math.ceil(base * DISK_TEMP_MARGIN_RATIO)) if base is not None else None
    required_disk = (base + metadata_bytes + temp_margin) if base is not None else None
    sufficient: bool | None = None
    if required_disk is not None and type(disk_free_bytes) is int:
        sufficient = required_disk <= disk_free_bytes
    return {
        "download_transfer_bytes": download_bytes if not missing_size else None,
        "download_transfer_known": not missing_size and bool(required_files),
        "logical_weight_bytes": logical_weight_bytes,
        "weights_source": weights_source,
        "metadata_overhead_bytes": metadata_bytes,
        "temp_margin_bytes": temp_margin,
        "required_disk_bytes": required_disk,
        "required_disk_gib": _round3(required_disk / GIB) if required_disk is not None else None,
        "required_disk_gb": _round3(required_disk / GB) if required_disk is not None else None,
        "free_disk_bytes": disk_free_bytes if type(disk_free_bytes) is int else None,
        "free_disk_gib": _round3(disk_free_bytes / GIB) if type(disk_free_bytes) is int else None,
        "sufficient": sufficient,
        "note": "磁盘按逻辑权重大小与 5% 临时余量估算；Mock 夹具权重载荷为小型人工文件，Download 进度使用实际传输字节。",
    }


def evaluate_compatibility(meta: dict[str, Any], *, gpu_profile: dict[str, Any] | None = None,
                           dtype: Any = "float16", context_length: Any = 4096,
                           max_new_tokens: Any = 0, batch_size: Any = 1,
                           disk_free_bytes: int | None = None,
                           environment: dict[str, Any] | None = None,
                           static_preflight: bool = True) -> dict[str, Any]:
    """完整静态兼容性预检；不联网、不启动服务器、不执行模型代码。"""
    meta = meta if isinstance(meta, dict) else {}
    env = normalize_gpu_profile(environment if environment is not None else gpu_profile)
    errors: list[str] = []
    warnings: list[str] = list(meta.get("warnings") or [])[:20]
    checks: list[dict[str, Any]] = []

    def add_check(check_id: str, label: str, status: str, detail: str, *, code: str = "") -> None:
        checks.append({"id": check_id, "label": label, "status": status, "detail": detail,
                       **({"code": code} if code else {})})

    dtype_ok, normalized_dtype, dtype_err = validate_dtype(dtype)
    if not dtype_ok:
        normalized_dtype = str(dtype or "float16")
    ctx_ok, ctx_value, ctx_err = normalize_context_length(context_length if context_length is not None else 4096)
    if not ctx_ok:
        ctx_value = 4096
    if ctx_err:
        warnings.append(ctx_err)
    try:
        tokens = int(max_new_tokens or 0)
        if tokens < 0:
            tokens = 0
    except (TypeError, ValueError):
        tokens = 0
    try:
        batch = max(1, int(batch_size or 1))
    except (TypeError, ValueError):
        batch = 1

    blocking: list[tuple[str, str]] = []
    unknown: list[tuple[str, str]] = []

    # 1) 元数据
    meta_ok = bool(meta) and not meta.get("errors_metadata")
    if not meta or not meta.get("model_type") and not meta.get("architecture"):
        add_check("metadata", "模型元数据", "fail", "缺少模型元数据。")
        blocking.append(("UNKNOWN", "缺少模型元数据，无法判断兼容性。"))
        meta_ok = False
    else:
        add_check("metadata", "模型元数据", "pass",
                  f"架构 {meta.get('architecture') or meta.get('model_type')} · 参数规模 {meta.get('parameter_count') or '未知'} · 格式 {meta.get('weight_format') or '未知'}")

    # 2) 公开访问
    if meta.get("gated"):
        add_check("public_access", "公开访问", "fail", "模型仓库为受限（gated），需要认证授权；当前仅支持公开模型。", code="GATED_UNSUPPORTED")
        blocking.append(("GATED_UNSUPPORTED", "模型为受限（gated）模型，暂不支持。"))
    elif meta.get("private"):
        add_check("public_access", "公开访问", "fail", "模型仓库为私有（private）；当前仅支持公开模型。", code="PRIVATE_UNSUPPORTED")
        blocking.append(("PRIVATE_UNSUPPORTED", "模型为私有模型，暂不支持。"))
    else:
        add_check("public_access", "公开访问", "pass", "公开模型仓库。")

    # 3) Safetensors 安全
    unsafe_files = list(meta.get("unsafe_weight_files") or [])
    weight_format = str(meta.get("weight_format") or "")
    has_declared_shards = bool(meta.get("shards") or meta.get("expected_shards"))
    has_safe_weights = (weight_format in {"safetensors", "safetensors-sharded", "safetensors-incomplete"}
                        or (has_declared_shards and weight_format != "unsafe"))
    if weight_format == "unsafe" or (not has_declared_shards
                                     and weight_format not in {"safetensors", "safetensors-sharded"}):
        detail = ("仓库仅包含不安全/非 Safetensors 权重：" + "、".join(unsafe_files[:4])) if unsafe_files else "未发现可用的 Safetensors 权重文件。"
        add_check("safetensors_safety", "安全权重格式", "fail", detail, code="UNSAFE_WEIGHTS")
        blocking.append(("UNSAFE_WEIGHTS", "未提供安全的 Safetensors 权重（拒绝 .bin/pickle 等格式）。"))
    elif unsafe_files:
        add_check("safetensors_safety", "安全权重格式", "warn",
                  "优先使用 Safetensors；已忽略仓库中的非安全权重：" + "、".join(unsafe_files[:4]))
    else:
        add_check("safetensors_safety", "安全权重格式", "pass", "仅使用 Safetensors 权重格式。")

    # 4) 远程代码
    if meta.get("requires_remote_code") or meta.get("auto_map_present"):
        add_check("remote_code", "远程代码策略", "fail",
                  "仓库配置包含 auto_map/trust_remote_code，需执行未知仓库 Python 代码；默认 trust_remote_code=False 并拒绝。",
                  code="REMOTE_CODE_REJECTED")
        blocking.append(("REMOTE_CODE_REJECTED", "模型需要执行仓库自带 Python 代码，默认拒绝。"))
    else:
        add_check("remote_code", "远程代码策略", "pass", "无需远程代码（trust_remote_code=False）。")

    # 5) 架构
    arch_supported = bool(meta.get("architecture_supported"))
    if not arch_supported:
        reason = str(meta.get("architecture_reason") or "架构不在受支持清单中")
        add_check("architecture", "模型架构", "fail", reason, code="UNSUPPORTED_ARCHITECTURE")
        blocking.append(("UNSUPPORTED_ARCHITECTURE", f"架构暂不支持：{reason}。"))
    else:
        add_check("architecture", "模型架构", "pass",
                  f"架构 {meta.get('architecture') or meta.get('model_type')} 在静态支持清单中（需实际加载验证）。")

    # 6) 精度 + 环境依赖
    if not dtype_ok:
        add_check("runtime_dtype", "推理精度", "fail", dtype_err, code="DEPENDENCY_MISSING")
        blocking.append(("DEPENDENCY_MISSING", dtype_err))
    elif normalized_dtype not in SUPPORTED_DTYPES:
        add_check("runtime_dtype", "推理精度", "fail", f"推理精度 {normalized_dtype} 未启用。", code="DEPENDENCY_MISSING")
        blocking.append(("DEPENDENCY_MISSING", f"推理精度 {normalized_dtype} 未启用。"))
    else:
        add_check("runtime_dtype", "推理精度", "pass", f"{DTYPE_LABELS.get(normalized_dtype, normalized_dtype)}")
        quant = meta.get("quantization_config")
        if isinstance(quant, dict) and quant.get("present"):
            warnings.append("仓库声明了量化配置；量化推理依赖可能未安装，静态估算仅按所选精度参数量计算。")

    min_tf = str(meta.get("min_transformers_version") or "")
    tf_version = str(env.get("transformers_version") or "")
    env_label = "历史参考环境" if env.get("reference_only") else ("模拟环境" if env.get("simulated") else "只读环境")
    if min_tf:
        if not tf_version:
            add_check("dependencies", "环境依赖", "warn", f"未获取 Transformers 版本（需要 >= {min_tf}，{env_label}）。")
            warnings.append(f"未获取 Transformers 版本，无法确认是否满足 >= {min_tf}；需实际验证。")
        elif not version_at_least(tf_version, min_tf):
            detail = f"Transformers {tf_version} 低于该架构要求的 {min_tf}（{env_label}）。"
            add_check("dependencies", "环境依赖", "fail", detail, code="DEPENDENCY_MISSING")
            blocking.append(("DEPENDENCY_MISSING", detail))
        else:
            add_check("dependencies", "环境依赖", "pass",
                      f"Transformers {tf_version} >= {min_tf}；PyTorch {env.get('pytorch_version') or env.get('torch_version') or '未知'}（{env_label}）。")
    else:
        add_check("dependencies", "环境依赖", "warn",
                  f"缺少架构最低依赖版本信息（{env_label}）；需实际加载验证。")
    gpu_selection = str(env.get("gpu_selection") or "")
    if gpu_selection and gpu_selection != "r9700":
        add_check("gpu_type", "GPU 型号", "warn", f"当前 GPU 型号 {gpu_selection} 未在验证基线中（仅单卡 R9700 历史基线）。")
        warnings.append(f"GPU 型号 {gpu_selection} 未在历史验证基线内；需实际验证。")

    # 7) 权重清单 / tokenizer 完整性
    if meta.get("missing_shards"):
        detail = "权重分片缺失：" + "、".join(str(x) for x in meta.get("missing_shards")[:6])
        add_check("weights_manifest", "权重分片清单", "fail", detail, code="UNKNOWN")
        unknown.append(("UNKNOWN", detail + "；无法可靠判断与下载。"))
    elif meta.get("header_failures"):
        detail = "Safetensors 头部解析失败：" + "；".join(str(x) for x in meta.get("header_failures")[:3])
        add_check("weights_manifest", "权重分片清单", "fail", detail, code="UNKNOWN")
        unknown.append(("UNKNOWN", detail + "；无法可靠判断。"))
    elif not has_safe_weights:
        add_check("weights_manifest", "权重分片清单", "fail", "缺少可验证的 Safetensors 分片。", code="UNSAFE_WEIGHTS")
    elif not meta.get("shards") and not meta.get("expected_shards"):
        add_check("weights_manifest", "权重分片清单", "fail", "未发现 Safetensors 权重分片。", code="UNKNOWN")
        unknown.append(("UNKNOWN", "未发现 Safetensors 权重分片，无法可靠判断。"))
    else:
        shards = list(meta.get("shards") or meta.get("expected_shards") or [])
        add_check("weights_manifest", "权重分片清单", "pass", f"{len(shards)} 个 Safetensors 权重分片清单完整。")

    tokenizer_present = meta.get("has_tokenizer")
    if tokenizer_present is None:
        tokenizer_present = bool((meta.get("tokenizer") or {}).get("present")) if isinstance(meta.get("tokenizer"), dict) else False
    if not tokenizer_present:
        add_check("tokenizer", "Tokenizer 文件", "fail", "缺少可读的 tokenizer.json / tokenizer_config.json。", code="UNKNOWN")
        unknown.append(("UNKNOWN", "缺少 tokenizer 文件，无法完成加载验证。"))
    else:
        add_check("tokenizer", "Tokenizer 文件", "pass", f"Tokenizer 类型：{meta.get('tokenizer_type') or '未知'}")

    # 8) 上下文长度
    model_ctx = meta.get("context_limit")
    if type(model_ctx) is int and model_ctx > 0 and ctx_value + tokens > model_ctx:
        detail = f"输入预算 {ctx_value} + 最大输出 {tokens} 超过模型上限 {model_ctx}。"
        add_check("context_limit", "上下文长度", "fail", detail, code="CONTEXT_EXCEEDS_LIMIT")
        blocking.append(("CONTEXT_EXCEEDS_LIMIT", detail))
    elif type(model_ctx) is int and model_ctx > 0:
        add_check("context_limit", "上下文长度", "pass", f"输入预算 {ctx_value} + 最大输出 {tokens} <= 模型上限 {model_ctx}。")
    else:
        add_check("context_limit", "上下文长度", "warn", "未解析到模型最大上下文长度，按所选上下文估算。")
        warnings.append("未解析到模型最大上下文长度，无法核对上下文是否超限。")

    # 9) 显存（权重 + KV Cache + 开销 + 安全余量）
    vram = estimate_vram(meta, gpu_profile=env, dtype=normalized_dtype, context_length=ctx_value,
                         max_new_tokens=tokens, batch_size=batch)
    vverdict = vram["verdict"]
    if vverdict == "INSUFFICIENT_VRAM":
        add_check("gpu_memory", "GPU 显存估算", "fail", vram["verdict_reason"], code="INSUFFICIENT_VRAM")
        blocking.append(("INSUFFICIENT_VRAM", vram["verdict_reason"]))
    elif vverdict == "TIGHT_VRAM":
        add_check("gpu_memory", "GPU 显存估算", "warn", vram["verdict_reason"], code="TIGHT_VRAM")
        warnings.append(vram["verdict_reason"])
    elif vverdict == "UNKNOWN":
        add_check("gpu_memory", "GPU 显存估算", "fail", vram["verdict_reason"], code="UNKNOWN")
        unknown.append(("UNKNOWN", vram["verdict_reason"]))
    elif vverdict == "COMPATIBLE":
        add_check("gpu_memory", "GPU 显存估算", "pass", vram["verdict_reason"])
    else:
        add_check("gpu_memory", "GPU 显存估算", "warn", vram["verdict_reason"], code="COMPATIBLE_PENDING_VERIFICATION")
        warnings.append(vram["verdict_reason"])

    # 10) 磁盘
    disk = estimate_disk(meta, dtype=normalized_dtype, disk_free_bytes=disk_free_bytes)
    if disk["sufficient"] is False:
        detail = f"需要约 {disk['required_disk_gib']} GiB 磁盘空间，当前可用 {disk['free_disk_gib']} GiB。"
        add_check("disk_space", "磁盘空间", "fail", detail, code="INSUFFICIENT_DISK")
        blocking.append(("INSUFFICIENT_DISK", detail))
    elif disk["sufficient"] is True:
        add_check("disk_space", "磁盘空间", "pass",
                  f"需要约 {disk['required_disk_gib']} GiB（含 5% 临时余量），可用 {disk['free_disk_gib']} GiB。")
    elif disk["required_disk_bytes"] is None:
        add_check("disk_space", "磁盘空间", "fail", "无法估算所需磁盘空间（权重信息不完整）。", code="UNKNOWN")
        unknown.append(("UNKNOWN", "无法估算所需磁盘空间。"))
    else:
        add_check("disk_space", "磁盘空间", "warn", f"需要约 {disk['required_disk_gib']} GiB；未获取当前可用磁盘空间。")
        warnings.append("未获取当前云端磁盘可用空间，无法完成磁盘预检。")

    status = "COMPATIBLE"
    if blocking:
        status = blocking[0][0]
    elif unknown:
        status = "UNKNOWN"
    elif vverdict in {"TIGHT_VRAM", "COMPATIBLE_PENDING_VERIFICATION"}:
        status = "TIGHT_VRAM" if vverdict == "TIGHT_VRAM" else "COMPATIBLE_PENDING_VERIFICATION"
    if not meta_ok and status == "COMPATIBLE":
        status = "UNKNOWN"
    reasons = [item[1] for item in (blocking or unknown)]
    if not reasons and status in {"TIGHT_VRAM", "COMPATIBLE_PENDING_VERIFICATION"}:
        reasons = [vram["verdict_reason"]]
    if status == "COMPATIBLE":
        reasons = [vram["verdict_reason"]]
    result = {
        "estimate_version": ESTIMATE_VERSION,
        "static_preflight": bool(static_preflight),
        "verified": False,
        "ok": status in {"COMPATIBLE", "COMPATIBLE_PENDING_VERIFICATION", "TIGHT_VRAM"},
        "status": status,
        "label": STATUS_LABELS.get(status, status),
        "detail": reasons[0] if reasons else STATUS_LABELS.get(status, status),
        "reasons": reasons,
        "blocking_issues": [item[1] for item in blocking],
        "unknown_issues": [item[1] for item in unknown],
        "selected_dtype": normalized_dtype,
        "selected_dtype_label": DTYPE_LABELS.get(normalized_dtype, normalized_dtype),
        "context_length": ctx_value,
        "max_new_tokens": tokens,
        "batch_size": batch,
        "checks": checks,
        "warnings": list(dict.fromkeys(warnings)),
        "vram": vram,
        "disk": disk,
        "environment": env,
        "environment_note": env.get("note") or (
            "结果基于本地 Mock 模拟资源数据，不代表真实云端 GPU。" if env.get("simulated") else ""),
        "note": "静态兼容性预检（不联网、不启动 GPU、不代表已通过实际加载验证）。",
    }
    return result
