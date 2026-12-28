"""Model service evidence. Only numeric counters and declared fields leave this module."""
from decimal import Decimal
import hashlib
import math
import re

PARAMETERS = ("temperature", "max_tokens", "stream")
CAPS = {"supports_stream", "supports_temperature", "supports_stream_options", "returns_reasoning"}
LIMIT_ERROR = "外部 API 无法强制约束全程费用上限，已阻止调用（含失败与重试）。"


def number(value):
    return type(value) in (int, float) and 0 <= value <= 10**12 and math.isfinite(value)


def check_policy_sources(config, *, revision=False):
    """A second configuration layer must never silently discard a spending limit."""
    policies = [source["api_policy"] for source in
                (config, config.get("options"), config.get("overrides"))
                if isinstance(source, dict) and source.get("api_policy") is not None]
    if any(isinstance(policy, dict) and "limit" in policy for policy in policies):
        raise ValueError(LIMIT_ERROR)
    if revision and policies:
        raise ValueError("实践 2 继承原实验的 API 设置，不能单独替换费用或能力声明。")
    if any(policy != config.get("api_policy") for policy in policies) and not config.get("baseline_run"):
        raise ValueError("请在顶层 api_policy 中填写外部 API 设置。")


def reject_echo(headers, *values):
    for name, value in headers.items():
        if name.lower() not in {"authorization", "api-key", "x-api-key", "x-goog-api-key"}:
            continue
        secret = value.removeprefix("Bearer ") if name.lower() == "authorization" else value
        if secret and any(secret in str(item) for item in values if item is not None):
            raise ValueError("响应疑似包含凭据，已拒绝保存。")


def validate(policy, *, stream):
    if policy is None:
        return
    if not isinstance(policy, dict) or set(policy) - {"limit", "rates", "capabilities"}:
        raise ValueError("未知的外部 API 费用或能力设置。")
    if "limit" in policy:
        raise ValueError(LIMIT_ERROR)
    caps = policy.get("capabilities", {})
    if not isinstance(caps, dict) or set(caps) - CAPS or not all(type(v) is bool for v in caps.values()):
        raise ValueError("无效的模型能力声明。")
    for field in ("temperature", "stream", "stream_options"):
        if (field == "temperature" or stream) and caps.get("supports_" + field) is False:
            raise ValueError(f"所选档案声明不支持 {field}，请先调整配置。")
    if "rates" in policy:
        rates = policy["rates"]
        if (not isinstance(rates, dict) or set(rates) != {"input", "output", "currency"}
                or not isinstance(rates["currency"], str) or not re.fullmatch("[A-Z]{3}", rates["currency"])
                or not all(number(rates[k]) for k in ("input", "output"))):
            raise ValueError("请同时填写三位大写币种代码及非负、有限的输入与输出单价。")


def wire(protocol, data, values):
    return {"protocol": protocol, "request_sha256": hashlib.sha256(data).hexdigest(),
            "request_values": {k: values[k] for k in (*PARAMETERS, "model") if k in values},
            "server_confirmed": {}}


def price(usage, rates, partial):
    cost = usage.get("cost") or {}
    billed = cost.get("actual_charge")
    currency = cost.get("currency")
    result = {"actual": billed if number(billed) else None,
              "currency": currency if isinstance(currency, str) and re.fullmatch("[A-Z]{3}", currency) else None,
              "estimate": None, "partial": partial, "source": "service" if number(billed) else "unknown"}
    if rates:
        result.update(rates_per_million=dict(rates), rate_source="user")
        inputs, outputs = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if all(type(n) is int and n >= 0 for n in (inputs, outputs)):
            amount = (inputs * Decimal(str(rates["input"])) + outputs * Decimal(str(rates["output"]))) / 1000000
            result["estimate"] = format(amount, "f")
    return result


def evidence(record, policy):
    request = record.get("wire") or {}
    sent = request.get("request_values", {}) if request.get("response_received") else {}
    confirmed = request.get("server_confirmed", {})
    usage = record.get("usage") or {}
    params = record["params"]
    rows = {}
    for key in PARAMETERS:
        value = confirmed.get(key)
        state = "unknown"
        if key in request.get("unsupported", []):
            state = "unsupported"
        elif value is not None:
            state = "confirmed" if sent.get(key) == value else "different"
        rows[key] = dict(configured=params.get(key), requested=sent.get(key), confirmed=value, state=state)
    return {"call_id_sha256": _digest(record.get("call_id")),
            "endpoint_sha256": _digest(record.get("endpoint")),
            "protocol": params["protocol"], "auth": params["api_auth"],
            "request_sha256": request.get("request_sha256"), "parameters": rows,
            "tokens": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
            "cost": price(usage, (policy or {}).get("rates"), record["status"] != "ok"),
            "charge_uncertain": record["status"] != "ok" and bool(request)}


