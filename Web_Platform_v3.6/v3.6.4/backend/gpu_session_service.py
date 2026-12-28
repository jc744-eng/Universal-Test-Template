"""v3.5.4 单次 GPU 会话多目标批量推理：Web 后端编排（会话计划/执行/恢复/预算/自动关机）。

核心链路（全部复用既有生产代码，不另起云端执行系统）：
1. 计划：`v35_service.plan_batch` 在 execution_mode=gpu_session_batch 时调用 `utt.gpu_session.plan_gpu_sessions`，
   按模型身份/revision/dtype/清单/生成参数/GPU/运行时等兼容性把 AUP 任务分组为 1..N 个会话，
   保守估算每个会话的输入/输出 Token、模型加载/推理/回传关机预留时间与积分上界。
2. 启动：`v35_service.start_batch` 服务端重新计算会话计划（不信任客户端），创建 `sessions/<sid>/session.json`。
3. 执行（本模块 `run_sessions_worker`）：
   - 每个会话：任务新鲜度/预检复核 → 阶段 1 成员 prepare（真实 `_prepare_state`/build_prompt/提示词落盘，暂停不调用云端）
     → 一次 AUP 只读预检 + 一次预算预留（task_id=主成员，session_id=会话）→ 一次派发
     → 真实 `AupRunBackend.generate_batch`（一次 GPU 启动/一次模型加载/顺序多条独立请求，复用 AUP pipeline/cloud_worker）
     → 校验云端 requests.jsonl 与会话请求计划一致 → 按 request_uid 严格映射并逐条保存原始回答（哈希/Token/耗时）
     → 自动关机确认记录 → 会话级一次结算/未结算事件
     → 阶段 2 成员 complete（注入已保存回答，真实解析/落盘/pytest/确定性修复/覆盖率/指标，不再调用云端）
     → 会话/任务分别记录终态、失败原因与预算结果。
   - 任何单条请求失败只影响对应目标；缺失/重复/未知/错配回答均显式记录，不污染其他有效结果。
   - 崩溃恢复：已保存回答（answers_saved）的会话恢复后直接分发，不重新启动 GPU；执行中未知状态不会自动重启
     （标记 interrupted + 未结算保留，需人工核对云端与账本）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

SESSION_SCHEMA = "utt-gpu-session/1"

STAGE_LABELS = {
    "waiting": "等待执行",
    "preparing": "准备请求",
    "environment_preparing": "环境检查",
    "gpu_starting": "GPU 启动",
    "model_loading": "模型加载",
    "inferring": "正在推理",
    "saving_results": "结果保存",
    "returning_results": "结果回传",
    "auto_shutting_down": "自动关机",
    "local_testing": "本地测试执行",
    "coverage_analysis": "覆盖率分析",
    "completed": "已完成",
    "partial": "部分完成",
    "failed": "失败",
    "blocked": "等待处理",
    "cancelled": "已取消",
    "interrupted": "已中断（待人工核对）",
}


def _v35():
    from . import v35_service
    return v35_service


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_text_exact(path: Path) -> str:
    """按原始换行读取文本（不做 Windows 通用换行转换），保证 prompt/answer 字节哈希可复核。"""
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _session_dir(directory: Path, session_id: str) -> Path:
    return Path(directory) / "sessions" / str(session_id)


def _session_path(directory: Path, session_id: str) -> Path:
    return _session_dir(directory, session_id) / "session.json"


def _load_session(directory: Path, session_id: str) -> dict[str, Any] | None:
    path = _session_path(directory, session_id)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _save_session(directory: Path, session: dict[str, Any]) -> None:
    session["updated_at"] = _now()
    _v35()._write_json(_session_path(directory, session["session_id"]), session)


def _log_event(session: dict[str, Any], event: str, **detail: Any) -> None:
    lifecycle = session.setdefault("lifecycle", [])
    lifecycle.append({"t": _now(), "event": event, "detail": detail})
    if len(lifecycle) > 800:
        session["lifecycle"] = lifecycle[-800:]


def _set_stage(session: dict[str, Any], code: str, reason: str = "") -> None:
    session["stage_code"] = code
    session["stage"] = STAGE_LABELS.get(code, code)
    if reason:
        session["status_reason"] = reason


def _mirror_session(state: dict[str, Any], session: dict[str, Any]) -> None:
    """state.sessions[sid] 为轻量镜像（导出/预算汇总/UI 轮询读取；完整细节在 session.json）。"""
    sessions = state.setdefault("sessions", {})
    lifecycle_credits = (session.get("aup_lifecycle") or {}).get("credits") or {}
    sessions[session["session_id"]] = {
        "session_id": session["session_id"],
        "session_index": session.get("session_index"),
        "status": session.get("status"),
        "stage_code": session.get("stage_code"),
        "stage": session.get("stage"),
        "status_reason": session.get("status_reason") or "",
        "task_ids": list(session.get("task_ids") or []),
        "request_count": session.get("request_count"),
        "reserved_upper_bound": session.get("reserved_upper_bound") or 0.0,
        "upper_bound_credits": session.get("upper_bound_credits"),
        "budget_attempt_id": session.get("budget_attempt_id") or "",
        "aup_job_id": session.get("aup_job_id") or "",
        "platform_job_id": session.get("platform_job_id") or "",
        "shared_session": bool(session.get("shared_session")),
        "launch_count": session.get("launch_count") if session.get("launch_count") is not None else 0,
        "model_load_count": session.get("model_load_count") if session.get("model_load_count") is not None else 0,
        "progress": dict(session.get("progress") or {}),
        "shutdown": dict((session.get("aup_lifecycle") or {}).get("shutdown") or {}),
        "needs_attention": bool(session.get("needs_attention")),
        "budget_outcome": session.get("budget_outcome") or "",
        "launch_safety": dict(session.get("launch_safety") or {}),
        "context_capacity_summary": dict(session.get("context_capacity_summary") or {}),
        "context_capacity_blocked_tasks": sorted((session.get("context_capacity_blocked_tasks") or {}).keys()),
        "gpu_launch_guard": dict(session.get("gpu_launch_guard") or {}),
        "aup_lifecycle": {"credits": dict(lifecycle_credits),
                          "launch_count": session.get("launch_count") or 0,
                          "model_load_count": session.get("model_load_count") or 0,
                          "shutdown": dict((session.get("aup_lifecycle") or {}).get("shutdown") or {})},
        "created_at": session.get("created_at"), "started_at": session.get("started_at"),
        "finished_at": session.get("finished_at"),
        "lifecycle_tail": list((session.get("lifecycle") or [])[-12:]),
    }


# ---------------------------------------------------------------------------
# 计划与初始化
# ---------------------------------------------------------------------------

def build_plan_session_section(tasks: list[dict[str, Any]], *, budget_cap: Any,
                               limits_raw: Any = None, profile_raw: Any = None,
                               estimate_callback: Callable | None = None) -> dict[str, Any]:
    from utt import gpu_session as gs
    limits = gs.normalize_session_limits(limits_raw)
    profile = gs.normalize_estimation_profile(profile_raw)
    session_plan = gs.plan_gpu_sessions(
        tasks, limits=limits, budget_max_credits_total=budget_cap,
        estimate_callback=estimate_callback, profile_raw=profile)
    return {"execution_mode": "gpu_session_batch", "session_limits": limits,
            "estimation_profile": profile, "session_plan": session_plan}


def initialize_sessions_state(batch_id: str, directory: Path, state: dict[str, Any],
                              session_plan: Mapping[str, Any]) -> None:
    directory = Path(directory)
    sessions_mirror: dict[str, Any] = {}
    state["sessions"] = sessions_mirror
    messages = {b.get("task_id"): b for b in (session_plan.get("blocked_tasks") or []) if isinstance(b, Mapping)}
    state_task_summaries: dict[str, list[str]] = {}
    for sp in session_plan.get("sessions") or []:
        sid = str(sp["session_id"])
        requests = []
        for r in sp.get("requests") or []:
            requests.append({
                "request_index": r.get("request_index"),
                "request_uid": r.get("request_uid"),
                "local_request_id": r.get("local_request_id"),
                "task_id": r.get("task_id"),
                "project_id": r.get("project_id"),
                "project_name": r.get("project_name"),
                "project_dir": r.get("project_dir"),
                "target_file": r.get("target_file"),
                "target_kind": r.get("target_kind"),
                "target_symbol": r.get("target_symbol"),
                "repeat_index": r.get("repeat_index"),
                "allowed_output_path": r.get("allowed_output_path"),
                "max_new_tokens": r.get("max_new_tokens"),
                "estimated_input_tokens": r.get("estimated_input_tokens"),
                "estimated_output_tokens": r.get("estimated_output_tokens"),
                "estimated_inference_seconds": r.get("estimated_inference_seconds"),
                "prompt_estimate": r.get("prompt_estimate") or {},
                "context_capacity": copy.deepcopy(r.get("context_capacity") or {}),
                # 准备/推理后填充
                "prompt_path": "", "prompt_chars": None,
                "prompt_sha256": "", "request_sha256": "",
                "status": "pending", "ok": None, "error_kind": "", "error_message": "",
                "input_tokens": None, "output_tokens": None, "seconds": None, "tokens_per_second": None,
                "finish": None, "truncated": False, "reused": False,
                "raw_reply_path": "", "raw_reply_sha256": "", "output_sha256": "",
                "experiment": "", "experiment_dir": "", "aup_job_id": "",
            })
        session = {
            "schema": SESSION_SCHEMA, "session_id": sid, "batch_id": batch_id,
            "session_index": sp.get("session_index"), "execution_mode": "gpu_session_batch",
            "status": "pending" if sp.get("status") != "blocked" else "blocked",
            "stage_code": "waiting", "stage": STAGE_LABELS["waiting"], "status_reason": "",
            "compatibility_key": sp.get("compatibility_key"),
            "compatibility": copy.deepcopy(dict(sp.get("compatibility") or {})),
            "task_ids": list(sp.get("task_ids") or []),
            "primary_task_id": (list(sp.get("task_ids") or []) or [""])[0],
            "shared_session": len(sp.get("task_ids") or []) > 1,
            "request_count": sp.get("request_count"), "requests": requests,
            "runtime_minutes": sp.get("runtime_minutes"), "max_credits": sp.get("max_credits"),
            "reserve_shutdown_seconds": sp.get("reserve_shutdown_seconds")
            or (session_plan.get("limits") or {}).get("reserve_shutdown_seconds") or 45,
            "fixed_overhead_seconds": sp.get("fixed_overhead_seconds"),
            "time_capacity": copy.deepcopy(sp.get("time_capacity") or {}),
            "upper_bound_credits": sp.get("upper_bound_credits"),
            "configured_max_credits": sp.get("configured_max_credits"),
            "reserved_upper_bound": 0.0,
            "estimated_input_tokens": sp.get("estimated_input_tokens"),
            "estimated_output_tokens": sp.get("estimated_output_tokens"),
            "estimated_inference_seconds": sp.get("estimated_inference_seconds"),
            "estimated_total_seconds": sp.get("estimated_total_seconds"),
            "context_capacity_summary": copy.deepcopy(sp.get("context_capacity_summary") or {}),
            "capacity_seconds": sp.get("capacity_seconds"), "usable_seconds": sp.get("usable_seconds"),
            "split_from_previous_reason": sp.get("split_from_previous_reason") or "",
            "split_from_previous_session_id": sp.get("split_from_previous_session_id") or "",
            "planned_status": sp.get("status"), "blocked_reasons": list(sp.get("blocked_reasons") or []),
            "budget_attempt_id": "", "aup_job_id": "", "platform_job_id": "",
            "launch_count": 0, "model_load_count": 0, "model_load_started_count": 0,
            "progress": {"completed": 0, "total": sp.get("request_count") or 0, "current_request_uid": ""},
            "result_integrity": {}, "budget_outcome": "", "needs_attention": False,
            "waiting_attention_reason": "",
            "aup_lifecycle": {"launch_count": 0, "model_load_count": 0, "credits": {},
                              "shutdown": {}, "summary": {}},
            "task_summaries": {tid: {"status": "pending"} for tid in (sp.get("task_ids") or [])},
            "lifecycle": [], "created_at": _now(), "started_at": None, "finished_at": None,
        }
        _log_event(session, "session_planned", task_ids=session["task_ids"],
                   request_count=session["request_count"], upper_bound_credits=session["upper_bound_credits"],
                   split_from_previous_reason=session["split_from_previous_reason"])
        if session["status"] == "blocked":
            session["status_reason"] = "；".join(session["blocked_reasons"])
            session["stage_code"] = "blocked"
            session["stage"] = STAGE_LABELS["blocked"]
        _save_session(directory, session)
        _mirror_session(state, session)
    state["blocked_session_task_reasons"] = {
        tid: {"reason": b.get("reason"), "detail": b.get("detail")} for tid, b in messages.items()
    }


# ---------------------------------------------------------------------------
# 工作线程入口
# ---------------------------------------------------------------------------

def run_sessions_worker(batch_id: str, directory: Path, state: dict[str, Any],
                        plan: Mapping[str, Any]) -> None:
    runner = _SessionRunner(batch_id, Path(directory), state, plan)
    runner.run()


class _SessionRunner:
    def __init__(self, batch_id: str, directory: Path, state: dict[str, Any], plan: Mapping[str, Any]):
        self.v35 = _v35()
        self.batch_id = batch_id
        self.directory = directory
        self.state = state
        self.plan = dict(plan or {})
        from . import aup_service, runner_bridge
        from utt import cancel as utt_cancel, gpu_session as gs, credit_ledger as cl
        from utt.model_providers import ModelRequest, ModelResult
        self.aup = aup_service
        self.bridge = runner_bridge
        self.cancel_mod = utt_cancel
        self.gs = gs
        self.credit_ledger = cl
        self.ModelRequest = ModelRequest
        self.ModelResult = ModelResult
        self.payload_by_id = {
            str(t.get("task_id")): t for t in (self.plan.get("tasks") or []) if isinstance(t, Mapping)
        }
        budget = state.get("budget") if isinstance(state.get("budget"), Mapping) else {}
        self.budget_cap = budget.get("max_credits_total")
        session_plan = self.plan.get("gpu_session_plan") if isinstance(self.plan.get("gpu_session_plan"), Mapping) else {}
        self.limits = dict(self.plan.get("session_limits") or session_plan.get("limits") or {})
        self.tokens: dict[tuple[str, str], Any] = {}
        self.member_tokens: dict[str, Any] = {}

    # ---- 基础状态更新 -----------------------------------------------------
    def _save_state_locked(self) -> None:
        with self.v35._BATCH_LOCK:
            try:
                self.v35._save_state(self.directory, self.state)
            except OSError:
                pass

    def _task_log(self, task_id: str, message: str) -> None:
        try:
            self.v35._task_log(self.directory, task_id, self.state, str(message))
        except Exception:  # noqa: BLE001
            pass

    def _session_log(self, session: dict[str, Any], message: str) -> None:
        # 会话日志写入主成员日志（任务日志文件）
        primary = session.get("primary_task_id") or ""
        if primary:
            self._task_log(primary, f"[session {session.get('session_id')}] {message}")

    def _persist_session(self, session: dict[str, Any]) -> None:
        _save_session(self.directory, session)
        with self.v35._BATCH_LOCK:
            _mirror_session(self.state, session)
            self.state["active_session_id"] = (
                None if session.get("status") in {"completed", "partial", "failed", "blocked",
                                                  "cancelled", "interrupted"}
                else session["session_id"])
            try:
                self.v35._save_state(self.directory, self.state)
            except OSError:
                pass

    def _set_tasks(self, updates: dict[str, dict[str, Any]]) -> None:
        with self.v35._BATCH_LOCK:
            for tid, fields in updates.items():
                if tid in (self.state.get("tasks") or {}):
                    self.v35._set_task(self.state, tid, **fields)
            try:
                self.v35._save_state(self.directory, self.state)
            except OSError:
                pass

    def _block_members(self, session: dict[str, Any], member_ids: list[str], *,
                       reason: str, error: str, status: str = "blocked") -> None:
        updates = {}
        for tid in member_ids:
            updates[tid] = {"status": status, "finished_at": _now(), "reason": reason, "error": error,
                            "gpu_session_id": session["session_id"]}
            session.setdefault("task_summaries", {})[tid] = {
                "status": status, "reason": reason, "error": error}
        self._set_tasks(updates)
        self._session_log(session, f"成员任务标记 {status}（{reason}）：{error}")

    # ---- 主循环 -----------------------------------------------------------
    def run(self) -> None:
        try:
            self._recover_sessions()
            ordered = sorted(
                (s for s in (self.state.get("sessions") or {}).values() if isinstance(s, Mapping)),
                key=lambda s: (s.get("session_index") or 0, str(s.get("session_id"))))
            for mirror in ordered:
                sid = str(mirror.get("session_id"))
                session = _load_session(self.directory, sid)
                if session is None:
                    continue
                self._handle_session(session)
        except Exception as exc:  # noqa: BLE001
            with self.v35._BATCH_LOCK:
                for session in self._all_sessions():
                    if session.get("status") not in {"completed", "partial", "failed", "blocked",
                                                     "cancelled", "interrupted"}:
                        self._fail_running_session(session, f"会话编排异常：{type(exc).__name__}: {exc}")
                try:
                    self.v35._save_state(self.directory, self.state)
                except OSError:
                    pass
        finally:
            # 会话终态同步幂等索引（v3.5.4）：任务级索引状态/预算未结算标记与批次 state 保持一致，
            # 避免会话任务索引长期停留在 pending 导致后续恢复/去重交叉核对误判。
            try:
                self._reconcile_terminal_session_tasks()
            except Exception:  # noqa: BLE001
                pass
            try:
                for session in self._all_sessions():
                    self._sync_index_entries(session)
            except Exception:  # noqa: BLE001
                pass

    def _reconcile_terminal_session_tasks(self) -> None:
        """v3.5.5：所属会话已处于终态或记录缺失/损坏却仍 pending/running 的成员任务不得永久 pending。"""
        terminal = {"completed", "partial", "failed", "blocked", "cancelled", "interrupted"}
        # 镜像存在但 session.json 缺失/损坏：会话工作线程无法恢复该会话，成员不得永久 pending（也不会自动重派发付费任务）
        for sid, mirror in list((self.state.get("sessions") or {}).items()):
            doc = _load_session(self.directory, sid)
            if isinstance(doc, Mapping) and str(doc.get("status") or ""):
                continue
            if not isinstance(mirror, Mapping):
                continue
            orphan_missing = [str(tid) for tid in (mirror.get("task_ids") or [])
                              if str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "") in {"pending", "running"}]
            if not orphan_missing:
                continue
            self._set_tasks({tid: {
                "status": "blocked", "finished_at": _now(),
                "reason": "session_record_missing_or_corrupt",
                "error": ("所属 GPU 会话记录缺失或损坏：成员任务不得永久 pending，也不会自动重新派发付费云端任务"
                          "（未启动云端 GPU）；请人工核对账本/云端状态后重新生成计划。"),
                "gpu_session_id": str(sid)} for tid in orphan_missing})
            self._save_state_locked()
        for session in self._all_sessions():
            if str(session.get("status") or "") not in terminal:
                continue
            orphan = [tid for tid in (session.get("task_ids") or [])
                      if str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "") in {"pending", "running"}]
            if not orphan:
                continue
            self._block_members(
                session, orphan, reason="session_already_terminal",
                error=("所属 GPU 会话已处于终态（" + str(session.get("status")) + "）：不会自动重新派发付费云端任务"
                       "（未启动云端 GPU）；请核对会话记录与预算账本后重新生成计划或人工处理。"),
                status="blocked")
            for tid in orphan:
                session.setdefault("task_summaries", {})[tid] = {"status": "blocked",
                                                                 "reason": "session_already_terminal"}
            _log_event(session, "session_terminal_orphans_blocked", task_ids=orphan)
            _save_session(self.directory, session)
            with self.v35._BATCH_LOCK:
                _mirror_session(self.state, session)
            self._save_state_locked()

    def _sync_index_entries(self, session: dict[str, Any]) -> None:
        v35 = self.v35
        try:
            with v35._BATCH_LOCK:
                bundle = v35._load_index_checked()
                if bundle.get("recovery_write_failed"):
                    return
                index = bundle.get("index") or v35._new_empty_index()
                view = v35._ledger_state_view(self.directory, self.state)
                sid = str(session.get("session_id") or "")
                changed = False
                for tid in session.get("task_ids") or []:
                    task = (self.state.get("tasks") or {}).get(tid) or {}
                    key = str(task.get("idempotency_key") or "")
                    exec_key = str(task.get("execution_key") or "")
                    if not key:
                        continue
                    unresolved = bool(view["unresolved_owners"].get(tid))
                    entry = {
                        "batch_id": self.batch_id, "task_id": tid, "idempotency_key": key,
                        "status": task.get("status"),
                        "experiment": task.get("experiment") or "",
                        "updated_at": v35._now(),
                        "budget_unresolved": unresolved,
                        "budget_outcome": task.get("budget_outcome") or session.get("budget_outcome") or "",
                        "repeat_index": task.get("repeat_index"),
                        "execution_dedupe_key": exec_key,
                        "gpu_session_id": sid,
                    }
                    index.setdefault("keys", {})[key] = dict(entry)
                    if exec_key:
                        index.setdefault("execution_keys", {})[exec_key] = dict(entry)
                    changed = True
                if changed:
                    v35._save_index(index)
        except Exception:  # noqa: BLE001
            pass

    def _all_sessions(self) -> list[dict[str, Any]]:
        out = []
        for sid in sorted((self.state.get("sessions") or {}).keys()):
            doc = _load_session(self.directory, sid)
            if doc is not None:
                out.append(doc)
        return out

    def _fail_running_session(self, session: dict[str, Any], reason: str) -> None:
        pending = [tid for tid in (session.get("task_ids") or [])
                   if str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "") in {"pending", "running"}]
        if pending:
            self._block_members(session, pending, reason="session_worker_exception", error=reason,
                                status="interrupted")
        session["status"] = "failed"
        session["status_reason"] = reason
        _set_stage(session, "failed")
        session["finished_at"] = _now()
        _log_event(session, "session_failed", reason=reason)
        # v3.5.5 问题一：已派发/可能已启动的会话因编排异常退出 → 资源状态未知，持久化阻塞后续付费启动
        try:
            dispatched = bool(session.get("dispatched_at") or session.get("aup_job_id") or session.get("platform_job_id"))
            if dispatched:
                from . import gpu_launch_guard
                gpu_launch_guard.record_unknown(
                    scope="gpu_session_worker_exception", batch_id=self.batch_id,
                    session_id=str(session.get("session_id") or ""),
                    task_id=str(session.get("primary_task_id") or ""),
                    platform_job_id=str(session.get("platform_job_id") or ""),
                    aup_job_id=str(session.get("aup_job_id") or ""),
                    reserved_upper_bound=float(session.get("reserved_upper_bound")
                                               or session.get("max_credits") or 0.0),
                    kind="worker_exception",
                    message="GPU 会话编排异常退出且无法确认云端资源已释放：" + str(reason)[:300],
                    detail={"reason": str(reason)[:300]})
        except Exception:
            gpu_launch_guard.latch_failure(scope="gpu_session", batch_id=self.batch_id,
                                           session_id=session.get("session_id"),
                                           platform_job_id=session.get("platform_job_id"))
        _save_session(self.directory, session)
        _mirror_session(self.state, session)

    # ---- 恢复 -------------------------------------------------------------
    def _recover_sessions(self) -> None:
        v35 = self.v35
        for sid, mirror in list((self.state.get("sessions") or {}).items()):
            session = _load_session(self.directory, sid)
            if session is None:
                continue
            status = str(session.get("status") or "")
            if status in {"completed", "partial", "failed", "blocked", "cancelled", "interrupted"}:
                continue

            def _st(tid: str) -> str:
                return str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "")

            if status == "answers_saved":
                resumable = [tid for tid in (session.get("task_ids") or [])
                             if _st(tid) in {"pending", "running", "interrupted"}]
                if resumable:
                    # 上次已保存回答但尚未分发：继续分发（不重新启动 GPU、不重复预留）
                    _log_event(session, "session_recovered_answers_saved", pending_tasks=resumable)
                    _save_session(self.directory, session)
                continue
            pending_tasks = [tid for tid in (session.get("task_ids") or []) if _st(tid) in {"pending", "running"}]
            if not pending_tasks:
                continue
            if status in {"pending", "planned", "waiting"}:
                continue
            # 其余中间态（preparing/prepared/budget_reserved/dispatched/gpu_started/inferring/...）
            attempt_id = session.get("budget_attempt_id") or ""
            dispatched = bool(session.get("dispatched_at")) or bool(session.get("aup_job_id")) \
                or bool(session.get("platform_job_id"))
            view = v35._ledger_state_view(self.directory, self.state)
            attempt = (view.get("attempts") or {}).get(attempt_id) if attempt_id else None
            if not dispatched and (attempt is None or (attempt.get("terminal") is None and not attempt.get("dispatched"))):
                # 已预留但未派发：可确认未启动后安全释放，不启动新 GPU
                if attempt_id and attempt and attempt.get("terminal") is None:
                    try:
                        v35._append_budget_event(self.directory, {
                            "event": "release_not_started", "batch_id": self.batch_id,
                            "task_id": session.get("primary_task_id") or "",
                            "attempt_id": attempt_id, "session_id": sid,
                            "reason": "session_interrupted_before_dispatch_confirmed_not_started",
                        })
                    except Exception:  # noqa: BLE001
                        pass
                self._block_members(
                    session, pending_tasks, reason="session_interrupted_before_dispatch",
                    error="共享 GPU 会话在派发前中断（可证明未启动云端 GPU），已安全释放预留；请重新提交任务。",
                    status="failed")
                session["status"] = "failed"
                session["status_reason"] = "session_interrupted_before_dispatch"
                session["budget_outcome"] = "released_not_started"
                session["finished_at"] = _now()
                _set_stage(session, "failed")
                _log_event(session, "session_recovered_before_dispatch", attempt_id=attempt_id)
                _save_session(self.directory, session)
                with v35._BATCH_LOCK:
                    v35._apply_ledger_to_state(self.directory, self.state)
                    _mirror_session(self.state, session)
                self._save_state_locked()
                continue
            # 已派发/可能在云端运行：绝不自动重复创建 GPU 实例；保留未结算预留，交人工核对
            if attempt_id and attempt and attempt.get("terminal") is None:
                try:
                    v35._append_budget_event(self.directory, {
                        "event": "unresolved", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "",
                        "attempt_id": attempt_id, "session_id": sid,
                        "reason": "session_interrupted_in_flight_unknown_state",
                    })
                except Exception:  # noqa: BLE001
                    pass
            self._block_members(
                session, pending_tasks, reason="session_interrupted_in_flight",
                error=("共享 GPU 会话在执行中中断（云端状态未知）：不会自动重复启动 GPU 或重复收费；"
                       "未结算预留保持占用，请人工核对云端实例/关机状态与账本后再处理。"),
                status="interrupted")
            session["status"] = "interrupted"
            session["needs_attention"] = True
            session["status_reason"] = "session_interrupted_in_flight_unknown_state"
            session["finished_at"] = _now()
            _set_stage(session, "interrupted")
            _log_event(session, "session_recovered_interrupted", attempt_id=attempt_id)
            # v3.5.5 问题一：在飞中断/崩溃恢复后资源状态未知 → 持久化阻塞后续付费启动（进程重启后仍生效）
            try:
                from . import gpu_launch_guard
                gpu_launch_guard.record_unknown(
                    scope="gpu_session_recovery", batch_id=self.batch_id, session_id=sid,
                    task_id=str(session.get("primary_task_id") or ""),
                    platform_job_id=str(session.get("platform_job_id") or ""),
                    aup_job_id=str(session.get("aup_job_id") or ""),
                    reserved_upper_bound=float(session.get("reserved_upper_bound")
                                               or session.get("max_credits") or 0.0),
                    kind="launch_state_unknown",
                    message="共享 GPU 会话在派发后中断（进程重启/在飞崩溃），云端资源状态未知；已阻止后续付费 GPU 启动。",
                    detail={"attempt_id": attempt_id, "dispatched": dispatched,
                            "status_before_recovery": status})
            except Exception:
                gpu_launch_guard.latch_failure(scope="gpu_session", batch_id=self.batch_id,
                                               session_id=session.get("session_id"),
                                               platform_job_id=session.get("platform_job_id"))
            _save_session(self.directory, session)
            with v35._BATCH_LOCK:
                v35._apply_ledger_to_state(self.directory, self.state)
                _mirror_session(self.state, session)
            self._save_state_locked()

    # ---- 会话处理 ---------------------------------------------------------
    def _handle_session(self, session: dict[str, Any]) -> None:
        v35 = self.v35
        sid = session["session_id"]
        status = str(session.get("status") or "")
        if status in {"completed", "partial", "failed", "cancelled", "interrupted"}:
            return
        eligible = {"pending"} | ({"running", "interrupted"} if status == "answers_saved" else set())
        pending = [tid for tid in (session.get("task_ids") or [])
                   if str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "") in eligible]
        if status == "blocked":
            reasons = session.get("blocked_reasons") or ["session_plan_blocked"]
            first = str(reasons[0]) if reasons else "session_plan_blocked"
            code = first.split("（")[0].strip()
            self._block_members(
                session, pending, reason=code or "session_blocked",
                error="共享 GPU 会话在计划阶段被阻塞：" + "；".join(str(x) for x in reasons)
                      + "（未启动云端 GPU，未产生费用）。")
            return
        # 运行时阻塞类任务（plan_batch 规划阶段标记为 blocked_tasks，例如 merged 模式）
        blocked_map = self.state.get("blocked_session_task_reasons") or {}
        for tid in list(pending):
            info = blocked_map.get(tid)
            if isinstance(info, Mapping):
                self._block_members(session, [tid], reason=str(info.get("reason") or "session_task_blocked"),
                                    error=str(info.get("detail") or "该任务不能加入共享 GPU 会话。"))
        pending = [tid for tid in (session.get("task_ids") or [])
                   if str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "") in eligible]
        if not pending:
            if status == "answers_saved":
                # 已保存回答但没有待处理任务（可能上次已完成分发）：按任务状态收尾
                self._finalize_session_after_distribution(session)
                return
            member_statuses = [str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "")
                               for tid in (session.get("task_ids") or [])]
            if member_statuses and all(s == "blocked" for s in member_statuses):
                session["status"] = "blocked"
                session["status_reason"] = session.get("status_reason") or "all_members_blocked"
            elif member_statuses and all(s == "cancelled" for s in member_statuses):
                session["status"] = "cancelled"
                session["status_reason"] = session.get("status_reason") or "all_members_cancelled"
            elif member_statuses and all(s in {"failed", "blocked", "interrupted"} for s in member_statuses):
                session["status"] = "failed"
                session["status_reason"] = session.get("status_reason") or "all_members_failed_or_blocked"
            else:
                session["status"] = "failed"
                session["status_reason"] = session.get("status_reason") or "no_pending_tasks"
            session["finished_at"] = _now()
            _set_stage(session, session["status"] if session["status"] in STAGE_LABELS else "failed")
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
            return
        if status == "answers_saved":
            # 恢复路径：回答已保存，直接从分发/完成阶段继续（不启动 GPU、不重复预留/派发）
            self._distribute_and_finalize(session, pending)
            return
        self._execute_session(session, pending)

    # ---- 会话执行（新会话） -----------------------------------------------
    def _execute_session(self, session: dict[str, Any], pending: list[str]) -> None:
        v35 = self.v35
        sid = session["session_id"]
        session["started_at"] = session.get("started_at") or _now()
        session["status"] = "running"
        _set_stage(session, "preparing")
        _log_event(session, "session_started", pending_tasks=list(pending))
        self._persist_session(session)
        # 取消令牌（每成员一个，支持按任务取消与全局停止）
        tokens: dict[str, Any] = {}
        for tid in session["task_ids"]:
            token = self.cancel_mod.CancelToken()
            tokens[tid] = token
            self.member_tokens[tid] = token
            with v35._BATCH_LOCK:
                v35._BATCH_TOKENS[v35._token_key(self.batch_id, tid)] = token
        attempt_id = ""
        attempt_dispatched = False
        account_locked = False
        task_ref_acquired = False
        platform_job_id = ""
        try:
            # 1) 取消/停止预检查
            active = self._filter_cancelled_before_start(session, pending, tokens)
            if not active:
                session["status"] = "cancelled"
                session["status_reason"] = "all_members_cancelled_before_start"
                session["finished_at"] = _now()
                _set_stage(session, "cancelled")
                _save_session(self.directory, session)
                _mirror_session(self.state, session)
                return
            # 2) 成员新鲜度/预检复核
            active = self._validate_members(session, active)
            if not active:
                session["status"] = "blocked"
                session["status_reason"] = "no_valid_members_after_validation"
                session["finished_at"] = _now()
                _set_stage(session, "blocked")
                _save_session(self.directory, session)
                _mirror_session(self.state, session)
                return
            # 3) 预算一致性/未结算保护/启动次数/预算上限检查（云端预检之前，本地/账本检查）
            if not self._pre_budget_guard(session, active):
                return
            # 4) AUP 只读预检（一次）
            preflight = self._session_preflight(session, active)
            if not preflight.get("ok"):
                self._block_session_after_preflight(session, active, preflight)
                return
            # 5) 成员 prepare：构建并保存独立请求 prompt（本地，不调用云端）
            prepared = self._prepare_members(session, active, tokens)
            if not prepared:
                session["status"] = "failed"
                session["status_reason"] = "session_prepare_failed_all_members"
                session["finished_at"] = _now()
                _set_stage(session, "failed")
                _save_session(self.directory, session)
                _mirror_session(self.state, session)
                return
            active = [tid for tid in active if tid in prepared]
            if not self._bind_captured_requests(session, active, prepared):
                return
            # 5.5) v3.5.5 问题二/四：执行入口硬上限与上下文容量最终复核（实际捕获的完整提示词 + 输出预算 + 会话运行时配置）
            active = self._enforce_session_request_limit(session, active)
            runtime_cfg = prepared[active[0]]["runtime_config"] if active else {}
            session_settings = dict(runtime_cfg)
            if active:
                session_settings["aup_max_new_tokens"] = max(
                    prepared[tid]["runtime_config"]["aup_max_new_tokens"] for tid in active)
            session_settings["aup_runtime_minutes"] = int(session.get("runtime_minutes") or 20)
            # Member preparation expanded the default for the original model duration.
            # When the session is shorter, derive that default again just as preflight did.
            if active and self.payload_by_id[active[0]]["payload"].get("aup_task_timeout_seconds") is None:
                session_settings["aup_task_timeout_seconds"] = self.gs.aup_settings.default_task_timeout_seconds(
                    session_settings["aup_runtime_minutes"])
            session_settings["aup_max_credits"] = float(session.get("max_credits") or 80.0)
            session_settings["aup_reserve_shutdown_seconds"] = int(session.get("reserve_shutdown_seconds") or 45)
            if active:
                active = self._enforce_session_context_capacity(session, active, session_settings)
            if not active:
                session["status"] = "blocked"
                session["status_reason"] = "no_valid_members_after_request_limit_or_context_capacity"
                session["finished_at"] = _now()
                _set_stage(session, "blocked")
                _save_session(self.directory, session)
                _mirror_session(self.state, session)
                return
            self._set_tasks({tid: {"status": "running", "started_at": _now(),
                                   "gpu_session_id": sid,
                                   "session_shared": bool(session.get("shared_session"))}
                             for tid in active})
            with v35._BATCH_LOCK:
                self.state["active_task_id"] = session.get("primary_task_id") or active[0]
                try:
                    v35._save_state(self.directory, self.state)
                except OSError:
                    pass
            # 6) 账户单飞锁 / 动态模型引用（在预检与准备之后、预算预留之前）
            platform_job_id = f"aup-gpusess-{uuid.uuid4().hex[:10]}"
            session["platform_job_id"] = platform_job_id
            snapshot = runtime_cfg.get("aup_model_snapshot") if isinstance(runtime_cfg.get("aup_model_snapshot"), dict) else {}
            if snapshot.get("source") == "cloud_model_registry":
                try:
                    from . import cloud_model_service
                    acquired, acquire_error = cloud_model_service.acquire_task_reference(platform_job_id, snapshot)
                except Exception as exc:  # noqa: BLE001
                    acquired, acquire_error = False, f"云端模型引用登记失败：{exc}"
                if not acquired:
                    self._block_members(session, active, reason="model_reference_unavailable",
                                        error=acquire_error or "模型正被其他任务占用，拒绝启动云端会话。", status="failed")
                    self._finish_session_simple(session, "failed", "model_reference_unavailable")
                    return
                task_ref_acquired = True
            locked, holder = self.aup.try_acquire_account(
                platform_job_id, model_id=str(snapshot.get("model_id") or ""),
                model_name=str(snapshot.get("repository_id") or runtime_cfg.get("model") or ""),
                model_revision=str(snapshot.get("resolved_revision") or ""))
            if not locked:
                self._block_members(
                    session, active, reason="aup_account_busy",
                    error="同一 AUP 账户同时仅允许一个云端 GPU 任务：已有平台任务 "
                          f"{str((holder or {}).get('job_id') or '未知')} 正在执行；拒绝并发启动第二个收费实例。",
                    status="blocked")
                self._finish_session_simple(session, "blocked", "aup_account_busy")
                return
            account_locked = True
            # 7) 会话设置（session_settings 已在 5.5 由已解析运行时配置 + 会话运行时/预算上限构造）
            session_settings = dict(session_settings)
            session_settings["aup_runtime_minutes"] = int(session.get("runtime_minutes") or 20)
            session_settings["aup_max_credits"] = float(session.get("max_credits") or 80.0)
            session_settings["aup_reserve_shutdown_seconds"] = int(session.get("reserve_shutdown_seconds") or 45)
            # 7.5) v3.5.5 预留前再次复核账号级 GPU 启动安全守卫（不得仅凭预检与先前状态放行）
            guard_now = self._guard_status()
            if guard_now.get("blocked"):
                session["gpu_launch_guard"] = {k: guard_now.get(k) for k in
                                               ("blocked", "summary", "message", "recovery_hint", "state_file")}
                self._block_members(session, active, reason="gpu_launch_guard_blocked",
                                    error=self._guard_block_message(guard_now), status="blocked")
                self._finish_session_simple(session, "blocked", "gpu_launch_guard_blocked")
                return
            # 8) 预算预留（一次/会话）
            receipt = self._reserve_session_budget(session, active, preflight)
            if receipt.get("blocked"):
                self._block_members(session, active, reason=str(receipt.get("reason") or "budget_blocked"),
                                    error=str(receipt.get("message") or "会话预算预留被拒绝。"), status="blocked")
                self._finish_session_simple(session, "blocked", str(receipt.get("reason") or "budget_blocked"))
                return
            attempt_id = str(receipt.get("attempt_id") or "")
            if self._cancelled(active, tokens):
                try:
                    v35._append_budget_event(self.directory, {
                        "event": "release_not_started", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                        "session_id": sid, "reason": "cancelled_before_dispatch_confirmed_not_started",
                    })
                except Exception:  # noqa: BLE001
                    pass
                self._mark_budget_attempt(attempt_id, "released_not_started", dispatched=False,
                                          reason="cancelled_before_dispatch")
                for tid in active:
                    if tokens[tid].is_cancelled():
                        self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                                "reason": "task_cancelled",
                                                "error": "任务在派发前被取消。",
                                                "budget_outcome": "released_not_started"}})
                        session["task_summaries"][tid] = {"status": "cancelled"}
                    else:
                        self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                                "reason": "session_cancelled_before_dispatch",
                                                "error": "会话在派发前被取消。",
                                                "budget_outcome": "released_not_started"}})
                        session["task_summaries"][tid] = {"status": "cancelled"}
                session["budget_outcome"] = "released_not_started"
                self._finish_session_simple(session, "cancelled", "cancelled_before_dispatch")
                return
            # 8.5) v3.5.5 派发前最终复核安全守卫：若预留后出现新的阻塞 → 确认未启动、释放预留、不派发
            guard_now = self._guard_status()
            if guard_now.get("blocked"):
                try:
                    v35._append_budget_event(self.directory, {
                        "event": "release_not_started", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                        "session_id": sid, "reason": "gpu_launch_guard_blocked_before_dispatch",
                    })
                except Exception:  # noqa: BLE001
                    pass
                self._mark_budget_attempt(attempt_id, "released_not_started", dispatched=False,
                                          reason="gpu_launch_guard_blocked")
                session["budget_outcome"] = "released_not_started"
                session["gpu_launch_guard"] = {k: guard_now.get(k) for k in
                                               ("blocked", "summary", "message", "recovery_hint", "state_file")}
                self._block_members(session, active, reason="gpu_launch_guard_blocked",
                                    error=self._guard_block_message(guard_now), status="blocked")
                self._finish_session_simple(session, "blocked", "gpu_launch_guard_blocked")
                return
            # 9) Only commit after the saved prompts and the final runtime checks pass.
            def record_dispatch() -> None:
                nonlocal attempt_dispatched
                with v35._BATCH_LOCK:
                    if dispatch.checking and self._cancelled(active, tokens):
                        raise self.cancel_mod.CancelledError("共享 GPU 会话派发前已停止。")
                    for tid in active:
                        v35._verify_batch_store(self.payload_by_id[tid]["payload"])
                    # Finish fallible local writes before committing the launch in the ledger.
                    _set_stage(session, "gpu_starting")
                    _log_event(session, "cloud_session_dispatching", request_count=session.get("request_count"),
                               platform_job_id=platform_job_id)
                    self._persist_session(session)
                    v35._append_budget_event(self.directory, {
                        "event": "dispatch", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                        "session_id": sid,
                    })
                    attempt_dispatched = True
                    session["dispatched_at"] = _now()
                    session["budget_outcome"] = "dispatched"
                    self._mark_budget_attempt(attempt_id, "dispatched")

            dispatch = self.aup.BatchDispatch(record_dispatch)
            outcome = self._run_cloud_session(session, active, prepared, session_settings, platform_job_id, dispatch)
            # outcome: {"ok_to_distribute": bool, "cancelled": bool, "needs_attention": bool, ...}
            # 11) 会话级结算/未结算（一次）
            if not attempt_dispatched:
                v35._append_budget_event(self.directory, {
                    "event": "release_not_started", "batch_id": self.batch_id,
                    "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                    "session_id": sid, "reason": "session_local_validation_failed",
                })
                session["budget_outcome"] = "released_not_started"
                self._mark_budget_attempt(attempt_id, "released_not_started")
                attempt_id = ""
            else:
                self._settle_session_budget(session, attempt_id, outcome)
            # 12) 分发到每个成员实验（本地解析/落盘/pytest/修复/覆盖率/指标）
            if attempt_dispatched and outcome.get("ok_to_distribute"):
                self._distribute_and_finalize(session, active, prepared)
            else:
                self._finalize_without_distribution(session, active, outcome)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            self._session_log(session, "会话执行异常：" + err[:400])
            if attempt_id and attempt_dispatched:
                try:
                    v35._append_budget_event(self.directory, {
                        "event": "unresolved", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                        "session_id": sid, "reason": "exception_after_dispatch",
                    })
                except Exception:  # noqa: BLE001
                    pass
                session["budget_outcome"] = "unresolved_failed"
                self._mark_budget_attempt(attempt_id, "unresolved_failed")
                # v3.5.5 问题一：已派发后异常 → 资源状态未知，持久化阻塞后续付费启动
                try:
                    from . import gpu_launch_guard
                    gpu_launch_guard.record_unknown(
                        scope="gpu_session_worker_exception", batch_id=self.batch_id, session_id=sid,
                        task_id=str(session.get("primary_task_id") or ""),
                        platform_job_id=str(platform_job_id or ""),
                        aup_job_id=str(session.get("aup_job_id") or ""),
                        reserved_upper_bound=float(session.get("reserved_upper_bound")
                                                   or session.get("max_credits") or 0.0),
                        kind="worker_exception",
                        message="GPU 会话执行异常（已派发后，云端资源状态未知）：" + err[:300],
                        detail={"error": err[:400]})
                except Exception:
                    gpu_launch_guard.latch_failure(scope="gpu_session", batch_id=self.batch_id,
                                                   session_id=session.get("session_id"),
                                                   platform_job_id=session.get("platform_job_id"))
            elif attempt_id and not attempt_dispatched:
                try:
                    v35._append_budget_event(self.directory, {
                        "event": "release_not_started", "batch_id": self.batch_id,
                        "task_id": session.get("primary_task_id") or "", "attempt_id": attempt_id,
                        "session_id": sid, "reason": "exception_before_dispatch_confirmed_not_started",
                    })
                except Exception:  # noqa: BLE001
                    pass
                session["budget_outcome"] = "released_not_started"
            remaining = [tid for tid in active if (self.state.get("tasks") or {}).get(tid, {}).get("status")
                         in {"pending", "running"}]
            if remaining:
                self._block_members(session, remaining, reason="session_exception",
                                    error="共享 GPU 会话执行异常：" + err[:400],
                                    status="failed" if not attempt_dispatched else "interrupted")
            session["status"] = "failed" if not attempt_dispatched else "interrupted"
            session["status_reason"] = "session_exception"
            session["error"] = err[:500]
            session["finished_at"] = _now()
            _set_stage(session, "failed")
            _log_event(session, "session_exception", error=err[:400])
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
        finally:
            for tid, token in tokens.items():
                with v35._BATCH_LOCK:
                    cur = v35._BATCH_TOKENS.get(v35._token_key(self.batch_id, tid))
                    if cur is token:
                        v35._BATCH_TOKENS.pop(v35._token_key(self.batch_id, tid), None)
            if account_locked and platform_job_id:
                try:
                    self.aup.release_account(platform_job_id)
                except Exception:  # noqa: BLE001
                    pass
            if task_ref_acquired and platform_job_id:
                try:
                    from . import cloud_model_service
                    cloud_model_service.release_task_reference(platform_job_id)
                except Exception:  # noqa: BLE001
                    pass
            with v35._BATCH_LOCK:
                v35._apply_ledger_to_state(self.directory, self.state)
                _mirror_session(self.state, session)
            self._save_state_locked()

    # ---- 执行前校验辅助 ---------------------------------------------------
    def _cancelled(self, active: list[str], tokens: Mapping[str, Any]) -> bool:
        v35 = self.v35
        if v35._BATCH_STOP.get(self.batch_id) or self.state.get("stop_requested"):
            return True
        return any(getattr(tokens.get(t), "is_cancelled", lambda: False)() for t in active)

    # ---- 执行入口硬上限与上下文容量复核（v3.5.5 问题二/四） ----------------
    def _enforce_session_request_limit(self, session: dict[str, Any], active: list[str]) -> list[str]:
        """执行入口复核：任何成员任务的请求数与会话请求总数都不得超过 max_requests_per_session。"""
        limits = self.limits or {}
        try:
            max_requests = limits.get("max_requests_per_session")
        except Exception:  # noqa: BLE001
            max_requests = None
        if max_requests is None:
            return active
        max_requests = int(max_requests)
        by_task: dict[str, list[dict[str, Any]]] = {}
        for r in session.get("requests") or []:
            by_task.setdefault(str(r.get("task_id") or ""), []).append(r)
        kept: list[str] = []
        blocked_any = False
        for tid in active:
            count = len(by_task.get(tid, []))
            if count > max_requests:
                self._block_members(
                    session, [tid], reason="task_exceeds_session_request_limit",
                    error=(f"执行前复核：该逻辑任务包含 {count} 条独立推理请求，超过 max_requests_per_session={max_requests}；"
                           "同一任务的请求不可拆分，拒绝送入共享 GPU 会话（未启动云端 GPU，未产生费用）。"))
                blocked_any = True
                continue
            kept.append(tid)
        total = sum(len(by_task.get(tid, [])) for tid in kept)
        if total > max_requests:
            self._block_members(
                session, kept, reason="max_requests_per_session_exceeded",
                error=(f"执行前复核：会话请求总数 {total} 超过 max_requests_per_session={max_requests}；"
                       "拒绝启动云端 GPU（未产生费用）。"))
            kept = []
            blocked_any = True
        if blocked_any:
            remaining = [r for r in session.get("requests") or [] if r.get("task_id") in kept]
            session["request_count"] = len(remaining)
            session["progress"]["total"] = len(remaining)
            _log_event(session, "session_request_limit_enforced", max_requests_per_session=max_requests,
                       remaining_tasks=list(kept), remaining_requests=len(remaining))
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
        return kept

    def _enforce_session_context_capacity(self, session: dict[str, Any], active: list[str],
                                          session_settings: Mapping[str, Any]) -> list[str]:
        """派发前上下文容量最终复核：使用实际捕获的完整提示词 + 会话运行时配置逐请求核对。

        超限/高风险/配置缺失的成员任务在付费前阻塞（仅阻塞该任务，其余成员仍可执行）；不静默截断内容。
        """
        from utt import gpu_session as gs
        from . import context_capacity as cc
        budget = cc.resolve_context_budget(session_settings)
        by_task: dict[str, list[dict[str, Any]]] = {}
        for r in session.get("requests") or []:
            by_task.setdefault(str(r.get("task_id") or ""), []).append(r)
        kept: list[str] = []
        blocked_tasks: list[str] = []
        sdir = _session_dir(self.directory, session["session_id"])
        for tid in active:
            reqs = by_task.get(tid, [])
            problems: list[str] = []
            caps: list[dict[str, Any]] = []
            for r in reqs:
                prompt_text = ""
                if r.get("prompt_path"):
                    try:
                        prompt_text = _read_text_exact(sdir / str(r["prompt_path"]))
                    except Exception:  # noqa: BLE001
                        prompt_text = ""
                if not prompt_text:
                    cap = {"schema": gs.CONTEXT_CAPACITY_SCHEMA, "status": "blocked", "blocking": True,
                           "code": "context_prompt_missing", "message": "完整提示词文件缺失或为空，无法核对上下文容量。",
                           "exact": False, "count_method": "unavailable",
                           "input_tokens": 0, "estimated_input_tokens": None, "exact_input_tokens": None,
                           "prompt_chars": 0, "max_new_tokens": int(r.get("max_new_tokens") or 0),
                           "total_tokens": 0, "conservative_total_tokens": None,
                           "context_limit": budget.get("context_limit"),
                           "max_total_tokens": budget.get("max_total_tokens"),
                           "headroom_tokens": None, "budget_source": str(budget.get("budget_source") or ""),
                           "uncertainty_note": "", "suggestions": ["重新生成计划并确认目标文件存在后重试"]}
                else:
                    est = gs.estimate_prompt_tokens_from_chars(len(prompt_text))
                    exact_tokens = None
                    count_method = "estimate_chars_ratio"
                    try:
                        exact = cc.count_input_tokens_exact(prompt_text, session_settings, budget)
                    except Exception:  # noqa: BLE001
                        exact = None
                    if isinstance(exact, Mapping):
                        if exact.get("available"):
                            exact_tokens = int(exact["exact_input_tokens"])
                            count_method = str(exact.get("count_method") or "exact_local_tokenizer")
                        elif exact.get("error"):
                            count_method = "estimate_chars_ratio(local_tokenizer_failed)"
                    try:
                        cons = gs.estimate_prompt_tokens_conservative(prompt_text)
                    except Exception:  # noqa: BLE001
                        cons = {"conservative_input_tokens": None}
                    cap = gs.evaluate_context_capacity(
                        estimated_input_tokens=est.get("estimated_input_tokens"),
                        max_new_tokens=int(r.get("max_new_tokens") or 0),
                        budget_raw=budget, prompt_chars=len(prompt_text),
                        exact_input_tokens=exact_tokens, count_method=count_method,
                        conservative_input_tokens=cons.get("conservative_input_tokens"))
                    r["prompt_chars"] = len(prompt_text)
                    gs.apply_prompt_char_limit(cap, len(prompt_text), session_settings.get("max_prompt_chars"))
                r["context_capacity"] = cap
                caps.append(cap)
                if cap.get("blocking"):
                    problems.append(f"{r.get('target_file')}: {cap.get('message') or cap.get('code')}")
            if problems:
                first = next((c for c in caps if c.get("blocking")), {})
                self._block_members(
                    session, [tid], reason=str(first.get("code") or "context_capacity_blocked"),
                    error="上下文容量预检未通过（未启动云端 GPU，未产生费用；未截断内容）："
                          + "；".join(problems)[:900])
                session.setdefault("context_capacity_blocked_tasks", {})[tid] = {
                    "problems": problems[:8], "suggestions": list(first.get("suggestions") or [])[:6]}
                blocked_tasks.append(tid)
                continue
            kept.append(tid)
        pool = ([r for r in session.get("requests") or [] if r.get("task_id") in kept]
                if kept else list(session.get("requests") or []))
        session["context_capacity_summary"] = gs.summarize_context_capacity(
            r.get("context_capacity") for r in pool)
        if blocked_tasks:
            remaining = [r for r in session.get("requests") or [] if r.get("task_id") in kept]
            session["request_count"] = len(remaining)
            session["progress"]["total"] = len(remaining)
            session["estimated_input_tokens"] = sum(int(r.get("estimated_input_tokens") or 0) for r in remaining)
            session["estimated_output_tokens"] = sum(int(r.get("estimated_output_tokens") or 0) for r in remaining)
            session["estimated_inference_seconds"] = round(
                sum(float(r.get("estimated_inference_seconds") or 0) for r in remaining), 3)
            session["estimated_total_seconds"] = round(
                float(session.get("fixed_overhead_seconds") or 0) + session["estimated_inference_seconds"], 3)
            _log_event(session, "session_context_capacity_blocked_members",
                       blocked_task_ids=list(blocked_tasks), remaining_tasks=list(kept),
                       remaining_requests=len(remaining), budget_source=str(budget.get("budget_source") or ""))
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
        return kept

    def _filter_cancelled_before_start(self, session: dict[str, Any], pending: list[str],
                                       tokens: Mapping[str, Any]) -> list[str]:
        v35 = self.v35
        active: list[str] = []
        with v35._BATCH_LOCK:
            disk = v35._read_json(self.directory / "state.json") or {}
            disk_tasks = disk.get("tasks") if isinstance(disk.get("tasks"), dict) else {}
            pending_set = v35._BATCH_PENDING_CANCELS.setdefault(self.batch_id, set())
            stop = bool(v35._BATCH_STOP.get(self.batch_id) or disk.get("stop_requested")
                        or self.state.get("stop_requested"))
            for tid in pending:
                d_task = disk_tasks.get(tid) if isinstance(disk_tasks, dict) else None
                cancelled = (tid in pending_set) or (isinstance(d_task, dict)
                                                     and d_task.get("status") == "cancelled")
                pending_set.discard(tid)
                if cancelled or stop:
                    reason = str((d_task or {}).get("reason") or ("全局停止：任务已取消" if stop else "任务已取消"))
                    tokens[tid].cancel(reason)
                    self._set_tasks({tid: {"status": "cancelled", "reason": reason,
                                            "finished_at": _now(),
                                            "gpu_session_id": session["session_id"]}})
                    session["task_summaries"][tid] = {"status": "cancelled"}
                    continue
                active.append(tid)
        return active

    def _validate_members(self, session: dict[str, Any], active: list[str]) -> list[str]:
        v35 = self.v35
        valid: list[str] = []
        for tid in active:
            task_def = self.payload_by_id.get(tid)
            if not isinstance(task_def, Mapping) or not isinstance(task_def.get("payload"), Mapping):
                self._block_members(session, [tid], reason="plan_task_missing",
                                    error="计划中找不到该任务的执行载荷，拒绝执行（未启动云端）。")
                continue
            freshness = v35._verify_task_plan_freshness(task_def)
            if freshness.get("checked") and not freshness.get("ok"):
                self._block_members(
                    session, [tid], reason=str(freshness.get("reason") or "stale_plan_source_changed"),
                    error="计划已过期：被测源码、依赖、测试基线或有效生成配置已变化，拒绝按旧计划执行；请重新生成计划。")
                continue
            payload = dict(task_def["payload"])
            try:
                v35._verify_batch_store(payload)
                fresh_ok, fresh_errors, _meta = self.bridge.validate_start_payload(
                    dict(payload), str(payload.get("runs_dir") or ""))
            except Exception as exc:  # noqa: BLE001
                fresh_ok, fresh_errors = False, [f"{type(exc).__name__}: {exc}"]
            if not fresh_ok:
                self._block_members(
                    session, [tid], reason="aup_preflight_failed",
                    error="AUP 执行前检查失败（未启动云端实例）：执行前检查未通过："
                          + "；".join(fresh_errors or ["未知原因"]))
                continue
            valid.append(tid)
        return valid

    def _guard_status(self) -> dict[str, Any]:
        """读取账号级 GPU 启动安全守卫状态（不可读时 fail-closed 视为阻塞）。"""
        try:
            from . import gpu_launch_guard
            return gpu_launch_guard.paid_status("gpu_session")
        except Exception as exc:  # noqa: BLE001
            return {"blocked": True, "entries": [],
                    "message": "GPU 启动安全守卫不可用（fail-closed）：" + f"{type(exc).__name__}: {str(exc)[:200]}",
                    "recovery_hint": ""}

    def _guard_block_message(self, guard: Mapping[str, Any]) -> str:
        msg = str(guard.get("message") or "账号级 GPU 启动安全守卫处于阻塞状态。")
        hint = str(guard.get("recovery_hint") or "")
        return ("GPU 启动安全守卫阻止新的付费启动（未启动云端 GPU，未产生费用）：" + msg
                + (" 恢复路径：" + hint if hint else ""))

    def _pre_budget_guard(self, session: dict[str, Any], active: list[str]) -> bool:
        v35 = self.v35
        # v3.5.5 问题一：新预留/预检/派发前复核账号级持久化安全守卫（不得仅凭下次账户预检结果放行）
        guard = self._guard_status()
        session["gpu_launch_guard"] = {k: guard.get(k) for k in
                                       ("blocked", "summary", "message", "recovery_hint", "state_file", "audit_file")}
        if guard.get("blocked"):
            self._block_members(session, active, reason="gpu_launch_guard_blocked",
                                error=self._guard_block_message(guard))
            self._finish_session_simple(session, "blocked", "gpu_launch_guard_blocked")
            return False
        with v35._BATCH_LOCK:
            view = v35._ledger_state_view(self.directory, self.state)
            if view.get("inconsistent"):
                self._block_members(
                    session, active, reason="budget_ledger_inconsistent",
                    error="预算账本/状态一致性校验失败，拒绝启动云端会话："
                          + "；".join((view.get("issues") or [])[:6]))
                self._finish_session_simple(session, "blocked", "budget_ledger_inconsistent")
                return False
            unresolved_by_task = view.get("unresolved_by_task") or {}
            unresolved_members = [tid for tid in active if unresolved_by_task.get(tid)]
            # 会话级未结算尝试（共享会话上一轮中断等）
            session_attempts = (self.state.get("sessions") or {}).get(session["session_id"], {}).get("budget_attempt_id")
            unresolved_session = [m for m in view.get("active_attempts") or []
                                  if str(m.get("session_id") or "") == session["session_id"]
                                  and (not session_attempts or m.get("attempt_id") == session_attempts)]
            if unresolved_session and not session.get("budget_attempt_id"):
                unresolved_members = list(active)
            if unresolved_members:
                self._block_members(
                    session, active, reason="unresolved_budget_attempt",
                    error="会话成员存在未结算预算尝试（已派发或未能确认未启动），预留未释放；"
                          "拒绝自动重跑，需人工核对结算或核销。")
                self._finish_session_simple(session, "blocked", "unresolved_budget_attempt")
                return False
            # GPU 启动次数上限（整批）
            limits = self.limits or {}
            max_launches = limits.get("max_gpu_launches")
            if max_launches is not None:
                launches_done = 0
                for sid, mirror in (self.state.get("sessions") or {}).items():
                    if not isinstance(mirror, Mapping):
                        continue
                    try:
                        launches_done += int(mirror.get("launch_count") or 0)
                    except (TypeError, ValueError):
                        pass
                if launches_done + 1 > int(max_launches):
                    self._block_members(
                        session, active, reason="max_gpu_launches_exceeded",
                        error=f"已达到最大 GPU 启动次数上限 max_gpu_launches={max_launches}"
                              f"（已启动 {launches_done} 次）：拒绝启动新会话（未启动云端 GPU）。")
                    self._finish_session_simple(session, "blocked", "max_gpu_launches_exceeded")
                    return False
                session["launches_before"] = launches_done
            # 总预算上界
            committed = float(view.get("committed") or 0.0)
            upper = float(session.get("max_credits") or 80.0)
            if self.budget_cap is not None and committed + upper > float(self.budget_cap) + 1e-9:
                self._block_members(
                    session, active, reason="gpu_session_budget_exceeded",
                    error=f"总预算上限 {self.budget_cap} 不足以覆盖已预留/已结算上界 {round(committed, 3)} + "
                          f"本会话上界 {upper}；拒绝启动会话（未启动云端 GPU）。")
                self._finish_session_simple(session, "blocked", "gpu_session_budget_exceeded")
                return False
            session["budget_before"] = round(committed, 6)
        return True

    def _session_preflight(self, session: dict[str, Any], active: list[str]) -> dict[str, Any]:
        payload0 = copy.deepcopy(dict(self.payload_by_id[active[0]]["payload"]))
        # The worker retains each row's limit. The shared envelope must cover the largest row.
        active_requests = [r for r in session["requests"] if r.get("task_id") in active]
        payload0["aup_max_new_tokens"] = max(r["max_new_tokens"] for r in active_requests)
        # 会话指纹材料：在首个成员 payload 基础上标记会话范围（请求数/会话标识/成员任务）
        payload0["aup_session_id"] = session["session_id"]
        payload0["aup_session_request_count"] = len(active_requests)
        payload0["aup_session_task_ids"] = list(active)
        # 会话级运行时/预算/关机预留上限（覆盖成员原值，确保预检估算与真实会话配置一致）
        payload0["aup_runtime_minutes"] = int(session.get("runtime_minutes") or payload0.get("aup_runtime_minutes") or 20)
        payload0["aup_max_credits"] = float(session.get("max_credits") or payload0.get("aup_max_credits") or 80.0)
        payload0["aup_reserve_shutdown_seconds"] = int(session.get("reserve_shutdown_seconds")
                                                         or payload0.get("aup_reserve_shutdown_seconds") or 45)
        # focus_files 取所有成员目标去重并集（用于指纹/展示；真实请求数由 session_request_count 指定）
        all_targets: list[str] = []
        for tid in active:
            p = self.payload_by_id[tid].get("payload") or {}
            for f in p.get("focus_files") or []:
                if str(f) not in all_targets:
                    all_targets.append(str(f))
        if all_targets:
            payload0["focus_files"] = all_targets[: int(self.gs.aup_settings.MAX_BATCH_REQUESTS)]
        runs_dir = str(payload0.get("runs_dir") or "")
        try:
            pf = self.aup.preflight_payload(
                payload0, runs_dir, session_request_count=len(active_requests),
                check_context_capacity=False)  # 共享会话上下文容量在成员 prepare 后以实际提示词逐请求复核
            if pf.get("ok"):
                token_value = str(pf.get("confirm_token") or "")
                fp = str(pf.get("fingerprint") or self.aup.request_fingerprint(payload0, runs_dir))
                token_ok, token_msg = self.aup.verify_confirm_token(token_value, fp)
                if not token_ok:
                    return {"ok": False, "reason": "confirm_token_invalid", "message": token_msg}
            return pf
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": "aup_preflight_exception",
                    "errors": [f"{type(exc).__name__}: {exc}"]}

    def _block_session_after_preflight(self, session: dict[str, Any], active: list[str],
                                       pf: Mapping[str, Any]) -> None:
        details = "；".join(str(x) for x in (pf.get("errors") or ["未知原因"]))
        self._block_members(
            session, active, reason="aup_preflight_failed",
            error="AUP 只读预检未通过（未启动云端 GPU）：" + details[:500])
        session["status"] = "blocked"
        session["status_reason"] = "aup_preflight_failed"
        session["finished_at"] = _now()
        _set_stage(session, "blocked")
        _log_event(session, "session_preflight_failed", errors=list(pf.get("errors") or [])[:8])
        _save_session(self.directory, session)
        _mirror_session(self.state, session)

    def _finish_session_simple(self, session: dict[str, Any], status: str, reason: str) -> None:
        session["status"] = status
        session["status_reason"] = reason
        session["finished_at"] = _now()
        _set_stage(session, status if status in STAGE_LABELS else "failed")
        _log_event(session, f"session_{status}", reason=reason)
        _save_session(self.directory, session)
        _mirror_session(self.state, session)
        self._save_state_locked()

    # ---- 成员 prepare ------------------------------------------------------
    def _prepare_members(self, session: dict[str, Any], active: list[str],
                         tokens: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        prepared: dict[str, dict[str, Any]] = {}
        for tid in active:
            payload = copy.deepcopy(dict(self.payload_by_id[tid]["payload"]))

            def _log(msg: str, _tid: str = tid) -> None:
                self._task_log(_tid, msg)

            def _stage(stage: str, _tid: str = tid) -> None:
                self._task_log(_tid, f"[stage] {stage}")

            handler: dict[str, Any] = {}
            try:
                with self.cancel_mod.bind(tokens[tid]):
                    res = self.bridge.execute_practice_1_or_3(
                        payload, _log, _stage, session_prepare_holder=handler)
                if not isinstance(res, dict) or not res.get("session_prepared"):
                    raise RuntimeError("成员 prepare 未返回 session_prepared 结果")
                captured = list(res.get("captured") or handler.get("captured") or [])
                prepared[tid] = {
                    "payload": payload,
                    "experiment": str(res.get("experiment") or ""),
                    "experiment_dir": str(res.get("experiment_dir") or ""),
                    "runs_dir": str(res.get("runs_dir") or ""),
                    "staged": str(res.get("staged") or ""),
                    "captured": captured,
                    "runtime_config": dict(res.get("aup_runtime_config") or {}),
                }
                self._task_log(tid, f"共享会话请求已准备：{len(captured)} 条独立请求，实验 {res.get('experiment')}")
            except self.cancel_mod.CancelledError as exc:
                self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                       "reason": "task_cancelled", "error": f"已取消：{exc}"}})
                session["task_summaries"][tid] = {"status": "cancelled", "reason": "prepare_cancelled"}
                self._task_log(tid, f"共享会话 prepare 被取消：{exc}")
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                self._set_tasks({tid: {"status": "failed", "finished_at": _now(),
                                       "reason": "session_prepare_failed",
                                       "error": "共享会话成员请求准备失败（未启动云端 GPU）：" + err[:400]}})
                session["task_summaries"][tid] = {"status": "failed", "reason": "session_prepare_failed",
                                                  "error": err[:300]}
                self._task_log(tid, "共享会话成员请求准备失败：" + err[:400])
        return prepared

    def _bind_captured_requests(self, session: dict[str, Any], active: list[str],
                                prepared: Mapping[str, Mapping[str, Any]]) -> bool:
        """把每个成员 prepare 捕获的请求绑定到会话请求表；任何不一致 fail-closed。"""
        sid = session["session_id"]
        planned_by_key = {(r["task_id"], r["local_request_id"]): r for r in session.get("requests") or []}
        seen_keys: set[tuple[str, str]] = set()
        errors: list[str] = []
        prompt_files: dict[str, str] = {}
        runtime_keys: dict[str, str] = {}
        for tid in active:
            info = prepared[tid]
            for cap in info.get("captured") or []:
                key = (tid, str(cap.get("request_id") or ""))
                req = planned_by_key.get(key)
                if req is None:
                    errors.append(f"prepared_request_not_in_session_plan:{tid}:{cap.get('request_id')}")
                    continue
                if key in seen_keys:
                    errors.append(f"duplicate_prepared_request:{tid}:{cap.get('request_id')}")
                    continue
                seen_keys.add(key)
                if str(cap.get("target") or "") != str(req.get("target_file") or ""):
                    errors.append(f"prepared_target_mismatch:{cap.get('request_id')}")
                    continue
                if cap.get("batch_mode") not in {"independent", ""}:
                    errors.append(f"prepared_batch_mode_invalid:{cap.get('request_id')}")
                    continue
                if req.get("allowed_output_path") and cap.get("allowed_output_path") \
                        and str(req["allowed_output_path"]) != str(cap["allowed_output_path"]):
                    errors.append(f"prepared_allowed_path_mismatch:{cap.get('request_id')}")
                    continue
                prompt = str(cap.get("prompt") or "")
                prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                if not prompt or prompt_sha != str(cap.get("prompt_sha256") or ""):
                    errors.append(f"prepared_prompt_hash_invalid:{cap.get('request_id')}")
                    continue
                if type(cap.get("max_tokens")) is not int or cap["max_tokens"] != req.get("max_new_tokens"):
                    errors.append(f"prepared_token_limit_changed:{cap.get('request_id')}")
                    continue
                old_sha = str(req.get("prompt_sha256") or (req.get("prompt_estimate") or {}).get("prompt_sha256") or "")
                if old_sha and old_sha != prompt_sha:
                    errors.append(f"prepared_prompt_changed:{cap.get('request_id')}")
                    continue
                if not info.get("experiment_dir"):
                    errors.append(f"prepared_experiment_missing:{tid}")
                    continue
                prompt_rel = f"prompts/{req['request_uid']}.txt"
                prompt_files[req["request_uid"]] = prompt
                req.update({
                    "prompt_path": prompt_rel,
                    "prompt_chars": len(prompt),
                    "prompt_sha256": prompt_sha,
                    "request_sha256": str(cap.get("request_sha256") or ""),
                    "max_new_tokens": int(cap.get("max_tokens") or req.get("max_new_tokens") or 0),
                    "temperature": float(cap.get("temperature") or 0.0),
                    "experiment": str(info.get("experiment") or ""),
                    "experiment_dir": str(info.get("experiment_dir") or ""),
                    "allowed_output_path": str(cap.get("allowed_output_path") or req.get("allowed_output_path") or ""),
                })
            expected_keys = {k for k in planned_by_key if k[0] == tid}
            got_keys = {k for k in seen_keys if k[0] == tid}
            if expected_keys != got_keys:
                errors.append(f"prepared_request_set_mismatch:{tid}:expected={len(expected_keys)}:got={len(got_keys)}")
            rc = info.get("runtime_config") or {}
            expected_chars = self.payload_by_id[tid]["payload"].get("max_prompt_chars")
            if expected_chars is not None and (type(rc.get("max_prompt_chars")) is not int
                                               or rc["max_prompt_chars"] != expected_chars):
                errors.append(f"prepared_max_prompt_chars_changed:{tid}")
            runtime_material = {
                k: rc.get(k) for k in (
                    "model", "model_mode", "aup_model_name", "aup_model_revision", "aup_dtype",
                    "aup_model_source", "aup_model_id", "aup_model_key", "aup_gpu_selection", "aup_gpu_count",
                    "aup_batch_mode", "aup_do_sample", "aup_temperature", "aup_top_p", "aup_top_k",
                    "aup_thinking_mode", "aup_cache_strategy", "aup_allow_model_download",
                    "aup_auto_shutdown", "aup_auto_restart", "aup_reserve_shutdown_seconds",
                    "max_prompt_chars", "context_window")
            }
            if runtime_material["aup_do_sample"] is False:
                for field in ("aup_temperature", "aup_top_p", "aup_top_k"):
                    runtime_material.pop(field)
            # 每个成员独立拍摄快照，采集时刻可跨秒。保留版本、清单、验证绑定等全部配置。
            snapshot = dict(rc.get("aup_model_snapshot") or {})
            snapshot.pop("snapshot_at", None)
            runtime_material["snapshot"] = self.gs.canonical_sha256(snapshot)
            runtime_keys[tid] = self.gs.canonical_sha256(runtime_material)
        if len(set(runtime_keys.values())) > 1:
            errors.append("resolved_session_member_runtime_mismatch")
        if errors:
            err = "；".join(errors[:6])
            self._block_members(session, active, reason="session_request_binding_failed",
                                error="共享会话请求绑定/一致性校验失败（未启动云端 GPU）：" + err,
                                status="failed")
            session["status"] = "failed"
            session["status_reason"] = "session_request_binding_failed"
            session["error"] = err[:500]
            session["finished_at"] = _now()
            _set_stage(session, "failed")
            _log_event(session, "session_binding_failed", errors=errors[:10])
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
            return False
        for uid, prompt in prompt_files.items():
            try:
                from utt.storage import atomic_write_text
                atomic_write_text(_session_dir(self.directory, sid) / "prompts" / f"{uid}.txt", prompt)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"prompt_persist_failed:{uid}:{exc}")
        if errors:
            self._block_members(session, active, reason="session_prompt_persist_failed",
                                error="共享会话提示词落盘失败：" + "；".join(errors[:4]), status="failed")
            session["status"] = "failed"
            session["status_reason"] = "session_prompt_persist_failed"
            session["finished_at"] = _now()
            _set_stage(session, "failed")
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
            return False
        session["requests"] = [planned_by_key.get((r["task_id"], r["local_request_id"]), r)
                               for r in session.get("requests") or []]
        session["runtime_member_key"] = runtime_keys.get(active[0]) if active else ""
        _log_event(session, "session_requests_bound", request_count=len(session.get("requests") or []),
                   active_tasks=list(active))
        _save_session(self.directory, session)
        return True

    # ---- 预算预留/派发/结算 -------------------------------------------------
    def _mark_budget_attempt(self, attempt_id: str, outcome: str, *, dispatched: bool | None = None,
                             **extra: Any) -> None:
        v35 = self.v35
        if dispatched is None:
            dispatched = outcome != "released_not_started"
        with v35._BATCH_LOCK:
            for tid, task in (self.state.get("tasks") or {}).items():
                if not isinstance(task, dict):
                    continue
                touched = False
                for item in task.get("budget_attempts") or []:
                    if isinstance(item, dict) and item.get("attempt_id") == attempt_id:
                        item["outcome"] = outcome
                        item["dispatched"] = bool(dispatched)
                        item.update(extra)
                        touched = True
                if touched or task.get("budget_attempt_id") == attempt_id:
                    task["budget_outcome"] = outcome
            for s in (self.state.get("sessions") or {}).values():
                if isinstance(s, dict):
                    for item in s.get("budget_attempts") or []:
                        if isinstance(item, dict) and item.get("attempt_id") == attempt_id:
                            item["outcome"] = outcome
                            item["dispatched"] = bool(dispatched)
                            item.update(extra)
            self._save_state_locked()

    def _reserve_session_budget(self, session: dict[str, Any], active: list[str],
                                preflight: Mapping[str, Any]) -> dict[str, Any]:
        v35 = self.v35
        sid = session["session_id"]
        primary = session.get("primary_task_id") or active[0]
        if primary not in active:
            primary = active[0]
            session["primary_task_id"] = primary
        estimated = preflight.get("estimated_cost")
        upper = float(session.get("max_credits") or 80.0)
        estimate_value = float(estimated) if v35._is_finite_number(estimated) else upper
        if estimate_value > upper + 1e-9:
            # 实际只读预检估算高于会话配置上界：保守用预检估算（预算检查/预留按较大值，防止少算）
            estimate_value = max(estimate_value, upper)
        with v35._BATCH_LOCK:
            view = v35._ledger_state_view(self.directory, self.state)
            if view.get("inconsistent"):
                return {"blocked": True, "reason": "budget_ledger_inconsistent",
                        "message": "预算账本/状态一致性校验失败：" + "；".join((view.get("issues") or [])[:6])}
            committed = float(view.get("committed") or 0.0)
            if self.budget_cap is not None and committed + estimate_value > float(self.budget_cap) + 1e-9:
                return {"blocked": True, "reason": "gpu_session_budget_exceeded",
                        "message": f"总预算上限 {self.budget_cap} 不足以覆盖已预留/已结算上界 {round(committed, 3)} + "
                                   f"本会话上界 {estimate_value}；拒绝启动云端会话。"}
            if any(view["unresolved_owners"].get(tid) for tid in active):
                return {"blocked": True, "reason": "unresolved_budget_attempt",
                        "message": "会话成员仍有未结算预留，请先完成对账。"}
            conflict = v35._paid_owner_conflict(self.state, self.plan, [self.payload_by_id[tid] for tid in active])
            if conflict:
                return {"blocked": True, "reason": conflict["reason"], "message": conflict["errors"][0]}
            attempt_id = f"attempt-{uuid.uuid4().hex[:16]}"
            try:
                v35._append_budget_event(self.directory, {
                    "event": "reserve", "batch_id": self.batch_id, "task_id": primary,
                    "attempt_id": attempt_id, "session_id": sid, "session_task_ids": list(active),
                    "amount": round(estimate_value, 3), "estimated_cost": estimated,
                    "max_credits_total": self.budget_cap, "unit": "credits_upper_bound",
                    "fingerprint": str(preflight.get("fingerprint") or "")[:16],
                    "request_count": int(session.get("request_count") or 0),
                })
            except Exception as exc:  # noqa: BLE001
                return {"blocked": True, "reason": "budget_ledger_write_failed",
                        "message": "预留预算账本落盘失败，拒绝启动云端会话：" + str(exc)[:200]}
            session["budget_attempt_id"] = attempt_id
            session["reserved_upper_bound"] = round(estimate_value, 3)
            session["estimated_cost_preflight"] = estimated
            session_attempt_rec = {
                "attempt_id": attempt_id, "reserved": round(estimate_value, 3),
                "estimated_cost": estimated, "dispatched": False,
                "outcome": "reserved_before_dispatch", "created_at": _now(),
                "task_id": primary, "session_id": sid, "task_ids": list(active),
            }
            task_attempts = self.state["tasks"][primary].setdefault("budget_attempts", [])
            task_attempts.append(dict(session_attempt_rec))
            self.state["sessions"].setdefault(sid, {})["budget_attempts"] = [dict(session_attempt_rec)]
            self.state["sessions"][sid]["budget_attempt_id"] = attempt_id
            self.state["sessions"][sid]["reserved_upper_bound"] = round(estimate_value, 3)
            self.v35._set_task(self.state, primary, budget_attempt_id=attempt_id,
                               credits_reserved_upper_bound=round(estimate_value, 3),
                               budget_outcome="reserved_before_dispatch",
                               confirm_receipt={
                                   "aup_authorized": bool((self.state.get("budget") or {}).get("aup_authorized")),
                                   "confirm_token_verified": True,
                                   "fingerprint": str(preflight.get("fingerprint") or "")[:16],
                                   "estimated_cost": estimated, "reserved_delta": round(estimate_value, 3),
                                   "budget_before": round(committed, 3),
                                   "budget_after": round(committed + estimate_value, 3),
                                   "mode": preflight.get("mode"), "mock": bool(preflight.get("mock")),
                                   "session_id": sid, "shared_session": bool(session.get("shared_session")),
                                   "preflight_warnings": list(preflight.get("warnings") or []),
                               })
            for tid in active:
                if tid != primary:
                    self.v35._set_task(self.state, tid, session_budget_attempt_id=attempt_id,
                                       session_credits_reserved_upper_bound=round(estimate_value, 3))
            v35._apply_ledger_to_state(self.directory, self.state)
            _mirror_session(self.state, session)
            try:
                v35._save_state(self.directory, self.state)
            except Exception as exc:  # noqa: BLE001
                return {"blocked": True, "reason": "budget_state_persist_failed",
                        "message": "预留状态持久化失败，未派发即阻止执行：" + str(exc)[:200],
                        "attempt_id": attempt_id}
            _log_event(session, "session_budget_reserved", attempt_id=attempt_id,
                       reserved=round(estimate_value, 3), estimated_cost=estimated)
        return {"attempt_id": attempt_id, "reserved": round(estimate_value, 3)}

    def _settle_session_budget(self, session: dict[str, Any], attempt_id: str,
                               outcome: Mapping[str, Any]) -> None:
        v35 = self.v35
        if not attempt_id:
            return
        settled_actual = outcome.get("settled_actual")
        primary = session.get("primary_task_id") or ""
        sid = session["session_id"]
        if v35._is_finite_number(settled_actual):
            try:
                v35._append_budget_event(self.directory, {
                    "event": "settled", "batch_id": self.batch_id, "task_id": primary,
                    "attempt_id": attempt_id, "session_id": sid,
                    "actual": round(float(settled_actual), 6),
                    "evidence": "explicit_settlement_evidence",
                })
                session["budget_outcome"] = "settled"
                self._mark_budget_attempt(attempt_id, "settled",
                                          settled_actual=round(float(settled_actual), 6))
                _log_event(session, "session_budget_settled", attempt_id=attempt_id,
                           actual=round(float(settled_actual), 6))
            except Exception as exc:  # noqa: BLE001
                session["budget_outcome"] = "unresolved_settlement_log_failed"
                self._mark_budget_attempt(attempt_id, "unresolved_settlement_log_failed",
                                          pending_settlement_actual=round(float(settled_actual), 6),
                                          note="已取得结算证据但账本落盘失败；预留保持不释放。")
                _log_event(session, "session_budget_settlement_log_failed", error=str(exc)[:200])
            return
        reason = str(outcome.get("unresolved_reason") or "completed_without_settlement_evidence")
        try:
            v35._append_budget_event(self.directory, {
                "event": "unresolved", "batch_id": self.batch_id, "task_id": primary,
                "attempt_id": attempt_id, "session_id": sid, "reason": reason,
            })
            session["budget_outcome"] = "unresolved_unsettled"
            self._mark_budget_attempt(attempt_id, "unresolved_unsettled",
                                      note="会话进程已完成但无明确结算证据；预留上界保持不释放，不当作已结算。")
            _log_event(session, "session_budget_unresolved", attempt_id=attempt_id, reason=reason)
        except Exception as exc:  # noqa: BLE001
            session["budget_outcome"] = "unresolved_unsettled"
            self._mark_budget_attempt(attempt_id, "unresolved_unsettled",
                                      note="未结算证据/审计事件落盘失败；预留保持不释放。")
            _log_event(session, "session_budget_unresolved_log_failed", error=str(exc)[:200])
        with v35._BATCH_LOCK:
            view = v35._ledger_state_view(self.directory, self.state)
            if view.get("inconsistent"):
                session["budget_ledger_inconsistent"] = True
                session["budget_outcome"] = "unresolved_ledger_inconsistent"
                self._mark_budget_attempt(attempt_id, "unresolved_ledger_inconsistent")

    # ---- 云端执行（一次 GPU 启动/一次模型加载/顺序多条请求） ---------------
    def _run_cloud_session(self, session: dict[str, Any], active: list[str],
                           prepared: Mapping[str, Mapping[str, Any]],
                           session_settings: dict[str, Any], platform_job_id: str, dispatch: Any) -> dict[str, Any]:
        v35 = self.v35
        gs = self.gs
        sid = session["session_id"]
        sdir = _session_dir(self.directory, sid)
        session_dir_aup = sdir / "aup"
        session_dir_aup.mkdir(parents=True, exist_ok=True)
        requests_planned = [r for r in (session.get("requests") or []) if r.get("task_id") in active]
        request_objs = []
        for r in requests_planned:
            prompt_file = sdir / str(r.get("prompt_path") or "")
            prompt_text = _read_text_exact(prompt_file) if prompt_file.is_file() else ""
            if not prompt_text or hashlib.sha256(prompt_text.encode("utf-8")).hexdigest() != str(r.get("prompt_sha256") or ""):
                session["status"] = "failed"
                session["status_reason"] = "session_prompt_missing_or_hash_mismatch"
                self._block_members(session, active, reason="session_prompt_missing_or_hash_mismatch",
                                    error=f"会话请求提示词文件缺失或哈希不一致：{r.get('request_uid')}",
                                    status="failed")
                return {"ok_to_distribute": False, "cancelled": False, "not_started": True,
                        "block_reason": "session_prompt_missing_or_hash_mismatch"}
            request_objs.append(self.ModelRequest(
                request_id=str(r["request_uid"]), prompt=prompt_text,
                max_tokens=int(r["max_new_tokens"]), temperature=float(r.get("temperature") or 0.0),
                metadata={"phase": "generation", "request_label": str(r["request_uid"]),
                          "target": str(r.get("target_file") or ""),
                          "targets": [str(r.get("target_file") or "")],
                          "batch_mode": "independent", "request_index": r.get("request_index"),
                          "allowed_output_path": str(r.get("allowed_output_path") or ""),
                          "prompt_sha256": str(r.get("prompt_sha256") or ""),
                          "task_id": r.get("task_id"), "repeat_index": r.get("repeat_index"),
                          "gpu_session_id": sid, "request_uid": str(r["request_uid"]),
                          "request_sha256": str(r.get("request_sha256") or "")}))
        # 进度回调：把真实 worker 事件写入会话状态（前端显示真实阶段/第 N/M 条）
        def _on_event(event: Mapping[str, Any] | None) -> None:
            self._record_progress_event(session, event)

        backend_holder: dict[str, Any] = {}

        def _make_backend():
            base_cls = self.aup.AupRunBackend

            class _SessionAupBackend(base_cls):  # noqa: WPS431
                def _on_progress(self, event):  # noqa: D401
                    super()._on_progress(event)
                    _on_event(event)

            backend = _SessionAupBackend(
                session_settings, platform_job_id=platform_job_id,
                log=lambda msg: self._session_log(session, str(msg)),
                set_stage=lambda stage: self._session_stage_from_text(session, str(stage)))
            backend_holder["backend"] = backend
            return backend

        backend = _make_backend()
        dispatch.bind(backend)

        def _cancel_check() -> bool:
            if v35._BATCH_STOP.get(self.batch_id) or self.state.get("stop_requested"):
                return True
            return any(getattr(self.member_tokens.get(t), "is_cancelled", lambda: False)() for t in active)

        results: list[Any] = []
        call_error: str = ""
        try:
            results = dispatch.generate_batch(
                request_objs, cancel_check=_cancel_check,
                context={"output_dir": str(session_dir_aup), "batch_mode": "independent",
                         "targets": [str(r.get("target_file") or "") for r in requests_planned]})
        except Exception as exc:  # noqa: BLE001
            call_error = f"{type(exc).__name__}: {exc}"
            if not dispatch.dispatched:
                dispatch.finish_local(platform_job_id)
                return {"ok_to_distribute": False, "not_started": True, "cancelled": _cancel_check(),
                        "block_reason": ("context_capacity_exceeded" if isinstance(exc, self.aup.AupContextCapacityError)
                                         else "gpu_launch_guard_blocked" if isinstance(exc, self.aup.AupLaunchGuardBlocked)
                                         else "local_validation_failed"),
                        "call_error": v35._safe_text(call_error, 400)}
            self._session_log(session, "AUP 会话调用异常：" + call_error[:400])
        if not dispatch.dispatched:
            return {"ok_to_distribute": False, "not_started": True, "block_reason": "empty_session_requests"}
        summary = backend.last_summary if isinstance(backend.last_summary, Mapping) and backend.last_summary \
            else (v35._read_json(session_dir_aup / "aup_execution.json") or {})
        if not isinstance(summary, Mapping):
            summary = {}
        # 云端请求文件核对（发送给云端的 requests.jsonl 必须与会话计划 prompt/哈希完全一致）
        requests_verify = self._verify_cloud_requests(session, requests_planned, platform_job_id)
        if not requests_verify.get("ok"):
            self._session_log(session, "云端 requests.jsonl 核对失败：" + "；".join(requests_verify.get("issues") or [])[:400])
            session["result_integrity"] = {"cloud_requests_verified": False,
                                           "issues": list(requests_verify.get("issues") or [])[:20]}
        # 结果映射（request_uid 精确匹配；缺失/重复/未知/错配显式记录）
        mapping = gs.map_session_results(requests_planned, results)
        answers_dir = sdir / "answers"
        answers_dir.mkdir(parents=True, exist_ok=True)
        from utt.storage import atomic_write_text
        for r in requests_planned:
            uid = str(r["request_uid"])
            item = mapping["matched"].get(uid)
            r["aup_job_id"] = str(summary.get("aup_job_id") or platform_job_id)
            if uid in mapping.get("rejected", {}):
                detail = mapping["rejected"][uid]
                r.update({"status": "error", "ok": False, "error_kind": "result_mapping_conflict",
                          "error_message": f"结果归属/哈希不一致，拒绝应用：{detail.get('reason')}"})
                continue
            if uid in set(mapping.get("duplicates") or []):
                r.update({"status": "error", "ok": False, "error_kind": "duplicate_result",
                          "error_message": "批处理结果中同一请求 ID 出现重复记录，未采用任何一条。"})
                continue
            if item is None:
                r.update({"status": "error", "ok": False, "error_kind": "result_missing",
                          "error_message": "AUP 会话未返回该请求的结果（可能失败、超时或达到截止时间）。"})
                continue
            extra = dict(getattr(item, "extra", None) or {})
            usage = dict(getattr(item, "usage", None) or {})
            text = str(getattr(item, "text", "") or "")
            if getattr(item, "ok", False):
                raw_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                raw_rel = f"answers/{uid}.txt"
                try:
                    atomic_write_text(answers_dir / f"{uid}.txt", text)
                except Exception as exc:  # noqa: BLE001
                    r.update({"status": "error", "ok": False, "error_kind": "answer_persist_failed",
                              "error_message": f"原始回答落盘失败：{exc}"})
                    continue
                r.update({
                    "status": "ok", "ok": True, "error_kind": "", "error_message": "",
                    "raw_reply_path": raw_rel, "raw_reply_sha256": raw_sha,
                    "output_sha256": raw_sha,
                    "input_tokens": usage.get("prompt_tokens"),
                    "output_tokens": usage.get("completion_tokens"),
                    "seconds": usage.get("seconds"),
                    "tokens_per_second": usage.get("tokens_per_second"),
                    "finish": extra.get("finish_reason"),
                    "truncated": bool(extra.get("truncated", False)),
                    "reused": bool(extra.get("reused", False)),
                    "usage": usage,
                    "saved_at": _now(),
                })
            else:
                r.update({
                    "status": "error", "ok": False,
                    "error_kind": str(getattr(item, "error_kind", "") or "aup_error"),
                    "error_message": str(getattr(item, "error_message", "") or "")[:500],
                    "raw_reply_path": "", "raw_reply_sha256": "", "output_sha256": "",
                    "reused": bool(extra.get("reused", False)),
                    "saved_at": _now(),
                })
        integrity = {
            "cloud_requests_verified": bool(requests_verify.get("ok")),
            "cloud_requests_issues": list(requests_verify.get("issues") or [])[:20],
            "planned_count": len(requests_planned),
            "matched_count": len(mapping["matched"]),
            "ok_count": sum(1 for r in requests_planned if r.get("status") == "ok"),
            "error_count": sum(1 for r in requests_planned if r.get("status") != "ok"),
            "missing": list(mapping.get("missing") or []),
            "duplicates": list(mapping.get("duplicates") or []),
            "unknown": list(mapping.get("unknown") or []),
            "mismatch": list(mapping.get("mismatch") or []),
            "complete": bool(requests_verify.get("ok") and mapping.get("complete")
                             and len(mapping["matched"]) == len(requests_planned)),
        }
        session["result_integrity"] = integrity
        session["aup_job_id"] = str(summary.get("aup_job_id") or backend.aup_job_id or "")
        # 解析费用/关机/尝试统计（真实 launch_ledger v1）
        parsed_credits = self.credit_ledger.parse_aup_credit_ledger(dict(summary) if summary else None)
        shutdown = dict(summary.get("shutdown") or {}) if isinstance(summary.get("shutdown"), Mapping) else {}
        attention = summary.get("attention") if isinstance(summary.get("attention"), Mapping) else {}
        needs_attention = bool(summary.get("needs_attention") or attention.get("required")
                               or shutdown.get("attention_required"))
        # 取消状态
        requested_cancel = self._cancelled(active, {t: self.member_tokens.get(t) for t in active})
        state_str = str(summary.get("state") or "")
        cancelled = bool(requested_cancel or state_str == "CANCELLED"
                         or any(getattr(self.member_tokens.get(t), "is_cancelled", lambda: False)() for t in active))
        # 模型加载次数（真实 worker 事件优先；否则从 attempts/状态保守推断）
        try:
            load_events = sum(1 for e in (backend.events or []) if isinstance(e, Mapping)
                              and e.get("event") == "model_loaded")
        except Exception:  # noqa: BLE001
            load_events = 0
        model_load_count = load_events
        if model_load_count == 0:
            attempts = summary.get("attempts") if isinstance(summary.get("attempts"), list) else []
            load_error = any(isinstance(e, Mapping) and e.get("event") in {"model_load_error", "model_integrity_error"}
                             for e in (backend.events or []))
            if attempts and not load_error and state_str in {"COMPLETED", "PARTIAL", "COMPLETED_WITH_ERRORS"}:
                # mock/简化环境可能未发 worker 事件；attempt 有推理结果即视为已加载 1 次
                if any((a.get("ok_count") or 0) > 0 or (a.get("request_count") or 0) > 0 for a in attempts if isinstance(a, Mapping)):
                    model_load_count = 1
        launch_count = int(parsed_credits.get("launch_count") or 0)
        session["launch_count"] = launch_count
        session["model_load_count"] = model_load_count
        session["aup_lifecycle"] = {
            "launch_count": launch_count, "model_load_count": model_load_count,
            "credits": {
                "settlement_status": parsed_credits.get("settlement_status"),
                "settled_actual": parsed_credits.get("settled_actual"),
                "unsettled_upper_bound": parsed_credits.get("unsettled_upper_bound"),
                "estimated_upper_bound": parsed_credits.get("estimated_upper_bound"),
                "committed_total": parsed_credits.get("committed_total"),
                "remaining_budget": parsed_credits.get("remaining_budget"),
                "max_credits": parsed_credits.get("max_credits"),
                "observed_debit_reference": parsed_credits.get("observed_debit_reference"),
                "launch_count": launch_count, "model_load_count": model_load_count,
                "launches": list(parsed_credits.get("launches") or []),
                "ledger_issues": list(parsed_credits.get("issues") or []),
                "ledger_warnings": list(parsed_credits.get("warnings") or []),
                "balance_difference_policy": parsed_credits.get("balance_difference_policy"),
            },
            "shutdown": {
                "stop_confirmed": bool(shutdown.get("stop_confirmed")),
                "stopped": shutdown.get("stopped"),
                "stop_alert": bool(shutdown.get("stop_alert")),
                "stop_attempts": shutdown.get("stop_attempts"),
                "attention_required": bool(shutdown.get("attention_required")),
                "confirmed_at": shutdown.get("confirmed_at"),
                "text": str(shutdown.get("text") or ""),
                "auto_shutdown": shutdown.get("auto_shutdown"),
                "auto_restart": shutdown.get("auto_restart"),
            },
            "summary": self._compact_summary_for_session(summary, requests_planned),
        }
        session["needs_attention"] = needs_attention
        if needs_attention:
            session["waiting_attention_reason"] = str(attention.get("message") or shutdown.get("text")
                                                       or "云端关机/收尾状态未确认")
        try:
            from . import gpu_launch_guard
            rec = gpu_launch_guard.record_launch_outcome(
                summary, scope="gpu_session", batch_id=self.batch_id, session_id=sid,
                task_id=str(session.get("primary_task_id") or ""),
                platform_job_id=str(platform_job_id or ""),
                aup_job_id=str(session.get("aup_job_id") or ""),
                reserved_upper_bound=float(session.get("reserved_upper_bound")
                                           or session.get("max_credits") or 0.0),
                fallback_needs_attention=bool(needs_attention),
                extra_detail={"attempt_id": session.get("budget_attempt_id"),
                              "request_count": len(requests_planned), "call_error": call_error[:300],
                              "needs_attention": needs_attention, "state": state_str})
            entry = rec.get("entry") or {}
            session["launch_safety"] = {
                "verdict": rec.get("verdict"),
                "blocked_recorded": bool(rec.get("recorded")),
                "guard_id": str(entry.get("guard_id") or ""),
                "message": str(entry.get("message") or ""),
            }
            if rec.get("recorded"):
                _log_event(session, "gpu_launch_guard_blocked_recorded", guard_id=str(entry.get("guard_id") or ""),
                           kind=str((rec.get("verdict") or {}).get("kind") or ""))
        except Exception as exc:  # noqa: BLE001
            gpu_launch_guard.latch_failure(scope="gpu_session", batch_id=self.batch_id,
                                           session_id=sid, platform_job_id=platform_job_id)
            session["needs_attention"] = needs_attention = True
            session["launch_safety"] = {"verdict": {"safe": None, "kind": "guard_record_failed"},
                                        "blocked_recorded": False, "error": str(exc)[:200]}
            self._session_log(session, "GPU 启动安全守卫记录失败：" + str(exc)[:200])
        _set_stage(session, "saving_results")
        if not requests_verify.get("ok"):
            session["status"] = "failed"
            session["status_reason"] = "cloud_request_verification_failed"
            session["finished_at"] = _now()
            self._block_members(
                session, active, reason="cloud_request_verification_failed",
                error="发往云端的请求文件与会话计划不一致（prompt/哈希/请求数）；拒绝应用任何回答："
                      + "；".join((requests_verify.get("issues") or [])[:6]),
                status="failed")
            _log_event(session, "session_cloud_request_verification_failed",
                       issues=list(requests_verify.get("issues") or [])[:10])
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
            return {"ok_to_distribute": False, "cancelled": False, "needs_attention": needs_attention,
                    "call_error": call_error,
                    "unresolved_reason": ("shutdown_or_job_attention_required" if needs_attention
                                          else "completed_without_settlement_evidence")}
        # 保存回答检查点（answers_saved）：进程在此后崩溃可恢复分发且不重新启动 GPU
        session["status"] = "answers_saved"
        _set_stage(session, "returning_results")
        session["answers_saved_at"] = _now()
        _log_event(session, "session_answers_saved", ok_count=integrity["ok_count"],
                   error_count=integrity["error_count"], complete=integrity["complete"],
                   aup_state=state_str, launch_count=launch_count, model_load_count=model_load_count,
                   stop_confirmed=bool(shutdown.get("stop_confirmed")))
        _save_session(self.directory, session)
        _mirror_session(self.state, session)
        self._save_state_locked()

        settled_actual = None
        if parsed_credits.get("settlement_status") == "settled" and parsed_credits.get("settled_actual") is not None \
                and state_str != "CANCELLED" and str(summary.get("mode") or "") != "mock":
            settled_actual = float(parsed_credits["settled_actual"])
        unresolved_reason = ("shutdown_or_job_attention_required" if needs_attention else
                             ("cancelled_after_dispatch" if cancelled else
                              "completed_without_settlement_evidence"))
        if call_error and not results:
            unresolved_reason = "exception_after_dispatch"
        return {
            "ok_to_distribute": bool(not cancelled and requests_verify.get("ok")),
            "cancelled": cancelled,
            "needs_attention": needs_attention,
            "state": state_str,
            "call_error": call_error,
            "settled_actual": settled_actual,
            "unresolved_reason": unresolved_reason,
            "summary": summary,
            "integrity": integrity,
        }

    def _verify_cloud_requests(self, session: dict[str, Any], requests_planned: list[dict[str, Any]],
                               platform_job_id: str) -> dict[str, Any]:
        v35 = self.v35
        gs = self.gs
        path = self.aup._runs_dir() / platform_job_id / "requests.jsonl"
        if not path.is_file():
            return {"ok": False, "issues": [f"cloud_requests_file_missing:{path.name}"],
                    "planned_count": len(requests_planned), "cloud_row_count": 0, "matched_count": 0}
        try:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "issues": [f"cloud_requests_file_unreadable:{exc}"],
                    "planned_count": len(requests_planned), "cloud_row_count": 0, "matched_count": 0}
        planned = [{"request_uid": r["request_uid"], "prompt_sha256": r.get("prompt_sha256"),
                    "request_sha256": r.get("request_sha256"),
                    "max_new_tokens": r.get("max_new_tokens")} for r in requests_planned]
        result = gs.verify_aup_requests_file(planned, rows)
        # 额外核对落盘请求文件与平台保存副本一致（会话记录留存）
        try:
            from utt.storage import atomic_write_bytes
            atomic_write_bytes(_session_dir(self.directory, session["session_id"]) / "aup" / "cloud_requests.jsonl",
                               path.read_bytes())
        except Exception:  # noqa: BLE001
            pass
        return result

    def _compact_summary_for_session(self, summary: Mapping[str, Any],
                                     requests_planned: list[dict[str, Any]]) -> dict[str, Any]:
        """保存精简但完整的 AUP 取证摘要（去除超大事件流以外保留关键生命周期证据）。"""
        keep_keys = ("provider", "mode", "platform_job_id", "aup_job_id", "ok", "state",
                     "cache_strategy", "batch_mode", "request_count", "accepted_request_count",
                     "failed_request_count", "partial_failure", "stats", "request_results",
                     "server", "shutdown", "attention", "needs_attention", "quota", "budget",
                     "launch_ledger", "rate_confirmation", "attempts", "created_at", "completed_at",
                     "task_elapsed_seconds", "environment", "error", "alerts", "reuse", "recovery",
                     "output_dir", "answers_path", "report_markdown_path", "note")
        out = {k: summary.get(k) for k in keep_keys if k in summary}
        # 仅保留本会话请求的 request_results（按 request_uid）
        uid_set = {str(r["request_uid"]) for r in requests_planned}
        rr = summary.get("request_results")
        if isinstance(rr, list):
            out["request_results"] = [item for item in rr
                                      if isinstance(item, Mapping) and str(item.get("id")) in uid_set]
        ev = summary.get("events")
        if isinstance(ev, list):
            out["events"] = ev[-60:]
        return out

    # ---- 进度事件 ----------------------------------------------------------
    def _session_stage_from_text(self, session: dict[str, Any], text: str) -> None:
        # AupRunBackend 的中文阶段文本仅更新显示用 stage_label（不覆盖机器 stage_code 语义）
        if text:
            session["stage_detail"] = str(text)[:120]

    def _record_progress_event(self, session: dict[str, Any], event: Mapping[str, Any] | None) -> None:
        if not isinstance(event, Mapping):
            return
        name = str(event.get("event") or "")
        etype = str(event.get("type") or "")
        detail = {}
        for k, v in event.items():
            if k in {"type", "event", "job_id"}:
                continue
            if isinstance(v, (str, int, float, bool)) or v is None:
                detail[k] = v
        _log_event(session, f"aup:{name or etype}", **detail)
        if name in {"server_start_requested", "server_ready", "server_started", "start_request_sending"}:
            _set_stage(session, "gpu_starting")
        elif name in {"filesystem_smoke_passed", "attempt_started", "kernel_started"}:
            _set_stage(session, "environment_preparing")
        elif name in {"model_load_start"}:
            session["model_load_started_count"] = int(session.get("model_load_started_count") or 0) + 1
            _set_stage(session, "model_loading")
        elif name == "model_loaded":
            _set_stage(session, "inferring")
        elif name == "request_start":
            rid = str(event.get("id") or "")
            session["progress"] = {"completed": int(session.get("progress", {}).get("completed") or 0),
                                   "total": int(event.get("total") or session.get("request_count") or 0),
                                   "current_request_uid": rid,
                                   "current_index": event.get("index")}
            _set_stage(session, "inferring")
            for r in session.get("requests") or []:
                if r.get("request_uid") == rid:
                    r["progress"] = "inferring"
        elif name == "request_done":
            rid = str(event.get("id") or "")
            completed = int(event.get("completed") or 0)
            total = int(event.get("total") or session.get("request_count") or 0)
            session["progress"] = {"completed": completed, "total": total, "current_request_uid": ""}
            for r in session.get("requests") or []:
                if r.get("request_uid") == rid:
                    r["progress"] = "generated"
                    r["finish"] = event.get("finish")
                    r["truncated"] = bool(event.get("truncated", False))
            _set_stage(session, "inferring")
        elif name in {"deadline_reached", "deadline_reached_before_load", "deadline_reached_after_integrity"}:
            session["deadline_reached"] = True
            _set_stage(session, "inferring", "达到安全截止时间，停止派发后续请求并准备保存/关机")
        elif name in {"cleanup_stop_start", "stop_attempt", "stop_request_sent"}:
            _set_stage(session, "auto_shutting_down")
        elif name in {"server_stopped_confirmed", "job_finalized"}:
            _set_stage(session, "auto_shutting_down")
        elif name in {"model_load_error", "model_integrity_error", "worker_error", "cancelled"}:
            session["aup_error_event"] = f"{name}:{detail.get('error') or detail.get('error_code') or ''}"[:300]
        try:
            _save_session(self.directory, session)
            with self.v35._BATCH_LOCK:
                _mirror_session(self.state, session)
                # 实时更新 state.json 供前端显示真实推理进度（非前端计时器伪造）
                self.state["active_session_id"] = session["session_id"]
                if name in {"model_load_start", "model_loaded", "request_start", "request_done",
                            "server_ready", "deadline_reached", "worker_error", "model_load_error"}:
                    # 同步主成员 active_task_id 便于 UI 显示活动
                    self.state["active_task_id"] = session.get("primary_task_id")
                    self.v35._save_state(self.directory, self.state)
        except Exception:  # noqa: BLE001
            pass

    # ---- 分发与完成 --------------------------------------------------------
    def _distribute_and_finalize(self, session: dict[str, Any], active: list[str],
                                 prepared: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        v35 = self.v35
        sid = session["session_id"]
        if prepared is None:
            # 恢复路径：从 session 记录恢复成员实验信息
            prepared = {}
            for tid in active:
                req = next((r for r in session.get("requests") or [] if r.get("task_id") == tid), {})
                if req.get("experiment_dir"):
                    payload = copy.deepcopy(dict((self.payload_by_id.get(tid) or {}).get("payload") or {}))
                    prepared[tid] = {"payload": payload, "experiment": req.get("experiment") or "",
                                     "experiment_dir": req.get("experiment_dir") or "",
                                     "runs_dir": str(payload.get("runs_dir") or "")}
        shared = bool(session.get("shared_session"))
        if not session.get("budget_outcome"):
            prim = str(session.get("primary_task_id") or "")
            session["budget_outcome"] = str(
                ((self.state.get("tasks") or {}).get(prim) or {}).get("budget_outcome") or "")
        summary = ((session.get("aup_lifecycle") or {}).get("summary") or {})
        if not summary:
            summary = v35._read_json(_session_dir(self.directory, sid) / "aup" / "aup_execution.json") or {}
        outcome_cancelled = bool(self._cancelled(active, {t: self.member_tokens.get(t) for t in active}))
        results_by_task: dict[str, dict[str, Any]] = {tid: {} for tid in active}
        task_uids: dict[str, list[str]] = {tid: [] for tid in active}
        for r in session.get("requests") or []:
            tid = str(r.get("task_id") or "")
            if tid not in results_by_task:
                continue
            task_uids[tid].append(str(r.get("request_uid") or ""))
            usage = dict(r.get("usage") or {})
            if r.get("status") == "ok":
                answers_file = _session_dir(self.directory, sid) / str(r.get("raw_reply_path") or "")
                try:
                    text = _read_text_exact(answers_file)
                except Exception:  # noqa: BLE001
                    text = ""
                results_by_task[tid][str(r["local_request_id"])] = {
                    "ok": True, "text": text, "error_kind": "", "error_message": "",
                    "usage": usage, "latency_seconds": r.get("seconds"),
                    "prompt_sha256": str(r.get("prompt_sha256") or ""),
                    "request_sha256": str(r.get("request_sha256") or ""),
                    "target": str(r.get("target_file") or ""),
                    "output_sha256": str(r.get("output_sha256") or ""),
                    "finish": r.get("finish"), "truncated": bool(r.get("truncated")),
                    "reused": bool(r.get("reused", False)),
                    "request_uid": str(r.get("request_uid") or ""),
                    "gpu_session_id": sid, "shared_session": shared,
                    "aup_job_id": str(session.get("aup_job_id") or ""),
                    "session_status": str(session.get("status") or ""),
                }
            else:
                results_by_task[tid][str(r["local_request_id"])] = {
                    "ok": False, "text": "", "error_kind": str(r.get("error_kind") or "aup_error"),
                    "error_message": str(r.get("error_message") or ""),
                    "usage": {}, "latency_seconds": None,
                    "prompt_sha256": str(r.get("prompt_sha256") or ""),
                    "request_sha256": str(r.get("request_sha256") or ""),
                    "target": str(r.get("target_file") or ""),
                    "output_sha256": "", "finish": None, "truncated": False, "reused": False,
                    "request_uid": str(r.get("request_uid") or ""),
                    "gpu_session_id": sid, "shared_session": shared,
                    "aup_job_id": str(session.get("aup_job_id") or ""),
                    "session_status": str(session.get("status") or ""),
                }
        # 写入每成员 aup_session.json / 成员作用域 aup_execution.json（费用/关机取证）
        for tid in active:
            info = prepared.get(tid) or {}
            exp_dir = Path(str(info.get("experiment_dir") or ""))
            if not str(exp_dir) or not exp_dir.is_dir():
                continue
            self._write_member_aup_docs(session, tid, exp_dir, results_by_task[tid], summary)
        if outcome_cancelled:
            # 会话被取消：不进行成员测试评价；已回答结果保存在会话记录中，成员标记 cancelled
            for tid in active:
                if (self.state.get("tasks") or {}).get(tid, {}).get("status") not in {"pending", "running"}:
                    continue
                self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                       "reason": "session_cancelled",
                                       "error": "共享 GPU 会话被取消；会话保存的已回答结果未进入本地测试评价。",
                                       "budget_outcome": session.get("budget_outcome") or ""}})
                session["task_summaries"][tid] = {"status": "cancelled"}
            session["status"] = "cancelled"
            session["status_reason"] = session.get("status_reason") or "session_cancelled"
            session["finished_at"] = _now()
            _set_stage(session, "cancelled")
            _log_event(session, "session_cancelled", members=list(active))
            _save_session(self.directory, session)
            _mirror_session(self.state, session)
            self._save_state_locked()
            return
        # 逐成员本地评价（相互隔离：各自实验目录/快照/测试文件互不混入）
        for tid in active:
            cur_status = str((self.state.get("tasks") or {}).get(tid, {}).get("status") or "")
            if cur_status in {"succeeded", "failed", "cancelled", "blocked"}:
                continue
            info = prepared.get(tid) or {}
            payload = dict(info.get("payload") or {})
            token = self.member_tokens.get(tid) or self.cancel_mod.CancelToken()
            if token.is_cancelled():
                self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                       "reason": "task_cancelled",
                                       "error": "任务在本地评价前被取消。",
                                       "budget_outcome": session.get("budget_outcome") or ""}})
                session["task_summaries"][tid] = {"status": "cancelled"}
                continue
            _set_stage(session, "local_testing")
            _log_event(session, "member_evaluation_started", task_id=tid)
            self._persist_session(session)

            def _log(msg: str, _tid: str = tid) -> None:
                self._task_log(_tid, msg)

            def _stage(stage: str, _tid: str = tid) -> None:
                self._task_log(_tid, f"[stage] {stage}")
                try:
                    if "覆盖率" in str(stage):
                        _set_stage(session, "coverage_analysis")
                        self._persist_session(session)
                    self.v35._set_task(self.state, _tid, current_stage=str(stage)[:80])
                    self.v35._save_state(self.directory, self.state)
                except Exception:  # noqa: BLE001
                    pass

            started_mono = __import__("time").monotonic()
            try:
                with self.cancel_mod.bind(token):
                    result = self.bridge.execute_practice_1_or_3(
                        payload, _log, _stage,
                        pinned_output=str(info.get("experiment_dir") or ""),
                        prefetched_results=results_by_task.get(tid) or {})
                wall = round(__import__("time").monotonic() - started_mono, 3)
                exp_dir = Path(str(info.get("experiment_dir") or ""))
                metrics = v35.collect_experiment_v35_metrics(
                    exp_dir, focus_files=payload.get("focus_files"),
                    project_dir=payload.get("project_dir"), task_wall_seconds=wall,
                    batch_max_credits_total=self.budget_cap)
                self._set_tasks({tid: {
                    "status": "succeeded", "finished_at": _now(), "wall_seconds": wall,
                    "experiment": str(result.get("experiment") or exp_dir.name),
                    "experiment_dir": str(exp_dir),
                    "result": {k: v for k, v in (result or {}).items()
                               if k in {"experiment", "attempt", "runs_dir", "model_mode"}},
                    "metrics": metrics,
                    "gpu_session_id": sid, "session_shared": shared,
                    "session_request_uids": task_uids.get(tid) or [],
                    "budget_outcome": session.get("budget_outcome") or "",
                    "budget_attempt_id": session.get("budget_attempt_id") or "",
                    "session_budget_attempt_id": session.get("budget_attempt_id") or "",
                    "aup_status_summary": (result or {}).get("aup_status_summary"),
                    "error": "", "reason": "",
                }})
                session["task_summaries"][tid] = {
                    "status": "succeeded", "experiment": str(result.get("experiment") or exp_dir.name),
                    "experiment_dir": str(exp_dir), "wall_seconds": wall}
                _log_event(session, "member_evaluation_succeeded", task_id=tid)
            except self.cancel_mod.CancelledError as exc:
                self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                       "reason": "task_cancelled", "error": f"已取消：{exc}",
                                       "gpu_session_id": sid, "session_shared": shared,
                                       "session_request_uids": task_uids.get(tid) or [],
                                       "budget_outcome": session.get("budget_outcome") or ""}})
                session["task_summaries"][tid] = {"status": "cancelled"}
                _log_event(session, "member_evaluation_cancelled", task_id=tid)
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                exp_dir_fail = str(info.get("experiment_dir") or "")
                failure_metrics = v35.rejected_request_metrics(exp_dir_fail)
                if failure_metrics:
                    err = failure_metrics["diagnostic"] + " " + err
                self._set_tasks({tid: {"status": "failed", "finished_at": _now(),
                                       "reason": "session_member_evaluation_failed",
                                       "error": "共享会话成员本地评价失败：" + err[:400],
                                       "experiment": str(info.get("experiment") or ""),
                                       "experiment_dir": exp_dir_fail,
                                       "metrics": failure_metrics,
                                       "gpu_session_id": sid, "session_shared": shared,
                                       "session_request_uids": task_uids.get(tid) or [],
                                       "budget_outcome": session.get("budget_outcome") or "",
                                       "budget_attempt_id": session.get("budget_attempt_id") or "",
                                       "session_budget_attempt_id": session.get("budget_attempt_id") or ""}})
                session["task_summaries"][tid] = {"status": "failed", "reason": "session_member_evaluation_failed",
                                                  "error": err[:300]}
                self._task_log(tid, "共享会话成员本地评价失败：" + err[:400])
                _log_event(session, "member_evaluation_failed", task_id=tid, error=err[:300])
                    # 单成员失败不污染其他成员结果
        self._finalize_session_after_distribution(session)

    def _write_member_aup_docs(self, session: dict[str, Any], tid: str, exp_dir: Path,
                               member_results: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        v35 = self.v35
        sid = session["session_id"]
        shared = bool(session.get("shared_session"))
        uids = {str(r.get("request_uid")) for r in session.get("requests") or [] if r.get("task_id") == tid}
        member_exec = dict(summary) if isinstance(summary, Mapping) else {}
        member_exec = copy.deepcopy(member_exec)
        rr = member_exec.get("request_results")
        if isinstance(rr, list):
            member_exec["request_results"] = [x for x in rr if isinstance(x, Mapping) and str(x.get("id")) in uids]
        member_exec.update({
            "gpu_session_id": sid,
            "shared_session": shared,
            "session_request_count": session.get("request_count"),
            "session_task_count": len(session.get("task_ids") or []),
            "session_request_uids": sorted(uids),
            "session_task_id": tid,
            "session_status": session.get("status"),
            "session_shutdown": dict((session.get("aup_lifecycle") or {}).get("shutdown") or {}),
            "session_credits": dict((session.get("aup_lifecycle") or {}).get("credits") or {}),
            "member_request_results": [
                {"request_uid": r.get("request_uid"), "local_request_id": r.get("local_request_id"),
                 "target": r.get("target_file"), "status": r.get("status"),
                 "input_tokens": r.get("input_tokens"), "output_tokens": r.get("output_tokens"),
                 "seconds": r.get("seconds"), "tokens_per_second": r.get("tokens_per_second"),
                 "raw_reply_sha256": r.get("raw_reply_sha256"), "error_kind": r.get("error_kind")}
                for r in session.get("requests") or [] if r.get("task_id") == tid
            ],
        })
        v35._write_json(exp_dir / "aup_execution.json", member_exec)
        v35._write_json(exp_dir / "aup_session.json", {
            "schema": "utt-gpu-session-member/1", "session_id": sid, "batch_id": self.batch_id,
            "task_id": tid, "shared_session": shared,
            "task_ids": list(session.get("task_ids") or []),
            "request_count": session.get("request_count"),
            "session_request_uids": sorted(uids),
            "batch_max_credits_total": self.budget_cap,
            "aup_job_id": session.get("aup_job_id") or "",
            "platform_job_id": session.get("platform_job_id") or "",
            "shutdown": dict((session.get("aup_lifecycle") or {}).get("shutdown") or {}),
            "credits": dict((session.get("aup_lifecycle") or {}).get("credits") or {}),
        })

    def _finalize_session_after_distribution(self, session: dict[str, Any]) -> None:
        statuses = {}
        for tid in session.get("task_ids") or []:
            task = (self.state.get("tasks") or {}).get(tid) or {}
            statuses[tid] = str(task.get("status") or "pending")
            session.setdefault("task_summaries", {})[tid] = {
                **dict(session["task_summaries"].get(tid) or {}), "status": statuses[tid]}
        ok = sum(1 for s in statuses.values() if s == "succeeded")
        failed = sum(1 for s in statuses.values() if s in {"failed", "blocked", "interrupted"})
        cancelled = sum(1 for s in statuses.values() if s == "cancelled")
        pending = sum(1 for s in statuses.values() if s not in {"succeeded", "failed", "blocked", "interrupted", "cancelled"})
        if pending:
            status = "partial" if ok else "failed"
        elif ok == len(statuses) and ok > 0:
            status = "completed"
        elif ok > 0:
            status = "partial"
        elif cancelled and not failed:
            status = "cancelled"
        else:
            status = "failed"
        session["status"] = status
        if status == "completed":
            session["status_reason"] = session.get("status_reason") or "all_members_succeeded"
        elif status == "partial":
            session["status_reason"] = f"partial_success: succeeded={ok}, failed/blocked={failed}, cancelled={cancelled}, pending={pending}"
        elif status == "cancelled":
            session["status_reason"] = session.get("status_reason") or "cancelled"
        else:
            session["status_reason"] = session.get("status_reason") or f"failed: succeeded={ok}, failed/blocked={failed}, cancelled={cancelled}"
        if session.get("needs_attention"):
            session["status_reason"] = (session.get("status_reason") or "") + "；云端关机/收尾状态未确认（需人工核对）"
        session["finished_at"] = _now()
        _set_stage(session, status if status in STAGE_LABELS else "failed")
        _log_event(session, f"session_{status}", statuses=statuses)
        _save_session(self.directory, session)
        _mirror_session(self.state, session)
        self._save_state_locked()

    def _finalize_without_distribution(self, session: dict[str, Any], active: list[str],
                                       outcome: Mapping[str, Any]) -> None:
        """未分发（取消/云端请求核对失败/异常/启动前拒绝）时的终态与任务状态。"""
        cancelled = bool(outcome.get("cancelled"))
        not_started = bool(outcome.get("not_started"))
        block_reason = str(outcome.get("block_reason") or "pre_launch_blocked")
        for tid in active:
            cur = (self.state.get("tasks") or {}).get(tid) or {}
            if cur.get("status") not in {"pending", "running"}:
                continue
            if cancelled:
                self._set_tasks({tid: {"status": "cancelled", "finished_at": _now(),
                                       "reason": "session_cancelled",
                                       "error": "共享 GPU 会话已取消；未完成本地测试评价。",
                                       "budget_outcome": session.get("budget_outcome") or "",
                                       "gpu_session_id": session["session_id"]}})
                session["task_summaries"][tid] = {"status": "cancelled"}
            elif not_started:
                err = str(outcome.get("call_error") or "云端调用入口在启动前拒绝")
                self._set_tasks({tid: {"status": "blocked", "finished_at": _now(),
                                       "reason": block_reason,
                                       "error": "共享 GPU 会话在启动云端前被拒绝（未启动云端 GPU，未产生费用）：" + err[:400],
                                       "budget_outcome": session.get("budget_outcome") or "",
                                       "gpu_session_id": session["session_id"]}})
                session["task_summaries"][tid] = {"status": "blocked", "reason": block_reason, "error": err[:300]}
            else:
                err = str(outcome.get("call_error") or session.get("status_reason") or "会话未产生可分发结果")
                self._set_tasks({tid: {"status": "failed", "finished_at": _now(),
                                       "reason": "session_inference_failed",
                                       "error": "共享 GPU 会话推理失败/未返回可核对结果：" + err[:400],
                                       "budget_outcome": session.get("budget_outcome") or "",
                                       "gpu_session_id": session["session_id"]}})
                session["task_summaries"][tid] = {"status": "failed", "reason": "session_inference_failed",
                                                  "error": err[:300]}
        if session.get("status") == "answers_saved":
            # 由 _finalize_session_after_distribution 计算
            self._finalize_session_after_distribution(session)
            return
        session["status"] = ("blocked" if not_started else
                             ("cancelled" if cancelled else
                              ("failed" if session.get("status") != "failed" else "failed")))
        session["finished_at"] = session.get("finished_at") or _now()
        if not session.get("status_reason") or session["status"] == "blocked":
            session["status_reason"] = block_reason if not_started else ("cancelled" if cancelled else "session_inference_failed")
        _set_stage(session, session["status"])
        _log_event(session, f"session_{session['status']}", reason=session.get("status_reason"))
        _save_session(self.directory, session)
        _mirror_session(self.state, session)
        self._save_state_locked()
