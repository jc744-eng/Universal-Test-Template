"""Shared model transport. No provider registry or secret storage."""
import http.client
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
import socket
import uuid
from functools import lru_cache
from urllib.request import HTTPHandler, HTTPSHandler
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

HEADERS = {
    "bearer": ("Authorization", "Bearer "),
    "x-api-key": ("X-API-Key", ""),
    "api-key": ("api-key", ""),
    "x-goog-api-key": ("x-goog-api-key", ""),
}

_BLOCKED_CUSTOM_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "host",
    "content-length", "content-type", "transfer-encoding", "connection", "upgrade",
    "x-api-key", "api-key", "x-goog-api-key", "x-auth-token", "x-access-token",
    "x-secret", "x-token", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
})
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:\b(?:bearer|basic)\s+\S+|hf_[a-z0-9_-]+|AKIA[a-z0-9]+|"
    r"-----BEGIN\s+(?:[a-z0-9-]+\s+)*PRIVATE\s+KEY|\b(?:sk|pk)-(?:proj-|ant-|live-|test-)?[a-z0-9_-]{12,}|\bAIza[0-9A-Za-z_-]{20,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,})"
)

EXTERNAL_PROTOCOLS = (
    "chat-completions",
    "anthropic-messages",
    "gemini-generate-content",
    "mapped-json",
)
ANTHROPIC_VERSION = "2023-06-01"


