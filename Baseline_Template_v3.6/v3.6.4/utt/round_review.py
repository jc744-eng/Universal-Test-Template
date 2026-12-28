"""Compare the tests that actually ran. No model calls, no project imports.

A case transition is an observation, never a verdict about the product.
Untrusted/missing detail is distinct from a measured zero. Only the ordinary
test phase is eligible. Baseline, coverage, retry and mutation are separate.
"""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import zipfile
import zlib

from .assertion_hints import native_hints, relaxed_assertion_line, same_call_lines

LIMIT = 12
MAX_TEST_BYTES = 2 * 1024 * 1024
MAX_SUITE_BYTES = 16 * 1024 * 1024
MAX_CASES = 100_000
STATES = ("passed", "failed", "errors", "skipped")
GROUPS = ("still_passed", "regressed", "now_skipped", "missing_passed",
          "missing_other", "recovered", "remaining_failed", "new_failed",
          "new_passed", "new_skipped", "previously_skipped", "skipped_to_failed",
          "skipped_to_passed", "failed_to_skipped")
FAILED = {"failed", "errors"}
PROBLEMS = (OSError, ValueError, TypeError, OverflowError, RecursionError, RuntimeError, KeyError,
            IndexError, AttributeError, zipfile.BadZipFile, EOFError, zlib.error)


def _digest(payload):
    return hashlib.sha256(payload).hexdigest()


def _stable(value):
    return _digest(json.dumps(value, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=True, allow_nan=False).encode())


def _ordinary_file(path):
    return (path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
            and path.resolve() == path.absolute())


def _rel(name):
    if not isinstance(name, str) or not name or any(c in name for c in ("\0", ":", "\\")):
        return False
    p = PurePosixPath(name)
    return bool(p.parts and not p.is_absolute() and ".." not in p.parts and p.as_posix() == name)


def snapshot_identity(archive):
    """Hash names and contents, ignoring archive metadata, order and compression."""
    if not archive:
        return None
    try:
        path = Path(archive)
        if not _ordinary_file(path) or path.stat().st_size > 512 * 1024 ** 2:
            return None
        rows = {}
        budget = 512 * 1024 ** 2
        with zipfile.ZipFile(path) as package:
            if len(package.infolist()) > MAX_CASES:
                return None
            for member in package.infolist():
                if member.is_dir():
                    continue
                name = member.filename
                if (not _rel(name) or name in rows or stat.S_ISLNK(member.external_attr >> 16)
                        or member.file_size > budget):
                    return None
                budget -= member.file_size
                hasher = hashlib.sha256()
                with package.open(member) as stream:
                    while block := stream.read(256 * 1024):
                        hasher.update(block)
                rows[name] = hasher.hexdigest()
        return _stable(rows) if rows else None
    except PROBLEMS:
        return None


def _label(text):
    # Avoid exposing test parameters, absolute paths, URLs, free text or log lines.
    base = re.split(r"[\[(]", str(text), maxsplit=1)[0]
    if re.fullmatch(r"[\w.:-]{1,90}", base) and not re.search(
            r"(?i)(?:sk-|ghp_|token|key=|bearer|[A-Za-z0-9_-]{36})", base):
        return base
    return "用例"


def _shown(key, before, after):
    return {"name": _label(key[-1]), "id": _stable(key)[:12], "before": before, "after": after}


def _cases(summary):
    import project_runner as runner

    if not isinstance(summary, dict) or not isinstance(summary.get("metrics"), dict):
        raise ValueError("missing metrics")
    stage = (summary.get("stages") or {}).get("生成后测试")
    if not isinstance(stage, dict) or type(stage.get("exit_code")) is not int:
        raise ValueError("test did not finish")
    if stage.get("timed_out") or stage.get("timeout") is True or stage.get("cancelled"):
        raise ValueError("incomplete test stage")
    cases = {}
    for name, report in summary["metrics"].items():
        if not isinstance(name, str) or runner.artifact_phase(name) != "test":
            continue
        if not isinstance(report, dict):
            raise ValueError("invalid report")
        integrity = report.get("integrity") or {}
        if (report.get("status") == "无法解析" or report.get("invalid_test_counts") or
                report.get("partial") or report.get("conflicts") or integrity.get("partial") or
                integrity.get("complete") is False or integrity.get("aggregate_only") or
                integrity.get("conflicts")):
            raise ValueError("incomplete report")
        if "test_counts" not in report and "test_cases" not in report:
            continue
        rows, counts = report.get("test_cases"), report.get("test_counts")
        if not isinstance(rows, list) or not isinstance(counts, dict) or report.get("aggregate"):
            raise ValueError("aggregate data only")
        if len(rows) + len(cases) > MAX_CASES:
            raise ValueError("too many cases")
        scope = runner.artifact_module_scope(name, report)
        observed = Counter()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("invalid case")
            case = row.get("name") or row.get("title")
            outcome = runner._test_case_outcome(row.get("outcome"))
            filename = row.get("file") or ""
            classname = row.get("classname") or row.get("class") or ""
            if (outcome not in STATES or not isinstance(case, str) or not case.strip()
                    or case.strip().startswith(("<unnamed:", "<汇总>"))
                    or not isinstance(filename, str) or not isinstance(classname, str)):
                raise ValueError("missing case identity")
            key = (scope, runner.normalize_test_file(filename), classname.strip(), case.strip())
            if key in cases or sum(map(len, key)) > 4096:
                raise ValueError("ambiguous case identity")
            observed[outcome] += 1
            cases[key] = outcome
        for key in STATES:
            if type(counts.get(key)) is not int or counts[key] != observed[key]:
                raise ValueError("contradictory counts")
        # New JUnit adapters store the total beside the four independent
        # counters. Check every available total, without requiring a duplicate.
        for record, field in ((counts, "total"), (counts, "tests"), (report, "tests"),
                              (report, "parsed_testcases")):
            if field in record and (type(record[field]) is not int or record[field] != len(rows)):
                raise ValueError("contradictory totals")
    if not cases or (stage["exit_code"] != 0 and not FAILED.intersection(cases.values())):
        raise ValueError("test stage is inconclusive")
    return cases


def _group(prev, cur):
    if prev is None:
        return "new_failed" if cur in FAILED else "new_" + cur
    if cur is None:
        return "missing_passed" if prev == "passed" else "missing_other"
    if prev == "passed":
        return "regressed" if cur in FAILED else "now_skipped" if cur == "skipped" else "still_passed"
    if prev in FAILED:
        return "recovered" if cur == "passed" else "failed_to_skipped" if cur == "skipped" else "remaining_failed"
    return "skipped_to_failed" if cur in FAILED else "skipped_to_passed" if cur == "passed" else "previously_skipped"


def case_delta(before, after):
    try:
        if any(s.get("test_scope") not in ("all", "generated_only") for s in (before, after)):
            return {"state": "unavailable", "reason": "测试执行范围未核实，无法逐项归因。"}
        if before["test_scope"] != after["test_scope"]:
            return {"state": "unavailable", "reason": "两轮的测试执行范围不同，无法逐项归因。"}
        first, last = _cases(before), _cases(after)
    except PROBLEMS:
        return {"state": "unavailable", "reason": "逐例报告缺失、重复、未完成或计数不一致，无法核对旧用例。"}
    groups = {key: {"count": 0, "examples": []} for key in GROUPS}
    for key in sorted(first.keys() | last.keys()):
        a, b = first.get(key), last.get(key)
        group = groups[_group(a, b)]
        group["count"] += 1
        if len(group["examples"]) < LIMIT:
            group["examples"].append(_shown(key, a, b))
    return {"state": "matched", "before": len(first), "after": len(last),
            "same_outcomes": first == last,
            "before_counts": dict(Counter(first.values())), "after_counts": dict(Counter(last.values())),
            "before_passed": sum(s == "passed" for s in first.values()),
            "after_passed": sum(s == "passed" for s in last.values()), "groups": groups}


