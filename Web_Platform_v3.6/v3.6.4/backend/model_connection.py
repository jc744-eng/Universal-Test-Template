"""Read-only catalog checks and a separate, explicitly confirmed inference test."""
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import os
import re
import ssl
import threading
import time


from utt import sanitize, api_protocol
from . import runner_bridge as bridge

MAX_RESPONSE = 2 * 1024 * 1024
CHAT_SUFFIX = "/chat/completions"
_probe_lock = threading.Lock()
_probe_fields = {"confirmed", "model_mode", "endpoint", "model", "api_protocol", "local_protocol",
                 "api_auth", "api_key_env", "api_key", "api_mapping", "api_headers",
                 "max_tokens", "temperature", "capabilities"}


def _probe_error(exc):
    # Never return the upstream body, arbitrary exception text, or request headers.
    status = exc.http_status
    if status:
        hint = {400: "请求被拒，请核对模型 ID 和参数", 401: "认证失败，请核对密钥和认证方式",
                402: "请检查余额或订阅范围", 403: "请检查模型访问权限", 404: "请检查接口路径和模型 ID",
                422: "请求参数不兼容", 429: "请求受限，请检查配额或限流"}.get(status, "模型服务返回错误")
        if status in (400, 422):
            for field in ("x-opencode-session", "User-Agent", "max_tokens", "temperature", "stream_options",
                          "thinking", "模型 ID", "上下文上限"):
                if field in str(exc):
                    hint = "请求被拒，请检查 " + field
                    break
        return f"HTTP {status} · {hint}。"
    return {
        "truncated": "服务已响应，但达到测试输出上限，未验证完整回复。",
        "empty_response": "服务已响应，但没有返回正文，请检查模型和协议。",
        "timeout": "等待响应超时，请先核对服务端记录。",
        "connection": "无法连接，请检查服务是否启动及接口地址。",
        "tls": "TLS 连接失败，请检查证书及服务地址。",
        "non_json": "响应不是 JSON，请检查接口地址和协议。",
    }.get(exc.kind, "未能确认模型回复，请检查协议、模型能力和服务日志。")


def test_inference(payload):
    """Use the experiment transport once. No project, prompt override, retries or call log."""
    from utt import model_lab
    def failure(message):
        return {"ok": False, "message": message}

    mode = payload.get("model_mode")
    if (bridge.SERVER_MODE or payload.get("confirmed") is not True or mode not in ("local", "api")
            or set(payload) - _probe_fields):
        return failure("请确认本次测试并检查模型配置。")
    endpoint = str(payload.get("endpoint") or "").strip()
    model = str(payload.get("model") or "").strip()
    if (not model or len(model) > 256 or not endpoint or len(endpoint) > 2048
            or bridge.is_example_endpoint(endpoint)):
        return failure("请填写完整的推理接口地址和模型 ID。")
    key = str(payload.get("api_key") or "").strip()
    env = str(payload.get("api_key_env") or "").strip()
    if env and sanitize.credential_env_policy_error(env):
        return failure("请使用模型专用密钥变量名。")
    if env and not key and not os.getenv(env, "").strip():
        return failure("未找到密钥环境变量，请核对变量名或使用临时密钥。")
    limit = payload.get("max_tokens", 128)
    temperature = payload.get("temperature", 0)
    caps = payload.get("capabilities") or {}
    if (type(limit) is not int or limit < 1 or type(temperature) not in (float, int)
            or not 0 <= temperature <= 2 or not isinstance(caps, dict)):
        return failure("请检查最大输出、温度和模型能力设置。")
    if not _probe_lock.acquire(blocking=False):
        return failure("已有连接测试正在进行，请等待完成。")
    start = time.monotonic()
    try:
        result = model_lab.call_model(
            model_mode=mode, endpoint=endpoint, model=model, prompt="Reply only with OK.",
            api_auth=payload.get("api_auth") or ("none" if mode == "local" else "bearer"),
            api_key_env=env, api_key=key, api_headers=payload.get("api_headers"),
            local_protocol=payload.get("local_protocol"), api_protocol=payload.get("api_protocol"),
            api_mapping=payload.get("api_mapping"), max_tokens=min(128, limit),
            temperature=temperature, stream=False, max_retries=0, retry_ambiguous=False,
            timeout=30, max_reply_bytes=1024 * 1024, phase="connection_test",
            capabilities={"supports_temperature": caps.get("supports_temperature") is not False})
        if not result["text"].strip():
            return failure("模型没有返回正文。")
        return {"ok": True, "message": "连接成功，已收到模型回复。",
                "elapsed_ms": round((time.monotonic() - start) * 1000)}
    except model_lab.ModelCallError as exc:
        return failure(_probe_error(exc))
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        return failure("请检查接口地址、协议、认证方式和模型参数。")
    finally:
        _probe_lock.release()


