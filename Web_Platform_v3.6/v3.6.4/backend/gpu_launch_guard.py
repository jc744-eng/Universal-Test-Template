"""v3.5.5 账号级 GPU 启动安全守卫（持久化、可审计；问题一 P0）。

背景（Codex v3.5.4 独立验收发现）：上一个 GPU 会话以“关机失败/未确认、回执丢失、执行结果不完整、
worker 异常退出”等资源状态不明的状态结束后，编排层仍继续派发下一次付费会话（即使下一次只读预检显示可用）。

本模块提供：
- `classify_launch_outcome(summary)`：纯分类。区分
  * 确认安全停止（stop_confirmed=True 且无 attention）→ safe（账单未结算 unsettled 不在本守卫阻塞范围，
    仍由既有预算账本约束）；
  * 未启动（明确 server_started False / ownership False + 有终态）→ safe；
  * 关机失败/未确认（STOP_FAILED / stop_alert / needs_attention）→ 不安全 stop_failed/stop_unconfirmed；
  * 无法确认终态/回执丢失/异常 → 不安全 launch_state_unknown。
- 持久化阻塞状态：`<DATA_DIR>/aup/gpu_launch_guard.json`（进程重启/新批次/手动启动共享），
  以及追加审计日志 `<DATA_DIR>/aup/gpu_launch_guard_audit.jsonl`。
- `blocking_status()`：任何新预留/派发/实际启动入口（会话服务、独立任务 worker、AupRunBackend 实际调用、
  只读预检与手动单次启动）都必须复核该状态。
- `resolve(guard_id, ...)`：显式、逐条、可审计的恢复机制；必须提供操作说明与证据并明确确认没有仍在运行的实例；
  不允许简单清空/删除文件恢复（状态文件损坏时按 fail-closed 阻塞，而不是视为干净）。
"""
from __future__ import annotations

from . import cloud_accounts
import json
import os
import math
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from . import config as backend_config

SCHEMA = "utt-gpu-launch-guard/1"
STATE_FILENAME = "gpu_launch_guard.json"
AUDIT_FILENAME = "gpu_launch_guard_audit.jsonl"

UNSAFE_KINDS = ("stop_failed", "stop_unconfirmed", "launch_state_unknown", "worker_exception")
_LOCK = threading.RLock()
# 主文件与审计同时不可写时仍不能在同一进程继续派发。按数据根隔离。
_PENDING: dict[Path, dict[str, dict[str, Any]]] = {}


def _key() -> Path:
    return cloud_accounts.root() / "aup" / STATE_FILENAME


def latch_failure(*, scope: str, **identity: Any) -> None:
    """记录失败不能降级为警告。保留可逐条人工核验的备用阻塞记录。"""
    with _LOCK:
        pending = _PENDING.setdefault(_key(), {})
        candidate = {"scope": scope, **identity}
        if any(_same_attempt(e, candidate) for e in pending.values()):
            return
        gid = "gsg-" + uuid.uuid4().hex[:12]
        entry = {**candidate, "guard_id": gid, "status": "blocked", "kind": "launch_state_unknown",
                 "created_at": _now(), "updated_at": _now(), "message": "GPU 守卫写入失败，需核对资源。"}
        pending[gid] = entry
        _append_audit({**entry, "action": "block"})


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _guard_dir() -> Path:
    path = cloud_accounts.root() / "aup"
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_path() -> Path:
    return _guard_dir() / STATE_FILENAME


def audit_path() -> Path:
    return _guard_dir() / AUDIT_FILENAME


def _owner_id() -> str:
    try:
        from . import aup_service  # noqa: WPS433
        return str(aup_service.owner_id())
    except Exception:  # noqa: BLE001
        return ""


def _atomic_write_text(path: Path, text: str) -> None:
    from utt.storage import atomic_write_text  # noqa: WPS433
    atomic_write_text(path, text)


def _append_audit(event: Mapping[str, Any]) -> bool:
    try:
        row = {"t": _now(), **{k: v for k, v in dict(event).items()}}
        path = audit_path()
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except Exception:  # 主记录与进程内阻塞仍保留
        return False


def _blank_state() -> dict[str, Any]:
    return {"schema": SCHEMA, "owner_id": _owner_id(), "updated_at": _now(), "entries": []}