# Static findings are prompts for human review. They never change execution counts.
MESSAGES = {
    "constant": "断言只检查常量或固定为真，需要核对是否验证了行为。",
    "self_compare": "断言两侧相同，预期值可能缺少独立依据。",
    "relaxed": "同一表达式由精确判等改为更宽的检查，可能放宽了断言。请按需求核对哪些错误值也能通过。",
    "same_call": "实际值和预期值来自相同的调用。若要验证功能，请对照独立需求或已知样例。若在测试重复性，请确认意图。",
    "empty": "用例没有执行有效操作。",
    "unchecked": "未发现直接断言或显式异常校验，检查是否依赖辅助函数或只做冒烟测试。",
    "unreachable": "测试主体提前返回，后续校验可能未执行。",
    "skip": "存在跳过、忽略或预期失败标记，请核对实际执行。",
    "swallowed": "捕获异常后直接放行，可能吞掉断言错误。",
    "duplicate": "多个用例代码相同，新增名称未必带来新场景。",
    "shadowed": "重复定义了同名测试，前一条可能没有被收集。",
    "syntax": "未能解析测试代码，需要检查语法和运行时版本。",
    "unreadable": "测试稿不完整、过大或无法核实，未完成静态检查。",
    "parent_missing": "无法核实反馈来源的实际执行稿，不能验证旧用例是否保留。",
    "removed": "原有测试声明未对上，请核对删除、改名或收集范围。",
    "changed": "同名用例的代码已变化，请核对输入、断言和测试意图。",
    "support": "原有文件的导入、辅助函数或夹具已变化，可能影响旧测试。",
    "file": "已有测试文件内容变化，无法自动证明原场景仍然保留。",
    "file_removed": "整份原有测试文件不在本轮执行稿中。",
}


def _py_checks(fn):
    for line in same_call_lines(fn):
        yield "same_call", line
    has_check = False
    for item in ast.walk(fn):
        if isinstance(item, ast.Assert):
            has_check = True
            test = item.test
            if (isinstance(test, ast.Constant) and bool(test.value)) or (
                    isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or)
                    and any(isinstance(x, ast.Constant) and bool(x.value) for x in test.values)):
                yield "constant", item.lineno
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.Is)):
                if ast.dump(test.left) == ast.dump(test.comparators[0]):
                    yield "self_compare", item.lineno
                elif isinstance(test.left, ast.Constant) and isinstance(test.comparators[0], ast.Constant):
                    yield "constant", item.lineno
        elif isinstance(item, ast.ExceptHandler):
            name = item.type
            wide = name is None or any(isinstance(x, ast.Name) and x.id in
                ("BaseException", "Exception", "AssertionError") for x in ast.walk(name))
            if wide and all(isinstance(s, (ast.Pass, ast.Continue)) or
                            (isinstance(s, ast.Return) and s.value is None) for s in item.body):
                yield "swallowed", item.lineno
        elif isinstance(item, ast.Attribute) and item.attr in ("skip", "skipif", "skipIf", "skipUnless", "skipTest", "xfail", "expectedFailure"):
            yield "skip", item.lineno
        elif isinstance(item, ast.Call) and isinstance(item.func, ast.Name):
            if item.func.id.startswith(("assert", "check", "verify", "raises", "fail")):
                has_check = True
        elif isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute):
            if item.func.attr.startswith(("assert", "check", "verify", "raises", "warns", "fail")):
                has_check = True
            if item.func.attr in ("assertEqual", "assertIs", "assertAlmostEqual") and len(item.args) >= 2:
                if ast.dump(item.args[0]) == ast.dump(item.args[1]):
                    yield "self_compare", item.lineno
            if item.func.attr == "assertTrue" and item.args and isinstance(item.args[0], ast.Constant) and bool(item.args[0].value):
                yield "constant", item.lineno
    if all(isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
           or (isinstance(s, ast.Return) and s.value is None) for s in fn.body):
        yield "empty", fn.lineno
    elif not has_check:
        yield "unchecked", fn.lineno
    for stmt in fn.body[:-1]:
        if isinstance(stmt, ast.Return):
            yield "unreachable", stmt.lineno
            break


def _python_file(name, raw, record):
    """Return per-test syntax and the shared code that can change all tests."""
    tree = ast.parse(raw)
    tests = {}
    helpers = []
    def visit(nodes, prefix=""):
        for fn in nodes:
            if isinstance(fn, ast.ClassDef):
                helpers.append((fn.name, [ast.dump(v) for v in fn.bases + fn.decorator_list]))
                visit(fn.body, prefix + fn.name + ".")
            elif isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test"):
                key = prefix + fn.name
                if key in tests:
                    record("shadowed", name, key, fn.lineno)
                # Line numbers, unrelated comments and the function's name do not
                # contribute to syntactic duplication. Never run the source.
                fn.name = "_"
                tests[key] = (_digest(ast.dump(fn).encode("utf8")), fn.lineno, fn)
                for kind, line in _py_checks(fn):
                    record(kind, name, key, line)
            else:
                helpers.append((prefix, ast.dump(fn)))
    visit(tree.body)
    return tests, _stable(helpers)


def audit_sources(current, prior=None):
    """An advisory comparison. Only Python supports declaration-level checks."""
    findings, totals = [], Counter()
    before = prior if isinstance(prior, dict) else {}
    current = current if isinstance(current, dict) else {}
    def note(code, file="", test="", line=None):
        totals[code] += 1
        if len(findings) < 40:
            findings.append({"code": code, "file": _label(PurePosixPath(file).name) if file else "",
                             "test": _label(test) if test else "", "line": line, "message": MESSAGES[code]})
    seen = {}
    added = scanned = 0
    if not current:
        note("unreadable")
    for name in sorted(before.keys() - current.keys()):
        note("file_removed", name)
    for name, content in sorted(current.items()):
        previous = before.get(name)
        if not isinstance(content, str) or len(content) > MAX_TEST_BYTES or not _rel(name):
            note("unreadable")
            continue
        suffix = PurePosixPath(name).suffix.lower()
        if suffix != ".py":
            if previous is not None and previous != content:
                note("file", name)
            for kind, line in native_hints(content, suffix):
                note(kind, name, line=line)
            continue
        try:
            tests, helpers = _python_file(name, content, note)
            scanned += 1
            if previous is not None and previous != content:
                prior_tests, old_helpers = _python_file(name, previous, lambda *_: None)
                if old_helpers != helpers:
                    note("support", name)
                for key in sorted(prior_tests.keys() - tests.keys()):
                    note("removed", name, key)
                for key in sorted(prior_tests.keys() & tests.keys()):
                    if prior_tests[key][0] != tests[key][0]:
                        line = relaxed_assertion_line(prior_tests[key][2], tests[key][2])
                        if line is not None:
                            note("relaxed", name, key, line)
                        note("changed", name, key, tests[key][1])
                added += len(tests.keys() - prior_tests.keys())
            elif previous is None:
                added += len(tests)
            for key, (code, line, _) in tests.items():
                if code in seen:
                    note("duplicate", name, key, line)
                seen[code] = (name, key)
        except (SyntaxError, ValueError, RecursionError, TypeError, OverflowError):
            note("syntax", name)
    return {"findings": findings, "counts": dict(totals), "total": sum(totals.values()),
            "added": added, "changed": totals["changed"], "removed": totals["removed"],
            "duplicates": totals["duplicate"], "python_files": scanned, "files": len(current),
            "requires_review": bool(totals), "compared": bool(prior)}


def source_files(folder, hashes):
    """Require an exact, bounded copy. Never use a user's live editable files."""
    if not isinstance(hashes, dict) or not hashes or len(hashes) > 1000:
        return None
    folder = Path(folder)
    result = {}
    limit = MAX_SUITE_BYTES
    try:
        for name, expected in hashes.items():
            if not _rel(name):
                return None
            path = folder / name
            if not _ordinary_file(path) or path.stat().st_size > min(limit, MAX_TEST_BYTES):
                return None
            raw = path.read_bytes()
            if _digest(raw) != expected:
                return None
            result[name] = raw.decode("utf-8-sig")
            limit -= len(raw)
    except PROBLEMS:
        return None
    return result


