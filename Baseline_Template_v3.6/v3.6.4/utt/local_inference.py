"""Explicit, loopback-only inference. The directory protocol never selects a transport."""
import os

from . import api_protocol
from .local_catalog import _target
from .sanitize import credential_env_policy_error


def validate(endpoint, protocol, auth, *, env="", key="", stream=False, profile=False):
    if protocol not in ("ollama", "chat-completions"):
        raise ValueError("请先确认本机推理协议。旧档案须编辑并确认后才能使用。")
    parsed, _ = _target(endpoint, protocol)
    if protocol == "ollama":
        if parsed.path != "/api/chat":
            raise ValueError("Ollama 原生推理须明确填写 /api/chat 地址。")
        if stream:
            raise ValueError("Ollama 原生 JSON 仅支持非流式，请关闭流式后重新确认。")
    elif not parsed.path.endswith("/chat/completions"):
        raise ValueError("兼容推理地址须以 /chat/completions 结尾。")
    if auth == "none":
        if key or env:
            raise ValueError("免认证模式不能附带凭据。")
        return
    api_protocol.scheme(auth)
    if env:
        issue = credential_env_policy_error(env)
        if issue:
            raise ValueError(issue)
    if not profile:
        token = key or (os.getenv(env) if env else "")
        if not token:
            raise ValueError("本机认证需要专用密钥，请检查环境变量或提供临时密钥。")
        api_protocol.headers(auth, token)