def safe_usage(raw):
    """Keep only supported counters, monetary values and a literal currency code."""
    from .http_mapping import checked_counts
    if not isinstance(raw, dict):
        return {}
    values = checked_counts(raw)
    for name in ("reasoning_tokens", "cached_tokens", "prompt_cache_hit_tokens",
                 "list_cost", "allowance", "subscription_allowance", "billed_cost", "actual_cost", "cost"):
        if number(raw.get(name)):
            values[name] = raw[name]
    for key in ("completion_tokens_details", "output_tokens_details", "prompt_tokens_details",
                "input_tokens_details", "cost_details", "opencode"):
        if isinstance(raw.get(key), dict):
            values[key] = {k: v for k, v in raw[key].items()
                           if k in {"reasoning_tokens", "cached_tokens", "list_cost", "allowance"} and number(v)}
    code = raw.get("currency")
    if isinstance(code, str) and re.fullmatch("[A-Z]{3}", code):
        values["currency"] = code
    return values


def reported_usage(meta):
    """Use the same validated source on success, truncation and error."""
    return (meta.get("wire") or {}).get("reported_usage", meta.get("usage"))


def capture_usage(wire, payload, mapping=None):
    """Collect only validated fields before checking status, choices or generated text."""
    from .http_mapping import COUNTS, InconsistentUsageError, _read
    if wire is None or not isinstance(payload, dict):
        return
    raw = payload.get("usage")
    fields = dict(raw) if isinstance(raw, dict) else {}
    conflict = False
    usage_error = None
    if wire.get("protocol") == "ollama":
        for native, name in (("prompt_eval_count", "prompt_tokens"), ("eval_count", "completion_tokens")):
            value = payload.get(native)
            if value is not None:
                if fields.get(name) is not None and (type(fields[name]) is not int or fields[name] != value):
                    conflict = True
                fields[name] = value
    elif wire.get("protocol") == "anthropic-messages":
        from .api_protocol import normalize_anthropic_usage
        try:
            for name, value in normalize_anthropic_usage(raw).items():
                if fields.get(name) is not None and (type(fields[name]) is not int or fields[name] != value):
                    conflict = True
                fields[name] = value
        except ValueError as exc:
            usage_error = exc
    elif wire.get("protocol") == "gemini-generate-content":
        from .api_protocol import normalize_gemini_usage
        try:
            for name, value in normalize_gemini_usage(payload.get("usageMetadata")).items():
                if fields.get(name) is not None and (type(fields[name]) is not int or fields[name] != value):
                    conflict = True
                fields[name] = value
        except ValueError as exc:
            usage_error = exc
    if mapping:
        for name, path in mapping["response"].items():
            if name in COUNTS:
                value = _read(payload, path)
                if value is not None:
                    if fields.get(name) is not None and (
                            type(fields[name]) is not int or fields[name] != value):
                        conflict = True
                    fields[name] = value
    actual, billed = fields.get("actual_cost"), fields.get("billed_cost")
    charge_conflict = number(actual) and number(billed) and actual != billed
    if charge_conflict:
        for key in ("actual_cost", "billed_cost", "cost", "currency"):
            fields.pop(key, None)
    try:
        if usage_error is not None:
            raise usage_error
        if conflict:
            raise InconsistentUsageError("映射计数和响应中的 Token 用量矛盾。")
        clean = safe_usage(fields)
    except ValueError:
        # Contradictory counters cannot support estimates. Independent billing survives.
        wire["invalid_usage"] = True
        wire["reported_usage"] = safe_usage({k: v for k, v in fields.items() if k not in COUNTS})
        raise
    if clean or charge_conflict:
        wire["reported_usage"] = clean
    if charge_conflict:
        wire["invalid_usage"] = True
        raise ValueError("服务端报告的扣费金额相互矛盾，请核对账单。")