VERDICTS = {
    "missing": ("原有用例未匹配，不能直接采用", "查看缺失清单，先排除改名、参数化或测试收集范围变化。"),
    "regression": ("原来通过的用例本次失败", "先核对被改动的输入和断言，再查项目代码、环境和重复执行结果。"),
    "skipped": ("原有用例被跳过", "跳过不会消除原有问题。检查过滤条件和跳过标记。"),
    "new_failures": ("新增用例发现失败", "逐条核对需求、输入和预期值。用例失败本身无法证明产品存在缺陷。"),
    "incomparable": ("比较条件有变化", "请先对齐项目快照、测试范围和覆盖分母，再判断优劣。"),
    "unknown": ("证据不足，无法确认本轮差异", "核对实际执行稿、绑定的基准和逐例报告。缺少证据不能当成零失败。"),
    "unchanged": ("已重新执行，测试和主要指标相同", "此次没有观察到提升。可查看反馈是否改变、参数是否发出以及服务端是否确认。"),
    "same_metrics": ("执行稿已变化，主要指标持平", "请比较具体输入、断言和覆盖目标。指标相同的测试也可能验证不同场景。"),
    "moved": ("主要指标持平，覆盖缺口位置有变化", "同时检查新出现的缺口与不再出现的缺口。总数相同无法说明覆盖了相同的代码。"),
    "risk": ("执行稿存在可能掩盖问题的改动", "请核对重复场景、同名改写、断言和跳过条件。全部通过也无法保证原来的检查还有效。"),
    "unverified_generation": ("无法确认生成用例的实际执行结果", "核对测试目录、收集规则和逐例报告。项目自带测试通过不能证明生成用例已经运行。"),
    "still_failing": ("两轮都有未解决的失败", "请逐条核对原失败与本次诊断。原样返回或新增通过用例不能消除失败。"),
    "unskipped_failure": ("上次跳过的用例这次失败", "核对跳过条件、实际输入和断言。此前没有通过记录。"),
    "different_outcome": ("相同执行稿出现不同结果", "核对环境和用例顺序，在可信项目上复测同一稿。单次差异不足以认定测试不稳定。"),
    "changed": ("本轮执行结果有变化", "同时查看新失败、旧用例和覆盖变化，避免只按通过数量判断。"),
}


def _same(a, b):
    return a == b if a and b else None


def _hashes_valid(value):
    return bool(isinstance(value, dict) and value and all(
        _rel(name) and isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)
        for name, sha in value.items()))


def _coverage(score, key):
    covered, total = score.get(key + "_covered"), score.get(key + "_total")
    state = (score.get("metric_states") or {}).get(key + "_coverage")
    if (state not in (None, "measured", "zero") or type(covered) is not int or type(total) is not int
            or not 0 <= covered <= total or total == 0):
        return None
    return [covered, total]


def _generated(score):
    import project_runner as runner
    counts = runner.observed_generated_counts(score)
    if not counts or not counts["total"]:
        return None
    return [counts["passed"], counts["total"]]


def _needs_attribution(score):
    return ("test_count_audit" in score and
            (score.get("metric_states") or {}).get("tests") in ("measured", "zero"))


_RUN_FIELDS = {
    "system": "操作系统", "release": "系统版本", "arch": "运行架构",
    "python": "工作台 Python", "pytest": "工作台 pytest", "coverage": "工作台 coverage",
}
_ARCHES = {"x86_64", "arm64", "armv7l", "x86", "ppc64le", "s390x", "riscv64"}
_VERSION = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}(?:(?:a|b|rc)[0-9]{1,4})?")


def execution_context(settings):
    """Record limited, per-attempt runner facts. Never run project tools or read a host profile."""
    facts = {"schema": 1}
    if sys.platform in ("linux", "win32", "darwin", "freebsd"):
        facts["system"] = sys.platform
    if sys.implementation.name in ("cpython", "pypy"):
        facts["python"] = sys.implementation.name + "-" + ".".join(map(str, sys.version_info[:3]))
    try:
        if sys.platform == "win32":
            release = ".".join(map(str, sys.getwindowsversion()[:3]))
            import sysconfig
            machine = sysconfig.get_platform().removeprefix("win-")
        else:
            kernel = os.uname()
            release, machine = kernel.release.split("-", 1)[0], kernel.machine
        machine = machine.lower()
        machine = {"amd64": "x86_64", "aarch64": "arm64", "win32": "x86"}.get(machine, machine)
        if machine in _ARCHES:
            facts["arch"] = machine
        if _VERSION.fullmatch(release):
            facts["release"] = release
    except PROBLEMS:
        pass
    if settings.get("framework") == "Python / pytest":
        for key in ("pytest", "coverage"):
            if key == "coverage" and not settings.get("coverage_command"):
                continue
            try:
                version = metadata.version(key)
                if _VERSION.fullmatch(version):
                    facts[key] = version
            except (metadata.PackageNotFoundError, *PROBLEMS):
                pass
    return facts


def context_delta(left, right):
    """Compare only bounded facts, preserving observations under drift and withholding unknowns."""
    fields = ["system", "release", "arch", "python"]
    for s in (left, right):
        cfg = s.get("settings") or {}
        if cfg.get("framework") == "Python / pytest":
            fields.append("pytest")
            if cfg.get("coverage_command"):
                fields.append("coverage")

    def validated(summary):
        values = {}
        core = summary.get("template")
        digest = core.get("sha256") if isinstance(core, dict) else None
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            values["core"] = digest
        facts = summary.get("execution_context")
        if not isinstance(facts, dict) or type(facts.get("schema")) is not int or facts["schema"] != 1:
            return values
        for key in fields:
            val = facts.get(key)
            if not isinstance(val, str) or len(val) > 48:
                continue
            if key == "system":
                valid = val in ("linux", "win32", "darwin", "freebsd")
            elif key == "arch":
                valid = val in _ARCHES
            elif key == "python":
                valid = val.startswith(("cpython-", "pypy-")) and _VERSION.fullmatch(val.split("-", 1)[1])
            else:
                valid = _VERSION.fullmatch(val)
            if valid:
                values[key] = val
        return values

    a, b = validated(left), validated(right)
    changed, missing = [], []
    for key in dict.fromkeys(["core", *fields]):
        label = "共享内核摘要" if key == "core" else _RUN_FIELDS[key]
        if key not in a or key not in b:
            missing.append(label)
        elif a[key] != b[key]:
            changed.append(label)
    return {"state": "changed" if changed else "unknown" if missing else "matched",
            "changed": changed, "missing": missing}


def evaluation_identity(summary):
    """Group only like-for-like evaluations. Treatment and generation are separate."""
    if not isinstance(summary, dict):
        return None
    config = summary.get("settings")
    if not isinstance(config, dict) or not config.get("framework") or not config.get("test_command"):
        return None
    if summary.get("test_scope") not in ("generated_only", "all"):
        return None
    required = ["requirements_sha256", "project_content_sha256"]
    if any(not isinstance(summary.get(k), str) or not re.fullmatch("[0-9a-f]{64}", summary[k]) for k in required):
        return None
    if context_delta(summary, summary)["state"] != "matched":
        return None
    controls = ("framework", "test_command", "baseline_command", "coverage_command", "mutation_command",
                "test_dirs", "focus_files", "report_patterns", "run_exclude", "module_roots", "requirements_mode",
                "timeout_seconds", "coverage_timeout_seconds", "mutation_timeout_seconds", "working_directory",
                "phase_timeouts", "dependencies", "source_encoding", "mutation_threads", "mutation_timeout_constant")
    facts = summary["execution_context"]
    try:
        return _stable({"schema": 1, "core": summary["template"]["sha256"],
                        "context": {k: facts.get(k) for k in _RUN_FIELDS},
                        "inputs": {k: summary[k] for k in required}, "scope": summary["test_scope"],
                        "controls": {k: config.get(k) for k in controls}})
    except PROBLEMS:
        return None