def _resolution_valid(row: Any) -> bool:
    return (isinstance(row, dict) and row.get("confirm_no_running_instance") is True
            and all(isinstance(row.get(k), str) and len(row[k].strip()) >= 2
                    for k in ("operator_note", "evidence")))


def _validate_entry(entry: Any) -> None:
    if not isinstance(entry, dict) or not all(
            isinstance(entry.get(k), str) and entry[k].strip() for k in ("guard_id", "scope")):
        raise ValueError("invalid_guard_entry")
    amount = entry.get("reserved_upper_bound", 0)
    if (entry.get("status") not in ("blocked", "resolved") or entry.get("kind") not in UNSAFE_KINDS
            or type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0
            or not isinstance(entry.get("detail", {}), dict)):
        raise ValueError("invalid_guard_fields")
    if entry["status"] == "resolved" and not _resolution_valid(entry.get("resolution")):
        raise ValueError("invalid_guard_resolution")


def _read_state_raw() -> dict[str, Any]:
    """审计中未解除的阻塞即使主文件丢失也必须有效。只接受有证据的逐项解除。"""
    with _LOCK:
        try:
            try:
                doc = json.loads(state_path().read_text(encoding="utf-8"))
            except FileNotFoundError:
                doc = _blank_state()
            if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("entries"), list):
                raise ValueError("invalid_guard_structure")
            entries = {}
            for e in doc["entries"]:
                _validate_entry(e)
                if e["guard_id"] in entries:
                    raise ValueError("duplicate_guard_entry")
                entries[e["guard_id"]] = e
            try:
                lines = audit_path().read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            replay: dict[str, dict[str, Any]] = {}
            for line in lines:
                row = json.loads(line)
                action = row["action"]
                if action in ("resolve_rejected", "corrupt_state_rebuilt_blocking"):
                    continue
                gid = row["guard_id"]
                if action == "block":
                    item = {**row, "status": "blocked", "updated_at": row["t"]}
                    _validate_entry(item)
                    replay[gid] = item
                elif action == "resolve" and _resolution_valid(row):
                    if gid in replay:
                        replay[gid].update(status="resolved", resolution=row, resolved_at=row["t"])
                else:
                    raise ValueError("invalid_guard_audit")
            for gid, entry in replay.items():
                if gid not in entries or (entry["status"] == "blocked" and entries[gid]["status"] == "resolved"):
                    entries[gid] = entry
            entries.update(_PENDING.get(_key(), {}))
            doc["entries"] = [dict(e) for e in entries.values()]
            return {"state": doc, "corrupt": False, "error": ""}
        except Exception as exc:
            return {"state": None, "corrupt": True, "error": "guard_invalid:" + type(exc).__name__}


def _write_state(state: Mapping[str, Any]) -> None:
    out = dict(state)
    out["schema"] = SCHEMA
    out["owner_id"] = str(out.get("owner_id") or _owner_id())
    out["updated_at"] = _now()
    _atomic_write_text(state_path(), json.dumps(out, ensure_ascii=False, indent=2, default=str) + "\n")


def _entry_key(entry: Mapping[str, Any]) -> tuple[str, ...]:
    return (str(entry.get("scope") or ""), str(entry.get("batch_id") or ""),
            str(entry.get("session_id") or ""), str(entry.get("task_id") or ""),
            str(entry.get("platform_job_id") or ""))