def merge_stream_usage(wire, usage, event):
    """SSE observations are snapshots, not deltas. Retain independent valid evidence."""
    from .http_mapping import COUNTS, InconsistentUsageError
    conflicts = set()
    for key, value in event.items():
        if value is None:
            continue
        if key in usage and (key in COUNTS or key in ("actual_cost", "billed_cost", "currency", "cost")):
            previous = usage[key]
            if previous != value or isinstance(previous, bool) != isinstance(value, bool):
                conflicts.add(key)
        usage[key] = value
    if conflicts.intersection(COUNTS):
        for key in COUNTS:
            usage.pop(key, None)
    if conflicts.difference(COUNTS):
        for key in ("actual_cost", "billed_cost", "cost", "currency"):
            usage.pop(key, None)
    if conflicts and wire is not None:
        wire["invalid_usage"] = True
        wire["reported_usage"] = {}
    capture_usage(wire, {"usage": usage})
    if conflicts:
        raise InconsistentUsageError("流式响应中的用量或费用快照相互矛盾，请核对账单。")


def _rejection_hint(error):
    """Only return fixed text and allowlisted fields. Never quote a provider response."""
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        return
    message = str(error.get("message") or "")[:2048].lower()
    code = str(error.get("code") or error.get("type") or "").lower()
    if ("x-opencode-session" in message or code in ("sessionrequired", "missingsessionerror")
            or "session id is required" in message):
        return "服务商对会话标识有要求，请检查 x-opencode-session 是否有效或被网关移除"
    if "user-agent" in message:
        return "服务商拒绝了客户端标识，请检查 User-Agent 和客户端接入要求"
    if code in ("model_not_found", "modelnotfounderror", "invalid_model") or "model not found" in message:
        return "服务商未找到该模型，请核对完整模型 ID 和当前渠道的可用模型"
    if code in ("context_length_exceeded", "context_window_exceeded") or "maximum context length" in message:
        return "请求超过上下文上限，请缩短输入或降低最大输出 max_tokens"
    fields = ("stream_options", "max_completion_tokens", "max_tokens", "temperature", "thinking",
              "reasoning_effort", "stream", "messages", "model")
    field = error.get("param")
    if field not in fields:
        field = next((name for name in fields if re.search(r"\b" + name + r"\b", message)), None)
    if field:
        if code == "unsupported_parameter":
            return f"服务商不支持参数 {field}，请检查协议与模型能力设置"
        return f"请求被拒，服务商提示涉及 {field}，请核对该字段和模型限制"


def rejection(exc, meta, mapping=None, *, limit=65536):
    """Interpret explicit unsupported-parameter errors, never retain the raw error body."""
    import json
    if meta is None:
        return
    meta["response_received"] = True
    try:
        raw = exc.read(limit + 1)
        if len(raw) > limit:
            return
        payload = json.loads(raw)
        capture_usage(meta, payload, mapping)
        if exc.code not in (400, 422) or not isinstance(payload, dict):
            return
        error = payload.get("error", payload)
        if isinstance(error, dict) and error.get("code") == "unsupported_parameter":
            field = error.get("param")
            if meta.get("protocol") == "ollama":
                field = {"options.temperature": "temperature", "options.num_predict": "max_tokens",
                         "num_predict": "max_tokens"}.get(field, field)
            if field in PARAMETERS:
                meta["unsupported"] = [field]
        return _rejection_hint(error)
    except (TypeError, ValueError, KeyError, OSError, RecursionError, OverflowError):
        return


def _identity_conflicts(record, data):
    """Compare like observations only. A response can resolve a requested alias."""
    params = _obj(record.get("params"))
    usage = _obj(record.get("usage"))
    wire = _obj(record.get("wire"))
    requested = _obj(wire.get("request_values"))
    confirmed = _obj(wire.get("server_confirmed"))
    issues = []

    def check_text(field, *values):
        known = [v for v in values if v is not None and v != ""]
        if any(not isinstance(v, str) or v != known[0] for v in known):
            issues.append(field)

    check_text("requested_model", record.get("requested_model"), params.get("model"),
               requested.get("model"), usage.get("requested_model"))
    check_text("response_model", record.get("response_model"), confirmed.get("model"),
               usage.get("response_model"), _obj(record.get("telemetry")).get("response_model"))
    check_text("auth", params.get("api_auth"), data.get("auth"))
    check_text("protocol", params.get("protocol"), data.get("protocol"), wire.get("protocol"))
    for field in PARAMETERS:
        row = _obj(_obj(data.get("parameters")).get(field))
        configured = row.get("configured")
        if configured is not None and params.get(field) is not None:
            valid = (lambda v: isinstance(v, bool)) if field == "stream" else number
            if not valid(configured) or not valid(params[field]) or configured != params[field]:
                issues.append("configured_" + field)
    return issues


