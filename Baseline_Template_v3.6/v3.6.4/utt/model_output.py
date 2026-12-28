"""模型输出协议解析、目标/路径安全校验与独立请求隔离（v3.3.3 共享模块）。

约束：
- 不使用 eval / exec 解析或执行模型输出；
- 不做全局正则替换或宽松改写去“修复”代码正文；
- 标准 JSON 协议与旧版 Markdown 文件小节保持向后兼容；
- 独立单目标模式优先平台确定唯一输出路径，支持：
  1) 完整源码文本（无 JSON 包裹）；
  2) Markdown 源码围栏；
  3) 结构化行数组（数组或 {"lines": [...]}）；
  4) 旧版合法 JSON files（仅单文件且路径属于当前目标，冲突保护不覆盖）；
- 对真实遇见的 triple-quoted 内容（三引号包裹 + 原始换行）仅在边界无歧义、目标唯一且
  全部校验通过时做严格受限、可审计恢复；不安全或歧义回复必须明确拒绝并给出原因。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = "3.5.0"

NO_DECLARATION = "NO_DECLARATION"
VALID_DECLARATION = "VALID_DECLARATION"
INVALID_DECLARATION = "INVALID_DECLARATION"
CONFLICTING_DECLARATIONS = "CONFLICTING_DECLARATIONS"
DECLARATION_STATES = (
    NO_DECLARATION, VALID_DECLARATION, INVALID_DECLARATION, CONFLICTING_DECLARATIONS,
)

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}
INVALID_PATH_CHARS = set('<>:"|?*')
FENCE_RE = re.compile(r"```[ \t]*([A-Za-z0-9_+.-]*)[ \t]*\r?\n(.*?)```", re.S)
PATH_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|[-+*]\s*)?(?:\*\*)?(?:file(?:name)?|文件(?:名)?)\s*[:：]\s*(?:\*\*)?[`'\"]?"
    r"([^\s`'\"*:：]+\.[A-Za-z0-9_+.-]+)[`'\"]?\s*(?:\*\*)?\s*[:：]?\s*$",
    re.I)
PATH_SECTION_BARE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|[-+*]\s*)?(?:\*\*)?[`'\"]?"
    r"([^\s`'\"*:：]+\.[A-Za-z0-9_+.-]+)[`'\"]?\s*(?:\*\*)?\s*$", re.I)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _DuplicateJSONKeyError(ValueError):
    """严格 JSON 解析发现同一对象存在重复键（含 Unicode 转义后相同的键）。"""

    def __init__(self, duplicate_fields: list[str]):
        fields = sorted(set(str(x) for x in duplicate_fields))
        self.duplicate_fields = fields
        self.duplicate_count = len(duplicate_fields)
        super().__init__("JSON 对象存在重复字段：" + "、".join(fields))


def _strict_json_loads(text: str) -> Any:
    """标准 JSON 严格解析入口：使用 object_pairs_hook 检查所有嵌套层级重复键。"""
    duplicates: list[str] = []

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        seen: set[str] = set()
        for key, value in pairs:
            key_text = str(key)
            if key_text in seen:
                duplicates.append(key_text)
            else:
                seen.add(key_text)
            result[key_text] = value
        return result

    value = json.loads(text, object_pairs_hook=reject_duplicates)
    if duplicates:
        raise _DuplicateJSONKeyError(duplicates)
    return value


def _duplicate_parse_details(exc: _DuplicateJSONKeyError, stage: str) -> dict[str, Any]:
    return {
        "json_error_type": "duplicate_json_key",
        "duplicate_fields": list(exc.duplicate_fields),
        "duplicate_key_count": exc.duplicate_count,
        "parse_stage": stage,
    }


def _parse_record(raw: str, *, mode: str = "failed", files: list[dict[str, Any]] | None = None,
                  repairs: list[dict[str, Any]] | None = None,
                  warnings: list[str] | None = None, recovered: bool = False,
                  candidate_count: int = 0, error_code: str = "",
                  error_message: str = "", extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    files = files or []
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "raw_chars": len(raw),
        "raw_sha256": _sha256_text(raw),
        "mode": mode,
        "protocol": mode,
        "declaration_state": NO_DECLARATION,
        "files_count": len(files),
        "paths": [str(item.get("path") or "") for item in files],
        "repairs": list(repairs or []),
        "warnings": list(warnings or []),
        "recovered": bool(recovered),
        "candidate_count": int(candidate_count),
        "error_code": error_code or "",
        "error_message": error_message or "",
    }
    if extra:
        record.update(dict(extra))
    return record


class ModelOutputParseError(ValueError):
    """模型回复无法安全解析为测试文件。"""

    def __init__(self, message: str, *, code: str = "invalid_output",
                 details: Mapping[str, Any] | None = None,
                 parse_record: Mapping[str, Any] | None = None,
                 json_error: Exception | None = None):
        super().__init__(message)
        self.code = str(code or "invalid_output")
        self.details = dict(details or {})
        self.parse_record = dict(parse_record or {})
        self.json_error = json_error


class ModelOutputValidationError(ValueError):
    """解析成功但目标/路径/冲突/落盘校验失败。"""

    def __init__(self, message: str, *, code: str = "validation_failed",
                 details: Mapping[str, Any] | None = None,
                 failures: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = str(code or "validation_failed")
        self.details = dict(details or {})
        self.failures = list(failures or [])


# ---------------------------------------------------------------------------
# 平台允许输出路径与确定性映射
# ---------------------------------------------------------------------------

def _normalize_test_dir(test_dir: Any) -> str:
    if isinstance(test_dir, (list, tuple)):
        raw = str(test_dir[0] if test_dir else ".").strip()
    else:
        raw = str(test_dir or ".").strip()
    raw = raw.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip("/")
    if raw in {"", "."}:
        return "."
    if raw.startswith("/") or PureWindowsPath(raw).drive or ".." in raw.split("/"):
        raise ModelOutputValidationError(f"测试目录非法：{test_dir}", code="invalid_test_dir")
    return raw


def _pascal_case(name: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", str(name or "")) if p]
    if not parts:
        return "Target"
    return "".join(p[:1].upper() + p[1:] for p in parts)


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_]+", "_", str(name or "")).strip("_")
    return stem or "target"


def allowed_output_path_for_target(target: Any, test_dir: Any = "tests",
                                    framework: Any = "", *, disambiguator: str = "") -> str:
    """确定性生成平台允许的唯一输出路径（多语言通用）。"""
    text = str(target or "").strip().replace("\\", "/")
    try:
        rel = validate_relative_project_path(text)
    except ModelOutputValidationError:
        raise
    target_path = PurePosixPath(rel)
    stem_raw = target_path.stem
    suffix = target_path.suffix.lower()
    stem = _safe_stem(stem_raw)
    fw = str(framework or "").lower()
    tag = f"_{re.sub(r'[^A-Za-z0-9]+', '', str(disambiguator or ''))}" if disambiguator else ""
    if "javascript" in fw or "typescript" in fw or "jest" in fw or "vitest" in fw or \
            suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        ext = suffix if suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"} else ".js"
        name = f"{stem}{tag}.generated.test{ext}"
    elif "java" in fw or "jvm" in fw or suffix in {".java", ".kt", ".scala"}:
        ext = suffix if suffix in {".java", ".kt", ".scala"} else ".java"
        name = f"{_pascal_case(stem_raw)}{tag}GeneratedTest{ext}"
    elif "go" in fw or suffix == ".go":
        name = f"{stem.lower()}{tag}_generated_test.go"
    elif "rust" in fw or "cargo" in fw or suffix == ".rs":
        name = f"{stem}{tag}_generated_test.rs"
    elif "c#" in fw or "dotnet" in fw or ".net" in fw or suffix == ".cs":
        name = f"{_pascal_case(stem_raw)}{tag}GeneratedTests.cs"
    elif suffix == ".rb":
        name = f"test_{stem}{tag}_generated.rb"
    elif suffix == ".php":
        name = f"{_pascal_case(stem_raw)}{tag}GeneratedTest.php"
    else:
        ext = suffix or ".py"
        name = f"test_{stem}{tag}_generated{ext}"
    directory = _normalize_test_dir(test_dir)
    path = name if directory == "." else f"{directory}/{name}"
    return validate_test_path(path, [directory] if directory != "." else ["."])


def validate_relative_project_path(value: Any) -> str:
    """严格校验项目相对路径（跨平台；不依赖当前操作系统）。"""
    if not isinstance(value, str):
        raise ModelOutputValidationError("路径必须是字符串。", code="invalid_path",
                                         details={"path": repr(value)})
    raw = value
    if not raw or raw != raw.strip() or "\x00" in raw:
        raise ModelOutputValidationError(f"路径为空或包含非法空白/控制符：{raw!r}", code="invalid_path",
                                         details={"path": raw})
    if "\\" in raw:
        raise ModelOutputValidationError(f"路径须使用 / 分隔，拒绝反斜杠：{raw}", code="invalid_path",
                                         details={"path": raw})
    if raw.startswith("/") or raw.startswith("//") or PurePosixPath(raw).is_absolute():
        raise ModelOutputValidationError(f"拒绝绝对路径：{raw}", code="invalid_path",
                                         details={"path": raw})
    if PureWindowsPath(raw).drive:
        raise ModelOutputValidationError(f"拒绝 Windows 盘符/UNC 路径：{raw}", code="invalid_path",
                                         details={"path": raw})
    parts = raw.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ModelOutputValidationError(f"路径包含空段、. 或 ..：{raw}", code="invalid_path",
                                         details={"path": raw})
    for part in parts:
        if any(ch in INVALID_PATH_CHARS or ord(ch) < 32 for ch in part):
            raise ModelOutputValidationError(f"路径包含非法字符：{raw}", code="invalid_path",
                                             details={"path": raw})
        if part.endswith(".") or part.endswith(" "):
            raise ModelOutputValidationError(f"路径段不能以点或空格结尾：{raw}", code="invalid_path",
                                             details={"path": raw})
        if part.casefold() == ".ipynb_checkpoints":
            raise ModelOutputValidationError(f"路径不允许包含 .ipynb_checkpoints：{raw}",
                                             code="invalid_path", details={"path": raw})
        base = part.split(".", 1)[0].upper()
        if base in WINDOWS_RESERVED_NAMES:
            raise ModelOutputValidationError(f"路径包含 Windows 保留设备名：{raw}", code="invalid_path",
                                             details={"path": raw})
    return raw


def validate_test_path(value: Any, test_dirs: Any = "tests") -> str:
    """校验测试文件路径必须位于允许测试目录内，返回规范 posix 路径。"""
    raw = validate_relative_project_path(value)
    directories = test_dirs if isinstance(test_dirs, (list, tuple)) else [test_dirs]
    normalized_dirs = [_normalize_test_dir(item) for item in directories] or ["."]
    parts = raw.split("/")
    allowed = False
    for directory in normalized_dirs:
        if directory == ".":
            allowed = True
            break
        dir_parts = directory.split("/")
        if len(parts) > len(dir_parts) and [p.casefold() for p in parts[:len(dir_parts)]] == \
                [p.casefold() for p in dir_parts]:
            allowed = True
            break
    if not allowed:
        raise ModelOutputValidationError(
            f"测试路径越界或不位于允许的测试目录（{', '.join(normalized_dirs)}）：{raw}",
            code="invalid_path", details={"path": raw, "test_dirs": normalized_dirs})
    return raw


# ---------------------------------------------------------------------------
# 源码特征识别与安全解析
# ---------------------------------------------------------------------------

CODE_MARKERS = re.compile(
    r"(?m)(?:^\s*(?:def |class |import |from\s+\S+\s+import |@\w|func |package |using |namespace |"
    r"public\s+|private\s+|protected\s+|function\s+\w|describe\s*\(|test\s*\(|it\s*\(|"
    r"#\s*\[|fn\s+\w|use\s+\w|assert\b|expect\s*\(|module\.exports|const\s+\w|let\s+\w|var\s+\w)|"
    r"\b(?:assert|pytest\.raises|assertEquals|expect\()\b)")


def looks_like_source(text: str, expected_path: str = "") -> bool:
    """保守判断是否为测试源码（仅用于独立单目标模式，避免把说明文字误当源码）。"""
    value = str(text or "").strip()
    if len(value) < 4 or value.startswith("```"):
        return False
    # 截断/不完整 JSON 或对象不应被当作源码
    if value.startswith(("{", "[")) and ("\"files\"" in value or "\"content\"" in value):
        return False
    lines = [line for line in value.splitlines() if line.strip()]
    if not lines:
        return False
    if len(lines) >= 2:
        if CODE_MARKERS.search(value):
            return True
        if re.search(r"[{}();=]", value) and len(value) >= 24 and not re.search(r"[一-鿿]{8,}", value):
            return True
        return False
    # 单行源码仅在出现明确代码标记时接受
    return bool(re.search(r"^\s*(?:def |class |import |from \S+ import |func |fn |using |package |"
                          r"public |assert |expect\(|function )", value))


def _json_candidate_from_obj(obj: Any, expected_path: str | None) -> dict[str, Any] | None:
    if isinstance(obj, dict) and isinstance(obj.get("files"), list):
        return {"kind": "files_json", "payload": obj}
    if expected_path:
        if isinstance(obj, dict) and set(obj) == {"lines"} and isinstance(obj.get("lines"), list):
            lines = obj["lines"]
            if lines and all(isinstance(x, str) for x in lines):
                return {"kind": "lines_json", "lines": lines}
        if isinstance(obj, list) and obj and all(isinstance(x, str) for x in obj):
            return {"kind": "lines_json", "lines": obj}
    return None


def _parse_json_candidate(text: str, expected_path: str | None) -> tuple[dict[str, Any] | None, json.JSONDecodeError | None]:
    candidate = str(text or "").strip()
    if not candidate:
        return None, None
    if not candidate.startswith(("{", "[")):
        return None, None
    try:
        obj = _strict_json_loads(candidate)
    except json.JSONDecodeError as exc:
        return None, exc
    found = _json_candidate_from_obj(obj, expected_path)
    return (found, None) if found else (None, None)


def _parse_triple_quoted_envelope(text: str) -> dict[str, Any]:
    """严格解析 files 数组中 content 为三引号包裹原始文本的受限 JSON 子集。

    不做全局替换；逐个字符扫描结构，只允许唯一、"无嵌套三引号"的内容边界。
    """
    source = str(text or "")
    pos = 0
    length = len(source)
    decoder = json.JSONDecoder()

    def skip_ws() -> None:
        nonlocal pos
        while pos < length and source[pos] in " \t\r\n":
            pos += 1

    def fail(message: str, code: str = "invalid_json", details: dict[str, Any] | None = None) -> None:
        raise ModelOutputParseError(f"{message}（位置 {pos}）", code=code, details=details or {})

    def expect_char(ch: str) -> None:
        nonlocal pos
        skip_ws()
        if pos >= length or source[pos] != ch:
            fail(f"期望字符 {ch!r}，实际为 {source[pos:pos + 1]!r}")
        pos += 1

    def parse_json_string() -> str:
        nonlocal pos
        skip_ws()
        if pos >= length or source[pos] != '"':
            fail("期望 JSON 字符串")
        try:
            value, end = decoder.raw_decode(source, pos)
        except json.JSONDecodeError as exc:
            fail(f"JSON 字符串解析失败：{exc.msg}")
            raise  # pragma: no cover
        if not isinstance(value, str):
            fail("期望字符串值")
        pos = end
        return str(value)

    files: list[dict[str, str]] = []
    repairs: list[dict[str, Any]] = []
    skip_ws()
    expect_char("{")
    skip_ws()
    if pos >= length or source[pos] != '"':
        fail("顶层对象缺少 files 字段")
    key = parse_json_string()
    if key != "files":
        fail(f"顶层对象只允许 files 字段，实际为 {key!r}", code="invalid_schema")
    expect_char(":")
    expect_char("[")
    skip_ws()
    if pos < length and source[pos] == "]":
        fail("files 数组不能为空", code="invalid_schema")
    while True:
        expect_char("{")
        fields: dict[str, str] = {}
        triple_indices: list[int] = []
        while True:
            skip_ws()
            if pos >= length:
                fail("文件对象未闭合", code="truncated_json")
            if source[pos] == "}":
                pos += 1
                break
            field_name = parse_json_string()
            if field_name not in {"path", "content"}:
                fail(f"文件对象包含意外字段：{field_name}", code="invalid_schema")
            if field_name in fields:
                fail(f"文件对象字段重复：{field_name}", code="duplicate_json_key",
                     details={"json_error_type": "duplicate_json_key",
                              "duplicate_fields": [field_name], "duplicate_key_count": 1,
                              "parse_stage": "triple_quoted_json_recovery"})
            expect_char(":")
            skip_ws()
            if field_name == "content" and source.startswith('"""', pos):
                start = pos + 3
                # 严格边界：从正文起点找到的第一个三引号必须就是闭合分隔符，
                # 其后仅允许空白并紧跟当前文件对象的 }；否则说明内容内含三引号或结构歧义。
                close_idx = source.find('"""', start)
                if close_idx == -1:
                    fail("triple-quoted 内容缺少闭合三引号", code="ambiguous_triple_quote_boundary")
                probe = close_idx + 3
                while probe < len(source) and source[probe] in " \t\r\n":
                    probe += 1
                if probe >= len(source) or source[probe] != "}":
                    fail("triple-quoted 内容边界歧义（闭合三引号后未紧邻文件对象结束符）",
                         code="ambiguous_triple_quote_boundary")
                body = source[start:close_idx]
                if '"""' in body:
                    fail("triple-quoted 内容内部出现三引号，边界不唯一",
                         code="ambiguous_triple_quote_boundary")
                if "\x00" in body:
                    fail("triple-quoted 内容包含 NUL 控制符", code="invalid_output")
                fields[field_name] = body
                triple_indices.append(len(files))
                pos = probe  # 指向文件对象的 }，由下方逻辑消费
            else:
                fields[field_name] = parse_json_string()
            skip_ws()
            if pos >= length:
                fail("文件对象未闭合", code="truncated_json")
            if source[pos] == ",":
                pos += 1
                continue
            if source[pos] == "}":
                pos += 1
                break
            fail(f"文件对象中出现意外字符：{source[pos:pos + 1]!r}")
        if set(fields) != {"path", "content"}:
            fail("每个文件对象必须且只能包含 path 和 content", code="invalid_schema")
        if not fields["path"] or not fields["content"].strip():
            fail("文件 path 或 content 为空", code="invalid_schema")
        files.append({"path": fields["path"], "content": fields["content"]})
        if triple_indices:
            repairs.append({"type": "triple_quoted_content_raw",
                            "paths": [fields["path"]], "raw_boundary_checked": True})
        skip_ws()
        if pos >= length:
            fail("files 数组未闭合", code="truncated_json")
        if source[pos] == ",":
            pos += 1
            continue
        if source[pos] == "]":
            pos += 1
            break
        fail(f"files 数组中出现意外字符：{source[pos:pos + 1]!r}")
    skip_ws()
    if pos < length and source[pos] == ",":
        # 顶层只允许唯一 files 字段；重复 files 与额外字段均明确拒绝。
        pos += 1
        skip_ws()
        if pos < length and source[pos] == '"':
            duplicate_key = parse_json_string()
            fail(f"顶层对象存在重复/额外字段：{duplicate_key}",
                 code="duplicate_json_key" if duplicate_key == "files" else "invalid_schema",
                 details={"json_error_type": "duplicate_json_key",
                          "duplicate_fields": [duplicate_key], "duplicate_key_count": 1,
                          "parse_stage": "triple_quoted_json_recovery"}
                 if duplicate_key == "files" else None)
        fail("顶层对象包含额外内容", code="invalid_json")
    expect_char("}")
    skip_ws()
    if pos != length:
        # 轻量开源模型（如 1.5B）在三引号 JSON 闭合 } 后偶发多输出一个孤立的 """ 结束符；
        # 仅在完整 files 信封已闭合且后续只剩单个 """ 与空白时安全忽略并记录审计日志。
        if repairs and source[pos:].strip() == '"""':
            repairs.append({"type": "trailing_triple_quote_ignored"})
        else:
            fail("顶层对象之后存在多余内容", code="invalid_json")
    if not files:
        fail("files 数组不能为空", code="invalid_schema")
    return {"files": files, "repairs": repairs}


