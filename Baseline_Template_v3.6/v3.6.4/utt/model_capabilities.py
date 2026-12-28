"""模型能力声明与请求参数兼容性规划（v3.2）。

设计目标：
- 能力声明只描述“模型/网关是否接受某请求参数、是否会返回 reasoning 内容”，不是供应商硬编码；
- 参数降级（省略 temperature / stream_options，或流式退回非流式）必须留下可审计记录，
  不静默替换用户的模型、接口地址、模型模式或截断配置；
- 本模块不发起任何网络请求，模拟连通性验证由 model_lab 在离线校验基础上构造。
"""
from __future__ import annotations

from urllib.parse import urlsplit

CAPABILITY_KEYS = (
    "supports_stream",
    "supports_temperature",
    "supports_stream_options",
    "returns_reasoning",
)

DEFAULT_CAPABILITIES = {
    "supports_stream": True,
    "supports_temperature": True,
    "supports_stream_options": True,
    "returns_reasoning": True,
}


def normalize_capabilities(raw) -> dict:
    """把配置档案/预设/请求中的能力声明归一为固定布尔字段。

    未声明字段保持兼容默认 True；显式 false 才会触发请求前降级。非布尔值视为无效并忽略。
    """
    result = dict(DEFAULT_CAPABILITIES)
    if not isinstance(raw, dict):
        return result
    for key in CAPABILITY_KEYS:
        value = raw.get(key)
        if isinstance(value, bool):
            result[key] = value
    return result


def default_capabilities_for(*, model_mode: str = "api", endpoint: str = "",
                             ollama_json: bool = False, declared=None) -> dict:
    """按声明优先、协议兜底给出能力。Ollama 原生 `/api/chat` 不发送 stream_options。"""
    caps = normalize_capabilities(declared)
    if str(model_mode or "").strip().lower() == "aup":
        # AUP 云端走非流式批量推理；采样参数由 AUP 配置单独控制。
        caps.update({
            "supports_stream": False,
            "supports_stream_options": False,
            "returns_reasoning": False,
        })
        return caps
    if declared is None:
        try:
            parsed = urlsplit(str(endpoint or ""))
            native_ollama = (
                bool(ollama_json) and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                and parsed.path == "/api/chat")
        except ValueError:
            native_ollama = False
        if native_ollama:
            caps["supports_stream_options"] = False
    return caps


def plan_parameters(*, stream: bool = True, supports_stream: bool = True,
                    supports_temperature: bool = True,
                    supports_stream_options: bool = True) -> dict:
    """根据能力声明规划实际发送的参数，并返回显式调整列表。"""
    adjustments = []
    effective_stream = bool(stream)
    if effective_stream and not supports_stream:
        effective_stream = False
        adjustments.append({
            "parameter": "stream", "action": "disabled",
            "reason": "能力声明 supports_stream=false，改用非流式请求。",
            "source": "declared_capability",
        })
    include_temperature = bool(supports_temperature)
    if not include_temperature:
        adjustments.append({
            "parameter": "temperature", "action": "omitted",
            "reason": "能力声明 supports_temperature=false，请求中省略 temperature（用户配置值仍保留在记录中）。",
            "source": "declared_capability",
        })
    include_stream_options = bool(effective_stream and supports_stream_options)
    if effective_stream and not supports_stream_options:
        adjustments.append({
            "parameter": "stream_options", "action": "omitted",
            "reason": "能力声明 supports_stream_options=false，流式请求不发送 stream_options。",
            "source": "declared_capability",
        })
    return {
        "parameters": {
            "stream": effective_stream,
            "include_temperature": include_temperature,
            "include_stream_options": include_stream_options,
        },
        "adjustments": adjustments,
    }


def advertised_capabilities(declared=None, *, model_mode: str = "api", endpoint: str = "") -> dict:
    """对外展示的能力说明（用于预设/模拟校验/网站模型管理）。"""
    caps = default_capabilities_for(model_mode=model_mode, endpoint=endpoint, declared=declared)
    return {
        **caps,
        "streaming_modes": ["sse", "non_stream"] if caps["supports_stream"] else ["non_stream"],
        "temperature_optional": not caps["supports_temperature"],
        "reasoning_separated": bool(caps["returns_reasoning"]),
        "notes": "能力声明缺失时默认启用参数，遇 HTTP 400/422 明确拒绝时按参数逐项降级并记录。",
    }