def _request_conflict(record, data):
    """Check redundant fields when present. Legacy logs may lack wire evidence."""
    wire = record.get("wire")
    params = _obj(record.get("params"))
    local = params.get("model_mode") == "local" or data.get("protocol") == "ollama"
    if wire is None:
        # Only historical mapped protocols can supply explicit confirmation without wire.
        return local or (data.get("protocol") != "mapped-json" and any(
            _obj(row).get("confirmed") is not None or _obj(row).get("state") in ("confirmed", "different")
            for row in _obj(data.get("parameters")).values()))
    if not isinstance(wire, dict):
        return True
    for key in ("request_sha256", "protocol"):
        if key in wire and (not isinstance(wire[key], str) or wire[key] != data.get(key)):
            return True
    if "request_sha256" in wire and not re.fullmatch("[a-f0-9]{64}", wire["request_sha256"]):
        return True
    if local:
        received = wire.get("response_received") is True
        if (params.get("model_mode") != "local" or not wire.get("request_sha256")
                or wire.get("protocol") != params.get("protocol")
                or (record.get("status") == "ok" and not received)):
            return True
        for key in PARAMETERS:
            row = _obj(_obj(data.get("parameters")).get(key))
            configured = params.get(key)
            if (key not in params or row.get("configured") != configured
                    or isinstance(row.get("configured"), bool) != isinstance(configured, bool)):
                return True
            if not received:
                if row.get("requested") is not None:
                    return True
            elif key not in _obj(wire.get("request_values")):
                return True
        # Native and standard chat responses don't declare applied sampling parameters.
        if any(_obj(wire.get("server_confirmed")).get(k) is not None
               or _obj(_obj(data.get("parameters")).get(k)).get("confirmed") is not None
               or _obj(_obj(data.get("parameters")).get(k)).get("state") in ("confirmed", "different")
               for k in PARAMETERS):
            return True
        if params.get("protocol") != data.get("protocol") or params.get("api_auth") != data.get("auth"):
            return True
    rows = data.get("parameters")
    if not isinstance(rows, dict):
        return True
    for source, column in (("request_values", "requested"), ("server_confirmed", "confirmed")):
        if source not in wire or (column == "requested" and not wire.get("response_received")):
            continue
        values = wire[source]
        if not isinstance(values, dict):
            return True
        for field in PARAMETERS:
            row = rows.get(field, {})
            if not isinstance(row, dict):
                return True
            left, right = values.get(field), row.get(column)
            if left != right or isinstance(left, bool) != isinstance(right, bool):
                return True
    return False


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) and value else None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _billing_conflicts(record, data):
    """Compare redundant observations only. Missing legacy fields are not zero."""
    from .http_mapping import checked_counts
    wire = _obj(_obj(record.get("wire")).get("reported_usage"))
    usage = _obj(record.get("usage"))
    normalized = _obj(usage.get("cost"))
    cost = _obj(data.get("cost"))
    issues = []

    def inconsistent(values, valid):
        known = [v for v in values if v is not None]
        return any(not valid(v) or v != known[0] for v in known)

    amounts = [wire.get("actual_cost"), wire.get("billed_cost")]
    # Same fallback as normalize_usage: an unspecified generic cost of zero is not a bill.
    if all(v is None for v in amounts) and number(wire.get("cost")) and wire["cost"] > 0:
        amounts.append(wire["cost"])
    amounts.extend([normalized.get("actual_charge"), cost.get("actual")])
    if inconsistent(amounts, number):
        issues.append("amount")
    if inconsistent([source.get("currency") for source in (wire, normalized, cost)],
                    lambda code: isinstance(code, str) and re.fullmatch("[A-Z]{3}", code)):
        issues.append("currency")

    # Check the union too: partial records may supply different pieces of a contradictory total.
    merged = {}
    try:
        for source in (wire, usage, _obj(data.get("tokens"))):
            for key, value in checked_counts(source).items():
                if key in merged and merged[key] != value:
                    raise ValueError("Conflicting token counts")
                merged[key] = value
        checked_counts(merged)
    except ValueError:
        issues.append("tokens")

    policy = _obj(_obj(record.get("params")).get("api_policy"))
    rates = cost.get("rates_per_million")
    if rates is not None:
        try:
            validate({"rates": rates}, stream=False)
            if policy.get("rates") is not None:
                validate({"rates": policy["rates"]}, stream=False)
                if rates != policy["rates"]:
                    issues.append("rates")
        except ValueError:
            issues.append("rates")
    return issues