_DECLARATION_LABEL_PATTERNS = sorted([
    r"output[ \t_-]+file[ \t_-]*name",
    r"output[ \t_-]+filename",
    r"target[ \t_-]+file[ \t_-]*name",
    r"target[ \t_-]+filename",
    r"output[ \t_-]+file",
    r"output[ \t_-]+path",
    r"target[ \t_-]+file",
    r"target[ \t_-]+path",
    r"test[ \t_-]+file",
    r"generated[ \t_-]+file",
    r"source[ \t_-]+file",
    r"file[ \t_-]*name",
    r"file[ \t_-]*path",
    r"filename",
    r"filepath",
    r"destination",
    r"file",
    r"path",
    "输出文件名称", "输出文件名", "输出文件", "输出路径",
    "目标文件", "目标路径", "测试文件", "生成文件", "文件路径",
    "文件名称", "文件名", "保存路径", "文件", "路径",
], key=len, reverse=True)
_DECLARATION_LABEL_RE = re.compile(
    "^(?:" + "|".join(f"(?:{pattern})" for pattern in _DECLARATION_LABEL_PATTERNS)
    + r")(?=\s|[:：*_~`]|$)", re.I)
_STRUCT_PREFIX_RE = re.compile(
    r"^(?:(?:>\s*)+|(?:#{1,6}\s*)|(?:(?:[-+*]|\d+[.)])\s+)|(?:\[[ xX]\]\s+))")
