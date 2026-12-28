"""v3.5.0 网站后端新服务：多规模项目分析、模型目录/资源预估、多模型多项目批量验证。

所有功能保持离线默认：
- 项目分析/目标选择/任务拆分调用共享 ``utt.project_scale``；
- 模型目录/兼容性/资源预估调用 ``utt.large_model_catalog``（明确标注待真实云端验证）；
- 批量验证只编排任务；真实 AUP 云端任务必须显式 ``aup_authorized=true`` + 总积分预算上限，
  每次执行前重新做只读预检并校验一次性确认令牌，沿用既有单飞锁/自动关机/账本保护。
- 断点续跑 / 防重复执行 / 失败隔离 / 单任务取消 / 全局停止 / 预算上限 / 导出（JSON、CSV、Markdown）。
"""
from __future__ import annotations

from . import cloud_accounts
import copy
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

from . import config as backend_config

SCHEMA_VERSION = "3.5.0"
def batch_root():
    return cloud_accounts.scoped_dir("v35_batches")

DEFAULT_MAX_TASKS = 200
DEFAULT_MAX_REPEATS = 20
DEFAULT_CONTEXT_BUDGET_TOKENS = 6000
DEFAULT_MAX_REQUESTS = 20
DEFAULT_MAX_NEW_TOKENS = 2048
MAX_PLANNED_OUTPUT = 9_999_999

_BATCH_LOCK = threading.RLock()
_BATCH_THREADS: dict[str, threading.Thread] = {}
_BATCH_TOKENS: dict[str, Any] = {}
_BATCH_STOP: dict[str, bool] = {}
# 待取消任务的内存标记：避免 HTTP 线程写入 state.json 后被工作线程的下一轮状态写回覆盖
_BATCH_PENDING_CANCELS: dict[str, set[str]] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_text(value: Any, limit: int = 300) -> str:
    text = str(value or "")
    try:
        from utt import sanitize as san
        text = san.redact_text(text)
    except Exception:  # noqa: BLE001
        pass
    return text[:limit]


def _read_json(path: Path) -> Any:
    """读取 JSON；对 Windows 上并发轮询/原子替换期间的瞬时共享冲突做有限重试（不掩盖真实缺失）。"""
    path = Path(path)
    if not path.exists():
        return None
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if not path.exists():
                return None
            last_error = FileNotFoundError(str(path))
        except (OSError, ValueError) as exc:
            last_error = exc
        time.sleep(0.01 * (attempt + 1))
    if isinstance(last_error, (OSError, ValueError)):
        return None
    return None


def _write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False, default=str) + "\n",
                   encoding="utf-8")
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))


def _is_finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(float(value))
    except OverflowError:
        return False


def _strict_bool(payload: Mapping[str, Any], key: str, default: bool = False) -> bool:
    """严格 JSON 布尔校验：只有真正的 bool 才被接受；缺失使用默认值。"""
    if key not in payload:
        return default
    value = payload.get(key)
    if type(value) is not bool:
        raise ValueError(
            f"{key} 必须为严格 JSON 布尔值（true/false），不接受字符串、数字、null 或容器。")
    return value


def _strict_optional_bool_value(value: Any, name: str, default: bool) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ValueError(f"{name} 必须为严格 JSON 布尔值（true/false），不接受字符串、数字或容器。")
    return value


# ---------------------------------------------------------------------------
# 预算账本（P0-01）：每次 AUP 尝试独立记账，预留先 fsync 落盘，未结算/未确认未启动不得释放
# ---------------------------------------------------------------------------

_BUDGET_LEDGER_FILENAME = "budget_ledger.jsonl"
_BUDGET_CHECKPOINT_FILENAME = "budget_ledger.checkpoint.json"
_BUDGET_RESOLUTIONS_FILENAME = "budget_resolutions.jsonl"
_BUDGET_RESOLUTIONS_CHECKPOINT_FILENAME = "budget_resolutions.checkpoint.json"
_BUDGET_LEDGER_SCHEMA = "utt-budget-ledger/2"
_BUDGET_CHECKPOINT_SCHEMA = "utt-budget-ledger-checkpoint/1"
_BUDGET_RESOLUTIONS_SCHEMA = "utt-budget-resolutions/1"
_BUDGET_RESOLUTIONS_CHECKPOINT_SCHEMA = "utt-budget-resolutions-checkpoint/1"
_BUDGET_EVENTS_TERMINAL = {"settled", "release_not_started"}
_BUDGET_LEDGER_LOCK = threading.RLock()
_BUDGET_LEDGER_EVENT_TYPES = {"reserve", "dispatch", "settled", "release_not_started", "unresolved", "note"}
_BUDGET_DISPATCH_OUTCOMES = {
    "dispatched", "unresolved_failed", "unresolved_cancelled", "unresolved_unsettled",
    "unresolved_settlement_log_failed",
}


class _BudgetBlocked(Exception):
    """内部：AUP 任务在付费执行前被预算/账本/预检规则阻止。"""

    def __init__(self, reason: str, message: str, receipt: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = str(reason or "budget_blocked")
        self.message = str(message or "")
        self.receipt = dict(receipt or {})


def _budget_ledger_path(directory: Path) -> Path:
    return Path(directory) / _BUDGET_LEDGER_FILENAME


def _budget_checkpoint_path(directory: Path) -> Path:
    return Path(directory) / _BUDGET_CHECKPOINT_FILENAME


def _budget_resolutions_path(directory: Path) -> Path:
    return Path(directory) / _BUDGET_RESOLUTIONS_FILENAME


def _budget_resolutions_checkpoint_path(directory: Path) -> Path:
    return Path(directory) / _BUDGET_RESOLUTIONS_CHECKPOINT_FILENAME


def _budget_event_hash(event: Mapping[str, Any]) -> str:
    body = {k: v for k, v in dict(event).items() if k != "entry_hash"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    with open(tmp, "w", encoding="utf-8") as fp:
        fp.write(payload)
        fp.flush()
        try:
            os.fsync(fp.fileno())
        except OSError:
            pass
    os.replace(tmp, path)
    try:
        if hasattr(os, "O_DIRECTORY"):
            dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except OSError:
        pass


def _read_json_checkpoint(path: Path, expected_schema: str) -> tuple[dict[str, Any] | None, bool]:
    path = Path(path)
    if not path.is_file():
        return None, False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, True
    if not isinstance(doc, dict) or str(doc.get("schema") or "") != expected_schema:
        return doc if isinstance(doc, dict) else {}, True
    if type(doc.get("last_seq")) is not int or doc["last_seq"] < 0:
        return doc, True
    if type(doc.get("line_count")) is not int or doc["line_count"] < 0:
        return doc, True
    if type(doc.get("file_size")) is not int or doc["file_size"] < 0:
        return doc, True
    return doc, False


def _replay_budget_ledger(directory: Path) -> dict[str, Any]:
    """回放预算账本（含序号/哈希链/独立检查点）；任何损坏、截断或冲突均 fail-closed。

    - 旧版 v3.5.1 账本（无 seq/entry_hash/checkpoint）可读取但标记 legacy，不自动释放其预留。
    - 新格式事件带单调 seq、prev_hash、entry_hash；独立 checkpoint 记录最后可信事件位置/哈希/行数/字节数，
      可检测尾部完整记录丢失、空账本、账本缺失、中间事件丢失、重复/冲突事件与顺序异常。
    """
    directory = Path(directory)
    path = _budget_ledger_path(directory)
    ledger_exists = path.is_file()
    corrupt_reasons: list[str] = []
    corrupt_lines: list[int] = []
    raw = b""
    if ledger_exists:
        try:
            raw = path.read_bytes()
        except OSError:
            raw = b""
            corrupt_reasons.append("ledger_unreadable")
    events_raw: list[tuple[int, dict[str, Any]]] = []
    nonblank_count = 0
    if raw:
        if not raw.endswith(b"\n"):
            corrupt_reasons.append("missing_trailing_newline")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
            corrupt_reasons.append("ledger_decode_error")
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            nonblank_count += 1
            try:
                evt = json.loads(line)
            except ValueError:
                corrupt_lines.append(lineno)
                corrupt_reasons.append(f"malformed_line:{lineno}")
                continue
            if not isinstance(evt, dict):
                corrupt_lines.append(lineno)
                corrupt_reasons.append(f"non_object_line:{lineno}")
                continue
            events_raw.append((lineno, evt))

    attempts: dict[str, dict[str, Any]] = {}
    seen_event_ids: dict[str, str] = {}
    duplicates_ignored = 0
    idempotent_events = 0
    max_seq = 0
    last_event_hash = ""
    sequenced_seen = False
    legacy_format = False
    event_order = 0
    seq_events: dict[int, dict[str, str]] = {}

    for lineno, evt in events_raw:
        eid = str(evt.get("event_id") or "")
        evt_sig = json.dumps(
            {k: v for k, v in evt.items() if k not in {"entry_hash", "seq", "prev_hash"}},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        if eid:
            if eid in seen_event_ids:
                if seen_event_ids.get(eid) == evt_sig:
                    duplicates_ignored += 1
                    continue
                corrupt_reasons.append(f"duplicate_event_id_conflict:{eid}")
                continue
            seen_event_ids[eid] = evt_sig
        has_seq = ("seq" in evt) or ("entry_hash" in evt)
        if has_seq:
            if not sequenced_seen:
                sequenced_seen = True
                expected = event_order + 1
            else:
                expected = max_seq + 1
            seq_val = evt.get("seq")
            stored_seq: int | None = None
            if type(seq_val) is not int:
                corrupt_reasons.append(f"seq_missing_or_invalid:line{lineno}")
            else:
                stored_seq = int(seq_val)
                if stored_seq != expected:
                    corrupt_reasons.append(f"seq_order_or_gap:line{lineno}:got{stored_seq}:expected{expected}")
                max_seq = max(max_seq, stored_seq)
            if "entry_hash" not in evt or "prev_hash" not in evt:
                corrupt_reasons.append(f"missing_chain_fields:line{lineno}")
            else:
                if str(evt.get("prev_hash") or "") != last_event_hash:
                    corrupt_reasons.append(f"prev_hash_mismatch:line{lineno}")
                if str(evt.get("entry_hash") or "") != _budget_event_hash(evt):
                    corrupt_reasons.append(f"entry_hash_mismatch:line{lineno}")
                last_event_hash = str(evt.get("entry_hash") or "")
                if stored_seq is not None:
                    seq_events[stored_seq] = {"event_id": eid, "entry_hash": last_event_hash}
            event_order += 1
        else:
            if sequenced_seen:
                corrupt_reasons.append(f"legacy_event_after_sequenced:line{lineno}")
            legacy_format = True
            event_order += 1
            max_seq = max(max_seq, event_order)
            last_event_hash = _budget_event_hash(evt)

        kind = str(evt.get("event") or evt.get("type") or "")
        if kind not in _BUDGET_LEDGER_EVENT_TYPES:
            corrupt_reasons.append(f"unknown_event:{kind}:line{lineno}")
            continue
        attempt_id = str(evt.get("attempt_id") or "")
        if not attempt_id:
            corrupt_reasons.append(f"missing_attempt_id:line{lineno}")
            continue
        rec = attempts.get(attempt_id)
        if rec is None:
            rec = {
                "attempt_id": attempt_id,
                "task_id": str(evt.get("task_id") or ""),
                "batch_id": str(evt.get("batch_id") or ""),
                "reserved": 0.0,
                "reserve_count": 0,
                "estimated_cost": None,
                "dispatched": False,
                "dispatched_at": None,
                "terminal": None,
                "terminal_reason": "",
                "settled_actual": None,
                "released_after_dispatch": False,
                "unresolved_reason": "",
                "created_at": str(evt.get("ts") or ""),
                "updated_at": str(evt.get("ts") or ""),
                "event_count": 0,
                "sequenced_events_count": 0,
                "legacy_events_count": 0,
                "chain_verified": False,
            }
            attempts[attempt_id] = rec
        rec["event_count"] = int(rec.get("event_count") or 0) + 1
        if has_seq:
            rec["sequenced_events_count"] = int(rec.get("sequenced_events_count") or 0) + 1
        else:
            rec["legacy_events_count"] = int(rec.get("legacy_events_count") or 0) + 1
        rec["updated_at"] = str(evt.get("ts") or rec.get("updated_at") or "")
        for field in ("task_id", "batch_id"):
            val = str(evt.get(field) or "")
            if val and rec.get(field) and rec[field] != val:
                corrupt_reasons.append(f"attempt_identity_conflict:{attempt_id}:{field}")
            elif val and not rec.get(field):
                rec[field] = val

        if kind == "reserve":
            members = evt.get("session_task_ids")
            if members is not None:
                if (not isinstance(members, list) or not all(isinstance(tid, str) and tid for tid in members)
                        or rec["task_id"] not in members or len(set(members)) != len(members)):
                    corrupt_reasons.append(f"invalid_session_members:line{lineno}")
                else:
                    rec["session_task_ids"] = members
            amount = evt.get("amount")
            if not _is_finite_number(amount) or float(amount) < 0:
                corrupt_reasons.append(f"invalid_reserve_amount:line{lineno}")
                continue
            amt = round(float(amount), 6)
            if rec.get("terminal") is not None or rec.get("dispatched"):
                corrupt_reasons.append(f"reserve_after_dispatch_or_terminal:{attempt_id}")
            if int(rec.get("reserve_count") or 0) > 0:
                if abs(float(rec.get("reserved") or 0.0) - amt) > 1e-6:
                    corrupt_reasons.append(f"reserve_amount_conflict:{attempt_id}")
                else:
                    corrupt_reasons.append(f"duplicate_reserve_event:{attempt_id}")
                rec["reserved"] = max(float(rec.get("reserved") or 0.0), amt)
            else:
                rec["reserved"] = amt
            rec["reserve_count"] = int(rec.get("reserve_count") or 0) + 1
            if evt.get("estimated_cost") is not None:
                rec["estimated_cost"] = evt.get("estimated_cost")
            if not rec.get("created_at"):
                rec["created_at"] = str(evt.get("ts") or "")
        elif kind == "dispatch":
            if int(rec.get("reserve_count") or 0) == 0:
                corrupt_reasons.append(f"dispatch_without_reserve:{attempt_id}")
            if rec.get("terminal") is not None:
                corrupt_reasons.append(f"dispatch_after_terminal:{attempt_id}:{rec.get('terminal')}")
            if rec.get("dispatched"):
                corrupt_reasons.append(f"duplicate_dispatch_event:{attempt_id}")
            rec["dispatched"] = True
            rec["dispatched_at"] = rec.get("dispatched_at") or str(evt.get("ts") or "")
        elif kind == "settled":
            actual = evt.get("actual")
            if not _is_finite_number(actual) or float(actual) < 0:
                corrupt_reasons.append(f"invalid_settled_amount:line{lineno}")
                continue
            if int(rec.get("reserve_count") or 0) == 0:
                corrupt_reasons.append(f"settled_without_reserve:{attempt_id}")
            src = str(evt.get("source") or "worker")
            if not rec.get("dispatched") and src not in {"manual_reconciliation", "state_pending_settlement_recovery"}:
                corrupt_reasons.append(f"settled_without_dispatch:{attempt_id}")
            act = round(float(actual), 6)
            term = rec.get("terminal")
            if term == "settled":
                if abs(float(rec.get("settled_actual") or 0.0) - act) <= 1e-6:
                    idempotent_events += 1
                else:
                    corrupt_reasons.append(
                        f"settlement_conflict:{attempt_id}:{rec.get('settled_actual')}!={act}")
                    rec["settled_actual"] = max(float(rec.get("settled_actual") or 0.0), act)
            elif term == "released_not_started":
                corrupt_reasons.append(f"settlement_after_release:{attempt_id}")
            else:
                rec["terminal"] = "settled"
                rec["settled_actual"] = act
                rec["terminal_reason"] = str(evt.get("evidence") or "settlement_confirmed")
                rec["settled_source"] = src
        elif kind == "release_not_started":
            if int(rec.get("reserve_count") or 0) == 0:
                corrupt_reasons.append(f"release_without_reserve:{attempt_id}")
            is_manual = bool(evt.get("manual_reconciliation")) or str(evt.get("source") or "") == "manual_reconciliation"
            term = rec.get("terminal")
            if term == "settled":
                corrupt_reasons.append(f"release_after_settled:{attempt_id}")
            elif term == "released_not_started":
                idempotent_events += 1
            elif rec.get("dispatched") and not is_manual:
                corrupt_reasons.append(f"release_after_dispatch:{attempt_id}")
            else:
                rec["terminal"] = "released_not_started"
                rec["terminal_reason"] = str(evt.get("reason") or "confirmed_not_started")
                rec["released_source"] = str(evt.get("source") or ("manual_reconciliation" if is_manual else "worker"))
                rec["released_after_dispatch"] = bool(rec.get("dispatched"))
        elif kind == "unresolved":
            if int(rec.get("reserve_count") or 0) == 0 and rec.get("dispatched"):
                corrupt_reasons.append(f"unresolved_without_reserve:{attempt_id}")
            rec["unresolved_reason"] = str(evt.get("reason") or "")
        elif kind == "note":
            pass

    checkpoint_doc, checkpoint_corrupt = _read_json_checkpoint(
        _budget_checkpoint_path(directory), _BUDGET_CHECKPOINT_SCHEMA)
    checkpoint_exists = _budget_checkpoint_path(directory).is_file()
    if checkpoint_corrupt:
        corrupt_reasons.append("checkpoint_corrupt")
    if checkpoint_exists and not checkpoint_corrupt and isinstance(checkpoint_doc, dict):
        cp_seq = int(checkpoint_doc.get("last_seq") or 0)
        cp_lines = int(checkpoint_doc.get("line_count") or 0)
        cp_size = int(checkpoint_doc.get("file_size") or 0)
        cp_hash = str(checkpoint_doc.get("last_entry_hash") or "")
        cp_eid = str(checkpoint_doc.get("last_event_id") or "")
        if not ledger_exists and cp_seq > 0:
            corrupt_reasons.append("ledger_missing_with_checkpoint")
        if ledger_exists and len(raw) == 0 and cp_seq > 0:
            corrupt_reasons.append("empty_ledger_with_checkpoint")
        if cp_seq > max_seq:
            corrupt_reasons.append(
                f"tail_truncated_or_checkpoint_ahead:checkpoint_seq={cp_seq}:ledger_max_seq={max_seq}")
        if cp_lines > nonblank_count:
            corrupt_reasons.append(f"ledger_line_count_below_checkpoint:{nonblank_count}<{cp_lines}")
        if cp_size > len(raw):
            corrupt_reasons.append(f"ledger_size_below_checkpoint:{len(raw)}<{cp_size}")
        if cp_seq > 0:
            target = seq_events.get(cp_seq)
            if not target:
                corrupt_reasons.append(f"checkpoint_event_missing:seq={cp_seq}")
            elif target.get("event_id") != cp_eid or target.get("entry_hash") != cp_hash:
                corrupt_reasons.append("checkpoint_last_event_mismatch")
    elif not checkpoint_exists and sequenced_seen:
        corrupt_reasons.append("checkpoint_missing_with_sequenced_ledger")

    ledger_chain_ok = bool(not corrupt_reasons and checkpoint_exists and not checkpoint_corrupt)
    for rec in attempts.values():
        rec["chain_verified"] = bool(
            ledger_chain_ok and int(rec.get("legacy_events_count") or 0) == 0
            and int(rec.get("sequenced_events_count") or 0) > 0)

    active = [r for r in attempts.values() if r.get("terminal") is None]
    active_reserved = round(sum(float(r.get("reserved") or 0.0) for r in active), 6)
    settled_actual = round(sum(float(r.get("settled_actual") or 0.0)
                               for r in attempts.values() if r.get("terminal") == "settled"), 6)
    unresolved_by_task: dict[str, list[dict[str, Any]]] = {}
    for rec in active:
        unresolved_by_task.setdefault(str(rec.get("task_id") or ""), []).append(rec)
    return {
        "directory": str(directory),
        "ledger_exists": ledger_exists,
        "checkpoint_exists": checkpoint_exists,
        "checkpoint_corrupt": bool(checkpoint_corrupt),
        "checkpoint": checkpoint_doc,
        "legacy_format": legacy_format,
        "sequenced_seen": sequenced_seen,
        "corrupt": bool(corrupt_reasons),
        "corrupt_reasons": corrupt_reasons,
        "corrupt_lines": corrupt_lines,
        "attempts": attempts,
        "active_attempts": active,
        "active_reserved": active_reserved,
        "settled_actual": settled_actual,
        "committed": round(active_reserved + settled_actual, 6),
        "unresolved_by_task": unresolved_by_task,
        "events_seen": len(seen_event_ids),
        "duplicates_ignored": duplicates_ignored,
        "idempotent_events": idempotent_events,
        "max_seq": max_seq,
        "last_event_hash": last_event_hash,
        "line_count": nonblank_count,
        "file_size": len(raw),
    }


def _append_budget_event(directory: Path, event: Mapping[str, Any]) -> dict[str, Any]:
    """追加一条带序号/哈希链的预算事件，并以原子写更新独立检查点。

    账本损坏/检查点缺失/事件链不一致时拒绝追加（fail-closed）；先写检查点初值再追加，避免首次写入崩溃不可检测。
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with _BUDGET_LEDGER_LOCK:
        summary = _replay_budget_ledger(directory)
        if summary.get("corrupt"):
            raise RuntimeError(
                "budget_ledger_inconsistent:" + ";".join(summary.get("corrupt_reasons") or [])[:300])
        payload = dict(event)
        payload.setdefault("event_id", f"evt-{uuid.uuid4().hex}")
        payload.setdefault("ts", _now())
        payload["schema"] = _BUDGET_LEDGER_SCHEMA
        payload["seq"] = int(summary.get("max_seq") or 0) + 1
        payload["prev_hash"] = str(summary.get("last_event_hash") or "")
        payload["entry_hash"] = _budget_event_hash(payload)
        path = _budget_ledger_path(directory)
        cp_path = _budget_checkpoint_path(directory)
        if not cp_path.is_file():
            if summary.get("ledger_exists") and int(summary.get("file_size") or 0) > 0 \
                    and not summary.get("legacy_format"):
                raise RuntimeError("budget_checkpoint_missing_with_ledger")
            _atomic_write_json(cp_path, {
                "schema": _BUDGET_CHECKPOINT_SCHEMA,
                "last_seq": 0,
                "last_event_id": "",
                "last_entry_hash": "",
                "line_count": int(summary.get("line_count") or 0),
                "file_size": int(summary.get("file_size") or 0),
                "updated_at": _now(),
                "legacy_prefix": bool(summary.get("legacy_format")),
            })
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _atomic_write_json(cp_path, {
            "schema": _BUDGET_CHECKPOINT_SCHEMA,
            "last_seq": payload["seq"],
            "last_event_id": payload["event_id"],
            "last_entry_hash": payload["entry_hash"],
            "line_count": int(summary.get("line_count") or 0) + 1,
            "file_size": path.stat().st_size,
            "updated_at": _now(),
        })
        return payload


def _replay_budget_resolutions(directory: Path) -> dict[str, Any]:
    """回放人工预算核销账本（独立于自动账本，可在自动账本损坏后仍以明确证据核销）。"""
    directory = Path(directory)
    path = _budget_resolutions_path(directory)
    cp_path = _budget_resolutions_checkpoint_path(directory)
    exists = path.is_file()
    corrupt_reasons: list[str] = []
    raw = b""
    if exists:
        try:
            raw = path.read_bytes()
        except OSError:
            raw = b""
            corrupt_reasons.append("resolutions_unreadable")
    events: list[tuple[int, dict[str, Any]]] = []
    nonblank = 0
    if raw:
        if not raw.endswith(b"\n"):
            corrupt_reasons.append("resolutions_missing_trailing_newline")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
            corrupt_reasons.append("resolutions_decode_error")
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            nonblank += 1
            try:
                evt = json.loads(line)
            except ValueError:
                corrupt_reasons.append(f"resolutions_malformed_line:{lineno}")
                continue
            if not isinstance(evt, dict):
                corrupt_reasons.append(f"resolutions_non_object_line:{lineno}")
                continue
            events.append((lineno, evt))
    seen_ids: dict[str, str] = {}
    max_seq = 0
    last_hash = ""
    seq_events: dict[int, dict[str, str]] = {}
    resolutions: dict[str, dict[str, Any]] = {}
    duplicates = 0
    for lineno, evt in events:
        eid = str(evt.get("event_id") or "")
        sig = json.dumps({k: v for k, v in evt.items() if k not in {"entry_hash", "seq", "prev_hash"}},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        if eid:
            if eid in seen_ids:
                if seen_ids[eid] == sig:
                    duplicates += 1
                    continue
                corrupt_reasons.append(f"resolutions_duplicate_event_id_conflict:{eid}")
                continue
            seen_ids[eid] = sig
        if type(evt.get("seq")) is not int or int(evt["seq"]) != max_seq + 1:
            corrupt_reasons.append(f"resolutions_seq_order_or_gap:line{lineno}")
            if type(evt.get("seq")) is int:
                max_seq = max(max_seq, int(evt["seq"]))
        else:
            max_seq = int(evt["seq"])
        if "entry_hash" not in evt or "prev_hash" not in evt:
            corrupt_reasons.append(f"resolutions_missing_chain_fields:line{lineno}")
        else:
            if str(evt.get("prev_hash") or "") != last_hash:
                corrupt_reasons.append(f"resolutions_prev_hash_mismatch:line{lineno}")
            if str(evt.get("entry_hash") or "") != _budget_event_hash(evt):
                corrupt_reasons.append(f"resolutions_entry_hash_mismatch:line{lineno}")
            last_hash = str(evt.get("entry_hash") or "")
            seq_events[int(evt.get("seq") or 0)] = {"event_id": eid, "entry_hash": last_hash}
        kind = str(evt.get("event") or "")
        aid = str(evt.get("attempt_id") or "")
        if kind not in {"resolution_settled", "resolution_release_not_started"}:
            corrupt_reasons.append(f"resolutions_unknown_event:{kind}:line{lineno}")
            continue
        if not aid:
            corrupt_reasons.append(f"resolutions_missing_attempt_id:line{lineno}")
            continue
        evidence_text = str(evt.get("evidence") or "").strip()
        if not evidence_text:
            corrupt_reasons.append(f"resolutions_missing_evidence:{aid}")
            continue
        if kind == "resolution_settled":
            actual = evt.get("actual")
            if not _is_finite_number(actual) or float(actual) < 0:
                corrupt_reasons.append(f"resolutions_invalid_actual:{aid}")
                continue
            item = {"resolution": "settled", "attempt_id": aid, "actual": round(float(actual), 6),
                    "evidence": evidence_text, "reason": str(evt.get("reason") or ""),
                    "task_id": str(evt.get("task_id") or ""), "ts": str(evt.get("ts") or "")}
        else:
            item = {"resolution": "release_not_started", "attempt_id": aid,
                    "evidence": evidence_text, "reason": str(evt.get("reason") or ""),
                    "task_id": str(evt.get("task_id") or ""), "ts": str(evt.get("ts") or "")}
        prev = resolutions.get(aid)
        if prev is not None:
            if prev.get("resolution") == item["resolution"] and (
                    item["resolution"] != "settled"
                    or abs(float(prev.get("actual") or 0.0) - float(item.get("actual") or 0.0)) <= 1e-6):
                continue
            corrupt_reasons.append(f"resolutions_conflict:{aid}")
            continue
        resolutions[aid] = item

    cp_doc, cp_corrupt = _read_json_checkpoint(cp_path, _BUDGET_RESOLUTIONS_CHECKPOINT_SCHEMA)
    cp_exists = cp_path.is_file()
    if cp_corrupt:
        corrupt_reasons.append("resolutions_checkpoint_corrupt")
    if cp_exists and not cp_corrupt and isinstance(cp_doc, dict):
        cp_seq = int(cp_doc.get("last_seq") or 0)
        cp_lines = int(cp_doc.get("line_count") or 0)
        cp_size = int(cp_doc.get("file_size") or 0)
        if not exists and cp_seq > 0:
            corrupt_reasons.append("resolutions_missing_with_checkpoint")
        if exists and len(raw) == 0 and cp_seq > 0:
            corrupt_reasons.append("resolutions_empty_with_checkpoint")
        if cp_seq > max_seq:
            corrupt_reasons.append("resolutions_tail_truncated_or_checkpoint_ahead")
        if cp_lines > nonblank:
            corrupt_reasons.append("resolutions_line_count_below_checkpoint")
        if cp_size > len(raw):
            corrupt_reasons.append("resolutions_size_below_checkpoint")
        if cp_seq > 0:
            target = seq_events.get(cp_seq)
            if not target or target.get("event_id") != str(cp_doc.get("last_event_id") or "") \
                    or target.get("entry_hash") != str(cp_doc.get("last_entry_hash") or ""):
                corrupt_reasons.append("resolutions_checkpoint_last_event_mismatch")
    elif not cp_exists and events:
        corrupt_reasons.append("resolutions_checkpoint_missing_with_events")
    return {
        "exists": exists,
        "checkpoint_exists": cp_exists,
        "corrupt": bool(corrupt_reasons),
        "corrupt_reasons": corrupt_reasons,
        "resolutions": resolutions,
        "events_seen": len(seen_ids),
        "duplicates_ignored": duplicates,
        "max_seq": max_seq,
        "last_event_hash": last_hash,
        "line_count": nonblank,
        "file_size": len(raw),
    }


def _append_budget_resolution_event(directory: Path, event: Mapping[str, Any]) -> dict[str, Any]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with _BUDGET_LEDGER_LOCK:
        summary = _replay_budget_resolutions(directory)
        if summary.get("corrupt"):
            raise RuntimeError("budget_resolutions_inconsistent:" + ";".join(summary.get("corrupt_reasons") or [])[:300])
        payload = dict(event)
        payload.setdefault("event_id", f"resol-{uuid.uuid4().hex}")
        payload.setdefault("ts", _now())
        payload["schema"] = _BUDGET_RESOLUTIONS_SCHEMA
        payload["seq"] = int(summary.get("max_seq") or 0) + 1
        payload["prev_hash"] = str(summary.get("last_event_hash") or "")
        payload["entry_hash"] = _budget_event_hash(payload)
        path = _budget_resolutions_path(directory)
        cp_path = _budget_resolutions_checkpoint_path(directory)
        if not cp_path.is_file():
            _atomic_write_json(cp_path, {
                "schema": _BUDGET_RESOLUTIONS_CHECKPOINT_SCHEMA,
                "last_seq": 0, "last_event_id": "", "last_entry_hash": "",
                "line_count": int(summary.get("line_count") or 0),
                "file_size": int(summary.get("file_size") or 0),
                "updated_at": _now(),
            })
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _atomic_write_json(cp_path, {
            "schema": _BUDGET_RESOLUTIONS_CHECKPOINT_SCHEMA,
            "last_seq": payload["seq"],
            "last_event_id": payload["event_id"],
            "last_entry_hash": payload["entry_hash"],
            "line_count": int(summary.get("line_count") or 0) + 1,
            "file_size": path.stat().st_size,
            "updated_at": _now(),
        })
        return payload


def _state_budget_attempt_records(state: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if not isinstance(state, Mapping):
        return records

    def _merge(aid: str, task_id: str, reserved: Any, dispatched: bool, outcome: str = "",
               settled_actual: Any = None, pending_settlement_actual: Any = None, reason: str = "") -> None:
        cur = records.get(aid)
        res = float(reserved) if _is_finite_number(reserved) else 0.0
        disp = bool(dispatched) or outcome in _BUDGET_DISPATCH_OUTCOMES or outcome == "settled"
        if cur is None:
            records[aid] = {
                "attempt_id": aid, "task_id": str(task_id or ""), "reserved": round(res, 6),
                "dispatched": disp, "outcome": str(outcome or ""),
                "settled_actual": settled_actual, "pending_settlement_actual": pending_settlement_actual,
                "reason": str(reason or ""),
            }
        else:
            cur["reserved"] = round(max(float(cur.get("reserved") or 0.0), res), 6)
            cur["dispatched"] = bool(cur.get("dispatched")) or disp
            if outcome and not cur.get("outcome"):
                cur["outcome"] = str(outcome)
            if settled_actual is not None and cur.get("settled_actual") is None:
                cur["settled_actual"] = settled_actual
            if pending_settlement_actual is not None and cur.get("pending_settlement_actual") is None:
                cur["pending_settlement_actual"] = pending_settlement_actual
            if reason and not cur.get("reason"):
                cur["reason"] = str(reason)
            if task_id and not cur.get("task_id"):
                cur["task_id"] = str(task_id)

    for tid, task in ((state.get("tasks") or {}).items() if isinstance(state.get("tasks"), dict) else []):
        if not isinstance(task, Mapping):
            continue
        for item in task.get("budget_attempts") or []:
            if not isinstance(item, Mapping):
                continue
            aid = str(item.get("attempt_id") or "")
            if not aid:
                continue
            _merge(aid, str(tid), item.get("reserved"), bool(item.get("dispatched")),
                   str(item.get("outcome") or ""), item.get("settled_actual"),
                   item.get("pending_settlement_actual"), str(item.get("reason") or ""))
        for item in task.get("unresolved_budget_attempts") or []:
            if not isinstance(item, Mapping):
                continue
            aid = str(item.get("attempt_id") or "")
            if not aid:
                continue
            _merge(aid, str(tid), item.get("reserved"), bool(item.get("dispatched")),
                   "legacy_unresolved_reservation" if item.get("legacy") else "")
        cur_aid = str(task.get("budget_attempt_id") or "")
        if cur_aid:
            task_reserved = task.get("credits_reserved_upper_bound")
            outcome = str(task.get("budget_outcome") or "")
            _merge(cur_aid, str(tid), task_reserved, outcome in _BUDGET_DISPATCH_OUTCOMES or outcome == "settled",
                   outcome)
    for item in ((state.get("budget") or {}).get("unresolved_attempts") or []) \
            if isinstance(state.get("budget"), Mapping) else []:
        if not isinstance(item, Mapping):
            continue
        aid = str(item.get("attempt_id") or "")
        if not aid or aid.startswith("state-reserved-gap:"):
            # 合成“无法解释的 state 预留缺口”由 declared_reserved - total_known_reserved 实时重算，
            # 不作为真实 state 尝试记录参与交叉核对（避免持久化后冲突类型漂移/循环）。
            continue
        _merge(aid, str(item.get("task_id") or ""), item.get("reserved"), bool(item.get("dispatched")))
    return records



def _drop_attempt_conflicts(conflicts: list[str], attempt_id: str) -> list[str]:
    out: list[str] = []
    for item in conflicts:
        if f":{attempt_id}" in item:
            continue
        if attempt_id.startswith("state-reserved-gap:") and item.startswith("unaccounted_state_reserved:"):
            continue
        out.append(item)
    return out

def _ledger_state_reconciliation(
        directory: Path,
        ledger_summary: Mapping[str, Any],
        state: Mapping[str, Any] | None) -> dict[str, Any]:
    """交叉核对账本、批次状态、任务状态与每次尝试记录，形成保守的预算暴露视图。"""
    conflicts: list[str] = []
    state_attempts = _state_budget_attempt_records(state)
    merged: dict[str, dict[str, Any]] = {}
    for aid, rec in (ledger_summary.get("attempts") or {}).items():
        merged[aid] = {
            "attempt_id": aid, "task_id": str(rec.get("task_id") or ""),
            "reserved": round(float(rec.get("reserved") or 0.0), 6),
            "reserve_count": int(rec.get("reserve_count") or 0),
            "dispatched": bool(rec.get("dispatched")),
            "terminal": rec.get("terminal"), "settled_actual": rec.get("settled_actual"),
            "ledger_present": True, "state_present": False, "state_dispatched": False,
            "outcome": "", "conflict": False, "conflict_reason": "",
            "released_after_dispatch": bool(rec.get("released_after_dispatch")),
            "legacy_only": bool(int(rec.get("legacy_events_count") or 0) > 0
                                and int(rec.get("sequenced_events_count") or 0) == 0),
            "chain_verified": bool(rec.get("chain_verified")),
            "created_at": rec.get("created_at") or "",
            "not_started_proven": False,
            "resolved_by": "",
        }
    for aid, srec in state_attempts.items():
        m = merged.get(aid)
        if m is None:
            reserved = round(float(srec.get("reserved") or 0.0), 6)
            dispatched = bool(srec.get("dispatched"))
            outcome = str(srec.get("outcome") or "")
            conflicts.append(f"state_attempt_missing_in_ledger:{aid}")
            merged[aid] = {
                "attempt_id": aid, "task_id": str(srec.get("task_id") or ""), "reserved": reserved,
                "reserve_count": 1 if reserved > 0 else 0,
                "dispatched": dispatched or outcome in _BUDGET_DISPATCH_OUTCOMES or outcome in {"settled"},
                "terminal": None, "settled_actual": None,
                "ledger_present": False, "state_present": True, "state_dispatched": dispatched,
                "outcome": outcome, "conflict": True, "conflict_reason": "state_attempt_missing_in_ledger",
                "released_after_dispatch": False, "legacy_only": False, "chain_verified": False,
                "created_at": "", "pending_settlement_actual": srec.get("pending_settlement_actual"),
                "not_started_proven": False, "resolved_by": "",
            }
            continue
        m["state_present"] = True
        m["state_dispatched"] = bool(srec.get("dispatched"))
        m["outcome"] = str(srec.get("outcome") or "")
        if srec.get("pending_settlement_actual") is not None and m.get("pending_settlement_actual") is None:
            m["pending_settlement_actual"] = srec.get("pending_settlement_actual")
        st_res = round(float(srec.get("reserved") or 0.0), 6)
        if abs(st_res - float(m.get("reserved") or 0.0)) > 1e-6:
            conflicts.append(f"attempt_reserved_mismatch:{aid}:{m.get('reserved')}!={st_res}")
            m["reserved"] = max(float(m.get("reserved") or 0.0), st_res)
            m["conflict"] = True
            m["conflict_reason"] = m.get("conflict_reason") or "attempt_reserved_mismatch"
        if srec.get("task_id") and m.get("task_id") and srec["task_id"] != m["task_id"]:
            conflicts.append(f"attempt_task_mismatch:{aid}")
            m["conflict"] = True
            m["conflict_reason"] = m.get("conflict_reason") or "attempt_task_mismatch"
        if not m.get("task_id"):
            m["task_id"] = str(srec.get("task_id") or "")
        outcome = m["outcome"]
        term = m.get("terminal")
        if term is None:
            if outcome == "released_not_started":
                conflicts.append(f"state_released_without_ledger_release:{aid}")
                m["conflict"] = True
                m["conflict_reason"] = m.get("conflict_reason") or "state_released_without_ledger_release"
            if outcome == "settled":
                conflicts.append(f"state_settled_without_ledger_settlement:{aid}")
                m["conflict"] = True
                m["conflict_reason"] = m.get("conflict_reason") or "state_settled_without_ledger_settlement"
            if (m["state_dispatched"] or outcome in _BUDGET_DISPATCH_OUTCOMES) and not m.get("dispatched"):
                conflicts.append(f"state_dispatched_ledger_not_dispatched:{aid}")
                m["conflict"] = True
                m["conflict_reason"] = m.get("conflict_reason") or "state_dispatched_ledger_not_dispatched"
                m["dispatched"] = True
        elif term == "settled":
            if outcome == "settled":
                s_actual = srec.get("settled_actual")
                if _is_finite_number(s_actual) and \
                        abs(float(s_actual) - float(m.get("settled_actual") or 0.0)) > 1e-6:
                    conflicts.append(
                        f"settlement_actual_mismatch:{aid}:{m.get('settled_actual')}!={s_actual}")
                    m["conflict"] = True
                    m["conflict_reason"] = m.get("conflict_reason") or "settlement_actual_mismatch"
                    m["settled_actual"] = max(float(m.get("settled_actual") or 0.0), float(s_actual))
            elif outcome == "released_not_started":
                conflicts.append(f"ledger_settled_state_released:{aid}")
                m["conflict"] = True
                m["conflict_reason"] = m.get("conflict_reason") or "ledger_settled_state_released"
        elif term == "released_not_started":
            if (m["state_dispatched"] or outcome in _BUDGET_DISPATCH_OUTCOMES or outcome == "settled") \
                    and not m.get("released_after_dispatch"):
                conflicts.append(f"released_but_state_indicates_dispatched:{aid}")
                m["conflict"] = True
                m["conflict_reason"] = m.get("conflict_reason") or "released_but_state_indicates_dispatched"
                m["terminal"] = None
                m["dispatched"] = True
                m["settled_actual"] = None

    state_budget = state.get("budget") if isinstance(state, Mapping) and isinstance(state.get("budget"), Mapping) else {}
    declared_reserved = 0.0
    if _is_finite_number(state_budget.get("credits_reserved_upper_bound")):
        declared_reserved = float(state_budget.get("credits_reserved_upper_bound"))
    total_known_reserved = round(sum(float(m.get("reserved") or 0.0) for m in merged.values()), 6)
    # state.budget.credits_reserved_upper_bound 是派生缓存：仅当它超出所有已知尝试（含已结算/已释放）预留之和时，
    # 才视为无法解释的额外预留暴露（保守保留）；否则由账本/尝试记录驱动重算。
    gap = round(declared_reserved - total_known_reserved, 6) if declared_reserved > total_known_reserved + 1e-6 else 0.0
    if gap > 1e-6:
        gap_id = f"state-reserved-gap:{(state or {}).get('batch_id') or directory.name}"
        merged[gap_id] = {
            "attempt_id": gap_id, "task_id": "", "reserved": gap, "reserve_count": 1,
            "dispatched": True, "terminal": None, "settled_actual": None,
            "ledger_present": False, "state_present": True, "state_dispatched": True,
            "outcome": "legacy_unresolved_reservation", "conflict": True,
            "conflict_reason": "unaccounted_state_reserved", "released_after_dispatch": False,
            "legacy_only": True, "chain_verified": False, "created_at": "",
            "not_started_proven": False, "resolved_by": "",
        }
        conflicts.append(f"unaccounted_state_reserved:{gap}")

    # 人工核销（独立账本）
    resolutions = _replay_budget_resolutions(directory)
    if resolutions.get("corrupt"):
        conflicts.extend(f"resolutions_integrity:{r}" for r in (resolutions.get("corrupt_reasons") or [])[:20])
    elif resolutions.get("resolutions"):
        for aid, res in (resolutions.get("resolutions") or {}).items():
            m = merged.get(aid)
            if m is None:
                conflicts.append(f"resolution_for_unknown_attempt:{aid}")
                continue
            if res.get("resolution") == "settled":
                actual = float(res.get("actual") or 0.0)
                if m.get("terminal") == "settled" and \
                        abs(float(m.get("settled_actual") or 0.0) - actual) > 1e-6:
                    conflicts.append(f"resolution_settlement_conflict:{aid}")
                    continue
                m["terminal"] = "settled"
                m["settled_actual"] = actual
                m["terminal_reason"] = f"manual_resolution:{res.get('reason') or 'settled'}"
                m["resolved_by"] = "manual_resolution"
                m["conflict"] = False
                conflicts = _drop_attempt_conflicts(conflicts, aid)
            else:
                if m.get("terminal") == "settled":
                    conflicts.append(f"resolution_release_after_settled:{aid}")
                    continue
                m["terminal"] = "released_not_started"
                m["terminal_reason"] = f"manual_resolution:{res.get('reason') or 'confirmed_not_started'}"
                m["released_after_dispatch"] = bool(m.get("dispatched"))
                m["resolved_by"] = "manual_resolution"
                m["conflict"] = False
                m["conflict_reason"] = ""
                conflicts = _drop_attempt_conflicts(conflicts, aid)

    declared_settled = state_budget.get("credits_settled_actual")
    settled_from_attempts = round(sum(float(m.get("settled_actual") or 0.0)
                                      for m in merged.values() if m.get("terminal") == "settled"), 6)
    if _is_finite_number(declared_settled) and float(declared_settled) > settled_from_attempts + 1e-6:
        conflicts.append(f"unexplained_state_settled_actual:{declared_settled}>{settled_from_attempts}")
        settled_total = round(float(declared_settled), 6)
    else:
        settled_total = settled_from_attempts

    active_attempts = [m for m in merged.values() if m.get("terminal") is None]
    active_reserved = round(sum(float(m.get("reserved") or 0.0) for m in active_attempts), 6)
    unresolved_by_task: dict[str, list[dict[str, Any]]] = {}
    for m in active_attempts:
        unresolved_by_task.setdefault(str(m.get("task_id") or ""), []).append(m)
    ledger_integrity_ok = bool(
        not ledger_summary.get("corrupt") and ledger_summary.get("checkpoint_exists")
        and not ledger_summary.get("checkpoint_corrupt") and not resolutions.get("corrupt"))
    for m in active_attempts:
        m["not_started_proven"] = bool(
            m.get("ledger_present") and ledger_integrity_ok and m.get("chain_verified")
            and not m.get("conflict") and not m.get("dispatched") and not m.get("state_dispatched")
            and m.get("outcome") in {"", "reserved_before_dispatch"})
    return {
        "conflicts": conflicts,
        "conflict": bool(conflicts),
        "attempts": merged,
        "active_attempts": active_attempts,
        "unresolved_by_task": unresolved_by_task,
        "active_reserved": active_reserved,
        "settled_actual": settled_total,
        "committed": round(active_reserved + settled_total, 6),
        "ledger_integrity_ok": ledger_integrity_ok,
        "resolutions": resolutions,
    }


def _ledger_state_view(directory: Path, state: Mapping[str, Any] | None) -> dict[str, Any]:
    """综合主账本 + 人工核销账本 + state 的预算一致性视图。"""
    with _BUDGET_LEDGER_LOCK:
        # 与 _append_budget_event/_append_budget_resolution_event 共用同一可重入锁，
        # 避免读取方看到并发追加中的半条账本记录（导致瞬时/持久误判不一致）。
        ledger = _replay_budget_ledger(directory)
        recon = _ledger_state_reconciliation(Path(directory), ledger, state)
    resolutions = recon.get("resolutions") or {}
    integrity_reasons = list(ledger.get("corrupt_reasons") or [])
    if resolutions.get("corrupt"):
        integrity_reasons.extend(list(resolutions.get("corrupt_reasons") or []))
    conflicts = list(recon.get("conflicts") or [])
    # A session has a single financial entry, but every dispatched member owns
    # its execution key until that entry has been settled or released.
    unresolved_owners: dict[str, list[dict[str, Any]]] = {}
    for attempt in recon["active_attempts"]:
        event = ledger["attempts"].get(attempt["attempt_id"], {})
        for tid in event.get("session_task_ids") or [attempt["task_id"]]:
            unresolved_owners.setdefault(tid, []).append(attempt)
    return {
        "directory": str(directory),
        "ledger": ledger,
        "resolutions": resolutions,
        "reconciliation": recon,
        "corrupt": bool(integrity_reasons),
        "conflict": bool(conflicts),
        "inconsistent": bool(integrity_reasons or conflicts),
        "integrity_reasons": integrity_reasons,
        "conflicts": conflicts,
        "issues": integrity_reasons + conflicts,
        "attempts": recon["attempts"],
        "active_attempts": recon["active_attempts"],
        "unresolved_by_task": recon["unresolved_by_task"],
        "unresolved_owners": unresolved_owners,
        "active_reserved": recon["active_reserved"],
        "settled_actual": recon["settled_actual"],
        "committed": recon["committed"],
        "ledger_integrity_ok": recon["ledger_integrity_ok"],
    }


def _apply_ledger_to_state(directory: Path, state: dict[str, Any]) -> dict[str, Any]:
    """把账本/状态交叉核对结果同步进批次 state（保守保留未结算预留与冲突标记）。"""
    view = _ledger_state_view(Path(directory), state)
    recon = view["reconciliation"]
    ledger = view["ledger"]
    budget = state.setdefault("budget", {})
    budget["credits_reserved_upper_bound"] = round(float(recon["active_reserved"]), 3)
    budget["credits_settled_actual"] = round(float(recon["settled_actual"]), 3)
    budget["credits_committed_upper_bound"] = round(float(recon["committed"]), 3)
    budget["unresolved_attempts"] = [
        {"attempt_id": m["attempt_id"], "task_id": m.get("task_id") or "",
         "reserved": round(float(m.get("reserved") or 0.0), 3),
         "dispatched": bool(m.get("dispatched")), "created_at": m.get("created_at") or "",
         "not_started_proven": bool(m.get("not_started_proven")),
         "conflict": bool(m.get("conflict"))}
        for m in recon["active_attempts"]
    ]
    budget["ledger_file"] = _BUDGET_LEDGER_FILENAME
    budget["ledger_checkpoint_file"] = _BUDGET_CHECKPOINT_FILENAME
    budget["ledger_resolutions_file"] = _BUDGET_RESOLUTIONS_FILENAME
    if view["issues"]:
        budget["ledger_corrupt"] = bool(ledger.get("corrupt") or (view.get("resolutions") or {}).get("corrupt"))
        budget["ledger_inconsistent"] = True
        budget["ledger_corrupt_lines"] = list(ledger.get("corrupt_lines") or [])
        budget["ledger_issues"] = list(view["issues"])[:50]
        budget["ledger_conflicts"] = list(view["conflicts"])[:50]
    else:
        for key in ("ledger_corrupt", "ledger_corrupt_lines", "ledger_inconsistent",
                    "ledger_issues", "ledger_conflicts"):
            budget.pop(key, None)
    for tid, task in (state.get("tasks") or {}).items():
        if not isinstance(task, dict):
            continue
        active = recon["unresolved_by_task"].get(tid) or []
        task["credits_reserved_upper_bound"] = round(
            sum(float(m.get("reserved") or 0.0) for m in active), 3)
        task["unresolved_budget_attempts"] = [
            {"attempt_id": m["attempt_id"], "reserved": round(float(m.get("reserved") or 0.0), 3),
             "dispatched": bool(m.get("dispatched")),
             "not_started_proven": bool(m.get("not_started_proven")),
             "state_only": not m.get("ledger_present"),
             "conflict": bool(m.get("conflict"))}
            for m in active
        ]
        if any(m.get("pending_settlement_actual") is not None for m in active):
            task["pending_settlement_recovery"] = True
        else:
            task.pop("pending_settlement_recovery", None)
    return view


def _recover_pending_settlements(directory: Path, state: dict[str, Any], view: dict[str, Any]) -> bool:
    """若此前已取得结算证据但落盘失败（state 记录 pending_settlement_actual），以幂等方式补写 settled 事件。"""
    if view.get("inconsistent"):
        return False
    changed = False
    for m in list(view.get("active_attempts") or []):
        pending = m.get("pending_settlement_actual")
        if not m.get("ledger_present") or not _is_finite_number(pending) or float(pending) < 0:
            continue
        aid = m["attempt_id"]
        try:
            _append_budget_event(directory, {
                "event": "settled", "batch_id": state.get("batch_id") or "",
                "task_id": m.get("task_id") or "", "attempt_id": aid,
                "actual": round(float(pending), 6),
                "evidence": "state_pending_settlement_recovery",
                "source": "state_pending_settlement_recovery",
            })
        except Exception:  # noqa: BLE001
            continue
        for tid, task in (state.get("tasks") or {}).items():
            if tid == m.get("task_id") and isinstance(task, dict):
                _mark_task_budget_attempt(state, tid, aid, outcome="settled",
                                          settled_actual=round(float(pending), 6),
                                          note="已从 state 中的待落盘结算证据恢复 settled 事件。")
                task["budget_outcome"] = "settled"
                task.pop("pending_settlement_recovery", None)
        changed = True
    return changed


def resolve_budget_attempt(batch_id: str, attempt_id: str, *,
                           resolution: str, actual: float | None = None,
                           reason: str = "", evidence: str = "") -> dict[str, Any]:
    """明确、可审计、幂等的人工预算核销（需提供结算或未启动证明）。

    - resolution="settled": 需要 finite actual >= 0 与非空 evidence。
    - resolution="release_not_started": 需要非空 evidence（可靠未启动/未计费证明）。
    - 重复提交相同核销 → 幂等返回；与既有核销冲突 → 拒绝。
    """
    resolution = str(resolution or "").strip().lower()
    reason_text = str(reason or "").strip()
    evidence_text = str(evidence or "").strip()
    attempt_text = str(attempt_id or "").strip()
    if resolution not in {"settled", "release_not_started"}:
        return {"ok": False, "errors": ["resolution 仅支持 settled 或 release_not_started。"]}
    if not attempt_text:
        return {"ok": False, "errors": ["attempt_id 必填。"]}
    if not evidence_text:
        return {"ok": False, "errors": ["必须提供 evidence（结算证明或未启动证明）。"]}
    if resolution == "settled":
        if not _is_finite_number(actual) or float(actual) < 0:
            return {"ok": False, "errors": ["settled 核销必须提供有限非负 actual 积分。"]}
        actual_val = round(float(actual), 6)
    else:
        actual_val = None
    directory = _batch_dir(batch_id)
    with _BATCH_LOCK:
        state = _read_json(directory / "state.json")
        if not isinstance(state, dict):
            if not directory.is_dir():
                raise FileNotFoundError(f"找不到批量任务 {batch_id}")
            return {"ok": False, "errors": ["state.json 缺失或损坏；拒绝在状态不明时核销预算。"]}
        resolutions = _replay_budget_resolutions(directory)
        if resolutions.get("corrupt"):
            return {"ok": False, "errors": ["人工核销账本损坏：", *(resolutions.get("corrupt_reasons") or [])[:10]]}
        existing = (resolutions.get("resolutions") or {}).get(attempt_text)
        if existing is not None:
            same = existing.get("resolution") == resolution and (
                resolution != "settled"
                or abs(float(existing.get("actual") or 0.0) - float(actual_val or 0.0)) <= 1e-6)
            if same:
                _apply_ledger_to_state(directory, state)
                _save_state(directory, state)
                return {"ok": True, "already_applied": True, "batch_id": batch_id,
                        "attempt_id": attempt_text, "resolution": existing,
                        "state": get_batch(batch_id)}
            return {"ok": False, "errors": [
                f"尝试 {attempt_text} 已存在不同核销记录 {existing.get('resolution')}；拒绝冲突核销。"]}
        view = _ledger_state_view(directory, state)
        attempt = (view.get("attempts") or {}).get(attempt_text)
        if attempt is None:
            return {"ok": False, "errors": [f"找不到预算尝试 {attempt_text}。"]}
        worker = _BATCH_THREADS.get(batch_id)
        if worker and worker.is_alive() and attempt.get("terminal") is None:
            return {"ok": False, "errors": ["批次仍在执行，拒绝提前核销。请等待工作线程结束后核对启动及计费记录。"]}
        if attempt.get("terminal") == "settled" and resolution == "settled":
            if abs(float(attempt.get("settled_actual") or 0.0) - float(actual_val or 0.0)) <= 1e-6:
                return {"ok": True, "already_applied": True, "batch_id": batch_id,
                        "attempt_id": attempt_text, "resolution": "already_settled_in_ledger",
                        "state": get_batch(batch_id)}
            return {"ok": False, "errors": ["账本已结算金额与本次核销金额不一致，拒绝覆盖。"]}
        if attempt.get("terminal") == "settled" and resolution == "release_not_started":
            return {"ok": False, "errors": ["该尝试已结算，不能按未启动释放。"]}
        if attempt.get("terminal") == "released_not_started" and resolution == "settled":
            return {"ok": False, "errors": ["该尝试已按未启动释放，不能改为结算。"]}
        event = {
            "event": "resolution_settled" if resolution == "settled" else "resolution_release_not_started",
            "batch_id": batch_id, "task_id": attempt.get("task_id") or "",
            "attempt_id": attempt_text, "evidence": evidence_text, "reason": reason_text,
            "actual": actual_val, "source": "manual_reconciliation",
        }
        try:
            appended = _append_budget_resolution_event(directory, event)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "errors": ["人工核销落盘失败：" + _safe_text(exc, 200)]}
        view = _apply_ledger_to_state(directory, state)
        if view.get("inconsistent"):
            # 核销事件已记录；若仍有其它冲突，保留状态并如实返回
            _save_state(directory, state)
            return {"ok": True, "already_applied": False, "batch_id": batch_id,
                    "attempt_id": attempt_text, "resolution": resolution, "event_id": appended.get("event_id"),
                    "remaining_issues": list(view.get("issues") or [])[:20],
                    "state": get_batch(batch_id)}
        _save_state(directory, state)
        return {"ok": True, "already_applied": False, "batch_id": batch_id,
                "attempt_id": attempt_text, "resolution": resolution,
                "event_id": appended.get("event_id"), "state": get_batch(batch_id)}


def _extract_settled_actual(result: Any, exp_dir: str | Path | None = None) -> float | None:
    """仅在存在明确“已结算”证据时返回实际积分；未结算/模拟/缺失一律返回 None（不自动释放）。"""
    def _from_mapping(mapping: Any) -> float | None:
        if not isinstance(mapping, Mapping):
            return None
        status = str(mapping.get("settlement_status") or mapping.get("status") or "").strip().lower()
        actual = mapping.get("actual_cost") if "actual_cost" in mapping else mapping.get("actual")
        if actual is None and isinstance(mapping.get("billing"), Mapping):
            billing = mapping["billing"]
            status = str(billing.get("settlement_status") or status).strip().lower()
            actual = billing.get("settled_actual_credits", billing.get("actual_cost"))
        if status in {"settled", "confirmed", "verified"} and _is_finite_number(actual) and float(actual) >= 0:
            return float(actual)
        return None
    if isinstance(result, Mapping):
        for key in ("aup_settlement", "settlement", "settlement_proof"):
            found = _from_mapping(result.get(key))
            if found is not None:
                return found
        aup = result.get("aup")
        if isinstance(aup, Mapping):
            for key in ("settlement", "billing", "launch_ledger"):
                found = _from_mapping(aup.get(key))
                if found is not None:
                    return found
        found = _from_mapping(result)
        if found is not None:
            return found
        for key in ("aup_execution", "settlement"):
            if isinstance(result.get(key), Mapping):
                doc = result[key]
                for sub in ("launch_ledger", "billing"):
                    found = _from_mapping(doc.get(sub))
                    if found is not None:
                        return found
                found = _from_mapping(doc)
                if found is not None:
                    return found
    if exp_dir:
        doc = _read_json(Path(exp_dir) / "aup_execution.json")
        if isinstance(doc, Mapping):
            for sub in (doc.get("launch_ledger"), doc.get("billing"), doc):
                found = _from_mapping(sub)
                if found is not None:
                    return found
    return None

def _project_scale():
    try:
        from utt import project_scale
        return project_scale
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("项目规模分析模块 utt.project_scale 不可用：" + _safe_text(exc, 200)) from exc


def _catalog():
    try:
        from utt import large_model_catalog
        return large_model_catalog
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("中大型模型目录模块 utt.large_model_catalog 不可用：" + _safe_text(exc, 200)) from exc


def _validated_project(project_dir: str) -> Path:
    """复用后端路径安全约束（服务器模式仅允许 DATA_DIR/uploads）。"""
    return backend_config.validate_local_project_path(str(project_dir or ""))


# ---------------------------------------------------------------------------
# 一、项目规模分析 / 目标选择 / 上下文与任务拆分
# ---------------------------------------------------------------------------

def analyze_project(project_dir: str, *, boundaries: Mapping[str, Any] | None = None,
                    exclude: list[str] | None = None, include_targets: bool = False,
                    target_limit: int = 500) -> dict[str, Any]:
    path = _validated_project(project_dir)
    ps = _project_scale()
    bounds = None
    if boundaries:
        bounds = {}
        for key, value in boundaries.items():
            scale = str(key).upper()
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                raise ValueError(f"规模边界 {key} 须为 [最小值, 最大值或 null]。")
            low, high = value
            if type(low) is not int or low < 0 or (high is not None and (type(high) is not int or high < low)):
                raise ValueError(f"规模边界 {key} 取值非法。")
            bounds[scale] = (low, high)
    analysis = ps.analyze_project(path, boundaries=bounds, exclude=exclude)
    analysis = copy.deepcopy(analysis)
    from .dependency_check import check
    analysis["dependency_check"] = check(path, analysis)
    analysis["project_dir_input"] = str(project_dir)
    if include_targets:
        targets = ps.list_targets(path, analysis=analysis)
        analysis["targets"] = targets[: max(1, min(int(target_limit or 500), 5000))]
        analysis["targets_truncated"] = len(targets) > len(analysis["targets"])
        analysis["target_count"] = len(targets)
    return analysis


def list_targets(project_dir: str, *, kinds: list[str] | None = None, limit: int = 2000) -> dict[str, Any]:
    path = _validated_project(project_dir)
    ps = _project_scale()
    targets = ps.list_targets(path, kinds=kinds)
    limit = max(1, min(int(limit or 2000), 5000))
    return {"ok": True, "project_dir": str(path), "targets": targets[:limit],
            "target_count": len(targets), "truncated": len(targets) > limit}


def plan_project(project_dir: str, *, selection: Any = None,
                 context_budget_tokens: int = DEFAULT_CONTEXT_BUDGET_TOKENS,
                 max_requests: int = DEFAULT_MAX_REQUESTS,
                 max_new_tokens: int = DEFAULT_MAX_NEW_TOKENS,
                 framework: str = "", test_dir: str = "tests") -> dict[str, Any]:
    path = _validated_project(project_dir)
    ps = _project_scale()
    plan = ps.plan_test_tasks(
        path, selection=selection or {"kind": "whole_project"},
        context_budget_tokens=_positive_int(context_budget_tokens, "context_budget_tokens", 100000),
        max_requests=_positive_int(max_requests, "max_requests", 200),
        max_new_tokens=_positive_int(max_new_tokens, "max_new_tokens", MAX_PLANNED_OUTPUT),
        framework=str(framework or ""), test_dir=str(test_dir or "tests"))
    return copy.deepcopy(plan)


def _positive_int(value: Any, name: str, maximum: int) -> int:
    if type(value) is not int or value <= 0 or value > maximum:
        raise ValueError(f"{name} 须为 1..{maximum} 的整数。")
    return value


# ---------------------------------------------------------------------------
# 二、模型目录 / 兼容性 / 资源与预算预估
# ---------------------------------------------------------------------------

def model_catalog() -> dict[str, Any]:
    cat = _catalog()
    models = []
    for item in cat.list_models():
        compat = cat.evaluate_compatibility(item)
        gen = cat.recommend_generation(item)
        try:
            estimate = cat.estimate_resources(
                item, dtype=item.get("recommended_dtype"),
                context_tokens=int(item.get("recommended_context_tokens") or 4096),
                max_new_tokens=int((item.get("recommended_generation") or {}).get("max_new_tokens_default") or 2048))
        except Exception as exc:  # noqa: BLE001
            estimate = {"error": _safe_text(exc, 200)}
        models.append({
            "model_id": item.get("model_id"), "model_key": item.get("model_key"),
            "display_name": item.get("display_name"), "repository_id": item.get("repository_id"),
            "family": item.get("family"), "architecture": item.get("architecture"),
            "parameter_count": item.get("parameter_count"),
            "context_window": item.get("context_window"),
            "recommended_context_tokens": item.get("recommended_context_tokens"),
            "supported_dtypes": item.get("supported_dtypes"),
            "recommended_dtype": item.get("recommended_dtype"),
            "status": item.get("status"), "schedulable": False,
            "real_validation_status": item.get("real_validation_status") or "not_run",
            "revision_policy": item.get("revision_policy"),
            "pinned_revision": item.get("pinned_revision"),
            "known_baseline_revision": item.get("known_baseline_revision"),
            "chat_template": item.get("chat_template"),
            "thinking_mode": item.get("thinking_mode"),
            "stop_sequences": item.get("stop_sequences"), "eos_token": item.get("eos_token"),
            "recommended_generation": gen,
            "compatibility": {k: compat.get(k) for k in (
                "status", "compatible", "pending_cloud_validation", "blocked", "verdict",
                "reasons", "schedulable", "real_validation_status", "resource_risk")},
            "resource_estimate": estimate,
            "notes": item.get("notes"),
            "requires_real_validation": True,
        })
    registered: list[dict[str, Any]] = []
    reg_errors: list[str] = []
    try:
        from . import cloud_model_service
        tm = cloud_model_service.task_models()
        for it in (tm.get("items") or []):
            registered.append({
                "source": it.get("source"), "key": it.get("key"), "model_id": it.get("model_id"),
                "display_name": it.get("display_name"), "repository_id": it.get("repository_id"),
                "resolved_revision": it.get("resolved_revision"), "selected_dtype": it.get("selected_dtype"),
                "task_ready": bool(it.get("task_ready")), "verification_state": it.get("verification_state"),
                "verification_label": it.get("verification_label"),
                "compatibility_state": it.get("compatibility_state"),
                "not_ready_reason": it.get("task_not_ready_reason") or "",
            })
        reg_errors = list(tm.get("warnings") or [])
    except Exception as exc:  # noqa: BLE001
        reg_errors.append("无法读取云端模型管理中心任务模型：" + _safe_text(exc, 200))
    return {
        "schema_version": SCHEMA_VERSION, "ok": True,
        "reference_runtime": cat.REFERENCE_RUNTIME,
        "models": models, "model_count": len(models),
        "registered_task_models": registered,
        "registry_notes": reg_errors,
        "offline_notice": ("以上 7B+ 模型均为离线适配配置，尚未在本机/真实 GPU 验证，"
                           "不宣称真实云端可运行；14B FP16/BF16 在 R9700 31.86GiB + 24GiB 宿主内存下为高风险，未验证前不可调度。"),
        "no_real_validation_claim": True,
    }


def estimate_model_budget(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only catalogue projection. An out-of-window ceiling remains visible and unschedulable."""
    cat = _catalog()
    model_key = str(payload.get("model_id") or payload.get("model_key") or payload.get("repository_id") or "").strip()
    profile = cat.get_model(model_key) if model_key else None
    if profile is None:
        raise ValueError(f"未在模型目录中找到模型：{model_key}")
    input_tokens = payload.get("input_tokens", 0)
    if type(input_tokens) is not int or input_tokens < 0 or input_tokens > 1_048_576:
        raise ValueError("input_tokens 须为 0..1048576 的整数。")
    max_new_raw = payload.get("max_new_tokens")
    if max_new_raw is None:
        max_new_raw = (profile.get("recommended_generation") or {}).get("max_new_tokens_default", 2048)
    if type(max_new_raw) is not int or not (1 <= max_new_raw <= MAX_PLANNED_OUTPUT):
        raise ValueError(f"max_new_tokens 须为 1..{MAX_PLANNED_OUTPUT} 的整数。")
    runtime = payload.get("runtime_minutes", 20)
    if type(runtime) is not int or not (1 <= runtime <= 240):
        raise ValueError("runtime_minutes 须为 1..240 的整数。")
    dtype = str(payload.get("dtype") or profile.get("recommended_dtype") or "").strip().lower()
    context_tokens = max(1, input_tokens or int(profile.get("recommended_context_tokens") or 4096))
    fits_context = context_tokens + max_new_raw <= int(profile.get("context_window") or 0)
    generation = cat.recommend_generation(
        profile, max_new_tokens=max_new_raw, do_sample=payload.get("do_sample"),
        temperature=payload.get("temperature"), top_p=payload.get("top_p"),
        top_k=payload.get("top_k"), thinking_enabled=payload.get("thinking_enabled"))
    try:
        resources = cat.estimate_resources(profile, dtype=dtype, context_tokens=context_tokens,
                                           max_new_tokens=max_new_raw)
    except ValueError as exc:
        resources = {"error": _safe_text(exc, 200), "requires_real_validation": True}
    rate = payload.get("rate_per_minute")
    estimated_credits = None
    credits_note = "费率未知：真实费用需云端只读状态/账本确认；这里不虚构费率或结算结果。"
    if rate is not None:
        from utt.aup_settings import MAX_CREDIT_VALUE
        if not _is_finite_number(rate) or not 0 < rate <= MAX_CREDIT_VALUE:
            raise ValueError(f"rate_per_minute 须为不超过 {MAX_CREDIT_VALUE} 的正有限数字。")
        cost = Decimal(str(rate)) * runtime
        if not cost.is_finite() or not 0 < cost <= MAX_CREDIT_VALUE:
            raise ValueError(f"rate_per_minute 与运行分钟数的乘积须为不超过 {MAX_CREDIT_VALUE} 的正有限值。")
        estimated_credits = float(cost.quantize(Decimal("0.001"), rounding=ROUND_CEILING))
        credits_note = "参考费率乘以运行分钟数，向上取整至 0.001 积分。这里只做目录估算，实际费用以账本为准。"
    return {
        "schema_version": SCHEMA_VERSION, "ok": True,
        "model_id": profile.get("model_id"), "repository_id": profile.get("repository_id"),
        "dtype": dtype, "context_tokens": context_tokens, "max_new_tokens": max_new_raw,
        "runtime_minutes": runtime, "context_window": profile.get("context_window"),
        "fits_context": bool(fits_context),
        "context_warning": ("" if fits_context else
                            f"输入 {context_tokens} + 输出预留 {max_new_raw} 超过模型上下文 {profile.get('context_window')}。"),
        "generation": generation, "resources": resources,
        "estimated_credits_upper_bound": estimated_credits, "credits_note": credits_note,
        "pending_cloud_validation": True, "schedulable": False,
        "compatibility": cat.evaluate_compatibility(profile),
    }


# ---------------------------------------------------------------------------
# 三、批量验证：计划 / 执行 / 断点续跑 / 取消 / 导出
# ---------------------------------------------------------------------------

_PROJECT_TASK_DEFAULTS = {
    "context_budget_tokens": DEFAULT_CONTEXT_BUDGET_TOKENS,
    "max_requests": DEFAULT_MAX_REQUESTS,
    "max_new_tokens": DEFAULT_MAX_NEW_TOKENS,
}

_MODEL_COPY_KEYS = (
    "model_mode", "model", "endpoint", "local_endpoint", "api_endpoint", "local_protocol", "api_policy", "api_mapping", "api_auth", "api_key_env",
    "temperature", "max_tokens", "context_window", "model_retries", "stream",
    "aup_gpu_selection", "aup_gpu_count", "aup_model_name", "aup_model_revision", "aup_dtype",
    "aup_max_new_tokens", "aup_do_sample", "aup_temperature", "aup_top_p", "aup_top_k",
    "aup_runtime_minutes", "aup_max_credits", "aup_batch_mode", "aup_cache_strategy",
    "aup_allow_model_download", "aup_auto_shutdown", "aup_auto_restart",
    "aup_task_timeout_seconds", "aup_reserve_shutdown_seconds",
    "aup_model_id", "aup_model_source", "aup_model_key", "aup_thinking_mode",
)


def _catalog_index(cat: Any) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for item in cat.list_models():
        for key in (item.get("model_id"), item.get("model_key"), item.get("repository_id")):
            if key:
                index[str(key).strip().casefold()] = item
    return index


def _batch_registry_snapshot(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read the server limits for a raw AUP specification or a resubmitted task."""
    from . import cloud_model_service
    snapshot = cloud_model_service.task_model_snapshot(
        str(payload.get("aup_model_name") or payload.get("model") or ""),
        str(payload.get("aup_model_revision") or ""), str(payload.get("aup_dtype") or ""),
        model_id=str(payload.get("aup_model_id") or ""),
        model_source=str(payload.get("aup_model_source") or ""))
    return snapshot if snapshot and snapshot.get("source") == "cloud_model_registry" else {}


def _resolve_batch_limits(model: dict[str, Any], spec: Mapping[str, Any], defaults: Mapping[str, Any]) -> None:
    """Resolve constraints before deduplication, preview and task fingerprinting."""
    payload = model["payload"]
    if payload.get("model_mode") != "aup":
        return
    binding = model.get("registry_binding") or {}
    if model["kind"] == "aup":
        snapshot = _batch_registry_snapshot(payload)
        if snapshot:
            binding = {key: snapshot.get(key) for key in (
                "model_id", "source", "repository_id", "resolved_revision", "selected_dtype",
                "max_prompt_chars", "startup_reserve_seconds")}
            binding["manifest_digest"] = snapshot.get("verified_manifest_digest") or snapshot.get("manifest_digest")
            model["registry_binding"] = binding
    limits = {}
    for field in ("max_prompt_chars", "context_window"):
        candidates = {}
        for name, values in (("model", spec), ("task_defaults", defaults)):
            if field in values and (field != "context_window" or values[field] is not None):
                candidates[name] = _positive_int(values[field], f"{name}.{field}", 2**53 - 1)
        if field == "max_prompt_chars":
            if not candidates:
                candidates["default"] = 60000
            if binding.get(field) is not None:
                candidates["registry"] = _positive_int(binding[field], f"registry.{field}", 2**53 - 1)
        if candidates:
            payload[field] = min(candidates.values())
            limits[field] = {"resolved": payload[field], "source": "minimum", "candidates": candidates}
    if "aup_reserve_shutdown_seconds" in spec:
        payload["aup_reserve_shutdown_seconds"] = _positive_int(
            spec["aup_reserve_shutdown_seconds"], "aup_reserve_shutdown_seconds", 300)
    if spec.get("aup_task_timeout_seconds") is not None:
        payload["aup_task_timeout_seconds"] = spec["aup_task_timeout_seconds"]
    model["limits"] = limits


def _normalize_model_spec(spec: Mapping[str, Any], catalog_by_key: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise ValueError("模型配置须为对象。")
    kind = str(spec.get("kind") or "").strip().lower()
    mode = str(spec.get("model_mode") or "").strip().lower()
    for field in ("aup_runtime_minutes", "aup_max_credits", "aup_max_new_tokens"):
        if field in spec:
            value = spec[field]
            if (not _is_finite_number(value) or value <= 0
                    or (field != "aup_max_credits" and type(value) is not int)):
                raise ValueError(f"{field} 必须是有效正数，分钟和输出长度必须为整数。")
    if kind in {"aup_registry", "aup_registered", "registry"} or kind.startswith("aup_registry:"):
        model_id = str(spec.get("model_id") or spec.get("aup_model_id") or "").strip()
        if kind.startswith("aup_registry:"):
            model_id = model_id or kind.split(":", 1)[1].strip()
        if not model_id:
            raise ValueError("aup_registry 模型配置需要已登记的 model_id。")
        from . import cloud_model_service
        try:
            snapshot = cloud_model_service.task_model_snapshot(
                str(spec.get("model") or spec.get("aup_model_name") or ""),
                str(spec.get("aup_model_revision") or ""),
                str(spec.get("aup_dtype") or ""),
                model_id=model_id, model_source="cloud_model_registry")
        except Exception as exc:  # noqa: BLE001
            raise ValueError("无法读取云端模型注册表快照：" + _safe_text(exc, 200)) from exc
        if not isinstance(snapshot, Mapping) or str(snapshot.get("source") or "") != "cloud_model_registry":
            raise ValueError(
                f"已登记云端模型 {model_id} 不存在、未通过加载验证或已失效；请先在“云端模型管理”确认。")
        if str(snapshot.get("model_id") or "") != model_id:
            raise ValueError("云端模型注册表返回的 model_id 与所选模型不一致，拒绝绑定。")
        verification_state = str(snapshot.get("verification_state") or "").upper()
        if verification_state != "VERIFIED":
            raise ValueError(
                f"云端模型 {model_id} 当前验证状态为 {verification_state or 'UNKNOWN'}（需 VERIFIED），"
                "拒绝用于批量任务。")
        repo = str(snapshot.get("repository_id") or "").strip()
        revision = str(snapshot.get("resolved_revision") or "").strip()
        dtype = str(snapshot.get("selected_dtype") or "").strip().lower()
        if not repo or not revision or not dtype:
            raise ValueError("云端模型快照缺少固定仓库/revision/精度，拒绝绑定。")
        for supplied_key, actual in (("model", repo), ("aup_model_name", repo),
                                     ("aup_model_revision", revision),
                                     ("aup_dtype", dtype)):
            supplied = str(spec.get(supplied_key) or "").strip()
            if supplied and supplied.casefold() != actual.casefold():
                raise ValueError(
                    f"所选模型 {model_id} 的 {supplied_key}={supplied} 与注册表固定版本 {actual} 不一致，拒绝绑定。")
        compat_state = str(snapshot.get("compatibility_state") or "").upper()
        try:
            from . import cloud_model_service as _cms
            blocking = set(getattr(_cms, "COMPAT_BLOCKING", set()))
        except Exception:  # noqa: BLE001
            blocking = set()
        if compat_state and (compat_state in blocking or compat_state in {"UNSUPPORTED", "COMPATIBILITY_FAILED"}):
            raise ValueError(f"云端模型 {model_id} 兼容性状态为 {compat_state}，不允许调度。")
        profile = catalog_by_key.get(repo.casefold()) or catalog_by_key.get(model_id.casefold())
        if profile is not None:
            try:
                compat = _catalog().evaluate_compatibility(profile)
            except Exception:  # noqa: BLE001
                compat = {}
            if compat.get("blocked") is True:
                raise ValueError(
                    f"模型目录保护：{repo} 处于高风险/不可调度状态（{compat.get('status') or compat.get('verdict')}），"
                    "保留阻塞，不得静默替换或调度。")
        resolved_max_tokens: int | None = None
        for token_key in ("aup_max_new_tokens", "max_tokens"):
            if spec.get(token_key) is not None:
                value = spec.get(token_key)
                if type(value) is bool or not isinstance(value, int) or value <= 0 or value > 10_000_000:
                    raise ValueError(f"{token_key} 须为正整数。")
                resolved_max_tokens = value
                break
        manifest_digest = str(snapshot.get("verified_manifest_digest")
                               or snapshot.get("manifest_digest") or "")
        do_sample = _strict_optional_bool_value(spec.get("aup_do_sample"), "aup_do_sample", False)
        out: dict[str, Any] = {
            "model_mode": "aup", "model": repo,
            "aup_gpu_selection": str(spec.get("aup_gpu_selection") or "r9700"),
            "aup_gpu_count": int(spec.get("aup_gpu_count") or 1),
            "aup_model_name": repo,
            "aup_model_revision": revision,
            "aup_dtype": dtype,
            "aup_do_sample": do_sample,
            "aup_temperature": float(spec.get("aup_temperature", 0.7)),
            "aup_top_p": float(spec.get("aup_top_p", 0.8)),
            "aup_top_k": spec.get("aup_top_k"),
            "aup_runtime_minutes": int(spec.get("aup_runtime_minutes") or 20),
            "aup_max_credits": float(spec.get("aup_max_credits") or 80),
            "aup_batch_mode": str(spec.get("aup_batch_mode") or "independent"),
            "aup_cache_strategy": str(spec.get("aup_cache_strategy") or "reuse"),
            "aup_allow_model_download": False,
            "aup_auto_shutdown": True, "aup_auto_restart": False,
            "aup_thinking_mode": str(spec.get("aup_thinking_mode") or "off"),
            "aup_model_id": model_id,
            "aup_model_source": "cloud_model_registry",
            "aup_model_key": f"registry:{model_id}",
            "aup_model_manifest_digest": manifest_digest,
            "aup_model_verification_state": verification_state,
            "aup_model_verification_binding": str(snapshot.get("verification_binding") or ""),
        }
        if resolved_max_tokens is not None:
            out["aup_max_new_tokens"] = resolved_max_tokens
        label = str(spec.get("label") or f"aup-registry:{model_id}")
        binding = {
            "model_id": model_id,
            "source": "cloud_model_registry",
            "repository_id": repo,
            "resolved_revision": revision,
            "selected_dtype": dtype,
            "manifest_digest": manifest_digest,
            "verification_state": verification_state,
            "verification_level": str(snapshot.get("verification_level") or ""),
            "compatibility_state": compat_state,
            "context_limit": snapshot.get("context_limit"),
            "max_new_tokens": snapshot.get("max_new_tokens"),
            "max_prompt_chars": snapshot.get("max_prompt_chars"),
            "startup_reserve_seconds": snapshot.get("startup_reserve_seconds"),
        }
        return {"payload": out, "label": label, "kind": "aup_registry",
                "model_label": str(snapshot.get("display_name") or model_id).strip() or model_id,
                "registry_binding": binding, "requires_cloud_authorization": True}
    if kind in {"aup_catalog", "aup_catalog_model", "catalog"} or (not mode and kind.startswith("aup_model:")):
        key = str(spec.get("model_id") or spec.get("model_key") or spec.get("repository_id") or "").strip()
        if kind.startswith("aup_model:"):
            key = kind.split(":", 1)[1].strip()
        profile = catalog_by_key.get(key.casefold())
        if profile is None:
            raise ValueError(f"未知的模型目录条目：{key or spec}")
        out: dict[str, Any] = {
            "model_mode": "aup", "model": profile["repository_id"],
            "aup_gpu_selection": "r9700", "aup_gpu_count": 1,
            "aup_model_name": profile["repository_id"],
            "aup_model_revision": str(spec.get("aup_model_revision") or ""),
            "aup_dtype": str(spec.get("aup_dtype") or profile.get("recommended_dtype") or "float16"),
            "aup_do_sample": _strict_optional_bool_value(spec.get("aup_do_sample"), "aup_do_sample", False),
            "aup_temperature": float(spec.get("aup_temperature", 0.7)),
            "aup_top_p": float(spec.get("aup_top_p", 0.8)),
            "aup_top_k": spec.get("aup_top_k"),
            "aup_runtime_minutes": int(spec.get("aup_runtime_minutes") or 20),
            "aup_max_credits": float(spec.get("aup_max_credits") or 80),
            "aup_batch_mode": str(spec.get("aup_batch_mode") or "independent"),
            "aup_cache_strategy": str(spec.get("aup_cache_strategy") or "reuse"),
            "aup_allow_model_download": False,
            "aup_auto_shutdown": True, "aup_auto_restart": False,
            "aup_thinking_mode": str(spec.get("aup_thinking_mode") or "off"),
            "aup_model_id": str(spec.get("aup_model_id") or ""),
            "aup_model_source": str(spec.get("aup_model_source") or ""),
            "aup_model_key": str(spec.get("aup_model_key") or ""),
        }
        for token_key in ("aup_max_new_tokens", "max_tokens"):
            if spec.get(token_key) is not None:
                value = spec.get(token_key)
                if type(value) is bool or not isinstance(value, int) or value <= 0 or value > 10_000_000:
                    raise ValueError(f"{token_key} 须为正整数。")
                out[token_key] = value
        if out["aup_model_id"]:
            out["aup_model_source"] = out["aup_model_source"] or "cloud_model_registry"
            out["aup_model_key"] = out["aup_model_key"] or f"registry:{out['aup_model_id']}"
        label = str(spec.get("label") or f"aup-catalog:{profile['model_id']}")
        return {"payload": out, "label": label, "kind": "aup_catalog",
                "model_label": profile["model_id"], "catalog_model_id": profile["model_id"],
                "catalog_status": profile.get("status"),
                "catalog_schedulable": False, "requires_cloud_authorization": True}
    if kind in {"aup_legacy", "legacy"} or (mode == "aup" and not spec.get("aup_model_id")
                                           and not spec.get("aup_model_name")):
        from utt import aup_settings as aset
        out = {
            "model_mode": "aup", "model": aset.VERIFIED_MODEL_NAME,
            "aup_gpu_selection": aset.VERIFIED_GPU_SELECTION, "aup_gpu_count": 1,
            "aup_model_name": aset.VERIFIED_MODEL_NAME,
            "aup_model_revision": aset.VERIFIED_MODEL_REVISION,
            "aup_dtype": aset.VERIFIED_DTYPE,
            "aup_do_sample": _strict_optional_bool_value(spec.get("aup_do_sample"), "aup_do_sample", False),
            "aup_temperature": float(spec.get("aup_temperature", 0.7)),
            "aup_top_p": float(spec.get("aup_top_p", 0.8)),
            "aup_top_k": spec.get("aup_top_k"),
            "aup_runtime_minutes": int(spec.get("aup_runtime_minutes") or 20),
            "aup_max_credits": float(spec.get("aup_max_credits") or 80),
            "aup_batch_mode": str(spec.get("aup_batch_mode") or "independent"),
            "aup_cache_strategy": str(spec.get("aup_cache_strategy") or "reuse"),
            "aup_allow_model_download": False,
            "aup_auto_shutdown": True, "aup_auto_restart": False,
            "aup_thinking_mode": "off",
            "aup_model_source": "legacy_baseline", "aup_model_id": "", "aup_model_key": "legacy:qwen",
        }
        for key in _MODEL_COPY_KEYS:
            if key in spec and spec.get(key) is not None and key not in out:
                out[key] = spec[key]
        for bkey, bdefault in (("aup_allow_model_download", False), ("aup_auto_shutdown", True),
                               ("aup_auto_restart", False), ("aup_do_sample", False),
                               ("stream", True)):
            if bkey in out:
                out[bkey] = _strict_optional_bool_value(out[bkey], bkey, bdefault)
        return {"payload": out, "label": str(spec.get("label") or "aup-legacy:qwen"),
                "kind": "aup_legacy", "model_label": "legacy-qwen25-coder-7b",
                "requires_cloud_authorization": True}
    if mode in {"local", "api", "aup"} or kind in {"local", "api", "aup"}:
        effective_mode = mode or kind
        out = {}
        for key in _MODEL_COPY_KEYS:
            if key in spec and spec.get(key) is not None:
                out[key] = spec[key]
        for bkey, bdefault in (("aup_allow_model_download", False), ("aup_auto_shutdown", True),
                               ("aup_auto_restart", False), ("aup_do_sample", False),
                               ("stream", True)):
            if bkey in out:
                out[bkey] = _strict_optional_bool_value(out[bkey], bkey, bdefault)
        out["model_mode"] = effective_mode
        out["model"] = str(spec.get("model") or out.get("aup_model_name") or "").strip()
        if effective_mode == "local" and not (out.get("local_endpoint") or out.get("endpoint")):
            raise ValueError("本机推理必须显式配置目标地址。")
        if effective_mode == "api":
            out.setdefault("api_endpoint", str(spec.get("endpoint") or ""))
        if effective_mode == "aup":
            out.setdefault("aup_gpu_selection", "r9700")
            out.setdefault("aup_gpu_count", 1)
            out.setdefault("aup_model_name", out.get("model") or "")
            out.setdefault("aup_auto_shutdown", True)
            out.setdefault("aup_auto_restart", False)
            out.setdefault("aup_runtime_minutes", 20)
            out.setdefault("aup_max_credits", 80)
            out.setdefault("aup_batch_mode", "independent")
            out.setdefault("aup_cache_strategy", "reuse")
            out.setdefault("aup_allow_model_download", False)
        label = str(spec.get("label") or f"{effective_mode}:{out.get('model') or 'unknown'}")
        return {"payload": out, "label": label, "kind": effective_mode,
                "model_label": _slug(str(out.get("model") or effective_mode))[:24],
                "requires_cloud_authorization": effective_mode == "aup"}
    raise ValueError("无法识别的模型配置：需 kind=aup_registry|aup_catalog|aup_legacy|local|api|aup 或提供 model_mode。")


def _slug(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "")).strip("-").lower()
    return text or "task"


def _normalize_hash_numbers(value: Any) -> Any:
    """统一浏览器 JSON 往返后的数值表示：整数值浮点（如 80.0）与整数（80）视为等价。

    浏览器 JSON.parse/stringify 会把 80.0 序列化为 80；若指纹直接哈希 Python 原始浮点，
    经页面生成计划后再提交启动会被误判为配置已变化（stale_plan_source_changed）。
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if isinstance(value, Mapping):
        return {str(k): _normalize_hash_numbers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_hash_numbers(v) for v in value]
    return value


def _canonical_hash(obj: Any) -> str:
    normalized = _normalize_hash_numbers(obj)
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# The resolved limits already live in the execution payload. Candidate values,
# labels, destinations for local results and other audit data cannot identify a
# different inference request, even when a client resubmits the entire plan.
_PREVIOUS_EXECUTION_KEY_SCHEMA = "utt-batch-execution-dedupe/3"
_EXECUTION_KEY_SCHEMA = "utt-batch-execution-dedupe/5"
_TASK_CONFIG_FINGERPRINT_KEYS = (
    "model_mode", "model", "endpoint", "api_endpoint", "local_endpoint",
    "aup_model_name", "aup_model_revision", "aup_dtype", "aup_model_id",
    "aup_model_source", "aup_model_key", "aup_model_manifest_digest",
    "aup_gpu_selection", "aup_gpu_count", "aup_max_new_tokens", "aup_do_sample",
    "aup_temperature", "aup_top_p", "aup_top_k", "aup_runtime_minutes",
    "aup_max_credits", "aup_batch_mode", "aup_cache_strategy", "aup_thinking_mode",
    "max_tokens", "temperature", "context_window", "requirements",
    "requirements_mode", "focus_files", "context_files", "guidance",
    "project_dir", "target_unit",
    "v35_repair_enabled", "v35_deterministic_repair", "v35_model_repair_rounds",
    "v35_model_repair_assertion_failures", "max_prompt_chars", "api_timeout",
    "model_retries", "stream", "target_selection", "context_budget_tokens", "context_depth",
    "framework", "test_dir", "scan_exclude", "run_exclude", "requirements_file",
    "baseline_run", "test_origin", "planning_batches", "defect_limit", "defect_seed",
    "timeout_seconds", "coverage_timeout_seconds", "mutation_timeout_seconds", "mutation_command",
    "aup_allow_model_download", "aup_auto_shutdown", "aup_auto_restart",
    "aup_model_verification_binding", "aup_task_timeout_seconds", "aup_reserve_shutdown_seconds",
)


def _apply_session_limits(payload: dict[str, Any], limits: Mapping[str, Any] | None) -> None:
    """Apply valid limits before computing default timeout, fingerprints and groups."""
    if not limits or payload.get("model_mode") != "aup":
        return
    from utt import aup_settings
    runtime = payload.get("aup_runtime_minutes", aup_settings.DEFAULT_RUNTIME_MINUTES)
    if type(runtime) is int and aup_settings.MIN_RUNTIME_MINUTES <= runtime <= aup_settings.MAX_RUNTIME_MINUTES:
        payload["aup_runtime_minutes"] = min(runtime, limits["max_runtime_minutes"])
    credits = payload.get("aup_max_credits", aup_settings.DEFAULT_MAX_CREDITS)
    cap = limits.get("max_credits_per_session")
    if _is_finite_number(credits) and 0 < credits <= aup_settings.MAX_CREDIT_VALUE:
        payload["aup_max_credits"] = min(credits, cap) if cap is not None else credits
    reserve = payload.get("aup_reserve_shutdown_seconds", aup_settings.DEFAULT_RESERVE_SHUTDOWN_SECONDS)
    if type(reserve) is int and 1 <= reserve <= 300:
        payload["aup_reserve_shutdown_seconds"] = max(reserve, limits["reserve_shutdown_seconds"])


def _effective_aup_payload(payload: Mapping[str, Any], *, previous: bool = False) -> dict[str, Any]:
    """Match the AUP runner's defaults and omit API-only aliases it ignores."""
    from utt import aup_settings
    from . import runner_bridge

    fields = runner_bridge._collect_aup_fields(dict(payload))
    effective = dict(payload)
    effective.update(aup_settings.normalize_aup_settings(fields))
    for alias in ("endpoint", "api_endpoint", "local_endpoint", "api_policy", "api_mapping", "api_auth", "api_key_env",
                  "temperature", "stream", "model_retries", "max_tokens"):
        effective.pop(alias, None)
    if previous:
        if fields.get("aup_task_timeout_seconds") is None:
            effective.pop("aup_task_timeout_seconds", None)
        return effective
    effective.pop("api_timeout", None)
    if effective["aup_do_sample"] is False:
        for field in ("aup_temperature", "aup_top_p", "aup_top_k"):
            effective.pop(field, None)
    return effective


def _task_config_fingerprint_material(payload: Mapping[str, Any],
                                      target_unit: Mapping[str, Any] | None, *, previous: bool = False) -> dict[str, Any]:
    mode = str(payload.get("model_mode") or "").strip().lower()
    effective = _effective_aup_payload(payload, previous=previous) if mode == "aup" else payload
    values = {key: effective.get(key) for key in _TASK_CONFIG_FINGERPRINT_KEYS}
    values["model_mode"] = mode
    if mode == "aup" and (target_unit or {}).get("symbol"):
        values["target_prompt_version"] = "3.5.9"
    elif mode in {"api","local"}:
        if mode == "local":
            values["local_protocol"] = payload.get("local_protocol")
        values["api_key_env"] = payload.get("api_key_env")
        if payload.get("api_policy") is not None:
            values["api_policy"] = payload["api_policy"]
        if payload.get("api_mapping") is not None:
            values["api_mapping"] = payload["api_mapping"]
        if payload.get("api_auth", "bearer") != "bearer":
            values["api_auth"] = payload.get("api_auth")
    return {"schema_version": SCHEMA_VERSION, "values": values,
            "target_unit": dict(target_unit or {})}


def _task_config_fingerprint_sha(payload: Mapping[str, Any],
                                 target_unit: Mapping[str, Any] | None) -> str:
    return _canonical_hash(_task_config_fingerprint_material(payload, target_unit))


def _combined_task_fingerprint(source_sha: str, config_sha: str) -> str:
    return _canonical_hash({"source_combined_sha256": source_sha, "effective_config_sha256": config_sha})


def _compute_task_fingerprint(task: Mapping[str, Any], *,
                              project_scale: Any | None = None) -> dict[str, Any]:
    """由任务当前 payload/目标重新计算源码与有效配置指纹（供计划、启动、续跑、执行前复核）。"""
    ps = project_scale or _project_scale()
    payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
    target_unit = task.get("target_unit")
    if not isinstance(target_unit, Mapping):
        target_unit = payload.get("target_unit") if isinstance(payload.get("target_unit"), Mapping) else {}
    elif "target_unit" in payload and target_unit != payload["target_unit"]:
        raise ValueError("计划与任务的测试目标不一致。")
    project_dir = _validated_project(str(payload.get("project_dir") or task.get("project_dir") or ""))
    if task.get("project_dir") and _validated_project(str(task["project_dir"])) != project_dir:
        raise ValueError("计划与任务的项目路径不一致。")
    for field in ("focus_files", "context_files"):
        if field in task and field in payload and task[field] != payload[field]:
            raise ValueError("计划与任务的文件清单不一致。")
    focus_files = list(payload.get("focus_files") or task.get("focus_files") or [])
    context_files = list(payload.get("context_files") or task.get("context_files") or [])
    symbol = str(target_unit.get("symbol") or task.get("symbol") or "")
    span = target_unit.get("span")
    source_fp = ps.compute_project_task_fingerprint(
        project_dir, focus_files=focus_files, context_files=context_files,
        symbol=symbol, span=span if isinstance(span, (list, tuple)) else None)
    config_sha = _task_config_fingerprint_sha(payload, target_unit)
    combined = _combined_task_fingerprint(source_fp.get("combined_sha256") or "", config_sha)
    return {
        "source_fingerprint": source_fp,
        "effective_config_sha256": config_sha,
        "combined_sha256": combined,
    }


def _verify_task_plan_freshness(task: Mapping[str, Any], *,
                                project_scale: Any | None = None) -> dict[str, Any]:
    """校验计划生成时的源码/有效配置指纹是否仍与当前一致；无指纹的旧/手写计划标记 unchecked。"""
    stored = task.get("source_fingerprint") if isinstance(task.get("source_fingerprint"), Mapping) else None
    stored_combined = str(task.get("plan_fingerprint") or (stored or {}).get("combined_sha256") or "")
    if not stored and not stored_combined:
        return {"checked": False, "ok": True, "reason": "no_source_fingerprint",
                "stored": "", "current": ""}
    try:
        current = _compute_task_fingerprint(task, project_scale=project_scale)
    except Exception as exc:  # noqa: BLE001
        return {"checked": True, "ok": False, "reason": "fingerprint_recompute_failed",
                "error": _safe_text(exc, 300), "stored": stored_combined, "current": ""}
    current_combined = str(current.get("combined_sha256") or "")
    expected_source = str((stored or {}).get("combined_sha256") or "")
    current_source = str((current.get("source_fingerprint") or {}).get("combined_sha256") or "")
    previous_matches = False
    if stored_combined != current_combined and (task.get("payload") or {}).get("model_mode") == "aup":
        # An older plan may still be resumable. Verify its original digest against
        # today's source and the saved configuration without rewriting either file.
        previous = _canonical_hash(_task_config_fingerprint_material(
            task["payload"], task.get("target_unit") or task["payload"].get("target_unit"), previous=True))
        previous_matches = (stored_combined == _combined_task_fingerprint(current_source, previous)
                            and task.get("effective_config_sha256") == previous and expected_source == current_source)
    ok = True
    reason = ""
    if stored_combined and current_combined != stored_combined and not previous_matches:
        ok = False
        reason = "stale_plan_source_changed"
    elif expected_source and current_source != expected_source:
        ok = False
        reason = "stale_plan_source_changed"
    elif (stored and not previous_matches and
          str(task.get("effective_config_sha256") or "") not in {"", current.get("effective_config_sha256")}):
        ok = False
        reason = "stale_plan_config_changed"
    return {"checked": True, "ok": ok, "reason": reason,
            "stored": stored_combined or expected_source, "current": current_combined,
            "current_source_sha256": current_source,
            "current_config_sha256": current.get("effective_config_sha256")}


_INDEX_FILENAME = "index.json"
_INDEX_SCHEMA = "utt-batch-index/2"
_INDEX_PROTECTION_FILENAME = "index.protection.json"
_INDEX_RECOVERY_LOG_FILENAME = "index_recovery.jsonl"
_INDEX_LOCK = threading.RLock()
_INDEX_ENTRY_STATUSES = {
    "pending", "running", "queued", "cancelling", "succeeded", "failed",
    "cancelled", "blocked", "skipped_duplicate", "interrupted",
}


def _index_path() -> Path:
    return batch_root() / _INDEX_FILENAME


def _index_protection_path() -> Path:
    return batch_root() / _INDEX_PROTECTION_FILENAME


def _new_empty_index() -> dict[str, Any]:
    return {"schema": _INDEX_SCHEMA, "schema_version": SCHEMA_VERSION,
            "keys": {}, "batches": {}, "execution_keys": {}}


def _json_loads_no_duplicate_keys(text: str) -> Any:
    def _hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate_json_key:{key}")
            out[key] = value
        return out
    return json.loads(text, object_pairs_hook=_hook)


def _valid_batch_id_value(value: Any) -> bool:
    text = str(value or "")
    return bool(text) and bool(re.fullmatch(r"batch-[A-Za-z0-9_-]{1,80}", text))


def _validate_index_entry_shape(entry: Any, *, where: str, require_task: bool = True) -> list[str]:
    issues: list[str] = []
    if not isinstance(entry, Mapping):
        return [f"{where}_not_object"]
    if not _valid_batch_id_value(entry.get("batch_id")):
        issues.append(f"{where}_invalid_batch_id")
    if require_task:
        if not str(entry.get("task_id") or "").strip():
            issues.append(f"{where}_missing_task_id")
        status = str(entry.get("status") or "")
        if status not in _INDEX_ENTRY_STATUSES:
            issues.append(f"{where}_invalid_status:{status[:32]}")
    if "budget_unresolved" in entry and type(entry.get("budget_unresolved")) is not bool:
        issues.append(f"{where}_invalid_budget_unresolved")
    return issues


def _validate_index_document(doc: Any) -> list[str]:
    issues: list[str] = []
    if not isinstance(doc, dict):
        return ["index_not_object"]
    for field in ("keys", "batches", "execution_keys"):
        if field not in doc:
            issues.append(f"index_missing_field:{field}")
        elif not isinstance(doc.get(field), dict):
            issues.append(f"index_field_not_object:{field}")
    if issues:
        return issues
    for key, entry in doc["keys"].items():
        if not isinstance(key, str) or not key.strip() or len(key) > 256:
            issues.append("index_invalid_key_id")
            continue
        for item in _validate_index_entry_shape(entry, where=f"index_key:{key[:12]}", require_task=True):
            if item not in issues:
                issues.append(item)
    for exec_key, entry in doc["execution_keys"].items():
        if not isinstance(exec_key, str) or not exec_key.strip() or len(exec_key) > 256:
            issues.append("index_invalid_execution_key_id")
            continue
        for item in _validate_index_entry_shape(entry, where=f"index_exec_key:{exec_key[:12]}", require_task=True):
            if item not in issues:
                issues.append(item)
    for bid, entry in doc["batches"].items():
        if not _valid_batch_id_value(bid):
            issues.append("index_batches_invalid_key")
            continue
        if not isinstance(entry, dict):
            issues.append(f"index_batch_entry_not_object:{bid}")
            continue
        if "status" in entry and not isinstance(entry.get("status"), str):
            issues.append(f"index_batch_entry_invalid_status:{bid}")
        if "task_count" in entry and type(entry.get("task_count")) is not int:
            issues.append(f"index_batch_entry_invalid_task_count:{bid}")
    return issues


def _read_index_document(path: Path) -> tuple[Any, list[str], bytes | None]:
    path = Path(path)
    if not path.exists():
        return None, ["index_missing"], None
    if not path.is_file():
        return None, ["index_not_regular_file"], None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, [f"index_unreadable:{_safe_text(exc, 120)}"], None
    if not raw.strip():
        return None, ["index_empty_file"], raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, ["index_decode_error"], raw
    try:
        doc = _json_loads_no_duplicate_keys(text)
    except Exception as exc:  # noqa: BLE001
        return None, [f"index_json_invalid:{_safe_text(exc, 160)}"], raw
    issues = _validate_index_document(doc)
    return doc, issues, raw


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "islink") and os.path.islink(str(path)):
            return True
        if os.name == "nt":
            st = path.lstat()
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs and (attrs & getattr(st, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                return True
    except OSError:
        return True
    return False


def _read_state_for_index(directory: Path, bid: str) -> tuple[dict[str, Any] | None, list[str]]:
    path = directory / "state.json"
    if not path.is_file():
        return None, [f"batch_state_missing:{bid}"]
    last_error = ""
    for attempt in range(4):
        try:
            raw = path.read_text(encoding="utf-8")
            state = _json_loads_no_duplicate_keys(raw)
            break
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            last_error = _safe_text(exc, 160)
            state = None
            time.sleep(0.01 * (attempt + 1))
    if not isinstance(state, dict):
        return None, [f"batch_state_corrupt:{bid}:{last_error}"]
    if str(state.get("batch_id") or "") != bid:
        return None, [f"batch_state_identity_mismatch:{bid}"]
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return None, [f"batch_state_tasks_invalid:{bid}"]
    task_order = state.get("task_order")
    if task_order is not None and not isinstance(task_order, list):
        return None, [f"batch_state_task_order_invalid:{bid}"]
    return state, []


def _plan_task_execution_key(directory: Path, task_id: str) -> str:
    try:
        plan = _read_json(directory / "plan.json")
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(plan, dict):
        return ""
    for item in plan.get("tasks") or []:
        if isinstance(item, dict) and str(item.get("task_id") or "") == task_id:
            return str(item.get("execution_dedupe_key") or "")
    return ""


def _index_entry_from_state_task(bid: str, tid: str, task: Mapping[str, Any], directory: Path,
                                 state: Mapping[str, Any], view: Mapping[str, Any],
                                 existing_doc: Mapping[str, Any] | None) -> dict[str, Any] | None:
    key = str(task.get("idempotency_key") or "").strip().lower()
    if not key:
        return None
    exec_key = str(task.get("execution_key") or task.get("execution_dedupe_key") or "").strip()
    if not exec_key:
        exec_key = _plan_task_execution_key(directory, tid)
    if not exec_key and isinstance(existing_doc, Mapping):
        old = (existing_doc.get("keys") or {}).get(key)
        if isinstance(old, Mapping) and str(old.get("batch_id") or "") == bid and str(old.get("task_id") or "") == tid:
            exec_key = str(old.get("execution_dedupe_key") or "")
    view_inconsistent = bool(view.get("inconsistent"))
    task_unresolved = view_inconsistent or bool((view.get("unresolved_owners") or {}).get(tid))
    return {
        "batch_id": bid, "task_id": tid, "idempotency_key": key,
        "status": str(task.get("status") or ""),
        "experiment": str(task.get("experiment") or ""),
        "updated_at": str(task.get("finished_at") or state.get("finished_at") or state.get("created_at") or ""),
        "budget_unresolved": bool(task_unresolved),
        "budget_outcome": str(task.get("budget_outcome") or ""),
        "repeat_index": task.get("repeat_index"),
        "execution_dedupe_key": exec_key,
    }


def _legacy_execution_owners(directory: Path, state: Mapping[str, Any],
                             entries: list[tuple[str, dict[str, Any], str]], scan: dict[str, Any]) -> None:
    """Index old paid attempts by their saved source and effective config, without rewriting evidence."""
    if state.get("execution_key_schema") == _EXECUTION_KEY_SCHEMA:
        return
    owners = [owner for _, owner, _ in entries
              if state["tasks"][owner["task_id"]].get("model_mode") == "aup"
              and (owner.get("budget_unresolved") or owner["status"] in {
                  "pending", "running", "cancelling", "interrupted", "succeeded"})]
    if not owners:
        return
    path = directory / "plan.json"
    try:
        if _is_reparse_or_symlink(path):
            raise ValueError("unsafe plan path")
        plan = _json_loads_no_duplicate_keys(path.read_text(encoding="utf-8"))
        by_id = {task["task_id"]: task for task in plan["tasks"]}
    except (OSError, UnicodeError, ValueError, TypeError, KeyError):
        by_id = {}
    for owner in owners:
        tid = owner["task_id"]
        try:
            saved = by_id[tid]
            source = saved["source_fingerprint"]["combined_sha256"]
            if not source or saved.get("idempotency_key") != owner["idempotency_key"]:
                raise ValueError("unverified legacy plan")
            alias = _saved_execution_key(saved, plan)
        except (ValueError, TypeError, KeyError, AttributeError):
            # An active old attempt of unknown identity must not become free after an upgrade.
            if owner.get("budget_unresolved") or owner["status"] != "succeeded":
                scan["blocking_issues"].append(f"batch_state_legacy_identity_unavailable:{directory.name}:{tid}")
            continue
        scan["legacy_execution_keys"].setdefault(alias, []).append(owner)


def _scan_batch_directories(existing_doc: Mapping[str, Any] | None = None) -> dict[str, Any]:
    root = batch_root()
    result: dict[str, Any] = {
        "managed_dirs": [], "readable_batches": {}, "unreadable_batches": {},
        "derived_keys": {}, "derived_exec": {}, "skipped_candidates": [],
        "derived_batches": {}, "blocking_issues": [], "notes": [], "legacy_execution_keys": {},
        "active_execution_keys": {}, "active_keys": {},
        "successful_execution_keys": {}, "successful_keys": {},
    }
    if not root.is_dir():
        return result
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        result["blocking_issues"].append(f"batch_root_unreadable:{_safe_text(exc, 120)}")
        return result
    records: list[dict[str, Any]] = []
    for entry in entries:
        if not re.fullmatch(r"batch-[A-Za-z0-9_-]{1,80}", entry.name):
            continue
        result["managed_dirs"].append(entry.name)
        if _is_reparse_or_symlink(entry):
            result["unreadable_batches"][entry.name] = [f"batch_dir_symlink_or_reparse_skipped:{entry.name}"]
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            result["unreadable_batches"][entry.name] = [f"batch_dir_unreadable:{entry.name}"]
            continue
        state, state_issues = _read_state_for_index(entry, entry.name)
        if state is None:
            result["unreadable_batches"][entry.name] = state_issues
            continue
        try:
            view = _ledger_state_view(entry, state)
        except Exception as exc:  # noqa: BLE001
            view = {"inconsistent": True, "issues": [f"ledger_view_error:{_safe_text(exc, 160)}"],
                    "unresolved_by_task": {}}
        tasks = state.get("tasks") or {}
        order_raw = state.get("task_order") if isinstance(state.get("task_order"), list) else list(tasks.keys())
        ordered = [str(x) for x in order_raw if str(x) in tasks]
        ordered += [str(t) for t in tasks if str(t) not in set(ordered)]
        actual_entries: list[tuple[str, dict[str, Any], str]] = []
        skipped_entries: list[tuple[str, dict[str, Any], str]] = []
        bad: list[str] = []
        for tid in ordered:
            task = tasks.get(tid)
            if not isinstance(task, dict):
                bad.append(f"batch_state_task_invalid:{entry.name}:{tid}")
                break
            status = str(task.get("status") or "").strip()
            if status not in _INDEX_ENTRY_STATUSES:
                bad.append(f"batch_state_task_status_invalid:{entry.name}:{tid}:{status[:32]}")
                break
            entry_obj = _index_entry_from_state_task(entry.name, tid, task, entry, state, view, existing_doc)
            if entry_obj is None:
                bad.append(f"batch_state_task_missing_idempotency_key:{entry.name}:{tid}")
                break
            key = entry_obj["idempotency_key"]
            exec_key = entry_obj.get("execution_dedupe_key") or ""
            if status == "skipped_duplicate":
                skipped_entries.append((key, entry_obj, exec_key))
            else:
                actual_entries.append((key, entry_obj, exec_key))
        if bad:
            result["unreadable_batches"][entry.name] = bad
            continue
        _legacy_execution_owners(entry, state, actual_entries, result)
        try:
            state_mtime_ns = int((entry / "state.json").stat().st_mtime_ns)
        except OSError:
            state_mtime_ns = 0
        records.append({
            "bid": entry.name, "state": state, "actual": actual_entries, "skipped": skipped_entries,
            "batch_entry": {
                "batch_id": entry.name,
                "created_at": str(state.get("created_at") or ""),
                "finished_at": state.get("finished_at"),
                "status": str(state.get("status") or ""),
                "task_count": len(tasks),
            },
            "created_at": str(state.get("created_at") or ""),
            "state_mtime_ns": state_mtime_ns,
        })
    # 同一秒内重建（手动核销后重跑/allow_duplicate 等）时 created_at 相同；必须再用 state 落盘
    # 的高分辨率 mtime 与 batch_id 稳定定序，否则随机 suffix 的字典序可能让旧状态覆盖最新成功批次。
    records.sort(key=lambda r: (r["created_at"], r["state_mtime_ns"], r["bid"]))
    for record in records:
        bid = record["bid"]
        result["readable_batches"][bid] = record
        for key, entry_obj, exec_key in record["actual"]:
            # The on-disk index stores only the latest owner. An older batch can
            # become active again on resume, even after a later cancellation.
            if entry_obj["budget_unresolved"] or entry_obj["status"] in {
                    "pending", "queued", "running", "cancelling", "interrupted"}:
                result["active_keys"].setdefault(key, []).append(entry_obj)
                if exec_key:
                    result["active_execution_keys"].setdefault(exec_key, []).append(entry_obj)
            prev = result["derived_keys"].get(key)
            if entry_obj["status"] == "succeeded":
                result["successful_keys"][key] = entry_obj
                if exec_key:
                    result["successful_execution_keys"][exec_key] = entry_obj
            if prev is not None and (prev.get("batch_id") != bid or prev.get("task_id") != entry_obj.get("task_id")):
                result["notes"].append(
                    f"idempotency_key_latest_owner:{key[:12]}:{prev.get('batch_id')}->{bid}")
            result["derived_keys"][key] = entry_obj
            if exec_key:
                prev_exec = result["derived_exec"].get(exec_key)
                if prev_exec is not None and (prev_exec.get("batch_id") != bid
                                              or prev_exec.get("task_id") != entry_obj.get("task_id")):
                    result["notes"].append(
                        f"execution_key_latest_owner:{exec_key[:12]}:{prev_exec.get('batch_id')}->{bid}")
                result["derived_exec"][exec_key] = entry_obj
        result["derived_batches"][bid] = record["batch_entry"]
    for record in records:
        for key, entry_obj, exec_key in record["skipped"]:
            if key not in result["derived_keys"]:
                result["skipped_candidates"].append((key, entry_obj, exec_key))
    return result


def _merge_index_existing_entry(existing_doc: Mapping[str, Any] | None, section: str,
                                key: str, derived: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(existing_doc, dict):
        existing = (existing_doc.get(section) or {}).get(key)
        if isinstance(existing, dict):
            out.update(existing)
    for k, v in derived.items():
        if k == "execution_dedupe_key" and not v and out.get("execution_dedupe_key"):
            continue
        out[k] = v
    return out


def _index_semantic_normalized(doc: Mapping[str, Any], *, live_batch_ids: set[str] | None = None) -> dict[str, Any]:
    live = live_batch_ids or set()
    def _entry(e: Any, *, is_key: bool = True) -> dict[str, Any]:
        if not isinstance(e, Mapping):
            return {}
        status = str(e.get("status") or "")
        bid = str(e.get("batch_id") or "")
        if is_key and bid in live:
            # 活跃 worker 的任务状态由 state 权威推进，index 允许短暂落后（存在性/映射/执行键仍需一致）
            status = "_active_"
        return {
            "batch_id": bid, "task_id": str(e.get("task_id") or ""), "status": status,
            "budget_unresolved": False if (is_key and bid in live) else bool(e.get("budget_unresolved")),
            "execution_dedupe_key": str(e.get("execution_dedupe_key") or ""),
        }
    keys = {str(k): _entry(v, is_key=True) for k, v in sorted((doc.get("keys") or {}).items())}
    execs = {str(k): _entry(v, is_key=True) for k, v in sorted((doc.get("execution_keys") or {}).items())}
    batches: dict[str, Any] = {}
    for k, v in sorted((doc.get("batches") or {}).items()):
        if not isinstance(v, Mapping):
            batches[str(k)] = {}
            continue
        status = str(v.get("status") or "")
        if status in {"queued", "running"} or str(k) in live:
            status = "_active_"
        batches[str(k)] = {
            "batch_id": str(v.get("batch_id") or k), "status": status,
            "task_count": int(v.get("task_count")) if type(v.get("task_count")) is int else None,
        }
    return {"keys": keys, "batches": batches, "execution_keys": execs}


def _read_protection_state(path: Path) -> tuple[dict[str, Any] | None, list[str], bool]:
    if not path.exists():
        return None, [], False
    if not path.is_file():
        return None, ["index_protection_not_regular_file"], True
    try:
        raw = path.read_text(encoding="utf-8")
        doc = _json_loads_no_duplicate_keys(raw)
    except Exception as exc:  # noqa: BLE001
        return None, [f"index_protection_state_corrupt:{_safe_text(exc, 120)}"], True
    if not isinstance(doc, dict) or doc.get("paid_dispatch_blocked") is not True:
        return None, ["index_protection_state_invalid"], True
    reasons = doc.get("reasons")
    manual = doc.get("manual_reasons")
    if not isinstance(reasons, list) or not isinstance(manual, list):
        return None, ["index_protection_state_fields_invalid"], True
    return doc, [], False


def _archive_index_bytes(raw: bytes, *, corrupt: bool) -> str:
    root = batch_root()
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()[:12]
    name = (f"index.corrupt-{digest}.json" if corrupt else f"index.recovery-backup-{digest}.json")
    dest = root / name
    if not dest.exists():
        tmp = dest.with_name(dest.name + f".tmp.{uuid.uuid4().hex[:8]}")
        tmp.write_bytes(raw)
        for attempt in range(10):
            try:
                tmp.replace(dest)
                break
            except PermissionError:
                if attempt == 9:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                time.sleep(0.01 * (attempt + 1))
    return name


def _append_index_recovery_log(event: Mapping[str, Any]) -> None:
    try:
        root = batch_root()
        root.mkdir(parents=True, exist_ok=True)
        row = dict(event)
        row.setdefault("ts", _now())
        with open(root / _INDEX_RECOVERY_LOG_FILENAME, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n")
            try:
                fp.flush()
                os.fsync(fp.fileno())
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _is_auto_resolvable_index_issue(reason: str) -> bool:
    return reason.startswith(("batch_state_", "batch_dir_symlink_or_reparse_skipped:",
                              "batch_dir_unreadable:", "batch_root_unreadable:",
                              "index_recovery_write_failed"))


def _build_recovered_index(existing_doc: Mapping[str, Any] | None,
                           scan: Mapping[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    notes: list[str] = list(scan.get("notes") or [])
    blocking: list[str] = []
    recovered_keys: dict[str, Any] = {}
    recovered_exec: dict[str, Any] = {}
    recovered_batches: dict[str, Any] = {}
    for key, entry_obj in (scan.get("derived_keys") or {}).items():
        recovered_keys[key] = _merge_index_existing_entry(existing_doc, "keys", key, entry_obj)
    for exec_key, entry_obj in (scan.get("derived_exec") or {}).items():
        recovered_exec[exec_key] = _merge_index_existing_entry(existing_doc, "execution_keys", exec_key, entry_obj)
    for bid, batch_entry in (scan.get("derived_batches") or {}).items():
        merged = {}
        if isinstance(existing_doc, dict) and isinstance((existing_doc.get("batches") or {}).get(bid), dict):
            merged.update((existing_doc.get("batches") or {}).get(bid))
        merged.update(batch_entry)
        recovered_batches[bid] = merged
    for key, entry_obj, exec_key in scan.get("skipped_candidates") or []:
        if key not in recovered_keys:
            recovered_keys[key] = _merge_index_existing_entry(existing_doc, "keys", key, entry_obj)
        if exec_key and exec_key not in recovered_exec:
            recovered_exec[exec_key] = _merge_index_existing_entry(existing_doc, "execution_keys", exec_key, entry_obj)
    readable_ids = set((scan.get("readable_batches") or {}).keys())
    unreadable_ids = set((scan.get("unreadable_batches") or {}).keys())
    if isinstance(existing_doc, dict):
        for key, old_entry in (existing_doc.get("keys") or {}).items():
            if not isinstance(old_entry, Mapping):
                continue
            if key in recovered_keys:
                cur = recovered_keys[key]
                for field in ("batch_id", "task_id", "status"):
                    if str(old_entry.get(field) or "") != str(cur.get(field) or ""):
                        notes.append(
                            f"index_key_reconciled:{key[:12]}:{field}:{str(old_entry.get(field))[:24]}->{str(cur.get(field))[:24]}")
                continue
            recovered_keys[key] = dict(old_entry)
            bid = str(old_entry.get("batch_id") or "")
            if bid in readable_ids:
                notes.append(f"index_entry_missing_in_batch_state:{key[:16]}:preserved")
            elif bid in unreadable_ids:
                notes.append(f"index_entry_in_unreadable_batch_preserved:{bid}:{key[:16]}")
            else:
                blocking.append(f"index_entry_batch_dir_missing:{bid}:{key[:16]}")
        for exec_key, old_entry in (existing_doc.get("execution_keys") or {}).items():
            if not isinstance(old_entry, Mapping):
                continue
            if exec_key in recovered_exec:
                old_norm = _index_semantic_normalized(
                    {"execution_keys": {exec_key: old_entry}})["execution_keys"][exec_key]
                new_norm = _index_semantic_normalized(
                    {"execution_keys": {exec_key: recovered_exec[exec_key]}})["execution_keys"][exec_key]
                if old_norm != new_norm:
                    notes.append(f"index_execution_key_entry_reconciled:{exec_key[:12]}")
                continue
            underlying_key = str(old_entry.get("idempotency_key") or "")
            if underlying_key and underlying_key in recovered_keys:
                new_exec = str(recovered_keys[underlying_key].get("execution_dedupe_key") or "")
                if new_exec and new_exec != exec_key:
                    notes.append(f"stale_execution_key_alias_dropped:{exec_key[:12]}")
                    continue
            recovered_exec[exec_key] = dict(old_entry)
            bid = str(old_entry.get("batch_id") or "")
            if bid in readable_ids:
                notes.append(f"index_execution_entry_missing_in_batch_state_preserved:{bid}:{exec_key[:12]}")
            elif bid in unreadable_ids:
                notes.append(f"index_execution_entry_in_unreadable_batch_preserved:{bid}:{exec_key[:12]}")
            else:
                blocking.append(f"index_execution_entry_batch_dir_missing:{bid}:{exec_key[:12]}")
        for bid, old_batch in (existing_doc.get("batches") or {}).items():
            if not isinstance(old_batch, Mapping):
                continue
            if bid in recovered_batches:
                if str(old_batch.get("status") or "") != str(recovered_batches[bid].get("status") or ""):
                    notes.append(
                        f"index_batch_status_reconciled:{bid}:{old_batch.get('status')}->{recovered_batches[bid].get('status')}")
                continue
            if bid in readable_ids:
                continue
            recovered_batches[bid] = dict(old_batch)
            if bid in unreadable_ids:
                notes.append(f"index_batch_entry_unreadable_state_preserved:{bid}")
            else:
                blocking.append(f"index_batch_entry_dir_missing:{bid}")
    for bid, issues in (scan.get("unreadable_batches") or {}).items():
        for issue in issues:
            if issue not in blocking:
                blocking.append(issue)
    for issue in scan.get("blocking_issues") or []:
        if issue not in blocking:
            blocking.append(issue)
    recovered = {
        "schema": _INDEX_SCHEMA, "schema_version": SCHEMA_VERSION,
        "keys": recovered_keys, "batches": recovered_batches, "execution_keys": recovered_exec,
    }
    return recovered, notes, blocking


def _load_index_checked() -> dict[str, Any]:
    """校验并（必要时）从受管批次状态安全恢复全局幂等索引；损坏/无法可靠恢复时进入付费派发保护。"""
    with _INDEX_LOCK:
        root = batch_root()
        path = _index_path()
        doc, parse_issues, raw_bytes = _read_index_document(path)
        index_exists = path.exists()
        valid_doc = doc if (isinstance(doc, dict) and not parse_issues) else None
        scan = _scan_batch_directories(valid_doc)
        live_batch_ids = set()
        try:
            for bid, thread in list(_BATCH_THREADS.items()):
                if thread is not None and thread.is_alive():
                    live_batch_ids.add(str(bid))
        except Exception:  # noqa: BLE001
            pass
        recovered, reconciliation_notes, blocking_issues = _build_recovered_index(valid_doc, scan)
        blocking_issues = list(dict.fromkeys(blocking_issues))
        if index_exists and valid_doc is None and not scan.get("managed_dirs"):
            if "corrupt_index_without_recoverable_batches" not in blocking_issues:
                blocking_issues.append("corrupt_index_without_recoverable_batches")
        prot_path = _index_protection_path()
        prot_doc, prot_issues, prot_corrupt = _read_protection_state(prot_path)
        if prot_corrupt:
            for issue in prot_issues or ["index_protection_state_corrupt"]:
                if issue not in blocking_issues:
                    blocking_issues.append(issue)
        sidecar_resolved = False
        manual_reasons = list(prot_doc.get("manual_reasons") or []) if prot_doc else []
        sidecar_reasons = list(prot_doc.get("reasons") or []) if prot_doc else []
        # active protection sidecar without manual reasons resolves automatically once all blocking issues clear
        if prot_doc is not None and not manual_reasons and not blocking_issues:
            try:
                resolved_name = f"index.protection-resolved-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.json"
                prot_path.replace(root / resolved_name)
                sidecar_resolved = True
                prot_doc = None
                sidecar_reasons = []
            except OSError:
                pass
        effective_manual = list(manual_reasons)
        if prot_doc is not None:
            current_manual = [r for r in blocking_issues if not _is_auto_resolvable_index_issue(r)]
            for r in current_manual:
                if r not in effective_manual:
                    effective_manual.append(r)
        recovered_norm = _index_semantic_normalized(recovered, live_batch_ids=live_batch_ids)
        existing_norm = _index_semantic_normalized(valid_doc, live_batch_ids=live_batch_ids) if valid_doc else None
        repair_reasons: list[str] = []
        if valid_doc is None:
            if index_exists:
                repair_reasons.extend(parse_issues or ["index_corrupt"])
            elif scan.get("managed_dirs") or prot_doc is not None or prot_corrupt:
                repair_reasons.append("index_missing_with_existing_state")
        elif existing_norm != recovered_norm:
            repair_reasons.append("index_stale_or_inconsistent")
        repair_reasons = list(dict.fromkeys(repair_reasons))
        fresh_first = (not index_exists and not scan.get("managed_dirs")
                       and not prot_corrupt and prot_doc is None)
        recovery_write_failed = False
        recovery_error = ""
        backup_file = ""
        repaired = False
        if not fresh_first and repair_reasons:
            if raw_bytes is not None and index_exists:
                try:
                    backup_file = _archive_index_bytes(raw_bytes, corrupt=(valid_doc is None))
                except Exception as exc:  # noqa: BLE001
                    recovery_write_failed = True
                    recovery_error = "索引损坏证据归档失败：" + _safe_text(exc, 200)
            if not recovery_write_failed:
                try:
                    _save_index(recovered)
                    repaired = True
                except Exception as exc:  # noqa: BLE001
                    recovery_write_failed = True
                    recovery_error = _safe_text(exc, 200)
            if not recovery_write_failed:
                _append_index_recovery_log({
                    "event": "index_recovered" if not blocking_issues else "index_partial_recovered",
                    "repair_reasons": repair_reasons,
                    "blocking_issues": blocking_issues[:30],
                    "reconciled_notes": reconciliation_notes[:30],
                    "backup_file": backup_file,
                    "keys": len(recovered.get("keys") or {}),
                    "execution_keys": len(recovered.get("execution_keys") or {}),
                    "batches": len(recovered.get("batches") or {}),
                    "readable_batches": sorted((scan.get("readable_batches") or {}).keys()),
                    "unreadable_batches": sorted((scan.get("unreadable_batches") or {}).keys()),
                })
        protection_active = bool(blocking_issues or prot_corrupt or prot_doc is not None
                                 or effective_manual or recovery_write_failed)
        if blocking_issues or recovery_write_failed:
            auto_only = not any(not _is_auto_resolvable_index_issue(r) for r in blocking_issues)
            desired_manual = list(dict.fromkeys(
                list(effective_manual) + [r for r in blocking_issues if not _is_auto_resolvable_index_issue(r)]))
            if recovery_write_failed and not _is_auto_resolvable_index_issue("index_recovery_write_failed"):
                # 恢复写入失败通常是瞬时的：不写成永久人工锁定；只要后续恢复成功且无其它阻塞，保护自动解除
                if "index_recovery_write_failed" not in blocking_issues:
                    blocking_issues = list(blocking_issues) + ["index_recovery_write_failed"]
            desired_reasons = list(dict.fromkeys(list(sidecar_reasons) + blocking_issues + desired_manual))
            new_sidecar = {
                "schema": "utt-index-protection/1", "paid_dispatch_blocked": True,
                "reasons": desired_reasons[:50], "manual_reasons": desired_manual[:50],
                "auto_resolvable_only": not desired_manual,
                "detected_at": (prot_doc or {}).get("detected_at") or _now(),
                "updated_at": _now(),
            }
            if prot_doc != new_sidecar and not prot_corrupt:
                try:
                    _atomic_write_json(prot_path, new_sidecar)
                except Exception:  # noqa: BLE001
                    pass
            protection_active = True
        status = "fresh" if fresh_first else (
            "recovery_write_failed" if recovery_write_failed else (
                "protection" if protection_active else ("recovered" if repaired else "clean")))
        recovery_meta = {
            "status": status,
            "repaired": bool(repaired),
            "recovery_required": bool(repair_reasons),
            "repair_reasons": repair_reasons,
            "blocking_issues": blocking_issues[:50],
            "manual_reasons": effective_manual[:50],
            "reconciliation_notes": reconciliation_notes[:50],
            "backup_file": backup_file,
            "protection_active": bool(protection_active),
            "protection_file": _INDEX_PROTECTION_FILENAME if protection_active else "",
            "sidecar_resolved": sidecar_resolved,
            "live_batches": sorted(live_batch_ids),
        }
        return {
            "index": recovered,
            "legacy_execution_keys": scan["legacy_execution_keys"],
            "active_execution_keys": scan["active_execution_keys"],
            "active_keys": scan["active_keys"],
            "successful_keys": scan["successful_keys"],
            "successful_execution_keys": scan["successful_execution_keys"],
            "paid_dispatch_blocked": bool(protection_active or recovery_write_failed),
            "recovery_write_failed": bool(recovery_write_failed),
            "recovery_error": recovery_error,
            "recovery": recovery_meta,
        }


def _load_index() -> dict[str, Any]:
    return _load_index_checked()["index"]


def _save_index(data: Mapping[str, Any]) -> None:
    with _INDEX_LOCK:
        root = batch_root()
        root.mkdir(parents=True, exist_ok=True)
        doc = dict(data)
        doc.setdefault("schema", _INDEX_SCHEMA)
        doc.setdefault("schema_version", SCHEMA_VERSION)
        doc.setdefault("keys", {})
        doc.setdefault("batches", {})
        doc.setdefault("execution_keys", {})
        payload = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=False, default=str) + "\n"
        path = _index_path()
        tmp = path.with_name(path.name + f".tmp.{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            with open(tmp, "w", encoding="utf-8") as fp:
                fp.write(payload)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except OSError:
                    pass
            for attempt in range(10):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def _batch_dir(batch_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(batch_id or ""))
    if not safe or safe != str(batch_id):
        raise ValueError("batch_id 非法。")
    return batch_root() / safe


def _normalize_model_effective_endpoint(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            path = parsed.path.rstrip("/")
            return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.query, ""))
    except Exception:  # noqa: BLE001
        pass
    return text.rstrip("/")


def _model_effective_identity_material(model: Mapping[str, Any], task_defaults: Mapping[str, Any]) -> dict[str, Any]:
    """模型有效执行配置身份材料（忽略展示标签；统一 endpoint 别名/默认值与实际生效参数）。"""
    payload = copy.deepcopy(dict(model.get("payload") or {}))
    mode = str(payload.get("model_mode") or "").strip().lower()
    if mode in {"local", "api"}:
        if mode == "local":
            endpoint_raw = (payload.get("local_endpoint") or payload.get("endpoint")
                            or "")
            payload.setdefault("api_key_env", "")
        else:
            endpoint_raw = (payload.get("api_endpoint") or payload.get("endpoint")
                            or payload.get("local_endpoint") or "")
        effective_endpoint = _normalize_model_effective_endpoint(endpoint_raw)
        for alias in ("endpoint", "api_endpoint", "local_endpoint"):
            payload.pop(alias, None)
        payload["_effective_endpoint"] = effective_endpoint
        payload.setdefault("temperature", 0.0)
        payload.setdefault("stream", bool(task_defaults.get("stream", True)))
        payload.setdefault("model_retries", int(task_defaults.get("model_retries", 1)))
    elif mode == "aup":
        payload = _effective_aup_payload(payload)
        # At the model stage an absent output limit still inherits from each
        # project. Do not merge it with an explicitly fixed default budget.
        payload["aup_max_new_tokens"] = next(
            (values[key] for values in (model.get("explicit_parameters") or {}, task_defaults)
             for key in ("aup_max_new_tokens", "max_tokens") if values.get(key) is not None), None)
    return {
        "schema": "utt-model-effective-identity/1",
        "kind": str(model.get("kind") or ""),
        "payload": payload,
        "requires_cloud_authorization": bool(model.get("requires_cloud_authorization")),
    }


def _capacity_public_view(cap: Mapping[str, Any] | None) -> dict[str, Any]:
    """把 check_aup_context_capacity 结果裁剪为可放入计划/API 响应的公开视图。"""
    data = cap if isinstance(cap, Mapping) else {}
    reqs = data.get("requests") if isinstance(data.get("requests"), Mapping) else {}
    return {
        "ok": bool(data.get("ok", not data.get("errors"))),
        "status": str(data.get("status") or ""),
        "code": str(data.get("code") or ""),
        "errors": [str(x) for x in (data.get("errors") or [])][:6],
        "warnings": [str(x) for x in (data.get("warnings") or [])][:6],
        "context_budget": dict(data.get("context_budget") or {}) if isinstance(data.get("context_budget"), Mapping) else {},
        "requests": {str(k): dict(v) for k, v in reqs.items() if isinstance(v, Mapping)},
    }


def _task_context_capacity_from_session_plan(task_id: str, session_plan: Mapping[str, Any]) -> dict[str, Any]:
    """从会话规划结果提取某任务级上下文容量视图（用于计划任务表/导出展示）。"""
    tid = str(task_id or "")
    for b in session_plan.get("blocked_tasks") or []:
        if isinstance(b, Mapping) and str(b.get("task_id")) == tid:
            reqs = b.get("requests") if isinstance(b.get("requests"), list) else []
            return {
                "ok": False, "status": "blocked", "code": str(b.get("reason") or ""),
                "errors": [str(b.get("detail") or "")][:4],
                "suggestions": list(b.get("suggestions") or [])[:6],
                "request_count": b.get("request_count"),
                "requests": [
                    {**(dict(r.get("context_capacity")) if isinstance(r.get("context_capacity"), Mapping) else {}),
                     "request_id": r.get("request_id") or r.get("local_request_id"),
                     "target_file": r.get("target_file")}
                    for r in reqs if isinstance(r, Mapping)
                ],
            }
    for s in session_plan.get("sessions") or []:
        if not isinstance(s, Mapping):
            continue
        reqs = [r for r in (s.get("requests") or []) if isinstance(r, Mapping) and str(r.get("task_id")) == tid]
        if not reqs:
            continue
        caps = [r.get("context_capacity") or {} for r in reqs]
        statuses = [str(c.get("status") or "") for c in caps]
        status = ("blocked" if "blocked" in statuses else
                  ("risk" if "risk" in statuses else ("ok" if "ok" in statuses else "not_checked")))
        return {
            "ok": status != "blocked", "status": status, "session_id": str(s.get("session_id") or ""),
            "code": next((str(c.get("code") or "") for c in caps if isinstance(c, Mapping) and c.get("blocking")), ""),
            "errors": [str(c.get("message") or "") for c in caps if isinstance(c, Mapping) and c.get("blocking")][:4],
            "requests": [
                {**(dict(r.get("context_capacity")) if isinstance(r.get("context_capacity"), Mapping) else {}),
                 "request_id": r.get("local_request_id"), "target_file": r.get("target_file"),
                 "max_new_tokens": r.get("max_new_tokens")}
                for r in reqs
            ],
        }
    return {"ok": True, "status": "not_checked", "code": "", "errors": [], "requests": []}


def _apply_session_plan(tasks: list[dict[str, Any]], session_plan: Mapping[str, Any]) -> int:
    """Replace all derived task fields, including any stale preview blocks."""
    blocked = {row["task_id"]: (row.get("reason") or "session_blocked", row.get("detail") or "")
               for row in session_plan["blocked_tasks"]}
    for session in session_plan["sessions"]:
        if session.get("status") == "blocked":
            reason = "；".join(str(x) for x in session.get("blocked_reasons") or [])
            for tid in session["task_ids"]:
                blocked[tid] = ("session_plan_blocked", reason)
    for task in tasks:
        tid = task["task_id"]
        task["session_blocked"] = tid in blocked
        task.pop("session_blocked_reason", None)
        task.pop("session_blocked_detail", None)
        if tid in blocked:
            task["session_blocked_reason"], task["session_blocked_detail"] = blocked[tid]
        task["context_capacity"] = _task_context_capacity_from_session_plan(tid, session_plan)
    return len(blocked)


def plan_batch(payload: Mapping[str, Any], *, _preview: bool = False) -> dict[str, Any]:
    """生成批量验证计划：项目×任务×模型×重复次数，含执行前检查与预算信息（不执行任何模型/云端调用）。"""
    payload = dict(payload or {})
    cat = _catalog()
    catalog_by_key = _catalog_index(cat)
    projects = payload.get("projects")
    models = payload.get("models")
    if not isinstance(projects, list) or not projects:
        raise ValueError("批量计划需要至少一个项目（projects 数组）。")
    if not isinstance(models, list) or not models:
        raise ValueError("批量计划需要至少一个模型（models 数组）。")
    repeats = payload.get("repeats", 1)
    if type(repeats) is int and isinstance(repeats, bool):
        raise ValueError("repeats 须为 1..20 的整数。")
    if not isinstance(repeats, int) or isinstance(repeats, bool) or not (1 <= repeats <= DEFAULT_MAX_REPEATS):
        raise ValueError(f"repeats 须为 1..{DEFAULT_MAX_REPEATS} 的整数。")
    raw_defaults = payload.get("task_defaults")
    if raw_defaults is not None and not isinstance(raw_defaults, Mapping):
        raise ValueError("task_defaults 须为对象。")
    task_defaults = dict(raw_defaults or {})
    for bool_key in ("v35_repair_enabled", "v35_deterministic_repair",
                     "v35_model_repair_assertion_failures", "stream"):
        if bool_key in task_defaults and type(task_defaults.get(bool_key)) is not bool:
            raise ValueError(
                f"task_defaults.{bool_key} 必须为严格 JSON 布尔值（true/false），"
                "不接受字符串、数字、null 或容器。")
    budget = dict(payload.get("budget") or {})
    max_credits_total = budget.get("max_credits_total")
    if max_credits_total is not None:
        if not _is_finite_number(max_credits_total) or float(max_credits_total) <= 0:
            raise ValueError("budget.max_credits_total 须为正的有限数字或留空。")
        max_credits_total = float(max_credits_total)
    max_tasks = budget.get("max_tasks")
    if max_tasks is not None:
        if type(max_tasks) is not int or not (1 <= max_tasks <= DEFAULT_MAX_TASKS):
            raise ValueError(f"budget.max_tasks 须为 1..{DEFAULT_MAX_TASKS} 的整数。")
    allow_duplicate = _strict_bool(payload, "allow_duplicate", False)
    errors: list[str] = []
    warnings: list[str] = []
    project_plans: list[dict[str, Any]] = []
    for p_index, raw_project in enumerate(projects):
        if not isinstance(raw_project, Mapping):
            errors.append(f"projects[{p_index}] 须为对象。")
            continue
        try:
            path = _validated_project(str(raw_project.get("project_dir") or ""))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"projects[{p_index}] 项目路径无效：{_safe_text(exc, 200)}")
            continue
        try:
            ps = _project_scale()
            analysis = ps.analyze_project(path)
            selection = raw_project.get("selection") or {"kind": "whole_project"}
            context_budget = raw_project.get("context_budget_tokens",
                                             task_defaults.get("context_budget_tokens", DEFAULT_CONTEXT_BUDGET_TOKENS))
            max_requests = raw_project.get("max_requests",
                                           task_defaults.get("max_requests", DEFAULT_MAX_REQUESTS))
            max_new = raw_project.get("max_new_tokens",
                                      task_defaults.get("max_new_tokens", DEFAULT_MAX_NEW_TOKENS))
            plan = ps.plan_test_tasks(
                path, selection=selection,
                context_budget_tokens=_positive_int(context_budget, "context_budget_tokens", 100000),
                max_requests=_positive_int(max_requests, "max_requests", 200),
                max_new_tokens=_positive_int(max_new, "max_new_tokens", MAX_PLANNED_OUTPUT),
                framework=str(raw_project.get("framework") or task_defaults.get("framework") or ""),
                test_dir=str(raw_project.get("test_dir") or task_defaults.get("test_dir") or "tests"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"projects[{p_index}] 分析/拆分失败：{_safe_text(exc, 300)}")
            continue
        plan_budget = plan.get("budget") if isinstance(plan.get("budget"), Mapping) else {}
        project_plans.append({
            "index": p_index, "project_dir": str(path), "project_id": _slug(path.name)[:24],
            "project_name": path.name, "scale": analysis.get("scale"),
            "effective_loc": analysis.get("effective_loc"),
            "source_files": analysis.get("source_files"),
            "selection": selection, "task_plan": plan,
            "context_budget_tokens": int(plan_budget.get("context_budget_tokens") or context_budget),
            "max_requests": int(plan_budget.get("max_requests") or max_requests),
            "max_new_tokens": int(plan_budget.get("max_new_tokens") or max_new),
            "requirements": str(raw_project.get("requirements") or task_defaults.get("requirements") or ""),
            "requirements_mode": str(raw_project.get("requirements_mode") or task_defaults.get("requirements_mode") or ""),
            "test_dir": str(raw_project.get("test_dir") or task_defaults.get("test_dir") or "tests"),
            "framework": str(raw_project.get("framework") or task_defaults.get("framework") or ""),
        })
        if plan.get("omitted_targets"):
            warnings.append(f"项目 {path.name} 有 {plan.get('omitted_count')} 个目标因 max_requests 上限未纳入（显式列出，未静默丢弃）。")
    if errors:
        return {"ok": False, "schema_version": SCHEMA_VERSION, "errors": errors, "warnings": warnings,
                "tasks": [], "task_count": 0}
    from utt import gpu_session as _gs
    try:
        execution_mode = _gs.normalize_execution_mode(payload.get("execution_mode"))
        session_limits = (_gs.normalize_session_limits(payload.get("session_limits"))
                          if execution_mode == "gpu_session_batch" else None)
    except ValueError as exc:
        return {"ok": False, "schema_version": SCHEMA_VERSION, "errors": [str(exc)],
                "warnings": warnings, "tasks": [], "task_count": 0}
    model_specs: list[dict[str, Any]] = []
    for m_index, raw_model in enumerate(models):
        try:
            spec_in = dict(raw_model) if isinstance(raw_model, Mapping) else raw_model
            explicit_parameters: dict[str, Any] = {}
            if isinstance(spec_in, dict):
                for token_key in ("aup_max_new_tokens", "max_tokens"):
                    if token_key in spec_in and spec_in.get(token_key) is not None:
                        explicit_parameters[token_key] = spec_in[token_key]
                # task_defaults 可统一提供 AUP 运行参数（仅当模型条目未显式指定时），避免任务默认参数被静默忽略
                for key in ("aup_runtime_minutes", "aup_max_new_tokens", "aup_max_credits", "aup_do_sample",
                            "aup_temperature", "aup_top_p", "aup_top_k", "aup_batch_mode",
                            "aup_cache_strategy", "aup_thinking_mode", "aup_reserve_shutdown_seconds",
                            "aup_task_timeout_seconds"):
                    if key not in spec_in and key in task_defaults and task_defaults.get(key) is not None:
                        spec_in[key] = task_defaults[key]
            normalized_model = _normalize_model_spec(spec_in, catalog_by_key)
            _resolve_batch_limits(normalized_model, spec_in, task_defaults)
            _apply_session_limits(normalized_model["payload"], session_limits)
            normalized_model["explicit_parameters"] = explicit_parameters
            model_specs.append(normalized_model)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"models[{m_index}] 模型配置无效：{_safe_text(exc, 300)}")
    if errors:
        return {"ok": False, "schema_version": SCHEMA_VERSION, "errors": errors, "warnings": warnings,
                "tasks": [], "task_count": 0}
    # P1-A：计划生成阶段按“有效执行配置身份”合并重复模型（仅展示标签不同不视为独立模型）
    original_model_count = len(model_specs)
    deduped_models: list[dict[str, Any]] = []
    seen_model_identities: dict[str, dict[str, Any]] = {}
    model_duplicates: list[dict[str, Any]] = []
    for m_index, model in enumerate(model_specs):
        identity = _canonical_hash(_model_effective_identity_material(model, task_defaults))
        if identity in seen_model_identities:
            kept = seen_model_identities[identity]
            model_duplicates.append({
                "model_index": m_index,
                "kept_label": kept.get("label"),
                "duplicate_label": model.get("label"),
                "kept_model_label": kept.get("model_label"),
                "duplicate_model_label": model.get("model_label"),
            })
            continue
        seen_model_identities[identity] = model
        deduped_models.append(model)
    model_specs = deduped_models
    model_dedup_info = {
        "input_model_count": original_model_count,
        "unique_model_count": len(model_specs),
        "deduplicated_count": len(model_duplicates),
        "duplicates": model_duplicates[:20],
        "note": ("同一计划内有效执行配置相同的模型已合并，一模型只展开一份 repeats；"
                 "如需多次独立采样请提高 repeats（独立 repeat_index/幂等键），不同 revision/dtype/endpoint/有效参数视为不同模型配置。"),
    }
    if model_duplicates:
        warnings.append(
            f"检测到 {len(model_duplicates)} 个重复模型配置（有效执行身份相同，仅展示标签不同不视为独立模型）："
            "已合并去重，重复项不会进入预算预留、云端派发、模型调用或测试执行；"
            "如为合法重复采样请设置 repeats（生成独立 repeat_index 与幂等键）。")

    from . import runner_bridge as bridge
    with _BATCH_LOCK:
        existing_index_bundle = {} if _preview else _load_index_checked()
    if existing_index_bundle.get("recovery_write_failed"):
        warnings.append("全局幂等索引恢复落盘失败；AUP/云端付费任务启动将被阻止，需排查数据目录写入后重试。")
    elif existing_index_bundle.get("paid_dispatch_blocked"):
        warnings.append("全局幂等索引完整性保护中：AUP 付费任务启动将被阻止直至人工核对/恢复；本地/API 任务不受影响。")
    tasks: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen_plan_exec_identities: dict[str, str] = {}
    total_tasks = sum(len(pp["task_plan"].get("tasks") or []) * len(model_specs) * repeats
                      for pp in project_plans)
    if max_tasks is not None and total_tasks > max_tasks:
        return {"ok": False, "schema_version": SCHEMA_VERSION,
                "errors": [f"计划任务总数 {total_tasks} 超过 budget.max_tasks={max_tasks}；请减少项目/模型/重复次数或调整预算。"],
                "warnings": warnings, "tasks": [], "task_count": 0}
    if total_tasks > DEFAULT_MAX_TASKS:
        return {"ok": False, "schema_version": SCHEMA_VERSION,
                "errors": [f"计划任务总数 {total_tasks} 超过硬上限 {DEFAULT_MAX_TASKS}。"],
                "warnings": warnings, "tasks": [], "task_count": 0}
    ps = _project_scale()

    def _coerce_token(value: Any, label: str) -> int:
        if type(value) is bool or value is None:
            raise ValueError(f"{label} 须为正整数。")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{label} 须为正整数。")
        try:
            iv = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} 须为正整数。") from exc
        if iv <= 0 or iv > 10_000_000:
            raise ValueError(f"{label} 须为 有效范围内的正整数。")
        return iv

    def _resolve_task_tokens(mode: str, model: Mapping[str, Any],
                             task_entry: Mapping[str, Any]) -> tuple[int, str, dict[str, Any]]:
        explicit = model.get("explicit_parameters") if isinstance(model.get("explicit_parameters"), Mapping) else {}
        candidates: dict[str, Any] = {
            "model_explicit": {k: explicit.get(k) for k in ("aup_max_new_tokens", "max_tokens")
                               if explicit.get(k) is not None} or None,
            "task_defaults": {k: task_defaults.get(k) for k in ("aup_max_new_tokens", "max_tokens")
                              if task_defaults.get(k) is not None} or None,
            "project_plan_max_new_tokens": task_entry.get("estimated_output_tokens"),
            "default": DEFAULT_MAX_NEW_TOKENS,
        }
        if mode == "aup":
            for key in ("aup_max_new_tokens", "max_tokens"):
                if explicit.get(key) is not None:
                    val = _coerce_token(explicit[key], f"model_spec.{key}")
                    return val, f"model_spec.{key}", candidates
            for key in ("aup_max_new_tokens", "max_tokens"):
                if task_defaults.get(key) is not None:
                    val = _coerce_token(task_defaults[key], f"task_defaults.{key}")
                    return val, f"task_defaults.{key}", candidates
        else:
            if explicit.get("max_tokens") is not None:
                val = _coerce_token(explicit["max_tokens"], "model_spec.max_tokens")
                return val, "model_spec.max_tokens", candidates
            if task_defaults.get("max_tokens") is not None:
                val = _coerce_token(task_defaults["max_tokens"], "task_defaults.max_tokens")
                return val, "task_defaults.max_tokens", candidates
        project_val = task_entry.get("estimated_output_tokens")
        if project_val is not None:
            val = _coerce_token(project_val, "project_plan.max_new_tokens")
            return val, "project_plan.max_new_tokens", candidates
        return DEFAULT_MAX_NEW_TOKENS, "default", candidates

    def _derive_target_selection(target_unit: Mapping[str, Any]) -> dict[str, Any] | None:
        tkind = str(target_unit.get("target_kind") or "").strip().lower()
        target = str(target_unit.get("target") or "").strip()
        symbol = str(target_unit.get("symbol") or "").strip()
        if tkind in {"function", "method"} and target and symbol:
            return {"kind": "function", "value": f"{target}::{symbol}"}
        if tkind == "class" and target and symbol:
            return {"kind": "class", "value": f"{target}::{symbol}"}
        if tkind in {"file", "module_file", "directory_file", "whole_project_file"} and target:
            return {"kind": "file", "value": target}
        if tkind == "whole_project":
            return {"kind": "whole_project"}
        if tkind == "directory" and target:
            return {"kind": "directory", "value": target}
        return None

    fingerprint_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    index = 0
    for pp in project_plans:
        for task_plan_entry in (pp["task_plan"].get("tasks") or []):
            focus = list(task_plan_entry.get("files") or [])
            context_files = list(task_plan_entry.get("context_files") or [])
            raw_span = task_plan_entry.get("span")
            span_list = list(raw_span) if isinstance(raw_span, (list, tuple)) and len(raw_span) == 2 else None
            target_unit: dict[str, Any] = {
                "target_kind": task_plan_entry.get("target_kind") or "file",
                "target": task_plan_entry.get("target") or (focus[0] if focus else ""),
                "symbol": task_plan_entry.get("symbol") or "",
                "parent_class": task_plan_entry.get("parent_class") or "",
                "line": task_plan_entry.get("line"),
                "end_line": task_plan_entry.get("end_line"),
                "span": span_list,
                "target_excerpt": str(task_plan_entry.get("target_excerpt") or ""),
                "target_truncated": bool(task_plan_entry.get("target_truncated")),
                "budget_tokens": int(task_plan_entry.get("budget_tokens")
                                     or pp.get("context_budget_tokens") or DEFAULT_CONTEXT_BUDGET_TOKENS),
                "context_omitted": list(task_plan_entry.get("context_omitted") or []),
            }
            target_selection = _derive_target_selection(target_unit)
            for m_index, model in enumerate(model_specs):
                for rep in range(repeats):
                    index += 1
                    model_label = model["model_label"]
                    variant = f"V350-{pp['project_id']}-{_slug(model_label)[:24]}-r{rep + 1}"[:80]
                    requirements = pp["requirements"]
                    requirements_mode = pp["requirements_mode"] or ("spec" if requirements.strip() else "exploratory")
                    if requirements_mode == "spec" and not requirements.strip():
                        requirements = "请测试这个项目。"
                        requirements_mode = "exploratory"
                    model_payload = dict(model["payload"])
                    for key in ("max_tokens", "temperature", "context_window", "max_new_tokens"):
                        if key in task_defaults and key not in model_payload:
                            model_payload[key] = task_defaults[key]
                    mode = str(model_payload.get("model_mode") or "").lower()
                    try:
                        resolved_tokens, token_source, token_candidates = _resolve_task_tokens(
                            mode, model, task_plan_entry)
                    except ValueError as exc:
                        errors.append(f"任务参数解析失败（项目 {pp['project_name']} / 模型 {model_label}）：{exc}")
                        continue
                    parameter_resolution = {
                        **copy.deepcopy(model.get("limits") or {}),
                        "max_new_tokens": {
                            "resolved": resolved_tokens,
                            "source": token_source,
                            "precedence": ["model_spec_explicit", "task_defaults",
                                           "project_plan.max_new_tokens", "default"],
                            "candidates": token_candidates,
                            "note": "预览 prompt 预算与执行请求使用同一解析结果。",
                        },
                        "context_budget_tokens": {
                            "resolved": target_unit["budget_tokens"],
                            "source": "project_plan.context_budget_tokens",
                        },
                    }
                    payload_for_task: dict[str, Any] = {
                        "project_dir": pp["project_dir"],
                        "requirements": requirements,
                        "requirements_mode": requirements_mode,
                        "focus_files": focus,
                        "context_files": context_files,
                        # The planner already selected dependencies within the task's token budget.
                        "context_depth": 0,
                        "target_selection": target_selection,
                        "target_unit": copy.deepcopy(target_unit),
                        "context_budget_tokens": target_unit["budget_tokens"],
                        "parameter_resolution": parameter_resolution,
                        "variant": variant, "design_id": variant, "design_role": "baseline",
                        "model_tag": _slug(model_label)[:12],
                        "defect_limit": 0, "defect_seed": 0,
                        "timeout_seconds": int(task_defaults.get("timeout_seconds", 300)),
                        "coverage_timeout_seconds": int(task_defaults.get("coverage_timeout_seconds", 900)),
                        "mutation_timeout_seconds": int(task_defaults.get("mutation_timeout_seconds", 1800)),
                        "mutation_command": [],
                        "guidance": str(task_defaults.get("guidance") or ""),
                        "v35_repair_enabled": bool(task_defaults.get("v35_repair_enabled", True)),
                        "v35_deterministic_repair": bool(task_defaults.get("v35_deterministic_repair", True)),
                        "v35_model_repair_assertion_failures": bool(
                            task_defaults.get("v35_model_repair_assertion_failures", False)),
                    }
                    if mode in {"local", "api"}:
                        payload_for_task["temperature"] = float(model_payload.get("temperature", 0.0))
                        payload_for_task["max_prompt_chars"] = int(task_defaults.get("max_prompt_chars", 60000))
                        payload_for_task["api_timeout"] = int(task_defaults.get("api_timeout", 300))
                        payload_for_task["model_retries"] = int(task_defaults.get("model_retries", 1))
                        payload_for_task["stream"] = bool(task_defaults.get("stream", True))
                        rounds = task_defaults.get("v35_model_repair_rounds")
                        payload_for_task["v35_model_repair_rounds"] = int(rounds if rounds is not None else 0)
                    else:
                        payload_for_task["v35_model_repair_rounds"] = 0
                    payload_for_task.update({k: v for k, v in model_payload.items()
                                             if k not in {"model_mode", "explicit_parameters"}})
                    payload_for_task["model_mode"] = mode
                    # 模型显式 > task_defaults > 项目计划 max_new_tokens > 默认值；预览与执行完全一致
                    payload_for_task["max_tokens"] = resolved_tokens
                    if mode == "aup":
                        payload_for_task["aup_max_new_tokens"] = resolved_tokens
                    try:
                        runs_dir = str(backend_config.project_runs_dir(pp["project_dir"], None))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"项目 {pp['project_name']} 无法核实运行目录归属：{_safe_text(exc, 160)}")
                        continue
                    payload_for_task["runs_dir"] = runs_dir
                    fp_key = (pp["project_dir"], tuple(sorted(focus)), tuple(sorted(context_files)),
                              target_unit.get("symbol") or "", tuple(span_list or []))
                    try:
                        if fp_key not in fingerprint_cache:
                            fingerprint_cache[fp_key] = ps.compute_project_task_fingerprint(
                                pp["project_dir"], focus_files=focus, context_files=context_files,
                                symbol=target_unit.get("symbol") or "", span=span_list)
                        source_fp = fingerprint_cache[fp_key]
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"项目 {pp['project_name']} 源码内容指纹计算失败：{_safe_text(exc, 300)}")
                        continue
                    config_sha = _task_config_fingerprint_sha(payload_for_task, target_unit)
                    plan_fp = _combined_task_fingerprint(source_fp.get("combined_sha256") or "", config_sha)
                    model_binding = dict(model.get("registry_binding") or {}) if isinstance(
                        model.get("registry_binding"), Mapping) else {
                        "model_mode": mode,
                        "model_id": str(payload_for_task.get("aup_model_id") or ""),
                        "source": str(payload_for_task.get("aup_model_source") or ""),
                        "repository_id": str(payload_for_task.get("model") or ""),
                        "resolved_revision": str(payload_for_task.get("aup_model_revision") or ""),
                        "selected_dtype": str(payload_for_task.get("aup_dtype") or ""),
                        "manifest_digest": str(payload_for_task.get("aup_model_manifest_digest") or ""),
                    }
                    exec_key = _execution_dedupe_key({"payload": payload_for_task, "repeat_index": rep + 1},
                                                     server_fingerprint=plan_fp)
                    idem_key = _canonical_hash({"execution_key": exec_key})
                    task_id = f"task-{index:03d}-{pp['project_id']}-{_slug(model_label)[:16]}-r{rep + 1}-{idem_key[:6]}"
                    if exec_key in seen_plan_exec_identities:
                        errors.append(
                            f"计划内存在重复执行身份：任务 {task_id} 与 {seen_plan_exec_identities[exec_key]} 的"
                            "项目内容指纹、测试目标、模型有效配置、有效参数、上下文/需求与重复序号完全相同；"
                            "同一模型重复添加已合并，同一项目请勿重复添加；如为合法重复采样请使用 repeats "
                            "或设置不同目标/模型参数（未生成可启动计划）。")
                        continue
                    seen_plan_exec_identities[exec_key] = task_id
                    preflight: dict[str, Any]
                    try:
                        ok, check_errors, meta = bridge.validate_start_payload(
                            dict(payload_for_task, aup_confirm_token="__batch_preflight__"),
                            runs_dir)
                        preflight = {
                            "ok": bool(ok), "errors": [str(e) for e in (check_errors or [])],
                            "warnings": list(meta.get("warnings") or []),
                            "framework": meta.get("framework") or "",
                            "model": meta.get("model") or payload_for_task.get("model") or "",
                            "model_mode": meta.get("model_mode") or mode,
                            "aup": meta.get("aup") or {},
                        }
                    except Exception as exc:  # noqa: BLE001
                        preflight = {"ok": False, "errors": [_safe_text(exc, 300)], "warnings": [],
                                     "framework": "", "model": payload_for_task.get("model") or "",
                                     "model_mode": mode, "aup": {}}
                    if model["kind"] == "aup_catalog":
                        preflight["ok"] = False
                        preflight["errors"] = list(dict.fromkeys([
                            *preflight["errors"],
                            f"模型目录条目 {model['catalog_model_id']} 处于待真实云端验证状态（未登记固定 revision/model_id）；"
                            "请先在“云端模型管理”完成下载与真实 GPU 加载验证后使用已登记模型 ID 配置任务。"]))
                        preflight["catalog_pending_validation"] = True
                    prior = next((entry for entry in _execution_owners(existing_index_bundle, idem_key, exec_key)
                                  if entry.get("status") == "succeeded"), None)
                    is_duplicate = (not allow_duplicate) and prior is not None
                    if is_duplicate:
                        duplicates.append({"task_id": task_id, "idempotency_key": idem_key,
                                           "existing": prior})
                    tasks.append({
                        "task_id": task_id, "task_index": index,
                        "idempotency_key": idem_key,
                        "execution_dedupe_key": exec_key,
                        "project_dir": pp["project_dir"], "project_id": pp["project_id"],
                        "project_name": pp["project_name"], "scale": pp["scale"],
                        "effective_loc": pp["effective_loc"],
                        "task_plan_task_id": task_plan_entry.get("task_id"),
                        "target_kind": task_plan_entry.get("target_kind"),
                        "target": task_plan_entry.get("target"),
                        "symbol": task_plan_entry.get("symbol"),
                        "target_unit": copy.deepcopy(target_unit),
                        "target_selection": target_selection,
                        "focus_files": focus, "context_files": context_files,
                        "estimated_input_tokens": task_plan_entry.get("estimated_input_tokens"),
                        "estimated_output_tokens": task_plan_entry.get("estimated_output_tokens"),
                        "resolved_max_new_tokens": resolved_tokens,
                        "parameter_resolution": parameter_resolution,
                        "context_budget_tokens": target_unit["budget_tokens"],
                        "source_fingerprint": source_fp,
                        "effective_config_sha256": config_sha,
                        "plan_fingerprint": plan_fp,
                        "model_label": model_label, "model_kind": model["kind"],
                        "model_identity": _canonical_hash(_model_effective_identity_material(model, task_defaults)),
                        "model_mode": mode, "model": payload_for_task.get("model") or "",
                        "model_id": payload_for_task.get("aup_model_id") or "",
                        "model_binding": model_binding,
                        "model_manifest_digest": str(payload_for_task.get("aup_model_manifest_digest") or ""),
                        "repeat_index": rep + 1,
                        "variant": variant,
                        "requires_cloud_authorization": bool(model.get("requires_cloud_authorization")),
                        "aup_max_credits_upper_bound": (float(model_payload.get("aup_max_credits") or 0)
                                                        if mode == "aup" else 0.0),
                        "preflight": preflight, "duplicate": is_duplicate,
                        "payload": payload_for_task,
                    })
    if errors:
        return {"ok": False, "schema_version": SCHEMA_VERSION, "errors": errors,
                "warnings": warnings, "tasks": [], "task_count": 0}
    pending = [t for t in tasks if not t.get("duplicate")]
    aup_tasks = [t for t in pending if t["model_mode"] == "aup"]
    session_plan: dict[str, Any] | None = None
    estimation_profile: dict[str, Any] | None = None
    session_blocked_count = 0
    if execution_mode == "gpu_session_batch":
        try:
            estimation_profile = _gs.normalize_estimation_profile(payload.get("estimation_profile"))
        except ValueError as exc:
            return {"ok": False, "schema_version": SCHEMA_VERSION,
                    "errors": [f"共享 GPU 会话配置无效：{exc}"], "warnings": warnings,
                    "tasks": [], "task_count": 0}
        estimate_cache: dict[str, dict[str, Any]] = {}

        def _estimate_cb(task: Mapping[str, Any]) -> dict[str, Any]:
            tid = str(task.get("task_id"))
            if tid not in estimate_cache:
                payload_t = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
                estimate_cache[tid] = bridge.estimate_aup_prompt_stats(
                    dict(payload_t), str(payload_t.get("runs_dir") or ""))
            return estimate_cache[tid]

        session_plan = _gs.plan_gpu_sessions(
            pending, limits=session_limits, budget_max_credits_total=max_credits_total,
            estimate_callback=_estimate_cb, profile_raw=estimation_profile)
        session_blocked_count = _apply_session_plan(tasks, session_plan)
        aup_upper_sum = round(float(session_plan.get("total_upper_bound_credits") or 0.0), 3)
        if aup_tasks:
            warnings.append(
                f"计划包含 {len(aup_tasks)} 个 AUP 云端逻辑任务，执行模式 gpu_session_batch（单次 GPU 会话多目标批量推理）："
                f"规划 {session_plan.get('session_count')} 个候选会话（可执行 {session_plan.get('planned_session_count')} 个）、"
                f"{session_plan.get('total_request_count')} 条独立请求；预计 GPU 启动 {session_plan.get('estimated_launch_count')} 次、"
                f"模型加载 {session_plan.get('estimated_model_load_count')} 次；按会话计算的积分上界合计 {aup_upper_sum} 积分"
                f"（独立模式按任务累计为 {session_plan.get('independent_mode_upper_bound_credits')}，差额 "
                f"{session_plan.get('estimated_saved_upper_bound_credits')} 为估算节省，不是实际节省金额）；"
                "真实执行必须显式 aup_authorized=true 且设置 budget.max_credits_total；当前仅计划，不会启动云服务器。")
            if max_credits_total is not None and aup_upper_sum > max_credits_total:
                warnings.append(
                    f"会话积分上界合计 {aup_upper_sum} 超过总预算 {max_credits_total}：超出部分的会话将被阻塞"
                    "（不会擅自启动未经授权的 GPU 会话；目标保留不截断）。")
        for w in session_plan.get("warnings") or []:
            warnings.append(str(w))
        if session_blocked_count:
            warnings.append(
                f"{session_blocked_count} 个 AUP 任务因会话兼容性/请求数上限/上下文容量/预算/启动次数限制被标记阻塞"
                "（显式保留在计划中，不会静默截断或改变执行方式）。")
    else:
        # v3.5.5 问题四（独立模式同源入口）：逐 AUP 任务核对完整提示词输入 + 输出上限 vs 模型实际上下文预算；
        # 未通过者标记 preflight 失败（不静默截断、不启动付费 GPU），执行前 worker/preflight 会再次复核。
        independent_capacity_blocked = 0
        for t in aup_tasks:
            if t.get("duplicate") or t.get("model_kind") == "aup_catalog":
                continue
            if not (t.get("preflight") or {}).get("ok"):
                continue
            payload_t = t.get("payload") if isinstance(t.get("payload"), Mapping) else {}
            try:
                cap = bridge.check_aup_context_capacity(dict(payload_t), str(payload_t.get("runs_dir") or ""))
            except Exception as exc:  # noqa: BLE001
                cap = {"ok": False, "status": "blocked", "code": "context_capacity_check_failed",
                       "errors": [f"{type(exc).__name__}: {exc}"], "requests": {}}
            t["context_capacity"] = _capacity_public_view(cap)
            if not cap.get("ok"):
                independent_capacity_blocked += 1
                t["preflight"] = dict(t.get("preflight") or {})
                t["preflight"]["ok"] = False
                t["preflight"]["context_capacity_failed"] = True
                t["preflight"]["errors"] = list(dict.fromkeys([
                    *(t["preflight"].get("errors") or []),
                    *["上下文容量预检未通过：" + str(e) for e in (cap.get("errors") or ["未知原因"])[:4]],
                ]))
        if independent_capacity_blocked:
            warnings.append(
                f"{independent_capacity_blocked} 个 AUP 任务未通过上下文容量预检（完整提示词输入 + 输出上限 vs 模型实际 "
                "max_total_tokens）：已在计划阶段阻塞（不会启动云端 GPU；不会静默截断源码/提示词/测试内容）。")
        aup_upper_sum = round(sum(float(t.get("aup_max_credits_upper_bound") or 0.0) for t in aup_tasks), 3)
        if aup_tasks:
            warnings.append(
                f"计划包含 {len(aup_tasks)} 个 AUP 云端任务：真实执行必须显式 aup_authorized=true 且设置 budget.max_credits_total；"
                f"按每任务积分上限保守合计上界 {aup_upper_sum} 积分（未结算上界，不等于实际扣费；当前仅计划，不会启动云服务器）。")
            if max_credits_total is not None and aup_upper_sum > max_credits_total:
                warnings.append(
                    f"AUP 任务积分上限合计 {aup_upper_sum} 超过总预算 {max_credits_total}；执行时超出预算的任务将被拒绝（不会启动云端实例）。")
    blocked = [t for t in pending if not (t.get("preflight") or {}).get("ok")]
    if blocked:
        warnings.append(f"{len(blocked)} 个任务未通过执行前检查；执行时会被标记 blocked（不会调用模型/云端）。")
    plan = {
        "schema_version": SCHEMA_VERSION, "plan_id": f"plan-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        "created_at": _now(), "ok": True, "errors": [], "warnings": list(dict.fromkeys(warnings)),
        "plan_only": True, "no_cloud_started": True,
        "execution_mode": execution_mode,
        **({"session_limits": session_limits, "estimation_profile": estimation_profile,
            "gpu_session_plan": session_plan, "session_blocked_count": session_blocked_count}
           if execution_mode == "gpu_session_batch" else {}),
        "projects": [{k: v for k, v in pp.items() if k != "task_plan"} for pp in project_plans],
        "models": [{"label": m["label"], "kind": m["kind"], "model_label": m["model_label"],
                    "model_mode": m["payload"].get("model_mode"), "model": m["payload"].get("model"),
                    "model_id": m["payload"].get("aup_model_id") or "",
                    "model_revision": m["payload"].get("aup_model_revision") or "",
                    "model_dtype": m["payload"].get("aup_dtype") or "",
                    "model_manifest_digest": m["payload"].get("aup_model_manifest_digest") or "",
                    "model_binding": m.get("registry_binding") or None}
                   for m in model_specs],
        "repeats": repeats, "budget": {"max_credits_total": max_credits_total, "max_tasks": max_tasks,
                                       "aup_upper_bound_sum": aup_upper_sum,
                                       "independent_mode_upper_bound_sum": (
                                           round(sum(float(t.get("aup_max_credits_upper_bound") or 0.0)
                                                     for t in aup_tasks), 3)
                                           if execution_mode == "gpu_session_batch" else None),
                                       "credit_note": ("AUP 积分上限合计为未结算上界，不是实际费用；费率/余额以云端只读预检为准。"
                                                       if execution_mode != "gpu_session_batch" else
                                                       "gpu_session_batch 模式下 aup_upper_bound_sum 按实际计划的 GPU 会话上界计算"
                                                       "（同一会话多条请求只计一次上界），independent_mode_upper_bound_sum 为独立模式对照；"
                                                       "两者均为未结算上界，不是实际费用。")},
        "task_count": len(tasks), "tasks": tasks,
        "duplicate_count": len(duplicates), "duplicates": duplicates,
        "blocked_count": session_blocked_count + sum(not t.get("session_blocked") for t in blocked),
        "session_blocked_count": session_blocked_count,
        "aup_task_count": sum(t["model_mode"] == "aup" for t in tasks),
        # task_matrix 保持历史四字段结构（兼容既有调用方/回归）；去重前后模型明细见 model_dedup。
        "task_matrix": {"projects": len(project_plans), "models": len(model_specs),
                        "repeats": repeats, "total": len(tasks)},
        "model_dedup": model_dedup_info,
    }
    if _preview:
        plan["_model_key"] = next(iter(seen_model_identities))
    return plan


def _store_plan(plan: Mapping[str, Any]) -> str:
    plan_id = str(plan.get("plan_id") or f"plan-{uuid.uuid4().hex[:10]}")
    directory = batch_root() / "plans"
    directory.mkdir(parents=True, exist_ok=True)
    _write_json(directory / f"{plan_id}.json", plan)
    return plan_id


_PLAN_ID_RE = re.compile(r"^plan-[A-Za-z0-9_-]{1,80}$")


def _verify_batch_store(payload: Mapping[str, Any]) -> None:
    """Recheck the managed destination without accepting an explicit override."""
    project = str(payload.get("project_dir") or "")
    try:
        expected = backend_config.project_runs_dir(project, create=False)
    except (OSError, ValueError) as exc:
        raise ValueError("无法核实项目运行目录归属，请重新规划。") from exc
    if not project or Path(str(payload.get("runs_dir") or "")) != expected:
        raise ValueError("项目运行目录与受管目录不一致，请重新规划。")


def _sanitize_start_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """服务端重新派生执行计划的关键安全字段，不信任客户端提供的 model_mode/重复标记/预算上界/preflight。"""
    if not isinstance(plan, Mapping) or not isinstance(plan.get("tasks"), list) or not plan["tasks"]:
        raise ValueError("批量计划结构非法或没有任务。")
    from utt import aup_settings as aset
    from utt import gpu_session as _gs_mod
    mode = _gs_mod.normalize_execution_mode(plan.get("execution_mode"))
    limits = _gs_mod.normalize_session_limits(plan.get("session_limits")) if mode == "gpu_session_batch" else None
    sanitized_tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_exec_identities: dict[str, str] = {}
    for index, raw_task in enumerate(plan["tasks"]):
        if not isinstance(raw_task, Mapping):
            raise ValueError(f"tasks[{index}] 须为对象。")
        payload_nested = raw_task.get("payload")
        if not isinstance(payload_nested, Mapping):
            raise ValueError(f"tasks[{index}] 缺少 payload 对象。")
        nested_mode = str(payload_nested.get("model_mode") or "").strip().lower()
        if nested_mode not in {"local", "api", "aup"}:
            raise ValueError(f"tasks[{index}] payload.model_mode 非法：{nested_mode!r}")
        outer_mode = str(raw_task.get("model_mode") or "").strip().lower()
        if outer_mode and outer_mode != nested_mode:
            raise ValueError(f"tasks[{index}] 声明的 model_mode={outer_mode!r} 与 payload.model_mode={nested_mode!r} 不一致，拒绝启动。")
        task = dict(raw_task)
        task["payload"] = copy.deepcopy(dict(payload_nested))
        task["payload"].pop("_approved_requests", None)
        task["model_mode"] = nested_mode
        task["requires_cloud_authorization"] = nested_mode == "aup"
        _verify_batch_store(task["payload"])
        if nested_mode == "aup":
            _apply_session_limits(task["payload"], limits)
            if "max_prompt_chars" in payload_nested:
                _positive_int(payload_nested["max_prompt_chars"], "max_prompt_chars", 2**53 - 1)
            # Rebuild the timing input from the server. Never trust a submitted reserve.
            try:
                snapshot = _batch_registry_snapshot(payload_nested)
            except Exception as exc:
                raise ValueError("无法复核模型登记限制，请重新规划。") from exc
            binding = dict(task.get("model_binding") or {}) if isinstance(task.get("model_binding"), Mapping) else {}
            binding["startup_reserve_seconds"] = snapshot.get("startup_reserve_seconds")
            task["model_binding"] = binding
            raw_upper = task["payload"].get("aup_max_credits", aset.DEFAULT_MAX_CREDITS)
            if not _is_finite_number(raw_upper) or float(raw_upper) <= 0 \
                    or float(raw_upper) > float(aset.MAX_CREDIT_VALUE):
                raise ValueError(f"tasks[{index}] AUP 单任务积分上限须为有效正数。")
            task["aup_max_credits_upper_bound"] = float(raw_upper)
        else:
            task["aup_max_credits_upper_bound"] = 0.0
        task_id = str(task.get("task_id") or "").strip()
        if not task_id or task_id in seen_ids or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", task_id):
            raise ValueError(f"tasks[{index}] task_id 缺失、重复或含非法字符。")
        seen_ids.add(task_id)
        repeat_index = task.get("repeat_index", 1)
        if type(repeat_index) is not int or isinstance(repeat_index, bool) \
                or not (1 <= repeat_index <= DEFAULT_MAX_REPEATS):
            raise ValueError(
                f"tasks[{index}] repeat_index 非法：须为 1..{DEFAULT_MAX_REPEATS} 的整数；"
                "合法重复采样由计划 repeats 产生独立重复序号。")
        task["repeat_index"] = repeat_index
        # 不信任客户端提交的 duplicate 标记：是否跳过/阻断仅由服务端权威索引与批次状态决定
        task["duplicate"] = False
        key = str(task.get("idempotency_key") or "").strip().lower()
        try:
            # 不信任客户端提交的指纹字段：按当前项目源码/测试基线/有效配置由服务端重新计算
            derived = _compute_task_fingerprint(task)
            server_fp = str(derived.get("combined_sha256") or "")
        except Exception as exc:
            raise ValueError(f"tasks[{index}] 源码指纹复核失败，请检查项目与文件范围并重新规划。") from exc
        if not server_fp:
            raise ValueError("缺少有效源码指纹。")
        if not task.get("source_fingerprint") and not task.get("plan_fingerprint"):
            # Preserve compatibility with hand-written plans but pin their
            # current contents for subsequent worker and resume checks.
            task["source_fingerprint"] = derived["source_fingerprint"]
            task["effective_config_sha256"] = derived["effective_config_sha256"]
            task["plan_fingerprint"] = server_fp
        exec_key = _execution_dedupe_key(task, server_fingerprint=server_fp)
        task["idempotency_key"] = key if re.fullmatch(r"[0-9a-f]{32,64}", key) else _canonical_hash(
            {"execution_key": exec_key})
        if exec_key in seen_exec_identities:
            raise ValueError(
                f"计划内存在重复执行身份：tasks[{index}]（task_id={task_id}）与 "
                f"{seen_exec_identities[exec_key]} 的项目内容指纹、测试目标、模型有效配置、有效参数、"
                "上下文/需求与重复序号完全相同；拒绝启动重复任务。同一模型重复添加已合并，"
                "合法重复采样请使用计划 repeats 生成独立重复序号（未创建批次、未调用任何模型或云端）。")
        seen_exec_identities[exec_key] = task_id
        task["execution_dedupe_key"] = exec_key
        # 计划中的执行前检查结论仅作展示；执行前一律重新做真实预检（worker 内 validate_start_payload）
        task.pop("preflight", None)
        sanitized_tasks.append(task)
    out = dict(plan)
    out["tasks"] = sanitized_tasks
    out["execution_mode"] = mode
    out["ok"] = True
    return out


_BATCH_ID_RE = re.compile(r"^batch-[A-Za-z0-9_-]{1,80}$")


def _token_key(batch_id: str, task_id: str) -> tuple[str, str]:
    return (str(batch_id), str(task_id))


def _execution_dedupe_key(task: Mapping[str, Any], *, server_fingerprint: str = "") -> str:
    """服务端派生的执行去重键（不信任客户端 idempotency_key/task_id/指纹字段）。

    由实际执行载荷、目标/项目/重复序号与服务端按当前源码/配置重新计算得到的指纹派生：
    - 即使客户端篡改幂等键、任务 ID 或剥离计划指纹，同一源码/配置/载荷仍映射到同一去重键；
    - 源码/测试基线/有效配置真实变化时（服务端重新计算指纹不同）视为新的执行任务，不误跳过。
    """
    payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}

    def _payload_or_task(pkey: str, tkey: str, default: Any = None) -> Any:
        # 以 worker 实际执行的 payload 为准，回退到任务顶层字段
        if pkey in payload and payload.get(pkey) is not None:
            return payload.get(pkey)
        val = task.get(tkey)
        return default if val is None else val

    raw_focus = _payload_or_task("focus_files", "focus_files", []) or []
    raw_context = _payload_or_task("context_files", "context_files", []) or []
    focus = sorted(str(x) for x in raw_focus) if isinstance(raw_focus, (list, tuple, set)) else []
    context = sorted(str(x) for x in raw_context) if isinstance(raw_context, (list, tuple, set)) else []
    eff_target = _payload_or_task("target_unit", "target_unit", {})
    eff_target = eff_target if isinstance(eff_target, Mapping) else {}
    return _canonical_hash({
        "schema": (_EXECUTION_KEY_SCHEMA if str(payload.get("model_mode") or "").strip().lower() == "aup"
                   else _PREVIOUS_EXECUTION_KEY_SCHEMA),
        "schema_version": SCHEMA_VERSION,
        "effective_config": _task_config_fingerprint_material(payload, eff_target),
        "project_dir": str(_payload_or_task("project_dir", "project_dir", "") or ""),
        "focus_files": focus,
        "context_files": context,
        "repeat_index": task.get("repeat_index") or payload.get("repeat_index") or 1,
        "server_source_config_fingerprint": str(server_fingerprint or ""),
    })


def _saved_execution_key(task: Mapping[str, Any], plan: Mapping[str, Any]) -> str:
    """Use the source at admission, including when looking up an older key schema."""
    from utt import gpu_session
    payload = dict(task["payload"])
    if plan.get("execution_mode") == "gpu_session_batch":
        _apply_session_limits(payload, gpu_session.normalize_session_limits(plan.get("session_limits")))
    source = task["source_fingerprint"]["combined_sha256"]
    if not source:
        raise ValueError("缺少已保存的源码指纹。")
    config_sha = _task_config_fingerprint_sha(payload, task.get("target_unit") or payload.get("target_unit"))
    return _execution_dedupe_key(dict(task, payload=payload),
                                 server_fingerprint=_combined_task_fingerprint(source, config_sha))


def _execution_owners(bundle: Mapping[str, Any], key: str, exec_key: str) -> list[Mapping[str, Any]]:
    index = bundle.get("index") or {}
    entries = [(index.get("keys") or {}).get(key), (index.get("execution_keys") or {}).get(exec_key),
               (bundle.get("successful_keys") or {}).get(key),
               (bundle.get("successful_execution_keys") or {}).get(exec_key),
               *((bundle.get("active_keys") or {}).get(key) or []),
               *((bundle.get("active_execution_keys") or {}).get(exec_key) or []),
               *((bundle.get("legacy_execution_keys") or {}).get(exec_key) or [])]
    owners = {}
    for entry in entries:
        if isinstance(entry, Mapping) and entry:
            owners.setdefault((entry.get("batch_id"), entry.get("task_id")), entry)
    return list(owners.values())


def _key_state_effective(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """判定幂等键当前状态（幂等索引 + 所属批次 state/账本交叉核对）。

    状态：free / succeeded / in_flight / unresolved_budget / interrupted / terminal_retryable。
    - in_flight / unresolved_budget / interrupted 视为阻断重复提交（无论 allow_duplicate）。
    - succeeded 在 allow_duplicate=false 时跳过、true 时允许显式重跑。
    - terminal_retryable（失败/取消/阻塞且无未结算预算）允许重新提交。
    """
    if not isinstance(entry, Mapping):
        return {"state": "free", "blocking": False, "skip": False, "existing": None}
    bid = str(entry.get("batch_id") or "")
    tid = str(entry.get("task_id") or "")
    stored = str(entry.get("status") or "")
    base = {"batch_id": bid, "task_id": tid, "stored_status": stored,
            "updated_at": entry.get("updated_at") or "", "existing": dict(entry)}
    if bid and _BATCH_ID_RE.fullmatch(bid):
        directory = batch_root() / bid
        state_path = directory / "state.json"
        if state_path.is_file():
            state = _read_json(state_path)
            if not isinstance(state, dict):
                return {**base, "state": "unresolved_budget", "blocking": True,
                        "reason": "owning_batch_state_unreadable"}
            thread = _BATCH_THREADS.get(bid)
            worker_alive = bool(thread is not None and thread.is_alive())
            if worker_alive:
                return {**base, "state": "in_flight", "blocking": True,
                        "reason": "owning_batch_worker_alive", "batch_status": state.get("status")}
            view = _ledger_state_view(directory, state)
            active = (view.get("unresolved_owners") or {}).get(tid) or []
            task = (state.get("tasks") or {}).get(tid) if isinstance(state.get("tasks"), dict) else None
            task_status_text = str(task.get("status") or "") if isinstance(task, dict) else ""
            if view.get("inconsistent") or active:
                return {**base, "state": "unresolved_budget", "blocking": True,
                        "reason": "budget_inconsistent" if view.get("inconsistent") else "unresolved_budget_attempt",
                        "budget_issues": list(view.get("issues") or [])[:10],
                        "unresolved_attempts": [a.get("attempt_id") for a in active],
                        "task_status": task_status_text,
                        "batch_status": state.get("status")}
            if isinstance(task, dict):
                tstatus = str(task.get("status") or "")
                if tstatus in {"pending", "running", "cancelling"}:
                    return {**base, "state": "in_flight", "blocking": True,
                            "reason": f"existing_task_{tstatus}", "task_status": tstatus,
                            "batch_status": state.get("status")}
                if tstatus == "interrupted":
                    return {**base, "state": "interrupted", "blocking": True,
                            "reason": "existing_task_interrupted_unverified", "task_status": tstatus,
                            "batch_status": state.get("status")}
                if tstatus == "succeeded":
                    return {**base, "state": "succeeded", "blocking": False, "skip": True,
                            "task_status": tstatus, "batch_status": state.get("status")}
                if tstatus in {"failed", "cancelled", "blocked", "skipped_duplicate"}:
                    return {**base, "state": "terminal_retryable", "blocking": False, "skip": False,
                            "task_status": tstatus, "batch_status": state.get("status")}
            if state.get("status") in {"queued", "running"} and not worker_alive:
                return {**base, "state": "interrupted", "blocking": True,
                        "reason": "owning_batch_stale_running", "batch_status": state.get("status")}
        elif not directory.is_dir():
            pass  # 所属批次目录不存在：退回索引状态并保守处理
    budget_unresolved_flag = bool(entry.get("budget_unresolved"))
    if stored == "succeeded" and not budget_unresolved_flag:
        return {**base, "state": "succeeded", "blocking": False, "skip": True}
    if stored in {"pending", "running", "queued", "cancelling"}:
        return {**base, "state": "in_flight", "blocking": True, "reason": f"index_status_{stored}"}
    if stored == "interrupted" or budget_unresolved_flag:
        return {**base, "state": "unresolved_budget", "blocking": True,
                "reason": "index_unresolved_budget_or_interrupted"}
    return {**base, "state": "terminal_retryable", "blocking": False, "skip": False}


def _paid_owner_conflict(state: Mapping[str, Any], plan: Mapping[str, Any],
                         task_defs: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Caller holds _BATCH_LOCK through the corresponding enqueue or reserve."""
    bundle = _load_index_checked()
    if bundle.get("paid_dispatch_blocked") or bundle.get("recovery_write_failed"):
        return {"ok": False, "index_protection_blocked": True, "reason": "index_protection_blocked",
                "errors": ["无法核实全局幂等索引，拒绝再次预留或启动付费任务。"]}
    seen = set()
    for task in task_defs:
        tid = task.get("task_id")
        saved = state["tasks"].get(tid) or {}
        key = saved.get("idempotency_key")
        try:
            exec_key = _saved_execution_key(task, plan)
        except (KeyError, TypeError, ValueError, AttributeError):
            exec_key = ""
        if (not key or key != task.get("idempotency_key") or not exec_key
                or (state.get("execution_key_schema") == _EXECUTION_KEY_SCHEMA
                    and saved.get("execution_key") != exec_key)):
            return {"ok": False, "reason": "execution_identity_unavailable",
                    "errors": ["无法核实原计划的付费执行身份，请重新规划。"]}
        if exec_key in seen:
            return {"ok": False, "duplicate_blocked": True, "reason": "duplicate_execution",
                    "errors": ["当前批次存在重复的付费执行身份，请重新规划。"]}
        seen.add(exec_key)
        for owner in _execution_owners(bundle, key, exec_key):
            if owner.get("batch_id") == state["batch_id"] and owner.get("task_id") == tid:
                continue
            info = _key_state_effective(owner)
            if info.get("blocking") or (info.get("skip") and state.get("allow_duplicate") is not True):
                return {"ok": False, "duplicate_blocked": True, "reason": "duplicate_execution",
                        "duplicate_of": [info], "errors": [
                            f"相同执行任务已由批次 {info.get('batch_id')} 占用或已完成"
                            f"（{info.get('state')}），拒绝重复预留和派发。"]}
    return None


def start_batch(payload: Mapping[str, Any]) -> dict[str, Any]:
    """创建并启动批量验证（顺序执行，失败隔离，可取消/停止/续跑）。

    P1-B：幂等检查与占位登记（index 写入）在批次目录/状态/线程创建之前原子完成；
    在途、未结算、中断未核对、等待人工对账的相同任务拒绝重复提交（allow_duplicate 不可绕过）；
    已成功任务在未允许重复时跳过；合法重复采样由 plan 的 repeats 产生不同 idempotency_key。
    """
    payload = dict(payload or {})
    # P0-02：严格布尔校验必须在任何计划处理/目录创建/预检/执行之前完成（拒绝时零副作用）
    try:
        aup_authorized = _strict_bool(payload, "aup_authorized", False)
        allow_duplicate = _strict_bool(payload, "allow_duplicate", False)
    except ValueError as exc:
        return {"ok": False, "errors": [str(exc)]}
    plan = payload.get("plan") if isinstance(payload.get("plan"), Mapping) else None
    if plan is None and payload.get("plan_id"):
        plan_id = str(payload.get("plan_id") or "").strip()
        if not _PLAN_ID_RE.fullmatch(plan_id):
            return {"ok": False, "errors": ["plan_id 格式非法（仅允许 plan-[A-Za-z0-9_-]{1,80}）。"]}
        plans_root = (batch_root() / "plans").resolve()
        plan_path = (plans_root / f"{plan_id}.json").resolve()
        if plans_root not in plan_path.parents:
            return {"ok": False, "errors": ["plan_id 路径越界，拒绝读取。"]}
        plan = _read_json(plan_path)
        if not isinstance(plan, dict):
            return {"ok": False, "errors": [f"找不到批量计划 {plan_id}。"]}
    if plan is None:
        plan = plan_batch(payload)
    if isinstance(plan, Mapping):
        if plan.get("preview_only"):
            return {"ok": False, "errors": ["矩阵结果仅供预览，不能直接执行。"]}
        if isinstance(plan.get("tasks"), list) and len(plan["tasks"]) > DEFAULT_MAX_TASKS:
            return {"ok": False, "errors": [f"单份计划的任务数超过执行上限 {DEFAULT_MAX_TASKS}。"]}
    if not isinstance(plan, dict) or not plan.get("ok") or not plan.get("tasks"):
        return {"ok": False, "errors": list((plan or {}).get("errors") or ["批量计划无效或没有任务。"]),
                "warnings": list((plan or {}).get("warnings") or [])}
    try:
        plan = _sanitize_start_plan(plan)
    except ValueError as exc:
        return {"ok": False, "errors": [f"批量计划校验失败：{exc}"]}
    from utt import gpu_session as _gs_mod
    plan_execution_mode = str(plan.get("execution_mode") or "independent")
    if payload.get("execution_mode") is not None:
        try:
            req_mode = _gs_mod.normalize_execution_mode(payload.get("execution_mode"))
        except ValueError as exc:
            return {"ok": False, "errors": [str(exc)]}
        if req_mode != plan_execution_mode:
            return {"ok": False, "errors": [
                f"execution_mode 与计划不一致（请求 {req_mode}，计划 {plan_execution_mode}）；"
                "拒绝启动，不静默改变执行方式。"]}
    # P1-05：启动前复核源码/有效配置指纹，旧计划不得冒用新源码
    for task in plan["tasks"]:
        freshness = _verify_task_plan_freshness(task)
        if freshness.get("checked") and not freshness.get("ok"):
            return {"ok": False, "errors": [
                f"计划已过期（{freshness.get('reason') or 'stale_plan_source_changed'}）："
                f"任务 {task.get('task_id')} 的被测源码、依赖、测试基线或有效生成配置在生成计划后已发生变化；"
                "请重新生成批量计划后再启动（未创建批次，未执行任何模型/云端调用）。"]}
    requested_budget = (payload.get("budget") if isinstance(payload.get("budget"), Mapping) else {})
    plan_budget = plan.get("budget") if isinstance(plan.get("budget"), Mapping) else {}
    max_credits_total = requested_budget.get("max_credits_total", plan_budget.get("max_credits_total"))
    if max_credits_total is not None:
        if not _is_finite_number(max_credits_total) or float(max_credits_total) <= 0:
            return {"ok": False, "errors": ["budget.max_credits_total 须为正的有限数字。"]}
        max_credits_total = float(max_credits_total)
    # 任何可能实际执行的 AUP 任务（含 allow_duplicate 强制重跑的重复任务）都必须显式授权与预算上限
    aup_tasks = [t for t in plan["tasks"]
                 if t["model_mode"] == "aup" and not (bool(t.get("duplicate")) and not allow_duplicate)]
    if aup_tasks and not aup_authorized:
        return {"ok": False, "errors": [
            "批量计划包含 AUP 云端任务：必须显式 aup_authorized=true 并确认总积分预算后才允许执行（当前未执行任何云端调用）。"]}
    if aup_tasks and max_credits_total is None:
        return {"ok": False, "errors": [
            "批量计划包含 AUP 云端任务：必须设置 budget.max_credits_total 总积分预算上限（按每任务未结算上界累计检查）。"]}
    session_limits_start: dict[str, Any] | None = None
    session_plan_start: dict[str, Any] | None = None
    estimation_profile_start: dict[str, Any] | None = None
    if plan_execution_mode == "gpu_session_batch":
        from . import runner_bridge as _bridge_mod
        try:
            session_limits_start = _gs_mod.normalize_session_limits(
                plan.get("session_limits") if plan.get("session_limits") is not None else payload.get("session_limits"))
            estimation_profile_start = _gs_mod.normalize_estimation_profile(
                plan.get("estimation_profile") if plan.get("estimation_profile") is not None
                else payload.get("estimation_profile"))
        except ValueError as exc:
            return {"ok": False, "errors": [f"共享 GPU 会话配置非法：{exc}"]}
        start_est_cache: dict[str, dict[str, Any]] = {}

        def _start_estimate(task: Mapping[str, Any]) -> dict[str, Any]:
            tid = str(task.get("task_id"))
            if tid not in start_est_cache:
                p = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
                start_est_cache[tid] = _bridge_mod.estimate_aup_prompt_stats(
                    dict(p), str(p.get("runs_dir") or ""))
            return start_est_cache[tid]

        # Session groups and request numbers can change. Bind the authorization
        # to each logical task and its local request before regrouping.
        previous = plan.get("gpu_session_plan") or {}
        if not isinstance(previous, Mapping) or not isinstance(previous.get("sessions"), list):
            return {"ok": False, "errors": ["共享会话计划无效，请重新规划。"]}
        if previous.get("limits") is not None and previous["limits"] != session_limits_start:
            return {"ok": False, "errors": ["共享会话资源限制与原计划不一致，请重新规划。"]}
        for cap in (plan_budget.get("max_credits_total"), previous.get("total_budget")):
            if cap is not None:
                if not _is_finite_number(cap) or cap <= 0:
                    return {"ok": False, "errors": ["共享会话原计划积分上限无效，请重新规划。"]}
                if max_credits_total is not None:
                    max_credits_total = min(max_credits_total, float(cap))
        original_requests = {}
        for sess in previous["sessions"]:
            if not isinstance(sess, Mapping) or not isinstance(sess.get("requests"), list):
                return {"ok": False, "errors": ["共享会话条目无效，请重新规划。"]}
            for req in sess.get("requests") or []:
                if not isinstance(req, Mapping):
                    return {"ok": False, "errors": ["共享请求无效，请重新规划。"]}
                tid, rid = req.get("task_id"), req.get("local_request_id")
                if not isinstance(tid, str) or not isinstance(rid, str) or (tid, rid) in original_requests:
                    return {"ok": False, "errors": ["共享请求标识缺失或重复，请重新规划。"]}
                original_requests[(tid, rid)] = req

    with _BATCH_LOCK:
        index_bundle = _load_index_checked()
        recovery_meta = index_bundle.get("recovery") or {}
        if index_bundle.get("recovery_write_failed"):
            return {
                "ok": False, "index_recovery_write_failed": True, "index_recovery": recovery_meta,
                "errors": [
                    "全局幂等索引恢复落盘失败，已停止新批次启动："
                    + (str(index_bundle.get("recovery_error") or "")[:200] or "未知写入错误")
                    + "；恢复完成前不创建批次、不调用任何模型或云端，请修复数据目录写入后重试。"],
            }
        has_paid_tasks = any(str(t.get("model_mode") or "") == "aup" for t in plan["tasks"])
        if index_bundle.get("paid_dispatch_blocked") and has_paid_tasks:
            issue_text = "；".join((list(recovery_meta.get("manual_reasons") or [])
                                   + list(recovery_meta.get("blocking_issues") or [])
                                   + list(recovery_meta.get("repair_reasons") or []))[:12]) or "index_integrity_protected"
            return {
                "ok": False, "index_protection_blocked": True, "index_recovery": recovery_meta,
                "errors": [
                    "全局幂等索引完整性保护中，禁止新的 AUP 付费任务自动派发（未创建批次、未调用任何模型或云端）："
                    + issue_text
                    + "；请人工核对受管批次状态/账本/索引并修复损坏证据（保护文件 "
                    + (str(recovery_meta.get("protection_file") or _INDEX_PROTECTION_FILENAME))
                    + "）。本地/API 非付费任务不受此付费保护阻断。"],
            }
        index = index_bundle.get("index") or _new_empty_index()
        index_snapshot = copy.deepcopy(index)
        exec_index = index.setdefault("execution_keys", {})
        skip_tasks: dict[str, dict[str, Any]] = {}
        blocking: list[dict[str, Any]] = []
        claimed_exec_identities: dict[str, str] = {}
        for task in plan["tasks"]:
            key = str(task.get("idempotency_key") or "")
            exec_key = str(task.get("execution_dedupe_key") or "")
            if not exec_key:
                try:
                    cur_fp = str(_compute_task_fingerprint(task).get("combined_sha256") or "")
                except Exception:  # noqa: BLE001
                    cur_fp = ""
                exec_key = _execution_dedupe_key(task, server_fingerprint=cur_fp)
            task["execution_dedupe_key"] = exec_key
            # P1-A：当前批次统一执行身份占位集合；重复身份在进入历史索引/预算/派发前直接拒绝
            if exec_key in claimed_exec_identities:
                return {
                    "ok": False, "duplicate_plan_blocked": True,
                    "duplicate_in_plan": {"execution_dedupe_key": exec_key,
                                          "first_task_id": claimed_exec_identities[exec_key],
                                          "duplicate_task_id": task.get("task_id")},
                    "errors": [
                        f"计划内存在重复执行身份（任务 {claimed_exec_identities[exec_key]} 与 "
                        f"{task.get('task_id')} 的项目内容指纹、目标、模型有效配置/参数、上下文/需求与重复序号相同）；"
                        "拒绝启动当前批次（未创建批次、未调用任何模型或云端）。合法重复采样请使用 repeats "
                        "生成独立重复序号。"],
                }
            claimed_exec_identities[exec_key] = str(task.get("task_id") or "")
            candidates = _execution_owners(index_bundle, key, exec_key)
            infos = [_key_state_effective(item) for item in candidates]
            blocking_info = next((info for info in infos if info.get("blocking")), None)
            if blocking_info is not None:
                info = blocking_info
                blocking.append({"task_id": task.get("task_id"), "idempotency_key": key,
                                 "execution_dedupe_key": exec_key,
                                 "state": info.get("state"), "reason": info.get("reason") or "",
                                 "existing": info.get("existing"), "batch_id": info.get("batch_id") or "",
                                 "existing_task_id": info.get("task_id") or "",
                                 "task_status": info.get("task_status") or "",
                                 "batch_status": info.get("batch_status") or "",
                                 "unresolved_attempts": info.get("unresolved_attempts") or [],
                                 "budget_issues": info.get("budget_issues") or []})
                continue
            succeeded_info = next((info for info in infos if info.get("state") == "succeeded"), None)
            if succeeded_info is not None and not allow_duplicate:
                skip_tasks[str(task["task_id"])] = succeeded_info
        if blocking:
            details = "；".join(
                f"task={b['task_id']} key={str(b['idempotency_key'])[:12]}… 状态={b['state']}"
                f"（batch={b.get('batch_id') or '—'} task={b.get('existing_task_id') or '—'}"
                f"{('，' + str(b.get('reason'))) if b.get('reason') else ''}）"
                for b in blocking[:5])
            return {"ok": False, "duplicate_blocked": True, "duplicate_of": blocking,
                    "errors": [f"检测到相同幂等键任务已存在且不可重复执行（在途/未结算/中断/等待人工对账）：{details}；"
                               "拒绝重复提交，未创建新批次、未调用任何模型或云端。allow_duplicate=true 也不得绕过"
                               "未结算费用保护；如为合法重复采样请使用计划 repeats（独立 repeat_index/幂等键）。"]}
        for task in plan["tasks"]:
            task["duplicate"] = task["task_id"] in skip_tasks
        pending = [t for t in plan["tasks"] if not t["duplicate"]]
        plan["duplicate_count"] = len(skip_tasks)
        plan["duplicates"] = [{"task_id": tid, "idempotency_key": info["existing"].get("idempotency_key"),
                               "existing": info["existing"]} for tid, info in skip_tasks.items()]
        plan["budget"] = dict(plan_budget, max_credits_total=max_credits_total,
                              aup_upper_bound_sum=round(sum(t["aup_max_credits_upper_bound"] for t in pending), 6))
        if plan_execution_mode == "gpu_session_batch":
            # Only the authoritative, locked lookup may free capacity. Reuse the
            # planner for timing, grouping, launch limits and credit accounting.
            session_plan_start = _gs_mod.plan_gpu_sessions(
                pending, limits=session_limits_start, budget_max_credits_total=max_credits_total,
                estimate_callback=_start_estimate, profile_raw=estimation_profile_start)
            for session in session_plan_start["sessions"]:
                for req in session["requests"]:
                    key = (req["task_id"], req["local_request_id"])
                    original = original_requests.get(key, {})
                    limit = original.get("max_new_tokens")
                    if type(limit) is not int or limit != req["max_new_tokens"]:
                        return {"ok": False, "errors": ["共享请求输出预算与原计划不一致，请重新规划。"]}
                    estimate = original.get("prompt_estimate")
                    digest = estimate.get("prompt_sha256") if isinstance(estimate, Mapping) else None
                    if digest != req["prompt_estimate"].get("prompt_sha256"):
                        return {"ok": False, "errors": ["共享请求提示与原计划不一致，请重新规划。"]}
                    if any(original.get(k) != req.get(k) for k in ("target_file", "allowed_output_path")):
                        return {"ok": False, "errors": ["共享请求目标或输出路径与原计划不一致，请重新规划。"]}
            blocked_count = _apply_session_plan(plan["tasks"], session_plan_start)
            plan["session_blocked_count"] = plan["blocked_count"] = blocked_count
            plan["budget"]["aup_upper_bound_sum"] = session_plan_start["total_upper_bound_credits"]
            plan["budget"]["independent_mode_upper_bound_sum"] = session_plan_start["independent_mode_upper_bound_credits"]
            plan["preview_warnings"] = plan.get("warnings") or []
            plan["warnings"] = list(session_plan_start["warnings"])
        # v3.5.5 问题一：账号级 GPU 启动安全守卫阻塞时，拒绝创建/启动含可执行付费 AUP 任务的新批次
        # （不创建批次目录、不写幂等索引、不预检、不调用云端；非 AUP 任务批次不受影响）
        try:
            from . import gpu_launch_guard as _guard_mod
            # v3.5.5 独立审查 INDEP-01：先对账“已派发但无终态”的崩溃/重启遗留尝试（fail-closed 写守卫）
            guard_status = _guard_mod.paid_status("start_batch")
        except Exception as exc:  # noqa: BLE001 - 守卫不可读时 fail-closed
            guard_status = {"blocked": True, "entries": [],
                            "message": "GPU 启动安全守卫不可用（fail-closed）：" + f"{type(exc).__name__}: {str(exc)[:200]}",
                            "recovery_hint": ""}
        if guard_status.get("blocked"):
            _blocked_session_tids: set[str] = set()
            if isinstance(session_plan_start, dict):
                for b in session_plan_start.get("blocked_tasks") or []:
                    if isinstance(b, Mapping):
                        _blocked_session_tids.add(str(b.get("task_id")))
                for sp in session_plan_start.get("sessions") or []:
                    if isinstance(sp, Mapping) and sp.get("status") == "blocked":
                        _blocked_session_tids.update(str(x) for x in (sp.get("task_ids") or []))
            launchable_aup = [t for t in plan["tasks"] if t.get("model_mode") == "aup"
                              and str(t.get("task_id")) not in skip_tasks
                              and str(t.get("task_id")) not in _blocked_session_tids]
            if launchable_aup:
                return {
                    "ok": False, "gpu_launch_guard_blocked": True,
                    "gpu_launch_guard": {k: guard_status.get(k) for k in
                                         ("blocked", "summary", "message", "recovery_hint", "state_file",
                                          "audit_file", "entries")},
                    "errors": [
                        "账号级 GPU 启动安全守卫处于阻塞状态，拒绝创建/启动包含付费 GPU 任务的新批次"
                        "（未创建批次、未调用云端、未产生费用）："
                        + str(guard_status.get("message") or "")
                        + (" 恢复路径：" + str(guard_status.get("recovery_hint") or "")
                           if guard_status.get("recovery_hint") else "")],
                }
        batch_id = f"batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        directory = _batch_dir(batch_id)
        try:
            directory.mkdir(parents=True, exist_ok=False)
            (directory / "task_logs").mkdir(exist_ok=True)
            tasks_state: dict[str, Any] = {}
            for task in plan["tasks"]:
                tid = task["task_id"]
                is_skip = tid in skip_tasks
                prior = skip_tasks.get(tid, {}).get("existing") if is_skip else None
                tasks_state[tid] = {
                    "task_id": tid, "task_index": task.get("task_index"),
                    "idempotency_key": task.get("idempotency_key"),
                    "execution_key": task.get("execution_dedupe_key") or "",
                    "project_name": task.get("project_name"), "project_dir": task.get("project_dir"),
                    "scale": task.get("scale"), "model_label": task.get("model_label"),
                    "model_mode": task.get("model_mode"), "model": task.get("model"),
                    "model_id": task.get("model_id") or "",
                    "model_identity": task.get("model_identity") or "",
                    "focus_files": task.get("focus_files"), "repeat_index": task.get("repeat_index"),
                    "variant": task.get("variant"),
                    "target_unit": task.get("target_unit"),
                    "plan_fingerprint": task.get("plan_fingerprint") or "",
                    "parameter_resolution": task.get("parameter_resolution"),
                    "requires_cloud_authorization": bool(task.get("requires_cloud_authorization")),
                    "aup_max_credits_upper_bound": float(task.get("aup_max_credits_upper_bound") or 0.0),
                    "status": "skipped_duplicate" if is_skip else "pending",
                    "reason": ("幂等键对应的任务此前已成功执行（防重复执行）；allow_duplicate=true 可强制重跑。"
                               if is_skip else ""),
                    "duplicate_of": prior if is_skip else None,
                    "preflight": {},
                    "logs_tail": [], "started_at": None, "finished_at": None,
                    "error": "", "result": None, "metrics": None,
                    "credits_reserved_upper_bound": 0.0,
                    "budget_attempts": [],
                    "unresolved_budget_attempts": [],
                }
            state = {
                "schema_version": SCHEMA_VERSION, "batch_id": batch_id,
                "execution_key_schema": _EXECUTION_KEY_SCHEMA,
                "allow_duplicate": allow_duplicate,
                "status": "queued", "created_at": _now(), "started_at": None, "finished_at": None,
                "plan_id": plan.get("plan_id"), "repeats": plan.get("repeats"),
                "budget": {"max_credits_total": max_credits_total,
                           "credits_reserved_upper_bound": 0.0,
                           "credits_settled_actual": 0.0,
                           "credits_committed_upper_bound": 0.0,
                           "unresolved_attempts": [],
                           "ledger_file": _BUDGET_LEDGER_FILENAME,
                           "ledger_checkpoint_file": _BUDGET_CHECKPOINT_FILENAME,
                           "aup_authorized": aup_authorized,
                           "credit_note": ("credits_reserved_upper_bound 为账本中未结算/未确认未启动的 AUP 尝试预留上界之和；"
                                           "未结算不得自动释放；credits_committed_upper_bound = 未结算预留上界 + 已确认结算实际。")},
                "stop_requested": False, "active_task_id": None,
                "task_order": [t["task_id"] for t in plan["tasks"]],
                "tasks": tasks_state,
                "counts": _batch_counts(tasks_state),
            }
            if skip_tasks:
                state["duplicate_skipped_count"] = len(skip_tasks)
            if plan_execution_mode == "gpu_session_batch":
                from . import gpu_session_service
                plan["execution_mode"] = "gpu_session_batch"
                plan["session_limits"] = session_limits_start
                plan["estimation_profile"] = estimation_profile_start
                plan["gpu_session_plan"] = session_plan_start
                state["execution_mode"] = "gpu_session_batch"
                state["session_plan"] = session_plan_start
                state["active_session_id"] = None
                gpu_session_service.initialize_sessions_state(batch_id, directory, state, session_plan_start)
                for b in (session_plan_start or {}).get("blocked_tasks") or []:
                    tid = str(b.get("task_id") or "")
                    if tid in state["tasks"] and state["tasks"][tid].get("status") == "pending":
                        state["tasks"][tid].update({
                            "status": "blocked", "finished_at": _now(),
                            "reason": str(b.get("reason") or "session_task_blocked"),
                            "error": str(b.get("detail") or "该任务不能加入共享 GPU 会话。")})
                state["counts"] = _batch_counts(state["tasks"])
            _write_json(directory / "plan.json", plan)
            _write_json(directory / "state.json", state)
            for task in plan["tasks"]:
                key = str(task.get("idempotency_key") or "")
                exec_key = str(task.get("execution_dedupe_key") or "")
                tid = task["task_id"]
                if not key:
                    continue
                if tid in skip_tasks:
                    if key not in index["keys"]:
                        index["keys"][key] = {"batch_id": batch_id, "task_id": tid, "status": "skipped_duplicate",
                                              "execution_dedupe_key": exec_key}
                    if exec_key not in exec_index:
                        prior_skip = skip_tasks[tid].get("existing") or {}
                        exec_index[exec_key] = {
                            "batch_id": prior_skip.get("batch_id") or batch_id,
                            "task_id": prior_skip.get("task_id") or tid,
                            "idempotency_key": key, "execution_dedupe_key": exec_key,
                            "status": prior_skip.get("status") or "succeeded"}
                    continue
                entry = {
                    "batch_id": batch_id, "task_id": tid, "status": "pending",
                    "created_at": state["created_at"], "updated_at": _now(),
                    "repeat_index": task.get("repeat_index"), "model_label": task.get("model_label"),
                    "project_name": task.get("project_name"), "budget_unresolved": False,
                    "execution_dedupe_key": exec_key,
                }
                index["keys"][key] = dict(entry)
                exec_index[exec_key] = dict(entry)
            index["batches"][batch_id] = {"batch_id": batch_id, "created_at": state["created_at"],
                                          "status": state["status"], "task_count": len(tasks_state)}
            try:
                _save_index(index)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("幂等索引写入失败，未启动批次：" + _safe_text(exc, 200)) from exc
            _BATCH_STOP[batch_id] = False
            _BATCH_PENDING_CANCELS[batch_id] = set()
            thread = threading.Thread(target=_run_batch_worker, args=(batch_id,),
                                      name=f"v35-batch-{batch_id}", daemon=True)
            _BATCH_THREADS[batch_id] = thread
            thread.start()
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(directory, ignore_errors=True)
            try:
                _save_index(index_snapshot)
            except Exception:  # noqa: BLE001
                pass
            _BATCH_THREADS.pop(batch_id, None)
            return {"ok": False, "errors": [_safe_text(exc, 300) or "批次初始化失败，未启动执行。"]}
    result: dict[str, Any] = {"ok": True, "batch_id": batch_id, "state": get_batch(batch_id),
                              "duplicate_skipped": sorted(skip_tasks.keys())}
    if recovery_meta.get("status") not in {None, "", "fresh", "clean"}:
        result["index_recovery"] = recovery_meta
    if index_bundle.get("paid_dispatch_blocked") and not has_paid_tasks:
        result["index_protection_active"] = True
        result["warnings"] = ["全局幂等索引完整性保护中：本批次为本地/API 非付费任务已允许启动；"
                              "AUP 付费任务在人工核对/恢复前继续被阻止。"]
    return result

def _batch_counts(tasks: Mapping[str, Any]) -> dict[str, int]:
    counts = {"total": len(tasks), "pending": 0, "running": 0, "succeeded": 0, "failed": 0,
              "cancelled": 0, "blocked": 0, "skipped_duplicate": 0, "interrupted": 0}
    for item in tasks.values():
        status = str(item.get("status") or "pending")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _save_state(directory: Path, state: dict[str, Any]) -> None:
    state["counts"] = _batch_counts(state.get("tasks") or {})
    _write_json(directory / "state.json", state)


def _task_log(directory: Path, task_id: str, state: dict[str, Any], message: str) -> None:
    text = str(message or "")
    try:
        with (directory / "task_logs" / f"{task_id}.log").open("a", encoding="utf-8") as fp:
            fp.write(text + "\n")
    except OSError:
        pass
    tail = state["tasks"][task_id].setdefault("logs_tail", [])
    tail.append(text[:500])
    if len(tail) > 80:
        del tail[:-80]


def _set_task(state: dict[str, Any], task_id: str, **fields: Any) -> None:
    state["tasks"][task_id].update(fields)


def _mark_task_budget_attempt(state: dict[str, Any], task_id: str, attempt_id: str | None,
                              **fields: Any) -> None:
    if not attempt_id:
        return
    task = (state.get("tasks") or {}).get(task_id)
    if not isinstance(task, dict):
        return
    for item in task.get("budget_attempts") or []:
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id:
            item.update(fields)
            return


def _run_batch_worker(batch_id: str) -> None:
    directory = _batch_dir(batch_id)
    from utt import cancel as utt_cancel
    from . import aup_service
    from . import runner_bridge as bridge
    with _BATCH_LOCK:
        state = _read_json(directory / "state.json")
        if not isinstance(state, dict):
            return
        state["status"] = "running"
        state["started_at"] = _now()
        pre_view = _ledger_state_view(directory, state)
        if not pre_view.get("inconsistent"):
            try:
                if _recover_pending_settlements(directory, state, pre_view):
                    pre_view = _ledger_state_view(directory, state)
            except Exception:  # noqa: BLE001
                pass
        startup_view = _apply_ledger_to_state(directory, state)
        if startup_view.get("inconsistent"):
            issue_text = "；".join((startup_view.get("issues") or [])[:8])
            for tid, task in (state.get("tasks") or {}).items():
                if isinstance(task, dict) and task.get("status") == "pending":
                    _set_task(
                        state, tid, status="blocked", finished_at=_now(),
                        reason="budget_ledger_inconsistent",
                        error=("预算账本/状态一致性校验失败，拒绝自动执行；保留已有预留与历史证据，"
                               "需人工对账或核销：" + issue_text))
        _save_state(directory, state)
    try:
        plan = _read_json(directory / "plan.json") or {}
        payload_by_id = {t["task_id"]: t for t in (plan.get("tasks") or []) if isinstance(t, dict)}
        session_task_ids: set[str] = set()
        if state.get("execution_mode") == "gpu_session_batch":
            from . import gpu_session_service
            for _m in (state.get("sessions") or {}).values():
                if isinstance(_m, Mapping):
                    session_task_ids.update(str(x) for x in (_m.get("task_ids") or []))
            try:
                gpu_session_service.run_sessions_worker(batch_id, directory, state, plan)
            except Exception as exc:  # noqa: BLE001 - 会话编排异常不得阻断非 AUP 任务，也不得遗留 pending
                with _BATCH_LOCK:
                    for _m in (state.get("sessions") or {}).values():
                        if not isinstance(_m, Mapping):
                            continue
                        for _tid in _m.get("task_ids") or []:
                            _t = (state.get("tasks") or {}).get(_tid) or {}
                            if _t.get("status") in {"pending", "running"}:
                                _set_task(state, _tid, status="interrupted", finished_at=_now(),
                                          reason="session_worker_exception",
                                          error="共享 GPU 会话工作线程异常：" + _safe_text(exc, 300))
                    _save_state(directory, state)
        # v3.5.5 问题三：会话模式下非 AUP（API/本地）任务不走共享 GPU 会话，由本循环走原有独立执行通道且恰好执行一次；
        # 会话成员任务（含已成功/失败/阻塞/中断）不在此重复执行。
        independent_task_ids = [tid for tid in list(state.get("task_order") or []) if tid not in session_task_ids]
        for task_id in independent_task_ids:
            task_state = state["tasks"].get(task_id) or {}
            if task_state.get("status") != "pending":
                continue
            task_def = payload_by_id.get(task_id) or {}
            payload = copy.deepcopy(dict(task_def.get("payload") or {}))
            mode = str(payload.get("model_mode") or "").strip().lower()
            # P1-05：执行前复核计划指纹；源码/依赖/配置变化后旧计划任务必须阻塞，不得冒用新源码执行。
            if task_def:
                freshness = _verify_task_plan_freshness(task_def)
                if freshness.get("checked") and not freshness.get("ok"):
                    with _BATCH_LOCK:
                        _set_task(
                            state, task_id, status="blocked", finished_at=_now(),
                            reason=freshness.get("reason") or "stale_plan_source_changed",
                            error="计划已过期：被测源码、依赖、测试基线或有效生成配置已变化，拒绝按旧计划执行；"
                                  "请重新生成计划。")
                        _save_state(directory, state)
                    continue
            # P0-A / P1-B 防御：账本与状态一致性校验；存在任一未结算预算尝试时不得再次执行
            with _BATCH_LOCK:
                pre_view = _ledger_state_view(directory, state)
                if pre_view.get("inconsistent"):
                    _apply_ledger_to_state(directory, state)
                    _set_task(
                        state, task_id, status="blocked", finished_at=_now(),
                        reason="budget_ledger_inconsistent",
                        error=("预算账本/状态一致性校验失败，拒绝执行并保留已有预留："
                               + "；".join((pre_view.get("issues") or [])[:8])))
                    _save_state(directory, state)
                    continue
                active_for_task = pre_view["unresolved_owners"].get(task_id) or []
                if active_for_task:
                    _apply_ledger_to_state(directory, state)
                    _set_task(
                        state, task_id, status="blocked", finished_at=_now(),
                        reason="unresolved_budget_attempt",
                        error="该任务存在未结算预算尝试（已派发或未能确认未启动），预留未释放；"
                              "拒绝自动重跑，需人工核对结算或核销。")
                    _save_state(directory, state)
                    continue
            # 独立审计修复：不信任计划阶段或客户端提交的 preflight 结论，worker 执行每个任务前一律重新做真实配置校验。
            try:
                _verify_batch_store(payload)
                fresh_ok, fresh_errors, _fresh_meta = bridge.validate_start_payload(
                    dict(payload), str(payload.get("runs_dir") or ""))
            except Exception as exc:  # noqa: BLE001
                fresh_ok, fresh_errors = False, [f"{type(exc).__name__}: {_safe_text(exc, 300)}"]
            if not fresh_ok:
                detail = "；".join(fresh_errors or ["未知原因"])
                is_aup_mode = mode == "aup"
                with _BATCH_LOCK:
                    _set_task(
                        state, task_id, status="blocked", finished_at=_now(),
                        error=("AUP 执行前检查失败（未启动云端实例）：执行前检查未通过：" + detail) if is_aup_mode
                        else ("执行前检查未通过：" + detail),
                        reason="aup_preflight_failed" if is_aup_mode else "preflight_failed")
                    _save_state(directory, state)
                continue
            token = utt_cancel.CancelToken()
            token_key = _token_key(batch_id, task_id)
            with _BATCH_LOCK:
                # 与 HTTP 线程写入的取消/停止请求同步，并在同一临界区内完成 pending→running 认领与 token 注册，
                # 避免“刚检查完取消、尚未标记运行”窗口内丢失取消请求或并发 resume 重复执行同一任务。
                disk = _read_json(directory / "state.json") or {}
                disk_tasks = disk.get("tasks") if isinstance(disk.get("tasks"), dict) else {}
                disk_task = disk_tasks.get(task_id)
                pending_set = _BATCH_PENDING_CANCELS.setdefault(batch_id, set())
                pending_cancel = task_id in pending_set
                pending_set.discard(task_id)
                if isinstance(disk, dict) and disk.get("stop_requested"):
                    state["stop_requested"] = True
                if pending_cancel or (isinstance(disk_task, dict) and disk_task.get("status") == "cancelled"):
                    _set_task(state, task_id, status="cancelled",
                              reason=str((disk_task or {}).get("reason") or "任务已取消"),
                              finished_at=(disk_task or {}).get("finished_at") or _now())
                    _save_state(directory, state)
                    continue
                if _BATCH_STOP.get(batch_id) or state.get("stop_requested"):
                    _set_task(state, task_id, status="cancelled", reason="全局停止：未开始的任务已取消（可续跑）。",
                              finished_at=_now())
                    _save_state(directory, state)
                    continue
                if _BATCH_TOKENS.get(token_key) is not None:
                    _set_task(state, task_id, status="blocked", finished_at=_now(),
                              reason="duplicate_in_flight_token",
                              error="同一批次任务已有执行中的取消令牌，拒绝重复执行。")
                    _save_state(directory, state)
                    continue
                _BATCH_TOKENS[token_key] = token
                state["active_task_id"] = task_id
                _set_task(state, task_id, status="running", started_at=_now(), error="", reason="")
                _save_state(directory, state)
            started_mono = time.monotonic()
            confirm_receipt: dict[str, Any] = {}
            attempt_id: str | None = None
            attempt_dispatched = False
            budget_outcome = ""
            try:
                if mode == "aup":
                    # v3.5.5 问题一：预留/预检之前复核账号级持久化 GPU 启动安全守卫（不得仅凭预检结果放行）
                    try:
                        from . import gpu_launch_guard as _glg
                        _guard = _glg.paid_status("independent_reserve")
                    except Exception as _gexc:  # noqa: BLE001 - 守卫不可读时 fail-closed
                        _guard = {"blocked": True,
                                  "message": "GPU 启动安全守卫不可用（fail-closed）：" + f"{type(_gexc).__name__}: {str(_gexc)[:200]}",
                                  "recovery_hint": ""}
                    if _guard.get("blocked"):
                        with _BATCH_LOCK:
                            _set_task(state, task_id, status="blocked", finished_at=_now(),
                                      reason="gpu_launch_guard_blocked",
                                      error=("GPU 启动安全守卫阻止新的付费启动（未启动云端 GPU，未产生费用）："
                                             + str(_guard.get("message") or "")
                                             + (" 恢复路径：" + str(_guard.get("recovery_hint") or "")
                                                if _guard.get("recovery_hint") else "")))
                            _save_state(directory, state)
                        continue
                    runs_dir = str(payload.get("runs_dir") or "")
                    ctx_fail: dict[str, Any] | None = None
                    try:
                        pf = aup_service.preflight_payload(dict(payload), runs_dir)
                        if not pf.get("ok"):
                            _pcap = pf.get("context_capacity") if isinstance(pf.get("context_capacity"), Mapping) else None
                            if _pcap is not None and not _pcap.get("ok"):
                                _codes = [str(r.get("code") or "") for r in (_pcap.get("requests") or {}).values()
                                          if isinstance(r, Mapping) and r.get("blocking") and r.get("code")]
                                ctx_fail = {"code": (_codes[0] if _codes else "context_capacity_blocked"),
                                            "errors": [str(x) for x in (_pcap.get("errors") or [])][:4]}
                                raise RuntimeError("上下文容量预检未通过：" + "；".join(ctx_fail["errors"] or ["未知原因"]))
                            raise RuntimeError("AUP 只读预检未通过：" + "；".join(pf.get("errors") or ["未知原因"]))
                        token_value = str(pf.get("confirm_token") or "")
                        payload.pop("_approved_requests", None)
                        if pf.get("context_capacity") is not None:
                            approved = aup_service.approved_requests(pf["context_capacity"])
                            current = aup_service.approved_requests(
                                bridge.check_aup_context_capacity(dict(payload), runs_dir))
                            if approved != current or not _verify_task_plan_freshness(task_def).get("ok"):
                                raise ValueError("费用预检后提示词、目标或输出路径已变化，请重新预检。")
                            payload["_approved_requests"] = approved
                        fp = aup_service.request_fingerprint(payload, runs_dir)
                        token_ok, token_msg = aup_service.verify_confirm_token(token_value, fp)
                        if not token_ok:
                            raise RuntimeError("费用确认令牌校验失败：" + token_msg)
                    except Exception as exc:  # noqa: BLE001
                        with _BATCH_LOCK:
                            _apply_ledger_to_state(directory, state)
                            if ctx_fail is not None:
                                _set_task(state, task_id, status="blocked",
                                          error=("上下文容量预检未通过（未启动云端 GPU，未产生费用；未截断内容）："
                                                 + "；".join(ctx_fail["errors"] or ["未知原因"]))[:500],
                                          reason=ctx_fail["code"],
                                          context_capacity={"ok": False, "status": "blocked",
                                                            "code": ctx_fail["code"], "errors": ctx_fail["errors"]},
                                          finished_at=_now())
                            else:
                                _set_task(state, task_id, status="blocked",
                                          error="AUP 执行前检查失败（未启动云端实例）：" + _safe_text(exc, 300),
                                          reason="aup_preflight_failed", confirm_receipt=confirm_receipt,
                                          finished_at=_now())
                            _save_state(directory, state)
                        continue
                    estimated = pf.get("estimated_cost")
                    upper = float(task_state.get("aup_max_credits_upper_bound") or 0.0)
                    estimate_value = float(estimated) if _is_finite_number(estimated) else upper
                    token_value_placeholder = True
                    try:
                        with _BATCH_LOCK:
                            pre_view = _ledger_state_view(directory, state)
                            cap = (state.get("budget") or {}).get("max_credits_total")
                            committed = float(pre_view.get("committed") or 0.0)
                            confirm_receipt = {
                                "aup_authorized": bool((state.get("budget") or {}).get("aup_authorized")),
                                "confirm_token_verified": True, "fingerprint": fp[:16],
                                "estimated_cost": estimated, "reserved_delta": 0.0,
                                "preflight_warnings": list(pf.get("warnings") or []),
                                "mode": pf.get("mode"), "mock": bool(pf.get("mock")),
                            }
                            if pre_view.get("inconsistent"):
                                raise _BudgetBlocked(
                                    "budget_ledger_inconsistent",
                                    "预算账本/状态一致性校验失败；拒绝启动云端实例："
                                    + "；".join((pre_view.get("issues") or [])[:6]),
                                    confirm_receipt)
                            if cap is not None and committed + estimate_value > float(cap) + 1e-9:
                                budget_msg = (
                                    f"总预算上限 {cap} 不足以覆盖已预留/已结算上界 {round(committed, 3)} + "
                                    f"本任务预计上界 {estimate_value}；拒绝启动云端实例。")
                                raise _BudgetBlocked("budget_exceeded", budget_msg, confirm_receipt)
                            if not payload.get("_approved_requests"):
                                raise _BudgetBlocked("aup_preflight_failed", "缺少费用确认的请求明细，请重新预检。",
                                                     confirm_receipt)
                            if conflict := _paid_owner_conflict(state, plan, [task_def]):
                                raise _BudgetBlocked(conflict["reason"], conflict["errors"][0], confirm_receipt)
                            attempt_id = f"attempt-{uuid.uuid4().hex[:16]}"
                            try:
                                _append_budget_event(directory, {
                                    "event": "reserve", "batch_id": batch_id, "task_id": task_id,
                                    "attempt_id": attempt_id, "amount": round(estimate_value, 3),
                                    "estimated_cost": estimated, "max_credits_total": cap,
                                    "unit": "credits_upper_bound",
                                    "fingerprint": fp[:16],
                                })
                            except Exception as exc:  # noqa: BLE001
                                attempt_id = None
                                raise _BudgetBlocked(
                                    "budget_ledger_write_failed",
                                    "预留预算账本落盘失败，拒绝启动云端实例：" + _safe_text(exc, 200),
                                    confirm_receipt) from exc
                            _apply_ledger_to_state(directory, state)
                            budget_attempts = state["tasks"][task_id].setdefault("budget_attempts", [])
                            budget_attempts.append({
                                "attempt_id": attempt_id, "reserved": round(estimate_value, 3),
                                "estimated_cost": estimated, "dispatched": False,
                                "outcome": "reserved_before_dispatch", "created_at": _now(),
                            })
                            _set_task(state, task_id, budget_attempt_id=attempt_id,
                                      credits_reserved_upper_bound=round(estimate_value, 3))
                            try:
                                _save_state(directory, state)
                            except Exception as exc:  # noqa: BLE001
                                raise _BudgetBlocked(
                                    "budget_state_persist_failed",
                                    "预留状态持久化失败，未派发即阻止执行：" + _safe_text(exc, 200),
                                    confirm_receipt) from exc
                            confirm_receipt.update({
                                "attempt_id": attempt_id,
                                "reserved_delta": round(estimate_value, 3),
                                "budget_before": round(committed, 3),
                                "budget_after": round(committed + estimate_value, 3),
                            })
                    except _BudgetBlocked as exc:
                        if attempt_id and not attempt_dispatched:
                            try:
                                _append_budget_event(directory, {
                                    "event": "release_not_started", "batch_id": batch_id,
                                    "task_id": task_id, "attempt_id": attempt_id,
                                    "reason": f"{exc.reason}_before_dispatch",
                                })
                                budget_outcome = "released_not_started"
                            except Exception:  # noqa: BLE001
                                pass
                        with _BATCH_LOCK:
                            _apply_ledger_to_state(directory, state)
                            _set_task(state, task_id, status="blocked", error=exc.message,
                                      reason=exc.reason, confirm_receipt=exc.receipt or confirm_receipt,
                                      finished_at=_now())
                            _save_state(directory, state)
                        attempt_id = None
                        continue
                    # 预留已持久化；检查取消/停止并在派发前做最后一次确认（未派发可确认未启动后释放）
                    if token.is_cancelled() or _BATCH_STOP.get(batch_id) or state.get("stop_requested"):
                        cancel_reason = token.reason or "任务在派发前被取消/停止。"
                        raise utt_cancel.CancelledError(cancel_reason)
                    # v3.5.5 问题一：派发前最终复核安全守卫（若预留期间出现新阻塞 → 确认未启动、释放预留、不派发）
                    try:
                        from . import gpu_launch_guard as _glg2
                        _guard2 = _glg2.paid_status("independent_dispatch")
                    except Exception as _gexc2:  # noqa: BLE001
                        _guard2 = {"blocked": True,
                                   "message": "GPU 启动安全守卫不可用（fail-closed）：" + f"{type(_gexc2).__name__}: {str(_gexc2)[:200]}",
                                   "recovery_hint": ""}
                    if _guard2.get("blocked"):
                        try:
                            _append_budget_event(directory, {
                                "event": "release_not_started", "batch_id": batch_id,
                                "task_id": task_id, "attempt_id": attempt_id,
                                "reason": "gpu_launch_guard_blocked_before_dispatch",
                            })
                        except Exception:  # noqa: BLE001
                            pass
                        budget_outcome = "released_not_started"
                        try:
                            _mark_task_budget_attempt(state, task_id, attempt_id, outcome="released_not_started",
                                                      dispatched=False, reason="gpu_launch_guard_blocked")
                        except Exception:  # noqa: BLE001
                            pass
                        with _BATCH_LOCK:
                            _apply_ledger_to_state(directory, state)
                            _set_task(state, task_id, status="blocked", finished_at=_now(),
                                      reason="gpu_launch_guard_blocked",
                                      error=("GPU 启动安全守卫阻止新的付费启动（未启动云端 GPU，未产生费用）："
                                             + str(_guard2.get("message") or "")
                                             + (" 恢复路径：" + str(_guard2.get("recovery_hint") or "")
                                                if _guard2.get("recovery_hint") else "")),
                                      budget_attempt_id=attempt_id, budget_outcome=budget_outcome)
                            _save_state(directory, state)
                        attempt_id = None
                        continue
                def _record_dispatch() -> None:
                    nonlocal attempt_dispatched
                    with _BATCH_LOCK:
                        if dispatch.checking and (
                                token.is_cancelled() or _BATCH_STOP.get(batch_id) or state.get("stop_requested")):
                            raise utt_cancel.CancelledError(token.reason or "派发前已停止。")
                        _verify_batch_store(payload)
                        try:
                            _append_budget_event(directory, {
                                "event": "dispatch", "batch_id": batch_id, "task_id": task_id,
                                "attempt_id": attempt_id,
                            })
                        except Exception as exc:  # noqa: BLE001
                            raise _BudgetBlocked(
                                "budget_ledger_write_failed",
                                "派发前预算账本落盘失败，拒绝启动云端实例：" + _safe_text(exc, 200),
                                confirm_receipt) from exc
                        attempt_dispatched = True
                        _mark_task_budget_attempt(state, task_id, attempt_id, dispatched=True,
                                                  outcome="dispatched")
                        try:
                            _save_state(directory, state)
                        except OSError:
                            pass
                def _log(message: str, _tid: str = task_id, _state: dict[str, Any] = state) -> None:
                    _task_log(directory, _tid, _state, str(message))
                stage_holder: dict[str, str] = {}
                def _stage(stage: str, _holder: dict[str, str] = stage_holder) -> None:
                    _holder["stage"] = str(stage)
                    _task_log(directory, task_id, state, f"[stage] {stage}")
                with utt_cancel.bind(token):
                    if attempt_id:
                        dispatch = aup_service.BatchDispatch(_record_dispatch)
                        result = dispatch.invoke(bridge.execute_practice_1_or_3, payload, _log, _stage,
                                                 batch_dispatch=dispatch)
                    else:
                        result = bridge.execute_practice_1_or_3(payload, _log, _stage)
                wall = round(time.monotonic() - started_mono, 3)
                exp_dir = None
                runs_dir = result.get("runs_dir") or payload.get("runs_dir") or ""
                experiment = result.get("experiment") or ""
                if runs_dir and experiment:
                    exp_dir = Path(runs_dir) / experiment
                metrics = collect_experiment_v35_metrics(
                    exp_dir, focus_files=payload.get("focus_files"),
                    project_dir=payload.get("project_dir"), task_wall_seconds=wall,
                    fallback_result=result,
                    batch_max_credits_total=(state.get("budget") or {}).get("max_credits_total")) if exp_dir is not None else {"error": "结果目录缺失"}
                # v3.5.5 问题一：独立任务终态按摘要写入账号级 GPU 启动安全守卫（幂等；真实执行层已记录时合并）
                resource_verdict = {}
                if mode == "aup" and attempt_dispatched:
                    from . import gpu_launch_guard as _glg3
                    _aup_info = result.get("aup") if isinstance(result, Mapping) else None
                    try:
                        resource_verdict = _glg3.record_launch_outcome(
                            _aup_info, scope="independent_task", batch_id=batch_id, task_id=task_id,
                            platform_job_id=str((_aup_info or {}).get("platform_job_id") or ""),
                            extra_detail={"attempt_id": attempt_id})["verdict"]
                    except Exception:
                        _glg3.latch_failure(scope="independent_task", batch_id=batch_id, task_id=task_id)
                if attempt_id:
                    settled_actual = _extract_settled_actual(result, exp_dir)
                    if settled_actual is not None:
                        try:
                            _append_budget_event(directory, {
                                "event": "settled", "batch_id": batch_id, "task_id": task_id,
                                "attempt_id": attempt_id, "actual": round(settled_actual, 6),
                                "resource_verdict": resource_verdict,
                                "evidence": "explicit_settlement_evidence",
                            })
                            budget_outcome = "settled"
                            _mark_task_budget_attempt(state, task_id, attempt_id, outcome="settled",
                                                      settled_actual=round(settled_actual, 6))
                        except Exception:  # noqa: BLE001
                            # 结算事件落盘失败时保持未结算预留（fail-closed）；保存待恢复结算证据供后续幂等补写
                            budget_outcome = "unresolved_settlement_log_failed"
                            _mark_task_budget_attempt(
                                state, task_id, attempt_id,
                                outcome="unresolved_settlement_log_failed",
                                pending_settlement_actual=round(settled_actual, 6),
                                note="已取得结算证据但账本落盘失败；预留保持不释放，待恢复补写 settled 事件。")
                    else:
                        try:
                            _append_budget_event(directory, {
                                "event": "unresolved", "batch_id": batch_id, "task_id": task_id,
                                "attempt_id": attempt_id,
                                "reason": "completed_without_settlement_evidence",
                                "resource_verdict": resource_verdict,
                            })
                            budget_outcome = "unresolved_unsettled"
                            _mark_task_budget_attempt(
                                state, task_id, attempt_id, outcome="unresolved_unsettled",
                                note="任务进程已完成但无明确结算证据；预留上界保持不释放，不当作已结算。")
                        except Exception:  # noqa: BLE001
                            budget_outcome = "unresolved_unsettled"
                            _mark_task_budget_attempt(
                                state, task_id, attempt_id, outcome="unresolved_unsettled",
                                note="任务进程已完成但未结算证据/审计事件落盘失败；预留保持不释放。")
                _set_task(state, task_id, status="succeeded", finished_at=_now(),
                          wall_seconds=wall, experiment=experiment,
                          experiment_dir=str(exp_dir) if exp_dir else "",
                          result={k: v for k, v in (result or {}).items()
                                  if k in {"experiment", "attempt", "runs_dir", "model_mode"}},
                          metrics=metrics, confirm_receipt=confirm_receipt,
                          budget_attempt_id=attempt_id, budget_outcome=budget_outcome,
                          aup_status_summary=(result or {}).get("aup_status_summary"))
            except _BudgetBlocked as exc:
                if attempt_id and not attempt_dispatched:
                    try:
                        _append_budget_event(directory, {
                            "event": "release_not_started", "batch_id": batch_id,
                            "task_id": task_id, "attempt_id": attempt_id,
                            "reason": f"{exc.reason}_before_dispatch",
                        })
                        budget_outcome = "released_not_started"
                        _mark_task_budget_attempt(state, task_id, attempt_id,
                                                  outcome="released_not_started", reason=exc.reason)
                    except Exception:  # noqa: BLE001
                        pass
                with _BATCH_LOCK:
                    _apply_ledger_to_state(directory, state)
                    _set_task(state, task_id, status="blocked", finished_at=_now(),
                              error=exc.message, reason=exc.reason,
                              confirm_receipt=exc.receipt or confirm_receipt,
                              budget_attempt_id=attempt_id, budget_outcome=budget_outcome)
                    _save_state(directory, state)
            except utt_cancel.CancelledError as exc:
                if attempt_id and not attempt_dispatched:
                    try:
                        _append_budget_event(directory, {
                            "event": "release_not_started", "batch_id": batch_id,
                            "task_id": task_id, "attempt_id": attempt_id,
                            "reason": "cancelled_before_dispatch_confirmed_not_started",
                        })
                        budget_outcome = "released_not_started"
                        _mark_task_budget_attempt(state, task_id, attempt_id,
                                                  outcome="released_not_started",
                                                  reason="cancelled_before_dispatch")
                    except Exception:  # noqa: BLE001
                        pass
                elif attempt_id and attempt_dispatched:
                    from . import gpu_launch_guard as guard
                    try:
                        guard.record_unknown(scope="independent_task", batch_id=batch_id, task_id=task_id,
                                             detail={"attempt_id": attempt_id})
                    except Exception:
                        guard.latch_failure(scope="independent_task", batch_id=batch_id, task_id=task_id)
                    try:
                        _append_budget_event(directory, {
                            "event": "unresolved", "batch_id": batch_id, "task_id": task_id,
                            "attempt_id": attempt_id, "reason": "cancelled_after_dispatch",
                        })
                    except Exception:  # noqa: BLE001
                        pass
                    budget_outcome = "unresolved_cancelled"
                    _mark_task_budget_attempt(state, task_id, attempt_id,
                                              outcome="unresolved_cancelled",
                                              note="已派发后取消；未获结算证据，预留不释放。")
                _set_task(state, task_id, status="cancelled", finished_at=_now(),
                          error=f"已取消：{_safe_text(exc, 200)}", reason="task_cancelled",
                          budget_attempt_id=attempt_id, budget_outcome=budget_outcome)
            except Exception as exc:  # noqa: BLE001 - 失败隔离：单任务失败不影响后续任务
                if attempt_id and attempt_dispatched:
                    from . import gpu_launch_guard as guard
                    try:
                        guard.record_unknown(scope="independent_task", batch_id=batch_id, task_id=task_id,
                                             detail={"attempt_id": attempt_id})
                    except Exception:
                        guard.latch_failure(scope="independent_task", batch_id=batch_id, task_id=task_id)
                    try:
                        _append_budget_event(directory, {
                            "event": "unresolved", "batch_id": batch_id, "task_id": task_id,
                            "attempt_id": attempt_id, "reason": "exception_after_dispatch",
                        })
                    except Exception:  # noqa: BLE001
                        pass
                    budget_outcome = "unresolved_failed"
                    _mark_task_budget_attempt(state, task_id, attempt_id,
                                              outcome="unresolved_failed",
                                              note="已派发后异常；未获结算证据，预留不释放。")
                elif attempt_id and not attempt_dispatched:
                    try:
                        _append_budget_event(directory, {
                            "event": "release_not_started", "batch_id": batch_id,
                            "task_id": task_id, "attempt_id": attempt_id,
                            "reason": "exception_before_dispatch_confirmed_not_started",
                        })
                        budget_outcome = "released_not_started"
                        _mark_task_budget_attempt(state, task_id, attempt_id,
                                                  outcome="released_not_started",
                                                  reason="exception_before_dispatch")
                    except Exception:  # noqa: BLE001
                        pass
                _set_task(state, task_id, status="failed", finished_at=_now(),
                          error=f"{type(exc).__name__}: {_safe_text(exc, 400)}",
                          reason="task_exception", confirm_receipt=confirm_receipt,
                          budget_attempt_id=attempt_id, budget_outcome=budget_outcome)
                _task_log(directory, task_id, state,
                          "任务异常：" + _safe_text("".join(traceback.format_exception_only(type(exc), exc)), 500))
            finally:
                ledger_view_after: dict[str, Any] = {}
                with _BATCH_LOCK:
                    _BATCH_TOKENS.pop(token_key, None)
                    state["active_task_id"] = None
                    # 合并 HTTP 线程已写入磁盘的 pending 取消请求，避免本轮状态写回覆盖
                    disk_after = _read_json(directory / "state.json") or {}
                    disk_tasks_after = disk_after.get("tasks") if isinstance(disk_after.get("tasks"), dict) else {}
                    for other_id, other_state in state["tasks"].items():
                        if other_id != task_id and other_state.get("status") == "pending":
                            d_other = disk_tasks_after.get(other_id) if isinstance(disk_tasks_after, dict) else None
                            if isinstance(d_other, dict) and d_other.get("status") == "cancelled":
                                other_state.update({"status": "cancelled",
                                                    "reason": str(d_other.get("reason") or "任务已取消"),
                                                    "finished_at": d_other.get("finished_at") or _now()})
                    ledger_view_after = _apply_ledger_to_state(directory, state)
                    _save_state(directory, state)
                task_budget_unresolved = bool(
                    (ledger_view_after.get("unresolved_by_task") or {}).get(task_id))
                with _BATCH_LOCK:
                    index_bundle = _load_index_checked()
                    index = index_bundle.get("index") or _new_empty_index()
                    key = state["tasks"][task_id].get("idempotency_key")
                    if key and not index_bundle.get("recovery_write_failed"):
                        cur_task = state["tasks"][task_id]
                        exec_key = str(cur_task.get("execution_key") or "")
                        entry = {
                            "batch_id": batch_id, "task_id": task_id,
                            "idempotency_key": key,
                            "status": cur_task.get("status"),
                            "experiment": cur_task.get("experiment") or "",
                            "updated_at": _now(),
                            "budget_unresolved": task_budget_unresolved,
                            "budget_outcome": cur_task.get("budget_outcome") or "",
                            "repeat_index": cur_task.get("repeat_index"),
                            "execution_dedupe_key": exec_key,
                        }
                        index["keys"][key] = dict(entry)
                        if exec_key:
                            index.setdefault("execution_keys", {})[exec_key] = dict(entry)
                        try:
                            _save_index(index)
                        except OSError:
                            pass
        stopped = bool(state.get("stop_requested") or _BATCH_STOP.get(batch_id))
        counts = _batch_counts(state.get("tasks") or {})
        final_view = _ledger_state_view(directory, state)
        unresolved_outstanding = bool(final_view.get("unresolved_by_task"))
        if counts.get("pending") or counts.get("running"):
            state["status"] = "incomplete"
            state["status_reason"] = "pending_or_running_tasks_remain"
        elif stopped:
            state["status"] = "stopped"
        elif counts.get("failed") or counts.get("blocked") or counts.get("interrupted"):
            state["status"] = "completed_with_issues"
        elif counts.get("succeeded", 0) == 0 and counts.get("skipped_duplicate", 0) > 0:
            state["status"] = "completed"
            state["outcome"] = "skipped_all_duplicates"
            state["status_reason"] = "全部任务因幂等重复被跳过（未执行任何任务，未调用模型或云端）"
        elif unresolved_outstanding:
            state["status"] = "completed_with_issues"
            state["status_reason"] = "存在未结算预算尝试，等待人工核对结算或核销"
        else:
            state["status"] = "completed"
        state["finished_at"] = _now()
    except Exception as exc:  # noqa: BLE001
        with _BATCH_LOCK:
            state["status"] = "failed"
            state["status_reason"] = "worker_exception"
            state["error"] = f"{type(exc).__name__}: {_safe_text(exc, 400)}"
            for tid, t in (state.get("tasks") or {}).items():
                if isinstance(t, dict) and t.get("status") == "running":
                    _set_task(state, tid, status="interrupted", finished_at=_now(),
                              reason="worker_exception",
                              error="工作线程异常中断：" + _safe_text(exc, 300))
            _save_state(directory, state)
    finally:
        _BATCH_STOP.pop(batch_id, None)
        with _BATCH_LOCK:
            _apply_ledger_to_state(directory, state)
            _save_state(directory, state)
        try:
            summary = build_batch_summary(batch_id)
            _write_json(directory / "summary.json", summary["json"])
            (directory / "summary.csv").write_text(summary["csv"], encoding="utf-8-sig", newline="")
            (directory / "summary.md").write_text(summary["markdown"], encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        with _BATCH_LOCK:
            index_bundle = _load_index_checked()
            index = index_bundle.get("index") or _new_empty_index()
            if batch_id in index.get("batches", {}) and not index_bundle.get("recovery_write_failed"):
                index["batches"][batch_id]["status"] = state.get("status")
                index["batches"][batch_id]["finished_at"] = state.get("finished_at")
                try:
                    _save_index(index)
                except OSError:
                    pass
            # 最终索引落盘完成后再注销活跃 worker：此前状态推进属于正常生命周期，
            # 不应被误判为索引陈旧并触发备份/恢复日志。
            _BATCH_THREADS.pop(batch_id, None)

def get_batch(batch_id: str) -> dict[str, Any]:
    directory = _batch_dir(batch_id)
    state = None
    for attempt in range(4):
        state = _read_json(directory / "state.json")
        if isinstance(state, dict):
            break
        time.sleep(0.02 * (attempt + 1))
    if not isinstance(state, dict):
        raise FileNotFoundError(f"找不到批量任务 {batch_id}")
    with _BATCH_LOCK:
        thread = _BATCH_THREADS.get(batch_id)
        alive = bool(thread is not None and thread.is_alive())
        state["worker_alive"] = alive
        if alive:
            state["active_task_id"] = state.get("active_task_id")
        else:
            state["active_task_id"] = None
            if state.get("status") in {"queued", "running"}:
                state["stored_status"] = state.get("status")
                state["status"] = "interrupted"
                state["status_reason"] = "worker_not_alive"
        try:
            _apply_ledger_to_state(directory, state)
            state["worker_alive"] = alive
        except Exception as exc:  # noqa: BLE001
            state["ledger_view_error"] = _safe_text(exc, 200)
    try:
        sessions_root = directory / "sessions"
        if sessions_root.is_dir():
            details: dict[str, Any] = {}
            for child in sorted(sessions_root.iterdir(), key=lambda p: p.name):
                sp = child / "session.json"
                if child.is_dir() and sp.is_file():
                    try:
                        doc = json.loads(sp.read_text(encoding="utf-8"))
                        if isinstance(doc, dict):
                            details[child.name] = doc
                    except Exception:  # noqa: BLE001
                        pass
            if details:
                state["sessions_detail"] = details
                if not alive:
                    state["active_session_id"] = None
    except Exception:  # noqa: BLE001
        pass
    return state


def list_batches(limit: int = 50) -> dict[str, Any]:
    with _BATCH_LOCK:
        index_bundle = _load_index_checked()
        index = index_bundle.get("index") or _new_empty_index()
    batches = sorted((index.get("batches") or {}).values(),
                     key=lambda item: str(item.get("created_at") or ""), reverse=True)
    result: dict[str, Any] = {"ok": True, "batches": batches[: max(1, min(int(limit or 50), 200))],
                              "count": len(batches)}
    recovery_meta = index_bundle.get("recovery") or {}
    recovery_active = bool(index_bundle.get("paid_dispatch_blocked")
                            or recovery_meta.get("repaired")
                            or recovery_meta.get("protection_active")
                            or str(recovery_meta.get("status") or "") not in ("", "fresh", "clean"))
    if recovery_active:
        result["index_recovery"] = recovery_meta
        result["index_protection_active"] = bool(index_bundle.get("paid_dispatch_blocked"))
    return result


def cancel_batch_task(batch_id: str, task_id: str, reason: str = "用户取消单个任务。") -> dict[str, Any]:
    directory = _batch_dir(batch_id)
    with _BATCH_LOCK:
        state = _read_json(directory / "state.json")
        if not isinstance(state, dict):
            raise FileNotFoundError(f"找不到批量任务 {batch_id}")
        task = (state.get("tasks") or {}).get(task_id)
        if task is None:
            raise KeyError(f"找不到任务 {task_id}")
        status = task.get("status")
        if status == "running":
            token = _BATCH_TOKENS.get(_token_key(batch_id, task_id))
            if token is not None:
                token.cancel(reason)
                task["cancel_requested"] = True
                _save_state(directory, state)
                return {"ok": True, "task_id": task_id, "status": "cancelling",
                        "message": "已向运行中的任务发送取消信号（云端任务会走安全关机流程）。"}
            return {"ok": False, "task_id": task_id, "status": status, "message": "任务由其他进程运行，无法发送取消信号。"}
        if status == "pending":
            task.update({"status": "cancelled", "reason": reason, "finished_at": _now()})
            _BATCH_PENDING_CANCELS.setdefault(batch_id, set()).add(task_id)
            _save_state(directory, state)
            return {"ok": True, "task_id": task_id, "status": "cancelled"}
        return {"ok": False, "task_id": task_id, "status": status, "message": "任务不在可取消状态。"}


def stop_batch(batch_id: str, reason: str = "用户全局停止批量任务。") -> dict[str, Any]:
    directory = _batch_dir(batch_id)
    with _BATCH_LOCK:
        state = _read_json(directory / "state.json")
        if not isinstance(state, dict):
            raise FileNotFoundError(f"找不到批量任务 {batch_id}")
        _BATCH_STOP[batch_id] = True
        state["stop_requested"] = True
        active = state.get("active_task_id")
        token = _BATCH_TOKENS.get(_token_key(batch_id, active)) if active else None
        if token is not None:
            token.cancel(reason)
        for task in (state.get("tasks") or {}).values():
            if task.get("status") == "pending":
                task.update({"status": "cancelled", "reason": "全局停止：未开始的任务已取消（可续跑）。",
                             "finished_at": _now()})
        _save_state(directory, state)
        return {"ok": True, "batch_id": batch_id, "state": get_batch(batch_id)}


def _format_budget_issues(view: Mapping[str, Any], limit: int = 12) -> str:
    issues = list(view.get("issues") or [])
    if not issues:
        return "未发现具体问题"
    return "；".join(str(x) for x in issues[:limit])


def _terminal_status_for_state(state: dict[str, Any], view: Mapping[str, Any] | None = None) -> str:
    counts = _batch_counts(state.get("tasks") or {})
    if counts.get("pending") or counts.get("running"):
        return "incomplete"
    if state.get("stop_requested"):
        return "stopped"
    if counts.get("failed") or counts.get("blocked") or counts.get("interrupted"):
        return "completed_with_issues"
    if counts.get("succeeded", 0) == 0 and counts.get("skipped_duplicate", 0) > 0:
        state["outcome"] = "skipped_all_duplicates"
        state["status_reason"] = "全部任务因幂等重复被跳过（未执行任何任务，未调用模型或云端）"
        return "completed"
    if view is not None and view.get("unresolved_by_task"):
        state["status_reason"] = "存在未结算预算尝试，等待人工核对结算或核销"
        return "completed_with_issues"
    return "completed"


def resume_batch(batch_id: str, *, rerun_failed: bool = True,
                 aup_authorized: bool = False, max_credits_total: float | None = None) -> dict[str, Any]:
    if type(aup_authorized) is not bool:
        raise ValueError("续跑授权必须为严格布尔值。")
    if type(rerun_failed) is not bool:
        raise ValueError("rerun_failed 必须为严格 JSON 布尔值（true/false），不接受字符串、数字、null 或容器。")
    directory = _batch_dir(batch_id)
    with _BATCH_LOCK:
        state = _read_json(directory / "state.json")
        if not isinstance(state, dict):
            if directory.is_dir():
                return {"ok": False, "state_missing_or_corrupt": True,
                        "errors": ["state.json 缺失或损坏且批次目录仍存在；存在预算账本/历史时拒绝自动重建零预算状态。"]}
            raise FileNotFoundError(f"找不到批量任务 {batch_id}")
        thread = _BATCH_THREADS.get(batch_id)
        if thread is not None and thread.is_alive():
            return {"ok": False, "errors": ["该批量任务仍在运行；请等待完成或先全局停止。"], "state": get_batch(batch_id)}
        # v3.5.5 INDEP-01：续跑前对账崩溃/重启遗留的已派发无终态尝试（fail-closed 写守卫；answers_saved 已有终态不受影响）
        try:
            from . import gpu_launch_guard as _guard_mod
            resume_guard = _guard_mod.paid_status("resume_batch")
        except Exception as exc:
            return {"ok": False, "errors": ["GPU 对账异常：" + type(exc).__name__]}
        # 并发 resume 防护：检查、核对、重新排队、登记并启动新 worker 线程全部在同一临界区完成；
        # 第二个并发请求会看到已登记且存活的线程而直接拒绝，不会重复执行/重复计费。
        plan = _read_json(directory / "plan.json") or {}
        plan_tasks = {t.get("task_id"): t for t in (plan.get("tasks") or []) if isinstance(t, dict)}
        view = _ledger_state_view(directory, state)
        if view.get("inconsistent"):
            _apply_ledger_to_state(directory, state)
            _save_state(directory, state)
            return {"ok": False, "budget_inconsistent": True,
                    "integrity_reasons": list(view.get("integrity_reasons") or []),
                    "conflicts": list(view.get("conflicts") or []),
                    "errors": ["预算账本/状态一致性校验失败；拒绝自动续跑、释放或重建预算："
                               + _format_budget_issues(view),
                               "已保留原有预留与历史证据；需取得可靠结算证明或未启动证明后通过人工核销更新预算。"],
                    "state": get_batch(batch_id)}
        # 已取得结算证据但此前落盘失败：以幂等事件补写 settled
        try:
            if _recover_pending_settlements(directory, state, view):
                view = _ledger_state_view(directory, state)
                if view.get("inconsistent"):
                    _apply_ledger_to_state(directory, state)
                    _save_state(directory, state)
                    return {"ok": False, "budget_inconsistent": True,
                            "errors": ["补写待恢复结算事件后一致性校验失败；拒绝续跑："
                                       + _format_budget_issues(view)],
                            "state": get_batch(batch_id)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False,
                    "errors": ["恢复待落盘结算证据失败：" + _safe_text(exc, 200)],
                    "state": get_batch(batch_id)}
        requeued = 0
        released_attempts: list[str] = []
        unresolved_budget_tasks: list[str] = []
        stale_tasks: list[str] = []
        paid_requeues: list[Mapping[str, Any]] = []
        # v3.5.4：共享 GPU 会话已保存回答（answers_saved）但分发中断的成员任务可在重启后续跑完成本地评价，
        # 不重新启动 GPU、不重复预留/派发；账本中该会话唯一尝试保持原状（未结算则仍保留）。
        resumable_session_tasks: dict[str, str] = {}
        terminal_session_tasks: set[str] = set()
        for sid, mirror in (state.get("sessions") or {}).items():
            if not isinstance(mirror, Mapping):
                continue
            doc = _read_json(directory / "sessions" / str(sid) / "session.json")
            doc_status = doc.get("status") if isinstance(doc, Mapping) else mirror.get("status")
            members = (doc.get("task_ids") if isinstance(doc, Mapping) else mirror.get("task_ids")) or []
            if str(doc_status or "") == "answers_saved":
                for tid in members:
                    resumable_session_tasks[str(tid)] = str(sid)
            elif str(doc_status or "") in {"completed", "partial", "failed", "blocked", "cancelled", "interrupted"}:
                # GPU 会话服务不会重新执行这些会话。保留成员的原始结果，避免无效授权或永久排队。
                terminal_session_tasks.update(str(tid) for tid in members)
        if resume_guard.get("summary") == "reconciliation_failed" and any(
                tid not in resumable_session_tasks and task.get("model_mode") == "aup"
                and task.get("status") in {"pending", "running", "interrupted"}
                for tid, task in (state.get("tasks") or {}).items()):
            return {"ok": False, "gpu_launch_guard_blocked": True, "errors": [resume_guard["message"]]}

        def _paid_resume_denial() -> dict[str, Any] | None:
            limit = (state.get("budget") or {}).get("max_credits_total")
            if (aup_authorized is not True or not _is_finite_number(limit) or limit <= 0 or
                    not _is_finite_number(max_credits_total) or max_credits_total != limit):
                return {"ok": False, "requires_new_authorization": True,
                        "max_credits_total": limit, "errors": ["续跑可能重新启动付费资源，请重新确认本批总预算。"]}
            if resume_guard.get("blocked"):
                return {"ok": False, "gpu_launch_guard_blocked": True, "errors": [resume_guard["message"]]}
            return None

        # 仅当链/检查点完整性验证通过、账本明确未派发、state 亦无派发迹象且无冲突时，
        # 才把“已预留未派发”视为可靠未启动证明并释放预留。
        for task in (state.get("tasks") or {}).values():
            if not isinstance(task, dict):
                continue
            task_id = str(task.get("task_id") or "")
            if task_id in terminal_session_tasks:
                if task.get("status") in {"pending", "running", "cancelling"}:
                    task.update(status="blocked", reason="所属共享会话已经结束，无法再派发成员任务。",
                                finished_at=_now())
                continue
            _sess_resume = resumable_session_tasks.get(task_id)
            if _sess_resume and str(task.get("status") or "") in {"pending", "running", "interrupted"}:
                task.update({"status": "pending",
                             "reason": f"共享 GPU 会话 {_sess_resume} 已保存独立请求回答：断点续跑仅完成本地分发与评价"
                                       "（不重新启动 GPU、不重复预留或派发）",
                             "error": "", "finished_at": None})
                for key_name in ("budget_resolution_required", "resume_blocked_reason",
                                 "unresolved_budget_attempts", "pending_settlement_recovery"):
                    task.pop(key_name, None)
                requeued += 1
                continue
            for m in list((view.get("unresolved_by_task") or {}).get(task_id) or []):
                if m.get("not_started_proven") is True and not m.get("conflict"):
                    # 这是付费尝试的预留。未授权的续跑请求不能先行消耗其唯一的释放事件。
                    if denial := _paid_resume_denial():
                        return denial
                    try:
                        _append_budget_event(directory, {
                            "event": "release_not_started", "batch_id": batch_id,
                            "task_id": task_id, "attempt_id": m["attempt_id"],
                            "reason": "resume_confirmed_never_dispatched_integrity_verified",
                            "source": "resume_integrity_verified",
                        })
                    except Exception as exc:  # noqa: BLE001
                        _apply_ledger_to_state(directory, state)
                        _save_state(directory, state)
                        return {"ok": False,
                                "errors": ["释放已确认未启动的预留事件落盘失败：" + _safe_text(exc, 200)],
                                "state": get_batch(batch_id)}
                    _mark_task_budget_attempt(
                        state, task_id, m["attempt_id"], outcome="released_not_started",
                        reason="resume_confirmed_never_dispatched_integrity_verified")
                    released_attempts.append(m["attempt_id"])
            view = _ledger_state_view(directory, state)
            if view.get("inconsistent"):
                _apply_ledger_to_state(directory, state)
                _save_state(directory, state)
                return {"ok": False, "budget_inconsistent": True,
                        "errors": ["预算账本/状态在释放后校验不一致；拒绝续跑：" + _format_budget_issues(view)],
                        "state": get_batch(batch_id)}
            active = view["unresolved_owners"].get(task_id) or []
            status = task.get("status")
            if active:
                # 存在未结算/已派发/冲突/无法证明未启动的尝试：保留预留、禁止自动重跑
                task["budget_resolution_required"] = True
                task["resume_blocked_reason"] = "unresolved_budget_attempt"
                task["unresolved_budget_attempts"] = [
                    {"attempt_id": m.get("attempt_id"),
                     "reserved": round(float(m.get("reserved") or 0.0), 3),
                     "dispatched": bool(m.get("dispatched")),
                     "not_started_proven": bool(m.get("not_started_proven")),
                     "conflict": bool(m.get("conflict")),
                     "outcome": m.get("outcome") or ""}
                    for m in active]
                if status in {"running", "cancelling"}:
                    task["status"] = "interrupted"
                    task["reason"] = ("进程重启/中断后检测到未结算预算尝试：保留预留不自动重跑，"
                                      "需先确认云端结算或未启动证明后再处理。")
                    task["finished_at"] = _now()
                elif not str(task.get("reason") or "").strip():
                    task["reason"] = "存在已派发但未结算或无法确认未启动的预算尝试：保留预留，不自动释放/重跑。"
                unresolved_budget_tasks.append(task_id)
                continue
            eligible = (status in {"pending", "interrupted", "cancelling", "running"}
                        or (rerun_failed and status in {"failed", "cancelled"}))
            if not eligible:
                continue
            task_def = plan_tasks.get(task_id) or {}
            if task_def:
                freshness = _verify_task_plan_freshness(task_def)
                if freshness.get("checked") and not freshness.get("ok"):
                    task.update({
                        "status": "blocked",
                        "reason": freshness.get("reason") or "stale_plan_source_changed",
                        "error": ("续跑复核失败：被测源码、相关依赖、测试基线或有效生成配置在生成计划后已变化，"
                                  "旧计划不可冒用新源码；请重新生成批量计划。"),
                        "finished_at": _now(),
                    })
                    stale_tasks.append(task_id)
                    continue
            if (task.get("model_mode") == "aup" or task_def.get("model_mode") == "aup"
                    or (task_def.get("payload") or {}).get("model_mode") == "aup"):
                if denial := _paid_resume_denial():
                    return denial
                paid_requeues.append(task_def)
            task.update({"status": "pending", "reason": "断点续跑重新排队", "error": "", "finished_at": None})
            for key_name in ("budget_resolution_required", "resume_blocked_reason",
                             "unresolved_budget_attempts", "pending_settlement_recovery"):
                task.pop(key_name, None)
            requeued += 1
        if paid_requeues and (conflict := _paid_owner_conflict(state, plan, paid_requeues)):
            return conflict
        ledger_after = _apply_ledger_to_state(directory, state)
        if ledger_after.get("inconsistent"):
            _save_state(directory, state)
            return {"ok": False, "budget_inconsistent": True,
                    "errors": ["预算账本回放/核对异常；拒绝续跑：" + _format_budget_issues(ledger_after)],
                    "state": get_batch(batch_id)}
        state["stop_requested"] = False
        state["active_task_id"] = None
        state["resumed_at"] = _now()
        _BATCH_STOP[batch_id] = False
        _BATCH_PENDING_CANCELS[batch_id] = set()
        if requeued <= 0:
            state["status"] = _terminal_status_for_state(state, ledger_after)
            state["finished_at"] = state.get("finished_at") or _now()
            _save_state(directory, state)
            return {"ok": True, "batch_id": batch_id, "requeued": 0,
                    "released_attempts": released_attempts,
                    "unresolved_budget_tasks": unresolved_budget_tasks,
                    "stale_tasks": stale_tasks,
                    "state": get_batch(batch_id)}
        state["status"] = "queued"
        _save_state(directory, state)
        thread = threading.Thread(target=_run_batch_worker, args=(batch_id,),
                                  name=f"v35-batch-{batch_id}-resume", daemon=True)
        _BATCH_THREADS[batch_id] = thread
        thread.start()
    return {"ok": True, "batch_id": batch_id, "requeued": requeued,
            "released_attempts": released_attempts,
            "unresolved_budget_tasks": unresolved_budget_tasks,
            "stale_tasks": stale_tasks,
            "state": get_batch(batch_id)}


# ---------------------------------------------------------------------------
# 四、实验结果指标采集（原始 vs 修复、覆盖率范围、Token、资源消耗）
# ---------------------------------------------------------------------------

def _normalize_rel(value: str) -> str:
    return str(value or "").replace("\\", "/").lstrip("./")


def _row_matches_file(row_file: str, focus_file: str) -> bool:
    rf = _normalize_rel(row_file)
    ff = _normalize_rel(focus_file)
    if not rf or not ff:
        return False
    if rf == ff or rf.endswith("/" + ff) or ff.endswith("/" + rf):
        return True
    rf_parts = rf.split("/")
    ff_parts = ff.split("/")
    return len(rf_parts) >= len(ff_parts) and rf_parts[-len(ff_parts):] == ff_parts


def _coverage_scope(rows: list[dict[str, Any]], predicate: Callable[[str], bool]) -> dict[str, Any]:
    selected = [row for row in rows if isinstance(row, dict) and predicate(str(row.get("file") or ""))]
    line_cov = line_total = br_cov = br_total = 0
    for row in selected:
        kind = str(row.get("kind") or "")
        covered, total = row.get("covered", 0), row.get("total", 0)
        if not (type(covered) is int and type(total) is int):
            continue
        if kind == "行":
            line_cov += covered
            line_total += total
        elif kind == "分支":
            br_cov += covered
            br_total += total
    # 同一文件可能出现在不同 logical report；按文件取最大分母避免重复计数
    per_file: dict[str, dict[str, tuple[int, int]]] = {}
    for row in selected:
        file_name = _normalize_rel(row.get("file") or "")
        kind = str(row.get("kind") or "")
        if kind not in {"行", "分支"}:
            continue
        covered, total = row.get("covered", 0), row.get("total", 0)
        if not (type(covered) is int and type(total) is int):
            continue
        bucket = per_file.setdefault(file_name, {"行": (0, 0), "分支": (0, 0)})
        old_c, old_t = bucket[kind]
        if total >= old_t:
            bucket[kind] = (covered, total)
    if per_file:
        line_cov = sum(v["行"][0] for v in per_file.values())
        line_total = sum(v["行"][1] for v in per_file.values())
        br_cov = sum(v["分支"][0] for v in per_file.values())
        br_total = sum(v["分支"][1] for v in per_file.values())
    return {
        "line": {"covered": line_cov, "total": line_total,
                 "percent": round(100.0 * line_cov / line_total, 2) if line_total else None},
        "branch": {"covered": br_cov, "total": br_total,
                   "percent": round(100.0 * br_cov / br_total, 2) if br_total else None},
        "file_count": len(per_file),
        "has_coverage_data": bool(per_file),
    }


def _scope_predicates(focus_files: list[str]) -> dict[str, Callable[[str], bool]]:
    targets = [_normalize_rel(f) for f in focus_files if str(f or "").strip()]
    if not targets:
        targets = []
    module_roots: list[str] = []
    for target in targets:
        parts = target.split("/")
        root = "/".join(parts[:-1]) if len(parts) > 1 else ""
        module_roots.append(root)
    def _in_module(path: str) -> bool:
        p = _normalize_rel(path)
        for root in module_roots:
            if not root:
                return True
            if p == root or p.startswith(root + "/"):
                return True
        return False
    return {
        "target": lambda path: any(_row_matches_file(path, t) for t in targets),
        "module": _in_module if targets else (lambda path: False),
        "project": lambda path: True,
    }


def rejected_request_metrics(directory: str) -> dict[str, Any] | None:
    """Retain measured usage after parsing fails. A rejected reply has no pass rate."""
    if not directory:
        return None
    result = _read_json(Path(directory) / "batch_results.json")
    if not isinstance(result, Mapping) or result.get("accepted_request_count") != 0:
        return None
    rows = result.get("requests")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, Mapping) for r in rows):
        return None
    codes = sorted({c for r in rows if isinstance(c := r.get("error_kind"), str)
                    and re.fullmatch(r"[A-Za-z0-9_]{1,64}", c)})
    if not codes:
        return None
    note = "输出未被接受（" + "、".join(codes[:4]) + "）。"
    if any("truncated" in c for c in codes):
        note += "请减少单次用例数量，核对回复末尾和输出上限。"
    def measured(key):
        values = [r.get(key) for r in rows]
        if not all(_is_finite_number(n) and n >= 0 and (key == "seconds" or type(n) is int) for n in values):
            return None
        total = sum(values)
        return total if _is_finite_number(total) else None

    return {"available": False, "original_generation_success": False, "diagnostic": note,
            "original_failure_category": codes[0], "final_failure_category": codes[0],
            "tokens": {k: measured(k) for k in ("input_tokens", "output_tokens", "total_tokens")},
            "inference_seconds": measured("seconds")}


def _tokens_and_time(exp_dir: Path) -> dict[str, Any]:
    from utt.model_lab import group_calls

    doc = _read_json(exp_dir / "model_calls.json")
    calls: list[Any] = []
    if isinstance(doc, dict):
        calls = doc.get("calls") if isinstance(doc.get("calls"), list) else [doc]
    elif isinstance(doc, list):
        calls = doc
    calls, repeated, disputed = group_calls(calls)
    prompt_tokens = completion_tokens = total_tokens = 0
    seconds = 0.0
    calls_ok = 0
    calls_count = 0
    for call in calls:
        if not isinstance(call, dict):
            continue
        calls_count += 1
        if str(call.get("status") or "") == "ok":
            calls_ok += 1
        usage = call.get("usage") if isinstance(call.get("usage"), dict) else {}
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        tt = usage.get("total_tokens")
        if _is_finite_number(pt):
            prompt_tokens += int(pt)
        if _is_finite_number(ct):
            completion_tokens += int(ct)
        if _is_finite_number(tt):
            total_tokens += int(tt)
        elif _is_finite_number(pt) or _is_finite_number(ct):
            total_tokens += int(pt or 0) + int(ct or 0)
        sec = call.get("duration_seconds")
        if not _is_finite_number(sec):
            sec = usage.get("seconds")
        if _is_finite_number(sec):
            seconds += float(sec)
    return {"input_tokens": prompt_tokens, "output_tokens": completion_tokens,
            "total_tokens": total_tokens, "inference_seconds": round(seconds, 3),
            "model_calls": calls_count, "successful_model_calls": calls_ok,
            "duplicate_ids": len(repeated), "disputed_ids": len(disputed)}


def _count_new_valid_tests(exp_dir: Path, final_attempt: Path | None,
                           original_exec: Mapping[str, Any] | None,
                           repair_summary: Mapping[str, Any] | None,
                           *, project_dir: Any = None) -> dict[str, Any]:
    """统计新增有效测试数量（P1-07：仅按生成文件与已执行用例身份对齐的真实执行证据计数）。

    - 有完整逐例记录且无新增文件匹配 → count=0；
    - 报告缺失/损坏/无法可靠映射旧新测试 → count=None（status=unknown）；
    - 静态测试函数数与按通过率估算值单独列示，绝不混入实测有效数。
    """
    from utt import coverage_contribution as cc
    attempt_dir = Path(final_attempt) if final_attempt is not None else None
    generated_files: list[str] = []
    for source in ((attempt_dir / "inputs" / "generated_files.json") if attempt_dir else None,
                   exp_dir / "generated_files.json"):
        if source is not None and Path(source).is_file():
            data = _read_json(Path(source))
            if isinstance(data, list) and data:
                generated_files = [_normalize_rel(x) for x in data if _normalize_rel(x)]
                break
    generated_set = set(generated_files)
    search_roots: list[Path] = []
    if attempt_dir is not None:
        search_roots.append(attempt_dir / "executed_tests")
    search_roots.append(exp_dir / "generated_tests")
    static_info = cc.analyze_static_generated_tests(generated_files, search_roots)
    # 既有测试候选：来自项目目录真实测试文件 + 执行记录中不属于生成文件的测试文件
    existing: set[str] = set()
    resolved_project = str(project_dir or "")
    if not resolved_project:
        run_doc = _read_json(exp_dir / "run.json")
        if isinstance(run_doc, dict):
            resolved_project = str(run_doc.get("project_dir") or "")
    if resolved_project and Path(resolved_project).is_dir():
        try:
            for rel in cc.discover_project_test_files(Path(resolved_project)):
                if rel not in generated_set:
                    existing.add(rel)
        except Exception:  # noqa: BLE001
            pass
    if attempt_dir is not None and (attempt_dir / "execution_summary.json").is_file():
        summary_doc = _read_json(attempt_dir / "execution_summary.json") or {}
        metrics_doc = summary_doc.get("metrics") if isinstance(summary_doc, dict) else {}
        if isinstance(metrics_doc, dict):
            for report in metrics_doc.values():
                if not isinstance(report, dict):
                    continue
                for case in report.get("test_cases") or []:
                    if not isinstance(case, dict):
                        continue
                    cf = _normalize_rel(str(case.get("file") or ""))
                    if not cf or cf in generated_set:
                        continue
                    if any(cf == g or cf.endswith("/" + g) or g.endswith("/" + cf)
                           for g in generated_set):
                        continue
                    cf_tail = cf.rsplit("/", 1)[-1]
                    if any(g.rsplit("/", 1)[-1] == cf_tail for g in generated_set):
                        # 文件名与生成文件同名（仅目录未知）时保守不归类为既有测试
                        continue
                    if cc._is_test_rel_path(cf):
                        existing.add(cf)
    generated_only_suite: dict[str, Any] | None = None
    cov_doc = _read_json(exp_dir / "coverage_contribution.json")
    if isinstance(cov_doc, dict):
        gen_info = cov_doc.get("generated") if isinstance(cov_doc.get("generated"), Mapping) else {}
        exec_info = gen_info.get("generated_only_execution")
        if isinstance(exec_info, Mapping) and exec_info.get("counts_reliable") is True:
            generated_only_suite = {
                "counts_reliable": True,
                "test_counts": dict(exec_info.get("test_counts") or {}),
            }
    detail = cc.evaluate_attempt_test_effectiveness(
        attempt_dir,
        generated_files=generated_files,
        existing_files=sorted(existing),
        static_info=static_info,
        generated_only_suite=generated_only_suite,
    )
    detail = dict(detail)
    detail.setdefault("estimated", False)
    detail["static_valid_test_count"] = int(static_info.get("static_valid_test_count") or 0)
    detail["static_test_count"] = int(static_info.get("static_test_count") or 0)
    detail["new_test_file_count"] = int(static_info.get("new_test_file_count") or len(generated_files))
    detail["files"] = list(static_info.get("files") or [])
    detail["legacy_original_exec_ignored"] = {
        "passed": (original_exec or {}).get("counts", {}).get("passed") if isinstance(original_exec, Mapping) else None,
        "total": (original_exec or {}).get("counts", {}).get("total") if isinstance(original_exec, Mapping) else None,
        "note": "旧口径执行总数仅作背景记录，不用于推算新增有效测试数。",
    }
    return detail


def _generation_quality(*, passed, total, new, hit, issues, limit, repaired):
    """Independent of lifecycle success and marginal coverage. Missing evidence cannot pass."""
    failed, unknown, review = [], [], []
    count, discovered = new.get("count"), new.get("discovered_new_test_count")
    static, valid = new.get("static_test_count"), new.get("static_valid_test_count")
    if type(total) is not int or type(passed) is not int or total <= 0 or not 0 <= passed <= total:
        unknown.append("缺少完整的执行结果")
    elif passed != total:
        failed.append(f"最终执行仅通过 {passed}/{total}")
    if type(count) is not int:
        unknown.append("无法核实新增用例身份")
    elif count <= 0:
        failed.append("没有通过的新增用例")
    elif type(discovered) is not int:
        unknown.append("缺少新增用例收集记录")
    elif count != discovered or new.get("unexecuted_new_test_count"):
        failed.append("新增用例未全部执行通过")
    if hit is False:
        failed.append("通过的新增用例没有有效命中目标")
    elif hit is not True:
        unknown.append("缺少用例级目标执行证据")
    if issues is None or type(static) is not int or static <= 0 or type(valid) is not int:
        unknown.append("静态诊断不完整")
    elif valid < static:
        failed.append("存在无效测试函数")
    errors = [i for i in (issues or []) if i.get("severity") == "error"]
    if errors:
        failed.append(f"仍有 {len(errors)} 项静态错误")
    if type(limit) is int and 0 < limit <= 512 and type(static) is int and static > 1:
        review.append(f"短输出要求单个测试，实际生成 {static} 个，已全部保留")
    status = "failed" if failed else "incomplete" if unknown else "needs_review" if review else "verified"
    labels = dict(failed="未通过", incomplete="证据不足", needs_review="待复核", verified="验证通过")
    return dict(status=status, label=labels[status], source="repaired" if repaired else "original",
                reasons=failed + unknown + review, issues=errors[:12], issue_count=len(errors))


def _generation_checks(exp_dir, run, new, target, passed, total, repaired, contents, directory, od, entries):
    """Inspect the actual final files. Preserve pre-repair issues independently."""
    unit = run.get("target_unit") or {}
    if (not isinstance(unit, Mapping) or unit.get("target_kind") not in {"function", "method"}
            or not str(unit.get("target", "")).endswith(".py")):
        return None
    def compact(analyses):
        if not analyses or any(not isinstance(a, dict) or not isinstance(a.get("issues"), list) for a in analyses):
            return None
        return [dict(code=_safe_text(i.get("code"), 80), line=i.get("line"), severity="error",
                     message=_safe_text(i.get("message"), 240), path=_safe_text(a.get("path"), 160))
                for a in analyses for i in a["issues"] if isinstance(i, dict) and i.get("severity") == "error"]
    original = compact([a for entry in entries if isinstance(entry, dict) for a in (entry.get("analysis") or [])])
    if not original and repaired:
        report = _read_json(exp_dir / "repair" / "repair_report.json")
        if isinstance(report, dict):
            source = report.get("original") or {}
            original = compact((source.get("static_validation") or {}).get("analyses"))
    issues = None
    if directory and Path(directory).is_dir() and contents and len(contents) == new.get("new_test_file_count"):
        try:
            index = od.build_python_project_index(directory)
            issues = compact([od.analyze_python_test_content(code, test_path=name, project_index=index,
                              project_dir=directory) for name, code in contents.items() if name.endswith(".py")])
        except (OSError, ValueError, RecursionError, SyntaxError):
            pass
    limit = ((run.get("parameter_resolution") or {}).get("max_new_tokens") or {}).get("resolved")
    if str(run.get("model_mode")).lower() != "aup":
        limit = None
    result = _generation_quality(passed=passed, total=total, new=new, hit=target.get("target_effectively_tested"),
                                 issues=issues, limit=limit, repaired=repaired)
    result["original_issues"] = ((original if repaired else issues) or [])[:12]
    return result


def collect_experiment_v35_metrics(exp_dir: str | Path | None, *, focus_files: Any = None,
                                   project_dir: Any = None, task_wall_seconds: float | None = None,
                                   fallback_result: Mapping[str, Any] | None = None,
                                   batch_max_credits_total: Any = None) -> dict[str, Any]:
    """从实验目录采集 v3.5.0 批量对比指标（不修改实验产物）。"""
    empty: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "available": False,
        "definition": {"original_pass_rate": "原始模型生成测试（修复前）通过率",
                       "repaired_pass_rate": "有限自动修复后最终通过率；与原始通过率分开统计",
                       "coverage_scopes": "target=目标文件；module=目标文件所在模块/目录；project=全部被测源码"},
    }
    if exp_dir is None:
        return empty
    exp_dir = Path(exp_dir)
    if not exp_dir.is_dir():
        return {**empty, "error": "实验目录不存在"}
    try:
        from utt import test_repair as tr
        from utt import output_diagnostics as od
        import project_runner as runner
    except Exception as exc:  # noqa: BLE001
        return {**empty, "error": f"模板模块不可用：{_safe_text(exc, 200)}"}
    run = _read_json(exp_dir / "run.json")
    if not isinstance(run, dict):
        return {**empty, "error": "run.json 缺失或损坏"}
    focus = [str(x) for x in (focus_files or run.get("focus_files") or [])]
    attempts = tr.round_review.ordered_attempts(
        p for p in (exp_dir / "attempts").glob("run-*") if p.is_dir())
    original_attempt = next((p for p in attempts if "-original-" in p.name), None) \
        or next((p for p in attempts if "-reviewed-" in p.name), None) \
        or (attempts[0] if attempts else None)
    repair_summary = tr.load_repair_summary(exp_dir)
    if repair_summary is None and isinstance(run.get("repair"), dict):
        repair_summary = run.get("repair")
    original_exec = tr.summarize_attempt_execution(original_attempt) if original_attempt else None
    original_passed = original_total = None
    original_rate = None
    original_category = ""
    if repair_summary is not None:
        original_passed = repair_summary.get("original_passed")
        original_total = repair_summary.get("original_total")
        original_rate = repair_summary.get("original_pass_rate")
        original_category = (repair_summary.get("original_classification") or {}).get("category") or ""
    elif original_exec is not None:
        original_passed = original_exec.get("passed")
        original_total = original_exec.get("total")
        original_rate = original_exec.get("pass_rate")
        original_category = (original_exec.get("classification") or {}).get("category") or ""
    if repair_summary is not None:
        repaired_passed = repair_summary.get("repaired_passed")
        repaired_total = repair_summary.get("repaired_total")
        repaired_rate = repair_summary.get("repaired_pass_rate")
        final_category = (repair_summary.get("final_classification") or {}).get("category") or ""
        rounds = repair_summary.get("rounds") or []
        rounds_total = len(rounds)
        rounds_accepted = sum(1 for r in rounds if r.get("accepted"))
        round_dead = sum(1 for r in rounds if str(r.get("accepted_reason") or "").startswith("duplicate_prompt"))
        repair_applied = bool(repair_summary.get("repair_applied"))
        final_code_source = repair_summary.get("final_code_source") or ("original" if not repair_applied else "")
        repair_resources = repair_summary.get("resources") or {}
    else:
        repaired_passed, repaired_total, repaired_rate = original_passed, original_total, original_rate
        final_category = original_category
        rounds_total = rounds_accepted = 0
        round_dead = 0
        repair_applied = False
        final_code_source = "original"
        repair_resources = {"model_repair_calls": 0, "input_tokens": 0, "output_tokens": 0,
                            "cloud_credits": 0.0, "repair_wall_seconds": 0.0}
    # 最终 attempt：优先最后一次被接受的修复复测 attempt
    final_attempt = original_attempt
    if repair_summary is not None:
        for item in reversed(repair_summary.get("rounds") or []):
            if item.get("accepted") and item.get("attempt"):
                candidate = exp_dir / "attempts" / str(item["attempt"])
                if candidate.is_dir():
                    final_attempt = candidate
                    break
    # 输出完整性/语法诊断
    diag_doc = _read_json(exp_dir / "output_diagnostics.json") or {}
    entries = diag_doc.get("entries") if isinstance(diag_doc, dict) else None
    entries = entries if isinstance(entries, list) else []
    code_complete_rate = None
    syntax_pass_rate = None
    diag_basis = "not_available"
    if entries:
        total_e = len(entries)
        complete_e = sum(1 for e in entries if isinstance(e, dict) and e.get("complete") is True)
        code_complete_rate = round(complete_e / total_e, 4)
        syntax_known = [e for e in entries if isinstance(e, dict) and isinstance(e.get("syntax_ok"), bool)]
        if syntax_known:
            syntax_pass_rate = round(sum(1 for e in syntax_known if e["syntax_ok"]) / len(syntax_known), 4)
        diag_basis = "output_diagnostics_entries"
    elif isinstance(run.get("repair"), dict) or repair_summary is not None:
        code_complete_rate = 1.0 if (exp_dir / "generated_files.json").is_file() else 0.0
        syntax_pass_rate = 1.0 if (original_exec or {}).get("counts", {}).get("total", 0) else 0.0
        diag_basis = "fallback_generated_files_presence"
    generation_ok = bool((exp_dir / "generated_files.json").is_file())
    discovery_ok = bool(original_total and original_total > 0) if original_total is not None else False
    # 覆盖率（v3.5.4 P1：四范围 = 目标符号 / 目标文件 / 所属模块 / 整个项目）
    # 注意：feedback_evidence.coverage_totals 按 focus_files 过滤，仅用于目标文件范围兼容；
    # module/project 必须使用完整覆盖率报告行（coverage_project_totals）或 coverage_contribution.scopes。
    feedback = _read_json(final_attempt / "feedback.json") if final_attempt else None
    fb = feedback if isinstance(feedback, Mapping) else {}
    cov_report = _read_json(exp_dir / "coverage_contribution.json")
    from utt import coverage_stats as _cov_stats
    coverage_metrics = _cov_stats.compute_coverage_metrics(
        rows_full=fb.get("coverage_project_totals"),
        rows_legacy=fb.get("coverage_totals"),
        focus_files=focus,
        cov_report=cov_report if isinstance(cov_report, Mapping) else None,
        project_dir=project_dir or run.get("project_dir"),
        target_unit=run.get("target_unit") if isinstance(run.get("target_unit"), Mapping) else None,
        source_meta={"feedback_coverage_reports": fb.get("coverage_reports") or [],
                     "feedback_coverage_project_meta": fb.get("coverage_project_meta") or {}},
    )
    scopes = {"target": coverage_metrics["target_file"],
              "module": coverage_metrics["module"],
              "project": coverage_metrics["project"]}
    coverage_available = bool(coverage_metrics.get("available"))
    project_scope = scopes.get("project") or {}
    tokens = _tokens_and_time(exp_dir)
    new_valid = _count_new_valid_tests(exp_dir, final_attempt, original_exec, repair_summary,
                                       project_dir=project_dir or run.get("project_dir"))
    # 云端积分（v3.5.4 P2：真实 launch_ledger v1 + 旧版扁平账本兼容；共享会话不重复分摊）
    from utt import credit_ledger as _credit_ledger
    aup_exec = _read_json(exp_dir / "aup_execution.json")
    run_mode = str(run.get("model_mode") or "")
    session_doc = _read_json(exp_dir / "aup_session.json")
    session_doc = session_doc if isinstance(session_doc, Mapping) else {}
    if run_mode.lower() == "aup":
        parsed_credits = _credit_ledger.parse_aup_credit_ledger(
            aup_exec if isinstance(aup_exec, Mapping) else None)
        simulated = False
        if isinstance(aup_exec, Mapping):
            simulated = bool(aup_exec.get("simulated") or aup_exec.get("mock")
                             or str(aup_exec.get("mode") or "").strip().lower() == "mock")
        shared_session = bool(session_doc.get("shared_session"))
        credits = _credit_ledger.build_task_credit_metrics(
            parsed_credits, run_mode="aup", shared_session=shared_session,
            session=session_doc if shared_session else None,
            task_max_credits=run.get("aup_max_credits"),
            batch_max_credits_total=(session_doc.get("batch_max_credits_total")
                                     if session_doc.get("batch_max_credits_total") is not None
                                     else batch_max_credits_total),
            simulated=simulated,
        )
        if shared_session:
            credits["session_id"] = str(session_doc.get("session_id") or "")
            credits["session_request_count"] = session_doc.get("request_count")
            credits["session_task_count"] = len(session_doc.get("task_ids") or []) or None
            if isinstance(credits.get("session_share"), dict):
                credits["session_unsettled_upper_bound"] = credits["session_share"].get("session_unsettled_upper_bound")
                credits["session_settled_actual"] = credits["session_share"].get("session_settled_actual")
        attempt_walls = []
        for path in attempts:
            summary = _read_json(path / "execution_summary.json") or {}
            if isinstance(summary, dict) and _is_finite_number(summary.get("wall_seconds")):
                attempt_walls.append(float(summary["wall_seconds"]))
        attempted_seconds = round(sum(attempt_walls), 3)
    else:
        credits = _credit_ledger.build_task_credit_metrics(
            {}, run_mode=run_mode, task_max_credits=run.get("aup_max_credits"),
            batch_max_credits_total=batch_max_credits_total)
        attempted_seconds = 0.0
    total_seconds = round(float(task_wall_seconds or 0.0), 3) if task_wall_seconds is not None else None
    original_cov_summary = (repair_summary or {}).get("original_coverage") if repair_summary else None
    final_cov_summary = (repair_summary or {}).get("final_coverage") if repair_summary else None
    if isinstance(cov_report, dict):
        cov_comparable = cov_report.get("comparable")
        cov_comparable = bool(cov_comparable) if isinstance(cov_comparable, bool) else None
        cov_comparability = dict(cov_report.get("comparability") or {}) \
            if isinstance(cov_report.get("comparability"), Mapping) else {}
        baseline_vs_combined = {
            "available": bool(cov_report.get("available")),
            "comparable": cov_comparable,
            "comparability": cov_comparability,
            "basis": str(cov_report.get("basis") or ""),
            "observed_basis": str(cov_report.get("observed_basis") or ""),
            "branch_supported": bool(cov_report.get("branch_supported")),
            "baseline": cov_report.get("baseline"),
            "observed": cov_report.get("observed"),
            "generated": cov_report.get("generated"),
            "scopes": cov_report.get("scopes"),
            "before_repair_scopes": cov_report.get("before_repair_scopes"),
            "repair_vs_new_test_attribution": cov_report.get("repair_vs_new_test_attribution"),
            "collection_wall_seconds": cov_report.get("collection_wall_seconds"),
            "extra_suite_wall_seconds": cov_report.get("extra_suite_wall_seconds"),
        }
        contribution = {
            "basis": str(cov_report.get("basis") or "same_source_snapshot_set_difference(B_combined - A_baseline)"),
            "available": bool(cov_report.get("available")),
            "comparable": cov_comparable,
            "comparability": cov_comparability,
            "observed": cov_report.get("observed"),
            "baseline_vs_combined": baseline_vs_combined,
            "scopes": cov_report.get("scopes"),
            "baseline": cov_report.get("baseline"),
            "generated": cov_report.get("generated"),
            "target_execution": cov_report.get("target_execution"),
            "original_suite": original_cov_summary,
            "final_suite": final_cov_summary,
        }
    else:
        baseline_vs_combined = {
            "available": False,
            "comparable": False,
            "comparability": {"comparable": False, "status": "unavailable",
                              "reason": "coverage_contribution_report_missing"},
            "basis": "coverage_contribution_report_missing",
            "reason": "coverage_contribution.json 未生成或不可读；不虚构新增覆盖率数值",
            "scopes": None,
        }
        contribution = {
            "basis": "coverage_contribution_report_missing（同一源码快照的 Suite A vs Suite B 集合差集未采集；不虚构数值）",
            "available": False,
            "comparable": False,
            "comparability": {"comparable": False, "status": "unavailable",
                              "reason": "coverage_contribution_report_missing"},
            "observed": None,
            "baseline_vs_combined": baseline_vs_combined,
            "original_suite": original_cov_summary,
            "final_suite": final_cov_summary,
        }
    if isinstance(original_cov_summary, Mapping) and isinstance(final_cov_summary, Mapping):
        for kind, ckey in (("line", "line_covered"), ("branch", "branch_covered")):
            old_v, new_v = original_cov_summary.get(ckey), final_cov_summary.get(ckey)
            contribution[f"{kind}_delta_by_repair"] = (int(new_v) - int(old_v)
                                                     if isinstance(old_v, int) and isinstance(new_v, int) else None)
    gen_contents = {}
    # P1-04：目标符号/行号范围实际覆盖核验
    try:
        from utt import coverage_contribution as cc
        gen_files: list[str] = []
        for gsrc in ((final_attempt / "inputs" / "generated_files.json") if final_attempt else None,
                     exp_dir / "generated_files.json"):
            if gsrc is not None and Path(gsrc).is_file():
                raw_g = _read_json(Path(gsrc))
                if isinstance(raw_g, list) and raw_g:
                    gen_files = [_normalize_rel(str(x)) for x in raw_g if _normalize_rel(str(x))]
                    break
        gen_contents: dict[str, str] = {}
        for rel in gen_files:
            for root in ([final_attempt / "executed_tests"] if final_attempt else []) + [exp_dir / "generated_tests"]:
                cand = Path(root) / rel
                if cand.is_file():
                    try:
                        gen_contents[rel] = cand.read_text(encoding="utf-8-sig")
                    except (OSError, UnicodeDecodeError):
                        pass
                    break
        target_unit = run.get("target_unit") if isinstance(run.get("target_unit"), Mapping) else {}
        passed_new = new_valid.get("passed_new_test_count") if isinstance(new_valid, Mapping) else None
        target_verification = cc.verify_target_symbol_exercised(
            target_unit=target_unit, generated_contents=gen_contents,
            passed_new_test_count=passed_new if type(passed_new) is int else None,
            coverage_contribution=cov_report if isinstance(cov_report, dict) else None)
    except Exception as exc:  # noqa: BLE001
        target_verification = {"target_effectively_tested": None, "status": "unknown",
                               "reason": "target_verification_error",
                               "evidence_basis": "none", "evidence_quality": "unknown",
                               "error": _safe_text(exc, 200)}
    return {
        "schema_version": SCHEMA_VERSION, "available": True,
        "experiment": exp_dir.name, "experiment_dir": str(exp_dir),
        "project_dir": str(project_dir or run.get("project_dir") or ""),
        "scale": run.get("project_scale") or run.get("task_scale") or None,
        "model": run.get("model") or "", "model_mode": str(run.get("model_mode") or ""),
        "model_id": (run.get("model_selection") or {}).get("model_id") if isinstance(run.get("model_selection"), dict) else "",
        "focus_files": focus,
        "target_unit": run.get("target_unit"),
        "parameter_resolution": run.get("parameter_resolution"),
        "original_generation_success": generation_ok,
        "code_completeness_rate": code_complete_rate,
        "syntax_pass_rate": syntax_pass_rate,
        "diagnostics_basis": diag_basis,
        "test_discovery_success": discovery_ok,
        "original_passed": original_passed, "original_total": original_total,
        "original_pass_rate": original_rate,
        "original_failure_category": original_category,
        "repaired_passed": repaired_passed, "repaired_total": repaired_total,
        "repaired_pass_rate": repaired_rate,
        "final_failure_category": final_category,
        "repair_applied": repair_applied, "final_code_source": final_code_source,
        "repair_rounds_total": rounds_total, "repair_rounds_accepted": rounds_accepted,
        "repair_dead_calls_skipped": round_dead,
        "repair_resources": repair_resources,
        "new_valid_tests": new_valid.get("count"), "new_valid_tests_detail": new_valid,
        "new_valid_tests_status": new_valid.get("status"),
        "new_valid_tests_basis": new_valid.get("basis"),
        "static_valid_test_count": new_valid.get("static_valid_test_count"),
        "target_verification": target_verification,
        "generation_quality": _generation_checks(exp_dir, run, new_valid, target_verification, repaired_passed,
            repaired_total, repair_applied, gen_contents, project_dir or run.get("project_dir"), od, entries),
        "coverage": {
            **coverage_metrics,
            "available": coverage_available,
            "target": scopes.get("target"), "module": scopes.get("module"), "project": scopes.get("project"),
            "line": (project_scope.get("line") if project_scope else None),
            "branch": (project_scope.get("branch") if project_scope else None),
            "scope_definition": coverage_metrics.get("scope_definition"),
            "original_final_coverage_summary": original_cov_summary,
            "final_coverage_summary": final_cov_summary,
            "contribution": contribution,
        },
        "tokens": tokens,
        "inference_seconds": tokens["inference_seconds"],
        "attempt_seconds": attempted_seconds,
        "total_seconds": total_seconds,
        "cloud_credits": credits,
        "not_counted_as_original_success": True,
        "definitions": {
            "original_pass_rate": "原始模型生成测试（修复前）通过率",
            "repaired_pass_rate": "修复后最终通过率（与原始分开记录，不冒充原始成功）",
            "new_valid_tests": "仅按生成测试文件与最终执行逐例记录身份对齐后的 passed 新增用例数；未知为 null，不按静态数或总通过率推算",
            "coverage.contribution": "同一源码快照下 Suite A（既有测试）vs Suite B（既有+新增）vs Suite C（仅新增）的行/分支集合差集；仅当可比基线正常时 added_* 才为可靠提升",
            "coverage.contribution.comparable": "comparable=false（基线失败/超时/全跳过/快照缺失/覆盖不可用）时，保留原始观测覆盖数据，added_*/percent_delta 为 null 且不参与正常提升统计；原始观测差见 observed_delta",
            "target_verification": ("目标函数有效测试：需仅新增测试中实际执行目标函数体且用例 pytest 结果为 passed 的新增测试"
                                    "（仅新增套件函数体可执行行覆盖或 Python 调用跟踪 + pytest 用例级归因）；"
                                    "仅引用函数名/定义行覆盖/联合覆盖/无关测试通过/目标仅在失败或跳过测试中执行不构成有效证据；"
                                    "证据不足或无法归因返回 null(unknown)，不夸大断言质量"),
            "cloud_credits.settled_actual": "仅账本/账单已结算实际费用；未结算为 null",
        },
    }


# ---------------------------------------------------------------------------
# 五、汇总与导出
# ---------------------------------------------------------------------------

_EXPORT_COLUMNS = (
    "task_id", "status", "project_name", "scale", "model_label", "model_mode", "model",
    "group_id", "focus_files", "target_symbol", "repeat_index", "original_generation_success", "code_completeness_rate",
    "syntax_pass_rate", "test_discovery_success", "original_passed", "original_total",
    "original_pass_rate", "repaired_passed", "repaired_total", "repaired_pass_rate",
    "generation_quality", "generation_quality_label", "generation_quality_source", "generation_quality_notes",
    "new_valid_tests", "new_valid_tests_status", "new_valid_tests_basis",
    "static_valid_test_count", "target_effectively_tested", "target_verification_status",
    "target_verification_reason", "target_execution_basis", "target_execution_quality",
    "target_body_executed", "target_executed_in_any_test", "target_executed_test_count",
    "target_passed_test_count", "target_failed_test_count", "target_skipped_test_count",
    "target_xfail_test_count", "target_xpass_test_count", "target_passing_test_verified",
    "target_attribution_status", "target_attribution_reason", "target_attribution_method",
    "coverage_contribution_available", "coverage_contribution_comparable",
    "coverage_contribution_comparability_reason", "baseline_status", "baseline_abnormal",
    "baseline_classification", "generated_only_comparable",
    "coverage_contribution_added_lines", "coverage_contribution_added_branches",
    "repair_applied", "final_code_source",
    "repair_rounds_total", "repair_rounds_accepted", "line_coverage_percent",
    "branch_coverage_percent", "target_line_coverage_percent", "target_branch_coverage_percent",
    "module_line_coverage_percent", "module_branch_coverage_percent",
    "project_line_coverage_percent", "project_branch_coverage_percent",
    "target_symbol_line_coverage_percent", "target_symbol_branch_coverage_percent",
    "target_file_line_covered", "target_file_line_total", "target_file_branch_covered", "target_file_branch_total",
    "target_symbol_line_covered", "target_symbol_line_total", "target_symbol_branch_covered", "target_symbol_branch_total",
    "module_line_covered", "module_line_total", "module_branch_covered", "module_branch_total",
    "project_line_covered", "project_line_total", "project_branch_covered", "project_branch_total",
    "target_symbol_branch_applicable", "target_file_branch_applicable",
    "module_branch_applicable", "project_branch_applicable",
    "coverage_data_source",
    "input_tokens", "output_tokens", "inference_seconds", "total_seconds",
    "cloud_credits_settled_actual", "cloud_credits_unsettled_upper_bound",
    "cloud_credits_settlement_status", "cloud_credits_estimated_upper_bound",
    "cloud_credits_authorized_budget", "cloud_credits_remaining_executable_budget",
    "cloud_credits_observed_debit_reference", "cloud_credits_launch_count",
    "cloud_credits_cost_attribution", "cloud_credits_session_id",
    "cloud_credits_session_unsettled_upper_bound", "cloud_credits_session_settled_actual",
    "cloud_credits_mock_simulated", "cloud_credits_ledger_valid",
    "gpu_session_id", "gpu_session_shared",
    "original_failure_category", "final_failure_category", "experiment", "error",
)


def _flatten_task(task: Mapping[str, Any]) -> dict[str, Any]:
    metrics = task.get("metrics") if isinstance(task.get("metrics"), Mapping) else {}
    cov = metrics.get("coverage") if isinstance(metrics.get("coverage"), Mapping) else {}
    credits = metrics.get("cloud_credits") if isinstance(metrics.get("cloud_credits"), Mapping) else {}
    tokens = metrics.get("tokens") if isinstance(metrics.get("tokens"), Mapping) else {}
    quality = metrics.get("generation_quality") or {}
    notes = list(quality.get("reasons", []))
    notes.extend(f"第 {issue.get('line', 0)} 行 {issue['message']}" for issue in quality.get("issues", []))
    nv_detail = metrics.get("new_valid_tests_detail") if isinstance(metrics.get("new_valid_tests_detail"), Mapping) else {}
    target_verif = metrics.get("target_verification") if isinstance(metrics.get("target_verification"), Mapping) else {}
    target_attrib = target_verif.get("target_attribution") if isinstance(target_verif.get("target_attribution"), Mapping) else {}
    contrib = cov.get("contribution") if isinstance(cov.get("contribution"), Mapping) else {}
    bvc = contrib.get("baseline_vs_combined") if isinstance(contrib.get("baseline_vs_combined"), Mapping) else {}
    bvc_scopes = bvc.get("scopes") if isinstance(bvc.get("scopes"), Mapping) else {}
    project_diff = bvc_scopes.get("project") if isinstance(bvc_scopes.get("project"), Mapping) else {}
    line_diff = project_diff.get("line") if isinstance(project_diff.get("line"), Mapping) else {}
    branch_diff = project_diff.get("branch") if isinstance(project_diff.get("branch"), Mapping) else {}
    baseline_info = bvc.get("baseline") if isinstance(bvc.get("baseline"), Mapping) else \
        (contrib.get("baseline") if isinstance(contrib.get("baseline"), Mapping) else {})
    comparability = bvc.get("comparability") if isinstance(bvc.get("comparability"), Mapping) else \
        (contrib.get("comparability") if isinstance(contrib.get("comparability"), Mapping) else {})
    generated_info = bvc.get("generated") if isinstance(bvc.get("generated"), Mapping) else \
        (contrib.get("generated") if isinstance(contrib.get("generated"), Mapping) else {})
    coverage_comparable = bvc.get("comparable")
    if coverage_comparable is None:
        coverage_comparable = contrib.get("comparable") if "comparable" in contrib else None
    def _cov_pct(scope: Any) -> Any:
        if isinstance(scope, Mapping):
            line = scope.get("line")
            if isinstance(line, Mapping):
                return line.get("percent")
        return None
    def _cov_branch_pct(scope: Any) -> Any:
        if isinstance(scope, Mapping):
            branch = scope.get("branch")
            if isinstance(branch, Mapping):
                return branch.get("percent")
        return None
    cov_scopes = cov.get("scopes") if isinstance(cov.get("scopes"), Mapping) else {}

    def _scope_obj(name: str, fallback: str = "") -> dict[str, Any]:
        obj = cov_scopes.get(name) if isinstance(cov_scopes.get(name), Mapping) else None
        if not obj and name in cov and isinstance(cov.get(name), Mapping):
            obj = cov.get(name)
        if not obj and fallback:
            obj = cov.get(fallback) if isinstance(cov.get(fallback), Mapping) else None
        return dict(obj) if isinstance(obj, Mapping) else {}

    def _scope_kind(scope: Mapping[str, Any], kind: str) -> tuple[Any, Any, Any, Any]:
        block = scope.get(kind) if isinstance(scope.get(kind), Mapping) else {}
        return (block.get("percent"), block.get("covered"), block.get("total"), block.get("applicable"))

    _ts = _scope_obj("target_symbol")
    _tf = _scope_obj("target_file", fallback="target")
    _md = _scope_obj("module")
    _pj = _scope_obj("project")
    _ts_l, _ts_lc, _ts_lt, _ = _scope_kind(_ts, "line")
    _ts_b, _ts_bc, _ts_bt, _ts_ba = _scope_kind(_ts, "branch")
    _tf_l, _tf_lc, _tf_lt, _ = _scope_kind(_tf, "line")
    _tf_b, _tf_bc, _tf_bt, _tf_ba = _scope_kind(_tf, "branch")
    _md_l, _md_lc, _md_lt, _ = _scope_kind(_md, "line")
    _md_b, _md_bc, _md_bt, _md_ba = _scope_kind(_md, "branch")
    _pj_l, _pj_lc, _pj_lt, _ = _scope_kind(_pj, "line")
    _pj_b, _pj_bc, _pj_bt, _pj_ba = _scope_kind(_pj, "branch")
    _share = credits.get("session_share") if isinstance(credits.get("session_share"), Mapping) else {}
    row = {
        "task_id": task.get("task_id"), "status": task.get("status"),
        "project_name": task.get("project_name"), "scale": task.get("scale"),
        "model_label": task.get("model_label"), "model_mode": task.get("model_mode"),
        "model": task.get("model"), "focus_files": ",".join(task.get("focus_files") or []),
        "target_symbol": (task.get("target_unit") or {}).get("symbol") or "",
        "group_id": _canonical_hash([task.get("project_dir") or task.get("project_name"),
                                     task.get("model_identity") or [task.get("model_mode"),
                                     task.get("model_id"), task.get("model")]])[:16],
        "repeat_index": task.get("repeat_index"),
        "original_generation_success": metrics.get("original_generation_success"),
        "code_completeness_rate": metrics.get("code_completeness_rate"),
        "syntax_pass_rate": metrics.get("syntax_pass_rate"),
        "test_discovery_success": metrics.get("test_discovery_success"),
        "original_passed": metrics.get("original_passed"), "original_total": metrics.get("original_total"),
        "original_pass_rate": metrics.get("original_pass_rate"),
        "repaired_passed": metrics.get("repaired_passed"), "repaired_total": metrics.get("repaired_total"),
        "repaired_pass_rate": metrics.get("repaired_pass_rate"),
        "generation_quality": quality.get("status"),
        "generation_quality_label": quality.get("label"),
        "generation_quality_source": quality.get("source"),
        "generation_quality_notes": " / ".join(notes),
        "new_valid_tests": metrics.get("new_valid_tests"),
        "new_valid_tests_status": metrics.get("new_valid_tests_status") or nv_detail.get("status") or "unknown",
        "new_valid_tests_basis": metrics.get("new_valid_tests_basis") or nv_detail.get("basis") or "",
        "static_valid_test_count": metrics.get("static_valid_test_count", nv_detail.get("static_valid_test_count")),
        "target_effectively_tested": target_verif.get("target_effectively_tested"),
        "target_verification_status": target_verif.get("status") or (
            "not_verified" if target_verif.get("target_effectively_tested") is False
            else ("verified" if target_verif.get("target_effectively_tested") is True else "unknown")),
        "target_verification_reason": target_verif.get("reason") or "",
        "target_execution_basis": target_verif.get("evidence_basis") or "",
        "target_execution_quality": target_verif.get("evidence_quality") or "",
        "target_body_executed": target_verif.get("target_body_executed"),
        "target_executed_in_any_test": target_verif.get("target_executed_in_any_test"),
        "target_executed_test_count": target_verif.get("target_executed_test_count"),
        "target_passed_test_count": target_verif.get("target_passed_test_count"),
        "target_failed_test_count": target_verif.get("target_failed_test_count"),
        "target_skipped_test_count": target_verif.get("target_skipped_test_count"),
        "target_xfail_test_count": target_verif.get("target_xfail_test_count"),
        "target_xpass_test_count": target_verif.get("target_xpass_test_count"),
        "target_passing_test_verified": target_verif.get(
            "target_passing_test_verified", target_attrib.get("target_passing_test_verified")),
        "target_attribution_status": target_verif.get("target_attribution_status") or target_attrib.get("status") or "unknown",
        "target_attribution_reason": target_verif.get("target_attribution_reason") or target_attrib.get("reason") or "",
        "target_attribution_method": target_attrib.get("attribution_method") or "",
        "coverage_contribution_available": bool(bvc.get("available")) if bvc else None,
        "coverage_contribution_comparable": coverage_comparable,
        "coverage_contribution_comparability_reason": (
            comparability.get("reason") or bvc.get("reason") or ""),
        "baseline_status": baseline_info.get("status") or "",
        "baseline_abnormal": baseline_info.get("baseline_abnormal"),
        "baseline_classification": baseline_info.get("classification") or "",
        "generated_only_comparable": generated_info.get("generated_only_comparable"),
        "coverage_contribution_added_lines": line_diff.get("added_count"),
        "coverage_contribution_added_branches": branch_diff.get("added_count"),
        "repair_applied": metrics.get("repair_applied"),
        "final_code_source": metrics.get("final_code_source"),
        "repair_rounds_total": metrics.get("repair_rounds_total"),
        "repair_rounds_accepted": metrics.get("repair_rounds_accepted"),
        "line_coverage_percent": _pj_l if _pj_l is not None else _cov_pct(cov.get("project")),
        "branch_coverage_percent": _pj_b if _pj_b is not None else (
            (cov.get("project") or {}).get("branch", {}).get("percent")
            if isinstance(cov.get("project"), Mapping) else None),
        "target_line_coverage_percent": _tf_l if _tf_l is not None else _cov_pct(cov.get("target")),
        "target_branch_coverage_percent": _tf_b if _tf_b is not None else _cov_branch_pct(cov.get("target")),
        "module_line_coverage_percent": _md_l if _md_l is not None else _cov_pct(cov.get("module")),
        "module_branch_coverage_percent": _md_b if _md_b is not None else _cov_branch_pct(cov.get("module")),
        "project_line_coverage_percent": _pj_l if _pj_l is not None else _cov_pct(cov.get("project")),
        "project_branch_coverage_percent": _pj_b if _pj_b is not None else _cov_branch_pct(cov.get("project")),
        "target_symbol_line_coverage_percent": _ts_l,
        "target_symbol_branch_coverage_percent": _ts_b,
        "target_file_line_covered": _tf_lc, "target_file_line_total": _tf_lt,
        "target_file_branch_covered": _tf_bc, "target_file_branch_total": _tf_bt,
        "target_symbol_line_covered": _ts_lc, "target_symbol_line_total": _ts_lt,
        "target_symbol_branch_covered": _ts_bc, "target_symbol_branch_total": _ts_bt,
        "module_line_covered": _md_lc, "module_line_total": _md_lt,
        "module_branch_covered": _md_bc, "module_branch_total": _md_bt,
        "project_line_covered": _pj_lc, "project_line_total": _pj_lt,
        "project_branch_covered": _pj_bc, "project_branch_total": _pj_bt,
        "target_symbol_branch_applicable": _ts_ba,
        "target_file_branch_applicable": _tf_ba,
        "module_branch_applicable": _md_ba,
        "project_branch_applicable": _pj_ba,
        "coverage_data_source": cov.get("data_source") or cov.get("source") or "",
        "input_tokens": tokens.get("input_tokens"), "output_tokens": tokens.get("output_tokens"),
        "inference_seconds": metrics.get("inference_seconds"),
        "total_seconds": metrics.get("total_seconds"),
        "cloud_credits_settled_actual": credits.get("settled_actual"),
        "cloud_credits_unsettled_upper_bound": credits.get("unsettled_upper_bound"),
        "cloud_credits_settlement_status": credits.get("settlement_status") or "unknown",
        "cloud_credits_estimated_upper_bound": credits.get("estimated_upper_bound"),
        "cloud_credits_authorized_budget": credits.get("authorized_budget"),
        "cloud_credits_remaining_executable_budget": credits.get("remaining_executable_budget"),
        "cloud_credits_observed_debit_reference": credits.get("observed_debit_reference"),
        "cloud_credits_launch_count": credits.get("launch_count"),
        "cloud_credits_cost_attribution": credits.get("cost_attribution") or "",
        "cloud_credits_session_id": credits.get("session_id") or _share.get("session_id") or "",
        "cloud_credits_session_unsettled_upper_bound": (
            credits.get("session_unsettled_upper_bound")
            if credits.get("session_unsettled_upper_bound") is not None
            else _share.get("session_unsettled_upper_bound")),
        "cloud_credits_session_settled_actual": (
            credits.get("session_settled_actual")
            if credits.get("session_settled_actual") is not None
            else _share.get("session_settled_actual")),
        "cloud_credits_mock_simulated": bool(credits.get("mock_simulated")),
        "cloud_credits_ledger_valid": credits.get("ledger_valid"),
        "gpu_session_id": task.get("gpu_session_id") or credits.get("session_id") or "",
        "gpu_session_shared": bool(credits.get("session_shared")),
        "original_failure_category": metrics.get("original_failure_category"),
        "final_failure_category": metrics.get("final_failure_category"),
        "experiment": task.get("experiment") or "",
        "error": task.get("error") or "",
    }
    return row


def build_batch_summary(batch_id: str) -> dict[str, Any]:
    state = get_batch(batch_id)
    tasks = state.get("tasks") or {}
    ordered = [tasks[tid] for tid in (state.get("task_order") or []) if tid in tasks]
    rows = [_flatten_task(t) for t in ordered]
    # 多模型/多项目聚合（对拆分任务与重复次数按 项目×模型 合并，便于横向对比）
    rollup_map: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("project_name") or ""), str(row.get("model_label") or ""), row["group_id"])
        rollup_map.setdefault(key, []).append(row)

    def _avg(vals: list[Any]) -> Any:
        nums = [float(v) for v in vals if _is_finite_number(v)]
        return round(sum(nums) / len(nums), 4) if nums else None

    rollups: list[dict[str, Any]] = []
    for (project_name, model_label, group_id), group in sorted(rollup_map.items()):
        done = [g for g in group if g.get("status") == "succeeded"]
        def _sum(key: str) -> int:
            return sum(int(g.get(key) or 0) for g in done if type(g.get(key)) is int)
        orig_passed, orig_total = _sum("original_passed"), _sum("original_total")
        rep_passed, rep_total = _sum("repaired_passed"), _sum("repaired_total")
        known_new_valid = [g.get("new_valid_tests") for g in done if type(g.get("new_valid_tests")) is int]
        unknown_new_valid = sum(1 for g in done if g.get("new_valid_tests") is None)
        new_valid_total = (sum(known_new_valid) if known_new_valid
                           else (None if unknown_new_valid else 0))
        comparable_done = [g for g in done if g.get("coverage_contribution_comparable") is True]
        noncomparable_count = sum(1 for g in done if g.get("coverage_contribution_comparable") is False)
        unknown_comp_count = len(done) - len(comparable_done) - noncomparable_count

        def _comp_sum(key: str) -> Any:
            vals = [g.get(key) for g in comparable_done if type(g.get(key)) is int]
            if vals:
                return sum(vals)
            if not done:
                return 0
            return None

        added_lines_total = _comp_sum("coverage_contribution_added_lines")
        added_branches_total = _comp_sum("coverage_contribution_added_branches")
        target_tested_true = sum(1 for g in done if g.get("target_effectively_tested") is True)
        target_tested_false = sum(1 for g in done if g.get("target_effectively_tested") is False)
        target_tested_unknown = sum(1 for g in done if g.get("target_effectively_tested") is None)
        target_body_true = sum(1 for g in done if g.get("target_body_executed") is True)
        target_body_false = sum(1 for g in done if g.get("target_body_executed") is False)
        target_body_unknown = sum(1 for g in done if g.get("target_body_executed") is None)
        target_pass_true = sum(1 for g in done if g.get("target_passing_test_verified") is True)
        target_pass_false = sum(1 for g in done if g.get("target_passing_test_verified") is False)
        target_pass_unknown = sum(1 for g in done if g.get("target_passing_test_verified") is None)
        target_passed_tests_total = sum(int(g.get("target_passed_test_count")) for g in done
                                        if type(g.get("target_passed_test_count")) is int)
        target_failed_tests_total = sum(int(g.get("target_failed_test_count")) for g in done
                                        if type(g.get("target_failed_test_count")) is int)
        target_test_counts_known = any(type(g.get("target_passed_test_count")) is int for g in done)
        rollups.append({
            "project_name": project_name, "scale": group[0].get("scale"), "group_id": group_id,
            "model_label": model_label, "model_mode": group[0].get("model_mode"),
            "task_count": len(group), "succeeded": len(done),
            "original_passed": orig_passed, "original_total": orig_total,
            "original_pass_rate": round(orig_passed / orig_total, 4) if orig_total else None,
            "repaired_passed": rep_passed, "repaired_total": rep_total,
            "repaired_pass_rate": round(rep_passed / rep_total, 4) if rep_total else None,
            "new_valid_tests": new_valid_total,
            "new_valid_tests_unknown_count": unknown_new_valid,
            "target_effectively_tested_count": target_tested_true,
            "target_not_verified_count": target_tested_false,
            "target_effectively_tested_unknown_count": target_tested_unknown,
            "target_body_executed_count": target_body_true,
            "target_body_not_executed_count": target_body_false,
            "target_body_execution_unknown_count": target_body_unknown,
            "target_passing_test_verified_count": target_pass_true,
            "target_passing_test_not_verified_count": target_pass_false,
            "target_passing_test_unknown_count": target_pass_unknown,
            "target_passed_test_total": target_passed_tests_total if target_test_counts_known else None,
            "target_failed_test_total": target_failed_tests_total if target_test_counts_known else None,
            "coverage_contribution_comparable_count": len(comparable_done),
            "coverage_contribution_non_comparable_count": noncomparable_count,
            "coverage_contribution_unknown_count": unknown_comp_count,
            "coverage_contribution_added_lines": added_lines_total,
            "coverage_contribution_added_branches": added_branches_total,
            "mean_original_pass_rate": _avg([g.get("original_pass_rate") for g in done]),
            "mean_repaired_pass_rate": _avg([g.get("repaired_pass_rate") for g in done]),
            "mean_code_completeness_rate": _avg([g.get("code_completeness_rate") for g in done]),
            "mean_syntax_pass_rate": _avg([g.get("syntax_pass_rate") for g in done]),
            "mean_target_line_coverage_percent": _avg([g.get("target_line_coverage_percent") for g in comparable_done]),
            "mean_module_line_coverage_percent": _avg([g.get("module_line_coverage_percent") for g in comparable_done]),
            "mean_project_line_coverage_percent": _avg([g.get("project_line_coverage_percent") for g in comparable_done]),
            "mean_target_branch_coverage_percent": _avg([g.get("target_branch_coverage_percent") for g in comparable_done]),
            "mean_project_branch_coverage_percent": _avg([g.get("project_branch_coverage_percent") for g in comparable_done]),
            "mean_target_symbol_line_coverage_percent": _avg(
                [g.get("target_symbol_line_coverage_percent") for g in comparable_done]),
            "mean_target_symbol_branch_coverage_percent": _avg(
                [g.get("target_symbol_branch_coverage_percent") for g in comparable_done]),
            "coverage_target_symbol_available_count": sum(
                1 for g in comparable_done if g.get("target_symbol_line_coverage_percent") is not None),
            "coverage_target_file_available_count": sum(
                1 for g in comparable_done if g.get("target_line_coverage_percent") is not None),
            "coverage_module_available_count": sum(
                1 for g in comparable_done if g.get("module_line_coverage_percent") is not None),
            "coverage_project_available_count": sum(
                1 for g in comparable_done if g.get("project_line_coverage_percent") is not None),
            "shared_session_task_count": sum(1 for g in done if g.get("gpu_session_shared")),
            "cloud_credits_settled_actual_sum_exclusive": round(sum(
                float(g.get("cloud_credits_settled_actual") or 0.0) for g in done
                if not g.get("gpu_session_shared") and _is_finite_number(g.get("cloud_credits_settled_actual"))), 6),
            "cloud_credits_unsettled_upper_bound_sum_exclusive": round(sum(
                float(g.get("cloud_credits_unsettled_upper_bound") or 0.0) for g in done
                if not g.get("gpu_session_shared") and _is_finite_number(g.get("cloud_credits_unsettled_upper_bound"))), 6),
            "input_tokens": sum(g["input_tokens"] for g in group if type(g.get("input_tokens")) is int),
            "output_tokens": sum(g["output_tokens"] for g in group if type(g.get("output_tokens")) is int),
            "inference_seconds": round(sum(float(g.get("inference_seconds") or 0) for g in group), 3),
            "total_seconds": round(sum(float(g.get("total_seconds") or 0) for g in done), 3),
            "repair_applied_count": sum(1 for g in done if g.get("repair_applied") is True),
            "repair_rounds_total": _sum("repair_rounds_total"),
            "repair_rounds_accepted": _sum("repair_rounds_accepted"),
        })
    aup_exec_docs: list[Mapping[str, Any]] = []
    for t in ordered:
        exp_dir_t = t.get("experiment_dir")
        if exp_dir_t:
            doc = _read_json(Path(str(exp_dir_t)) / "aup_execution.json")
            if isinstance(doc, Mapping):
                aup_exec_docs.append(doc)
    from utt import credit_ledger as _credit_ledger_summary
    sessions_state = state.get("sessions") if isinstance(state.get("sessions"), Mapping) else {}
    batch_credits = _credit_ledger_summary.build_batch_credit_summary(
        state.get("budget") if isinstance(state.get("budget"), Mapping) else {},
        sessions=sessions_state, aup_execs=aup_exec_docs)
    gpu_sessions_view = [{
        "session_id": sid,
        "status": (s or {}).get("status"),
        "task_ids": list((s or {}).get("task_ids") or []),
        "request_count": (s or {}).get("request_count"),
        "reserved_upper_bound": (s or {}).get("reserved_upper_bound"),
        "aup_job_id": (s or {}).get("aup_job_id"),
        "launch_count": ((s or {}).get("aup_lifecycle") or {}).get("credits", {}).get("launch_count")
        if isinstance(((s or {}).get("aup_lifecycle") or {}).get("credits"), Mapping) else None,
        "model_load_count": ((s or {}).get("aup_lifecycle") or {}).get("credits", {}).get("model_load_count")
        if isinstance(((s or {}).get("aup_lifecycle") or {}).get("credits"), Mapping) else None,
    } for sid, s in sorted(sessions_state.items()) if isinstance(s, Mapping)]
    json_summary = {
        "schema_version": SCHEMA_VERSION, "batch_id": batch_id, "status": state.get("status"),
        "execution_mode": state.get("execution_mode") or "independent",
        "created_at": state.get("created_at"), "finished_at": state.get("finished_at"),
        "counts": state.get("counts"), "budget": state.get("budget"),
        "cloud_credits": batch_credits,
        "gpu_sessions": gpu_sessions_view,
        "session_plan": state.get("session_plan"),
        "metrics_definition": {
            "original_pass_rate": "原始模型生成测试（修复前）通过率；修复后成功绝不记为原始成功",
            "repaired_pass_rate": "有限自动修复后最终通过率",
            "new_valid_tests": "按生成文件与执行逐例记录身份对齐后的 passed 新增测试数；未知为 null，不与静态数/估算混用",
            "coverage_contribution": "同源码快照 Suite A（既有）vs Suite B（既有+新增）vs Suite C（仅新增）行/分支集合差集；仅基线正常且可比时 added_* 为可靠提升，不可比任务不计入提升汇总/均值",
            "coverage_contribution_comparable": "comparable=false（基线失败/超时/全跳过/快照缺失/覆盖不可用）时保留原始观测覆盖数据，added_*/percent_delta 为 null，原始观测差见 observed_delta",
            "target_verification": ("目标有效测试要求存在真实执行目标函数体且 pytest 结果为 passed 的新增测试"
                                    "（仅新增 Suite C 用例级目标归因；目标已执行与通过目标测试分开统计）；"
                                    "仅引用/定义行覆盖、无关测试通过或目标仅出现在失败/跳过测试中不算；"
                                    "无法可靠用例级归因的语言保守返回 unknown(null)，不夸大为断言质量证明"),
            "target_body_execution": "target_body_executed 表示目标函数体是否被新增测试实际执行（真实执行证据）；与是否存在执行目标且通过的新增测试分开",
            "target_attribution": ("target_passed_test_count / target_failed_test_count / target_passing_test_verified 来自仅新增 Suite C 的 "
                                   "pytest 用例级归因（nodeid 结果 + 每用例目标调用跟踪）；skip/xfail/xpass 不计为通过目标测试；无法归因时为 null/unknown"),
            "code_completeness_rate": "输出完整性/非截断/非重复退化比例",
            "syntax_pass_rate": "静态语法检查通过比例",
            "test_discovery_success": "原始测试执行是否成功收集到用例",
            "coverage_scopes": ("四种范围：target_symbol=目标函数/方法/类 span；target_file（兼容键 target）=目标文件；"
                                "module=目标文件所在目录/包（完整覆盖率报告该目录全部文件）；project=整个项目全部被测源码。"
                                "分子=covered，分母=可执行行/分支总数；按 covered/total 求和，不平均文件百分比；"
                                "无适用分支时 percent=null（N/A）。module/project 绝不能使用 focus 过滤后的局部行。"),
            "coverage_data_source": "final_attempt_feedback.coverage_project_totals > coverage_contribution.scopes(final) > legacy_feedback（不完整时标不可用）",
            "cloud_credits": ("settled_actual 仅账本/账单已结算实际费用（未结算为 null）；unsettled_upper_bound 为未结算预留上界（独占启动）；"
                              "共享 GPU 会话按会话统计一次，任务级 unsettled_upper_bound=null 并见 cloud_credits.session_share；"
                              "authorized_budget=授权预算；estimated_upper_bound=预计费用上界；observed_debit_reference=余额观测差（仅参考）；"
                              "remaining_executable_budget=剩余可执行预算；余额差永不用于自动核销或释放预算。"),
            "fairness": "不同模型对比使用相同测试目标、相同源码版本与相同评价口径；实际生成参数记录在各任务 payload 与 run.json",
        },
        "tasks": rows, "rollups": rollups,
        "task_metrics": [{"task_id": t.get("task_id"), "status": t.get("status"),
                          "metrics": t.get("metrics"), "error": t.get("error") or "",
                          "confirm_receipt": t.get("confirm_receipt") or {},
                          "budget_attempts": t.get("budget_attempts") or [],
                          "budget_outcome": t.get("budget_outcome") or ""} for t in ordered],
    }
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(_EXPORT_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    def _csv_cell(value: Any) -> Any:
        if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@"))
                                       or value.startswith(("\r", "\n", "\t"))):
            return "'" + value
        return value

    def _md_cell(value: Any) -> str:
        text = html.escape(" ".join(str(value or "").splitlines()))
        return re.sub(r"([\\|\x60*_\[\]~])", r"\\\1", text)

    for row in rows:
        writer.writerow({k: _csv_cell(row.get(k)) for k in _EXPORT_COLUMNS})
    lines = [f"# 批量验证报告 {batch_id}", "",
             f"- 状态：{state.get('status')}",
             f"- 创建：{state.get('created_at')}；结束：{state.get('finished_at') or '进行中'}",
             f"- 任务计数：{json.dumps(state.get('counts') or {}, ensure_ascii=False)}",
             f"- 预算：{json.dumps(state.get('budget') or {}, ensure_ascii=False)}",
             "", "| task | status | mode/session | project(scale) | model | target | orig pass | repaired pass | new valid | target verify | target symbol cov | target file cov | module cov | project cov | cov contribution | tokens in/out | total s | credits(settled/unsettled) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        def _fmt_pct(v: Any) -> str:
            return "N/A" if v is None else f"{v}%"
        def _fmt_cov_cell(row: Mapping[str, Any], prefix: str) -> str:
            pct_key = "target" if prefix == "target_file" else prefix
            line_pct = row.get(f"{pct_key}_line_coverage_percent")
            line_c, line_t = row.get(f"{prefix}_line_covered"), row.get(f"{prefix}_line_total")
            br_pct = row.get(f"{pct_key}_branch_coverage_percent")
            br_c, br_t = row.get(f"{prefix}_branch_covered"), row.get(f"{prefix}_branch_total")
            line_txt = "N/A" if line_pct is None else f"{line_pct}% ({line_c}/{line_t})"
            br_txt = "N/A" if br_pct is None else f"{br_pct}% ({br_c}/{br_t})"
            return f"L {line_txt} / B {br_txt}"
        def _fmt_rate(passed: Any, total: Any, rate: Any) -> str:
            if passed is None or total is None:
                return "—"
            pct = f"{round(float(rate) * 100, 2)}%" if _is_finite_number(rate) else "—"
            return f"{passed}/{total} ({pct})"
        nv_text = ("— (unknown)" if row["new_valid_tests"] is None
                   else f"{row['new_valid_tests']} ({row['new_valid_tests_status'] or 'unknown'})")
        tv_val = row.get("target_effectively_tested")
        if tv_val is None:
            tv_text = "unknown"
        else:
            tv_text = f"{'是' if tv_val else '否'} ({row.get('target_verification_status') or ''})"
        def _tri_text(v: Any) -> str:
            return "是" if v is True else ("否" if v is False else "unknown")
        _pc = row.get("target_passed_test_count")
        _fc = row.get("target_failed_test_count")
        tv_text += (f" [目标执行:{_tri_text(row.get('target_body_executed'))};"
                    f"通过目标测试:{_pc if type(_pc) is int else 'unknown'};"
                    f"失败目标测试:{_fc if type(_fc) is int else 'unknown'}]")
        cc_comp = row.get("coverage_contribution_comparable")
        if cc_comp is False:
            cc_text = f"不可比较（基线异常：{row.get('baseline_classification') or 'abnormal'}；原因：{row.get('coverage_contribution_comparability_reason') or 'baseline_abnormal'}）"
        elif cc_comp is True:
            cc_text = f"+{row.get('coverage_contribution_added_lines') if row.get('coverage_contribution_added_lines') is not None else '—'} 行 / +{row.get('coverage_contribution_added_branches') if row.get('coverage_contribution_added_branches') is not None else '—'} 分支"
        else:
            cc_text = "unknown"
        _mode_session = row["status"]
        _exec_mode = row.get("gpu_session_id") and (
            f"gpu_session:{row['gpu_session_id']}" + ("(shared)" if row.get("gpu_session_shared") else ""))
        if _exec_mode:
            _mode_session = f"{row['status']} / {_exec_mode}"
        _credits_settled = row.get("cloud_credits_settled_actual")
        _credits_unsettled = row.get("cloud_credits_unsettled_upper_bound")
        if row.get("gpu_session_shared"):
            _credits_text = (
                f"settled=N/A(shared) / unsettled=N/A(shared; session={row.get('cloud_credits_session_unsettled_upper_bound') if row.get('cloud_credits_session_unsettled_upper_bound') is not None else '—'},"
                f" status={row.get('cloud_credits_settlement_status') or 'unknown'}; est={row.get('cloud_credits_estimated_upper_bound') if row.get('cloud_credits_estimated_upper_bound') is not None else '—'})")
        else:
            _credits_text = (
                f"{_credits_settled if _credits_settled is not None else '未结算'}/"
                f"{_credits_unsettled if _credits_unsettled is not None else '—'}"
                f" (status={row.get('cloud_credits_settlement_status') or 'unknown'};"
                f" est={row.get('cloud_credits_estimated_upper_bound') if row.get('cloud_credits_estimated_upper_bound') is not None else '—'};"
                f" obs={row.get('cloud_credits_observed_debit_reference') if row.get('cloud_credits_observed_debit_reference') is not None else '—'})")
        lines.append(
            f"| {row['task_id']} | {row['status']} | {_mode_session} | {_md_cell(row['project_name'])} ({row['scale'] or '—'}) | {_md_cell(row['model_label'])} | {_md_cell(row['focus_files'])} / {_md_cell(row['target_symbol'])} | "
            f"{_fmt_rate(row['original_passed'], row['original_total'], row['original_pass_rate'])} | "
            f"{_fmt_rate(row['repaired_passed'], row['repaired_total'], row['repaired_pass_rate'])} | "
            f"{nv_text} | {tv_text}"
            + (f" · 生成质量 {row['generation_quality_label']} ({row['generation_quality_source']}) "
               f"{_md_cell(row['generation_quality_notes'])}" if row.get("generation_quality") else "") + " | "
            f"{_fmt_cov_cell(row, 'target_symbol')} | {_fmt_cov_cell(row, 'target_file')} | "
            f"{_fmt_cov_cell(row, 'module')} | {_fmt_cov_cell(row, 'project')} | {cc_text} | "
            f"{row['input_tokens'] if row['input_tokens'] is not None else '—'}/{row['output_tokens'] if row['output_tokens'] is not None else '—'} | "
            f"{row['total_seconds'] if row['total_seconds'] is not None else '—'} | "
            f"{_credits_text} |")
    lines.extend(["", "## GPU 会话与费用（批次级，按会话统计一次）", "",
                  f"- 执行模式：{json_summary.get('execution_mode')}",
                  f"- 授权预算：{batch_credits.get('authorized_budget')}；未结算预留上界：{batch_credits.get('credits_reserved_upper_bound')}；"
                  f"已核实结算：{batch_credits.get('settled_actual')}；已占用上界：{batch_credits.get('credits_committed_upper_bound')}；"
                  f"剩余可执行预算：{batch_credits.get('remaining_executable_budget')}；余额观测差（仅参考）：{batch_credits.get('observed_debit_reference')}",
                  f"- GPU 会话数：{batch_credits.get('gpu_session_count')}；GPU 启动次数：{batch_credits.get('gpu_launch_count')}；模型加载次数：{batch_credits.get('model_load_count')}",
                  "", "| session | status | tasks | requests | reserved upper | settled actual | unsettled upper | est upper | observed debit(ref) | launches | model loads |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
    for srow in batch_credits.get("sessions") or []:
        lines.append(
            f"| {srow.get('session_id')} | {srow.get('status')} | {len(srow.get('task_ids') or [])} | "
            f"{(sessions_state.get(srow.get('session_id')) or {}).get('request_count', '—')} | {srow.get('reserved_upper_bound')} | "
            f"{srow.get('settled_actual') if srow.get('settled_actual') is not None else '未结算'} | "
            f"{srow.get('unsettled_upper_bound') if srow.get('unsettled_upper_bound') is not None else '—'} | "
            f"{srow.get('estimated_upper_bound') if srow.get('estimated_upper_bound') is not None else '—'} | "
            f"{srow.get('observed_debit_reference') if srow.get('observed_debit_reference') is not None else '—'} | "
            f"{srow.get('launch_count') if srow.get('launch_count') is not None else '—'} | "
            f"{srow.get('model_load_count') if srow.get('model_load_count') is not None else '—'} |")
    lines.extend(["", "## 项目 × 模型 聚合（rollups）", "",
                  "| project | scale | model | tasks | succeeded | original pass | repaired pass | new valid | target verify verified/not/unknown | target body exec yes/no/unknown | cov comparable / non-comparable / unknown | cov added lines / branches | target symbol line | target line | module line | project line | tokens in/out | total s | repair applied |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
    for roll in rollups:
        def _p(v: Any) -> str:
            return "—" if v is None else f"{v}%"
        nv_roll = "—" if roll["new_valid_tests"] is None else str(roll["new_valid_tests"])
        cov_add = ("unknown" if roll.get("coverage_contribution_added_lines") is None
                   else f"+{roll['coverage_contribution_added_lines']} / "
                        f"{'+' + str(roll['coverage_contribution_added_branches']) if roll.get('coverage_contribution_added_branches') is not None else '—'}")
        lines.append(
            f"| {_md_cell(roll['project_name'])} | {roll['scale'] or '—'} | {_md_cell(roll['model_label'])} | {roll['task_count']} | {roll['succeeded']} | "
            f"{roll['original_passed']}/{roll['original_total']} | {roll['repaired_passed']}/{roll['repaired_total']} | "
            f"{nv_roll} | {roll.get('target_effectively_tested_count', 0)} / "
            f"{roll.get('target_not_verified_count', 0)} / {roll.get('target_effectively_tested_unknown_count', 0)} | "
            f"{roll.get('target_body_executed_count', 0)} / {roll.get('target_body_not_executed_count', 0)} / "
            f"{roll.get('target_body_execution_unknown_count', 0)} | "
            f"{roll.get('coverage_contribution_comparable_count', 0)} / "
            f"{roll.get('coverage_contribution_non_comparable_count', 0)} / {roll.get('coverage_contribution_unknown_count', 0)} | "
            f"{cov_add} | {_p(roll.get('mean_target_symbol_line_coverage_percent'))} | "
            f"{_p(roll['mean_target_line_coverage_percent'])} | "
            f"{_p(roll['mean_module_line_coverage_percent'])} | {_p(roll['mean_project_line_coverage_percent'])} | "
            f"{roll['input_tokens']}/{roll['output_tokens']} | {roll['total_seconds']} | {roll['repair_applied_count']} |")
    lines.extend([
        "", "## 指标口径", "",
        "- 原始通过率与修复后通过率分开统计，修复后的成功不计为原始模型成功。",
        "- 新增有效测试仅来自生成文件与执行逐例记录的身份对齐；未知显示 unknown，不与静态计数混用。",
        "- 覆盖率区分四种范围：目标符号（target_symbol）、目标文件（target_file，兼容 target）、所属模块（module）、整个项目（project）；每个百分比附 covered/total；按 covered/total 求和，不平均文件百分比；无适用分支显示 N/A（null）。module/project 来自完整覆盖率报告行或 coverage_contribution.scopes，缺失或旧版仅 focus 过滤时标不可用，绝不以局部值冒充全局值。",
        "- 新增覆盖率贡献使用同一源码快照下 Suite A（既有测试）vs Suite B（既有+新增）vs Suite C（仅新增）的行/分支集合差集。",
        "- 原始基线异常（失败/超时/全跳过/快照缺失/覆盖不可用）时 comparable=false：保留原始观测覆盖数据，不给出可靠提升值（added_*/percent_delta 为 null），不参与正常覆盖率提升均值/汇总；原因见 comparability.reason。",
        "- 目标有效测试（target_effectively_tested）需仅新增测试实际执行目标函数体且用例 pytest 结果为 passed（Suite C 用例级归因）；仅引用函数名/定义行覆盖/无关测试通过/目标仅在失败或跳过测试中执行不算；目标已执行（target_body_executed）与通过目标测试（target_passed_test_count/target_passing_test_verified）分开统计；无法可靠归因时为 unknown/null。",
        "- 云端积分：authorized_budget=授权预算；estimated_upper_bound=预计费用上界；unsettled_upper_bound=未结算预留上界；settled_actual 仅在账本已结算时给出（未结算为 null，不写成 0）；observed_debit_reference=余额观测差（仅参考，永不用于结算或释放预算）；remaining_executable_budget=剩余可执行预算；共享 GPU 会话按会话统计一次，不重复填入每个子任务。",
        "- 不同模型对比使用一致的测试目标、源码版本与评价口径；实际生成参数记录在各任务 payload 与 run.json。",
    ])
    return {"schema_version": SCHEMA_VERSION, "json": json_summary,
            "csv": buffer.getvalue(), "markdown": "\n".join(lines) + "\n"}


def preview_matrix(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only sizing. Never issue a launchable plan, credentials or confirmation."""
    models = payload.get("models")
    if not isinstance(models, list) or not 1 <= len(models) <= 16:
        raise ValueError("矩阵预览需要 1–16 个模型配置。")
    if payload.get("persist") or payload.get("aup_authorized"):
        raise ValueError("矩阵仅供预览，不能保存为可执行计划或授权启动。")
    groups, seen, duplicates, warnings = [], set(), 0, []
    total_credits = 0.0
    if "budget" in payload and not isinstance(payload["budget"], Mapping):
        raise ValueError("budget 必须为对象。")
    group_budget = dict(payload.get("budget") or {})
    total_limit = group_budget.pop("max_tasks", None)
    if total_limit is not None and (type(total_limit) is not int or not 1 <= total_limit <= 600):
        raise ValueError("预览任务上限必须是 1–600 的整数。")
    model_keys = set()
    for model in models:
        # Keep the production planner's execution limits, selection, capacity and identity.
        plan = plan_batch(dict(payload, models=[model], budget=group_budget), _preview=True)
        if not plan.get("ok"):
            raise ValueError(" / ".join(plan.get("errors") or ["模型分组预检失败。"]))
        keys = [t["idempotency_key"] for t in plan["tasks"]]
        if not keys or len(keys) != len(set(keys)):
            raise ValueError("模型分组为空或包含重复任务，请检查项目与目标选择。")
        if plan["_model_key"] in model_keys:
            duplicates += 1
            continue
        model_keys.add(plan["_model_key"])
        if seen.intersection(keys):
            raise ValueError("模型分组含有重叠任务。")
        seen.update(keys)
        if len(seen) > 600:
            raise ValueError("矩阵预览最多支持 600 个逻辑任务。")
        cost = plan["budget"]["aup_upper_bound_sum"] or 0
        if not _is_finite_number(cost) or cost < 0 or not math.isfinite(total_credits + cost):
            raise ValueError("AUP 积分上界无效。")
        total_credits += cost
        warnings.extend(plan.get("warnings") or [])
        groups.append({"model": plan["models"][0]["model_label"], "keys": keys,
                       "task_count": len(keys), "blocked_count": plan["blocked_count"],
                       "sessions": (plan.get("gpu_session_plan") or {}).get("session_count", 0),
                       "aup_upper_bound": cost})
    budget = payload.get("budget") or {}
    if budget.get("max_tasks") is not None and len(seen) > budget["max_tasks"]:
        raise ValueError("完整矩阵超过 budget.max_tasks。")
    max_credits = budget.get("max_credits_total")
    if max_credits is not None and total_credits > max_credits:
        warnings.append("完整矩阵的 AUP 积分上界超过总预算。")
    return {"ok": True, "preview_only": True, "no_cloud_started": True, "groups": groups,
            "task_count": len(seen), "duplicates": duplicates, "aup_upper_bound": total_credits,
            "warnings": list(dict.fromkeys(warnings))}


def _html_summary(batch_id: str, summary: Mapping[str, Any]) -> str:
    from html import escape

    rows = csv.reader(io.StringIO(summary["csv"]))
    def render(row, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(cell)}</{tag}>" for cell in row) + "</tr>"

    head = render(next(rows, []), "th")
    body = "".join(render(row, "td") for row in rows)
    title = "批量测试报告 · " + escape(batch_id)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>body{{margin:3%;font:15px/1.6 system-ui;color:#163145}}section{{overflow:auto}}
th,td{{padding:.5em .8em;border-bottom:1px solid #ccd8de;text-align:left;white-space:nowrap}}
th{{color:white;background:#185558}}tr:nth-child(even){{background:#eff6f5}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere}}</style>
<h1>{title}</h1><section><table><thead>{head}</thead><tbody>{body}</tbody></table></section>
<details><summary>查看完整 Markdown 报告</summary><pre>{escape(summary["markdown"])}</pre></details></html>"""


def export_batch(batch_id: str, fmt: str = "json") -> tuple[str, str, str]:
    """返回 (media_type, filename, content)。"""
    fmt = str(fmt or "json").strip().lower()
    if fmt in {"md", "markdown"}:
        fmt = "markdown"
    if fmt not in {"json", "csv", "markdown", "html"}:
        raise ValueError("导出格式仅支持 json、csv、markdown、html。")
    summary = build_batch_summary(batch_id)
    media = {"json": "application/json", "csv": "text/csv; charset=utf-8", "markdown": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8"}[fmt]
    ext = {"json": "json", "csv": "csv", "markdown": "md", "html": "html"}[fmt]
    if fmt == "json":
        content = json.dumps(summary["json"], ensure_ascii=False, indent=2, default=str) + "\n"
    elif fmt == "csv":
        content = summary["csv"]
    elif fmt == "html":
        content = _html_summary(batch_id, summary)
    else:
        content = summary["markdown"]
    return media, f"{batch_id}_summary.{ext}", content


def export_batch_file(batch_id: str, fmt: str) -> tuple[str, str, str]:
    media, filename, content = export_batch(batch_id, fmt)
    if fmt in {"json", "csv", "markdown", "html"}:
        directory = _batch_dir(batch_id)
        target = directory / ("summary." + {"json": "json", "csv": "csv", "markdown": "md", "html": "html"}[fmt])
        target.write_text(content, encoding="utf-8-sig" if fmt == "csv" else "utf-8")
    return media, filename, content