def _context_notes(delta):
    differences = ["执行条件不同（" + "、".join(delta["changed"]) + "）"] if delta["changed"] else []
    gaps = ["执行条件未核实（" + "、".join(delta["missing"]) + "）"] if delta["missing"] else []
    return differences, gaps


def _same_digest(left, right, *, allow_empty=False):
    for value in (left, right):
        if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value):
            return None
        if not allow_empty and value == hashlib.sha256(b"").hexdigest():
            return None
    return left == right


def _trial_inputs(old, new):
    """Distinguish a product revision from a different question or unverified input."""
    a, b = old.get("settings") or {}, new.get("settings") or {}
    changes, gaps = [], []
    paired = True
    for key, label in (("project_content_sha256", "项目快照"), ("requirements_sha256", "需求")):
        same = _same_digest(old.get(key), new.get(key), allow_empty=key == "requirements_sha256")
        if same is None:
            paired = False
            gaps.append(label + "未核实")
        elif not same:
            if key == "requirements_sha256":
                paired = False
            changes.append(label + "不同")
    for key, label in (("framework", "测试框架"), ("requirements_mode", "需求模式"), ("test_scope", "执行范围")):
        left, right = (old, new) if key == "test_scope" else (a, b)
        values = (left.get(key), right.get(key))
        if key == "requirements_mode" and values == (None, None):
            continue
        if any(not isinstance(v, str) or not v.strip() or
               (key == "test_scope" and v not in ("all", "generated_only")) for v in values):
            gaps.append(label + "未核实")
            paired = False
        elif values[0] != values[1]:
            changes.append(label + "不同")
            paired = False
    for key, label in (("test_command", "测试命令"), ("test_dirs", "测试目录"),
                       ("run_exclude", "排除范围"), ("module_roots", "模块范围"),
                       ("report_patterns", "报告范围"), ("working_directory", "工作目录")):
        if key == "test_command" and (not a.get(key) or not b.get(key)):
            gaps.append(label + "未核实")
            paired = False
        elif a.get(key) != b.get(key):
            changes.append(label + "不同")
            paired = False
    return changes, gaps, paired


def _scope(before, after):
    old, new = before["summary"], after["summary"]
    a, b = old.get("settings") or {}, new.get("settings") or {}
    changes, gaps, paired = _trial_inputs(old, new)
    input_verdict = "incomparable" if changes else "unknown" if gaps else None
    for key, label in (("coverage_command", "覆盖命令"), ("focus_files", "焦点文件"),
                       ("baseline_command", "原项目基线命令"), ("timeout_seconds", "命令超时"),
                       ("phase_timeouts", "阶段超时"), ("coverage_timeout_seconds", "覆盖超时")):
        if a.get(key) != b.get(key):
            changes.append(label + "不同")
    left, right = before["score"], after["score"]
    for key, label in (("coverage_scope", "覆盖范围"), ("coverage_unit", "行或语句单位")):
        if left.get(key) != right.get(key):
            changes.append(label + "不同")
    return changes, gaps, paired, input_verdict


def _generation_changes(left, right):
    a, b = left.get("settings") or {}, right.get("settings") or {}
    # Label-only for text and identity fields. Never duplicate credentials,
    # prompts or the operator's private project paths in a review.
    fields = (("model", "模型"), ("temperature", "采样温度"), ("max_tokens", "输出上限"),
              ("max_prompt_chars", "提示词长度上限"), ("guidance", "补充指导"),
              ("context_depth", "上下文深度"), ("context_files", "上下文文件"),
              ("target_selection", "模块或函数范围"), ("context_budget_tokens", "上下文预算"),
              ("disable_thinking", "思考模式"), ("model_mode", "推理方式"))
    return [label for key, label in fields if key in a and key in b and a[key] != b[key]]


def _file_change(a, b):
    if not _hashes_valid(a) or not _hashes_valid(b):
        return {"state": "unknown"}
    out = {"state": "matched", "added": 0, "removed": 0, "modified": 0, "kept": 0, "examples": []}
    for path in sorted(a.keys() | b.keys()):
        kind = ("added" if path not in a else "removed" if path not in b
                else "modified" if a[path] != b[path] else "kept")
        out[kind] += 1
        if kind != "kept" and len(out["examples"]) < LIMIT:
            out["examples"].append({"name": _label(PurePosixPath(path).name), "kind": kind})
    return out


def _gap_index(evidence, score, axis, paired_id):
    """Use complete focal-file evidence only, never infer locations from a percentage."""
    if not evidence or score.get("coverage_scope") != "focus_files" or score.get("coverage_unit") != "line":
        return None
    pair = _coverage(score, axis)
    if not pair:
        return None
    totals, missing, gaps = {}, Counter(), set()
    branch = axis == "branch"
    try:
        for row in evidence["coverage_totals"]:
            if row["kind"] != ("分支" if branch else "行"):
                continue
            name = row["file"]
            key = (row["report_id"], name)
            covered, total = row["covered"], row["total"]
            if (not _rel(name) or not isinstance(key[0], str) or not key[0] or key in totals
                    or type(total) is not int or type(covered) is not int or not 0 <= covered <= total):
                return None
            totals[key] = total
            missing[key] = total - covered
        if sum(totals.values()) != pair[1] or sum(missing.values()) != pair[1] - pair[0]:
            return None
        for row in evidence["coverage_gaps"]:
            if ("missing_branch_to" in row) != branch:
                continue
            key = row["report_id"], row["file"]
            line, target = row["line"], row.get("missing_branch_to")
            if (key not in totals or type(line) is not int or line <= 0
                    or (branch and type(target) is not int)):
                return None
            item = (*key, line, target)
            if item in gaps:
                return None
            gaps.add(item)
            missing[key] -= 1
        if any(missing.values()):
            return None
    except PROBLEMS:
        return None
    # Pair only after validating each gap against its own original source.
    # A run-specific path from the other attempt must not supply a missing row.
    ids = {scope: paired_id({"report_id": scope}) for scope, _ in totals}
    return ({(ids[scope], name): value for (scope, name), value in totals.items()},
            {(ids[scope], name, line, target) for scope, name, line, target in gaps})


def gap_delta(before, after):
    import project_runner as runner
    left, right = before.get("feedback"), after.get("feedback")
    try:
        paired_id = runner._comparison_report_ids(left["coverage_totals"], right["coverage_totals"])
    except PROBLEMS:
        return []
    results = []
    for axis in ("line", "branch"):
        a = _gap_index(left, before["score"], axis, paired_id)
        b = _gap_index(right, after["score"], axis, paired_id)
        if a is None or b is None:
            continue
        if a[0] != b[0]:
            results.append({"key": axis, "state": "different_files"})
            continue
        def locations(values):
            examples = [{"file": _label(PurePosixPath(name).name), "id": _stable([scope, name])[:8],
                         "line": line, "target": target} for scope, name, line, target in sorted(values)[:LIMIT]]
            return {"count": len(values), "examples": examples}
        results.append({"key": axis, "state": "matched", "appeared": locations(b[1] - a[1]),
                        "disappeared": locations(a[1] - b[1]), "remain": len(a[1] & b[1])})
    return results


