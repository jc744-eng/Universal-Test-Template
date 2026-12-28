"""High-level orchestration for the AMD AUP Cloud automatic inference module.

Public methods return structured envelopes::

    {"ok": bool, "command": str, "job_id": str | None, "data": {...}, "error": {...} | None}

The pipeline enforces the project safety rules:

* No server start without an explicit budget upper bound check.
* No automatic POST retry; ambiguous starts are resolved by querying state.
* Ownership of the default server is recorded before any shutdown attempt and
  shutdown refuses to touch a server whose spawn options do not match.
* The owned server is stopped (with bounded retries and explicit alerts) from a
  ``finally`` block even after inference errors, timeouts or cancellation.
* Kernel resources created by the job are always released.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import math
import re
import stat
import sys
import time
import uuid
from dataclasses import asdict, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping

from . import __version__ as MODULE_VERSION
from .batch import (
    unique_result_fields,
    merge_results,
    read_requests,
    rows_to_jsonl_bytes,
    sha256_bytes,
    validate_answer_record,
    verify_attempt_result,
    workload_fingerprint,
)
from .cloud_worker import WORKER_VERSION
from .config import (
    AupConfig,
    CloudConfig,
    GenerationConfig,
    ModelConfig,
    SafetyConfig,
    _validate_config,
    config_fingerprint_material as _cfg_fp_material,
    config_snapshot,
    load_config,
    load_token,
)
from .errors import (
    ActiveJobRequiresRecoveryError,
    AupError,
    AuthenticationError,
    AuthorizationError,
    BudgetExceededError,
    ConfigError,
    CostUnknownError,
    CudaOomError,
    DownloadFailedError,
    EnvironmentCheckError,
    GPUUnavailableError,
    HubAPIError,
    InferenceDeadlineError,
    InferenceTimeoutError,
    InputValidationError,
    InsufficientQuotaError,
    InsufficientRuntimeError,
    JobNotFoundError,
    JobStateError,
    KernelCleanupError,
    KernelConnectionError,
    KernelStartError,
    LockBusyError,
    LocalPersistenceError,
    ModelLoadError,
    NetworkError,
    OwnershipError,
    OwnershipMismatchError,
    RateChangedError,
    RemoteFileError,
    RemotePathExistsError,
    ResultIntegrityError,
    ServerAlreadyRunningError,
    ServerReadyTimeoutError,
    SettlementConflictError,
    SettlementRejectedError,
    StartAmbiguousError,
    StopFailedError,
    TaskCancelledError,
    UploadFailedError,
    UploadVerificationError,
    WorkerCrashError,
    worker_error,
)
from .hub_client import CancelReceipt, LaunchRequest, SettlementReceipt, LaunchReceipt, HubClient, ServerInfo, UserState, options_match, parse_user_state, require_simulated_start
from .launch_outcome import (
    confirmed_cancellation, confirmed_rejection, has_cancel_record,
    rejection_evidence, request_for_job, unresolved_submission,
)
from .redact import SecretRedactor
from .reporting import (
    export_results,
    prepare_output_dir,
    read_result_records,
    write_reports,
    write_results_files,
)
from .server_client import JupyterServerClient, validate_relative_path
from .state import (
    _local_stat,
    ACTIVE_STATES,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_COMPLETED_WITH_ERRORS,
    STATE_CREATED,
    STATE_ENV_CHECKED,
    STATE_FAILED,
    STATE_PARTIAL,
    STATE_PRECHECKED,
    STATE_PRECHECKING,
    STATE_RECOVERING,
    STATE_RUNNING,
    STATE_SERVER_READY,
    STATE_STARTING,
    STATE_STOP_FAILED,
    STATE_STOPPED,
    STATE_STOPPING,
    TERMINAL_STATES,
    ControlLock,
    JobStore,
    epoch_from_iso,
    is_job_unsettled,
    stop_alert_active,
    iso_from_epoch,
    new_job_id,
    utc_now,
    utc_now_iso,
    validate_job_id,
)
from .transport import HttpTransport

_ATTEMPT_RE = re.compile(r"^a\d{2,4}$")
_PARTIAL_FINAL_CODES = {"INFERENCE_TIMEOUT", "INFERENCE_DEADLINE_REACHED"}
_WORKER_FILE_RE = re.compile(r"^worker-[0-9a-f]{12}\.py$")
_LEDGER_SCHEMA_VERSION = 1
_START_CLOCK_SKEW_S = 5.0
_CLAIM_EXPIRY_GRACE_S = 0.5
# AUP notebook spawners set ServerApp.notebook_dir="/" while landing users in
# /home/jovyan, so the Jupyter Contents API is rooted at "/" and a bare
# relative path would resolve to the unwritable filesystem root.
_AUP_CONTENTS_HOME = "home/jovyan"
_MONEY_QUANT = Decimal("0.000001")
_MONEY_EPS = 1e-6
_BILLING_RULE = "per_gpu_per_minute_rate_times_runtime_minutes"
_IDENTITY_VERSION = 2
_MANUAL_VERIFY_HINT = "请人工核实 Hub 账号下默认服务器的归属后再操作"
_HTTP_DIAGNOSTIC_KEYS = (
    "method",
    "path",
    "request_path",
    "status",
    "stage",
    "operation",
    "target_workdir",
    "server_message",
    "exception_type",
    "api_scope",
    "permission_category",
)

_AUP_TIMING_MODULE: Any = None
_AUP_TIMING_LOAD_TRIED = False


def _template_aup_timing():
    """Load the template's single-source timing helper without duplicating logic."""
    global _AUP_TIMING_MODULE, _AUP_TIMING_LOAD_TRIED
    if _AUP_TIMING_LOAD_TRIED:
        return _AUP_TIMING_MODULE
    _AUP_TIMING_LOAD_TRIED = True
    try:
        from utt import aup_timing as module  # type: ignore
        _AUP_TIMING_MODULE = module
        return module
    except Exception:
        pass
    template_dir = Path(__file__).resolve().parents[4] / "Baseline_Template_v3.6"
    if not (template_dir / "utt" / "aup_timing.py").is_file():
        template_dir = template_dir.parent.parent / "Baseline_Template_v3.6" / "v3.6.4"
    helper_path = template_dir / "utt" / "aup_timing.py"
    if helper_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location("_utt_shared_aup_timing", helper_path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                _AUP_TIMING_MODULE = module
        except Exception:
            _AUP_TIMING_MODULE = None
    return _AUP_TIMING_MODULE


def _progress_load_seconds(job: Mapping[str, Any]) -> Any:
    """Resolve progress environment load_seconds using the shared priority rules."""
    attempts = [a for a in (job.get("attempts") or []) if isinstance(a, Mapping)]
    if not attempts:
        return None
    timing = _template_aup_timing()
    if timing is None:
        return None
    normalized = timing.normalize_aup_summary_timing({"attempts": attempts})
    rows = normalized.get("attempts") if isinstance(normalized, Mapping) else []
    if not isinstance(rows, list) or not rows:
        return None
    # Progress exposes one current value: the latest attempt's normalized load
    # seconds (never a sum and never preflight_result).
    return rows[-1].get("load_seconds")


def _writable_field_info(model: Mapping[str, Any] | None) -> dict[str, Any]:
    """Classify a Contents model's ``writable`` metadata without guessing.

    Missing, null and non-boolean values are all reported as explicit
    ``unknown``/``missing``/``null`` states and ``declared_writable=None``.
    Callers must not treat None as writable; actual permission is confirmed by
    the controlled task-directory write/smoke test.
    """
    if not isinstance(model, Mapping) or "writable" not in model:
        return {"state": "missing", "value": None, "declared_writable": None}
    raw = model.get("writable")
    if raw is None:
        return {"state": "null", "value": None, "declared_writable": None}
    if isinstance(raw, bool):
        return {
            "state": "true" if raw else "false",
            "value": raw,
            "declared_writable": raw,
        }
    return {
        "state": "unknown",
        "value": f"<{type(raw).__name__}>",
        "declared_writable": None,
    }


def _directory_probe_summary(model: Mapping[str, Any] | None) -> dict[str, Any]:
    if model is None:
        return {"found": False}
    writable = _writable_field_info(model)
    return {
        "found": True,
        "type": model.get("type"),
        "name": model.get("name") if isinstance(model.get("name"), str) else None,
        "path": model.get("path") if isinstance(model.get("path"), str) else None,
        "writable_field": writable,
        "declared_writable": writable["declared_writable"],
    }


def _num(value: Any) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _money_round(value: Any) -> float:
    """Round a finite credit amount to 6 decimal places, half-up (explicit rule)."""
    if not _num(value):
        raise ValueError("金额必须是有限数字")
    try:
        rounded = Decimal(str(value)).quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("金额无法按精度规则取整") from exc
    result = float(rounded)
    if not math.isfinite(result):
        raise ValueError("金额超出可表示范围")
    return result


def _money_equal(left: Any, right: Any) -> bool:
    return _num(left) and _num(right) and abs(float(left) - float(right)) <= _MONEY_EPS


def _billable_gpu_count(gpu_count: Any) -> int:
    # A resource key is opaque. Never silently convert a multi-card request to one.
    if type(gpu_count) is not int or not (1 <= gpu_count <= 8):
        raise ValueError("GPU 数量必须是 1..8 的整数")
    return gpu_count


def _includes_model(keys: Any, model: Any) -> bool:
    return (isinstance(keys, list) and all(isinstance(k, str) and k.strip() for k in keys)
            and len(set(keys)) == len(keys) and model in keys)


def _compute_estimated_upper_bound(rate_per_minute: Any, runtime_minutes: Any, billable_gpu_count: Any) -> float:
    if not _num(rate_per_minute) or rate_per_minute <= 0:
        raise ValueError("费率必须是正的有限数字")
    if type(runtime_minutes) is not int or runtime_minutes <= 0:
        raise ValueError("runtime_minutes 必须是正整数")
    if type(billable_gpu_count) is not int or billable_gpu_count <= 0:
        raise ValueError("计费 GPU 数量必须是正整数")
    total = Decimal(str(rate_per_minute)) * Decimal(runtime_minutes) * Decimal(billable_gpu_count)
    try:
        rounded = total.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("预估金额无法按精度规则取整") from exc
    result = float(rounded)
    if not math.isfinite(result) or result <= 0:
        raise ValueError("预估金额非法")
    return result


_STARTED_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?$"
)