_DECOR_OPEN_RE = re.compile(r"^([*_~`]+)\s*")
_SOURCE_PATH_EXTENSIONS = (
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".kts", ".go",
    ".rs", ".cs", ".cpp", ".cc", ".c", ".h", ".hpp", ".rb", ".php", ".swift",
    ".scala", ".m", ".mm", ".sh", ".ps1", ".lua", ".r", ".dart", ".ex", ".exs",
    ".vue", ".svelte", ".sql", ".json", ".yaml", ".yml", ".xml", ".html", ".css",
)


def _normalize_declared_path(raw_path: str) -> str:
    """协议声明路径规范化为 / 分隔；只做分隔符归一，不做静默改名/纠错。"""
    return str(raw_path or "").strip().replace("\\", "/")


def _strip_structural_prefixes(text: str) -> tuple[str, list[str]]:
    """剥离 Markdown 标题/列表/引用/任务列表前缀，记录结构来源。"""
    value = str(text or "").strip()
    structures: list[str] = []
    while value:
        match = _STRUCT_PREFIX_RE.match(value)
        if not match or not match.group(0):
            break
        token = match.group(0)
        if token.lstrip().startswith(">"):
            structures.append("blockquote")
        elif token.lstrip().startswith("#"):
            structures.append("heading")
        elif token.lstrip().startswith("["):
            structures.append("checkbox")
        else:
            structures.append("list")
        value = value[match.end():].lstrip()
    return value, structures


def _declaration_item(*, raw_line: str, source: str, raw_value: str = "",
                      state: str = "valid", path: str = "", raw_path: str = "",
                      error: str = "", label: str = "", line_number: int = 0) -> dict[str, Any]:
    return {
        "state": state,
        "path": path,
        "raw_path": raw_path,
        "raw_value": raw_value,
        "raw_line": raw_line,
        "source": source,
        "label": label,
        "error": error,
        "line_number": line_number,
    }


def _extract_declaration_value(raw_value: str, pending_wrapper: str = "") -> dict[str, Any]:
    """解析声明路径值；仅剥离成对 Markdown 包裹/引号，绝不修正路径内容本身。"""
    original = str(raw_value or "")
    value = original.strip()
    if not value:
        return _declaration_item(raw_line="", source="", raw_value=original,
                                 state="invalid", error="empty_declared_path")
    wrapped = bool(pending_wrapper)
    if pending_wrapper and value.endswith(pending_wrapper) and len(value) > len(pending_wrapper):
        candidate = value[:-len(pending_wrapper)].rstrip()
        if candidate:
            value = candidate
    wrapper_pairs = [("**", "**"), ("__", "__"), ("~~", "~~"),
                     ("``", "``"), ("`", "`"), ("*", "*"), ("_", "_")]
    for _ in range(8):
        changed = False
        for opener, closer in wrapper_pairs:
            if len(value) > len(opener) + len(closer) and value.startswith(opener) and value.endswith(closer):
                inner = value[len(opener):-len(closer)].strip()
                if inner:
                    value = inner
                    wrapped = True
                    changed = True
                    break
        if not changed:
            break
    for opener, closer in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")):
        if value.startswith(opener):
            close_index = -1
            for pos in range(1, len(value)):
                if value[pos] != closer:
                    continue
                bs = 0
                back = pos - 1
                while back >= 1 and value[back] == "\\":
                    bs += 1
                    back -= 1
                if bs % 2 == 0:
                    close_index = pos
                    break
            if close_index == -1:
                return _declaration_item(raw_line="", source="", raw_value=original,
                                         state="invalid", error="unterminated_quote_in_declaration")
            inner = value[1:close_index].strip()
            trailing = value[close_index + 1:].strip()
            if trailing:
                return _declaration_item(raw_line="", source="", raw_value=original,
                                         state="invalid", error="trailing_content_after_quoted_path")
            if not inner:
                return _declaration_item(raw_line="", source="", raw_value=original,
                                         state="invalid", error="empty_declared_path")
            value = inner
            wrapped = True
            break
    if value.startswith("`") or value.endswith("`"):
        return _declaration_item(raw_line="", source="", raw_value=original,
                                 state="invalid", error="unmatched_backtick_in_declaration")
    for marker in ("**", "__", "~~"):
        if value.startswith(marker) or value.endswith(marker):
            return _declaration_item(raw_line="", source="", raw_value=original,
                                     state="invalid", error="unmatched_markdown_wrapper")
    if value.endswith((":", "：")) and not re.fullmatch(r"[A-Za-z]:", value):
        value = value[:-1].rstrip()
    if not value:
        return _declaration_item(raw_line="", source="", raw_value=original,
                                 state="invalid", error="empty_declared_path")
    if any(ord(ch) < 32 for ch in value):
        return _declaration_item(raw_line="", source="", raw_value=original,
                                 state="invalid", error="control_character_in_declared_path")
    parsed = _declaration_item(
        raw_line="", source="", raw_value=original, state="valid",
        path=_normalize_declared_path(value), raw_path=value,
    )
    parsed["wrapped"] = wrapped
    return parsed


def _value_looks_pathlike_for_source(item: Mapping[str, Any]) -> bool:
    """纯源码无围栏开头：避免把 Python 注解/变量赋值误判为文件声明。"""
    raw = str(item.get("raw_path") or "")
    if not raw or "=" in raw:
        return False
    if any(ch.isspace() for ch in raw):
        if not item.get("wrapped"):
            return False
        if not re.search(r"[\\/]", raw):
            return False
        if any(ch.isspace() for ch in re.split(r"[\\/]", raw)[0]):
            return False
    if re.search(r"[\\/]", raw):
        return True
    lower = raw.casefold()
    return any(lower.endswith(ext) for ext in _SOURCE_PATH_EXTENSIONS)


def _is_bare_path_like(raw_path: str, wrapped: bool = False) -> bool:
    value = str(raw_path or "").strip()
    if not value or any(ch in value for ch in "\r\n\x00"):
        return False
    if re.search(r"\s", value):
        if not wrapped or not re.search(r"[\\/]", value):
            return False
        first_segment = re.split(r"[\\/]", value)[0]
        if re.search(r"\s", first_segment):
            return False
        return bool(re.search(r"\.[A-Za-z0-9_+.-]+$", value))
    if re.search(r"[\\/]", value):
        return bool(re.search(r"\.[A-Za-z0-9_+.-]+$", value))
    return bool(re.fullmatch(r"[^\s/\\]+\.[A-Za-z0-9_+.-]+", value))


