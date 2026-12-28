"""v3.5.4 P2：AUP 任务级/会话级费用统计（适配真实 launch_ledger schema v1 与旧版扁平账本）。

真实 AUP 账本结构（v3.5.3 第一阶段实证）：
    launch_ledger = {
      "schema_version": 1, "max_credits": 80.0, "launch_count": 1,
      "launches": [{"launch_id": "L1", "outcome": "accepted",
                    "estimated_upper_bound": 80.0, "estimated_cost": 80.0,
                    "settlement_status": "unsettled", "actual_cost": null, "commitment": 80.0, ...}],
      "settled_actual_total": 0.0, "unsettled_upper_bound_total": 80.0,
      "committed_total": 80.0, "remaining_budget": 0.0,
      "balance_difference_policy": "reference_only_never_used_for_budget_release", ...
    }

旧版 v3.5.2 及更早使用扁平字段 actual_cost / estimated_upper_bound / settlement_status。
本模块同时兼容两者，并且：
- 未结算时 settled_actual 保持 null（不写成 0 冒充已核实费用）；
- 未结算上界保留真实预留上界（如 80），不因余额观测差而释放；
- 余额观测差仅作参考（reference only），绝不作为自动核销依据；
- 账本缺失/损坏/重复结算/金额矛盾时 fail-closed（保守保留/标记不可用，不虚构数值）；
- 共享 GPU 会话：会话费用按会话统计一次，任务级不重复分摊（unsettled_upper_bound=null + session 引用）。
"""
from __future__ import annotations

import math
from typing import Any, Mapping

BALANCE_POLICY = "reference_only_never_used_to_settle_or_release_budget"

_DEFINITIONS = {
    "authorized_budget": "用户授权/批次设置的积分总预算上限（budget.max_credits_total）",
    "estimated_upper_bound": "AUP 账本记录的预计费用/未结算预计上界（按费率×运行时长×GPU 数计算）",
    "unsettled_upper_bound": "尚未获得核实结算证据的预留上界；未结算时保持占用，不自动释放",
    "settled_actual": "已核实结算的实际费用；仅当账本/账单明确已结算时给出，否则为 null",
    "observed_debit_reference": "任务前后余额观测差（仅参考，永不用于结算/释放预算）",
    "remaining_executable_budget": "账本剩余可执行预算（max_credits - committed）；无账本时为 null",
}


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _money(value: Any) -> float | None:
    return round(float(value), 6) if _finite(value) else None


def _empty_summary(*, issues: list[str] | None = None) -> dict[str, Any]:
    return {
        "schema": "missing", "valid": False, "ledger_available": False,
        "issues": list(issues or ["aup_execution_missing"]), "warnings": [],
        "launch_count": 0, "launches": [],
        "settled_actual": None, "settlement_status": "unknown",
        "unsettled_upper_bound": None, "estimated_upper_bound": None,
        "committed_total": None, "remaining_budget": None, "max_credits": None,
        "observed_debit_reference": None,
        "balance_difference_policy": BALANCE_POLICY,
        "settled_launch_count": 0, "unsettled_launch_count": 0,
        "not_billable_launch_count": 0,
    }


def _launch_settled(item: Mapping[str, Any]) -> tuple[bool, float | None, list[str]]:
    issues: list[str] = []
    status = str(item.get("settlement_status") or item.get("effective_status") or "").strip().lower()
    actual = item.get("actual_cost")
    if status == "settled" and _finite(actual) and float(actual) >= 0:
        return True, round(float(actual), 6), issues
    if _finite(actual) and float(actual) > 0 and status != "settled":
        issues.append("actual_cost_without_settled_status")
    return False, None, issues


