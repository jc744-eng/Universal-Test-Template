"""v3.3.7 P3-01: explicit, shared AUP model-load timing normalization.

Single source of truth for reading model load seconds from raw AUP attempt
records (worker_result, manifest, direct attempt fields and legacy fields)
and for building the distinct timing measures shown by API/UI/exports.

Rules:
* Only a finite non-negative int/float (bool is invalid) is a valid duration.
* ``None``/absent fields are missing; strings/negative/NaN/inf are invalid.
* Missing or invalid values are never replaced with 0 or with task/inference/
  elapsed durations.
* Source priority is explicit. If higher-priority sources are invalid the first
  valid lower-priority source is used; all raw source values are preserved.
* Multiple attempts are normalized independently; the same load event exposed
  by worker_result and manifest is never summed twice.
"""
from __future__ import annotations

import copy
import math
from datetime import datetime, timezone
from typing import Any, Mapping

TIMING_SCHEMA = "utt-aup-timing-1"
UNIT = "seconds"

# Ordered from highest to lowest priority. Paths are relative to an attempt.
LOAD_SOURCE_PRIORITY = (
    ("worker_result.load_seconds", ("worker_result", "load_seconds")),
    ("manifest.load_seconds", ("manifest", "load_seconds")),
    ("attempt.load_seconds", ("load_seconds",)),
    ("attempt.model_load_seconds", ("model_load_seconds",)),
    ("legacy.preflight_result.load_seconds", ("preflight_result", "load_seconds")),
    ("legacy.preflight_result.model_load_seconds", ("preflight_result", "model_load_seconds")),
)

MEASURE_LABELS = {
    "server_start_seconds": "云服务器启动耗时",
    "environment_setup_seconds": "云端环境准备耗时",
    "model_download_seconds": "模型权重下载耗时",
    "model_load_seconds": "模型加载耗时",
    "single_inference_seconds": "单条推理耗时",
    "inference_seconds_total": "批量推理总耗时",
    "file_transfer_seconds": "文件回传耗时",
    "shutdown_seconds": "自动关机耗时",
    "task_elapsed_seconds": "整个任务总耗时",
}