def _strip_whole_line_decor(text: str) -> str:
    value = str(text or "").strip()
    for _ in range(6):
        changed = False
        for marker in ("**", "__", "~~", "``", "`", "*", "_"):
            if len(value) > len(marker) * 2 and value.startswith(marker) and value.endswith(marker):
                inner = value[len(marker):-len(marker)].strip()
                if inner:
                    value = inner
                    changed = True
                    break
        if not changed:
            break
    return value


def _parse_labeled_declaration_line(body: str, *, source_context: bool = False) -> dict[str, Any] | None:
    body = _strip_whole_line_decor(body)
    lead_match = _DECOR_OPEN_RE.match(body)
    lead_decor = lead_match.group(1) if lead_match else ""
    after_decor = body[lead_match.end():] if lead_match else body
    label_match = _DECLARATION_LABEL_RE.match(after_decor)
    if not label_match:
        return None
    label_text = label_match.group(0).strip()
    label_key = re.sub(r"\s+", " ", label_text).casefold()
    rest = after_decor[label_match.end():]
    pending = lead_decor
    index = 0
    pre_decor = ""
    while index < len(rest) and rest[index] in " \t*_~`":
        pre_decor += rest[index]
        index += 1
    if index >= len(rest) or rest[index] not in ":：":
        remainder = pre_decor + rest
        remainder = remainder.strip()
        if not remainder:
            if source_context:
                return None
            return _declaration_item(raw_line="", source="labeled", raw_value="",
                                     state="invalid", error="missing_declaration_colon", label=label_key)
        if remainder[0] in "=([{.":
            return None
        cleaned_remainder = remainder.lstrip(" \t-–—:：,，;；>*_~`\"'")
        if not cleaned_remainder:
            return None
        first_token = cleaned_remainder.split()[0].strip("'\"`*_~()[]<>{}")
        path_like_token = bool(re.search(r"[\\/]", first_token)
                               or re.search(r"\.[A-Za-z0-9_+.-]+$", first_token))
        if path_like_token:
            return _declaration_item(raw_line="", source="labeled", raw_value=remainder,
                                     state="invalid", error="missing_declaration_colon", label=label_key)
        return None
    if pending and pre_decor.strip() and pre_decor.strip().endswith(pending):
        pending = ""
    index += 1
    while index < len(rest) and rest[index] in " \t":
        index += 1
    if pending and rest.startswith(pending, index):
        index += len(pending)
        pending = ""
        while index < len(rest) and rest[index] in " \t":
            index += 1
    raw_value = rest[index:].strip()
    value = _extract_declaration_value(raw_value, pending_wrapper=pending)
    value["raw_line"] = ""
    value["source"] = "labeled"
    value["label"] = label_key
    if source_context and value.get("state") == "valid":
        if not _value_looks_pathlike_for_source(value):
            return None
    return value


def _parse_bare_declaration_line(body: str, structures: list[str], *, raw_line: str) -> dict[str, Any] | None:
    raw = str(body or "").strip()
    if not raw:
        return None
    value = _extract_declaration_value(raw)
    source = "bare_path"
    if "heading" in structures:
        source = "markdown_heading"
    elif "list" in structures:
        source = "markdown_list"
    elif raw.startswith(("**", "__")):
        source = "markdown_bold"
    elif raw.startswith("`"):
        source = "markdown_backtick"
    elif raw.startswith(("*", "_")):
        source = "markdown_italic"
    elif raw.startswith(("'", '"', "“", "‘")):
        source = "quoted_path"
    if value.get("state") != "valid":
        malformed = value.get("error") in {
            "unterminated_quote_in_declaration", "unmatched_backtick_in_declaration",
            "unmatched_markdown_wrapper", "trailing_content_after_quoted_path",
        }
        structurally_path = bool(structures) or raw.startswith(("**", "__", "`", "'", '"', "“", "‘"))
        if malformed and structurally_path:
            return _declaration_item(raw_line=raw_line, source=source, raw_value=raw,
                                     state="invalid", error=str(value.get("error") or "invalid_declaration"))
        return None
    if not _is_bare_path_like(str(value.get("raw_path") or ""), bool(value.get("wrapped"))):
        return None
    return _declaration_item(raw_line=raw_line, source=source, raw_value=raw,
                             state="valid", path=str(value.get("path") or ""),
                             raw_path=str(value.get("raw_path") or ""))


def _parse_declaration_line(line: str, *, labels_only: bool = False,
                            source_context: bool = False,
                            allow_bare: bool = True) -> dict[str, Any] | None:
    """识别围栏外协议级文件声明行；只输出声明识别结果，不做目标/路径权限裁决。"""
    raw_line = str(line or "")
    text = raw_line.strip()
    if not text or text.startswith("```"):
        return None
    body, structures = _strip_structural_prefixes(text)
    if not body:
        return None
    if source_context and "heading" in structures:
        # 纯源码开头的 `# File:` 是源码注释，不是 Markdown 协议标题。
        return None
    labeled = _parse_labeled_declaration_line(body, source_context=source_context)
    if labeled is not None:
        labeled["raw_line"] = text
        return labeled
    if labels_only or not allow_bare or source_context:
        return None
    return _parse_bare_declaration_line(body, structures, raw_line=text)


def _aggregate_declarations(items: list[dict[str, Any]]) -> dict[str, Any]:
    declarations = [dict(item) for item in items]
    unique_paths: list[str] = []
    original_paths: list[str] = []
    sources: list[str] = []
    errors: list[dict[str, Any]] = []
    raw_lines: list[str] = []
    for item in declarations:
        raw_lines.append(str(item.get("raw_line") or ""))
        sources.append(str(item.get("source") or ""))
        if item.get("state") == "invalid":
            errors.append({
                "error": str(item.get("error") or "invalid_declaration"),
                "raw_line": str(item.get("raw_line") or ""),
                "raw_value": str(item.get("raw_value") or ""),
                "source": str(item.get("source") or ""),
                "label": str(item.get("label") or ""),
            })
            continue
        if item.get("state") != "valid":
            continue
        path = str(item.get("path") or "")
        if path not in unique_paths:
            unique_paths.append(path)
            original_paths.append(str(item.get("raw_path") or ""))
    conflict = len(unique_paths) > 1
    invalid = bool(errors)
    if invalid:
        state = INVALID_DECLARATION
    elif conflict:
        state = CONFLICTING_DECLARATIONS
    elif unique_paths:
        state = VALID_DECLARATION
    else:
        state = NO_DECLARATION
    return {
        "declarations": declarations,
        "declared_paths": unique_paths,
        "original_paths": original_paths,
        "sources": sources,
        "declaration_state": state,
        "invalid": invalid,
        "conflict": conflict,
        "errors": errors,
        "raw_lines": raw_lines,
    }


def _declaration_info_from_paths(paths: Iterable[str], *, source: str = "json_files") -> dict[str, Any]:
    path_list = [str(path) for path in paths]
    return {
        "declarations": [],
        "declared_paths": list(path_list),
        "original_paths": list(path_list),
        "sources": [source] * len(path_list),
        "declaration_state": VALID_DECLARATION if path_list else NO_DECLARATION,
        "invalid": False,
        "conflict": False,
        "errors": [],
        "raw_lines": [],
    }


def _declaration_details(info: Mapping[str, Any] | None) -> dict[str, Any]:
    if not info:
        return {"declaration_state": NO_DECLARATION}
    state = str(info.get("declaration_state") or NO_DECLARATION)
    details: dict[str, Any] = {"declaration_state": state}
    paths = [str(item) for item in (info.get("declared_paths") or [])]
    if state != NO_DECLARATION or paths:
        details["declared_paths"] = paths
        details["original_declared_paths"] = [str(item) for item in (info.get("original_paths") or paths)]
        details["declaration_sources"] = [str(item) for item in (info.get("sources") or [])]
        declarations = list(info.get("declarations") or [])
        if declarations:
            details["declarations"] = declarations
        errors = list(info.get("errors") or [])
        if errors:
            details["declaration_errors"] = errors
        raw_lines = list(info.get("raw_lines") or [])
        if raw_lines:
            details["raw_declaration_lines"] = raw_lines
    return details



