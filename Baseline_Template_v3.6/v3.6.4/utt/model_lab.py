"""模型适配层：配置校验、预设、预算预检、错误分类、有限重试与调用记录。

设计要点：
- 不硬编码具体供应商到通用逻辑；预设仅为可选配置。
- 本机模型使用用户明确选择的协议和认证。
- 请求已发出但服务端是否受理/计费不明确（超时、RemoteDisconnected、EOF、流中断）默认不自动重发，
  记录 ambiguous=True 与 recovery_status，由用户显式重试或从已保存原始回复离线恢复。
- 每次尝试写入调用记录；密钥、请求头不落盘；错误文本统一脱敏。
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import cancel as cancel_mod, call_evidence
from .errors import ConfigError, ModelCallError, ModelReplyTooLargeError, PromptBudgetError
from .sanitize import credential_env_policy_error, is_reserved_credential_env, redact_text
from .storage import atomic_write_json, append_jsonl

DEFAULT_PRESETS_FILE = Path(__file__).resolve().parent.parent / "model_presets.json"

COST_UNKNOWN = "unknown"
COST_LIST_ONLY = "list_price_only"
COST_REPORTED = "reported"

_CJK_RE = re.compile(r"[　-㿿一-鿿豈-﫿가-힯]")


def estimate_tokens(text: str) -> int:
    """保守的 token 估算（CJK≈1.5 字符/token，其他≈4 字符/token），仅用于预算预检。"""
    text = str(text or "")
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return int(math.ceil(cjk / 1.5 + other / 4.0))


_limit_lock = threading.Lock()
_recent_limits = {}


def remember_provider_limits(endpoint, model, limits, protocol):
    """Share a short-lived numerical result with desktop save and preflight."""
    key = (endpoint.strip().rstrip("/"), model.strip(), protocol)
    with _limit_lock:
        if not limits:
            _recent_limits.pop(key, None)
            return
        if len(_recent_limits) >= 128 and key not in _recent_limits:
            del _recent_limits[next(iter(_recent_limits))]
        _recent_limits[key] = (time.monotonic() + 900, dict(limits))


def provider_limits(endpoint: str, model: str, *, protocol: str | None = None) -> dict:
    if protocol in (None, "", "chat-completions", "anthropic-messages", "gemini-generate-content"):
        key = (str(endpoint or "").strip().rstrip("/"), str(model or "").strip(), protocol or "chat-completions")
        with _limit_lock:
            expires, result = _recent_limits.get(key, (0, None))
            if expires > time.monotonic() and result:
                return dict(result)
    return provider_catalog(endpoint, model, protocol=protocol).get(str(model or "").strip(), {})


def provider_catalog(endpoint: str, model: str, *, protocol: str | None = None) -> dict:
    """Optional limits, independent of authentication, dispatch and profile selection.

    Supports external override via UTT_ENDPOINT_LIMITS_FILE (local JSON list) to avoid
    hardcoding provider catalogs in source code. Supports chat-completions,
    anthropic-messages (/messages), and gemini-generate-content (:generateContent).
    """
    from .api_protocol import endpoint_parts
    raw_url = str(endpoint or "").strip()
    url = None
    candidates_proto = (protocol,) if protocol else ("chat-completions", "anthropic-messages", "gemini-generate-content")
    for proto in candidates_proto:
        try:
            url = endpoint_parts(raw_url, protocol=proto)
            break
        except ValueError:
            continue
    if url is None or url.scheme != "https" or url.port not in (None, 443):
        return {}
    candidates = []
    override = os.getenv("UTT_ENDPOINT_LIMITS_FILE", "").strip()
    if override:
        candidates.append(Path(override))
    candidates.append(Path(__file__).with_name("endpoint_limits.json"))
    model = str(model or "").strip()
    found = {}
    for catalog in candidates:
        try:
            if not catalog.is_file():
                continue
            entries = json.loads(catalog.read_text(encoding="utf-8-sig"))
            if not isinstance(entries, list):
                continue
        except (OSError, ValueError):
            continue
        for entry in entries:
            if not (isinstance(entry, dict) and isinstance(entry.get("hosts"), list)
                    and url.hostname in entry["hosts"] and isinstance(entry.get("paths"), list)
                    and isinstance(entry.get("models"), list) and isinstance(entry.get("limits"), dict)):
                continue
            limits = entry["limits"]
            if not all(type(limits.get(k)) is int and 0 < limits[k] < 2**53
                       for k in ("context_limit", "output_limit") if k == "context_limit" or k in limits):
                continue
            for name in entry["models"]:
                if not isinstance(name, str) or not name:
                    continue
                if any(isinstance(p, str) and url.path.rstrip("/") == p.replace("{model}", name)
                       and ("{model}" not in p or name == model) for p in entry["paths"]):
                    found.setdefault(name, dict(limits))
    return found


def prompt_budget(prompt: str, *, max_prompt_chars=0, max_tokens=0, context_window=None) -> dict:
    chars = len(str(prompt or ""))
    estimated = estimate_tokens(prompt)
    violations, warnings = [], []
    if max_prompt_chars and chars > int(max_prompt_chars):
        violations.append(f"提示词 {chars:,} 字符，超过 max_prompt_chars={int(max_prompt_chars):,}（不做静默截断）。")
    if context_window is not None:
        try:
            window = int(context_window)
        except (TypeError, ValueError):
            window = None
        if window and window > 0:
            needed = estimated + int(max_tokens or 0)
            if needed > window:
                violations.append(
                    f"估算输入 {estimated:,} tokens + 输出上限 {int(max_tokens or 0):,} tokens 超过上下文窗口 {window:,}。")
        elif window is not None:
            warnings.append("context_window 配置无效，无法校验输入+输出是否超出上下文窗口。")
    else:
        warnings.append("未配置 context_window：仅校验字符上限，未能核对输入 token + 输出上限。")
    if max_tokens and int(max_tokens) <= 0:
        violations.append("max_tokens 须为正整数。")
    return {
        "ok": not violations,
        "chars": chars,
        "max_chars": int(max_prompt_chars) if max_prompt_chars else 0,
        "estimated_tokens": estimated,
        "max_tokens": int(max_tokens) if max_tokens else 0,
        "context_window": context_window,
        "total_estimated_tokens": estimated + int(max_tokens or 0),
        "violations": violations,
        "warnings": warnings,
        "truncated": False,
    }


def assert_prompt_budget(prompt: str, **kwargs) -> dict:
    report = prompt_budget(prompt, **kwargs)
    if not report["ok"]:
        raise PromptBudgetError("；".join(report["violations"]), chars=report["chars"],
                                max_chars=report["max_chars"], estimated_tokens=report["estimated_tokens"],
                                detail=report)
    return report


def validate_model_configuration(settings: dict, *, require_model: bool = True,
                                 allowed_aup_models: Any = None, profile_only: bool = False) -> dict:
    """离线校验模型配置；不发起网络请求、不等待交互输入。

    allowed_aup_models 仅由后端从本地云端模型注册表读取并校验，用于允许已在云端模型管理中心
    完成加载验证的固定 revision 模型；不传时保持历史固定 Qwen 唯一可用。
    """
    from . import aup_settings

    settings = dict(settings or {})
    for key, default in (("temperature", 0), ("max_tokens", 4096), ("max_prompt_chars", 60000),
                         ("api_timeout", 900), ("context_depth", 1)):
        if settings.get(key) is None:
            settings[key] = default
    errors, warnings, extra_aup = [], [], {}
    mode = str(settings.get("model_mode") or "").strip().lower()
    endpoint = str(settings.get("endpoint") or "").strip()
    model = str(settings.get("model") or "").strip()
    api_key_env = str(settings.get("api_key_env") or "").strip()
    inline_key = str(settings.get("_model_api_key") or settings.get("api_key") or "").strip()
    limits = (provider_limits(endpoint, model, protocol=settings.get("api_protocol"))
              if mode == "api" and settings.get("api_mapping") is None else {})
    window = settings.get("context_window")
    output = settings.get("max_tokens")
    if window is not None and (type(window) is not int or not 1 <= window <= 2**53-1):
        errors.append("context_window 须为正整数。")
    elif limits and window is not None and window > limits["context_limit"]:
        errors.append(f"总上下文超出模型上限 {limits['context_limit']} Token。")
    elif mode != "aup" and window and type(output) is int and output >= window:
        errors.append("输出上限必须小于总上下文，需给提示词留出空间。")
    if limits.get("output_limit") and type(output) is int and output > limits["output_limit"]:
        errors.append(f"max_tokens 超出模型上限 {limits['output_limit']} Token。")
    if mode == "api":
        from . import api_protocol
        try:
            mapping = settings.get("api_mapping")
            proto = api_protocol.normalize_external_protocol(settings.get("api_protocol"), mapped=mapping is not None)
            stream_flag = settings.get("stream", False if (mapping is not None or proto in ("anthropic-messages", "gemini-generate-content")) else True)
            if proto in ("anthropic-messages", "gemini-generate-content") and stream_flag:
                raise ValueError(f"{proto} 协议当前仅支持非流式请求，请关闭流式输出（stream=false）。")
            call_evidence.validate(settings.get("api_policy"), stream=stream_flag)
            api_protocol.endpoint_parts(endpoint, mapped=mapping is not None, protocol=proto)
            if mapping is not None:
                from .http_mapping import validate
                validate(mapping, stream=settings.get("stream", True), thinking=settings.get("disable_thinking"))
            auth_kind = api_protocol.scheme(settings.get("api_auth", "bearer"))
            api_protocol.validate_api_headers(settings.get("api_headers"))
            if not profile_only and (inline_key or not api_key_env):
                api_protocol.headers(auth_kind, inline_key)
        except ValueError as exc:
            errors.append(str(exc))
    if mode == "local":
        from . import local_inference
        try:
            if settings.get("model_retries") or settings.get("retry_ambiguous"):
                raise ValueError("本机推理暂不自动重试，请将重试次数设为 0 并关闭自动重发。")
            call_evidence.validate(settings.get("api_policy"), stream=settings.get("stream", True))
            if settings.get("api_mapping") is not None:
                raise ValueError("本机模式不接受外部映射，已阻止请求。")
            if settings.get("api_headers"):
                raise ValueError("本机模式不支持外部自定义请求头（api_headers）。")
            local_inference.validate(endpoint, settings.get("local_protocol"), settings.get("api_auth"),
                                     env=api_key_env, key=inline_key, stream=settings.get("stream", True),
                                     profile=profile_only)
        except ValueError as exc:
            errors.append(str(exc))
    if mode not in {"local", "api", "aup"}:
        errors.append("model_mode 只能是 local、api 或 aup。")
    if mode in {"local", "api"}:
        if not endpoint:
            errors.append("缺少模型接口地址 endpoint。")
        else:
            try:
                from urllib.parse import urlsplit
                parsed = urlsplit(endpoint)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    errors.append("模型接口地址须为 http/https 的完整 URL。")
                elif (settings.get("api_mapping") is None
                      and settings.get("api_protocol") not in ("anthropic-messages", "gemini-generate-content")
                      and not parsed.path.rstrip("/").endswith("/chat/completions")
                      and "/api/chat" not in parsed.path):
                    errors.append("模型接口地址应以 /chat/completions 结尾（或 Ollama 原生 /api/chat）。")
                elif mode == "local" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
                    errors.append("local 模式只允许本机地址（localhost/127.0.0.1/::1）；远程服务请选择 api 模式。")
            except ValueError:
                errors.append("模型接口地址无法解析。")
    else:
        # AUP 云端推理：支持普通用户官网连接推理会话（attended_session）与服务端令牌路径。
        endpoint = ""
        api_key_env = ""
        inline_key = ""
        if settings.get("aup_transport") == "attended_session":
            extra_aup = {k: settings.get(k) for k in aup_settings.AUP_KEYS if k in settings}
            # Keep this ceiling consistent with the interactive Jupyter worker.
            # Never silently replace the output budget of a comparison run.
            limit = settings.get("aup_context_limit")
            if type(limit) is int and limit > 0 and type(window) is int and window > limit:
                errors.append(f"本次总上下文超过已加载模型的上限 {limit:,} Token。")
            if type(output) is not int or not 1 <= output <= 16384:
                errors.append("当前 AUP 会话的最大输出须在 1 至 16,384 Token 之间。")
            elif type(window) is int and output >= window:
                errors.append("输出上限必须小于总上下文，需给提示词留出空间。")
            if not model:
                model = str(settings.get("aup_model_name") or "").strip()
            if require_model and not model:
                errors.append("缺少已加载的 AUP 云端模型 ID。")
        else:
            aup_errors, aup_warnings, extra_aup = aup_settings.validate_aup_settings(
                settings, allowed_models=allowed_aup_models)
            errors.extend(aup_errors)
            warnings.extend(aup_warnings)
            aup_model = str(extra_aup.get("aup_model_name") or "")
            if model and aup_model and model != aup_model:
                errors.append("模型 ID（model）须与 aup_model_name 一致。")
            if not model:
                model = aup_model
            if require_model and not model:
                errors.append("缺少模型 ID。")
            try:
                if int(settings.get("max_tokens", 0)) != int(extra_aup.get("aup_max_new_tokens") or 0):
                    errors.append("max_tokens 须与 AUP 最大输出 Token（aup_max_new_tokens）一致。")
            except (TypeError, ValueError):
                pass
            if settings.get("stream"):
                warnings.append("AUP 云端推理为非流式批量执行，stream=true 将在执行前归一为 false。")
            if settings.get("api_key_env") or settings.get("_model_api_key") or settings.get("api_key"):
                warnings.append("AUP 模式不使用模型 api_key_env/临时 API Key；Token 只从服务端环境变量 AUP_API_TOKEN 读取。")
    if require_model and not model:
        errors.append("缺少模型 ID。")
    if mode == "api" or (mode == "local" and settings.get("api_auth") != "none" and not errors):
        credential_error = credential_env_policy_error(api_key_env) if api_key_env else ""
        if credential_error:
            # 必须在读取任何环境变量之前拒绝：保留凭据不得被普通模型借用
            errors.append(credential_error)
            auth = {"mode": "rejected", "source": "保留凭据变量被拒绝（未读取）",
                    "env_name": api_key_env, "env_present": False}
        elif profile_only:
            auth = {"mode": "unchecked", "env_name": api_key_env, "env_present": None}
            if not api_key_env and settings.get("api_auth", "bearer") != "bearer":
                warnings.append("已选择密钥认证头。检查或生成时须另填临时密钥。")
        elif inline_key:
            auth = {"mode": "inline", "source": "临时输入密钥", "env_name": api_key_env or "",
                    "env_present": bool(api_key_env and os.getenv(api_key_env))}
        elif api_key_env:
            if os.getenv(api_key_env):
                auth = {"mode": "environment", "source": f"环境变量 {api_key_env}", "env_name": api_key_env, "env_present": True}
            else:
                auth = {"mode": "missing", "source": "", "env_name": api_key_env, "env_present": False}
                errors.append(f"未设置认证环境变量 {api_key_env}，且未提供临时密钥（非交互模式不会弹出输入框）。")
        else:
            auth = {"mode": "none", "source": "无认证", "env_name": "", "env_present": False}
            warnings.append("未配置认证变量或临时密钥：仅适用于免认证端点。")
    elif mode == "aup":
        if settings.get("aup_transport") == "attended_session":
            auth = {"mode": "attended_session", "source": "本人 AUP 官网专用窗口推理会话（普通用户）",
                    "env_name": "", "env_present": True}
        else:
            present = bool(os.getenv("AUP_API_TOKEN", "").strip())
            auth = {"mode": "server_env", "source": "服务端环境变量 AUP_API_TOKEN（不返回前端）",
                    "env_name": "AUP_API_TOKEN", "env_present": present}
            if not present:
                warnings.append("未设置服务端环境变量 AUP_API_TOKEN：AUP 云端未配置，提交前需在服务端注入假/真实凭据（Token 不进入前端）。")
    else:
        auth = {"mode": "none", "source": "本机免认证或配置无效", "env_name": "", "env_present": False}

    try:
        temperature = float(settings.get("temperature", 0))
        if not (0 <= temperature <= 2):
            errors.append("temperature 须在 0 到 2 之间。")
    except (TypeError, ValueError):
        errors.append("temperature 须为数字。")
    for key, minimum in (("max_tokens", 1), ("max_prompt_chars", 1), ("api_timeout", 1)):
        try:
            value = settings.get(key)
            if type(value) is not int or not minimum <= value <= 2**53-1:
                errors.append(f"{key} 须为正整数。")
        except (TypeError, ValueError):
            errors.append(f"{key} 须为正整数。")
    try:
        depth = settings.get("context_depth", 0)
        if type(depth) is not int or depth < 0:
            errors.append("context_depth 须为非负整数。")
    except Exception:
        errors.append("context_depth 须为非负整数。")
    for key in ("defect_limit", "defect_seed", "model_retries"):
        if settings.get(key) is not None:
            try:
                value = int(settings.get(key))
                if key == "defect_limit" and value < 0:
                    errors.append("defect_limit 须为非负整数。")
                if key == "model_retries" and value < 0:
                    errors.append("model_retries 须为非负整数。")
            except (TypeError, ValueError):
                errors.append(f"{key} 须为整数。")
    if model and not model.strip():
        errors.append("模型 ID 不能为空。")
    result = {"ok": not errors, "errors": errors, "warnings": warnings, "auth": auth,
              "model_mode": mode, "endpoint": endpoint, "model": model,
              "api_key_env": "" if mode == "aup" else api_key_env}
    if mode == "aup":
        result["aup_settings"] = dict(extra_aup)
    return result


def validate_or_raise(settings: dict, *, require_model: bool = True) -> dict:
    report = validate_model_configuration(settings, require_model=require_model)
    if not report["ok"]:
        raise ConfigError("；".join(report["errors"]), field="model", kind="model_config")
    return report


# ---------------------------------------------------------------------------
# 模型预设（可选；不含任何密钥）
# ---------------------------------------------------------------------------

def load_model_presets(path=None) -> list[dict]:
    candidates = []
    if path:
        candidates.append(Path(path))
    if os.getenv("UTT_MODEL_PRESETS"):
        candidates.append(Path(os.getenv("UTT_MODEL_PRESETS")))
    candidates.append(DEFAULT_PRESETS_FILE)
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
            items = data.get("presets") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            presets = []
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                clean = {
                    "id": str(item.get("id")),
                    "label": str(item.get("label") or item.get("id")),
                    "model_mode": str(item.get("model_mode") or "api"),
                    "endpoint": str(item.get("endpoint") or ""),
                    "model": str(item.get("model") or ""),
                    "api_mapping": item.get("api_mapping"),
                    "api_protocol": item.get("api_protocol"),
                    "api_headers": item.get("api_headers") if isinstance(item.get("api_headers"), dict) else None,
                    "local_protocol": item.get("local_protocol"),
                    "api_auth": item.get("api_auth", "none" if item.get("model_mode") == "local" else "bearer"),
                    "api_key_env": str(item.get("api_key_env") or ""),
                    "context_window": item.get("context_window"),
                    "max_tokens": item.get("max_tokens"),
                    "temperature": item.get("temperature"),
                    "notes": str(item.get("notes") or item.get("description") or ""),
                }
                if isinstance(item.get("capabilities"), dict):
                    from .model_capabilities import normalize_capabilities
                    clean["capabilities"] = normalize_capabilities(item.get("capabilities"))
                if item.get("parameter_profile"):
                    clean["parameter_profile"] = str(item.get("parameter_profile"))
                if clean["model_mode"] == "local" and not clean["local_protocol"]:
                    clean["api_key_env"] = ""
                elif clean.get("api_key_env") and credential_env_policy_error(clean["api_key_env"]):
                    # 预设不得携带平台/AUP 保留凭据变量或非法变量名；整项跳过并保持透明。
                    continue
                presets.append(clean)
            if presets:
                return presets
        except (OSError, ValueError):
            continue
    return []


# ---------------------------------------------------------------------------
# 响应用量与成本归一化
# ---------------------------------------------------------------------------

def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _dig(raw, *path):
    node = raw
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _first_number(raw, candidates):
    for path in candidates:
        value = _number(_dig(raw, *path) if isinstance(path, tuple) else _dig(raw, path))
        if value is not None:
            return value
    return None


def normalize_usage(raw_usage, *, requested_model="", response_model="", latency_seconds=None) -> dict:
    raw = dict(raw_usage or {}) if isinstance(raw_usage, dict) else {}
    prompt_tokens = _number(raw.get("prompt_tokens"))
    completion_tokens = _number(raw.get("completion_tokens"))
    total_tokens = _number(raw.get("total_tokens"))
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    reasoning = _first_number(raw, (
        ("completion_tokens_details", "reasoning_tokens"), "reasoning_tokens",
        ("output_tokens_details", "reasoning_tokens")))
    cached = _first_number(raw, (
        ("prompt_tokens_details", "cached_tokens"), "cached_tokens",
        "prompt_cache_hit_tokens", ("input_tokens_details", "cached_tokens")))
    list_cost = _first_number(raw, ("list_cost", ("opencode", "list_cost"), ("cost_details", "list_cost")))
    allowance = _first_number(raw, ("allowance", ("opencode", "allowance"), "subscription_allowance"))
    explicit_actual = _first_number(raw, ("actual_cost", "billed_cost"))
    cost_number = _number(raw.get("cost"))
    if explicit_actual is not None:
        actual_charge = explicit_actual
    elif cost_number is not None and cost_number > 0:
        actual_charge = cost_number
    else:
        actual_charge = None  # 0 或缺省都视为未知实际扣费，不虚构
    billing_source = raw.get("billing_source") or _dig(raw, "opencode", "billing_source")
    currency = raw.get("currency")
    if actual_charge is not None:
        knowledge = COST_REPORTED
    elif list_cost is not None or allowance is not None:
        knowledge = COST_LIST_ONLY
    else:
        knowledge = COST_UNKNOWN
        currency = None
    safe_raw = {}
    for key, value in raw.items():
        if isinstance(value, (dict, list)):
            safe_raw[key] = value
        elif isinstance(value, (int, float)) or value is None:
            safe_raw[key] = value
        else:
            safe_raw[key] = redact_text(value)
    token_reported = any(value is not None for value in (prompt_tokens, completion_tokens, total_tokens))
    return {
        "requested_model": requested_model or "",
        "response_model": response_model or "",
        "token_source": "reported" if token_reported else "missing",
        "model_match": (str(requested_model).strip() == str(response_model).strip())
        if requested_model and response_model else None,
        "prompt_tokens": int(prompt_tokens) if prompt_tokens is not None else None,
        "completion_tokens": int(completion_tokens) if completion_tokens is not None else None,
        "total_tokens": int(total_tokens) if total_tokens is not None else None,
        "reasoning_tokens": int(reasoning) if reasoning is not None else None,
        "cached_tokens": int(cached) if cached is not None else None,
        "latency_seconds": round(float(latency_seconds), 3) if latency_seconds is not None else None,
        "cost": {
            "knowledge": knowledge,
            "currency": currency,
            "list_cost": list_cost,
            "actual_charge": actual_charge,
            "subscription_allowance": allowance,
            "billing_source": billing_source,
        },
        "raw_usage": safe_raw,
    }


def merge_usage_into(usage: dict | None, meta: dict) -> None:
    """保持旧 usage 字段（prompt_tokens 等）兼容的同时写入详细口径。"""
    if not isinstance(usage, dict):
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "cached_tokens"):
        if meta.get(key) is not None:
            usage[key] = meta[key]
    usage["requested_model"] = meta.get("requested_model") or ""
    usage["response_model"] = meta.get("response_model") or ""
    usage["cost_details"] = meta.get("cost")
    if meta.get("raw_usage"):
        for key, value in meta["raw_usage"].items():
            usage.setdefault(key, value)


# ---------------------------------------------------------------------------
# 异常分类
# ---------------------------------------------------------------------------

_QUOTA_HINTS = ("quota", "insufficient", "billing", "余额", "额度", "exceeded your current quota", "credit")


def classify_exception(exc: BaseException) -> dict:
    from .http_mapping import InconsistentUsageError
    if isinstance(exc, InconsistentUsageError):
        return {"kind": "inconsistent_usage", "http_status": None, "retryable": False,
                "ambiguous": False, "reason": "服务端用量矛盾，已拒绝响应，不采用用量，不自动重试。"}
    if isinstance(exc, cancel_mod.CancelledError):
        return {"kind": "cancelled", "http_status": None, "retryable": False, "ambiguous": False, "reason": str(exc)}
    message = str(exc)
    name = type(exc).__name__
    if isinstance(exc, ModelReplyTooLargeError) or "超过大小上限" in message or "回复大小限制" in message:
        return {"kind": "reply_too_large", "http_status": None, "retryable": False, "ambiguous": False,
                "reason": "模型回复超过大小限制（读取阶段中止），不是网络故障，不自动重试"}
    match = re.search(r"返回\s+HTTP\s+(\d{3})", message)
    if match:
        status = int(match.group(1))
        lowered = message.lower()
        if status == 429:
            if any(hint in lowered for hint in _QUOTA_HINTS):
                return {"kind": "quota_exhausted", "http_status": 429, "retryable": False, "ambiguous": False,
                        "reason": "额度或余额不足（429），停止重试"}
            return {"kind": "http_429", "http_status": 429, "retryable": True, "ambiguous": False,
                    "reason": "服务端限流（请求未被处理），可退避重试"}
        if status == 408:
            return {"kind": "http_408", "http_status": 408, "retryable": True, "ambiguous": False,
                    "reason": "服务端请求超时响应"}
        if status >= 500:
            return {"kind": "http_5xx", "http_status": status, "retryable": True, "ambiguous": False,
                    "reason": "服务端错误响应（未生成内容）"}
        if status in (400, 401, 403, 404, 413, 422):
            return {"kind": f"http_{status}", "http_status": status, "retryable": False, "ambiguous": False,
                    "reason": f"请求被拒绝（HTTP {status}），修改配置前不应重试"}
        return {"kind": f"http_{status}", "http_status": status, "retryable": False, "ambiguous": False,
                "reason": f"HTTP {status} 错误"}
    if "达到输出上限" in message:
        return {"kind": "truncated", "http_status": None, "retryable": False, "ambiguous": False,
                "reason": "模型输出达到 max_tokens 被截断（原始回复已保存）"}
    if "空回复" in message or "缺少文本正文" in message:
        return {"kind": "empty_response", "http_status": None, "retryable": False, "ambiguous": False,
                "reason": "模型返回空正文（响应已读取但没有最终回答内容），不自动重试"}
    if "不是 JSON" in message:
        return {"kind": "non_json", "http_status": None, "retryable": False, "ambiguous": False,
                "reason": "模型服务返回的正文不是 JSON（常见于网关错误页）"}
    if "流式响应中断" in message:
        return {"kind": "stream_interrupted", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "流式响应中途断开，服务端是否已受理/计费不明确"}
    if "Remote end closed connection" in message or "RemoteDisconnected" in message or name == "RemoteDisconnected":
        return {"kind": "remote_disconnected", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "连接被远端关闭（无响应），服务端是否已受理/计费不明确"}
    if "unexpected EOF" in message or "IncompleteRead" in message or name in {"IncompleteRead", "IncompleteReadError"}:
        return {"kind": "unexpected_eof", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "响应提前结束（unexpected EOF），服务端是否已受理/计费不明确"}
    if "秒内没有响应" in message or isinstance(exc, TimeoutError) or name in {"timeout", "TimeoutExpired"}:
        return {"kind": "timeout", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "等待响应超时，服务端是否已受理/计费不明确"}
    lowered = message.lower()
    if "certificate verify failed" in lowered or "certificate" in lowered:
        return {"kind": "tls", "http_status": None, "retryable": False, "ambiguous": False,
                "reason": "TLS 证书校验失败"}
    if ("connection refused" in lowered or "actively refused" in lowered
            or "name or service not known" in lowered or "getaddrinfo" in lowered
            or "nodename nor servname" in lowered):
        return {"kind": "connection", "http_status": None, "retryable": True, "ambiguous": False,
                "reason": "连接未建立（请求未送达），可退避重试"}
    if "ssl" in lowered and "eof" in lowered:
        return {"kind": "tls", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "TLS 连接过早关闭，服务端是否已受理不明确"}
    if "连不上模型服务" in message:
        return {"kind": "connection", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "网络连接异常，无法确认服务端是否已受理"}
    if isinstance(exc, (ConnectionRefusedError,)):
        return {"kind": "connection", "http_status": None, "retryable": True, "ambiguous": False,
                "reason": "连接被拒绝（请求未送达）"}
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return {"kind": "connection", "http_status": None, "retryable": True, "ambiguous": True,
                "reason": "连接被重置，服务端是否已受理不明确"}
    if isinstance(exc, ConfigError):
        return {"kind": "config", "http_status": None, "retryable": False, "ambiguous": False, "reason": message}
    return {"kind": "unknown", "http_status": None, "retryable": False, "ambiguous": False,
            "reason": redact_text(message)[:300]}


def recovery_hint(kind: str) -> str:
    return {
        "inconsistent_usage": "请核对响应字段映射和服务端用量统计口径，并核实是否扣费。",
        "http_400": "检查模型 ID 与请求参数（max_tokens 等）。",
        "http_401": "认证失败：检查密钥环境变量或临时密钥是否正确、是否过期。",
        "http_403": "无权限访问该模型：检查密钥权限或换用有权限的模型。",
        "http_404": "接口地址或模型名称错误：检查 endpoint 与模型 ID。",
        "http_413": "提示词过长：减少输入文件/需求或调整参数。",
        "http_422": "请求参数不被接受：检查模型与参数组合。",
        "http_429": "被限流：稍后重试，或降低并发。",
        "quota_exhausted": "额度/余额不足：检查账户余额或套餐，不要盲目重试。",
        "http_5xx": "模型服务端异常，请求可能已被受理并计费。请先核实服务端记录和用量，再决定是否重试。",
        "timeout": "响应超时：服务端可能已受理并计费；请确认后再手动重试，或缩短提示词/提高 api_timeout。",
        "remote_disconnected": "连接被远端关闭且无响应：服务端可能已受理并计费；默认不自动重发，可手动按原参数重试。",
        "unexpected_eof": "响应不完整（unexpected EOF）：服务端可能已受理；默认不自动重发。",
        "stream_interrupted": "流式响应中断：服务端可能已受理；默认不自动重发。",
        "connection": "连接失败：检查接口地址、网络与代理。",
        "tls": "TLS/证书错误：检查网络代理或证书配置。",
        "non_json": "网关返回了非 JSON 内容：检查 endpoint 是否为 Chat Completions API。",
        "truncated": "模型输出达到 max_tokens 被截断：原始回复已保存，可调大 max_tokens 或缩小范围后重试。",
        "empty_response": "模型返回空正文：检查模型/网关是否只返回 reasoning 或被内容过滤；原始响应元数据与错误记录已保留。",
        "reply_too_large": "模型回复超过大小上限：已在读取阶段中止且未自动重试；请调大 UTT_MAX_MODEL_REPLY_MB/UTT_MAX_MODEL_REPLY_BYTES，或缩小请求范围后重试。",
        "existing_file_conflict": "请查看关联实验，预览重名文件并重命名另存。保留原实验，不需要再次推理。若无法安全改名，请调整输出路径后再生成。",
        "invalid_tests": "模型回复未通过测试文件校验。请保留原始回复，先核对格式和完整性。可用时尝试离线解析，内容不完整时需重新生成。",
    }.get(kind, "检查错误信息后重试。")


# ---------------------------------------------------------------------------
# 调用记录
# ---------------------------------------------------------------------------

def _call_log_file(path) -> Path:
    path = Path(path)
    markdown = path.suffix.lower() not in {".json", ".jsonl"}
    if markdown:
        path = path.with_suffix(".json")
    return path


def _truncated_calls(raw):
    # Salvage only complete objects from a leading calls array. Never rewrite the file.
    match = re.match(r'\s*\{\s*"calls"\s*:\s*\[\s*', raw)
    if not match:
        return []
    rows, offset, decoder = [], match.end(), json.JSONDecoder()
    while offset < len(raw):
        try:
            row, end = decoder.raw_decode(raw, offset)
        except (ValueError, RecursionError):
            break
        rows.append(row)
        sep = re.compile(r"\s*,\s*").match(raw, end)
        if not sep:
            break
        offset = sep.end()
    return rows


def readable_call(row):
    return isinstance(row, dict) and isinstance(row.get("status"), str) and bool(row["status"].strip())


def load_call_log(path) -> dict:
    """Keep original rows for ID checks. Use call_log_view for trusted calls."""
    path = _call_log_file(path)
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {"calls": [], "_read_state": "missing"}
    except (OSError, UnicodeError):
        return {"calls": [], "_read_state": "unreadable"}
    try:
        data = json.loads(raw)
        # _read_state is parser metadata, never a trusted field in persisted JSON.
        if isinstance(data, dict) and "_read_state" in data:
            data["_read_state"] = "reserved_field"
    except (ValueError, RecursionError):
        data = {"calls": _truncated_calls(raw), "_read_state": "corrupt"}
    if not isinstance(data, dict) or not isinstance(data.get("calls"), list):
        return {"calls": [], "_read_state": "corrupt"}
    # A row with an invalid status may still contradict another row's charge.
    if not all(readable_call(row) for row in data["calls"]):
        data["_read_state"] = "partial"
    keys = ("discarded_count", "discarded_failed_count")
    # Legacy files with no counts or two nulls genuinely lack lifetime totals.
    # One missing field, malformed numbers or contradictory totals are corruption.
    if (any(k in data for k in keys) and not all(k in data and data[k] is None for k in keys)
            and _discarded_call_counts(data) is None):
        data["_read_state"] = "invalid_counts"
    return data


CALL_LOG_LIMIT = 200


def _discarded_call_counts(log: dict) -> tuple[int, int] | None:
    # A legacy log at the retention limit may already have lost older records.
    if "discarded_count" not in log and "discarded_failed_count" not in log:
        return (0, 0) if len(log["calls"]) < CALL_LOG_LIMIT else None
    count, failed = log.get("discarded_count"), log.get("discarded_failed_count")
    if type(count) is int and type(failed) is int and 0 <= failed <= count:
        return count, failed
    return None


def group_calls(rows):
    """Group only by nonempty IDs. Never merge on body, model or timestamps."""
    first = {}
    repeated = set()
    disputed = set()
    kept = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = row.get("call_id")
        if not isinstance(key, str) or not key.strip():
            kept.append(row)  # Legacy entries have no reliable grouping key.
        elif key not in first:
            first[key] = row
            kept.append(row)
        else:
            repeated.add(key)
            # JSON comparison distinguishes booleans from numeric counters.
            if json.dumps(first[key], sort_keys=True) != json.dumps(row, sort_keys=True):
                disputed.add(key)
    kept = [r for r in kept if readable_call(r)
            and (not isinstance(r.get("call_id"), str) or r["call_id"] not in disputed)]
    return kept, repeated, disputed


def call_log_view(log: dict):
    """Calculate retained counts independently of display limits and optional lifetime totals."""
    state = log.get("_read_state", "ok")
    discarded = None if state != "ok" else _discarded_call_counts(log)
    calls, repeated, disputed = group_calls(log["calls"])
    count = len(calls)
    failed = sum(call.get("status") != "ok" for call in calls)
    warning = {"invalid_counts": "丢弃记录计数无效，累计次数未知。",
               "reserved_field": "日志含内部状态字段，保留可读条目，累计次数未知。",
               "missing": "未找到调用记录，累计次数未知。", "unreadable": "调用记录无法读取。",
               "corrupt": "调用记录损坏，只显示可读取的条目。", "partial": "部分调用记录无效，只显示可读条目。"}
    message = warning.get(state, "历史记录不完整，累计次数未知。" if discarded is None else "")
    if repeated:
        message += f"有 {len(repeated)} 个重复调用编号，完全相同的记录只计一次。"
    if disputed:
        discarded = None
        message += f"其中 {len(disputed)} 个编号内容冲突，待核记录不计入次数或费用，累计次数未知。"
    elif state == "partial":
        message += "累计次数未知。"
    return calls, {
        "count": count, "failed_count": failed, "read_state": state, "complete": discarded is not None,
        "retained_rows": len(log["calls"]), "duplicate_ids": len(repeated),
        "disputed_ids": len(disputed), "warning": message,
        "total_count": count + discarded[0] if discarded is not None else None,
        "total_failed_count": failed + discarded[1] if discarded is not None else None,
    }


def call_log_counts(log: dict) -> dict:
    return call_log_view(log)[1]


def _fixture_calls(path):
    """Only the isolated harness can designate a synthetic runs directory."""
    import sys
    if not (getattr(sys, "_utt_offline_ready", False) is True and
            getattr(sys, "_utt_offline_guard_installed", False) is True):
        return False
    import hashlib
    root = Path(os.environ["UTT_OFFLINE_ROOT"])
    runs = path.resolve().parent.parent
    if not root.is_absolute() or not runs.is_relative_to(root):
        return False
    marker = root / ("fixture-" + hashlib.sha256(str(runs).encode()).hexdigest())
    return marker.is_file() and marker.resolve() == marker and marker.read_bytes() == b"synthetic-model-v1"


def record_call(path, record: dict) -> None:
    path = _call_log_file(path)
    log = load_call_log(path)
    if log.pop("_read_state", "ok") not in {"ok", "missing"}:
        raise ValueError("原始调用记录不完整，拒绝覆盖，请先保留并核对日志。")
    if _fixture_calls(path):
        record = dict(record, simulation_source="fixture")
    discarded = _discarded_call_counts(log)
    calls = log.get("calls") or []
    if group_calls(calls)[1]:
        raise ValueError("原始日志包含重复调用编号，拒绝覆盖，请先保留并核对日志。")
    existing = next((item for item in calls if item.get("call_id") == record.get("call_id")), None)
    if existing is not None:
        existing.clear()
        existing.update(record)
    else:
        calls.append(record)
    removed = calls[:-CALL_LOG_LIMIT]
    log["calls"] = calls[-CALL_LOG_LIMIT:]
    log["discarded_count"] = discarded[0] + len(removed) if discarded is not None else None
    log["discarded_failed_count"] = (discarded[1] + sum(c.get("status") != "ok" for c in removed)
                                     if discarded is not None else None)
    log["updated_at"] = datetime.now().isoformat(timespec="seconds")
    atomic_write_json(path, log)
    jsonl = path.with_name(path.stem + ".jsonl")
    try:
        append_jsonl(jsonl, {"recorded_at": datetime.now().isoformat(timespec="seconds"), **record})
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 统一调用入口
# ---------------------------------------------------------------------------

def call_model(*, prompt: str, endpoint: str, model: str, model_mode: str = "api",
               api_key_env: str = "", api_key: str = "", api_auth: str = "bearer", local_protocol=None, api_protocol=None, api_mapping=None, api_policy=None, api_headers=None, max_tokens: int = 4096,
               temperature: float = 0, ollama_json: bool = False, timeout: int = 900,
               stream: bool = True, reply_path=None, usage=None, telemetry=None,
               call_log_path=None, phase: str = "generation", request_label: str = "",
               max_retries=None, retry_backoff: float = 2.0, retry_ambiguous: bool = False,
               max_prompt_chars=None, context_window=None, cancel_check=None,
               extra_meta=None, max_reply_bytes=None, capabilities=None, on_final_error=None) -> dict:
    """带异常分类/有限重试/调用记录的模型调用；返回 {text, meta, call_id, attempts}。"""
    if str(model_mode or "").strip().lower() == "aup":
        raise ConfigError(
            "AUP 云端模型必须通过批量推理协调器（AUPCloudProvider）在单次受控 GPU 会话内执行，"
            "不能伪装为普通 Chat Completions 单请求调用。",
            field="model_mode", kind="aup_batch_required")
    local = str(model_mode or "").strip().lower() == "local"
    ext_protocol = None
    validated_headers = {}
    if local:
        from . import local_inference
        call_evidence.validate(api_policy, stream=stream)
        if api_mapping is not None:
            raise ValueError("本机模式不接受外部映射。")
        if api_headers:
            raise ValueError("本机模式不支持外部自定义请求头（api_headers）。")
        local_inference.validate(endpoint, local_protocol, api_auth, env=api_key_env, key=api_key, stream=stream)
        ollama_json = local_protocol == "ollama"
        if not str(model or "").strip():
            raise ValueError("请填写本机模型 ID。")
    else:
        ollama_json = False
        from . import api_protocol as _api_proto
        ext_protocol = _api_proto.normalize_external_protocol(api_protocol, mapped=api_mapping is not None)
        if ext_protocol in ("anthropic-messages", "gemini-generate-content") and stream:
            raise ValueError(f"{ext_protocol} 协议当前仅支持非流式请求，请关闭流式输出（stream=false）。")
        call_evidence.validate(api_policy, stream=stream)
        _api_proto.endpoint_parts(endpoint, mapped=api_mapping is not None, protocol=ext_protocol)
        if api_mapping is not None:
            from .http_mapping import validate
            validate(api_mapping, stream=stream, thinking=(capabilities or {}).get("disable_thinking"))
        _api_proto.scheme(api_auth)
        validated_headers = _api_proto.validate_api_headers(api_headers)
        credential_error = credential_env_policy_error(api_key_env)
        if credential_error:
            raise ConfigError(credential_error, field="api_key_env", kind="reserved_credential")
        api_key_env = str(api_key_env or "").strip()
    import project_runner as runner  # 延迟导入，避免与 project_runner 循环导入

    budget = None
    if max_prompt_chars is not None or context_window is not None:
        budget = assert_prompt_budget(prompt, max_prompt_chars=max_prompt_chars or 0,
                                      max_tokens=max_tokens, context_window=context_window)
    retries = 0 if local else (2 if max_retries is None else max(0, int(max_retries)))
    check = cancel_check or cancel_mod.check_cancelled
    call_id = f"{phase}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    params = {
        "model_mode": "local" if local else "api",
        "api_auth": api_auth, "protocol": local_protocol if local else ext_protocol,
        "api_mapping": None if local else api_mapping,
        "api_policy": api_policy,
        **({"api_headers": validated_headers} if validated_headers else {}),
        "model": model, "endpoint": endpoint, "max_tokens": max_tokens,
        "temperature": temperature, "stream": bool(stream), "ollama_json": bool(ollama_json),
    }
    prompt_text = str(prompt or "")
    prompt_sha = __import__("hashlib").sha256(prompt_text.encode("utf-8")).hexdigest()
    attempt_records = []
    last_error = None
    total_attempts = retries + 1

    def save_record(status, *, attempt_no, error_info=None, meta=None, started_at=None, started=None):
        record = {
            "call_id": call_id,
            "phase": phase,
            "request_label": request_label,
            "status": status,
            "requested_model": model,
            "response_model": (meta or {}).get("response_model", ""),
            "endpoint": endpoint,
            "endpoint_host": _host(endpoint),
            "prompt_sha256": prompt_sha,
            "prompt_chars": len(prompt_text),
            "estimated_prompt_tokens": estimate_tokens(prompt_text),
            "budget": budget,
            "params": params,
            "wire": (meta or {}).get("wire"),
            "params_sha256": __import__("hashlib").sha256(
                json.dumps(params, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
            "attempt_no": attempt_no,
            "total_attempts": total_attempts,
            "attempts": [dict(item) for item in attempt_records],
            "started_at": started_at or datetime.now().isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "duration_seconds": round(time.monotonic() - started, 3) if started is not None else None,
            "error": error_info,
            "error_kind": (error_info or {}).get("kind", ""),
            "error_message": (error_info or {}).get("message", ""),
            "recovery_status": (error_info or {}).get("recovery_status", "completed" if status == "ok" else "failed"),
            "recovery_hint": recovery_hint((error_info or {}).get("kind", "")) if error_info else "",
            "ambiguous": bool((error_info or {}).get("ambiguous")),
            "finish_reason": (meta or {}).get("finish_reason"),
            "raw_reply_path": (meta or {}).get("raw_reply_path", ""),
            "raw_reply_sha256": (meta or {}).get("raw_reply_sha256", ""),
            "response_saved": bool((meta or {}).get("response_saved")),
            "reasoning_chars": (meta or {}).get("reasoning_chars", 0),
            "reasoning_path": (meta or {}).get("reasoning_path", ""),
            "parameter_adjustments": list((meta or {}).get("parameter_adjustments") or []),
            "effective_parameters": (meta or {}).get("effective_parameters"),
            "capabilities": (meta or {}).get("capabilities"),
            "usage": (meta or {}).get("usage"),
            "token_source": ((meta or {}).get("usage") or {}).get("token_source")
            if isinstance((meta or {}).get("usage"), dict) else (
                "reported" if (meta or {}).get("usage_reported") else "missing"),
            "telemetry": {
                "calls": 1, "wall_seconds": record_wall,
                "api_error": redact_text(str((error_info or {}).get("message", "")))[:300] if error_info else "",
                "error_kind": (error_info or {}).get("kind", ""),
                "recovery_status": (error_info or {}).get("recovery_status", "" if not error_info else "failed"),
                "attempts": attempt_no,
                "response_model": (meta or {}).get("response_model", ""),
            },
            "extra": dict(extra_meta or {}),
        }
        record["api_evidence"] = call_evidence.evidence(record, api_policy)
        if call_log_path:
            try:
                record_call(call_log_path, record)
            except OSError:
                pass
        return record

    # record_wall 在每个分支前动态更新，供 save_record 写 telemetry
    record_wall = 0.0
    for attempt_no in range(1, total_attempts + 1):
        check()
        started = time.monotonic()
        attempt_started_at = datetime.now().isoformat(timespec="seconds")
        response_meta = {}
        attempt_reply = Path(reply_path) if reply_path else None
        if reply_path and attempt_no > 1:
            p = Path(reply_path)
            attempt_reply = p.with_name(f"{p.stem}.attempt{attempt_no}{p.suffix}")
        try:
            from .api_protocol import inference_conversation
            with inference_conversation(str(call_log_path or call_id)):
                text = runner.send_prompt(
                    prompt, endpoint, model, api_key_env, max_tokens, temperature,
                    ollama_json=ollama_json, reply_path=attempt_reply, api_key=api_key,
                    api_auth=api_auth, strict_api=True,
                    api_protocol=None if local else ext_protocol,
                    api_mapping=None if local else api_mapping,
                    api_headers=None if local else (validated_headers or None),
                    usage=None, timeout=timeout, telemetry=None, stream=stream,
                    cancel_check=check, response_meta=response_meta,
                    max_reply_bytes=max_reply_bytes,
                    parameter_capabilities=capabilities,
                    **({"context_window": context_window} if local and context_window is not None else {}),
                )
            duration = round(time.monotonic() - started, 3)
            record_wall = duration
            raw_path = str(attempt_reply) if attempt_reply else ""
            raw_bytes = b""
            if attempt_reply and Path(attempt_reply).is_file():
                raw_bytes = Path(attempt_reply).read_bytes()
                if reply_path and Path(attempt_reply) != Path(reply_path):
                    from .storage import atomic_write_bytes
                    atomic_write_bytes(Path(reply_path), raw_bytes)
                    raw_path = str(reply_path)
            norm = normalize_usage(
                call_evidence.reported_usage(response_meta), requested_model=model,
                response_model=response_meta.get("response_model", ""),
                latency_seconds=duration)
            merge_usage_into(usage, norm)
            meta = {
                "call_id": call_id,
                "phase": phase,
                "finish_reason": response_meta.get("finish_reason"),
                "response_model": response_meta.get("response_model", ""),
                "requested_model": model,
                "model_match": norm.get("model_match"),
                "stream": bool(response_meta.get("stream_used", stream)),
                "raw_reply_path": raw_path,
                "raw_reply_sha256": __import__("hashlib").sha256(raw_bytes).hexdigest() if raw_bytes else "",
                "response_saved": bool(raw_path),
                "reasoning_content": response_meta.get("reasoning_content", ""),
                "reasoning_chars": response_meta.get("reasoning_chars", 0),
                "reasoning_path": response_meta.get("reasoning_path", ""),
                "parameter_adjustments": list(response_meta.get("parameter_adjustments") or []),
                "wire": response_meta.get("wire"),
                "effective_parameters": response_meta.get("effective_parameters"),
                "requested_parameters": response_meta.get("requested_parameters"),
                "capabilities": response_meta.get("capabilities"),
                "usage": norm,
                "token_source": norm.get("token_source"),
                "latency_seconds": duration,
                "budget": budget,
            }
            attempt_records.append({"attempt_no": attempt_no, "status": "ok", "duration_seconds": duration,
                                    "started_at": attempt_started_at, "response_model": meta["response_model"],
                                    "finish_reason": meta["finish_reason"]})
            record = save_record("ok", attempt_no=attempt_no, meta=meta, started_at=attempt_started_at,
                                 started=time.monotonic() - duration)
            if isinstance(telemetry, dict):
                telemetry["calls"] = int(telemetry.get("calls") or 0) + 1
                telemetry["wall_seconds"] = round(float(telemetry.get("wall_seconds") or 0) + duration, 3)
                telemetry["attempts"] = int(telemetry.get("attempts") or 0) + attempt_no
                telemetry["requested_model"] = model
                telemetry["response_model"] = meta["response_model"]
                telemetry["error_kind"] = ""
                telemetry["recovery_status"] = "completed"
                telemetry["api_error"] = ""
                telemetry["usage_details"] = norm
                telemetry["call_ids"] = list(telemetry.get("call_ids") or []) + [call_id]
            return {"text": text, "meta": meta, "call_id": call_id, "attempts": attempt_records, "record": record}
        except cancel_mod.CancelledError:
            if local and response_meta.get("wire"):
                record_wall = round(time.monotonic() - started, 3)
                reported = call_evidence.reported_usage(response_meta)
                save_record("error", attempt_no=attempt_no, started_at=attempt_started_at, started=started,
                            error_info={"kind": "cancelled", "retryable": False, "ambiguous": True,
                                        "message": "推理期间取消，请核对账单。", "recovery_status": "cancelled"},
                            meta={"wire": response_meta["wire"],
                                  "usage": normalize_usage(reported, requested_model=model) if reported else None})
            raise
        except Exception as exc:  # noqa: BLE001
            duration = round(time.monotonic() - started, 3)
            record_wall = duration
            info = classify_exception(exc)
            reported = call_evidence.reported_usage(response_meta)
            partial = (normalize_usage(reported, requested_model=model,
                                       response_model=response_meta.get("response_model", ""))
                       if reported else None)
            if local:
                info["retryable"] = False
            if (info["ambiguous"] or partial or (response_meta.get("wire") or {}).get("invalid_usage")
                    or info["kind"] in {"http_408", "http_5xx", "timeout", "stream_interrupted"}):
                info.update(retryable=False, ambiguous=True)
                retry_ambiguous = False
            saved_raw = ""
            saved_sha = ""
            if attempt_reply and Path(attempt_reply).is_file():
                data = Path(attempt_reply).read_bytes()
                if data:
                    saved_raw, saved_sha = str(attempt_reply), __import__("hashlib").sha256(data).hexdigest()
            can_retry = (attempt_no < total_attempts and info["retryable"]
                         and (not info["ambiguous"] or retry_ambiguous))
            if info["ambiguous"] and not retry_ambiguous:
                recovery_status = "ambiguous_manual_retry_required"
            elif can_retry:
                recovery_status = "will_retry"
            elif saved_raw and info["kind"] == "truncated":
                recovery_status = "raw_reply_saved"
            else:
                recovery_status = "failed"
            error_info = {
                "kind": info["kind"], "http_status": info["http_status"], "retryable": info["retryable"],
                "ambiguous": info["ambiguous"], "message": redact_text(str(exc))[:600],
                "reason": info["reason"], "recovery_status": recovery_status,
                "response_saved": bool(saved_raw), "raw_reply_path": saved_raw, "raw_reply_sha256": saved_sha,
                "parameter_adjustments": list(response_meta.get("parameter_adjustments") or []),
                "wire": response_meta.get("wire"),
                "effective_parameters": response_meta.get("effective_parameters"),
                "cause_type": type(exc).__cause__.__name__ if exc.__cause__ else type(exc).__name__,
            }
            attempt_records.append({"attempt_no": attempt_no, "status": "error", "kind": info["kind"],
                                    "ambiguous": info["ambiguous"], "duration_seconds": duration,
                                    "started_at": attempt_started_at, "message": error_info["message"],
                                    "http_status": info["http_status"]})
            last_error = ModelCallError(
                str(exc), kind=info["kind"], http_status=info["http_status"],
                retryable=info["retryable"], ambiguous=info["ambiguous"], attempts=attempt_no,
                recovery_status=recovery_status, cause=exc, call_log=str(call_log_path or ""),
                response_saved=bool(saved_raw))
            failed_record = save_record("error", attempt_no=attempt_no, error_info=error_info,
                        meta={"response_saved": bool(saved_raw), "raw_reply_path": saved_raw,
                              "usage": partial, "response_model": response_meta.get("response_model", ""),
                              "raw_reply_sha256": saved_sha,
                              "parameter_adjustments": response_meta.get("parameter_adjustments") or [],
                              "wire": response_meta.get("wire"),
                              "effective_parameters": response_meta.get("effective_parameters"),
                              "capabilities": response_meta.get("capabilities")},
                        started_at=attempt_started_at, started=time.monotonic() - duration)
            if isinstance(telemetry, dict):
                telemetry["calls"] = int(telemetry.get("calls") or 0) + 1
                telemetry["wall_seconds"] = round(float(telemetry.get("wall_seconds") or 0) + duration, 3)
                telemetry["api_error"] = error_info["message"][:300]
                telemetry["error_kind"] = info["kind"]
                telemetry["recovery_status"] = recovery_status
                telemetry["attempts"] = int(telemetry.get("attempts") or 0) + attempt_no
                telemetry["ambiguous"] = info["ambiguous"]
                telemetry["call_ids"] = list(telemetry.get("call_ids") or []) + [call_id]
            if not can_retry:
                # Match the success path's in-memory record without requiring a project log.
                if on_final_error is not None:
                    on_final_error(failed_record)
                raise last_error from exc
            sleep_for = retry_backoff * (2 ** (attempt_no - 1))
            token = cancel_mod.current_token()
            if token is not None:
                if token.wait(sleep_for):
                    raise cancel_mod.CancelledError(token.reason or "任务已被用户取消。")
            else:
                time.sleep(sleep_for)
    raise last_error or ModelCallError("模型调用失败（未知原因）。", kind="unknown", recovery_status="failed")


def _host(endpoint: str) -> str:
    try:
        from urllib.parse import urlsplit
        return urlsplit(str(endpoint)).hostname or ""
    except ValueError:
        return ""


def simulate_connectivity(settings: dict, capabilities=None, *, profile_only=False) -> dict:
    """离线模拟连通性验证与参数兼容性检查。

    只做配置/协议/能力/预算静态校验与参数规划，**绝不发起任何网络请求**（network_called=False）。
    真实模型连通性验证入口保留给用户显式运行 CLI/Notebook，本次自动化测试不执行。
    """
    from .model_capabilities import (
        advertised_capabilities, default_capabilities_for, normalize_capabilities, plan_parameters,
    )

    settings = dict(settings or {})
    report = validate_model_configuration(settings, require_model=True, profile_only=profile_only)
    declared = capabilities if capabilities is not None else settings.get("capabilities")
    caps = default_capabilities_for(
        model_mode=report.get("model_mode", "api"), endpoint=report.get("endpoint", ""),
        ollama_json=settings.get("local_protocol")=="ollama", declared=declared)
    stream_requested = bool(settings.get("stream", True))
    plan = plan_parameters(
        stream=stream_requested, supports_stream=caps["supports_stream"],
        supports_temperature=caps["supports_temperature"],
        supports_stream_options=caps["supports_stream_options"])
    auth = report.get("auth") or {}
    safe_auth = {key: auth.get(key) for key in ("mode", "env_name", "env_present")}
    checks = [
        {"name": "configuration", "label": "配置字段与地址格式", "ok": bool(report["ok"]),
         "detail": "；".join(report["errors"]) if report["errors"] else "配置字段校验通过。"},
        {"name": "credentials", "label": "凭据来源（不读取/不回显密钥值）", "ok": bool(report["ok"]),
         "detail": safe_auth},
        {"name": "parameter_compatibility", "label": "参数与能力声明兼容性", "ok": True,
         "detail": plan["adjustments"] or "无需参数降级。"},
        {"name": "network", "label": "真实连通性", "ok": None, "skipped": True,
         "detail": "模拟模式不发起网络请求；真实连通性需显式运行真实模型验证入口。"},
    ]
    warnings = list(report["warnings"])
    if report["model_mode"] == "local":
        warnings.append("仅校验本机配置。服务可能按需加载模型或转发请求，推理前请确认费用。")
    return {
        "simulated": True,
        "network_called": False,
        "ok": bool(report["ok"]),
        "errors": list(report["errors"]),
        "warnings": warnings,
        "auth": safe_auth,
        "checks": checks,
        "capabilities": advertised_capabilities(declared, model_mode=report["model_mode"],
                                               endpoint=report["endpoint"]),
        "effective_capabilities": dict(caps),
        "planned_parameters": plan["parameters"],
        "parameter_adjustments": plan["adjustments"],
        "requested_stream": stream_requested,
        "message": ("模拟校验通过（未发起真实网络请求）。" if report["ok"]
                    else "模拟校验未通过，请修正配置错误。"),
    }
