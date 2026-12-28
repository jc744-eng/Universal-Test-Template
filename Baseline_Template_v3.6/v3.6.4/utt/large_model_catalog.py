"""v3.5.0 精选中大模型（7B+）离线适配目录：结构校验、显存/主机内存估算与生成参数规划。

边界与定位（仅标准库，不联网、不下载、不加载权重、不启动 GPU）：
- 本模块读取与模板同级的 ``model_catalog_v350.json``，为未来在真实云端环境
  （AMD Radeon AI PRO R9700 31.86 GiB 显存 + 约 24 GiB 容器主机内存上限，
  PyTorch 2.9.1+ROCm、Transformers 4.51.3）上验证候选模型提供统一的离线档案。
- 目录中所有条目均标记为 ``offline_adapted_pending_cloud_validation``，
  ``real_validation_status="not_run"``；``compatible`` 在真实验证前恒为 ``False``。
  离线估算“预计可容纳（LIKELY_FITS）”不等于真实云端验证通过。
- 不伪造 revision：所有条目 ``revision_policy="resolve_at_registration"``、
  ``pinned_revision=None``。仅 Qwen2.5-Coder-7B-Instruct 记录一个历史固定基线
  revision（``known_baseline_revision``），明确标注为历史基线，绝非当前解析结果。
- 资源估算公式见 ``model_catalog_v350.json`` 的 ``documentation`` 字段与本模块常量；
  估算用于排查明显不可行的候选（例如 14B 在主机内存/显存上的高风险），
  不能替代真实加载与推理验证。
"""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

SCHEMA_VERSION = "3.5.0"
REFERENCE_RUNTIME = {
    "gpu": "R9700",
    "vram_gib": 31.86,
    "host_ram_gib": 24.0,
    "torch": "2.9.1+rocm",
    "transformers": "4.51.3",
}

CATALOG_FILENAME = "model_catalog_v350.json"
GIB = 1024 ** 3

SUPPORTED_DTYPES = ("float16", "bfloat16", "float32")
DTYPE_BYTES = {"float16": 2, "bfloat16": 2, "float32": 4}
FAMILIES = ("qwen2", "qwen3", "mistral")
THINKING_SUPPORTED_FAMILIES = ("qwen3",)

STATUS_PENDING_CLOUD_VALIDATION = "offline_adapted_pending_cloud_validation"
REAL_VALIDATION_NOT_RUN = "not_run"

KNOWN_BASELINE_MODEL_ID = "mlc-qwen25-coder-7b"
KNOWN_BASELINE_REVISION = "c03e6d358207e414f1eca0bb1891e29f1db0e242"
HIGH_RISK_MODEL_ID = "mlc-qwen25-coder-14b"
HIGH_RISK_VERDICT = "HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION"

REQUIRED_MODEL_IDS = (
    "mlc-qwen25-coder-7b",
    "mlc-qwen3-8b",
    "mlc-mistral-7b-v03",
    "mlc-qwen25-coder-14b",
)

MIN_PARAMETER_COUNT = 7_000_000_000  # 本目录定位为中大模型（7B+）

# 资源估算启发式常量（与 JSON documentation 中的公式保持一致）。
ACTIVATION_BASE_MIN_GIB = 0.75          # 激活值固定下限
ACTIVATION_BASE_WEIGHTS_RATIO = 0.03    # 或取权重量的 3%，二者取大
ATTENTION_WORKSPACE_GIB_PER_1024_TOKENS = 0.04  # 注意力/长上下文工作区线性项
HOST_LOADING_OVERHEAD_RATIO = 0.02      # 主机侧加载临时开销（相对权重）
HOST_LOADING_FIXED_OVERHEAD_GIB = 0.5   # 框架/分词器/临时缓冲固定开销
TIGHT_VRAM_FRACTION = 0.90              # 超过 90% 视为显存紧张（TIGHT_VRAM）
DEFAULT_SAFETY_RATIO = 0.07             # 默认安全余量占名义显存比例
DEFAULT_GPU_VRAM_GIB = REFERENCE_RUNTIME["vram_gib"]
DEFAULT_HOST_RAM_GIB = REFERENCE_RUNTIME["host_ram_gib"]

VERDICTS = (
    "LIKELY_FITS",
    "TIGHT_VRAM",
    "INSUFFICIENT_VRAM",
    "HIGH_RISK_HOST_RAM",
    "HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION",
)
BLOCKING_VERDICTS = frozenset({
    "INSUFFICIENT_VRAM",
    "HIGH_RISK_HOST_RAM",
    "HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION",
})

COMPATIBILITY_STATUSES = (
    "PENDING_CLOUD_VALIDATION",
    "HIGH_RISK_PENDING_CLOUD_VALIDATION",
    "BLOCKED_RESOURCE_RISK",
)

THINK_OPEN_TAG = "<think>"
THINK_CLOSE_TAG = "</think>"

REQUIRED_PROFILE_FIELDS = (
    "model_id",
    "model_key",
    "display_name",
    "repository_id",
    "family",
    "architecture",
    "model_type",
    "parameter_count",
    "vocab_size",
    "context_window",
    "recommended_context_tokens",
    "supported_dtypes",
    "recommended_dtype",
    "min_transformers_version",
    "requires_trust_remote_code",
    "revision_policy",
    "pinned_revision",
    "known_baseline_revision",
    "known_baseline_revision_note",
    "source_type",
    "chat_template",
    "thinking_mode",
    "stop_sequences",
    "eos_token",
    "recommended_generation",
    "kv_cache_geometry",
    "weights_gib_by_dtype",
    "resource_estimate",
    "resource_risk",
    "status",
    "compat_pending",
    "real_validation_status",
    "schedulable",
    "notes",
)

_HEX40_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")
_FORBIDDEN_REVISION_KEYS = frozenset({
    "resolved_revision",
    "resolved_commit",
    "commit_sha",
    "commit_id",
    "current_revision",
    "head_revision",
})


class CatalogError(ValueError):
    """模型目录读取或结构错误。"""


class CatalogValidationError(CatalogError):
    """模型目录未通过结构校验。"""


# ---------------------------------------------------------------------------
# 路径与读取
# ---------------------------------------------------------------------------