def is_valid_seconds(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number >= 0


def _safe_raw(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    return repr(value)


def _classify(value: Any) -> tuple[str, str]:
    if value is None:
        return "missing", "值为 null"
    if isinstance(value, bool):
        return "invalid", "布尔值不是有效秒数"
    if not isinstance(value, (int, float)):
        return "invalid", "不是数值类型"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "invalid", "无法转换为数值"
    if not math.isfinite(number):
        return "invalid", "非有限数值"
    if number < 0:
        return "invalid", "负数不是有效耗时"
    return "measured", ""


def _path_value(attempt: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[bool, Any]:
    current: Any = attempt
    for key in keys:
        if not isinstance(current, Mapping) or key not in current:
            return False, None
        current = current[key]
    return True, current


def normalize_attempt_timing(attempt: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of one attempt with normalized load timing metadata."""
    if not isinstance(attempt, Mapping):
        return {}
    if attempt.get("timing_schema") == TIMING_SCHEMA and isinstance(
            attempt.get("load_seconds_raw_sources"), list) and "load_seconds_state" in attempt:
        result = copy.deepcopy(dict(attempt))
        result.setdefault("model_load_seconds", result.get("load_seconds"))
        return result
    result = copy.deepcopy(dict(attempt))
    raw_sources: list[dict[str, Any]] = []
    valid_rows: list[tuple[str, Any]] = []
    any_invalid = False
    for source, keys in LOAD_SOURCE_PRIORITY:
        present, raw = _path_value(attempt, keys)
        if not present:
            continue
        state, reason = _classify(raw)
        if state == "invalid":
            any_invalid = True
        row = {"source": source, "present": True, "value": _safe_raw(raw),
               "state": state, "reason": reason}
        raw_sources.append(row)
        if state == "measured":
            valid_rows.append((source, raw))
    if valid_rows:
        chosen_source, chosen_value = valid_rows[0]
        state = "measured"
        conflict_values = sorted({float(value) for _source, value in valid_rows})
        conflict = len(conflict_values) > 1
        conflicting_values = [value for value in conflict_values]
    else:
        chosen_source, chosen_value = None, None
        state = "invalid" if any_invalid else "missing"
        conflict = False
        conflicting_values = []
    result["load_seconds"] = chosen_value
    result["model_load_seconds"] = chosen_value
    result["load_seconds_state"] = state
    result["load_seconds_source"] = chosen_source
    result["load_seconds_conflict"] = conflict
    result["load_seconds_conflicting_values"] = conflicting_values
    result["load_seconds_raw_sources"] = raw_sources
    result["timing_schema"] = TIMING_SCHEMA
    # Preserve/default non-conflicting auxiliary fields without inventing values.
    pre = attempt.get("preflight_result") if isinstance(attempt.get("preflight_result"), Mapping) else {}
    if result.get("cache_mode") is None:
        cache_mode = attempt.get("cache_mode", pre.get("cache_mode"))
        if cache_mode is not None:
            result["cache_mode"] = cache_mode
    if result.get("gpu_device") is None:
        manifest = attempt.get("manifest") if isinstance(attempt.get("manifest"), Mapping) else {}
        gpu = attempt.get("gpu_device", pre.get("gpu_device", manifest.get("gpu")))
        if gpu is not None:
            result["gpu_device"] = gpu
    # Auxiliary per-attempt timings (kept separate from model load).
    manifest = attempt.get("manifest") if isinstance(attempt.get("manifest"), Mapping) else {}
    worker_result = attempt.get("worker_result") if isinstance(attempt.get("worker_result"), Mapping) else {}
    for field, aliases in (
        ("inference_seconds_total", (("manifest", "inference_seconds_total"),
                                     ("inference_seconds_total",),
                                     ("worker_result", "inference_seconds_total"))),
        ("environment_setup_seconds", (("environment_setup_seconds",),
                                       ("timing", "environment_setup_seconds"))),
        ("model_download_seconds", (("model_download_seconds",),
                                    ("timing", "model_download_seconds"))),
        ("file_transfer_seconds", (("file_transfer_seconds",),
                                   ("timing", "file_transfer_seconds"))),
        ("manifest_elapsed_seconds", (("manifest", "elapsed_seconds"),
                                      ("manifest_elapsed_seconds",))),
    ):
        value = None
        source = None
        for keys in aliases:
            present, raw = _path_value(attempt, keys)
            if present and is_valid_seconds(raw):
                value, source = raw, ".".join(keys)
                break
        result[field] = value
        result[field + "_source"] = source
    return result


def _parse_time(value: Any) -> float | None:
    if is_valid_seconds(value):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _first_time(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[float | None, str | None, Any]:
    for key in keys:
        if key in mapping:
            parsed = _parse_time(mapping.get(key))
            if parsed is not None:
                return parsed, key, mapping.get(key)
    return None, None, None


def _difference_measure(mapping: Mapping[str, Any], start_keys: tuple[str, ...],
                        end_keys: tuple[str, ...], *, direct_keys: tuple[str, ...] = ()) -> dict[str, Any]:
    for key in direct_keys:
        if key in mapping:
            raw = mapping.get(key)
            if raw is None:
                # Null direct fields (common in normalized/legacy summaries)
                # must not mask valid explicit timestamps.
                continue
            state, reason = _classify(raw)
            if state == "measured":
                return {"value": raw, "state": "measured", "source": key, "unit": UNIT}
            return {"value": None, "state": state, "source": key, "unit": UNIT,
                    "reason": reason, "raw_value": _safe_raw(raw)}
    start, start_key, _raw_start = _first_time(mapping, start_keys)
    end, end_key, _raw_end = _first_time(mapping, end_keys)
    if start is None or end is None:
        missing = [name for name, value in (("start", start), ("end", end)) if value is None]
        return {"value": None, "state": "missing", "source": None, "unit": UNIT,
                "reason": "缺少起止时间戳：" + ",".join(missing)}
    diff = end - start
    if diff < 0 or not math.isfinite(diff):
        return {"value": None, "state": "invalid", "source": f"{start_key}→{end_key}",
                "unit": UNIT, "reason": "结束时间早于开始时间"}
    # Preserve precision; derived timestamp differences are rounded to 6 decimals
    # only to eliminate float representation noise.
    value = round(diff, 6)
    return {"value": int(value) if value == int(value) and isinstance(diff, int) else value,
            "state": "measured", "source": f"{start_key}→{end_key}", "unit": UNIT}


def _attempt_measure(attempts: list[dict[str, Any]], field: str, missing_reason: str = "") -> dict[str, Any]:
    by_attempt = []
    any_measured = False
    any_invalid = False
    for attempt in attempts:
        raw = attempt.get(field)
        state, reason = _classify(raw) if raw is not None else ("missing", missing_reason)
        if state == "measured":
            any_measured = True
        elif state == "invalid":
            any_invalid = True
        by_attempt.append({
            "attempt_id": attempt.get("attempt_id"),
            "value": raw if state == "measured" else None,
            "state": state,
            "source": f"attempt.{field}" if state == "measured" else None,
            "reason": reason,
            "raw_value": _safe_raw(raw) if raw is not None else None,
        })
    if len(attempts) == 1:
        item = by_attempt[0]
        return {"value": item["value"], "state": item["state"], "source": item["source"],
                "unit": UNIT, "reason": item["reason"], "attempt_count": len(attempts),
                "by_attempt": by_attempt}
    state = ("measured" if any_measured else ("invalid" if any_invalid else "missing")) if attempts else "missing"
    return {"value": None, "state": state, "source": None, "unit": UNIT,
            "reason": "多个 attempt 分别记录，不合并为单一数值" if len(attempts) > 1 else "无 attempt 记录",
            "attempt_count": len(attempts), "by_attempt": by_attempt}


def normalize_aup_summary_timing(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize attempts and build nine distinct timing measures for a summary."""
    if not isinstance(summary, Mapping):
        return {}
    result = dict(summary)
    raw_attempts = summary.get("attempts")
    attempts: list[dict[str, Any]] = []
    if isinstance(raw_attempts, list):
        attempts = [normalize_attempt_timing(item) for item in raw_attempts if isinstance(item, Mapping)]
        result["attempts"] = attempts
    server = summary.get("server") if isinstance(summary.get("server"), Mapping) else {}
    request_results = summary.get("request_results") if isinstance(summary.get("request_results"), list) else []
    stats = summary.get("stats") if isinstance(summary.get("stats"), Mapping) else {}

    # 1-4. Model load: single attempt gets direct value; multiple attempts list each.
    if len(attempts) == 1:
        attempt = attempts[0]
        model_load = {
            "value": attempt.get("load_seconds"), "state": attempt.get("load_seconds_state"),
            "source": attempt.get("load_seconds_source"), "unit": UNIT,
            "conflict": attempt.get("load_seconds_conflict", False),
            "conflicting_values": attempt.get("load_seconds_conflicting_values") or [],
            "attempt_count": 1,
            "by_attempt": [{
                "attempt_id": attempt.get("attempt_id"), "value": attempt.get("load_seconds"),
                "state": attempt.get("load_seconds_state"),
                "source": attempt.get("load_seconds_source"),
                "conflict": attempt.get("load_seconds_conflict", False),
                "conflicting_values": attempt.get("load_seconds_conflicting_values") or [],
            }],
        }
    else:
        by_attempt = [{
            "attempt_id": attempt.get("attempt_id"), "value": attempt.get("load_seconds"),
            "state": attempt.get("load_seconds_state"),
            "source": attempt.get("load_seconds_source"),
            "conflict": attempt.get("load_seconds_conflict", False),
            "conflicting_values": attempt.get("load_seconds_conflicting_values") or [],
        } for attempt in attempts]
        states = [item["state"] for item in by_attempt]
        state = ("measured" if "measured" in states else
                 "invalid" if "invalid" in states else "missing")
        model_load = {
            "value": None, "state": state, "source": None, "unit": UNIT,
            "reason": "多个 attempt 分别记录，不合并为单一数值" if attempts else "无 attempt 记录",
            "attempt_count": len(attempts), "by_attempt": by_attempt,
        }

    env_setup = _attempt_measure(attempts, "environment_setup_seconds")
    download = _attempt_measure(attempts, "model_download_seconds")
    transfer = _attempt_measure(attempts, "file_transfer_seconds")

    # Batch inference total: prefer explicit totals over summing per-attempt values.
    by_attempt_inference = []
    for attempt in attempts:
        raw = attempt.get("inference_seconds_total")
        state, reason = _classify(raw) if raw is not None else ("missing", "")
        by_attempt_inference.append({
            "attempt_id": attempt.get("attempt_id"), "value": raw if state == "measured" else None,
            "state": state, "source": attempt.get("inference_seconds_total_source") if state == "measured" else None,
            "reason": reason,
        })
    stats_inference = stats.get("inference_seconds") if "inference_seconds" in stats else None
    if is_valid_seconds(stats_inference):
        inference_total = {"value": stats_inference, "state": "measured",
                           "source": "stats.inference_seconds", "unit": UNIT,
                           "attempt_count": len(attempts), "by_attempt": by_attempt_inference}
    elif len(by_attempt_inference) == 1 and by_attempt_inference[0]["state"] == "measured":
        item = by_attempt_inference[0]
        inference_total = {"value": item["value"], "state": "measured", "source": item["source"],
                           "unit": UNIT, "attempt_count": 1, "by_attempt": by_attempt_inference}
    else:
        states = [item["state"] for item in by_attempt_inference]
        inference_total = {
            "value": None,
            "state": "measured" if "measured" in states else ("invalid" if "invalid" in states else "missing"),
            "source": None, "unit": UNIT, "attempt_count": len(attempts),
            "reason": "多个 attempt 分别记录，不合并为单一数值" if len(attempts) > 1 else "",
            "by_attempt": by_attempt_inference,
        }

    # Per-request inference seconds.
    request_entries = []
    for index, row in enumerate(request_results):
        if not isinstance(row, Mapping):
            continue
        raw = row.get("seconds", row.get("inference_seconds"))
        state, reason = _classify(raw) if ("seconds" in row or "inference_seconds" in row) else ("missing", "未记录")
        request_entries.append({
            "request_id": row.get("id") or row.get("request_id") or f"#{index + 1}",
            "value": raw if state == "measured" else None,
            "state": state, "source": f"request_results[{index}].seconds" if state == "measured" else None,
            "reason": reason, "raw_value": _safe_raw(raw) if raw is not None else None,
        })
    if len(request_entries) == 1 and request_entries[0]["state"] == "measured":
        single_inference = {"value": request_entries[0]["value"], "state": "measured",
                            "source": request_entries[0]["source"], "unit": UNIT,
                            "requests": request_entries}
    else:
        states = [item["state"] for item in request_entries]
        single_inference = {
            "value": None,
            "state": ("measured" if "measured" in states else
                      "invalid" if "invalid" in states else "missing"),
            "source": None, "unit": UNIT,
            "reason": "多条请求分别记录，不合并为单一数值" if len(request_entries) > 1 else "无逐条推理耗时记录",
            "requests": request_entries,
        }

    # Server startup and shutdown durations come from explicit timestamps only.
    server_start = _difference_measure(
        server,
        ("start_requested_at", "start_requested_at_epoch", "start_requested_iso"),
        ("ready_at", "ready_iso", "started_at"),
        direct_keys=("start_seconds", "startup_seconds"),
    )
    shutdown = _difference_measure(
        server,
        ("stop_started_at", "stop_requested_at", "stop_requested_at_epoch"),
        ("stop_confirmed_at", "stopped_at_epoch", "stopped_at"),
        direct_keys=("shutdown_seconds", "stop_seconds"),
    )
    task_elapsed = _difference_measure(
        summary,
        ("created_at", "started_at", "start_requested_at"),
        ("completed_at", "finished_at", "stop_confirmed_at"),
        direct_keys=("task_elapsed_seconds", "total_elapsed_seconds"),
    )

    result["timing"] = {
        "schema": TIMING_SCHEMA, "unit": UNIT,
        "server_start_seconds": server_start,
        "environment_setup_seconds": env_setup,
        "model_download_seconds": download,
        "model_load_seconds": model_load,
        "single_inference_seconds": single_inference,
        "inference_seconds_total": inference_total,
        "file_transfer_seconds": transfer,
        "shutdown_seconds": shutdown,
        "task_elapsed_seconds": task_elapsed,
    }
    result["timing_schema"] = TIMING_SCHEMA
    return result


def primary_model_load(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Return the primary load measurement for exports/tests."""
    normalized = summary if isinstance(summary.get("timing"), Mapping) and summary.get("timing_schema") == TIMING_SCHEMA else normalize_aup_summary_timing(summary)
    block = (normalized.get("timing") or {}).get("model_load_seconds") if isinstance(normalized, Mapping) else {}
    return block if isinstance(block, dict) else {"value": None, "state": "missing", "source": None}


def seconds_text(value: Any) -> str:
    """Human-readable seconds preserving source precision; missing/invalid -> 未获取."""
    if not is_valid_seconds(value):
        return "未获取"
    return f"{value} s"