def _extra_with_decl(info: Mapping[str, Any] | None,
                     base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    extra: dict[str, Any] = dict(base or {})
    if info is not None or base is not None:
        extra.update(_declaration_details(info))
    return extra

def _collect_declarations(text: str, *, labels_only: bool = False,
                          source_context: bool = False,
                          allow_bare: bool | None = None) -> dict[str, Any]:
    """收集围栏外显式路径声明；返回完整声明识别状态与冲突/错误信息。"""
    if allow_bare is None:
        allow_bare = not labels_only
    items: list[dict[str, Any]] = []
    for line_number, line in enumerate(str(text or "").splitlines(), start=1):
        found = _parse_declaration_line(
            line, labels_only=labels_only, source_context=source_context, allow_bare=allow_bare)
        if found is None:
            continue
        found["line_number"] = line_number
        items.append(found)
    return _aggregate_declarations(items)


def _outside_fence_text(text: str, blocks: list[tuple[str, str, int, int]]) -> str:
    parts: list[str] = []
    cursor = 0
    for _, _, start, end in blocks:
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "\n".join(parts)


def _raise_declaration_invalid(raw: str, info: Mapping[str, Any], *,
                                candidate_count: int = 0) -> None:
    details = _declaration_details(info)
    errors = list(info.get("errors") or [])
    summaries = []
    for error in errors:
        line_text = str(error.get("raw_line") or error.get("raw_value") or "").strip()
        summaries.append(f"{error.get('error') or 'invalid_declaration'}（{line_text or '空声明行'}）")
    message = ("模型回复包含无法解析的显式文件路径声明：" + "；".join(summaries)
               + "；拒绝回复且禁止回退为平台自动绑定路径或静默修正。")
    _raise_parse(raw, message, code="invalid_file_declaration", details=details,
                 repairs=[], candidate_count=candidate_count)


def _raise_declaration_conflict(raw: str, info: Mapping[str, Any], *,
                                candidate_count: int = 0) -> None:
    paths = [str(item) for item in (info.get("declared_paths") or [])]
    originals = [str(item) for item in (info.get("original_paths") or paths)]
    details = _declaration_details(info)
    details.update({
        "declaration_state": CONFLICTING_DECLARATIONS,
        "declared_paths": paths,
        "original_declared_paths": originals or paths,
        "declaration_sources": [str(item) for item in (info.get("sources") or [])],
        "conflict": True,
    })
    _raise_parse(
        raw,
        "模型回复包含多个相互冲突的文件路径声明：" + "、".join(originals or paths)
        + "；拒绝静默选择、丢弃或改名。",
        code="conflicting_file_declarations", details=details,
        repairs=[], candidate_count=candidate_count)


def _ensure_declarations_decidable(raw: str, info: Mapping[str, Any] | None, *,
                                    candidate_count: int = 0) -> None:
    if not info:
        return
    state = str(info.get("declaration_state") or NO_DECLARATION)
    if state == INVALID_DECLARATION:
        _raise_declaration_invalid(raw, info, candidate_count=candidate_count)
    if state == CONFLICTING_DECLARATIONS:
        _raise_declaration_conflict(raw, info, candidate_count=candidate_count)


def _check_json_declarations(raw: str, files: list[dict[str, Any]],
                             decl_info: Mapping[str, Any] | None, *,
                             candidate_count: int = 0) -> None:
    """外部声明与 JSON files 内部路径必须一致；冲突时拒绝而非忽略任一方。"""
    if not decl_info:
        return
    declared = [str(item) for item in (decl_info.get("declared_paths") or [])]
    if not declared:
        return
    json_paths = [str(item.get("path") or "") for item in files if isinstance(item, Mapping)]
    if len(declared) == 1 and len(json_paths) == 1 and declared[0] == json_paths[0]:
        return
    if set(declared) == set(json_paths):
        return
    combined = {
        "declaration_state": CONFLICTING_DECLARATIONS,
        "declared_paths": declared + [path for path in json_paths if path not in declared],
        "original_paths": list(decl_info.get("original_paths") or declared)
        + [path for path in json_paths if path not in declared],
        "sources": list(decl_info.get("sources") or []) + ["json_files"] * len(json_paths),
        "declarations": list(decl_info.get("declarations") or []),
        "errors": list(decl_info.get("errors") or []),
        "raw_lines": list(decl_info.get("raw_lines") or []),
    }
    _raise_declaration_conflict(raw, combined, candidate_count=candidate_count)


def _combined_json_declaration_info(decl_info: Mapping[str, Any] | None,
                                    files: list[dict[str, Any]]) -> dict[str, Any]:
    json_paths = [str(item.get("path") or "") for item in files if isinstance(item, Mapping)]
    if decl_info and str(decl_info.get("declaration_state") or NO_DECLARATION) != NO_DECLARATION:
        combined = dict(decl_info)
        combined["sources"] = list(decl_info.get("sources") or []) + ["json_files"] * len(json_paths)
        return combined
    return _declaration_info_from_paths(json_paths, source="json_files")


def _leading_labeled_declarations(text: str) -> tuple[dict[str, Any], str]:
    """纯源码（无围栏）只把开头连续的显式协议声明行视为声明。

    开头源码注释（`# File:`、docstring、字符串）与普通说明文字不当作协议声明；
    说明文字/注释出现后即停止声明头扫描，避免误分类源码正文。
    """
    lines = str(text or "").splitlines()
    items: list[dict[str, Any]] = []
    consumed = 0
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            consumed += 1
            continue
        found = _parse_declaration_line(
            line, labels_only=True, source_context=True, allow_bare=False)
        if found is None:
            break
        found["line_number"] = line_number
        items.append(found)
        consumed += 1
        if found.get("state") == "invalid":
            break
    body = "\n".join(lines[consumed:])
    return _aggregate_declarations(items), body


def _extract_markdown_sections(text: str) -> list[dict[str, str]]:
    lines = str(text or "").splitlines()
    files: list[dict[str, str]] = []
    index = 0
    inside_fenced = False
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("```"):
            inside_fenced = not inside_fenced
            index += 1
            continue
        if inside_fenced:
            index += 1
            continue
        item = _parse_declaration_line(
            line, labels_only=False, source_context=False, allow_bare=True)
        if item is not None:
            probe = index + 1
            while probe < len(lines) and not lines[probe].strip():
                probe += 1
            if probe < len(lines) and lines[probe].strip().startswith("```"):
                if item.get("state") == "invalid":
                    _raise_declaration_invalid(
                        text, _aggregate_declarations([item]),
                        candidate_count=0)
                body: list[str] = []
                cursor = probe + 1
                while cursor < len(lines) and not lines[cursor].strip().startswith("```"):
                    body.append(lines[cursor])
                    cursor += 1
                if cursor < len(lines):
                    files.append({
                        "path": str(item.get("path") or ""),
                        "content": "\n".join(body) + "\n",
                    })
                    index = cursor + 1
                    continue
        index += 1
    return files


def _raise_parse(raw: str, message: str, *, code: str, details: Mapping[str, Any] | None = None,
                 repairs: list[dict[str, Any]] | None = None, candidate_count: int = 0,
                 json_error: Exception | None = None) -> None:
    detail_dict = dict(details or {})
    extra: dict[str, Any] = {"details": detail_dict}
    for key in ("declaration_state", "declared_paths", "original_declared_paths",
                "declaration_sources", "declaration_errors", "raw_declaration_lines",
                "declarations"):
        if key in detail_dict:
            extra[key] = detail_dict[key]
    if "declaration_state" not in extra:
        extra["declaration_state"] = NO_DECLARATION
    record = _parse_record(raw, mode="rejected", repairs=repairs, candidate_count=candidate_count,
                           error_code=code, error_message=message, extra=extra)
    raise ModelOutputParseError(f"{message} [{code}]", code=code, details=details,
                                parse_record=record, json_error=json_error)


def parse_reply(raw: Any, *, expected_path: str | None = None,
                allowed_test_dirs: Any = None) -> dict[str, Any]:
    """安全解析模型回复，返回 {"files": [...], "parse": {...}}。"""
    if raw is None:
        raw = ""
    text = raw if isinstance(raw, str) else str(raw)
    stripped = text.lstrip("﻿").strip()
    if not stripped:
        _raise_parse(text, "模型回复为空，缺少测试文件内容。", code="empty_response")

    repairs: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 1) 整体标准 JSON
    whole_obj = None
    whole_error: json.JSONDecodeError | None = None
    try:
        whole_obj = _strict_json_loads(stripped)
    except _DuplicateJSONKeyError as dup:
        _raise_parse(
            text,
            f"模型回复 JSON 存在重复字段（{', '.join(dup.duplicate_fields)}），存在歧义，拒绝解析。",
            code="duplicate_json_key",
            details=_duplicate_parse_details(dup, "standard_json"),
            candidate_count=0)
    except json.JSONDecodeError as exc:
        whole_error = exc
    if whole_obj is not None:
        found = _json_candidate_from_obj(whole_obj, expected_path)
        if found is not None:
            if found["kind"] == "files_json":
                files = found["payload"].get("files")
                if not isinstance(files, list) or not files:
                    _raise_parse(text, "回复必须包含非空 files 数组。", code="invalid_schema", json_error=None)
                json_decl = _declaration_info_from_paths(
                    [str(item.get("path") or "") for item in files if isinstance(item, Mapping)])
                parse = _parse_record(text, mode="standard_json", files=files,
                                      extra=_extra_with_decl(json_decl))
                return {"files": files, "parse": parse}
            content = "\n".join(found["lines"])
            if not content.endswith("\n"):
                content += "\n"
            if not content.strip():
                _raise_parse(text, "行数组内容为空。", code="invalid_schema")
            if not expected_path:
                _raise_parse(text, "行数组协议仅允许在独立单目标模式使用。", code="invalid_schema")
            target_path = validate_test_path(expected_path, allowed_test_dirs or ["tests"])
            files = [{"path": target_path, "content": content}]
            parse = _parse_record(text, mode="single_target_lines", files=files,
                                  repairs=[{"type": "structured_lines_joined"}])
            return {"files": files, "parse": parse}
        if expected_path is None and not isinstance(whole_obj, str):
            # 合法 JSON 但不是 files 协议
            _raise_parse(text, "JSON 对象必须包含非空 files 数组。", code="invalid_schema",
                         json_error=None)

    # 2) Markdown 围栏扫描
    fence_opens = len(re.findall(r"(?m)^[ \t]*```", stripped))
    blocks = [(m.group(1) or "", m.group(2), m.start(), m.end()) for m in FENCE_RE.finditer(stripped)]
    unclosed_fence = fence_opens % 2 == 1 or (fence_opens > 0 and len(blocks) * 2 < fence_opens)
    if unclosed_fence:
        _raise_parse(text, "Markdown 代码围栏未闭合（回复可能被截断）。", code="truncated_code_fence",
                     json_error=None)
    # v3.3.4 P1-01：围栏外协议级文件声明必须先校验；单块/纯源码场景检测冲突与显式路径。
    # 围栏内源码注释/字符串不算协议声明；多文件小节由后续 sections 分支逐节校验。
    decl_info: dict[str, Any] | None = None
    raw_source_body: str | None = None
    if len(blocks) == 1:
        decl_info = _collect_declarations(_outside_fence_text(stripped, blocks))
        _ensure_declarations_decidable(text, decl_info, candidate_count=len(blocks))
    elif not blocks:
        decl_info, raw_source_body = _leading_labeled_declarations(stripped)
        _ensure_declarations_decidable(text, decl_info, candidate_count=0)
    # 非围栏围栏块？无换行的空围栏等忽略
    if len(blocks) > 1:
        unique_bodies = {inner.strip() for _, inner, _, _ in blocks if inner.strip()}
        if len(unique_bodies) > 1:
            # 先尝试旧版 Markdown 文件小节（多文件、每块都有路径标题）
            sections = _extract_markdown_sections(stripped)
            if sections and len(sections) >= len(blocks):
                section_decl = _declaration_info_from_paths(
                    [item["path"] for item in sections], source="markdown_sections")
                parse = _parse_record(text, mode="markdown_file_sections", files=sections,
                                      repairs=[{"type": "markdown_sections_extracted"}],
                                      candidate_count=len(blocks),
                                      extra=_extra_with_decl(section_decl))
                return {"files": sections, "parse": parse}
            # 检查是否都是 JSON 候选
            json_payloads: list[dict[str, Any]] = []
            json_errors: list[json.JSONDecodeError] = []
            for _, inner, _, _ in blocks:
                try:
                    found, err = _parse_json_candidate(inner, expected_path)
                except _DuplicateJSONKeyError as dup:
                    _raise_parse(
                        text,
                        f"模型回复代码块 JSON 存在重复字段（{', '.join(dup.duplicate_fields)}），存在歧义，拒绝解析。",
                        code="duplicate_json_key",
                        details=_duplicate_parse_details(dup, "fenced_json"),
                        candidate_count=len(blocks))
                if found is not None:
                    json_payloads.append(found)
                elif err is not None:
                    json_errors.append(err)
            if len(json_payloads) > 1:
                unique_payloads = {json.dumps(item, ensure_ascii=False, sort_keys=True) for item in json_payloads}
                if len(unique_payloads) > 1:
                    _raise_parse(text, "回复包含多个不同候选代码块/JSON 块，存在歧义，拒绝解析。",
                                 code="ambiguous_multiple_json_candidates",
                                 details={"candidate_count": len(json_payloads)},
                                 candidate_count=len(blocks), json_error=None)
            else:
                _raise_parse(text, "回复包含多个不同候选代码块，存在歧义，拒绝解析。",
                             code="ambiguous_multiple_code_blocks",
                             details={"block_count": len(blocks), "unique_blocks": len(unique_bodies)},
                             candidate_count=len(blocks), json_error=None)
            if json_payloads:
                blocks = []  # 交由下方 JSON 候选统一处理

    # 2b) 围栏 JSON 候选
    fence_json_candidates: list[dict[str, Any]] = []
    fence_json_errors: list[json.JSONDecodeError] = []
    for lang, inner, _, _ in blocks:
        try:
            found, err = _parse_json_candidate(inner, expected_path)
        except _DuplicateJSONKeyError as dup:
            _raise_parse(
                text,
                f"Markdown 围栏 JSON 存在重复字段（{', '.join(dup.duplicate_fields)}），存在歧义，拒绝解析。",
                code="duplicate_json_key",
                details=_duplicate_parse_details(dup, "fenced_json"),
                candidate_count=len(blocks))
        if found is not None:
            fence_json_candidates.append(found)
        elif err is not None:
            fence_json_errors.append(err)
    if len(fence_json_candidates) > 1:
        unique_payloads = {json.dumps(item, ensure_ascii=False, sort_keys=True) for item in fence_json_candidates}
        if len(unique_payloads) > 1:
            _raise_parse(text, "多个 Markdown 围栏给出不同 JSON 内容，存在歧义，拒绝解析。",
                         code="ambiguous_multiple_json_candidates", candidate_count=len(blocks),
                         json_error=None)
        fence_json_candidates = fence_json_candidates[:1]
    if fence_json_candidates:
        found = fence_json_candidates[0]
        repairs.append({"type": "markdown_fence_removed", "block_count": len(blocks)})
        repairs.append({"type": "fenced_json_extracted"})
        if found["kind"] == "lines_json":
            if not expected_path:
                _raise_parse(text, "行数组协议仅允许在独立单目标模式使用。", code="invalid_schema")
            content = "\n".join(found["lines"])
            if not content.endswith("\n"):
                content += "\n"
            declared_paths = list((decl_info or {}).get("declared_paths") or [])
            out_path = declared_paths[0] if declared_paths else validate_test_path(
                expected_path, allowed_test_dirs or ["tests"])
            files = [{"path": out_path, "content": content}]
            extra = _extra_with_decl(decl_info, {"expected_path": expected_path})
            parse = _parse_record(text, mode="single_target_lines", files=files, repairs=repairs,
                                  warnings=warnings, candidate_count=len(blocks), extra=extra)
            return {"files": files, "parse": parse}
        files = found["payload"].get("files")
        if not isinstance(files, list) or not files:
            _raise_parse(text, "回复必须包含非空 files 数组。", code="invalid_schema", json_error=None)
        _check_json_declarations(text, files, decl_info, candidate_count=len(blocks))
        json_decl = _combined_json_declaration_info(decl_info, files)
        parse = _parse_record(text, mode="fenced_json", files=files, repairs=repairs,
                              warnings=warnings, candidate_count=len(blocks),
                              extra=_extra_with_decl(json_decl))
        return {"files": files, "parse": parse}

    # 3) 围栏外 JSON 片段（支持无围栏，或仅有显式声明头 + JSON 正文）
    probe_error: json.JSONDecodeError | None = whole_error
    json_fragment_source = stripped
    if not blocks and raw_source_body is not None:
        candidate_body = raw_source_body.strip()
        if candidate_body.startswith(("{", "[")):
            json_fragment_source = candidate_body
    if (not blocks and json_fragment_source.startswith("{")
            and json_fragment_source.endswith("}")) or (
            not blocks and json_fragment_source.startswith("[")
            and json_fragment_source.endswith("]")):
        try:
            found, err = _parse_json_candidate(json_fragment_source, expected_path)
        except _DuplicateJSONKeyError as dup:
            _raise_parse(
                text,
                f"模型回复 JSON 存在重复字段（{', '.join(dup.duplicate_fields)}），存在歧义，拒绝解析。",
                code="duplicate_json_key",
                details=_duplicate_parse_details(dup, "standard_json"),
                candidate_count=0)
        if found is not None:
            if found["kind"] == "files_json":
                files = found["payload"].get("files")
                if not isinstance(files, list) or not files:
                    _raise_parse(text, "回复必须包含非空 files 数组。", code="invalid_schema")
                _check_json_declarations(text, files, decl_info, candidate_count=0)
                json_decl = _combined_json_declaration_info(decl_info, files)
                parse = _parse_record(text, mode="standard_json", files=files,
                                      extra=_extra_with_decl(json_decl))
                return {"files": files, "parse": parse}
            if found["kind"] == "lines_json":
                if not expected_path:
                    _raise_parse(text, "行数组协议仅允许在独立单目标模式使用。", code="invalid_schema")
                content = "\n".join(found["lines"])
                if not content.endswith("\n"):
                    content += "\n"
                if not content.strip():
                    _raise_parse(text, "行数组内容为空。", code="invalid_schema")
                declared_paths = list((decl_info or {}).get("declared_paths") or [])
                out_path = declared_paths[0] if declared_paths else validate_test_path(
                    expected_path, allowed_test_dirs or ["tests"])
                files = [{"path": out_path, "content": content}]
                extra = _extra_with_decl(decl_info, {"expected_path": expected_path})
                parse = _parse_record(text, mode="single_target_lines", files=files,
                                      repairs=[{"type": "structured_lines_joined"}],
                                      extra=extra)
                return {"files": files, "parse": parse}
        if err is not None:
            probe_error = err

    # 4) 严格受限 triple-quoted JSON 恢复（仅完整围栏或纯对象，外围只能空白）
    recovery_inner = None
    outer_span_ok = False
    if len(blocks) == 1:
        _, inner, start, end = blocks[0]
        outside_for_recovery = _outside_fence_text(stripped, blocks)
        outside_nonblank = [line for line in outside_for_recovery.splitlines() if line.strip()]
        outside_only_declarations = all(
            _parse_declaration_line(line, labels_only=False, source_context=False) is not None
            for line in outside_nonblank
        )
        if (not stripped[:start].strip() and not stripped[end:].strip()) or outside_only_declarations:
            recovery_inner = inner.strip("\r\n")
            outer_span_ok = True
    elif not blocks and stripped.startswith("{") and stripped.endswith("}"):
        recovery_inner = stripped
        outer_span_ok = True
    if recovery_inner is not None and outer_span_ok and '"""' in recovery_inner:
        try:
            recovered = _parse_triple_quoted_envelope(recovery_inner)
        except ModelOutputParseError as exc:
            if exc.code in {"ambiguous_triple_quote_boundary", "invalid_schema", "duplicate_json_key"}:
                details = dict(exc.details or {})
                details.setdefault("parse_stage", "triple_quoted_json_recovery")
                _raise_parse(text, str(exc), code=exc.code, details=details,
                             repairs=repairs, candidate_count=len(blocks))
            # 不是受限 triple-quote 信封；继续按普通 JSON/源码规则拒绝或识别
        else:
            files = recovered["files"]
            _check_json_declarations(text, files, decl_info, candidate_count=len(blocks))
            repairs = []
            if blocks:
                repairs.append({"type": "markdown_fence_removed", "block_count": len(blocks)})
            repairs.extend(recovered["repairs"])
            # 恢复是否最终被接受由后续目标/路径/冲突校验决定；这里保留完整恢复文件清单供审计。
            json_decl = _combined_json_declaration_info(decl_info, files)
            parse = _parse_record(text, mode="triple_quoted_json_recovery", files=files,
                                  repairs=repairs, warnings=warnings, recovered=True,
                                  candidate_count=max(1, len(blocks)),
                                  extra=_extra_with_decl(json_decl))
            return {"files": files, "parse": parse}

    # 5) 独立单目标：Markdown 源码围栏 / 原始源码
    declared_paths = list((decl_info or {}).get("declared_paths") or [])
    if expected_path or (not blocks and declared_paths) or (len(blocks) == 1 and declared_paths):
        if expected_path:
            target_path = validate_test_path(expected_path, allowed_test_dirs or ["tests"])
        else:
            # 没有平台期望路径时仍返回显式声明路径，由统一 validate_files_for_target 校验权限
            target_path = declared_paths[0]
        if len(blocks) == 1:
            lang, inner, _, _ = blocks[0]
            if not inner.strip():
                _raise_parse(text, "Markdown 代码块内容为空。", code="empty_response")
            if looks_like_source(inner, target_path):
                content = inner.rstrip("\n") + "\n"
                out_path = declared_paths[0] if declared_paths else target_path
                files = [{"path": out_path, "content": content}]
                extra = _extra_with_decl(
                    decl_info,
                    {"expected_path": target_path} if declared_paths else None)
                parse = _parse_record(
                    text, mode=("single_target_code_fence_declared" if declared_paths
                                else "single_target_code_fence"),
                    files=files,
                    repairs=[{"type": "markdown_fence_removed", "language": lang}],
                    warnings=warnings, candidate_count=1, extra=extra)
                return {"files": files, "parse": parse}
            _raise_parse(text, "Markdown 代码块内容不像可执行测试源码，拒绝作为单文件输出。",
                         code="invalid_or_ambiguous", candidate_count=1, json_error=None)
        if not blocks and whole_obj is None and not (stripped.startswith(("{", "["))):
            body_for_source = (raw_source_body if raw_source_body is not None else stripped).strip()
            if body_for_source and looks_like_source(body_for_source, target_path):
                content = body_for_source + "\n"
                out_path = declared_paths[0] if declared_paths else target_path
                files = [{"path": out_path, "content": content}]
                extra = _extra_with_decl(
                    decl_info,
                    {"expected_path": target_path} if declared_paths else None)
                parse = _parse_record(
                    text, mode=("single_target_source_declared" if declared_paths
                                else "single_target_source"),
                    files=files, warnings=warnings, extra=extra)
                return {"files": files, "parse": parse}

    # 6) 旧版 Markdown 文件小节兜底（多文件兼容）
    sections = _extract_markdown_sections(stripped)
    if sections:
        section_decl = _declaration_info_from_paths(
            [item["path"] for item in sections], source="markdown_sections")
        parse = _parse_record(text, mode="markdown_file_sections", files=sections,
                              repairs=[{"type": "markdown_sections_extracted"}],
                              candidate_count=len(blocks),
                              extra=_extra_with_decl(section_decl))
        return {"files": sections, "parse": parse}

    # 7) 明确拒绝并保留可审计信息
    details: dict[str, Any] = {}
    code = "invalid_json"
    message = "模型回复不是有效的 files JSON/源码输出"
    json_err: Exception | None = None
    looks_json_like = stripped.startswith(("{", "["))
    if fence_json_errors:
        err = fence_json_errors[0]
        details.update({"line": err.lineno, "column": err.colno, "position": err.pos,
                        "json_message": err.msg})
        code = "truncated_json" if ("Unterminated" in err.msg or err.pos >= max(0, len(err.doc) - 2)) else "invalid_json"
        message = f"模型回复代码块 JSON 解析失败：{err.msg}（第 {err.lineno} 行第 {err.colno} 列）"
        json_err = err
    elif whole_error is not None and looks_json_like:
        details.update({"line": whole_error.lineno, "column": whole_error.colno,
                        "position": whole_error.pos, "json_message": whole_error.msg})
        code = "truncated_json" if ("Unterminated" in whole_error.msg
                                     or whole_error.pos >= max(0, len(stripped) - 2)) else "invalid_json"
        message = f"模型回复 JSON 解析失败：{whole_error.msg}（第 {whole_error.lineno} 行第 {whole_error.colno} 列）"
        json_err = whole_error
    elif expected_path:
        code = "invalid_or_ambiguous"
        message = "回复既不是合法 JSON files/行数组，也不是清晰安全的单文件测试源码"
    elif whole_error is None:
        code = "invalid_or_ambiguous"
        message = "回复既不是合法 files JSON，也不是可解析的 Markdown 文件小节"
    else:
        code = "invalid_or_ambiguous"
        message = "回复既不是合法 files JSON，也不是可解析的 Markdown 文件小节"
    if decl_info and str(decl_info.get("declaration_state") or NO_DECLARATION) != NO_DECLARATION:
        details.update(_declaration_details(decl_info))
    _raise_parse(text, message, code=code, details=details, candidate_count=len(blocks),
                 json_error=json_err)