def catalog_path() -> Path:
    """返回模型目录 JSON 路径：优先 UTT_MODEL_CATALOG_FILE 环境变量，否则使用随模板分发的目录。"""
    import os
    override = os.getenv("UTT_MODEL_CATALOG_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / CATALOG_FILENAME


def _resolve_path(path: Any) -> Path:
    if path is None:
        return catalog_path()
    if isinstance(path, Path):
        return path
    if isinstance(path, str) and path.strip():
        return Path(path)
    raise ValueError("path 必须是非空路径字符串或 Path。")


def _read_json(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogError(f"无法读取模型目录 {path.name}：{exc}") from exc
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CatalogError(f"模型目录 JSON 无法解析：{exc}") from exc
    if not isinstance(doc, dict):
        raise CatalogError("模型目录顶层必须是 JSON 对象。")
    return doc


def load_catalog(path: Any = None) -> dict:
    """读取并校验模型目录；校验失败抛出 CatalogValidationError（ValueError 子类）。"""
    doc = _read_json(_resolve_path(path))
    errors = validate_catalog(doc)
    if errors:
        shown = "；".join(errors[:10])
        more = f"（另有 {len(errors) - 10} 项错误）" if len(errors) > 10 else ""
        raise CatalogValidationError(f"模型目录校验失败：{shown}{more}")
    return doc


def list_models() -> list[dict]:
    """返回目录中全部模型档案的深拷贝列表（调用方修改不会影响后续读取）。"""
    return copy.deepcopy(load_catalog()["models"])


def get_model(key: str) -> dict | None:
    """按 model_id、model_key 或 repository_id 查找模型档案的深拷贝；未找到返回 None。

    匹配忽略大小写与首尾空白（repository_id 大小写不敏感是明确要求）。
    """
    if not isinstance(key, str):
        return None
    needle = key.strip().lower()
    if not needle:
        return None
    for profile in load_catalog()["models"]:
        candidates = (
            profile.get("model_id"),
            profile.get("model_key"),
            profile.get("repository_id"),
        )
        if any(isinstance(item, str) and item.strip().lower() == needle for item in candidates):
            return copy.deepcopy(profile)
    return None


# ---------------------------------------------------------------------------
# 数值与档案辅助
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(float(value)))


def _require_number(value: Any, name: str, *, positive: bool = False,
                    non_negative: bool = False) -> float:
    if not _is_number(value):
        raise ValueError(f"{name} 必须是有限数值。")
    number = float(value)
    if positive and number <= 0:
        raise ValueError(f"{name} 必须 > 0。")
    if non_negative and number < 0:
        raise ValueError(f"{name} 必须 >= 0。")
    return number


def _require_int(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数。")
    if value < minimum:
        raise ValueError(f"{name} 必须 >= {minimum}。")
    return value


def _round6(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def _resolve_profile(profile: Any) -> Mapping[str, Any]:
    """接受档案映射或目录键（model_id/model_key/repository_id）。"""
    if isinstance(profile, str):
        found = get_model(profile)
        if found is None:
            raise ValueError(f"未知模型档案：{profile!r}。")
        return found
    if isinstance(profile, Mapping):
        return profile
    raise ValueError("profile 必须是模型档案映射或目录键字符串。")


def _require_mapping(profile: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = profile.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"档案缺少对象字段 {key}。")
    return value


def _version_tuple(text: Any) -> tuple[int, ...]:
    raw = str(text or "").strip()
    match = re.match(r"^(\d+(?:\.\d+){0,3})", raw)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _expected_weights_gib(parameter_count: float, dtype: str) -> float:
    return float(parameter_count) * DTYPE_BYTES[dtype] / GIB


def weights_gib_by_dtype(parameter_count: float) -> dict[str, float]:
    """按 parameter_count * dtype_bytes / 2^30 计算各精度权重体积（GiB，四舍五入 3 位）。"""
    count = _require_number(parameter_count, "parameter_count", positive=True)
    return {dtype: round(_expected_weights_gib(count, dtype), 3) for dtype in SUPPORTED_DTYPES}


# ---------------------------------------------------------------------------
# 资源估算
# ---------------------------------------------------------------------------


def estimate_resources(profile: Mapping[str, Any], *, dtype: str | None = None,
                       context_tokens: int | None = None, max_new_tokens: int | None = None,
                       gpu_vram_gib: float = DEFAULT_GPU_VRAM_GIB,
                       host_ram_gib: float = DEFAULT_HOST_RAM_GIB,
                       safety_ratio: float = DEFAULT_SAFETY_RATIO) -> dict:
    """静态估算显存与主机内存占用（纯计算，不加载任何模型）。

    语义约定：
    - ``context_tokens`` 为进入 KV cache 的已有提示/上下文 token 数（默认取档案
      ``recommended_context_tokens``）；``max_new_tokens`` 为生成上限（默认取
      ``recommended_generation.max_new_tokens_default``）。总 KV token 数
      ``total_kv_tokens = context_tokens + max_new_tokens``，超过
      ``context_window`` 时抛出 ValueError。
    - KV cache 公式：``2 * layers * num_key_value_heads * head_dim * dtype_bytes
      * total_kv_tokens / 2^30`` GiB（K 与 V 各一份；dtype_bytes 为所选精度字节数）。
    - 激活/注意力工作区：``max(0.75, 0.03 * weights_gib) + total_kv_tokens / 1024 * 0.04`` GiB。
    - 安全余量：``safety_ratio * gpu_vram_gib`` GiB（默认 7%）。
    - 总显存：权重 + KV cache + 激活开销 + 安全余量。
    - 主机内存加载峰值：``weights_gib * 1.02 + 0.5`` GiB。当前加载器
      ``AutoModelForCausalLM.from_pretrained(...).to("cuda")`` 会先在主机 CPU
      内存物化完整权重，再拷贝到 GPU，因此峰值主机内存至少接近一份权重。
    - 判定（verdict）：显存与主机内存都不满足 →
      ``HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION``；仅主机内存不满足 →
      ``HIGH_RISK_HOST_RAM``；仅显存不满足 → ``INSUFFICIENT_VRAM``；
      显存占用 > 90% → ``TIGHT_VRAM``；否则 ``LIKELY_FITS``。
      所有结论均为静态估算，``requires_real_validation`` 恒为 True。
    """
    prof = _resolve_profile(profile)

    rec_dtype = prof.get("recommended_dtype")
    if dtype is None:
        dtype = rec_dtype
    if not isinstance(dtype, str) or dtype not in DTYPE_BYTES:
        raise ValueError("dtype 必须是 float16、bfloat16 或 float32。")
    supported = prof.get("supported_dtypes")
    if not isinstance(supported, (list, tuple)) or dtype not in supported:
        raise ValueError(f"dtype={dtype!r} 不在该模型档案的 supported_dtypes 中。")
    dtype_bytes = DTYPE_BYTES[dtype]

    gen = _require_mapping(prof, "recommended_generation")
    if context_tokens is None:
        context_tokens = prof.get("recommended_context_tokens")
    context_tokens = _require_int(context_tokens, "context_tokens", minimum=1)
    if max_new_tokens is None:
        max_new_tokens = gen.get("max_new_tokens_default")
    if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int) or max_new_tokens < 0:
        raise ValueError("max_new_tokens 必须是非负整数。")

    context_window = _require_int(prof.get("context_window"), "context_window", minimum=1)
    if context_tokens > context_window:
        raise ValueError(f"context_tokens={context_tokens} 超过模型上下文上限 {context_window}。")
    if context_tokens + max_new_tokens > context_window:
        raise ValueError(
            f"context_tokens + max_new_tokens = {context_tokens + max_new_tokens} "
            f"超过模型上下文上限 {context_window}。")

    gpu_vram = _require_number(gpu_vram_gib, "gpu_vram_gib", positive=True)
    host_ram = _require_number(host_ram_gib, "host_ram_gib", positive=True)
    safety = _require_number(safety_ratio, "safety_ratio", non_negative=True)
    if safety >= 1:
        raise ValueError("safety_ratio 必须 < 1。")

    parameter_count = _require_number(prof.get("parameter_count"), "parameter_count", positive=True)
    geo = _require_mapping(prof, "kv_cache_geometry")
    layers = _require_int(geo.get("layers"), "kv_cache_geometry.layers", minimum=1)
    hidden_size = _require_int(geo.get("hidden_size"), "kv_cache_geometry.hidden_size", minimum=1)
    num_heads = _require_int(geo.get("num_attention_heads"),
                             "kv_cache_geometry.num_attention_heads", minimum=1)
    kv_heads = _require_int(geo.get("num_key_value_heads"),
                            "kv_cache_geometry.num_key_value_heads", minimum=1)
    head_dim = _require_int(geo.get("head_dim"), "kv_cache_geometry.head_dim", minimum=1)
    if hidden_size != num_heads * head_dim:
        raise ValueError("kv_cache_geometry 不一致：hidden_size 必须等于 num_attention_heads * head_dim。")
    if kv_heads > num_heads:
        raise ValueError("kv_cache_geometry 不一致：num_key_value_heads 不能大于 num_attention_heads。")

    weights_gib = _expected_weights_gib(parameter_count, dtype)
    total_kv_tokens = context_tokens + max_new_tokens
    kv_cache_gib = (2 * layers * kv_heads * head_dim * dtype_bytes * total_kv_tokens) / GIB
    activation_base = max(ACTIVATION_BASE_MIN_GIB, ACTIVATION_BASE_WEIGHTS_RATIO * weights_gib)
    attention_workspace = total_kv_tokens / 1024.0 * ATTENTION_WORKSPACE_GIB_PER_1024_TOKENS
    activation_overhead_gib = activation_base + attention_workspace
    safety_margin_gib = safety * gpu_vram
    total_vram_gib = weights_gib + kv_cache_gib + activation_overhead_gib + safety_margin_gib
    vram_fraction = total_vram_gib / gpu_vram
    vram_headroom_gib = gpu_vram - total_vram_gib
    loading_peak_host_ram_gib = (weights_gib * (1.0 + HOST_LOADING_OVERHEAD_RATIO)
                                 + HOST_LOADING_FIXED_OVERHEAD_GIB)

    fits_vram = total_vram_gib <= gpu_vram
    fits_host_ram = loading_peak_host_ram_gib <= host_ram

    if not fits_vram and not fits_host_ram:
        verdict = "HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION"
    elif not fits_host_ram:
        verdict = "HIGH_RISK_HOST_RAM"
    elif not fits_vram:
        verdict = "INSUFFICIENT_VRAM"
    elif vram_fraction > TIGHT_VRAM_FRACTION:
        verdict = "TIGHT_VRAM"
    else:
        verdict = "LIKELY_FITS"

    reasons = [
        (f"权重估算：{parameter_count / 1e9:.2f}B 参数 × {dtype_bytes} 字节 / 2^30 = "
         f"{weights_gib:.3f} GiB（{dtype}）。"),
        (f"KV cache 估算：2 × {layers} 层 × {kv_heads} 个 KV 头 × {head_dim} 头维 × "
         f"{dtype_bytes} 字节 × {total_kv_tokens} tokens（context {context_tokens} + 生成 "
         f"{max_new_tokens}）/ 2^30 = {kv_cache_gib:.3f} GiB。"),
        (f"激活/注意力工作区估算：max({ACTIVATION_BASE_MIN_GIB}, "
         f"{ACTIVATION_BASE_WEIGHTS_RATIO} × 权重) + {total_kv_tokens}/1024 × "
         f"{ATTENTION_WORKSPACE_GIB_PER_1024_TOKENS} = {activation_overhead_gib:.3f} GiB。"),
        (f"安全余量：{safety:.0%} × {gpu_vram:g} GiB = {safety_margin_gib:.3f} GiB。"),
        (f"显存合计：{total_vram_gib:.3f} GiB / {gpu_vram:g} GiB = {vram_fraction:.1%}，"
         f"余量 {vram_headroom_gib:.3f} GiB。"),
        (f"主机内存加载峰值：{weights_gib:.3f} × {1.0 + HOST_LOADING_OVERHEAD_RATIO:.2f} + "
         f"{HOST_LOADING_FIXED_OVERHEAD_GIB} = {loading_peak_host_ram_gib:.3f} GiB"
         f"（上限 {host_ram:g} GiB）；当前加载器 from_pretrained(...).to('cuda') "
         f"会先在主机内存物化全部权重。"),
    ]
    if verdict == "LIKELY_FITS":
        reasons.append("判定 LIKELY_FITS：静态估算预计可容纳，但仍需真实云端加载与推理验证。")
    elif verdict == "TIGHT_VRAM":
        reasons.append("判定 TIGHT_VRAM：显存占用超过 90%，建议降低上下文长度或生成上限。")
    elif verdict == "INSUFFICIENT_VRAM":
        reasons.append("判定 INSUFFICIENT_VRAM：静态估算显存占用超过可用显存。")
    elif verdict == "HIGH_RISK_HOST_RAM":
        reasons.append("判定 HIGH_RISK_HOST_RAM：显存估算可容纳，但主机内存加载峰值超过上限，加载阶段可能 OOM。")
    else:
        reasons.append("判定 HIGH_RISK_LIKELY_OOM_PENDING_REAL_VALIDATION：显存与主机内存估算同时超出安全范围，"
                       "加载或推理极可能 OOM，真实验证前不得调度。")
    reasons.append("requires_real_validation=true：以上均为离线静态估算，未在真实 GPU 上加载或推理。")

    return {
        "estimator": "offline-static-v1",
        "real_validation": False,
        "requires_real_validation": True,
        "dtype": dtype,
        "dtype_bytes": dtype_bytes,
        "context_tokens": context_tokens,
        "max_new_tokens": max_new_tokens,
        "total_kv_tokens": total_kv_tokens,
        "parameters_billions": _round6(parameter_count / 1e9),
        "parameter_count": parameter_count,
        "weights_gib": _round6(weights_gib),
        "kv_cache_gib": _round6(kv_cache_gib),
        "activation_overhead_gib": _round6(activation_overhead_gib),
        "safety_margin_gib": _round6(safety_margin_gib),
        "total_vram_gib": _round6(total_vram_gib),
        "vram_fraction": _round6(vram_fraction),
        "vram_headroom_gib": _round6(vram_headroom_gib),
        "loading_peak_host_ram_gib": _round6(loading_peak_host_ram_gib),
        "gpu_vram_gib": gpu_vram,
        "host_ram_gib": host_ram,
        "safety_ratio": safety,
        "fits_vram": fits_vram,
        "fits_host_ram": fits_host_ram,
        "verdict": verdict,
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# 生成参数规划
# ---------------------------------------------------------------------------


def recommend_generation(profile: Mapping[str, Any], *, max_new_tokens: int | None = None,
                         do_sample: bool | None = None, temperature: float | None = None,
                         top_p: float | None = None, top_k: int | None = None,
                         thinking_enabled: bool | None = None) -> dict:
    """合并档案推荐值与调用方覆盖值，输出可直接用于请求的归一化生成参数。

    合并规则（与目录 documentation.generation_coalescing_rules 一致）：
    - ``do_sample=False``（默认，贪心解码）：``temperature``/``top_p``/``top_k``
      一律合并为 ``None``，不随请求发送；调用方即使传入也会被忽略并记入
      ``coalescing_notes``。
    - ``do_sample=True``：要求 ``temperature > 0``（有限数值）且
      ``0 < top_p <= 1``；未传入时使用档案 ``recommended_generation`` 的采样回退值。
    - ``top_k``：仅接受 ``None`` 或整数；``<= 0`` 归一为 ``None``（不启用 top-k 过滤）；
      贪心模式下恒为 ``None``。
    - ``max_new_tokens``：取 ``min(max_new_tokens_cap, 传入值或 max_new_tokens_default)``，
      传入值必须为正整数，超过上限时截断并记录说明。
    - ``repetition_penalty`` 与 ``no_repeat_ngram_size`` 使用档案推荐值。
    - ``max_total_tokens = min(context_window, recommended_context_tokens + max_new_tokens)``：
      即为提示上下文预留 ``recommended_context_tokens``，再加本次生成上限，但不超过模型上下文窗口。
    - Qwen3 thinking 默认关闭：``chat_template_kwargs={"enable_thinking": False}``；
      显式启用时传 ``{"enable_thinking": True}``。不支持 thinking 的模型若请求启用，
      抛出 ValueError（不静默忽略）。
    """
    prof = _resolve_profile(profile)
    gen = _require_mapping(prof, "recommended_generation")
    notes: list[str] = []

    # do_sample
    if do_sample is None:
        recommended_sample = gen.get("do_sample", False)
        if not isinstance(recommended_sample, bool):
            raise ValueError("档案 recommended_generation.do_sample 必须是布尔值。")
        do_sample = recommended_sample
    elif not isinstance(do_sample, bool):
        raise ValueError("do_sample 必须是布尔值。")

    # max_new_tokens
    default_new = _require_int(gen.get("max_new_tokens_default"),
                               "max_new_tokens_default", minimum=1)
    cap_new = _require_int(gen.get("max_new_tokens_cap"), "max_new_tokens_cap", minimum=1)
    if default_new > cap_new:
        raise ValueError("档案 max_new_tokens_default 不能大于 max_new_tokens_cap。")
    if max_new_tokens is None:
        requested = default_new
    else:
        if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int):
            raise ValueError("max_new_tokens 必须是正整数。")
        if max_new_tokens <= 0:
            raise ValueError("max_new_tokens 必须 >= 1。")
        requested = max_new_tokens
    effective_new = min(requested, cap_new)
    capped = effective_new < requested
    if capped:
        notes.append(f"max_new_tokens 请求 {requested} 超过档案上限 {cap_new}，已截断为 {cap_new}。")

    # thinking
    thinking_cfg = _require_mapping(prof, "thinking_mode")
    thinking_supported = bool(thinking_cfg.get("supported"))
    if thinking_enabled is None:
        enabled = bool(thinking_cfg.get("default_enabled")) and thinking_supported
    elif not isinstance(thinking_enabled, bool):
        raise ValueError("thinking_enabled 必须是布尔值。")
    elif thinking_enabled and not thinking_supported:
        raise ValueError(
            f"模型 {prof.get('model_id')!r} 不支持 thinking 模式，不能设置 thinking_enabled=True。")
    else:
        enabled = thinking_enabled and thinking_supported
    if enabled:
        notes.append("已显式启用 thinking 模式：需通过 chat_template_kwargs 传入 enable_thinking=true，"
                     "并按 thinking 解析规则保留原始输出与 content。")
    elif thinking_supported:
        notes.append("thinking 模式保持关闭（默认）：chat_template_kwargs.enable_thinking=false，"
                     "以控制测试生成的 token 预算。")

    chat_template = _require_mapping(prof, "chat_template")
    template_family = chat_template.get("family") or prof.get("family")
    if thinking_supported:
        template_kwargs: dict[str, Any] = {"enable_thinking": bool(enabled)}
    else:
        template_kwargs = {}

    # 采样参数合并
    if do_sample:
        temp_raw = temperature if temperature is not None else gen.get("temperature")
        temp = _require_number(temp_raw, "temperature", positive=True)
        p_raw = top_p if top_p is not None else gen.get("top_p")
        p_value = _require_number(p_raw, "top_p", positive=True)
        if p_value > 1.0:
            raise ValueError("top_p 必须满足 0 < top_p <= 1。")
        k_raw = top_k if top_k is not None else gen.get("top_k")
        if k_raw is None:
            k_value = None
        elif isinstance(k_raw, bool) or not isinstance(k_raw, int):
            raise ValueError("top_k 必须是整数或 null。")
        elif k_raw <= 0:
            k_value = None
            notes.append("top_k <= 0 视为禁用 top-k 过滤，已归一为 None。")
        else:
            k_value = k_raw
        if k_value is None and k_raw is None:
            notes.append("top_k 为 null：采样时不启用 top-k 过滤（请求中省略）。")
        notes.append(f"do_sample=true：发送 temperature={temp}、top_p={p_value}"
                     + (f"、top_k={k_value}。" if k_value is not None else "，不发送 top_k。"))
    else:
        temp = None
        p_value = None
        k_value = None
        if temperature is not None or top_p is not None or top_k is not None:
            notes.append("do_sample=false（贪心解码）：temperature/top_p/top_k 被合并忽略，不随请求发送。")
        else:
            notes.append("do_sample=false（贪心解码）：不发送 temperature/top_p/top_k。")

    repetition_penalty = _require_number(gen.get("repetition_penalty", 1.05),
                                         "repetition_penalty", positive=True)
    no_repeat_ngram = gen.get("no_repeat_ngram_size", 0)
    if isinstance(no_repeat_ngram, bool) or not isinstance(no_repeat_ngram, int) or no_repeat_ngram < 0:
        raise ValueError("no_repeat_ngram_size 必须是非负整数。")

    context_window = _require_int(prof.get("context_window"), "context_window", minimum=1)
    recommended_context = _require_int(prof.get("recommended_context_tokens"),
                                       "recommended_context_tokens", minimum=1)
    if recommended_context > context_window:
        raise ValueError("档案 recommended_context_tokens 不能大于 context_window。")
    max_total_tokens = min(context_window, recommended_context + effective_new)

    stop_sequences = prof.get("stop_sequences")
    if not isinstance(stop_sequences, (list, tuple)):
        raise ValueError("档案 stop_sequences 必须是列表。")
    eos_token = prof.get("eos_token")
    if not isinstance(eos_token, str) or not eos_token:
        raise ValueError("档案 eos_token 必须是非空字符串。")

    parse_output = bool(thinking_supported and enabled and thinking_cfg.get("parse_output"))

    return {
        "do_sample": do_sample,
        "temperature": temp,
        "top_p": p_value,
        "top_k": k_value,
        "repetition_penalty": repetition_penalty,
        "no_repeat_ngram_size": no_repeat_ngram,
        "max_new_tokens": effective_new,
        "max_new_tokens_requested": requested,
        "max_new_tokens_capped": capped,
        "max_total_tokens": max_total_tokens,
        "max_total_tokens_rule": "min(context_window, recommended_context_tokens + max_new_tokens)",
        "stop_sequences": list(stop_sequences),
        "eos_token": eos_token,
        "chat_template_family": template_family,
        "chat_template_kwargs": template_kwargs,
        "thinking_mode": {"enabled": enabled, "parse_output": parse_output},
        "coalescing_notes": notes,
    }


# ---------------------------------------------------------------------------
# thinking 输出解析
# ---------------------------------------------------------------------------


def extract_thinking_output(text: str, profile: Mapping[str, Any]) -> dict:
    """从模型原始文本中拆分 thinking 块与最终 content（纯字符串处理，不执行任何内容）。

    - 不支持 thinking（或 ``parse_output`` 为 false）的模型：原样返回
      ``{"thinking": "", "content": text, "raw": text, "has_thinking": False,
      "truncated_thinking": False}``。
    - 支持 thinking 的模型：
      * 文本不含 ``<think>`` 开头标签：视为没有 thinking，content 原样返回；
      * 含成对 ``<think>...</think>``：thinking 为标签内文本（去掉首尾空白），
        content 为闭合标签之后的内容（与标签前可能存在的文本拼接后去掉首尾空白）；
      * 只有 ``<think>`` 没有 ``</think>``（输出被截断）：thinking 为开标签后的
        全部内容，content 为空，``truncated_thinking=True``。
    - 返回值始终保留 ``raw``（原始文本）与 ``content``。
    """
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串。")
    prof = _resolve_profile(profile)
    cfg = _require_mapping(prof, "thinking_mode")
    raw = text
    if not (cfg.get("supported") is True and cfg.get("parse_output") is True):
        return {
            "thinking": "",
            "content": text,
            "raw": raw,
            "has_thinking": False,
            "truncated_thinking": False,
        }
    open_idx = text.find(THINK_OPEN_TAG)
    if open_idx == -1:
        return {
            "thinking": "",
            "content": text,
            "raw": raw,
            "has_thinking": False,
            "truncated_thinking": False,
        }
    prefix = text[:open_idx]
    after_open = text[open_idx + len(THINK_OPEN_TAG):]
    close_idx = after_open.find(THINK_CLOSE_TAG)
    if close_idx == -1:
        return {
            "thinking": after_open.strip(),
            "content": prefix.strip(),
            "raw": raw,
            "has_thinking": True,
            "truncated_thinking": True,
        }
    thinking = after_open[:close_idx].strip()
    after_close = after_open[close_idx + len(THINK_CLOSE_TAG):]
    content = (prefix + after_close).strip()
    return {
        "thinking": thinking,
        "content": content,
        "raw": raw,
        "has_thinking": True,
        "truncated_thinking": False,
    }


# ---------------------------------------------------------------------------
# 兼容性评估与摘要
# ---------------------------------------------------------------------------


def _normalize_runtime(runtime: Any) -> dict:
    if runtime is None:
        return dict(REFERENCE_RUNTIME)
    if not isinstance(runtime, Mapping):
        raise ValueError("runtime 必须是映射或 None。")
    out = dict(REFERENCE_RUNTIME)
    for key in ("gpu", "torch", "transformers"):
        if key in runtime and runtime[key] is not None:
            value = runtime[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"runtime.{key} 必须是非空字符串。")
            out[key] = value.strip()
    for key in ("vram_gib", "host_ram_gib"):
        if key in runtime and runtime[key] is not None:
            out[key] = _require_number(runtime[key], f"runtime.{key}", positive=True)
    return out


def evaluate_compatibility(profile: Mapping[str, Any], runtime: Mapping[str, Any] | None = None) -> dict:
    """输出离线兼容性评估；真实验证前 ``compatible`` 恒为 False。

    状态：
    - ``BLOCKED_RESOURCE_RISK``：资源估算判定为阻塞性风险（含 14B 高风险档案）；
    - ``HIGH_RISK_PENDING_CLOUD_VALIDATION``：资源估算为 TIGHT_VRAM，待真实验证；
    - ``PENDING_CLOUD_VALIDATION``：资源估算预计可容纳，但仍需真实验证。
    """
    prof = _resolve_profile(profile)
    rt = _normalize_runtime(runtime)
    estimate = estimate_resources(prof, gpu_vram_gib=rt["vram_gib"], host_ram_gib=rt["host_ram_gib"])
    verdict = estimate["verdict"]
    risk_flag = prof.get("resource_risk")

    reasons: list[str] = [
        "仅完成离线适配与静态估算：尚未在真实云端 GPU 上加载权重或执行推理，"
        "真实验证前 compatible 恒为 false。",
        f"档案状态：{prof.get('status')}；real_validation_status="
        f"{prof.get('real_validation_status', REAL_VALIDATION_NOT_RUN)}。",
    ]
    reasons.extend(estimate["reasons"])

    thinking_cfg = prof.get("thinking_mode")
    if isinstance(thinking_cfg, Mapping) and thinking_cfg.get("supported") is True:
        reasons.append("该模型支持 thinking：默认必须通过 chat_template_kwargs="
                       "{\"enable_thinking\": false} 关闭；显式启用时需解析 thinking 块并保留原始输出与 content。")

    dependency_ok = True
    min_tf = prof.get("min_transformers_version")
    if isinstance(min_tf, str) and min_tf.strip():
        current_tf = _version_tuple(rt.get("transformers"))
        required_tf = _version_tuple(min_tf)
        if current_tf and required_tf and current_tf < required_tf:
            dependency_ok = False
            reasons.append(f"运行环境 Transformers {rt.get('transformers')} 低于该模型离线适配最低版本 {min_tf}。")

    resource_blocked = verdict in BLOCKING_VERDICTS or risk_flag == HIGH_RISK_VERDICT
    if resource_blocked:
        status = "BLOCKED_RESOURCE_RISK"
        reasons.append(f"资源判定为 {verdict}：该档案在真实验证前不得调度，"
                       "也不得静默替换为当前加载器不支持的量化变体。")
    elif verdict == "TIGHT_VRAM":
        status = "HIGH_RISK_PENDING_CLOUD_VALIDATION"
        reasons.append("资源判定为 TIGHT_VRAM：显存余量偏紧，列为高风险待云端验证。")
    else:
        status = "PENDING_CLOUD_VALIDATION"
        if dependency_ok:
            reasons.append("资源判定为 LIKELY_FITS：离线估算预计可容纳，仍需真实云端加载与推理验证后才能改变状态。")

    return {
        "model_id": prof.get("model_id"),
        "repository_id": prof.get("repository_id"),
        "status": status,
        "compatible": False,
        "pending_cloud_validation": True,
        "blocked": resource_blocked,
        "schedulable": False,
        "verdict": verdict,
        "reasons": reasons,
        "resource_estimate": estimate,
        "recommended_dtype": prof.get("recommended_dtype"),
        "supported_dtypes": list(prof.get("supported_dtypes") or []),
        "requires_trust_remote_code": bool(prof.get("requires_trust_remote_code", False)),
        "dependency_ok": dependency_ok,
        "runtime": rt,
        "real_validation_status": prof.get("real_validation_status", REAL_VALIDATION_NOT_RUN),
        "real_validation": False,
    }


def catalog_summary() -> dict:
    """返回目录摘要：模型数量、每个模型的兼容性状态，并显式声明未做真实验证。"""
    doc = load_catalog()
    models: list[dict] = []
    for profile in doc["models"]:
        compat = evaluate_compatibility(profile)
        models.append({
            "model_id": profile.get("model_id"),
            "model_key": profile.get("model_key"),
            "repository_id": profile.get("repository_id"),
            "display_name": profile.get("display_name"),
            "family": profile.get("family"),
            "parameter_count": profile.get("parameter_count"),
            "recommended_dtype": profile.get("recommended_dtype"),
            "context_window": profile.get("context_window"),
            "recommended_context_tokens": profile.get("recommended_context_tokens"),
            "status": profile.get("status"),
            "real_validation_status": profile.get("real_validation_status"),
            "compatibility_status": compat["status"],
            "verdict": compat["verdict"],
            "compatible": False,
            "pending_cloud_validation": True,
            "blocked": compat["blocked"],
            "schedulable": compat["schedulable"],
        })
    return {
        "schema_version": doc["schema_version"],
        "catalog_name": doc.get("catalog_name", ""),
        "reference_runtime": dict(REFERENCE_RUNTIME),
        "model_count": len(models),
        "models": models,
        "notes": ("所有条目均为离线适配档案：仅完成静态结构、资源估算与生成参数合并规则校验，"
                  "尚未在 R9700 等真实云端 GPU 上加载或推理；离线“预计可容纳”不代表真实可用，"
                  "14B 档案为高风险阻塞项，真实验证前不得调度。"),
        "no_real_validation_claim": True,
    }


# ---------------------------------------------------------------------------
# 目录结构校验
# ---------------------------------------------------------------------------


def _scan_commit_tokens(value: Any, path: str, model_id: str | None,
                        errors: list[str]) -> None:
    """拒绝任何企图伪造或预先固定 revision 的 40 位 commit 标识。"""
    if isinstance(value, str):
        for match in _HEX40_RE.finditer(value):
            token = match.group(0)
            # _validate_profile 以档案根为 "" 扫描，历史基线字段的路径即该字段名本身。
            allowed = (
                model_id == KNOWN_BASELINE_MODEL_ID
                and path == "known_baseline_revision"
                and token == KNOWN_BASELINE_REVISION
            )
            if not allowed:
                errors.append(
                    f"{path}: 出现 40 位 commit 标识 {token[:8]}…；目录不得伪造或预先解析 revision，"
                    "仅基准模型的 known_baseline_revision 允许记录历史基线。")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key.lower() in _FORBIDDEN_REVISION_KEYS and item not in (None, "", {}):
                errors.append(f"{child}: 目录不得包含已解析或固定的 revision 字段。")
            _scan_commit_tokens(item, child, model_id, errors)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_commit_tokens(item, f"{path}[{index}]", model_id, errors)


def _validate_profile(profile: Any, index: int, errors: list[str]) -> None:
    prefix = f"models[{index}]"
    if not isinstance(profile, Mapping):
        errors.append(f"{prefix}: 模型档案必须是 JSON 对象。")
        return

    model_id = profile.get("model_id")
    label = model_id if isinstance(model_id, str) and model_id.strip() else prefix

    def err(message: str) -> None:
        errors.append(f"{label}: {message}")

    missing = [field for field in REQUIRED_PROFILE_FIELDS if field not in profile]
    if missing:
        err(f"缺少必填字段：{', '.join(missing)}。")
        return

    # ---- 标识与基础字段 ----
    for field in ("model_id", "model_key", "display_name"):
        value = profile.get(field)
        if not isinstance(value, str) or not value.strip():
            err(f"{field} 必须是非空字符串。")
    repo_id = profile.get("repository_id")
    if (not isinstance(repo_id, str) or repo_id.count("/") != 1
            or any(not part or any(ch.isspace() for ch in part) for part in repo_id.split("/"))):
        err("repository_id 必须是 owner/name 形式。")
    family = profile.get("family")
    if family not in FAMILIES:
        err(f"family 必须是 {FAMILIES} 之一。")
    if profile.get("model_type") != family:
        err("model_type 必须与 family 一致。")
    architecture = profile.get("architecture")
    if not isinstance(architecture, str) or not architecture.endswith("ForCausalLM"):
        err("architecture 必须是 *ForCausalLM 架构名。")
    vocab_size = profile.get("vocab_size")
    if isinstance(vocab_size, bool) or not isinstance(vocab_size, int) or vocab_size <= 0:
        err("vocab_size 必须是正整数。")

    parameter_count = profile.get("parameter_count")
    if not _is_number(parameter_count) or float(parameter_count) < MIN_PARAMETER_COUNT:
        err(f"parameter_count 必须是 >= {MIN_PARAMETER_COUNT}（7B+）的有限数值。")
        parameter_count = None
    context_window = profile.get("context_window")
    if isinstance(context_window, bool) or not isinstance(context_window, int) or context_window <= 0:
        err("context_window 必须是正整数。")
        context_window = None
    recommended_context = profile.get("recommended_context_tokens")
    if (isinstance(recommended_context, bool) or not isinstance(recommended_context, int)
            or recommended_context <= 0):
        err("recommended_context_tokens 必须是正整数。")
    elif context_window is not None and recommended_context > context_window:
        err("recommended_context_tokens 不能大于 context_window。")

    # ---- 精度 ----
    supported = profile.get("supported_dtypes")
    if (not isinstance(supported, list) or not supported
            or any(not isinstance(item, str) or item not in DTYPE_BYTES for item in supported)
            or len(set(supported)) != len(supported)):
        err("supported_dtypes 必须是不含重复的非空列表，元素仅限 float16/bfloat16/float32。")
        supported = []
    recommended_dtype = profile.get("recommended_dtype")
    if recommended_dtype not in DTYPE_BYTES:
        err("recommended_dtype 必须是 float16/bfloat16/float32 之一。")
    elif supported and recommended_dtype not in supported:
        err("recommended_dtype 必须包含在 supported_dtypes 中。")

    min_tf = profile.get("min_transformers_version")
    if not isinstance(min_tf, str) or not _VERSION_RE.match(min_tf.strip()):
        err("min_transformers_version 必须是类似 '4.51.3' 的版本号字符串。")
    if profile.get("requires_trust_remote_code") is not False:
        err("requires_trust_remote_code 必须为 false（不得执行未经信任的远端仓库代码）。")

    # ---- revision 策略 ----
    if profile.get("revision_policy") != "resolve_at_registration":
        err("revision_policy 必须为 'resolve_at_registration'。")
    if profile.get("pinned_revision") is not None:
        err("pinned_revision 必须为 null（目录不得预先固定或伪造 revision）。")
    if profile.get("source_type") != "repo_id":
        err("source_type 必须为 'repo_id'。")
    baseline = profile.get("known_baseline_revision")
    baseline_note = profile.get("known_baseline_revision_note")
    if model_id == KNOWN_BASELINE_MODEL_ID:
        if baseline != KNOWN_BASELINE_REVISION:
            err("基准模型的 known_baseline_revision 必须等于历史固定基线 revision。")
        if not isinstance(baseline_note, str) or "historical" not in baseline_note.lower():
            err("基准模型必须提供 known_baseline_revision_note 并明确标注仅为历史基线（historical）。")
    else:
        if baseline is not None:
            err("仅基准模型可填写 known_baseline_revision，其余模型必须为 null。")
        if baseline_note is not None:
            err("仅基准模型可填写 known_baseline_revision_note，其余模型必须为 null。")

    # ---- 对话模板 ----
    chat_template = profile.get("chat_template")
    if not isinstance(chat_template, Mapping):
        err("chat_template 必须是对象。")
    else:
        if chat_template.get("family") != family:
            err("chat_template.family 必须与 family 一致。")
        if chat_template.get("add_generation_prompt") is not True:
            err("chat_template.add_generation_prompt 必须为 true。")
        if not isinstance(chat_template.get("default_kwargs"), Mapping):
            err("chat_template.default_kwargs 必须是对象。")

    # ---- thinking ----
    thinking = profile.get("thinking_mode")
    if not isinstance(thinking, Mapping):
        err("thinking_mode 必须是对象。")
    else:
        thinking_supported = thinking.get("supported")
        if not isinstance(thinking_supported, bool):
            err("thinking_mode.supported 必须是布尔值。")
            thinking_supported = None
        if thinking.get("default_enabled") is not False:
            err("thinking_mode.default_enabled 必须为 false。")
        disable_kwargs = thinking.get("disable_kwargs")
        if not isinstance(disable_kwargs, Mapping):
            err("thinking_mode.disable_kwargs 必须是对象。")
            disable_kwargs = None
        parse_output = thinking.get("parse_output")
        if not isinstance(parse_output, bool):
            err("thinking_mode.parse_output 必须是布尔值。")
        if not isinstance(thinking.get("notes"), str) or not thinking.get("notes", "").strip():
            err("thinking_mode.notes 必须是非空字符串。")
        if thinking_supported is True:
            if family not in THINKING_SUPPORTED_FAMILIES:
                err("仅 qwen3 系列允许 thinking_mode.supported=true。")
            if isinstance(disable_kwargs, Mapping) and disable_kwargs.get("enable_thinking") is not False:
                err("支持 thinking 的模型必须在 disable_kwargs 中提供 {\"enable_thinking\": false}。")
            if parse_output is not True:
                err("支持 thinking 的模型 parse_output 必须为 true。")
        elif thinking_supported is False:
            if isinstance(disable_kwargs, Mapping) and disable_kwargs:
                err("不支持 thinking 的模型 disable_kwargs 必须为空对象。")
            if parse_output is not False:
                err("不支持 thinking 的模型 parse_output 必须为 false。")
        if family == "qwen3" and thinking_supported is not True:
            err("qwen3 系列必须声明 thinking_mode.supported=true。")

    # ---- 停止符 ----
    stop_sequences = profile.get("stop_sequences")
    if (not isinstance(stop_sequences, list) or not stop_sequences
            or any(not isinstance(item, str) or not item for item in stop_sequences)):
        err("stop_sequences 必须是非空字符串列表。")
        stop_sequences = []
    eos_token = profile.get("eos_token")
    if not isinstance(eos_token, str) or not eos_token:
        err("eos_token 必须是非空字符串。")
    elif stop_sequences and eos_token not in stop_sequences:
        err("eos_token 必须包含在 stop_sequences 中。")

    # ---- 推荐生成参数 ----
    generation = profile.get("recommended_generation")
    if not isinstance(generation, Mapping):
        err("recommended_generation 必须是对象。")
    else:
        if generation.get("do_sample") is not False:
            err("recommended_generation.do_sample 推荐默认必须为 false（贪心解码）。")
        try:
            temperature = _require_number(generation.get("temperature"), "temperature", non_negative=True)
            if generation.get("do_sample") is True and temperature <= 0:
                err("do_sample=true 时 temperature 必须 > 0。")
        except ValueError as exc:
            err(f"recommended_generation.{exc}")
        try:
            top_p = _require_number(generation.get("top_p"), "top_p", positive=True)
            if top_p > 1:
                err("recommended_generation.top_p 必须 <= 1。")
        except ValueError as exc:
            err(f"recommended_generation.{exc}")
        top_k = generation.get("top_k")
        if top_k is not None and (isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1):
            err("recommended_generation.top_k 必须为 null 或 >= 1 的整数。")
        try:
            _require_number(generation.get("repetition_penalty"), "repetition_penalty", positive=True)
        except ValueError as exc:
            err(f"recommended_generation.{exc}")
        ngram = generation.get("no_repeat_ngram_size")
        if isinstance(ngram, bool) or not isinstance(ngram, int) or ngram < 0:
            err("recommended_generation.no_repeat_ngram_size 必须是非负整数。")
        default_new = generation.get("max_new_tokens_default")
        cap_new = generation.get("max_new_tokens_cap")
        valid_default = isinstance(default_new, int) and not isinstance(default_new, bool) and default_new > 0
        valid_cap = isinstance(cap_new, int) and not isinstance(cap_new, bool) and cap_new > 0
        if not valid_default:
            err("recommended_generation.max_new_tokens_default 必须是正整数。")
        if not valid_cap:
            err("recommended_generation.max_new_tokens_cap 必须是正整数。")
        if valid_default and valid_cap:
            if default_new > cap_new:
                err("max_new_tokens_default 不能大于 max_new_tokens_cap。")
            if context_window is not None and cap_new > context_window:
                err("max_new_tokens_cap 不能大于 context_window。")

    # ---- KV cache 几何 ----
    geometry = profile.get("kv_cache_geometry")
    geometry_ok = False
    if not isinstance(geometry, Mapping):
        err("kv_cache_geometry 必须是对象。")
    else:
        geometry_values: dict[str, int] = {}
        valid = True
        for field in ("layers", "hidden_size", "num_attention_heads", "num_key_value_heads",
                      "head_dim", "dtype_bytes"):
            item = geometry.get(field)
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                err(f"kv_cache_geometry.{field} 必须是正整数。")
                valid = False
            else:
                geometry_values[field] = item
        if valid:
            geometry_ok = True
            if geometry_values["hidden_size"] != geometry_values["num_attention_heads"] * geometry_values["head_dim"]:
                err("kv_cache_geometry 不一致：hidden_size 必须等于 num_attention_heads * head_dim。")
            if geometry_values["num_key_value_heads"] > geometry_values["num_attention_heads"]:
                err("kv_cache_geometry 不一致：num_key_value_heads 不能大于 num_attention_heads。")
            if recommended_dtype in DTYPE_BYTES and geometry_values["dtype_bytes"] != DTYPE_BYTES[recommended_dtype]:
                err("kv_cache_geometry.dtype_bytes 必须与 recommended_dtype 的字节数一致。")

    # ---- 权重表 ----
    weights_map = profile.get("weights_gib_by_dtype")
    if not isinstance(weights_map, Mapping):
        err("weights_gib_by_dtype 必须是对象。")
        weights_map = None
    else:
        if set(weights_map) != set(DTYPE_BYTES):
            err("weights_gib_by_dtype 必须且只能包含 float16/bfloat16/float32 三个键。")
        if parameter_count is not None:
            for dtype_name, dtype_bytes in DTYPE_BYTES.items():
                expected = _expected_weights_gib(float(parameter_count), dtype_name)
                value = weights_map.get(dtype_name)
                if not _is_number(value) or float(value) <= 0:
                    err(f"weights_gib_by_dtype.{dtype_name} 必须是正的有限数值。")
                elif abs(float(value) - expected) > 0.002:
                    err(f"weights_gib_by_dtype.{dtype_name}={value} 与 parameter_count * {dtype_bytes} / 2^30 "
                        f"= {expected:.6f} GiB 不一致。")

    # ---- 状态字段 ----
    if profile.get("status") != STATUS_PENDING_CLOUD_VALIDATION:
        err(f"status 必须为 '{STATUS_PENDING_CLOUD_VALIDATION}'。")
    if profile.get("compat_pending") is not True:
        err("compat_pending 必须为 true。")
    if profile.get("real_validation_status") != REAL_VALIDATION_NOT_RUN:
        err("real_validation_status 必须为 'not_run'（不得声称已真实验证）。")
    if profile.get("schedulable") is not False:
        err("schedulable 必须为 false（真实验证前不得调度）。")
    notes = profile.get("notes")
    if not isinstance(notes, str) or not notes.strip():
        err("notes 必须是非空字符串。")
    elif not _CJK_RE.search(notes):
        err("notes 必须以中文说明。")

    # ---- 预计算资源估算一致性 ----
    estimate_doc = profile.get("resource_estimate")
    computed = None
    try:
        computed = estimate_resources(profile)
    except (ValueError, TypeError, KeyError) as exc:
        err(f"无法根据档案计算资源估算：{exc}")
    if not isinstance(estimate_doc, Mapping):
        err("resource_estimate 必须是预计算对象。")
    elif computed is not None:
        for field in ("weights_gib", "kv_cache_gib", "activation_overhead_gib", "safety_margin_gib",
                      "total_vram_gib", "vram_fraction", "vram_headroom_gib",
                      "loading_peak_host_ram_gib"):
            value = estimate_doc.get(field)
            if not _is_number(value) or abs(float(value) - computed[field]) > 0.01:
                err(f"resource_estimate.{field} 与重新计算结果 {computed[field]:.6f} 不一致。")
        for field in ("dtype", "context_tokens", "max_new_tokens", "total_kv_tokens",
                      "fits_vram", "fits_host_ram", "verdict", "requires_real_validation"):
            if estimate_doc.get(field) != computed[field]:
                err(f"resource_estimate.{field} 与重新计算结果 {computed[field]!r} 不一致。")
        if estimate_doc.get("requires_real_validation") is not True:
            err("resource_estimate.requires_real_validation 必须为 true。")

    # ---- 高风险模型专项与兼容性 ----
    risk_flag = profile.get("resource_risk")
    if model_id == HIGH_RISK_MODEL_ID:
        if isinstance(geometry, Mapping):
            expected_geometry = {"layers": 48, "hidden_size": 5120, "num_attention_heads": 40,
                                 "num_key_value_heads": 8, "head_dim": 128}
            for field, expected_value in expected_geometry.items():
                if geometry.get(field) != expected_value:
                    err(f"14B 档案 kv_cache_geometry.{field} 应为 {expected_value}。")
        if profile.get("context_window") != 32768:
            err("14B 档案 context_window 应为 32768。")
        if profile.get("recommended_context_tokens") != 4096:
            err("14B 档案 recommended_context_tokens 应为 4096。")
        if parameter_count is not None and not (14.0e9 <= float(parameter_count) <= 15.5e9):
            err("14B 档案 parameter_count 应约为 14.8B（14.0e9–15.5e9）。")
        if weights_map is not None:
            weight16 = weights_map.get("float16")
            if not _is_number(weight16) or not (27.2 <= float(weight16) <= 27.8):
                err("14B 档案 FP16/BF16 权重应约为 27.5 GiB（27.2–27.8）。")
        if risk_flag != HIGH_RISK_VERDICT:
            err(f"14B 档案 resource_risk 必须为 {HIGH_RISK_VERDICT}。")
        if isinstance(estimate_doc, Mapping):
            if estimate_doc.get("verdict") != HIGH_RISK_VERDICT:
                err(f"14B 档案 resource_estimate.verdict 必须为 {HIGH_RISK_VERDICT}。")
            if estimate_doc.get("fits_vram") is not False:
                err("14B 档案默认估算显存不足，resource_estimate.fits_vram 必须为 false。")
            if estimate_doc.get("fits_host_ram") is not False:
                err("14B 档案主机内存加载峰值超过容器上限，resource_estimate.fits_host_ram 必须为 false。")
        try:
            compat = evaluate_compatibility(profile)
            if compat.get("status") != "BLOCKED_RESOURCE_RISK":
                err("14B 档案兼容性状态必须为 BLOCKED_RESOURCE_RISK。")
            if compat.get("compatible") is not False or compat.get("blocked") is not True:
                err("14B 档案必须 compatible=false 且 blocked=true（真实验证前不可调度）。")
        except (ValueError, TypeError, KeyError) as exc:
            err(f"14B 兼容性评估失败：{exc}")
    else:
        if risk_flag is not None:
            err("仅 14B 高风险档案可设置 resource_risk，其余模型必须为 null。")
        if isinstance(estimate_doc, Mapping) and estimate_doc.get("verdict") not in {"LIKELY_FITS", "TIGHT_VRAM"}:
            err("7B/8B 档案在参考环境下应预计可容纳（LIKELY_FITS 或 TIGHT_VRAM）。")
        try:
            compat = evaluate_compatibility(profile)
            if compat.get("status") not in {"PENDING_CLOUD_VALIDATION", "HIGH_RISK_PENDING_CLOUD_VALIDATION"}:
                err("非高风险档案兼容性状态应为 PENDING_CLOUD_VALIDATION 或 HIGH_RISK_PENDING_CLOUD_VALIDATION。")
            if compat.get("compatible") is not False:
                err("真实验证前 compatible 必须为 false。")
        except (ValueError, TypeError, KeyError) as exc:
            err(f"兼容性评估失败：{exc}")

    # ---- revision 伪造扫描 ----
    try:
        _scan_commit_tokens(profile, "", model_id if isinstance(model_id, str) else None, errors)
    except RecursionError:
        err("档案嵌套过深，无法完成 revision 扫描。")


def validate_catalog(doc: Any = None) -> list[str]:
    """校验模型目录结构，返回错误信息列表（空列表表示通过）。

    传入 ``doc=None`` 时读取随模板分发的 JSON 文件；传入字典时直接校验该字典，
    不修改输入。校验覆盖：schema/引用环境、必填字段、唯一标识、revision 未伪造、
    数值有限且为正、KV 几何一致性、精度子集、thinking 默认关闭、资源估算一致性、
    14B 高风险标记与兼容性阻塞状态等。
    """
    if doc is None:
        try:
            doc = _read_json(catalog_path())
        except CatalogError as exc:
            return [str(exc)]
    if not isinstance(doc, Mapping):
        return ["模型目录顶层必须是 JSON 对象。"]

    errors: list[str] = []
    if doc.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version 必须为 {SCHEMA_VERSION!r}。")
    if doc.get("no_real_validation_claim") is not True:
        errors.append("no_real_validation_claim 必须为 true。")
    if not isinstance(doc.get("notes"), str) or not doc.get("notes", "").strip():
        errors.append("顶层 notes 必须是非空字符串。")

    reference = doc.get("reference_runtime")
    if not isinstance(reference, Mapping):
        errors.append("缺少 reference_runtime 对象。")
    else:
        for key, expected in REFERENCE_RUNTIME.items():
            value = reference.get(key)
            if isinstance(expected, float):
                if not _is_number(value) or abs(float(value) - expected) > 1e-6:
                    errors.append(f"reference_runtime.{key} 必须为 {expected!r}。")
            elif value != expected:
                errors.append(f"reference_runtime.{key} 必须为 {expected!r}。")

    documentation = doc.get("documentation")
    if not isinstance(documentation, Mapping):
        errors.append("缺少 documentation 对象（需记录资源公式与生成参数合并规则）。")
    else:
        rules = documentation.get("generation_coalescing_rules")
        if not isinstance(rules, list) or not rules or any(not isinstance(item, str) or not item for item in rules):
            errors.append("documentation.generation_coalescing_rules 必须是非空字符串列表。")
        formulas = documentation.get("resource_formulas")
        if not isinstance(formulas, Mapping) or not formulas:
            errors.append("documentation.resource_formulas 必须是非空对象。")

    models = doc.get("models")
    if not isinstance(models, list):
        errors.append("models 必须是列表。")
        return errors
    if len(models) < 4:
        errors.append(f"models 至少需要 4 个条目，当前为 {len(models)}。")

    # 顶层其余字段同样不得含伪造 commit。
    for key, value in doc.items():
        if key == "models":
            continue
        _scan_commit_tokens(value, str(key), None, errors)

    seen_ids: dict[str, int] = {}
    seen_keys: dict[str, int] = {}
    seen_repos: dict[str, int] = {}
    for index, profile in enumerate(models):
        _validate_profile(profile, index, errors)
        if not isinstance(profile, Mapping):
            continue
        model_id = profile.get("model_id")
        model_key = profile.get("model_key")
        repo_id = profile.get("repository_id")
        if isinstance(model_id, str) and model_id.strip():
            if model_id in seen_ids:
                errors.append(f"model_id 重复：{model_id!r}（models[{seen_ids[model_id]}] 与 models[{index}]）。")
            else:
                seen_ids[model_id] = index
        if isinstance(model_key, str) and model_key.strip():
            if model_key in seen_keys:
                errors.append(f"model_key 重复：{model_key!r}（models[{seen_keys[model_key]}] 与 models[{index}]）。")
            else:
                seen_keys[model_key] = index
        if isinstance(repo_id, str) and repo_id.strip():
            repo_key = repo_id.strip().lower()
            if repo_key in seen_repos:
                errors.append(f"repository_id 重复：{repo_id!r}（models[{seen_repos[repo_key]}] 与 models[{index}]）。")
            else:
                seen_repos[repo_key] = index
        else:
            errors.append(f"models[{index}]: repository_id 必须是非空字符串。")

    for required_id in REQUIRED_MODEL_IDS:
        if required_id not in seen_ids:
            errors.append(f"models 缺少必需模型：{required_id}。")

    return errors