def _catalog_target(url, model, protocol):
    """Derive read-only paths by protocol. Only public catalogs need routing exceptions."""
    if bridge.is_example_endpoint(url.geturl()):
        return None
    host, path = url.hostname, url.path.rstrip("/")
    standard = url.scheme == "https" and url.port in (None, 443)
    if standard and host == "opencode.ai":
        for prefix, public in (("/inference/go", "/inference/go"), ("/zen/go", "/inference/go"),
                               ("/inference", "/inference"), ("/zen", "/inference")):
            if path in {prefix + suffix for suffix in ("/v1/chat/completions", "/v1/messages",
                                                       "/openai/v1/chat/completions", "/anthropic/v1/messages")}:
                return host, public + "/v1/models", "public"
    if standard and host == "openrouter.ai" and path == "/api/v1/chat/completions":
        return host, "/api/v1/models?limit=500", "public"
    if protocol == "chat-completions" and not (standard and host == "generativelanguage.googleapis.com"):
        return host, path[:-len(CHAT_SUFFIX)] + "/models", "catalog"
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,200}", model) or model in (".", ".."):
        return None
    if protocol == "gemini-generate-content" and path.endswith(f"/models/{model}:generateContent"):
        return host, path.removesuffix(":generateContent"), "gemini"
    if standard and host == "generativelanguage.googleapis.com" and path == "/v1beta/openai/chat/completions":
        return host, f"/v1beta/models/{model}", "gemini"
    if protocol == "anthropic-messages":
        return host, path.removesuffix("/messages") + "/models/" + model, "anthropic"
    return None


def _positive(*values):
    return next((v for v in values if type(v) is int and 0 < v <= 2**31 - 1), None)


def _parse_limits(data, model, kind):
    """Only use the exact model. max_tokens alone is never a context length."""
    if not isinstance(data, dict):
        return {}, []
    if kind in ("gemini", "anthropic"):
        identity = data.get("name") == "models/" + model if kind == "gemini" else data.get("id") == model
        if not identity:
            return {}, []
        item, ids = data, []
    else:
        rows = data.get("data")
        if not isinstance(rows, list):
            return {}, []
        matches = [r for r in rows if isinstance(r, dict) and r.get("id") == model]
        ids = [r["id"] for r in rows if kind == "public" and isinstance(r, dict)
               and isinstance(r.get("id"), str) and re.fullmatch(r"[\w./:-]{1,128}", r["id"])]
        if len(matches) != 1:
            return {}, ids
        item = matches[0]
    limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
    top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
    ctx = _positive(limit.get("context"), item.get("context_length"), item.get("context_window"),
                    item.get("context_limit"), item.get("max_context_window"),
                    item.get("max_context_length"), item.get("max_model_len"), top.get("context_length"))
    out = _positive(limit.get("output"), top.get("max_completion_tokens"), item.get("max_output_tokens"),
                    item.get("max_completion_tokens"), item.get("outputTokenLimit"), item.get("output_limit"),
                    item.get("max_tokens"))
    input_cap = _positive(item.get("inputTokenLimit"), item.get("max_input_tokens"))
    if not ctx and not input_cap:
        return {}, ids
    result = {"context_limit": ctx or input_cap}
    if not ctx:
        result["input_budget"] = True
    if out:
        result["output_limit"] = out
    return result, ids


def _fetch_limits(target, model, payload, url):
    host, path, kind = target
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if kind != "public":
        env = str(payload.get("api_key_env") or "").strip()
        if env and sanitize.credential_env_policy_error(env):
            return {}, [], "密钥变量名不可用。"
        key = str(payload.get("api_key") or "").strip() or (os.getenv(env, "").strip() if env else "")
        if env and not key:
            return {}, [], "未找到指定的密钥变量。"
        try:
            auth = payload.get("api_auth") or "bearer"
            if host == "generativelanguage.googleapis.com" and kind == "gemini":
                auth = "x-goog-api-key"
            headers.update(api_protocol.headers(auth, key))
        except ValueError:
            return {}, [], "认证方式或密钥格式无效。"
        if kind == "anthropic":
            headers["anthropic-version"] = api_protocol.ANTHROPIC_VERSION
    conn = (HTTPSConnection if url.scheme == "https" else HTTPConnection)(host, url.port, timeout=6)
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            return {}, [], f"模型目录返回 HTTP {response.status}。"
        maximum = 8 * 1024 * 1024
        raw = response.read(maximum + 1)
        if len(raw) > maximum:
            return {}, [], "模型目录过大。"
        result, ids = _parse_limits(json.loads(raw), model, kind)
        return result, ids, "" if result else "服务商目录未提供该 ID 的上下文上限。"
    except (TimeoutError, OSError, HTTPException):
        return {}, [], "无法连接服务商目录，未重试。"
    except (ValueError, RecursionError):
        return {}, [], "模型目录格式无法识别。"
    finally:
        conn.close()


