"""Error taxonomy for the AUP automatic inference module.

Every error carries a stable machine-readable ``code`` so that the CLI, the
future web platform and the automated tests can classify failures without
parsing human-readable messages.
"""

from __future__ import annotations

from typing import Any


class AupError(Exception):
    """Base class for all module errors."""

    code = "AUP_ERROR"
    default_message = "AUP operation failed"

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        self.code = code or self.code
        self.message = message or self.default_message
        self.details = dict(details or {})
        self.retryable = retryable
        super().__init__(self.message)

    def to_dict(self, redact: Any = None) -> dict[str, Any]:
        message = redact(self.message) if callable(redact) else self.message
        details = redact(self.details) if callable(redact) else self.details
        return {
            "code": self.code,
            "message": message,
            "details": details or {},
            "retryable": bool(self.retryable),
        }


# ---------------------------------------------------------------------------
# Configuration, validation and authentication
# ---------------------------------------------------------------------------


class ConfigError(AupError):
    code = "CONFIG_ERROR"


class InputValidationError(AupError):
    code = "INPUT_INVALID"


class TokenMissingError(AupError):
    code = "TOKEN_MISSING"


class AuthenticationError(AupError):
    code = "AUTH_FAILED"


class AuthorizationError(AupError):
    code = "AUTHZ_FAILED"


class NetworkError(AupError):
    code = "NETWORK_ERROR"


class NetworkTimeoutError(NetworkError):
    code = "NETWORK_TIMEOUT"


class UnexpectedRedirectError(NetworkError):
    code = "UNEXPECTED_REDIRECT"


class UntrustedEndpointError(AupError):
    code = "UNTRUSTED_ENDPOINT"


class HubAPIError(AupError):
    code = "HUB_API_ERROR"


# ---------------------------------------------------------------------------
# Budget, quota and server ownership
# ---------------------------------------------------------------------------


class CostUnknownError(AupError):
    code = "COST_UNKNOWN"


class BudgetExceededError(AupError):
    code = "BUDGET_EXCEEDED"


class InsufficientQuotaError(AupError):
    code = "INSUFFICIENT_QUOTA"


class RateChangedError(AupError):
    code = "RATE_CHANGED"


class RateInconsistentError(AupError):
    code = "RATE_INCONSISTENT"


class GPUUnavailableError(AupError):
    code = "GPU_UNAVAILABLE"


class ServerAlreadyRunningError(AupError):
    code = "SERVER_ALREADY_RUNNING"


class OwnershipError(AupError):
    code = "OWNERSHIP_UNCONFIRMED"


class OwnershipMismatchError(AupError):
    code = "OWNERSHIP_MISMATCH"


class StartAmbiguousError(AupError):
    code = "START_AMBIGUOUS"


class ServerReadyTimeoutError(AupError):
    code = "SERVER_READY_TIMEOUT"


class StopFailedError(AupError):
    code = "STOP_FAILED"


class InsufficientRuntimeError(AupError):
    code = "INSUFFICIENT_RUNTIME"


# ---------------------------------------------------------------------------
# Local job state and locks
# ---------------------------------------------------------------------------


class LocalPersistenceError(AupError):
    code = "LOCAL_PERSISTENCE_ERROR"


class JobNotFoundError(AupError):
    code = "JOB_NOT_FOUND"


class JobStateError(AupError):
    code = "JOB_STATE_ERROR"


class SettlementRejectedError(AupError):
    code = "SETTLEMENT_REJECTED"


class SettlementConflictError(AupError):
    code = "SETTLEMENT_CONFLICT"


class LockBusyError(AupError):
    code = "JOB_IN_PROGRESS"


class ActiveJobRequiresRecoveryError(AupError):
    code = "ACTIVE_JOB_REQUIRES_RECOVERY"


# ---------------------------------------------------------------------------
# Remote files and kernel execution
# ---------------------------------------------------------------------------


class RemotePathExistsError(AupError):
    code = "REMOTE_PATH_EXISTS"


class RemoteFileError(AupError):
    code = "REMOTE_FILE_ERROR"


class UploadFailedError(AupError):
    code = "UPLOAD_FAILED"


class UploadVerificationError(AupError):
    code = "UPLOAD_VERIFY_FAILED"


class DownloadFailedError(AupError):
    code = "DOWNLOAD_FAILED"


class ResultIntegrityError(AupError):
    code = "RESULT_INTEGRITY_FAILED"


class KernelStartError(AupError):
    code = "KERNEL_START_FAILED"


class KernelConnectionError(AupError):
    code = "KERNEL_CONNECTION_LOST"


class KernelCleanupError(AupError):
    code = "KERNEL_CLEANUP_FAILED"


class InferenceTimeoutError(AupError):
    code = "INFERENCE_TIMEOUT"


class InferenceDeadlineError(AupError):
    code = "INFERENCE_DEADLINE_REACHED"


class TaskCancelledError(AupError):
    code = "TASK_CANCELLED"


# ---------------------------------------------------------------------------
# Cloud worker errors (reported from the controlled worker script)
# ---------------------------------------------------------------------------


class EnvironmentCheckError(AupError):
    code = "ENV_CHECK_FAILED"


class DependencyMissingError(AupError):
    code = "DEPENDENCY_MISSING"


class ModelCacheMissingError(AupError):
    code = "MODEL_CACHE_MISSING"


class ModelLoadError(AupError):
    code = "MODEL_LOAD_FAILED"


class CudaOomError(AupError):
    code = "CUDA_OOM"


class InferenceError(AupError):
    code = "INFERENCE_ERROR"


class WorkerCrashError(AupError):
    code = "WORKER_CRASH"


WORKER_ERROR_MAP: dict[str, type[AupError]] = {
    "DEPENDENCY_MISSING": DependencyMissingError,
    "DEPENDENCY_INSTALL_FAILED": DependencyMissingError,
    "MODEL_CACHE_MISSING": ModelCacheMissingError,
    "MODEL_LOAD_FAILED": ModelLoadError,
    "CUDA_OOM": CudaOomError,
    "GPU_MODEL_MISMATCH": GPUUnavailableError,
    "GPU_UNAVAILABLE": GPUUnavailableError,
    "INSUFFICIENT_VRAM": GPUUnavailableError,
    "INSUFFICIENT_DISK": EnvironmentCheckError,
    "INSUFFICIENT_TIME": InsufficientRuntimeError,
    "INSUFFICIENT_TIME_FOR_DOWNLOAD": InsufficientRuntimeError,
    "INSUFFICIENT_TIME_FOR_DEPENDENCY_INSTALL": InsufficientRuntimeError,
    "ENV_CHECK_FAILED": EnvironmentCheckError,
    "MODEL_LOAD_TIMEOUT": ModelLoadError,
}


def worker_error(code: str, message: str, details: dict[str, Any] | None = None) -> AupError:
    """Build an :class:`AupError` subclass for a worker-reported error code."""
    cls = WORKER_ERROR_MAP.get(code, EnvironmentCheckError)
    return cls(message, code=code, details=details)