def compare(before, after):
    """Independent dimensions. A score, a passing name and a stronger test are not equivalent."""
    left, right = before["summary"], after["summary"]
    prev, curr = before["score"], after["score"]
    changes, gaps, paired, input_verdict = _scope(before, after)
    context = context_delta(left, right)
    drift, missing = _context_notes(context)
    changes.extend(drift)
    gaps.extend(missing)
    locations = gap_delta(before, after) if not changes and not gaps else []
    if any(row["state"] == "different_files" for row in locations):
        changes.append("覆盖的文件、报告或分文件分母不同")
    moved = any(row["state"] == "matched" and
                (row["appeared"]["count"] or row["disappeared"]["count"]) for row in locations)
    delta = case_delta(left, right) if paired else {
        "state": "unavailable",
        "reason": "项目、需求、测试命令或收集范围未能对齐，不按同名用例判定回退或恢复。"}
    a, b = left.get("executed_sha256"), right.get("executed_sha256")
    verified = before.get("sources") and after.get("sources") and _hashes_valid(a) and _hashes_valid(b)
    if not verified:
        gaps.append("执行稿缺失或与记录不符")
    same_tests = _same(a, b) if verified else None
    quality = audit_sources(after.get("sources"), before.get("sources") if verified else None)
    if delta["state"] != "matched":
        gaps.append(delta["reason"])
    outcomes = []
    if delta["state"] == "matched":
        outcomes.append({"key": "tests", "label": "测试通过", "before": [delta["before_passed"], delta["before"]],
                         "after": [delta["after_passed"], delta["after"]]})
    elif not paired:
        # Keep each observed score without inventing a transition between unrelated tasks.
        try:
            counts_by_side = []
            for summary in (left, right):
                rows = _cases(summary)
                counts_by_side.append([sum(v == "passed" for v in rows.values()), len(rows)])
        except PROBLEMS:
            pass
        else:
            outcomes.append({"key": "tests", "label": "测试通过", "before": counts_by_side[0],
                             "after": counts_by_side[1]})
    if _needs_attribution(prev) or _needs_attribution(curr):
        x, y = _generated(prev), _generated(curr)
        outcomes.append({"key": "generated", "label": "生成文件通过", "before": x, "after": y})
        if not x or not y:
            gaps.append("生成文件对应的实际用例未核实")
    for k, label in (("line", "语句覆盖" if curr.get("coverage_unit") == "statement" else "行覆盖"),
                     ("branch", "分支覆盖")):
        x, y = _coverage(prev, k), _coverage(curr, k)
        if x or y:
            if not x or not y:
                gaps.append(label + "有一轮未测得")
            elif x[1] != y[1]:
                changes.append(label + "分母不同")
            if not all(card.get("coverage_unit") in ("line", "statement")
                       and card.get("coverage_scope") in ("focus_files", "report_totals") for card in (prev, curr)):
                gaps.append("覆盖单位或范围未核实")
            outcomes.append({"key": k, "label": label, "before": x, "after": y})
    if not any(r["key"] in ("line", "branch") for r in outcomes):
        gaps.append("缺少两轮可比覆盖数据")
    groups = delta.get("groups", {})
    counts = Counter({key: data["count"] for key, data in groups.items()})
    statuses_same = delta.get("same_outcomes")
    same_metrics = (delta.get("before_counts") == delta.get("after_counts") and
                    all(row["before"] == row["after"] for row in outcomes)
                    if not changes and not gaps else None)
    if input_verdict or drift:
        verdict = "incomparable" if drift else input_verdict
    elif counts["regressed"]:
        verdict = "regression"
    elif counts["missing_passed"] or counts["missing_other"]:
        verdict = "missing"
    elif counts["now_skipped"] or counts["failed_to_skipped"]:
        verdict = "skipped"
    elif counts["new_failed"]:
        verdict = "new_failures"
    elif counts["skipped_to_failed"]:
        verdict = "unskipped_failure"
    elif changes:
        verdict = "incomparable"
    elif set(quality["counts"]) & {"empty", "shadowed", "duplicate", "unreachable", "self_compare", "same_call",
                                   "constant", "swallowed", "file_removed", "removed", "relaxed"}:
        verdict = "risk"
    elif counts["remaining_failed"]:
        verdict = "still_failing"
    elif same_tests and delta["state"] == "matched" and not statuses_same and not gaps:
        verdict = "different_outcome"
    elif gaps:
        verdict = "unknown"
    elif same_metrics and moved:
        verdict = "moved"
    elif same_tests and statuses_same and same_metrics:
        verdict = "unchanged"
    elif same_metrics:
        verdict = "same_metrics"
    else:
        verdict = "changed"
    headline, action = VERDICTS[verdict]
    if verdict == "incomparable" and counts["regressed"]:
        action = f"同名用例有 {counts['regressed']} 条由通过转失败。请先核对变动的条件，再排查输入、断言和项目实现。"
    generated = right.get("generated_sha256")
    original = left.get("generated_sha256")
    return {"verdict": verdict, "headline": headline, "action": action, "quality": quality,
            "execution_context": context,
            "same_tests": same_tests, "same_metrics": same_metrics,
            "same_cases": statuses_same if delta["state"] == "matched" else None,
            "same_reply": _same_digest(left.get("model_reply_sha256"), right.get("model_reply_sha256")),
            "same_generated_pair": _same(original, generated) if _hashes_valid(original) and _hashes_valid(generated) else None,
            "same_generated": _same(a, generated) if _hashes_valid(generated) and _hashes_valid(a) else None,
            "reviewed_diff": _same(generated, b) is False if _hashes_valid(generated) and _hashes_valid(b) else None,
            "same_prompt": _same_digest(left.get("prompt_sha256"), right.get("prompt_sha256")),
            "generation_changes": _generation_changes(left, right),
            "file_delta": _file_change(a, b) if verified else {"state": "unknown"},
            "gap_delta": locations if not changes else [],
            "case_delta": delta, "metrics": outcomes,
            "conditions": list(dict.fromkeys(changes + gaps)),
            "needs_review": bool(quality["requires_review"] or verdict not in ("unchanged", "changed", "same_metrics")
                                 or counts["remaining_failed"] or counts["new_skipped"])}


def _record(path, limit=48 * 1024 ** 2):
    try:
        if _ordinary_file(path) and path.stat().st_size <= limit:
            obj = json.loads(path.read_bytes())
            if isinstance(obj, dict):
                return obj
    except PROBLEMS:
        pass
    return {}


def paired_limits(first, second):
    """Return independent limits for the single-variable design and metric arithmetic."""
    def both(reason):
        return reason, reason

    paths = [Path(a) / "execution_summary.json" for a in (first, second)]
    if not any(p.exists() for p in paths):
        return both("")  # Standalone scorecard arithmetic, no associated execution pair.
    try:
        left, right = [_record(p) for p in paths]
        delta = context_delta(left, right)
        if delta["changed"]:
            return both("执行条件不同")
        if delta["missing"]:
            return both("执行条件未核实")
        if any(s.get("test_scope") not in ("generated_only", "all") for s in (left, right)):
            return both("测试执行范围未核实")
        if left["test_scope"] != right["test_scope"]:
            return both("测试执行范围不同")
        changed, missing, _ = _trial_inputs(left, right)
        if missing:
            return both(missing[0])
        if left["project_content_sha256"] != right["project_content_sha256"]:
            return both("项目快照不同")
        # Changing the specification or selection can be the planned variable.
        # It still prevents treating these measurements as the same task.
        return "", changed[0] if changed else ""
    except PROBLEMS:
        return both("执行条件未核实")


def paired_execution_limit(first, second):
    """The metric limit for callers that only display the numeric comparison."""
    return paired_limits(first, second)[1]


def attempt_delta(previous, candidate):
    return case_delta(_record(Path(previous) / "execution_summary.json"),
                      _record(Path(candidate) / "execution_summary.json"))


def file_identity(path):
    """Use a streamed hash so this also works on a large execution summary."""
    try:
        if _ordinary_file(path):
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
    except PROBLEMS:
        pass
    return None


def bind_baseline(experiment, pointer, attempt):
    """Freeze a chosen execution. Do not silently follow future reruns."""
    if attempt and attempt.parent == Path(experiment) / "attempts":
        target = attempt / "execution_summary.json"
        if target.is_file():
            stamp = file_identity(target)
            if stamp:
                return dict(pointer, attempt=attempt.name, attempt_sha256=stamp)
    return dict(pointer, unavailable_at_selection=True)


