"""Data-only JSON POST mapping. No templates, expressions or user-controlled transport."""
import json
import re

REQUEST = {"model", "prompt", "temperature", "max_tokens"}
COUNTS = ("prompt_tokens", "completion_tokens", "total_tokens")
RESPONSE = {"text", "model", "finish_reason", "confirmed_temperature", "confirmed_max_tokens", *COUNTS}
FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
INDEX = re.compile(r"0|[1-9][0-9]{0,4}")
RESERVED = {"__proto__", "prototype", "constructor", "authorization", "cookie", "password",
            "secret", "token", "apikey", "api_key", "api-key", "access_token"}


def validate(mapping, *, stream=False, thinking=False):
    if not isinstance(mapping, dict) or set(mapping) != {"request", "response"}:
        raise ValueError("自定义 JSON 需要 request 和 response 两组映射。")
    if stream or thinking:
        raise ValueError("自定义 JSON 仅支持非流式请求，不能映射关闭思考指令。请核对后手动关闭相关选项。")
    for name, allowed, required in (("request", REQUEST, REQUEST), ("response", RESPONSE, {"text"})):
        group = mapping[name]
        if not isinstance(group, dict) or not required <= group.keys() <= allowed:
            raise ValueError("映射缺少必需字段或包含未知字段，请按协议说明填写。")
        paths = []
        for path in group.values():
            if not isinstance(path, str) or not 1 <= len(path) <= 256:
                raise ValueError("映射路径须为非空短字符串。")
            parts = path.split(".")
            if len(parts) > 8 or any(part.lower() in RESERVED or not (
                    FIELD.fullmatch(part) or (name == "response" and i and INDEX.fullmatch(part)))
                    for i, part in enumerate(parts)):
                raise ValueError("仅允许点分字段名和响应数组下标，禁止代码、凭据字段和保留属性。")
            if any(parts[:len(old)] == old or old[:len(parts)] == parts for old in paths):
                raise ValueError("映射路径重复或存在父子冲突。")
            paths.append(parts)
    return mapping


def encode(mapping, *, model, prompt, temperature, max_tokens):
    values = dict(model=model, prompt=prompt, temperature=temperature, max_tokens=max_tokens)
    body = {}
    for key, path in validate(mapping)["request"].items():
        parts = path.split(".")
        target = body
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = values[key]
    return json.dumps(body, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")


def _read(value, path):
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and INDEX.fullmatch(part) and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


class InconsistentUsageError(ValueError):
    """The service supplied mutually incompatible token counters."""


def decode(mapping, raw, model, headers):
    if (not isinstance(raw, dict) or raw.get("error") or raw.get("errors")
            or raw.get("ok") is False or raw.get("success") is False):
        raise ValueError("自定义 JSON 服务返回错误或无效响应。")
    fields = {key: _read(raw, path) for key, path in mapping["response"].items()}
    text = fields.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("映射未取得有效正文。")
    if "model" in fields and fields["model"] != model:
        raise ValueError("响应模型缺失或与请求不一致，拒绝采用。")
    finish = fields.get("finish_reason")
    if "finish_reason" in fields and finish not in ("stop", "length"):
        raise ValueError("无法确认生成正常结束。")
    for name, value in headers.items():
        secret = value.removeprefix("Bearer ") if name.lower() == "authorization" else value
        if secret and secret in text:
            raise ValueError("响应疑似包含凭据，已拒绝保存。")
    confirmed = {}
    for name in ("temperature", "max_tokens"):
        value = fields.get("confirmed_" + name)
        if value is None:
            continue
        valid = (type(value) in (int, float) and 0 <= value <= 2) if name == "temperature" else (
            type(value) is int and 0 < value <= 2**53 - 1)
        if not valid:
            raise ValueError("响应中的服务端参数确认值无效。")
        confirmed[name] = value
    return text, finish, {"usage": checked_counts(fields), "model": fields.get("model", ""), "confirmed": confirmed}


def checked_counts(fields):
    usage = {}
    for key in COUNTS:
        value = fields.get(key)
        if value is not None:
            if type(value) is not int or not 0 <= value <= 2**53 - 1:
                raise ValueError("响应中的 Token 用量无效。")
            usage[key] = value
    total = usage.get("total_tokens")
    if total is not None:
        parts = [usage[k] for k in ("prompt_tokens", "completion_tokens") if k in usage]
        if any(part > total for part in parts):
            raise InconsistentUsageError("响应中的 Token 用量矛盾：已知分项超过总量。")
        if len(parts) == 2 and sum(parts) != total:
            raise InconsistentUsageError("响应中的 Token 用量矛盾：输入和输出之和不等于总量。")
    return usage
