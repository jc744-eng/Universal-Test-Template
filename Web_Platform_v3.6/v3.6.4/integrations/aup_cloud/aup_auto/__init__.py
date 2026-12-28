"""AMD AUP Cloud automatic LLM inference module.

Public Python API (all functions return structured, JSON-serializable result
dictionaries; no function raises for expected operational failures)::

    get_status(config=None)
    get_quota(config=None)
    estimate_cost(runtime_minutes=None, gpu_selection=None, max_credits=None, config=None)
    start_server(max_credits, runtime_minutes=None, gpu_selection=None, config=None)
    submit_batch(input_path, max_credits, execute=False, ...)
    run_batch(input_path, max_credits, execute=False, ...)
    get_progress(job_id, config=None)
    cancel_task(job_id, config=None)
    download_results(job_id, output_dir=None, config=None)
    stop_server(job_id, config=None)
    recover_job(job_id, restart=False, config=None)
    record_verified_settlement(job_id, launch_id, actual_cost, ...)
    list_jobs(config=None)

The token is read only from the ``AUP_API_TOKEN`` environment variable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

__version__ = "0.1.0"

from .config import (
    AupConfig,
    CloudConfig,
    GenerationConfig,
    ModelConfig,
    SafetyConfig,
    load_config,
)
from .errors import AupError
from .pipeline import AupCloudClient

__all__ = [
    "__version__",
    "AupCloudClient",
    "AupConfig",
    "CloudConfig",
    "ModelConfig",
    "GenerationConfig",
    "SafetyConfig",
    "load_config",
    "get_status",
    "get_quota",
    "estimate_cost",
    "start_server",
    "submit_batch",
    "run_batch",
    "get_progress",
    "cancel_task",
    "download_results",
    "stop_server",
    "recover_job",
    "record_verified_settlement",
    "list_jobs",
]


def _call(
    command: str,
    config: AupConfig | str | Path | None,
    fn: Callable[[AupCloudClient], dict[str, Any]],
    *,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    try:
        cfg = config if isinstance(config, AupConfig) else load_config(config)
        client = AupCloudClient(cfg, progress_callback=progress_callback)
        try:
            return fn(client)
        finally:
            client.close()
    except AupError as exc:
        return {
            "ok": False,
            "command": command,
            "job_id": None,
            "data": {},
            "error": exc.to_dict(),
        }
    except Exception as exc:  # defensive: module API always returns a JSON envelope
        return {
            "ok": False,
            "command": command,
            "job_id": None,
            "data": {},
            "error": {
                "code": "INTERNAL_ERROR",
                "message": f"{type(exc).__name__}: {str(exc)[:300]}",
                "details": {},
                "retryable": False,
            },
        }


def get_status(config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("status", config, lambda c: c.get_status())


def get_quota(config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("quota", config, lambda c: c.get_quota())


def estimate_cost(
    runtime_minutes: int | None = None,
    gpu_selection: str | None = None,
    max_credits: float | int | None = None,
    config: AupConfig | str | Path | None = None,
) -> dict[str, Any]:
    return _call(
        "estimate",
        config,
        lambda c: c.estimate_cost(runtime_minutes=runtime_minutes, gpu_selection=gpu_selection, max_credits=max_credits),
    )


def start_server(
    max_credits: float | int,
    *,
    runtime_minutes: int | None = None,
    gpu_selection: str | None = None,
    config: AupConfig | str | Path | None = None,
) -> dict[str, Any]:
    return _call(
        "start",
        config,
        lambda c: c.start_server(max_credits, runtime_minutes=runtime_minutes, gpu_selection=gpu_selection),
    )


def run_batch(
    input_path: str | Path,
    max_credits: float | int,
    *,
    execute: bool = False,
    dry_run: bool | None = None,
    allow_model_download: bool = False,
    allow_dependency_install: bool = False,
    output_dir: str | Path | None = None,
    config: AupConfig | str | Path | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    return _call(
        "run",
        config,
        lambda c: c.run_batch(
            input_path,
            max_credits,
            execute=execute,
            dry_run=dry_run,
            allow_model_download=allow_model_download,
            allow_dependency_install=allow_dependency_install,
            output_dir=output_dir,
        ),
        progress_callback=progress_callback,
    )


def submit_batch(
    input_path: str | Path,
    max_credits: float | int,
    **kwargs: Any,
) -> dict[str, Any]:
    return run_batch(input_path, max_credits, **kwargs)


def get_progress(job_id: str, config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("progress", config, lambda c: c.get_progress(job_id))


def cancel_task(job_id: str, config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("cancel", config, lambda c: c.cancel_task(job_id))


def download_results(
    job_id: str,
    output_dir: str | Path | None = None,
    config: AupConfig | str | Path | None = None,
) -> dict[str, Any]:
    return _call("download", config, lambda c: c.download_results(job_id, output_dir=output_dir))


def stop_server(job_id: str, config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("stop", config, lambda c: c.stop_server(job_id))


def recover_job(
    job_id: str,
    restart: bool = False,
    config: AupConfig | str | Path | None = None,
    *,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    return _call(
        "recover",
        config,
        lambda c: c.recover_job(job_id, restart=restart),
        progress_callback=progress_callback,
    )


def record_verified_settlement(
    job_id: str,
    launch_id: str,
    actual_cost: float | int,
    *,
    source: str = "platform_billing",
    reference: str | None = None,
    config: AupConfig | str | Path | None = None,
) -> dict[str, Any]:
    return _call(
        "settlement",
        config,
        lambda c: c.record_verified_settlement(
            job_id, launch_id, actual_cost, source=source, reference=reference
        ),
    )


def list_jobs(config: AupConfig | str | Path | None = None) -> dict[str, Any]:
    return _call("jobs", config, lambda c: c.list_jobs())
