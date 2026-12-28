"""AUP connection for one desktop website process. Never launches or stops a GPU."""
from __future__ import annotations

from dataclasses import replace
import os
import sys
import threading
import uuid
from . import cloud_accounts as accounts
from contextlib import contextmanager

# Only the isolated regression harness has a network guard installed before import.
# No website setting, environment variable or API parameter enables test transports.
_offline_tests = getattr(sys, "_utt_offline_guard_installed", False) is True
_lock = accounts.identity_lock
_probe = threading.local()
_override: str | None = None
_revision = uuid.uuid4().hex
_switching = False
_requests = 0


class SwitchError(Exception):
    pass


def _substitute():
    return os.getenv("UTT_CLOUD_MODEL_LIVE_OFFLINE_SUBSTITUTE", "").strip().lower() not in ("", "0", "false", "no", "off")


def revoke():
    """Invalidate this generation once, retaining the owner of any unsettled work."""
    global _revision, _override
    with _lock:
        if accounts.current and accounts.current.proof:
            accounts.current = replace(accounts.current, proof=b"")
            _override = "disabled"
            _revision = uuid.uuid4().hex


def mode():
    with _lock:
        return _mode_locked()


def _mode_locked():
    if not accounts.verified() or accounts.current.platform != "aup":
        return "disabled"
    if accounts.current.simulated:
        return "mock" if _offline_tests else "disabled"
    if _substitute() and not _offline_tests:
        return "disabled"  # Never turn a retired test configuration into live traffic.
    if getattr(_probe, "active", False):
        return "live"
    if _override is not None:
        return _override
    configured = os.getenv("UTT_AUP_MODE", "").strip().lower()
    if configured == "mock" and _offline_tests:
        return "mock"
    return "live" if configured == "live" else "disabled"


def revision():
    with _lock:
        accounts.verified()
        return _revision


def snapshot(local):
    from . import aup_service
    with _lock:
        current = mode()
        isolated = _offline_tests and _substitute()
        can_switch = (accounts.verified() and local and current != "mock" and (not _substitute() or isolated))
        return {"mode": current, "enabled": current == "live", "revision": _revision,
                "offline_substitute": bool(isolated and current == "live"),
                "token_configured": aup_service.token_configured(), "can_switch": can_switch,
                "switching": _switching}


@contextmanager
def request_slot():
    """A switch cannot overlap a submission, a preflight or a registry operation."""
    global _requests
    with _lock:
        admitted = not _switching
        if admitted:
            _requests += 1
    try:
        yield admitted
    finally:
        if admitted:
            with _lock:
                _requests -= 1


def _busy():
    from . import aup_service, cloud_model_service as models, v35_service
    from .jobs import job_manager
    if aup_service.active_run() or job_manager.has_active_cloud_job():
        return True
    with models._LOCK:
        if models._RUNNING_OPS or models._TASK_REFS or models._SHUTDOWN_HOLD_OPS:
            return True
    with v35_service._BATCH_LOCK:
        if any(thread.is_alive() for thread in v35_service._BATCH_THREADS.values()):
            return True
    return False


def _ensure_safe_to_disconnect():
    from . import cloud_model_service as models, gpu_launch_guard
    if gpu_launch_guard.is_blocked() or any(
        op.get("status") not in models.OP_TERMINAL_STATUSES
        for op in gpu_launch_guard._records(models._ops_dir(), "operation_id")
    ):
        raise SwitchError("有待处理的云端操作或关机记录。请先在云端模型管理中核实并恢复，当前连接已保留。")


def _check_instance():
    from . import aup_service, cloud_model_service as models
    if not aup_service.token_configured():
        raise SwitchError("网站进程没有 AUP_API_TOKEN，请配置后重新启动网站。")
    if not models.readiness()["ready"]:
        raise SwitchError("AUP 依赖或服务配置未就绪，未切换云端状态。")
    info = models._aup_status_readonly()
    server = (info.get("data") or {}).get("server") or {}
    if info.get("connected") is not True or type(server.get("running")) is not bool or server.get("stop_alert"):
        raise SwitchError("无法确认 AUP 实例状态，未切换。请检查网络、凭据和 AUP 控制台。")
    return server["running"]