def parse_aup_credit_ledger(aup_exec: Any) -> dict[str, Any]:
    """解析 aup_execution.json 的 launch_ledger/quota，返回规范化费用摘要（不修改输入）。"""
    if not isinstance(aup_exec, Mapping):
        return _empty_summary()
    ledger = aup_exec.get("launch_ledger")
    if not isinstance(ledger, Mapping) and isinstance(aup_exec.get("budget"), Mapping):
        ledger = aup_exec["budget"].get("launch_ledger")
    quota = aup_exec.get("quota") if isinstance(aup_exec.get("quota"), Mapping) else {}

    observed = None
    for candidate in (quota.get("observed_debit"),
                      (aup_exec.get("budget") or {}).get("observed_debit")
                      if isinstance(aup_exec.get("budget"), Mapping) else None):
        if _finite(candidate):
            observed = _money(candidate)
            break

    # ---- 情况 1：真实 schema v1（launches 列表） --------------------------------
    if isinstance(ledger, Mapping) and isinstance(ledger.get("launches"), list):
        issues: list[str] = []
        warnings: list[str] = []
        launches: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, raw in enumerate(ledger.get("launches") or []):
            if not isinstance(raw, Mapping):
                issues.append(f"launch_entry_invalid:{idx}")
                continue
            lid = str(raw.get("launch_id") or f"L{idx + 1}")
            if lid in seen_ids:
                issues.append(f"duplicate_launch_id:{lid}")
            seen_ids.add(lid)
            settled, actual, l_issues = _launch_settled(raw)
            issues.extend(l_issues)
            outcome = str(raw.get("outcome") or "")
            est_upper = raw.get("estimated_upper_bound")
            if not _finite(est_upper):
                est_upper = raw.get("estimated_cost")
            if not _finite(est_upper):
                est_upper = raw.get("commitment")
            commitment = raw.get("commitment") if _finite(raw.get("commitment")) else est_upper
            billable = True
            if not settled and outcome in {"rejected", "denied", "not_started", "start_rejected"} \
                    and not _finite(raw.get("commitment")):
                billable = False
            launches.append({
                "launch_id": lid,
                "attempt_number": raw.get("attempt_number"),
                "outcome": outcome,
                "settlement_status": "settled" if settled else (str(raw.get("settlement_status") or "unknown")),
                "settled": settled,
                "billable_unsettled": bool(billable and not settled),
                "actual_cost": actual,
                "estimated_upper_bound": _money(est_upper),
                "estimated_cost": _money(raw.get("estimated_cost")),
                "commitment": _money(commitment),
                "runtime_minutes": raw.get("runtime_minutes") if type(raw.get("runtime_minutes")) is int else None,
                "rate_per_minute": _money(raw.get("rate_per_minute")),
                "gpu_count": raw.get("gpu_count") if type(raw.get("gpu_count")) is int else None,
                "billable_gpu_count": raw.get("billable_gpu_count") if type(raw.get("billable_gpu_count")) is int else None,
                "start_requested_iso": raw.get("start_requested_iso"),
                "server_started_at": raw.get("server_started_at"),
                "stop_confirmed_at": raw.get("stop_confirmed_at"),
                "observed_balance_delta_reference_only": _money(raw.get("observed_balance_delta_reference_only")),
                "settlement_evidence_present": bool(raw.get("settlement_evidence")),
                "settlement_status_raw": str(raw.get("settlement_status") or ""),
            })
        if observed is None:
            deltas = [x["observed_balance_delta_reference_only"] for x in launches
                      if x.get("observed_balance_delta_reference_only") is not None]
            if deltas:
                observed = round(sum(deltas), 6)

        settled_launches = [x for x in launches if x["settled"]]
        unsettled_launches = [x for x in launches if x["billable_unsettled"]]
        settled_sum = round(sum(float(x["actual_cost"] or 0.0) for x in settled_launches), 6) if settled_launches else None
        unsettled_sum = round(sum(float(x["commitment"] if x.get("commitment") is not None
                                        else (x.get("estimated_upper_bound") or 0.0))
                                  for x in unsettled_launches), 6) if unsettled_launches else 0.0

        reported_unsettled = ledger.get("unsettled_upper_bound_total")
        if _finite(reported_unsettled):
            reported_unsettled = max(0.0, round(float(reported_unsettled), 6))
            if reported_unsettled + 1e-6 < unsettled_sum:
                warnings.append(
                    f"unsettled_upper_bound_below_launch_sum:{reported_unsettled}<{unsettled_sum}"
                    "（按较大值保守保留）")
                unsettled_upper = max(reported_unsettled, unsettled_sum)
            else:
                unsettled_upper = reported_unsettled
        elif unsettled_launches:
            unsettled_upper = unsettled_sum
        else:
            unsettled_upper = None

        reported_settled = ledger.get("settled_actual_total")
        if settled_sum is not None:
            settled_actual = settled_sum
            if _finite(reported_settled) and abs(float(reported_settled) - settled_sum) > 1e-6:
                warnings.append(
                    f"settled_actual_total_mismatch:reported={reported_settled}:launches={settled_sum}"
                    "（取较大值保守处理）")
                settled_actual = max(float(reported_settled), settled_sum)
        elif _finite(reported_settled) and float(reported_settled) > 1e-6:
            issues.append("settled_actual_total_without_settled_launch")
            settled_actual = None
        else:
            # 0.0 没有对应已结算 launch → 尚无已核实结算（不是实际费用为 0）
            settled_actual = None

        reported_committed = ledger.get("committed_total")
        derived_committed = round((settled_actual or 0.0) + (unsettled_upper or 0.0), 6)
        if _finite(reported_committed):
            committed = max(round(float(reported_committed), 6), derived_committed)
            if committed + 1e-6 < derived_committed:
                warnings.append("committed_total_below_components")
        else:
            committed = derived_committed

        max_credits = _money(ledger.get("max_credits"))
        if _finite(ledger.get("remaining_budget")):
            remaining = round(float(ledger.get("remaining_budget")), 6)
            if max_credits is not None and remaining + committed < max_credits - 1e-6:
                warnings.append("remaining_budget_exceeds_uncommitted")
        elif max_credits is not None:
            remaining = round(max(0.0, max_credits - committed), 6)
        else:
            remaining = None

        est_values = [x["estimated_upper_bound"] for x in launches if x.get("estimated_upper_bound") is not None]
        estimated_upper = round(sum(est_values), 6) if est_values else max_credits

        reported_count = ledger.get("launch_count")
        launch_count = max(len(launches), int(reported_count)) if type(reported_count) is int \
            and not isinstance(reported_count, bool) else len(launches)
        if type(reported_count) is int and reported_count != len(launches):
            warnings.append(f"launch_count_mismatch:reported={reported_count}:entries={len(launches)}")
        if launch_count > 0 and not launches:
            issues.append("launch_count_without_entries")

        if issues:
            settlement_status = "invalid"
        elif settled_actual is not None and (unsettled_upper in (None, 0.0)) and not unsettled_launches:
            settlement_status = "settled"
        elif settled_actual is not None and unsettled_launches:
            settlement_status = "partially_settled"
        elif unsettled_launches:
            settlement_status = "unsettled"
        elif launches and not unsettled_launches:
            settlement_status = "not_billable"
        elif launch_count == 0 and not issues:
            settlement_status = "not_started"
        else:
            settlement_status = "unknown"
        if settlement_status == "not_billable" and estimated_upper in (None, 0.0):
            unsettled_upper = 0.0 if estimated_upper == 0.0 else unsettled_upper

        return {
            "schema": "v1_launches",
            "valid": not issues,
            "ledger_available": True,
            "issues": issues,
            "warnings": warnings,
            "launch_count": launch_count,
            "launches": launches,
            "settled_actual": settled_actual,
            "settlement_status": settlement_status,
            "unsettled_upper_bound": unsettled_upper,
            "estimated_upper_bound": estimated_upper,
            "committed_total": committed,
            "remaining_budget": remaining,
            "max_credits": max_credits,
            "observed_debit_reference": observed,
            "balance_difference_policy": str(ledger.get("balance_difference_policy") or BALANCE_POLICY),
            "settled_launch_count": len(settled_launches),
            "unsettled_launch_count": len(unsettled_launches),
            "not_billable_launch_count": len([x for x in launches if not x["settled"] and not x["billable_unsettled"]]),
        }

    # ---- 情况 2：旧版扁平账本 ------------------------------------------------
    if isinstance(ledger, Mapping):
        issues = []
        actual = ledger.get("actual_cost")
        status_raw = str(ledger.get("settlement_status") or "").strip().lower()
        settled = _finite(actual) and float(actual) >= 0 and status_raw in {"", "settled", "confirmed"}
        settled_actual = _money(actual) if settled else None
        if _finite(actual) and not settled:
            issues.append("actual_cost_without_settled_status")
        est = None
        for cand in (ledger.get("estimated_upper_bound"), ledger.get("estimated_cost"),
                     ledger.get("commitment"), aup_exec.get("estimated_max_credits"),
                     aup_exec.get("max_credits"), ledger.get("max_credits"),
                     quota.get("estimated_upper_bound")):
            if _finite(cand):
                est = _money(cand)
                break
        unsettled_cand = None
        for cand in (ledger.get("unsettled_upper_bound_total"), ledger.get("unsettled_upper_bound")):
            if _finite(cand):
                unsettled_cand = max(0.0, _money(cand))
                break
        if settled:
            unsettled_upper = unsettled_cand if unsettled_cand is not None else 0.0
        elif unsettled_cand is not None:
            unsettled_upper = unsettled_cand
        elif est is not None:
            unsettled_upper = est
        else:
            unsettled_upper = None
        launch_count_raw = ledger.get("launch_count")
        launch_count = int(launch_count_raw) if type(launch_count_raw) is int and launch_count_raw >= 0 else (
            1 if (settled_actual is not None or unsettled_upper) else 0)
        max_credits = _money(ledger.get("max_credits"))
        committed = _money(ledger.get("committed_total"))
        if committed is None:
            committed = round((settled_actual or 0.0) + (unsettled_upper or 0.0), 6)
        remaining = _money(ledger.get("remaining_budget"))
        if remaining is None and max_credits is not None:
            remaining = round(max(0.0, max_credits - committed), 6)
        if settled_actual is not None and unsettled_upper in (None, 0.0):
            settlement_status = "settled"
        elif settled_actual is not None:
            settlement_status = "partially_settled"
        elif unsettled_upper is not None:
            settlement_status = "unsettled"
        else:
            settlement_status = "unknown"
        return {
            "schema": "legacy_flat",
            "valid": not issues, "ledger_available": True,
            "issues": issues, "warnings": [],
            "launch_count": launch_count, "launches": [],
            "settled_actual": settled_actual, "settlement_status": settlement_status,
            "unsettled_upper_bound": unsettled_upper, "estimated_upper_bound": est,
            "committed_total": committed, "remaining_budget": remaining, "max_credits": max_credits,
            "observed_debit_reference": observed, "balance_difference_policy": BALANCE_POLICY,
            "settled_launch_count": 1 if settled_actual is not None else 0,
            "unsettled_launch_count": 1 if (settled_actual is None and unsettled_upper) else 0,
            "not_billable_launch_count": 0,
        }

    # ---- 情况 3：无账本，仅 summary 字段兜底 ---------------------------------
    issues = []
    est = None
    for cand in (aup_exec.get("estimated_max_credits"), aup_exec.get("max_credits"),
                 quota.get("estimated_upper_bound")):
        if _finite(cand):
            est = _money(cand)
            break
    actual = None
    for cand in (aup_exec.get("actual_cost"), quota.get("actual_cost")):
        if _finite(cand):
            actual = _money(cand)
            break
    status_raw = str(aup_exec.get("settlement_status") or "").strip().lower()
    settled_actual = actual if (actual is not None and status_raw in {"settled", "confirmed"}) else None
    if settled_actual is not None:
        settlement_status = "settled"
        unsettled_upper = 0.0
    elif est is not None:
        settlement_status = "unsettled"
        unsettled_upper = est
    else:
        settlement_status = "unknown"
        unsettled_upper = None
    if est is not None or actual is not None:
        issues.append("launch_ledger_missing_using_summary_fallback")
    return {
        "schema": "aup_exec_fallback",
        "valid": False,
        "ledger_available": bool(est is not None or actual is not None),
        "issues": issues, "warnings": [],
        "launch_count": 1 if (est is not None or actual is not None) else 0,
        "launches": [],
        "settled_actual": settled_actual, "settlement_status": settlement_status,
        "unsettled_upper_bound": unsettled_upper, "estimated_upper_bound": est,
        "committed_total": round((settled_actual or 0.0) + (unsettled_upper or 0.0), 6)
        if (settled_actual is not None or unsettled_upper is not None) else None,
        "remaining_budget": None, "max_credits": _money(aup_exec.get("max_credits")),
        "observed_debit_reference": observed, "balance_difference_policy": BALANCE_POLICY,
        "settled_launch_count": 1 if settled_actual is not None else 0,
        "unsettled_launch_count": 1 if (settled_actual is None and unsettled_upper) else 0,
        "not_billable_launch_count": 0,
    }