# ---------------------------------------------------------------------------
# 目标/路径/冲突校验
# ---------------------------------------------------------------------------

def _path_parts(path: str) -> list[str]:
    return [part.casefold() for part in path.split("/")]


def _is_prefix_path(parent: str, child: str) -> bool:
    p_parts, c_parts = _path_parts(parent), _path_parts(child)
    return len(c_parts) > len(p_parts) and c_parts[:len(p_parts)] == p_parts


def _target_stem_tokens(target: str) -> list[str]:
    if not target:
        return []
    base = PurePosixPath(str(target).replace("\\", "/")).stem
    tokens = [re.sub(r"[^A-Za-z0-9]+", "", base).casefold()]
    return [tok for tok in dict.fromkeys(tokens) if len(tok) >= 2]


def validate_files_for_target(
    files: Iterable[Mapping[str, Any]], *, test_dirs: Any = "tests",
    expected_path: str | None = None, target: str = "",
    existing_files: Iterable[str] | None = None, existing_dirs: Iterable[str] | None = None,
    other_allowed_paths: Mapping[str, str] | None = None,
    allowed_paths: Iterable[str] | None = None,
    strict_expected: bool = True, allow_legacy_path_stem: bool = False,
) -> list[dict[str, Any]]:
    """校验文件 schema、路径越界/冲突、目标归属与已有文件冲突。

    v3.3.3：单目标/平台允许集合默认严格匹配（strict_expected=True,
    allow_legacy_path_stem=False）；旧 JSON 结构兼容但不再允许模型自行决定路径。
    """
    items = list(files or [])
    if not items:
        raise ModelOutputValidationError("没有可校验的测试文件（files 为空）。", code="empty_files")
    expected_norm = validate_test_path(expected_path, test_dirs) if expected_path else None
    normalized_allowed: list[str] = []
    for allowed in allowed_paths or []:
        value = validate_test_path(allowed, test_dirs)
        if value not in normalized_allowed:
            normalized_allowed.append(value)
    allowed_set = set(normalized_allowed)
    allowed_case = {value.casefold(): value for value in normalized_allowed}
    existing_f = {str(p).replace("\\", "/").strip("/").casefold() for p in (existing_files or []) if str(p)}
    existing_d = {str(p).replace("\\", "/").strip("/").casefold() for p in (existing_dirs or []) if str(p)}
    other_map = {str(k): str(v) for k, v in (other_allowed_paths or {}).items()}
    other_keys = {validate_test_path(k, test_dirs).casefold(): v for k, v in other_map.items()}
    target_tokens = _target_stem_tokens(target)
    failures: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []

    def fail(code: str, message: str, **details: Any) -> None:
        failures.append({"code": code, "message": message, **details})

    for index, item in enumerate(items):
        if not isinstance(item, Mapping) or set(item) != {"path", "content"}:
            fail("invalid_schema", "每个文件必须且只能包含 path 和 content 字段。", index=index)
            continue
        raw_path, content = item.get("path"), item.get("content")
        if not isinstance(content, str) or not content.strip():
            fail("empty_content", "测试文件内容为空。", index=index, path=str(raw_path or ""))
            continue
        try:
            rel = validate_test_path(raw_path, test_dirs)
        except ModelOutputValidationError as exc:
            fail(exc.code, str(exc), index=index, path=str(raw_path or ""))
            continue
        normalized.append({"path": rel, "content": content, "index": index})

    if failures:
        first = failures[0]
        raise ModelOutputValidationError(first["message"], code=first["code"],
                                         details={"failures": failures, "files": items},
                                         failures=failures)

    # 重复 / 大小写冲突 / 文件-目录前缀冲突
    seen: dict[str, str] = {}
    for item in normalized:
        key = item["path"].casefold()
        if key in seen:
            code = "case_conflict" if seen[key] != item["path"] else "duplicate_path"
            raise ModelOutputValidationError(
                f"测试文件路径重复或仅大小写不同：{seen[key]} / {item['path']}",
                code=code, details={"paths": [seen[key], item["path"]]})
        seen[key] = item["path"]
    keys = list(seen)
    for key in keys:
        for other in keys:
            if key != other and _is_prefix_path(key, other):
                raise ModelOutputValidationError(
                    f"测试文件路径与目录冲突：{key} 与 {other}", code="path_conflict",
                    details={"paths": [key, other]})

    # 已有项目文件/目录冲突（大小写无关）
    for item in normalized:
        key = item["path"].casefold()
        parts = key.split("/")
        for idx in range(1, len(parts)):
            parent = "/".join(parts[:idx])
            if parent in existing_f:
                raise ModelOutputValidationError(
                    f"测试路径父路径已是已有文件，不能覆盖或改为目录：{item['path']}",
                    code="existing_file_conflict",
                    details={"path": item["path"], "existing_parent": parent})
        if key in existing_f:
            raise ModelOutputValidationError(
                f"目标路径已存在同名文件，禁止静默覆盖：{item['path']}",
                code="existing_file_conflict", details={"path": item["path"]})
        if key in existing_d:
            raise ModelOutputValidationError(
                f"目标路径已存在同名目录，不能覆盖：{item['path']}",
                code="existing_file_conflict", details={"path": item["path"]})
        for existing in existing_f:
            if _is_prefix_path(key, existing):
                raise ModelOutputValidationError(
                    f"测试路径与已有文件目录冲突：{item['path']}（已有 {existing}）",
                    code="existing_file_conflict",
                    details={"path": item["path"], "existing_child": existing})
        for existing in existing_d:
            if _is_prefix_path(key, existing):
                raise ModelOutputValidationError(
                    f"测试目标路径将覆盖已有目录（子路径 {existing}）：{item['path']}",
                    code="existing_file_conflict",
                    details={"path": item["path"], "existing_dir": existing})

    # 单目标：数量、其他目标路径与平台允许路径
    if expected_norm is not None:
        if len(normalized) != 1:
            raise ModelOutputValidationError(
                f"独立单目标请求只允许生成一个测试文件（实际 {len(normalized)} 个），拒绝静默丢弃："
                + "、".join(item["path"] for item in normalized),
                code="multi_file_for_single_target",
                details={"expected_path": expected_norm,
                         "paths": [item["path"] for item in normalized]})
        item = normalized[0]
        path = item["path"]
        key = path.casefold()
        if key in other_keys:
            raise ModelOutputValidationError(
                f"请求包含属于其他目标的测试输出路径：{path}（属于 {other_keys[key]}），拒绝且不覆盖。",
                code="cross_target_file",
                details={"path": path, "expected_path": expected_norm,
                         "other_target": other_keys[key]})
        if path == expected_norm:
            item["path_source"] = "platform_allowed"
        else:
            base_key = PurePosixPath(path).name.casefold()
            other_targets_stems: list[tuple[str, str]] = []
            for other_path, other_target in other_keys.items():
                for tok in _target_stem_tokens(other_target):
                    if tok and tok not in target_tokens:
                        other_targets_stems.append((tok, other_target))
            matched_other = next((other for tok, other in other_targets_stems if tok in base_key), "")
            if matched_other:
                raise ModelOutputValidationError(
                    f"模型声明路径疑似属于其他目标（{matched_other}）：{path}；拒绝跨目标文件。",
                    code="cross_target_file",
                    details={"path": path, "expected_path": expected_norm,
                             "other_target": matched_other, "target": target})
            if strict_expected or not allow_legacy_path_stem:
                case_hint = ("（仅大小写不同，Windows/Linux 路径别名一律拒绝）"
                             if key == expected_norm.casefold() else "")
                raise ModelOutputValidationError(
                    f"模型声明路径不在平台允许范围内：{path}（允许 {expected_norm}）{case_hint}",
                    code="unexpected_output_path",
                    details={"path": path, "expected_path": expected_norm, "target": target,
                             "case_mismatch": key == expected_norm.casefold()})
            # 仅当调用者显式启用旧宽松模式时才接受（默认关闭；独立入口不启用）
            item["path_source"] = "legacy_model_declared_validated"
    elif normalized_allowed:
        # 多请求组合保存：任何文件都必须精确属于平台允许集合，禁止模型自定路径
        for item in normalized:
            path = item["path"]
            key = path.casefold()
            if path in allowed_set:
                item["path_source"] = "platform_allowed"
                continue
            if key in other_keys:
                raise ModelOutputValidationError(
                    f"请求包含属于其他目标的测试输出路径：{path}（属于 {other_keys[key]}），拒绝且不覆盖。",
                    code="cross_target_file",
                    details={"path": path, "allowed_paths": normalized_allowed,
                             "other_target": other_keys[key]})
            if key in allowed_case:
                raise ModelOutputValidationError(
                    f"模型声明路径仅大小写与平台允许路径不同：{path}（允许 {allowed_case[key]}）；拒绝。",
                    code="unexpected_output_path",
                    details={"path": path, "allowed_paths": normalized_allowed,
                             "case_mismatch": True})
            raise ModelOutputValidationError(
                f"模型声明路径不在平台允许输出路径集合内：{path}（允许：{'、'.join(normalized_allowed)}）",
                code="unexpected_output_path",
                details={"path": path, "allowed_paths": normalized_allowed, "target": target})
    else:
        for item in normalized:
            item["path_source"] = "model_declared_validated"

    for item in normalized:
        item.pop("index", None)
    return normalized