def validate_api_headers(raw):
    """Validate declarative non-secret custom HTTP request headers (zero vendor hardcoding)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("自定义请求头 api_headers 须为键值对象（JSON dict）。")
    if len(raw) > 12:
        raise ValueError("自定义请求头最多配置 12 项。")
    out = {}
    seen_lower = set()
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("自定义请求头的键和值均须为字符串。")
        name = k.strip()
        val = v.strip()
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"自定义请求头名称无效：{name!r}（仅允许字母、数字与短横线，最长 64 字符）。")
        low = name.lower()
        if low in seen_lower:
            raise ValueError(f"自定义请求头存在大小写重复键：{name}。")
        if low in _BLOCKED_CUSTOM_HEADERS or any(tok in low for tok in ("secret", "password", "credential", "cookie", "auth", "token", "api-key", "apikey")):
            raise ValueError(f"自定义请求头禁止设置敏感或传输控制字段：{name}（密钥请通过专用认证栏配置）。")
        if not val or len(val) > 512 or not val.isascii() or not val.isprintable() or any(c in val for c in ("\r", "\n")):
            raise ValueError(f"自定义请求头 {name} 的值须为非空可打印 ASCII 字符串（≤512 字符，禁止换行）。")
        if _SECRET_VALUE_RE.search(val):
            raise ValueError(f"自定义请求头 {name} 疑似包含明文密钥/令牌，禁止写入非敏感请求头。")
        seen_lower.add(low)
        out[name] = val
    return out


def merge_custom_headers(base_headers, custom_headers):
    """Merge validated non-secret custom headers without allowing overwrite of auth/protocol headers."""
    validated = validate_api_headers(custom_headers)
    if not validated:
        return dict(base_headers)
    merged = dict(validated)
    # Protected auth/protocol/Content-Type headers always take precedence
    protected_lower = {k.lower() for k in base_headers}
    for k in list(merged):
        if k.lower() in protected_lower:
            merged.pop(k, None)
    merged.update(base_headers)
    return merged


def scheme(value):
    if not isinstance(value, str) or value not in HEADERS:
        raise ValueError("不支持该认证方式，请选择 Bearer、X-API-Key、api-key 或 x-goog-api-key。")
    return value


def headers(kind, token):
    field, prefix = HEADERS[scheme(kind)]
    if not token and kind == "bearer":
        return {}
    if not token or len(token) > 8192 or not token.isascii() or not token.isprintable():
        raise ValueError("该认证方式需要有效的模型专用密钥。")
    return {field: prefix + token}


def normalize_external_protocol(value=None, *, mapped=False):
    if mapped:
        if value not in (None, "", "mapped-json"):
            raise ValueError("自定义 JSON 映射不能同时指定其他原生接口协议。")
        return "mapped-json"
    if value in (None, ""):
        return "chat-completions"
    if not isinstance(value, str) or value not in ("chat-completions", "anthropic-messages", "gemini-generate-content"):
        raise ValueError("不支持的外部接口协议，请选择 chat-completions、anthropic-messages、gemini-generate-content 或自定义 JSON 映射。")
    return value


def endpoint_parts(url, *, mapped=False, protocol=None):
    proto = normalize_external_protocol(protocol, mapped=mapped)
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("接口地址或端口无效。") from None
    path = parts.path.rstrip("/")
    path_ok = (
        proto == "mapped-json"
        or (proto == "chat-completions" and path.endswith("/chat/completions"))
        or (proto == "anthropic-messages" and path.endswith("/messages"))
        or (proto == "gemini-generate-content" and path.endswith(":generateContent"))
    )
    if (not host or port == 0 or parts.username is not None or parts.password is not None
            or any(ch in url for ch in "?#\\") or not path_ok
            or any(ord(ch) < 33 or ord(ch) == 127 for ch in url)):
        if proto == "mapped-json":
            raise ValueError("自定义接口地址无效，禁止凭据、查询参数和片段。")
        if proto == "anthropic-messages":
            raise ValueError("请使用完整的 /messages 地址（如 https://.../v1/messages），勿包含凭据、查询参数或片段。")
        if proto == "gemini-generate-content":
            raise ValueError("请使用完整的 :generateContent 地址（如 https://.../models/<model>:generateContent），勿包含凭据、查询参数或片段。")
        raise ValueError("请使用完整的 /chat/completions 地址，勿包含凭据、查询参数或片段。")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("外部接口须使用 HTTPS，只有本机回环地址允许 HTTP。")
    return parts


def encode_anthropic(*, model, prompt, max_tokens, temperature, include_temperature=True, disable_thinking=False):
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if include_temperature:
        body["temperature"] = temperature
    if disable_thinking:
        body["thinking"] = {"type": "disabled"}
    wire_values = {"model": model, "max_tokens": max_tokens, "stream": False}
    if include_temperature:
        wire_values["temperature"] = temperature
    return (
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"),
        {"anthropic-version": ANTHROPIC_VERSION},
        wire_values,
    )


def _checked_token_count(val):
    if val is None:
        return None
    if type(val) is not int or not 0 <= val <= 2**53 - 1:
        raise ValueError("响应中的 Token 用量无效。")
    return val


def normalize_anthropic_usage(raw_usage):
    if raw_usage is None:
        return {}
    if not isinstance(raw_usage, dict):
        raise ValueError("响应中的 Token 用量无效。")
    out = {}
    in_tok = _checked_token_count(raw_usage.get("input_tokens"))
    out_tok = _checked_token_count(raw_usage.get("output_tokens"))
    cached = _checked_token_count(raw_usage.get("cache_read_input_tokens"))
    _checked_token_count(raw_usage.get("cache_creation_input_tokens"))
    if in_tok is not None:
        out["prompt_tokens"] = in_tok
    if out_tok is not None:
        out["completion_tokens"] = out_tok
    if in_tok is not None and out_tok is not None:
        total = in_tok + out_tok
        if total > 2**53 - 1:
            raise ValueError("响应中的 Token 用量无效。")
        out["total_tokens"] = total
    if cached is not None:
        out["cached_tokens"] = cached
    return out


def decode_anthropic(raw, requested_model, headers):
    from . import call_evidence
    if not isinstance(raw, dict) or raw.get("type") == "error" or raw.get("error"):
        raise ValueError("Anthropic Messages 接口返回错误或无效响应。")
    call_evidence.reject_echo(headers, raw)
    blocks = raw.get("content")
    if not isinstance(blocks, list):
        raise ValueError("Anthropic Messages 响应缺少 content 内容块。")
    text_parts = []
    thinking_parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "thinking" and isinstance(block.get("thinking"), str):
            thinking_parts.append(block["thinking"])
    stop_reason = raw.get("stop_reason")
    finish = {"max_tokens": "length", "end_turn": "stop", "stop_sequence": "stop"}.get(
        stop_reason, str(stop_reason or ""))
    response_model = raw.get("model") if isinstance(raw.get("model"), str) else ""
    usage = normalize_anthropic_usage(raw.get("usage"))
    return "".join(text_parts), finish, {"model": response_model, "usage": usage}, "\n".join(thinking_parts)


def encode_gemini(*, model, prompt, max_tokens, temperature, include_temperature=True, disable_thinking=False):
    gen_cfg = {"maxOutputTokens": max_tokens}
    if include_temperature:
        gen_cfg["temperature"] = temperature
    if disable_thinking:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    wire_values = {"model": model, "max_tokens": max_tokens, "stream": False}
    if include_temperature:
        wire_values["temperature"] = temperature
    return (
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"),
        {},
        wire_values,
    )


def normalize_gemini_usage(meta):
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError("响应中的 Token 用量无效。")
    from .http_mapping import checked_counts
    out = {}
    p_tok = _checked_token_count(meta.get("promptTokenCount"))
    c_tok = _checked_token_count(meta.get("candidatesTokenCount"))
    t_tok = _checked_token_count(meta.get("totalTokenCount"))
    th_tok = _checked_token_count(meta.get("thoughtsTokenCount"))
    cached = _checked_token_count(meta.get("cachedContentTokenCount"))
    if p_tok is not None:
        out["prompt_tokens"] = p_tok
    if th_tok is not None:
        out["reasoning_tokens"] = th_tok
    if c_tok is not None:
        if (th_tok is not None and p_tok is not None and t_tok is not None
                and p_tok + c_tok + th_tok == t_tok):
            out["completion_tokens"] = c_tok + th_tok
        else:
            out["completion_tokens"] = c_tok
    if t_tok is not None:
        out["total_tokens"] = t_tok
    if cached is not None:
        out["cached_tokens"] = cached
    checked_counts(out)
    return out


def decode_gemini(raw, requested_model, headers):
    from . import call_evidence
    if not isinstance(raw, dict) or raw.get("error"):
        raise ValueError("Gemini generateContent 接口返回错误或无效响应。")
    call_evidence.reject_echo(headers, raw)
    candidates = raw.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise ValueError("Gemini 响应缺少有效 candidates。")
    first = candidates[0]
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise ValueError("Gemini 响应缺少 content.parts。")
    text_parts = []
    thought_parts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        txt = part.get("text")
        if not isinstance(txt, str):
            continue
        if part.get("thought") is True:
            thought_parts.append(txt)
        else:
            text_parts.append(txt)
    finish_raw = str(first.get("finishReason") or "")
    finish = {"MAX_TOKENS": "length", "STOP": "stop"}.get(finish_raw, finish_raw.lower())
    response_model = raw.get("modelVersion") if isinstance(raw.get("modelVersion"), str) else ""
    usage = normalize_gemini_usage(raw.get("usageMetadata"))
    return "".join(text_parts), finish, {"model": response_model, "usage": usage}, "\n".join(thought_parts)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _pinned(factory):
    # Match the local catalog. Keep the original Host and TLS certificate name.
    def connect(host, **kwargs):
        conn = factory(host, **kwargs)
        conn._create_connection = lambda address, *args, **kw: socket.create_connection(
            ("127.0.0.1", address[1]), *args, **kw)
        return conn
    return connect


class _LoopbackHTTP(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_pinned(http.client.HTTPConnection), req)


class _LoopbackHTTPS(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_pinned(http.client.HTTPSConnection), req, context=self._context)


_observer = ContextVar("single_transport", default=None)


@contextmanager
def observe_single(observer):
    """Scope the admission check and evidence hooks to this call only."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