def _max_or_none(*values: Any) -> float | None:
    nums = [float(v) for v in values if _finite(v)]
    return round(max(nums), 6) if nums else None


def build_task_credit_metrics(
    parsed: Mapping[str, Any], *,
    run_mode: str = "aup",
    shared_session: bool = False,
    session: Mapping[str, Any] | None = None,
    task_max_credits: Any = None,
    batch_max_credits_total: Any = None,
    simulated: bool = False,
) -> dict[str, Any]:
    """构造任务级 metrics.cloud_credits（P2）。

    - 独占启动（1 任务 / 1 启动）：unsettled_upper_bound / settled_actual 直接取账本值；
    - 共享 GPU 会话（多任务共享一次启动）：任务级 unsettled_upper_bound=null、settled_actual=null，
      不把整个会话费用重复填入每个子任务；通过 session_share 指向会话级上界/实际；
    - 未结算时 settled_actual 保持 null；余额观测差仅参考；余额观测差绝不用于释放预算。
    """
    mode = str(run_mode or "").lower()
    if mode != "aup":
        return {
            "settled_actual": 0.0, "settlement_status": "not_applicable",
            "unsettled_upper_bound": 0.0, "mode": mode,
            "cost_attribution": "not_applicable",
            "authorized_budget": _max_or_none(batch_max_credits_total, task_max_credits),
            "task_max_credits": _money(task_max_credits),
            "batch_max_credits_total": _money(batch_max_credits_total),
            "estimated_upper_bound": 0.0, "observed_debit_reference": None,
            "remaining_executable_budget": None, "launch_count": 0,
            "balance_difference_policy": BALANCE_POLICY,
            "definitions": dict(_DEFINITIONS),
        }
    session_info = session if isinstance(session, Mapping) else {}
    unsettled = _money(parsed.get("unsettled_upper_bound"))
    settled = _money(parsed.get("settled_actual"))
    status = str(parsed.get("settlement_status") or "unknown")
    est_upper = _money(parsed.get("estimated_upper_bound"))
    observed = _money(parsed.get("observed_debit_reference"))
    remaining = _money(parsed.get("remaining_budget"))
    launch_count = int(parsed.get("launch_count") or 0)
    if shared_session:
        # 共享会话：费用只按会话统计一次
        session_id = str(session_info.get("session_id") or "")
        session_tasks = list(session_info.get("task_ids") or [])
        session_share = {
            "session_id": session_id,
            "session_task_count": len(session_tasks) or None,
            "session_request_count": session_info.get("request_count"),
            "session_unsettled_upper_bound": unsettled,
            "session_settled_actual": settled,
            "session_estimated_upper_bound": est_upper,
            "session_settlement_status": status,
            "session_launch_count": launch_count,
            "attribution": "shared_session_not_allocated_per_task",
            "note": "多目标共享一次 GPU 启动：费用以会话为统计基础，不重复分摊到每个子任务。",
        }
        task_unsettled = None
        task_settled = None
        task_estimated = None
        task_remaining = None
        cost_attribution = "shared_session"
    else:
        task_unsettled = unsettled
        task_settled = settled
        task_estimated = est_upper
        task_remaining = remaining
        session_share = None
        cost_attribution = "exclusive_launch" if launch_count or est_upper is not None else "unknown"

    if simulated and status != "settled":
        status = "mock_simulated"
        if not shared_session and task_settled is None:
            task_settled = 0.0
    notes = ["真实云端费用以 AUP 账本/账单为准；未结算上界不等于实际扣费。"]
    if shared_session:
        notes.append("共享 GPU 会话费用仅按会话统计一次；任务级 unsettled_upper_bound 为 null 见 session_share。")
    if observed is not None:
        notes.append("余额观测差仅作参考，永不用于结算或释放预算。")
    result: dict[str, Any] = {
        "settled_actual": task_settled,
        "settlement_status": status,
        "unsettled_upper_bound": task_unsettled,
        "mode": "aup",
        "cost_attribution": cost_attribution,
        "session_shared": bool(shared_session),
        "session_share": session_share,
        "authorized_budget": _max_or_none(batch_max_credits_total, task_max_credits),
        "task_max_credits": _money(task_max_credits),
        "batch_max_credits_total": _money(batch_max_credits_total),
        "estimated_upper_bound": task_estimated,
        "observed_debit_reference": observed,
        "remaining_executable_budget": task_remaining,
        "launch_count": launch_count,
        "launches": list(parsed.get("launches") or []),
        "ledger_schema": parsed.get("schema"),
        "ledger_valid": bool(parsed.get("valid")),
        "ledger_issues": list(parsed.get("issues") or []),
        "ledger_warnings": list(parsed.get("warnings") or []),
        "balance_difference_policy": str(parsed.get("balance_difference_policy") or BALANCE_POLICY),
        "mock_simulated": bool(simulated),
        "note": " ".join(notes),
        "definitions": dict(_DEFINITIONS),
    }
    return result


