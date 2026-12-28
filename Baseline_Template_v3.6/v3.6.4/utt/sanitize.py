"""密钥脱敏与子进程环境最小化。

原则：
1. 密钥只出现在单次请求的内存参数或子进程临时环境变量里，不落盘、不进日志、不进响应。
2. 任何错误文本、运行记录在写出前统一经过脱敏。
3. 执行被测项目构建/测试/变异时，子进程不继承模型凭据环境变量。
"""
from __future__ import annotations

import os
import re

REDACTED = "***REDACTED***"

# 需要从 settings / dict 中彻底移除的字段名（不区分大小写）
SENSITIVE_KEYS = {
    "api_key", "_model_api_key", "model_api_key", "authorization", "auth_token",
    "access_token", "secret", "password", "token", "x-access-token", "x_access_token",
}

# 环境变量名中像凭据的片段
_SECRET_ENV_PATTERN = re.compile(
    r"(OPENCODE_KEY|MODEL_API_KEY|API_KEY|ACCESS_TOKEN|AUTH_TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|TOKEN)$",
    re.I,
)

# 常见密钥形态（用于错误文本脱敏）
_TOKEN_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]{6,})"),
    re.compile(r"(?i)(?<![A-Za-z0-9._\-])((?:oc_sk_|sk-|sk_|ghp_|github_pat_|xox[bp]-)[A-Za-z0-9_\-]{4,})"),
    re.compile(r"(?i)(\"?(?:api_key|apikey|authorization|token|secret)\"?\s*[:=]\s*\"?)([A-Za-z0-9._\-]{6,})"),
)

