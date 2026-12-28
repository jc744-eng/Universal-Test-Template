"""Cross-platform experiment normalization and fairness/confounding audit.

Shared by Baseline_Template (`aggregate.py`) and Web_Platform (`runner_bridge.py` / `CompareView.vue`).
Enforces strict scientific-integrity rules:
- Never mixes cost units (local runtime vs API currency vs cloud credits).
- Never fabricates zero for unknown bills or hardware.
- Explicitly flags mixed real-vs-simulated comparisons (Red Line #1 & #4).
- Flags multi-factor confounding (different projects, requirements, toolchains, or sampling params).
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .hardware_probe import format_hardware_label

PLATFORM_LABELS = {
    "local": "本地模型",
    "external_api": "外部 API",
    "cloud": "云端算力",
    "unknown": "未知平台",
}


def classify_platform(run_json: dict[str, Any] | None, mode_hint: str = "") -> str:
    rj = run_json if isinstance(run_json, dict) else {}
    explicit = str(rj.get("platform_kind") or "").strip().lower()
    if explicit in ("local", "external_api", "cloud"):
        return explicit
    mode = str(rj.get("model_mode") or mode_hint or "").strip().lower()
    if mode == "local":
        return "local"
    if mode == "api":
        return "external_api"
    if mode in ("aup", "cloud"):
        return "cloud"
    return "unknown"


def _loopback_endpoint(value: Any) -> bool:
    """Describe only the first hop. A loopback gateway may forward to a real provider."""
    if not isinstance(value, str):
        return False
    try:
        host = (urlsplit(value).hostname or "").lower().rstrip(".")
        if host == "localhost":
            return True
        address = ipaddress.ip_address(host)
        return address.is_loopback or bool(
            isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped
            and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def _project_fingerprint(rj: dict[str, Any]) -> str:
    sha = str(rj.get("project_sha256") or "").strip()
    if sha:
        return f"sha256:{sha[:16]}"
    proj = str(rj.get("project_dir") or "").strip()
    focus = rj.get("focus_files")
    if isinstance(focus, list) and focus:
        focus_key = ",".join(sorted(str(x).replace("\\", "/") for x in focus))
    else:
        focus_key = ""
    base = Path(proj).name if proj else ""
    if base or focus_key:
        return f"{base}|{focus_key}"
    return ""


def _requirements_fingerprint(rj: dict[str, Any], *, exp_dir: Path | str | None = None) -> str:
    sha = str(rj.get("requirements_sha256") or "").strip()
    if sha:
        return sha[:16]
    req = str(rj.get("requirements") or "").strip()
    if not req and exp_dir is not None:
        try:
            req_file = Path(exp_dir) / "requirements.txt"
            if req_file.is_file():
                req = req_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            req = ""
    if req:
        return hashlib.sha256(req.encode("utf-8")).hexdigest()[:16]
    return ""


def _cost_summary(platform_kind: str, rj: dict[str, Any], *,
                  api_cost: dict[str, Any] | None = None,
                  wall_seconds: float | None = None) -> dict[str, Any]:
    if platform_kind == "local":
        sec = f"{float(wall_seconds):.1f}s" if isinstance(wall_seconds, (int, float)) else "时长未记录"
        return {
            "unit": "local_time",
            "display": f"本机运行（{sec}，无外部扣费）",
            "actual": None,
            "estimate": None,
            "currency": None,
        }
    if platform_kind == "external_api":
        cost = api_cost if isinstance(api_cost, dict) else {}
        actual = cost.get("actual")
        currency = cost.get("currency")
        est = cost.get("estimate")
        rates = cost.get("rates_per_million") if isinstance(cost.get("rates_per_million"), dict) else {}
        est_cur = rates.get("currency") or currency or ""
        parts = []
        if actual is not None and currency:
            parts.append(f"实扣 {actual} {currency}")
        if est is not None:
            parts.append(f"估算 {est} {est_cur}".strip())
        if cost.get("partial"):
            parts.append("可能部分计费")
        return {
            "unit": currency or est_cur or "unknown",
            "display": " · ".join(parts) if parts else "费用未知（未报实扣且未设单价）",
            "actual": actual,
            "estimate": est,
            "currency": currency or est_cur or None,
        }
    if platform_kind == "cloud":
        billing = rj.get("cloud_billing") if isinstance(rj.get("cloud_billing"), dict) else {}
        unit = str(billing.get("unit") or "积分")
        est = billing.get("estimate")
        net = billing.get("recheck_net") if billing.get("recheck_net") is not None else billing.get("net")
        decl = billing.get("declared")
        parts = []
        if est is not None:
            parts.append(f"预估 {est}")
        if net is not None:
            if net == 0:
                parts.append("暂未变化")
            elif net > 0:
                parts.append(f"净减 {net}")
            else:
                parts.append(f"净增 {-net}")
        parts.append(f"实扣 {decl}" if decl is not None else "实扣未知")
        cost = {
            "unit": unit,
            "display": (" / ".join(parts) + f" {unit}") if (est is not None or net is not None or decl is not None)
            else f"云端费用未知（{unit}）",
            "actual": decl,
            "estimate": est,
            "net": net,
            "currency": unit,
        }
        # Several experiments can share one launch. Never expose a raw session
        # identifier in the cost label, or treat a balance delta as a receipt.
        sid = rj.get("aup_session_id")
        if rj.get("aup_transport") == "attended_session" and isinstance(sid, str) and sid.strip():
            ref = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:16]
            cost.update(scope="session", session_ref=ref)
            cost["display"] = f"整场 {ref[:8]} · " + cost["display"]
        return cost
    return {"unit": "unknown", "display": "费用未知", "actual": None, "estimate": None, "currency": None}


def group_session_costs(rows: list[dict[str, Any]]) -> None:
    """Count each attended session once within a comparison, without editing run files."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        cost = row.get("cost_summary") or {}
        if cost.get("scope") == "session" and cost.get("session_ref"):
            groups.setdefault(cost["session_ref"], []).append(cost)
    for ref, costs in groups.items():
        if len(costs) < 2:
            continue
        keys = ("unit", "actual", "estimate", "net")
        conflict = any(any(c.get(k) != costs[0].get(k) for k in keys) for c in costs[1:])
        for index, cost in enumerate(costs):
            cost["shared_experiments"] = len(costs)
            if not conflict and index == 0:
                cost["display"] += f"（{len(costs)} 项共用，仅列一次）"
                continue
            cost.update(actual=None, estimate=None, net=None)
            if conflict:
                cost.update(billing_conflict=True, display=f"同场 {ref[:8]} 核账记录不一致，请核对积分账本")
            else:
                cost.update(shared_reference=True, display=f"同场 {ref[:8]} · 已列入本场首行")


