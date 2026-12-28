"""AUP 任务统一阶段状态语义（v3.3.3 共享，模板与 Web 平台/导出共用）。

核心口径：
- 云端推理成功（AUP 返回了正文）≠ 格式解析成功 ≠ 目标/路径校验通过 ≠
  测试文件落盘成功 ≠ 本地测试执行通过；
- 未执行/未评估/未记录的阶段不得显示为成功、失败或伪造数字 0；
- 只有实际有已接受请求且已落盘文件时，才允许声明“成功文件已保留”；
- 自动关机确认与费用结算独立于本地测试结果；
- 历史实验缺少阶段字段时保留旧字段并标记未记录，不推断为成功。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

SCHEMA_VERSION = "3.5.0"
# v3.5.0：结构未破坏性变化时仍接受 v3.3/v3.4 历史状态对象，避免旧实验目录被误判为不可用；
# 非法/未知版本（例如 "0.0"）仍然拒绝。
_COMPATIBLE_SCHEMA_RE = r"^3\.[3-5]\.\d+$"


def is_compatible_schema_version(value: Any) -> bool:
    import re as _re
    return isinstance(value, str) and bool(_re.match(_COMPATIBLE_SCHEMA_RE, value))


CLOUD_OK_STATUSES = {"ok", "succeeded", "success", "completed", "complete", "passed", "done"}
CLOUD_FAILED_STATUSES = {"error", "failed", "failure", "rejected", "invalid", "crashed"}
CLOUD_CANCELLED_STATUSES = {"cancelled", "canceled", "aborted"}
CLOUD_TIMEOUT_STATUSES = {"timeout", "timed_out", "timedout", "deadline_exceeded"}
CLOUD_PENDING_STATUSES = {"pending", "processing", "queued", "running", "in_progress",
                          "submitted", "waiting"}

STAGE_LABELS = {
    "submission": "请求提交",
    "cloud_inference": "云端推理",
    "response_return": "回复返回",
    "format_parse": "格式解析",
    "target_path_validation": "目标/路径校验",
    "conflict_check": "文件冲突检查",
    "materialization": "测试文件落盘",
    "test_execution": "测试执行",
    "coverage": "覆盖率",
    "mutation": "变异测试",
    "cloud_shutdown": "云端关机确认",
    "cost_settlement": "费用结算",
}
STAGE_ORDER = tuple(STAGE_LABELS)

STATE_LABELS = {
    "not_executed": "未执行",
    "not_evaluated": "未评估",
    "not_recorded": "未记录",
    "incomplete": "数据不完整（未知）",
    "unknown": "未知",
    "inconsistent": "统计口径不一致",
    "all_success": "全部成功",
    "partial_success": "部分成功",
    "all_failed": "全部失败",
    "cancelled": "已取消",
    "timeout": "执行超时",
    "infrastructure_failure": "云端/基础设施失败",
    "not_materialized": "未落盘",
    "needs_attention": "待人工处理",
    "test_failed": "本地测试失败",
    "generation_succeeded_tests_not_executed": "测试文件已生成，本地测试未执行",
    "generation_succeeded_tests_unverified": "测试文件已生成，本地测试结果未核实",
    "generation_succeeded": "测试文件已生成",
}
TEST_COUNT_FIELDS = ("total", "passed", "failed", "errors", "skipped")

FAILURE_STAGE_LABELS = {
    "parse": STAGE_LABELS["format_parse"],
    "format_parse": STAGE_LABELS["format_parse"],
    "validation": STAGE_LABELS["target_path_validation"],
    "target_path_validation": STAGE_LABELS["target_path_validation"],
    "conflict": STAGE_LABELS["conflict_check"],
    "conflict_check": STAGE_LABELS["conflict_check"],
    "materialization": STAGE_LABELS["materialization"],
    "cloud_inference": STAGE_LABELS["cloud_inference"],
}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_list_json(path: Path) -> list[Any]:
    try:
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _read_file_with_error(path: Path, *, expect: str = "dict") -> tuple[Any, str]:
    """读取原始产物 JSON；返回 (data, error)。缺失不算错误，损坏返回明确 error。"""
    if not path.is_file():
        return ({} if expect == "dict" else []), ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ({} if expect == "dict" else []), f"{path.name} 读取/解析失败：{exc}"
    if expect == "dict" and not isinstance(data, dict):
        return {}, f"{path.name} 类型不是对象（损坏）"
    if expect == "list" and not isinstance(data, list):
        return [], f"{path.name} 类型不是列表（损坏）"
    return data, ""


def _coerce_nonneg_int(value: Any) -> tuple[int | None, str]:
    """区分真实零值、缺失与非法值；bool 不是整数计数。"""
    if value is None:
        return None, "missing"
    if isinstance(value, bool) or type(value) is not int:
        return None, "invalid"
    if value < 0:
        return None, "invalid"
    return int(value), "recorded"


def _cloud_status_category(value: Any) -> str:
    """把云端请求状态归一为 ok/failed/cancelled/timeout/pending/unknown；
    缺失(None/空串)返回 missing_status，不推断为失败。"""
    if value is None:
        return "missing_status"
    if not isinstance(value, str):
        return "unknown"
    text = value.strip().lower()
    if not text:
        return "missing_status"
    if text in CLOUD_OK_STATUSES:
        return "ok"
    if text in CLOUD_FAILED_STATUSES:
        return "failed"
    if text in CLOUD_CANCELLED_STATUSES:
        return "cancelled"
    if text in CLOUD_TIMEOUT_STATUSES:
        return "timeout"
    if text in CLOUD_PENDING_STATUSES:
        return "pending"
    return "unknown"


def _single_cloud_record_category(record: Mapping[str, Any]) -> str:
    """单条云端记录分类：status 优先；status 缺失时仅接受显式 ok 布尔值。"""
    status_present = "status" in record and record.get("status") is not None and str(
        record.get("status")).strip() != ""
    category = _cloud_status_category(record.get("status") if status_present else None)
    if category == "missing_status" and not status_present:
        if record.get("ok") is True:
            return "ok"
        if record.get("ok") is False:
            return "failed"
    return category


def _classify_cloud_records(*, declared_count: int | None, declared_state: str,
                            raw_results: Any, results_present: bool,
                            expected_ids: list[str] | None = None) -> dict[str, Any]:
    """P2-01 云端请求记录判定：只依据完整一致证据给出全部成功/失败结论。

    - 记录缺失、缺 status、未知 status、重复 ID、缺失 ID、多余记录、非法 request_count
      均不会被计为失败或成功；保留已知计数并给出明确 data_quality/status。
    - 不填充伪造的 0；无任何记录时 ok/failed 为 None。
    """
    expected_ids = [str(x) for x in (expected_ids or []) if str(x)]
    invalid_fields: list[str] = []
    inconsistent_fields: list[str] = []
    if declared_state == "invalid":
        invalid_fields.append("request_count")
    if results_present and raw_results is not None and not isinstance(raw_results, list):
        invalid_fields.append("request_results")
    if not results_present and raw_results is not None and raw_results != []:
        invalid_fields.append("request_results")
    if invalid_fields:
        return {
            "status": "invalid", "complete": False, "data_quality": "invalid",
            "declared_count": declared_count, "recorded_count": None,
            "ok_count": None, "failed_count": None, "cancelled_count": None,
            "timeout_count": None, "pending_count": None, "unknown_count": None,
            "missing_status_count": None, "missing_record_count": None,
            "duplicate_count": None, "excess_record_count": None,
            "missing_id_count": None, "missing_request_ids": [],
            "duplicate_request_ids": [], "invalid_fields": invalid_fields,
            "inconsistent_fields": [], "by_id": {},
        }
    raw_list: list[Any] = list(raw_results) if isinstance(raw_results, list) else []
    has_records = bool(raw_list)
    # 声明数缺失时（旧历史记录没有 request_count）：若存在记录则按唯一记录数作为声明数，
    # 不凭空推断额外缺失；没有任何记录仍保持 unknown。
    effective_declared = declared_count
    if effective_declared is None and declared_state == "missing" and has_records:
        effective_declared = len(raw_list)
    ok_count = 0
    failed_count = 0
    cancelled_count = 0
    timeout_count = 0
    pending_count = 0
    unknown_count = 0
    missing_status_count = 0
    duplicate_count = 0
    excess_record_count = 0
    missing_id_count = 0
    duplicate_ids: list[str] = []
    seen_ids: dict[str, str] = {}
    by_id: dict[str, str] = {}
    unique_record_count = 0
    for item in raw_list:
        if not isinstance(item, Mapping):
            invalid_fields.append("request_results_item")
            continue
        rid_raw = item.get("id", item.get("request_id", ""))
        rid = str(rid_raw) if rid_raw is not None else ""
        if not rid.strip():
            missing_id_count += 1
        category = _single_cloud_record_category(item)
        if rid and rid in seen_ids:
            duplicate_count += 1
            if rid not in duplicate_ids:
                duplicate_ids.append(rid)
            continue
        unique_record_count += 1
        if rid:
            seen_ids[rid] = category
            by_id[rid] = category
        if category == "ok":
            ok_count += 1
        elif category == "failed":
            failed_count += 1
        elif category == "cancelled":
            cancelled_count += 1
        elif category == "timeout":
            timeout_count += 1
        elif category == "pending":
            pending_count += 1
        elif category == "missing_status":
            missing_status_count += 1
        else:
            unknown_count += 1
    if invalid_fields:
        # 记录条目类型非法时不提供合计数字
        return {
            "status": "invalid", "complete": False, "data_quality": "invalid",
            "declared_count": effective_declared, "recorded_count": len(raw_list),
            "ok_count": None, "failed_count": None, "cancelled_count": None,
            "timeout_count": None, "pending_count": None, "unknown_count": None,
            "missing_status_count": None, "missing_record_count": None,
            "duplicate_count": None, "excess_record_count": None,
            "missing_id_count": None, "missing_request_ids": [],
            "duplicate_request_ids": [], "invalid_fields": invalid_fields,
            "inconsistent_fields": [], "by_id": {},
        }
    missing_record_count: int | None = None
    if effective_declared is not None:
        missing_record_count = max(0, effective_declared - unique_record_count)
        excess_record_count = max(0, len(raw_list) - effective_declared)
    if duplicate_count:
        inconsistent_fields.append("duplicate_request_ids")
    if missing_id_count:
        inconsistent_fields.append("missing_request_id")
    if excess_record_count:
        inconsistent_fields.append("excess_records")
    missing_request_ids = [rid for rid in expected_ids if rid not in seen_ids]
    if effective_declared is not None and missing_record_count and not missing_request_ids:
        # 合成/单元场景没有请求计划 ID：不捏造具体 ID，仅保留缺失数量
        pass
    if missing_record_count:
        inconsistent_fields.append("missing_request_records")
    if missing_status_count:
        inconsistent_fields.append("missing_status")
    if unknown_count:
        inconsistent_fields.append("unknown_status")
    if missing_status_count or unknown_count:
        inconsistent_fields.append("incomplete_status_values")
    # 记录完全缺失：明确未记录，不推断成功/失败，也不填 0
    if not has_records:
        data_quality = "incomplete" if (results_present and isinstance(raw_results, list)) else "not_recorded"
        if effective_declared == 0 and results_present and isinstance(raw_results, list):
            data_quality = "complete"
        return {
            "status": "not_recorded" if effective_declared not in (0,) else "succeeded",
            "complete": bool(effective_declared == 0 and results_present
                             and isinstance(raw_results, list)),
            "data_quality": data_quality,
            "declared_count": effective_declared, "recorded_count": 0,
            "ok_count": None, "failed_count": None, "cancelled_count": None,
            "timeout_count": None, "pending_count": None, "unknown_count": None,
            "missing_status_count": None,
            "missing_record_count": effective_declared,
            "duplicate_count": 0, "excess_record_count": 0, "missing_id_count": 0,
            "missing_request_ids": list(expected_ids) if effective_declared else [],
            "duplicate_request_ids": [], "invalid_fields": [],
            "inconsistent_fields": [x for x in inconsistent_fields if x in {
                "missing_request_records", "excess_records"}],
            "by_id": {},
        }
    mixed_pending = bool(pending_count and (
        ok_count or failed_count or cancelled_count or timeout_count))
    if duplicate_count or excess_record_count or missing_id_count:
        data_quality = "inconsistent"
    elif missing_record_count or missing_status_count or unknown_count or mixed_pending:
        data_quality = "incomplete"
    elif effective_declared is None:
        data_quality = "incomplete"
    else:
        data_quality = "complete"
    complete = bool(data_quality == "complete" and effective_declared is not None)
    if not complete and data_quality == "complete":
        data_quality = "incomplete"
    if data_quality == "invalid":
        status = "invalid"
    elif data_quality == "inconsistent":
        status = "inconsistent"
    elif not complete:
        status = "incomplete"
    elif effective_declared and ok_count == effective_declared:
        status = "succeeded"
    elif effective_declared and failed_count == effective_declared:
        status = "failed"
    elif effective_declared and cancelled_count == effective_declared:
        status = "cancelled"
    elif effective_declared and timeout_count == effective_declared:
        status = "timeout"
    elif effective_declared and pending_count == effective_declared:
        status = "pending"
    elif effective_declared == 0:
        status = "succeeded"
    else:
        status = "partial"
    return {
        "status": status, "complete": complete, "data_quality": data_quality,
        "declared_count": effective_declared, "recorded_count": len(raw_list),
        "ok_count": ok_count, "failed_count": failed_count,
        "cancelled_count": cancelled_count, "timeout_count": timeout_count,
        "pending_count": pending_count, "unknown_count": unknown_count,
        "missing_status_count": missing_status_count,
        "missing_record_count": missing_record_count,
        "duplicate_count": duplicate_count, "excess_record_count": excess_record_count,
        "missing_id_count": missing_id_count,
        "missing_request_ids": missing_request_ids,
        "duplicate_request_ids": duplicate_ids,
        "invalid_fields": [], "inconsistent_fields": inconsistent_fields,
        "by_id": by_id,
    }


def error_status(reason: str = "统一状态解析失败") -> dict[str, Any]:
    """统一状态构建失败时的安全降级状态：不退回旧云端计数，不推断成功。"""
    text = str(reason or "统一状态解析失败")
    generation = {
        "state": "incomplete", "state_label": STATE_LABELS["incomplete"],
        "request_count": None, "cloud_inference_ok_count": None,
        "cloud_inference_failed_count": None, "accepted_request_count": None,
        "failed_request_count": None, "conflict_count": None,
        "materialized_file_count": None, "materialized_files": [],
        "parse_ok_count": 0, "parse_recovered_count": 0, "parse_failed_count": 0,
        "partial_failure": None, "files_preserved_claim": False,
        "files_preserved_text": "统一状态解析失败，无法核实接受/落盘/测试结果；不回退旧统计口径。",
        "failed_phase": "", "run_status": "", "aup_state": "",
        "data_completeness": "incomplete", "missing_fields": ["status"],
        "invalid_fields": [], "inconsistent_fields": [],
        "accepted_request_count_state": "unknown", "failed_request_count_state": "unknown",
        "conflict_count_state": "unknown", "request_count_state": "unknown",
        "cloud_state": "not_recorded", "cloud_ok_count": None,
        "cloud_failed_count": None, "cloud_cancelled_count": None,
        "cloud_timeout_count": None, "cloud_pending_count": None,
        "cloud_unknown_count": None, "cloud_missing_status_count": None,
        "cloud_missing_record_count": None, "cloud_duplicate_count": None,
        "cloud_excess_record_count": None, "cloud_missing_id_count": None,
        "cloud_recorded_count": None, "cloud_declared_count": None,
        "cloud_data_quality": "not_recorded", "cloud_complete": False,
        "cloud_inconsistent_fields": [], "contradiction_fields": [],
        "validated_request_count": None,
        "materialization_integrity_state": "not_recorded",
        "generated_files_complete": None, "reviewed_tests_complete": None,
        "reviewed_tests_missing": None, "missing_generated_files": [],
        "missing_reviewed_files": [], "reviewed_modified_files": [],
        "available_generated_file_count": None, "written_file_count": None,
        "materialization_recovery_hint": "",
        "record_errors": [text],
    }
    stages = {
        key: {"key": key, "label": STAGE_LABELS.get(key, key), "status": "not_recorded"}
        for key in STAGE_ORDER
    }
    stages["cloud_inference"] = {
        "key": "cloud_inference", "label": STAGE_LABELS["cloud_inference"],
        "status": "not_recorded", "ok_count": None, "failed_count": None,
        "cancelled_count": None, "timeout_count": None, "pending_count": None,
        "unknown_count": None, "missing_status_count": None,
        "missing_record_count": None, "duplicate_count": None,
        "excess_record_count": None, "declared_count": None, "recorded_count": None,
        "complete": False, "data_quality": "not_recorded", "reason": text,
    }
    stages["materialization"] = {
        "key": "materialization", "label": STAGE_LABELS["materialization"],
        "status": "not_recorded", "file_count": 0, "files": [],
        "available_generated_files": [], "missing_generated_files": [],
        "missing_reviewed_files": [], "integrity_state": "not_recorded",
        "generated_tests_complete": None, "reviewed_tests_complete": None,
        "reason": text,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "error": text,
        "generation": generation,
        "outcome": {"state": "incomplete", "label": STATE_LABELS["incomplete"],
                    "shutdown_state": "not_recorded", "settlement_state": "not_recorded",
                    "test_execution_state": "not_recorded"},
        "counts": {"request_count": None, "cloud_inference_ok_count": None,
                   "cloud_inference_failed_count": None, "accepted_request_count": None,
                   "failed_request_count": None, "conflict_count": None,
                   "materialized_file_count": None, "parse_ok_count": 0,
                   "parse_recovered_count": 0, "parse_failed_count": 0},
        "files_preserved": {"claim_allowed": False, "files": [],
                            "text": generation["files_preserved_text"],
                            "state": "unknown"},
        "stages": stages, "stage_order": list(STAGE_ORDER), "requests": [],
        "request_count": None, "record_errors": [text],
        "notes": ["统一状态解析失败；已降级为未核实，禁止使用旧云端计数替代模板接受口径。"],
    }


def status_shape_errors(status: Any) -> list[str]:
    """校验统一状态对象结构/字段类型/口径一致性；返回错误列表（空表示可用）。"""
    errors: list[str] = []
    if not isinstance(status, Mapping):
        return ["status_not_mapping"]
    if not is_compatible_schema_version(status.get("schema_version")):
        errors.append("schema_version_mismatch")
    generation = status.get("generation")
    outcome = status.get("outcome")
    files_preserved = status.get("files_preserved")
    stages = status.get("stages")
    counts = status.get("counts")
    if not isinstance(generation, Mapping):
        errors.append("generation_not_mapping")
        generation = {}
    if not isinstance(outcome, Mapping):
        errors.append("outcome_not_mapping")
        outcome = {}
    if not isinstance(files_preserved, Mapping):
        errors.append("files_preserved_not_mapping")
        files_preserved = {}
    if not isinstance(stages, Mapping):
        errors.append("stages_not_mapping")
        stages = {}
    if not isinstance(counts, Mapping):
        errors.append("counts_not_mapping")
        counts = {}
    if not isinstance(status.get("requests"), list):
        errors.append("requests_not_list")
    required_gen = (
        "state", "state_label", "request_count", "accepted_request_count",
        "failed_request_count", "materialized_file_count", "materialized_files",
        "files_preserved_claim", "files_preserved_text", "data_completeness",
    )
    for key in required_gen:
        if key not in generation:
            errors.append(f"generation_missing_{key}")
    gen_state = generation.get("state")
    if not isinstance(gen_state, str) or not gen_state or gen_state == "unknown":
        errors.append("generation_state_invalid")
    elif gen_state not in STATE_LABELS:
        errors.append("generation_state_unknown_label")
    for key in ("request_count", "accepted_request_count", "failed_request_count",
                "materialized_file_count"):
        value = generation.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or value < 0):
            errors.append(f"generation_{key}_invalid_type")
    if not isinstance(generation.get("materialized_files"), list):
        errors.append("generation_materialized_files_not_list")
    claim = generation.get("files_preserved_claim")
    if not isinstance(claim, bool):
        errors.append("generation_files_preserved_claim_not_bool")
    if gen_state in {"all_success", "partial_success"} and claim is not True:
        errors.append("success_state_without_preserved_claim")
    mat_count = generation.get("materialized_file_count")
    accepted = generation.get("accepted_request_count")
    failed = generation.get("failed_request_count")
    request_count = generation.get("request_count")
    if claim is True:
        if not isinstance(mat_count, int) or mat_count <= 0:
            errors.append("preserved_claim_without_files")
        if not isinstance(accepted, int) or accepted <= 0:
            errors.append("preserved_claim_without_accepted")
    if all(isinstance(v, int) and not isinstance(v, bool)
           for v in (accepted, failed, request_count)):
        if accepted + failed != request_count or accepted > request_count or failed > request_count:
            if gen_state in {"all_success", "partial_success", "all_failed"} or \
                    generation.get("data_completeness") == "complete":
                errors.append("accepted_failed_request_count_inconsistent")
    if gen_state == "all_success":
        if not (isinstance(accepted, int) and isinstance(request_count, int)
                and accepted == request_count and failed == 0):
            errors.append("all_success_count_mismatch")
    required_counts = (
        "request_count", "accepted_request_count", "failed_request_count",
        "materialized_file_count", "cloud_inference_ok_count",
        "cloud_inference_failed_count",
    )
    for key in required_counts:
        if key not in counts:
            errors.append(f"counts_missing_{key}")
        elif counts.get(key) != generation.get(key):
            errors.append(f"counts_mismatch_{key}")
    for key in ("request_count", "accepted_request_count", "failed_request_count",
                "materialized_file_count", "cloud_inference_ok_count",
                "cloud_inference_failed_count"):
        value = counts.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or value < 0):
            errors.append(f"counts_{key}_invalid_type")
    if not isinstance(outcome.get("state"), str) or not outcome.get("state"):
        errors.append("outcome_missing_state")
    if not isinstance(outcome.get("label"), str) or not outcome.get("label"):
        errors.append("outcome_missing_label")
    if not isinstance(files_preserved.get("claim_allowed"), bool):
        errors.append("files_preserved_claim_allowed_missing")
    elif isinstance(claim, bool) and files_preserved.get("claim_allowed") != claim:
        errors.append("files_preserved_claim_mismatch")
    if not isinstance(files_preserved.get("files"), list):
        errors.append("files_preserved_files_not_list")
    elif isinstance(generation.get("materialized_files"), list) and \
            files_preserved.get("files") != generation.get("materialized_files"):
        errors.append("files_preserved_files_mismatch")
    if not isinstance(files_preserved.get("state"), str) or not files_preserved.get("state"):
        errors.append("files_preserved_state_missing")
    if not isinstance(files_preserved.get("text"), str):
        errors.append("files_preserved_text_missing")
    if not stages:
        errors.append("stages_empty")
    else:
        for key in STAGE_ORDER:
            item = stages.get(key)
            if not isinstance(item, Mapping):
                errors.append(f"stage_{key}_missing")
            elif not isinstance(item.get("status"), str) or not item.get("status"):
                errors.append(f"stage_{key}_status_missing")
    return errors


def status_is_usable(status: Any) -> bool:
    return not status_shape_errors(status)


def _latest_attempt(exp_dir: Path) -> Path | None:
    root = exp_dir / "attempts"
    if not root.is_dir():
        return None
    from .round_review import latest_execution
    return latest_execution(p for p in root.iterdir() if p.is_dir() and p.name.startswith("run-"))


def _attended_records(root, aup, run, plan, batch):
    """Read older desktop calls only when plan, response and batch agree by ID and digest."""
    if (aup.get("mode") != "attended_session" or "request_results" in aup
            or run.get("aup_transport") != "attended_session" or aup.get("simulated") is not False
            or not aup.get("session_id") or aup["session_id"] != run.get("aup_session_id")
            or not aup.get("commit") or aup["commit"] != run.get("aup_model_revision")
            or not aup.get("model") or aup["model"] != run.get("model")):
        return None
    n = aup.get("request_count")
    if type(n) is not int or n < 1 or n != plan.get("request_count") or n != batch.get("request_count"):
        return None
    path = root / "model_calls.json"
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root.resolve():
        return None
    calls, error = _read_file_with_error(path)
    if error or calls.get("discarded_count"):
        return None
    items, plans, results = calls.get("calls"), plan.get("requests"), batch.get("requests")
    for seq in (items, plans, results):
        if not isinstance(seq, list) or len(seq) != n or not all(isinstance(v, dict) for v in seq):
            return None
    def index(seq):
        return {v["request_id"]: v for v in seq if isinstance(v.get("request_id"), str) and v["request_id"]}
    by_plan, by_result = index(plans), index(results)
    if len(by_plan) != n or by_plan.keys() != by_result.keys():
        return None
    rows = {}
    for call in items:
        extra, params = call.get("extra"), call.get("params")
        if not isinstance(extra, dict) or not isinstance(params, dict):
            return None
        rid = extra.get("request_id")
        if (not isinstance(rid, str) or rid not in by_plan or rid in rows
                or params.get("provider") != "aup_cloud" or params.get("model_mode") != "aup"
                or call.get("requested_model") != aup["model"] or call.get("reused") is not False
                or call.get("status") != "ok" or call.get("response_saved") is not True):
            return None
        result = by_result[rid]
        prompt, response = call.get("prompt_sha256"), call.get("raw_reply_sha256")
        if (not all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in (prompt, response))
                or by_plan[rid].get("prompt_sha256") != prompt or result.get("prompt_sha256") != prompt
                or result.get("raw_reply_sha256") != response
                or _extract_stage(result.get("stages"), "cloud_inference").get("status") != "ok"):
            return None
        rows[rid] = {"id": rid, "status": call["status"], "raw_reply_sha256": response}
    if aup.get("cloud_inference_ok_count") != n or aup.get("cloud_inference_failed_count") != 0:
        return None
    return list(rows.values())


def attended_settlement(aup, run):
    """Use matching desktop shutdown records only. A balance observation is not a receipt."""
    if aup.get("mode") != "attended_session":
        return aup
    shutdown = aup.get("shutdown") if isinstance(aup.get("shutdown"), dict) else {}
    recorded = run.get("aup_shutdown") if isinstance(run.get("aup_shutdown"), dict) else {}
    billing = run.get("cloud_billing") if isinstance(run.get("cloud_billing"), dict) else {}
    sid = aup.get("session_id")
    bound = (bool(sid) and sid == run.get("aup_session_id") and run.get("aup_transport") == "attended_session"
             and all(x.get("confirmed") is True and x.get("reconciled_row_id") == sid
                     and x.get("managed_by") == "user_attended_session" for x in (shutdown, recorded))
             and type(billing.get("closing")) is int and billing["closing"] >= 0)
    status = dict(shutdown, stop_confirmed=bound, confirmed=bound, auto_shutdown=False, auto_restart=False)
    status["text"] = "本场已确认停机" if bound else "未关联停机确认，请到模型管理或官网核实"
    status["confirmed_at"] = shutdown.get("reconciled_at") if bound else None
    quota = {}
    if bound:
        quota = {"before": billing.get("opening"), "after": billing.get("recheck_balance", billing["closing"]),
                 "observed_debit": billing.get("recheck_net", billing.get("net"))}
        if type(billing.get("declared")) is int and billing["declared"] >= 0:
            quota["verified_settlement"] = f"本人按账单登记 {billing['declared']} 积分（整场）"
    return {**aup, "shutdown": status, "quota": quota}


def build_from_directory(exp_dir: str | Path, attempt: str | Path | None = None) -> dict[str, Any]:
    """从实验目录读取真实产物并生成统一状态（不修改原始文件）。"""
    root = Path(exp_dir)
    att_dir = Path(attempt) if attempt else _latest_attempt(root)
    errors: list[str] = []
    aup, err = _read_file_with_error(root / "aup_execution.json")
    if err:
        errors.append(err)
    batch, err = _read_file_with_error(root / "batch_results.json")
    if err:
        errors.append(err)
    batch_requests, err = _read_file_with_error(root / "batch_requests.json")
    if err:
        errors.append(err)
    run_json, err = _read_file_with_error(root / "run.json")
    if err:
        errors.append(err)
    aup = attended_settlement(aup, run_json)
    recovered = _attended_records(root, aup, run_json, batch_requests, batch)
    if recovered is not None:
        aup["request_results"] = recovered
    generated_files_raw, err = _read_file_with_error(root / "generated_files.json", expect="list")
    if err:
        errors.append(err)
    generated_files = [str(x) for x in generated_files_raw if isinstance(x, str)]
    scorecard, err = _read_file_with_error(att_dir / "scorecard.json") if att_dir else ({}, "")
    if err:
        errors.append(err)
    execution_summary, err = _read_file_with_error(
        att_dir / "execution_summary.json") if att_dir else ({}, "")
    if err:
        errors.append(err)
    status = build_status(
        aup=aup, batch=batch, batch_requests=batch_requests, run_json=run_json,
        scorecard=scorecard, execution_summary=execution_summary,
        generated_files=generated_files, record_errors=errors,
    )
    if recovered is not None:
        status["generation"]["cloud_record_source"] = "model_calls_verified_against_batch"
    return status


def _status_ok_value(value: Any) -> str:
    text = str(value or "").strip().lower()
    mapping = {
        "ok": "ok", "succeeded": "ok", "success": "ok", "passed": "ok", "accepted": "ok",
        "recovered": "recovered", "repaired": "recovered",
        "failed": "failed", "error": "failed", "rejected": "failed", "conflict": "failed",
        "not_executed": "not_executed", "skipped": "not_executed",
        "not_evaluated": "not_evaluated", "not_measured": "not_evaluated",
        "not_recorded": "not_recorded", "unknown": "not_recorded",
        "pending_commit": "pending",
    }
    return mapping.get(text, text or "not_recorded")


def _extract_stage(stages: Mapping[str, Any] | None, key: str) -> dict[str, Any]:
    if not isinstance(stages, Mapping):
        return {}
    value = stages.get(key)
    if isinstance(value, Mapping):
        out = dict(value)
        out["status"] = _status_ok_value(out.get("status"))
        return out
    if isinstance(value, str):
        return {"status": _status_ok_value(value)}
    return {}


def _failure_stage_label(rec: Mapping[str, Any], stages: list[tuple[str, str]]) -> str:
    explicit = str(rec.get("failure_stage") or "")
    if explicit:
        return explicit
    for key, status in stages:
        if status in {"failed", "rejected"}:
            return FAILURE_STAGE_LABELS.get(key, STAGE_LABELS.get(key, key))
    return ""


def _default_hint(stage: str, code: str = "") -> str:
    text = f"{stage} {code}".lower()
    if "conflict" in text or "冲突" in stage:
        return "先到请求/已有文件优先，不覆盖；请检查生成路径映射与已有测试文件，按需更换目标或实验目录重跑。"
    if "解析" in stage or "parse" in text or "json" in text:
        return "原始回复已保留；可修正模型输出格式后离线恢复或重跑，勿手工执行未校验内容。"
    if "校验" in stage or "path" in text or "target" in text:
        return "仅允许平台指定测试目录内的目标测试文件；请检查模型输出路径与目标归属，冲突/越界请求不会覆盖已有文件。"
    if "落盘" in stage or "material" in text:
        return "检查磁盘空间/权限与已有产物；系统使用暂存与回滚，不会留下半成品，可安全重试。"
    if "反" in text or "推理" in stage or "cloud" in text:
        return "查看云端任务摘要与恢复提示；不会自动重启或自动续费。"
    return "查看请求阶段明细与原始回复记录后处理。"


def _classify_stage_counts(values: list[str], *, has_cloud_ok: bool = False) -> str:
    active = [v for v in values if v not in {"not_executed", "not_evaluated", "not_recorded", ""}]
    if not active:
        if any(v == "not_recorded" for v in values):
            return "not_recorded"
        if any(v == "not_evaluated" for v in values):
            return "not_evaluated"
        return "not_executed"
    ok_count = sum(1 for v in active if v in {"ok", "recovered"})
    failed_count = sum(1 for v in active if v == "failed")
    pending_count = sum(1 for v in active if v == "pending")
    if pending_count and ok_count + failed_count:
        return "partial"
    if failed_count and ok_count:
        return "partial"
    if failed_count:
        return "failed"
    if ok_count:
        if len(active) < len(values) and any(v == "not_evaluated" for v in values):
            return "partial"
        return "succeeded"
    return "not_executed"


def _metric_stage(scorecard: Mapping[str, Any], key: str, label: str) -> dict[str, Any]:
    states = scorecard.get("metric_states") if isinstance(scorecard, Mapping) else {}
    details = scorecard.get("metric_details") if isinstance(scorecard, Mapping) else {}
    raw_state = None
    if isinstance(states, Mapping):
        raw_state = states.get(key)
    detail = details.get(key) if isinstance(details, Mapping) else None
    raw_text = str(raw_state or "").strip()
    low = raw_text.lower()
    if not raw_text:
        if not scorecard:
            status = "not_executed"
        else:
            status = "not_recorded"
    elif low in {"measured", "已测得", "measured_branch"} or raw_text in {"已测得"}:
        status = "measured"
    elif low in {"not_executed", "未执行"} or raw_text == "未执行":
        status = "not_executed"
    elif low in {"not_measured", "未测得"} or raw_text == "未测得":
        status = "not_evaluated"
    elif low in {"not_applicable", "不适用"} or raw_text == "不适用":
        status = "not_applicable"
    elif low in {"parse_error", "解析失败", "inconsistent", "口径不一致"} or raw_text in {"解析失败", "口径不一致"}:
        status = "parse_failed"
    elif low in {"disabled", "已关闭"} or raw_text == "已关闭":
        status = "disabled"
    else:
        status = low
    return {
        "status": status, "metric_state": raw_text or None,
        "detail": detail if isinstance(detail, (dict, str)) else None,
        "label": label,
    }


def _evaluate_test_stage(scorecard: Mapping[str, Any], run_status: str,
                         execution_summary: Mapping[str, Any]) -> dict[str, Any]:
    """将命令执行与统计可用性分开，退出码不能推导用例数量或通过率。"""
    result = _test_count_stage(scorecard, run_status, execution_summary)
    phases = execution_summary.get("stages") if isinstance(execution_summary, Mapping) else None
    phase = phases.get("生成后测试") if isinstance(phases, Mapping) else None
    if not isinstance(phase, Mapping) or phase.get("status") == "已跳过":
        return result
    exit_code = phase.get("exit_code")
    if type(exit_code) is not int:
        if phase.get("status") in {"无法启动", "超时"}:
            return {"status": "failed", "reason": "本地测试命令" + phase["status"],
                    "counts": {}, "data_quality": "missing"}
        return result
    result.update(command_executed=True, exit_code=exit_code)
    if result["status"] in {"not_executed", "not_evaluated", "not_recorded"}:
        result["status"] = "failed" if exit_code else "not_evaluated"
        result.setdefault("data_quality", "missing")
        result["reason"] = f"生成后测试命令已执行，退出码 {exit_code}，用例统计未核实"
    elif exit_code and result["status"] == "succeeded":
        result.update(status="failed", data_quality="inconsistent", counts={},
                      reason=f"生成后测试命令退出码 {exit_code} 与通过统计冲突")
    return result


def _test_count_stage(scorecard, run_status, execution_summary):
    """只校验明确记录的测试统计。"""
    has_tc_key = isinstance(scorecard, Mapping) and "test_counts" in scorecard
    raw_tc = scorecard.get("test_counts") if has_tc_key else None
    if has_tc_key:
        if raw_tc is None:
            return {"status": "not_evaluated", "data_quality": "missing", "counts": {},
                    "reason": "test_counts 为 null/未记录，缺少测试执行统计"}
        if not isinstance(raw_tc, Mapping):
            return {"status": "not_evaluated", "data_quality": "invalid", "counts": {},
                    "reason": f"test_counts 类型非法（{type(raw_tc).__name__}），无法确认测试结果"}
        if not raw_tc:
            return {"status": "not_evaluated", "data_quality": "incomplete", "counts": {},
                    "reason": "test_counts 为空，缺少 total/passed/failed/errors/skipped"}
        available = {k: raw_tc.get(k) for k in TEST_COUNT_FIELDS
                     if k in raw_tc and raw_tc.get(k) is not None}
        if "pass_rate" in raw_tc and raw_tc.get("pass_rate") is not None:
            available["pass_rate"] = raw_tc.get("pass_rate")
        invalid = [k for k in TEST_COUNT_FIELDS
                   if k in raw_tc and raw_tc.get(k) is not None
                   and (isinstance(raw_tc.get(k), bool) or type(raw_tc.get(k)) is not int
                        or raw_tc.get(k) < 0)]
        missing = [k for k in TEST_COUNT_FIELDS
                   if k not in raw_tc or raw_tc.get(k) is None]
        if invalid:
            return {"status": "not_evaluated", "data_quality": "invalid",
                    "counts": available, "invalid_fields": invalid,
                    "reason": "test_counts 字段类型/取值非法：" + "、".join(invalid)}
        if missing:
            return {"status": "not_evaluated", "data_quality": "incomplete",
                    "counts": available, "missing_fields": missing,
                    "reason": "test_counts 不完整，缺少字段：" + "、".join(missing)
                              + "；不得据此认定测试成功"}
        total, passed = int(raw_tc["total"]), int(raw_tc["passed"])
        failed, errors = int(raw_tc["failed"]), int(raw_tc["errors"])
        skipped = int(raw_tc["skipped"])
        category_sum = passed + failed + errors + skipped
        if total != category_sum:
            return {"status": "not_evaluated", "data_quality": "inconsistent",
                    "counts": available,
                    "inconsistent_fields": ["total", "passed", "failed", "errors", "skipped"],
                    "reason": f"test_counts 口径不一致：总数 {total} ≠ 分类合计 {category_sum}"}
        if total == 0:
            return {"status": "not_evaluated", "data_quality": "zero",
                    "counts": available, "reason": "用例总数为 0，无测试通过证据"}
        if "pass_rate" in raw_tc and raw_tc.get("pass_rate") is not None:
            rate = raw_tc.get("pass_rate")
            if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= float(rate) <= 100:
                return {"status": "not_evaluated", "data_quality": "invalid",
                        "counts": available, "reason": "test_counts.pass_rate 非法或超出 0–100"}
            expected_rate = round(100.0 * passed / total, 2)
            if abs(float(rate) - expected_rate) > 0.05:
                return {"status": "not_evaluated", "data_quality": "inconsistent",
                        "counts": available,
                        "reason": f"test_counts.pass_rate={rate} 与 passed/total={expected_rate} 不一致"}
        if failed + errors > 0:
            return {"status": "failed", "data_quality": "complete", "counts": available,
                    "reason": ""}
        if passed == 0:
            return {"status": "not_evaluated", "data_quality": "zero",
                    "counts": available, "reason": "无用例实际通过（全部跳过）"}
        return {"status": "succeeded", "data_quality": "complete", "counts": available,
                "reason": ""}
    if run_status in {"created", "planned", "prompt_ready", "generating", ""} or (
            run_status == "failed" and not scorecard and not execution_summary):
        return {"status": "not_executed", "reason": "实验未进入/未完成本地测试执行阶段"}
    if not scorecard and not execution_summary:
        return {"status": "not_executed", "reason": "缺少测试执行记录"}
    return {"status": "not_recorded", "reason": "缺少显式 test_counts，未推断为成功或 0"}


def build_status(*, aup: Mapping[str, Any] | None = None, batch: Mapping[str, Any] | None = None,
                 batch_requests: Mapping[str, Any] | None = None,
                 run_json: Mapping[str, Any] | None = None,
                 scorecard: Mapping[str, Any] | None = None,
                 execution_summary: Mapping[str, Any] | None = None,
                 generated_files: list[str] | None = None,
                 record_errors: list[str] | None = None) -> dict[str, Any]:
    """由原始产物构建统一阶段状态；纯函数，不写盘。"""
    aup = dict(aup or {})
    batch = dict(batch or {})
    batch_requests = dict(batch_requests or {})
    run_json = dict(run_json or {})
    scorecard = dict(scorecard or {})
    execution_summary = dict(execution_summary or {})
    has_aup = bool(aup)
    has_batch = bool(batch)
    generated_files = [str(x) for x in (generated_files or []) if str(x)]

    aup_reqs: list[dict[str, Any]] = [r for r in (aup.get("request_results") or []) if isinstance(r, Mapping)]
    aup_by_id = {str(r.get("id") or r.get("request_id") or ""): dict(r) for r in aup_reqs}
    batch_reqs: list[dict[str, Any]] = [r for r in (batch.get("requests") or []) if isinstance(r, Mapping)]
    batch_by_id = {str(r.get("request_id") or r.get("id") or ""): dict(r) for r in batch_reqs}
    plan_reqs: list[dict[str, Any]] = [r for r in (batch_requests.get("requests") or []) if isinstance(r, Mapping)]
    plan_by_id = {str(r.get("request_id") or r.get("id") or ""): dict(r) for r in plan_reqs}

    order: list[str] = []
    for source in (batch_reqs, aup_reqs, plan_reqs):
        for item in source:
            rid = str(item.get("request_id") or item.get("id") or "")
            if rid and rid not in order:
                order.append(rid)

    # 批级显式落盘信息
    mat_root = batch.get("materialization") if isinstance(batch.get("materialization"), Mapping) else {}
    mat_root_status = _status_ok_value(mat_root.get("status"))
    mat_root_files = [str(x) for x in (mat_root.get("files") or []) if str(x)]

    records: list[dict[str, Any]] = []
    for rid in order:
        cloud = aup_by_id.get(rid, {})
        brec = batch_by_id.get(rid, {})
        plan = plan_by_id.get(rid, {})
        target = str(brec.get("target") or plan.get("target") or cloud.get("target") or "")
        if "," in target and not brec and not plan:
            target = str(cloud.get("target") or target)
        target = str(plan.get("target") or brec.get("target") or cloud.get("target") or "")
        stages_map = brec.get("stages") if isinstance(brec.get("stages"), Mapping) else {}
        batch_cloud_stage = _extract_stage(stages_map, "cloud_inference")
        cloud_status_raw = str(cloud.get("status") or "")
        if cloud:
            category = _single_cloud_record_category(cloud)
            cloud_state = {
                "ok": "ok", "failed": "error", "cancelled": "cancelled",
                "timeout": "timeout", "pending": "pending",
                "missing_status": "missing_status", "unknown": "unknown",
            }.get(category, "error")
        elif brec and batch_cloud_stage:
            batch_cloud_status = str(batch_cloud_stage.get("status") or "").strip().lower()
            cloud_state = {
                "ok": "ok", "succeeded": "ok", "failed": "error", "error": "error",
                "rejected": "error", "cancelled": "cancelled", "timeout": "timeout",
                "timed_out": "timeout", "pending": "pending", "processing": "pending",
                "missing_status": "missing_status", "unknown": "unknown",
            }.get(batch_cloud_status, "not_recorded")
        else:
            cloud_state = "not_recorded"
        cloud_ok = cloud_state == "ok"
        cloud_failed = cloud_state in {"error", "cancelled", "timeout"}
        cloud_error_kind = str(cloud.get("error_kind") or batch_cloud_stage.get("error_kind") or brec.get("error_kind") or "")
        cloud_error_message = str(cloud.get("error") or cloud.get("error_message")
                                  or batch_cloud_stage.get("reason") or brec.get("error_message") or "")

        # 响应返回
        raw_sha = str(brec.get("raw_reply_sha256") or cloud.get("raw_reply_sha256") or "")
        output_sha = str(brec.get("output_sha256") or cloud.get("output_sha256") or "")
        raw_path = str(brec.get("raw_reply_path") or cloud.get("raw_reply_path") or "")
        if not cloud and not brec:
            response_state = "not_recorded"
        elif cloud_state in {"error", "cancelled", "timeout"}:
            response_state = "not_returned"
        elif brec.get("status") == "empty_response" or cloud_error_kind == "empty_response":
            response_state = "empty"
        elif cloud_ok and (raw_sha or output_sha or raw_path or brec):
            response_state = "returned"
        elif cloud_ok:
            response_state = "not_recorded"
        else:
            response_state = "not_recorded"

        parse_stage = _extract_stage(stages_map, "format_parse")
        if not parse_stage:
            explicit_parse = brec.get("parse_status")
            if explicit_parse:
                parse_stage = {"status": _status_ok_value(explicit_parse)}
                if brec.get("parse_error"):
                    parse_stage["reason"] = str(brec.get("parse_error"))
                if brec.get("parse_mode"):
                    parse_stage["mode"] = str(brec.get("parse_mode"))
            elif brec.get("status") == "invalid_tests" and not cloud_failed:
                # 旧记录明确标记 invalid_tests（可能是解析或校验失败，无法区分）
                parse_stage = {"status": "not_evaluated",
                               "reason": str(brec.get("error_message") or "旧记录未区分解析/校验阶段")}
            elif cloud_ok and not has_batch:
                parse_stage = {"status": "not_evaluated", "reason": "缺少模板解析阶段记录"}
            elif has_batch and brec:
                parse_stage = {"status": "not_recorded", "reason": "旧记录未包含格式解析阶段字段"}
            elif cloud_failed:
                parse_stage = {"status": "not_executed", "reason": "云端未返回可解析正文"}
            else:
                parse_stage = {"status": "not_executed"}
        parse_state = _status_ok_value(parse_stage.get("status"))

        tv_stage = _extract_stage(stages_map, "target_path_validation")
        if not tv_stage:
            if brec and brec.get("status") == "invalid_tests" and parse_state in {"ok", "recovered"}:
                tv_stage = {"status": "failed",
                            "reason": str(brec.get("error_message") or "目标/路径校验失败（旧记录）")}
            elif cloud_failed:
                tv_stage = {"status": "not_executed"}
            elif parse_state in {"ok", "recovered"}:
                tv_stage = {"status": "not_recorded", "reason": "旧记录未区分目标/路径校验阶段"}
            else:
                tv_stage = {"status": "not_executed"}
        tv_state = _status_ok_value(tv_stage.get("status"))

        cf_stage = _extract_stage(stages_map, "conflict_check")
        rec_conflicts = [c for c in (brec.get("conflicts") or []) if isinstance(c, Mapping)]
        if not cf_stage:
            if rec_conflicts:
                cf_stage = {"status": "failed", "conflict_count": len(rec_conflicts),
                            "reason": str(rec_conflicts[0].get("reason") or "路径冲突，未覆盖")}
            elif cloud_failed or parse_state not in {"ok", "recovered"}:
                cf_stage = {"status": "not_executed"}
            elif tv_state in {"failed", "rejected"}:
                cf_stage = {"status": "not_executed"}
            elif brec and brec.get("status") in {"ok", "partial_conflict"}:
                cf_stage = {"status": "not_recorded", "reason": "旧记录未区分冲突检查阶段"}
            else:
                cf_stage = {"status": "not_executed"}
        cf_state = _status_ok_value(cf_stage.get("status"))
        if rec_conflicts and cf_state not in {"failed", "rejected"}:
            cf_state = "failed"

        mat_stage = _extract_stage(stages_map, "materialization")
        if not mat_stage:
            if mat_root and mat_root_status in {"ok", "failed", "not_executed"}:
                # 批级落盘结果应用于曾通过校验的请求
                accepted_marker = brec.get("accepted_files") or []
                if mat_root_status == "ok" and accepted_marker:
                    mat_stage = {"status": "ok", "files": [str(x) for x in accepted_marker]}
                elif mat_root_status == "failed" and accepted_marker:
                    mat_stage = {"status": "failed", "reason": str(mat_root.get("error") or "落盘失败")}
                else:
                    mat_stage = {"status": "not_executed" if mat_root_status != "failed" else "not_executed"}
            elif brec.get("accepted_files") and generated_files:
                names = [str(x) for x in brec.get("accepted_files") or []]
                if all(name in generated_files for name in names):
                    mat_stage = {"status": "ok", "files": names, "evidence": "generated_files.json"}
                else:
                    mat_stage = {"status": "failed", "reason": "accepted_files 未在 generated_files.json 中落盘"}
            elif brec:
                mat_stage = {"status": "not_executed"}
            else:
                mat_stage = {"status": "not_executed"}
        mat_state = _status_ok_value(mat_stage.get("status"))
        if mat_state == "pending":
            mat_state = "pending"

        # 请求最终处理状态
        if cloud_state == "cancelled":
            final_state = "cancelled"
        elif cloud_state == "error":
            final_state = "cloud_failed"
        elif cloud_state == "timeout":
            final_state = "cloud_timeout"
        elif cloud_state == "pending":
            final_state = "cloud_pending"
        elif cloud_state == "missing_status":
            final_state = "cloud_status_missing"
        elif cloud_state == "unknown":
            final_state = "cloud_unknown"
        elif cloud_state == "not_recorded":
            final_state = "not_recorded"
        elif cloud_state == "ok":
            if response_state == "empty":
                final_state = "empty_response"
            elif parse_state == "failed":
                final_state = "parse_failed"
            elif tv_state in {"failed", "rejected"}:
                final_state = "validation_failed"
            elif cf_state in {"failed", "rejected"}:
                final_state = "conflict"
            elif mat_state == "ok" or (mat_state in {"not_recorded", "not_executed"} and
                                       brec.get("status") == "ok" and brec.get("ok") is True and
                                       generated_files and brec.get("accepted_files")):
                final_state = "accepted"
            elif mat_state == "failed":
                final_state = "materialization_failed"
            elif mat_state == "incomplete":
                if (brec.get("ok") is True and (brec.get("accepted_files") or [])
                        and not (mat_stage.get("missing_generated_files") or [])):
                    final_state = (
                        "reviewed_tests_missing" if (
                            mat_stage.get("reviewed_tests_missing")
                            or mat_stage.get("missing_reviewed_files"))
                        else "materialization_incomplete")
                else:
                    final_state = "materialization_incomplete"
            elif mat_state == "pending":
                final_state = "pending_materialization"
            elif parse_state in {"not_evaluated", "not_recorded"}:
                final_state = "not_evaluated"
            else:
                final_state = "not_accepted"
        else:
            final_state = "not_evaluated"

        rec_accepted = final_state == "accepted"
        rec_accepted_files = [str(x) for x in (brec.get("accepted_files") or [])]
        if mat_stage.get("files"):
            rec_accepted_files = [str(x) for x in (mat_stage.get("files") or [])]
        if final_state == "materialization_incomplete":
            rec_accepted_files = []
        conflict_reason = ""
        if rec_conflicts:
            conflict_reason = str(rec_conflicts[0].get("reason") or "测试路径冲突，未覆盖已有/先到文件")
        reason_parts: list[str] = []
        if str(brec.get("error_message") or ""):
            reason_parts.append(str(brec.get("error_message")))
        if parse_state in {"failed", "rejected"} and str(parse_stage.get("reason") or ""):
            reason_parts.append(str(parse_stage.get("reason")))
        if tv_state in {"failed", "rejected"} and str(tv_stage.get("reason") or ""):
            reason_parts.append(str(tv_stage.get("reason")))
        if cf_state in {"failed", "rejected"}:
            if str(cf_stage.get("reason") or ""):
                reason_parts.append(str(cf_stage.get("reason")))
            if conflict_reason:
                reason_parts.append(conflict_reason)
        if mat_state in {"failed", "incomplete"} and str(mat_stage.get("reason") or ""):
            reason_parts.append(str(mat_stage.get("reason")))
        if cloud_failed and cloud_error_message:
            reason_parts.append(cloud_error_message)
        reason = "；".join(dict.fromkeys(x for x in reason_parts if x))
        if cloud_failed and not str(brec.get("error_message") or ""):
            reason = cloud_error_message
        failure_stage = _failure_stage_label(brec, [
            ("format_parse", parse_state),
            ("target_path_validation", tv_state),
            ("conflict_check", cf_state),
            ("materialization", mat_state if mat_state in {"failed", "incomplete"} else ""),
            ("cloud_inference", "failed" if cloud_failed else ""),
        ])
        if not failure_stage and rec_conflicts:
            failure_stage = STAGE_LABELS["conflict_check"]
        if not failure_stage and final_state in {"parse_failed"}:
            failure_stage = STAGE_LABELS["format_parse"]
        if not failure_stage and final_state in {"validation_failed"}:
            failure_stage = STAGE_LABELS["target_path_validation"]
        if not failure_stage and final_state in {"conflict"}:
            failure_stage = STAGE_LABELS["conflict_check"]
        if not failure_stage and final_state in {
                "materialization_failed", "materialization_incomplete",
                "reviewed_tests_missing"}:
            failure_stage = STAGE_LABELS["materialization"]
        recovery_hint = str(brec.get("recovery_hint") or mat_stage.get("recovery_hint")
                            or cloud.get("recovery_hint") or "")
        if not recovery_hint and failure_stage:
            recovery_hint = _default_hint(failure_stage, str(brec.get("error_kind") or cloud_error_kind))
        parse_meta = brec.get("parse") if isinstance(brec.get("parse"), Mapping) else {}
        repairs = parse_meta.get("repairs") if isinstance(parse_meta.get("repairs"), list) else (
            brec.get("repair_actions") if isinstance(brec.get("repair_actions"), list) else [])
        # v3.3.4：区分“模型显式声明路径”与“仅由平台自动绑定/解析结果得到的路径”；
        # 纯源码/无声明围栏的 single_target_source / single_target_code_fence 不伪造“模型声明”。
        parse_mode = str(parse_meta.get("mode") or "")
        declaration_state = str(parse_meta.get("declaration_state") or "")
        if parse_meta:
            if "declared_paths" in parse_meta:
                parsed_declared = [str(x) for x in (parse_meta.get("declared_paths") or [])]
            elif parse_mode in {"single_target_source", "single_target_code_fence"}:
                parsed_declared = []
            else:
                parsed_declared = [str(x) for x in (parse_meta.get("paths") or [])]
            declared_paths = list(dict.fromkeys(parsed_declared))
        else:
            declared_paths = list(dict.fromkeys([
                *[str(x) for x in (brec.get("declared_paths") or [])],
                *[str(f.get("path")) for f in (brec.get("files") or [])
                  if isinstance(f, Mapping) and f.get("path")],
            ]))
        request_record = {
            "request_id": rid,
            "request_index": int(plan.get("request_index") or brec.get("request_index") or cloud.get("request_index") or 0) or None,
            "target": target,
            "expected_path": str(plan.get("allowed_output_path") or brec.get("allowed_output_path")
                                 or brec.get("platform_allowed_path") or ""),
            "declared_paths": declared_paths,
            "declaration_state": declaration_state,
            "accepted_files": rec_accepted_files if rec_accepted else [],
            "submission": {"status": "submitted" if (cloud or brec or plan) else "not_recorded"},
            "cloud_inference": {
                "status": (
                    "ok" if cloud_state == "ok" else
                    "failed" if cloud_state == "error" else
                    "cancelled" if cloud_state == "cancelled" else
                    "timeout" if cloud_state == "timeout" else
                    "pending" if cloud_state == "pending" else
                    "missing_status" if cloud_state == "missing_status" else
                    "unknown" if cloud_state == "unknown" else "not_recorded"),
                "input_tokens": cloud.get("input_tokens"), "output_tokens": cloud.get("output_tokens"),
                "reused": cloud.get("reused"), "error_kind": cloud_error_kind,
                "reason": cloud_error_message,
            },
            "response_return": {"status": response_state, "raw_reply_path": raw_path,
                                 "raw_reply_sha256": raw_sha, "output_sha256": output_sha},
            "format_parse": {
                **parse_stage,
                "status": parse_state,
                "mode": str(parse_meta.get("mode") or brec.get("parse_mode") or parse_stage.get("mode") or ""),
                "declaration_state": declaration_state,
                "recovered": bool(parse_meta.get("recovered") or brec.get("parse_recovered") or parse_state == "recovered"),
                "repairs": repairs,
            },
            "target_path_validation": {**tv_stage, "status": tv_state},
            "conflict_check": {**cf_stage, "status": cf_state,
                                "conflicts": [dict(c) for c in rec_conflicts]},
            "materialization": {**mat_stage, "status": mat_state},
            "final_state": final_state,
            "failure_stage": failure_stage,
            "reason": reason,
            "recovery_hint": recovery_hint,
            "error_kind": str(brec.get("error_kind") or cloud_error_kind or ""),
            "profile": "aup",
        }
        records.append(request_record)

    # 批级计数（v3.3.3：区分真实零值/缺失/非法；不得从请求总数减未知接受数推断失败数）
    record_errors = [str(x) for x in (record_errors or []) if str(x)]
    missing_fields: list[str] = []
    invalid_fields: list[str] = []
    inconsistent_fields: list[str] = []
    count_states: dict[str, str] = {}

    def read_count_value(name: str, raw: Any) -> int | None:
        value, state = _coerce_nonneg_int(raw)
        count_states[name] = state
        if state == "missing":
            missing_fields.append(name)
        elif state == "invalid":
            invalid_fields.append(name)
        return value

    request_count: int | None = None
    if has_batch and "request_count" in batch:
        request_count = read_count_value("request_count", batch.get("request_count"))
    elif has_aup and "request_count" in aup:
        request_count = read_count_value("request_count", aup.get("request_count"))
    elif "aup_request_count" in run_json:
        request_count = read_count_value("request_count", run_json.get("aup_request_count"))
    elif order:
        request_count = len(order)
        count_states["request_count"] = "recorded"
    else:
        request_count = read_count_value("request_count", None)

    cloud_cls: dict[str, Any]
    if has_aup:
        results_present = ("request_results" in aup) and aup.get("request_results") is not None
        raw_results = aup.get("request_results")
        cloud_cls = _classify_cloud_records(
            declared_count=request_count,
            declared_state=count_states.get("request_count", "missing"),
            raw_results=raw_results, results_present=results_present, expected_ids=order)
        cloud_ok_count = cloud_cls["ok_count"]
        cloud_failed_count = cloud_cls["failed_count"]
        cloud_cancelled = cloud_cls["cancelled_count"] or 0
        cloud_timeout_count = cloud_cls["timeout_count"] or 0
        cloud_pending_count = cloud_cls["pending_count"] or 0
        cloud_unknown_count = cloud_cls["unknown_count"]
        cloud_missing_status_count = cloud_cls["missing_status_count"]
        cloud_missing_record_count = cloud_cls["missing_record_count"]
        cloud_duplicate_count = cloud_cls["duplicate_count"] or 0
        cloud_excess_record_count = cloud_cls["excess_record_count"] or 0
        cloud_missing_id_count = cloud_cls["missing_id_count"] or 0
        cloud_declared_count = cloud_cls["declared_count"]
        cloud_recorded_count = cloud_cls["recorded_count"]
        cloud_data_quality = str(cloud_cls["data_quality"])
        cloud_complete = bool(cloud_cls["complete"])
        cloud_state = str(cloud_cls["status"])
    elif has_batch:
        # 无 aup_execution.json，仅模板批次记录：逐请求从阶段字段提取，缺失不推算失败
        batch_cloud_records: list[dict[str, Any]] = []
        for rec in records:
            cstat = str((rec.get("cloud_inference") or {}).get("status") or "")
            if cstat == "ok":
                batch_cloud_records.append({"id": rec["request_id"], "status": "ok"})
            elif cstat == "failed":
                batch_cloud_records.append({"id": rec["request_id"], "status": "error"})
            elif cstat in {"cancelled", "timeout", "pending", "missing_status", "unknown"}:
                batch_cloud_records.append({"id": rec["request_id"], "status": cstat})
            # not_recorded 视为缺失记录，不伪造状态
        cloud_cls = _classify_cloud_records(
            declared_count=request_count,
            declared_state=count_states.get("request_count", "missing"),
            raw_results=batch_cloud_records, results_present=bool(records), expected_ids=order)
        cloud_ok_count = cloud_cls["ok_count"] if cloud_cls["ok_count"] is not None else 0
        cloud_failed_count = (cloud_cls["failed_count"]
                              if cloud_cls["failed_count"] is not None else 0)
        cloud_cancelled = cloud_cls["cancelled_count"] or 0
        cloud_timeout_count = cloud_cls["timeout_count"] or 0
        cloud_pending_count = cloud_cls["pending_count"] or 0
        cloud_unknown_count = cloud_cls["unknown_count"]
        cloud_missing_status_count = cloud_cls["missing_status_count"]
        cloud_missing_record_count = cloud_cls["missing_record_count"]
        cloud_duplicate_count = cloud_cls["duplicate_count"] or 0
        cloud_excess_record_count = cloud_cls["excess_record_count"] or 0
        cloud_missing_id_count = cloud_cls["missing_id_count"] or 0
        cloud_declared_count = cloud_cls["declared_count"]
        cloud_recorded_count = cloud_cls["recorded_count"]
        cloud_data_quality = str(cloud_cls["data_quality"])
        cloud_complete = bool(cloud_cls["complete"])
        cloud_state = str(cloud_cls["status"])
    else:
        cloud_cls = {"status": "not_executed", "complete": False,
                     "data_quality": "not_recorded", "declared_count": None,
                     "recorded_count": None, "ok_count": None, "failed_count": None,
                     "cancelled_count": None, "timeout_count": None,
                     "pending_count": None, "unknown_count": None,
                     "missing_status_count": None, "missing_record_count": None,
                     "duplicate_count": None, "excess_record_count": None,
                     "missing_id_count": None, "missing_request_ids": [],
                     "duplicate_request_ids": [], "invalid_fields": [],
                     "inconsistent_fields": [], "by_id": {}}
        cloud_ok_count = 0
        cloud_failed_count = 0
        cloud_cancelled = 0
        cloud_timeout_count = 0
        cloud_pending_count = 0
        cloud_unknown_count = None
        cloud_missing_status_count = None
        cloud_missing_record_count = None
        cloud_duplicate_count = 0
        cloud_excess_record_count = 0
        cloud_missing_id_count = 0
        cloud_declared_count = None
        cloud_recorded_count = None
        cloud_data_quality = "not_recorded"
        cloud_complete = False
        cloud_state = "not_executed"

    cloud_inconsistent_fields = list(cloud_cls.get("inconsistent_fields") or [])
    if has_aup or has_batch:
        if cloud_cls.get("invalid_fields"):
            for item in cloud_cls["invalid_fields"]:
                if item not in invalid_fields:
                    invalid_fields.append(item)
            if "cloud_inference_records" not in invalid_fields:
                invalid_fields.append("cloud_inference_records")
        elif cloud_data_quality in {"inconsistent", "incomplete", "not_recorded"}:
            if "cloud_inference_records" not in inconsistent_fields:
                inconsistent_fields.append("cloud_inference_records")

    # 材料化完整性字段（v3.3.4）：新批次显式给出时以实际可用文件为准，不盲信清单数量
    mat_root = batch.get("materialization") if isinstance(batch.get("materialization"), Mapping) else mat_root
    mat_root_status = _status_ok_value(mat_root.get("status"))
    mat_root_files = [str(x) for x in (mat_root.get("files") or []) if str(x)]
    mat_root_explicit = bool(
        isinstance(batch.get("materialization"), Mapping)
        and ("available_generated_files" in mat_root or "integrity_state" in mat_root))
    explicit_integrity_state = str(
        batch.get("integrity_state") or mat_root.get("integrity_state") or "")
    integrity_state = explicit_integrity_state or (
        "complete" if mat_root_status == "ok" else ("failed" if mat_root_status == "failed" else ""))
    missing_generated_list = [str(x) for x in (
        mat_root.get("missing_generated_files")
        if "missing_generated_files" in mat_root else batch.get("missing_generated_files") or [])]
    missing_reviewed_list = [str(x) for x in (
        mat_root.get("missing_reviewed_files")
        if "missing_reviewed_files" in mat_root else batch.get("missing_reviewed_files") or [])]
    reviewed_modified_list = [str(x) for x in (
        mat_root.get("reviewed_modified_files")
        if "reviewed_modified_files" in mat_root else batch.get("reviewed_modified_files") or [])]
    generated_files_complete = (
        bool(batch.get("generated_files_complete"))
        if "generated_files_complete" in batch else
        (mat_root.get("generated_tests_complete") if "generated_tests_complete" in mat_root else None))
    reviewed_tests_complete = (
        bool(batch.get("reviewed_tests_complete"))
        if "reviewed_tests_complete" in batch else
        (mat_root.get("reviewed_tests_complete") if "reviewed_tests_complete" in mat_root else None))
    reviewed_tests_missing = bool(
        batch.get("reviewed_tests_missing") if "reviewed_tests_missing" in batch
        else (mat_root.get("reviewed_tests_missing")
              or bool(missing_reviewed_list)))
    materialization_recovery_hint = str(
        batch.get("materialization_recovery_hint") or mat_root.get("recovery_hint") or "")
    written_file_count = (
        int(batch.get("written_file_count")) if isinstance(batch.get("written_file_count"), int)
        and not isinstance(batch.get("written_file_count"), bool)
        else (int(mat_root.get("written_file_count"))
              if isinstance(mat_root.get("written_file_count"), int)
              and not isinstance(mat_root.get("written_file_count"), bool) else None))
    explicit_available_generated = None
    if "available_generated_files" in mat_root and isinstance(
            mat_root.get("available_generated_files"), list):
        explicit_available_generated = [str(x) for x in mat_root.get("available_generated_files") or []]
    elif isinstance(batch.get("available_generated_files"), list):
        explicit_available_generated = [str(x) for x in batch.get("available_generated_files") or []]
    explicit_planned = (
        [str(x) for x in mat_root.get("planned_files") or []]
        if isinstance(mat_root.get("planned_files"), list) else None)
    mat_attempted_or_terminal = bool(
        mat_root.get("attempted") is True or mat_root_status in {"ok", "failed"}
        or integrity_state in {"complete", "incomplete", "failed"}
        or reviewed_tests_missing is True
        or bool(missing_generated_list) or bool(missing_reviewed_list))
    materialization_incomplete_signals = bool(
        (mat_attempted_or_terminal and (
            generated_files_complete is False or reviewed_tests_complete is False))
        or bool(missing_generated_list) or bool(missing_reviewed_list)
        or reviewed_tests_missing is True)
    materialization_explicit_incomplete = bool(
        integrity_state == "incomplete" or materialization_incomplete_signals)
    materialization_failed = bool(integrity_state == "failed" or mat_root_status == "failed")

    mat_files: list[str] = []
    mat_ok_reqs = sum(1 for r in records if r["materialization"]["status"] == "ok")
    mat_failed_reqs = sum(1 for r in records
                          if r["materialization"]["status"] in {"failed", "incomplete"})
    if explicit_available_generated is not None:
        mat_files = list(dict.fromkeys(explicit_available_generated))
    else:
        for rec in records:
            if rec["materialization"]["status"] in {"ok", "incomplete"}:
                for path in (rec["materialization"].get("files") or rec["accepted_files"] or []):
                    if str(path) not in mat_files:
                        mat_files.append(str(path))
        for path in mat_root_files:
            if path not in mat_files:
                mat_files.append(path)
        # 旧数据：实际落盘清单文件是独立证据，不因缺少批次接受明细而清零
        for path in generated_files:
            if path not in mat_files:
                mat_files.append(path)
    if materialization_failed:
        mat_files = []

    if has_batch:
        if "accepted_request_count" in batch:
            raw_accepted = batch.get("accepted_request_count")
        elif "aup_accepted_request_count" in run_json:
            raw_accepted = run_json.get("aup_accepted_request_count")
        else:
            raw_accepted = None
        accepted_request_count = read_count_value("accepted_request_count", raw_accepted)
        if "failed_request_count" in batch:
            raw_failed = batch.get("failed_request_count")
        elif "aup_failed_request_count" in run_json:
            raw_failed = run_json.get("aup_failed_request_count")
        else:
            raw_failed = None
        failed_request_count = read_count_value("failed_request_count", raw_failed)
    else:
        raw_accepted = None
        if "aup_accepted_request_count" in run_json:
            raw_accepted = run_json.get("aup_accepted_request_count")
        elif has_aup and "template_accepted_request_count" in aup:
            raw_accepted = aup.get("template_accepted_request_count")
        accepted_request_count = read_count_value("accepted_request_count", raw_accepted)
        raw_failed = run_json.get("aup_failed_request_count") if "aup_failed_request_count" in run_json else None
        failed_request_count = read_count_value("failed_request_count", raw_failed)

    listed_conflicts = len(batch.get("conflicts")) if isinstance(batch.get("conflicts"), list) else None
    if has_batch:
        if "conflict_count" in batch:
            raw_conflict = batch.get("conflict_count")
        elif listed_conflicts is not None:
            raw_conflict = listed_conflicts
        elif "aup_conflict_count" in run_json:
            raw_conflict = run_json.get("aup_conflict_count")
        else:
            raw_conflict = None
    else:
        raw_conflict = run_json.get("aup_conflict_count") if "aup_conflict_count" in run_json else None
    conflict_count = read_count_value("conflict_count", raw_conflict)
    if listed_conflicts and conflict_count is not None and listed_conflicts > conflict_count:
        if "conflict_count" not in inconsistent_fields:
            inconsistent_fields.append("conflict_count")
        conflict_count = listed_conflicts

    materialized_file_count = len(mat_files)
    if mat_root_status == "failed":
        materialized_file_count = 0
        mat_files = []

    # 字段一致性校验（只对已记录的值做矛盾检测，缺失不默认 0）
    if accepted_request_count is not None and failed_request_count is not None and request_count is not None:
        if (accepted_request_count + failed_request_count > request_count
                or accepted_request_count > request_count or failed_request_count > request_count):
            inconsistent_fields.extend(["accepted_request_count", "failed_request_count"])
        elif accepted_request_count + failed_request_count != request_count:
            inconsistent_fields.extend(["accepted_request_count", "failed_request_count"])
    if accepted_request_count == 0 and materialized_file_count > 0:
        inconsistent_fields.append("materialized_file_count")
    if accepted_request_count is not None and accepted_request_count > 0 and mat_root_status == "failed":
        inconsistent_fields.append("materialization")
    if (accepted_request_count not in (None, 0) and mat_root_status == "not_executed"
            and mat_root.get("attempted") is True):
        inconsistent_fields.append("materialization")
    if record_errors:
        missing_fields.append("record_files")

    # 云端记录与模板接受口径矛盾检测（完整证据下不得乐观显示成功）
    contradiction_fields: list[str] = []
    if has_aup and (has_batch or records):
        cloud_by_id = cloud_cls.get("by_id") if isinstance(cloud_cls.get("by_id"), Mapping) else {}
        for rec in records:
            rid = str(rec.get("request_id") or "")
            cs = cloud_by_id.get(rid)
            brec_one = batch_by_id.get(rid, {})
            template_accepted = bool(
                brec_one.get("ok") is True and (
                    brec_one.get("accepted_files")
                    or brec_one.get("status") in {"ok", "partial_conflict"}))
            if template_accepted and cs in {
                    "failed", "cancelled", "timeout", "pending", "unknown", "missing_status"}:
                if "cloud_vs_template_acceptance" not in contradiction_fields:
                    contradiction_fields.append("cloud_vs_template_acceptance")
        if (has_batch and accepted_request_count is not None and cloud_ok_count is not None
                and accepted_request_count > cloud_ok_count):
            if "accepted_exceeds_cloud_ok" not in contradiction_fields:
                contradiction_fields.append("accepted_exceeds_cloud_ok")
        if (has_batch and cloud_failed_count and accepted_request_count is not None
                and request_count and accepted_request_count == request_count
                and failed_request_count == 0):
            if "cloud_vs_template_acceptance" not in contradiction_fields:
                contradiction_fields.append("cloud_vs_template_acceptance")
        for item in contradiction_fields:
            if item not in inconsistent_fields:
                inconsistent_fields.append(item)
    missing_fields = list(dict.fromkeys(missing_fields))
    invalid_fields = list(dict.fromkeys(invalid_fields))
    inconsistent_fields = list(dict.fromkeys(inconsistent_fields))
    counts_complete = not (missing_fields or invalid_fields or inconsistent_fields)

    run_status = str(run_json.get("status") or "")
    aup_state = str(aup.get("state") or "")
    any_cloud_cancelled = any(
        r["cloud_inference"]["status"] == "cancelled" for r in records)
    any_cloud_ok = any(r["cloud_inference"]["status"] == "ok" for r in records)
    if aup_state == "CANCELLED" or run_status == "cancelled" or (
            any_cloud_cancelled and not any_cloud_ok and not contradiction_fields):
        gen_state = "cancelled"
    elif any(tok in (aup_state + " " + str(aup.get("error") or "") + " " +
                     " ".join(str(r.get("error_kind") or "") for r in aup_reqs)).lower()
             for tok in ("timeout", "timed_out", "deadline")):
        gen_state = "timeout"
    elif not has_aup and not has_batch and not request_count:
        gen_state = "not_executed"
    elif has_aup and (cloud_ok_count or 0) == 0 and (cloud_failed_count or 0) > 0 and any(
            tok in " ".join(str(r.get("error_kind") or "") + " " + str(r.get("error") or "")
                            for r in aup_reqs).lower()
            for tok in ("infra", "pool", "server", "connect", "network", "quota", "start", "aup_start")):
        gen_state = "infrastructure_failure"
    elif contradiction_fields:
        gen_state = "inconsistent"
    elif materialization_explicit_incomplete:
        gen_state = "incomplete"
    elif not counts_complete:
        gen_state = "incomplete"
    elif request_count and accepted_request_count == request_count and failed_request_count == 0 \
            and conflict_count == 0 and materialized_file_count > 0:
        gen_state = "all_success"
    elif accepted_request_count and accepted_request_count > 0 and (
            (failed_request_count or 0) > 0 or (conflict_count or 0) > 0
            or (request_count or 0) > accepted_request_count):
        gen_state = "partial_success"
    elif accepted_request_count and accepted_request_count > 0 and materialized_file_count > 0:
        gen_state = "all_success"
    elif accepted_request_count == 0 and materialized_file_count == 0:
        gen_state = "all_failed" if (has_aup or has_batch) else "not_executed"
    elif accepted_request_count and accepted_request_count > 0 and materialized_file_count == 0:
        gen_state = "not_materialized"
    else:
        gen_state = "incomplete"
    if gen_state == "partial_success" and accepted_request_count and accepted_request_count > 0 \
            and materialized_file_count == 0:
        gen_state = "not_materialized"

    files_preserved_claim = bool(
        gen_state in {"all_success", "partial_success"}
        and accepted_request_count and accepted_request_count > 0
        and materialized_file_count > 0 and not record_errors
        and not materialization_explicit_incomplete and not materialization_failed
        and not contradiction_fields)
    if files_preserved_claim:
        files_preserved_text = (
            f"已接受并落盘 {materialized_file_count} 个测试文件（仅来自已接受请求；失败/冲突请求未覆盖）")
    elif materialization_explicit_incomplete:
        preview = "、".join(mat_files[:3])
        if (missing_generated_list or generated_files_complete is False):
            files_preserved_text = (
                f"材料化不完整：可用生成文件 {materialized_file_count} 个（{preview or '无'}），"
                f"缺失生成文件 {len(missing_generated_list)} 个"
                + (f"（{'、'.join(missing_generated_list[:3])}）" if missing_generated_list else "")
                + "；不宣称文件完整保留，未自动重建或覆盖已有文件")
            if missing_reviewed_list or reviewed_tests_complete is False:
                files_preserved_text += (
                    f"；另缺失审阅文件 {len(missing_reviewed_list)} 个，未自动重建人工审阅稿")
        elif (missing_reviewed_list or reviewed_tests_complete is False
              or reviewed_tests_missing):
            files_preserved_text = (
                f"生成副本完整（{materialized_file_count} 个），但审阅副本缺失 "
                f"{len(missing_reviewed_list)} 个"
                + (f"（{'、'.join(missing_reviewed_list[:3])}）" if missing_reviewed_list else "")
                + "；不宣称完整保留，不自动重建人工审阅稿")
        else:
            files_preserved_text = "材料化完整性未确认：检测到不完整状态，不宣称文件完整保留"
    elif materialized_file_count > 0:
        preview = "、".join(mat_files[:3])
        files_preserved_text = (
            f"检测到 {materialized_file_count} 个已生成测试文件记录（{preview}），"
            "但批次接受/落盘明细不完整或不一致，无法确认成功文件保留（不宣称已保留）")
    elif (request_count and request_count > 0 and accepted_request_count == 0
          and failed_request_count == request_count and not record_errors
          and not missing_fields and not invalid_fields):
        files_preserved_text = "未生成/未落盘任何可接受测试文件（无成功文件可保留）"
    elif (accepted_request_count is None or missing_fields or invalid_fields
          or inconsistent_fields or record_errors):
        files_preserved_text = "缺少批次接受/落盘明细或记录不完整，无法确认是否有可保留测试文件（未记录/未知）"
    elif request_count and request_count > 0:
        files_preserved_text = "未生成/未落盘任何可接受测试文件（无成功文件可保留）"
    else:
        files_preserved_text = "未执行/未评估"

    if counts_complete and accepted_request_count is not None and failed_request_count is not None:
        partial_failure: bool | None = bool(
            failed_request_count > 0 or (conflict_count or 0) > 0
            or bool(batch.get("partial_failure"))
            or materialization_explicit_incomplete
            or (request_count is not None and request_count > 0
                and accepted_request_count < request_count))
    else:
        partial_failure = None

    failed_phase = ""
    for rec in records:
        if rec["final_state"] not in {"accepted", "not_evaluated", "not_recorded"} and rec["failure_stage"]:
            failed_phase = rec["failure_stage"]
            break
    if not failed_phase and gen_state in {"all_failed", "partial_success"}:
        failed_phase = str(run_json.get("failure_stage") or "")

    # 本地测试执行/覆盖率/变异：只从显式且完整一致的证据读取
    test_stage = _evaluate_test_stage(scorecard, run_status, execution_summary)

    coverage_stage = _metric_stage(scorecard, "line_coverage", "line_coverage")
    mutation_stage = _metric_stage(scorecard, "mutation", "mutation")

    # 云端关机确认与结算
    shutdown = aup.get("shutdown") if isinstance(aup.get("shutdown"), Mapping) else {}
    attention = aup.get("attention") if isinstance(aup.get("attention"), Mapping) else {}
    if not has_aup:
        shutdown_stage = {"status": "not_executed", "label": "未执行（无云端任务记录）"}
    elif attention.get("required") or shutdown.get("stop_alert") or aup_state == "STOP_FAILED":
        shutdown_stage = {"status": "failed", "stop_confirmed": False, "stop_alert": True,
                          "text": str(shutdown.get("text") or attention.get("message") or "关闭服务器失败/未确认"),
                          "stop_attempts": shutdown.get("stop_attempts"),
                          "recovery_hint": str(attention.get("recovery_hint") or "")}
    elif shutdown.get("stop_confirmed") is True or (shutdown.get("stopped") is True and not shutdown.get("stop_alert")):
        shutdown_stage = {"status": "confirmed", "stop_confirmed": True, "stop_alert": False,
                          "text": str(shutdown.get("text") or "已确认安全关机"),
                          "stop_attempts": shutdown.get("stop_attempts")}
    elif shutdown.get("server_started") is False:
        shutdown_stage = {"status": "not_applicable", "stop_confirmed": None, "text": str(shutdown.get("text") or "未启动云端服务器")}
    else:
        shutdown_stage = {"status": "not_recorded", "stop_confirmed": None,
                          "text": str(shutdown.get("text") or "未获取关机确认")}

    quota = aup.get("quota") if isinstance(aup.get("quota"), Mapping) else {}
    verified = str(quota.get("verified_settlement") or "").strip()
    if not has_aup:
        cost_stage = {"status": "not_recorded", "verified_settlement": "", "observed_debit": None}
    elif verified and "未核实" not in verified:
        cost_stage = {"status": "verified", "verified_settlement": verified,
                      "observed_debit": quota.get("observed_debit"),
                      "before": quota.get("before"), "after": quota.get("after")}
    else:
        cost_stage = {"status": "unverified", "verified_settlement": verified or "未核实（需平台账单/人工确认）",
                      "observed_debit": quota.get("observed_debit"),
                      "before": quota.get("before"), "after": quota.get("after")}

    # 聚合阶段表
    parse_values = [r["format_parse"]["status"] for r in records]
    tv_values = [r["target_path_validation"]["status"] for r in records]
    cf_values = [r["conflict_check"]["status"] for r in records]
    mat_values = [r["materialization"]["status"] for r in records]
    parse_counts = {
        "ok": sum(1 for v in parse_values if v == "ok"),
        "recovered": sum(1 for v in parse_values if v == "recovered"),
        "failed": sum(1 for v in parse_values if v == "failed"),
        "not_evaluated": sum(1 for v in parse_values if v in {"not_evaluated", "not_recorded"}),
        "not_executed": sum(1 for v in parse_values if v == "not_executed"),
    }
    parse_state = _classify_stage_counts(parse_values, has_cloud_ok=(cloud_ok_count or 0) > 0)
    if parse_state == "not_recorded" and (cloud_ok_count or 0) > 0 and not has_batch:
        parse_state = "not_evaluated"
    if parse_counts["recovered"] and parse_state == "succeeded":
        parse_state = "succeeded"  # 恢复成功，另由 recovered_count 标识
    tv_state = _classify_stage_counts(tv_values)
    cf_state = _classify_stage_counts(cf_values)
    if conflict_count and conflict_count > 0:
        cf_state = "failed"
    if materialization_failed:
        mat_state = "failed"
    elif materialization_explicit_incomplete:
        mat_state = "incomplete"
    elif mat_root_status == "ok":
        mat_state = "succeeded"
        if mat_root_explicit and explicit_available_generated is not None:
            materialized_file_count = len(mat_files)
        elif mat_root_files:
            materialized_file_count = len(mat_root_files)
    elif mat_root_status == "failed":
        mat_state = "failed"
    else:
        mat_state = _classify_stage_counts(mat_values)
        if mat_state == "succeeded" and materialized_file_count == 0:
            mat_state = "not_materialized"
    if materialized_file_count > 0 and (
            accepted_request_count is None
            or "materialized_file_count" in inconsistent_fields
            or bool(record_errors)) and mat_state not in {"failed", "incomplete"}:
        # 存在文件证据但归属/接受明细未核实：单独保留证据，不宣称成功落盘
        mat_state = "not_recorded"

    if not (has_aup or has_batch):
        cloud_state = "not_executed"
    # 有 aup/批次证据时 cloud_state 直接来自 _classify_cloud_records 判定

    response_values = [r["response_return"]["status"] for r in records]
    if not records:
        response_state = "not_executed" if not has_aup else "not_recorded"
    elif any(v == "returned" for v in response_values):
        response_state = "succeeded" if all(v in {"returned", "not_recorded"} for v in response_values) else "partial"
    elif any(v == "empty" for v in response_values):
        response_state = "failed"
    elif any(v == "not_returned" for v in response_values):
        response_state = "failed" if all(v in {"not_returned", "not_recorded"} for v in response_values) else "partial"
    else:
        response_state = "not_recorded"

    stages = {
        "submission": {
            "key": "submission", "label": STAGE_LABELS["submission"],
            "status": "succeeded" if (has_aup or has_batch or request_count) else "not_executed",
            "request_count": request_count if request_count is not None else None,
        },
        "cloud_inference": {
            "key": "cloud_inference", "label": STAGE_LABELS["cloud_inference"],
            "status": cloud_state,
            "ok_count": cloud_ok_count if (has_aup or has_batch) else None,
            "failed_count": cloud_failed_count if (has_aup or has_batch) else None,
            "cancelled_count": cloud_cancelled if (has_aup or has_batch) else None,
            "timeout_count": cloud_timeout_count if (has_aup or has_batch) else None,
            "pending_count": cloud_pending_count if (has_aup or has_batch) else None,
            "unknown_count": cloud_unknown_count if (has_aup or has_batch) else None,
            "missing_status_count": cloud_missing_status_count if (has_aup or has_batch) else None,
            "missing_record_count": cloud_missing_record_count if (has_aup or has_batch) else None,
            "duplicate_count": cloud_duplicate_count if (has_aup or has_batch) else None,
            "excess_record_count": cloud_excess_record_count if (has_aup or has_batch) else None,
            "missing_id_count": cloud_missing_id_count if (has_aup or has_batch) else None,
            "declared_count": cloud_declared_count if (has_aup or has_batch) else None,
            "recorded_count": cloud_recorded_count if (has_aup or has_batch) else None,
            "missing_request_ids": list(cloud_cls.get("missing_request_ids") or []),
            "duplicate_request_ids": list(cloud_cls.get("duplicate_request_ids") or []),
            "complete": cloud_complete if (has_aup or has_batch) else None,
            "data_quality": cloud_data_quality,
            "inconsistent_fields": list(cloud_inconsistent_fields),
            "scope_note": "仅表示云端推理返回记录；缺失/未知状态不推断为成功或失败，不代表已解析/落盘",
        },
        "response_return": {
            "key": "response_return", "label": STAGE_LABELS["response_return"],
            "status": response_state,
            "returned_count": sum(1 for v in response_values if v == "returned"),
            "empty_count": sum(1 for v in response_values if v == "empty"),
            "not_returned_count": sum(1 for v in response_values if v == "not_returned"),
        },
        "format_parse": {
            "key": "format_parse", "label": STAGE_LABELS["format_parse"],
            "status": parse_state, **parse_counts,
            "scope_note": "语法/协议解析成功仅表示结构可解析，不代表校验通过或测试可执行",
        },
        "target_path_validation": {
            "key": "target_path_validation", "label": STAGE_LABELS["target_path_validation"],
            "status": tv_state,
            "passed_count": sum(1 for v in tv_values if v == "ok"),
            "failed_count": sum(1 for v in tv_values if v == "failed"),
            "not_executed_count": sum(1 for v in tv_values if v in {"not_executed", "not_evaluated", "not_recorded"}),
        },
        "conflict_check": {
            "key": "conflict_check", "label": STAGE_LABELS["conflict_check"],
            "status": cf_state, "conflict_count": conflict_count,
            "passed_count": sum(1 for v in cf_values if v == "ok"),
            "failed_count": sum(1 for v in cf_values if v == "failed"),
        },
        "materialization": {
            "key": "materialization", "label": STAGE_LABELS["materialization"],
            "status": mat_state, "file_count": materialized_file_count, "files": list(mat_files),
            "succeeded_requests": mat_ok_reqs, "failed_requests": mat_failed_reqs,
            "error": str(mat_root.get("error") or ""),
            "available_generated_files": list(mat_files),
            "available_generated_file_count": len(mat_files),
            "planned_files": list(explicit_planned or []),
            "written_file_count": written_file_count,
            "missing_generated_files": list(missing_generated_list),
            "missing_reviewed_files": list(missing_reviewed_list),
            "reviewed_tests_missing": reviewed_tests_missing,
            "reviewed_modified_files": list(reviewed_modified_list),
            "generated_tests_complete": generated_files_complete,
            "reviewed_tests_complete": reviewed_tests_complete,
            "integrity_state": (integrity_state or "not_recorded"),
            "recovery_hint": materialization_recovery_hint,
        },
        "test_execution": {
            "key": "test_execution", "label": STAGE_LABELS["test_execution"], **test_stage,
        },
        "coverage": {"key": "coverage", "label": STAGE_LABELS["coverage"], **coverage_stage},
        "mutation": {"key": "mutation", "label": STAGE_LABELS["mutation"], **mutation_stage},
        "cloud_shutdown": {"key": "cloud_shutdown", "label": STAGE_LABELS["cloud_shutdown"], **shutdown_stage},
        "cost_settlement": {"key": "cost_settlement", "label": STAGE_LABELS["cost_settlement"], **cost_stage},
    }

    if shutdown_stage["status"] == "failed":
        outcome_state = "needs_attention"
    elif gen_state in {"cancelled", "timeout"}:
        outcome_state = gen_state
    elif gen_state == "incomplete":
        outcome_state = "incomplete"
    elif gen_state == "all_failed":
        outcome_state = "all_failed"
    elif gen_state == "partial_success":
        outcome_state = "partial_success"  # 生成部分成功；本地测试失败在 test_execution 独立显示
    elif gen_state == "all_success":
        if test_stage.get("status") == "failed":
            outcome_state = "test_failed"
        elif test_stage.get("status") == "not_executed":
            outcome_state = "generation_succeeded_tests_not_executed"
        elif test_stage.get("status") in {"not_evaluated", "not_recorded"}:
            if test_stage.get("command_executed") or test_stage.get("data_quality") in {
                    "incomplete", "invalid", "inconsistent"}:
                outcome_state = "generation_succeeded_tests_unverified"
            else:
                outcome_state = "generation_succeeded_tests_not_executed"
        else:
            outcome_state = "all_success"
    else:
        outcome_state = gen_state

    validated_raw = (
        batch.get("validated_request_count") if "validated_request_count" in batch else
        (run_json.get("aup_validated_request_count") if "aup_validated_request_count" in run_json
         else aup.get("validated_request_count")))
    validated_request_count, _validated_state = _coerce_nonneg_int(validated_raw)
    integrity_state_display = (
        integrity_state or ("complete" if mat_root_status == "ok" else
                            ("failed" if mat_root_status == "failed" else "not_recorded")))
    data_complete = bool(
        counts_complete and not record_errors and not materialization_explicit_incomplete
        and not materialization_failed and not contradiction_fields)
    if has_aup and not cloud_complete and cloud_data_quality not in {"complete", None}:
        data_complete = False
    generation = {
        "state": gen_state,
        "state_label": STATE_LABELS.get(gen_state, gen_state),
        "request_count": request_count,
        "cloud_inference_ok_count": cloud_ok_count if (has_aup or has_batch) else None,
        "cloud_inference_failed_count": cloud_failed_count if (has_aup or has_batch) else None,
        "cloud_state": cloud_state,
        "cloud_ok_count": cloud_ok_count if (has_aup or has_batch) else None,
        "cloud_failed_count": cloud_failed_count if (has_aup or has_batch) else None,
        "cloud_cancelled_count": cloud_cancelled if (has_aup or has_batch) else None,
        "cloud_timeout_count": cloud_timeout_count if (has_aup or has_batch) else None,
        "cloud_pending_count": cloud_pending_count if (has_aup or has_batch) else None,
        "cloud_unknown_count": cloud_unknown_count if (has_aup or has_batch) else None,
        "cloud_missing_status_count": cloud_missing_status_count if (has_aup or has_batch) else None,
        "cloud_missing_record_count": cloud_missing_record_count if (has_aup or has_batch) else None,
        "cloud_duplicate_count": cloud_duplicate_count if (has_aup or has_batch) else None,
        "cloud_excess_record_count": cloud_excess_record_count if (has_aup or has_batch) else None,
        "cloud_missing_id_count": cloud_missing_id_count if (has_aup or has_batch) else None,
        "cloud_declared_count": cloud_declared_count if (has_aup or has_batch) else None,
        "cloud_recorded_count": cloud_recorded_count if (has_aup or has_batch) else None,
        "cloud_data_quality": cloud_data_quality,
        "cloud_complete": cloud_complete if (has_aup or has_batch) else False,
        "cloud_inconsistent_fields": list(cloud_inconsistent_fields),
        "contradiction_fields": list(contradiction_fields),
        "validated_request_count": validated_request_count,
        "accepted_request_count": accepted_request_count,
        "failed_request_count": failed_request_count,
        "conflict_count": conflict_count,
        "materialized_file_count": materialized_file_count,
        "materialized_files": list(mat_files),
        "materialization_integrity_state": integrity_state_display,
        "generated_files_complete": generated_files_complete,
        "reviewed_tests_complete": reviewed_tests_complete,
        "reviewed_tests_missing": reviewed_tests_missing,
        "missing_generated_files": list(missing_generated_list),
        "missing_reviewed_files": list(missing_reviewed_list),
        "reviewed_modified_files": list(reviewed_modified_list),
        "available_generated_file_count": len(mat_files),
        "written_file_count": written_file_count,
        "materialization_recovery_hint": materialization_recovery_hint,
        "parse_ok_count": parse_counts["ok"],
        "parse_recovered_count": parse_counts["recovered"],
        "parse_failed_count": parse_counts["failed"],
        "partial_failure": partial_failure,
        "files_preserved_claim": files_preserved_claim,
        "files_preserved_text": files_preserved_text,
        "failed_phase": failed_phase,
        "run_status": run_status,
        "aup_state": aup_state,
        "data_completeness": "complete" if data_complete else "incomplete",
        "missing_fields": list(missing_fields),
        "invalid_fields": list(invalid_fields),
        "inconsistent_fields": list(inconsistent_fields),
        "accepted_request_count_state": count_states.get("accepted_request_count", "unknown"),
        "failed_request_count_state": count_states.get("failed_request_count", "unknown"),
        "conflict_count_state": count_states.get("conflict_count", "unknown"),
        "request_count_state": count_states.get("request_count", "unknown"),
        "record_errors": list(record_errors),
    }
    outcome = {
        "state": outcome_state,
        "label": STATE_LABELS.get(outcome_state, outcome_state),
        "shutdown_state": shutdown_stage["status"],
        "settlement_state": cost_stage["status"],
        "test_execution_state": test_stage.get("status"),
    }
    request_count_display = request_count if request_count is not None else None
    return {
        "schema_version": SCHEMA_VERSION,
        "generation": generation,
        "outcome": outcome,
        "counts": {
            "request_count": request_count_display,
            "cloud_inference_ok_count": generation["cloud_inference_ok_count"],
            "cloud_inference_failed_count": generation["cloud_inference_failed_count"],
            "accepted_request_count": accepted_request_count,
            "accepted_request_count_state": count_states.get("accepted_request_count", "unknown"),
            "failed_request_count": failed_request_count,
            "failed_request_count_state": count_states.get("failed_request_count", "unknown"),
            "conflict_count": conflict_count,
            "conflict_count_state": count_states.get("conflict_count", "unknown"),
            "materialized_file_count": materialized_file_count,
            "parse_ok_count": parse_counts["ok"],
            "parse_recovered_count": parse_counts["recovered"],
            "parse_failed_count": parse_counts["failed"],
        },
        "files_preserved": {
            "claim_allowed": files_preserved_claim,
            "text": files_preserved_text,
            "files": list(mat_files),
            "evidence_files": list(mat_files),
            "unverified_evidence": bool(mat_files and not files_preserved_claim),
            "state": ("preserved" if files_preserved_claim
                      else ("unverified_evidence" if mat_files else "none")),
        },
        "stages": stages,
        "stage_order": list(STAGE_ORDER),
        "requests": records,
        "request_count": request_count_display,
        "record_errors": list(record_errors),
        "notes": [
            "云端推理成功 ≠ 测试文件接受 ≠ 文件落盘 ≠ 本地测试通过。",
            "缺失/未进入的阶段显示未执行/未评估/未记录，不推断为成功或数字 0。",
            "缺失批次明细时保留已有文件证据，但不宣称成功保留；不完整 test_counts 不认定测试成功。",
        ],
    }


def stage_table_rows(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    """供前端/报告统一渲染的阶段行（按固定顺序）。"""
    stages = status.get("stages") if isinstance(status, Mapping) else {}
    rows = []
    for key in STAGE_ORDER:
        item = stages.get(key) if isinstance(stages, Mapping) else {}
        if not isinstance(item, Mapping):
            continue
        rows.append({
            "key": key, "label": item.get("label") or STAGE_LABELS.get(key, key),
            "status": item.get("status") or "not_executed",
            "detail": _stage_detail_text(item),
        })
    return rows


def _stage_detail_text(item: Mapping[str, Any]) -> str:
    key = str(item.get("key") or "")
    status = str(item.get("status") or "")
    if key == "cloud_inference":
        if item.get("ok_count") is None:
            missing_records = item.get("missing_record_count")
            if missing_records:
                return f"未记录云端请求逐条结果：缺失记录 {missing_records} 条（不推断成功或失败）"
            return "未记录云端推理统计"
        parts = [f"云端推理成功 {item.get('ok_count')} 条 / 明确失败 {item.get('failed_count')} 条"]
        for field, label in (
                ("cancelled_count", "取消"), ("timeout_count", "超时"),
                ("pending_count", "处理中"), ("missing_status_count", "缺 status"),
                ("unknown_count", "未知状态"), ("missing_record_count", "缺失记录"),
                ("duplicate_count", "重复 ID"), ("excess_record_count", "超出声明记录"),
                ("missing_id_count", "缺请求 ID")):
            value = item.get(field)
            if isinstance(value, int) and value > 0:
                parts.append(f"{label} {value} 条")
        quality = str(item.get("data_quality") or "")
        if quality:
            parts.append(f"数据质量：{quality}")
        return "；".join(parts) + "（仅云端推理记录）"
    if key == "response_return":
        return f"返回 {item.get('returned_count', 0)} 条 / 空回复 {item.get('empty_count', 0)} 条 / 未返回 {item.get('not_returned_count', 0)} 条"
    if key == "format_parse":
        return (f"解析成功 {item.get('ok', 0)} 条 / 严格恢复 {item.get('recovered', 0)} 条 / "
                f"失败 {item.get('failed', 0)} 条 / 未评估 {item.get('not_evaluated', 0)} 条")
    if key == "target_path_validation":
        return f"通过 {item.get('passed_count', 0)} 条 / 失败 {item.get('failed_count', 0)} 条"
    if key == "conflict_check":
        count = item.get("conflict_count")
        if count is None:
            return "冲突检查结果未记录"
        return f"冲突 {count} 个 / 通过 {item.get('passed_count', 0)} 条"
    if key == "materialization":
        base = f"可用生成文件 {item.get('file_count', 0)} 个"
        missing_gen = item.get("missing_generated_files") or []
        missing_rev = item.get("missing_reviewed_files") or []
        if item.get("integrity_state") and item.get("integrity_state") != "not_recorded":
            base += f" · 完整性 {item.get('integrity_state')}"
        if missing_gen or item.get("generated_tests_complete") is False:
            base += f" · 缺失生成文件 {len(missing_gen)} 个"
        if missing_rev or item.get("reviewed_tests_complete") is False:
            base += f" · 缺失审阅文件 {len(missing_rev)} 个"
            if item.get("reviewed_tests_missing"):
                base += "（审阅副本缺失）"
        if item.get("reviewed_modified_files"):
            base += f" · 人工审阅修改 {len(item.get('reviewed_modified_files') or [])} 个（已保留）"
        if item.get("recovery_hint"):
            base += f" · 恢复提示：{str(item.get('recovery_hint'))[:160]}"
        if item.get("error"):
            base += f" · 错误：{item.get('error')}"
        return base
    if key == "test_execution":
        counts = item.get("counts") if isinstance(item.get("counts"), Mapping) else {}
        if counts:
            return (f"总数 {counts.get('total', '未获取')} · 通过 {counts.get('passed', '未获取')} · "
                    f"失败 {counts.get('failed', '未获取')} · 错误 {counts.get('errors', '未获取')}")
        return str(item.get("reason") or "未执行/未评估")
    if key in {"coverage", "mutation"}:
        detail = item.get("detail")
        if isinstance(detail, str) and detail:
            return detail[:200]
        if isinstance(detail, Mapping) and detail.get("reason"):
            return str(detail.get("reason"))[:200]
        return f"指标状态：{item.get('metric_state') or '未记录'}"
    if key == "cloud_shutdown":
        return str(item.get("text") or ("已确认安全关机" if status == "confirmed" else "未获取"))
    if key == "cost_settlement":
        return f"{item.get('verified_settlement') or '未核实'} · 观测扣减 {item.get('observed_debit', '未获取')}"
    if key == "submission":
        return f"提交请求 {item.get('request_count', '未获取')} 条"
    return status


def compact_summary(status: Mapping[str, Any]) -> dict[str, Any]:
    generation = status.get("generation") if isinstance(status, Mapping) else {}
    outcome = status.get("outcome") if isinstance(status, Mapping) else {}
    files = status.get("files_preserved") if isinstance(status, Mapping) else {}
    return {
        "schema_version": status.get("schema_version") if isinstance(status, Mapping) else "",
        "generation_state": generation.get("state"),
        "generation_state_label": generation.get("state_label"),
        "outcome_state": outcome.get("state"),
        "outcome_label": outcome.get("label"),
        "request_count": generation.get("request_count"),
        "cloud_inference_ok_count": generation.get("cloud_inference_ok_count"),
        "accepted_request_count": generation.get("accepted_request_count"),
        "failed_request_count": generation.get("failed_request_count"),
        "conflict_count": generation.get("conflict_count"),
        "materialized_file_count": generation.get("materialized_file_count"),
        "materialization_integrity_state": generation.get("materialization_integrity_state"),
        "missing_generated_files": generation.get("missing_generated_files"),
        "missing_reviewed_files": generation.get("missing_reviewed_files"),
        "cloud_data_quality": generation.get("cloud_data_quality"),
        "cloud_complete": generation.get("cloud_complete"),
        "files_preserved_claim": bool(files.get("claim_allowed")),
        "files_preserved_text": files.get("text"),
        "failed_phase": generation.get("failed_phase"),
        "partial_failure": generation.get("partial_failure"),
        "shutdown_state": (status.get("stages") or {}).get("cloud_shutdown", {}).get("status")
        if isinstance(status, Mapping) else "",
    }