class _Observed:
    def request(self, *args, **kwargs):
        super().request(*args, **kwargs)
        # HTTPConnection has finished writing headers and the complete bytes body.
        # This alone cannot establish receipt or settlement.
        _observer.get().written()

    def getresponse(self):
        response = super().getresponse()
        _observer.get().received(response.status)
        return response


class _HTTP(_Observed, http.client.HTTPConnection):
    pass


class _HTTPS(_Observed, http.client.HTTPSConnection):
    pass


class _ObservedHTTP(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_pinned(_HTTP) if urlsplit(req.full_url).hostname == "localhost" else _HTTP, req)


class _ObservedHTTPS(HTTPSHandler):
    def https_open(self, req):
        factory = _pinned(_HTTPS) if urlsplit(req.full_url).hostname == "localhost" else _HTTPS
        return self.do_open(factory, req, context=self._context)


def is_opencode_go(endpoint):
    url = urlsplit(endpoint)
    return (url.scheme == "https" and url.hostname == "opencode.ai" and url.port in (None, 443)
            and url.username is None and not url.query and not url.fragment
            and url.path.rstrip("/") in {
                prefix + suffix
                for prefix in ("/inference/go", "/zen/go")
                for suffix in ("/v1/chat/completions", "/openai/v1/chat/completions",
                               "/v1/messages", "/anthropic/v1/messages")
            })


@lru_cache(maxsize=128)
def _conversation_id(run_key):
    # A log identifies one experiment within this process. Never send its path.
    return "ses_" + uuid.uuid4().hex


_conversation = ContextVar("inference_conversation", default=None)


@contextmanager
def inference_conversation(run_key):
    token = _conversation.set(run_key)
    try:
        yield
    finally:
        _conversation.reset(token)


def open_model(request, *, timeout):
    if request.get_method() == "POST" and is_opencode_go(request.full_url):
        request.add_header("User-Agent", "Universal-Test-Template/4.0")
        if not request.has_header("X-opencode-session"):
            key = _conversation.get()
            request.add_header("X-OpenCode-Session", _conversation_id(key) if key else "ses_" + uuid.uuid4().hex)
    handlers = [ProxyHandler({}), _NoRedirect()]
    observer = _observer.get()
    if observer is not None:
        observer.enter(request)
        handlers.extend([_ObservedHTTP(), _ObservedHTTPS()])
    elif urlsplit(request.full_url).hostname == "localhost":
        handlers.extend([_LoopbackHTTP(), _LoopbackHTTPS()])
    return build_opener(*handlers).open(request, timeout=timeout)
