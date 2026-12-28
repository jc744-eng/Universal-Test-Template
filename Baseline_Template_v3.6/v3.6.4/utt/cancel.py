"""任务取消信号：通过 contextvar 传递到模型调用、子进程、覆盖率/变异/缺陷循环。

不依赖任何 Web 框架；Notebook/CLI 不绑定 token 时 check_cancelled() 为空操作。
"""
from __future__ import annotations

import contextvars
import threading

_token_var: contextvars.ContextVar = contextvars.ContextVar("utt_cancel_token", default=None)


class CancelledError(RuntimeError):
    """任务已被用户取消。继承 RuntimeError 以便与普通业务异常区分。"""


class CancelToken:
    def __init__(self):
        self._event = threading.Event()
        self.reason = ""

    def cancel(self, reason: str = "") -> None:
        if reason and not self.reason:
            self.reason = reason
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def wait(self, seconds: float) -> bool:
        """可中断等待：返回 True 表示等待期间收到取消。"""
        if self._event.wait(timeout=max(0.0, seconds)):
            return True
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise CancelledError(self.reason or "任务已被用户取消。")


def current_token():
    return _token_var.get()


def bind_token(token):
    """返回 (token, reset) 句柄；调用方用 reset_token 恢复。"""
    return _token_var.set(token)


def reset_token(handle) -> None:
    _token_var.reset(handle)


def cancel_current(reason: str = "") -> bool:
    token = _token_var.get()
    if token is None:
        return False
    token.cancel(reason)
    return True


def is_cancelled() -> bool:
    token = _token_var.get()
    return bool(token is not None and token.is_cancelled())


def check_cancelled() -> None:
    token = _token_var.get()
    if token is not None:
        token.check()


class bind:
    """with bind(token): ... 便于测试与后台任务。"""

    def __init__(self, token):
        self.token = token
        self._handle = None

    def __enter__(self):
        self._handle = bind_token(self.token)
        return self.token

    def __exit__(self, *exc):
        if self._handle is not None:
            reset_token(self._handle)
        return False
