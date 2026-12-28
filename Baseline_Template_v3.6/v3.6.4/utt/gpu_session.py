"""v3.5.4 单次 GPU 会话多目标批量推理：纯规划/兼容性/估算/校验函数（模板共享，无 IO/无网络）。

执行模式：
- independent：v3.5.3 传统独立执行（每个批量任务各自 AUP 任务/启动/预留，完全保留）。
- gpu_session_batch：兼容的 AUP 批量任务合并到同一次 GPU 会话（一次启动/一次模型加载/顺序多条独立请求），
  每个目标仍保留独立请求、独立上下文、独立响应与独立评价结果。

本模块只做确定性计划与校验；真实执行编排在 Web_Platform_v3.6/backend/gpu_session_service.py，
云端单会话多请求能力复用现有 AUP pipeline/cloud_worker（一次加载模型顺序生成，逐条 fsync 落盘）。
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Callable, Iterable, Mapping

from . import aup_settings

EXECUTION_MODES = ("independent", "gpu_session_batch")
DEFAULT_EXECUTION_MODE = "independent"

DEFAULT_SESSION_LIMITS: dict[str, Any] = {
    "max_requests_per_session": 20,
    "max_runtime_minutes": 20,
    "max_credits_per_session": None,  # inherit the task budget unless explicitly lowered
    "max_gpu_launches": None,
    "reserve_shutdown_seconds": 45,
}

# 性能估算配置：默认采用保守下界（aup_settings.GENERATION_TPS_FLOOR=8 tok/s），不是真实速度承诺。
DEFAULT_ESTIMATION_PROFILE: dict[str, Any] = {
    "schema": "utt-gpu-session-estimate/1",
    "source": "conservative_lower_bound_plus_phase1_reference",
    "generation_tps": float(aup_settings.GENERATION_TPS_FLOOR),
    "prefill_tps": 500.0,
    "server_start_seconds": 10.0,
    "env_setup_seconds": 10.0,
    "model_load_seconds": 40.0,
    "file_transfer_seconds": 5.0,
    "shutdown_seconds": 5.0,
    "reserve_shutdown_seconds": float(aup_settings.DEFAULT_RESERVE_SHUTDOWN_SECONDS),
    "estimated_tokens_per_source_char": 1.0 / 3.5,
    "chat_template_overhead_tokens": 32,
    "uncertainty_note": (
        "预计时间采用保守下界（生成 ≥8 tok/s、预填充 ≥500 tok/s、模型加载 40s）并叠加关机/回传预留；"
        "v3.5.3 第一阶段真实测量（R9700/Qwen2.5-Coder-7B-Instruct FP16）：GPU 启动 4.355s、环境准备 7.273s、"
        "模型加载 38.292s、单条请求输入 3089/输出 269 tokens 推理 11.808s（约 22.78 tok/s）、关机 3.74s。"
        "不同模型/项目/机器/输出长度会显著变化，估算值不是真实性能保证；实际以云端执行与账本为准。"),
    "measured_reference": {
        "source": "v3.5.3_phase1_real_cloud_validation",
        "gpu": "AMD Radeon AI PRO R9700",
        "model": "Qwen/Qwen2.5-Coder-7B-Instruct",
        "revision": "c03e6d358207e414f1eca0bb1891e29f1db0e242",
        "dtype": "float16",
        "server_start_seconds": 4.355,
        "env_setup_seconds": 7.273,
        "model_load_seconds": 38.292,
        "inference_seconds": 11.807739,
        "input_tokens": 3089,
        "output_tokens": 269,
        "tokens_per_second": 22.781668,
        "shutdown_seconds": 3.74,
        "aup_task_elapsed_seconds": 102.259,
        "note": "单条请求实测参考；非所有模型/项目的通用速度",
    },
}


def normalize_execution_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_EXECUTION_MODE
    if text not in EXECUTION_MODES:
        raise ValueError(f"execution_mode 仅支持 independent 或 gpu_session_batch（收到 {value!r}）。")
    return text


def _strict_int(value: Any, name: str, lo: int, hi: int) -> int:
    if type(value) is bool or not isinstance(value, int) or not (lo <= value <= hi):
        raise ValueError(f"{name} 须为 {lo}..{hi} 的整数。")
    return int(value)


def _strict_number(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (lo <= value <= hi):
        raise ValueError(f"{name} 须为 {lo}..{hi} 的有限数字。")
    return float(value)


def normalize_session_limits(raw: Any) -> dict[str, Any]:
    """校验并规范化会话限制（缺省用安全默认值；非法值直接拒绝，不静默回退）。"""
    limits = dict(DEFAULT_SESSION_LIMITS)
    if raw is None:
        return limits
    if not isinstance(raw, Mapping):
        raise ValueError("session_limits 须为对象。")
    allowed = set(DEFAULT_SESSION_LIMITS.keys())
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ValueError("session_limits 包含未知字段：" + "、".join(unknown))
    if "max_requests_per_session" in raw and raw["max_requests_per_session"] is not None:
        limits["max_requests_per_session"] = _strict_int(
            raw["max_requests_per_session"], "session_limits.max_requests_per_session",
            1, int(aup_settings.MAX_BATCH_REQUESTS))
    if "max_runtime_minutes" in raw and raw["max_runtime_minutes"] is not None:
        limits["max_runtime_minutes"] = _strict_int(
            raw["max_runtime_minutes"], "session_limits.max_runtime_minutes",
            int(aup_settings.MIN_RUNTIME_MINUTES), int(aup_settings.MAX_RUNTIME_MINUTES))
    if "max_credits_per_session" in raw and raw["max_credits_per_session"] is not None:
        limits["max_credits_per_session"] = _strict_number(
            raw["max_credits_per_session"], "session_limits.max_credits_per_session",
            0.001, float(aup_settings.MAX_CREDIT_VALUE))
    if "max_gpu_launches" in raw and raw["max_gpu_launches"] is not None:
        limits["max_gpu_launches"] = _strict_int(
            raw["max_gpu_launches"], "session_limits.max_gpu_launches", 1, 1000)
    if "reserve_shutdown_seconds" in raw and raw["reserve_shutdown_seconds"] is not None:
        limits["reserve_shutdown_seconds"] = _strict_int(
            raw["reserve_shutdown_seconds"], "session_limits.reserve_shutdown_seconds", 5, 300)
    return limits


def normalize_estimation_profile(raw: Any = None) -> dict[str, Any]:
    """可选的性能估算配置覆盖（仅允许已知数值字段；默认保守下界）。"""
    profile = json.loads(json.dumps(DEFAULT_ESTIMATION_PROFILE, ensure_ascii=False))
    if raw is None:
        return profile
    if not isinstance(raw, Mapping):
        raise ValueError("estimation_profile 须为对象。")
    numeric_keys = {
        "generation_tps": (0.5, 1000.0), "prefill_tps": (1.0, 100000.0),
        "server_start_seconds": (0.0, 600.0), "env_setup_seconds": (0.0, 600.0),
        "model_load_seconds": (0.0, 3600.0), "file_transfer_seconds": (0.0, 600.0),
        "shutdown_seconds": (0.0, 600.0), "reserve_shutdown_seconds": (5.0, 600.0),
        "estimated_tokens_per_source_char": (0.1, 2.0),
        "chat_template_overhead_tokens": (0.0, 4096.0),
    }
    applied: dict[str, Any] = {}
    for key, (lo, hi) in numeric_keys.items():
        if key in raw and raw[key] is not None:
            profile[key] = _strict_number(raw[key], f"estimation_profile.{key}", lo, hi)
            applied[key] = profile[key]
    if raw.get("source"):
        profile["source"] = "user_supplied_profile+" + str(raw.get("source"))[:80]
    profile["overrides_applied"] = applied
    if applied:
        profile["uncertainty_note"] = (
            str(profile.get("uncertainty_note") or "") +
            " 本次使用了用户提供的估算覆盖值（仅影响规划估算，不改变真实执行与账本）。")
    return profile


def estimate_prompt_tokens_from_chars(chars: Any, profile: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """从完整 Prompt 字符数估算输入 token（完整 prompt 由调用方按 build_prompt 计算）。"""
    prof = profile if isinstance(profile, Mapping) else DEFAULT_ESTIMATION_PROFILE
    if type(chars) is bool or not isinstance(chars, (int, float)) or not math.isfinite(float(chars)) or chars < 0:
        return {"estimated_input_tokens": None, "method": "unavailable", "prompt_chars": None}
    ratio = float(prof.get("estimated_tokens_per_source_char") or (1.0 / 3.5))
    overhead = float(prof.get("chat_template_overhead_tokens") or 0.0)
    tokens = int(math.ceil(float(chars) * ratio + overhead))
    return {
        "prompt_chars": int(chars),
        "estimated_input_tokens": max(1, tokens),
        "method": "full_prompt_chars/3.5+template_overhead",
        "ratio_tokens_per_char": round(ratio, 6),
        "chat_template_overhead_tokens": overhead,
        "basis": "v3.5.3 实测 10,823 字符 → 3,089 tokens（≈3.50 字符/token）；旧字符/4 估算曾低估约 1/3",
    }


# v3.5.5：单条请求上下文容量核对（完整输入 + 输出上限 vs 模型实际 max_total_tokens）。
# 估算（字符比值）按保守上浮核对；本地已有 tokenizer 时以精确计数为准。估算容量的口径：
# - 输入 token：精确计数（完整算式同云端 worker）或完整 Prompt 字符估算（estimate_prompt_tokens_from_chars）；
# - 硬上限：max_total_tokens（与 aup_service._runtime_adaptation / cloud_worker 的实际执行配置同源）；
# - 输出预算：请求级 max_new_tokens（同时不得超过 max_new_tokens_cap）。
CONTEXT_CAPACITY_SCHEMA = "utt-context-capacity/1"
CONTEXT_ESTIMATE_SAFETY_MARGIN = 0.15
CONTEXT_RISK_RATIO = 0.85


def _positive_int(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return int(value)
    return None


def normalize_context_budget(raw: Any) -> dict[str, Any]:
    """规范化模型上下文预算（由后端从实际运行时配置解析；本函数为纯函数，不读配置/不联网）。

    契约：context_limit 与 max_total_tokens 必须同时为正整数且 max_total_tokens <= context_limit；
    缺失/非法/不一致一律 available=False（调用方 fail-closed 阻塞）；绝不凭空补造 8192 等上限。
    """
    if not isinstance(raw, Mapping):
        return {"available": False, "error": "context_budget_missing"}
    if raw.get("available") is False:
        return {"available": False, "error": str(raw.get("error") or "context_budget_unavailable")[:300]}
    context_limit = _positive_int(raw.get("context_limit"))
    max_total = _positive_int(raw.get("max_total_tokens"))
    if context_limit is None and max_total is None:
        return {"available": False, "error": "context_limit_missing"}
    if context_limit is None:
        return {"available": False, "error": "context_limit_missing"}
    if max_total is None:
        return {"available": False, "error": "max_total_tokens_missing"}
    if max_total > context_limit:
        return {"available": False,
                "error": f"context_budget_inconsistent（max_total_tokens={max_total} > context_limit={context_limit}）"}
    return {
        "available": True,
        "context_limit": int(context_limit),
        "max_total_tokens": int(max_total),
        "recommended_context_tokens": _positive_int(raw.get("recommended_context_tokens")),
        "max_new_tokens_cap": _positive_int(raw.get("max_new_tokens_cap")),
        "budget_source": str(raw.get("budget_source") or raw.get("source") or "unspecified")[:160],
        "model": str(raw.get("model") or "")[:120],
        "dynamic": bool(raw.get("dynamic")),
    }


def _context_suggestions(*, limit_total: int, input_tokens: int, max_new_tokens: int,
                         exact: bool, input_exceeds: bool) -> list[str]:
    suggestions: list[str] = []
    remaining = limit_total - input_tokens
    if input_exceeds:
        suggestions.append(
            f"仅输入估算约 {input_tokens} tokens 已超过/逼近上下文总预算 {limit_total}："
            "请缩小目标范围（单文件/单方法目标）、减小 context_budget_tokens 或 context_files，或改选上下文上限更大的模型")
    elif remaining < max_new_tokens:
        allowed = max(1, remaining)
        suggestions.append(
            f"将 max_new_tokens 从 {max_new_tokens} 降到不超过 {allowed}（当前输入约 {input_tokens}，上限 {limit_total}）")
    else:
        suggestions.append("降低 max_new_tokens 输出预算或缩减提示词上下文，为实际 tokenizer 留出余量")
    suggestions.append("可把多文件/whole_project 目标拆成更小的单目标后分别规划（不会自动截断源码或提示词）")
    if not exact:
        suggestions.append(
            "估算并非精确 tokenizer 计数：如本地存在与模型匹配的 tokenizer，可启用本地精确计数作为可验证容量依据（预检不会联网下载）")
    return suggestions


def evaluate_context_capacity(*, estimated_input_tokens: Any, max_new_tokens: Any, budget_raw: Any,
                              prompt_chars: Any = None, exact_input_tokens: Any = None,
                              count_method: Any = None,
                              conservative_input_tokens: Any = None,
                              prompt_truncated_by_max_chars: bool = False) -> dict[str, Any]:
    """单条请求上下文容量核对（规划/预检/派发前共用同一口径）。

    - 精确计数（exact_input_tokens）：input + max_new > max_total_tokens 即拒绝；
    - 仅估算：estimated_input + max_new > max_total_tokens 拒绝；按 +15% 保守上浮后超限视为高风险并拒绝
      （要求调整任务或提供可验证的精确计数依据）；接近上限（>85%）标记 risk（不阻断但明确提示不确定性）；
    - 模型上下文预算缺失/非法/不一致：fail-closed 阻塞（不补造上限）。
    """
    budget = normalize_context_budget(budget_raw)
    max_new_int = _positive_int(max_new_tokens)
    prompt_chars_int = prompt_chars if (type(prompt_chars) is int and prompt_chars >= 0) else None
    exact_val = _positive_int(exact_input_tokens)
    est_val = _positive_int(estimated_input_tokens)
    cons_val = _positive_int(conservative_input_tokens)
    input_tokens = int(exact_val) if exact_val is not None else (int(est_val) if est_val is not None else 0)
    max_new_value = max_new_int or 0
    total = input_tokens + max_new_value
    est_field = int(est_val) if est_val is not None else (int(exact_val) if exact_val is not None else 0)
    if exact_val is not None:
        conservative = total
        cons_field = int(exact_val)
    elif est_val is not None:
        # 保守合计 = max(字符比估算 +15% 安全边际, 脚本感知保守估算) + 输出预算：
        # 脚本感知估算已对非 ASCII/中文按 >=1 token/字符 保守放大，不再对其重复叠加 +15%；
        # 对纯 ASCII 提示词两种口径一致（保守值 = ceil(est*1.15)+max_new，与 v3.5.5 初版相同）。
        cons_field = int(cons_val) if cons_val is not None else int(est_val)
        cons_base = max(int(math.ceil(int(est_val) * (1.0 + CONTEXT_ESTIMATE_SAFETY_MARGIN))), cons_field)
        conservative = cons_base + max_new_value
    else:
        conservative = total
        cons_field = 0
    limit_total = int(budget["max_total_tokens"]) if budget.get("available") else None
    context_limit = int(budget["context_limit"]) if budget.get("available") else None
    default_count_method = ("exact_local_tokenizer" if exact_val is not None
                            else ("estimate_chars_ratio" if est_val is not None else "unavailable"))
    out: dict[str, Any] = {
        "schema": CONTEXT_CAPACITY_SCHEMA,
        "status": "blocked", "blocking": True, "code": "", "message": "", "suggestions": [],
        "exact": False, "count_method": str(count_method or default_count_method),
        "input_tokens": input_tokens, "estimated_input_tokens": est_field,
        "exact_input_tokens": int(exact_val) if exact_val is not None else None,
        "prompt_chars": prompt_chars_int,
        "max_new_tokens": max_new_value, "total_tokens": total,
        "conservative_total_tokens": conservative,
        "conservative_input_tokens": cons_field,
        "context_limit": context_limit, "max_total_tokens": limit_total,
        "recommended_context_tokens": budget.get("recommended_context_tokens"),
        "max_new_tokens_cap": budget.get("max_new_tokens_cap"),
        "headroom_tokens": (limit_total - total) if limit_total is not None else 0,
        "budget_source": str(budget.get("budget_source") or ""),
        "prompt_truncated_by_max_chars": bool(prompt_truncated_by_max_chars),
        "uncertainty_note": "",
    }
    if max_new_int is None:
        out.update(code="max_new_tokens_invalid",
                   message="输出上限 max_new_tokens 缺失或非法，无法核对上下文容量；拒绝启动付费 GPU 推理。")
        return out
    if not budget.get("available"):
        out.update(code="context_budget_unavailable",
                   message=("无法从模型配置解析有效上下文上限（" + str(budget.get("error") or "unknown") + "）："
                            "拒绝在未确认上下文容量的情况下启动付费 GPU 推理。"),
                   suggestions=["确认模型目录/注册表快照的 context_limit 为正整数，或改用已验证的 legacy 基线模型"],
                   uncertainty_note="模型上下文配置缺失或异常时按 fail-closed 处理；不会用默认上限替代缺失配置。")
        return out
    assert limit_total is not None and context_limit is not None
    cap = budget.get("max_new_tokens_cap")
    if cap is not None and max_new_int > int(cap):
        out.update(code="max_new_tokens_exceeds_cap",
                   message=(f"max_new_tokens={max_new_int} 超过当前模型配置的输出上限 max_new_tokens_cap={cap}"
                            "（云端 worker 会直接拒绝该请求）。"),
                   suggestions=[f"将 max_new_tokens 降到 {cap} 以内"],
                   uncertainty_note="输出上限来自实际运行时配置（generation.max_new_tokens_cap）。")
        return out
    if exact_val is None and est_val is None:
        out.update(code="context_input_unknown",
                   message="无法估算完整提示词输入 Token（缺少可用估算/精确计数）；拒绝在未确认上下文容量时启动付费 GPU 推理。",
                   suggestions=["请确认目标文件存在且可构建完整 Prompt 后重试，或缩小目标范围"])
        return out

    def _apply_common(prefix_code: str, message: str, suggestions: list[str], note: str) -> dict[str, Any]:
        out.update(code=prefix_code, message=message, suggestions=suggestions, uncertainty_note=note)
        return out

    if exact_val is not None:
        out.update(exact=True, count_method=str(count_method or "exact_local_tokenizer"))
        exact_note = ("精确计数：本地 tokenizer 按聊天模板渲染后统计输入 token（与云端 worker 的模板/计数口径一致），"
                      "未联网下载。")
        if total > limit_total:
            return _apply_common(
                "context_limit_exceeded",
                (f"精确输入 {input_tokens} tokens + 输出上限 {max_new_int} = {total} tokens，超过模型上下文总预算 "
                 f"max_total_tokens={limit_total}（context_limit={context_limit}，来源 {out['budget_source']}）。"),
                _context_suggestions(limit_total=limit_total, input_tokens=input_tokens,
                                     max_new_tokens=max_new_int, exact=True,
                                     input_exceeds=input_tokens > limit_total),
                exact_note)
        out.update(status="ok", blocking=False, code="", message="", uncertainty_note=exact_note)
        return out

    input_tokens = int(est_val)
    out.update(exact=False, input_tokens=input_tokens, estimated_input_tokens=input_tokens,
               count_method=str(count_method or "estimate_chars_ratio"))
    base_note = (f"估算（非精确 tokenizer）：完整 Prompt 字符估算 + 脚本感知保守估算（非 ASCII/中文按 ≥1 token/字符），"
                 f"并按 +{int(round(CONTEXT_ESTIMATE_SAFETY_MARGIN * 100))}% 安全边际保守上浮核对；"
                 "实际 token 数随源码内容/中文比例/聊天模板变化，估算不是精确值。")
    if prompt_truncated_by_max_chars:
        base_note += " 注意：完整 Prompt 已达到 max_prompt_chars 上限（可能已被既有构建逻辑截断，需人工确认，本检查不会为适配上下文而截断内容）。"
    if total > limit_total:
        return _apply_common(
            "context_limit_exceeded",
            (f"预计输入 {input_tokens} tokens + 输出上限 {max_new_int} = {total} tokens，超过模型上下文总预算 "
             f"max_total_tokens={limit_total}（context_limit={context_limit}，来源 {out['budget_source']}）。"
             "估算模式已明确标记不确定性；预计超限的任务不会被当作就绪。"),
            _context_suggestions(limit_total=limit_total, input_tokens=input_tokens,
                                 max_new_tokens=max_new_int, exact=False,
                                 input_exceeds=input_tokens > limit_total),
            base_note)
    if conservative > limit_total:
        return _apply_common(
            "context_capacity_high_risk",
            (f"预计输入 {input_tokens} + 输出上限 {max_new_int} = {total} tokens 未超过 max_total_tokens={limit_total}，"
             f"但脚本感知保守估算输入 {cons_field} tokens（ASCII 按实测字符比、非 ASCII/中文按 ≥1 token/字符）"
             f"并加 +{int(round(CONTEXT_ESTIMATE_SAFETY_MARGIN * 100))}% 安全边际后合计 {conservative} tokens 超过上限（高估算风险）。"
             "估算显示高风险时必须调整任务，或提供可验证的容量依据（本地 tokenizer 精确计数）。"),
            _context_suggestions(limit_total=limit_total, input_tokens=input_tokens,
                                 max_new_tokens=max_new_int, exact=False,
                                 input_exceeds=input_tokens > limit_total),
            base_note)
    if total > limit_total * CONTEXT_RISK_RATIO:
        out.update(status="risk", blocking=False, code="",
                   message=(f"估算输入+输出 {total} tokens 接近上下文总预算 {limit_total}（余量 {limit_total - total} tokens，"
                            "非精确估算）；建议降低 max_new_tokens 或缩短上下文，或使用本地 tokenizer 精确计数。"),
                   uncertainty_note=base_note + " 估算占用超过上限 85%，存在低估风险（已按保守上浮核对未超限）。")
        return out
    out.update(status="ok", blocking=False, code="", message="", uncertainty_note=base_note)
    return out


def apply_prompt_char_limit(cap: dict[str, Any], chars: Any, limit: Any) -> dict[str, Any]:
    """Keep token diagnostics even when the independent character limit blocks this row."""
    if limit is None:
        return cap
    cap["prompt_char_limit"] = limit
    if type(limit) is not int or not 1 <= limit <= 2**53 - 1:
        cap.update(status="blocked", blocking=True, code="prompt_char_limit_invalid",
                   message="提示词字符上限无效。")
    elif type(chars) is not int or chars < 0:
        cap.update(status="blocked", blocking=True, code="prompt_chars_unavailable",
                   message="无法核对完整提示词的字符数，请重新规划。")
    elif chars > limit:
        cap.update(status="blocked", blocking=True, code="prompt_chars_exceeded",
                   message=f"提示词 {chars} 字符，超过本次上限 {limit} 字符。")
    return cap


def request_context_capacity(est: Mapping[str, Any]) -> dict[str, Any]:
    """由估算结果构造单条请求的上下文容量核对。

    - 旧估算回调完全未提供 context_budget 键 → not_checked（兼容 v3.5.4 纯规划单测；后端派发前复核）；
    - 显式提供 context_budget（含 None/非法/available=False）→ 按 fail-closed 规则核对。
    """
    if "context_budget" not in est:
        return {
            "schema": CONTEXT_CAPACITY_SCHEMA, "status": "not_checked", "blocking": False,
            "code": "", "message": "未提供模型上下文预算（旧估算回调）；后端派发前将再次核对。",
            "exact": False, "count_method": "not_checked",
            "input_tokens": int(est.get("estimated_input_tokens") or 0),
            "estimated_input_tokens": est.get("estimated_input_tokens"),
            "exact_input_tokens": None,
            "prompt_chars": est.get("prompt_chars"),
            "max_new_tokens": int(est.get("estimated_output_tokens") or 0),
            "total_tokens": int(est.get("estimated_input_tokens") or 0) + int(est.get("estimated_output_tokens") or 0),
            "conservative_total_tokens": None, "context_limit": None, "max_total_tokens": None,
            "recommended_context_tokens": None, "max_new_tokens_cap": None, "headroom_tokens": None,
            "budget_source": "", "prompt_truncated_by_max_chars": False, "uncertainty_note": "",
            "suggestions": [],
        }
    return evaluate_context_capacity(
        estimated_input_tokens=est.get("estimated_input_tokens"),
        max_new_tokens=est.get("estimated_output_tokens"),
        budget_raw=est.get("context_budget"),
        prompt_chars=est.get("prompt_chars"),
        exact_input_tokens=est.get("exact_input_tokens"),
        count_method=est.get("input_token_count_method"),
        conservative_input_tokens=est.get("conservative_input_tokens"),
        prompt_truncated_by_max_chars=bool(est.get("prompt_truncated_by_max_chars")),
    )


def estimate_prompt_tokens_conservative(text: Any, profile: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """脚本感知的保守输入 token 估算（用于容量门控；非精确 tokenizer）。

    - ASCII 字符：沿用完整 Prompt 实测比例（默认 1/3.5）+ 聊天模板开销；
    - 非 ASCII 字符（中文/日文/韩文等）：按 ≥1 token/字符 的保守假设计。扁平 chars/3.5 估算会把
      高密度 CJK 提示词严重低估（例如 22,000 汉字被估为约 6,318 tokens，实际约 22k tokens），
      导致付费启动后云端 worker 才报 INPUT_TOO_LONG；
    - 本地 tokenizer 可用时仍以精确计数为准；该函数只用于估算模式的风险上界核对，不截断任何内容。
    """
    if not isinstance(text, str):
        return {"conservative_input_tokens": None, "method": "unavailable",
                "ascii_chars": None, "non_ascii_chars": None}
    prof = profile if isinstance(profile, Mapping) else DEFAULT_ESTIMATION_PROFILE
    ratio = float(prof.get("estimated_tokens_per_source_char") or (1.0 / 3.5))
    overhead = float(prof.get("chat_template_overhead_tokens") or 0.0)
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    tokens = int(math.ceil(ascii_chars * ratio + non_ascii * 1.0 + overhead))
    ratio_label = round(1.0 / ratio, 3) if ratio > 0 else 3.5
    return {
        "conservative_input_tokens": max(1, tokens),
        "method": f"script_aware(ascii/{ratio_label}+non_ascii*1.0+template_overhead)",
        "ascii_chars": int(ascii_chars), "non_ascii_chars": int(non_ascii),
        "ratio_tokens_per_char": round(ratio, 6),
        "chat_template_overhead_tokens": overhead,
    }


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return value
    return value


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(_canonical(value), ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _model_source(payload: Mapping[str, Any]) -> str:
    source = str(payload.get("aup_model_source") or "").strip().lower()
    model_key = str(payload.get("aup_model_key") or "").strip()
    model_id = str(payload.get("aup_model_id") or "").strip()
    if model_key == "legacy:qwen":
        source = "legacy_baseline"
    if source in {"registry", "dynamic", "aup_registry_verified"}:
        source = "cloud_model_registry"
    if not source:
        if model_id or model_key.startswith("registry:"):
            source = "cloud_model_registry"
        elif model_key == "":
            source = "implicit_default"
        else:
            source = model_key
    return source


def session_compatibility_material(task: Mapping[str, Any]) -> dict[str, Any]:
    """构造会话兼容性材料：模型身份/固定 revision/dtype/清单/加载与生成参数/GPU/资源限制。

    逐请求可设置的 max_new_tokens 不进入 key（worker 按请求设置）；其余配置级参数不同必须拆分会话。
    """
    payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
    binding_raw = task.get("model_binding") if isinstance(task.get("model_binding"), Mapping) else \
        (payload.get("model_binding") if isinstance(payload.get("model_binding"), Mapping) else {})
    binding = {
        "model_mode": str(binding_raw.get("model_mode") or payload.get("model_mode") or task.get("model_mode") or "").lower(),
        "model_id": str(binding_raw.get("model_id") or payload.get("aup_model_id") or task.get("model_id") or ""),
        "source": str(binding_raw.get("source") or _model_source(payload)),
        "repository_id": str(binding_raw.get("repository_id") or payload.get("model") or task.get("model") or ""),
        "resolved_revision": str(binding_raw.get("resolved_revision") or payload.get("aup_model_revision") or "").lower(),
        "selected_dtype": str(binding_raw.get("selected_dtype") or payload.get("aup_dtype") or "").lower(),
        "manifest_digest": str(binding_raw.get("manifest_digest") or task.get("model_manifest_digest")
                               or payload.get("aup_model_manifest_digest") or "").lower(),
    }
    snapshot = payload.get("aup_model_snapshot") if isinstance(payload.get("aup_model_snapshot"), Mapping) else None
    snapshot_digest = canonical_sha256({
        "source": snapshot.get("source"), "model_id": snapshot.get("model_id"),
        "repository_id": snapshot.get("repository_id"), "resolved_revision": snapshot.get("resolved_revision"),
        "selected_dtype": snapshot.get("selected_dtype"), "manifest_digest": snapshot.get("verified_manifest_digest"),
        "verification_binding": snapshot.get("verification_binding"),
    }) if snapshot else ""
    material = {
        "schema": "utt-gpu-session-compat/1",
        "model_mode": str(payload.get("model_mode") or task.get("model_mode") or "").lower(),
        "model": str(payload.get("model") or task.get("model") or ""),
        "aup_model_source": _model_source(payload),
        "aup_model_id": str(payload.get("aup_model_id") or task.get("model_id") or ""),
        "aup_model_key": str(payload.get("aup_model_key") or ""),
        "aup_model_revision": str(payload.get("aup_model_revision") or binding["resolved_revision"]).lower(),
        "aup_dtype": str(payload.get("aup_dtype") or binding["selected_dtype"]).lower(),
        "model_manifest_digest": str(binding["manifest_digest"] or ""),
        "model_binding": binding,
        "aup_model_snapshot_digest": snapshot_digest,
        "max_prompt_chars": payload.get("max_prompt_chars"),
        "context_window": payload.get("context_window"),
        "startup_reserve_seconds": binding_raw.get("startup_reserve_seconds") or aup_settings.MIN_STARTUP_SECONDS,
        "aup_gpu_selection": str(payload.get("aup_gpu_selection") or aup_settings.VERIFIED_GPU_SELECTION),
        "aup_gpu_count": payload.get("aup_gpu_count", aup_settings.VERIFIED_GPU_COUNT),
        "aup_batch_mode": aup_settings.normalize_batch_mode(payload.get("aup_batch_mode")),
        "aup_do_sample": bool(payload.get("aup_do_sample", False)),
        "aup_temperature": payload.get("aup_temperature"),
        "aup_top_p": payload.get("aup_top_p"),
        "aup_top_k": payload.get("aup_top_k"),
        "aup_thinking_mode": str(payload.get("aup_thinking_mode") or "off").strip().lower(),
        "aup_runtime_minutes": int(payload.get("aup_runtime_minutes") or aup_settings.DEFAULT_RUNTIME_MINUTES),
        "aup_task_timeout_seconds": payload.get("aup_task_timeout_seconds"),
        "aup_max_credits": float(payload.get("aup_max_credits") or aup_settings.DEFAULT_MAX_CREDITS),
        "aup_cache_strategy": str(payload.get("aup_cache_strategy") or aup_settings.DEFAULT_CACHE_STRATEGY).lower(),
        "aup_allow_model_download": bool(payload.get("aup_allow_model_download", False)),
        "aup_auto_shutdown": bool(payload.get("aup_auto_shutdown", True)),
        "aup_auto_restart": bool(payload.get("aup_auto_restart", False)),
        "aup_reserve_shutdown_seconds": int(payload.get("aup_reserve_shutdown_seconds")
                                            or aup_settings.DEFAULT_RESERVE_SHUTDOWN_SECONDS),
    }
    return material


def session_compatibility_key(task: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    material = session_compatibility_material(task)
    return canonical_sha256(material), material


def _task_request_count(task: Mapping[str, Any]) -> int:
    focus = task.get("focus_files") or (task.get("payload") or {}).get("focus_files") or []
    if not isinstance(focus, (list, tuple)):
        return 0
    seen: list[str] = []
    for item in focus:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.append(text)
    return len(seen)


def _allowed_output_path(request_entry: Mapping[str, Any], task: Mapping[str, Any]) -> str:
    payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
    test_dir = payload.get("test_dir") or "tests"
    if isinstance(test_dir, (list, tuple)):
        test_dir = test_dir[0] if test_dir else "tests"
    try:
        from . import model_output as mo
        return mo.allowed_output_path_for_target(
            str(request_entry.get("target") or ""), str(test_dir), str(payload.get("framework") or ""))
    except Exception:  # noqa: BLE001
        return ""


def _split_reason_text(base: str, extra: dict[str, Any]) -> str:
    parts = [base]
    for key in ("max_requests_per_session", "runtime_minutes", "used_seconds", "limit_seconds",
                "next_request_seconds", "request_count"):
        if key in extra and extra[key] is not None:
            parts.append(f"{key}={extra[key]}")
    return "；".join(parts)


def _estimation_for_request(task: Mapping[str, Any], entry: Mapping[str, Any], *,
                            estimate_callback: Callable | None,
                            profile: Mapping[str, Any]) -> dict[str, Any]:
    payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
    max_new = int(payload.get("aup_max_new_tokens") or payload.get("max_tokens") or task.get("resolved_max_new_tokens") or 4096)
    est: dict[str, Any] = {"estimated_input_tokens": None, "prompt_chars": None,
                           "method": "unavailable", "estimated_output_tokens": max_new}
    # v3.5.5：由估算回调携带的模型上下文预算/精确 Token 计数/截断标记（缺失时为旧回调，不做容量阻断）
    _context_keys = ("isolation_error", "context_budget", "exact_input_tokens", "input_token_count_method",
                     "prompt_char_limit", "prompt_truncated_by_max_chars", "exact_count_detail",
                     "conservative_input_tokens", "conservative_estimate_method")
    if estimate_callback is not None:
        try:
            supplied = estimate_callback(task)
        except Exception as exc:  # noqa: BLE001
            supplied = {"error": f"{type(exc).__name__}: {exc}"}
        per_request = None
        if isinstance(supplied, Mapping) and isinstance(supplied.get("requests"), Mapping):
            per_request = supplied["requests"].get(str(entry.get("request_id") or ""))
        elif isinstance(supplied, Mapping) and supplied.get("request_id") == entry.get("request_id"):
            per_request = supplied
        if isinstance(per_request, Mapping) and per_request.get("estimated_input_tokens"):
            est.update({k: per_request.get(k) for k in
                        ("estimated_input_tokens", "prompt_chars", "prompt_sha256", "method", "basis") if per_request.get(k) is not None})
            if per_request.get("estimated_output_tokens"):
                est["estimated_output_tokens"] = int(per_request["estimated_output_tokens"])
            est["estimate_source"] = "full_prompt_estimate"
        elif isinstance(supplied, Mapping) and supplied.get("estimated_input_tokens") \
                and not isinstance(supplied.get("requests"), Mapping):
            est.update({k: supplied.get(k) for k in
                        ("estimated_input_tokens", "prompt_chars", "prompt_sha256", "method", "basis") if supplied.get(k) is not None})
            if supplied.get("estimated_output_tokens"):
                est["estimated_output_tokens"] = int(supplied["estimated_output_tokens"])
            est["estimate_source"] = "full_prompt_estimate"
        elif isinstance(supplied, Mapping) and supplied.get("error"):
            est["estimate_error"] = str(supplied["error"])[:200]
        # 上下文预算/精确计数：优先逐请求，其次顶层（estimate_aup_prompt_stats 顶层返回共同预算）。
        # 注意：显式存在但为 None/非法 的 context_budget 视为“配置缺失”并 fail-closed；
        # 仅当旧回调完全未提供该键时才标记 not_checked（兼容 v3.5.4 纯规划单测）。
        src_map = per_request if isinstance(per_request, Mapping) else supplied
        if isinstance(src_map, Mapping):
            for key in _context_keys:
                if key in src_map and src_map.get(key) is not None:
                    est[key] = src_map[key]
            if "context_budget" in src_map and "context_budget" not in est:
                est["context_budget"] = src_map.get("context_budget")
        if "context_budget" not in est and isinstance(supplied, Mapping) and "context_budget" in supplied:
            est["context_budget"] = supplied.get("context_budget")
    if est["estimated_input_tokens"] is None:
        legacy = task.get("estimated_input_tokens")
        if isinstance(legacy, (int, float)) and not isinstance(legacy, bool) and legacy > 0:
            est["estimated_input_tokens"] = int(legacy)
            est["method"] = "legacy_task_estimate(project_scale_char_estimate)"
            est["estimate_source"] = "legacy_project_scale"
        else:
            est["estimated_input_tokens"] = 0
            est["method"] = "missing_fallback_zero"
    tps = max(0.1, float(profile.get("generation_tps") or 8.0))
    prefill_tps = max(1.0, float(profile.get("prefill_tps") or 500.0))
    out_seconds = float(est["estimated_output_tokens"]) / tps
    prefill_seconds = float(est["estimated_input_tokens"]) / prefill_tps
    est["estimated_inference_seconds"] = round(out_seconds + prefill_seconds, 3)
    est["estimate_profile_source"] = str(profile.get("source") or "")
    est["uncertainty_note"] = str(profile.get("uncertainty_note") or "")
    return est


def summarize_context_capacity(capacities: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """聚合一组请求的上下文容量评估（最差状态 + 最大占用比例 + 最小余量）。"""
    caps = [c for c in capacities if isinstance(c, Mapping)]
    if not caps:
        return {"schema": CONTEXT_CAPACITY_SCHEMA, "status": "not_checked", "requests": 0,
                "exact_count": 0, "estimated_count": 0, "risk_count": 0, "blocked_count": 0,
                "max_total_tokens": None, "min_total_tokens": None, "max_total_ratio": None,
                "worst_headroom_tokens": None, "message": ""}
    statuses = [str(c.get("status") or "not_checked") for c in caps]
    if "blocked" in statuses:
        worst = "blocked"
    elif "risk" in statuses:
        worst = "risk"
    elif "ok" in statuses:
        worst = "ok"
    else:
        worst = "not_checked"
    ratios: list[float] = []
    headrooms: list[int] = []
    limits: list[int] = []
    for c in caps:
        try:
            total = float(c.get("total_tokens") or 0)
            limit = float(c.get("max_total_tokens") or 0)
            if limit > 0:
                ratios.append(round(total / limit, 4))
        except (TypeError, ValueError):
            pass
        head = c.get("headroom_tokens")
        if isinstance(head, int) and not isinstance(head, bool):
            headrooms.append(head)
        lim = c.get("max_total_tokens")
        if isinstance(lim, int) and not isinstance(lim, bool):
            limits.append(lim)
    notes: list[str] = []
    for c in caps:
        if c.get("status") in {"blocked", "risk"}:
            text = str(c.get("code") or "") or str(c.get("message") or "")
            if text and text not in notes:
                notes.append(text)
    return {
        "schema": CONTEXT_CAPACITY_SCHEMA, "status": worst, "requests": len(caps),
        "exact_count": sum(1 for c in caps if c.get("exact")),
        "estimated_count": sum(1 for c in caps if not c.get("exact") and c.get("status") != "not_checked"),
        "risk_count": statuses.count("risk"), "blocked_count": statuses.count("blocked"),
        "max_total_tokens": max(limits) if limits else None,
        "min_total_tokens": min(limits) if limits else None,
        "max_total_ratio": max(ratios) if ratios else None,
        "worst_headroom_tokens": min(headrooms) if headrooms else None,
        "message": "；".join(notes)[:400],
    }


def plan_gpu_sessions(tasks: Iterable[Mapping[str, Any]], *, limits: Any = None,
                      budget_max_credits_total: Any = None,
                      estimate_callback: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
                      profile_raw: Any = None) -> dict[str, Any]:
    """把 AUP 批量任务按兼容性分组成一个或多个 GPU 会话（确定性、不截断/丢弃目标）。

    - 非 AUP 任务不进入会话（passthrough_task_ids，由既有独立路径执行）。
    - aup_batch_mode=merged 的任务不能作为独立请求加入会话 → blocked_tasks（明确原因，不静默改变执行方式）。
    - 不兼容参数（模型/revision/dtype/清单/生成参数/GPU/运行时/预算/缓存策略）自动拆分为不同会话并说明原因。
    - v3.5.5 问题二：单个逻辑任务的请求数超过 max_requests_per_session 时，整个任务在计划阶段被阻塞
      （task_exceeds_session_request_limit，不送入任何会话；不会出现任何会话/派发超过硬上限）。
    - v3.5.5 问题四：逐请求核对上下文容量（完整提示词输入 + 输出上限 vs 模型 max_total_tokens）；
      估算超限/高风险/预算配置缺失时该任务在付费前阻塞（context_* 原因，不静默截断）。
    - 单会话超出请求数/运行时长容量时拆分为多个候选会话并写明拆分原因与新增预算。
    - 总预算不足或 GPU 启动次数超过上限时，超出部分会话标记 budget_blocked/launch_blocked（保留目标，不静默截断）。
    """
    limits_map = normalize_session_limits(limits)
    profile = normalize_estimation_profile(profile_raw)
    budget_cap = None
    if budget_max_credits_total is not None:
        if isinstance(budget_max_credits_total, bool) or not isinstance(budget_max_credits_total, (int, float)) \
                or not math.isfinite(float(budget_max_credits_total)) or float(budget_max_credits_total) <= 0:
            raise ValueError("budget.max_credits_total 须为正的有限数字或留空。")
        budget_cap = float(budget_max_credits_total)

    task_list = [dict(t) for t in (tasks or []) if isinstance(t, Mapping)]
    passthrough: list[str] = []
    blocked_tasks: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    group_order: list[str] = []
    warnings: list[str] = []
    max_requests = int(limits_map["max_requests_per_session"])
    planned_by_task: dict[str, dict[str, Any]] = {}

    for task in task_list:
        tid = str(task.get("task_id") or "")
        payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
        mode = str(payload.get("model_mode") or task.get("model_mode") or "").strip().lower()
        if mode != "aup":
            passthrough.append(tid)
            continue
        batch_mode = aup_settings.normalize_batch_mode(payload.get("aup_batch_mode"))
        if batch_mode != "independent":
            blocked_tasks.append({
                "task_id": tid, "reason": "session_mode_requires_independent_batch_mode",
                "detail": f"aup_batch_mode={batch_mode} 的合并请求任务不能加入多目标会话（不静默改变执行方式）；请改用 independent 或独立执行模式。",
            })
            continue
        focus_raw = task.get("focus_files") or payload.get("focus_files") or []
        if not isinstance(focus_raw, (list, tuple)):
            focus_raw = []
        unique_focus: list[str] = []
        for item in focus_raw:
            text = str(item or "").strip()
            if text and text not in unique_focus:
                unique_focus.append(text)
        if not unique_focus:
            blocked_tasks.append({"task_id": tid, "reason": "no_focus_files",
                                  "detail": "任务没有可用的目标源码文件（focus_files），无法生成会话请求。"})
            continue
        if task.get("duplicate") is True:
            # 重复跳过任务由启动逻辑处理，不占用会话请求
            passthrough.append(tid)
            continue
        task_hash = hashlib.sha256(tid.encode("utf-8")).hexdigest()[:6]
        request_plan = aup_settings.plan_batch_requests(
            unique_focus, "independent",
            test_dir=str(payload.get("test_dir") or "tests"),
            framework=str(payload.get("framework") or ""))
        planned_task_requests: list[dict[str, Any]] = []
        for entry in request_plan["requests"]:
            est = _estimation_for_request(task, entry,
                                          estimate_callback=estimate_callback, profile=profile)
            planned_task_requests.append({
                "entry": entry, "est": est,
                "context_capacity": apply_prompt_char_limit(
                    request_context_capacity(est), est.get("prompt_chars"),
                    payload.get("max_prompt_chars", est.get("prompt_char_limit"))),
            })
        task_request_count = len(planned_task_requests)
        if task_request_count <= 0:
            blocked_tasks.append({"task_id": tid, "reason": "no_requests",
                                  "detail": "任务未规划出任何独立推理请求，拒绝送入 GPU 会话。"})
            continue
        # 问题二：同一任务的全部请求必须位于同一会话；单个任务超过每会话硬上限 → 付费前明确拒绝
        if task_request_count > max_requests:
            blocked_tasks.append({
                "task_id": tid, "reason": "task_exceeds_session_request_limit",
                "detail": (f"单个逻辑任务包含 {task_request_count} 条独立推理请求，超过 max_requests_per_session={max_requests}；"
                           "同一任务的全部请求必须位于同一 GPU 会话且不可拆分，拒绝将该任务送入会话"
                           f"（未启动云端 GPU，未产生费用）。请减少该任务目标文件数、改用单目标任务，或提高 max_requests_per_session（当前 {max_requests}）。"),
                "request_count": task_request_count,
                "max_requests_per_session": max_requests,
                "requests": [{"target_file": it["entry"].get("target"),
                              "local_request_id": it["entry"].get("request_id")}
                             for it in planned_task_requests],
            })
            continue
        # 问题四：逐请求上下文容量核对；任一请求超限/高风险/配置缺失 → 整个任务在付费前阻塞（不静默截断）
        # 已明确未通过执行前检查（preflight.ok=False）的任务本就不会启动，其容量由执行前阶段复核，
        # 这里保留诊断信息但不重复改变 v3.5.4 的会话拆分行为（兼容既有回归/展示）。
        if isinstance(task.get("preflight"), Mapping) and task["preflight"].get("ok") is False:
            for item in planned_task_requests:
                cap = item["context_capacity"]
                if cap.get("blocking"):
                    item["context_capacity"] = {
                        **cap, "status": "not_checked", "blocking": False, "code": "",
                        "preflight_failed_note": True,
                        "message": "任务未通过执行前检查（preflight）；上下文容量由执行前阶段复核。",
                    }
        blocking = [it for it in planned_task_requests if it["context_capacity"].get("blocking")]
        if blocking:
            first_cap = blocking[0]["context_capacity"]
            code = str(first_cap.get("code") or "context_capacity_blocked")
            pieces: list[str] = []
            for it in planned_task_requests:
                cap = it["context_capacity"]
                if cap.get("blocking"):
                    pieces.append(f"{it['entry'].get('target')}: {cap.get('message') or code}")
            blocked_tasks.append({
                "task_id": tid, "reason": code,
                "detail": ("上下文容量预检未通过（未启动云端 GPU，未产生费用）：" + "；".join(pieces))[:1500],
                "suggestions": list(first_cap.get("suggestions") or [])[:6],
                "requests": [{"target_file": it["entry"].get("target"),
                              "request_id": it["entry"].get("request_id"),
                              "context_capacity": it["context_capacity"]}
                             for it in planned_task_requests],
            })
            continue
        planned_by_task[tid] = {"planned": planned_task_requests, "task_hash": task_hash}
        # The standalone key describes the submitted configuration. Once the
        # session limits are known, group on the actual GenerationConfig and timeout.
        material = session_compatibility_material(task)
        if not material["aup_do_sample"]:
            for field in ("aup_temperature", "aup_top_p", "aup_top_k"):
                material[field] = None
        if material["aup_task_timeout_seconds"] is None:
            runtime = min(material["aup_runtime_minutes"], limits_map["max_runtime_minutes"])
            material["aup_task_timeout_seconds"] = aup_settings.default_task_timeout_seconds(runtime)
        key = canonical_sha256(material)
        # Keep blocked requests visible with full token counts, without blocking unrelated work.
        if any(it["est"].get("isolation_error") for it in planned_task_requests):
            key = hashlib.sha256((key + "|prompt_isolation").encode()).hexdigest()
        if key not in groups:
            groups[key] = {"compatibility_key": key, "material": material, "tasks": []}
            group_order.append(key)
        groups[key]["tasks"].append(task)

    fixed_base = {
        "server_start_seconds": float(profile.get("server_start_seconds") or 0.0),
        "env_setup_seconds": float(profile.get("env_setup_seconds") or 0.0),
        "model_load_seconds": float(profile.get("model_load_seconds") or 0.0),
        "file_transfer_seconds": float(profile.get("file_transfer_seconds") or 0.0),
        "shutdown_seconds": float(profile.get("shutdown_seconds") or 0.0),
    }
    sessions: list[dict[str, Any]] = []
    session_counter = 0
    for key in group_order:
        group = groups[key]
        material = group["material"]
        runtime_minutes = min(int(limits_map["max_runtime_minutes"] or 20),
                              int(material.get("aup_runtime_minutes") or 20))
        configured_credits = float(material.get("aup_max_credits") or aup_settings.DEFAULT_MAX_CREDITS)
        credit_limit = limits_map.get("max_credits_per_session")
        session_credits = min(configured_credits, float(credit_limit)) if credit_limit is not None else configured_credits
        session_credits = round(max(0.001, session_credits), 6)
        reserve = max(int(material["aup_reserve_shutdown_seconds"]), int(limits_map["reserve_shutdown_seconds"]))
        fixed_base["reserve_shutdown_seconds"] = float(reserve)
        fixed_overhead = round(sum(fixed_base.values()), 3)
        capacity_seconds = round(runtime_minutes * 60.0, 3)
        usable_seconds = round(capacity_seconds - fixed_overhead, 3)

        def time_capacity(count: int, output: int) -> dict[str, Any]:
            return aup_settings.estimate_batch_capacity(
                runtime_minutes=runtime_minutes, reserve_shutdown_seconds=reserve,
                startup_seconds=material["startup_reserve_seconds"],
                request_count=count, max_new_tokens=output)

        current: dict[str, Any] | None = None
        split_detail: dict[str, Any] = {}
        for task in group["tasks"]:
            tid = str(task.get("task_id") or "")
            payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
            info = planned_by_task.get(tid) or {}
            planned_task_requests = list(info.get("planned") or [])
            task_hash = str(info.get("task_hash") or hashlib.sha256(tid.encode("utf-8")).hexdigest()[:6])
            task_requests_seconds = round(sum(float(x["est"]["estimated_inference_seconds"])
                                              for x in planned_task_requests), 3)
            task_request_count = len(planned_task_requests)
            max_output = max(int(it["est"]["estimated_output_tokens"]) for it in planned_task_requests)
            # 同一任务的全部请求保持在同一会话：若当前会话容纳不下，则整任务进入新会话
            if current is not None:
                projected_count = len(current["requests"]) + task_request_count
                projected_seconds = round(float(current["estimated_inference_seconds"]) + task_requests_seconds, 3)
                projected = time_capacity(projected_count, max(current["max_new_tokens"], max_output))
                if projected_count > max_requests:
                    split_detail = {
                        "reason": _split_reason_text(
                            "会话请求数达到上限（max_requests_per_session）", {
                                "max_requests_per_session": max_requests,
                                "request_count": len(current["requests"])}),
                        "previous_session_id": current["session_id"]}
                    current = None
                elif projected_seconds > usable_seconds:
                    split_detail = {
                        "reason": _split_reason_text(
                            "会话累计推理工作量超过可用时间窗口（保守估算）", {
                                "used_seconds": current["estimated_inference_seconds"],
                                "next_request_seconds": task_requests_seconds,
                                "limit_seconds": usable_seconds,
                                "runtime_minutes": runtime_minutes}),
                        "previous_session_id": current["session_id"]}
                    current = None
                elif projected["output_blocked"]:
                    # A timing-only split needs a second authorized session. Otherwise
                    # keep the entire group visible, with the minimum runtime below.
                    max_launches = limits_map.get("max_gpu_launches")
                    can_split = (budget_cap is not None
                                 and sum(s["upper_bound_credits"] for s in sessions) + session_credits <= budget_cap
                                 and (max_launches is None or len(sessions) < max_launches))
                    if can_split:
                        split_detail = {
                            "reason": "合并后超过可用时间窗口：" + projected["warning"],
                            "previous_session_id": current["session_id"]}
                        current = None
            if current is None:
                session_counter += 1
                session_id = f"gpusess-{session_counter:03d}-{hashlib.sha256((key + '|' + tid + '|' + str(session_counter)).encode()).hexdigest()[:8]}"
                current = {
                    "session_id": session_id, "session_index": session_counter,
                    "compatibility_key": key, "compatibility": dict(material),
                    "task_ids": [], "requests": [],
                    "request_count": 0,
                    "runtime_minutes": runtime_minutes,
                    "max_credits": session_credits,
                    "upper_bound_credits": session_credits,
                    "configured_max_credits": configured_credits,
                    "max_requests_per_session": max_requests,
                    "reserve_shutdown_seconds": reserve, "max_new_tokens": 0,
                    "capacity_seconds": capacity_seconds,
                    "usable_seconds": usable_seconds,
                    "fixed_overhead_seconds": fixed_overhead,
                    "fixed_overhead_breakdown": dict(fixed_base),
                    "estimated_input_tokens": 0, "estimated_output_tokens": 0,
                    "estimated_inference_seconds": 0.0,
                    "estimated_model_load_seconds": float(fixed_base["model_load_seconds"]),
                    "estimated_total_seconds": fixed_overhead,
                    "split_from_previous_reason": (split_detail.get("reason") or ""),
                    "split_from_previous_session_id": (split_detail.get("previous_session_id") or ""),
                    "budget_blocked": False, "launch_blocked": False,
                    "blocked_reasons": [],
                    "status": "planned",
                }
                sessions.append(current)
                split_detail = {}
            if tid not in current["task_ids"]:
                current["task_ids"].append(tid)
            for item in planned_task_requests:
                entry, est = item["entry"], item["est"]
                if est.get("isolation_error"):
                    current["blocked_reasons"].append(
                        f"prompt_isolation: {est['isolation_error']}，请拆分为单文件任务后重新规划。")
                req_seconds = float(est["estimated_inference_seconds"])
                req_uid = f"s{current['session_index']:03d}-{task_hash}-{entry['request_id']}"[:80]
                current["requests"].append({
                    "request_index": len(current["requests"]) + 1,
                    "request_uid": req_uid,
                    "local_request_id": entry["request_id"],
                    "task_id": tid,
                    "project_id": task.get("project_id") or "",
                    "project_name": task.get("project_name") or "",
                    "project_dir": task.get("project_dir") or payload.get("project_dir") or "",
                    "target_file": entry.get("target") or "",
                    "target_kind": task.get("target_kind") or "",
                    "target_symbol": task.get("symbol") or "",
                    "repeat_index": task.get("repeat_index") or 1,
                    "allowed_output_path": _allowed_output_path(entry, task),
                    "max_new_tokens": int(est["estimated_output_tokens"]),
                    "estimated_input_tokens": int(est["estimated_input_tokens"]),
                    "estimated_output_tokens": int(est["estimated_output_tokens"]),
                    "estimated_inference_seconds": req_seconds,
                    "context_capacity": dict(item["context_capacity"]),
                    "prompt_estimate": {k: est.get(k) for k in
                                        ("prompt_chars", "prompt_sha256", "method", "basis", "estimate_source",
                                         "estimate_profile_source", "uncertainty_note", "estimate_error")
                                        if est.get(k) is not None},
                })
                current["estimated_input_tokens"] += int(est["estimated_input_tokens"])
                current["estimated_output_tokens"] += int(est["estimated_output_tokens"])
                current["estimated_inference_seconds"] = round(
                    float(current["estimated_inference_seconds"]) + req_seconds, 3)
            current["request_count"] = len(current["requests"])
            current["max_new_tokens"] = max(current["max_new_tokens"], max_output)
            current["time_capacity"] = time_capacity(current["request_count"], current["max_new_tokens"])
    # 会话容量与固定开销：任何单条请求本身超出可用窗口 → 明确阻塞该请求所属会话（不静默丢弃）
    for session in sessions:
        session["estimated_total_seconds"] = round(
            session["fixed_overhead_seconds"] + session["estimated_inference_seconds"], 3)
        capacity = session["time_capacity"]
        timeout = session["compatibility"]["aup_task_timeout_seconds"]
        runtime_seconds = session["runtime_minutes"] * 60
        invalid_timeout = timeout is not None and (
            type(timeout) is not int
            or not runtime_seconds <= timeout <= runtime_seconds + aup_settings.MAX_TASK_TIMEOUT_OVERHEAD_SECONDS)
        session["fits_runtime"] = bool(not invalid_timeout and not capacity["output_blocked"]
                                       and session["estimated_inference_seconds"] <= session["usable_seconds"] + 1e-6)
        session["capacity_warning"] = not session["fits_runtime"]
        session["context_capacity_summary"] = summarize_context_capacity(
            r.get("context_capacity") for r in session["requests"])
        if invalid_timeout:
            reason = f"显式任务超时与会话时长 {session['runtime_minutes']} 分钟不兼容，请核对 aup_task_timeout_seconds。"
            session["blocked_reasons"].append(f"session_timeout_invalid（{reason}）")
            warnings.append(f"会话 {session['session_id']} 无法启动：{reason}")
        if capacity["output_blocked"]:
            reason = capacity["warning"] or "请求数量或输出时间预算无效，请重新规划。"
            session["blocked_reasons"].append(f"session_time_budget_exceeded（{reason}）")
            warnings.append(f"会话 {session['session_id']} 无法按当前预算启动：{reason}")
        elif session["capacity_warning"] and not invalid_timeout:
            warnings.append(
                f"会话 {session['session_id']} 预计推理 {session['estimated_inference_seconds']}s 超过可用窗口 "
                f"{session['usable_seconds']}s（运行时 {session['runtime_minutes']} 分钟）："
                "仍按计划执行，但云端 worker 会在剩余时间不足时停止派发后续请求、保存已完成结果并安全关机（可能部分完成）。")
        if session["context_capacity_summary"].get("status") == "risk":
            warnings.append(
                f"会话 {session['session_id']} 有请求的估算输入+输出接近模型上下文上限（>85%，非精确估算）："
                "建议降低 max_new_tokens/上下文长度，或使用本地 tokenizer 精确计数。")
        if session["request_count"] > max_requests:
            # 防御性断言：结构上不应发生（任务级已校验），不得静默放行超限会话
            session["blocked_reasons"].append(
                f"session_request_limit_exceeded（request_count={session['request_count']} > "
                f"max_requests_per_session={max_requests}）")
    # GPU 启动次数上限与总预算（按会话顺序累加；超出者标记 blocked，但保留其目标）
    launches_used = 0
    committed_credits = 0.0
    max_launches = limits_map.get("max_gpu_launches")
    for session in sessions:
        if session["blocked_reasons"]:
            session["status"] = "blocked"
            continue
        if max_launches is not None and launches_used + 1 > int(max_launches):
            session["launch_blocked"] = True
            session["blocked_reasons"].append(
                f"max_gpu_launches_exceeded（max_gpu_launches={max_launches}，当前已规划 {launches_used} 次启动）")
        elif budget_cap is not None and committed_credits + session["upper_bound_credits"] > budget_cap + 1e-9:
            session["budget_blocked"] = True
            session["blocked_reasons"].append(
                f"total_budget_insufficient（已规划上界 {round(committed_credits, 3)} + 本会话上界 "
                f"{session['upper_bound_credits']} > 总预算 {budget_cap}）")
        if session["blocked_reasons"]:
            session["status"] = "blocked"
        else:
            launches_used += 1
            committed_credits = round(committed_credits + session["upper_bound_credits"], 6)

    aup_tasks = [t for t in task_list
                 if str((t.get("payload") or {}).get("model_mode") or t.get("model_mode") or "").lower() == "aup"]
    independent_upper = round(sum(
        float((t.get("payload") or {}).get("aup_max_credits") or t.get("aup_max_credits_upper_bound") or 0.0)
        for t in aup_tasks), 6)
    planned_sessions = [s for s in sessions if s["status"] == "planned"]
    total_upper = round(sum(float(s["upper_bound_credits"]) for s in sessions), 6)
    total_request_count = sum(int(s["request_count"]) for s in sessions)
    planned_requests = sum(int(s["request_count"]) for s in planned_sessions)
    estimated_saved_upper = round(independent_upper - total_upper, 6)
    budget_shortfall = round(max(0.0, total_upper - budget_cap), 6) if budget_cap is not None else 0.0
    if budget_cap is not None and total_upper > budget_cap + 1e-9:
        warnings.append(
            f"总预算 {budget_cap} 不足以覆盖全部候选会话上界 {total_upper}（缺口 {budget_shortfall}）："
            "超出部分的会话将被阻塞（不会擅自启动未经授权的 GPU 会话）。")
    if any(s.get("launch_blocked") for s in sessions):
        warnings.append("部分候选会话超过 max_gpu_launches 上限并被阻塞（目标保留，未静默截断）。")
    if any(b.get("reason") == "task_exceeds_session_request_limit" for b in blocked_tasks):
        warnings.append(
            f"部分逻辑任务的独立请求数超过 max_requests_per_session={max_requests} 上限，已在计划阶段阻塞"
            "（未送入任何会话；不会静默突破请求上限或截断任务）。")
    if any(str(b.get("reason") or "").startswith("context_") for b in blocked_tasks):
        warnings.append(
            "部分逻辑任务未通过上下文容量预检（完整提示词输入 + 输出上限 vs 模型 max_total_tokens），"
            "已在计划阶段阻塞（未启动云端 GPU；不会静默截断源码/提示词/测试内容）。")
    return {
        "schema": "utt-gpu-session-plan/1",
        "execution_mode": "gpu_session_batch",
        "sessions": sessions,
        "session_count": len(sessions),
        "planned_session_count": len(planned_sessions),
        "total_request_count": total_request_count,
        "planned_request_count": planned_requests,
        "total_upper_bound_credits": total_upper,
        "planned_upper_bound_credits": round(sum(float(s["upper_bound_credits"]) for s in planned_sessions), 6),
        "independent_mode_upper_bound_credits": independent_upper,
        "estimated_saved_upper_bound_credits": estimated_saved_upper,
        "savings_basis": "估算：共享会话按会话上界计一次；按独立模式每任务各自上界累计计算差值，非实际节省金额",
        "estimated_launch_count": len(planned_sessions),
        "estimated_model_load_count": len(planned_sessions),
        "max_gpu_launches": max_launches,
        "total_budget": budget_cap,
        "budget_sufficient": bool(budget_cap is None or total_upper <= budget_cap + 1e-9),
        "budget_shortfall": budget_shortfall,
        "passthrough_task_ids": passthrough,
        "blocked_tasks": blocked_tasks,
        "context_capacity_policy": {
            "schema": CONTEXT_CAPACITY_SCHEMA,
            "estimate_safety_margin": CONTEXT_ESTIMATE_SAFETY_MARGIN,
            "risk_ratio": CONTEXT_RISK_RATIO,
            "note": ("上下文上限 max_total_tokens 来自实际运行时配置；估算模式结合完整 Prompt 字符比与脚本感知保守估算"
                     "（非 ASCII/中文按 ≥1 token/字符）并加 +15% 安全边际核对、明确标记不确定性；"
                     "本地可用 tokenizer 时优先精确计数；不联网下载 tokenizer/模型，不静默截断内容。"),
        },
        "limits": limits_map,
        "estimation": profile,
        "warnings": warnings,
    }


class SessionPreparedPause(Exception):
    """准备阶段信号：成员实验已构建并保存独立请求提示词，等待共享 GPU 会话推理（非失败）。"""

    def __init__(self, backend: "SessionPrepareBackend"):
        super().__init__("session_prepare_pause")
        self.backend = backend


class SessionPrepareBackend:
    """阶段 1（prepare）使用的伪 AUP 后端：只捕获每条独立请求的 prompt/哈希并暂停，不启动云端。"""

    mode = "session_prepare"
    aup_job_id = ""

    def __init__(self, holder: dict[str, Any] | None = None):
        self.holder = holder if isinstance(holder, dict) else {}
        self.captured: list[dict[str, Any]] = []

    def generate_batch(self, requests: Iterable[Any], *, progress: Any = None,
                       cancel_check: Any = None, context: Mapping[str, Any] | None = None) -> list[Any]:
        captured: list[dict[str, Any]] = []
        ctx = {k: v for k, v in dict(context or {}).items()
               if k in {"output_dir", "batch_mode", "targets", "allowed_output_paths"}}
        seen: set[str] = set()
        for req in requests:
            rid = str(getattr(req, "request_id", "") or "")
            if not rid or rid in seen:
                raise ValueError(f"会话成员请求 ID 缺失或重复：{rid!r}")
            seen.add(rid)
            meta = dict(getattr(req, "metadata", None) or {})
            prompt = str(getattr(req, "prompt", "") or "")
            max_new = int(getattr(req, "max_tokens", 0) or 0)
            sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            meta_sha = str(meta.get("prompt_sha256") or "")
            if meta_sha and meta_sha != sha:
                raise ValueError(f"请求 {rid} 的 prompt_sha256 与 prompt 正文不一致。")
            captured.append({
                "request_id": rid,
                "prompt": prompt,
                "max_tokens": max_new,
                "temperature": float(getattr(req, "temperature", 0.0) or 0.0),
                "prompt_sha256": sha,
                "prompt_chars": len(prompt),
                "request_sha256": request_row_sha256(prompt, max_new),
                "target": str(meta.get("target") or ""),
                "targets": list(meta.get("targets") or []),
                "allowed_output_path": str(meta.get("allowed_output_path") or ""),
                "request_index": meta.get("request_index"),
                "batch_mode": str(meta.get("batch_mode") or "independent"),
                "context": ctx,
            })
        self.captured = captured
        self.holder["captured"] = list(captured)
        raise SessionPreparedPause(self)


def request_row_sha256(prompt: str, max_new_tokens: int) -> str:
    return canonical_sha256({"messages": [{"role": "user", "content": str(prompt or "")}],
                             "max_new_tokens": int(max_new_tokens)})


def verify_aup_requests_file(planned: Iterable[Mapping[str, Any]], rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """核对发往云端的 requests.jsonl 与平台会话请求计划一致（request_uid/prompt_sha/请求哈希）。

    planned 项需含 request_uid, prompt_sha256, prompt_text? 或 request_sha256（对 prompt+max_new_tokens 规范哈希）。
    rows 为 AUP requests.jsonl 行 {id, messages, max_new_tokens}。
    """
    planned_list = [dict(p) for p in planned or [] if isinstance(p, Mapping)]
    row_list = [dict(r) for r in rows or [] if isinstance(r, Mapping)]
    issues: list[str] = []
    planned_by_id = {str(p.get("request_uid") or p.get("request_id") or ""): p for p in planned_list}
    seen: set[str] = set()
    for row in row_list:
        rid = str(row.get("id") or "")
        if rid in seen:
            issues.append(f"duplicate_request_id_in_cloud_requests:{rid}")
            continue
        seen.add(rid)
        plan = planned_by_id.get(rid)
        if plan is None:
            issues.append(f"unexpected_request_id_in_cloud_requests:{rid}")
            continue
        msgs = row.get("messages") if isinstance(row.get("messages"), list) else []
        content = ""
        if msgs and isinstance(msgs[-1], Mapping):
            content = str(msgs[-1].get("content") or "")
        try:
            max_new = int(row.get("max_new_tokens"))
        except (TypeError, ValueError):
            max_new = -1
        if max_new != int(plan.get("max_new_tokens") or -1):
            issues.append(f"max_new_tokens_mismatch:{rid}")
        if plan.get("prompt_sha256") and hashlib.sha256(content.encode("utf-8")).hexdigest() != str(plan["prompt_sha256"]):
            issues.append(f"prompt_sha256_mismatch:{rid}")
        if plan.get("request_sha256"):
            computed = request_row_sha256(content, max_new)
            if computed != str(plan["request_sha256"]):
                issues.append(f"request_sha256_mismatch:{rid}")
    for rid in planned_by_id:
        if rid not in seen:
            issues.append(f"planned_request_missing_in_cloud_requests:{rid}")
    return {"ok": not issues, "issues": issues,
            "planned_count": len(planned_list), "cloud_row_count": len(row_list),
            "matched_count": len(seen & set(planned_by_id))}


def map_session_results(planned_requests: Iterable[Mapping[str, Any]],
                        results: Iterable[Any]) -> dict[str, Any]:
    """严格映射会话返回结果：按 request_uid 匹配；缺失/重复/未知/归属错误单独记录，绝不按位置错配。"""
    planned = [dict(p) for p in planned_requests or [] if isinstance(p, Mapping)]
    expected = {str(p.get("request_uid") or ""): p for p in planned}
    matched: dict[str, Any] = {}
    duplicates: list[str] = []
    unknown: list[str] = []
    mismatch: list[dict[str, Any]] = []
    for item in results or []:
        rid = str(getattr(item, "request_id", "") or (item.get("request_id") if isinstance(item, Mapping) else "") or "")
        if rid not in expected:
            if rid:
                unknown.append(rid)
            continue
        if rid in matched:
            duplicates.append(rid)
            continue
        # 归属/哈希校验（如结果带 target/prompt_sha）
        extra = dict(getattr(item, "extra", None) or (item.get("extra") if isinstance(item, Mapping) else {}) or {})
        plan = expected[rid]
        exp_target = str(plan.get("target_file") or "")
        got_target = str(extra.get("target") or "")
        if exp_target and got_target and got_target != exp_target:
            mismatch.append({"request_uid": rid, "reason": "target_mismatch",
                             "expected": exp_target, "got": got_target})
            continue
        exp_prompt = str(plan.get("prompt_sha256") or "")
        got_prompt = str(extra.get("prompt_sha256") or "")
        if exp_prompt and got_prompt and got_prompt != exp_prompt:
            mismatch.append({"request_uid": rid, "reason": "prompt_sha256_mismatch",
                             "expected": exp_prompt, "got": got_prompt})
            continue
        matched[rid] = item
    missing = [rid for rid in expected if rid not in matched and rid not in duplicates]
    rejected = {m["request_uid"]: m for m in mismatch}
    return {"matched": matched, "missing": missing, "duplicates": duplicates,
            "unknown": unknown, "mismatch": mismatch, "rejected": rejected,
            "complete": bool(not missing and not duplicates and not unknown and not mismatch)}