# ---------------------------------------------------------------------------
# Prompt 单目标隔离
# ---------------------------------------------------------------------------

def _target_aliases(target: str, output_path: str = "") -> list[str]:
    text = str(target or "").strip().replace("\\", "/")
    if not text:
        return []
    path = PurePosixPath(text)
    aliases = {text, text.casefold()}
    without_suffix = path.with_suffix("").as_posix()
    aliases.update({without_suffix, without_suffix.casefold()})
    dotted = without_suffix.replace("/", ".")
    aliases.update({dotted, dotted.casefold()})
    stem = path.stem
    if len(stem) >= 3:
        aliases.update({stem, stem.casefold()})
    if output_path:
        op = str(output_path).replace("\\", "/")
        aliases.update({op, op.casefold(), PurePosixPath(op).name, PurePosixPath(op).name.casefold()})
    return sorted({a for a in aliases if a}, key=len, reverse=True)


def _filter_clauses(line: str, forbidden: list[str]) -> str:
    if not any(token and token in line.casefold() for token in forbidden):
        return line
    clauses = re.split(r"(?<=[；;。])", line)
    kept = []
    for clause in clauses:
        low = clause.casefold()
        if any(token and token in low for token in forbidden):
            continue
        if clause.strip():
            kept.append(clause.strip())
    return " ".join(kept)