def _same_attempt(entry: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    """同一尝试的跨层重复记录（执行层/编排层）合并：同一 platform_job_id 或 同一 batch+task 视为同一条。"""
    if candidate.get("platform_job_id") and str(entry.get("platform_job_id") or "") == str(candidate.get("platform_job_id")):
        return True
    if (candidate.get("batch_id") and candidate.get("task_id")
            and str(entry.get("batch_id") or "") == str(candidate.get("batch_id"))
            and str(entry.get("task_id") or "") == str(candidate.get("task_id"))):
        return True
    return _entry_key(entry) == _entry_key(candidate)


# ---------------------------------------------------------------------------
# 结果分类
# ---------------------------------------------------------------------------

def classify_launch_outcome(summary: Mapping[str, Any] | None, *,
                            fallback_needs_attention: bool | None = None) -> dict[str, Any]:
    """把一次已派发 AUP 尝试的终态摘要分类为安全/不安全（纯函数）。"""
    data = summary if isinstance(summary, Mapping) else {}
    shutdown = data.get("shutdown") if isinstance(data.get("shutdown"), Mapping) else {}
    attention = data.get("attention") if isinstance(data.get("attention"), Mapping) else {}
    server = data.get("server") if isinstance(data.get("server"), Mapping) else {}
    state = str(data.get("state") or "")
    needs_attention = bool(data.get("needs_attention") or attention.get("required")
                           or shutdown.get("attention_required"))
    if fallback_needs_attention is True:
        needs_attention = True
    needs_attention = needs_attention or bool(shutdown.get("stop_alert")) or state == "STOP_FAILED"
    stop_confirmed = (shutdown.get("stop_confirmed") is True and not needs_attention
                      and shutdown.get("stopped") is not False)
    ownership = shutdown.get("ownership_acquired")
    if ownership is None:
        ownership = server.get("ownership_acquired")
    start_ambiguous = shutdown.get("start_ambiguous")
    if start_ambiguous is None:
        start_ambiguous = server.get("start_ambiguous")
    server_started = shutdown.get("server_started")
    stopped = shutdown.get("stopped")
    base = {
        "state": state,
        "needs_attention": needs_attention,
        "stop_confirmed": stop_confirmed,
        "stopped": stopped,
        "stop_alert": bool(shutdown.get("stop_alert")),
        "ownership_acquired": ownership,
        "start_ambiguous": start_ambiguous,
        "server_started": server_started,
        "summary_present": bool(data),
    }
    if needs_attention:
        kind = "stop_failed" if (state == "STOP_FAILED" or shutdown.get("stop_alert")) else "stop_unconfirmed"
        return {**base, "safe": False, "kind": kind}
    if stop_confirmed:
        return {**base, "safe": True, "kind": "stop_confirmed"}
    if state == "STOP_FAILED":
        return {**base, "safe": False, "kind": "stop_failed"}
    # 未启动证据：仅当摘要明确表明从未启动/未取得所有权且有可解释终态（不是缺失摘要）
    if server_started is False and ownership in (None, False) and not start_ambiguous and state:
        return {**base, "safe": True, "kind": "not_started"}
    if ownership is False and server_started is not True and not start_ambiguous and bool(state):
        return {**base, "safe": True, "kind": "not_started"}
    # 其余（含摘要缺失 / 回执丢失 / 无终态）一律视为资源状态未知
    return {**base, "safe": False, "kind": "launch_state_unknown"}


# ---------------------------------------------------------------------------
# 记录/查询
# ---------------------------------------------------------------------------

def record_blocking(*, kind: str, scope: str, batch_id: str = "", session_id: str = "",
                    task_id: str = "", platform_job_id: str = "", aup_job_id: str = "",
                    reserved_upper_bound: Any = 0.0, message: str = "", detail: Mapping[str, Any] | None = None,
                    error: str = "") -> dict[str, Any]:
    """持久化一条阻塞状态（同一尝试重复记录幂等更新）。"""
    kind = str(kind or "launch_state_unknown")
    if kind not in UNSAFE_KINDS:
        kind = "launch_state_unknown"
    try:
        reserved = float(reserved_upper_bound or 0.0)
    except (TypeError, ValueError):
        reserved = 0.0
    with _LOCK:
        raw = _read_state_raw()
        if raw["corrupt"]:
            # 损坏的守卫状态：保留损坏文件证据，重建一个阻塞条目（fail-closed，不当作干净）
            state = _blank_state()
            state["recovered_from_corrupt"] = True
            _append_audit({"action": "corrupt_state_rebuilt_blocking", "error": raw["error"]})
        else:
            state = raw["state"]
        candidate = {"scope": scope, "batch_id": batch_id, "session_id": session_id,
                     "task_id": task_id, "platform_job_id": platform_job_id, "kind": kind}
        existing = next((e for e in state["entries"]
                         if e.get("status") == "blocked" and _same_attempt(e, candidate)), None)
        now = _now()
        if existing is not None:
            for key in ("batch_id", "session_id", "task_id", "platform_job_id"):
                if candidate[key]:
                    existing[key] = candidate[key]
            existing["updated_at"] = now
            existing["kind"] = kind
            if message:
                existing["message"] = str(message)[:500]
            if detail:
                existing["detail"] = {**existing.get("detail", {}), **detail}
            if aup_job_id:
                existing["aup_job_id"] = aup_job_id
            if reserved:
                existing["reserved_upper_bound"] = round(max(float(existing.get("reserved_upper_bound") or 0.0), reserved), 3)
            if error:
                existing["error"] = str(error)[:500]
            entry = existing
        else:
            entry = {
                "guard_id": f"gsg-{uuid.uuid4().hex[:12]}",
                "status": "blocked", "kind": kind, "scope": str(scope or ""),
                "batch_id": str(batch_id or ""), "session_id": str(session_id or ""),
                "task_id": str(task_id or ""), "platform_job_id": str(platform_job_id or ""),
                "aup_job_id": str(aup_job_id or ""),
                "reserved_upper_bound": round(reserved, 3),
                "message": str(message or default_block_message(kind))[:500],
                "detail": dict(detail or {}),
                "error": str(error or "")[:500],
                "created_at": now, "updated_at": now,
                "resolved_at": None, "resolution": None,
            }
            state["entries"].append(entry)
        gid = entry["guard_id"]
        pending = _PENDING.setdefault(_key(), {})
        pending[gid] = dict(entry)
        _append_audit({**entry, "action": "block"})
        _write_state(state)
        pending.pop(gid, None)
        return dict(entry)


def default_block_message(kind: str) -> str:
    if kind == "stop_failed":
        return "上一次 GPU 会话关机失败（STOP_FAILED/stop_alert）：云端实例可能仍在运行并计费，已阻止新的付费 GPU 启动。"
    if kind == "stop_unconfirmed":
        return "上一次 GPU 会话关机未确认（needs_attention/stop_confirmed=false）：资源状态未知，已阻止新的付费 GPU 启动。"
    if kind == "worker_exception":
        return "上一次 GPU 会话执行/worker 异常退出且无法确认资源已释放：已阻止新的付费 GPU 启动。"
    return "上一次 GPU 启动/执行终态未知（回执丢失或无完整结果）：无法确认云资源已释放，已阻止新的付费 GPU 启动。"


def record_launch_outcome(summary: Mapping[str, Any] | None, *, scope: str, batch_id: str = "",
                          session_id: str = "", task_id: str = "", platform_job_id: str = "",
                          aup_job_id: str = "", reserved_upper_bound: Any = 0.0,
                          fallback_needs_attention: bool | None = None,
                          extra_detail: Mapping[str, Any] | None = None,
                          error: str = "") -> dict[str, Any]:
    """按终态摘要记录：安全终态不写守卫；不安全终态持久化阻塞条目。返回分类+条目。"""
    verdict = classify_launch_outcome(summary, fallback_needs_attention=fallback_needs_attention)
    if verdict.get("safe"):
        return {"recorded": False, "verdict": verdict, "entry": None}
    detail = {"verdict": verdict, "summary_state": verdict.get("state")}
    if extra_detail:
        detail.update(dict(extra_detail))
    entry = record_blocking(kind=str(verdict.get("kind") or "launch_state_unknown"), scope=scope,
                            batch_id=batch_id, session_id=session_id, task_id=task_id,
                            platform_job_id=platform_job_id, aup_job_id=aup_job_id,
                            reserved_upper_bound=reserved_upper_bound, detail=detail, error=error)
    return {"recorded": True, "verdict": verdict, "entry": entry}


def record_unknown(*, scope: str, batch_id: str = "", session_id: str = "", task_id: str = "",
                   platform_job_id: str = "", aup_job_id: str = "", reserved_upper_bound: Any = 0.0,
                   kind: str = "launch_state_unknown", message: str = "",
                   detail: Mapping[str, Any] | None = None, error: str = "") -> dict[str, Any]:
    return record_blocking(kind=kind, scope=scope, batch_id=batch_id, session_id=session_id,
                           task_id=task_id, platform_job_id=platform_job_id, aup_job_id=aup_job_id,
                           reserved_upper_bound=reserved_upper_bound, message=message,
                           detail=detail, error=error)


def blocking_entries(state: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    if state is None:
        raw = _read_state_raw()
        if raw["corrupt"]:
            return [{"guard_id": "corrupt", "status": "blocked", "kind": "launch_state_unknown",
                     "scope": "guard_state", "message": raw["error"], "corrupt": True}]
        state = raw["state"]
    return [dict(e) for e in (state.get("entries") or []) if isinstance(e, Mapping) and e.get("status") == "blocked"]


def _records(root: Path, identity: str):
    try:
        paths = list(root.iterdir())
    except FileNotFoundError:
        return
    for path in paths:
        if path.suffix != ".json":
            continue
        # A Windows writer may be atomically replacing this exact file. Retry this read
        # only. A vanished file, invalid JSON or persistent denial must still block.
        for attempt in range(4):
            try:
                raw = path.read_text(encoding="utf-8")
                break
            except (FileNotFoundError, PermissionError):
                if attempt == 3:
                    raise
                time.sleep(0.01 * (attempt + 1))
        row = json.loads(raw)
        if not isinstance(row, dict) or not row.get(identity) or not row.get("status"):
            raise ValueError("invalid_resource_record")
        yield row


def _model_holds() -> list[dict[str, Any]]:
    # 操作表就是模型中心持久的关机证据。只读扫描，避免对账时触发恢复或重复关机。
    holds = []
    active = _active_platform_job_ids()
    for op in _records(cloud_accounts.root() / "cloud_models" / "operations", "operation_id"):
        oid = op["operation_id"]
        if op["status"] in ("pending", "running") and oid in active:
            continue
        if (op["status"] not in ("completed", "failed", "cancelled", "interrupted")
                or op.get("needs_recovery") or (op.get("attention") or {}).get("required")
                or ((op.get("server_session") or op.get("shutdown") or op.get("aup_job_id"))
                    and (op.get("shutdown") or {}).get("confirmed") is not True)):
            holds.append({"guard_id": oid, "scope": "cloud_model", "status": "blocked",
                          "kind": "stop_unconfirmed", "message": "请通过模型中心恢复检查核实关机。"})
    return holds


def paid_status(trigger: str) -> dict[str, Any]:
    """所有付费入口共用。绝不能忽略对账返回失败或异常。"""
    try:
        result = reconcile_pending_dispatches(trigger=trigger)
        if result.get("ok") is True:
            return blocking_status()
    except Exception:
        pass
    return {"blocked": True, "entries": [], "summary": "reconciliation_failed",
            "message": "GPU 启动安全守卫对账失败，已拒绝付费启动。请核对账本、会话和运行记录。"}


def blocking_status() -> dict[str, Any]:
    """当前是否禁止新的付费 GPU 启动；附带可读原因与审计恢复路径。"""
    raw = _read_state_raw()
    if raw["corrupt"]:
        return {
            "blocked": True, "corrupt_state": True,
            "entries": blocking_entries(None),
            "summary": raw["error"],
            "message": "GPU 启动安全守卫状态文件损坏或不可读，按 fail-closed 阻止新的付费 GPU 启动：" + raw["error"],
            "recovery_hint": ("请不要删除守卫文件来绕过保护：先人工核对云端实例与账本，再通过 "
                              "POST /api/aup/gpu-launch-guard/resolve 以明确说明与证据恢复，或由运维修复状态文件。"),
            "state_file": str(state_path()), "audit_file": str(audit_path()),
        }
    entries = blocking_entries(raw["state"])
    try:
        entries.extend(_model_holds())
    except Exception:
        return {"blocked": True, "entries": entries, "summary": "invalid_model_operation",
                "message": "模型中心操作记录不可读，无法确认关机。"}
    if not entries:
        return {"blocked": False, "corrupt_state": False, "entries": [],
                "summary": "", "message": "", "recovery_hint": "",
                "state_file": str(state_path()), "audit_file": str(audit_path())}
    parts = []
    for e in entries[:6]:
        where = "/".join(x for x in (str(e.get("batch_id") or ""), str(e.get("session_id") or e.get("task_id") or "")) if x)
        parts.append(f"{e.get('guard_id')}（{e.get('kind')}，{e.get('scope')}" + (f"，{where}" if where else "") + "）")
    summary = "；".join(parts)
    return {
        "blocked": True, "corrupt_state": False, "entries": entries, "summary": summary,
        "message": ("账号级 GPU 启动安全守卫处于阻塞状态（上一个 GPU 会话/任务的资源状态未确认或关机失败）："
                    + summary + "。拒绝自动启动新的付费 GPU 会话/预留/派发。"),
        "recovery_hint": ("模型中心操作请在模型中心执行恢复检查。其他记录请先人工核对 AUP 云端实例/任务状态与预算账本（/api/aup/runs、/api/aup/recover 只读恢复检查），"
                          "确认服务器已停止或从未启动且账本已处理；随后对每个 guard_id 调用 "
                          "POST /api/aup/gpu-launch-guard/resolve 提供操作说明、核验证据并明确确认无运行中实例。"
                          "不会因重新预检、重启进程或删除错误提示而自动解除。"),
        "state_file": str(state_path()), "audit_file": str(audit_path()),
    }


def is_blocked() -> bool:
    return bool(blocking_status().get("blocked"))


def list_state() -> dict[str, Any]:
    raw = _read_state_raw()
    status = blocking_status()
    return {
        "schema": SCHEMA, "corrupt_state": bool(raw.get("corrupt")),
        "blocked": bool(status.get("blocked")),
        "blocked_count": len([e for e in (raw["state"]["entries"] if raw.get("state") else []) if e.get("status") == "blocked"]),
        "entries": list(raw["state"]["entries"]) if raw.get("state") else [],
        "message": status.get("message") or "",
        "recovery_hint": status.get("recovery_hint") or "",
        "state_file": str(state_path()), "audit_file": str(audit_path()),
        "owner_id": _owner_id(),
    }


# ---------------------------------------------------------------------------
# 启动/付费入口前的崩溃恢复对账（v3.5.5 独立审查 INDEP-01）
# ---------------------------------------------------------------------------

def _read_jsonl_tolerant(path: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return [], 1
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            bad += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            bad += 1
    return rows, bad


def _attempts_from_ledger(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    attempts: dict[str, dict[str, Any]] = {}
    for ev in rows:
        aid = str(ev.get("attempt_id") or "")
        if not aid:
            continue
        rec = attempts.setdefault(aid, {
            "attempt_id": aid, "task_id": "", "session_id": "", "batch_id": "",
            "dispatched": False, "terminal": False, "reserved": 0.0, "last_event": "",
        })
        kind = str(ev.get("event") or "")
        rec["last_event"] = kind
        if ev.get("task_id"):
            rec["task_id"] = str(ev.get("task_id"))
        if ev.get("session_id"):
            rec["session_id"] = str(ev.get("session_id"))
        if ev.get("batch_id"):
            rec["batch_id"] = str(ev.get("batch_id"))
        if kind == "reserve":
            try:
                rec["reserved"] = max(float(rec["reserved"]), float(ev.get("amount") or 0.0))
            except (TypeError, ValueError):
                pass
        elif kind == "dispatch":
            rec["dispatched"] = True
        elif kind in {"unresolved", "settled", "release_not_started"}:
            rec["terminal"] = True
            if "resource_verdict" in ev:
                rec["resource_verdict"] = ev["resource_verdict"]
    return attempts


def _active_batch_ids(v35: Any) -> set[str]:
    out: set[str] = set()
    try:
        for bid, th in list((getattr(v35, "_BATCH_THREADS", {}) or {}).items()):
            try:
                if th is not None and th.is_alive():
                    out.add(str(bid))
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return out


def _active_platform_job_ids() -> set[str]:
    out: set[str] = set()
    try:
        from . import aup_service  # noqa: WPS433
        active = aup_service.active_run()
        if isinstance(active, Mapping) and active.get("job_id"):
            out.add(str(active.get("job_id")))
    except Exception:  # noqa: BLE001
        pass
    return out


def _resolved_candidate(state: Mapping[str, Any] | None, *, batch_id: str = "", attempt_id: str = "",
                        platform_job_id: str = "") -> bool:
    """同一已派发尝试/运行记录已被人工审计恢复过 → 不重复新建阻塞（避免恢复后被同一陈旧证据再次阻塞）。"""
    if not isinstance(state, Mapping):
        return False
    for e in state.get("entries") or []:
        if not isinstance(e, Mapping) or e.get("status") != "resolved":
            continue
        detail = e.get("detail") if isinstance(e.get("detail"), Mapping) else {}
        if attempt_id and str(detail.get("attempt_id") or "") == attempt_id \
                and str(e.get("batch_id") or "") == batch_id:
            return True
        if platform_job_id and str(e.get("platform_job_id") or "") == platform_job_id:
            return True
    return False


def _safe_attempt(attempt: Mapping[str, Any], session: Mapping[str, Any]) -> bool:
    if not attempt.get("terminal"):
        return False
    if not attempt.get("session_id"):
        verdict = attempt.get("resource_verdict") or {}
        return verdict.get("safe") is True and verdict.get("kind") in ("stop_confirmed", "not_started")
    if (session.get("needs_attention") or session.get("budget_attempt_id") != attempt["attempt_id"]
            or session.get("session_id") != attempt["session_id"]):
        return False
    safety = session.get("launch_safety") or {}
    verdict = safety.get("verdict") or {}
    if verdict.get("safe") is not True or safety.get("blocked_recorded"):
        return False
    shutdown = (session.get("aup_lifecycle") or {}).get("shutdown") or {}
    if shutdown.get("stop_alert") or shutdown.get("attention_required"):
        return False
    if verdict.get("kind") == "stop_confirmed":
        return shutdown.get("stop_confirmed") is True and shutdown.get("stopped") is not False
    return verdict.get("kind") in ("not_started", "not_started_pre_launch_rejected") and not session.get("launch_count")


def reconcile_pending_dispatches(*, trigger: str = "") -> dict[str, Any]:
    """账单结算与关机独立。按尝试、会话、运行记录交叉核实，跳过本进程正在执行的批次。"""
    recorded: list[str] = []
    skipped_live = scanned_batches = 0
    errors: list[str] = []
    try:
        from . import v35_service as v35, aup_service
        with v35._BATCH_LOCK:
            root = v35.batch_root()
            live = _active_batch_ids(v35)
            raw = _read_state_raw()
            if raw["corrupt"]:
                raise ValueError(raw["error"])
            state = raw["state"]
            try:
                directories = sorted(root.iterdir())
            except FileNotFoundError:
                directories = []
            for bdir in directories:
                bid = bdir.name
                if not bid.startswith("batch-") or not bdir.is_dir():
                    continue
                scanned_batches += 1
                if bid in live:
                    skipped_live += 1
                    continue
                with v35._BUDGET_LEDGER_LOCK:
                    ledger = v35._replay_budget_ledger(bdir)
                    if ledger["corrupt"]:
                        raise ValueError("budget_ledger_inconsistent")
                    rows, bad = _read_jsonl_tolerant(bdir / "budget_ledger.jsonl") if ledger["ledger_exists"] else ([], 0)
                if bad:
                    raise ValueError("unreadable_ledger")
                attempts = _attempts_from_ledger(rows)
                sessions = {}
                try:
                    session_dirs = list((bdir / "sessions").iterdir())
                except FileNotFoundError:
                    session_dirs = []
                for sd in session_dirs:
                    if not sd.is_dir():
                        continue
                    try:
                        sess = json.loads((sd / "session.json").read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        continue
                    sessions[sd.name] = sess
                    if sess.get("dispatched_at") or sess.get("launch_safety"):
                        aid = sess.get("budget_attempt_id") or "missing-" + sd.name
                        attempts.setdefault(aid, {"attempt_id": aid, "dispatched": True,
                                                   "session_id": sd.name, "terminal": False})
                for aid, a in attempts.items():
                    if not a["dispatched"]:
                        continue
                    sid = a.get("session_id") or ""
                    sess = sessions.get(sid, {})
                    pid = str(sess.get("platform_job_id") or "")
                    if _safe_attempt(a, sess) or _resolved_candidate(state, batch_id=bid, attempt_id=aid,
                                                                    platform_job_id=pid):
                        continue
                    if any(e["status"] == "blocked" and (
                            (pid and e.get("platform_job_id") == pid) or
                            (bid == e.get("batch_id") and (e.get("detail") or {}).get("attempt_id") == aid))
                           for e in state["entries"]):
                        continue
                    entry = record_blocking(
                        kind="launch_state_unknown", scope="recovered_inflight_attempt",
                        batch_id=bid, session_id=sid, task_id=a.get("task_id") or "", platform_job_id=pid,
                        reserved_upper_bound=a.get("reserved") or 0.0,
                        detail={"source": "dispatch_without_safe_shutdown", "attempt_id": aid,
                                "last_event": a.get("last_event") or "", "trigger": trigger})
                    recorded.append(entry["guard_id"])
            active_jobs = _active_platform_job_ids()
            for rec in aup_service.list_run_records(owner=aup_service.owner_id(), strict=True):
                pid = rec["platform_job_id"]
                if pid in active_jobs or _resolved_candidate(state, platform_job_id=pid):
                    continue
                st = str(rec["status"]).lower()
                if st not in ("running", "queued", "in_progress", "needs_attention") and not rec.get("needs_attention"):
                    if classify_launch_outcome(rec.get("summary") or rec)["safe"]:
                        continue
                if any(e.get("platform_job_id") == pid and e["status"] == "blocked" for e in state["entries"]):
                    continue
                entry = record_blocking(kind="launch_state_unknown", scope="recovered_inflight_run",
                                        platform_job_id=pid, aup_job_id=str(rec.get("aup_job_id") or ""),
                                        detail={"source": "stale_running_run_record", "status": st,
                                                "trigger": trigger})
                recorded.append(entry["guard_id"])
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    return {"ok": not errors, "trigger": trigger, "scanned_batches": scanned_batches,
            "skipped_live_batches": skipped_live, "recorded": recorded, "errors": errors}


def resolve(guard_id: str, *, operator_note: Any, evidence: Any,
            confirm_no_running_instance: Any = False, resolved_by: str = "") -> dict[str, Any]:
    """可审计恢复：逐条解除阻塞，必须提供说明、证据并确认没有仍在运行的云端实例。"""
    gid = guard_id.strip() if isinstance(guard_id, str) else ""
    note_ok = isinstance(operator_note, str)
    ev_ok = isinstance(evidence, str)
    note = operator_note.strip() if note_ok else ""
    ev = evidence.strip() if ev_ok else ""
    errors: list[str] = []
    if not gid:
        errors.append("缺少 guard_id。")
    if not note_ok:
        errors.append("operator_note 必须为字符串（不接受数字/布尔/对象/数组）。")
    elif len(note) < 2:
        errors.append("必须提供人工操作说明（operator_note）。")
    if not ev_ok:
        errors.append("evidence 必须为字符串（不接受数字/布尔/对象/数组）。")
    elif len(ev) < 2:
        errors.append("必须提供云端状态核验证据（evidence，例如只读恢复检查结果/人工确认记录）。")
    if confirm_no_running_instance is not True:
        errors.append("必须显式提供 confirm_no_running_instance=true（确认云端没有仍在运行/计费的实例）。")
    if errors:
        _append_audit({"action": "resolve_rejected", "guard_id": gid, "errors": errors})
        return {"ok": False, "errors": errors, "guard_id": gid}
    with _LOCK:
        raw = _read_state_raw()
        if raw["corrupt"]:
            return {"ok": False, "corrupt_state": True,
                    "errors": ["守卫状态文件损坏，无法按条目恢复；请先修复/核对状态文件与云端实例后再处理。"]}
        state = raw["state"]
        entry = next((e for e in state["entries"] if str(e.get("guard_id") or "") == gid), None)
        if entry is None:
            _append_audit({"action": "resolve_rejected", "guard_id": gid, "errors": ["guard_entry_not_found"]})
            return {"ok": False, "errors": [f"找不到 guard_id={gid} 的记录。"], "guard_id": gid}
        if entry.get("status") == "resolved":
            return {"ok": True, "already_resolved": True, "entry": dict(entry)}
        now = _now()
        _PENDING.setdefault(_key(), {})[gid] = dict(entry)
        entry["status"] = "resolved"
        entry["resolved_at"] = now
        entry["updated_at"] = now
        entry["resolution"] = {
            "operator_note": note[:1000], "evidence": ev[:1000],
            "confirm_no_running_instance": True,
            "resolved_by": str(resolved_by or "operator")[:120], "resolved_at": now,
        }
        # 先确保持久审计可写，再提交核销；写入失败时仍由原阻塞条目保护。
        if not _append_audit({"action": "resolve", "guard_id": gid, **entry["resolution"]}):
            _PENDING.setdefault(_key(), {})[gid] = {**entry, "status": "blocked"}
            return {"ok": False, "errors": ["无法写入核销审计，请修复后重试。"]}
        _write_state(state)
        _PENDING.get(_key(), {}).pop(gid, None)
        return {"ok": True, "already_resolved": False, "entry": dict(entry)}
