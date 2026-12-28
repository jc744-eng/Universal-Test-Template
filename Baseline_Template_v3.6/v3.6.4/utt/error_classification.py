"""v3.5.0 测试执行错误分类（模板/网站共享，纯离线）。

把测试阶段日志、退出码、JUnit/文本计数统一归类，用于：
- 区分编译/语法失败、测试发现失败、运行错误、断言失败、超时与基础设施故障；
- 提取可确定性修复的根因（例如 7 个 NameError 缺失 import）；
- 驱动有限自动修复并在报告中保留原始分类与建议。

基础设施故障（缺命令、解释器/环境损坏、权限、磁盘）绝不归类为模型能力失败。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = "3.5.0"

INFRA_PATTERNS = [
    r"command not found", r"is not recognized as an internal or external command",
    r"No such file or directory: '(?:python|pytest|node|npm|mvn|java|go|cargo|dotnet)",
    r"\[WinError 2\]", r"\[Errno 2\].*(?:python|pytest|node|npm|mvn|java|go|cargo|dotnet)",
    r"PermissionError", r"Permission denied", r"No space left on device", r"Disk full",
    r"ModuleNotFoundError: No module named '(?:pytest|coverage|_pytest)'",
    r"No module named pytest", r"dlopen|dll load failed", r"OutOfMemoryError.*(?:JVM|Metaspace)",
    r"could not create work tree|unable to lock", r"failed to spawn",
]

CATEGORY_LABELS = {
    "passed": "测试全部通过",
    "assertion_failure": "断言失败",
    "name_error": "名称未定义（NameError）",
    "import_error": "导入失败（ImportError/ModuleNotFoundError）",
    "attribute_error": "属性/方法错误（AttributeError）",
    "runtime_error": "运行错误",
    "syntax_error": "语法错误",
    "compile_error": "编译失败",
    "collection_error": "测试收集失败",
    "no_tests_collected": "未发现测试用例",
    "timeout": "测试执行超时/资源限制",
    "infrastructure_error": "基础设施或环境故障（非模型能力失败）",
    "cancelled": "执行已取消",
    "skipped": "阶段被跳过",
    "unknown_failure": "未知失败",
}

_CODE_TO_CATEGORY = {
    "NameError": "name_error",
    "ModuleNotFoundError": "import_error",
    "ImportError": "import_error",
    "AttributeError": "attribute_error",
    "SyntaxError": "syntax_error",
    "IndentationError": "syntax_error",
    "TabError": "syntax_error",
    "AssertionError": "assertion_failure",
    "pytest.fail.Exception": "assertion_failure",
}


def _normalize_counts(test_counts: Any) -> dict[str, Any] | None:
    if not isinstance(test_counts, Mapping):
        return None
    out: dict[str, Any] = {}
    for key in ("total", "passed", "failed", "errors", "skipped"):
        value = test_counts.get(key)
        if type(value) is int and value >= 0:
            out[key] = value
    if "total" not in out:
        if any(k in out for k in ("passed", "failed", "errors", "skipped")):
            out["total"] = sum(out.get(k, 0) for k in ("passed", "failed", "errors", "skipped"))
        else:
            return None
    for key in ("passed", "failed", "errors", "skipped"):
        out.setdefault(key, 0)
    return out


def _parse_pytest_summary(log: str) -> dict[str, Any] | None:
    """从 pytest 结尾汇总行读取计数；只接受可识别且不矛盾的汇总。"""
    lines = [ln.strip() for ln in log.splitlines() if ln.strip()]
    for line in reversed(lines[-8:]):
        m = re.search(r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed|deselected|warning|warnings)", line)
        if not m:
            continue
        if not re.search(r"\bin\s+[\d.]+s\b|\bin\s+[\d.]+m\b", line) and "==" not in line and "===" not in line:
            continue
        counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
        for num, word in re.findall(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)", line):
            n = int(num)
            if word == "passed":
                counts["passed"] += n
            elif word == "failed":
                counts["failed"] += n
            elif word in {"error", "errors"}:
                counts["errors"] += n
            elif word == "skipped":
                counts["skipped"] += n
            elif word == "xfailed":
                counts["skipped"] += n
        counts["total"] = counts["passed"] + counts["failed"] + counts["errors"] + counts["skipped"]
        return counts
    return None


def _parse_junit_like_counts(log: str) -> dict[str, Any] | None:
    # Maven / Gradle 汇总：Tests run: 7, Failures: 0, Errors: 0, Skipped: 0
    totals = {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    found = False
    for m in re.finditer(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)", log):
        found = True
        total, fail, err, skip = map(int, m.groups())
        totals["total"] += total
        totals["failed"] += fail
        totals["errors"] += err
        totals["skipped"] += skip
    if found:
        totals["passed"] = max(0, totals["total"] - totals["failed"] - totals["errors"] - totals["skipped"])
        return totals
    # Jest/Vitest: Tests: 2 failed, 5 passed, 7 total
    for m in re.finditer(r"Tests:\s+(?:(\d+)\s+failed,\s*)?(?:(\d+)\s+skipped,\s*)?(?:(\d+)\s+passed,\s*)?(\d+)\s+total", log):
        failed, skipped, passed, total = (int(x or 0) for x in m.groups())
        return {"total": total, "passed": passed, "failed": failed, "errors": 0, "skipped": skipped}
    # Go: --- FAIL / --- PASS lines
    go_pass = len(re.findall(r"(?m)^\s*--- PASS:", log))
    go_fail = len(re.findall(r"(?m)^\s*--- FAIL:", log))
    go_skip = len(re.findall(r"(?m)^\s*--- SKIP:", log))
    if go_pass or go_fail:
        return {"total": go_pass + go_fail + go_skip, "passed": go_pass, "failed": go_fail,
                "errors": 0, "skipped": go_skip}
    return None


def _extract_pytest_failures(log: str) -> list[dict[str, Any]]:
    """解析 pytest FAILURES 区块；无区块时退回 short test summary 行。"""
    failures: list[dict[str, Any]] = []
    lines = log.splitlines()
    block_re = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
    idx = 0
    while idx < len(lines):
        m = block_re.match(lines[idx].strip())
        if not m:
            idx += 1
            continue
        name = m.group(1).strip()
        idx += 1
        block: list[str] = []
        while idx < len(lines) and not block_re.match(lines[idx].strip()) and not lines[idx].startswith("====="):
            block.append(lines[idx])
            idx += 1
        exc_type, message, line_no = "", "", None
        for ln in block:
            em = re.match(r"^\s*E\s+([A-Za-z_][\w.]*(?:Error|Exception|Failed|Exit|Interrupt)):\s*(.*)$", ln)
            if em and not exc_type:
                exc_type, message = em.group(1).split(".")[-1], em.group(2).strip()
            if line_no is None:
                lm = re.match(r"^([^\s:]+):(\d+):\s+in\s+", ln.strip())
                if lm:
                    line_no = int(lm.group(2))
        if not exc_type:
            for ln in block:
                if ln.strip().startswith("E "):
                    message = ln.strip()[2:].strip()
                    em2 = re.match(r"([A-Za-z_]\w*):\s*(.*)", message)
                    exc_type = em2.group(1) if em2 else "Error"
                    message = em2.group(2) if em2 else message
                    break
        failures.append({"test": name, "exception": exc_type or "UnknownError", "message": message[:400],
                         "line": line_no})
    if not failures:
        for m in re.finditer(r"(?m)^FAILED\s+([^\s]+?)(?:\s+-\s+([A-Za-z_][\w.]*?)(?::\s*(.*))?)?$", log):
            test, exc, msg = m.group(1), m.group(2) or "", m.group(3) or ""
            failures.append({"test": test, "exception": exc.split(".")[-1] if exc else "Failed",
                             "message": (msg or "")[:400], "line": None})
    return failures


def _extract_collection_errors(log: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    # pytest: "ERROR collecting tests/test_x.py" followed by traceback with ImportError/SyntaxError
    for m in re.finditer(r"(?m)^ERROR collecting\s+(\S+)(.*)$", log):
        tail = log[m.end():m.end() + 2500]
        exc_type, message = "", ""
        em = re.search(r"(?m)^E\s+([A-Za-z_][\w.]*):\s*(.*)$", tail)
        if not em:
            em = re.search(r"(?m)^([A-Za-z_][\w.]*(?:Error|Exception)):\s*(.*)$", tail)
        if em:
            exc_type = em.group(1).split(".")[-1]
            message = em.group(2).strip()
        errors.append({"path": m.group(1).strip(), "exception": exc_type, "message": message[:400]})
    if not errors:
        for m in re.finditer(r"(?m)^ERROR\s+(\S+\.py)\b.*?-\s+([A-Za-z_][\w.]*):\s*(.*)$", log):
            errors.append({"path": m.group(1), "exception": m.group(2).split(".")[-1],
                           "message": m.group(3).strip()[:400]})
    return errors


def _detail_from_exception(exc_type: str, message: str) -> dict[str, Any]:
    detail: dict[str, Any] = {"exception": exc_type, "message": message}
    ne = re.match(r"name '([^']+)' is not defined", message)
    if ne:
        detail["missing_name"] = ne.group(1)
    mn = re.match(r"No module named ['\"]([^'\"]+)['\"]", message)
    if mn:
        detail["missing_module"] = mn.group(1)
    ci = re.match(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([^'\"]+)['\"]", message)
    if ci:
        detail["missing_name"] = ci.group(1)
        detail["missing_module"] = ci.group(2)
    at = re.match(r"'([^']+)' object has no attribute '([^']+)'", message)
    if at:
        detail["object_type"] = at.group(1)
        detail["missing_attribute"] = at.group(2)
    return detail


def classify_execution(*, framework: str = "", exit_code: int | None = None, log_text: str = "",
                       test_counts: Any = None, timed_out: bool = False,
                       command_missing: bool = False, cancelled: bool = False,
                       error: str = "", project_index: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """对一次测试阶段执行结果分类。

    参数均为纯数据；不读取文件、不调用工具。``exit_code is None`` 且未提供日志时返回未知。
    """
    log = str(log_text or "")
    counts = _normalize_counts(test_counts)
    if counts is None:
        counts = _parse_pytest_summary(log) or _parse_junit_like_counts(log)
    diagnostics: list[dict[str, Any]] = []
    subcategories: dict[str, int] = {}

    if cancelled:
        return _result("cancelled", counts, [], {}, True, None, "执行被取消；不计为模型能力失败。",
                       "任务被取消，可重新运行或查看已保留结果。")
    if command_missing or (error and re.search(r"FileNotFoundError|WinError 2|not found|not recognized", error, re.I)):
        return _result("infrastructure_error", counts, [], {}, True, False,
                       "测试命令或可执行文件缺失/无法启动（基础设施问题，不是模型能力失败）。",
                       "检查项目测试框架与本地工具链（pytest/coverage/node/mvn 等）后重试。")
    if timed_out:
        return _result("timeout", counts, [], {"timeout": 1}, False, None,
                       "测试执行超时或触发资源限制；不能直接归因于模型能力失败。",
                       "检查生成测试是否存在死循环/超大输入，或项目自带测试过慢；单独记录为超时类别。")

    infra_hits = [p for p in INFRA_PATTERNS if re.search(p, log, re.IGNORECASE)]
    if infra_hits and not counts:
        return _result("infrastructure_error", counts, [], {}, True, False,
                       f"检测到基础设施/环境故障信号：{infra_hits[0]}（非模型能力失败）。",
                       "修复运行环境（解释器/依赖/权限/磁盘）后重试；不要计为模型失败。")

    collection = _extract_collection_errors(log)
    pytest_summary = _parse_pytest_summary(log)
    if collection:
        exc_types = {str(c.get("exception") or "") for c in collection}
        if exc_types & {"SyntaxError", "IndentationError", "TabError"}:
            primary = "syntax_error"
        elif exc_types & {"ModuleNotFoundError", "ImportError"}:
            primary = "import_error"
        else:
            primary = "collection_error"
        for c in collection:
            d = _detail_from_exception(c.get("exception") or "", c.get("message") or "")
            d["test"] = c.get("path")
            diagnostics.append(d)
            sub = _CODE_TO_CATEGORY.get(c.get("exception") or "", primary)
            subcategories[sub] = subcategories.get(sub, 0) + 1
        missing_names = sorted({d["missing_name"] for d in diagnostics if d.get("missing_name")})
        missing_imports = _resolve_missing_imports(missing_names, project_index)
        return _result(primary, counts, diagnostics, subcategories, False, True,
                       f"测试收集失败（{CATEGORY_LABELS[primary]}）：{len(collection)} 个文件无法导入/解析。",
                       _repair_hint(primary, missing_imports),
                       missing_imports=missing_imports)

    # 编译失败（Maven/Gradle/tsc/javac）
    maven_compile = re.search(r"COMPILATION ERROR|Failed to execute goal .*compiler|error: cannot find symbol|"
                              r"error: ';' expected|TS\d{4}:|error TS\d+", log)
    if maven_compile and not (counts and counts.get("failed")):
        diagnostics.append({"exception": "CompileError", "message": maven_compile.group(0)[:400]})
        return _result("compile_error", counts, diagnostics, {"compile_error": 1}, False, True,
                       "编译失败：生成测试存在语法/类型/依赖符号错误。",
                       "依据编译错误定位生成测试中的符号、导入或类型问题；可尝试有限自动修复。")

    # 收集到 0 个测试
    zero_tests = bool(
        (counts and counts.get("total") == 0 and not collection)
        or re.search(r"collected 0 items|no tests ran|no tests collected|No tests found", log, re.IGNORECASE)
        or (exit_code == 5 and not counts)
    )
    if zero_tests:
        return _result("no_tests_collected", counts or {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0},
                       [], {"no_tests": 1}, False, True,
                       "未发现可执行测试用例（测试命名、目录或框架发现规则不匹配，或生成了空测试）。",
                       "检查测试文件名/函数名/类名是否符合框架发现规则，并确保至少包含有效断言。")

    failures = _extract_pytest_failures(log)
    if not failures and re.search(r"(?m)^\s*<<<\s*(?:FAILURE|ERROR)!", log):
        for m in re.finditer(r"(?m)^([A-Za-z_$][\w$.]*)\s+Time elapsed:.*?<<<\s*(FAILURE|ERROR)!\s*$", log):
            failures.append({"test": m.group(1), "exception": "AssertionError" if m.group(2) == "FAILURE" else "RuntimeError",
                             "message": "", "line": None})
    # JS/Jest 失败行启发式
    if not failures and re.search(r"(?m)^\s*(?:●|✕|✗|×)\s+", log):
        for m in re.finditer(r"(?m)^\s*(?:●|✕|✗|×)\s+(.+)$", log):
            failures.append({"test": m.group(1).strip()[:160], "exception": "", "message": "", "line": None})
        excs = re.findall(r"\b(AssertionError|ReferenceError|TypeError|RangeError|SyntaxError|Error)\b", log)
        for i, item in enumerate(failures):
            item["exception"] = excs[i] if i < len(excs) else (excs[0] if excs else "Error")

    for item in failures:
        exc = str(item.get("exception") or "")
        base_exc = exc.split(".")[-1]
        d = _detail_from_exception(base_exc, str(item.get("message") or ""))
        d["test"] = item.get("test")
        if item.get("line") is not None:
            d["line"] = item.get("line")
        diagnostics.append(d)
        if base_exc in _CODE_TO_CATEGORY:
            sub = _CODE_TO_CATEGORY[base_exc]
        elif base_exc in {"ReferenceError"}:
            sub = "name_error"
        elif base_exc in {"Error", "Failed", "UnknownError", ""}:
            sub = "assertion_failure" if re.search(r"AssertionError|expected|assert|^DID NOT RAISE\b", str(item.get("message") or ""), re.I) else "runtime_error"
        else:
            sub = "runtime_error"
        subcategories[sub] = subcategories.get(sub, 0) + 1

    # counts 补充：有文本计数时以结构化/文本计数为准
    if counts is None:
        n_failed = len(failures)
        if n_failed:
            counts = {"total": n_failed, "passed": 0, "failed": n_failed, "errors": 0, "skipped": 0}
    if counts and counts.get("failed", 0) == 0 and counts.get("errors", 0) == 0 and counts.get("passed", 0) > 0 \
            and (exit_code in (0, None)) and not failures:
        return _result("passed", counts, [], {}, False, False, "测试全部通过。", "")
    if (counts and counts.get("failed", 0) == 0 and counts.get("errors", 0) == 0
            and counts.get("passed", 0) == 0 and counts.get("skipped", 0) > 0
            and (exit_code in (0, None)) and not failures):
        return _result("skipped", counts, [], {"skipped": int(counts.get("skipped") or 0)}, False, False,
                       "测试全部被跳过（skipped），没有形成有效通过证据。",
                       "检查是否新增了 skip/xfail 标记或测试前置条件不满足；全部跳过的套件不计为通过。")

    if not subcategories:
        if exit_code == 0 and counts is None:
            return _result("passed", counts, [], {}, False, False, "测试命令退出码 0。", "")
        if exit_code == 0 and counts and counts.get("passed", 0) > 0:
            return _result("passed", counts, [], {}, False, False, "测试全部通过。", "")
        if exit_code == 0:
            return _result("no_tests_collected", counts or {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0},
                           [], {"no_tests": 1}, False, True,
                           "测试命令退出码 0 但未记录任何通过用例（可能全部跳过或未执行）。",
                           "检查测试收集结果与 skip 标记；不计为通过。")
        return _result("unknown_failure", counts, diagnostics, {"unknown": 1}, False, True,
                       f"测试命令失败（退出码 {exit_code}）但日志中未识别出具体异常。",
                       "查看完整测试日志；可结合静态诊断与有限自动修复重试。")

    # 主类别：若所有失败同一子类则用子类名；优先 name_error > import_error > syntax_error > compile > assertion > runtime
    if len(subcategories) == 1:
        primary = next(iter(subcategories))
    else:
        for preferred in ("name_error", "import_error", "syntax_error", "attribute_error",
                          "assertion_failure", "runtime_error"):
            if preferred in subcategories:
                primary = preferred
                break
        else:
            primary = "unknown_failure"
    missing_names = sorted({d["missing_name"] for d in diagnostics if d.get("missing_name")})
    missing_imports = _resolve_missing_imports(missing_names, project_index)
    total_fail = sum(subcategories.values())
    summary = (f"{CATEGORY_LABELS.get(primary, primary)}：{total_fail} 个失败"
               + (f"（{counts.get('passed')}/{counts.get('total')} 通过）" if counts else ""))
    return _result(primary, counts, diagnostics, subcategories, False, True, summary,
                   _repair_hint(primary, missing_imports), missing_imports=missing_imports)


def _resolve_missing_imports(names: Iterable[str], project_index: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    if not project_index:
        return resolved
    modules = project_index.get("modules") or {}
    symbol_index = project_index.get("symbol_index") or {}
    for name in names:
        owners = list(symbol_index.get(name) or [])
        if len(owners) == 1:
            mod = modules.get(owners[0]) or {}
            resolved.append({"name": name, "module": owners[0], "path": mod.get("path") or "",
                             "unique": True})
        elif len(owners) > 1:
            resolved.append({"name": name, "module": "", "candidates": owners, "unique": False})
    return resolved


def _repair_hint(primary: str, missing_imports: list[dict[str, Any]]) -> str:
    if missing_imports:
        parts = []
        for item in missing_imports:
            if item.get("unique"):
                parts.append(f"from {item['module']} import {item['name']}")
            else:
                parts.append(f"{item['name']}（多个候选模块：{', '.join(item.get('candidates') or [])}）")
        return "可依据项目源码唯一确定的缺失 import：" + "；".join(parts) + "。"
    return {
        "assertion_failure": "断言失败可能来自测试预期或实现差异；自动修复不得擅自修改断言预期值，需人工/模型基于需求判断。",
        "runtime_error": "运行错误需核对生成测试调用的 API 与参数；自动修复不得删除失败测试或弱化断言。",
        "attribute_error": "生成测试调用了不存在的属性/方法；可对照项目源码修正调用或由模型有限修复。",
        "name_error": "存在未定义名称；检查缺失 import 或拼写错误。",
        "import_error": "生成测试导入了不存在的模块/符号；可对照项目模块结构修正导入。",
        "syntax_error": "生成测试存在语法错误；需模型重新生成/有限修复。",
        "collection_error": "测试收集失败；检查导入与文件名。",
        "compile_error": "编译失败；依据编译错误修正符号/导入/类型。",
    }.get(primary, "查看诊断详情。")


def _result(category: str, counts: dict[str, Any] | None, diagnostics: list[dict[str, Any]],
            subcategories: dict[str, int], is_infrastructure: bool, model_attributable: bool | None,
            summary: str, recommendation: str, *, missing_imports: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    repairable = category in {"assertion_failure", "name_error", "import_error", "attribute_error",
                              "runtime_error", "syntax_error", "compile_error", "collection_error",
                              "no_tests_collected", "unknown_failure"}
    return {
        "schema_version": SCHEMA_VERSION,
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, category),
        "subcategories": subcategories,
        "counts": counts,
        "diagnostics": diagnostics,
        "failure_count": len(diagnostics),
        "missing_imports": missing_imports or [],
        "is_infrastructure": bool(is_infrastructure),
        "is_model_attributable": model_attributable,
        "repairable": bool(repairable),
        "summary": summary,
        "recommendation": recommendation,
    }


def classify_from_test_counts(category_override: str | None = None, *, framework: str = "",
                              exit_code: int | None = None, log_text: str = "",
                              test_counts: Any = None) -> dict[str, Any]:
    if category_override:
        pass
    return classify_execution(framework=framework, exit_code=exit_code, log_text=log_text,
                              test_counts=test_counts)
