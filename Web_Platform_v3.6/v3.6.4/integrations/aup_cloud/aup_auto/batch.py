"""Request validation, result verification and merging.

The on-disk request/answer conventions intentionally match the existing
``batch.py`` in this workspace:

* ``requests.jsonl``: one JSON object per line with exactly
  ``id``, ``messages`` and ``max_new_tokens``.
* request/result digests are SHA-256 of
  ``json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))``.
* OK answer records carry ``id``, ``request_sha256``, ``model``, ``revision``,
  ``status="ok"``, ``text``, ``text_sha256`` and generation metadata.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config import AupConfig, MAX_OUTPUT_TOKENS, MAX_SEQUENCE_TOKENS, config_fingerprint_material
from .errors import InputValidationError, ResultIntegrityError

MANIFEST_SCHEMA = "aup-result-manifest-1"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_ALLOWED_ROLES = {"user", "assistant", "system"}
_ALLOWED_MANIFEST_STATUS = {"completed", "deadline", "cancelled", "load_error", "oom", "error"}


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def request_digest(row: Mapping[str, Any]) -> str:
    return canonical_digest(row)


def validate_requests(rows: Any, config: AupConfig | None = None) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or not rows:
        raise InputValidationError("请求文件为空或不是 JSON 行列表")
    cap = config.generation.max_new_tokens_cap if config else 4096
    total = config.generation.max_total_tokens if config else 8192
    if (type(cap) is not int or type(total) is not int or not 1 <= cap <= MAX_OUTPUT_TOKENS
            or not cap < total <= MAX_SEQUENCE_TOKENS):
        raise InputValidationError("请求输出上限或总长度配置无效")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise InputValidationError("请求必须是 JSON 对象", details={"line": index + 1})
        if set(row) != {"id", "messages", "max_new_tokens"}:
            raise InputValidationError(
                "请求只允许包含 id/messages/max_new_tokens 三个字段",
                details={"line": index + 1},
            )
        key = row["id"]
        if not isinstance(key, str) or not _ID_RE.fullmatch(key):
            raise InputValidationError(
                "请求 id 非法（需匹配 [A-Za-z0-9_-]{1,80}）", details={"line": index + 1}
            )
        if key in seen:
            raise InputValidationError(f"请求 id 重复: {key}", details={"line": index + 1, "id": key})
        budget = row["max_new_tokens"]
        if type(budget) is not int or not (1 <= budget <= MAX_OUTPUT_TOKENS):
            raise InputValidationError(
                f"max_new_tokens 必须是 1..{MAX_OUTPUT_TOKENS} 的整数", details={"line": index + 1, "id": key}
            )
        if budget > cap:
            raise InputValidationError(
                f"max_new_tokens 超过当前配置上限 {cap}",
                details={"line": index + 1, "id": key, "max_new_tokens": budget, "cap": cap},
            )
        messages = row["messages"]
        if not isinstance(messages, list) or not messages:
            raise InputValidationError("messages 必须是非空数组", details={"line": index + 1, "id": key})
        if not isinstance(messages[-1], dict) or messages[-1].get("role") != "user":
            raise InputValidationError(
                "messages 必须以 user 消息结尾", details={"line": index + 1, "id": key}
            )
        for m_index, msg in enumerate(messages):
            if not isinstance(msg, dict) or set(msg) != {"role", "content"}:
                raise InputValidationError(
                    "每条消息只允许包含 role/content",
                    details={"line": index + 1, "id": key, "message_index": m_index},
                )
            if msg["role"] not in _ALLOWED_ROLES or not isinstance(msg["content"], str):
                raise InputValidationError(
                    "消息 role/content 非法",
                    details={"line": index + 1, "id": key, "message_index": m_index},
                )
        seen.add(key)
        # Store a detached, plain copy so callers cannot mutate validated data.
        out.append(
            {
                "id": key,
                "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
                "max_new_tokens": budget,
            }
        )
    return out


def read_requests(path: str | Path, config: AupConfig | None = None) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise InputValidationError(f"请求文件不存在: {p}")
    max_bytes = config.safety.max_input_bytes if config else 20 * 1024 * 1024
    size = p.stat().st_size
    if size > max_bytes:
        raise InputValidationError(
            f"请求文件超过大小限制 {max_bytes} 字节", details={"bytes": size, "limit": max_bytes}
        )
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InputValidationError(f"请求文件不是有效 UTF-8: {exc}") from exc
    rows: list[Any] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise InputValidationError(
                f"请求文件第 {line_no} 行不是合法 JSON", details={"line": line_no}
            ) from exc
    validated = validate_requests(rows, config)
    return {
        "rows": validated,
        "raw_bytes": raw,
        "sha256": sha256_bytes(raw),
        "bytes": len(raw),
        "path": str(p),
    }


def rows_to_jsonl_bytes(rows: Iterable[Mapping[str, Any]]) -> bytes:
    lines = [json.dumps(dict(r), ensure_ascii=False) for r in rows]
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def workload_fingerprint(rows: list[Mapping[str, Any]], config: AupConfig) -> str:
    material = {
        "schema": "aup-workload-v1",
        "model_config": config_fingerprint_material(config),
        "request_digests": [request_digest(r) for r in rows],
    }
    return canonical_digest(material)


def _require_number(value: Any) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def validate_answer_record(
    record: Any,
    request_row: Mapping[str, Any],
    config: AupConfig,
    *,
    require_own_fields: bool = False,
) -> dict[str, Any]:
    """Validate one answer/error record against its request and model config."""
    if not isinstance(record, dict):
        raise ResultIntegrityError("结果记录不是 JSON 对象")

    rid = record.get("id")
    if rid != request_row["id"]:
        raise ResultIntegrityError("结果记录 id 与请求不匹配", details={"id": rid})
    if record.get("request_sha256") != request_digest(request_row):
        raise ResultIntegrityError("结果记录的 request_sha256 不匹配", details={"id": rid})
    if record.get("model") != config.model.name:
        raise ResultIntegrityError("结果记录的模型名称不匹配", details={"id": rid})
    if record.get("revision") != config.model.revision:
        raise ResultIntegrityError("结果记录的模型 revision 不匹配", details={"id": rid})

    if "dtype" in record and record["dtype"] != config.model.dtype:
        raise ResultIntegrityError("结果记录的 dtype 与配置不匹配", details={"id": rid})
    if "do_sample" in record and record["do_sample"] != config.generation.do_sample:
        raise ResultIntegrityError("结果记录的 do_sample 与配置不匹配", details={"id": rid})

    if require_own_fields:
        for key in ("gpu", "torch_version", "transformers", "dtype", "do_sample"):
            if key not in record:
                raise ResultIntegrityError(f"结果记录缺少字段 {key}", details={"id": rid})
        if not isinstance(record["gpu"], str) or not record["gpu"]:
            raise ResultIntegrityError("结果记录 gpu 字段非法", details={"id": rid})
        if not isinstance(record["torch_version"], str) or not record["torch_version"]:
            raise ResultIntegrityError("结果记录 torch_version 字段非法", details={"id": rid})
        if not isinstance(record["transformers"], str) or not record["transformers"]:
            raise ResultIntegrityError("结果记录 transformers 字段非法", details={"id": rid})

    status = record.get("status")
    if status == "ok":
        text = record.get("text")
        if not isinstance(text, str):
            raise ResultIntegrityError("ok 记录缺少字符串 text", details={"id": rid})
        if record.get("text_sha256") != canonical_digest(text):
            raise ResultIntegrityError("结果 text_sha256 校验失败", details={"id": rid})
        finish = record.get("finish")
        if finish is not None and finish not in {"eos", "length"}:
            raise ResultIntegrityError("结果 finish 字段非法", details={"id": rid})
        if require_own_fields:
            if finish not in {"eos", "length"}:
                raise ResultIntegrityError("结果记录缺少合法 finish 字段", details={"id": rid})
            if type(record.get("truncated")) is not bool:
                raise ResultIntegrityError("结果记录缺少布尔 truncated 字段", details={"id": rid})
            if record["truncated"] != (finish == "length"):
                raise ResultIntegrityError("结果记录 truncated 与 finish 不一致", details={"id": rid})
            for key in ("input_tokens", "output_tokens"):
                if type(record.get(key)) is not int or record[key] < 0:
                    raise ResultIntegrityError(f"结果记录 {key} 非法", details={"id": rid})
            for key in ("seconds", "tokens_per_second"):
                if not _require_number(record.get(key)) or record[key] < 0:
                    raise ResultIntegrityError(f"结果记录 {key} 非法", details={"id": rid})
        return dict(record)
    if status == "error":
        if not isinstance(record.get("error"), str) or not record["error"]:
            raise ResultIntegrityError("error 记录缺少 error 说明", details={"id": rid})
        if require_own_fields:
            if not isinstance(record.get("error_code"), str) or not record["error_code"]:
                raise ResultIntegrityError("error 记录缺少 error_code", details={"id": rid})
        return dict(record)
    raise ResultIntegrityError("结果记录 status 非法", details={"id": rid, "status": status})


def unique_result_fields(pairs):
    """Reject ambiguity before normalization, even for nested objects and salvage."""
    record = {}
    for key, value in pairs:
        if key in record:
            # This must not be a JSONDecodeError: a complete ambiguous row is
            # never a recoverable partial write. Do not log the untrusted key.
            raise ResultIntegrityError("云端结果包含重复 JSON 字段")
        record[key] = value
    return record


def parse_jsonl_bytes(
    data: bytes,
    *,
    tolerate_truncated_tail: bool = False,
) -> tuple[list[Any], list[str]]:
    warnings: list[str] = []
    try:
        text = data.decode("utf-8")
        lines = text.splitlines()
    except UnicodeDecodeError as exc:
        if not tolerate_truncated_tail or data.endswith(b"\n"):
            raise ResultIntegrityError(f"结果文件不是有效 UTF-8: {exc}") from exc
        # A worker killed mid-write may leave an incomplete UTF-8 sequence in the
        # final unterminated line.  Decode only the complete lines before it.
        idx = data.rfind(b"\n")
        head = data[: idx + 1] if idx >= 0 else b""
        try:
            text = head.decode("utf-8")
        except UnicodeDecodeError as head_exc:
            raise ResultIntegrityError(f"结果文件不是有效 UTF-8: {head_exc}") from head_exc
        warnings.append("丢弃损坏的末尾行（不完整的 UTF-8 字符）")
        lines = text.splitlines()
    # A file ending with a truncated line due to a killed worker: we only
    # tolerate a malformed *final* line when explicitly salvaging.
    non_empty_indices = [i for i, line in enumerate(lines) if line.strip()]
    last_non_empty = non_empty_indices[-1] if non_empty_indices else -1
    records: list[Any] = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line, object_pairs_hook=unique_result_fields))
        except json.JSONDecodeError as exc:
            if tolerate_truncated_tail and i == last_non_empty and not data.endswith(b"\n"):
                warnings.append(f"丢弃损坏的末尾行（第 {i + 1} 行）")
                continue
            raise ResultIntegrityError(
                f"结果 JSONL 第 {i + 1} 行不是合法 JSON", details={"line": i + 1}
            ) from exc
    return records, warnings


def verify_attempt_result(
    pending_rows: list[Mapping[str, Any]],
    *,
    attempt_id: str,
    requests_sha256: str,
    answers_bytes: bytes | None,
    manifest_bytes: bytes | None,
    answers_filename: str,
    manifest_filename: str,
    config: AupConfig,
) -> dict[str, Any]:
    """Verify downloaded remote result payloads for one attempt.

    Returns a dict with verified records, manifest metadata and warnings.
    Raises :class:`ResultIntegrityError` for any mismatch.
    """
    row_map = {str(r["id"]): r for r in pending_rows}
    if answers_bytes is None and manifest_bytes is None:
        return {
            "attempt_id": attempt_id,
            "status": "missing",
            "records": [],
            "manifest": None,
            "warnings": ["远端未找到结果文件"],
            "answers_sha256": None,
            "manifest_sha256": None,
            "answers_bytes": 0,
            "manifest_bytes": 0,
            "truncated_ids": [],
        }
    if manifest_bytes is not None and answers_bytes is None:
        raise ResultIntegrityError(
            "存在 manifest 但缺少 answers 文件", details={"attempt_id": attempt_id}
        )

    manifest: dict[str, Any] | None = None
    manifest_sha = None
    warnings: list[str] = []
    if manifest_bytes is not None:
        manifest_sha = sha256_bytes(manifest_bytes)
        try:
            parsed = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=unique_result_fields)
        except ResultIntegrityError:
            raise
        except Exception as exc:
            raise ResultIntegrityError(f"manifest 不是合法 JSON: {type(exc).__name__}") from exc
        if not isinstance(parsed, dict):
            raise ResultIntegrityError("manifest 顶层必须是对象")
        manifest = parsed
        if manifest.get("schema") != MANIFEST_SCHEMA:
            raise ResultIntegrityError("manifest schema 不支持", details={"schema": manifest.get("schema")})
        if manifest.get("attempt_id") != attempt_id:
            raise ResultIntegrityError("manifest attempt_id 不匹配")
        if manifest.get("model") != config.model.name or manifest.get("revision") != config.model.revision:
            raise ResultIntegrityError("manifest 模型或 revision 与配置不匹配")
        if manifest.get("requests_sha256") != requests_sha256:
            raise ResultIntegrityError("manifest 记录的请求文件哈希不匹配")
        if manifest.get("answers_file") not in (answers_filename, None):
            raise ResultIntegrityError("manifest answers_file 名称不匹配")
        status = manifest.get("status")
        if status not in _ALLOWED_MANIFEST_STATUS:
            raise ResultIntegrityError("manifest status 非法", details={"status": status})
        assert answers_bytes is not None
        actual_sha = sha256_bytes(answers_bytes)
        if manifest.get("answers_sha256") != actual_sha:
            raise ResultIntegrityError(
                "answers 文件 SHA-256 与 manifest 不一致",
                details={"expected": manifest.get("answers_sha256"), "actual": actual_sha},
            )
        if manifest.get("answers_bytes") is not None and manifest.get("answers_bytes") != len(answers_bytes):
            raise ResultIntegrityError("answers 文件大小与 manifest 不一致")
        raw_records, parse_warnings = parse_jsonl_bytes(answers_bytes, tolerate_truncated_tail=False)
        warnings.extend(parse_warnings)
    else:
        assert answers_bytes is not None
        status = "salvage"
        raw_records, parse_warnings = parse_jsonl_bytes(answers_bytes, tolerate_truncated_tail=True)
        warnings.extend(parse_warnings)
        warnings.append("缺少 manifest，已按逐条校验方式恢复完整记录")

    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_records:
        if not isinstance(raw, dict) or raw.get("id") not in row_map:
            raise ResultIntegrityError(
                "结果文件包含未知任务 ID", details={"id": raw.get("id") if isinstance(raw, dict) else None}
            )
        rid = str(raw["id"])
        if rid in seen:
            raise ResultIntegrityError("结果文件包含重复任务 ID", details={"id": rid})
        seen.add(rid)
        records.append(validate_answer_record(raw, row_map[rid], config, require_own_fields=True))

    ok_records = [r for r in records if r["status"] == "ok"]
    err_records = [r for r in records if r["status"] == "error"]
    truncated_ids = [r["id"] for r in ok_records if r.get("truncated")]

    if manifest is not None:
        if manifest.get("records_count") != len(records):
            raise ResultIntegrityError("manifest records_count 与实际记录数不一致")
        if manifest.get("ok_count") != len(ok_records) or manifest.get("error_count") != len(err_records):
            raise ResultIntegrityError("manifest 成功/失败计数与实际记录不一致")
        if manifest.get("truncated_ids") is not None and list(manifest["truncated_ids"]) != truncated_ids:
            raise ResultIntegrityError("manifest truncated_ids 与实际不一致")
        if status == "completed" and seen != set(row_map.keys()):
            missing = sorted(set(row_map.keys()) - seen)
            raise ResultIntegrityError(
                "manifest 标记 completed 但结果集不完整", details={"missing_ids": missing[:20]}
            )
        if status == "load_error" and records:
            raise ResultIntegrityError("manifest 标记 load_error 却包含结果记录")

    return {
        "attempt_id": attempt_id,
        "status": status,
        "records": records,
        "manifest": manifest,
        "warnings": warnings,
        "answers_sha256": sha256_bytes(answers_bytes) if answers_bytes is not None else None,
        "manifest_sha256": manifest_sha,
        "answers_bytes": len(answers_bytes) if answers_bytes is not None else 0,
        "manifest_bytes": len(manifest_bytes) if manifest_bytes is not None else 0,
        "truncated_ids": truncated_ids,
    }


def merge_results(
    rows: list[Mapping[str, Any]],
    records: Iterable[Mapping[str, Any]],
    config: AupConfig,
    *,
    require_own_fields: bool = True,
) -> dict[str, Any]:
    """Merge validated records for a batch in original request order."""
    row_map = {str(r["id"]): r for r in rows}
    good: dict[str, dict[str, Any]] = {}
    errors: dict[str, dict[str, Any]] = {}
    for raw in records:
        if not isinstance(raw, Mapping) or raw.get("id") not in row_map:
            raise ResultIntegrityError("合并时发现未知任务 ID")
        rid = str(raw["id"])
        rec = validate_answer_record(dict(raw), row_map[rid], config, require_own_fields=require_own_fields)
        if rec["status"] == "ok":
            if rid in good and good[rid] != rec:
                raise ResultIntegrityError("同一任务存在冲突的成功结果", details={"id": rid})
            good[rid] = rec
        else:
            errors[rid] = rec

    # A successful later retry supersedes an earlier error record.
    for rid in list(errors):
        if rid in good:
            del errors[rid]

    answers = [good[str(r["id"])] for r in rows if str(r["id"]) in good]
    error_records = [errors[str(r["id"])] for r in rows if str(r["id"]) in errors]
    pending_rows = [dict(r) for r in rows if str(r["id"]) not in good]
    unresolved_rows = [
        dict(r) for r in rows if str(r["id"]) not in good and str(r["id"]) not in errors
    ]

    input_tokens = sum(int(r.get("input_tokens", 0)) for r in answers)
    output_tokens = sum(int(r.get("output_tokens", 0)) for r in answers)
    inference_seconds = sum(float(r.get("seconds", 0.0)) for r in answers)
    avg_tps = (output_tokens / inference_seconds) if inference_seconds > 0 else 0.0
    vram_values = []
    for r in answers:
        v = r.get("vram_peak_allocated_gib", r.get("vram_allocated_gib"))
        if _require_number(v):
            vram_values.append(float(v))

    return {
        "answers": answers,
        "errors": error_records,
        "pending": pending_rows,
        "unresolved": unresolved_rows,
        "truncated_ids": [r["id"] for r in answers if r.get("truncated") or r.get("finish") == "length"],
        "stats": {
            "total": len(rows),
            "ok": len(answers),
            "error": len(error_records),
            "pending": len(pending_rows),
            "unresolved": len(unresolved_rows),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "inference_seconds": round(inference_seconds, 6),
            "average_tokens_per_second": round(avg_tps, 6),
            "peak_vram_allocated_gib": max(vram_values) if vram_values else None,
        },
    }


def request_summaries(rows: list[Mapping[str, Any]], merged: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Stable per-request summary for reports (no prompt text)."""
    good = {r["id"]: r for r in merged["answers"]}
    errs = {r["id"]: r for r in merged["errors"]}
    out: list[dict[str, Any]] = []
    for row in rows:
        rid = str(row["id"])
        if rid in good:
            r = good[rid]
            out.append(
                {
                    "id": rid,
                    "status": "ok",
                    "finish": r.get("finish"),
                    "truncated": bool(r.get("truncated") or r.get("finish") == "length"),
                    "input_tokens": r.get("input_tokens"),
                    "output_tokens": r.get("output_tokens"),
                    "seconds": r.get("seconds"),
                    "tokens_per_second": r.get("tokens_per_second"),
                    "text_sha256": r.get("text_sha256"),
                }
            )
        elif rid in errs:
            r = errs[rid]
            out.append(
                {
                    "id": rid,
                    "status": "error",
                    "error_code": r.get("error_code", "INFERENCE_ERROR"),
                    "error": r.get("error", "")[:300],
                }
            )
        else:
            out.append({"id": rid, "status": "pending"})
    return out