def scope_text_for_target(text: Any, current_target: str, other_targets: Iterable[str] = (),
                          allowed_paths: Mapping[str, str] | None = None,
                          current_allowed_path: str = "") -> str:
    """从需求/补充说明中移除其他目标及其输出路径，保持当前目标与通用条款。"""
    source = str(text or "")
    if not source:
        return ""
    allowed_paths = dict(allowed_paths or {})
    current_aliases = set(a.casefold() for a in _target_aliases(
        current_target, allowed_paths.get(current_target, current_allowed_path)))
    other_aliases: set[str] = set()
    for other in other_targets:
        if not other or other == current_target:
            continue
        output_path = allowed_paths.get(other, "")
        for alias in _target_aliases(other, output_path):
            if alias.casefold() not in current_aliases:
                other_aliases.add(alias.casefold())
    forbidden = sorted(other_aliases, key=len, reverse=True)
    if not forbidden:
        return source
    result_lines: list[str] = []
    skip_block = False
    heading_re = re.compile(r"^\s*(?:\d+[\).、]|#{1,6}\s)")
    bullet_re = re.compile(r"^\s*[-*+]\s+")
    for line in source.splitlines():
        low = line.casefold()
        has_other = any(tok in low for tok in forbidden)
        has_current = any(tok in low for tok in current_aliases)
        if heading_re.match(line):
            if has_other and not has_current:
                skip_block = True
                continue
            skip_block = False
            filtered = _filter_clauses(line, forbidden)
            if filtered.strip():
                result_lines.append(filtered)
            continue
        if bullet_re.match(line) and skip_block:
            continue
        if bullet_re.match(line) and has_other and not has_current:
            continue
        if not bullet_re.match(line) and line.strip() and skip_block:
            # 非项目符号正文视为通用说明（例如“测试需覆盖正常值…”），重置跳过状态后过滤
            skip_block = False
        if not line.strip():
            result_lines.append(line)
            continue
        filtered = _filter_clauses(line, forbidden)
        if filtered.strip() and not any(tok in filtered.casefold() for tok in forbidden):
            result_lines.append(filtered)
    return "\n".join(result_lines)


def prompt_forbidden_leaks(prompt: str, current_target: str, other_targets: Iterable[str] = (),
                           allowed_paths: Mapping[str, str] | None = None) -> list[str]:
    """检查单目标 Prompt 是否仍包含其他目标或其输出路径（用于回归审计）。"""
    low = str(prompt or "").casefold()
    allowed_paths = dict(allowed_paths or {})
    current_aliases = set(a.casefold() for a in _target_aliases(
        current_target, allowed_paths.get(current_target, "")))
    leaks: list[str] = []
    for other in other_targets:
        if not other or other == current_target:
            continue
        for alias in _target_aliases(other, allowed_paths.get(other, "")):
            if alias.casefold() in current_aliases:
                continue
            if alias.casefold() in low and alias not in leaks:
                leaks.append(alias)
    return leaks