def project(record):
    """Closed export schema also applies to existing, potentially user-edited logs."""
    def digest(name):
        return _digest(record.get(name))

    def literal(value, options):
        return value if value in options else None

    def checksum(value):
        return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) else None

    data = _obj(record.get("api_evidence"))
    if not data:
        return None
    issues = _billing_conflicts(record, data)
    identity = _identity_conflicts(record, data)
    issues.extend(identity)
    # Link new evidence to the configured inference target, never to a presumed GPU.
    # Old records without this binding have an unknown target in the public export.
    endpoint_hash = checksum(data.get("endpoint_sha256"))
    if "endpoint_sha256" in data and (not endpoint_hash or endpoint_hash != digest("endpoint")
                                     or endpoint_hash != _digest(_obj(record.get("params")).get("endpoint"))):
        issues.append("endpoint")
    if "call_id_sha256" in data and (not digest("call_id") or data["call_id_sha256"] != digest("call_id")):
        issues.append("call_id")
    if _request_conflict(record, data):
        issues.append("request")
    if "request" in issues or "call_id" in issues or "endpoint" in issues:
        # A detached block cannot substantiate this call, even for identical request bytes.
        data = {"charge_uncertain": True}
    elif identity:
        # Independent usage/charge observations survive. Never price a disputed association.
        data = {"tokens": data.get("tokens"), "cost": _obj(data.get("cost"))}
    evidence_rows = {} if issues else _obj(data.get("parameters"))
    rows = {}
    for field in PARAMETERS:
        row = _obj(evidence_rows.get(field))
        rows[field] = {"state": literal(row.get("state"), ("confirmed", "different", "unsupported", "unknown"))}
        for key in ("configured", "requested", "confirmed"):
            val = row.get(key)
            if key == "configured" and not identity and _obj(record.get("params")).get("model_mode") == "local":
                val = record["params"].get(field)
            rows[field][key] = val if (isinstance(val, bool) if field == "stream" else number(val)) else None
    raw_cost = _obj(data.get("cost"))
    code = raw_cost.get("currency")
    amount = raw_cost.get("actual")
    if "amount" in issues or "currency" in issues:
        amount = code = None
    usage = {key: n if type(n) is int and 0 <= n <= 2**53 - 1 else None
             for key in ("prompt_tokens", "completion_tokens", "total_tokens")
             for n in [None if "tokens" in issues else _obj(data.get("tokens")).get(key)]}
    usage["cost"] = {"actual_charge": amount if number(amount) else None,
                     "currency": code if isinstance(code, str) else None}
    rates = None if identity or "rates" in issues else raw_cost.get("rates_per_million")
    cost = price(usage, rates, record.get("status") != "ok")
    origin = {}
    if record.get("simulation_source") == "fixture":
        origin = {"simulated": True, "source": "fixture"}
        cost = dict(cost, reported_source=cost.get("source"), **origin)
    return {
        **origin,
        "evidence_conflict": bool(issues), "conflict_fields": issues,
        "call_id_sha256": digest("call_id"),
        "model_sha256": None if "requested_model" in issues else digest("requested_model"),
        "endpoint_sha256": checksum(data.get("endpoint_sha256")),
        "response_model_sha256": None if "response_model" in issues else digest("response_model"),
        "prompt_sha256": checksum(record.get("prompt_sha256")),
        "request_sha256": checksum(data.get("request_sha256")),
        "response_sha256": checksum(record.get("raw_reply_sha256")),
        "phase": literal(record.get("phase"), ("generation", "planning", "revision", "repair", "repeat_sampling")),
        "status": literal(record.get("status"), ("ok", "error")),
        "model_mode": literal(_obj(record.get("params")).get("model_mode"), ("api", "local")),
        "protocol": literal(data.get("protocol"), ("mapped-json", "chat-completions", "anthropic-messages", "gemini-generate-content", "ollama")),
        "auth": literal(data.get("auth"), ("bearer", "api-key", "x-api-key", "x-goog-api-key", "none")),
        "parameters": rows, "cost": cost,
        "tokens": {k: v for k, v in usage.items() if k != "cost"},
        "charge_uncertain": bool(issues) or data.get("charge_uncertain") is True,
    }