def _reference(attempt):
    exp = attempt.parent.parent
    # A repair may keep a much earlier baseline for longitudinal reporting.
    # The regressions of the new edit belong to the immediate parent.
    parent = attempt / "inputs/parent_attempt.json"
    base = attempt / "inputs/baseline.json"
    if not parent.exists():
        parent = exp / "parent_attempt.json"
    if not base.exists():
        base = exp / "baseline.json"
    pointer = parent if parent.exists() else base
    kind = "parent" if pointer == parent else "baseline"
    return _resolve_reference(exp, pointer, kind, attempt)


def _resolve_reference(exp, pointer, kind, attempt=None):
    if not pointer.exists():
        return None, None
    doc = _record(pointer, 256 * 1024)
    experiment, name = doc.get("experiment"), doc.get("attempt")
    if doc.get("unavailable_at_selection"):
        return kind, None
    if not name and kind == "baseline" and attempt is not None:
        saved = _record(attempt / "comparison.json").get("before")
        if isinstance(saved, dict) and saved.get("experiment") == experiment:
            name = saved.get("attempt")
    if not (all(_rel(part) and "/" not in part for part in (experiment, name))
            and name.startswith("run-")):
        return kind, None
    prior = exp.parent / experiment
    target = prior / "attempts" / name
    if prior == exp or target.resolve() != target.absolute() or not target.is_dir():
        return kind, None
    if doc.get("generation_id") and doc["generation_id"] != _record(prior / "run.json").get("generation_id"):
        return kind, None
    if doc.get("attempt_sha256") and doc["attempt_sha256"] != file_identity(target / "execution_summary.json"):
        return kind, None
    return kind, target


def draft_review(experiment, version="original", hashes=None):
    """Inspect the exact manifest. Do not infer a result for an unexecuted draft."""
    folder = experiment / ("reviewed_tests" if version == "reviewed" else "generated_tests")
    current = prior = reference = None
    parent_file = experiment / "parent_attempt.json"
    has_parent = parent_file.exists() or (experiment / "revision_meta.json").exists()
    try:
        manifest = experiment / "generated_files.json"
        if not _ordinary_file(manifest) or manifest.stat().st_size > MAX_TEST_BYTES:
            raise ValueError
        names = json.loads(manifest.read_bytes())
        if (not isinstance(names, list) or not 0 < len(names) <= 1000
                or not all(_rel(n) for n in names) or len(set(names)) != len(names)):
            raise ValueError
        if hashes is None:
            hashes = {name: file_identity(folder / name) for name in names}
        current = source_files(folder, {name: hashes[name] for name in names})
        if has_parent:
            _, reference = _resolve_reference(experiment, parent_file, "parent")
            if reference:
                old = _record(reference / "execution_summary.json")
                prior = source_files(reference / "executed_tests", old.get("executed_sha256"))
    except PROBLEMS:
        pass
    quality = audit_sources(current, prior)
    if has_parent and not prior:
        quality["findings"].insert(0, {"code": "parent_missing", "message": MESSAGES["parent_missing"]})
        quality["counts"]["parent_missing"] = 1
        quality["total"] += 1
        quality["requires_review"] = True
    # Keep the draft intact and require an explicit execution for changes to
    # earlier scenarios. A helper-only assertion is a hint, not an automatic stop.
    quality["hold_auto"] = bool(has_parent and set(quality["counts"]) - {"unchecked"})
    return quality


def compare_attempts(reference, attempt, *, parameters=None):
    try:
        result = compare(_load(reference), _load(attempt))
        result.update(schema=1, reference_kind="selected", reference_attempt=reference.name,
                      attempt=attempt.name, has_execution=True)
        if parameters:
            result["parameters"] = parameter_changes(
                parameters(reference.parent.parent, reference.name),
                parameters(attempt.parent.parent, attempt.name))
        return result
    except PROBLEMS:
        return {"schema": 1, "verdict": "unknown", "needs_review": True,
                "headline": "逐例核对证据不完整", "action": "请核对选中的两份执行记录。"}


def _load(attempt, summary=None, score=None):
    summary = _record(attempt / "execution_summary.json") if summary is None else summary
    score = _record(attempt / "scorecard.json") if score is None else score
    if score and summary:
        import project_runner as runner
        # Use the exact score bound to this summary; invalid historical metrics
        # must not turn into a comparison against zero.
        score = runner.resolve_scorecard(score, summary)[0]
    feedback = attempt / "feedback.json"
    verified = score.get("feedback_sha256")
    return {"summary": summary, "score": score,
            "feedback": _record(feedback) if verified and verified == file_identity(feedback) else None,
            "sources": source_files(attempt / "executed_tests", summary.get("executed_sha256"))}


_ATTEMPT_NAME = re.compile(
    r"run-([0-9]{3,12})-(?:original|reviewed|repair-[0-9]{2,12})-"
    r"([0-9]{8}-[0-9]{6})(?:-([0-9]{1,12}))?"
)


def next_attempt_number(root):
    """Keep monotonically increasing numbers even when earlier rounds were removed."""
    existing = [p for p in root.glob("run-*") if p.is_dir()]
    numbers = [int(m[1]) for p in existing if (m := _ATTEMPT_NAME.fullmatch(p.name))]
    return max(len(existing), max(numbers, default=0)) + 1


def ordered_attempts(paths):
    """Oldest first. Ordinals are local to a single attempts directory."""
    items = list(paths)
    if len(items) < 2:
        return items
    parsed = {p: _ATTEMPT_NAME.fullmatch(p.name) for p in items}
    def order(p):
        m = parsed[p]
        return int(m[1]), m[2], int(m[3] or 1), p.name

    if all(parsed.values()) and len({p.parent for p in items}) == 1:
        return sorted(items, key=order)
    # Old random names and distinct batches have no common numbering system.
    # Keep their time slots, restoring the order of numbered siblings in each.
    slots = sorted(items, key=lambda p: (p.stat().st_mtime_ns, p.as_posix()))
    groups = {}
    for p in slots:
        if parsed[p]:
            groups.setdefault(p.parent, []).append(p)
    for group in groups.values():
        group.sort(key=order, reverse=True)
    return [groups[p.parent].pop() if parsed[p] else p for p in slots]


def latest_execution(paths):
    """Prefer archived tests and a finished summary to an interrupted execution."""
    items = list(paths)
    complete = [p for p in items if (p / "execution_summary.json").is_file()]
    archived = [p for p in complete if (p / "executed_tests").is_dir()]
    return ordered_attempts(archived or complete or items)[-1] if items else None


def _ordinal(attempt):
    m = re.match(r"run-(\d{1,12})-", attempt.name)
    return int(m[1]) if m else 0


def _previous(attempt, selected):
    idx = _ordinal(attempt)
    if idx < 2:
        return None
    if selected:
        name = selected.get("attempt")
        if _rel(name) and "/" not in name:
            previous = attempt.parent / name
            if (0 < _ordinal(previous) < idx and selected.get("summary_sha256")
                    and file_identity(previous / "execution_summary.json") == selected["summary_sha256"]):
                return previous
        return None
    return max((p for p in attempt.parent.glob("run-*") if p.is_dir()
                and 0 < _ordinal(p) < idx and p.resolve() == p.absolute()),
               default=None, key=_ordinal)


def archive_summary(attempt):
    """A short, fixed label for a previously saved snapshot. No parsing of test files."""
    if not attempt:
        return "", False
    report = _record(attempt / "round_review.json", 512 * 1024)
    stamp = report.get("summary_sha256")
    if not stamp or stamp != file_identity(attempt / "execution_summary.json"):
        return "", False
    if isinstance(report.get("repeat"), dict) and report["repeat"].get("state") == "different":
        return "同稿结果变化", True
    verdict = report.get("verdict")
    short = {
        "missing": "原用例未匹配", "regression": "原通过转失败", "skipped": "原用例转跳过",
        "new_failures": "新增用例失败", "incomparable": "比较条件有变化", "unknown": "证据不足",
        "unchanged": "测试与指标相同", "same_metrics": "改稿后指标持平", "moved": "覆盖缺口位置变动",
        "risk": "执行稿需核对", "still_failing": "旧失败仍存在", "unskipped_failure": "跳过转失败",
        "different_outcome": "同稿结果变化", "changed": "执行结果有变化",
        "unverified_generation": "生成用例未核实",
    }
    if isinstance(verdict, str) and verdict in short:
        return short[verdict], bool(report.get("needs_review"))
    return ("执行稿待核对", True) if report.get("needs_review") else ("", False)