def enrich_comparison_row(row: dict[str, Any], run_json: dict[str, Any] | None, *,
                          api_evidence: dict[str, Any] | None = None,
                          exp_dir: Path | str | None = None) -> dict[str, Any]:
    """Attach normalized platform, hardware, simulation, control-variable, and cost fields."""
    rj = run_json if isinstance(run_json, dict) else {}
    kind = classify_platform(rj, str(row.get("model_mode") or ""))
    hw = rj.get("hardware_evidence") if isinstance(rj.get("hardware_evidence"), dict) else None
    hw_label = format_hardware_label(hw, platform_kind=kind)

    loopback = kind == "external_api" and _loopback_endpoint(rj.get("endpoint"))
    if loopback:
        hw_label = "本机回环接口（后端硬件待核实）"
    # A successful HTTP request proves neither hosting location nor model authenticity.
    # A declared simulation must not be hidden by a conflicting non-simulated flag.
    flags = [rj.get("cloud_simulated") if kind == "cloud" else None,
             (hw or {}).get("simulated"),
             api_evidence.get("simulated") if isinstance(api_evidence, dict) else None]
    simulated = next((v for v in (True, False) if any(f is v for f in flags)), None)

    api_cost = (api_evidence or {}).get("cost") if isinstance(api_evidence, dict) else None
    cost = _cost_summary(kind, rj, api_cost=api_cost, wall_seconds=row.get("wall_seconds"))
    protocol = (
        row.get("request_protocol")
        or (api_evidence or {}).get("protocol")
        or rj.get("api_protocol")
        or rj.get("local_protocol")
        or ("cloud-workspace" if kind == "cloud" else None)
    )
    prompt = row.get("execution_prompt_sha256") or rj.get("prompt_sha256")
    revision = rj.get("aup_model_revision") if kind == "cloud" else None
    return {
        **row,
        "platform_kind": kind,
        "platform_label": "API（本机回环）" if loopback else PLATFORM_LABELS.get(kind, PLATFORM_LABELS["unknown"]),
        "hardware_summary": hw_label,
        "hardware_evidence": hw,
        "simulated_evidence": simulated,
        "cost_summary": cost,
        "protocol_summary": protocol or "未核实",
        "project_fingerprint": _project_fingerprint(rj),
        "requirements_fingerprint": _requirements_fingerprint(rj, exp_dir=exp_dir),
        "prompt_fingerprint": prompt if isinstance(prompt, str) and re.fullmatch(r"[0-9a-f]{64}", prompt) else None,
        "model_revision": revision if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40,64}", revision) else None,
    }


