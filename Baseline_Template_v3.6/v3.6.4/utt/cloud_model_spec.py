"""v3.4.4 云端模型管理：模型仓库标识、HF URL 安全解析与输入规范化（纯逻辑，不联网）。

边界：
- 只接受 Hugging Face 公开模型仓库 ID（``owner/name``）或规范页面 URL；
- 后端不会拿用户输入的任意 URL 直接访问；URL 只用于解析出仓库 ID；
- revision 输入支持固定 40 位 commit、分支/标签名；最终必须由服务端解析为固定 commit；
- 不执行任何模型仓库代码，不涉及认证 Token / Cookie。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

PROVIDER_HUGGINGFACE = "huggingface"
SUPPORTED_PROVIDERS = (PROVIDER_HUGGINGFACE,)
PROVIDER_LABELS = {PROVIDER_HUGGINGFACE: "Hugging Face 公开模型"}

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_PART_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95})$")
# 分支/标签名：Git 引用常见字符，禁止路径穿越、通配、空白与控制字符。
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_UNSAFE_REF_PARTS = ("..", "//", "@{", "~", "^", ":", "?", "*", "[", "\\", " ")
_ALLOWED_HF_HOSTS = {"huggingface.co", "www.huggingface.co"}

DTYPE_BYTES = {
    "float32": 4.0,
    "float16": 2.0,
    "bfloat16": 2.0,
    "float8_e4m3fn": 1.0,
    "int8": 1.0,
    "int4": 0.5,
}
SUPPORTED_DTYPES = ("float16", "bfloat16", "float32")
DTYPE_ALIASES = {
    "fp16": "float16", "float16": "float16", "f16": "float16", "half": "float16",
    "bf16": "bfloat16", "bfloat16": "bfloat16",
    "fp32": "float32", "float32": "float32", "f32": "float32", "float": "float32",
    "fp8": "float8_e4m3fn", "float8_e4m3fn": "float8_e4m3fn",
    "int8": "int8", "int4": "int4",
}
DTYPE_LABELS = {
    "float16": "FP16 (float16)", "bfloat16": "BF16 (bfloat16)", "float32": "FP32 (float32)",
    "float8_e4m3fn": "FP8 (float8_e4m3fn)", "int8": "INT8", "int4": "INT4",
}

MAX_REPO_PART_LEN = 96
MAX_DISPLAY_NAME_LEN = 120
MAX_NOTES_LEN = 1000
MAX_PURPOSE_LEN = 200


def validate_repo_id(value: Any) -> tuple[bool, str]:
    """校验并返回规范化仓库 ID（保留原大小写，用于展示与固定 revision）。"""
    text = str(value or "").strip()
    if not text:
        return False, "缺少模型仓库 ID（例如 Qwen/Qwen2.5-Coder-7B-Instruct）。"
    if len(text) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return False, "模型仓库 ID 含非法字符或过长。"
    if text.count("/") != 1:
        return False, "模型仓库 ID 须为 owner/name 格式，不能包含额外路径或目录。"
    owner, name = text.split("/", 1)
    for part in (owner, name):
        if not _PART_RE.match(part) or part in {".", ".."}:
            return False, "模型仓库 ID 的 owner 与 name 只能包含字母、数字、点、下划线和连字符，且不能以符号开头。"
    if text.lower().endswith(".git"):
        return False, "模型仓库 ID 不应包含 .git 后缀。"
    return True, text


def parse_repository_input(raw: Any) -> dict[str, Any]:
    """把用户输入（仓库 ID 或规范 HF 页面 URL）安全解析为仓库 ID。

    绝不访问 raw 中的任何地址；任何非 Hugging Face 页面 URL 都被拒绝。
    返回：{ok, repository_id, source_type, error}
    """
    text = str(raw or "").strip()
    result = {"ok": False, "repository_id": "", "source_type": "", "error": ""}
    if not text:
        result["error"] = "请输入 Hugging Face 公开模型仓库 ID（如 owner/name）或规范页面 URL。"
        return result
    if len(text) > 400 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        result["error"] = "模型标识含非法字符或过长。"
        return result
    if "://" in text or text.lower().startswith(("http:", "https:")):
        try:
            parsed = urlsplit(text)
        except ValueError:
            result["error"] = "Hugging Face 页面 URL 无法解析。"
            return result
        if parsed.scheme.lower() != "https":
            result["error"] = "只接受 https://huggingface.co/owner/name 形式的规范页面 URL，不接受其他协议。"
            return result
        if parsed.username or parsed.password:
            result["error"] = "模型 URL 不允许包含用户名、密码或其他认证信息。"
            return result
        host = (parsed.hostname or "").lower()
        if host not in _ALLOWED_HF_HOSTS:
            result["error"] = "仅接受 huggingface.co 的规范模型页面 URL；不接受任意 URL，后端不会直接访问用户提供的地址。"
            return result
        if parsed.port:
            result["error"] = "模型页面 URL 不允许指定自定义端口。"
            return result
        if parsed.query or parsed.fragment:
            result["error"] = "模型页面 URL 不应包含查询参数或片段。"
            return result
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) != 2:
            result["error"] = "模型页面 URL 须为 https://huggingface.co/owner/name（不支持 datasets/spaces 或其他路径）。"
            return result
        repo_candidate = "/".join(segments)
        ok, normalized = validate_repo_id(repo_candidate)
        if not ok:
            result["error"] = normalized
            return result
        result.update(ok=True, repository_id=normalized, source_type="hf_url")
        return result
    # 不是 URL：只允许纯 owner/name
    if any(ch in text for ch in (" ", "\t", "\n", "\r", "\\", "?", "#", "&")):
        result["error"] = "模型仓库 ID 格式无效：仅支持 owner/name 或 https://huggingface.co/owner/name 页面 URL。"
        return result
    ok, normalized = validate_repo_id(text)
    if not ok:
        result["error"] = normalized
        return result
    result.update(ok=True, repository_id=normalized, source_type="repo_id")
    return result


def is_commit_sha(value: Any) -> bool:
    return bool(_COMMIT_RE.match(str(value or "").strip()))


def validate_revision_input(raw: Any) -> tuple[bool, str, str]:
    """校验分支/标签/revision 输入。返回 (ok, normalized, error)。

    空输入表示默认分支 main（仍需服务端解析为固定 commit）。
    40 位十六进制视为固定 commit（统一小写）。
    """
    text = str(raw or "").strip()
    if not text:
        return True, "main", ""
    if len(text) > 160 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return False, "", "revision 输入含非法字符或过长。"
    if _COMMIT_RE.match(text):
        return True, text.lower(), ""
    if not _REF_RE.match(text):
        return False, "", "revision 须为 40 位 commit SHA 或合法的分支/标签名称（字母、数字、点、下划线、连字符、斜杠）。"
    if any(part in text for part in _UNSAFE_REF_PARTS) or text.startswith(("/", ".")) or text.endswith(("/", ".")):
        return False, "", "revision 名称含不允许的路径或 Git 引用特殊字符。"
    return True, text, ""


def normalize_dtype(value: Any, *, default: str = "float16") -> tuple[bool, str, str]:
    raw = str(value or "").strip().lower()
    if not raw:
        return True, default, ""
    canonical = DTYPE_ALIASES.get(raw)
    if not canonical:
        return False, "", f"不支持的推理精度“{value}”；可选：float16、bfloat16、float32。"
    return True, canonical, ""


def validate_dtype(value: Any) -> tuple[bool, str, str]:
    ok, dtype, error = normalize_dtype(value)
    if not ok:
        return False, "", error
    if dtype not in SUPPORTED_DTYPES:
        return False, "", f"推理精度“{dtype}”当前未在兼容性基线中启用；仅支持 float16、bfloat16、float32。"
    return True, dtype, ""


def normalize_context_length(value: Any, *, default: int = 4096, minimum: int = 256,
                             maximum: int = 10_000_000) -> tuple[bool, int, str]:
    if value is None or value == "":
        return True, default, ""
    if type(value) is not int or value < minimum or value > maximum:
        return False, default, f"推荐上下文长度须为 {minimum}..{maximum} 的整数。"
    return True, value, ""


def normalize_max_new_tokens(value: Any, *, default: int = 4096, minimum: int = 1,
                             maximum: int = 9_999_999) -> tuple[bool, int, str]:
    if value is None or value == "":
        return True, default, ""
    if type(value) is not int or value < minimum or value > maximum:
        return False, default, f"最大生成长度须为 {minimum}..{maximum} 的整数。"
    return True, value, ""


def registration_input(payload: Any, *, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """校验添加/编辑云端模型登记表单（HTTP 层不信任前端字段）。"""
    raw = payload if isinstance(payload, dict) else {}
    defaults = defaults or {}
    errors: list[str] = []
    parsed = parse_repository_input(raw.get("repository_input") or raw.get("repository_id") or raw.get("source_url"))
    if not parsed["ok"]:
        errors.append(parsed["error"])
    revision_raw = raw.get("revision") if raw.get("revision") is not None else raw.get("requested_revision")
    rev_ok, revision, rev_err = validate_revision_input(revision_raw)
    if not rev_ok:
        errors.append(rev_err)
    display_name = str(raw.get("display_name") or "").strip()
    repo_id = parsed["repository_id"] or ""
    if not display_name:
        display_name = repo_id.split("/")[-1] if repo_id else ""
    if len(display_name) > MAX_DISPLAY_NAME_LEN or any(ord(ch) < 32 for ch in display_name):
        errors.append(f"显示名称不能超过 {MAX_DISPLAY_NAME_LEN} 字符或含控制字符。")
    notes = str(raw.get("notes") or "").strip()
    if len(notes) > MAX_NOTES_LEN:
        errors.append(f"备注不能超过 {MAX_NOTES_LEN} 字符。")
    purpose = str(raw.get("purpose") or "").strip()
    if len(purpose) > MAX_PURPOSE_LEN:
        errors.append(f"用途说明不能超过 {MAX_PURPOSE_LEN} 字符。")
    dtype_ok, dtype, dtype_err = validate_dtype(raw.get("dtype") or raw.get("selected_dtype"))
    if not dtype_ok:
        errors.append(dtype_err)
    ctx_ok, context_length, ctx_err = normalize_context_length(
        raw.get("context_length") if raw.get("context_length") is not None else raw.get("recommended_context_length"))
    if not ctx_ok:
        errors.append(ctx_err)
    tokens_ok, max_new_tokens, tok_err = normalize_max_new_tokens(
        raw.get("max_new_tokens") if raw.get("max_new_tokens") is not None else defaults.get("max_new_tokens"))
    if not tokens_ok:
        errors.append(tok_err)
    chars = raw.get("max_prompt_chars")
    if chars is not None and (type(chars) is not int or not 1 <= chars <= 2**53-1):
        errors.append("提示词字符上限须为正整数。")
    allow_auto = raw.get("allow_auto_download", False)
    if type(allow_auto) is not bool:
        errors.append("允许自动下载须为布尔值。")
        allow_auto = False
    is_default = raw.get("is_default", False)
    if type(is_default) is not bool:
        errors.append("设为默认模型须为布尔值。")
        is_default = False
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        errors.append("启用状态须为布尔值。")
        enabled = True
    provider = str(raw.get("provider") or PROVIDER_HUGGINGFACE).strip().lower() or PROVIDER_HUGGINGFACE
    if provider not in SUPPORTED_PROVIDERS:
        errors.append("当前仅支持公开 Hugging Face 模型来源。")
    cleaned = {
        "provider": provider,
        "repository_id": parsed["repository_id"],
        "source_type": parsed["source_type"],
        "requested_revision": revision,
        "display_name": display_name,
        "notes": notes,
        "purpose": purpose,
        "selected_dtype": dtype,
        "recommended_context_length": context_length,
        "max_new_tokens": max_new_tokens,
        "max_prompt_chars": chars,
        "allow_auto_download": allow_auto,
        "is_default": is_default,
        "enabled": enabled,
    }
    return {"ok": not errors, "errors": errors, "data": cleaned, "parsed_repository": parsed}