def lookup_limits(endpoint, model, payload, live=False):
    from utt import model_lab
    protocol = payload.get("api_protocol")
    if not protocol:
        path = endpoint.rstrip("/")
        protocol = ("anthropic-messages" if path.endswith("/messages") else
                    "gemini-generate-content" if path.endswith(":generateContent") else "chat-completions")
    if protocol not in ("chat-completions", "anthropic-messages", "gemini-generate-content"):
        return {"method": "manual", "message": "该协议请手动填写总上下文。"}
    try:
        url = api_protocol.endpoint_parts(endpoint, protocol=protocol)
    except ValueError:
        return {"method": "manual", "message": "请核对接口地址和协议。"}
    target = _catalog_target(url, model, protocol)
    meta = {"query": target[2] if target else None, "provider": target[0] if target else ""}
    ids, note = [], ""
    if live and target and not bridge.SERVER_MODE:
        result, ids, note = _fetch_limits(target, model, payload, url)
        if result:
            result.update(source=target[0] + " · 服务商目录", method="provider")
            model_lab.remember_provider_limits(endpoint, model, result, protocol)
            return {**meta, **result}
    if live or payload.get("local_only") is True:
        model_lab.remember_provider_limits(endpoint, model, None, protocol)
    limits = model_lab.provider_limits(endpoint, model, protocol=protocol)
    if limits:
        return {**meta, "method": "local", **limits, "message": note}
    # Similar IDs are suggestions only. Do not change an inference target implicitly.
    prefix = model.casefold().removeprefix("opencode-go/")
    candidates = ids or model_lab.provider_catalog(endpoint, model, protocol=protocol)
    suggestions = sorted({name for name in candidates if name != model
                          and name.casefold().startswith(prefix)})[:12]
    return {**meta, "method": "manual", "message": note, "suggestions": suggestions}


def model_environment_names():
    """List model-style names without reading any credential values."""
    if bridge.SERVER_MODE:
        return {"endpoints": [], "keys": []}
    names = {n for n in os.environ if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", n)
             and not n.upper().startswith(("UTT_", "AUP_", "AWS_", "GITHUB_", "CI_", "SSH_"))
             and not re.search(r"(?:^|_)(SECRET|PRIVATE|PASSWORD|PASSWD|ACCESS|CREDENTIAL|COOKIE)(?:_|$)", n, re.I)
             and not sanitize.credential_env_policy_error(n)}
    endpoints = {n for n in names if re.search(r"_(?:ENDPOINT|BASE_URL|API_BASE|API_URL)$", n, re.I)
                 and not sanitize.is_secret_env_name(n)}
    providers = {re.sub(r"_(?:API_)?(?:ENDPOINT|BASE_URL|BASE|URL)$", "", n.upper()) for n in endpoints}
    providers.update({"OPENCODE", "DEEPSEEK", "OPENAI", "ANTHROPIC", "GEMINI", "MODEL", "LLM"})
    keys = {n for n in names if re.search(r"(?:^|_)API_KEY$", n, re.I)
            or (n.upper().endswith("_KEY") and n[:-4].upper() in providers)}
    return {"endpoints": sorted(endpoints, key=str.casefold), "keys": sorted(keys, key=str.casefold)}


def model_environment_endpoint(name, protocol):
    """Only resolve the selected URL. No interpolation or network requests."""
    if not isinstance(name, str) or name not in model_environment_names()["endpoints"]:
        raise ValueError("请重新选择接口地址变量。")
    address = os.getenv(name, "").strip()
    if not address:
        raise ValueError("接口地址变量为空，请核对变量或手动填写。")
    if len(address) > 2048 or sanitize.redact_text(address) != address or re.search(r"[%{}$]", address):
        raise ValueError("请使用不含密钥或变量引用的完整接口地址。")
    parts = api_protocol.endpoint_parts(address, mapped=True)
    added = ""
    if protocol in ("", "chat", "chat-completions"):
        path = parts.path.rstrip("/")
        if not path or re.search(r"/v\d+$", path):
            added = CHAT_SUFFIX if path else "/v1" + CHAT_SUFFIX
            address = address.rstrip("/") + added
        protocol = "chat-completions"
    api_protocol.endpoint_parts(address, mapped=protocol == "mapped-json", protocol=protocol)
    return {"endpoint": address, "added": added}