RECHECK_FIELDS = ("framework", "test_command", "baseline_command", "coverage_command",
                  "mutation_command", "report_patterns", "timeout_seconds", "test_dirs",
                  "run_exclude", "module_roots", "focus_files", "requirements_mode",
                  "prompt_sha256", "phase_timeouts", "working_directory")


def recheck_option(experiment, attempt, summary, snapshots):
    """Offer a repeat only when the actual historical test input is still selectable."""
    import project_runner as runner
    if not attempt or attempt.parent != experiment / "attempts" or not _ordinal(attempt):
        return None
    try:
        version = summary.get("test_version")
        executed, original = summary.get("executed_sha256"), summary.get("generated_sha256")
        if (version not in ("original", "reviewed") or not snapshots.get(version)
                or not _hashes_valid(executed) or not _hashes_valid(original)
                or not summary.get("project_content_sha256") or not summary.get("requirements_sha256")
                or runner.test_input_fingerprint(version, original, executed) != snapshots[version]
                or not source_files(attempt / "executed_tests", executed)):
            return None
        stamp = file_identity(attempt / "execution_summary.json")
        return {"attempt": attempt.name, "summary_sha256": stamp, "version": version} if stamp else None
    except PROBLEMS:
        return None


def check_recheck(experiment, version, expected_snapshot, binding, settings, project, requirements):
    """Validate against the selected execution, both on submission and after queueing."""
    import project_runner as runner
    try:
        name = binding["attempt"]
        if not _rel(name) or "/" in name or not name.startswith("run-"):
            raise ValueError
        saved = experiment / "attempts" / name
        old = _record(saved / "execution_summary.json")
        previous = old.get("settings") or {}
        option = recheck_option(experiment, saved, old, {version: expected_snapshot})
        if (not option or option != binding or not previous.get("test_command")
                or project != old["project_content_sha256"] or requirements != old["requirements_sha256"]
                or any(settings.get(k) != previous.get(k) for k in RECHECK_FIELDS)):
            raise ValueError
        return option
    except PROBLEMS as exc:
        raise runner.ChangedTestInputs("复测所选的执行记录、项目、需求、测试稿或执行条件已变化，请刷新后核对。") from exc


def _replicate(attempt, current):
    """Compare with the latest earlier copy of these exact executable inputs."""
    idx = _ordinal(attempt)
    now = current["summary"]
    if idx < 2 or not current["sources"] or not now.get("project_content_sha256"):
        return None
    selected = now.get("recheck_of")
    if selected:
        name = selected.get("attempt")
        unknown = {"state": "unknown", "selected": True}
        if not _rel(name) or "/" in name or not name.startswith("run-"):
            return unknown
        target = attempt.parent / name
        if (not 0 < _ordinal(target) < idx or not selected.get("summary_sha256")
                or selected["summary_sha256"] != file_identity(target / "execution_summary.json")):
            return unknown
        candidates = [target]
    else:
        candidates = sorted((p for p in attempt.parent.glob("run-*") if p.is_dir()
                             and 0 < _ordinal(p) < idx and p.resolve() == p.absolute()),
                            key=_ordinal, reverse=True)
    for prior in candidates[:12]:
        prev = _record(prior / "execution_summary.json")
        if prev.get("executed_sha256") != now.get("executed_sha256"):
            continue
        if prev.get("project_content_sha256") != now.get("project_content_sha256"):
            continue
        a, b = prev.get("settings", {}), now.get("settings", {})
        if (prev.get("test_scope") != now.get("test_scope") or not a.get("test_command")
                or not now.get("requirements_sha256")
                or prev.get("requirements_sha256") != now["requirements_sha256"]
                or any(a.get(k) != b.get(k) for k in RECHECK_FIELDS)):
            continue
        if not source_files(prior / "executed_tests", prev.get("executed_sha256")):
            continue
        delta = case_delta(prev, now)
        status = "unknown"
        if delta["state"] == "matched":
            status = "equal" if delta["same_outcomes"] else "different"
        return {"state": status, "attempt": prior.name, "case_delta": delta, "selected": bool(selected),
                "execution_context": context_delta(prev, now)}
    return {"state": "unknown", "selected": True} if selected else None


PARAMETER_COLUMNS = {
    "configured_temperature": "配置温度", "request_temperature": "请求温度", "confirmed_temperature": "服务端确认温度",
    "configured_max_tokens": "配置输出上限", "request_max_tokens": "请求输出上限", "confirmed_max_tokens": "服务端确认输出上限",
    "request_protocol": "请求协议", "endpoint_sha256": "服务地址 SHA-256", "evidence_warning": "证据提示",
}


def parameter_evidence(exp_dir, attempt_name, *, reader=None):
    """Report only a successful client request bound to the execution's prompt and reply."""
    import math
    from . import model_lab as ml, config_schema as cs

    def number(value):
        return value if type(value) in (int, float) and math.isfinite(value) else None

    result = dict.fromkeys(PARAMETER_COLUMNS)
    result["evidence_warning"] = ""
    if not attempt_name or Path(attempt_name).name != attempt_name or attempt_name in (".", ".."):
        return result
    if reader is None:
        reader = lambda relative: _record(Path(exp_dir) / relative)
    try:
        summary = reader(Path("attempts") / attempt_name / "execution_summary.json")
        settings = summary.get("settings")
        if isinstance(settings, dict):
            if isinstance(settings.get("model"), str) and settings["model"]:
                result["execution_model"] = settings["model"]
            result["configured_temperature"] = number(settings.get("temperature"))
            result["configured_max_tokens"] = number(settings.get("max_tokens"))
        prompt, reply = summary.get("prompt_sha256"), summary.get("model_reply_sha256")
        if not all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in (prompt, reply)):
            return result
        result["execution_prompt_sha256"] = prompt
        calls = reader("model_calls.json").get("calls")
        if not isinstance(calls, list):
            return result
        matched = [call for call in calls if isinstance(call, dict) and call.get("status") == "ok"
                   and call.get("prompt_sha256") == prompt and call.get("raw_reply_sha256") == reply]
        repeated = ml.group_calls(calls)[1]
        if any(isinstance(c.get("call_id"), str) and c["call_id"] in repeated for c in matched):
            result["evidence_warning"] = "匹配到重复调用编号，暂不关联本次执行。"
            return result
        if len(matched) != 1 or not isinstance(settings, dict):
            return result
        call = matched[0]
        if settings.get("model") and call.get("requested_model") != settings["model"]:
            result["evidence_warning"] = "请求模型与执行时配置不一致，仅保留执行配置。"
            return result
        if call.get("api_evidence") is not None:
            evidence = ml.call_evidence.project(call)
            if evidence and evidence["evidence_conflict"]:
                result["evidence_warning"] = "调用证据不一致，仅保留执行配置。"
                return result
            if not evidence or not evidence["request_sha256"]:
                return result
            if settings.get("endpoint") and call.get("endpoint") != settings["endpoint"]:
                result["evidence_warning"] = "调用地址与执行时配置不一致，仅保留执行配置。"
                return result
            result["endpoint_sha256"] = evidence.get("endpoint_sha256")
            result["request_protocol"] = evidence["protocol"]
            result["_api_evidence"] = evidence
            for key in ("temperature", "max_tokens"):
                row = evidence["parameters"][key]
                if result["configured_" + key] is None or row["configured"] != result["configured_" + key]:
                    continue
                result["request_" + key] = row["requested"]
                if row["state"] in ("confirmed", "different"):
                    result["confirmed_" + key] = row["confirmed"]
        elif settings.get("aup_transport") == "attended_session" and cs.infer_model_mode(settings) == "aup":
            # ModelRequest carries the sent values. Only bind them to the
            # corresponding run, session, model and exact prompt/reply pair.
            params = call.get("params")
            record = reader("aup_execution.json")
            if (not isinstance(params, dict) or params.get("provider") != "aup_cloud"
                    or params.get("model_mode") != "aup" or params.get("model") != settings.get("model")
                    or call.get("reused") is not False or call.get("response_saved") is not True
                    or record.get("mode") != "attended_session" or record.get("simulated") is not False
                    or not record.get("session_id") or record["session_id"] != settings.get("aup_session_id")
                    or record.get("model") != settings.get("model") or not record.get("commit")
                    or record["commit"] != settings.get("aup_model_revision")):
                result["evidence_warning"] = "云端调用与执行场次或模型版本无法核对，仅保留执行配置。"
                return result
            result["request_protocol"] = "AUP · Jupyter"
            for key in ("temperature", "max_tokens"):
                result["request_" + key] = number(params.get(key))
        elif (cs.infer_model_mode(settings) != "local"
              and isinstance(call.get("params", {}), dict)
              and call.get("params", {}).get("model_mode") != "local"
              and isinstance(call.get("effective_parameters"), dict)):
            for key in ("temperature", "max_tokens"):
                result["request_" + key] = number(call["effective_parameters"].get(key))
    except PROBLEMS:
        pass
    return result


