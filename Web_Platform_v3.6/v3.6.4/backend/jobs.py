"""后台任务管理（v3.2）：排队并发、可取消（取消信号传入模型/测试/变异/缺陷循环）、
日志脱敏与持久化、防重复提交、重启后状态恢复。

状态：queued → running → succeeded / failed / cancelled；收到取消且正在收尾时为 cancelling；
服务重启导致运行中的任务变为 interrupted（可恢复）。
"""
from __future__ import annotations

from . import cloud_accounts
import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import (DATA_DIR, JOB_MAX_WORKERS, JOB_TIMEOUT_SECONDS, JOBS_LOGS_DIR,
                     ensure_workspace_active, history_lock, recycle_workspace, set_workspace_archived)

from utt import cancel as utt_cancel  # noqa: E402
from utt import sanitize as utt_sanitize  # noqa: E402
from utt.storage import atomic_write_json  # noqa: E402

JOBS_FILE = DATA_DIR / "jobs.json"
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted", "timed_out", "needs_attention"}
ACTIVE = {"queued", "running", "cancelling"}


class JobCancelled(RuntimeError):
    """兼容旧调用方的取消异常。"""


def kill_process_tree(proc: subprocess.Popen) -> None:
    """终止子进程及其派生的整棵进程树（Windows taskkill /T，POSIX killpg）。"""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                proc.terminate()
            time.sleep(0.3)
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


class _ThreadLocalStdout(io.TextIOBase):
    """把 worker 线程里的 print() 路由到该任务日志（并统一脱敏）。"""

    def __init__(self, real_stream):
        self._real = real_stream
        self._local = threading.local()

    def set_sink(self, sink: Callable[[str], None] | None):
        self._local.sink = sink
        self._local.buf = ""

    def write(self, s: str) -> int:
        sink = getattr(self._local, "sink", None)
        if sink is not None:
            buf = getattr(self._local, "buf", "") + s
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                if line.rstrip("\r"):
                    sink(line.rstrip("\r"))
            self._local.buf = buf
        try:
            self._real.write(s)
            self._real.flush()
        except Exception:
            pass
        return len(s)

    def flush(self):
        sink = getattr(self._local, "sink", None)
        buf = getattr(self._local, "buf", "")
        if sink is not None and buf.rstrip("\r"):
            sink(buf.rstrip("\r"))
            self._local.buf = ""
        try:
            self._real.flush()
        except Exception:
            pass


_stdout_router = _ThreadLocalStdout(sys.stdout)
sys.stdout = _stdout_router  # type: ignore[assignment]


def _cloud_job(meta):
    if str(meta.get("aup_transport") or "") == "attended_session":
        return False
    return bool(meta.get("aup") or meta.get("model_mode") == "aup")


def _visible(job):
    return not _cloud_job(job.get("meta") or {}) or (
        cloud_accounts.verified() and job.get("cloud_scope") == cloud_accounts.scope())


def _protected(job):
    """A terminal worker can still require a shutdown or billing check."""
    if job.get("status") in ACTIVE | {"needs_attention"}:
        return True
    result = job.get("result")
    for record in (job, result, result.get("aup") if isinstance(result, dict) else None):
        if not isinstance(record, dict):
            continue
        attention = record.get("attention")
        if record.get("needs_attention") or (isinstance(attention, dict) and attention.get("required")):
            return True
    return False


def _recent_with_pending(items, limit):
    ordered = sorted(items, key=lambda j: j.get("created_at", ""), reverse=True)
    return [j for i, j in enumerate(ordered) if i < limit or _protected(j)]


