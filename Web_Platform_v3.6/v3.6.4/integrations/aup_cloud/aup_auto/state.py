"""Local job state, atomic persistence and cross-process control locking."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .errors import JobNotFoundError, JobStateError, LockBusyError
from .launch_outcome import has_cancel_record, unresolved_submission

_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{5,63}$")

STATE_CREATED = "CREATED"
STATE_PRECHECKING = "PRECHECKING"
STATE_PRECHECKED = "PRECHECKED"
STATE_STARTING = "STARTING"
STATE_SERVER_READY = "SERVER_READY"
STATE_ENV_CHECKED = "ENV_CHECKED"
STATE_RUNNING = "RUNNING"
STATE_DOWNLOADING = "DOWNLOADING"
STATE_VERIFYING = "VERIFYING"
STATE_STOPPING = "STOPPING"
STATE_RECOVERING = "RECOVERING"
STATE_COMPLETED = "COMPLETED"
STATE_COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
STATE_PARTIAL = "PARTIAL"
STATE_FAILED = "FAILED"
STATE_CANCELLED = "CANCELLED"
STATE_STOPPED = "STOPPED"
STATE_STOP_FAILED = "STOP_FAILED"

ACTIVE_STATES = {
    STATE_CREATED,
    STATE_PRECHECKING,
    STATE_PRECHECKED,
    STATE_STARTING,
    STATE_SERVER_READY,
    STATE_ENV_CHECKED,
    STATE_RUNNING,
    STATE_DOWNLOADING,
    STATE_VERIFYING,
    STATE_STOPPING,
    STATE_RECOVERING,
}
TERMINAL_STATES = {
    STATE_COMPLETED,
    STATE_COMPLETED_WITH_ERRORS,
    STATE_PARTIAL,
    STATE_FAILED,
    STATE_CANCELLED,
    STATE_STOPPED,
    STATE_STOP_FAILED,
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_from_epoch(epoch: float | int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def epoch_from_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise JobStateError("job_id 格式非法", details={"job_id": str(job_id)[:100]})
    return job_id


def new_job_id(now: datetime | None = None) -> str:
    dt = now or utc_now()
    return f"aup-{dt.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        with open(tmp, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any) -> None:
    payload = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, payload)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("任务 JSON 含重复字段")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("任务 JSON 含非有限数值")


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fp:
        return json.load(fp, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)


def _local_stat(path: Path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise OSError("任务路径指向其他位置，拒绝读取")
    return info


# ---------------------------------------------------------------------------
# Cross-process control lock (one active runner per local jobs directory)
# ---------------------------------------------------------------------------

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _process_lock_for(key: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _owner_file_for(lock_path: Path) -> Path:
    return lock_path.with_suffix(".owner.json") if lock_path.suffix == ".lock" else lock_path.with_name(lock_path.name + ".owner.json")


def _read_lock_owner(lock_path: Path) -> dict[str, Any]:
    # On Windows the mandatory byte-range lock prevents reading the lock file
    # itself while held, so owners are also published in a sibling file.
    candidates = [_owner_file_for(lock_path), lock_path]
    for path in candidates:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        index = data.find(b"{")
        if index < 0:
            continue
        try:
            obj = json.loads(data[index:].decode("utf-8"))
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


class ControlLock:
    """Exclusive non-blocking lock held for the lifetime of a runner/recovery.

    OS-level locking guarantees exclusion between processes; a process-local
    lock also guarantees exclusion between threads in the same process.  The
    lock is released automatically by the OS if the process crashes.
    """

    def __init__(self, path: Path, owner: dict[str, Any]) -> None:
        self.path = path
        self.owner = dict(owner)
        self._key = str(path.resolve())
        self._local_lock = _process_lock_for(self._key)
        self._fd: int | None = None
        self._held = False

    def acquire(self) -> "ControlLock":
        if not self._local_lock.acquire(blocking=False):
            info = _read_lock_owner(self.path)
            raise LockBusyError(
                "另一个本地任务正在运行或恢复中",
                details={"owner": info},
            )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(self.path), flags, 0o600)
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"#")
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        info = _read_lock_owner(self.path)
                        raise LockBusyError(
                            "另一个本地任务正在运行或恢复中", details={"owner": info}
                        ) from exc
                else:
                    import fcntl

                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        info = _read_lock_owner(self.path)
                        raise LockBusyError(
                            "另一个本地任务正在运行或恢复中", details={"owner": info}
                        ) from exc
                payload = dict(self.owner)
                payload.setdefault("acquired_at", utc_now_iso())
                payload.setdefault("pid", os.getpid())
                raw = b"\n" + json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                os.lseek(fd, 1, os.SEEK_SET)
                os.write(fd, raw)
                with contextlib.suppress(OSError):
                    os.ftruncate(fd, 1 + len(raw))
                self._fd = fd
                self._held = True
                # Publish owner metadata in a separate file readable while locked.
                # Read-only probes do not publish owner metadata.
                if self.owner.get("action") != "probe":
                    owner_path = _owner_file_for(self.path)
                    try:
                        tmp_owner = owner_path.with_name(
                            f".{owner_path.name}.tmp.{os.getpid()}.{secrets.token_hex(3)}"
                        )
                        with open(tmp_owner, "wb") as ofp:
                            ofp.write(b"\n" + json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
                            ofp.flush()
                            os.fsync(ofp.fileno())
                        os.replace(tmp_owner, owner_path)
                    except OSError:
                        with contextlib.suppress(OSError):
                            if "tmp_owner" in locals() and tmp_owner.exists():
                                tmp_owner.unlink()
                return self
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
        except BaseException:
            self._local_lock.release()
            raise

    def release(self) -> None:
        if self._held and self._fd is not None:
            fd = self._fd
            self._fd = None
            self._held = False
            try:
                if os.name == "nt":
                    import msvcrt

                    with contextlib.suppress(OSError):
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)
                with contextlib.suppress(RuntimeError):
                    self._local_lock.release()
        elif self._held:
            self._held = False
            with contextlib.suppress(RuntimeError):
                self._local_lock.release()

    def __enter__(self) -> "ControlLock":
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Job store
# ---------------------------------------------------------------------------


class JobStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.control_lock_path = self.root / ".control.lock"
        self.control_owner_path = self.root / ".control.owner.json"

    def control_lock(self, job_id: str, action: str = "run") -> ControlLock:
        owner = {
            "job_id": job_id,
            "action": action,
            "pid": os.getpid(),
            "started_at": utc_now_iso(),
        }
        return ControlLock(self.control_lock_path, owner)

    def try_acquire_control(self, job_id: str, action: str = "run") -> ControlLock | None:
        lock = self.control_lock(job_id, action)
        try:
            return lock.acquire()
        except LockBusyError:
            return None

    def active_lock_owner(self) -> dict[str, Any] | None:
        """Return owner info if a runner currently holds the control lock.

        Read-only: does not create the jobs directory or lock file.
        """
        if not self.control_lock_path.exists():
            return None
        lock = self.control_lock("probe", "probe")
        try:
            acquired = lock.acquire()
        except LockBusyError:
            return _read_lock_owner(self.control_lock_path)
        else:
            acquired.release()
            return None

    def job_dir(self, job_id: str) -> Path:
        return self.root / validate_job_id(job_id)

    def job_file(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.json"

    def progress_file(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "progress.json"

    def cancel_flag_file(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "cancel.flag"

    def events_file(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "events.jsonl"

    def log_file(self, job_id: str, attempt_id: str) -> Path:
        return self.job_dir(job_id) / "logs" / f"worker-{attempt_id}.log"

    def ensure_job_dir(self, job_id: str) -> Path:
        d = self.job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_job(self, job: dict[str, Any]) -> None:
        job_id = validate_job_id(str(job.get("job_id", "")))
        job["updated_at"] = utc_now_iso()
        if self.is_cancel_requested(job_id):
            job["cancel_requested"] = True
        d = self.ensure_job_dir(job_id)
        atomic_write_json(d / "job.json", job)

    def load_job(self, job_id: str) -> dict[str, Any]:
        path = self.job_file(job_id)
        try:
            _local_stat(path.parent)
            if not stat.S_ISREG(_local_stat(path).st_mode):
                raise JobStateError("任务记录不是常规文件")
            job = read_json(path)
        except FileNotFoundError as exc:
            raise JobNotFoundError(f"未找到任务 {job_id}", details={"job_id": job_id}) from exc
        except Exception as exc:
            raise JobStateError(
                f"任务状态文件损坏: {job_id}", details={"job_id": job_id, "error": type(exc).__name__}
            ) from exc
        if not isinstance(job, dict) or job.get("job_id") != job_id:
            raise JobStateError(f"任务状态文件与 job_id 不匹配: {job_id}", details={"job_id": job_id})
        if self.is_cancel_requested(job_id):
            job["cancel_requested"] = True
        return job

    def job_exists(self, job_id: str) -> bool:
        try:
            return self.job_file(job_id).is_file()
        except JobStateError:
            return False

    def list_job_ids(self) -> list[str]:
        # Path.is_file/is_dir can turn I/O errors into False. Only a genuinely
        # absent root is a fresh store. Do not follow redirected job paths.
        try:
            _local_stat(self.root)
        except FileNotFoundError:
            return []
        ids: list[str] = []
        markers = {"events.jsonl", "requests.jsonl", "progress.json", "cancel.flag", "job.json"}
        outputs = {"run_report.json", "answers.jsonl", "pending.jsonl", "errors.jsonl"}
        for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
            # Control metadata is stored in files. No directory prefix exempts a job.
            if not stat.S_ISDIR(_local_stat(entry).st_mode):
                continue
            try:
                _local_stat(entry / "job.json")
            except FileNotFoundError:
                # A lost job file must not hide an interrupted task. Ignore
                # empty output folders without job artifacts.
                # Export-only folders outside the job namespace have no task markers.
                evidence = markers | outputs if _JOB_ID_RE.fullmatch(entry.name) else markers
                if not any(p.name.casefold() in evidence or p.name.casefold().startswith(".job.json.tmp.")
                           for p in entry.iterdir()):
                    continue
            # Keep malformed IDs with a job file so load_job reports a conflict.
            ids.append(entry.name)
        return ids

    def load_all_jobs(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        jobs: list[dict[str, Any]] = []
        bad: list[dict[str, Any]] = []
        try:
            ids = self.list_job_ids()
        except OSError as exc:
            return [], [{"job_id": None, "error": type(exc).__name__, "message": "无法完整枚举本地任务目录"}]
        for job_id in ids:
            try:
                jobs.append(self.load_job(job_id))
            except Exception as exc:
                bad.append(
                    {
                        "job_id": job_id,
                        "error": type(exc.__cause__ or exc).__name__,
                        "message": str(exc)[:200],
                    }
                )
        return jobs, bad

    def request_cancel(self, job_id: str) -> None:
        self.ensure_job_dir(job_id)
        atomic_write_json(
            self.cancel_flag_file(job_id),
            {"job_id": job_id, "requested_at": utc_now_iso(), "pid": os.getpid()},
        )

    def is_cancel_requested(self, job_id: str) -> bool:
        try:
            self.cancel_flag_file(job_id).lstat()
        except FileNotFoundError:
            return False
        except OSError:
            # An unreadable flag must never authorize a new launch.
            return True
        return True

    def append_event(self, job_id: str, event: dict[str, Any]) -> None:
        d = self.ensure_job_dir(job_id)
        record = {"at": utc_now_iso(), **event}
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with open(self.events_file(job_id), "a", encoding="utf-8", newline="\n") as fp:
            fp.write(line)
            fp.flush()

    def write_progress(self, job_id: str, progress: dict[str, Any]) -> None:
        atomic_write_json(self.progress_file(job_id), progress)

    def read_progress(self, job_id: str) -> dict[str, Any] | None:
        p = self.progress_file(job_id)
        if not p.is_file():
            return None
        try:
            data = read_json(p)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def results_paths(self, job_id: str) -> dict[str, Path]:
        d = self.job_dir(job_id)
        return {
            "answers": d / "answers.jsonl",
            "pending": d / "pending.jsonl",
            "errors": d / "errors.jsonl",
            "requests": d / "requests.jsonl",
            "report_json": d / "run_report.json",
            "report_md": d / "run_report.md",
            "downloads": d / "downloads.json",
            "job": d / "job.json",
            "events": d / "events.jsonl",
        }


def stop_alert_active(job: dict[str, Any], store: JobStore) -> bool:
    """Project unresolved legacy submissions without flagging normal dispatch."""
    server = job.get("server") or {}
    if server.get("stop_alert") or job.get("state") == STATE_STOP_FAILED:
        return True
    if not unresolved_submission(job):
        return False
    if has_cancel_record(job):
        return True  # conflicting or incomplete cancellation evidence
    last = job["launch_ledger"]["launches"][-1]
    if (job.get("state") == STATE_STARTING and last.get("outcome") in ("pending", "accepted")
            and not server.get("start_ambiguous")):
        # The process may have died between persisting the ticket and the reply.
        try:
            owner = store.active_lock_owner()
        except (OSError, JobStateError):
            return True
        return not (isinstance(owner, dict) and owner.get("job_id") == job.get("job_id"))
    return True


def is_job_unsettled(job: dict[str, Any]) -> bool:
    """True if a job may own a running server or was interrupted mid-flight."""
    state = job.get("state")
    server = job.get("server") or {}
    ownership = server.get("ownership") or {}
    if state in ACTIVE_STATES:
        return True
    if state == STATE_STOP_FAILED or unresolved_submission(job):
        return True
    if server.get("stop_alert"):
        return True
    if ownership.get("acquired") and not server.get("stopped"):
        return True
    return False