def _parse_started_timestamp(value: Any) -> float | None:
    """Strictly parse a Hub ``started`` timestamp (date+time required)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not _STARTED_ISO_RE.fullmatch(text):
        return None
    parsed = epoch_from_iso(text)
    if parsed is None or not math.isfinite(parsed):
        return None
    return parsed


def _valid_instance_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value.strip()) <= 256
        and not any(ord(c) < 32 for c in value)
    )


_REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{3,159}$")
_PLATFORM_SOURCES = {"platform_billing", "platform_api", "platform_invoice", "platform"}
_MANUAL_SOURCES = {"manual_verification", "manual", "manual_billing_check", "manual_check"}


def _normalize_settlement_source(source: Any) -> tuple[str | None, str | None]:
    if not isinstance(source, str):
        return None, None
    normalized = source.strip().lower()
    if normalized in _PLATFORM_SOURCES:
        return normalized, "platform_billing_reference"
    if normalized in _MANUAL_SOURCES:
        return normalized, "manual_verification"
    return None, None


def _valid_settlement_reference(reference: Any) -> str | None:
    if not isinstance(reference, str):
        return None
    ref = reference.strip()
    if not _REFERENCE_RE.fullmatch(ref):
        return None
    if len(set(ref.lower())) <= 1:
        return None
    return ref


def _validate_max_credits(value: Any) -> float | int:
    if not _num(value) or value <= 0:
        raise ConfigError("max_credits 必须是正数（单次任务积分上限）")
    return value


def _short_error(exc: BaseException, redactor: SecretRedactor, limit: int = 500) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return redactor.redact(text)[:limit]


def _internal_error(exc: BaseException, redactor: SecretRedactor) -> AupError:
    return AupError(
        f"内部错误: {_short_error(exc, redactor)}",
        code="INTERNAL_ERROR",
        details={"error_type": type(exc).__name__},
    )


def _override_config(config: AupConfig, **kwargs: Any) -> AupConfig:
    cloud = config.cloud
    model = config.model
    if "gpu_selection" in kwargs:
        cloud = replace(cloud, gpu_selection=str(kwargs["gpu_selection"]))
    if "runtime_minutes" in kwargs:
        val = kwargs["runtime_minutes"]
        if type(val) is not int:
            raise ConfigError("runtime_minutes 必须是整数")
        cloud = replace(cloud, runtime_minutes=val)
    if "model_name" in kwargs:
        model = replace(model, name=str(kwargs["model_name"]))
    if "revision" in kwargs:
        model = replace(model, revision=str(kwargs["revision"]))
    return _validate_config(replace(config, cloud=cloud, model=model))


def _config_from_job_snapshot(current: AupConfig, snapshot: Mapping[str, Any]) -> AupConfig:
    """Reconstruct operational config from a job snapshot, keeping current endpoint security."""
    if not isinstance(snapshot, Mapping):
        raise JobStateError("任务缺少配置快照，无法恢复")
    cloud_snap = dict(snapshot.get("cloud") or {})
    model_snap = dict(snapshot.get("model") or {})
    gen_snap = dict(snapshot.get("generation") or {})
    safety_snap = dict(snapshot.get("safety") or {})
    cloud_defaults = CloudConfig()
    cloud_keep = {
        "resource_type": cloud_snap.get("resource_type", cloud_defaults.resource_type),
        "gpu_selection": cloud_snap.get("gpu_selection", cloud_defaults.gpu_selection),
        "gpu_count": cloud_snap.get("gpu_count", cloud_defaults.gpu_count),
        "runtime_minutes": cloud_snap.get("runtime_minutes", cloud_defaults.runtime_minutes),
        "expected_gpu_name": cloud_snap.get("expected_gpu_name", cloud_defaults.expected_gpu_name),
        "remote_root": cloud_snap.get("remote_root", cloud_defaults.remote_root),
        "dependency_versions": dict(cloud_snap.get("dependency_versions") or cloud_defaults.dependency_versions),
    }
    cloud = replace(current.cloud, **cloud_keep)
    try:
        model_defaults = ModelConfig()
        model_fields = {f: model_snap.get(f, getattr(model_defaults, f)) for f in ModelConfig.__dataclass_fields__}
        if "cache_dirs" in model_fields:
            model_fields["cache_dirs"] = tuple(model_fields["cache_dirs"])
        model = ModelConfig(**model_fields)
        gen_defaults = GenerationConfig()
        gen_fields = {f: gen_snap.get(f, getattr(gen_defaults, f)) for f in GenerationConfig.__dataclass_fields__}
        gen = GenerationConfig(**gen_fields)
        safety_defaults = SafetyConfig()
        safety_fields = {f: safety_snap.get(f, getattr(safety_defaults, f)) for f in SafetyConfig.__dataclass_fields__}
        safety = SafetyConfig(**safety_fields)
    except Exception as exc:
        raise JobStateError("任务配置快照损坏，无法恢复", details={"error": type(exc).__name__}) from exc
    return _validate_config(AupConfig(cloud=cloud, model=model, generation=gen, safety=safety, jobs_dir=current.jobs_dir))


class _LogWriter:
    def __init__(self, path: Path, redactor: SecretRedactor, limit: int, append: bool = False) -> None:
        self.path = path
        self.redactor = redactor
        self.limit = limit
        self.written = 0
        self.truncated = False
        self.open_error: Exception | None = None
        self.write_error: Exception | None = None
        self._fp: Any = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fp = open(self.path, "a" if append else "w", encoding="utf-8", newline="\n")
        except Exception as exc:
            self.open_error = exc

    def write_line(self, text: str) -> None:
        if self._fp is None or self.truncated:
            return
        safe = self.redactor.redact(text)
        data = (safe + "\n").encode("utf-8")
        if self.written + len(data) > self.limit:
            marker = "\n[日志超过上限，后续日志已截断]\n".encode("utf-8")
            try:
                self._fp.write(marker.decode("utf-8"))
                self._fp.flush()
            except Exception as exc:
                if self.write_error is None:
                    self.write_error = exc
            self.truncated = True
            return
        try:
            self._fp.write(safe + "\n")
            self._fp.flush()
            self.written += len(data)
        except Exception as exc:
            if self.write_error is None:
                self.write_error = exc

    def close(self) -> None:
        if self._fp is None:
            return
        try:
            self._fp.close()
        except Exception as exc:
            if self.write_error is None:
                self.write_error = exc


class _NullLogWriter:
    """Fallback sink used when the attempt log file cannot be created/written."""

    open_error: Exception | None = None
    write_error: Exception | None = None

    def write_line(self, text: str) -> None:
        return

    def close(self) -> None:
        return


class _StreamCollector:
    """Split stream chunks into lines, capture AUP_PROGRESS/AUP_RESULT and log files."""

    def __init__(self, log_writer: _LogWriter, on_progress: Callable[[dict[str, Any]], None]) -> None:
        self.log_writer = log_writer
        self.on_progress = on_progress
        self._buffers: dict[str, str] = {"stdout": "", "stderr": ""}
        self.results: list[dict[str, Any]] = []
        self.result: dict[str, Any] | None = None
        self._non_protocol_lines = 0

    def _handle_line(self, name: str, line: str) -> None:
        line = line.rstrip("\r")
        if line.startswith("AUP_PROGRESS "):
            payload = line[len("AUP_PROGRESS ") :]
            try:
                event = json.loads(payload)
            except Exception:
                self.log_writer.write_line(f"[{name}] {line}")
                return
            if isinstance(event, dict):
                try:
                    self.on_progress(event)
                except Exception:
                    pass
                self.log_writer.write_line(f"[progress] {json.dumps(event, ensure_ascii=False)[:2000]}")
            return
        if line.startswith("AUP_RESULT "):
            payload = line[len("AUP_RESULT ") :]
            try:
                obj = json.loads(payload, object_pairs_hook=unique_result_fields)
            except ResultIntegrityError:
                raise
            except Exception:
                self.log_writer.write_line(f"[{name}] {line}")
                return
            if isinstance(obj, dict):
                self.results.append(obj)
                self.result = obj
                self.log_writer.write_line(f"[result] {json.dumps(obj, ensure_ascii=False)[:2000]}")
            return
        self.log_writer.write_line(f"[{name}] {line}")

    def feed(self, name: str, text: str) -> None:
        key = "stderr" if name == "stderr" else "stdout"
        buf = self._buffers.get(key, "") + text
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            self._handle_line(key, line)
        self._buffers[key] = buf

    def flush(self) -> None:
        for key, buf in list(self._buffers.items()):
            if buf:
                self._handle_line(key, buf)
                self._buffers[key] = ""


class AupCloudClient:
    def __init__(
        self,
        config: AupConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        job_id_factory: Callable[[], str] | None = None,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config or load_config()
        self._token = load_token(self.config)
        self.redactor = SecretRedactor(self._token)
        self.transport = HttpTransport(self.config, self._token, self.redactor)
        self.hub = HubClient(self.config, self.transport, self.redactor)
        self.store = JobStore(self.config.jobs_dir)
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._job_id_factory = job_id_factory or new_job_id
        self._progress_callback = progress_callback
        self.launch_guard: Callable[[], Mapping[str, Any]] | None = None
        # v3.4.2：任务账本截止时间的进程内单调时钟锚点；墙钟回拨不得延长已分配预算。
        self._deadline_anchors: dict[str, tuple[float, float]] = {}
        self._deadline_request_mono: dict[str, tuple[float, float]] = {}

    # -- envelope helpers ----------------------------------------------------
    def _ok(self, command: str, data: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "command": command,
            "job_id": job_id or data.get("job_id"),
            "data": self.redactor.redact(data),
            "error": None,
        }

    def _fail(
        self,
        command: str,
        error: AupError,
        *,
        job_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "command": command,
            "job_id": job_id or (data or {}).get("job_id"),
            "data": self.redactor.redact(data or {}),
            "error": error.to_dict(self.redactor),
        }

    def _emit_callback(self, event: dict[str, Any]) -> None:
        if self._progress_callback is not None:
            try:
                self._progress_callback(self.redactor.redact(event))
            except Exception:
                pass

    def _record_persistence_error(self, job: dict[str, Any] | None, scope: str, exc: BaseException) -> dict[str, Any]:
        """Record a local write/log failure without ever raising or touching disk."""
        entry = {
            "scope": scope,
            "error_type": type(exc).__name__,
            "message": _short_error(exc, self.redactor)[:500],
            "at": utc_now_iso(),
        }
        added = False
        if job is not None:
            try:
                errors = job.setdefault("persistence_errors", [])
                if isinstance(errors, list) and len(errors) < 100:
                    errors.append(entry)
                    added = True
                alerts = job.setdefault("alerts", [])
                if isinstance(alerts, list) and len(alerts) < 100:
                    alerts.append({"type": "persistence_failed", **entry})
            except Exception:
                added = True
        if added:
            try:
                payload = self.redactor.redact(entry)
                sys.stderr.write("[aup] persistence_error " + json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
                sys.stderr.flush()
            except Exception:
                pass
        return entry

    def _safe_save_job(self, job: dict[str, Any], scope: str = "job_state") -> Exception | None:
        """Best-effort step save used by cleanup/finalization paths."""
        try:
            self._save_job(job)
            return None
        except Exception as exc:
            self._record_persistence_error(job, scope, exc)
            return exc

    def _log_event(self, job: dict[str, Any], event: str, **fields: Any) -> None:
        try:
            safe = self.redactor.redact(fields)
        except Exception as exc:
            self._record_persistence_error(job, "event_redact", exc)
            safe = {}
        try:
            self.store.append_event(job["job_id"], {"event": event, **safe})
        except Exception as exc:
            self._record_persistence_error(job, "events_log", exc)
        self._emit_callback({"type": "event", "job_id": job.get("job_id"), "event": event, **safe})

    def _safe_log_event(self, job: dict[str, Any], event: str, **fields: Any) -> None:
        try:
            self._log_event(job, event, **fields)
        except Exception as exc:
            self._record_persistence_error(job, "event_dispatch", exc)

    def _save_job(self, job: dict[str, Any]) -> None:
        self.store.save_job(job)

    # -- ownership identity helpers -----------------------------------------
    @staticmethod
    def _identity_from_entry(user: UserState, entry: ServerInfo) -> dict[str, Any]:
        """Normalize an observed Hub server entry and report identity defects.

        ``url`` is only an access address (it is deterministic from the account
        name and is never independent proof of instance identity).  Ownership
        requires a non-blank, parseable ``started`` timestamp; when the Hub
        exposes a stable instance ID it is recorded and compared preferentially.
        """
        issues: list[str] = []
        account = user.username
        raw_started = entry.started
        started: str | None = None
        started_epoch: float | None = None
        if raw_started is None:
            issues.append("started_missing")
        elif not isinstance(raw_started, str):
            issues.append("started_invalid_type")
        elif not raw_started.strip():
            issues.append("started_blank")
        else:
            started = raw_started.strip()
            parsed = _parse_started_timestamp(started)
            if parsed is None:
                issues.append("started_unparseable")
                started_epoch = None
            else:
                started_epoch = parsed
        raw_url = entry.url
        url: str | None = None
        if raw_url is None:
            url = None
        elif not isinstance(raw_url, str):
            issues.append("url_invalid_type")
        elif not raw_url.strip():
            issues.append("url_blank")
        else:
            url = raw_url.strip()
        if not isinstance(account, str) or not account.strip():
            issues.append("account_missing")
        if not isinstance(entry.name, str) or entry.name != "":
            issues.append("server_key_invalid")
        ident: dict[str, Any] = {
            "account": account,
            "server_key": entry.name,
            "started": started,
            "url": url,
            "identity_version": _IDENTITY_VERSION,
        }
        if started_epoch is not None:
            ident["started_epoch"] = started_epoch
        instance_id = getattr(entry, "instance_id", None)
        instance_id_invalid = bool(getattr(entry, "instance_id_invalid", False))
        if instance_id_invalid:
            issues.append("instance_id_invalid")
            ident["instance_id_invalid"] = True
        elif instance_id is not None:
            if _valid_instance_id(instance_id):
                ident["instance_id"] = instance_id.strip()
            else:
                issues.append("instance_id_invalid")
        if issues:
            ident["identity_issues"] = issues
        return ident

    @staticmethod
    def _normalize_recorded_identity(ident: Any, account: Any) -> tuple[dict[str, Any] | None, list[str]]:
        issues: list[str] = []
        if not isinstance(ident, Mapping):
            return None, ["identity_missing"]
        if not isinstance(account, str) or not account.strip():
            issues.append("ownership_account_missing")
        rec_account = ident.get("account")
        if not isinstance(rec_account, str) or not rec_account.strip():
            issues.append("identity_account_missing")
        elif isinstance(account, str) and rec_account != account:
            issues.append("account_mismatch")
        if ident.get("server_key") != "":
            issues.append("server_key_invalid")
        raw_started = ident.get("started")
        started: str | None = None
        parsed: float | None = None
        if raw_started is None:
            issues.append("started_missing")
        elif not isinstance(raw_started, str):
            issues.append("started_invalid_type")
        elif not raw_started.strip():
            issues.append("started_blank")
        else:
            started = raw_started.strip()
            parsed = _parse_started_timestamp(started)
            if parsed is None:
                issues.append("started_unparseable")
                parsed = None
        stored_epoch = ident.get("started_epoch")
        if stored_epoch is not None:
            if not _num(stored_epoch):
                issues.append("started_epoch_invalid")
            elif parsed is not None and abs(float(stored_epoch) - parsed) > 1e-3:
                issues.append("started_epoch_mismatch")
        raw_url = ident.get("url")
        url: str | None = None
        if raw_url is None:
            url = None
        elif not isinstance(raw_url, str):
            issues.append("url_invalid_type")
        elif not raw_url.strip():
            issues.append("url_blank")
        else:
            url = raw_url.strip()
        instance_id = ident.get("instance_id")
        if ident.get("instance_id_invalid") is True:
            issues.append("instance_id_invalid")
        if instance_id is not None and not _valid_instance_id(instance_id):
            issues.append("instance_id_invalid")
        version = ident.get("identity_version")
        if version is not None and version not in (1, 2):
            issues.append("identity_version_unsupported")
        norm: dict[str, Any] = {
            "account": account if isinstance(account, str) else rec_account,
            "server_key": "",
            "started": started,
            "url": url,
            "identity_version": _IDENTITY_VERSION,
        }
        if parsed is not None:
            norm["started_epoch"] = parsed
        if isinstance(instance_id, str) and _valid_instance_id(instance_id):
            norm["instance_id"] = instance_id.strip()
        return norm, issues

    def _mark_ownership_alert(self, job: dict[str, Any], error: AupError, event: str = "ownership_mismatch") -> None:
        server = job.setdefault("server", {})
        ownership = server.get("ownership") or {}
        if ownership.get("acquired") or server.get("start_requested_at"):
            server["ownership_status"] = "unknown"
            server["stop_alert"] = True
            server["stop_error"] = error.to_dict(self.redactor)
        alerts = job.setdefault("alerts", [])
        details = error.to_dict(self.redactor)
        if isinstance(alerts, list) and len(alerts) < 100:
            alerts.append(
                {
                    "type": "ownership_alert",
                    "event": event,
                    "code": details.get("code"),
                    "message": details.get("message"),
                    "details": details.get("details"),
                }
            )
        self._log_event(job, event, error_code=error.code)

    def _require_launch_receipt(self, job, account, instance_id, *, released=False) -> LaunchReceipt:
        server = job.get("server") or {}
        ledger = job.get("launch_ledger")
        launches = ledger.get("launches") if isinstance(ledger, dict) else None
        last = launches[-1] if isinstance(launches, list) and launches else None
        hub = getattr(self, "hub", None)
        origin = getattr(hub, "hub_api_base", None)
        launch = server.get("launch_id")
        request = server.get("request_id")
        key = (origin, account, job.get("job_id"), launch, request, instance_id)
        if (all(type(x) is str and x and x.strip() == x for x in key)
                and job.get("username") == server.get("account") == account
                and isinstance(last, dict) and last.get("launch_id") == launch
                and last.get("request_id") == request
                and last.get("provider_origin") == origin
                and server.get("provider_origin") == origin
                and (not (server.get("ownership") or {}).get("acquired")
                     or server["ownership"].get("provider_origin") == origin)):
            try:
                receipt = hub.verified_launch_receipt(request)
            except Exception:
                receipt = None
            if (type(receipt) is LaunchReceipt and receipt.released is released
                    and receipt == LaunchReceipt(*key, released=released)):
                return receipt
        error = OwnershipError("缺少本次申请与实例状态的可靠平台关联，请人工核查",
                               details={"manual_verification_required": True})
        self._mark_ownership_alert(job, error, event="launch_receipt_unconfirmed")
        raise error

    def _launch_request(self, job):
        request = request_for_job(job)
        if request is None or request.origin != self.hub.hub_api_base:
            raise OwnershipError("原申请与当前任务不匹配，拒绝资源操作")
        return request

    def _conditional_stop(self, job, hub, account, target):
        server = job["server"]
        try:
            request = self._launch_request(job)
            identity, owner = self._recorded_ownership_identity(job)
            if (hub.hub_api_base != request.origin or account != owner
                    or getattr(hub, "supports_conditional_stop", False) is not True):
                raise OwnershipError("缺少同站点实例专属停止能力")
            if type(target) is not LaunchReceipt or target != LaunchReceipt(
                    **asdict(request), instance_id=identity["instance_id"]):
                raise OwnershipError("核验后的目标绑定发生变化")
            # Identity was verified by the caller. Only the provider can close
            # the race between that check and the destructive operation.
            response = hub.stop_instance(target)
            self._check_stop_response(job, response)
            return {"accepted": True, "status_code": response["status_code"]}
        except Exception as exc:
            error = StopFailedError("目标实例停止未确认，请核查原申请，禁止按账号重试")
            server["stop_alert"] = True
            server["stop_error"] = error.to_dict(self.redactor)
            raise error from exc

    def _require_release_receipt(self, job):
        ident, account = self._recorded_ownership_identity(job, alert_purpose="release_invalid")
        self._require_launch_receipt(job, account, ident.get("instance_id"), released=True)

    def _check_stop_response(self, job, response):
        if response.get("accepted") is True and response.get("status_code") in (202, 204):
            return
        error = StopFailedError("停机结果未确认，请人工核查，保留费用预占")
        server = job["server"]
        server["stop_alert"] = True
        server["stop_error"] = error.to_dict(self.redactor)
        raise error

    def _recorded_ownership_identity(
        self, job: dict[str, Any], *, alert_purpose: str | None = None
    ) -> tuple[dict[str, Any], str]:
        server = job.get("server") or {}
        ownership = server.get("ownership") or {}
        if not ownership.get("acquired"):
            raise OwnershipError(
                f"任务未记录服务器所有权，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={"job_id": job.get("job_id"), "manual_verification_required": True},
            )
        account = ownership.get("account")
        ident = ownership.get("identity")
        error: AupError | None = None
        normalized: dict[str, Any] | None = None
        issues: list[str] = []
        if not isinstance(account, str) or not account.strip():
            error = OwnershipError(
                f"任务所有权记录缺少账号信息，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={"job_id": job.get("job_id"), "manual_verification_required": True},
            )
        elif not isinstance(ident, Mapping):
            error = OwnershipError(
                f"任务所有权记录缺少稳定实例标识，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={"job_id": job.get("job_id"), "manual_verification_required": True},
            )
        else:
            normalized, issues = self._normalize_recorded_identity(ident, account)
            if not normalized or not normalized.get("instance_id") or not ownership.get("request_id") or ownership.get("request_id") != server.get("request_id"):
                issues.append("missing_launch_binding")
            if issues:
                error = OwnershipMismatchError(
                    f"所有权记录缺少或包含非法稳定实例标识（需要非空、可解析的 started；URL 不能单独作为身份），拒绝操作；{_MANUAL_VERIFY_HINT}",
                    details={
                        "job_id": job.get("job_id"),
                        "issues": issues,
                        "account": account,
                        "manual_verification_required": True,
                    },
                )
        if error is not None:
            if alert_purpose:
                self._mark_ownership_alert(job, error, event=alert_purpose)
            raise error
        assert normalized is not None and isinstance(account, str)
        return normalized, account

    def _verify_entry_identity(
        self,
        job: dict[str, Any],
        user: UserState,
        entry: ServerInfo,
        *,
        purpose: str,
        expected_options: Mapping[str, Any] | None = None,
    ) -> LaunchReceipt:
        recorded, account = self._recorded_ownership_identity(
            job, alert_purpose=f"ownership_invalid_{purpose}"
        )
        observed = self._identity_from_entry(user, entry)
        observed_issues = list(observed.pop("identity_issues", []) or [])
        issues: list[str] = []
        if user.username != account:
            issues.append("account_mismatch")
        if observed.get("server_key") != "" or recorded.get("server_key") != "":
            issues.append("server_key_mismatch")
        for issue in observed_issues:
            tag = f"observed_{issue}"
            if tag not in issues:
                issues.append(tag)
        rec_started = recorded.get("started")
        obs_started = observed.get("started")
        rec_epoch = recorded.get("started_epoch")
        obs_epoch = observed.get("started_epoch")
        if not rec_started:
            issues.append("recorded_started_missing")
        elif not obs_started:
            pass  # already recorded as observed_started_*
        elif obs_started != rec_started or (
            _num(rec_epoch) and _num(obs_epoch) and abs(float(rec_epoch) - float(obs_epoch)) > 1e-3
        ):
            issues.append("started_mismatch")
        rec_url = recorded.get("url")
        obs_url = observed.get("url")
        if rec_url:
            if not obs_url:
                issues.append("url_missing")
            elif obs_url != rec_url:
                issues.append("url_mismatch")
        rec_iid = recorded.get("instance_id")
        obs_iid = observed.get("instance_id")
        if rec_iid is not None:
            if obs_iid is None:
                issues.append("instance_id_missing")
            elif obs_iid != rec_iid:
                issues.append("instance_id_mismatch")
        elif obs_iid is not None:
            issues.append("instance_id_missing_in_ownership_record")
        options = expected_options if expected_options is not None else ((job.get("server") or {}).get("options") or {})
        if options and not options_match(entry, options):
            issues.append("options_mismatch")
        if issues:
            error = OwnershipMismatchError(
                f"当前 Hub 默认服务器与任务记录的所有权身份不一致，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={
                    "purpose": purpose,
                    "issues": issues,
                    "recorded_identity": recorded,
                    "observed_identity": observed,
                    "observed_options": entry.user_options,
                    "expected_options": dict(options),
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event=f"ownership_mismatch_{purpose}")
            raise error
        return self._require_launch_receipt(job, account, observed.get("instance_id"))

    def _verify_owned_instance(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        username: str,
        *,
        purpose: str = "remote",
        allow_absent: bool = False,
    ) -> ServerInfo | None:
        server = job.get("server") or {}
        ownership = server.get("ownership") or {}
        if not ownership.get("acquired"):
            raise OwnershipError(f"任务未记录服务器所有权，拒绝操作；{_MANUAL_VERIFY_HINT}")
        _recorded, account = self._recorded_ownership_identity(
            job, alert_purpose=f"ownership_invalid_{purpose}"
        )
        if str(username) != account:
            error = OwnershipMismatchError(
                f"目标账号与所有权记录账号不一致，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={"purpose": purpose, "username": str(username), "ownership_account": account, "manual_verification_required": True},
            )
            self._mark_ownership_alert(job, error, event=f"ownership_mismatch_{purpose}")
            raise error
        hub = self._hub_for(cfg)
        user = hub.get_user()
        if user.username != account:
            error = OwnershipMismatchError(
                f"Hub 返回的账号与所有权记录不一致，拒绝操作；{_MANUAL_VERIFY_HINT}",
                details={"purpose": purpose, "observed_username": user.username, "ownership_account": account, "manual_verification_required": True},
            )
            self._mark_ownership_alert(job, error, event=f"ownership_mismatch_{purpose}")
            raise error
        entry = user.servers.get("")
        if entry is None:
            if allow_absent:
                return None
            error = OwnershipMismatchError(
                f"任务拥有的默认服务器当前不可见或已不存在，拒绝远端操作；{_MANUAL_VERIFY_HINT}",
                details={
                    "purpose": purpose,
                    "pending": user.pending,
                    "server_url_present": bool(user.server_url),
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event=f"ownership_mismatch_{purpose}")
            raise error
        self._verify_entry_identity(job, user, entry, purpose=purpose)
        return entry

    @staticmethod
    def _claim_window_seconds(cfg: AupConfig) -> float:
        return float(cfg.safety.http_timeout_s) + float(cfg.safety.server_ready_timeout_s)

    def _validate_new_instance_claim(
        self,
        user: UserState,
        entry: ServerInfo,
        job: dict[str, Any],
        expected_options: Mapping[str, Any],
        ambiguous: bool,
        *,
        username: str | None = None,
    ) -> dict[str, Any]:
        server = job.get("server") or {}
        expected_account = username or job.get("username") or (job.get("preflight") or {}).get("username")
        if not expected_account or user.username != expected_account:
            error = OwnershipMismatchError(
                f"Hub 返回账号与本次启动记录的账号不一致，拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={"observed_username": user.username, "expected_account": expected_account, "manual_verification_required": True},
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_account_mismatch")
            raise error
        if not (job.get("preflight") or {}).get("server_idle_before_start"):
            raise OwnershipError(f"缺少启动前服务器空闲记录，拒绝接管默认服务器；{_MANUAL_VERIFY_HINT}")
        if not options_match(entry, expected_options):
            error = OwnershipMismatchError(
                f"检测到默认服务器，但其启动选项与本次任务不一致；拒绝接管或关闭；{_MANUAL_VERIFY_HINT}",
                details={
                    "observed_options": entry.user_options,
                    "expected_options": dict(expected_options),
                    "pre_start_idle": True,
                    "observed_identity": {k: v for k, v in self._identity_from_entry(user, entry).items() if k != "identity_issues"},
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_options_mismatch")
            raise error
        ident = self._identity_from_entry(user, entry)
        identity_issues = list(ident.pop("identity_issues", []) or [])
        started_epoch = ident.get("started_epoch") if _num(ident.get("started_epoch")) else None
        # URL alone (or missing/blank/malformed/unparseable started) is never
        # accepted as ownership evidence.  A platform stable instance ID, when
        # present, is recorded too, but the start-time window still bounds the
        # claim because there is no verified platform request-correlation API.
        if identity_issues or started_epoch is None:
            if not identity_issues:
                identity_issues = ["started_missing"]
            error = OwnershipError(
                f"Hub 未提供可核验的稳定实例标识（需要非空且可解析的 started），拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={
                    "observed_options": entry.user_options,
                    "observed_identity": ident,
                    "issues": identity_issues,
                    "url_is_not_identity_evidence": True,
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_unverifiable")
            raise error
        # Persisted original start time and claim deadline (recorded before the
        # first POST).  Recovery must never recompute or extend these values.
        req_epoch = server.get("start_requested_at")
        claim_deadline = server.get("claim_deadline_epoch")
        if not _num(req_epoch) or req_epoch <= 0:
            error = OwnershipError(
                f"任务缺少持久化的原始启动请求时间，无法验证实例身份；拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={"observed_identity": ident, "manual_verification_required": True},
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_missing_start_request")
            raise error
        if not _num(claim_deadline) or float(claim_deadline) <= float(req_epoch):
            error = OwnershipError(
                f"任务缺少持久化的认领截止时间，无法验证实例身份；拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={
                    "start_requested_at": req_epoch,
                    "claim_deadline_epoch": claim_deadline,
                    "observed_identity": ident,
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_missing_deadline")
            raise error
        now = self._now()
        claim_deadline_f = float(claim_deadline)
        if now > claim_deadline_f + _CLAIM_EXPIRY_GRACE_S:
            error = OwnershipError(
                f"已超过原始认领截止时间，无法确认当前实例属于本次启动请求；拒绝自动接管；{_MANUAL_VERIFY_HINT}",
                details={
                    "now_epoch": now,
                    "start_requested_at": req_epoch,
                    "claim_deadline_epoch": claim_deadline_f,
                    "clock_skew_seconds": _START_CLOCK_SKEW_S,
                    "deadline_grace_seconds": _CLAIM_EXPIRY_GRACE_S,
                    "observed_identity": ident,
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_deadline_expired")
            raise error
        lower = float(req_epoch) - _START_CLOCK_SKEW_S
        upper = claim_deadline_f + _START_CLOCK_SKEW_S
        if float(started_epoch) < lower:
            error = OwnershipMismatchError(
                f"观测服务器的 started 时间早于本次启动请求（超出允许时钟偏差），拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={
                    "observed_identity": ident,
                    "start_requested_at": req_epoch,
                    "start_requested_iso": server.get("start_requested_iso"),
                    "claim_deadline_epoch": claim_deadline_f,
                    "claim_deadline_iso": server.get("claim_deadline_iso"),
                    "started_epoch": started_epoch,
                    "lower_bound_epoch": lower,
                    "upper_bound_epoch": upper,
                    "clock_skew_seconds": _START_CLOCK_SKEW_S,
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_stale_instance")
            raise error
        if float(started_epoch) > upper:
            error = OwnershipMismatchError(
                f"观测服务器的 started 时间晚于原始认领截止时间（超出允许时钟偏差），不属于本次启动请求；拒绝认领；{_MANUAL_VERIFY_HINT}",
                details={
                    "observed_identity": ident,
                    "start_requested_at": req_epoch,
                    "claim_deadline_epoch": claim_deadline_f,
                    "started_epoch": started_epoch,
                    "lower_bound_epoch": lower,
                    "upper_bound_epoch": upper,
                    "clock_skew_seconds": _START_CLOCK_SKEW_S,
                    "ambiguous": bool(ambiguous),
                    "manual_verification_required": True,
                },
            )
            self._mark_ownership_alert(job, error, event="ownership_claim_late_instance")
            raise error
        self._require_launch_receipt(job, user.username, ident.get("instance_id"))
        return ident

    def _apply_ownership_claim(
        self,
        job: dict[str, Any],
        username: str,
        identity: Mapping[str, Any],
        evidence: str,
    ) -> None:
        server = job.setdefault("server", {})
        self._require_launch_receipt(job, username, identity.get("instance_id"))
        server["ownership_status"] = "verified"
        ownership = server.setdefault("ownership", {})
        now_iso = utc_now_iso()
        ownership.update(
            {
                "request_id": server["request_id"],
                "provider_origin": self.hub.hub_api_base,
                "acquired": True,
                "acquiring": False,
                "pre_start_idle": True,
                "acquired_at": ownership.get("acquired_at") or now_iso,
                "verified_at": now_iso,
                "evidence": evidence,
                "account": username,
                "server_key": "",
                "identity": dict(identity),
            }
        )
        server["account"] = username
        server["started_at"] = identity.get("started")
        server["url"] = identity.get("url")
        server["identity"] = dict(identity)
        job["username"] = username
        launch_id = server.get("launch_id")
        if launch_id:
            self._update_launch_entry(
                job,
                str(launch_id),
                {
                    "server_started_at": identity.get("started"),
                    "observed_account": username,
                    "provider_origin": self.hub.hub_api_base,
                    "observed_identity": dict(identity),
                },
            )

    def _update_launch_entry(self, job: dict[str, Any], launch_id: str, fields: Mapping[str, Any]) -> None:
        try:
            raw = job.get("launch_ledger")
            if not isinstance(raw, dict):
                return
            launches = raw.get("launches")
            if not isinstance(launches, list):
                return
            for entry in launches:
                if isinstance(entry, dict) and entry.get("launch_id") == launch_id:
                    entry.update(fields)
                    now_iso = utc_now_iso()
                    entry["updated_at"] = now_iso
                    raw["updated_at"] = now_iso
                    return
        except Exception:
            pass

    def _make_server_client(
        self, job: dict[str, Any], cfg: AupConfig, username: str, *, guard: bool = True
    ) -> JupyterServerClient:
        guard_fn = None
        if guard:
            def _guard() -> None:
                self._verify_owned_instance(job, cfg, username, purpose="remote")

            guard_fn = _guard
        return JupyterServerClient(
            cfg,
            username,
            self.transport,
            hub=self._hub_for(cfg),
            redactor=self.redactor,
            guard=guard_fn,
        )

    # -- per-task launch budget ledger --------------------------------------
    @staticmethod
    def _new_ledger(max_credits: float | int) -> dict[str, Any]:
        now_iso = utc_now_iso()
        return {
            "schema_version": _LEDGER_SCHEMA_VERSION,
            "max_credits": max_credits,
            "launches": [],
            "created_at": now_iso,
            "updated_at": now_iso,
            "policy": "verified_settlement_actual_cost_else_full_estimated_upper_bound",
            "billing_rule": _BILLING_RULE,
            "money_precision": 6,
            "money_rounding": "ROUND_HALF_UP",
        }

    @staticmethod
    def _opt_int(value: Any) -> int | None:
        if type(value) is int:
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        if type(value) is float and math.isfinite(value) and value.is_integer():
            return int(value)
        return None

    @staticmethod
    def _identities_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
        for key in ("account", "server_key"):
            if left.get(key) != right.get(key):
                return False
        if left.get("instance_id") != right.get("instance_id"):
            return False
        if left.get("url") != right.get("url"):
            return False
        le = left.get("started_epoch")
        re_ = right.get("started_epoch")
        if not _num(le) or not _num(re_):
            return False
        return abs(float(le) - float(re_)) <= 1e-3

    def _settlement_evidence_valid(
        self, job: Mapping[str, Any], entry: Mapping[str, Any], actual: Any, evidence: Any
    ) -> bool:
        if not _num(actual) or actual < 0:
            return False
        est = entry.get("estimated_upper_bound")
        if not _num(est) or est <= 0 or float(actual) > float(est) + _MONEY_EPS:
            return False
        if not isinstance(evidence, Mapping):
            return False
        if evidence.get("verified") is not True:
            return False
        if evidence.get("evidence_version") != 3:
            return False
        source, mode = _normalize_settlement_source(evidence.get("source"))
        if not source or evidence.get("verification_mode") != mode:
            return False
        if _valid_settlement_reference(evidence.get("reference")) is None:
            return False
        ev_cost = evidence.get("actual_cost")
        if not _num(ev_cost) or ev_cost < 0 or not _money_equal(ev_cost, actual):
            return False
        if evidence.get("job_id") != job.get("job_id"):
            return False
        if evidence.get("launch_id") != entry.get("launch_id"):
            return False
        obs_identity = entry.get("observed_identity")
        obs_account = entry.get("observed_account")
        if not isinstance(obs_identity, Mapping) or not isinstance(obs_account, str) or not obs_account.strip():
            return False
        norm_entry, entry_issues = self._normalize_recorded_identity(obs_identity, obs_account)
        if entry_issues or norm_entry is None or norm_entry.get("started_epoch") is None:
            return False
        if entry.get("server_started_at") is not None:
            started_epoch = epoch_from_iso(entry.get("server_started_at"))
            if started_epoch is None or abs(float(started_epoch) - float(norm_entry["started_epoch"])) > 1e-3:
                return False
        ev_identity = evidence.get("instance_identity")
        if not isinstance(ev_identity, Mapping):
            return False
        norm_ev, ev_issues = self._normalize_recorded_identity(ev_identity, obs_account)
        if ev_issues or norm_ev is None or norm_ev.get("started_epoch") is None:
            return False
        if not self._identities_equal(norm_entry, norm_ev):
            return False
        stop = evidence.get("stop_confirmation")
        if not isinstance(stop, Mapping) or stop.get("confirmed") is not True:
            return False
        stop_at = stop.get("stop_confirmed_at")
        entry_stop = entry.get("stop_confirmed_at")
        if not isinstance(stop_at, str) or epoch_from_iso(stop_at) is None:
            return False
        if not isinstance(entry_stop, str) or epoch_from_iso(entry_stop) is None:
            return False
        if stop_at != entry_stop:
            return False
        block, _ = self._find_launch_server_record(job, entry.get("launch_id"))
        if (not block or block.get("stopped") is not True or block.get("stop_confirmed_at") != stop_at
                or stop.get("method") != "provider_release" or block.get("stop_alert")
                or block.get("stop_confirmed_via") != "provider_release"):
            return False
        receipt = self._verified_invoice(job, entry, block, actual, source, evidence["reference"])
        return receipt is not None and evidence.get("provider_evidence") == asdict(receipt)

    def _ledger_entry_commitment(
        self, job: Mapping[str, Any], entry: Mapping[str, Any]
    ) -> tuple[float, str, str | None]:
        est = entry.get("estimated_upper_bound")
        if not _num(est) or est <= 0:
            raise ValueError("estimated_upper_bound 非法")
        est_f = float(est)
        status = entry.get("settlement_status", "unsettled")
        if status == "settled":
            actual = entry.get("actual_cost")
            if actual is None:
                actual = entry.get("verified_actual_cost")
            evidence = entry.get("settlement_evidence")
            if self._settlement_evidence_valid(job, entry, actual, evidence):
                return _money_round(actual), "settled", None
            return est_f, "unsettled", "settlement_evidence_insufficient"
        if status == "not_created":
            if confirmed_rejection(job, entry):
                return 0.0, "not_created", None
            return est_f, "unsettled", "release_evidence_insufficient"
        if status == "unsettled":
            return est_f, "unsettled", None
        return est_f, "unsettled", "unknown_settlement_status"

    def _summarize_ledger(self, job: dict[str, Any]) -> dict[str, Any]:
        max_credits = job.get("max_credits")
        if not _num(max_credits) or max_credits <= 0:
            raise ValueError("任务 max_credits 非法")
        raw = job.get("launch_ledger")
        if not isinstance(raw, Mapping):
            raise ValueError("缺少 launch_ledger 账本")
        if raw.get("schema_version") != _LEDGER_SCHEMA_VERSION:
            raise ValueError("launch_ledger schema_version 不受支持")
        ledger_max = raw.get("max_credits")
        if not _num(ledger_max) or not _money_equal(ledger_max, max_credits):
            raise ValueError("launch_ledger 的 max_credits 与任务不一致")
        launches = raw.get("launches")
        if not isinstance(launches, list):
            raise ValueError("launch_ledger.launches 必须是列表")
        if raw.get("billing_rule") is not None and raw.get("billing_rule") != _BILLING_RULE:
            raise ValueError("launch_ledger 的 billing_rule 不受支持")

        config_snapshot = job.get("config_snapshot")
        snap_cloud = config_snapshot.get("cloud") if isinstance(config_snapshot, Mapping) else None
        snap_runtime = snap_gpu_count = None
        snap_gpu_selection = snap_resource_type = None
        if launches:
            if not isinstance(snap_cloud, Mapping):
                raise ValueError("缺少 config_snapshot.cloud，无法校验历史冻结计费参数")
            snap_runtime = snap_cloud.get("runtime_minutes")
            snap_gpu_count = snap_cloud.get("gpu_count")
            snap_gpu_selection = snap_cloud.get("gpu_selection")
            snap_resource_type = snap_cloud.get("resource_type")
            if type(snap_runtime) is not int or snap_runtime <= 0:
                raise ValueError("config_snapshot.cloud.runtime_minutes 非法")
            if type(snap_gpu_count) is not int or not (1 <= snap_gpu_count <= 8):
                raise ValueError("config_snapshot.cloud.gpu_count 非法")
            if not isinstance(snap_gpu_selection, str) or not snap_gpu_selection.strip():
                raise ValueError("config_snapshot.cloud.gpu_selection 非法")
            if not isinstance(snap_resource_type, str) or not snap_resource_type.strip():
                raise ValueError("config_snapshot.cloud.resource_type 非法")

        seen: set[str] = set()
        entries: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        settled_total = 0.0
        unsettled_total = 0.0
        committed_total = 0.0
        raw_entries_by_id: dict[str, dict[str, Any]] = {}
        ledger_ids: list[str] = []
        for idx, entry in enumerate(launches):
            if not isinstance(entry, Mapping):
                raise ValueError(f"launch_ledger.launches[{idx}] 不是对象")
            launch_id = entry.get("launch_id")
            expected_launch_id = f"L{idx + 1}"
            if not isinstance(launch_id, str) or not launch_id.strip():
                raise ValueError(f"launch_ledger.launches[{idx}] 缺少 launch_id")
            if launch_id != expected_launch_id:
                raise ValueError(
                    f"launch_ledger 启动序号不连续或 launch_id 与尝试序号不一致: 期望 {expected_launch_id}，实际 {launch_id}"
                )
            if launch_id in seen:
                raise ValueError(f"launch_ledger 中 launch_id 重复: {launch_id}")
            seen.add(launch_id)
            ledger_ids.append(launch_id)
            attempt_number = entry.get("attempt_number")
            if type(attempt_number) is not int or attempt_number != idx + 1:
                raise ValueError(f"launch_ledger {launch_id} 的 attempt_number 非法或与顺序不一致")

            runtime = entry.get("runtime_minutes")
            if type(runtime) is not int or runtime <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 runtime_minutes 必须是正整数")
            rate = entry.get("rate_per_minute")
            if not _num(rate) or rate <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 rate_per_minute 非法")
            gpu_count = entry.get("gpu_count")
            if type(gpu_count) is not int or not (1 <= gpu_count <= 8):
                raise ValueError(f"launch_ledger {launch_id} 的 gpu_count 非法")
            resource_type = entry.get("resource_type")
            gpu_selection = entry.get("gpu_selection")
            if not isinstance(resource_type, str) or not resource_type.strip():
                raise ValueError(f"launch_ledger {launch_id} 的 resource_type 非法")
            if not isinstance(gpu_selection, str) or not gpu_selection.strip():
                raise ValueError(f"launch_ledger {launch_id} 的 gpu_selection 非法")
            if entry.get("billing_rule") != _BILLING_RULE:
                raise ValueError(f"launch_ledger {launch_id} 的 billing_rule 非法")
            if entry.get("money_precision") != 6 or entry.get("money_rounding") != "ROUND_HALF_UP":
                raise ValueError(f"launch_ledger {launch_id} 的金额精度/取整规则字段非法")
            try:
                billable_expected = _billable_gpu_count(gpu_count)
            except ValueError as exc:
                raise ValueError(f"launch_ledger {launch_id} 的计费 GPU 参数非法: {exc}") from exc
            billable_stored = entry.get("billable_gpu_count")
            if type(billable_stored) is not int or billable_stored != billable_expected:
                raise ValueError(f"launch_ledger {launch_id} 的 billable_gpu_count 非法或与计费规则不一致")
            if launches:
                assert snap_runtime is not None and snap_gpu_count is not None
                if runtime != snap_runtime:
                    raise ValueError(f"launch_ledger {launch_id} 的 runtime_minutes 与冻结配置不一致")
                if gpu_count != snap_gpu_count:
                    raise ValueError(f"launch_ledger {launch_id} 的 gpu_count 与冻结配置不一致")
                if gpu_selection != snap_gpu_selection or resource_type != snap_resource_type:
                    raise ValueError(f"launch_ledger {launch_id} 的 GPU/资源类型与冻结配置不一致")

            if not _num(entry.get("estimated_upper_bound")) or entry["estimated_upper_bound"] <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 estimated_upper_bound 非法")
            if not _num(entry.get("estimated_cost")) or entry["estimated_cost"] <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 estimated_cost 非法")
            try:
                computed_est = _compute_estimated_upper_bound(rate, runtime, billable_expected)
            except ValueError as exc:
                raise ValueError(f"launch_ledger {launch_id} 的预估上界无法按历史冻结费率重算: {exc}") from exc
            if not _money_equal(entry["estimated_upper_bound"], entry["estimated_cost"]):
                raise ValueError(f"launch_ledger {launch_id} 的 estimated_upper_bound 与 estimated_cost 不一致")
            if not _money_equal(entry["estimated_upper_bound"], computed_est):
                raise ValueError(
                    f"launch_ledger {launch_id} 的 estimated_upper_bound 与冻结费率/运行时长/GPU 数量重算结果不一致"
                )

            start_requested_at = entry.get("start_requested_at")
            if not _num(start_requested_at) or start_requested_at <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 start_requested_at 非法")
            if entry.get("start_requested_iso") is not None:
                start_iso_epoch = epoch_from_iso(entry.get("start_requested_iso"))
                if start_iso_epoch is None or abs(start_iso_epoch - float(start_requested_at)) > 1.0:
                    raise ValueError(f"launch_ledger {launch_id} 的 start_requested_iso 与 epoch 不一致")
            claim_deadline = entry.get("claim_deadline_epoch")
            claim_window = entry.get("claim_window_seconds")
            if not _num(claim_window) or claim_window <= 0:
                raise ValueError(f"launch_ledger {launch_id} 的 claim_window_seconds 非法")
            if not _num(claim_deadline) or float(claim_deadline) <= float(start_requested_at):
                raise ValueError(f"launch_ledger {launch_id} 的 claim_deadline_epoch 非法")
            if abs(float(claim_deadline) - (float(start_requested_at) + float(claim_window))) > 0.05:
                raise ValueError(f"launch_ledger {launch_id} 的 claim_deadline_epoch 与启动请求时间/窗口不一致")
            claim_iso_epoch = epoch_from_iso(entry.get("claim_deadline_iso"))
            if claim_iso_epoch is None or abs(claim_iso_epoch - float(claim_deadline)) > 1.0:
                raise ValueError(f"launch_ledger {launch_id} 的 claim_deadline_iso 与 epoch 不一致")

            status = entry.get("settlement_status")
            if status not in ("unsettled", "settled", "not_created"):
                raise ValueError(f"launch_ledger {launch_id} 的 settlement_status 非法")
            outcome = entry.get("outcome")
            if outcome not in ("pending", "accepted", "ambiguous", "rejected"):
                raise ValueError(f"launch_ledger {launch_id} 的 outcome 非法")
            status_code = entry.get("start_response_status")
            if status_code is not None and (type(status_code) is not int or not (100 <= status_code <= 599)):
                raise ValueError(f"launch_ledger {launch_id} 的 start_response_status 非法")
            if entry.get("rejection_confirmed") is True and outcome != "rejected":
                raise ValueError(f"launch_ledger {launch_id} 的拒绝确认字段与 outcome 矛盾")
            if outcome == "rejected":
                if entry.get("rejection_confirmed") is not True:
                    raise ValueError(f"launch_ledger {launch_id} 标记 rejected 但缺少 rejection_confirmed")
                if not (type(status_code) is int and 400 <= status_code < 500):
                    raise ValueError(f"launch_ledger {launch_id} 的 rejected 记录格式不符")
                if status != "not_created":
                    raise ValueError(f"launch_ledger {launch_id} 已确认拒绝但 settlement_status 不是 not_created")
            elif status == "not_created":
                raise ValueError(f"launch_ledger {launch_id} 的 not_created 与 outcome 矛盾")

            actual_cost = entry.get("actual_cost")
            verified_actual = entry.get("verified_actual_cost")
            for field_name, field_val in (("actual_cost", actual_cost), ("verified_actual_cost", verified_actual)):
                if field_val is not None and (not _num(field_val) or field_val < 0):
                    raise ValueError(f"launch_ledger {launch_id} 的 {field_name} 非法（必须为非负有限数字）")
            if actual_cost is not None and verified_actual is not None and not _money_equal(actual_cost, verified_actual):
                raise ValueError(f"launch_ledger {launch_id} 的 actual_cost 与 verified_actual_cost 不一致")
            if status != "settled" and (actual_cost is not None or verified_actual is not None):
                raise ValueError(f"launch_ledger {launch_id} 非 settled 状态不应包含实际费用")
            settled_at = entry.get("settled_at")
            if settled_at is not None:
                if not isinstance(settled_at, str) or epoch_from_iso(settled_at) is None:
                    raise ValueError(f"launch_ledger {launch_id} 的 settled_at 非法")
            evidence = entry.get("settlement_evidence")
            if evidence is not None and not isinstance(evidence, Mapping):
                raise ValueError(f"launch_ledger {launch_id} 的 settlement_evidence 必须是对象或 null")
            if status != "settled" and evidence is not None:
                raise ValueError(f"launch_ledger {launch_id} 非 settled 状态不应包含结算证据")
            delta = entry.get("observed_balance_delta")
            if delta is not None and not _num(delta):
                raise ValueError(f"launch_ledger {launch_id} 的 observed_balance_delta 非法")
            for time_field in ("stop_confirmed_at", "server_started_at"):
                time_val = entry.get(time_field)
                if time_val is not None and (not isinstance(time_val, str) or epoch_from_iso(time_val) is None):
                    raise ValueError(f"launch_ledger {launch_id} 的 {time_field} 非法")
            observed_identity = entry.get("observed_identity")
            observed_account = entry.get("observed_account")
            if observed_identity is not None and not isinstance(observed_identity, Mapping):
                raise ValueError(f"launch_ledger {launch_id} 的 observed_identity 必须是对象或 null")
            if observed_account is not None and (not isinstance(observed_account, str) or not observed_account.strip()):
                raise ValueError(f"launch_ledger {launch_id} 的 observed_account 非法")
            if (observed_identity is None) != (observed_account is None):
                raise ValueError(f"launch_ledger {launch_id} 的 observed_identity 与 observed_account 必须成对出现")
            if observed_identity is not None:
                _norm_obs, obs_issues = self._normalize_recorded_identity(observed_identity, observed_account)
                if obs_issues:
                    raise ValueError(f"launch_ledger {launch_id} 的 observed_identity 非法: {obs_issues}")

            amount, effective_status, warning = self._ledger_entry_commitment(job, entry)
            if warning is not None:
                warnings.append({"launch_id": launch_id, "warning": warning})
            if effective_status == "settled":
                settled_total += amount
            elif effective_status == "unsettled":
                unsettled_total += amount
            committed_total += amount
            effective_actual = entry.get("actual_cost")
            if effective_actual is None:
                effective_actual = entry.get("verified_actual_cost")
            raw_entries_by_id[launch_id] = dict(entry)
            entries.append(
                {
                    "launch_id": launch_id,
                    "attempt_number": attempt_number,
                    "outcome": outcome,
                    "estimated_upper_bound": float(entry["estimated_upper_bound"]),
                    "estimated_cost": float(entry["estimated_cost"]),
                    "runtime_minutes": runtime,
                    "rate_per_minute": rate,
                    "gpu_count": gpu_count,
                    "billable_gpu_count": billable_stored,
                    "gpu_selection": gpu_selection,
                    "resource_type": resource_type,
                    "billing_rule": _BILLING_RULE,
                    "recorded_status": status,
                    "settlement_status": effective_status,
                    "effective_status": effective_status,
                    "rejection_verified": effective_status == "not_created",
                    "commitment": float(amount),
                    "actual_cost": float(effective_actual) if effective_status == "settled" and _num(effective_actual) else None,
                    "settlement_evidence": entry.get("settlement_evidence") if effective_status == "settled" else None,
                    "warning": warning,
                    "start_requested_iso": entry.get("start_requested_iso"),
                    "claim_deadline_iso": entry.get("claim_deadline_iso"),
                    "server_started_at": entry.get("server_started_at"),
                    "stop_confirmed_at": entry.get("stop_confirmed_at"),
                    "observed_balance_delta_reference_only": entry.get("observed_balance_delta"),
                }
            )

        # ---- cross-check ledger with server/server_history/quota evidence ----
        server = job.get("server")
        if server is None:
            server = {}
        if not isinstance(server, Mapping):
            raise ValueError("任务 server 记录必须是对象")
        history = job.get("server_history")
        if history is None:
            history = []
        if not isinstance(history, list):
            raise ValueError("任务 server_history 必须是列表")
        server_blocks: list[tuple[Mapping[str, Any], str]] = []
        if server:
            server_blocks.append((server, "server"))
        for h_idx, h_block in enumerate(history):
            if not isinstance(h_block, Mapping):
                raise ValueError(f"server_history[{h_idx}] 不是对象")
            server_blocks.append((h_block, f"server_history[{h_idx}]"))
        block_ids: list[str] = []
        for block, label in server_blocks:
            launch_id = block.get("launch_id")
            if not isinstance(launch_id, str) or not launch_id.strip():
                raise ValueError(f"{label} 缺少 launch_id")
            if launch_id not in raw_entries_by_id:
                raise ValueError(f"{label} 引用了账本中不存在的 launch_id: {launch_id}")
            if launch_id in block_ids:
                raise ValueError(f"多个服务器记录块引用了同一 launch_id: {launch_id}")
            block_ids.append(launch_id)
            entry = raw_entries_by_id[launch_id]
            if not _num(block.get("estimated_cost")) or not _money_equal(block.get("estimated_cost"), entry["estimated_upper_bound"]):
                raise ValueError(f"{label} 的 estimated_cost 与账本 {launch_id} 不一致")
            if not _num(block.get("rate_per_minute")) or not _money_equal(block.get("rate_per_minute"), entry["rate_per_minute"]):
                raise ValueError(f"{label} 的 rate_per_minute 与账本 {launch_id} 不一致")
            if "start_requested_at" in block and block.get("start_requested_at") is not None:
                if not _num(block.get("start_requested_at")) or abs(float(block["start_requested_at"]) - float(entry["start_requested_at"])) > 0.05:
                    raise ValueError(f"{label} 的 start_requested_at 与账本 {launch_id} 不一致")
            if "claim_deadline_epoch" in block and block.get("claim_deadline_epoch") is not None:
                if not _num(block.get("claim_deadline_epoch")) or abs(float(block["claim_deadline_epoch"]) - float(entry["claim_deadline_epoch"])) > 0.05:
                    raise ValueError(f"{label} 的 claim_deadline_epoch 与账本 {launch_id} 不一致")
            options = block.get("options")
            if not isinstance(options, Mapping):
                raise ValueError(f"{label} 的 options 必须是对象")
            if str(options.get("resource_type")) != entry["resource_type"]:
                raise ValueError(f"{label} 的 resource_type 与账本 {launch_id} 不一致")
            if str(options.get("gpu_selection")) != entry["gpu_selection"]:
                raise ValueError(f"{label} 的 gpu_selection 与账本 {launch_id} 不一致")
            if self._opt_int(options.get("gpu_count")) != entry["gpu_count"]:
                raise ValueError(f"{label} 的 gpu_count 与账本 {launch_id} 不一致")
            if self._opt_int(options.get("runtime_minutes")) != entry["runtime_minutes"]:
                raise ValueError(f"{label} 的 runtime_minutes 与账本 {launch_id} 不一致")
            ownership = block.get("ownership")
            if ownership is None:
                ownership = {}
            if not isinstance(ownership, Mapping):
                raise ValueError(f"{label} 的 ownership 必须是对象")
            acquired = ownership.get("acquired") is True
            if acquired:
                account = ownership.get("account")
                if not isinstance(account, str) or not account.strip():
                    raise ValueError(f"{label} 已认领但缺少 ownership.account")
                if block.get("account") is not None and block.get("account") != account:
                    raise ValueError(f"{label} 的 account 与 ownership.account 不一致")
                if entry.get("observed_account") != account or not isinstance(entry.get("observed_identity"), Mapping):
                    raise ValueError(f"账本 {launch_id} 缺少与已认领服务器记录对应的实例身份绑定")
                ident = ownership.get("identity")
                norm_block_ident, block_issues = self._normalize_recorded_identity(ident, account)
                if block_issues or norm_block_ident is None or norm_block_ident.get("started_epoch") is None:
                    raise ValueError(f"{label} 的 ownership.identity 非法: {block_issues}")
                if block.get("identity") is not None:
                    if not isinstance(block.get("identity"), Mapping):
                        raise ValueError(f"{label} 的 identity 必须是对象")
                    norm_server_ident, server_issues = self._normalize_recorded_identity(block.get("identity"), account)
                    if server_issues or norm_server_ident is None or not self._identities_equal(norm_block_ident, norm_server_ident):
                        raise ValueError(f"{label} 的 identity 与 ownership.identity 不一致")
                norm_entry_ident, entry_ident_issues = self._normalize_recorded_identity(
                    entry.get("observed_identity"), account
                )
                if entry_ident_issues or norm_entry_ident is None or norm_entry_ident.get("started_epoch") is None:
                    raise ValueError(f"账本 {launch_id} 的 observed_identity 非法: {entry_ident_issues}")
                if not self._identities_equal(norm_block_ident, norm_entry_ident):
                    raise ValueError(f"{label} 的实例身份与账本 {launch_id} 的 observed_identity 不一致")
                if block.get("started_at") is not None:
                    block_started_epoch = epoch_from_iso(block.get("started_at"))
                    if block_started_epoch is None or abs(block_started_epoch - float(norm_block_ident["started_epoch"])) > 1e-3:
                        raise ValueError(f"{label} 的 started_at 与 ownership.identity 不一致")
                if block.get("url") is not None and block.get("url") != norm_block_ident.get("url"):
                    raise ValueError(f"{label} 的 url 与 ownership.identity 不一致")
            else:
                if entry.get("observed_identity") is not None or entry.get("observed_account") is not None:
                    raise ValueError(f"账本 {launch_id} 记录了实例身份，但 {label} 未标记 ownership.acquired")
                if ownership.get("identity") is not None:
                    raise ValueError(f"{label} 未认领却带有 ownership.identity")

        quota = job.get("quota")
        if quota is not None and not isinstance(quota, Mapping):
            raise ValueError("任务 quota 记录必须是对象")
        ledger_id_set = set(ledger_ids)
        if set(block_ids) != ledger_id_set:
            raise ValueError(
                f"账本启动记录与服务器历史记录不一致: ledger={ledger_ids}, server_blocks={block_ids}"
            )
        history_ids = [
            str(h_block.get("launch_id"))
            for h_block in history
            if isinstance(h_block, Mapping)
        ]
        if server:
            if not ledger_ids or str(server.get("launch_id")) != ledger_ids[-1]:
                raise ValueError(
                    f"当前 server.launch_id ({server.get('launch_id')}) 与账本最后一次启动 ({ledger_ids[-1] if ledger_ids else None}) 不一致"
                )
            if history_ids != ledger_ids[:-1]:
                raise ValueError(
                    f"server_history 关联的启动记录与账本不一致: history={history_ids}, expected={ledger_ids[:-1]}"
                )
        else:
            if history_ids != ledger_ids:
                raise ValueError(
                    f"server_history 关联的启动记录与账本不一致: history={history_ids}, ledger={ledger_ids}"
                )
        if not ledger_ids:
            historical_evidence: list[str] = []
            if block_ids or history_ids:
                historical_evidence.append("server_records")
            if isinstance(job.get("attempts"), list) and job.get("attempts"):
                historical_evidence.append("attempts")
            remote_job = job.get("remote")
            if isinstance(remote_job, Mapping) and (remote_job.get("dir") or remote_job.get("files")):
                historical_evidence.append("remote")
            kernel_job = job.get("kernel")
            if isinstance(kernel_job, Mapping) and (kernel_job.get("id") or kernel_job.get("released")):
                historical_evidence.append("kernel")
            if (isinstance(quota, Mapping) and quota.get("estimated_upper_bound") not in (None, 0, 0.0)):
                historical_evidence.append("quota_estimated")
            if (isinstance(quota, Mapping) and quota.get("before") is not None and quota.get("before_history")):
                historical_evidence.append("before_history")
            if historical_evidence:
                raise ValueError(
                    "账本为空但任务存在历史启动证据，拒绝把历史启动记录清空为从未启动: "
                    + ",".join(historical_evidence)
                )

        before_history = (quota or {}).get("before_history") if isinstance(quota, Mapping) else None
        if before_history is None:
            before_history = []
        if not isinstance(before_history, list):
            raise ValueError("quota.before_history 必须是列表")
        before_ids: list[str] = []
        for b_idx, b_item in enumerate(before_history):
            if not isinstance(b_item, Mapping):
                raise ValueError(f"quota.before_history[{b_idx}] 不是对象")
            b_lid = b_item.get("launch_id")
            if not isinstance(b_lid, str) or b_lid not in raw_entries_by_id:
                raise ValueError(f"quota.before_history[{b_idx}] 引用了账本中不存在的 launch_id: {b_lid}")
            if b_lid in before_ids:
                raise ValueError(f"quota.before_history 中 launch_id 重复: {b_lid}")
            before_ids.append(b_lid)
            b_entry = raw_entries_by_id[b_lid]
            if not _num(b_item.get("estimated_upper_bound")) or not _money_equal(b_item.get("estimated_upper_bound"), b_entry["estimated_upper_bound"]):
                raise ValueError(f"quota.before_history[{b_idx}] 的启动前预估上界与账本 {b_lid} 不一致")
            if not _num(b_item.get("rate_per_minute")) or not _money_equal(b_item.get("rate_per_minute"), b_entry["rate_per_minute"]):
                raise ValueError(f"quota.before_history[{b_idx}] 的历史费率与账本 {b_lid} 不一致")
            if type(b_item.get("runtime_minutes")) is not int or b_item.get("runtime_minutes") != b_entry["runtime_minutes"]:
                raise ValueError(f"quota.before_history[{b_idx}] 的 runtime_minutes 与账本 {b_lid} 不一致")
            if type(b_item.get("gpu_count")) is not int or b_item.get("gpu_count") != b_entry["gpu_count"]:
                raise ValueError(f"quota.before_history[{b_idx}] 的 gpu_count 与账本 {b_lid} 不一致")
            if "before" in b_item and b_item.get("before") is not None and not _num(b_item.get("before")):
                raise ValueError(f"quota.before_history[{b_idx}] 的 before 金额非法")
            if "at" in b_item and b_item.get("at") is not None and epoch_from_iso(b_item.get("at")) is None:
                raise ValueError(f"quota.before_history[{b_idx}] 的 at 时间非法")
        if before_ids != ledger_ids:
            raise ValueError(
                f"账本启动记录与 quota.before_history 不一致: ledger={ledger_ids}, before_history={before_ids}"
            )

        expected_est_sum = _money_round(sum(float(raw_entries_by_id[lid]["estimated_upper_bound"]) for lid in ledger_ids)) if ledger_ids else 0.0
        if isinstance(quota, Mapping):
            quota_total = quota.get("total_estimated_upper_bound")
            if ledger_ids:
                if not _num(quota_total) or not _money_equal(quota_total, expected_est_sum):
                    raise ValueError("quota.total_estimated_upper_bound 与账本各次预估上界之和不一致")
                quota_last = quota.get("estimated_upper_bound")
                last_est = float(raw_entries_by_id[ledger_ids[-1]]["estimated_upper_bound"])
                if not _num(quota_last) or not _money_equal(quota_last, last_est):
                    raise ValueError("quota.estimated_upper_bound 与账本最后一次预估上界不一致")
            else:
                if quota_total is not None and (not _num(quota_total) or not _money_equal(quota_total, 0)):
                    raise ValueError("空账本的 quota.total_estimated_upper_bound 必须为 0 或空")
                if quota.get("estimated_upper_bound") is not None and not _num(quota.get("estimated_upper_bound")):
                    raise ValueError("quota.estimated_upper_bound 非法")
        elif ledger_ids:
            raise ValueError("缺少 quota 记录，无法确认历史预算占用")

        return {
            "schema_version": _LEDGER_SCHEMA_VERSION,
            "max_credits": float(max_credits) if isinstance(max_credits, float) else max_credits,
            "launch_count": len(entries),
            "launches": entries,
            "settled_actual_total": _money_round(settled_total),
            "unsettled_upper_bound_total": _money_round(unsettled_total),
            "committed_total": _money_round(committed_total),
            "remaining_budget": _money_round(float(max_credits) - committed_total),
            "warnings": warnings,
            "balance_difference_policy": "reference_only_never_used_for_budget_release",
            "billing_rule": _BILLING_RULE,
            "money_precision": 6,
            "money_rounding": "ROUND_HALF_UP",
        }

    def _require_ledger_summary(self, job: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._summarize_ledger(job)
        except BudgetExceededError:
            raise
        except Exception as exc:
            raise BudgetExceededError(
                "预算账本缺失、损坏或与历史启动/服务器证据不一致，无法确认累计积分占用，拒绝启动",
                details={
                    "reasons": ["BUDGET_EXCEEDED", "BUDGET_LEDGER_INVALID"],
                    "ledger_error": _short_error(exc, self.redactor),
                },
            ) from exc

    def _ledger_summary_for_output(self, job: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._summarize_ledger(job)
        except Exception as exc:
            return {
                "schema_version": _LEDGER_SCHEMA_VERSION,
                "error": {
                    "code": "BUDGET_LEDGER_INVALID",
                    "message": _short_error(exc, self.redactor),
                },
            }

    @staticmethod
    def _ledger_audit_estimated_total(job: dict[str, Any]) -> float:
        raw = job.get("launch_ledger")
        total = 0.0
        if isinstance(raw, Mapping):
            launches = raw.get("launches")
            if isinstance(launches, list):
                for entry in launches:
                    if isinstance(entry, Mapping):
                        est = entry.get("estimated_upper_bound", entry.get("estimated_cost"))
                        if _num(est):
                            total += float(est)
        return _money_round(total)

    def _next_launch_id(self, job: dict[str, Any]) -> str:
        raw = job.get("launch_ledger")
        max_n = 0
        if isinstance(raw, Mapping):
            launches = raw.get("launches")
            if isinstance(launches, list):
                for entry in launches:
                    if isinstance(entry, Mapping):
                        lid = entry.get("launch_id")
                        if isinstance(lid, str):
                            m = re.fullmatch(r"L(\d+)", lid)
                            if m:
                                max_n = max(max_n, int(m.group(1)))
                        num = entry.get("attempt_number")
                        if type(num) is int:
                            max_n = max(max_n, num)
        return f"L{max_n + 1}"

    # -- local job helpers ---------------------------------------------------
    def _hub_for(self, cfg: AupConfig) -> HubClient:
        return HubClient(cfg, self.transport, self.redactor)

    def _new_job(
        self,
        *,
        job_type: str,
        input_info: dict[str, Any] | None,
        rows: list[dict[str, Any]],
        cfg: AupConfig,
        max_credits: float | int,
        options: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        if job_id is not None:
            job_id = validate_job_id(job_id)
            if self.store.job_exists(job_id) or self.store.job_dir(job_id).exists():
                raise JobStateError("任务目录已存在，拒绝覆盖", details={"job_id": job_id})
        else:
            job_id = ""
            for _ in range(10):
                candidate = self._job_id_factory()
                try:
                    validate_job_id(candidate)
                except Exception:
                    continue
                if not self.store.job_exists(candidate):
                    job_id = candidate
                    break
            if not job_id:
                raise JobStateError("无法生成不冲突的 job_id")
        now_iso = utc_now_iso()
        job: dict[str, Any] = {
            "schema_version": 1,
            "job_id": job_id,
            "job_type": job_type,
            "module_version": MODULE_VERSION,
            "worker_version": WORKER_VERSION,
            "created_at": now_iso,
            "updated_at": now_iso,
            "state": STATE_CREATED,
            "input_path": input_info["path"] if input_info else None,
            "input_sha256": input_info["sha256"] if input_info else None,
            "request_count": len(rows),
            "workload_fingerprint": workload_fingerprint(rows, cfg) if rows else None,
            "max_credits": max_credits,
            "config_snapshot": config_snapshot(cfg),
            "options": {
                "allow_model_download": bool((options or {}).get("allow_model_download", False)),
                "allow_dependency_install": bool((options or {}).get("allow_dependency_install", False)),
            },
            "quota": {
                "before": None,
                "after": None,
                "observed_debit": None,
                "rate_initial": None,
                "rate_confirmed": None,
                "estimated_upper_bound": None,
                "total_estimated_upper_bound": 0,
            },
            "launch_ledger": self._new_ledger(max_credits),
            "persistence_errors": [],
            "server": {},
            "server_history": [],
            "kernel": {},
            "remote": {},
            "attempts": [],
            "next_attempt_number": 1,
            "results": {
                "stats": {
                    "total": len(rows),
                    "ok": 0,
                    "error": 0,
                    "pending": len(rows),
                    "unresolved": len(rows),
                },
                "truncated_ids": [],
                "files": {},
            },
            "downloads": [],
            "recovery_count": 0,
            "recovery_history": [],
            "cancel_requested": False,
            "alerts": [],
            "last_error": None,
            "reuse": {"count": 0, "from_job_ids": []},
        }
        d = self.store.ensure_job_dir(job_id)
        if rows:
            atomic_write_from_helper(d / "requests.jsonl", rows_to_jsonl_bytes(rows))
        self._save_job(job)
        self._log_event(job, "job_created", job_type=job_type, request_count=len(rows))
        return job

    def _public_preflight(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "checked_at": snapshot.get("checked_at"),
            "username": snapshot.get("username"),
            "server_idle_before_start": True,
            "quota": snapshot.get("quota"),
            "gpu": snapshot.get("resources"),
            "evaluation": snapshot.get("evaluation"),
        }

    def _options(self, cfg: AupConfig) -> dict[str, Any]:
        return {
            "resource_type": cfg.cloud.resource_type,
            "gpu_selection": cfg.cloud.gpu_selection,
            "gpu_count": cfg.cloud.gpu_count,
            "runtime_minutes": cfg.cloud.runtime_minutes,
        }

    def _write_progress(self, job: dict[str, Any], phase: str, last_event: dict[str, Any] | None = None) -> None:
        stats = (job.get("results") or {}).get("stats") or {}
        total = int(job.get("request_count") or 0)
        ok = int(stats.get("ok", 0))
        err = int(stats.get("error", 0))
        resolved = ok + err
        progress = {
            "job_id": job.get("job_id"),
            "state": job.get("state"),
            "phase": phase,
            "ok": ok,
            "error": err,
            "pending": int(stats.get("pending", max(0, total - ok))),
            "unresolved": int(stats.get("unresolved", max(0, total - resolved))),
            "total": total,
            "percent": round((resolved / total) * 100.0, 2) if total else 0.0,
            "last_event": (last_event or {}).get("event"),
            "last_event_detail": last_event,
            "updated_at": utc_now_iso(),
        }
        try:
            self.store.write_progress(job["job_id"], progress)
        except Exception as exc:
            self._record_persistence_error(job, "progress_file", exc)

    def _on_worker_progress(self, job: dict[str, Any], attempt_id: str, event: dict[str, Any]) -> None:
        name = event.get("event")
        if name in {"model_loaded", "model_load_error", "deadline_reached", "cancelled", "worker_error"}:
            self._log_event(job, f"worker:{name}", attempt_id=attempt_id, **(event if len(json.dumps(event)) < 2000 else {}))
        elif name == "request_done":
            try:
                self.store.append_event(
                    job["job_id"],
                    {"event": "request_done", "attempt_id": attempt_id, **{k: event.get(k) for k in ("id", "status", "error_code", "output_tokens", "seconds")}},
                )
            except Exception:
                pass
        self._write_progress(job, "running", event)
        self._emit_callback({"type": "worker", "job_id": job.get("job_id"), "attempt_id": attempt_id, **event})

    def _read_merged(self, job: dict[str, Any], cfg: AupConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
        records = read_result_records(self.store.job_dir(job["job_id"]))
        return merge_results(rows, records, cfg, require_own_fields=True)

    def _refresh_results(self, job: dict[str, Any], cfg: AupConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
        merged = self._read_merged(job, cfg, rows)
        hashes = write_results_files(self.store.job_dir(job["job_id"]), rows, merged)
        job.setdefault("results", {})
        job["results"].update(
            {
                "stats": merged["stats"],
                "truncated_ids": merged["truncated_ids"],
                "files": hashes,
            }
        )
        return merged

    def _launch_history(self, *, current_job_id=None, preview=False):
        """One store snapshot for duplicate prevention and answer reuse.

        Execution holds the jobs-directory lock. Never drop the failed reads
        or infer absence from a later successful read in the same decision.
        """
        try:
            jobs, bad = self.store.load_all_jobs()
        except OSError as exc:
            jobs, bad = [], [{"job_id": None, "error": type(exc).__name__}]
        unreadable = [{"job_id": item.get("job_id"), "error": item.get("error")} for item in bad]
        prior, active = [], []
        for job in jobs:
            job_id = job.get("job_id")
            if current_job_id is not None and job_id == current_job_id:
                # Only the current lock holder's own preflight record is exempt.
                # Its ledger is validated separately before reservation.
                continue
            try:
                validate_job_id(job_id)
                if job.get("state") not in ACTIVE_STATES | TERMINAL_STATES:
                    raise JobStateError("任务状态无法识别")
                if is_job_unsettled(job):
                    active.append({"job_id": job_id, "state": job["state"],
                                   "stop_alert": stop_alert_active(job, self.store)})
                else:
                    # A terminal label alone is insufficient if the record is incomplete.
                    self._summarize_ledger(job)
                prior.append(job)
            except (AupError, AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
                unreadable.append({"job_id": job_id, "error": type(exc).__name__})
        issues = []
        if unreadable:
            issues.append(ActiveJobRequiresRecoveryError(
                "本地任务记录未能完整核实，无法排除未决申请。请检查任务目录、读取权限和记录完整性，再核对原申请。",
                code="JOB_HISTORY_UNVERIFIED", details={"unverified_jobs": unreadable}))
        if active:
            issues.append(ActiveJobRequiresRecoveryError(
                "存在未收尾的本地任务，请先核对原申请并执行 recover 或 stop",
                details={"jobs": active}))
        if issues and not preview:
            raise issues[0]
        return prior, issues

    def _collect_reused(
        self, cfg: AupConfig, rows: list[dict[str, Any]], jobs: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
        """Collect validated OK answers from prior local jobs with identical model/generation."""
        current_fp = _cfg_fp_material(cfg)
        row_map = {str(r["id"]): r for r in rows}
        candidates: list[dict[str, Any]] = []
        warnings: list[str] = []
        for job in sorted(jobs, key=lambda j: str(j.get("updated_at") or ""), reverse=True):
            snap = job.get("config_snapshot") if isinstance(job, dict) else None
            if not isinstance(snap, Mapping):
                continue
            try:
                # v3.5.0：用于答案复用的配置指纹必须覆盖模型身份（profile/registry model_id/清单摘要）
                # 与全部生成适配字段（重复惩罚/停止词/聊天模板/思考模式），避免不同模型/参数之间缓存串用。
                defaults_fp = _cfg_fp_material(AupConfig())
                snap_cloud = snap.get("cloud") if isinstance(snap.get("cloud"), Mapping) else {}
                snap_model = snap.get("model") if isinstance(snap.get("model"), Mapping) else {}
                snap_gen = snap.get("generation") if isinstance(snap.get("generation"), Mapping) else {}
                prior_cloud = {}
                for k, default in defaults_fp["cloud"].items():
                    v = snap_cloud.get(k, default)
                    prior_cloud[k] = bool(v) if isinstance(default, bool) else v
                prior_model = {}
                for k, default in defaults_fp["model"].items():
                    v = snap_model.get(k, default)
                    if k == "cache_dirs":
                        v = list(v or [])
                    prior_model[k] = v
                prior_gen = {}
                for k, default in defaults_fp["generation"].items():
                    v = snap_gen.get(k, default)
                    if k == "stop_sequences":
                        v = list(v or [])
                    prior_gen[k] = v
                prior_fp = {"cloud": prior_cloud, "model": prior_model, "generation": prior_gen}
            except Exception:
                continue
            if prior_fp != current_fp:
                continue
            answers_path = self.store.job_dir(job["job_id"]) / "answers.jsonl"
            if not answers_path.is_file():
                continue
            try:
                raw_lines = answers_path.read_text(encoding="utf-8").splitlines()
            except Exception:
                warnings.append(f"无法读取历史结果 {job['job_id']}")
                continue
            for line in raw_lines:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line, object_pairs_hook=unique_result_fields)
                    if not isinstance(rec, dict) or rec.get("id") not in row_map:
                        continue
                    if rec.get("status") != "ok":
                        continue
                    valid = validate_answer_record(rec, row_map[str(rec["id"])], cfg, require_own_fields=True)
                    candidates.append({"record": valid, "source": job["job_id"], "updated_at": str(job.get("updated_at") or "")})
                except Exception:
                    continue

        # Newest job wins; if two different OK texts exist for the same id, skip reuse for safety.
        by_id: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        for cand in candidates:
            rid = str(cand["record"]["id"])
            existing = by_id.get(rid)
            if existing is None:
                by_id[rid] = cand
            elif existing["record"] != cand["record"]:
                if existing["record"].get("text_sha256") != cand["record"].get("text_sha256"):
                    conflicts.add(rid)
        for rid in conflicts:
            by_id.pop(rid, None)
            warnings.append(f"历史任务对 {rid} 存在冲突结果，已忽略复用并重新推理")
        records = [by_id[str(r["id"])]["record"] for r in rows if str(r["id"]) in by_id]
        sources: list[str] = []
        for cand in by_id.values():
            if cand["source"] not in sources:
                sources.append(cand["source"])
        reused_ids = [str(r["id"]) for r in records]
        return records, sorted(sources), warnings, reused_ids

    # -- evaluation helpers --------------------------------------------------
    def _evaluate_start(
        self,
        cfg: AupConfig,
        quota: Mapping[str, Any],
        resources: Any,
        max_credits: float | int | None,
        reserved_credits: float | int = 0.0,
    ) -> dict[str, Any]:
        reasons: list[str] = []
        messages: list[str] = []
        runtime = cfg.cloud.runtime_minutes
        rate = quota.get("rate_per_minute")
        cost_bounded = False
        estimated: float | None = None
        billable_gpu_count: int | None = None
        gpu_info: dict[str, Any] = {
            "resource_type": cfg.cloud.resource_type,
            "gpu_selection": cfg.cloud.gpu_selection,
            "gpu_count": cfg.cloud.gpu_count,
            "available": False,
        }
        resources_list = resources.get("resources") if isinstance(resources, dict) else None
        accel_keys = resources.get("acceleratorKeys") if isinstance(resources, dict) else None
        gpu_info["acceleratorKeys"] = accel_keys if isinstance(accel_keys, list) else None
        matching = [item for item in resources_list
                    if isinstance(item, dict) and item.get("key") == cfg.cloud.resource_type
                    ] if isinstance(resources_list, list) else []
        resource = matching[0] if len(matching) == 1 else None
        if resource is None:
            reasons.append("RESOURCE_UNAVAILABLE")
            messages.append(f"资源 {cfg.cloud.resource_type} 不可用")
        else:
            req = resource.get("requirements") if isinstance(resource.get("requirements"), dict) else {}
            metadata = resource.get("metadata") if isinstance(resource.get("metadata"), dict) else {}
            meta_keys = metadata.get("acceleratorKeys")
            gpu_info.update(
                {
                    "requirements": req,
                    "metadata_accelerator_keys": meta_keys if isinstance(meta_keys, list) else None,
                    "metadata": {
                        "description": metadata.get("description"),
                        "group": metadata.get("group"),
                    },
                }
            )
            raw_count = req.get("amd.com/gpu")
            if isinstance(raw_count, str) and re.fullmatch(r"[1-9][0-9]{0,5}", raw_count):
                raw_count = int(raw_count)
            required = raw_count if type(raw_count) is int and raw_count > 0 else None
            gpu_info["required_gpu_count"] = required
            if required is None or type(cfg.cloud.gpu_count) is not int or required != cfg.cloud.gpu_count:
                reasons.append("GPU_COUNT_MISMATCH")
                messages.append("资源行的 GPU 数量缺失或与申请不一致")
            if not all(_includes_model(keys, cfg.cloud.gpu_selection) for keys in (accel_keys, meta_keys)):
                reasons.append("GPU_MODEL_UNAVAILABLE")
                messages.append("申请的 GPU 型号未同时列入全局及当前资源行的候选范围")
            gpu_info["available"] = not reasons

        # The observed minute tariff does not establish a multi-card billing rule.
        selected = cfg.cloud.gpu_selection
        table = quota.get("rates")
        rate_matches = "rates" not in quota or (
            isinstance(table, dict) and _num(table.get(selected)) and table[selected] == rate
        )
        if (gpu_info["available"] and cfg.cloud.gpu_count == 1
                and quota.get("quota_enabled") is True and quota.get("gpu_selection", selected) == selected
                and rate_matches and _num(rate) and rate > 0):
            try:
                billable_gpu_count = _billable_gpu_count(cfg.cloud.gpu_count)
                estimated = _compute_estimated_upper_bound(rate, runtime, billable_gpu_count)
                if Decimal(str(estimated)) != Decimal(str(rate)) * runtime:
                    estimated = None  # Never silently round a fractional charge into budget.
                cost_bounded = estimated is not None
            except ValueError:
                cost_bounded = False
        if not cost_bounded:
            reasons.append("RATE_UNAVAILABLE")
            messages.append("资源规格或计费依据不足，无法确认启动费用")

        unlimited = quota.get("unlimited", False) is True
        quota_enabled = quota.get("quota_enabled") is True
        balance = quota.get("balance")
        minimum_to_start = quota.get("minimum_to_start", 0)
        affordable = cost_bounded
        if quota_enabled and not unlimited:
            if not _num(balance) or not _num(minimum_to_start) or minimum_to_start < 0:
                reasons.append("QUOTA_UNKNOWN")
                messages.append("余额或启动门槛无法核实")
                affordable = False
            else:
                if estimated is not None and balance < estimated:
                    reasons.append("INSUFFICIENT_QUOTA")
                    messages.append(f"积分余额不足：需要 {estimated}，余额 {balance}")
                    affordable = False
                if balance < minimum_to_start:
                    reasons.append("MINIMUM_BALANCE_NOT_MET")
                    messages.append(f"积分余额低于平台最低启动要求 {minimum_to_start}")
                    affordable = False

        within_budget: bool | None = None
        reserved = float(reserved_credits) if _num(reserved_credits) and reserved_credits >= 0 else None
        if max_credits is not None:
            if reserved is None or not _num(max_credits) or max_credits < 0:
                reasons.append("BUDGET_UNKNOWN")
                messages.append("预算或已占用额度无法核实")
            elif estimated is not None:
                within_budget = Decimal(str(reserved)) + Decimal(str(estimated)) <= Decimal(str(max_credits))
                if not within_budget:
                    reasons.append("BUDGET_EXCEEDED")
                    messages.append(f"已占用 {reserved} 加本次预估 {estimated} 超过预算 {max_credits}")

        # Deduplicate reasons while preserving order.
        dedup_reasons: list[str] = []
        for r in reasons:
            if r not in dedup_reasons:
                dedup_reasons.append(r)
        net_inference_seconds = runtime * 60 - cfg.safety.reserve_download_seconds - cfg.safety.reserve_shutdown_seconds
        return {
            "gpu_selection": cfg.cloud.gpu_selection,
            "resource_type": cfg.cloud.resource_type,
            "gpu_count": cfg.cloud.gpu_count,
            "billable_gpu_count": billable_gpu_count,
            "billing_rule": _BILLING_RULE,
            "runtime_minutes": runtime,
            "rate_per_minute": rate,
            "cost_bounded": bool(cost_bounded),
            "estimated_cost": estimated,
            "estimated_upper_bound": estimated,
            "max_credits": max_credits,
            "reserved_credits": reserved,
            "committed_after_start": (reserved + estimated) if (reserved is not None and _num(estimated)) else None,
            "remaining_budget_after_start": (
                float(max_credits) - (reserved + estimated)
                if (_num(max_credits) and reserved is not None and _num(estimated))
                else None
            ),
            "within_budget": within_budget,
            "quota_enabled": quota_enabled,
            "unlimited": unlimited,
            "balance": balance,
            "minimum_to_start": minimum_to_start,
            "affordable": bool(affordable),
            "reserve_download_seconds": cfg.safety.reserve_download_seconds,
            "reserve_shutdown_seconds": cfg.safety.reserve_shutdown_seconds,
            "net_inference_seconds": net_inference_seconds,
            "reasons": dedup_reasons,
            "messages": messages,
            "can_start": len(dedup_reasons) == 0,
            "gpu": gpu_info,
        }

    def _reason_exception(self, evaluation: Mapping[str, Any]) -> AupError:
        reasons = list(evaluation.get("reasons") or [])
        messages = list(evaluation.get("messages") or [])
        msg = "；".join(messages) or "启动前校验未通过"
        details = {"reasons": reasons, "evaluation": evaluation}
        if "RATE_UNAVAILABLE" in reasons:
            return CostUnknownError(msg, details=details)
        if any(r in reasons for r in ("RESOURCE_UNAVAILABLE", "GPU_MODEL_UNAVAILABLE", "GPU_COUNT_MISMATCH")):
            return GPUUnavailableError(msg, details=details)
        if "BUDGET_EXCEEDED" in reasons:
            return BudgetExceededError(msg, details=details)
        if any(r in reasons for r in ("INSUFFICIENT_QUOTA", "MINIMUM_BALANCE_NOT_MET")):
            return InsufficientQuotaError(msg, details=details)
        return AupError(msg, code="PRECHECK_FAILED", details=details)

    def _preflight_start(
        self,
        cfg: AupConfig,
        max_credits: float | int | None,
        reserved_credits: float | int = 0.0,
    ) -> dict[str, Any]:
        hub = self._hub_for(cfg)
        user = hub.get_user()
        if user.has_existing_server():
            servers = [s.to_dict() for s in user.all_servers()]
            raise ServerAlreadyRunningError(
                "检测到账号下已有运行中或待处理的服务器；拒绝启动，不会关闭用户已有服务器",
                details={"servers": servers, "pending": user.pending},
            )
        quota = hub.get_quota_snapshot(user)
        resources = hub.get_resources()
        evaluation = self._evaluate_start(cfg, quota, resources, max_credits, reserved_credits=reserved_credits)
        snap = {
            "checked_at": utc_now_iso(),
            "checked_at_epoch": self._now(),
            "username": user.username,
            "server_idle_before_start": True,
            "quota": quota,
            "resources": evaluation["gpu"],
            "evaluation": evaluation,
        }
        if not evaluation["can_start"]:
            raise self._reason_exception(evaluation)
        return snap

    def _now(self) -> float:
        return float(self._clock())

    # -- public read methods -------------------------------------------------
    def get_quota(self) -> dict[str, Any]:
        try:
            user = self.hub.get_user()
            quota = self.hub.get_quota_snapshot(user)
            evaluation = self._evaluate_start(self.config, quota, self.hub.get_resources(), None)
            data = {
                "username": user.username,
                "quota": quota,
                "gpu": evaluation["gpu"],
                "rate_per_minute": evaluation["rate_per_minute"],
                "estimated_cost_for_runtime": evaluation["estimated_cost"],
                "runtime_minutes": evaluation["runtime_minutes"],
                "minimum_to_start": quota["minimum_to_start"],
            }
            return self._ok("quota", data)
        except AupError as exc:
            return self._fail("quota", exc)
        except Exception as exc:  # pragma: no cover - defensive
            return self._fail("quota", _internal_error(exc, self.redactor))

    def get_status(self) -> dict[str, Any]:
        try:
            user = self.hub.get_user()
            default = user.default_server()
            quota = None
            quota_error = None
            try:
                quota = self.hub.get_quota_snapshot(user)
            except AupError as exc:
                quota_error = exc.to_dict(self.redactor)
            jobs, bad = self.store.load_all_jobs()
            unsettled = [
                {"job_id": j.get("job_id"), "state": j.get("state"), "stop_alert": stop_alert_active(j, self.store)}
                for j in jobs
                if is_job_unsettled(j)
            ]
            data = {
                "authenticated": True,
                "username": user.username,
                "admin": user.admin,
                "server": {
                    "has_existing_server": user.has_existing_server(),
                    "default": default.to_dict() if default else None,
                    "servers": [s.to_dict() for s in user.all_servers()],
                    "pending": user.pending,
                },
                "quota": quota,
                "quota_error": quota_error,
                "local_unsettled_jobs": unsettled,
                "local_corrupt_jobs": bad,
                "control_lock_owner": self.store.active_lock_owner(),
                "config": {
                    "gpu_selection": self.config.cloud.gpu_selection,
                    "runtime_minutes": self.config.cloud.runtime_minutes,
                    "model": self.config.model.name,
                    "revision": self.config.model.revision,
                },
            }
            return self._ok("status", data)
        except AupError as exc:
            return self._fail("status", exc)
        except Exception as exc:
            return self._fail("status", _internal_error(exc, self.redactor))

    def estimate_cost(
        self,
        runtime_minutes: int | None = None,
        gpu_selection: str | None = None,
        max_credits: float | int | None = None,
    ) -> dict[str, Any]:
        try:
            cfg = self.config
            overrides = {}
            if runtime_minutes is not None:
                overrides["runtime_minutes"] = runtime_minutes
            if gpu_selection is not None:
                overrides["gpu_selection"] = gpu_selection
            if overrides:
                cfg = _override_config(cfg, **overrides)
            if max_credits is not None:
                max_credits = _validate_max_credits(max_credits)
            user = self.hub.get_user()
            hub = HubClient(cfg, self.transport, self.redactor)
            quota = hub.get_quota_snapshot(user)
            resources = hub.get_resources()
            evaluation = self._evaluate_start(cfg, quota, resources, max_credits)
            _, issues = self._launch_history(preview=True)
            for issue in issues:
                evaluation["can_start"] = False
                evaluation["reasons"].append(issue.code)
                evaluation["messages"].append(issue.message)
            data = {
                "username": user.username,
                "evaluation": evaluation,
                "estimated_cost": evaluation["estimated_cost"],
                "rate_per_minute": evaluation["rate_per_minute"],
                "runtime_minutes": cfg.cloud.runtime_minutes,
                "gpu_selection": cfg.cloud.gpu_selection,
                "max_credits": max_credits,
                "within_budget": evaluation["within_budget"],
                "can_start": evaluation["can_start"],
                "reasons": evaluation["reasons"],
                "balance": quota["balance"],
                "unlimited": quota["unlimited"],
                "quota_enabled": quota["quota_enabled"],
                "existing_server": user.has_existing_server(),
            }
            return self._ok("estimate", data)
        except AupError as exc:
            return self._fail("estimate", exc)
        except Exception as exc:
            return self._fail("estimate", _internal_error(exc, self.redactor))

    # -- dry run -------------------------------------------------------------
    def _dry_run(
        self,
        input_info: dict[str, Any],
        rows: list[dict[str, Any]],
        max_credits: float | int,
        output_dir: str | Path | None,
        allow_model_download: bool,
        allow_dependency_install: bool,
    ) -> dict[str, Any]:
        if output_dir is not None:
            target = Path(output_dir)
            if target.exists() and (not target.is_dir() or any(target.iterdir())):
                raise ConfigError("output_dir 已存在且非空或不是目录，拒绝覆盖已有文件", details={"path": str(target)})
        jobs, issues = self._launch_history(preview=True)
        reused_records, reused_from, reuse_warnings, _ = self._collect_reused(self.config, rows, jobs)
        pending_rows = [r for r in rows if str(r["id"]) not in {str(x["id"]) for x in reused_records}]
        user = self.hub.get_user()
        quota = self.hub.get_quota_snapshot(user)
        resources = self.hub.get_resources()
        evaluation = self._evaluate_start(self.config, quota, resources, max_credits)
        reasons = list(evaluation["reasons"])
        messages = list(evaluation["messages"])
        if user.has_existing_server():
            reasons.append("SERVER_ALREADY_RUNNING")
            messages.append("账号下已有运行中或待处理的服务器，execute 会拒绝启动且不会关闭已有服务器")
        unsettled, unreadable = [], []
        for issue in issues:
            reasons.append(issue.code)
            messages.append(issue.message)
            unsettled.extend(j["job_id"] for j in issue.details.get("jobs", []))
            unreadable.extend(issue.details.get("unverified_jobs", []))
        lock_owner = self.store.active_lock_owner()
        if lock_owner:
            reasons.append("JOB_IN_PROGRESS")
            messages.append("本地已有任务正在运行")
        would_start = len(pending_rows) > 0 and len(reasons) == 0
        data = {
            "dry_run": True,
            "input": {
                "path": input_info["path"],
                "sha256": input_info["sha256"],
                "bytes": input_info["bytes"],
                "request_count": len(rows),
                "ids": [r["id"] for r in rows],
            },
            "workload_fingerprint": workload_fingerprint(rows, self.config),
            "reuse": {
                "count": len(reused_records),
                "from_job_ids": reused_from,
                "ids": [str(r["id"]) for r in reused_records],
                "pending_ids": [str(r["id"]) for r in pending_rows],
                "warnings": reuse_warnings,
            },
            "model": {
                "name": self.config.model.name,
                "revision": self.config.model.revision,
                "dtype": self.config.model.dtype,
                "attn_implementation": self.config.model.attn_implementation,
                "trust_remote_code": self.config.model.trust_remote_code,
            },
            "generation": asdict(self.config.generation),
            "cloud": {
                "gpu_selection": self.config.cloud.gpu_selection,
                "gpu_count": self.config.cloud.gpu_count,
                "runtime_minutes": self.config.cloud.runtime_minutes,
                "expected_gpu_name": self.config.cloud.expected_gpu_name,
                "start_options": self._options(self.config),
            },
            "budget": {"max_credits": max_credits},
            "cost": dict(evaluation, can_start=would_start, reasons=reasons, messages=messages),
            "estimate": {
                "estimated_cost": evaluation["estimated_cost"],
                "rate_per_minute": evaluation["rate_per_minute"],
                "runtime_minutes": self.config.cloud.runtime_minutes,
                "within_budget": evaluation["within_budget"],
                "affordable": evaluation["affordable"],
            },
            "preflight": {
                "authenticated": True,
                "username": user.username,
                "existing_server": user.has_existing_server(),
                "servers": [s.to_dict() for s in user.all_servers()],
                "balance": quota["balance"],
                "unlimited": quota["unlimited"],
                "quota_enabled": quota["quota_enabled"],
                "local_active_jobs": unsettled,
                "local_corrupt_jobs": unreadable,
                "control_lock_owner": lock_owner,
            },
            "flags": {
                "allow_model_download": allow_model_download,
                "allow_dependency_install": allow_dependency_install,
            },
            "would_start": would_start,
            "can_start": would_start,
            "reasons": reasons,
            "messages": messages,
            "note": "dry-run 仅执行只读查询与输入校验，不创建云端服务器、不上传文件、不消耗积分。",
        }
        # Server start would be refused if any reason exists; surface as non-error plan with can_start False.
        return self._ok("run", data)

    # -- start / wait / stop helpers ----------------------------------------
    @staticmethod
    def _mark_submission_unknown(job, entry):
        # Keep the pre-submit ticket and full reservation. Any restart is cleanup-only.
        server = job["server"]
        server.update(start_ambiguous=True, stop_alert=True)
        server.setdefault("ownership", {})["acquiring"] = True
        entry.update(outcome="ambiguous", ambiguous=True, rejection_confirmed=False,
                     settlement_status="unsettled")
        job.setdefault("alerts", []).append({
            "type": "launch_outcome_unknown", "launch_id": entry["launch_id"],
            "message": "申请结果不明，保留预占并核实原申请，请勿重复提交",
        })

    def _require_not_cancelled(self, job):
        if job.get("cancel_requested") or self.store.is_cancel_requested(job["job_id"]) is True:
            job["cancel_requested"] = True
            raise TaskCancelledError("申请提交前已取消")

    def _start_server_for_job(self, job: dict[str, Any], cfg: AupConfig, max_credits: float | int) -> dict[str, Any]:
        """Preflight (twice for rate confirmation), single POST, adopt ownership and wait ready."""
        require_simulated_start(cfg)
        if unresolved_submission(job):
            raise ActiveJobRequiresRecoveryError("原申请结果不明，仅允许核实和清理，禁止重复申请")
        original_max = _validate_max_credits(job.get("max_credits"))
        passed_max = _validate_max_credits(max_credits)
        if float(passed_max) > float(original_max) + _MONEY_EPS:
            raise BudgetExceededError(
                "不得提高任务原始积分上限",
                details={"original_max_credits": original_max, "requested_max_credits": passed_max},
            )
        ledger_summary = self._require_ledger_summary(job)
        reserved_before = float(ledger_summary["committed_total"])
        job["state"] = STATE_PRECHECKING
        self._save_job(job)
        self._log_event(job, "preflight_start")
        initial = self._preflight_start(cfg, original_max, reserved_credits=reserved_before)
        initial_rate = initial["evaluation"]["rate_per_minute"]
        job["preflight_initial"] = self._public_preflight(initial)
        job["preflight"] = job["preflight_initial"]
        job["quota"]["before"] = initial["quota"]["balance"]
        job["quota"]["before_at"] = initial["checked_at"]
        job["quota"]["rate_initial"] = initial_rate
        job["state"] = STATE_PRECHECKED
        self._save_job(job)
        self._log_event(
            job,
            "preflight_passed",
            balance=initial["quota"]["balance"],
            rate_per_minute=initial_rate,
            estimated_cost=initial["evaluation"]["estimated_cost"],
            max_credits=original_max,
            reserved_credits=reserved_before,
            remaining_budget=job["quota"].get("remaining_budget"),
        )

        # Re-check immediately before POST (quota, rate, resources, server still idle).
        try:
            confirm = self._preflight_start(cfg, original_max, reserved_credits=reserved_before)
        except AupError as exc:
            eval_details = exc.details.get("evaluation") if isinstance(exc.details, dict) else None
            new_rate = eval_details.get("rate_per_minute") if isinstance(eval_details, dict) else None
            if new_rate is not None and initial_rate is not None and new_rate != initial_rate:
                raise RateChangedError(
                    f"费率在启动前发生变化（{initial_rate} → {new_rate}），重新校验未通过：{exc.message}",
                    details={
                        "old_rate": initial_rate,
                        "new_rate": new_rate,
                        "reason_code": exc.code,
                        "reason_message": exc.message,
                        "initial_evaluation": initial["evaluation"],
                        "fresh_evaluation": eval_details,
                    },
                ) from exc
            raise
        confirm_rate = confirm["evaluation"]["rate_per_minute"]
        lock_checked_rate = float(confirm_rate)
        confirmed_gpu_count = int(cfg.cloud.gpu_count)
        evaluated_cost = confirm["evaluation"]["estimated_cost"]
        expected_cost = _compute_estimated_upper_bound(
            confirm_rate,
            int(cfg.cloud.runtime_minutes),
            _billable_gpu_count(confirmed_gpu_count),
        )
        if not _num(evaluated_cost) or not _money_equal(evaluated_cost, expected_cost):
            raise CostUnknownError(
                "启动前费用上界计算不一致，拒绝启动",
                details={"evaluated_cost": evaluated_cost, "recomputed_cost": expected_cost},
            )
        confirmed_cost = expected_cost
        # Final ledger guard before reserving/POST (defends against stale summaries).
        ledger_check = self._require_ledger_summary(job)
        if _num(confirmed_cost := confirm["evaluation"]["estimated_cost"]):
            if not _num(confirmed_cost) or confirmed_cost <= 0:
                raise CostUnknownError("无法确认本次启动费用上界，拒绝启动")
            if float(ledger_check["committed_total"]) + float(confirmed_cost) > float(original_max) + _MONEY_EPS:
                raise BudgetExceededError(
                    f"既有已占用 {ledger_check['committed_total']} + 本次预估上界 {confirmed_cost} "
                    f"超过单次任务原始积分上限 {original_max}",
                    details={
                        "reasons": ["BUDGET_EXCEEDED"],
                        "max_credits": original_max,
                        "ledger": ledger_check,
                        "estimated_cost": confirmed_cost,
                    },
                )
        else:
            raise CostUnknownError("无法确认本次启动费用上界，拒绝启动")
        rate_changed = confirm_rate != initial_rate
        job["rate_confirmation"] = {
            "checked_at": confirm["checked_at"],
            "changed": rate_changed,
            "rate_initial": initial_rate,
            "rate_confirmed": confirm_rate,
            "estimated_cost_initial": initial["evaluation"]["estimated_cost"],
            "estimated_cost_confirmed": confirm["evaluation"]["estimated_cost"],
        }
        # Website clients repeat the account check after the final Hub GET,
        # before persisting a billable launch or sending the start request.
        if self.launch_guard is not None:
            verdict = self.launch_guard()
            if verdict.get("blocked") is not False:
                raise AupError("账号级 GPU 启动安全守卫拒绝启动", code="GPU_LAUNCH_GUARD_BLOCKED")
        if not all(getattr(self.hub, capability, False) is True for capability in
                   ("supports_launch_receipts", "supports_conditional_stop", "supports_request_cancel")):
            raise OwnershipError("平台未同时支持申请追踪、原请求取消和实例专属停机，禁止申请")
        self._require_not_cancelled(job)
        # Recheck under the same control lock after external preflight, including
        # explicit batch restarts. No reservation or POST on a partial scan.
        self._launch_history(current_job_id=job["job_id"])
        self._require_not_cancelled(job)
        job["preflight"] = self._public_preflight(confirm)
        job["username"] = confirm["username"]
        options = self._options(cfg)
        now = self._now()
        job_id_for_anchor = str(job.get("job_id") or "")
        if job_id_for_anchor:
            self._deadline_request_mono[job_id_for_anchor] = (float(now), time.monotonic())
        claim_window_s = self._claim_window_seconds(cfg)
        claim_deadline_epoch = now + claim_window_s
        claim_deadline_iso = iso_from_epoch(claim_deadline_epoch)
        launch_id = self._next_launch_id(job)
        request_id = uuid.uuid4().hex
        origin = self.hub.hub_api_base
        launch_entry: dict[str, Any] = {
            "request_id": request_id,
            "provider_origin": origin,
            "launch_id": launch_id,
            "attempt_number": int(ledger_summary.get("launch_count") or 0) + 1,
            "created_at": iso_from_epoch(now),
            "start_requested_at": now,
            "start_requested_iso": iso_from_epoch(now),
            "claim_window_seconds": claim_window_s,
            "claim_deadline_epoch": claim_deadline_epoch,
            "claim_deadline_iso": claim_deadline_iso,
            "runtime_minutes": int(cfg.cloud.runtime_minutes),
            "rate_per_minute": lock_checked_rate,
            "gpu_count": int(cfg.cloud.gpu_count),
            "billable_gpu_count": int(confirmed_gpu_count),
            "gpu_selection": str(cfg.cloud.gpu_selection),
            "resource_type": str(cfg.cloud.resource_type),
            "billing_rule": _BILLING_RULE,
            "money_precision": 6,
            "money_rounding": "ROUND_HALF_UP",
            "estimated_upper_bound": float(confirmed_cost),
            "estimated_cost": float(confirmed_cost),
            "settlement_status": "unsettled",
            "actual_cost": None,
            "verified_actual_cost": None,
            "settlement_evidence": None,
            "settled_at": None,
            "outcome": "pending",
            "start_response_status": None,
            "rejection_confirmed": False,
            "observed_balance_delta": None,
            "updated_at": utc_now_iso(),
        }
        ledger_raw = job.get("launch_ledger")
        if not isinstance(ledger_raw, dict) or not isinstance(ledger_raw.get("launches"), list):
            raise BudgetExceededError(
                "预算账本缺失或损坏，无法确认累计积分占用，拒绝启动",
                details={"reasons": ["BUDGET_LEDGER_INVALID"]},
            )
        self._require_not_cancelled(job)
        previous_update = ledger_raw.get("updated_at")
        previous_quota = copy.deepcopy(job.get("quota") or {})
        previous_state = job["state"]
        ledger_raw["launches"].append(launch_entry)
        ledger_raw["updated_at"] = utc_now_iso()
        prev_server_copy = copy.deepcopy(job.get("server") or {})
        quota = job.setdefault("quota", {})
        quota["rate_confirmed"] = confirm_rate
        quota["estimated_upper_bound"] = confirm["evaluation"]["estimated_cost"]
        quota["total_estimated_upper_bound"] = self._ledger_audit_estimated_total(job)
        quota["remaining_budget"] = round(float(original_max) - float(ledger_check["committed_total"]) - float(confirmed_cost), 9)
        quota.setdefault("before_history", [])
        if isinstance(quota["before_history"], list):
            quota["before_history"].append(
                {
                    "launch_id": launch_id,
                    "before": initial["quota"]["balance"],
                    "at": initial["checked_at"],
                    "rate_per_minute": lock_checked_rate,
                    "estimated_upper_bound": float(confirmed_cost),
                    "runtime_minutes": int(cfg.cloud.runtime_minutes),
                    "gpu_count": int(cfg.cloud.gpu_count),
                }
            )
        server = job.get("server") if isinstance(job.get("server"), dict) else {}
        server.clear()
        server.update(
            {
                "request_id": request_id,
                "provider_origin": origin,
                "launch_id": launch_id,
                "account": confirm["username"],
                "options": options,
                "ownership": {
                    "acquired": False,
                    "acquiring": True,
                    "pre_start_idle": True,
                    "evidence": None,
                    "acquired_at": None,
                },
                "start_requested_at": now,
                "start_requested_iso": iso_from_epoch(now),
                "claim_window_seconds": claim_window_s,
                "claim_deadline_epoch": claim_deadline_epoch,
                "claim_deadline_iso": claim_deadline_iso,
                "startup_wait_timeout_s": float(cfg.safety.server_ready_timeout_s),
                "start_response_status": None,
                "start_ambiguous": False,
                "start_error": None,
                "started_at": None,
                "ready_at": None,
                "ready_iso": None,
                "server_deadline_epoch": None,
                "soft_deadline_epoch": None,
                "stopped": False,
                "stop_attempts": 0,
                "stop_alert": False,
                "stop_error": None,
                "stop_confirmed_at": None,
                "rate_per_minute": confirm_rate,
                "estimated_cost": confirmed_cost,
            }
        )
        job["server"] = server
        job["state"] = STATE_STARTING
        start_error: AupError | None = None
        ambiguous = False
        try:
            self._require_ledger_summary(job)
            self._require_not_cancelled(job)
            self._save_job(job)
            self._require_not_cancelled(job)
            self._log_event(job, "start_request_sending", options=options, rate_per_minute=confirm_rate, launch_id=launch_id)
            request = self._launch_request(job)
            submit = self.hub.submit_launch
            # Last local dispatch decision against the atomically published flag.
            # No callbacks, logging, saves or other work before provider handoff.
            self._require_not_cancelled(job)
        except (Exception, KeyboardInterrupt) as exc:
            # Only this block knows the adapter has never received this ticket.
            ledger_raw["launches"].pop()
            ledger_raw["updated_at"] = previous_update
            job["quota"] = previous_quota
            job["server"] = prev_server_copy
            job["state"] = STATE_CANCELLED if isinstance(exc, TaskCancelledError) else previous_state
            self._deadline_request_mono.pop(job_id_for_anchor, None)
            self._safe_save_job(job, "launch_not_dispatched")
            raise
        try:
            resp = submit(request, options)
            status = resp.get("status_code")
            if type(status) is not int or status not in (201, 202):
                details = {"status": status} if type(status) is int and 100 <= status <= 599 else {}
                raise StartAmbiguousError("申请响应未确认，请按原请求查回", details=details)
            server["start_response_status"] = launch_entry["start_response_status"] = status
            launch_entry["outcome"] = "accepted"
        except Exception as exc:
            start_error = exc if isinstance(exc, AupError) else _internal_error(exc, self.redactor)
            status = start_error.details.get("status")
            if type(status) is int and 100 <= status <= 599:
                server["start_response_status"] = launch_entry["start_response_status"] = status
            server["start_error"] = start_error.to_dict(self.redactor)
            evidence = rejection_evidence(self.hub, request, start_error)
            if evidence is not None:
                server["ownership"]["acquiring"] = False
                launch_entry.update(outcome="rejected", rejection_confirmed=True,
                                    rejection_reason=start_error.code, rejection_evidence=evidence,
                                    settlement_status="not_created")
            if confirmed_rejection(job, launch_entry):
                job["state"] = STATE_FAILED
                job["last_error"] = server["start_error"]
                job["quota"]["remaining_budget"] = ledger_check["remaining_budget"]
            else:
                ambiguous = True
                self._mark_submission_unknown(job, launch_entry)
        launch_entry["updated_at"] = utc_now_iso()
        self._safe_save_job(job, "start_response_state_save")
        if start_error is not None and not ambiguous:
            self._log_event(job, "start_rejected", error_code=start_error.code, status=server.get("start_response_status"))
            raise start_error

        self._log_event(
            job,
            "start_request_resolved" if not ambiguous else "start_request_ambiguous",
            status=server.get("start_response_status"),
            launch_id=launch_id,
        )
        try:
            self._wait_for_owned_server(confirm["username"], job, options, ambiguous)
            if ambiguous and not job.get("close_after_claim"):
                raise StartAmbiguousError("原申请响应异常，仅执行安全回收，不继续运行")
            self._compute_deadlines(job, cfg)
        except AupError:
            self._safe_save_job(job, "start_wait_failure_state_save")
            raise
        job["state"] = STATE_SERVER_READY
        self._safe_save_job(job, "server_ready_state_save")
        self._log_event(
            job,
            "server_ready",
            ready_iso=server.get("ready_iso"),
            soft_deadline_iso=server.get("soft_deadline_iso"),
            server_deadline_iso=server.get("server_deadline_iso"),
            launch_id=launch_id,
        )
        return confirm

    def _wait_for_owned_server(
        self,
        username: str,
        job: dict[str, Any],
        expected_options: Mapping[str, Any],
        ambiguous: bool,
    ) -> ServerInfo:
        server = job["server"]
        cfg = self.config
        timeout = cfg.safety.server_ready_timeout_s
        poll = cfg.safety.poll_interval_s
        deadline = self._now() + timeout
        last_error: AupError | None = None
        last_observed = "none"
        while True:
            if job.get("cancel_requested") or self.store.is_cancel_requested(job["job_id"]) is True:
                raise TaskCancelledError("申请等待期间已取消，进入按原请求清理")
            try:
                user = self.hub.get_user()
            except AupError as exc:
                last_error = exc
                if self._now() >= deadline:
                    raise ServerReadyTimeoutError(
                        "等待服务器就绪时持续无法查询 Hub 状态",
                        details={"owned": bool(server.get("ownership", {}).get("acquired")), "last_error": exc.to_dict(self.redactor)},
                    ) from exc
                self._sleep(poll)
                continue
            if user.username != username:
                error = OwnershipMismatchError(
                    "Hub 返回账号与本次启动记录的账号不一致，拒绝认领或操作",
                    details={"observed_username": user.username, "expected_account": username},
                )
                self._mark_ownership_alert(job, error, event="ownership_wait_account_mismatch")
                raise error
            entry = user.servers.get("")
            if entry is not None:
                last_observed = f"entry(ready={entry.ready}, pending={entry.pending})"
                if not entry.user_options and entry.pending == "stop":
                    pass  # stopping from a previous action; wait without claiming
                else:
                    ownership = server.setdefault("ownership", {})
                    if not ownership.get("acquired"):
                        identity = self._validate_new_instance_claim(
                            user,
                            entry,
                            job,
                            expected_options,
                            ambiguous,
                            username=username,
                        )
                        evidence = (
                            "provider_receipt + pre_start_idle + start_request_%s + post_options_match + account_match + stable_identity"
                            % ("ambiguous_verified_started" if ambiguous else "accepted")
                        )
                        self._apply_ownership_claim(job, username, identity, evidence)
                        self._log_event(
                            job,
                            "server_ownership_acquired",
                            evidence=evidence,
                            ready=entry.ready,
                            pending=entry.pending,
                            account=username,
                            started=identity.get("started"),
                            url=identity.get("url"),
                            ambiguous=ambiguous,
                        )
                        self._safe_save_job(job, "ownership_claim_state_save")
                    else:
                        self._verify_entry_identity(
                            job,
                            user,
                            entry,
                            purpose="wait_ready",
                            expected_options=expected_options,
                        )
                    if entry.ready and entry.pending is None:
                        now = self._now()
                        server["ready_at"] = now
                        server["ready_iso"] = iso_from_epoch(now)
                        if entry.started:
                            server["started_at"] = entry.started
                        return entry
            else:
                last_observed = "no default server entry"
                if ambiguous:
                    # Hand off immediately to request-bound cancellation. Absence
                    # alone never confirms rejection, release or zero cost.
                    raise StartAmbiguousError("原申请暂不可见，须按原号取消或查回")
                # If top-level pending says spawn but entry not visible yet, keep waiting;
                # if nothing is pending, the spawn may not have materialised yet.
            if self._now() >= deadline:
                owned = bool(server.get("ownership", {}).get("acquired"))
                if owned:
                    raise ServerReadyTimeoutError(
                        f"服务器已创建但 {timeout} 秒内未就绪",
                        details={"owned": True, "last_observed": last_observed, "pending": user.pending},
                    )
                raise ServerReadyTimeoutError(
                    f"等待服务器启动超时（{timeout} 秒），未观察到匹配的服务器",
                    details={
                        "owned": False,
                        "last_observed": last_observed,
                        "ambiguous": ambiguous,
                        "pending": user.pending,
                        "last_error": last_error.to_dict(self.redactor) if last_error else None,
                    },
                )
            self._sleep(poll)

    def _compute_deadlines(self, job: dict[str, Any], cfg: AupConfig) -> None:
        server = job["server"]
        runtime_s = cfg.cloud.runtime_minutes * 60
        req_epoch = server.get("start_requested_at") or self._now()
        bases = [float(req_epoch)]
        started_epoch = epoch_from_iso(server.get("started_at"))
        if started_epoch is not None:
            bases.append(started_epoch)
        base = min(bases)
        server_deadline = base + runtime_s
        soft = server_deadline - cfg.safety.reserve_download_seconds - cfg.safety.reserve_shutdown_seconds
        server["server_deadline_epoch"] = server_deadline
        server["server_deadline_iso"] = iso_from_epoch(server_deadline)
        server["soft_deadline_epoch"] = soft
        server["soft_deadline_iso"] = iso_from_epoch(soft)
        job_id = str(job.get("job_id") or "")
        if job_id:
            request_anchor = self._deadline_request_mono.get(job_id)
            if request_anchor is not None and abs(float(request_anchor[0]) - float(req_epoch)) <= 1e-3:
                # 以实际发起启动请求时的单调时刻 + 账本相对剩余计算，墙钟回拨/前跳均不能延长预算。
                mono_deadline = float(request_anchor[1]) + max(0.0, soft - float(req_epoch))
            else:
                mono_deadline = time.monotonic() + max(0.0, soft - float(self._now()))
            self._deadline_anchors[job_id] = (soft, mono_deadline)
        if soft <= self._now() + 1:
            raise InsufficientRuntimeError(
                "服务器就绪后距离安全截止时间不足，停止执行",
                details={
                    "now_epoch": self._now(),
                    "soft_deadline_epoch": soft,
                    "server_deadline_epoch": server_deadline,
                },
            )

    def _confirm_stopped(self, job: dict[str, Any], server: dict[str, Any], cfg: AupConfig | None = None) -> None:
        self._require_release_receipt(job)
        now = self._now()
        confirmed_iso = iso_from_epoch(now)
        server["stopped"] = True
        server["stopped_at_epoch"] = now
        server["stop_confirmed_at"] = confirmed_iso
        server["stop_alert"] = False
        server["stop_error"] = None
        if _num(server.get("stop_started_at")):
            server["shutdown_seconds"] = round(max(0.0, float(now) - float(server["stop_started_at"])), 3)
        job["server"] = server
        quota = job.setdefault("quota", {})
        try:
            hub = self._hub_for(cfg or self.config)
            snap = hub.get_quota_snapshot(user=None)
            after = snap["balance"]
            quota["after"] = after
            quota["after_at"] = confirmed_iso
            quota["quota_enabled"] = snap["quota_enabled"]
            quota["unlimited"] = snap["unlimited"]
            before = quota.get("before")
            if _num(before) and _num(after):
                quota["observed_debit"] = before - after
                if snap["unlimited"] or not snap["quota_enabled"]:
                    quota["observed_debit_note"] = "无限额度或配额未启用时的余额差值仅供参考"
                quota.setdefault(
                    "observed_debit_policy",
                    "reference_only_never_used_to_settle_or_release_budget",
                )
            quota["final_balance"] = after
            quota["final_rate"] = snap.get("rate_per_minute")
        except Exception as exc:
            if isinstance(exc, AupError):
                quota["after_error"] = exc.to_dict(self.redactor)
                self._safe_log_event(job, "quota_after_fetch_failed", error_code=exc.code)
            else:
                quota["after_error"] = {"code": "QUOTA_AFTER_FAILED", "message": _short_error(exc, self.redactor)}
                self._record_persistence_error(job, "quota_after", exc)
        launch_id = server.get("launch_id")
        if launch_id:
            # Balance delta is recorded for audit only.  It is never allowed to
            # settle the launch or release budget occupancy.
            self._update_launch_entry(
                job,
                str(launch_id),
                {
                    "stop_confirmed_at": confirmed_iso,
                    "observed_balance_delta": quota.get("observed_debit"),
                    "balance_delta_note": "reference_only_not_used_for_settlement_or_budget_release",
                },
            )
        self._safe_log_event(job, "server_stopped_confirmed", quota_after=quota.get("after"), observed_debit=quota.get("observed_debit"))

    def _stop_owned_server(self, job: dict[str, Any], cfg: AupConfig, username: str) -> None:
        server = job.get("server") or {}
        ownership = server.get("ownership") or {}
        if not ownership.get("acquired"):
            raise OwnershipError("任务未记录服务器所有权，拒绝发送关闭请求")
        if server.get("stopped"):
            self._require_release_receipt(job)
            return
        if not _num(server.get("stop_started_at")):
            server["stop_started_at"] = self._now()
            job["server"] = server
        self._recorded_ownership_identity(job, alert_purpose="ownership_invalid_stop")
        _recorded, account = self._recorded_ownership_identity(job)
        if str(username) != account:
            error = OwnershipMismatchError(
                "目标账号与所有权记录账号不一致，拒绝关闭服务器",
                details={"username": str(username), "ownership_account": account},
            )
            self._mark_ownership_alert(job, error, event="ownership_mismatch_stop")
            self._safe_save_job(job, "stop_alert_state_save")
            raise error
        expected = server.get("options") or {}
        if not expected:
            raise OwnershipError("任务缺少启动选项记录，拒绝关闭服务器")
        hub = self._hub_for(cfg)
        max_attempts = 1 + int(cfg.safety.stop_retries)
        last_error: AupError | None = None
        for attempt_no in range(1, max_attempts + 1):
            server["stop_attempts"] = int(server.get("stop_attempts") or 0) + 1
            self._safe_save_job(job, "cleanup_state_save")
            self._safe_log_event(job, "stop_attempt", attempt=attempt_no, max_attempts=max_attempts)
            try:
                user = hub.get_user()
            except AupError as exc:
                last_error = exc
                if attempt_no < max_attempts:
                    self._sleep(cfg.safety.stop_retry_backoff_s)
                continue
            if user.username != account:
                error = OwnershipMismatchError(
                    "Hub 返回账号与所有权记录账号不一致，拒绝关闭服务器",
                    details={"observed_username": user.username, "ownership_account": account},
                )
                self._mark_ownership_alert(job, error, event="ownership_mismatch_stop")
                self._safe_save_job(job, "stop_alert_state_save")
                raise error

            entry = user.servers.get("")
            if entry is None:
                if user.pending == "stop":
                    # A stop is already in flight; poll without sending DELETE.
                    pass
                elif user.server_url:
                    error = OwnershipMismatchError(
                        "Hub 报告默认服务器 URL，但缺少可核验的服务器实例，拒绝关闭",
                        details={"server_url": user.server_url, "pending": user.pending},
                    )
                    self._mark_ownership_alert(job, error, event="ownership_mismatch_stop")
                    self._safe_save_job(job, "stop_alert_state_save")
                    raise error
                else:
                    if user.pending == "spawn":
                        last_error = StopFailedError(
                            "服务器正在启动中，本轮无法确认已停止",
                            details={"pending": user.pending},
                        )
                    else:
                        self._confirm_stopped(job, server, cfg)
                        return
            else:
                # Re-verify account, options and stable instance identity before
                # every DELETE attempt/retry.
                target = self._verify_entry_identity(
                    job, user, entry, purpose="stop", expected_options=expected
                )
                if entry.pending != "stop":
                    try:
                        resp = self._conditional_stop(job, hub, username, target)
                    except StopFailedError:
                        self._safe_save_job(job, "stop_alert_state_save")
                        raise
                    server["last_stop_response"] = resp
                    self._safe_log_event(job, "stop_request_sent", status=resp["status_code"])

            # Poll until absent or timeout, re-verifying identity on every poll.
            stop_deadline = self._now() + cfg.safety.stop_timeout_s
            poll = cfg.safety.poll_interval_s
            while True:
                remaining_poll = stop_deadline - self._now()
                step = min(poll, max(0.0, remaining_poll))
                if step > 0:
                    self._sleep(step)
                try:
                    user2 = hub.get_user()
                except AupError as exc:
                    last_error = exc
                    if self._now() >= stop_deadline:
                        break
                    continue
                if user2.username != account:
                    error = OwnershipMismatchError(
                        "等待关闭期间 Hub 返回账号与所有权记录不一致，拒绝继续关闭或确认",
                        details={"observed_username": user2.username, "ownership_account": account},
                    )
                    self._mark_ownership_alert(job, error, event="ownership_mismatch_stop_poll")
                    self._safe_save_job(job, "stop_alert_state_save")
                    raise error
                entry2 = user2.servers.get("")
                if entry2 is None and user2.pending != "stop":
                    if user2.server_url:
                        error = OwnershipMismatchError(
                            "Hub 状态不一致：无默认服务器条目但仍有 server URL，拒绝确认或关闭",
                            details={"server_url": user2.server_url},
                        )
                        self._mark_ownership_alert(job, error, event="ownership_mismatch_stop_poll")
                        self._safe_save_job(job, "stop_alert_state_save")
                        raise error
                    self._confirm_stopped(job, server, cfg)
                    return
                if entry2 is not None:
                    self._verify_entry_identity(
                        job, user2, entry2, purpose="stop_poll", expected_options=expected
                    )
                if self._now() >= stop_deadline:
                    last_error = StopFailedError(
                        "等待服务器停止超时",
                        details={"stop_timeout_s": cfg.safety.stop_timeout_s, "pending": user2.pending},
                    )
                    break
                self._sleep(poll)
            if attempt_no < max_attempts:
                self._sleep(cfg.safety.stop_retry_backoff_s)
        err = StopFailedError(
            f"关闭服务器失败，已重试 {max_attempts} 次；请立即人工确认并关闭",
            details={
                "attempts": max_attempts,
                "last_error": last_error.to_dict(self.redactor) if last_error else None,
            },
        )
        server["stop_alert"] = True
        server["stop_error"] = err.to_dict(self.redactor)
        self._safe_save_job(job, "stop_alert_state_save")
        self._safe_log_event(job, "stop_failed_alert", attempts=max_attempts, last_error=err.details)
        raise err

    def _cancel_unclaimed_launch(self, job, cfg):
        """Cancel by request only. If launch won, verify and stop only that instance."""
        server = job["server"]
        try:
            req = self._launch_request(job)
            user = self.hub.get_user()
            if user.username != req.account:
                raise OwnershipError("当前账号与原申请不匹配")
            entry = user.servers.get("")
            if entry is None:
                if getattr(self.hub, "supports_request_cancel", False) is not True:
                    raise OwnershipError("平台无法按原申请取消")
                result = self.hub.cancel_launch(req)
                if type(result) is CancelReceipt and result.request == req:
                    server.update(cancel_confirmed=True, stop_alert=False, stop_error=None,
                                  cancel_receipt={"source": "cancel_launch", "request": asdict(result.request)})
                    server["ownership"]["acquiring"] = False
                    if not confirmed_cancellation(job):
                        raise OwnershipError("原申请取消回执与本地记录冲突")
                    self._safe_save_job(job, "request_cancel_confirmed")
                    return None
                if (type(result) is not LaunchReceipt or result.released is not False
                        or result != LaunchReceipt(**asdict(req), instance_id=result.instance_id)):
                    raise OwnershipError("未确认原申请取消或转为本任务实例")
                user = self.hub.get_user()
                entry = user.servers.get("")
                if (not entry or user.username != req.account or entry.instance_id != result.instance_id):
                    raise OwnershipError("启动与取消交错，实例归属不明")
            # A previous cancellation may have timed out. A visible instance still
            # requires the provider's receipt bound to this exact request.
            identity = self._validate_new_instance_claim(
                user, entry, job, server["options"], True, username=req.account)
            self._apply_ownership_claim(job, req.account, identity, "cleanup_provider_receipt")
            self._safe_save_job(job, "cleanup_claim")
            self._stop_owned_server(job, cfg, req.account)
            return None
        except Exception as exc:
            error = exc if isinstance(exc, AupError) else StopFailedError("按原申请取消结果未知")
            self._mark_ownership_alert(job, error, event="cancel_launch_unconfirmed")
            self._safe_save_job(job, "cancel_launch_alert")
            return error

    def _cleanup_after_workflow(self, job: dict[str, Any], cfg: AupConfig) -> AupError | None:
        pending = job.get("server") or {}
        if has_cancel_record(job):
            # The final state save may have failed after the receipt was durable.
            # Do not replay provider calls or resume work on this path.
            if confirmed_cancellation(job):
                pending.update(stop_alert=False, stop_error=None)
                return None
            error = OwnershipError("原申请取消回执缺失或冲突，请人工核查")
            self._mark_ownership_alert(job, error, event="cancel_receipt_conflict")
            self._safe_save_job(job, "cancel_receipt_conflict")
            return error
        own = pending.get("ownership") or {}
        if not own.get("acquired"):
            launches = (job.get("launch_ledger") or {}).get("launches") or []
            if launches and pending.get("launch_id") == launches[-1].get("launch_id"):
                last = launches[-1]
                if confirmed_rejection(job, last):
                    return None
                if unresolved_submission(job) and (last.get("outcome") in ("rejected", "pending")
                                                   or not own.get("acquiring")):
                    # Old clients recorded a terminal rejection for arbitrary 4xx errors.
                    # Re-arm only the original ticket, never submit a replacement.
                    self._mark_submission_unknown(job, last)
                    own = pending["ownership"]
                    self._safe_save_job(job, "restore_unconfirmed_submission")
            if pending.get("start_requested_at") and not own.get("acquiring"):
                error = OwnershipError("缺少完整申请归属，不能确认清理")
                self._mark_ownership_alert(job, error)
                self._safe_save_job(job, "cleanup_unconfirmed")
                return error
            if (own.get("acquiring") and pending.get("start_requested_at")
                    and not pending.get("stopped")):
                return self._cancel_unclaimed_launch(job, cfg)
            return None
        username = job.get("username") or ((job.get("server") or {}).get("ownership") or {}).get("account")
        srv = None
        if username and job.get("job_type") != "server_only" and not unresolved_submission(job):
            try:
                srv = self._make_server_client(job, cfg, str(username), guard=True)
            except Exception as exc:
                job.setdefault("alerts", []).append(
                    {"type": "cleanup_client_failed", "details": {"error": _short_error(exc, self.redactor)}}
                )
        # Release kernel if still recorded.  A remote identity mismatch is
        # recorded by the guard; cleanup must continue to the shutdown check.
        if srv is not None and (job.get("kernel") or {}).get("id") and not (job.get("kernel") or {}).get("released"):
            try:
                self._release_kernel(job, srv, save=False)
            except Exception as exc:
                job.setdefault("kernel", {})["release_error"] = _short_error(exc, self.redactor)
        server = job.get("server") or {}
        ownership = server.get("ownership") or {}
        stop_error: AupError | None = None
        if ownership.get("acquired") and not server.get("stopped"):
            job["state"] = STATE_STOPPING
            # Persistence/log failures must never prevent the shutdown attempt.
            self._safe_save_job(job, "cleanup_state_save")
            self._safe_log_event(job, "cleanup_stop_start")
            try:
                self._stop_owned_server(job, cfg, str(username or ""))
            except AupError as exc:
                stop_error = exc
                server = job.get("server") or {}
                server["stop_alert"] = True
                if not server.get("stop_error"):
                    server["stop_error"] = exc.to_dict(self.redactor)
                self._safe_log_event(job, "cleanup_stop_error", error_code=exc.code)
            except Exception as exc:  # defensive: never skip final report
                stop_error = StopFailedError(
                    "关闭服务器时发生未预期错误",
                    details={"error": _short_error(exc, self.redactor)},
                )
                server = job.get("server") or {}
                server["stop_alert"] = True
                server["stop_error"] = stop_error.to_dict(self.redactor)
            self._safe_save_job(job, "cleanup_state_save")
        return stop_error

    # -- reports / finalize --------------------------------------------------
    def _build_and_write_report(self, job: dict[str, Any], cfg: AupConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
        job_id = job["job_id"]
        job_dir = self.store.job_dir(job_id)
        merged = self._refresh_results(job, cfg, rows)
        file_hashes = dict((job.get("results") or {}).get("files") or {})
        report = write_reports(job_dir, job, rows, merged, file_hashes)
        job["results"]["files"] = file_hashes
        job["report"] = {"json": "run_report.json", "markdown": "run_report.md"}
        return merged

    def _finalize_batch_job(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        rows: list[dict[str, Any]],
        primary_error: AupError | None,
        cancelled: bool,
        stop_error: AupError | None,
        output_dir: str | Path | None,
    ) -> tuple[dict[str, Any], AupError | None]:
        job_id = job["job_id"]
        try:
            merged = self._refresh_results(job, cfg, rows)
        except Exception as exc:
            self._record_persistence_error(job, "results_refresh", exc)
            err = (
                exc
                if isinstance(exc, AupError)
                else LocalPersistenceError(
                    "刷新或写入本地结果文件失败",
                    details={"error": _short_error(exc, self.redactor)},
                )
            )
            if primary_error is None:
                primary_error = err
            merged = self._read_merged_fallback(job, rows)
        unresolved = merged["stats"]["unresolved"]
        error_count = merged["stats"]["error"]
        ok_count = merged["stats"]["ok"]

        if stop_error is not None:
            final_state = STATE_STOP_FAILED
            final_error: AupError | None = StopFailedError(
                "任务结束但服务器关闭失败或所有权异常，请立即人工确认服务器状态",
                details={
                    "stop_error": stop_error.to_dict(self.redactor),
                    "primary_error": primary_error.to_dict(self.redactor) if primary_error else None,
                },
            )
        elif cancelled or (primary_error is not None and primary_error.code == "TASK_CANCELLED"):
            final_state = STATE_CANCELLED
            final_error = primary_error or TaskCancelledError("任务已被用户取消")
        elif primary_error is not None and primary_error.code in _PARTIAL_FINAL_CODES:
            final_state = STATE_PARTIAL
            final_error = primary_error
        elif primary_error is not None:
            final_state = STATE_FAILED
            final_error = primary_error
        elif unresolved == 0:
            if error_count > 0:
                final_state = STATE_COMPLETED_WITH_ERRORS
            else:
                final_state = STATE_COMPLETED
            final_error = None
        else:
            final_state = STATE_PARTIAL
            final_error = InferenceDeadlineError(
                "任务结束时仍有未处理请求",
                details={"unresolved_ids": [r["id"] for r in merged["unresolved"]][:50]},
            )

        job["state"] = final_state
        job["completed_at"] = utc_now_iso()
        job["last_error"] = final_error.to_dict(self.redactor) if final_error is not None else None
        if stop_error is not None:
            server = job.get("server") or {}
            server["stop_alert"] = True
            job.setdefault("alerts", []).append(
                {
                    "type": "stop_failed",
                    "message": final_error.message if final_error else "stop failed",
                    "details": stop_error.to_dict(self.redactor),
                }
            )
        if cancelled:
            job["cancel_completed_at"] = utc_now_iso()
        self._write_progress(job, final_state, {"event": "finalized", "state": final_state})
        self._safe_log_event(
            job,
            "job_finalized",
            state=final_state,
            ok=ok_count,
            error=error_count,
            unresolved=unresolved,
            last_error=final_error.code if final_error else None,
        )
        report_error: AupError | None = None
        export_error: AupError | None = None
        try:
            merged = self._build_and_write_report(job, cfg, rows)
        except Exception as exc:
            self._record_persistence_error(job, "report_write", exc)
            report_error = (
                exc
                if isinstance(exc, AupError)
                else LocalPersistenceError(
                    "写入本地运行报告失败；服务器清理结果不会被此错误掩盖",
                    details={"error": _short_error(exc, self.redactor)},
                )
            )
            job.setdefault("alerts", []).append({"type": "report_failed", "details": report_error.to_dict(self.redactor)})
        if output_dir is not None and report_error is None:
            try:
                export_info = export_results(self.store.job_dir(job_id), output_dir)
                job["export"] = export_info
            except Exception as exc:
                self._record_persistence_error(job, "export_write", exc)
                export_error = (
                    exc
                    if isinstance(exc, AupError)
                    else LocalPersistenceError(
                        "导出结果到 output_dir 失败",
                        details={"error": _short_error(exc, self.redactor)},
                    )
                )
                job.setdefault("alerts", []).append({"type": "export_failed", "details": export_error.to_dict(self.redactor)})
        if final_error is None and report_error is not None:
            final_error = report_error
        if final_error is None and export_error is not None:
            final_error = export_error
        if final_error is None and job.get("persistence_errors"):
            final_error = LocalPersistenceError(
                "本地状态、日志或报告写入失败；服务器清理结果已在结构化结果中保留",
                details={
                    "persistence_errors": list(job.get("persistence_errors") or []),
                    "stop_error": stop_error.to_dict(self.redactor) if stop_error else None,
                },
            )
        job["last_error"] = final_error.to_dict(self.redactor) if final_error is not None else None
        save_exc = self._safe_save_job(job, "final_state_save")
        if save_exc is not None and final_error is None:
            final_error = LocalPersistenceError(
                "最终任务状态写入本地失败；服务器清理结果已在结构化结果中保留",
                details={
                    "persistence_errors": list(job.get("persistence_errors") or []),
                    "stop_error": stop_error.to_dict(self.redactor) if stop_error else None,
                },
            )
            job["last_error"] = final_error.to_dict(self.redactor)
        return job, final_error

    def _read_merged_fallback(self, job: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "answers": [],
            "errors": [],
            "pending": [dict(r) for r in rows],
            "unresolved": [dict(r) for r in rows],
            "truncated_ids": [],
            "stats": {
                "total": len(rows),
                "ok": 0,
                "error": 0,
                "pending": len(rows),
                "unresolved": len(rows),
                "input_tokens": 0,
                "output_tokens": 0,
                "inference_seconds": 0.0,
                "average_tokens_per_second": 0.0,
                "peak_vram_allocated_gib": None,
            },
        }

    def _recovery_summary(self, job, cfg):
        """Resource cleanup does not change batch results or require requests.jsonl."""
        return self._job_summary(job, cfg, None)

    @staticmethod
    def _result_files(job_dir, *, include_reports=False):
        names = ["answers.jsonl", "pending.jsonl", "errors.jsonl"]
        if include_reports:
            names.extend(("run_report.json", "run_report.md"))
        files = {}
        for name in names:
            path = job_dir / name
            try:
                if not stat.S_ISREG(_local_stat(path).st_mode):
                    continue
                digest = hashlib.sha256()
                size = records = 0
                with path.open("rb") as fp:
                    for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                        digest.update(chunk)
                        size += len(chunk)
                        records += chunk.count(b"\n")
                files[name] = {"path": str(path), "sha256": digest.hexdigest(), "bytes": size}
                if name.endswith(".jsonl"):
                    files[name]["records"] = records
            except OSError:
                continue
        return files

    def _result_view(self, job, *, include_files=False):
        """One read-only interpretation for recovery, summaries, progress and lists."""
        saved = job.get("results")
        saved = saved if isinstance(saved, Mapping) else {}
        stats = saved.get("stats")
        results = {"stats": stats if isinstance(stats, Mapping) else {},
                   "truncated_ids": saved.get("truncated_ids") or []}
        if include_files:
            results["files"] = self._result_files(self.store.job_dir(job["job_id"]), include_reports=True)
        if job.get("job_type") != "batch":
            return results
        if job.get("state") in ACTIVE_STATES:
            try:
                owner = self.store.active_lock_owner()
            except (OSError, JobStateError):
                owner = None
            if isinstance(owner, Mapping) and owner.get("job_id") == job.get("job_id"):
                results["stats_source"] = "live"
                return results
        if "files" not in results:
            results["files"] = self._result_files(self.store.job_dir(job["job_id"]))
        counts = ("total", "ok", "error", "pending", "unresolved")
        count = job.get("request_count")
        hashes = saved.get("files")
        # Reuse only internally consistent counts bound to the same result files.
        # pending includes failed rows, unresolved excludes them.
        valid = (type(count) is int and count > 0 and isinstance(stats, Mapping)
                 and all(type(stats.get(k)) is int and stats[k] >= 0 for k in counts)
                 and stats["total"] == count == stats["ok"] + stats["pending"]
                 and stats["pending"] == stats["error"] + stats["unresolved"]
                 and isinstance(hashes, Mapping))
        if valid:
            for name, key in (("answers.jsonl", "ok"), ("errors.jsonl", "error"), ("pending.jsonl", "pending")):
                saved_file = hashes.get(name)
                current = results["files"].get(name)
                if (not isinstance(saved_file, Mapping) or not current
                        or current.get("records") != stats[key]
                        or saved_file.get("sha256") != current["sha256"]
                        or type(saved_file.get("bytes")) is not int
                        or saved_file["bytes"] != current["bytes"]):
                    valid = False
                    break
        if valid:
            results["stats_source"] = "persisted"
        else:
            results.update(stats_source="unknown", stats=dict.fromkeys(counts),
                           truncated_ids=None, stats_warning="原批次统计或结果文件无法核实，未推断完成数量")
        return results

    def _job_summary(
        self, job: dict[str, Any], cfg: AupConfig, rows: list[dict[str, Any]] | None = None,
        *, ledger_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_dir = self.store.job_dir(job["job_id"])
        results = self._result_view(job, include_files=True)
        if rows is not None and job.get("job_type") != "batch":
            try:
                merged = self._read_merged(job, cfg, rows)
                results.update(stats=merged["stats"], truncated_ids=merged["truncated_ids"])
            except Exception:
                pass  # Preserve the recorded snapshot when a fresh merge fails.
        server = job.get("server") or {}
        quota = job.get("quota") or {}
        ledger_summary = ledger_snapshot if ledger_snapshot is not None else self._ledger_summary_for_output(job)
        return {
            "job_id": job["job_id"],
            "job_type": job.get("job_type"),
            "state": job.get("state"),
            "max_credits": job.get("max_credits"),
            "request_count": job.get("request_count"),
            "results": results,
            "created_at": job.get("created_at"),
            "completed_at": job.get("completed_at"),
            "server": {
                "ownership_acquired": bool((server.get("ownership") or {}).get("acquired")),
                "stopped": server.get("stopped"),
                "stop_alert": stop_alert_active(job, self.store),
                "stop_attempts": server.get("stop_attempts"),
                "start_response_status": server.get("start_response_status"),
                "start_ambiguous": bool(server.get("start_ambiguous")),
                "ready_at": server.get("ready_at"),
                "ready_iso": server.get("ready_iso"),
                "stop_confirmed_at": server.get("stop_confirmed_at"),
                "stopped_at_epoch": server.get("stopped_at_epoch"),
                "stop_started_at": server.get("stop_started_at"),
                "shutdown_seconds": server.get("shutdown_seconds"),
                "start_seconds": server.get("start_seconds"),
                "stop_error": server.get("stop_error"),
                "launch_id": server.get("launch_id"),
                "account": server.get("account") or job.get("username"),
                "started_at": server.get("started_at"),
                "url": server.get("url"),
                "start_requested_at": server.get("start_requested_at"),
                "claim_window_seconds": server.get("claim_window_seconds"),
                "claim_deadline_epoch": server.get("claim_deadline_epoch"),
                "claim_deadline_iso": server.get("claim_deadline_iso"),
                "identity": server.get("identity") or ((server.get("ownership") or {}).get("identity")),
            },
            "quota": quota,
            "launch_ledger": ledger_summary,
            "persistence_errors": list(job.get("persistence_errors") or []),
            "rate_confirmation": job.get("rate_confirmation"),
            "reuse": job.get("reuse"),
            "attempts": job.get("attempts") or [],
            "recovery": {"count": job.get("recovery_count", 0), "history": job.get("recovery_history") or []},
            "environment": job.get("environment"),
            "last_error": job.get("last_error"),
            "alerts": job.get("alerts") or [],
            "output_dir": job_dir.as_posix(),
            "report_path": str(job_dir / "run_report.json"),
            "report_markdown_path": str(job_dir / "run_report.md"),
            "answers_path": str(job_dir / "answers.jsonl"),
            "pending_path": str(job_dir / "pending.jsonl"),
            "errors_path": str(job_dir / "errors.jsonl"),
            "cancel_requested": bool(job.get("cancel_requested") or self.store.is_cancel_requested(job["job_id"])),
        }

    # -- remote setup / worker execution ------------------------------------
    def _resolve_remote_root(
        self,
        srv: JupyterServerClient,
        cfg: AupConfig,
        job: dict[str, Any] | None = None,
    ) -> str:
        """Resolve remote_root against the actual Jupyter Contents root.

        AUP's notebook spawner sets ``ServerApp.notebook_dir="/"`` and opens
        ``/lab/tree/home/jovyan``; the Contents root is then ``/`` and a bare
        relative path like ``aup_jobs`` targets the unwritable ``/aup_jobs``.
        We only treat the root as writable when its metadata explicitly says
        ``writable is True``.  When the root is explicitly not writable, or
        when ``writable`` is missing/null/unknown, we inspect only the platform
        default home ``home/jovyan`` (metadata only, no recursive scan) and
        prefer a writable/unknown home over the root.  Unknown metadata is
        never asserted to be writable: the controlled task-directory creation
        and filesystem smoke test below confirm actual write/read/delete
        permissions on the same server before any worker upload.
        """
        configured = validate_relative_path(cfg.cloud.remote_root.rstrip("/"))
        diagnostics: dict[str, Any] = {
            "configured_root": configured,
            "contents_root": None,
            "home_jovyan": None,
            "selected_base": None,
            "resolved_root": None,
            "resolution_reason": None,
            "verification_required": False,
            "write_verified_by_smoke_test": False,
        }

        def _store() -> None:
            if job is not None:
                remote = job.setdefault("remote", {})
                remote["path_resolution"] = diagnostics
                self._safe_save_job(job, "path_resolution_state_save")

        def _finish(root: str, *, base: str, reason: str, verification_required: bool) -> str:
            diagnostics.update(
                {
                    "selected_base": base,
                    "resolved_root": root,
                    "resolution_reason": reason,
                    "verification_required": bool(verification_required),
                }
            )
            _store()
            srv.set_diagnostic_context(stage="remote_root_resolved", target_workdir=root)
            return root

        def _fail(message: str, *, reason: str, code: str = "REMOTE_ROOT_NOT_WRITABLE") -> None:
            root_summary = diagnostics.get("contents_root") or {}
            root_writable = (root_summary.get("writable_field") or {}).get("declared_writable")
            diagnostics.update(
                {
                    "selected_base": None,
                    "resolved_root": None,
                    "resolution_reason": reason,
                    "verification_required": False,
                }
            )
            _store()
            stage, _ = srv._diagnostic_context() if hasattr(srv, "_diagnostic_context") else ("resolve_contents_root", None)
            details: dict[str, Any] = {
                "configured_root": configured,
                "contents_root_writable": root_writable,
                "checked_home": _AUP_CONTENTS_HOME,
                "contents_root": diagnostics.get("contents_root"),
                "home_jovyan": diagnostics.get("home_jovyan"),
                "reason": reason,
                "stage": stage,
                "target_workdir": None,
                "exception_type": "RemoteFileError",
                "api_scope": "single_user_server",
            }
            raise RemoteFileError(message, code=code, details=details)

        srv.set_diagnostic_context(stage="resolve_contents_root", target_workdir=None)
        root_model = srv.get_root_model()
        diagnostics["contents_root"] = _directory_probe_summary(root_model)
        if root_model.get("type") != "directory":
            diagnostics["resolution_reason"] = "contents_root_not_directory"
            _fail(
                "Jupyter Contents 根目录不是目录，拒绝创建远端任务目录",
                reason="contents_root_not_directory",
                code="REMOTE_ROOT_NOT_DIRECTORY",
            )

        root_writable = diagnostics["contents_root"]["writable_field"]
        root_declared = root_writable["declared_writable"]
        under_home = configured == _AUP_CONTENTS_HOME or configured.startswith(_AUP_CONTENTS_HOME + "/")
        if root_declared is True:
            return _finish(
                configured,
                base="contents_root",
                reason="contents_root_explicit_writable",
                verification_required=False,
            )

        # Root is explicitly unwritable or its writable metadata is missing /
        # null / unknown.  Probe only the known platform home directory's
        # metadata; never recursively scan or read unrelated files.
        srv.set_diagnostic_context(stage="probe_home_jovyan", target_workdir=None)
        home_model = srv.get_content(_AUP_CONTENTS_HOME, content=False, missing_ok=True, retries=2)
        diagnostics["home_jovyan"] = _directory_probe_summary(home_model)
        if isinstance(home_model, Mapping) and home_model.get("type") == "directory":
            home_writable = diagnostics["home_jovyan"]["writable_field"]
            home_declared = home_writable["declared_writable"]
            if home_declared is False:
                _fail(
                    "Jupyter Contents home/jovyan 目录明确不可写，拒绝创建远端任务目录",
                    reason="home_jovyan_explicit_not_writable",
                )
            resolved = configured if under_home else validate_relative_path(f"{_AUP_CONTENTS_HOME}/{configured}")
            reason = (
                "home_jovyan_explicit_writable"
                if home_declared is True
                else f"home_jovyan_writable_{home_writable['state']}_requires_controlled_write"
            )
            return _finish(
                resolved,
                base="home_jovyan",
                reason=reason,
                verification_required=home_declared is not True,
            )
        if home_model is not None:
            _fail(
                "Jupyter Contents home/jovyan 路径存在但不是目录，拒绝创建远端任务目录",
                reason="home_jovyan_not_directory",
            )
        if root_declared is False:
            _fail(
                "Jupyter Contents 根目录明确不可写，且未找到可用的 home/jovyan 目录；拒绝在不可写路径创建任务目录",
                reason="contents_root_not_writable_home_missing",
            )
        # Root metadata is missing/null/unknown and home/jovyan is absent.  The
        # Contents root itself may already be the user's working directory, so
        # do not assume it is writable: use it as a candidate only and require
        # the controlled task-directory creation + smoke test to confirm.
        return _finish(
            configured,
            base="contents_root",
            reason=f"contents_root_writable_{root_writable['state']}_requires_controlled_write",
            verification_required=True,
        )

    def _run_filesystem_smoke_test(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        srv: JupyterServerClient,
        job_dir: str,
    ) -> dict[str, Any]:
        """Controlled create/write/read/SHA-256/cleanup check in our job dir.

        Only a uniquely named file inside this job's exclusive directory is
        touched; it contains no sensitive data and is deleted afterwards.
        """
        started = time.monotonic()
        started_at = utc_now_iso()
        filename = f"aup_smoke_{job['job_id']}_{uuid.uuid4().hex[:16]}.txt"
        smoke_path = validate_relative_path(f"{job_dir}/{filename}")
        content = (
            "AUP filesystem smoke test\n"
            f"job_id={job['job_id']}\n"
            f"nonce={uuid.uuid4().hex}\n"
        ).encode("utf-8")
        expected_sha = hashlib.sha256(content).hexdigest()
        record: dict[str, Any] = {
            "status": "running",
            "path": smoke_path,
            "job_dir": job_dir,
            "bytes": len(content),
            "content_sha256": expected_sha,
            "started_at": started_at,
            "finished_at": None,
            "duration_seconds": None,
            "steps": [],
            "transfer_diagnostics": {},
        }
        job["filesystem_smoke_test"] = record
        write_attempted = False
        primary_exc: BaseException | None = None
        write_trace: dict[str, Any] = {
            "operation": "filesystem_smoke_put_and_readback",
            "path": smoke_path,
            "steps": [],
        }
        cleanup_trace: dict[str, Any] = {
            "operation": "filesystem_smoke_cleanup",
            "path": smoke_path,
            "steps": [],
        }
        record["transfer_diagnostics"]["put_and_readback"] = write_trace
        record["transfer_diagnostics"]["cleanup"] = cleanup_trace
        write_info: dict[str, Any] | None = None
        try:
            srv.set_diagnostic_context(stage="filesystem_smoke_write", target_workdir=job_dir)
            existing = srv.exists(smoke_path)
            if existing is not None:
                raise RemotePathExistsError(
                    "云端冒烟测试临时文件已存在，拒绝覆盖",
                    details={
                        "path": smoke_path,
                        "stage": "filesystem_smoke_write",
                        "target_workdir": job_dir,
                        "method": "GET",
                        "exception_type": "RemotePathExistsError",
                        "api_scope": "single_user_server",
                    },
                )
            write_attempted = True
            write_info = srv.put_file_new(smoke_path, content, trace=write_trace)
            srv.set_diagnostic_context(stage="filesystem_smoke_read", target_workdir=job_dir)
            remote_path = write_info.get("remote_path")
            path_verified = bool(write_info.get("path_verified")) and remote_path == smoke_path
            content_verified = bool(write_info.get("content_verified")) and bool(write_info.get("verified"))
            sha_verified = (
                write_info.get("sha256") == expected_sha
                and write_info.get("decoded_bytes") == len(content)
                and bool(write_info.get("verified"))
            )
            record["read_back"] = {
                "bytes": write_info.get("decoded_bytes"),
                "sha256": write_info.get("sha256"),
                "expected_sha256": expected_sha,
                "path_verified": path_verified,
                "observed_path": remote_path if isinstance(remote_path, str) else None,
                "content_verified": content_verified,
                "sha256_verified": sha_verified,
            }
            if not (path_verified and content_verified and sha_verified):
                if "failed_step" not in write_trace:
                    write_trace["failed_step"] = "smoke_verification"
                    write_trace["failed_step_error_code"] = "FILESYSTEM_SMOKE_FAILED"
                raise RemoteFileError(
                    "冒烟测试文件回读校验失败",
                    code="FILESYSTEM_SMOKE_FAILED",
                    details={
                        "path": smoke_path,
                        "stage": "filesystem_smoke_read",
                        "target_workdir": job_dir,
                        "method": "GET",
                        "exception_type": "RemoteFileError",
                        "api_scope": "single_user_server",
                        "path_verified": path_verified,
                        "sha256_verified": sha_verified,
                        "content_verified": content_verified,
                    },
                )
        except BaseException as exc:
            primary_exc = exc
        finally:
            # Preserve every low-level transfer step (PUT write, GET readback,
            # Base64 decode, size limit, SHA-256 verify, path verify) even when
            # the operation failed midway, then append cleanup evidence.
            for step in write_trace.get("steps", []):
                record["steps"].append(dict(step) if isinstance(step, dict) else step)
            if "failed_step" in write_trace:
                record["failed_step"] = write_trace.get("failed_step")
                record["failed_step_error_code"] = write_trace.get("failed_step_error_code")
            if write_attempted:
                try:
                    srv.set_diagnostic_context(stage="filesystem_smoke_cleanup", target_workdir=job_dir)
                    deleted = srv.delete_path(smoke_path, trace=cleanup_trace)
                    after = srv.exists(smoke_path)
                    cleaned = bool(deleted) and after is None
                    record["cleanup"] = {
                        "deleted": bool(deleted),
                        "absent_after": after is None,
                        "cleaned": cleaned,
                        "path": smoke_path,
                        "method": "DELETE",
                        "status": cleanup_trace.get("delete_status"),
                    }
                    for step in cleanup_trace.get("steps", []):
                        record["steps"].append(dict(step) if isinstance(step, dict) else step)
                    record["steps"].append(
                        {
                            "step": "cleanup_temp_file",
                            "ok": cleaned,
                            "method": "DELETE",
                            "status": cleanup_trace.get("delete_status"),
                            "path": smoke_path,
                            "deleted": bool(deleted),
                            "absent_after": after is None,
                        }
                    )
                    if not cleaned and primary_exc is None:
                        primary_exc = RemoteFileError(
                            "冒烟测试临时文件清理校验失败",
                            code="FILESYSTEM_SMOKE_FAILED",
                            details={
                                "path": smoke_path,
                                "stage": "filesystem_smoke_cleanup",
                                "target_workdir": job_dir,
                                "method": "DELETE",
                                "exception_type": "RemoteFileError",
                                "api_scope": "single_user_server",
                                "transfer_diagnostics": cleanup_trace,
                            },
                        )
                except BaseException as cleanup_exc:
                    record["cleanup"] = {
                        "cleaned": False,
                        "path": smoke_path,
                        "error_type": type(cleanup_exc).__name__,
                    }
                    if primary_exc is None:
                        primary_exc = cleanup_exc
        record["finished_at"] = utc_now_iso()
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        if primary_exc is not None:
            record["status"] = "failed"
            if isinstance(primary_exc, AupError):
                record["error"] = primary_exc.to_dict(self.redactor)
            else:
                record["error"] = {
                    "code": "FILESYSTEM_SMOKE_FAILED",
                    "message": self.redactor(str(primary_exc)[:500]),
                    "exception_type": type(primary_exc).__name__,
                }
            job["filesystem_smoke_test"] = record
            self._safe_save_job(job, "filesystem_smoke_failure_state")
            if isinstance(primary_exc, (KeyboardInterrupt, SystemExit)):
                raise primary_exc
            self._safe_log_event(
                job,
                "filesystem_smoke_failed",
                path=smoke_path,
                error_code=(primary_exc.code if isinstance(primary_exc, AupError) else "FILESYSTEM_SMOKE_FAILED"),
            )
            if isinstance(primary_exc, RemoteFileError) and primary_exc.code == "FILESYSTEM_SMOKE_FAILED":
                primary_exc.details.setdefault("smoke_test", record)
                raise primary_exc
            details: dict[str, Any] = {
                "smoke_test": record,
                "cause_code": getattr(primary_exc, "code", "FILESYSTEM_SMOKE_FAILED"),
                "cause_message": self.redactor(str(getattr(primary_exc, "message", primary_exc))[:500]),
                "path": smoke_path,
                "target_workdir": job_dir,
                "stage": "filesystem_smoke",
                "exception_type": "RemoteFileError",
                "api_scope": "single_user_server",
            }
            if record.get("failed_step"):
                details["failed_step"] = record.get("failed_step")
                details["failed_step_error_code"] = record.get("failed_step_error_code")
            if isinstance(primary_exc, AupError):
                for key in _HTTP_DIAGNOSTIC_KEYS:
                    if key in primary_exc.details:
                        details[key] = primary_exc.details[key]
            raise RemoteFileError(
                "云端任务目录读写冒烟验证失败",
                code="FILESYSTEM_SMOKE_FAILED",
                details=details,
            ) from primary_exc
        record["status"] = "passed"
        job["filesystem_smoke_test"] = record
        self._safe_save_job(job, "filesystem_smoke_state_save")
        self._safe_log_event(
            job,
            "filesystem_smoke_passed",
            path=smoke_path,
            bytes=len(content),
            sha256=expected_sha,
        )
        return record

    def _prepare_remote(self, job: dict[str, Any], cfg: AupConfig, srv: JupyterServerClient, *, fresh: bool) -> dict[str, Any]:
        root = self._resolve_remote_root(srv, cfg, job)
        job_dir = validate_relative_path(f"{root}/{job['job_id']}")
        remote = job.setdefault("remote", {})
        remote.update(
            {
                "root": root,
                "dir": job_dir,
                "created_at": remote.get("created_at") or utc_now_iso(),
            }
        )
        remote.setdefault("files", {})
        srv.set_diagnostic_context(stage="create_remote_root", target_workdir=root)
        srv.create_directory(root)
        srv.set_diagnostic_context(stage="create_job_dir", target_workdir=job_dir)
        if fresh:
            srv.create_directory(job_dir, must_not_exist=True)
        else:
            existing = srv.exists(job_dir)
            if existing is None:
                srv.create_directory(job_dir, must_not_exist=True)
            elif existing.get("type") != "directory":
                raise RemotePathExistsError(
                    "云端任务路径已存在且不是目录",
                    details={
                        "path": job_dir,
                        "stage": "create_job_dir",
                        "target_workdir": job_dir,
                        "method": "GET",
                        "exception_type": "RemotePathExistsError",
                        "api_scope": "single_user_server",
                    },
                )
        remote["created_at"] = remote.get("created_at") or utc_now_iso()
        self._safe_save_job(job, "remote_dir_state_save")
        smoke = self._run_filesystem_smoke_test(job, cfg, srv, job_dir)
        path_resolution = remote.get("path_resolution")
        if isinstance(path_resolution, dict):
            path_resolution["write_verified_by_smoke_test"] = smoke.get("status") == "passed"
            path_resolution["filesystem_smoke_test_path"] = smoke.get("path")
        self._log_event(job, "remote_dir_ready", path=job_dir)

        srv.set_diagnostic_context(stage="upload_worker", target_workdir=job_dir)
        worker_source_path = Path(__file__).with_name("cloud_worker.py")
        worker_bytes = worker_source_path.read_bytes()
        worker_sha = hashlib.sha256(worker_bytes).hexdigest()
        worker_name = f"worker-{worker_sha[:12]}.py"
        if not _WORKER_FILE_RE.fullmatch(worker_name):
            raise UploadFailedError("生成的 worker 文件名非法")
        worker_path = f"{job_dir}/{worker_name}"
        existing = srv.exists(worker_path)
        worker_trace: dict[str, Any] = {
            "operation": "upload_worker",
            "path": worker_path,
            "steps": [],
        }
        if existing is not None:
            rf = srv.get_file_bytes(
                worker_path, max_bytes=cfg.safety.max_upload_bytes, trace=worker_trace
            )
            if rf is None:
                raise UploadVerificationError(
                    "远端已存在同名 worker 文件但无法读取",
                    details={"path": worker_path, "transfer_diagnostics": worker_trace},
                )
            sha_ok = rf.sha256 == worker_sha
            len_ok = len(rf.data) == len(worker_bytes)
            worker_trace.setdefault("steps", []).append(
                {
                    "step": "sha256_verify",
                    "method": "GET",
                    "path": worker_path,
                    "ok": bool(sha_ok and len_ok),
                    "expected_sha256": worker_sha,
                    "actual_sha256": rf.sha256,
                    "expected_bytes": len(worker_bytes),
                    "decoded_bytes": len(rf.data),
                }
            )
            if not (sha_ok and len_ok):
                worker_trace["failed_step"] = "sha256_verify"
                worker_trace["failed_step_error_code"] = "UPLOAD_VERIFY_FAILED"
                raise UploadVerificationError(
                    "远端已存在同名 worker 文件但内容不一致",
                    details={"path": worker_path, "transfer_diagnostics": worker_trace},
                )
            remote["files"][worker_path] = {
                "sha256": worker_sha,
                "bytes": len(worker_bytes),
                "kind": "worker",
                "reused": True,
                "verified": True,
                "transfer_diagnostics": worker_trace,
            }
        else:
            info = srv.put_file_new(worker_path, worker_bytes, trace=worker_trace)
            remote["files"][worker_path] = {
                "sha256": worker_sha,
                "bytes": len(worker_bytes),
                "kind": "worker",
                "verified": bool(info.get("verified")),
                "status_code": info.get("status_code"),
                "path_verified": bool(info.get("path_verified")),
                "transfer_diagnostics": worker_trace,
            }
        remote["worker"] = {"path": worker_path, "filename": worker_name, "sha256": worker_sha, "bytes": len(worker_bytes)}
        self._safe_save_job(job, "remote_setup_state_save")
        return remote["worker"]

    def _build_execute_code(self, job_id: str, remote_dir: str, worker_file: str, mode: str, config_file: str) -> str:
        for value in (job_id, worker_file, config_file, mode):
            if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
                raise ConfigError("生成的云端执行参数非法")
        validate_relative_path(remote_dir)
        return (
            "import os, runpy, sys\n"
            f"JOB_DIR = {remote_dir!r}\n"
            f"JOB_ID = {job_id!r}\n"
            "if os.path.basename(os.getcwd()) != JOB_ID and os.path.isdir(JOB_DIR):\n"
            "    os.chdir(JOB_DIR)\n"
            f"sys.argv = [{worker_file!r}, {mode!r}, {config_file!r}]\n"
            f"runpy.run_path({worker_file!r}, run_name='__main__')\n"
        )

    def _worker_model_config(self, cfg: AupConfig) -> dict[str, Any]:
        data = asdict(cfg.model)
        data["cache_dirs"] = list(cfg.model.cache_dirs)
        return data

    def _release_kernel(self, job: dict[str, Any], srv: JupyterServerClient, *, save: bool = True) -> None:
        kernel = job.get("kernel") or {}
        kernel_id = kernel.get("id")
        if not kernel_id or kernel.get("released"):
            return
        try:
            srv.set_diagnostic_context(stage="release_kernel", target_workdir=kernel.get("path"))
            srv.delete_kernel(kernel_id)
            kernel["released"] = True
            kernel["released_at"] = utc_now_iso()
            kernel["release_error"] = None
            self._log_event(job, "kernel_released", kernel_id=kernel_id)
        except Exception as exc:
            kernel["released"] = False
            kernel["release_error"] = {
                "code": getattr(exc, "code", "KERNEL_CLEANUP_FAILED"),
                "message": _short_error(exc, self.redactor),
            }
            self._log_event(job, "kernel_release_failed", kernel_id=kernel_id, error=kernel["release_error"])
        job["kernel"] = kernel
        if save:
            self._safe_save_job(job, "kernel_state_save")

    def _download_remote_optional(
        self,
        srv: JupyterServerClient,
        path: str,
        limit: int,
        *,
        trace: dict[str, Any] | None = None,
    ) -> bytes | None:
        try:
            rf = srv.get_file_bytes(
                path, max_bytes=limit, missing_ok=True, retries=2, trace=trace
            )
        except AupError as exc:
            details: dict[str, Any] = {
                "path": path,
                "cause_code": exc.code,
                "cause": self.redactor(exc.message),
            }
            if trace is not None:
                details["transfer_diagnostics"] = trace
                if trace.get("failed_step"):
                    details["failed_step"] = trace.get("failed_step")
            err = DownloadFailedError("下载云端结果失败", details=details)
            raise err from exc
        return rf.data if rf is not None else None

    def _download_and_merge_attempt(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        rows: list[dict[str, Any]],
        attempt: dict[str, Any],
        pending_rows: list[dict[str, Any]],
        srv: JupyterServerClient,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        remote_dir = job["remote"]["dir"]
        answers_path = f"{remote_dir}/{attempt['answers_file']}"
        manifest_path = f"{remote_dir}/{attempt['manifest_file']}"
        limit = cfg.safety.max_result_bytes
        srv.set_diagnostic_context(stage="download_results", target_workdir=remote_dir)
        manifest_trace: dict[str, Any] = {
            "operation": "download_manifest",
            "path": manifest_path,
            "steps": [],
        }
        answers_trace: dict[str, Any] = {
            "operation": "download_answers",
            "path": answers_path,
            "steps": [],
        }
        manifest_bytes = self._download_remote_optional(
            srv, manifest_path, limit, trace=manifest_trace
        )
        answers_bytes = self._download_remote_optional(
            srv, answers_path, limit, trace=answers_trace
        )
        try:
            verify_info = verify_attempt_result(
                pending_rows,
                attempt_id=attempt["attempt_id"],
                requests_sha256=attempt["requests_sha256"],
                answers_bytes=answers_bytes,
                manifest_bytes=manifest_bytes,
                answers_filename=attempt["answers_file"],
                manifest_filename=attempt["manifest_file"],
                config=cfg,
            )
        except ResultIntegrityError as exc:
            if isinstance(exc.details, dict):
                exc.details.setdefault(
                    "transfer_diagnostics",
                    {"manifest": manifest_trace, "answers": answers_trace},
                )
                exc.details.setdefault(
                    "failed_step",
                    manifest_trace.get("failed_step")
                    or answers_trace.get("failed_step")
                    or "attempt_result_integrity",
                )
            raise
        manifest_obj = verify_info.get("manifest") or {}
        if not isinstance(manifest_obj, dict):
            manifest_obj = {}
        if manifest_bytes is not None:
            manifest_actual_sha = sha256_bytes(manifest_bytes)
            manifest_sha_ok = verify_info.get("manifest_sha256") == manifest_actual_sha
            manifest_trace.setdefault("steps", []).append(
                {
                    "step": "sha256_verify",
                    "method": "GET",
                    "path": manifest_path,
                    "ok": bool(manifest_sha_ok),
                    "expected_sha256": verify_info.get("manifest_sha256"),
                    "actual_sha256": manifest_actual_sha,
                    "decoded_bytes": len(manifest_bytes),
                    "note": "manifest 无外部期望哈希；此处记录计算摘要并已由 schema/计数校验确认",
                }
            )
            if not manifest_sha_ok:
                manifest_trace["failed_step"] = "sha256_verify"
                manifest_trace["failed_step_error_code"] = "RESULT_INTEGRITY_FAILED"
        if answers_bytes is not None:
            answers_actual_sha = sha256_bytes(answers_bytes)
            expected_answers_sha = manifest_obj.get("answers_sha256")
            expected_answers_bytes = manifest_obj.get("answers_bytes")
            answers_verified = verify_info.get("answers_sha256") == answers_actual_sha
            if expected_answers_sha is not None:
                answers_verified = answers_verified and expected_answers_sha == answers_actual_sha
            if expected_answers_bytes is not None:
                answers_verified = answers_verified and expected_answers_bytes == len(answers_bytes)
            answers_trace.setdefault("steps", []).append(
                {
                    "step": "sha256_verify",
                    "method": "GET",
                    "path": answers_path,
                    "ok": bool(answers_verified),
                    "expected_sha256": expected_answers_sha,
                    "actual_sha256": answers_actual_sha,
                    "expected_bytes": expected_answers_bytes,
                    "decoded_bytes": len(answers_bytes),
                }
            )
            if not answers_verified:
                answers_trace["failed_step"] = "sha256_verify"
                answers_trace["failed_step_error_code"] = "RESULT_INTEGRITY_FAILED"
        attempt["download_transfer_diagnostics"] = {
            "manifest": manifest_trace,
            "answers": answers_trace,
        }
        job_dir = self.store.job_dir(job["job_id"])
        local_remote_dir = job_dir / "remote"
        downloads = job.setdefault("downloads", [])
        downloaded_files: list[dict[str, Any]] = []
        if answers_bytes is not None:
            atomic_write_from_helper(local_remote_dir / attempt["answers_file"], answers_bytes)
            entry = {
                "attempt_id": attempt["attempt_id"],
                "kind": "answers",
                "remote_path": answers_path,
                "local_path": str(local_remote_dir / attempt["answers_file"]),
                "sha256": sha256_bytes(answers_bytes),
                "bytes": len(answers_bytes),
                "verified": verify_info["answers_sha256"] == sha256_bytes(answers_bytes),
                "transfer_diagnostics": answers_trace,
            }
            downloaded_files.append(entry)
        if manifest_bytes is not None:
            atomic_write_from_helper(local_remote_dir / attempt["manifest_file"], manifest_bytes)
            entry = {
                "attempt_id": attempt["attempt_id"],
                "kind": "manifest",
                "remote_path": manifest_path,
                "local_path": str(local_remote_dir / attempt["manifest_file"]),
                "sha256": sha256_bytes(manifest_bytes),
                "bytes": len(manifest_bytes),
                "verified": True,
                "transfer_diagnostics": manifest_trace,
            }
            downloaded_files.append(entry)
        for entry in downloaded_files:
            downloads[:] = [
                d for d in downloads
                if not (d.get("attempt_id") == entry["attempt_id"] and d.get("kind") == entry["kind"])
            ]
            downloads.append(entry)
        job["downloads"] = downloads
        try:
            atomic_write_json_from_helper(job_dir / "downloads.json", {"downloads": downloads})
        except Exception:
            pass

        records = read_result_records(job_dir)
        records.extend(verify_info["records"])
        merged = merge_results(rows, records, cfg, require_own_fields=True)
        hashes = write_results_files(job_dir, rows, merged)
        job.setdefault("results", {})
        job["results"].update(
            {
                "stats": merged["stats"],
                "truncated_ids": merged["truncated_ids"],
                "files": hashes,
                "downloads": downloads,
            }
        )
        attempt["downloaded"] = bool(downloaded_files)
        attempt["download_files"] = downloaded_files
        attempt["manifest_status"] = verify_info["status"]
        attempt["warnings"] = verify_info["warnings"]
        attempt["answers_sha256"] = verify_info["answers_sha256"]
        attempt["manifest_sha256"] = verify_info["manifest_sha256"]
        attempt["records_downloaded"] = len(verify_info["records"])
        if verify_info.get("manifest") is not None:
            attempt["manifest"] = verify_info["manifest"]
        return merged, verify_info

    def _ledger_deadlines(self, job: dict[str, Any]) -> tuple[float, float]:
        """从任务账本读取唯一可信的绝对截止时间，拒绝缺失/非法/乱序字段。"""
        server = job.get("server") if isinstance(job.get("server"), Mapping) else {}
        values: list[float] = []
        for field in ("server_deadline_epoch", "soft_deadline_epoch"):
            raw = server.get(field)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                    or not math.isfinite(float(raw)) or float(raw) <= 0:
                raise InferenceDeadlineError(
                    "任务账本截止时间缺失或非法，拒绝发起新的远端操作",
                    details={"field": field, "value_type": type(raw).__name__},
                )
            values.append(float(raw))
        server_deadline, soft_deadline = values
        if soft_deadline > server_deadline:
            raise InferenceDeadlineError(
                "任务账本截止时间非法（soft_deadline 晚于 server_deadline），拒绝发起新的远端操作",
                details={"server_deadline_epoch": server_deadline, "soft_deadline_epoch": soft_deadline},
            )
        return server_deadline, soft_deadline

    def _deadline_mono_for(self, job: dict[str, Any], soft_deadline: float) -> float | None:
        """返回与当前账本 soft_deadline 对应的进程内单调截止点；不匹配时回退到调用方传入值。"""
        job_id = str(job.get("job_id") or "")
        anchor = self._deadline_anchors.get(job_id) if job_id else None
        if not anchor:
            return None
        anchored_soft, mono_deadline = anchor
        if abs(float(anchored_soft) - float(soft_deadline)) > 1e-6:
            return None
        return float(mono_deadline)

    def _dispatch_remaining(self, soft_deadline: float, deadline_mono: float | None) -> float:
        now_wall = self._now()
        wall_remaining = soft_deadline - float(now_wall) if math.isfinite(float(now_wall)) else 0.0
        if deadline_mono is not None:
            mono_remaining = deadline_mono - time.monotonic()
            return max(0.0, min(wall_remaining, mono_remaining))
        return max(0.0, wall_remaining)

    def _require_dispatch_time(self, soft_deadline: float, deadline_mono: float | None, stage: str) -> float:
        remaining = self._dispatch_remaining(soft_deadline, deadline_mono)
        if not math.isfinite(remaining) or remaining <= 0.05:
            now = self._now()
            raise InferenceDeadlineError(
                "距离任务账本安全截止时间不足，拒绝继续新的远端操作",
                details={
                    "stage": stage,
                    "soft_deadline_epoch": soft_deadline,
                    "now": now,
                    "remaining_seconds": round(remaining, 3),
                },
            )
        return remaining

    def _arm_transport_deadline(self, soft_deadline: float, deadline_mono: float | None, stage: str) -> float:
        remaining = self._require_dispatch_time(soft_deadline, deadline_mono, stage)
        transport = getattr(self, "transport", None)
        if transport is not None and hasattr(transport, "set_monotonic_deadline"):
            cap = remaining if deadline_mono is None else max(0.0, min(remaining, deadline_mono - time.monotonic()))
            transport.set_monotonic_deadline(time.monotonic() + cap)
        return remaining

    def _clear_transport_deadline(self) -> None:
        transport = getattr(self, "transport", None)
        if transport is not None and hasattr(transport, "set_monotonic_deadline"):
            try:
                transport.set_monotonic_deadline(None)
            except Exception:
                pass

    def _execute_attempt(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        rows: list[dict[str, Any]],
        pending_rows: list[dict[str, Any]],
        srv: JupyterServerClient,
        *,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        if not pending_rows:
            return self._read_merged(job, cfg, rows)
        server = job["server"]
        server_deadline, soft_deadline = self._ledger_deadlines(job)
        if deadline_mono is None:
            anchor_mono = self._deadline_mono_for(job, soft_deadline)
            if anchor_mono is not None:
                deadline_mono = anchor_mono
            else:
                now_wall = self._now()
                deadline_mono = time.monotonic() + max(0.0, soft_deadline - float(now_wall))
        now = self._now()
        initial_remaining = self._dispatch_remaining(soft_deadline, deadline_mono)
        if initial_remaining <= 1.0:
            raise InferenceDeadlineError(
                "距离安全截止时间不足，无法开始推理",
                details={"soft_deadline_epoch": soft_deadline, "now": now,
                         "remaining_seconds": round(initial_remaining, 3)},
            )
        remote_dir = job["remote"]["dir"]
        worker = job["remote"]["worker"]
        n = int(job.get("next_attempt_number") or 1)
        attempt_id = f"a{n:02d}"
        job["next_attempt_number"] = n + 1
        requests_file = f"requests-{attempt_id}.jsonl"
        answers_file = f"answers-{attempt_id}.jsonl"
        manifest_file = f"manifest-{attempt_id}.json"
        env_config_file = f"env-{attempt_id}.json"
        infer_config_file = f"config-{attempt_id}.json"
        job_dir = self.store.job_dir(job["job_id"])
        log_path = self.store.log_file(job["job_id"], attempt_id)

        pending_bytes = rows_to_jsonl_bytes(pending_rows)
        pending_sha = sha256_bytes(pending_bytes)
        attempt: dict[str, Any] = {
            "attempt_id": attempt_id,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "requested_ids": [str(r["id"]) for r in pending_rows],
            "request_count": len(pending_rows),
            "requests_file": requests_file,
            "requests_sha256": pending_sha,
            "answers_file": answers_file,
            "manifest_file": manifest_file,
            "env_config_file": env_config_file,
            "config_file": infer_config_file,
            "worker_file": worker["path"],
            "client_outcome": "running",
            "manifest_status": None,
            "downloaded": False,
            "ok_count": 0,
            "error_count": 0,
            "warnings": [],
        }
        attempt_started_mono = time.monotonic()
        job.setdefault("attempts", []).append(attempt)
        self._safe_save_job(job, "attempt_state_save")
        self._log_event(job, "attempt_started", attempt_id=attempt_id, request_count=len(pending_rows))

        # ---- upload env config, start kernel, env check -------------------
        remaining_env_cfg = self._require_dispatch_time(soft_deadline, deadline_mono, "upload_env_config")
        model_cfg = self._worker_model_config(cfg)
        env_cfg = {
            "workdir": remote_dir,
            "worker_version": WORKER_VERSION,
            "model": model_cfg,
            "generation": asdict(cfg.generation),
            "expected_gpu_name": cfg.cloud.expected_gpu_name,
            "dependencies": dict(cfg.cloud.dependency_versions),
            "allow_model_download": bool(job.get("options", {}).get("allow_model_download", False)),
            "allow_dependency_install": bool(job.get("options", {}).get("allow_dependency_install", False)),
            "deadline_epoch": soft_deadline,
            "server_deadline_epoch": server_deadline,
            "soft_deadline_epoch": soft_deadline,
            "time_budget_seconds": round(remaining_env_cfg, 3),
            "deadline_source": "aup_job_ledger",
            "min_inference_seconds": cfg.safety.min_inference_seconds,
        }
        env_bytes = (json.dumps(env_cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        env_path = f"{remote_dir}/{env_config_file}"
        env_trace: dict[str, Any] = {
            "operation": "upload_env_config",
            "path": env_path,
            "steps": [],
        }
        try:
            srv.set_diagnostic_context(stage="upload_env_config", target_workdir=remote_dir)
            self._arm_transport_deadline(soft_deadline, deadline_mono, "upload_env_config")
            try:
                env_info = srv.put_file_new(env_path, env_bytes, trace=env_trace)
            finally:
                self._clear_transport_deadline()
            job["remote"]["files"][env_path] = {
                "sha256": env_info["sha256"],
                "bytes": len(env_bytes),
                "kind": "env_config",
                "verified": bool(env_info.get("verified")),
                "status_code": env_info.get("status_code"),
                "path_verified": bool(env_info.get("path_verified")),
                "transfer_diagnostics": env_trace,
            }
            attempt["env_config_sha256"] = env_info["sha256"]
        except AupError:
            attempt["client_outcome"] = "upload_failed"
            attempt["finished_at"] = utc_now_iso()
            self._safe_save_job(job, "attempt_state_save")
            raise
        self._safe_save_job(job, "attempt_state_save")

        try:
            log_writer = _LogWriter(log_path, self.redactor, cfg.safety.max_log_bytes)
        except Exception as exc:
            self._record_persistence_error(job, "attempt_log_open", exc)
            log_writer = _NullLogWriter()
        else:
            if log_writer.open_error is not None:
                self._record_persistence_error(job, "attempt_log_open", log_writer.open_error)
        log_writer.write_line(f"=== AUP attempt {attempt_id} preflight, job {job['job_id']} ===")
        kernel_id: str | None = None
        try:
            try:
                srv.set_diagnostic_context(stage="start_kernel", target_workdir=remote_dir)
                self._arm_transport_deadline(soft_deadline, deadline_mono, "start_kernel")
                try:
                    kernel_model = srv.start_kernel(remote_dir)
                finally:
                    self._clear_transport_deadline()
                kernel_id = str(kernel_model["id"])
                job["kernel"] = {
                    "id": kernel_id,
                    "path": remote_dir,
                    "started_at": utc_now_iso(),
                    "released": False,
                    "release_error": None,
                }
                self._safe_save_job(job, "attempt_state_save")
                self._log_event(job, "kernel_started", kernel_id=kernel_id)
            except AupError as exc:
                attempt["client_outcome"] = "kernel_start_failed"
                attempt["finished_at"] = utc_now_iso()
                attempt["error_code"] = exc.code
                self._safe_save_job(job, "attempt_state_save")
                raise

            collector = _StreamCollector(log_writer, lambda ev: self._on_worker_progress(job, attempt_id, ev))
            preflight_code = self._build_execute_code(job["job_id"], remote_dir, worker["filename"], "preflight", env_config_file)
            remaining_preflight = self._require_dispatch_time(soft_deadline, deadline_mono, "execute_preflight")
            # 仅按实际剩余时间限时；不设置可能越过安全截止的最小 timeout 兜底。
            preflight_timeout = min(remaining_preflight, max(float(cfg.safety.kernel_start_timeout_s), 10.0))
            preflight_outcome = None
            preflight_error: BaseException | None = None
            try:
                srv.set_diagnostic_context(stage="execute_preflight", target_workdir=remote_dir)
                self._arm_transport_deadline(soft_deadline, deadline_mono, "execute_preflight")
                try:
                    preflight_outcome = srv.execute_code(
                        kernel_id,
                        preflight_code,
                        timeout=preflight_timeout,
                        hard_deadline=soft_deadline,
                        on_stream=collector.feed,
                        cancel_check=lambda: self.store.is_cancel_requested(job["job_id"]),
                        idle_grace_s=cfg.safety.kernel_idle_grace_s,
                    )
                finally:
                    self._clear_transport_deadline()
            except BaseException as exc:
                preflight_error = exc
            finally:
                collector.flush()
            if preflight_error is not None:
                if isinstance(preflight_error, KeyboardInterrupt):
                    raise TaskCancelledError("环境检查阶段收到用户中断")
                attempt["client_outcome"] = "preflight_failed"
                attempt["finished_at"] = utc_now_iso()
                attempt["error_code"] = getattr(preflight_error, "code", type(preflight_error).__name__)
                self._safe_save_job(job, "attempt_state_save")
                if isinstance(preflight_error, SystemExit):
                    raise preflight_error
                raise preflight_error
            preflight_result = collector.result
            if preflight_result is None:
                details = {"kernel_status": preflight_outcome.status if preflight_outcome else None, "kernel_errors": (preflight_outcome.error_messages if preflight_outcome else [])}
                err = EnvironmentCheckError("环境检查未返回 AUP_RESULT", details=details)
                attempt["client_outcome"] = "preflight_failed"
                attempt["finished_at"] = utc_now_iso()
                attempt["error_code"] = err.code
                self._safe_save_job(job, "attempt_state_save")
                raise err
            attempt["preflight_result"] = {
                k: preflight_result.get(k)
                for k in ("ok", "error_code", "message", "cache_mode", "cache_dir", "local_files_only", "gpu_device", "python_version", "torch_version", "rocm_hip_version", "gpu_free_gib", "gpu_total_gib", "free_disk_gib")
            }
            if preflight_result.get("ok") is not True:
                err = worker_error(
                    str(preflight_result.get("error_code") or "ENV_CHECK_FAILED"),
                    str(preflight_result.get("message") or "环境检查失败"),
                    details={k: preflight_result.get(k) for k in ("dependencies", "cache", "cache_mode", "gpu_device", "remaining_seconds") if k in preflight_result},
                )
                attempt["client_outcome"] = "preflight_failed"
                attempt["finished_at"] = utc_now_iso()
                attempt["error_code"] = err.code
                job["environment"] = {k: v for k, v in preflight_result.items() if k not in {"message"}}
                self._safe_save_job(job, "attempt_state_save")
                raise err
            job["environment"] = preflight_result
            job["gpu_device"] = preflight_result.get("gpu_device")
            job["state"] = STATE_ENV_CHECKED
            self._safe_save_job(job, "attempt_state_save")
            log_writer.write_line(
                f"=== preflight ok: cache_mode={preflight_result.get('cache_mode')} gpu={preflight_result.get('gpu_device')} ==="
            )
            attempt["environment_setup_seconds"] = round(time.monotonic() - attempt_started_mono, 3)

            # ---- build & upload infer config + requests -------------------
            remaining_infer_cfg = self._require_dispatch_time(soft_deadline, deadline_mono, "upload_infer_files")
            preflight_cache = preflight_result.get("cache") if isinstance(preflight_result.get("cache"), dict) else {}
            cache_info = {
                "cache_dir": preflight_result.get("cache_dir"),
                "local_files_only": bool(preflight_result.get("local_files_only")),
                "cache_mode": preflight_result.get("cache_mode"),
                "found": bool(preflight_cache.get("found")),
                "snapshot_path": preflight_cache.get("snapshot_path") or "",
            }
            infer_cfg = {
                "workdir": remote_dir,
                "worker_version": WORKER_VERSION,
                "attempt_id": attempt_id,
                "model": model_cfg,
                "generation": asdict(cfg.generation),
                "cache": cache_info,
                "deadline_epoch": soft_deadline,
                "server_deadline_epoch": server_deadline,
                "soft_deadline_epoch": soft_deadline,
                "time_budget_seconds": round(remaining_infer_cfg, 3),
                "deadline_source": "aup_job_ledger",
                "requests_file": requests_file,
                "answers_file": answers_file,
                "manifest_file": manifest_file,
                "min_inference_seconds": cfg.safety.min_inference_seconds,
                "generation_tps_floor": cfg.generation.generation_tps_floor,
            }
            infer_bytes = (json.dumps(infer_cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            requests_path = f"{remote_dir}/{requests_file}"
            config_path = f"{remote_dir}/{infer_config_file}"
            srv.set_diagnostic_context(stage="upload_infer_files", target_workdir=remote_dir)
            for path, data, kind in (
                (requests_path, pending_bytes, "requests"),
                (config_path, infer_bytes, "infer_config"),
            ):
                trace: dict[str, Any] = {
                    "operation": f"upload_{kind}",
                    "path": path,
                    "steps": [],
                }
                self._arm_transport_deadline(soft_deadline, deadline_mono, f"upload_{kind}")
                try:
                    info = srv.put_file_new(path, data, trace=trace)
                finally:
                    self._clear_transport_deadline()
                job["remote"]["files"][path] = {
                    "sha256": info["sha256"],
                    "bytes": len(data),
                    "kind": kind,
                    "verified": bool(info.get("verified")),
                    "status_code": info.get("status_code"),
                    "path_verified": bool(info.get("path_verified")),
                    "transfer_diagnostics": trace,
                }
            attempt["config_sha256"] = sha256_bytes(infer_bytes)
            attempt["request_count"] = len(pending_rows)
            attempt["client_outcome"] = "executing"
            job["state"] = STATE_RUNNING
            self._write_progress(job, "running", {"event": "infer_upload_complete"})
            self._safe_save_job(job, "attempt_state_save")
            self._log_event(job, "infer_starting", attempt_id=attempt_id, requests=len(pending_rows))
            log_writer.write_line(f"=== AUP attempt {attempt_id} inference, {len(pending_rows)} requests ===")

            # ---- execute infer (capture errors; always release kernel & salvage)
            infer_collector = _StreamCollector(log_writer, lambda ev: self._on_worker_progress(job, attempt_id, ev))
            exec_error: BaseException | None = None
            infer_outcome = None
            merged_after = None
            verify_info = None
            dl_error: BaseException | None = None
            remaining = self._require_dispatch_time(soft_deadline, deadline_mono, "execute_infer")
            # 与账本账期一致的单调时钟上限：墙钟回拨也不能延长已分配的运行时间。
            if deadline_mono is not None:
                remaining = max(0.0, min(remaining, deadline_mono - time.monotonic()))
            infer_code = self._build_execute_code(job["job_id"], remote_dir, worker["filename"], "infer", infer_config_file)
            try:
                try:
                    if remaining <= 0.05:
                        raise InferenceDeadlineError("距离安全截止时间不足，未开始推理")
                    srv.set_diagnostic_context(stage="execute_infer", target_workdir=remote_dir)
                    self._arm_transport_deadline(soft_deadline, deadline_mono, "execute_infer")
                    try:
                        infer_outcome = srv.execute_code(
                            kernel_id,
                            infer_code,
                            timeout=remaining,
                            hard_deadline=soft_deadline,
                            on_stream=infer_collector.feed,
                            cancel_check=lambda: self.store.is_cancel_requested(job["job_id"]),
                            idle_grace_s=cfg.safety.kernel_idle_grace_s,
                        )
                    finally:
                        self._clear_transport_deadline()
                except BaseException as exc:
                    exec_error = exc
                    if isinstance(exc, (InferenceTimeoutError, TaskCancelledError, KeyboardInterrupt, KernelConnectionError)):
                        try:
                            srv.interrupt_kernel(kernel_id)
                        except Exception:
                            pass
                        wait_brief = max(0.0, min(0.5, self._dispatch_remaining(soft_deadline, deadline_mono)))
                        if wait_brief > 0:
                            self._sleep(wait_brief)
                    if isinstance(exc, (SystemExit, GeneratorExit)):
                        raise
            finally:
                infer_collector.flush()
                self._clear_transport_deadline()
                self._release_kernel(job, srv, save=False)
                try:
                    transfer_started = time.monotonic()
                    try:
                        merged_after, verify_info = self._download_and_merge_attempt(job, cfg, rows, attempt, pending_rows, srv)
                    finally:
                        attempt["file_transfer_seconds"] = round(time.monotonic() - transfer_started, 3)
                except BaseException as dl_exc:
                    dl_error = dl_exc
                    attempt["download_error"] = {
                        "code": getattr(dl_exc, "code", type(dl_exc).__name__),
                        "message": _short_error(dl_exc, self.redactor),
                    }
                    if isinstance(dl_exc, AupError) and isinstance(dl_exc.details, dict):
                        if "transfer_diagnostics" in dl_exc.details:
                            attempt["download_error"]["transfer_diagnostics"] = dl_exc.details["transfer_diagnostics"]
                        if "failed_step" in dl_exc.details:
                            attempt["download_error"]["failed_step"] = dl_exc.details["failed_step"]
                if infer_collector.result is not None:
                    attempt["worker_result"] = {k: infer_collector.result.get(k) for k in ("ok", "status", "error_code", "message", "records_count", "ok_count", "error_count", "truncated_ids", "load_seconds")}
                if infer_outcome is not None:
                    attempt["kernel_exec_status"] = infer_outcome.status
                    if infer_outcome.error_messages:
                        attempt["kernel_errors"] = infer_outcome.error_messages[:5]
                if exec_error is not None:
                    attempt["exec_error"] = {
                        "code": getattr(exec_error, "code", type(exec_error).__name__),
                        "message": _short_error(exec_error, self.redactor),
                    }
                attempt["finished_at"] = utc_now_iso()
                attempt["elapsed_seconds"] = round(time.monotonic() - attempt_started_mono, 3)
                self._safe_save_job(job, "attempt_state_save")

            # ---- interpret execution / download outcome -------------------
            if isinstance(exec_error, KeyboardInterrupt):
                exec_error = TaskCancelledError("推理阶段收到用户中断")
            if dl_error is not None:
                if isinstance(dl_error, (SystemExit, GeneratorExit)):
                    raise dl_error
                if exec_error is None:
                    attempt["client_outcome"] = "download_failed"
                    self._safe_save_job(job, "attempt_state_save")
                    if isinstance(dl_error, AupError):
                        raise dl_error
                    raise _internal_error(dl_error, self.redactor)
                # Keep the execution error as primary; download failure is recorded.
                if not isinstance(exec_error, AupError):
                    exec_error = _internal_error(exec_error, self.redactor)
                exec_error.details.setdefault("download_error", attempt.get("download_error"))

            manifest_status = verify_info["status"] if verify_info is not None else "missing"
            manifest = verify_info.get("manifest") if verify_info else None
            merged_now = merged_after if merged_after is not None else self._read_merged(job, cfg, rows)
            unresolved_now = merged_now["stats"]["unresolved"]

            def _accept_completed() -> dict[str, Any]:
                attempt["client_outcome"] = "completed"
                attempt["ok_count"] = (manifest or {}).get("ok_count", merged_now["stats"]["ok"])
                attempt["error_count"] = (manifest or {}).get("error_count", merged_now["stats"]["error"])
                attempt["finished_at"] = attempt.get("finished_at") or utc_now_iso()
                self._safe_save_job(job, "attempt_state_save")
                self._log_event(job, "attempt_completed", attempt_id=attempt_id, ok=merged_now["stats"]["ok"], error=merged_now["stats"]["error"])
                return merged_now

            if manifest_status == "completed" and unresolved_now == 0:
                if exec_error is not None and not isinstance(exec_error, (InferenceTimeoutError, KernelConnectionError)):
                    # Cancel/timeouts requested at the very end when results are complete: cancellation still wins for cancel.
                    if isinstance(exec_error, TaskCancelledError):
                        attempt["client_outcome"] = "cancelled"
                        self._safe_save_job(job, "attempt_state_save")
                        raise exec_error
                return _accept_completed()

            if exec_error is not None:
                attempt["client_outcome"] = (
                    "cancelled"
                    if isinstance(exec_error, TaskCancelledError)
                    else "timeout"
                    if isinstance(exec_error, InferenceTimeoutError)
                    else "connection_lost"
                    if isinstance(exec_error, KernelConnectionError)
                    else "failed"
                )
                self._safe_save_job(job, "attempt_state_save")
                if isinstance(exec_error, AupError):
                    raise exec_error
                raise _internal_error(exec_error, self.redactor)

            if manifest is not None:
                code = manifest.get("error_code") or ""
                message = manifest.get("error_message") or f"worker 状态 {manifest_status}"
                if manifest_status == "load_error":
                    attempt["client_outcome"] = "model_load_failed"
                    self._safe_save_job(job, "attempt_state_save")
                    raise worker_error(code or "MODEL_LOAD_FAILED", message, details={"manifest_status": manifest_status})
                if manifest_status == "oom":
                    attempt["client_outcome"] = "oom"
                    self._safe_save_job(job, "attempt_state_save")
                    raise CudaOomError(message or "推理显存不足", details={"manifest_status": manifest_status})
                if manifest_status == "cancelled":
                    attempt["client_outcome"] = "cancelled"
                    self._safe_save_job(job, "attempt_state_save")
                    raise TaskCancelledError(message or "云端推理被中断")
                if manifest_status == "deadline":
                    attempt["client_outcome"] = "deadline"
                    self._safe_save_job(job, "attempt_state_save")
                    raise InferenceDeadlineError(
                        "达到安全截止时间，尚有请求未处理",
                        details={
                            "completion_note": "已下载并校验已生成结果，其余请求保留在 pending 中",
                            "remaining_unresolved": unresolved_now,
                        },
                    )
                if manifest_status == "error":
                    attempt["client_outcome"] = "worker_error"
                    self._safe_save_job(job, "attempt_state_save")
                    raise WorkerCrashError(message or "云端 worker 异常", details={"manifest_status": manifest_status})

            # Manifest missing or execution status error without completed manifest.
            if infer_outcome is not None and infer_outcome.status == "error":
                err = WorkerCrashError(
                    "云端 Kernel 执行返回错误，且未能验证完整结果",
                    details={"kernel_errors": infer_outcome.error_messages[:3]},
                )
            else:
                err = WorkerCrashError(
                    "推理进程异常结束：缺少完整 manifest 或结果不完整",
                    details={"manifest_status": manifest_status, "unresolved": unresolved_now},
                )
            attempt["client_outcome"] = "worker_error"
            attempt["error_code"] = err.code
            self._safe_save_job(job, "attempt_state_save")
            raise err
        except BaseException as exc:
            # Ensure kernel is always released and attempt metadata finalized.
            if kernel_id and not (job.get("kernel") or {}).get("released"):
                try:
                    self._release_kernel(job, srv, save=False)
                except Exception:
                    pass
            if attempt.get("finished_at") is None:
                attempt["finished_at"] = utc_now_iso()
            if attempt.get("client_outcome") in {"running", "executing"}:
                if isinstance(exc, KeyboardInterrupt):
                    attempt["client_outcome"] = "cancelled"
                else:
                    attempt["client_outcome"] = "failed"
            if isinstance(exc, AupError) and not attempt.get("error_code"):
                attempt["error_code"] = exc.code
            self._safe_save_job(job, "attempt_failure_state_save")
            if isinstance(exc, KeyboardInterrupt):
                raise TaskCancelledError("收到用户中断") from exc
            raise
        finally:
            log_writer.close()
            if log_writer.write_error is not None:
                self._record_persistence_error(job, "attempt_log_write", log_writer.write_error)

    def _run_server_workflow(
        self,
        job: dict[str, Any],
        cfg: AupConfig,
        rows: list[dict[str, Any]],
        pending_rows: list[dict[str, Any]],
        *,
        fresh_remote: bool,
    ) -> dict[str, Any]:
        if not pending_rows:
            return self._read_merged(job, cfg, rows)
        username = job.get("username")
        if not username:
            raise OwnershipError("任务缺少用户名，无法连接单用户服务器")
        server_deadline, soft_deadline = self._ledger_deadlines(job)
        now_wall = self._now()
        anchor_mono = self._deadline_mono_for(job, soft_deadline)
        deadline_mono = (anchor_mono if anchor_mono is not None
                         else time.monotonic() + max(0.0, soft_deadline - float(now_wall)))
        if self._dispatch_remaining(soft_deadline, deadline_mono) <= 1.0:
            raise InferenceDeadlineError(
                "距离任务账本安全截止时间不足，拒绝开始新的远端操作",
                details={"soft_deadline_epoch": soft_deadline, "now": now_wall,
                         "remaining_seconds": round(self._dispatch_remaining(soft_deadline, deadline_mono), 3)},
            )
        # Re-check the Hub-reported instance identity immediately before any
        # remote setup; the client guard also rechecks before every remote call.
        self._arm_transport_deadline(soft_deadline, deadline_mono, "verify_owned_instance")
        try:
            self._verify_owned_instance(job, cfg, str(username), purpose="workflow_start")
        finally:
            self._clear_transport_deadline()
        srv = self._make_server_client(job, cfg, str(username), guard=True)
        self._arm_transport_deadline(soft_deadline, deadline_mono, "prepare_remote")
        try:
            self._prepare_remote(job, cfg, srv, fresh=fresh_remote)
        finally:
            self._clear_transport_deadline()
        return self._execute_attempt(job, cfg, rows, pending_rows, srv, deadline_mono=deadline_mono)

    # -- run / submit --------------------------------------------------------
    def run_batch(
        self,
        input_path: str | Path,
        max_credits: float | int,
        *,
        execute: bool = False,
        dry_run: bool | None = None,
        allow_model_download: bool = False,
        allow_dependency_install: bool = False,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        command = "run"
        job: dict[str, Any] | None = None
        lock: ControlLock | None = None
        try:
            if dry_run is not None:
                if dry_run and execute:
                    raise ConfigError("--dry-run 与 --execute 不能同时使用")
                execute = not dry_run
            max_credits = _validate_max_credits(max_credits)
            input_info = read_requests(input_path, self.config)
            rows = input_info["rows"]
            if not execute:
                return self._dry_run(
                    input_info, rows, max_credits, output_dir, allow_model_download, allow_dependency_install
                )
            if output_dir is not None:
                prepare_output_dir(output_dir)
            # Reserve a job id and acquire the global control lock before touching cloud state.
            candidate_id = ""
            for _ in range(10):
                cand = self._job_id_factory()
                try:
                    validate_job_id(cand)
                except Exception:
                    continue
                if not self.store.job_exists(cand):
                    candidate_id = cand
                    break
            if not candidate_id:
                raise JobStateError("无法生成不冲突的 job_id")
            lock = self.store.control_lock(candidate_id, "run")
            lock.acquire()
            all_jobs, _ = self._launch_history()
            reused_records, reused_from, reuse_warnings, _ = self._collect_reused(self.config, rows, all_jobs)
            reused_ids = {str(r["id"]) for r in reused_records}
            pending_rows = [r for r in rows if str(r["id"]) not in reused_ids]
            job = self._new_job(
                job_type="batch",
                input_info=input_info,
                rows=rows,
                cfg=self.config,
                max_credits=max_credits,
                options={
                    "allow_model_download": allow_model_download,
                    "allow_dependency_install": allow_dependency_install,
                },
                job_id=candidate_id,
            )
            merged_reuse = merge_results(rows, reused_records, self.config, require_own_fields=True)
            hashes = write_results_files(self.store.job_dir(job["job_id"]), rows, merged_reuse)
            job["reuse"] = {
                "count": len(reused_records),
                "from_job_ids": reused_from,
                "ids": [str(r["id"]) for r in reused_records],
                "warnings": reuse_warnings,
            }
            job["results"].update(
                {
                    "stats": merged_reuse["stats"],
                    "truncated_ids": merged_reuse["truncated_ids"],
                    "files": hashes,
                }
            )
            self._save_job(job)
            self._log_event(job, "reuse_applied", count=len(reused_records), sources=reused_from)
            self._write_progress(job, "created", {"event": "job_created"})

            if not pending_rows:
                job["reused_all"] = True
                job["state"] = STATE_COMPLETED
                job["completed_at"] = utc_now_iso()
                self._save_job(job)
                job, final_error = self._finalize_batch_job(job, self.config, rows, None, False, None, output_dir)
                data = self._job_summary(job, self.config, rows)
                data["reused_all"] = True
                data["note"] = "全部请求均已存在校验通过的本地结果，本次未启动服务器、未消耗积分。"
                if final_error is not None:
                    return self._fail(command, final_error, job_id=job["job_id"], data=data)
                return self._ok(command, data, job_id=job["job_id"])

            primary_error: AupError | None = None
            cancelled = False
            stop_error: AupError | None = None
            try:
                self._start_server_for_job(job, self.config, max_credits)
                pending_now = self._read_merged(job, self.config, rows)["unresolved"]
                if pending_now:
                    self._run_server_workflow(job, self.config, rows, pending_now, fresh_remote=True)
            except KeyboardInterrupt:
                primary_error = TaskCancelledError("收到用户中断（Ctrl-C）")
                cancelled = True
            except AupError as exc:
                primary_error = exc
                if exc.code == "TASK_CANCELLED":
                    cancelled = True
            except Exception as exc:
                primary_error = _internal_error(exc, self.redactor)
            finally:
                try:
                    stop_error = self._cleanup_after_workflow(job, self.config)
                except Exception as exc:
                    self._record_persistence_error(job, "cleanup_unexpected", exc)
                    stop_error = StopFailedError(
                        "清理阶段发生未预期错误，请立即人工确认服务器状态",
                        details={"error": _short_error(exc, self.redactor)},
                    )
                try:
                    job, final_error = self._finalize_batch_job(
                        job, self.config, rows, primary_error, cancelled, stop_error, output_dir
                    )
                except Exception as exc:
                    self._record_persistence_error(job, "finalize_unexpected", exc)
                    final_error = LocalPersistenceError(
                        "任务最终化阶段发生未预期错误；请检查服务器关闭状态",
                        details={
                            "error": _short_error(exc, self.redactor),
                            "stop_error": stop_error.to_dict(self.redactor) if stop_error else None,
                        },
                    )
            data = self._job_summary(job, self.config, rows)
            if final_error is not None:
                return self._fail(command, final_error, job_id=job["job_id"], data=data)
            return self._ok(command, data, job_id=job["job_id"])
        except AupError as exc:
            return self._fail(command, exc, job_id=job["job_id"] if job else None)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job["job_id"] if job else None)
        finally:
            if lock is not None:
                lock.release()

    def submit_batch(self, input_path: str | Path, max_credits: float | int, **kwargs: Any) -> dict[str, Any]:
        return self.run_batch(input_path, max_credits, **kwargs)

    # -- progress / cancel / download / stop ---------------------------------
    def get_progress(self, job_id: str) -> dict[str, Any]:
        try:
            validate_job_id(job_id)
            job = self.store.load_job(job_id)
            view = self._result_view(job)
            stats = view["stats"]
            total = ok = err = pending = unresolved = percent = None
            if view.get("stats_source") != "unknown":
                total = int(job.get("request_count") or 0)
                ok = int(stats.get("ok", 0))
                err = int(stats.get("error", 0))
                resolved = ok + err
                pending = int(stats.get("pending", total - ok))
                unresolved = int(stats.get("unresolved", max(0, total - resolved)))
                completed = job.get("state") in {STATE_COMPLETED, STATE_COMPLETED_WITH_ERRORS}
                percent = round(resolved * 100.0 / total, 2) if total else (100.0 if completed else 0.0)
            progress_file = self.store.read_progress(job_id) or {}
            last_error = job.get("last_error")
            data = {
                "job_id": job_id,
                "state": job.get("state"),
                "active": is_job_unsettled(job),
                "cancel_requested": bool(job.get("cancel_requested") or self.store.is_cancel_requested(job_id)),
                "phase": progress_file.get("phase"),
                "last_event": progress_file.get("last_event"),
                "last_event_detail": progress_file.get("last_event_detail"),
                "ok": ok,
                "error": err,
                "pending": pending,
                "unresolved": unresolved,
                "total": total,
                "percent": percent,
                "stats_source": view.get("stats_source"),
                "stats_warning": view.get("stats_warning"),
                "truncated_ids": view["truncated_ids"],
                "average_tokens_per_second": stats.get("average_tokens_per_second"),
                "output_tokens": stats.get("output_tokens"),
                "peak_vram_allocated_gib": stats.get("peak_vram_allocated_gib"),
                "attempts": [
                    {
                        "attempt_id": a.get("attempt_id"),
                        "request_count": a.get("request_count"),
                        "client_outcome": a.get("client_outcome"),
                        "manifest_status": a.get("manifest_status"),
                        "ok_count": a.get("ok_count"),
                        "error_count": a.get("error_count"),
                    }
                    for a in (job.get("attempts") or [])
                ],
                "environment": {
                    "gpu_device": (job.get("environment") or {}).get("gpu_device"),
                    "cache_mode": (job.get("environment") or {}).get("cache_mode"),
                    "load_seconds": _progress_load_seconds(job),
                },
                "server": {
                    "owned": bool(((job.get("server") or {}).get("ownership") or {}).get("acquired")),
                    "stopped": (job.get("server") or {}).get("stopped"),
                    "stop_alert": stop_alert_active(job, self.store),
                },
                "last_error": last_error,
                "recovery_count": job.get("recovery_count", 0),
                "updated_at": job.get("updated_at"),
                "control_lock_owner": self.store.active_lock_owner(),
            }
            return self._ok("progress", data, job_id=job_id)
        except AupError as exc:
            return self._fail("progress", exc, job_id=job_id)
        except Exception as exc:
            return self._fail("progress", _internal_error(exc, self.redactor), job_id=job_id)

    def cancel_task(self, job_id: str) -> dict[str, Any]:
        try:
            validate_job_id(job_id)
            job = self.store.load_job(job_id)
            already_terminal = job.get("state") in TERMINAL_STATES and not is_job_unsettled(job)
            if already_terminal:
                return self._ok(
                    "cancel",
                    {
                        "job_id": job_id,
                        "state": job.get("state"),
                        "cancel_requested": bool(job.get("cancel_requested")),
                        "already_terminal": True,
                        "message": "任务已结束，无需取消",
                    },
                    job_id=job_id,
                )
            self.store.request_cancel(job_id)
            job["cancel_requested"] = True
            self._log_event(job, "cancel_requested")
            # If no runner holds the control lock, perform cleanup here.
            lock = self.store.try_acquire_control(job_id, "cancel")
            if lock is None:
                return self._ok(
                    "cancel",
                    {
                        "job_id": job_id,
                        "state": job.get("state"),
                        "cancel_requested": True,
                        "runner_active": True,
                        "message": "已写入取消标记；正在运行的进程会在当前步骤结束后中止 Kernel、保存已生成结果并关闭服务器。",
                    },
                    job_id=job_id,
                )
            try:
                job = self.store.load_job(job_id)
                job["cancel_requested"] = True
                cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
                if has_cancel_record(job) or unresolved_submission(job):
                    return self._finish_resource_check(job, cfg, "cancel")
                rows: list[dict[str, Any]] = []
                requests_path = self.store.job_dir(job_id) / "requests.jsonl"
                if job.get("job_type") == "batch" and requests_path.is_file():
                    rows = read_requests(requests_path, cfg)["rows"]
                job["state"] = STATE_RECOVERING
                self._safe_save_job(job, "cancel_state_save")
                stop_error: AupError | None = None
                merged = self._read_merged(job, cfg, rows) if rows else self._read_merged_fallback(job, [])
                try:
                    # Try to salvage only after re-verifying the exact owned instance.
                    server = job.get("server") or {}
                    ownership = server.get("ownership") or {}
                    username = job.get("username") or ownership.get("account")
                    if ownership.get("acquired") and username and rows:
                        user = self.hub.get_user()
                        entry = user.servers.get("")
                        expected = server.get("options") or {}
                        if entry is not None:
                            self._verify_entry_identity(
                                job, user, entry, purpose="cancel", expected_options=expected
                            )
                            srv = self._make_server_client(job, cfg, str(username), guard=True)
                            if (job.get("kernel") or {}).get("id") and not (job.get("kernel") or {}).get("released"):
                                self._release_kernel(job, srv, save=False)
                                self._sleep(min(0.3, cfg.safety.poll_interval_s))
                            merged = self._salvage_remote(job, cfg, srv, rows)
                        elif user.server_url or user.pending == "spawn":
                            error = OwnershipMismatchError(
                                "取消时 Hub 服务器状态异常或实例不可见，未触碰远端资源",
                                details={"pending": user.pending, "server_url_present": bool(user.server_url)},
                            )
                            self._mark_ownership_alert(job, error, event="ownership_mismatch_cancel")
                except AupError as exc:
                    job.setdefault("alerts", []).append({"type": "cancel_salvage_failed", "details": exc.to_dict(self.redactor)})
                    self._safe_save_job(job, "cancel_salvage_alert_save")
                stop_error = self._cleanup_after_workflow(job, cfg)
                job, final_error = self._finalize_batch_job(
                    job, cfg, rows, TaskCancelledError("任务已被用户取消"), True, stop_error, None
                )
                data = self._job_summary(job, cfg, rows)
                data["runner_active"] = False
                if final_error is not None:
                    return self._fail("cancel", final_error, job_id=job_id, data=data)
                return self._ok("cancel", data, job_id=job_id)
            finally:
                lock.release()
        except AupError as exc:
            return self._fail("cancel", exc, job_id=job_id)
        except Exception as exc:
            return self._fail("cancel", _internal_error(exc, self.redactor), job_id=job_id)

    def _salvage_remote(
        self, job: dict[str, Any], cfg: AupConfig, srv: JupyterServerClient, rows: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Download/salvage result files from our remote job dir for recorded attempts."""
        job_id = job["job_id"]
        remote_dir = (job.get("remote") or {}).get("dir") or f"{cfg.cloud.remote_root}/{job_id}"
        entries = srv.list_directory(remote_dir)
        if entries is None:
            self._log_event(job, "salvage_remote_dir_missing", path=remote_dir)
            return self._read_merged(job, cfg, rows)
        names = {str(e.get("name")) for e in entries if isinstance(e, dict)}
        discovered: dict[str, set[str]] = {}
        for name in names:
            m = re.fullmatch(r"answers-(a\d{2,4})\.jsonl", name)
            if m:
                discovered.setdefault(m.group(1), set()).add("answers")
                continue
            m = re.fullmatch(r"manifest-(a\d{2,4})\.json", name)
            if m:
                discovered.setdefault(m.group(1), set()).add("manifest")
        attempts_by_id = {str(a.get("attempt_id")): a for a in (job.get("attempts") or [])}
        row_by_id = {str(r["id"]): r for r in rows}
        for attempt_id in sorted(discovered):
            attempt = attempts_by_id.get(attempt_id)
            if attempt is None:
                self._log_event(job, "salvage_unknown_remote_files_skipped", attempt_id=attempt_id)
                continue
            if attempt.get("downloaded"):
                continue
            requested_ids = attempt.get("requested_ids") or []
            pending_rows = [row_by_id[rid] for rid in requested_ids if rid in row_by_id]
            if not pending_rows or not attempt.get("requests_sha256"):
                continue
            answers_path = f"{remote_dir}/{attempt['answers_file']}"
            manifest_path = f"{remote_dir}/{attempt['manifest_file']}"
            limit = cfg.safety.max_result_bytes
            try:
                manifest_bytes = self._download_remote_optional(srv, manifest_path, limit)
                answers_bytes = self._download_remote_optional(srv, answers_path, limit)
                verify_info = verify_attempt_result(
                    pending_rows,
                    attempt_id=attempt_id,
                    requests_sha256=attempt["requests_sha256"],
                    answers_bytes=answers_bytes,
                    manifest_bytes=manifest_bytes,
                    answers_filename=attempt["answers_file"],
                    manifest_filename=attempt["manifest_file"],
                    config=cfg,
                )
                records = read_result_records(self.store.job_dir(job_id))
                records.extend(verify_info["records"])
                merged = merge_results(rows, records, cfg, require_own_fields=True)
                hashes = write_results_files(self.store.job_dir(job_id), rows, merged)
                job.setdefault("results", {}).update(
                    {"stats": merged["stats"], "truncated_ids": merged["truncated_ids"], "files": hashes}
                )
                attempt["downloaded"] = bool(verify_info["records"])
                attempt["manifest_status"] = verify_info["status"]
                attempt["warnings"] = verify_info["warnings"]
                attempt["records_downloaded"] = len(verify_info["records"])
                attempt["salvaged_at"] = utc_now_iso()
                attempt["client_outcome"] = "salvaged"
                attempt["ok_count"] = sum(1 for r in verify_info["records"] if r["status"] == "ok")
                attempt["error_count"] = sum(1 for r in verify_info["records"] if r["status"] == "error")
                local_remote_dir = self.store.job_dir(job_id) / "remote"
                if answers_bytes is not None:
                    atomic_write_from_helper(local_remote_dir / attempt["answers_file"], answers_bytes)
                if manifest_bytes is not None:
                    atomic_write_from_helper(local_remote_dir / attempt["manifest_file"], manifest_bytes)
                self._log_event(
                    job,
                    "salvage_attempt",
                    attempt_id=attempt_id,
                    status=verify_info["status"],
                    records=len(verify_info["records"]),
                )
            except AupError as exc:
                self._log_event(job, "salvage_attempt_failed", attempt_id=attempt_id, error_code=exc.code)
                raise
        self._safe_save_job(job, "salvage_state_save")
        return self._read_merged(job, cfg, rows)

    def _salvage_local_only(self, job: dict[str, Any], cfg: AupConfig, rows: list[dict[str, Any]], srv: JupyterServerClient) -> dict[str, Any]:
        try:
            return self._salvage_remote(job, cfg, srv, rows)
        except AupError as exc:
            job.setdefault("alerts", []).append({"type": "salvage_failed", "details": exc.to_dict(self.redactor)})
            self._log_event(job, "salvage_failed", error_code=exc.code)
            return self._read_merged(job, cfg, rows)

    def recover_job(self, job_id: str, *, restart: bool = False) -> dict[str, Any]:
        command = "recover"
        lock: ControlLock | None = None
        job: dict[str, Any] | None = None
        try:
            validate_job_id(job_id)
            job = self.store.load_job(job_id)
            if job.get("state") in TERMINAL_STATES and not is_job_unsettled(job):
                cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
                data = self._recovery_summary(job, cfg)
                data["recovered"] = False
                data["already_terminal"] = True
                return self._ok(command, data, job_id=job_id)
            lock = self.store.control_lock(job_id, "recover")
            lock.acquire()
            job = self.store.load_job(job_id)
            cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
            if job.get("job_id") != job_id:
                raise OwnershipError("恢复任务编号不一致")
            if has_cancel_record(job) or job.get("close_after_claim") is True or unresolved_submission(job):
                if not has_cancel_record(job) and (job.get("server") or {}).get("stopped"):
                    self._require_release_receipt(job)
                return self._finish_resource_check(job, cfg, command)
            if job.get("cancel_requested") or self.store.is_cancel_requested(job_id) is True:
                job["cancel_requested"] = True
                error = self._cleanup_after_workflow(job, cfg)
                if error:
                    raise error
                job["state"] = STATE_CANCELLED
                self._safe_save_job(job, "recover_cancelled")
                return self._ok(command, self._recovery_summary(job, cfg), job_id=job_id)
            job.setdefault("recovery_count", 0)
            history_entry: dict[str, Any] = {
                "at": utc_now_iso(),
                "restart_requested": bool(restart),
                "state_before": job.get("state"),
            }
            job["recovery_history"] = list(job.get("recovery_history") or []) + [history_entry]
            job["state"] = STATE_RECOVERING
            self._save_job(job)
            self._log_event(job, "recover_started", restart=restart, state_before=history_entry["state_before"])

            rows: list[dict[str, Any]] = []
            if job.get("job_type") == "batch":
                requests_path = self.store.job_dir(job_id) / "requests.jsonl"
                if not requests_path.is_file():
                    raise JobStateError("任务缺少本地 requests.jsonl，无法恢复")
                rows = read_requests(requests_path, cfg)["rows"]
            max_credits = job.get("max_credits")
            if job.get("job_type") == "batch" and not _num(max_credits):
                raise JobStateError("任务缺少 max_credits，无法恢复")

            server = job.get("server") if isinstance(job.get("server"), dict) else {}
            expected_options = server.get("options") or self._options(cfg)
            user = self.hub.get_user()
            entry = user.servers.get("")
            stored_account = (
                (server.get("ownership") or {}).get("account")
                or job.get("username")
                or (job.get("preflight") or {}).get("username")
            )
            if stored_account and user.username != stored_account:
                error = OwnershipMismatchError(
                    "恢复时 Hub 返回账号与任务记录不一致，拒绝操作",
                    details={"observed_username": user.username, "stored_account": stored_account},
                )
                self._mark_ownership_alert(job, error, event="ownership_mismatch_recovery_account")
                self._safe_save_job(job, "recovery_alert_state_save")
                raise error

            # A process may have been interrupted after sending DELETE (state STOPPING).
            # Never try to attach to / run inference on a server that is already stopping.
            if entry is not None and entry.pending == "stop":
                if (server.get("ownership") or {}).get("acquired"):
                    self._verify_entry_identity(
                        job, user, entry, purpose="recovery_pending_stop", expected_options=expected_options
                    )
                stop_wait_deadline = self._now() + float(cfg.safety.stop_timeout_s)
                while entry is not None and entry.pending == "stop" and self._now() < stop_wait_deadline:
                    remaining_wait = stop_wait_deadline - self._now()
                    self._sleep(min(float(cfg.safety.poll_interval_s), max(0.01, remaining_wait)))
                    user = self.hub.get_user()
                    if stored_account and user.username != stored_account:
                        error = OwnershipMismatchError(
                            "等待停止期间 Hub 返回账号与任务记录不一致，拒绝继续",
                            details={"observed_username": user.username, "stored_account": stored_account},
                        )
                        self._mark_ownership_alert(job, error, event="ownership_mismatch_recovery_account")
                        self._safe_save_job(job, "recovery_alert_state_save")
                        raise error
                    entry = user.servers.get("")
                    if entry is not None and entry.pending == "stop" and (server.get("ownership") or {}).get("acquired"):
                        self._verify_entry_identity(
                            job, user, entry, purpose="recovery_pending_stop", expected_options=expected_options
                        )
                if entry is not None and entry.pending == "stop":
                    raise StopFailedError(
                        "服务器仍在停止中，尚未确认停止；请稍后重试 recover",
                        details={"pending": "stop"},
                    )

            if entry is None and (user.pending == "stop" or user.pending == "spawn" or user.server_url):
                raise StopFailedError(
                    "服务器状态尚未稳定（pending/server_url 仍存在），无法确认已停止；请稍后重试 recover",
                    details={"pending": user.pending, "server_url_present": bool(user.server_url)},
                )

            if entry is not None:
                ownership = server.setdefault("ownership", {})
                if ownership.get("acquired"):
                    # Re-verify account/options/started/url identity before any adoption,
                    # remote salvage or execution. Missing identity is refused + alerted.
                    self._verify_entry_identity(
                        job, user, entry, purpose="recovery", expected_options=expected_options
                    )
                else:
                    had_start_attempt = bool(server.get("start_requested_at"))
                    preflight_idle = bool((job.get("preflight") or {}).get("server_idle_before_start"))
                    if not had_start_attempt or not preflight_idle:
                        raise OwnershipError("缺少启动前空闲或启动请求记录，无法证明服务器所有权")
                    ambiguous = bool(server.get("start_ambiguous")) or server.get("start_response_status") not in (201, 202)
                    identity = self._validate_new_instance_claim(
                        user,
                        entry,
                        job,
                        expected_options,
                        ambiguous,
                        username=user.username,
                    )
                    evidence = (
                        "recovery_adopted(provider_receipt + pre_start_idle + start_request + options_match + account_match + stable_identity%s)"
                        % ("+ambiguous_started_verified" if ambiguous else "")
                    )
                    self._apply_ownership_claim(job, user.username, identity, evidence)
                    server = job["server"]
                    ownership = server.setdefault("ownership", {})
                server["options"] = expected_options
                server["stopped"] = False
                job["server"] = server
                if not server.get("start_requested_at"):
                    req_epoch = epoch_from_iso(entry.started) or self._now()
                    server["start_requested_at"] = req_epoch
                    server["start_requested_iso"] = iso_from_epoch(req_epoch)
                if entry.started:
                    server["started_at"] = entry.started
                job["username"] = user.username
                if entry.ready and entry.pending is None:
                    if not server.get("ready_at"):
                        server["ready_at"] = self._now()
                        server["ready_iso"] = iso_from_epoch(server["ready_at"])
                    if not server.get("soft_deadline_epoch"):
                        self._compute_deadlines(job, cfg)
                else:
                    # Server exists but not ready yet: wait with verified ownership.
                    self._wait_for_owned_server(user.username, job, expected_options, False)
                    self._compute_deadlines(job, cfg)
                self._safe_save_job(job, "recovery_attach_state_save")
                history_entry["server_running"] = True

                srv = self._make_server_client(job, cfg, user.username, guard=True)
                if job.get("job_type") == "server_only":
                    # Manual server job: adopt ownership and keep the server running for the user.
                    job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                    job["state"] = STATE_SERVER_READY
                    job["last_error"] = None
                    self._save_job(job)
                    data = self._job_summary(job, cfg, [])
                    data["recovered"] = True
                    data["recovery_action"] = "attached_to_running_server"
                    data["message"] = "已确认服务器所有权并保持运行；使用 stop --job-id 关闭。"
                    return self._ok(command, data, job_id=job_id)
                # Stop orphaned kernel from the interrupted process, then salvage outputs.
                if (job.get("kernel") or {}).get("id") and not (job.get("kernel") or {}).get("released"):
                    self._release_kernel(job, srv, save=False)
                    self._sleep(min(0.3, max(0.05, cfg.safety.poll_interval_s)))
                merged = self._salvage_local_only(job, cfg, rows, srv)
                unresolved = merged["unresolved"]
                history_entry["unresolved_after_salvage"] = len(unresolved)

                primary_error: AupError | None = None
                cancelled = False
                stop_error: AupError | None = None
                try:
                    if self.store.is_cancel_requested(job_id):
                        primary_error = TaskCancelledError("任务已被用户取消")
                        cancelled = True
                    elif unresolved and job.get("job_type") == "batch":
                        soft = float(server.get("soft_deadline_epoch") or 0)
                        if self._now() + 2.0 >= soft:
                            primary_error = InferenceDeadlineError(
                                "剩余时间不足以继续推理，已保存已生成结果",
                                details={"soft_deadline_epoch": soft, "unresolved": len(unresolved)},
                            )
                        else:
                            pending_now = unresolved
                            merged_now = self._run_server_workflow(job, cfg, rows, pending_now, fresh_remote=False)
                            if merged_now["stats"]["unresolved"] > 0 and not self.store.is_cancel_requested(job_id):
                                primary_error = WorkerCrashError("恢复执行后仍有未处理请求")
                except KeyboardInterrupt:
                    primary_error = TaskCancelledError("恢复阶段收到用户中断")
                    cancelled = True
                except AupError as exc:
                    primary_error = exc
                    if exc.code == "TASK_CANCELLED":
                        cancelled = True
                except Exception as exc:
                    primary_error = _internal_error(exc, self.redactor)
                finally:
                    stop_error = self._cleanup_after_workflow(job, cfg)
                    job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                    job, final_error = self._finalize_batch_job(
                        job, cfg, rows, primary_error, cancelled, stop_error, None
                    )
                data = self._job_summary(job, cfg, rows)
                data["recovered"] = True
                data["recovery_action"] = "attached_to_running_server"
                if final_error is not None:
                    return self._fail(command, final_error, job_id=job_id, data=data)
                return self._ok(command, data, job_id=job_id)

            # ---- no default server currently running ------------------------
            history_entry["server_running"] = False
            if server.get("start_requested_at") and not server.get("stopped") and not server.get("ownership", {}).get("acquired"):
                raise OwnershipError("启动结果及资源归属未知，保留预占并请人工核查")
            if server.get("ownership", {}).get("acquired") and not server.get("stopped"):
                # Validate the recorded ownership identity record before confirming
                # absence; missing identity is refused + alerted, not silently cleared.
                self._require_release_receipt(job)
                # Platform already stopped the server (runtime expiry or external stop).
                server["stopped"] = True
                server["stop_confirmed_at"] = iso_from_epoch(self._now())
                server["stop_alert"] = False
                server["stop_error"] = None
                job["server"] = server
                observed_delta = None
                try:
                    snap = self.hub.get_quota_snapshot(user=None)
                    job.setdefault("quota", {})["after"] = snap["balance"]
                    job["quota"]["after_at"] = iso_from_epoch(self._now())
                    before = job["quota"].get("before")
                    if _num(before) and _num(snap["balance"]):
                        job["quota"]["observed_debit"] = before - snap["balance"]
                        observed_delta = job["quota"]["observed_debit"]
                        job["quota"].setdefault(
                            "observed_debit_policy",
                            "reference_only_never_used_to_settle_or_release_budget",
                        )
                except AupError:
                    pass
                launch_id = server.get("launch_id")
                if launch_id:
                    self._update_launch_entry(
                        job,
                        str(launch_id),
                        {
                            "stop_confirmed_at": iso_from_epoch(self._now()),
                            "observed_balance_delta": observed_delta,
                            "balance_delta_note": "reference_only_not_used_for_settlement_or_budget_release",
                        },
                    )
            if (job.get("kernel") or {}).get("id") and not (job.get("kernel") or {}).get("released"):
                job["kernel"]["released"] = True
                job["kernel"]["release_note"] = "server_absent_during_recovery"
            job["username"] = user.username
            self._safe_save_job(job, "recovery_absent_state_save")
            merged = self._read_merged(job, cfg, rows) if rows else self._read_merged_fallback(job, rows)
            unresolved = merged["unresolved"]
            history_entry["unresolved_after_salvage"] = len(unresolved)

            if job.get("job_type") == "server_only":
                job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                job["state"] = STATE_STOPPED
                job["completed_at"] = utc_now_iso()
                job["last_error"] = None
                self._save_job(job)
                if rows:
                    job, _ = self._finalize_batch_job(job, cfg, rows, None, False, None, None)
                data = self._job_summary(job, cfg, rows)
                data["recovered"] = True
                data["recovery_action"] = "server_already_absent"
                return self._ok(command, data, job_id=job_id)

            if self.store.is_cancel_requested(job_id):
                job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                job, final_error = self._finalize_batch_job(
                    job, cfg, rows, TaskCancelledError("任务已被用户取消"), True, None, None
                )
                data = self._job_summary(job, cfg, rows)
                data["recovered"] = True
                data["recovery_action"] = "cancelled_while_server_absent"
                if final_error is not None:
                    return self._fail(command, final_error, job_id=job_id, data=data)
                return self._ok(command, data, job_id=job_id)

            if not unresolved:
                job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                job, final_error = self._finalize_batch_job(job, cfg, rows, None, False, None, None)
                data = self._job_summary(job, cfg, rows)
                data["recovered"] = True
                data["recovery_action"] = "completed_from_local_results"
                if final_error is not None:
                    return self._fail(command, final_error, job_id=job_id, data=data)
                return self._ok(command, data, job_id=job_id)

            if not restart:
                job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                err = AupError(
                    "服务器已停止且仍有未完成请求；默认不会自动重新启动，请显式使用 recover --restart 并重新校验预算",
                    code="RECOVERY_REQUIRES_RESTART",
                    details={"unresolved": len(unresolved), "unresolved_ids": [r["id"] for r in unresolved][:50]},
                )
                job, final_error = self._finalize_batch_job(job, cfg, rows, err, False, None, None)
                data = self._job_summary(job, cfg, rows)
                data["recovered"] = True
                data["recovery_action"] = "no_restart"
                return self._fail(command, final_error or err, job_id=job_id, data=data)

            # Explicit restart: per-launch ledger enforces the original task cap.
            # Balance differences are recorded as reference only and are never used
            # to settle a launch or release budget occupancy.
            if user.has_existing_server():
                raise ServerAlreadyRunningError("恢复重启前检测到已有服务器，拒绝启动")
            ledger_before_summary: dict[str, Any] | None = None
            committed_before = 0.0
            prior_debit: float | int = 0
            remaining_budget = float(max_credits)
            primary_error = None
            cancelled = False
            stop_error = None
            ledger_error: AupError | None = None
            try:
                # Validate the complete ledger + server/history evidence BEFORE
                # archiving the old server block or mutating any persisted state.
                ledger_before_summary = self._require_ledger_summary(job)
                committed_before = float(ledger_before_summary["committed_total"])
                remaining_budget = _money_round(float(max_credits) - committed_before)
                # Archive old server block only after ledger validation passed.
                if job.get("server"):
                    job.setdefault("server_history", []).append(copy.deepcopy(job["server"]))
                job["server"] = {}
                self._save_job(job)
                quota_now = self.hub.get_quota_snapshot(user)
                before_balance = (job.get("quota") or {}).get("before")
                if _num(before_balance) and _num(quota_now.get("balance")) and not quota_now.get("unlimited"):
                    prior_debit = max(0, before_balance - quota_now["balance"])
                history_entry["prior_observed_debit"] = prior_debit
                history_entry["observed_debit_reference_only"] = True
                history_entry["balance_difference_used_for_budget"] = False
                history_entry["ledger_before"] = ledger_before_summary
                history_entry["committed_before"] = committed_before
                history_entry["remaining_budget"] = remaining_budget
                history_entry["remaining_budget_before"] = remaining_budget
                self._start_server_for_job(job, cfg, max_credits)
                pending_now = self._read_merged(job, cfg, rows)["unresolved"]
                if pending_now:
                    self._run_server_workflow(job, cfg, rows, pending_now, fresh_remote=False)
            except BudgetExceededError as exc:
                ledger_error = exc
                primary_error = exc
            except KeyboardInterrupt:
                primary_error = TaskCancelledError("恢复重启阶段收到用户中断")
                cancelled = True
            except AupError as exc:
                primary_error = exc
                if exc.code == "TASK_CANCELLED":
                    cancelled = True
            except Exception as exc:
                primary_error = _internal_error(exc, self.redactor)
            finally:
                stop_error = self._cleanup_after_workflow(job, cfg)
                if primary_error is not None and not (job.get("server") or {}):
                    # The restart failed before any new server block was created:
                    # restore the archived (already stopped) server record for the report.
                    history = job.get("server_history") or []
                    if history:
                        job["server"] = history.pop()
                job["recovery_count"] = int(job.get("recovery_count") or 0) + 1
                job, final_error = self._finalize_batch_job(
                    job, cfg, rows, primary_error, cancelled, stop_error, None
                )
            data = self._job_summary(job, cfg, rows)
            data["recovered"] = True
            data["recovery_action"] = "restarted_server"
            if cancelled and ledger_before_summary is not None and (
                    data["launch_ledger"].get("launch_count") == ledger_before_summary.get("launch_count")):
                data["recovery_action"] = "cancelled_before_restart"
            data["cumulative_budget"] = {
                "max_credits": max_credits,
                "prior_observed_debit": prior_debit,
                "observed_debit_reference_only": True,
                "balance_difference_used_for_budget": False,
                "committed_before": committed_before,
                "remaining_budget": remaining_budget,
                "remaining_budget_before": remaining_budget,
                "remaining_budget_after": (data.get("launch_ledger") or {}).get("remaining_budget"),
                "ledger_before": ledger_before_summary if ledger_before_summary is not None else {"error": "BUDGET_LEDGER_INVALID"},
            }
            if ledger_error is not None:
                data["cumulative_budget"]["ledger_error"] = ledger_error.to_dict(self.redactor)
            if final_error is not None:
                return self._fail(command, final_error, job_id=job_id, data=data)
            return self._ok(command, data, job_id=job_id)
        except AupError as exc:
            # Best-effort: if we loaded a job and failed before finalize, persist last_error/alert
            # without claiming a new stop or touching an unverified server.
            if job is not None and not job.get("_recover_error_saved"):
                try:
                    current = self.store.load_job(job_id)
                    if current.get("state") not in TERMINAL_STATES or is_job_unsettled(current):
                        current["last_error"] = exc.to_dict(self.redactor)
                        if exc.code in {"OWNERSHIP_MISMATCH", "OWNERSHIP_UNCONFIRMED"}:
                            current.setdefault("alerts", []).append({"type": "recovery_blocked", "details": exc.to_dict(self.redactor)})
                            srv_cur = current.get("server") or {}
                            if isinstance(srv_cur, dict) and (srv_cur.get("start_requested_at") or (srv_cur.get("ownership") or {}).get("acquired")):
                                srv_cur["ownership_status"] = "unknown"
                                srv_cur["stop_alert"] = True
                                srv_cur["stop_error"] = exc.to_dict(self.redactor)
                                current["server"] = srv_cur
                        self._safe_save_job(current, "recovery_error_state_save")
                        if current.get("job_type") == "batch":
                            try:
                                cfg2 = _config_from_job_snapshot(self.config, current.get("config_snapshot") or {})
                                req = self.store.job_dir(job_id) / "requests.jsonl"
                                rows2 = read_requests(req, cfg2)["rows"] if req.is_file() else []
                                if current.get("state") in ACTIVE_STATES and not is_job_unsettled_server_running(current):
                                    pass
                            except Exception:
                                pass
                except Exception:
                    pass
            return self._fail(command, exc, job_id=job_id)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job_id)
        finally:
            if lock is not None:
                lock.release()

    def download_results(self, job_id: str, output_dir: str | Path | None = None) -> dict[str, Any]:
        command = "download"
        lock: ControlLock | None = None
        try:
            validate_job_id(job_id)
            job = self.store.load_job(job_id)
            cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
            rows: list[dict[str, Any]] = []
            if job.get("job_type") == "batch":
                req = self.store.job_dir(job_id) / "requests.jsonl"
                if req.is_file():
                    rows = read_requests(req, cfg)["rows"]
            if output_dir is not None:
                prepare_output_dir(output_dir)
            salvage_note = None
            server = job.get("server") or {}
            ownership = server.get("ownership") or {}
            if ownership.get("acquired") and not server.get("stopped") and rows:
                lock = self.store.try_acquire_control(job_id, "download")
                if lock is None:
                    salvage_note = "runner_active_no_remote_salvage"
                else:
                    try:
                        user = self.hub.get_user()
                        entry = user.servers.get("")
                        account = str(job.get("username") or ownership.get("account") or "")
                        if entry is None:
                            if user.server_url or user.pending == "spawn":
                                error = OwnershipMismatchError(
                                    "下载时 Hub 服务器状态异常或实例不可见，未触碰远端资源",
                                    details={"pending": user.pending, "server_url_present": bool(user.server_url)},
                                )
                                self._mark_ownership_alert(job, error, event="ownership_mismatch_download")
                                self._safe_save_job(job, "download_alert_state_save")
                                salvage_note = "ownership_mismatch_remote_not_touched"
                            else:
                                salvage_note = "server_absent"
                        else:
                            expected = server.get("options") or {}
                            try:
                                self._verify_entry_identity(
                                    job, user, entry, purpose="download", expected_options=expected
                                )
                            except AupError:
                                self._safe_save_job(job, "download_alert_state_save")
                                salvage_note = "ownership_mismatch_remote_not_touched"
                            else:
                                srv = self._make_server_client(job, cfg, account, guard=True)
                                self._salvage_local_only(job, cfg, rows, srv)
                                self._safe_save_job(job, "download_salvage_state_save")
                                salvage_note = "salvaged_from_running_server"
                    finally:
                        lock.release()
                        lock = None
            merged = self._read_merged(job, cfg, rows) if rows else self._read_merged_fallback(job, [])
            hashes = write_results_files(self.store.job_dir(job_id), rows, merged)
            job.setdefault("results", {}).update({"stats": merged["stats"], "truncated_ids": merged["truncated_ids"], "files": hashes})
            export_info = None
            if output_dir is not None:
                # Reports need to reflect refreshed stats; write report before export.
                self._build_and_write_report(job, cfg, rows)
                export_info = export_results(self.store.job_dir(job_id), output_dir)
            self._safe_save_job(job, "download_state_save")
            data = self._job_summary(job, cfg, rows)
            data["downloaded"] = True
            data["salvage_note"] = salvage_note
            if export_info is not None:
                data["export"] = export_info
            return self._ok(command, data, job_id=job_id)
        except AupError as exc:
            return self._fail(command, exc, job_id=job_id)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job_id)
        finally:
            if lock is not None:
                lock.release()

    def stop_server(self, job_id: str) -> dict[str, Any]:
        command = "stop"
        lock: ControlLock | None = None
        try:
            validate_job_id(job_id)
            job = self.store.load_job(job_id)
            cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
            server = job.get("server") or {}
            ownership = server.get("ownership") or {}
            if not ownership.get("acquired"):
                raise OwnershipError(
                    "该任务没有记录服务器所有权，拒绝发送关闭请求（不会关闭非本任务启动的服务器）",
                    details={"job_id": job_id},
                )
            try:
                self._recorded_ownership_identity(job, alert_purpose="ownership_invalid_stop")
            except AupError:
                self._safe_save_job(job, "stop_alert_state_save")
                raise
            if server.get("stopped") and not server.get("stop_alert"):
                self._require_release_receipt(job)
                return self._ok(
                    command,
                    {"job_id": job_id, "already_stopped": True, "stop_confirmations": server.get("stop_confirmed_at")},
                    job_id=job_id,
                )
            lock = self.store.try_acquire_control(job_id, "stop")
            if lock is None:
                # Runner is active: request cancellation, verify ownership identity then
                # ask Hub to stop without editing job state.
                self.store.request_cancel(job_id)
                user = self.hub.get_user()
                _rec, account = self._recorded_ownership_identity(job)
                if user.username != account:
                    error = OwnershipMismatchError(
                        "运行中任务的所有权账号与 Hub 当前账号不一致，拒绝关闭",
                        details={"observed_username": user.username, "ownership_account": account},
                    )
                    self._mark_ownership_alert(job, error, event="ownership_mismatch_stop_active_runner")
                    raise error
                entry = user.servers.get("")
                if entry is not None:
                    target = self._verify_entry_identity(
                        job,
                        user,
                        entry,
                        purpose="stop_active_runner",
                        expected_options=server.get("options") or {},
                    )
                    resp = self._conditional_stop(job, self.hub, user.username, target)
                    return self._ok(
                        command,
                        {
                            "job_id": job_id,
                            "runner_active": True,
                            "stop_request_sent": True,
                            "stop_response": resp,
                            "message": "已请求运行中的进程取消并发送关闭请求；最终状态由运行进程确认。",
                        },
                        job_id=job_id,
                    )
                if user.server_url or user.pending == "spawn":
                    error = OwnershipMismatchError(
                        "Hub 服务器状态异常或实例不可见，拒绝发送关闭请求",
                        details={"pending": user.pending, "server_url_present": bool(user.server_url)},
                    )
                    self._mark_ownership_alert(job, error, event="ownership_mismatch_stop_active_runner")
                    raise error
                return self._ok(
                    command,
                    {"job_id": job_id, "runner_active": True, "stop_request_sent": False, "message": "服务器当前不可见，停机未确认，等待运行进程确认"},
                    job_id=job_id,
                )
            try:
                # Re-load after lock acquisition.
                job = self.store.load_job(job_id)
                cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
                server = job.get("server") or {}
                username = job.get("username")
                if not username:
                    user = self.hub.get_user()
                    username = user.username
                    job["username"] = username
                stop_error: AupError | None = None
                try:
                    self._stop_owned_server(job, cfg, username)
                except AupError as exc:
                    stop_error = exc
                    server = job.get("server") or {}
                    server["stop_alert"] = True
                    if not server.get("stop_error"):
                        server["stop_error"] = exc.to_dict(self.redactor)
                    job["server"] = server
                rows = []
                req_path = self.store.job_dir(job_id) / "requests.jsonl"
                if job.get("job_type") == "batch" and req_path.is_file():
                    rows = read_requests(req_path, cfg)["rows"]
                final_error: AupError | None = None
                if stop_error is None:
                    if job.get("state") in {STATE_COMPLETED, STATE_COMPLETED_WITH_ERRORS, STATE_PARTIAL, STATE_FAILED, STATE_CANCELLED}:
                        # Server was left behind after a terminal failure; preserve outcome but clear alert.
                        if rows:
                            job, final_error = self._finalize_batch_job(job, cfg, rows, None, False, None, None)
                        else:
                            job["completed_at"] = job.get("completed_at") or utc_now_iso()
                            save_exc = self._safe_save_job(job, "stop_state_save")
                            if save_exc is not None:
                                final_error = LocalPersistenceError(
                                    "服务器已确认关闭，但本地最终状态写入失败",
                                    details={"error": _short_error(save_exc, self.redactor)},
                                )
                    else:
                        job["state"] = STATE_STOPPED
                        job["completed_at"] = utc_now_iso()
                        if rows:
                            job, final_error = self._finalize_batch_job(job, cfg, rows, None, False, None, None)
                        else:
                            save_exc = self._safe_save_job(job, "stop_state_save")
                            if save_exc is not None:
                                final_error = LocalPersistenceError(
                                    "服务器已确认关闭，但本地最终状态写入失败",
                                    details={"error": _short_error(save_exc, self.redactor)},
                                )
                else:
                    job["state"] = STATE_STOP_FAILED
                    job["last_error"] = stop_error.to_dict(self.redactor)
                    if rows:
                        try:
                            self._build_and_write_report(job, cfg, rows)
                        except Exception as exc:
                            self._record_persistence_error(job, "report_write", exc)
                    self._safe_save_job(job, "stop_failed_state_save")
                data = self._job_summary(job, cfg, rows)
                data["stopped"] = bool((job.get("server") or {}).get("stopped"))
                data["runner_active"] = False
                if stop_error is not None:
                    return self._fail(command, stop_error, job_id=job_id, data=data)
                if final_error is not None:
                    return self._fail(command, final_error, job_id=job_id, data=data)
                return self._ok(command, data, job_id=job_id)
            finally:
                lock.release()
        except AupError as exc:
            return self._fail(command, exc, job_id=job_id)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job_id)
        finally:
            if lock is not None:
                lock.release()

    # -- manual server start API --------------------------------------------
    def start_server(self, max_credits: float | int, *, runtime_minutes: int | None = None, gpu_selection: str | None = None) -> dict[str, Any]:
        return self._start_resource(max_credits, runtime_minutes, gpu_selection, close_after_claim=False)

    def _finish_resource_check(self, job, cfg, command):
        error = self._cleanup_after_workflow(job, cfg)
        server = job.get("server") or {}
        cancelled = confirmed_cancellation(job)
        if not error and not (server.get("stopped") or cancelled):
            error = StopFailedError("未取得本次申请的关闭或取消证明，需人工核查")
            server["stop_alert"] = True
        if error:
            job["state"] = STATE_STOP_FAILED
            job["last_error"] = error.to_dict(self.redactor)
        else:
            job["state"] = STATE_STOPPED if server.get("stopped") else STATE_CANCELLED
            if cancelled:
                job["last_error"] = None
            job["completed_at"] = utc_now_iso()
        save_error = self._safe_save_job(job, "resource_check_complete")
        if save_error and not error:
            error = LocalPersistenceError("资源检查终态保存失败，请按原任务核查")
        data = self._recovery_summary(job, cfg)
        data["resource_check"] = {"released": bool(server.get("stopped")) and not error,
                                  "cancel_confirmed": cancelled,
                                  "billing_confirmed": False}
        if error:
            return self._fail(command, error, job_id=job["job_id"], data=data)
        return self._ok(command, data, job_id=job["job_id"])

    def check_resource_cycle(self, max_credits):
        """Phase one only: no model, workspace access or inference. Remote start stays locked."""
        return self._start_resource(max_credits, None, None, close_after_claim=True)

    def _start_resource(self, max_credits, runtime_minutes, gpu_selection, *, close_after_claim):
        command = "resource_check" if close_after_claim else "start"
        job: dict[str, Any] | None = None
        lock: ControlLock | None = None
        try:
            max_credits = _validate_max_credits(max_credits)
            cfg = self.config
            overrides: dict[str, Any] = {}
            if runtime_minutes is not None:
                overrides["runtime_minutes"] = runtime_minutes
            if gpu_selection is not None:
                overrides["gpu_selection"] = gpu_selection
            if overrides:
                cfg = _override_config(cfg, **overrides)
            candidate_id = ""
            for _ in range(10):
                cand = self._job_id_factory()
                try:
                    validate_job_id(cand)
                except Exception:
                    continue
                if not self.store.job_exists(cand):
                    candidate_id = cand
                    break
            if not candidate_id:
                raise JobStateError("无法生成不冲突的 job_id")
            lock = self.store.control_lock(candidate_id, "start_server")
            lock.acquire()
            self._launch_history()
            # Create job with forced id (same id as the control lock owner metadata).
            job = self._new_job(
                job_type="server_only",
                input_info=None,
                rows=[],
                cfg=cfg,
                max_credits=max_credits,
                options={},
                job_id=candidate_id,
            )
            if close_after_claim:
                job["close_after_claim"] = True
            primary_error: AupError | None = None
            stop_error: AupError | None = None
            try:
                self._start_server_for_job(job, cfg, max_credits)
            except AupError as exc:
                primary_error = exc
            except Exception as exc:
                primary_error = _internal_error(exc, self.redactor)
            if primary_error is not None:
                # Resolve pending applications too. Lost responses can still create resources.
                stop_error = self._cleanup_after_workflow(job, cfg)
                failure_state = STATE_CANCELLED if isinstance(primary_error, TaskCancelledError) else STATE_FAILED
                job["state"] = STATE_STOP_FAILED if stop_error else failure_state
                job["last_error"] = (stop_error or primary_error).to_dict(self.redactor)
                job["completed_at"] = utc_now_iso()
                self._safe_save_job(job, "start_failure_state_save")
                data = self._job_summary(job, cfg, [])
                return self._fail(command, stop_error or primary_error, job_id=job["job_id"], data=data)
            if close_after_claim:
                return self._finish_resource_check(job, cfg, command)
            job["state"] = STATE_SERVER_READY
            save_exc = self._safe_save_job(job, "server_ready_state_save")
            if save_exc is not None:
                # Manual start must not leave an unpersisted billable server behind.
                stop_error = self._cleanup_after_workflow(job, cfg)
                persistence_error = LocalPersistenceError(
                    "服务器已启动但本地所有权状态写入失败；已尝试安全关闭服务器",
                    details={
                        "error": _short_error(save_exc, self.redactor),
                        "stop_confirmed": bool((job.get("server") or {}).get("stopped")),
                        "persistence_errors": list(job.get("persistence_errors") or []),
                    },
                )
                job["state"] = STATE_STOP_FAILED if stop_error else STATE_FAILED
                final_err = stop_error or persistence_error
                job["last_error"] = final_err.to_dict(self.redactor)
                job["completed_at"] = utc_now_iso()
                self._safe_save_job(job, "start_persistence_failed_state_save")
                data = self._job_summary(job, cfg, [])
                if stop_error is not None:
                    data["persistence_error"] = persistence_error.to_dict(self.redactor)
                return self._fail(command, final_err, job_id=job["job_id"], data=data)
            data = self._job_summary(job, cfg, [])
            data["message"] = "服务器已启动并由该任务记录所有权；请使用 stop --job-id 关闭。"
            return self._ok(command, data, job_id=job["job_id"])
        except AupError as exc:
            return self._fail(command, exc, job_id=job["job_id"] if job else None)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job["job_id"] if job else None)
        finally:
            if lock is not None:
                lock.release()

    # -- verified settlement evidence (never inferred from balance delta) ----
    def _find_launch_server_record(
        self, job: Mapping[str, Any], launch_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        server = job.get("server")
        if isinstance(server, dict) and server and server.get("launch_id") == launch_id:
            return server, "server"
        history = job.get("server_history")
        if isinstance(history, list):
            for idx in range(len(history) - 1, -1, -1):
                block = history[idx]
                if isinstance(block, dict) and block.get("launch_id") == launch_id:
                    return block, f"server_history[{idx}]"
        return None, None

    def _persist_settlement_alert(self, job: dict[str, Any], alert: Mapping[str, Any]) -> None:
        alerts = job.setdefault("alerts", [])
        if isinstance(alerts, list) and len(alerts) < 100:
            alerts.append(dict(alert))
        self._safe_save_job(job, "settlement_alert_state_save")
        self._safe_log_event(
            job,
            str(alert.get("type") or "settlement_alert"),
            launch_id=alert.get("launch_id"),
            reason=alert.get("reason"),
        )

    def _validate_settlement_binding(
        self,
        job: Mapping[str, Any],
        launch_id: str,
        entry: Mapping[str, Any],
        block: Mapping[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        issues: list[str] = []
        ownership = block.get("ownership")
        if not isinstance(ownership, Mapping):
            ownership = {}
        if ownership.get("acquired") is not True:
            issues.append("ownership_not_acquired")
        account = ownership.get("account")
        if not isinstance(account, str) or not account.strip():
            issues.append("ownership_account_missing")
            account = ""
        if block.get("account") is not None and block.get("account") != account:
            issues.append("server_account_mismatch")
        if entry.get("observed_account") != account:
            issues.append("launch_account_binding_mismatch")
        norm_block, block_issues = self._normalize_recorded_identity(ownership.get("identity"), account)
        issues.extend(f"ownership_{x}" for x in block_issues)
        if block.get("identity") is not None:
            norm_server, server_issues = self._normalize_recorded_identity(block.get("identity"), account)
            issues.extend(f"server_{x}" for x in server_issues)
            if norm_block is not None and norm_server is not None and not self._identities_equal(norm_block, norm_server):
                issues.append("server_identity_mismatch")
        norm_entry, entry_issues = self._normalize_recorded_identity(entry.get("observed_identity"), account)
        issues.extend(f"launch_{x}" for x in entry_issues)
        if norm_block is not None and norm_block.get("started_epoch") is None:
            issues.append("instant_started_invalid")
        if norm_entry is not None and norm_entry.get("started_epoch") is None:
            issues.append("launch_started_invalid")
        if norm_block is not None and norm_entry is not None and not self._identities_equal(norm_block, norm_entry):
            issues.append("launch_identity_binding_mismatch")
        if norm_block is not None:
            block_started = block.get("started_at")
            if block_started is not None:
                parsed = epoch_from_iso(block_started)
                if parsed is None or abs(parsed - float(norm_block["started_epoch"])) > 1e-3:
                    issues.append("server_started_at_mismatch")
            if block.get("url") is not None and block.get("url") != norm_block.get("url"):
                issues.append("server_url_mismatch")
        if norm_entry is not None:
            entry_started = entry.get("server_started_at")
            if entry_started is not None:
                parsed = epoch_from_iso(entry_started)
                if parsed is None or abs(parsed - float(norm_entry["started_epoch"])) > 1e-3:
                    issues.append("launch_started_at_mismatch")
        if entry.get("launch_id") != launch_id or block.get("launch_id") != launch_id:
            issues.append("launch_id_binding_mismatch")
        # Deduplicate while preserving order.
        deduped: list[str] = []
        for issue in issues:
            if issue not in deduped:
                deduped.append(issue)
        if deduped or norm_block is None or not account:
            error = OwnershipMismatchError(
                f"最终结算无法绑定到指定启动记录及实例身份，拒绝登记；{_MANUAL_VERIFY_HINT}",
                details={
                    "reason": "instance_identity_binding_failed",
                    "launch_id": launch_id,
                    "issues": deduped or ["identity_unavailable"],
                    "manual_verification_required": True,
                },
            )
            self._persist_settlement_alert(
                job,
                {
                    "type": "settlement_rejected",
                    "reason": "instance_identity_binding_failed",
                    "launch_id": launch_id,
                    "code": error.code,
                    "issues": deduped,
                    "at": utc_now_iso(),
                },
            )
            raise error
        return account, norm_block

    def _release_binding(self, job, entry, block):
        """Bind the selected launch, including historical ones, never the latest by default."""
        own = block.get("ownership") or {}
        identity = entry.get("observed_identity") or {}
        account = entry.get("observed_account")
        origin = entry.get("provider_origin")
        request = entry.get("request_id")
        launch = entry.get("launch_id")
        iid = identity.get("instance_id")
        key = (origin, account, job.get("job_id"), launch, request, iid)
        if not all(type(value) is str and value and value.strip() == value for value in key):
            return None
        history = job.get("server_history") or []
        records = [job.get("server"), *history]
        launches = job["launch_ledger"]["launches"]
        if (sum(isinstance(b, dict) and b.get("launch_id") == launch for b in records) != 1
                or sum(e.get("request_id") == request for e in launches) != 1
                or own.get("acquired") is not True or launch != block.get("launch_id")
                or origin != self.hub.hub_api_base or origin != own.get("provider_origin")
                or not (account == own.get("account") == block.get("account") == job.get("username"))
                or not (request == block.get("request_id") == own.get("request_id"))
                or iid != (own.get("identity") or {}).get("instance_id")):
            return None
        return LaunchReceipt(*key, released=True)

    def _verified_invoice(self, job, entry, block, cost, source, reference):
        # This path is also used when reading a ledger. It must stay offline.
        try:
            binding = self._release_binding(job, entry, block)
            if binding is None:
                return None
            proof = self.hub.verified_local_settlement(binding.request_id)
            if (type(proof) is SettlementReceipt and type(proof.release) is LaunchReceipt
                    and proof.release.released is True and proof.release == binding
                    and _valid_settlement_reference(proof.billing_stop_reference)
                    and proof.final_reference == reference and proof.source == source
                    and _num(proof.actual_cost) and proof.actual_cost == cost):
                return proof
        except Exception:
            pass
        return None

    def _confirm_settlement_stopped(self, job, entry, block, cost, source, reference):
        """Caller input cannot prove release, end of billing or final amount."""
        reason = "unconfirmed_release"
        try:
            expected = self._release_binding(job, entry, block)
            if expected is not None and not block.get("stop_alert"):
                live = self.hub.verified_launch_receipt(expected.request_id)
                if type(live) is LaunchReceipt and live.released is True and live == expected:
                    reason = "unverified_invoice"
                    bill = self._verified_invoice(job, entry, block, cost, source, reference)
                    if bill is not None:
                        reason = "conflicting_user_state"
                        user = self.hub.get_user()
                        if (user.username == expected.account and not user.pending
                                and not user.server_url and user.servers.get("") is None):
                            return bill
        except Exception:
            reason = "verification_unavailable"
        self._persist_settlement_alert(job, {
            "type": "settlement_blocked", "reason": reason, "launch_id": entry["launch_id"],
            "manual_verification_required": True, "at": utc_now_iso(),
        })
        raise SettlementRejectedError("释放、停费或最终账单证据不完整，保留预占",
                                      details={"reason": reason})

    def _settlement_result(self, job, cfg, launch_id, *, idempotent):
        """Both write paths project one final effective ledger, never the pre-save budget."""
        snapshot = self._ledger_summary_for_output(job)
        rows = snapshot.get("launches") or []
        target = next((row for row in rows if row.get("launch_id") == launch_id), None)
        confirmed = bool(target and target.get("effective_status") == "settled"
                         and not snapshot.get("error"))
        result = {
            "launch_id": launch_id, "record_saved": True, "idempotent": idempotent,
            "settlement_confirmed": confirmed, "resubmit": False,
            "committed_total": snapshot.get("committed_total"),
            "remaining_budget": snapshot.get("remaining_budget"),
        }
        data = {"launch_ledger": snapshot, "settlement": result}
        if not confirmed:
            error = SettlementRejectedError(
                "登记记录已保存，当前结清未确认。请核查账本与凭证，不要重复提交。",
                details={"reason": "saved_settlement_unconfirmed", "launch_id": launch_id,
                         "manual_verification_required": True, "retryable": False},
            )
            return self._fail("settlement", error, job_id=job["job_id"], data=data)
        evidence = target["settlement_evidence"]
        result.update(
            actual_cost=target["actual_cost"], source=evidence["source"],
            reference=evidence["reference"], verification_mode=evidence["verification_mode"],
            verification_capability=evidence.get("verification_capability"),
            stop_confirmation_method=evidence["stop_confirmation"]["method"],
        )
        summary = self._job_summary(job, cfg, None, ledger_snapshot=snapshot)
        summary.update(data)
        return self._ok("settlement", summary, job_id=job["job_id"])

    def record_verified_settlement(
        self,
        job_id: str,
        launch_id: str,
        actual_cost: float | int,
        *,
        source: str = "platform_billing",
        reference: str | None = None,
    ) -> dict[str, Any]:
        """Match a caller reference against independent release and billing proof."""
        command = "settlement"
        lock: ControlLock | None = None
        try:
            validate_job_id(job_id)
            if not isinstance(launch_id, str) or not launch_id.strip():
                raise JobStateError("launch_id 必须是非空字符串")
            launch_id = launch_id.strip()
            if not _num(actual_cost) or actual_cost < 0:
                raise SettlementRejectedError(
                    "actual_cost 必须是非负有限数字（不接受负数、NaN、Infinity、布尔值或字符串）",
                    details={"reason": "invalid_actual_cost"},
                )
            try:
                cost_value = _money_round(actual_cost)
            except ValueError as exc:
                raise SettlementRejectedError(
                    "actual_cost 超出可表示范围或精度规则不合法",
                    details={"reason": "invalid_actual_cost"},
                ) from exc
            source_norm, verification_mode = _normalize_settlement_source(source)
            if source_norm is None or verification_mode is None:
                raise SettlementRejectedError(
                    "结算证据 source 必须是受支持的账单引用来源或人工核验来源",
                    details={
                        "reason": "invalid_or_unknown_source",
                        "supported_sources": sorted(_PLATFORM_SOURCES | _MANUAL_SOURCES),
                    },
                )
            ref_norm = _valid_settlement_reference(reference)
            if ref_norm is None:
                raise SettlementRejectedError(
                    "结算证据缺少可追溯的有效 reference（非空账单/工单引用，4-160 位安全字符）；URL 或 verified 标志不能替代账单依据",
                    details={"reason": "missing_or_invalid_reference"},
                )
            lock = self.store.try_acquire_control(job_id, "settlement")
            if lock is None:
                raise LockBusyError("另一个本地任务正在运行或恢复中，无法登记结算证据", details={"job_id": job_id})
            job = self.store.load_job(job_id)
            if job.get("job_id") != job_id:
                raise SettlementRejectedError("请求任务与账本不一致")
            cfg = _config_from_job_snapshot(self.config, job.get("config_snapshot") or {})
            ledger = job.get("launch_ledger")
            launches = ledger.get("launches") if isinstance(ledger, dict) else None
            entry: dict[str, Any] | None = None
            if isinstance(launches, list):
                for item in launches:
                    if isinstance(item, dict) and item.get("launch_id") == launch_id:
                        entry = item
                        break
            if entry is None:
                raise JobStateError("未找到对应的启动记录", details={"job_id": job_id, "launch_id": launch_id})
            if entry.get("outcome") == "rejected" or entry.get("settlement_status") in ("not_created", "rejected"):
                raise JobStateError("未创建/已拒绝的启动不能登记结算费用", details={"launch_id": launch_id})
            block, block_label = self._find_launch_server_record(job, launch_id)
            if block is None or block_label is None:
                error = OwnershipMismatchError(
                    f"未找到与该启动记录绑定的服务器实例记录，无法验证实例身份；拒绝最终结算；{_MANUAL_VERIFY_HINT}",
                    details={
                        "reason": "launch_server_record_missing",
                        "launch_id": launch_id,
                        "manual_verification_required": True,
                    },
                )
                self._persist_settlement_alert(
                    job,
                    {
                        "type": "settlement_rejected",
                        "reason": "launch_server_record_missing",
                        "launch_id": launch_id,
                        "code": error.code,
                        "at": utc_now_iso(),
                    },
                )
                raise error
            account, identity = self._validate_settlement_binding(job, launch_id, entry, block)
            summary_before = self._require_ledger_summary(job)
            entry_upper_bound = entry.get("estimated_upper_bound")
            if not _num(entry_upper_bound) or cost_value > float(entry_upper_bound) + _MONEY_EPS:
                raise SettlementRejectedError(
                    "actual_cost 超过该次启动冻结的预估费用上界，金额不合理；拒绝最终结算",
                    details={
                        "reason": "actual_cost_exceeds_upper_bound",
                        "launch_id": launch_id,
                        "actual_cost": cost_value,
                        "estimated_upper_bound": entry_upper_bound,
                    },
                )

            # Explicit duplicate handling: identical settled request is idempotent;
            # any conflicting duplicate is rejected, alerted and changes nothing.
            if entry.get("settlement_status") == "settled":
                existing_actual = entry.get("actual_cost")
                if existing_actual is None:
                    existing_actual = entry.get("verified_actual_cost")
                existing_ev = entry.get("settlement_evidence")
                existing_valid = self._settlement_evidence_valid(job, entry, existing_actual, existing_ev)
                same_request = False
                effective = next(row for row in summary_before["launches"] if row["launch_id"] == launch_id)
                if existing_valid and effective["effective_status"] == "settled" and isinstance(existing_ev, Mapping):
                    ev_source, ev_mode = _normalize_settlement_source(existing_ev.get("source"))
                    ev_ref = _valid_settlement_reference(existing_ev.get("reference"))
                    same_request = bool(
                        _money_equal(existing_actual, cost_value)
                        and ev_source == source_norm
                        and ev_mode == verification_mode
                        and existing_ev.get("verification_mode") == verification_mode
                        and ev_ref == ref_norm
                    )
                if same_request:
                    return self._settlement_result(job, cfg, launch_id, idempotent=True)
                error = SettlementConflictError(
                    "该启动记录已结算，但重复结算请求的费用/来源/引用不一致；拒绝覆盖并已告警",
                    details={
                        "reason": "conflicting_settlement",
                        "launch_id": launch_id,
                        "existing": {
                            "actual_cost": existing_actual,
                            "source": existing_ev.get("source") if isinstance(existing_ev, Mapping) else None,
                            "reference": existing_ev.get("reference") if isinstance(existing_ev, Mapping) else None,
                            "evidence_valid": existing_valid,
                        },
                        "attempted": {
                            "actual_cost": cost_value,
                            "source": source_norm,
                            "reference": ref_norm,
                        },
                        "manual_verification_required": True,
                    },
                )
                self._persist_settlement_alert(
                    job,
                    {
                        "type": "settlement_conflict",
                        "reason": "conflicting_settlement",
                        "launch_id": launch_id,
                        "code": error.code,
                        "at": utc_now_iso(),
                        "existing": {
                            "actual_cost": existing_actual,
                            "source": existing_ev.get("source") if isinstance(existing_ev, Mapping) else None,
                            "reference": existing_ev.get("reference") if isinstance(existing_ev, Mapping) else None,
                        },
                        "attempted": {
                            "actual_cost": cost_value,
                            "source": source_norm,
                            "reference": ref_norm,
                        },
                    },
                )
                raise error
            if entry.get("settlement_status") != "unsettled":
                raise SettlementRejectedError(
                    "启动记录当前状态不允许登记最终结算",
                    details={"reason": "invalid_settlement_status", "launch_id": launch_id, "settlement_status": entry.get("settlement_status")},
                )

            receipt = self._confirm_settlement_stopped(
                job, entry, block, cost_value, source_norm, ref_norm
            )
            # Stage updates separately. A failed final validation must not leak
            # stopped or settled flags into the store's in-memory job.
            original = job
            job, ledger, entry, block = copy.deepcopy((job, ledger, entry, block))
            now_iso = utc_now_iso()
            stop_method = "provider_release"
            stop_at = now_iso
            block.update(stopped=True, stop_confirmed_at=stop_at, stop_confirmed_via=stop_method)
            entry["stop_confirmed_at"] = stop_at
            capability = "independent_adapter_evidence"
            evidence = {
                "evidence_version": 3,
                "provider_evidence": asdict(receipt),
                "verified": True,
                "verification_mode": verification_mode,
                "verification_capability": capability,
                "platform_billing_query_supported": False,
                "automatic_platform_verification": False,
                "limit_note": "按适配器独立凭证核实释放、停费和最终金额",
                "source": source_norm,
                "reference": ref_norm,
                "actual_cost": cost_value,
                "job_id": job_id,
                "launch_id": launch_id,
                "instance_identity": copy.deepcopy(identity),
                "stop_confirmation": {
                    "confirmed": True,
                    "stop_confirmed_at": stop_at,
                    "method": stop_method,
                    "server_record_source": "verified_launch_receipt",
                },
                "recorded_at": now_iso,
                "recorded_by": "record_verified_settlement",
            }
            entry["settlement_status"] = "settled"
            entry["actual_cost"] = cost_value
            entry["verified_actual_cost"] = cost_value
            entry["settled_at"] = now_iso
            entry["settlement_evidence"] = evidence
            entry["updated_at"] = now_iso
            ledger["updated_at"] = now_iso
            summary = self._require_ledger_summary(job)
            target = next(row for row in summary["launches"] if row["launch_id"] == launch_id)
            if (target["effective_status"] != "settled"
                    or not self._settlement_evidence_valid(job, entry, cost_value, evidence)):
                self._persist_settlement_alert(original, {
                    "type": "settlement_blocked", "reason": "proof_changed_before_save",
                    "launch_id": launch_id, "manual_verification_required": True, "at": utc_now_iso(),
                })
                raise SettlementRejectedError("保存前无法复核结算凭证，保留预占")
            try:
                self.store.save_job(job)
            except Exception as exc:
                raise LocalPersistenceError(
                    "最终结算校验通过但本地状态写入失败，未登记最终结算，预算占用保持不变",
                    details={"error": _short_error(exc, self.redactor), "launch_id": launch_id},
                ) from exc
            return self._settlement_result(job, cfg, launch_id, idempotent=False)
        except AupError as exc:
            return self._fail(command, exc, job_id=job_id)
        except Exception as exc:
            return self._fail(command, _internal_error(exc, self.redactor), job_id=job_id)
        finally:
            if lock is not None:
                lock.release()

    record_settlement_evidence = record_verified_settlement

    def list_jobs(self) -> dict[str, Any]:
        try:
            jobs, bad = self.store.load_all_jobs()
            items = []
            for job in sorted(jobs, key=lambda j: str(j.get("created_at") or ""), reverse=True):
                alert = stop_alert_active(job, self.store)
                view = self._result_view(job)
                items.append(
                    {
                        "job_id": job.get("job_id"),
                        "job_type": job.get("job_type"),
                        "state": job.get("state"),
                        "created_at": job.get("created_at"),
                        "request_count": job.get("request_count"),
                        "unsettled": is_job_unsettled(job),
                        "stop_alert": alert,
                        "stop_alert_active": alert,
                        "ok": view["stats"].get("ok"),
                        "error": view["stats"].get("error"),
                        "stats_source": view.get("stats_source"),
                        "stats_warning": view.get("stats_warning"),
                        "last_error": job.get("last_error"),
                    }
                )
            return self._ok("jobs", {"jobs": items, "corrupt": bad, "jobs_dir": str(self.store.root)})
        except AupError as exc:
            return self._fail("jobs", exc)
        except Exception as exc:
            return self._fail("jobs", _internal_error(exc, self.redactor))

    def close(self) -> None:
        self.transport.close()


def atomic_write_from_helper(path: Path, data: bytes) -> None:
    from .state import atomic_write_bytes as _awb

    _awb(path, data)


def atomic_write_json_from_helper(path: Path, obj: Any) -> None:
    from .state import atomic_write_json as _awj

    _awj(path, obj)


def is_job_unsettled_terminal(job: dict[str, Any]) -> bool:
    return job.get("state") in TERMINAL_STATES and not is_job_unsettled(job)


def is_job_unsettled_server_running(job: dict[str, Any]) -> bool:
    return bool(((job.get("server") or {}).get("ownership") or {}).get("acquired")) and not (job.get("server") or {}).get("stopped")