def analyze_attempt(attempt, summary=None, score=None, *, parameters=parameter_evidence):
    """Never write during review. User-visible reports may be old or incomplete."""
    try:
        attempt = Path(attempt)
        after = _load(attempt, summary, score)
        summary = after["summary"]
        kind, reference = _reference(attempt)
        if not kind and _ordinal(attempt) >= 2:
            kind, reference = "previous", _previous(attempt, summary.get("recheck_of"))
        result = {"schema": 1, "attempt": attempt.name, "reference_kind": kind,
                  "summary_sha256": file_identity(attempt / "execution_summary.json"),
                  "has_execution": bool((summary.get("stages") or {}).get("生成后测试")),
                  "repeat": _replicate(attempt, after), "parameters": []}
        if reference:
            before = _load(reference)
            result.update(compare(before, after))
            result["reference_attempt"] = reference.name
            result["reference_experiment"] = reference.parent.parent.name
            if parameters:
                prior = parameters(reference.parent.parent, reference.name)
                current = parameters(attempt.parent.parent, attempt.name)
                result["parameters"] = parameter_changes(prior, current)
        else:
            quality = audit_sources(after["sources"])
            result.update(quality=quality, needs_review=quality["requires_review"] or bool(kind))
            if kind:
                result.update(verdict="unknown", headline="未能绑定原始执行记录",
                              action="未找到对应执行、摘要已改变或参考记录缺失。请核对原实验。")
            elif _needs_attribution(after["score"]) and not _generated(after["score"]):
                headline, action = VERDICTS["unverified_generation"]
                result.update(verdict="unverified_generation", headline=headline, action=action, needs_review=True)
            else:
                result["verdict"] = "first"
        repeat = result.get("repeat")
        if repeat:
            context = repeat.get("execution_context")
            if repeat["state"] != "equal" or not context or context["state"] != "matched":
                result["needs_review"] = True
            if context and context != result.get("execution_context"):
                drift, gaps = _context_notes(context)
                if drift or gaps:
                    result.setdefault("conditions", []).extend("同稿复测" + s for s in drift + gaps)
        return result
    except PROBLEMS:
        return {"schema": 1, "verdict": "unknown", "needs_review": True,
                "headline": "核对证据不完整", "action": "请检查执行摘要及阶段日志，未作跨轮判断。"}


def parameter_changes(before, after):
    """The request is observable. A service may omit or override its confirmation."""
    rows = []
    for field, label in (("temperature", "采样温度"), ("max_tokens", "输出上限")):
        values = {key: [before.get(key + "_" + field), after.get(key + "_" + field)]
                  for key in ("configured", "request", "confirmed")}
        if all(a == b for a, b in values.values()):
            continue
        config, sent, used = (values[k] for k in ("configured", "request", "confirmed"))
        if None in sent:
            status = "请求证据不足"
        elif any(c is not None and c != s for c, s in zip(config, sent)):
            status = "配置与实际请求不符"
        elif any(u is not None and u != s for u, s in zip(used, sent)):
            status = "服务端确认值与请求不符"
        elif None in used:
            status = "已发送，服务端未完整确认"
        else:
            status = "服务端已确认"
        rows.append(dict(key=field, label=label, status=status, **values))
    return rows


def digest_text(report):
    try:
        return _digest_text(report)
    except PROBLEMS:
        return "本轮核对记录不完整，请查看原始执行记录。"


def _digest_text(report):
    if not isinstance(report, dict) or not report:
        return ""
    lines = []
    if report.get("headline"):
        lines.append(report["headline"])
    if report.get("reference_attempt"):
        labels = {"parent": "直接上一轮", "previous": "同一实验", "selected": "所选基准"}
        lines.append("核对依据为" + labels.get(report.get("reference_kind"), "基线")
                     + "的执行记录 " + _label(report["reference_attempt"]))
        labels = (("same_prompt", "提示词"), ("same_reply", "模型回复"),
                  ("same_generated_pair", "两轮生成稿"), ("same_generated", "新生成稿与前次执行稿"),
                  ("same_tests", "两轮执行稿"), ("same_cases", "逐例结果"), ("same_metrics", "主要指标"))
        lines.append(" · ".join(label + {True: "相同", False: "不同", None: "未核实"}[report.get(key)]
                                for key, label in labels))
    if report.get("generation_changes"):
        lines.append("生成配置有变化的项目包括 " + "、".join(report["generation_changes"]) + "。")
    d = report.get("case_delta") or {}
    if d.get("state") == "matched":
        g = d["groups"]
        lines.append("原通过 %s 条，仍通过 %s 条，转失败 %s 条，转跳过 %s 条，未匹配 %s 条。新增失败 %s 条，原失败转通过 %s 条。" % (
            d["before_passed"], g["still_passed"]["count"], g["regressed"]["count"],
            g["now_skipped"]["count"], g["missing_passed"]["count"], g["new_failed"]["count"],
            g["recovered"]["count"]))
        for key, title in (("regressed", "由通过转失败"), ("missing_passed", "原通过未匹配"), ("new_failed", "新增失败")):
            if g[key]["examples"]:
                lines.append(title + "示例包括 " + "、".join(x["name"] for x in g[key]["examples"]) + "。")
    elif d.get("reason"):
        lines.append(d["reason"])
    if report.get("conditions"):
        lines.append("。".join(report["conditions"]))
    for row in report.get("gap_delta", ()):
        if row["state"] == "matched":
            lines.append(("分支" if row["key"] == "branch" else "行") + "覆盖缺口新增 %s 处，消失 %s 处，保留 %s 处。" % (
                row["appeared"]["count"], row["disappeared"]["count"], row["remain"]))
    health = report.get("quality") or {}
    for issue in (health.get("findings") or [])[:5]:
        lines.append(" ".join(filter(None, (issue.get("file"), issue.get("test"), issue["message"]))))
    for param in report.get("parameters", ()):
        pair = " → ".join(str(v) if v is not None else "未核实" for v in param["request"])
        lines.append(param["label"] + "请求值 " + pair + "。" + param["status"] + "。")
    if report.get("repeat"):
        lines.append("同稿复测" + {"different": "观察到用例结果变化，需要排查稳定性。",
                     "equal": "两次观察一致，未证明长期稳定。", "unknown": "证据不足。"}[report["repeat"]["state"]])
    if report.get("action"):
        lines.append(report["action"])
    return "\n".join(lines)