def credential_status(payload: dict) -> dict:
    """Return only a display hint. Never interpolate environment values into errors."""
    name = str(payload.get("api_key_env") or "").strip()
    if not name or len(name) > 128 or sanitize.credential_env_policy_error(name):
        return {"valid": False, "configured": False, "message": "变量名无效或为平台保留凭据。"}
    if bridge.SERVER_MODE:
        return {"valid": True, "configured": False, "message": "无法检查（服务器模式）"}
    configured = bool(os.getenv(name, "").strip())
    return {"valid": True, "configured": configured, "message": "已配置" if configured else "未配置"}


def check_api(payload: dict) -> dict:
    called = False
    status = None

    def report(code, message, *, ok=False, connected=False):
        return {"ok": ok, "code": code, "message": message, "connected": connected,
                "network_called": called, "http_status": status, "inference_called": False}

    if payload.get("api_mapping") is not None:
        return report("no_catalog", "自定义 JSON 不查询目录，请手动填入模型 ID。")
    proto = str(payload.get("api_protocol") or "").strip()
    if proto in ("anthropic-messages", "gemini-generate-content"):
        return report("no_catalog", f"{proto} 原生协议不查询 OpenAI 模型目录，请手动填入模型 ID。")
    url = str(payload.get("endpoint") or "").strip()
    model = str(payload.get("model") or "").strip()
    if bridge.is_example_endpoint(url):
        return report("invalid_endpoint", bridge.EXAMPLE_ENDPOINT_MESSAGE)
    try:
        parts = api_protocol.endpoint_parts(url)
        host, port = parts.hostname, parts.port
        auth = api_protocol.scheme(payload.get("api_auth", "bearer"))
    except ValueError as exc:
        return report("invalid_endpoint", str(exc))

    env_name = str(payload.get("api_key_env") or "").strip()
    if env_name and sanitize.credential_env_policy_error(env_name):
        return report("reserved_credential", "认证变量名无效或属于保留凭据，请使用模型专用的密钥。")
    key = str(payload.get("api_key") or "").strip()
    if env_name and not key:
        if bridge.SERVER_MODE:
            return report("need_key", "服务器模式请使用本次检查的临时密钥。")
        key = os.getenv(env_name, "").strip()
        if not key:
            return report("need_key", "未找到指定的密钥环境变量。请填写本次检查的临时密钥。")
    if key and (len(key) > 8192 or not key.isascii() or not key.isprintable()):
        return report("invalid_key", "密钥格式无效。")

    path = parts.path.rstrip("/")[:-len(CHAT_SUFFIX)] + "/models"
    conn = (HTTPSConnection if parts.scheme == "https" else HTTPConnection)(host, port, timeout=6)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    try:
        headers.update(api_protocol.headers(auth, key))
    except ValueError as exc:
        return report("need_key", str(exc))
    try:
        called = True
        # No redirects, proxy inheritance, SDK retries, prompts or third-party response bodies in logs.
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        status = response.status
        if status != 200:
            reason = {401: "认证失败，请核对密钥。", 403: "无权读取模型列表，请检查权限。",
                      404: "没有找到模型列表接口，请核对地址或咨询服务商。",
                      405: "服务不支持读取模型列表。", 429: "请求受限，请稍后重试。"}
            message = "已阻止重定向，请使用最终接口地址。" if 300 <= status < 400 else reason.get(
                status, "服务未返回模型列表，请检查接口状态。")
            return report("http_error", f"HTTP {status} · {message}")
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            return report("oversize", "模型列表过大，无法核对模型 ID。")
        data = json.loads(raw)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) or
                                             not isinstance(item.get("id"), str) for item in items):
            return report("invalid_response", "接口有响应，但模型列表格式不兼容。")
        if not model:
            return report("no_model", "接口已连接。请填写模型 ID 后再核对该模型。", connected=True)
        if not any(item["id"] == model for item in items):
            return report("not_listed", "接口已连接，返回的列表中未找到该模型 ID。请核对名称和访问权限。", connected=True)
        return report("listed", "接口已连接，模型列表中已找到该 ID。未执行推理。", ok=True, connected=True)
    except ssl.SSLError:
        return report("tls", "TLS 连接失败，请核对地址与证书。")
    except TimeoutError:
        return report("timeout", "连接超时，未重试。")
    except (ValueError, RecursionError):
        return report("invalid_response", "响应无法解析为兼容的模型列表。")
    except (OSError, HTTPException):
        return report("unreachable", "无法连接模型服务，请检查地址、端口与网络。")
    finally:
        conn.close()