# 平台/AUP 专用保留凭据环境变量：普通模型（local/api 配置的 api_key_env）绝不能读取或使用。
_RESERVED_CREDENTIAL_EXACT = frozenset({"AUP_API_TOKEN", "UTT_ACCESS_TOKEN", "UTT_CONFIRM_SECRET"})
_RESERVED_CREDENTIAL_PATTERNS = (
    re.compile(r"^AUP_", re.I),
    re.compile(r"^UTT_ACCESS_TOKEN", re.I),
    re.compile(r"^UTT_CONFIRM_SECRET", re.I),
    re.compile(r"^UTT_.*(?:ACCESS_TOKEN|AUTH_TOKEN|API_TOKEN|_TOKEN$|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.I),
)


def is_reserved_credential_env(name: str) -> bool:
    """判断环境变量名是否属于平台/AUP 保留凭据（大小写/首尾空白归一后判断）。"""
    raw = str(name or "").strip()
    if not raw:
        return False
    upper = raw.upper()
    if upper in _RESERVED_CREDENTIAL_EXACT:
        return True
    return any(pattern.search(raw) for pattern in _RESERVED_CREDENTIAL_PATTERNS)


def credential_env_policy_error(name: str) -> str:
    """普通模型认证环境变量名策略；合法返回空字符串，否则返回中文拒绝原因（不回显任何密钥值）。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    lowered = raw.casefold()
    if ("=" in raw or any(ch.isspace() for ch in raw)
            or lowered.startswith(("oc_sk_", "sk-", "sk_", "bearer ", "ghp_", "github_pat_", "xoxb-", "xoxp-"))):
        return "认证环境变量名只能填写环境变量名（如 MODEL_API_KEY），不能填写密钥本身或包含空白/等号。"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", raw):
        return "认证环境变量名只能包含字母、数字、下划线，且不能以数字开头；例如 MODEL_API_KEY。"
    if is_reserved_credential_env(raw):
        return (
            f"认证环境变量 {raw} 是平台/AUP 保留凭据变量，禁止用于普通模型认证；"
            "请改用普通模型密钥环境变量（如 MODEL_API_KEY）。")
    return ""


def is_sensitive_key(name: str) -> bool:
    key = str(name or "").strip().lower()
    if key in SENSITIVE_KEYS:
        return True
    # 变量名/配置项名称本身（如 api_key_env）不是密钥，必须保留用于透明记录与继承
    if key.endswith(("_env", "_name", "_var", "_variable")) or key in {"key_env", "key_name"}:
        return False
    return any(part in key for part in ("api_key", "apikey", "secret", "password", "access_token", "auth_token"))


def is_secret_env_name(name: str) -> bool:
    key = str(name or "").strip()
    if not key:
        return False
    upper = key.upper()
    if upper in {"PYTHONPATH", "JAVA_HOME", "MAVEN_HOME", "GRADLE_HOME", "NODE_PATH", "PATH", "KEYSTORE", "KEY_ID"}:
        return False
    if upper.startswith("UTT_ACCESS_TOKEN"):
        return True
    if "API_KEY" in upper or "OPENCODE_KEY" in upper or "ACCESS_TOKEN" in upper:
        return True
    return bool(re.search(r"(SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH_TOKEN|_TOKEN$|_KEY$)", upper))


def _known_env_secrets() -> tuple[str, ...]:
    """已知平台/云端密钥环境变量的当前值（只用于脱敏，绝不返回给前端/日志）。

    v3.3：AUP_API_TOKEN 只允许存在于后端进程环境变量；任何错误文本/响应/日志
    即使意外包含其值，也在这里被替换为占位符。
    """
    values = []
    for name in ("AUP_API_TOKEN", "UTT_ACCESS_TOKEN", "UTT_CONFIRM_SECRET"):
        value = os.getenv(name, "").strip()
        if len(value) >= 4:
            values.append(value)
    return tuple(values)


def redact_text(text, secrets=()) -> str:
    """把字符串里的 Bearer 令牌、常见 API Key 形态与已知密钥值替换为占位符。"""
    if text is None:
        return ""
    value = str(text)
    for secret in tuple(secrets or ()) + _known_env_secrets():
        if secret and len(str(secret)) >= 4:
            value = value.replace(str(secret), REDACTED)
    for pattern in _TOKEN_PATTERNS:
        if pattern.groups == 2:
            value = pattern.sub(lambda m: m.group(1) + REDACTED, value)
        else:
            value = pattern.sub(REDACTED, value)
    return value


def redact_obj(value, secrets=()):
    """递归脱敏 dict/list；敏感键整项替换为占位符，永不写盘。"""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                cleaned[key] = REDACTED if item else ""
            else:
                cleaned[key] = redact_obj(item, secrets)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [redact_obj(item, secrets) for item in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def strip_secrets(value, secrets=()):
    """递归移除敏感键（用于写入 run.json / 实验归档等持久化位置）。"""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                continue
            cleaned[key] = strip_secrets(item, secrets)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [strip_secrets(item, secrets) for item in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def clean_subprocess_env(base=None, *, extra=None, keep_secret_variable: str = "",
                         secret_value: str = ""):
    """构造最小化子进程环境：移除模型密钥类变量，仅保留必要系统变量。

    keep_secret_variable 仅用于 repeat_sampling 这类必须调用模型的受控子进程，
    且显式把 secret_value 传给唯一变量名。
    """
    source = dict(os.environ if base is None else base)
    cleaned = {}
    keep_upper = keep_secret_variable.upper() if keep_secret_variable else ""
    # 保留凭据（AUP_API_TOKEN / UTT_* 内部认证变量等）永远不得传入子进程，即使调用方误传 keep。
    if keep_upper and is_reserved_credential_env(keep_secret_variable):
        keep_upper = ""
    for key, val in source.items():
        if is_secret_env_name(key):
            if keep_upper and str(key).upper() == keep_upper and not is_reserved_credential_env(key):
                cleaned[key] = val
            continue
        if is_reserved_credential_env(key):
            continue
        cleaned[key] = val
    if extra:
        for key, val in extra.items():
            if val is None:
                continue
            if is_reserved_credential_env(key):
                continue
            if is_secret_env_name(key) and not (keep_upper and str(key).upper() == keep_upper):
                continue
            cleaned[key] = str(val)
    if keep_secret_variable and secret_value:
        if not is_reserved_credential_env(keep_secret_variable):
            cleaned[keep_secret_variable] = secret_value
    return cleaned


def spreadsheet_cell(value):
    """Export a literal label without converting numeric measurements to text."""
    if isinstance(value, str):
        stripped = re.sub(r"^[\s\ufeff\u200b]+", "", value)
        if stripped.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
            return "'" + value
    return value


def csv_row_writer(stream):
    """Return a row function so every field, including dynamic headers, uses the same policy."""
    import csv
    writer = csv.writer(stream)

    def write_row(cells):
        return writer.writerow(spreadsheet_cell(value) for value in cells)

    return write_row