def audit_cross_platform(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Audit whether compared experiments share frozen controls or have confounders."""
    platforms = sorted({str(r.get("platform_kind") or "unknown") for r in rows})
    platform_labels = [PLATFORM_LABELS.get(p, p) for p in platforms]
    sim_states = {r.get("simulated_evidence") for r in rows if r.get("simulated_evidence") is not None}
    mixed_sim = sim_states == {True, False}
    unverified = [r for r in rows if r.get("simulated_evidence") is None]
    mixed_pending = bool(unverified) and True in sim_states
    evidence_note = ("接口或运行模式不能证明模型真实性。请独立核实标为待核实的记录，"
                     "在确认前不要作为真实模型实验引用。" if unverified else "")

    proj_fps = {r.get("project_fingerprint") for r in rows if r.get("project_fingerprint")}
    req_fps = {r.get("requirements_fingerprint") for r in rows if r.get("requirements_fingerprint")}
    prompts = {r["prompt_fingerprint"] for r in rows if r.get("prompt_fingerprint")}
    versions = {r["model_revision"] for r in rows if r.get("model_revision")}
    temps = {r.get("configured_temperature") for r in rows if r.get("configured_temperature") is not None}
    max_toks = {r.get("configured_max_tokens") for r in rows if r.get("configured_max_tokens") is not None}
    mut_flags = {bool(r.get("mutation_tools")) for r in rows}
    models = {str(r.get("model") or "").strip() for r in rows if str(r.get("model") or "").strip()}
    units = {str((r.get("cost_summary") or {}).get("unit") or "unknown") for r in rows}

    has_all_proj = bool(rows) and all(bool(r.get("project_fingerprint")) for r in rows)
    has_all_req = bool(rows) and all(bool(r.get("requirements_fingerprint")) for r in rows)
    has_all_temp = bool(rows) and all(r.get("configured_temperature") is not None for r in rows)
    has_all_max_tok = bool(rows) and all(r.get("configured_max_tokens") is not None for r in rows)

    if len(rows) < 2:
        same_project = same_requirements = same_toolchain = same_sampling = None
    else:
        same_project = False if len(proj_fps) > 1 else (True if has_all_proj and len(proj_fps) == 1 else None)
        same_requirements = False if len(req_fps) > 1 else (True if has_all_req and len(req_fps) == 1 else None)
        same_toolchain = len(mut_flags) == 1
        same_sampling = (
            False if (len(temps) > 1 or len(max_toks) > 1)
            else (True if has_all_temp and has_all_max_tok and len(temps) == 1 and len(max_toks) == 1 else None)
        )

    confounders: list[str] = []
    if mixed_sim:
        confounders.append("包含真实实验与模拟/替身记录：严禁将两者混为同一有效对照（违反科研真实性红线）。")
    if mixed_pending:
        confounders.append("模拟记录与真实性待核实的记录混在一起，不能作为有效对照。")
    if len(rows) >= 2 and any(r.get("platform_kind") not in ("local", "external_api") for r in unverified):
        confounders.append("部分导入记录缺少模拟/真实核验标记（如仅摘要导入），请结合完整云端 record.json 复核。")
    if len(proj_fps) > 1:
        confounders.append("所选实验的被测项目或目标源码范围不同，不可直接横向归因。")
    elif len(rows) >= 2 and not has_all_proj:
        confounders.append("部分实验缺少被测项目/目标源码指纹，无法核实处于同一被测项目。")
    if len(req_fps) > 1:
        confounders.append("所选实验的需求说明摘要不一致，存在输入规格差异。")
    elif len(rows) >= 2 and not has_all_req:
        confounders.append("部分实验缺少需求说明摘要，无法核实输入规格一致。")
    if len(versions) > 1 and len(models) == 1:
        confounders.append("同名模型的提交版本不同，请核实模型权重。")
    if len(prompts) > 1 and (len(temps) > 1 or len(max_toks) > 1 or len(models) > 1 or len(platforms) > 1):
        confounders.append("提示词与模型、平台或采样参数同时变化。改进稿含反馈，不能把结果差异只归因于调参。")
    if len(temps) > 1 and len(max_toks) > 1:
        confounders.append("采样温度和最大输出同时变化，请分别设置对照。")
    if len(mut_flags) > 1:
        confounders.append("部分实验已测变异分数、部分未测变异，变异指标不可直接横向比较。")
    if len(rows) >= 2 and (len(temps) > 1 or len(max_toks) > 1) and (len(platforms) > 1 or len(models) > 1):
        confounders.append("同时变化了平台/模型与采样参数（temperature / max_tokens），存在混杂变量，禁止归因于单一因素。")
    elif len(rows) >= 2 and not (has_all_temp and has_all_max_tok):
        confounders.append("部分实验缺少采样参数（temperature / max_tokens）记录，无法核实采样口径一致。")
    if len(platforms) > 1 and len(units) > 1:
        confounders.append("跨平台费用单位不同（本地时长 / API 币种 / 云端积分），已按各自单位分列，不换算、不合并。")

    if mixed_sim or mixed_pending:
        verdict = "mixed_simulation_invalid"
        summary = ("存在真实与模拟混合对照，结果仅作排查参考，不可作为有效科研结论。" if mixed_sim else
                   "模拟与待核实记录混合，结果仅供排查。")
    elif len(rows) < 2:
        verdict = "single_run"
        summary = "当前仅选中 1 个实验，需选择至少 2 个实验进行跨平台对比。"
    elif any(c for c in confounders if "费用单位" not in c):
        verdict = "multi_factor_descriptive_only"
        summary = "检测到控制变量或评测口径差异：以下对比仅作描述性展示，禁止归因于单一平台或模型变量。"
    else:
        verdict = "controlled_comparable"
        summary = ("项目和需求记录一致，采样参数有差异。请核对调参目标及实际请求。"
                   if same_sampling is False else
                   "项目、需求与主要采样记录一致。请同时核对硬件和参数确认证据。")

    return {
        "platforms": platforms,
        "platform_labels": platform_labels,
        "is_cross_platform": len(platforms) > 1,
        "mixed_real_and_simulated": mixed_sim,
        "mixed_simulated_and_unverified": mixed_pending,
        "authenticity_note": evidence_note,
        "same_project": same_project,
        "same_requirements": same_requirements,
        "same_prompt": (False if len(prompts) > 1 else
                        True if len(rows) >= 2 and all(r.get("prompt_fingerprint") for r in rows) else None),
        "same_toolchain": same_toolchain,
        "same_sampling": same_sampling,
        "confounders": confounders,
        "attribution_verdict": verdict,
        "summary": summary,
    }


def format_cross_platform_markdown(audit: dict[str, Any], rows: list[dict[str, Any]]) -> list[str]:
    lines = ["", "## 跨平台对照与一致性核对", ""]
    lines.append(f"- 涉及平台：{' / '.join(audit.get('platform_labels') or ['未知'])}")
    lines.append(f"- 归因判定：{audit.get('summary') or ''}")
    if audit.get("authenticity_note"):
        lines.append(f"- 真实性核验：{audit['authenticity_note']}")
    for note in audit.get("confounders") or []:
        lines.append(f"- 风险提示：{note}")
    lines += [
        "",
        "| 实验 | 平台 | 协议 | 硬件 / 精度 | 真实性 | 分口径费用 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        sim = row.get("simulated_evidence")
        sim_text = "模拟/替身" if sim is True else ("记录标明非模拟" if sim is False else "待核实")
        cost_text = (row.get("cost_summary") or {}).get("display") or "费用未知"
        cells = [
            row.get("name") or "",
            row.get("platform_label") or "",
            row.get("protocol_summary") or "未核实",
            row.get("hardware_summary") or "硬件未记录",
            sim_text,
            cost_text,
        ]
        lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |")
    return lines