def build_batch_credit_summary(
    batch_budget: Mapping[str, Any] | None,
    *,
    sessions: Mapping[str, Any] | None = None,
    aup_execs: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """批次级费用汇总（导出/API/页面共用；会话不重复计算）。"""
    budget = batch_budget if isinstance(batch_budget, Mapping) else {}
    cap = _money(budget.get("max_credits_total"))
    reserved = _money(budget.get("credits_reserved_upper_bound")) or 0.0
    settled = _money(budget.get("credits_settled_actual")) or 0.0
    committed = _money(budget.get("credits_committed_upper_bound"))
    if committed is None:
        committed = round(reserved + settled, 6)
    session_rows: list[dict[str, Any]] = []
    observed_total = 0.0
    observed_known = False
    launch_total = 0
    load_total = 0
    for sid in sorted((sessions or {}).keys()):
        s = sessions.get(sid) if isinstance(sessions.get(sid), Mapping) else {}
        summary = s.get("aup_lifecycle") if isinstance(s.get("aup_lifecycle"), Mapping) else {}
        credits = summary.get("credits") if isinstance(summary.get("credits"), Mapping) else {}
        obs = _money(credits.get("observed_debit_reference"))
        if obs is not None:
            observed_total += obs
            observed_known = True
        lc = credits.get("launch_count")
        if type(lc) is int:
            launch_total += lc
        ml = credits.get("model_load_count")
        if type(ml) is int:
            load_total += ml
        session_rows.append({
            "session_id": sid,
            "task_ids": list(s.get("task_ids") or []),
            "status": s.get("status"),
            "reserved_upper_bound": _money(s.get("reserved_upper_bound")),
            "settled_actual": _money(credits.get("settled_actual")),
            "unsettled_upper_bound": _money(credits.get("unsettled_upper_bound")),
            "estimated_upper_bound": _money(credits.get("estimated_upper_bound")),
            "observed_debit_reference": obs,
            "launch_count": credits.get("launch_count"),
            "model_load_count": credits.get("model_load_count"),
            "settlement_status": credits.get("settlement_status"),
            "budget_attempt_id": s.get("budget_attempt_id"),
        })
    if not session_rows and aup_execs:
        seen_keys: set[tuple] = set()
        for ex in aup_execs:
            parsed = parse_aup_credit_ledger(ex)
            obs = _money(parsed.get("observed_debit_reference"))
            if obs is not None:
                observed_total += obs
                observed_known = True
            launch_total += int(parsed.get("launch_count") or 0)
            key = (tuple(sorted((l.get("launch_id"), l.get("server_started_at")) for l in parsed.get("launches") or [])))
            seen_keys.add(key)
    remaining = max(0.0, cap - committed) if cap is not None else None
    return {
        "authorized_budget": cap,
        "credits_reserved_upper_bound": round(reserved, 6),
        "credits_settled_actual": round(settled, 6),
        "credits_committed_upper_bound": round(committed, 6),
        "unsettled_upper_bound": round(reserved, 6),
        "settled_actual": round(settled, 6) if settled > 0 else None,
        "settlement_status": ("settled" if reserved <= 1e-9 and settled > 0 else
                              ("partially_settled" if settled > 0 and reserved > 1e-9 else
                               ("unsettled" if reserved > 1e-9 else "no_paid_attempts"))),
        "observed_debit_reference": round(observed_total, 6) if observed_known else None,
        "remaining_executable_budget": round(remaining, 6) if remaining is not None else None,
        "gpu_session_count": len(session_rows),
        "gpu_launch_count": launch_total,
        "model_load_count": load_total,
        "sessions": session_rows,
        "balance_difference_policy": BALANCE_POLICY,
        "note": ("credits_reserved_upper_bound 为未结算预留上界；credits_settled_actual 仅在显式结算事件后非零；"
                 "余额观测差仅参考；共享 GPU 会话费用按会话统计一次，不重复填入子任务。"),
    }