def switch(enabled, expected_revision):
    global _switching, _override, _revision
    with _lock:
        if _switching or _requests:
            raise SwitchError("云端请求正在处理，请稍后再试。")
        if expected_revision != _revision:
            raise SwitchError("其他页面已切换云端，请刷新后重试。")
        if not accounts.verified():
            raise SwitchError("请先核实云端连接档案。")
        if mode() == "mock" or (_substitute() and not _offline_tests):
            raise SwitchError("当前启动配置不支持切换，请使用默认本机配置。")
        target = "live" if enabled else "disabled"
        if mode() == target:
            return
        _switching = True
    try:
        if _busy():
            raise SwitchError("有任务正在排队或执行，请等待任务完成并确认关机。")
        if not enabled:
            _ensure_safe_to_disconnect()
        # For activation, run the ordinary read-only adapter in this thread only.
        # A failed connection never publishes a transient live mode to other requests.
        _probe.active = enabled
        try:
            running = _check_instance()
        finally:
            _probe.active = False
        if not enabled and running:
            raise SwitchError("AUP 仍有运行中的实例，可能正在计费。已保留连接，请先在 AUP 控制台确认归属和关机状态。")
        with _lock:
            if not accounts.verified() or expected_revision != _revision:
                raise SwitchError("核验已失效，请重新核验账号。")
            _override = target
            _revision = uuid.uuid4().hex
    except SwitchError:
        raise
    except Exception:
        raise SwitchError("暂时无法确认云端安全状态，未切换。请检查 AUP 控制台。") from None
    finally:
        with _lock:
            _switching = False



def _ensure_account_idle():
    from . import aup_service
    _ensure_safe_to_disconnect()
    if _override == "live" or mode() == "live":
        raise SwitchError("请先核实实例状态并关闭云端连接。")
    if any(row.get("status") not in ("completed", "failed", "cancelled")
           for row in aup_service.list_run_records(strict=True)):
        raise SwitchError("有待核实的云端任务，请在原账号查看任务并恢复。")


def change_account(action, body, expected_revision):
    global _switching, _override, _revision
    with _lock:
        if _switching or _requests or expected_revision != _revision:
            raise SwitchError("云端请求处理中或页面已过期，请刷新。")
        _switching = True
    try:
        if _busy():
            raise SwitchError("请先完成或取消活动任务，在云端模型管理中核实会话。")
        renewing = (action == "verify" and accounts.current is not None
                    and accounts.current.profile == body and not accounts.verified())
        if accounts.current and not renewing:
            _ensure_account_idle()
        if action == "verify":
            # Never hold the identity lock across a provider call. A concurrent
            # observation can revoke the old binding while this probe runs.
            try:
                candidate = accounts.change(action, body)
            except accounts.IdentityError:
                if accounts.current and accounts.current.profile == body:
                    revoke()
                raise
            if renewing and candidate.scope != accounts.scope():
                # A rotated alias may point to a different account. It needs
                # the same disconnect checks as any other account switch.
                _ensure_account_idle()
        with _lock:
            if expected_revision != revision():
                raise SwitchError("核验期间凭据已发生变化，请刷新并重新核验。")
            if action == "verify":
                if not accounts.matches(candidate):
                    raise SwitchError("核验期间凭据已发生变化，请重新核验。")
                accounts.current = candidate
            else:
                accounts.change(action, body)
            _override = "disabled"
            _revision = uuid.uuid4().hex
    except (SwitchError, accounts.IdentityError):
        raise
    except Exception:
        raise SwitchError("身份核验或安全状态检查失败，未切换。") from None
    finally:
        with _lock:
            _switching = False