class JobManager:
    def __init__(self, max_workers: int = JOB_MAX_WORKERS, *, jobs_file=None, logs_dir=None,
                 default_timeout_seconds: float | None = None):
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="utt-job")
        self._jobs: dict[str, dict[str, Any]] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._tokens: dict[str, utt_cancel.CancelToken] = {}
        self._active_procs: dict[str, list[Any]] = {}
        self._timeout_timers: dict[str, threading.Timer] = {}
        self._thread_local = threading.local()
        self.jobs_file = Path(jobs_file) if jobs_file is not None else JOBS_FILE
        self.logs_dir = Path(logs_dir) if logs_dir is not None else JOBS_LOGS_DIR
        self.default_timeout_seconds = (
            float(JOB_TIMEOUT_SECONDS) if default_timeout_seconds is None else float(default_timeout_seconds))
        try:
            self.jobs_file.parent.mkdir(parents=True, exist_ok=True)
            self.logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._load()

    def _load(self):
        if not self.jobs_file.is_file():
            return
        try:
            raw = json.loads(self.jobs_file.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else raw.get("jobs", [])
            # _persist already limits ordinary history. Keep older pending
            # records too, including those outside the latest 200 rows.
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                job_id = item["id"]
                if item.get("status") in ACTIVE:
                    prior_status = item.get("status")
                    item["status"] = "interrupted"
                    item["stage"] = "服务重启中断"
                    item["finished_at"] = datetime.now().isoformat(timespec="seconds")
                    item["error"] = "服务重启导致任务中断；实验目录中已保存的阶段产物仍可查看，可在实验详情中重试或离线恢复。"
                    item["recoverable"] = True
                    item["recovery_hint"] = "检查实验目录 run.json / model_reply.txt，使用“离线恢复”或重新提交。"
                    item["interrupted_from"] = prior_status
                    item.setdefault("stage_timings", [])
                logs_file = self.logs_dir / f"{job_id}.log"
                if not item.get("logs") and logs_file.is_file():
                    lines = logs_file.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
                    item["logs"] = [{"t": "", "msg": line} for line in lines]
                self._jobs[job_id] = item
        except Exception:
            pass

    def _persist(self):
        try:
            with self._lock:
                items = _recent_with_pending(self._jobs.values(), 200)
                payload = []
                for item in items:
                    copy = dict(item)
                    copy["logs"] = list(item.get("logs") or [])[-100:]
                    payload.append(copy)
            atomic_write_json(self.jobs_file, payload)
        except Exception:
            pass

    def _write_log_file(self, job_id: str, entry: dict[str, Any]):
        try:
            path = self.logs_dir / f"{job_id}.log"
            with open(path, "a", encoding="utf-8", newline="\n") as stream:
                stream.write(f"[{entry.get('t','')}] {entry.get('msg','')}\n")
        except OSError:
            pass

    def _notify(self, job_id: str, event: dict[str, Any]):
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except Exception:
                pass

    def append_log(self, job_id: str, message: str):
        ts = datetime.now().strftime("%H:%M:%S")
        entry = {"t": ts, "msg": utt_sanitize.redact_text(str(message))}
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.setdefault("logs", []).append(entry)
            if len(job["logs"]) > 5000:
                job["logs"] = job["logs"][-5000:]
        self._write_log_file(job_id, entry)
        self._notify(job_id, {"type": "log", "data": entry})

    def current_job_id(self) -> str | None:
        return getattr(self._thread_local, "job_id", None)

    def bind_created_experiment(self, output: Path) -> None:
        """Retain the child link even if generation fails before returning a result."""
        job_id = self.current_job_id()
        if not job_id:
            return
        output = Path(output)
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("kind") not in {"practice1", "practice2", "practice3"}:
                return
            if not job.get("runs_dir") or output.resolve().parent != Path(job["runs_dir"]).resolve():
                return
            if output.resolve().name != output.name or not (output / "run.json").is_file():
                return
            # Bind once in the creating worker. Never infer a name from the
            # latest timestamp, the parent reference, or an exception string.
            if not job["meta"].get("experiment"):
                job["meta"] = {**job["meta"], "experiment": output.name}
                self._persist()

    def current_token(self) -> utt_cancel.CancelToken | None:
        job_id = self.current_job_id()
        return self._tokens.get(job_id) if job_id else None

    def register_proc(self, proc: Any):
        job_id = self.current_job_id()
        if not job_id:
            return
        with self._lock:
            self._active_procs.setdefault(job_id, []).append(proc)

    def unregister_proc(self, proc: Any):
        job_id = self.current_job_id()
        if not job_id:
            return
        with self._lock:
            procs = self._active_procs.get(job_id, [])
            if proc in procs:
                procs.remove(proc)

    def check_cancelled(self):
        token = self.current_token()
        if token is not None and token.is_cancelled():
            raise utt_cancel.CancelledError(token.reason or "任务已被用户取消。")

    def _record_stage_transition(self, job: dict[str, Any], new_stage: str):
        """切换阶段并记录上一阶段耗时（秒），供任务详情展示。"""
        now = datetime.now()
        now_text = now.isoformat(timespec="seconds")
        previous = job.get("stage")
        started = job.get("stage_started_at")
        if previous and previous != new_stage and started:
            try:
                elapsed = round(max(0.0, (now - datetime.fromisoformat(started)).total_seconds()), 3)
                timings = job.setdefault("stage_timings", [])
                timings.append({"stage": previous, "duration_seconds": elapsed, "ended_at": now_text})
                if len(timings) > 100:
                    job["stage_timings"] = timings[-100:]
            except (TypeError, ValueError):
                pass
        job["stage"] = new_stage
        job["stage_started_at"] = now_text

    def cancel(self, job_id: str, reason: str = "任务已被用户取消。", *, timeout: bool = False) -> dict[str, Any] | None:
        notify_done = False
        error = reason
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not _visible(job):
                return None
            status = job.get("status")
            if status in TERMINAL:
                return dict(job)
            token = self._tokens.setdefault(job_id, utt_cancel.CancelToken())
            token.cancel(reason)
            procs = list(self._active_procs.get(job_id, []))
            if status == "queued":
                job["status"] = "timed_out" if timeout else "cancelled"
                self._record_stage_transition(job, "排队超时" if timeout else "已取消")
                job["error"] = utt_sanitize.redact_text(reason)
                job["cancel_requested_at"] = datetime.now().isoformat(timespec="seconds")
                job["finished_at"] = datetime.now().isoformat(timespec="seconds")
                if timeout:
                    job["error_kind"] = "timeout"
                self._persist()
                notify_done = True
            else:
                if timeout:
                    job["timeout_requested"] = True
                    job["error_kind"] = "timeout"
                    self._record_stage_transition(job, "执行超时，正在终止子进程…")
                else:
                    self._record_stage_transition(job, "取消请求中（等待模型/子进程停止）")
                job["status"] = "cancelling"
                job["cancel_requested_at"] = datetime.now().isoformat(timespec="seconds")
                self._persist()
        if not notify_done:
            for proc in procs:
                kill_process_tree(proc)
            if timeout:
                self.append_log(job_id, f"[WARN] {reason} 正在取消模型请求/终止子进程树…")
            else:
                self.append_log(job_id, "[WARN] 已收到取消请求，正在向模型请求/测试/覆盖率/变异/缺陷注入循环发送取消信号并终止子进程树…")
        else:
            self.append_log(job_id, "[TIMEOUT] 排队中的任务已超时中止。" if timeout else "[CANCELLED] 排队中的任务已取消。")
            self._notify(job_id, {"type": "done", "data": {
                "status": "timed_out" if timeout else "cancelled", "error": error}})
        return self.get_job(job_id)

    def set_stage(self, job_id: str, stage: str):
        token = self._tokens.get(job_id)
        if token is not None and token.is_cancelled():
            raise utt_cancel.CancelledError(token.reason or "任务已被用户取消。")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            self._record_stage_transition(job, stage)
            self._persist()
        self._notify(job_id, {"type": "stage", "data": {"stage": stage}})

    def find_active(self, dedupe_key: str) -> dict[str, Any] | None:
        if not dedupe_key:
            return None
        with self._lock:
            for job in self._jobs.values():
                if _visible(job) and job.get("dedupe_key") == dedupe_key and job.get("status") in ACTIVE:
                    return dict(job)
        return None

    def blocking_jobs(self):
        # Used only for local protection checks. Never send cross-account
        # job metadata to a browser.
        with self._lock:
            return [dict(job) for job in self._jobs.values() if _protected(job)]

    def _check_workspace_idle(self, directory):
        # Caller holds the submission lock. Check all jobs, not just the latest page.
        root = Path(directory)
        for job in self._jobs.values():
            if not _protected(job):
                continue
            path = job.get("runs_dir") or (job.get("meta") or {}).get("runs_dir")
            if path and Path(path).is_relative_to(root):
                raise ValueError("空间内仍有运行、排队或待处理的任务，请先处理任务。")

    def change_workspace(self, directory, title, archived):
        with history_lock(directory), self._lock:
            self._check_workspace_idle(directory)
            return set_workspace_archived(directory, title, archived)

    def recycle_workspace(self, directory, title, count, archive_version):
        with history_lock(directory), self._lock:
            self._check_workspace_idle(directory)
            return recycle_workspace(directory, title, count, archive_version)

    def submit(
        self,
        kind: str,
        title: str,
        runs_dir: str,
        fn: Callable[[Callable[[str], None], Callable[[str], None]], dict[str, Any] | None],
        meta: dict[str, Any] | None = None,
        dedupe_key: str = "",
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        with history_lock(runs_dir), self._lock:
            if runs_dir:
                ensure_workspace_active(runs_dir)
                # A validated source may have been deleted before queue admission.
                source_key = {"practice2": "parent", "practice3": "baseline_run", "sampling": "source",
                              "execute_draft": "experiment", "contribution": "experiment",
                              "resume_reply": "experiment"}.get(kind)
                source = (meta or {}).get(source_key) if source_key else None
                if source:
                    ref = Path(source).expanduser() if kind == "practice3" else Path(source)
                    if kind != "practice3" or not ref.is_dir():
                        ref = Path(runs_dir) / ref
                    if not ref.is_dir():
                        raise ValueError("源实验已移除，未提交任务。请刷新列表。")
            if dedupe_key:
                for existing in self._jobs.values():
                    if _visible(existing) and existing.get("dedupe_key") == dedupe_key and existing.get("status") in ACTIVE:
                        snapshot = dict(existing)
                        snapshot["deduplicated"] = True
                        return snapshot
            job_id = uuid.uuid4().hex[:10]
            now = datetime.now().isoformat(timespec="seconds")
            effective_timeout = None
            candidate_timeout = self.default_timeout_seconds if timeout_seconds is None else timeout_seconds
            try:
                if candidate_timeout is not None and float(candidate_timeout) > 0:
                    effective_timeout = float(candidate_timeout)
            except (TypeError, ValueError):
                effective_timeout = None
            job: dict[str, Any] = {
                "id": job_id,
                "kind": kind,
                "title": title,
                "runs_dir": runs_dir,
                "status": "queued",
                "stage": "排队中",
                "stage_started_at": now,
                "stage_timings": [],
                "timeout_seconds": effective_timeout,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "result": None,
                "error": "",
                "error_kind": "",
                "recovery_hint": "",
                "recoverable": False,
                "dedupe_key": dedupe_key,
                "cancel_requested_at": None,
                "cloud_scope": cloud_accounts.scope() if _cloud_job(meta or {}) else None,
                "meta": meta or {},
                "logs": [],
            }
            token = utt_cancel.CancelToken()
            self._jobs[job_id] = job
            self._tokens[job_id] = token
            self._persist()

        def worker():
            if token.is_cancelled():
                self._finish(job_id, "cancelled", error=token.reason or "任务已取消。", stage="已取消")
                return
            with self._lock:
                job["status"] = "running"
                job["started_at"] = datetime.now().isoformat(timespec="seconds")
                self._record_stage_transition(job, "初始化")
                self._persist()
            self._notify(job_id, {"type": "status", "data": {"status": "running", "stage": "初始化"}})
            timer = None
            if job.get("timeout_seconds"):
                limit = float(job["timeout_seconds"])

                def timeout_fire(limit=limit):
                    self.cancel(job_id, reason=f"任务执行超过 {limit:g} 秒上限，已自动中止。", timeout=True)

                timer = threading.Timer(limit, timeout_fire)
                timer.daemon = True
                with self._lock:
                    self._timeout_timers[job_id] = timer
                timer.start()

            log = lambda msg: self.append_log(job_id, msg)
            stage = lambda s: self.set_stage(job_id, s)
            self._thread_local.job_id = job_id
            _stdout_router.set_sink(log)
            try:
                with utt_cancel.bind(token):
                    res = fn(log, stage)
                    utt_cancel.check_cancelled()
                _stdout_router.flush()
                outcome = res.get("_job_outcome") if isinstance(res, dict) else None
                if isinstance(outcome, dict) and outcome.get("status") == "needs_attention":
                    clean_result = {k: v for k, v in res.items() if k != "_job_outcome"}
                    self.append_log(job_id, "[ATTENTION] " + str(outcome.get("error") or "任务需要人工处理。"))
                    self._finish(job_id, "needs_attention", result=clean_result,
                                 error=str(outcome.get("error") or ""),
                                 stage=str(outcome.get("stage") or "待人工处理"),
                                 error_kind=str(outcome.get("error_kind") or "needs_attention"),
                                 recovery_hint=str(outcome.get("recovery_hint") or ""))
                else:
                    self._finish(job_id, "succeeded", result=res)
            except (utt_cancel.CancelledError, JobCancelled) as exc:
                _stdout_router.flush()
                outcome = getattr(exc, "job_outcome", None)
                if isinstance(outcome, dict) and outcome.get("status") == "needs_attention":
                    self.append_log(job_id, "[ATTENTION] " + str(outcome.get("error") or "任务需要人工处理。"))
                    self._finish(job_id, "needs_attention", result=outcome.get("result"),
                                 error=str(outcome.get("error") or ""),
                                 stage=str(outcome.get("stage") or "待人工处理"),
                                 error_kind=str(outcome.get("error_kind") or "needs_attention"),
                                 recovery_hint=str(outcome.get("recovery_hint") or ""))
                else:
                    with self._lock:
                        timed_out = bool(job.get("timeout_requested")) or job.get("error_kind") == "timeout"
                    if timed_out:
                        self.append_log(job_id, f"[TIMEOUT] {exc}")
                        self._finish(job_id, "timed_out", error=str(exc), stage="执行超时", error_kind="timeout")
                    else:
                        self.append_log(job_id, f"[CANCELLED] {exc}")
                        self._finish(job_id, "cancelled", error=str(exc), stage="已取消")
            except BaseException as exc:  # noqa: BLE001
                _stdout_router.flush()
                outcome = getattr(exc, "job_outcome", None)
                if isinstance(outcome, dict) and outcome.get("status") == "needs_attention":
                    self.append_log(job_id, "[ATTENTION] " + str(outcome.get("error") or "任务需要人工处理。"))
                    tb = utt_sanitize.redact_text(traceback.format_exc())
                    for line in tb.splitlines()[-5:]:
                        self.append_log(job_id, line)
                    self._finish(job_id, "needs_attention", result=outcome.get("result"),
                                 error=str(outcome.get("error") or ""),
                                 stage=str(outcome.get("stage") or "待人工处理"),
                                 error_kind=str(outcome.get("error_kind") or "needs_attention"),
                                 recovery_hint=str(outcome.get("recovery_hint") or ""))
                else:
                    message = utt_sanitize.redact_text(str(exc))
                    err_kind = getattr(exc, "kind", "") or ""
                    hint = ""
                    try:
                        from utt.model_lab import recovery_hint
                        if err_kind:
                            hint = recovery_hint(err_kind)
                    except Exception:
                        pass
                    self.append_log(job_id, f"[ERROR] {message}")
                    tb = utt_sanitize.redact_text(traceback.format_exc())
                    for line in tb.splitlines()[-8:]:
                        self.append_log(job_id, line)
                    self._finish(job_id, "failed", error=message, stage="测试文件重名" if err_kind == "existing_file_conflict" else "执行失败",
                                 error_kind=err_kind, recovery_hint=hint)
            finally:
                if timer is not None:
                    timer.cancel()
                with self._lock:
                    self._timeout_timers.pop(job_id, None)
                _stdout_router.set_sink(None)
                self._thread_local.job_id = None
                with self._lock:
                    self._active_procs.pop(job_id, None)

        self._executor.submit(worker)
        return self.get_job(job_id) or job

    def _finish(self, job_id: str, status: str, *, result=None, error: str = "", stage: str = "",
                error_kind: str = "", recovery_hint: str = ""):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job["status"] = status
            final_stage = stage if stage else {
                "succeeded": "已完成", "cancelled": "已取消",
                "timed_out": "执行超时", "failed": "执行失败",
                "needs_attention": "待人工处理"}.get(status, status)
            self._record_stage_transition(job, final_stage)
            if result is not None:
                job["result"] = result
            if error:
                job["error"] = utt_sanitize.redact_text(error)
            if error_kind:
                job["error_kind"] = error_kind
            if recovery_hint:
                job["recovery_hint"] = recovery_hint
            if status == "timed_out":
                job["recoverable"] = True
                job["recovery_hint"] = job.get("recovery_hint") or "确认失败阶段后可缩短任务范围、调大超时上限或重新提交。"
            job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            self._persist()
            event = {"status": status, "error": job.get("error", "")}
            if result is not None:
                event["result"] = result
        if status == "succeeded":
            self.append_log(job_id, "[DONE] 任务完成。")
        self._notify(job_id, {"type": "done", "data": event})

    def has_active_cloud_job(self) -> bool:
        with self._lock:
            for job in self._jobs.values():
                meta = job.get("meta") or {}
                if job.get("status") in ACTIVE and _cloud_job(meta):
                    return True
            return False

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            items = _recent_with_pending((j for j in self._jobs.values() if _visible(j)), 100)
            return [
                {k: v for k, v in item.items() if k != "logs"} | {"log_count": len(item.get("logs", []))}
                for item in items
            ]

    def get_job(self, job_id: str, *, include_logs: bool = True) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not _visible(job):
                return None
            copy = dict(job)
            copy["logs"] = list(job.get("logs", [])) if include_logs else []
            return copy

    def clear_finished(self) -> int:
        with self._lock:
            removed = [jid for jid, job in self._jobs.items()
                       if _visible(job) and job.get("status") in TERMINAL and not _protected(job)]
            for jid in removed:
                self._jobs.pop(jid, None)
                self._tokens.pop(jid, None)
            self._persist()
        return len(removed)

    async def subscribe(self, job_id: str):
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not _visible(job):
                return
            snapshot_logs = list(job.get("logs", []))
            status = job.get("status")
            stage = job.get("stage")
            result = job.get("result")
            error = job.get("error")
            self._subscribers.setdefault(job_id, []).append((loop, q))
        try:
            yield f"data: {json.dumps({'type': 'init', 'data': {'status': status, 'stage': stage, 'logs': snapshot_logs, 'result': result, 'error': error}}, ensure_ascii=False)}\n\n"
            if status in TERMINAL:
                return
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev.get("type") == "done":
                        return
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(job_id, [])
                self._subscribers[job_id] = [(l, x) for l, x in subs if x is not q]


job_manager = JobManager(max_workers=JOB_MAX_WORKERS)
