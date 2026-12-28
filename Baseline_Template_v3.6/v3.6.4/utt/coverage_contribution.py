"""v3.5.1 新增测试有效性证据对齐（P1-07）、新增覆盖率集合差集贡献（P2-08）与目标符号覆盖核验（P1-04）。

核心原则：
1. 新增有效测试统计必须基于可信的实际执行证据（JUnit XML / Jest-Vitest JSON / Mocha JSON / TRX / TestNG
   逐例记录，或无既有测试基线 / 独立 Suite C 执行的完整报告）；严禁由“总通过数 == 总用例数”反推未执行的新测试通过。
2. 覆盖率贡献必须在同一份被测源码快照、一致覆盖率配置与统一可执行行/分支分母下比较：
   - Suite A（baseline_only）：仅原项目已有测试套件（空基线显式标记 empty_baseline，已有测试失败显式标记 baseline_abnormal）；
   - Suite B（combined）：原项目已有测试 + 新生成测试套件（分别区分修复前 original 与修复后 final）；
   - Suite C（generated_only）：仅新生成测试套件（条件允许时执行）。
   通过行集合与分支集合的精确差集 ``B_covered - A_covered`` 计算新增覆盖贡献，支持 target（含函数/类行号范围）、
   file、module、project 四个范围；工具不支持分支覆盖或无可信覆盖证据时返回 null/unavailable，绝不编造 0。
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping
from xml.etree import ElementTree


def _norm_rel(path: str | Path | None) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _is_test_rel_path(rel_path: str) -> bool:
    rel = _norm_rel(rel_path)
    if not rel:
        return False
    p = PurePosixPath(rel)
    parts_lower = [part.lower() for part in p.parts]
    if any(seg in {"test", "tests", "__tests__", "spec", "specs"} for seg in parts_lower[:-1]):
        return True
    if len(parts_lower) >= 2 and parts_lower[0] == "src" and parts_lower[1] == "test":
        return True
    name_lower = p.name.lower()
    stem_lower = p.stem.lower()
    if p.suffix.lower() == ".cs" and (
            stem_lower.endswith(("test", "tests")) or
            any(part.endswith((".tests", ".test")) for part in parts_lower[:-1])):
        return True
    if name_lower.startswith("test_") and p.suffix.lower() == ".py":
        return True
    if stem_lower.endswith("_test") and p.suffix.lower() in {".py", ".go"}:
        return True
    if any(name_lower.endswith(suf) for suf in (".test.js", ".spec.js", ".test.ts", ".spec.ts",
                                                ".test.mjs", ".spec.mjs", ".test.cjs", ".spec.cjs",
                                                ".test.jsx", ".spec.jsx", ".test.tsx", ".spec.tsx")):
        return True
    if p.suffix.lower() == ".java" and (
        stem_lower.endswith("test") or stem_lower.endswith("tests") or stem_lower.startswith("test")
    ):
        return True
    return False


def discover_project_test_files(project_root: Path, *, exclude_dirs: Iterable[str] | None = None) -> list[str]:
    """枚举项目内实际存在的测试源文件（排除缓存、构建产物、虚拟环境与平台 runs 目录）。"""
    root = Path(project_root).resolve()
    if not root.is_dir():
        return []
    skip_dirs = {
        ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        "node_modules", "target", "build", "dist", "out", "bin", "obj", ".venv", "venv", "env",
        ".tox", ".nox", "htmlcov", ".nyc_output", "coverage", "runs", "mutants", ".pitest",
        ".gradle", ".idea", ".vscode",
    }
    if exclude_dirs:
        skip_dirs.update(str(d).strip().lower() for d in exclude_dirs if str(d).strip())
    allowed_exts = {".py", ".java", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".cs"}
    found: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name.casefold())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in skip_dirs:
                        continue
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            p = Path(entry.path)
            if p.suffix.lower() not in allowed_exts:
                continue
            rel = p.relative_to(root).as_posix()
            if _is_test_rel_path(rel):
                found.append(rel)
    found.sort()
    return found


# ---------------------------------------------------------------------------
# 一、测试报告逐例映射与新增有效测试统计（P1-07）
# ---------------------------------------------------------------------------

def _candidate_classnames_for_file(rel_path: str) -> tuple[set[str], set[str]]:
    """返回 (精确无歧义类名集合, 短模块名回退集合)。"""
    rel = _norm_rel(rel_path)
    p = PurePosixPath(rel)
    suffix = p.suffix.lower()
    exact: set[str] = set()
    short: set[str] = set()
    if suffix == ".py":
        no_ext = p.with_suffix("").as_posix()
        dotted = no_ext.replace("/", ".")
        exact.add(dotted)
        parts = list(p.with_suffix("").parts)
        if parts and parts[0] in {"src"} and len(parts) > 1:
            exact.add(".".join(parts[1:]))
        short.add(p.stem)
    elif suffix == ".java":
        parts = list(p.with_suffix("").parts)
        if len(parts) >= 3 and parts[0] == "src" and parts[1] == "test" and parts[2] == "java":
            java_cls = ".".join(parts[3:])
            if java_cls:
                exact.add(java_cls)
        elif "java" in parts:
            idx = parts.index("java")
            if idx + 1 < len(parts):
                exact.add(".".join(parts[idx + 1:]))
        exact.add(".".join(parts))
        short.add(p.stem)
    else:
        exact.add(rel)
        short.add(p.name)
    return exact, short


def build_test_file_matcher(
    generated_files: Iterable[str],
    existing_files: Iterable[str],
) -> Callable[[str, str], tuple[str, str]]:
    """构建 (case_file, case_classname) -> (bucket, matched_rel_path) 映射器。

    bucket 取值：
    - 'generated': 唯一明确匹配到新生成测试文件
    - 'existing': 唯一明确匹配到既有项目测试文件
    - 'ambiguous': 同时可能匹配新旧/多个文件，拒绝猜测
    - 'unmapped': 无法匹配任何已知测试文件
    """
    gen_set = sorted({_norm_rel(f) for f in generated_files if _norm_rel(f)})
    ext_set = sorted({_norm_rel(f) for f in existing_files if _norm_rel(f)} - set(gen_set))
    all_files: list[tuple[str, str]] = [("generated", f) for f in gen_set] + [("existing", f) for f in ext_set]

    exact_cls_map: dict[str, list[tuple[str, str]]] = {}
    short_cls_map: dict[str, list[tuple[str, str]]] = {}
    basename_map: dict[str, list[tuple[str, str]]] = {}
    for bucket, rel in all_files:
        exact_set, short_set = _candidate_classnames_for_file(rel)
        for c in exact_set:
            exact_cls_map.setdefault(c, []).append((bucket, rel))
        for c in short_set:
            short_cls_map.setdefault(c, []).append((bucket, rel))
        basename_map.setdefault(PurePosixPath(rel).name, []).append((bucket, rel))

    def _resolve_hits(hits: list[tuple[str, str]]) -> tuple[str, str]:
        if not hits:
            return "unmapped", ""
        uniq = list(dict.fromkeys(hits))
        if len(uniq) == 1:
            return uniq[0]
        buckets = {b for b, _ in uniq}
        if len(buckets) > 1:
            return "ambiguous", ""
        return "ambiguous", ""

    def match(case_file: str, case_classname: str) -> tuple[str, str]:
        cf = _norm_rel(case_file)
        if cf:
            # 1) 精确相对路径匹配
            exact_path_hits = [(b, r) for b, r in all_files if cf == r]
            if len(exact_path_hits) == 1:
                return exact_path_hits[0]
            # 2) 绝对路径/临时目录后缀匹配（必须按完整项目内相对路径匹配，禁止仅同名不同目录碰撞）
            suffix_hits = [(b, r) for b, r in all_files if cf.endswith("/" + r)]
            if suffix_hits:
                # 取最长匹配的相对路径，避免 a/test_x.py 与 b/a/test_x.py 误判
                max_len = max(len(r) for _, r in suffix_hits)
                longest = [(b, r) for b, r in suffix_hits if len(r) == max_len]
                return _resolve_hits(longest)
            # 3) 仅文件名（如部分报告只写了 test_x.py）：仅在全项目唯一时采纳
            if "/" not in cf and cf in basename_map:
                return _resolve_hits(basename_map[cf])
            return "unmapped", cf

        cls = str(case_classname or "").strip()
        if not cls:
            return "unmapped", ""
        # Java 内部类 FooTest$Inner -> FooTest
        cls_clean = cls.split("$", 1)[0].strip()
        # 1) 完整模块名或完整模块名 + '.TestClass'
        direct_hits: list[tuple[str, str]] = []
        for candidate_cls, owners in exact_cls_map.items():
            if cls_clean == candidate_cls or cls_clean.startswith(candidate_cls + "."):
                direct_hits.extend(owners)
        if direct_hits:
            return _resolve_hits(direct_hits)
        # 2) 短模块名（pytest 无 __init__.py 时 classname 可能为 'test_foo' 或 'test_foo.TestBar'）
        short_hits: list[tuple[str, str]] = []
        head = cls_clean.split(".", 1)[0]
        if head in short_cls_map:
            short_hits.extend(short_cls_map[head])
        if short_hits:
            return _resolve_hits(short_hits)
        return "unmapped", ""

    return match


def _base_test_function_name(case_name: str) -> str:
    """提取参数化测试的静态基础名称，如 'test_add[1-2-3]' -> 'test_add'，'adds(int)[1]' -> 'adds'。"""
    text = str(case_name or "").strip()
    if "[" in text:
        text = text.split("[", 1)[0].strip()
    if "(" in text:
        text = text.split("(", 1)[0].strip()
    return text


def analyze_static_generated_tests(
    generated_files: Iterable[str],
    search_roots: Iterable[Path],
) -> dict[str, Any]:
    """对新生成的测试文件做静态测试函数识别（严格与实际执行指标分离）。"""
    from . import output_diagnostics as od

    per_file: list[dict[str, Any]] = []
    static_total = 0
    static_valid = 0
    roots = [Path(r) for r in search_roots if r is not None]
    for raw_name in generated_files:
        name = _norm_rel(raw_name)
        if not name:
            continue
        content = ""
        found_file = False
        for root in roots:
            candidate = root / name
            if candidate.is_file():
                found_file = True
                try:
                    content = candidate.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    content = ""
                break
        lang = od._language_from_path(name)
        if lang == "python":
            analysis = od.analyze_python_test_content(content, test_path=name)
        else:
            analysis = od.analyze_generic_test_content(content, language=lang, test_path=name)
        t_count = int(analysis.get("test_count") or 0)
        v_count = int(analysis.get("valid_test_count") or 0)
        static_total += t_count
        static_valid += v_count
        per_file.append({
            "path": name,
            "present": found_file,
            "language": lang,
            "static_test_count": t_count,
            "valid_test_count": v_count,
            "discoverable_name": bool(
                not any(i.get("code") == "undiscoverable_test_file" for i in (analysis.get("issues") or []))
            ),
        })
    return {
        "new_test_file_count": len(per_file),
        "static_test_count": static_total,
        "static_valid_test_count": static_valid,
        "files": per_file,
    }


def evaluate_attempt_test_effectiveness(
    attempt_dir: Path | None,
    *,
    generated_files: Iterable[str],
    existing_files: Iterable[str],
    static_info: Mapping[str, Any] | None = None,
    generated_only_suite: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """基于单个 attempt 的真实执行产物统计新旧测试执行明細（绝不把静态数量冒充通过数量）。"""
    gen_list = [_norm_rel(x) for x in generated_files if _norm_rel(x)]
    ext_list = [x for x in (_norm_rel(y) for y in existing_files if _norm_rel(y)) if x not in set(gen_list)]
    static_total = int((static_info or {}).get("static_test_count") or 0)
    static_valid = int((static_info or {}).get("static_valid_test_count") or 0)
    new_file_count = int((static_info or {}).get("new_test_file_count") or len(gen_list))

    base_out: dict[str, Any] = {
        "existing_test_file_count": len(ext_list),
        "existing_test_count": None,
        "new_test_file_count": new_file_count,
        "static_test_count": static_total,
        "static_valid_test_count": static_valid,
        "discovered_new_test_count": None,
        "executed_new_test_count": None,
        "passed_new_test_count": None,
        "failed_new_test_count": None,
        "skipped_new_test_count": None,
        "unexecuted_new_test_count": None,
        "unmapped_test_count": 0,
        "count": None,
        "status": "unknown",
        "basis": "no_execution_evidence",
        "estimated": False,
        "mapping_reliable": False,
        "files": list((static_info or {}).get("files") or []),
    }
    if not gen_list:
        base_out.update({
            "discovered_new_test_count": 0,
            "executed_new_test_count": 0,
            "passed_new_test_count": 0,
            "failed_new_test_count": 0,
            "skipped_new_test_count": 0,
            "unexecuted_new_test_count": 0,
            "count": 0,
            "status": "exact",
            "basis": "no_generated_test_files",
            "mapping_reliable": True,
        })
        return base_out

    if attempt_dir is None or not Path(attempt_dir).is_dir():
        return base_out

    attempt_dir = Path(attempt_dir)
    summary_path = attempt_dir / "execution_summary.json"
    if not summary_path.is_file():
        return {**base_out, "basis": "missing_execution_summary"}

    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {**base_out, "basis": "corrupt_execution_summary"}
    if not isinstance(summary, dict):
        return {**base_out, "basis": "invalid_execution_summary"}

    stages = summary.get("stages") if isinstance(summary.get("stages"), dict) else {}
    test_stage = stages.get("生成后测试") if isinstance(stages.get("生成后测试"), dict) else {}
    if test_stage.get("timed_out") or test_stage.get("cancelled") or test_stage.get("interrupted"):
        return {**base_out, "basis": "execution_aborted_mid_run"}

    metrics = summary.get("metrics") if isinstance(summary.get("metrics"), dict) else {}
    matcher = build_test_file_matcher(gen_list, ext_list)

    case_reports_found = 0
    corrupt_or_partial_report = False
    # 跨报告去重：(bucket, matched_file, classname, case_name) -> outcome
    dedup_cases: dict[tuple[str, str, str, str], str] = {}
    outcome_conflict = False
    unmapped_records: set[tuple[str, str, str]] = set()

    outcome_rank = {"errors": 4, "failed": 3, "skipped": 2, "passed": 1}

    for rep_name, report in metrics.items():
        if not isinstance(report, dict):
            continue
        if report.get("invalid_test_counts") or report.get("partial") is True:
            corrupt_or_partial_report = True
        integrity = report.get("integrity") if isinstance(report.get("integrity"), dict) else {}
        if integrity and integrity.get("complete") is False:
            corrupt_or_partial_report = True
        cases = report.get("test_cases")
        if not isinstance(cases, list):
            continue
        # 注意：Mocha aggregate-only 报告可能 test_cases=[] 但 tests>0
        if not cases and int(report.get("tests") or 0) > 0:
            continue
        structured_case_report = (
            report.get("aggregate") is not True
            and report.get("type") in {"JUnit XML", "Jest/Vitest JSON", "Mocha JSON", "TRX", "TestNG XML"}
        )
        if structured_case_report and (cases or int(report.get("tests") or 0) == 0 or "test_counts" in report):
            case_reports_found += 1
        for case in cases:
            if not isinstance(case, dict):
                continue
            c_file = str(case.get("file") or "")
            c_cls = str(case.get("classname") or "")
            c_name = str(case.get("name") or "").strip()
            c_outcome = str(case.get("outcome") or "").strip().lower()
            if not c_name or c_outcome not in outcome_rank:
                continue
            bucket, matched_rel = matcher(c_file, c_cls)
            if bucket in {"unmapped", "ambiguous"}:
                unmapped_records.add((_norm_rel(c_file), c_cls, c_name))
                continue
            key = (bucket, matched_rel, c_cls, c_name)
            prev = dedup_cases.get(key)
            if prev is not None and prev != c_outcome:
                outcome_conflict = True
                if outcome_rank[c_outcome] > outcome_rank[prev]:
                    dedup_cases[key] = c_outcome
            else:
                dedup_cases[key] = c_outcome

    if corrupt_or_partial_report or outcome_conflict:
        return {
            **base_out,
            "unmapped_test_count": len(unmapped_records),
            "basis": "corrupt_or_incomplete_test_report",
        }

    if case_reports_found > 0:
        gen_cases = [(k, v) for k, v in dedup_cases.items() if k[0] == "generated"]
        ext_cases = [(k, v) for k, v in dedup_cases.items() if k[0] == "existing"]
        unmapped_cnt = len(unmapped_records)

        # 若存在无法归属到新/旧测试文件的记录，而未能确认新测试归属，则拒绝伪造精确计数
        if unmapped_cnt > 0 and not gen_cases:
            return {
                **base_out,
                "existing_test_count": len(ext_cases),
                "unmapped_test_count": unmapped_cnt,
                "basis": "unmapped_cases_prevent_exact_attribution",
            }

        passed_new = sum(1 for _, out in gen_cases if out == "passed")
        failed_new = sum(1 for _, out in gen_cases if out in {"failed", "errors"})
        skipped_new = sum(1 for _, out in gen_cases if out == "skipped")
        discovered_new = len(gen_cases)
        executed_new = passed_new + failed_new
        matched_base_funcs = {_base_test_function_name(k[3]) for k, _ in gen_cases if _base_test_function_name(k[3])}
        unexecuted_new = max(0, static_total - len(matched_base_funcs)) + skipped_new if discovered_new == 0 else (
            max(0, static_total - len(matched_base_funcs)) + skipped_new
        )
        return {
            **base_out,
            "existing_test_count": len(ext_cases),
            "discovered_new_test_count": discovered_new,
            "executed_new_test_count": executed_new,
            "passed_new_test_count": passed_new,
            "failed_new_test_count": failed_new,
            "skipped_new_test_count": skipped_new,
            "unexecuted_new_test_count": unexecuted_new,
            "unmapped_test_count": unmapped_cnt,
            "count": passed_new,
            "status": "exact",
            "basis": "verified_case_records",
            "estimated": False,
            "mapping_reliable": unmapped_cnt == 0,
        }

    # 若主报告没有逐例 XML/JSON（如 Node.js `node --test` 纯控制台摘要）：
    # 1) 若我们有同一快照上的 Suite C（generated_only）独立执行结果，则直接使用 Suite C 的真实执行计数！
    if isinstance(generated_only_suite, Mapping) and generated_only_suite.get("counts_reliable") is True:
        c_counts = generated_only_suite.get("test_counts") or {}
        p_new = int(c_counts.get("passed") or 0)
        f_new = int(c_counts.get("failed") or 0) + int(c_counts.get("errors") or 0)
        s_new = int(c_counts.get("skipped") or 0)
        disc_new = p_new + f_new + s_new
        exec_new = p_new + f_new
        unexec_new = max(0, static_total - disc_new) + s_new
        return {
            **base_out,
            "discovered_new_test_count": disc_new,
            "executed_new_test_count": exec_new,
            "passed_new_test_count": p_new,
            "failed_new_test_count": f_new,
            "skipped_new_test_count": s_new,
            "unexecuted_new_test_count": unexec_new,
            "count": p_new,
            "status": "exact",
            "basis": "generated_only_suite_execution",
            "estimated": False,
            "mapping_reliable": True,
        }

    # 2) 若原项目完全没有既有测试文件（ext_list 为空），且控制台可信完整解析出了 test_counts：
    text_counts = summary.get("text_test_counts")
    text_analysis = summary.get("text_test_analysis") if isinstance(summary.get("text_test_analysis"), dict) else {}
    if not ext_list and isinstance(text_counts, dict) and (not text_analysis or text_analysis.get("status") == "ok"):
        exit_code = test_stage.get("exit_code")
        p_new = int(text_counts.get("passed") or 0)
        f_new = int(text_counts.get("failed") or 0) + int(text_counts.get("errors") or 0)
        s_new = int(text_counts.get("skipped") or 0)
        disc_new = p_new + f_new + s_new
        # 退出码非 0 但统计出 0 失败 → 可能是中途退出，拒绝采信
        if exit_code not in (0, None) and f_new == 0:
            return {**base_out, "existing_test_count": 0, "basis": "nonzero_exit_without_failure_detail"}
        exec_new = p_new + f_new
        unexec_new = max(0, static_total - disc_new) + s_new
        return {
            **base_out,
            "existing_test_count": 0,
            "discovered_new_test_count": disc_new,
            "executed_new_test_count": exec_new,
            "passed_new_test_count": p_new,
            "failed_new_test_count": f_new,
            "skipped_new_test_count": s_new,
            "unexecuted_new_test_count": unexec_new,
            "count": p_new,
            "status": "exact",
            "basis": "empty_baseline_verified_console_counts",
            "estimated": False,
            "mapping_reliable": True,
        }

    # 3) 存在既有项目测试且无逐例文件映射证据 → 明确标记 unknown / null，严禁由总通过率推断！
    return {
        **base_out,
        "basis": "aggregate_only_with_existing_tests_unverifiable" if ext_list else "missing_verifiable_test_report",
    }


# ---------------------------------------------------------------------------
# 二、详细行/分支覆盖集合解析与集合差集贡献（P2-08）
# ---------------------------------------------------------------------------

def _empty_file_sets() -> dict[str, Any]:
    return {
        "executable_lines": set(),
        "covered_lines": set(),
        "executable_branches": set(),
        "covered_branches": set(),
        "line_branch_counts": {},  # line_no -> (covered_count, total_count) for JaCoCo/Cobertura count-only formats
        "has_explicit_branch_ids": False,
        "has_branch_data": False,
    }


def parse_coverage_file_sets(path: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """解析单个覆盖率报告文件，返回 (per_file_sets, branch_supported)。"""
    path = Path(path)
    suffix = path.suffix.lower()
    files: dict[str, dict[str, Any]] = {}
    branch_supported = False

    def bucket(raw_name: str) -> dict[str, Any]:
        return files.setdefault(_norm_rel(raw_name), _empty_file_sets())

    try:
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
            if not isinstance(data, dict):
                return {}, False
            # 1) coverage.py JSON: {"meta": {"branch_coverage": ...}, "files": {...}}
            if isinstance(data.get("files"), dict):
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                meta_branch = bool(meta.get("branch_coverage"))
                if meta_branch:
                    branch_supported = True
                for name, item in data["files"].items():
                    if not isinstance(item, dict):
                        continue
                    summary = item.get("summary")
                    if not (isinstance(summary, dict) and {"covered_lines", "num_statements"} <= summary.keys()):
                        continue
                    b = bucket(name)
                    exec_lines = {int(x) for x in (item.get("executed_lines") or []) if isinstance(x, int)}
                    miss_lines = {int(x) for x in (item.get("missing_lines") or []) if isinstance(x, int)}
                    b["covered_lines"].update(exec_lines)
                    b["executable_lines"].update(exec_lines | miss_lines)
                    if "executed_branches" in item or "missing_branches" in item:
                        branch_supported = True
                        b["has_branch_data"] = True
                        b["has_explicit_branch_ids"] = True
                        for arc in item.get("executed_branches") or []:
                            if isinstance(arc, (list, tuple)) and len(arc) == 2:
                                bid = f"{arc[0]}->{arc[1]}"
                                b["covered_branches"].add(bid)
                                b["executable_branches"].add(bid)
                        for arc in item.get("missing_branches") or []:
                            if isinstance(arc, (list, tuple)) and len(arc) == 2:
                                bid = f"{arc[0]}->{arc[1]}"
                                b["executable_branches"].add(bid)
                    elif meta_branch or int(summary.get("num_branches") or 0) > 0:
                        branch_supported = True
                        b["has_branch_data"] = True
                        cb = int(summary.get("covered_branches") or 0)
                        nb = int(summary.get("num_branches") or 0)
                        b["line_branch_counts"][0] = (cb, nb)
                return files, branch_supported

            # 2) Istanbul coverage-final.json
            for name, item in data.items():
                if not isinstance(item, dict) or not isinstance(item.get("statementMap"), dict):
                    continue
                b = bucket(name)
                statements = item["statementMap"]
                counts = item.get("s") or {}
                line_hits: dict[int, bool] = {}
                for key, smeta in statements.items():
                    start = (smeta or {}).get("start") or {}
                    ln = int(start.get("line") or 0)
                    if ln <= 0:
                        continue
                    hit = int(counts.get(key, 0) or 0) > 0
                    line_hits[ln] = line_hits.get(ln, False) or hit
                for ln, hit in line_hits.items():
                    b["executable_lines"].add(ln)
                    if hit:
                        b["covered_lines"].add(ln)
                branches = item.get("branchMap")
                branch_counts = item.get("b") or {}
                if isinstance(branches, dict):
                    branch_supported = True
                    b["has_branch_data"] = True
                    b["has_explicit_branch_ids"] = True
                    for bkey, bmeta in branches.items():
                        ln = int((bmeta or {}).get("line") or ((bmeta or {}).get("loc") or {}).get("start", {}).get("line") or 0)
                        values = branch_counts.get(bkey) or []
                        for arm_idx, val in enumerate(values):
                            bid = f"{ln}:{bkey}:{arm_idx}"
                            b["executable_branches"].add(bid)
                            if int(val or 0) > 0:
                                b["covered_branches"].add(bid)
            return files, branch_supported

        if suffix == ".info":
            from . import lcov
            text = path.read_text(encoding="utf-8", errors="replace")
            for name, data, lines, branches in lcov.files(text):
                # Never infer a positional delta from a differing file summary.
                if data.get("lcov_detail"):
                    return {}, False
                b = bucket(name)
                b["executable_lines"].update(lines)
                b["covered_lines"].update(n for n, hit in lines.items() if hit)
                if branches:
                    branch_supported = True
                    b["has_branch_data"] = True
                    b["has_explicit_branch_ids"] = True
                    for (number, block, branch), hit in branches.items():
                        bid = f"{number}:{block}:{branch}"
                        b["executable_branches"].add(bid)
                        if hit:
                            b["covered_branches"].add(bid)
            return files, branch_supported

        if suffix == ".xml":
            root = ElementTree.parse(path).getroot()
            for node in root.iter():
                node.tag = node.tag.split("}")[-1]
            if root.tag == "report":
                # JaCoCo XML（原生支持行级分支计数 cb/mb）
                branch_supported = True
                for package in root.findall(".//package"):
                    prefix = package.get("name") or ""
                    for sfile in package.findall("sourcefile"):
                        fname = "/".join(filter(None, (prefix, sfile.get("name") or "")))
                        b = bucket(fname)
                        b["has_branch_data"] = True
                        for row in sfile.findall("line"):
                            nr = int(row.get("nr", 0) or 0)
                            mi = int(row.get("mi", 0) or 0)
                            ci = int(row.get("ci", 0) or 0)
                            mb = int(row.get("mb", 0) or 0)
                            cb = int(row.get("cb", 0) or 0)
                            if nr > 0 and (mi > 0 or ci > 0):
                                b["executable_lines"].add(nr)
                                if ci > 0:
                                    b["covered_lines"].add(nr)
                            if nr > 0 and (cb + mb) > 0:
                                prev_cb, prev_tb = b["line_branch_counts"].get(nr, (0, 0))
                                b["line_branch_counts"][nr] = (max(prev_cb, cb), max(prev_tb, cb + mb))
                return files, branch_supported
            if root.tag == "coverage":
                # Cobertura XML
                if root.get("branches-valid") is not None or root.get("branch-rate") is not None:
                    branch_supported = True
                for cls in root.iter("class"):
                    fname = cls.get("filename")
                    if not fname:
                        continue
                    b = bucket(fname)
                    for row in cls.findall("./lines/line"):
                        nr = int(row.get("number", 0) or 0)
                        hits = int(row.get("hits", 0) or 0)
                        if nr <= 0:
                            continue
                        b["executable_lines"].add(nr)
                        if hits > 0:
                            b["covered_lines"].add(nr)
                        if str(row.get("branch") or "").lower() == "true" or row.get("condition-coverage"):
                            branch_supported = True
                            b["has_branch_data"] = True
                            cond = row.get("condition-coverage") or ""
                            m = re.search(r"\((\d+)/(\d+)\)", cond)
                            if m:
                                cb, tb = int(m.group(1)), int(m.group(2))
                                prev_cb, prev_tb = b["line_branch_counts"].get(nr, (0, 0))
                                b["line_branch_counts"][nr] = (max(prev_cb, cb), max(prev_tb, tb))
                return files, branch_supported
    except Exception:  # noqa: BLE001
        return {}, False
    return {}, False


def is_coverage_helper(raw_path: str) -> bool:
    path = PurePosixPath(_norm_rel(raw_path).casefold())
    return path.name in {"utt_subtest_observer.py", "utt_attrib_plugin.py"} or "_utt_trace" in path.parts


def project_coverage_risk(feedback: Mapping[str, Any], contribution: Mapping[str, Any]) -> dict[str, bool] | None:
    """Only flag concrete evidence in saved artifacts. Never recalculate legacy scores."""
    names = set()
    rows = feedback.get("coverage_project_totals")
    if isinstance(rows, list):
        names.update(row["file"] for row in rows if isinstance(row, dict) and isinstance(row.get("file"), str))
    for key in ("scopes", "before_repair_scopes"):
        scopes = contribution.get(key)
        project = scopes.get("project") if isinstance(scopes, dict) else None
        files = project.get("files_in_scope") if isinstance(project, dict) else None
        if isinstance(files, list):
            names.update(name for name in files if isinstance(name, str))
    helpers = any(map(is_coverage_helper, names))
    tests = any(_is_test_rel_path(n) for n in names if not is_coverage_helper(n))
    return {"instrumentation": helpers, "tests": tests} if helpers or tests else None


def project_coverage_sources(root: Path) -> list[str]:
    """Use the source inventory of the project snapshot, never the report as its own allow-list."""
    from . import project_scale
    try:
        analysis = project_scale.analyze_project(root)
    except (OSError, ValueError, RecursionError):
        return []
    if analysis.get("incomplete"):
        return []
    return [_norm_rel(f["path"]) for f in analysis.get("files", []) if f.get("path")]


class CoverageSourceIndex:
    """Resolve only known sources. Suffixes must be unique for relocated builds and package paths."""
    def __init__(self, known_source_files: Iterable[str]):
        self.sources: set[str] = set()
        self.by_name: dict[str, set[str]] = {}
        for source in known_source_files:
            name = _norm_rel(source)
            if not name or is_coverage_helper(name) or _is_test_rel_path(name):
                continue
            self.sources.add(name)
            self.by_name.setdefault(name.rsplit("/", 1)[-1], set()).add(name)

    def resolve(self, raw_path: str, scope: str = "") -> str | None:
        norm = _norm_rel(raw_path)
        if not norm or is_coverage_helper(norm) or _is_test_rel_path(norm) or ".." in norm.split("/"):
            return None
        if norm in self.sources:
            return norm
        candidates = self.by_name.get(norm.rsplit("/", 1)[-1], ())
        # Paths from staging or tool-specific module prefixes.
        matched = [s for s in candidates if norm.endswith("/" + s)]
        if matched:
            return max(matched, key=len)
        # JaCoCo and similar reports can omit the module and source directory.
        partial = [s for s in candidates if s.endswith("/" + norm)]
        if len(partial) > 1 and scope:
            prefix = _norm_rel(scope) + "/"
            partial = [s for s in partial if s.startswith(prefix)]
        return partial[0] if len(partial) == 1 else None


def _canonicalize_cov_path(raw_path: str, known_source_files: Iterable[str]) -> str | None:
    return CoverageSourceIndex(known_source_files).resolve(raw_path)


def _coverage_candidates(root: Path) -> list[Path]:
    candidates: list[Path] = []
    patterns = (
        "coverage.json", "**/coverage.json",
        "**/jacoco.xml", "**/target/site/jacoco/jacoco.xml", "**/build/reports/jacoco/**/*.xml",
        "**/coverage/jacoco/**/*.xml",
        "**/lcov.info", "**/coverage-final.json",
        "**/cover.out", "**/coverage.out",
        "**/cobertura-coverage.xml", "**/coverage.cobertura.xml", "**/coverage.xml",
    )
    seen_paths: set[Path] = set()
    for pat in patterns:
        for hit in sorted(root.glob(pat)):
            try:
                resolved = hit.resolve()
            except OSError:
                continue
            if (resolved in seen_paths or not hit.is_file() or resolved != hit.absolute()
                    or not resolved.is_relative_to(root.resolve()) or hit.stat().st_nlink != 1
                    or any(p.lower() in {"node_modules", ".venv", "venv", ".git"}
                           for p in hit.relative_to(root).parts)):
                continue
            seen_paths.add(resolved)
            candidates.append(hit)
    return candidates


def _report_stamp(path):
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def collect_coverage_snapshot_from_dir(
    work_or_artifacts_dir: Path,
    *,
    known_source_files: Iterable[str],
    previous: Mapping | None = None,
) -> dict[str, Any]:
    """只采用本次执行产出的覆盖率报告，忽略随项目一起复制的旧报告。"""
    root = Path(work_or_artifacts_dir)
    if not root.is_dir():
        return {"available": False, "branch_supported": False, "files": {}, "report_files": []}
    candidates = [p for p in _coverage_candidates(root)
                  if not previous or previous.get(p) != _report_stamp(p)]

    index = CoverageSourceIndex(known_source_files)
    merged: dict[str, dict[str, Any]] = {}
    any_report = False
    any_branch = False
    used_reports: list[str] = []
    statements = {}

    for report_path in candidates:
        if report_path.suffix == ".out":
            import project_runner as runner
            try:
                blocks = runner.go_coverage_blocks(report_path)
            except (OSError, ValueError):
                return {"available": False, "files": {}, "branch_supported": False, "report_files": []}
            for (file, *span), (size, hits) in blocks.items():
                source = index.resolve(file)
                if not source or not size:
                    continue
                key = (source, *span)
                old = statements.get(key)
                if old and old[0] != size:
                    return {"available": False, "files": {}, "branch_supported": False, "report_files": []}
                statements[key] = (size, hits > 0 or bool(old and old[1]))
            used_reports.append(report_path.relative_to(root).as_posix())
            continue
        parsed, br_ok = parse_coverage_file_sets(report_path)
        if not parsed:
            continue
        any_report = True
        try:
            used_reports.append(report_path.relative_to(root).as_posix())
        except ValueError:
            used_reports.append(report_path.name)
        for raw_file, item in parsed.items():
            canon = index.resolve(raw_file)
            if not canon:
                continue
            if br_ok and item.get("has_branch_data"):
                any_branch = True
            dest = merged.setdefault(canon, _empty_file_sets())
            dest["executable_lines"].update(item["executable_lines"])
            dest["covered_lines"].update(item["covered_lines"])
            if item["has_explicit_branch_ids"]:
                dest["has_explicit_branch_ids"] = True
                dest["has_branch_data"] = True
                dest["executable_branches"].update(item["executable_branches"])
                dest["covered_branches"].update(item["covered_branches"])
            elif item["line_branch_counts"]:
                dest["has_branch_data"] = True
                for ln, (cb, tb) in item["line_branch_counts"].items():
                    old_cb, old_tb = dest["line_branch_counts"].get(ln, (0, 0))
                    dest["line_branch_counts"][ln] = (max(old_cb, cb), max(old_tb, tb))

    # JaCoCo/Cobertura 的每行计数槽位仅用于计数。它们没有可跨次追踪的分支身份。
    for canon, dest in merged.items():
        if not dest["has_explicit_branch_ids"] and dest["line_branch_counts"]:
            for ln, (cb, tb) in sorted(dest["line_branch_counts"].items()):
                for idx in range(tb):
                    bid = f"L{ln}:B{idx}"
                    dest["executable_branches"].add(bid)
                    if idx < cb:
                        dest["covered_branches"].add(bid)

    if statements:
        # A mixed line and statement denominator is never comparable.
        return {"available": not merged, "unit": "statement", "statement_blocks": statements,
                "files": {}, "branch_supported": False, "report_files": used_reports}
    return {
        "available": any_report and bool(merged), "unit": "line",
        "branch_supported": any_branch,
        "files": merged,
        "report_files": used_reports,
    }


def _branch_line_number(branch_id: str) -> int | None:
    """从规范化分支 ID（如 '12->15'、'12:0:1'、'L12:B0'）提取源行号，用于函数/类行号范围过滤。"""
    text = str(branch_id or "")
    if text.startswith("L") and ":" in text:
        num = text[1:].split(":", 1)[0]
        return int(num) if num.isdigit() else None
    if "->" in text:
        head = text.split("->", 1)[0].lstrip("-")
        return int(head) if head.isdigit() else None
    if ":" in text:
        head = text.split(":", 1)[0]
        return int(head) if head.isdigit() else None
    return None


def _statement_contribution(a, b, c, predicate, span, baseline_available, comparable):
    def scoped(suite):
        return {key: value for key, value in (suite or {}).get("statement_blocks", {}).items()
                if predicate(key[0]) and (span is None or (span[0] <= key[1] and key[3] <= span[1]))}

    before, combined, generated = map(scoped, (a, b, c))
    dimensions = {k: v[0] for k, v in combined.items()}
    def same(blocks):
        return dimensions == {k: v[0] for k, v in blocks.items()}

    def covered(blocks):
        return sum(size for size, hit in blocks.values() if hit)

    empty = bool(a.get("empty_baseline"))
    matches = baseline_available and (empty or same(before))
    ok = bool(comparable and matches and combined)
    total = sum(dimensions.values())
    added = sum(size for key, (size, hit) in combined.items() if hit and not before.get(key, (0, False))[1])
    return {"available": bool(total), "comparable": ok, "files_in_scope": sorted({k[0] for k in combined}),
            "line": {"available": False}, "branch": {"available": False},
            "statement": {"available": bool(total), "comparable": ok, "denominator": total,
                          "combined_covered_count": covered(combined),
                          "baseline_covered_count": covered(before) if matches else None,
                          "generated_only_covered_count": covered(generated) if same(generated) else None,
                          "added_count": added if ok else None}}


def compute_scope_contribution(
    suite_a: Mapping[str, Any],
    suite_b: Mapping[str, Any],
    *,
    suite_c: Mapping[str, Any] | None = None,
    file_predicate: Callable[[str], bool],
    line_span: tuple[int, int] | None = None,
    baseline_available: bool = True,
    comparable: bool = True,
) -> dict[str, Any]:
    """在统一分母上计算某一范围（target / file / module / project）的行与分支覆盖率集合差集贡献。

    comparable=False（原始基线异常/不可用等）时：保留观测到的覆盖计数与百分比，
    但将 added_*/percent_delta 等“提升”字段置为 None，并把原始观测差放入 observed_delta 仅供查看，
    避免将不可靠基线差值当作正常提升参与统计。
    """
    if not suite_b.get("available"):
        return {
            "available": False,
            "comparable": False,
            "reason": "no_coverage_evidence",
            "line": {
                "available": False,
                "reason": "no_coverage_evidence",
                "denominator": None,
                "baseline_covered_count": None,
                "baseline_percent": None,
                "combined_covered_count": None,
                "combined_percent": None,
                "generated_only_covered_count": None,
                "generated_only_percent": None,
                "added_lines": None,
                "added_count": None,
                "percent_delta": None,
            },
            "branch": {
                "available": False,
                "reason": "no_coverage_evidence",
                "denominator": None,
                "baseline_covered_count": None,
                "baseline_percent": None,
                "combined_covered_count": None,
                "combined_percent": None,
                "generated_only_covered_count": None,
                "generated_only_percent": None,
                "added_branches": None,
                "added_count": None,
                "percent_delta": None,
            },
        }

    if suite_b.get("unit") == "statement":
        return _statement_contribution(suite_a, suite_b, suite_c, file_predicate, line_span,
                                       baseline_available, comparable)
    # B defines the observed scope. Incomplete A or C reports cannot expand B's
    # denominator or turn unreported source files into zero-hit observations.
    scoped_files = sorted(f for f in (suite_b.get("files") or {}) if file_predicate(f))
    empty_baseline = bool(suite_a.get("empty_baseline"))

    def metric(key: str) -> dict[str, Any]:
        is_branch = key == "branches"
        items_key = "added_" + key

        def collect(suite):
            executable, hits = set(), set()
            for path, record in ((suite or {}).get("files") or {}).items():
                if not file_predicate(path):
                    continue
                for item in record.get("executable_" + key, ()):
                    if line_span is not None:
                        number = _branch_line_number(item) if is_branch else item
                        if number is None or not line_span[0] <= number <= line_span[1]:
                            continue
                    identity = (path, item)
                    executable.add(identity)
                    if item in record.get("covered_" + key, ()):
                        hits.add(identity)
            return executable, hits

        space, combined = collect(suite_b)
        original, baseline = collect(suite_a)
        generated_space, generated = collect(suite_c)
        supported = not is_branch or bool(suite_b.get("branch_supported"))
        available = supported and bool(space)
        matches = available and baseline_available and (empty_baseline or (
            suite_a.get("available", True) and original == space
            and (not is_branch or suite_a.get("branch_supported"))))
        if empty_baseline:
            baseline = set()
        c_matches = (available and suite_c and suite_c.get("available") and generated_space == space
                     and (not is_branch or suite_c.get("branch_supported")))
        ok = bool(comparable and matches)
        reason = ""
        if not supported:
            reason = "branch_coverage_not_supported_by_tool"
        elif not available:
            reason = "no_" + key + "_in_scope"
        elif not matches:
            reason = "source_scope_mismatch" if baseline_available else "baseline_coverage_unavailable"

        count_only = False
        if is_branch and matches:
            for path in scoped_files:
                a = (suite_a.get("files") or {}).get(path, {})
                b = suite_b["files"][path]
                if b.get("has_explicit_branch_ids"):
                    continue
                for number, (hit, total) in b.get("line_branch_counts", {}).items():
                    if line_span and not line_span[0] <= number <= line_span[1]:
                        continue
                    count_only = True
                    previous = 0 if empty_baseline else a.get("line_branch_counts", {}).get(number, (0, 0))[0]
                    # Partial counts in both reports give no intersection size.
                    if 0 < previous < total and 0 < hit < total:
                        ok = False
                        reason = "branch_identity_unavailable"

        def percent(items):
            return round(100.0 * len(items) / len(space), 2)

        added = sorted(combined - baseline) if matches else []
        delta = {
            items_key: [(value if len(scoped_files) == 1 else f"{path}:{value}")
                        for path, value in added] if matches and not count_only else None,
            "added_count": len(added) if matches and reason != "branch_identity_unavailable" else None,
            "percent_delta": round(percent(combined) - percent(baseline), 2) if matches else None,
        }
        result = {
            "available": available, "reason": reason, "comparable": ok,
            "denominator": len(space) if supported else None,
            "baseline_covered_count": len(baseline) if matches else None,
            "baseline_percent": percent(baseline) if matches else None,
            "combined_covered_count": len(combined) if available else None,
            "combined_percent": percent(combined) if available else None,
            "generated_only_covered_count": len(generated) if c_matches else None,
            "generated_only_percent": percent(generated) if c_matches else None,
            **{name: value if ok else None for name, value in delta.items()},
        }
        if not ok and matches and reason != "branch_identity_unavailable":
            result["observed_delta"] = {**delta, "note": "原始观测差仅供核查，基线或合并执行异常，不能视为覆盖提升。"}
        return result

    line = metric("lines")
    branch = metric("branches")
    return {
        "available": line["available"] or branch["available"],
        "comparable": line["comparable"] if line["available"] else branch["comparable"],
        "files_in_scope": scoped_files,
        "line_span": list(line_span) if line_span else None,
        "line": line,
        "branch": branch,
    }


def _scope_predicates_v351(focus_files: Iterable[str]) -> dict[str, Callable[[str], bool]]:
    focus = [_norm_rel(f) for f in focus_files if _norm_rel(f)]
    focus_dirs = {str(PurePosixPath(f).parent).strip(".") for f in focus}
    focus_dirs.discard("")

    def _matches_focus(rel: str) -> bool:
        rf = _norm_rel(rel)
        if not focus:
            return True
        # Suite snapshots already use project-relative, indexed filenames.
        return rf in focus

    def _matches_module(rel: str) -> bool:
        rf = _norm_rel(rel)
        if not focus:
            return True
        if _matches_focus(rf):
            return True
        parent = str(PurePosixPath(rf).parent).strip(".")
        return bool(parent and any(parent == d or parent.startswith(d + "/") for d in focus_dirs))

    return {
        "target": _matches_focus,
        "file": _matches_focus,
        "module": _matches_module,
        "project": lambda _rel: True,
    }


def _recorded_selector(cmd, files, evidence):
    """Restrict common runners to files and cases observed in this selected attempt."""
    if not isinstance(evidence, dict) or set(evidence) != set(files):
        return None
    names = []
    for file in files:
        records = evidence[file]
        if not isinstance(records, list) or not records:
            return None
        for item in records:
            if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                    or item.get("outcome") not in ("passed", "failed", "errors", "skipped")
                    or not str(item.get("report", "")).startswith("test/")):
                return None
            names.append(item["name"])
    if len(set(names)) != len(names) or sum(map(len, names)) > 4096:
        return None
    executable = Path(cmd[0]).stem.lower()
    if executable == "go" and cmd[1:2] == ["test"]:
        # Do not allow an identically named test in a second package.
        if (len(cmd) < 3 or not re.fullmatch(r"\.|(?:\./)?[\w-]+(?:/[\w-]+)*", cmd[-1])
                or any(t not in {"-v", "-coverprofile=cover.out"} for t in cmd[2:-1])
                or not all(re.fullmatch(r"Test[A-Z0-9_]\w*", n) and n != "TestMain" for n in names)
                or not all(f.endswith("_test.go") and PurePosixPath(f).parent == PurePosixPath(cmd[-1]) for f in files)):
            return None
        args = cmd[:-1] + ([] if "-v" in cmd else ["-v"])
        return args + ["-run", "^(" + "|".join(names) + ")$", cmd[-1]]
    if executable == "dotnet" and cmd[1:2] == ["test"]:
        if (not all(f.endswith(".cs") for f in files)
                or not all(re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", n) for n in names)
                or any(t.lower().startswith(("--filter", "-t", "--settings", "-s", "/p:", "-p:", "@"))
                       or t == "--" for t in cmd[2:])
                or len([t for t in cmd if t.endswith(".csproj")]) != 1):
            return None
        return cmd + ["--filter", "|".join("FullyQualifiedName=" + n for n in names)]
    if executable == "cargo" and cmd[1:] == ["llvm-cov", "--lcov", "--output-path", "lcov.info"]:
        if all(re.fullmatch(r"tests/[\w-]+\.rs", f) for f in files):
            return cmd + [t for f in files for t in ("--test", PurePosixPath(f).stem)]
    return None


_VITEST_COVERAGE = ["test", "--", "--coverage", "--coverage.reporter=lcov"]


def _node_dependency_project(staged, configured):
    """Only reuse installed modules from the matching source of this saved execution."""
    if not configured:
        return None
    current = Path(configured)
    if not (current / "node_modules").is_dir():
        return None
    import project_runner as runner
    for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml",
                 "yarn.lock", "bun.lock", "bun.lockb"):
        original, live = Path(staged) / name, current / name
        if name != "package.json" and not any(os.path.lexists(p) for p in (original,live)):
            continue
        if all(p.is_file() and not runner._is_link_like(p) for p in (original, live)):
            with original.open("rb") as left, live.open("rb") as right:
                if hashlib.file_digest(left, "sha256").digest() == hashlib.file_digest(right, "sha256").digest():
                    continue
        raise ValueError("项目的依赖声明或锁文件与本轮快照不符，请恢复原依赖后再核算。")
    return current


def _vitest_exact(run, records, files):
    """Reject empty, partial and ambiguous Vitest substring matches."""
    if (not isinstance(records, dict) or set(records) != set(files)
            or not run.get("counts_reliable") or not run.get("vitest_rows")):
        return False
    expected = Counter()
    for path, items in records.items():
        if not isinstance(items, list) or not items:
            return False
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                    or not item["name"] or not str(item.get("report", "")).startswith("test/")):
                return False
            expected[path, item["name"]] += 1
    rows = run["vitest_rows"]
    if Counter((r["file"], r["name"]) for r in rows) != expected:
        return False
    outcomes = Counter(r["outcome"] for r in rows)
    counts = run.get("test_counts") or {}
    return all(counts.get(k, 0) == outcomes[k] for k in ("passed", "failed", "errors", "skipped"))


def _node_script_selector(cmd, files, project):
    """Recognise one literal node:test command without interpreting a shell program."""
    if not project:
        return None
    import project_runner as runner
    scripts, packages = runner.package_scripts(project)
    if cmd[1:] == _VITEST_COVERAGE:
        if ("vitest" in packages and scripts.get("test", "").strip() in {"vitest", "vitest run", "vitest --run"}
                and not ({"pretest", "posttest"} & scripts.keys())
                and not any(Path(project).glob("vite*.config.*"))
                and all(re.fullmatch(r"[\w][\w./-]*\.(?:test|spec)\.[cm]?[jt]sx?", f)
                        and ".." not in PurePosixPath(f).parts for f in files)):
            # Vitest path filters can match a substring. Check the actual JSON
            # reporter against this attempt before accepting the measurement.
            return [*cmd, *files]
        return None
    if cmd[1:] != ["run", "coverage"] or {"precoverage", "postcoverage"} & scripts.keys():
        return None
    m = re.fullmatch(
        r'node( --experimental-strip-types)? --test --experimental-test-coverage '
        r'--test-reporter=lcov --test-reporter-destination=lcov\.info '
        r'(["\']?)([\w/-]+/\*\.test\.[jt]s)\2', scripts.get("coverage", ""))
    if not m or not all(re.fullmatch(r"[\w/-]+/[\w.-]+\.test\.[jt]s", f)
                        and PurePosixPath(f).parent == PurePosixPath(m[3]).parent
                        and PurePosixPath(f).match(m[3]) for f in files):
        return None
    return (["node"] + (["--experimental-strip-types"] if m[1] else [])
            + ["--test", "--experimental-test-coverage", "--test-reporter=spec",
               "--test-reporter-destination=stdout", "--test-reporter=lcov",
               "--test-reporter-destination=lcov.info", *files])


def _targeted_commands_for_generated_files(
    commands: list[list[str]],
    generated_files: list[str],
    framework: str,
    *,
    evidence=None,
    project=None,
) -> list[list[str]] | None:
    """为 Suite C（仅新生成测试套件）推导针对性测试/覆盖率命令（不修改原命令对象）。"""
    if not commands or not generated_files:
        return None
    if len(commands) == 1 and commands[0]:
        cmd = list(commands[0])
        executable = Path(cmd[0]).stem.lower()
        if executable in {"go", "dotnet", "cargo"}:
            selected = _recorded_selector(cmd, generated_files, evidence)
            return [selected] if selected else None
        if executable == "npm":
            selected = _node_script_selector(cmd, generated_files, project)
            return [selected] if selected else None
    fw = str(framework or "").lower()
    out: list[list[str]] = []
    adapted = False
    for cmd in commands:
        tokens = [str(t) for t in cmd]
        lower_tokens = [t.lower() for t in tokens]
        pytest_idx = next((i for i, t in enumerate(lower_tokens)
                           if Path(t).stem in {"pytest", "py.test"} and (i == 0 or tokens[i-1] == "-m")), None)
        if pytest_idx is not None:
            # A positional path would run the original tests too. Do not guess
            # whether an unknown option consumes the next argument.
            value_next = False
            for token in tokens[pytest_idx+1:]:
                if value_next:
                    value_next = False
                elif token in {"-o", "-c", "-p", "--override-ini", "--junitxml", "--rootdir",
                               "--cov", "--cov-report", "--cov-config", "--basetemp", "--ignore"}:
                    value_next = True
                elif not token.startswith("-") or token == "--":
                    return None
            if value_next:
                return None
            new_cmd = tokens + list(generated_files)
            out.append(new_cmd)
            adapted = True
        elif len(tokens) >= 2 and Path(tokens[0]).stem.lower() in {"node", "nodejs"} and "--test" in tokens:
            # node --test [flags...] -> 替换为显式 generated_files
            if any(not t.startswith("-") for t in tokens[1:]):
                return None
            new_cmd = tokens + list(generated_files)
            out.append(new_cmd)
            adapted = True
        elif tokens and Path(tokens[0]).stem.lower() in {"gradle", "gradlew"}:
            # Limit only a single standard Java test task. An unknown task or an
            # existing --tests selector could silently add the original suite.
            if len(commands) != 1 or tokens[1:] not in (["test"], ["test", "--init-script", ".agent-jacoco.init.gradle"]):
                return None
            new_cmd = list(tokens)
            for rel in generated_files:
                match = re.fullmatch(r"(?:[\w.-]+/)*src/test/java/([\w$]+(?:/[\w$]+)*)\.java", _norm_rel(rel))
                if not match:
                    return None
                new_cmd.extend(["--tests", match[1].replace("/", ".")])
            out.append(new_cmd)
            adapted = True
        elif "mvn" in fw or (tokens and Path(tokens[0]).stem.lower() in {"mvn", "mvnw"}):
            # Maven -Dtest=ClassA,ClassB
            cls_names = [PurePosixPath(g).stem for g in generated_files if g.lower().endswith(".java")]
            if not cls_names:
                return None
            new_cmd = list(tokens) + [f"-Dtest={','.join(cls_names)}", "-Dsurefire.failIfNoSpecifiedTests=false"]
            out.append(new_cmd)
            adapted = True
        else:
            out.append(list(tokens))
    return out if adapted else None


def gradle_test_counts(root: Path, filenames: list[str]):
    """Read actual JUnit XML when Gradle only logs BUILD SUCCESSFUL."""
    import project_runner as runner
    if not filenames:
        return None
    metrics = runner.report_metrics(root, filenames)
    if any(not metrics.get(f, {}).get("test_cases") for f in filenames):
        return None
    result = runner.analyze_test_counts(metrics)
    if not result["audit"].get("partial") and not result["audit"].get("conflicts"):
        return result["counts"]
    return None


def _run_isolated_suite(
    staged_source_dir: Path,
    scratch_dir: Path,
    *,
    extra_test_files: Mapping[str, str | bytes] | None,
    commands: list[list[str]],
    timeout_seconds: int,
    known_source_files: list[str],
    analyze_console_fn: Callable[[str], dict[str, Any]] | None = None,
    call_trace: Mapping[str, Any] | None = None,
    test_attribution: bool = False,
    dependency_project: Path | None = None,
) -> dict[str, Any]:
    """在 staged 干净源码快照的独立副本上运行测试/覆盖率命令，绝不混入未授权的生成测试。"""
    started = time.monotonic()
    # 绝对路径：scratch 可能由调用方传入相对路径，而子进程 cwd 已切到 scratch；
    # 若 PYTHONPATH/追踪输出仍为相对路径，Python 会相对新 cwd 解析，导致插件/追踪目录失联。
    staged_source_dir = Path(staged_source_dir).resolve()
    scratch_dir = Path(scratch_dir).resolve()
    if scratch_dir.exists():
        shutil.rmtree(scratch_dir, ignore_errors=True)
    shutil.copytree(staged_source_dir, scratch_dir, ignore=shutil.ignore_patterns("node_modules"))
    previous = {p: _report_stamp(p) for p in _coverage_candidates(scratch_dir)}
    if extra_test_files:
        for rel_path, content in extra_test_files.items():
            dest = scratch_dir / _norm_rel(rel_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                dest.write_bytes(content)
            else:
                dest.write_text(content, encoding="utf-8")

    from . import sanitize as _utt_sanitize
    import project_runner as runner
    gradle = any(c and Path(c[0]).stem.lower() in {"gradle", "gradlew"} for c in commands)
    if gradle:
        if any(runner.GRADLE_INIT in c for c in commands):
            runner.configure_gradle(scratch_dir)
        junit_pattern = ["**/build/test-results/test/TEST-*.xml"]
        old_tests = runner.snapshot_reports(scratch_dir, junit_pattern)
    env = _utt_sanitize.clean_subprocess_env()
    src_dir = scratch_dir / "src"
    # 同时包含快照根目录（支持 from src.calc import ... 的命名空间包布局）与 src 目录（支持 from calc import ...）。
    pp_parts = [str(scratch_dir)]
    if src_dir.is_dir():
        pp_parts.append(str(src_dir))
    existing_path = str(env.get("PYTHONPATH") or "").strip()
    if existing_path:
        pp_parts.append(existing_path)
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)
    trace_out_path = scratch_dir / "_utt_call_trace"
    trace_requested = bool(call_trace)
    attribution_requested = bool(test_attribution and trace_requested)
    if trace_requested or attribution_requested:
        trace_dir = scratch_dir / "_utt_trace"
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / "sitecustomize.py").write_text(_TARGET_TRACE_SITECUSTOMIZE, encoding="utf-8")
        if trace_requested:
            spec = dict(call_trace or {})
            spec["parent_pid"] = os.getpid()
            env["UTT_CALL_TRACE_TARGET"] = json.dumps(spec, ensure_ascii=False)
            env["UTT_CALL_TRACE_OUT"] = str(trace_out_path)
        if attribution_requested:
            (trace_dir / "utt_attrib_plugin.py").write_text(_PYTEST_ATTRIB_PLUGIN, encoding="utf-8")
            env["UTT_ATTRIB_OUT"] = str(scratch_dir / "_utt_attrib")
            patched_commands: list[list[str]] = []
            for raw_cmd in commands:
                cmd = list(raw_cmd)
                for idx, token in enumerate(cmd):
                    token_low = str(token).lower()
                    token_stem = Path(str(token)).stem.lower()
                    if token_low in {"pytest", "py.test"} or token_stem in {"pytest", "py.test"}:
                        if "utt_attrib_plugin" not in cmd:
                            cmd[idx + 1:idx + 1] = ["-p", "utt_attrib_plugin"]
                        break
                patched_commands.append(cmd)
            commands = patched_commands
        prev_pp = str(env.get("PYTHONPATH") or "")
        env["PYTHONPATH"] = str(trace_dir) + (os.pathsep + prev_pp if prev_pp else "")
    py_exe = sys.executable
    logs: list[str] = []
    last_exit = 0
    exit_codes: list[int] = []
    timed_out = False
    command_missing = False

    vitest_rows = []
    with ExitStack() as cleanup:
        if dependency_project:
            if not runner.link_node_modules(dependency_project, scratch_dir):
                raise ValueError("核算副本无法使用项目已有的 node_modules，请核对本机依赖与权限。")
            cleanup.callback(runner.unlink_node_modules, scratch_dir)
        for raw_cmd in commands:
            if not raw_cmd:
                continue
            cmd = list(raw_cmd)
            if cmd[0] == "{python}" or Path(cmd[0]).stem.lower() in {"python", "python3", "py"}:
                cmd[0] = py_exe
            report = None
            if (len(commands) == 1 and cmd[1:5] == _VITEST_COVERAGE
                    and runner._plain_vitest(cmd[:2], scratch_dir)):
                tmp = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=".utt-", dir=scratch_dir))
                report = Path(tmp) / "cases.json"
                cmd += ["--reporter=default", "--reporter=json",
                        "--outputFile.json=" + report.relative_to(scratch_dir).as_posix()]
            with tempfile.TemporaryDirectory(prefix="utt-suite-") as tmp:
                logfile = Path(tmp) / "output.log"
                result = runner.run_command(cmd, scratch_dir, logfile, max(1, int(timeout_seconds or 120)),
                                            extra_env=env)
                with logfile.open("rb") as stream:
                    stream.seek(max(0, logfile.stat().st_size - 1024 * 1024))
                    logs.append(stream.read().decode("utf-8", errors="replace"))
            if result["exit_code"] is None:
                timed_out = result["status"] == "超时"
                command_missing = not timed_out
                last_exit = -1 if timed_out else -2
                exit_codes.append(last_exit)
                break
            last_exit = result["exit_code"]
            exit_codes.append(last_exit)
            if report:
                vitest_rows = runner._vitest_observations(report, scratch_dir)

    combined_log = "\n".join(logs)
    cov_snapshot = collect_coverage_snapshot_from_dir(scratch_dir, known_source_files=known_source_files,
                                                      previous=previous)
    # 取首个非零退出码，避免后续 coverage json 成功掩盖前序测试失败（Suite A baseline_abnormal）
    effective_exit = next((code for code in exit_codes if code != 0), last_exit)
    test_counts = None
    counts_reliable = False
    if gradle and not timed_out and not command_missing:
        fresh = [p.relative_to(scratch_dir).as_posix()
                 for p, stamp in runner.snapshot_reports(scratch_dir, junit_pattern).items()
                 if old_tests.get(p) != stamp]
        test_counts = gradle_test_counts(scratch_dir, fresh)
        counts_reliable = bool(test_counts and (not effective_exit or test_counts["failed"] or test_counts["errors"]))
    elif analyze_console_fn is not None and not timed_out and not command_missing:
        parsed = analyze_console_fn(combined_log)
        if isinstance(parsed, dict) and parsed.get("status") == "ok" and isinstance(parsed.get("counts"), dict):
            test_counts = parsed["counts"]
            failed_total = int(test_counts.get("failed") or 0) + int(test_counts.get("errors") or 0)
            if not (effective_exit != 0 and failed_total == 0):
                counts_reliable = True

    call_trace_result: dict[str, Any] = {"requested": trace_requested, "available": False, "mode": "", "calls": {},
                                         "node_calls": {}, "phase_calls": {}}
    if trace_requested:
        try:
            merged_calls: dict[str, int] = {}
            merged_node_calls: dict[str, dict[str, int]] = {}
            merged_phase_calls: dict[str, dict[str, dict[str, int]]] = {}
            mode_seen = ""
            for trace_file in sorted(scratch_dir.glob("_utt_call_trace.*.json")):
                try:
                    doc = json.loads(trace_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict):
                    continue
                if doc.get("mode"):
                    mode_seen = str(doc.get("mode") or "")
                for k, v in (doc.get("calls") or {}).items():
                    if type(v) is int and v >= 0:
                        merged_calls[str(k)] = merged_calls.get(str(k), 0) + int(v)
                for nodeid, node_map in (doc.get("node_calls") or {}).items():
                    if not isinstance(node_map, Mapping):
                        continue
                    dest = merged_node_calls.setdefault(str(nodeid), {})
                    for q, cnt in node_map.items():
                        if type(cnt) is int and cnt >= 0:
                            dest[str(q)] = dest.get(str(q), 0) + int(cnt)
                for nodeid, phase_map in (doc.get("phase_calls") or {}).items():
                    if not isinstance(phase_map, Mapping):
                        continue
                    dest_phases = merged_phase_calls.setdefault(str(nodeid), {})
                    for phase, qmap in phase_map.items():
                        if not isinstance(qmap, Mapping):
                            continue
                        dest_q = dest_phases.setdefault(str(phase), {})
                        for q, cnt in qmap.items():
                            if type(cnt) is int and cnt >= 0:
                                dest_q[str(q)] = dest_q.get(str(q), 0) + int(cnt)
            call_trace_result = {"requested": True, "available": bool(mode_seen),
                                 "mode": mode_seen, "calls": merged_calls,
                                 "node_calls": merged_node_calls, "phase_calls": merged_phase_calls}
        except Exception:  # noqa: BLE001
            pass
    test_attribution_result: dict[str, Any] = {
        "requested": attribution_requested, "available": False, "session_finished": False,
        "tests": {}, "docs_count": 0, "exitstatuses": [], "framework": "pytest" if attribution_requested else "",
    }
    if attribution_requested:
        try:
            merged_tests: dict[str, dict[str, Any]] = {}
            docs_count = 0
            exitstatuses: list[Any] = []
            all_finished = True

            def _outcome_severity(value: str) -> int:
                return {"failed": 5, "xpass": 4, "xfail": 3, "skipped": 2, "unknown": 1, "passed": 0}.get(value, 1)

            for attrib_file in sorted(scratch_dir.glob("_utt_attrib.*.json")):
                try:
                    doc = json.loads(attrib_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    all_finished = False
                    continue
                if not isinstance(doc, dict):
                    all_finished = False
                    continue
                docs_count += 1
                exitstatuses.append(doc.get("exitstatus"))
                if not bool(doc.get("session_finished")):
                    all_finished = False
                for nid, item in (doc.get("tests") or {}).items():
                    if not isinstance(item, Mapping):
                        continue
                    phases = dict(item.get("phases") or {})
                    outcome = str(item.get("outcome") or "unknown")
                    prev = merged_tests.get(str(nid))
                    if prev is None:
                        merged_tests[str(nid)] = {
                            "nodeid": str(nid), "outcome": outcome, "phases": phases,
                            "reports_count": int(item.get("reports_count") or 0), "processes": 1,
                        }
                    else:
                        prev["processes"] = int(prev.get("processes") or 1) + 1
                        prev["reports_count"] = int(prev.get("reports_count") or 0) + int(item.get("reports_count") or 0)
                        merged_phases = dict(prev.get("phases") or {})
                        merged_phases.update(phases)
                        prev["phases"] = merged_phases
                        if _outcome_severity(outcome) > _outcome_severity(str(prev.get("outcome") or "unknown")):
                            prev["outcome"] = outcome
            test_attribution_result = {
                "requested": True, "available": docs_count > 0,
                "session_finished": bool(docs_count > 0 and all_finished),
                "tests": merged_tests, "docs_count": docs_count,
                "exitstatuses": exitstatuses, "framework": "pytest",
            }
        except Exception:  # noqa: BLE001
            pass
    wall = round(time.monotonic() - started, 3)
    shutil.rmtree(scratch_dir, ignore_errors=True)
    return {
        "call_trace": call_trace_result,
        "test_attribution": test_attribution_result,
        "exit_code": effective_exit,
        "last_exit_code": last_exit,
        "exit_codes": exit_codes,
        "timed_out": timed_out,
        "command_missing": command_missing,
        "wall_seconds": wall,
        "coverage": cov_snapshot,
        "test_counts": test_counts,
        "counts_reliable": counts_reliable,
        "log_excerpt": combined_log[-1500:],
        "vitest_rows": vitest_rows,
    }



def classify_baseline_observation(
    *,
    existing_test_count: int,
    baseline_status: str,
    baseline_abnormal: bool,
    baseline_detail: Mapping[str, Any] | None,
) -> tuple[str, bool, str]:
    """根据基线执行观测（退出码/超时/命令缺失/测试计数）计算规范化状态、异常标记与分类。"""
    detail = baseline_detail if isinstance(baseline_detail, Mapping) else {}
    classification = "empty_baseline" if existing_test_count == 0 else baseline_status
    if existing_test_count == 0:
        return baseline_status, bool(baseline_abnormal), classification
    test_counts = detail.get("test_counts")
    if isinstance(test_counts, Mapping):
        try:
            b_passed = int(test_counts.get("passed") or 0)
            b_failed = int(test_counts.get("failed") or 0) + int(test_counts.get("errors") or 0)
            b_skipped = int(test_counts.get("skipped") or 0)
            b_total = int(test_counts.get("total") or 0) or (b_passed + b_failed + b_skipped)
        except (TypeError, ValueError):
            b_passed = b_failed = b_skipped = b_total = 0
        if b_total <= 0:
            if baseline_status == "failed":
                classification = "no_tests_collected"
            elif detail.get("counts_reliable") is True:
                classification = "no_tests_collected"
                baseline_status, baseline_abnormal = "failed", True
        elif b_failed > 0 and b_passed == 0 and b_skipped == 0:
            classification = "all_failed"
            baseline_status, baseline_abnormal = "failed", True
        elif b_failed > 0:
            classification = "partial_failure"
            baseline_status, baseline_abnormal = "failed", True
        elif b_passed == 0 and b_skipped >= b_total:
            classification = "all_skipped"
            baseline_status = "all_skipped"
            baseline_abnormal = True
        elif b_passed > 0 and baseline_status == "failed":
            classification = "command_or_collection_failed_after_tests"
    else:
        if detail.get("timed_out"):
            classification = "timeout"
        elif detail.get("command_missing"):
            classification = "command_missing"
        elif baseline_status == "not_executed_missing_staged_snapshot":
            classification = "snapshot_unavailable"
    return baseline_status, bool(baseline_abnormal), classification


def collect_experiment_coverage_contribution(
    exp_dir: Path,
    *,
    staged_dir: Path | None = None,
    settings: Mapping[str, Any] | None = None,
    original_attempt: Path | None = None,
    final_attempt: Path | None = None,
    dependency_project: Path | None = None,
) -> dict[str, Any]:
    """执行/汇总同一实验的 Suite A（原基线）、Suite B（原基线+新测试）与 Suite C（仅新测试）覆盖率贡献，并持久化到 coverage_contribution.json。"""
    with tempfile.TemporaryDirectory(prefix="utt-cov-") as scratch:
        return _collect_coverage(Path(exp_dir), staged_dir, settings, original_attempt, final_attempt,
                                 Path(scratch), dependency_project)


def _collect_coverage(exp_dir, staged_dir, settings, original_attempt, final_attempt, work_parent,
                      dependency_project=None):
    import project_runner as runner
    t0 = time.monotonic()
    run_cfg = dict(settings or {})
    if not run_cfg and (exp_dir / "run.json").is_file():
        try:
            run_cfg = json.loads((exp_dir / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            run_cfg = {}

    staged_input = Path(staged_dir) if staged_dir is not None else (exp_dir / "_staged_missing_")
    # 覆盖率隔离副本（解压快照/运行 Suite A/B/C）必须放在短临时目录：
    # 网站深层隔离路径下 exp_dir/_cov_contrib_work/suite_c... 很容易超过 Windows 260 字符上限，
    # 导致 copytree/子进程路径失败。结果仍写回 exp_dir/coverage_contribution.json。
    staged: Path = staged_input
    if not staged_input.is_dir() and staged_input.is_file():
        try:
            import project_runner as _snapshot_runner
            if _snapshot_runner.is_snapshot_zip(staged_input):
                unpacked = work_parent / "staged_source"
                _snapshot_runner.unpack_project_snapshot(staged_input, unpacked, exclude=())
                staged = unpacked
        except Exception:  # noqa: BLE001
            staged = staged_input
    project_dir_str = str(run_cfg.get("project_dir") or "")
    source_root_for_inventory = staged if staged.is_dir() else (Path(project_dir_str) if project_dir_str and Path(project_dir_str).is_dir() else None)

    gen_files: list[str] = []
    for gsrc in (
        (final_attempt / "inputs" / "generated_files.json") if final_attempt else None,
        exp_dir / "generated_files.json",
    ):
        if gsrc is not None and gsrc.is_file():
            try:
                raw_g = json.loads(gsrc.read_text(encoding="utf-8"))
                if isinstance(raw_g, list):
                    gen_files = [_norm_rel(x) for x in raw_g if _norm_rel(x)]
                    break
            except (OSError, ValueError):
                pass

    # 识别原项目已有测试（严格从干净 staged 快照读取，确保绝不把生成测试重复纳入原始基线！）
    existing_test_files: list[str] = []
    known_source_files: list[str] = []
    if source_root_for_inventory is not None and source_root_for_inventory.is_dir():
        all_tests = discover_project_test_files(source_root_for_inventory)
        gen_set = set(gen_files)
        existing_test_files = [t for t in all_tests if t not in gen_set]
        known_source_files = project_coverage_sources(source_root_for_inventory)

    focus_files = [_norm_rel(f) for f in (run_cfg.get("focus_files") or []) if _norm_rel(f)]
    target_unit = run_cfg.get("target_unit") if isinstance(run_cfg.get("target_unit"), dict) else {}
    target_span: tuple[int, int] | None = None
    raw_span = target_unit.get("span")
    if isinstance(raw_span, (list, tuple)) and len(raw_span) == 2 and all(isinstance(x, int) and x > 0 for x in raw_span):
        target_span = (int(raw_span[0]), int(raw_span[1]))
    elif isinstance(target_unit.get("line"), int) and isinstance(target_unit.get("end_line"), int):
        target_span = (int(target_unit["line"]), int(target_unit["end_line"]))

    static_root_for_target = (staged if staged.is_dir() else
                              (Path(project_dir_str) if project_dir_str and Path(project_dir_str).is_dir() else None))
    py_target_static: dict[str, Any] | None = None
    trace_spec: dict[str, Any] | None = None
    if target_unit and str(target_unit.get("target_kind") or "").strip().lower() in {"function", "method", "class"} \
            and static_root_for_target is not None:
        py_target_static = _python_target_static_analysis(static_root_for_target, target_unit)
        if py_target_static.get("available") and py_target_static.get("language") == "python":
            trace_quals = list(py_target_static.get("trace_qualnames") or py_target_static.get("qualnames") or [])
            # 类目标跟踪其方法而非类体（模块导入/类声明会执行类体，不能算目标方法被测试执行）
            trace_first = ([] if py_target_static.get("resolved_kind") == "class"
                           else [int(py_target_static.get("node_lineno") or 0)])
            trace_spec = {
                "file_suffix": str(py_target_static.get("file") or ""),
                "qualnames": trace_quals,
                "first_lines": trace_first,
            }

    cov_commands = runner.expand_command(run_cfg.get("coverage_command"), run_cfg)
    test_commands = runner.expand_command(run_cfg.get("test_command"), run_cfg)
    node_project = None
    if staged.is_dir() and any(cmd and Path(cmd[0]).stem.lower() in {"npm", "node", "nodejs", "npx", "pnpm", "yarn"}
                               for cmd in (cov_commands or test_commands)):
        node_project = _node_dependency_project(staged, dependency_project or project_dir_str)
    framework = str(run_cfg.get("framework") or "")
    cov_timeout = int(run_cfg.get("coverage_timeout_seconds") or 120)

    analyze_console_fn = runner.analyze_text_test_counts

    # 采集原始 attempt（修复前 Suite B）与最终 attempt（修复后 Suite B）的覆盖率集合
    # 注意：run_attempt 将覆盖率报告归档在 attempt/coverage/ 等阶段目录（旧实现只扫 attempt/artifacts 会漏采）
    def _attempt_coverage_snapshot(attempt_path: Path | None) -> dict[str, Any]:
        if attempt_path is None:
            return {"available": False, "branch_supported": False, "files": {}, "report_files": []}
        attempt_path = Path(attempt_path)
        if not attempt_path.is_dir():
            return {"available": False, "branch_supported": False, "files": {}, "report_files": []}
        snap = collect_coverage_snapshot_from_dir(attempt_path, known_source_files=known_source_files)
        artifacts_dir = attempt_path / "artifacts"
        if not snap.get("available") and artifacts_dir.is_dir():
            snap = collect_coverage_snapshot_from_dir(artifacts_dir, known_source_files=known_source_files)
        return snap

    orig_b_snapshot = _attempt_coverage_snapshot(original_attempt)
    final_b_snapshot = _attempt_coverage_snapshot(final_attempt)
    if final_attempt is None:
        final_b_snapshot = orig_b_snapshot

    # 检查 Maven Surefire 是否把 attempt 限制成了仅运行生成测试（此时 attempt 实际是 Suite C）
    is_maven = "maven" in framework.lower() or any(Path(c[0]).stem.lower() in {"mvn", "mvnw"} for c in cov_commands if c)
    extra_wall = 0.0

    # Suite A（原项目已有测试基线）
    baseline_status = "empty_baseline"
    baseline_abnormal = False
    baseline_available = True
    baseline_exit_code: int | None = None
    baseline_detail: dict[str, Any] = {"timed_out": False, "command_missing": False,
                                       "test_counts": None, "counts_reliable": False}
    suite_a_snapshot: dict[str, Any] = {
        "empty_baseline": not existing_test_files,
        "available": bool(final_b_snapshot.get("available")),
        "branch_supported": bool(final_b_snapshot.get("branch_supported")),
        "files": {},
        "report_files": [],
    }

    if existing_test_files:
        if cov_commands and staged.is_dir():
            suite_a_run = _run_isolated_suite(
                staged,
                work_parent / "suite_a",
                dependency_project=node_project,
                extra_test_files=None,  # 严格不放入任何生成测试！
                commands=cov_commands,
                timeout_seconds=cov_timeout,
                known_source_files=known_source_files,
                analyze_console_fn=analyze_console_fn,
            )
            extra_wall += float(suite_a_run["wall_seconds"])
            baseline_exit_code = suite_a_run["exit_code"]
            suite_a_snapshot = suite_a_run["coverage"]
            baseline_detail = {"timed_out": bool(suite_a_run.get("timed_out")),
                               "command_missing": bool(suite_a_run.get("command_missing")),
                               "test_counts": suite_a_run.get("test_counts"),
                               "counts_reliable": bool(suite_a_run.get("counts_reliable"))}
            if suite_a_run["timed_out"] or suite_a_run["command_missing"]:
                baseline_status = "execution_error"
                baseline_abnormal = True
                baseline_available = bool(suite_a_snapshot.get("available"))
            elif suite_a_run["exit_code"] != 0:
                baseline_status = "failed"
                baseline_abnormal = True
                baseline_available = bool(suite_a_snapshot.get("available"))
            else:
                baseline_status = "passed"
                baseline_abnormal = False
                baseline_available = bool(suite_a_snapshot.get("available"))
        elif test_commands and staged.is_dir() and not cov_commands:
            # 无覆盖率工具，但仍可检测原基线测试状态
            suite_a_test = _run_isolated_suite(
                staged,
                work_parent / "suite_a_test",
                dependency_project=node_project,
                extra_test_files=None,
                commands=test_commands,
                timeout_seconds=int(run_cfg.get("timeout_seconds") or 120),
                known_source_files=known_source_files,
                analyze_console_fn=analyze_console_fn,
            )
            extra_wall += float(suite_a_test["wall_seconds"])
            baseline_exit_code = suite_a_test["exit_code"]
            baseline_detail = {"timed_out": bool(suite_a_test.get("timed_out")),
                               "command_missing": bool(suite_a_test.get("command_missing")),
                               "test_counts": suite_a_test.get("test_counts"),
                               "counts_reliable": bool(suite_a_test.get("counts_reliable"))}
            baseline_status = "passed" if suite_a_test["exit_code"] == 0 else "failed"
            baseline_abnormal = suite_a_test["exit_code"] != 0
            baseline_available = False
        else:
            baseline_status = "not_executed_missing_staged_snapshot"
            baseline_available = False

    # 基线分类（保留原始观测并区分正常/空基线/全失败/部分失败/全跳过/无测试收集/超时/命令缺失/快照缺失）
    baseline_test_counts = baseline_detail.get("test_counts")
    baseline_status, baseline_abnormal, baseline_classification = classify_baseline_observation(
        existing_test_count=len(existing_test_files), baseline_status=baseline_status,
        baseline_abnormal=baseline_abnormal, baseline_detail=baseline_detail)

    # 读取最终采用的生成测试文件内容（供 Suite C 或 Maven 合并 Suite B 使用）
    final_gen_contents: dict[str, bytes] = {}
    if final_attempt is not None:
        for rel in gen_files:
            for root_cand in (final_attempt / "executed_tests", exp_dir / "generated_tests"):
                p = root_cand / rel
                if p.is_file():
                    try:
                        final_gen_contents[rel] = p.read_bytes()
                        break
                    except (OSError, UnicodeDecodeError):
                        pass

    # Suite C（仅新生成测试套件）
    suite_c_snapshot: dict[str, Any] | None = None
    suite_c_exec_info: dict[str, Any] | None = None
    combined_exec = None

    def _run_suite_c(scratch_name: str) -> dict[str, Any] | None:
        nonlocal extra_wall
        base_cmds = cov_commands if cov_commands else test_commands
        records = None
        if final_attempt:
            try:
                summary = json.loads((Path(final_attempt) / "execution_summary.json").read_bytes())
                records = summary["stages"]["生成后测试"]["generated_test_evidence"]
            except (OSError, KeyError, TypeError, ValueError):
                pass
        targeted_cmds = _targeted_commands_for_generated_files(
            base_cmds, list(final_gen_contents.keys()), framework, evidence=records, project=staged)
        if not (staged.is_dir() and final_gen_contents and targeted_cmds):
            return None
        run = _run_isolated_suite(
            staged,
            work_parent / scratch_name,
            dependency_project=node_project,
            extra_test_files=final_gen_contents,
            commands=targeted_cmds,
            timeout_seconds=cov_timeout,
            known_source_files=known_source_files,
            analyze_console_fn=analyze_console_fn,
            call_trace=trace_spec,
            test_attribution=bool(trace_spec),
        )
        extra_wall += float(run["wall_seconds"])
        if (len(base_cmds) == 1 and base_cmds[0] and Path(base_cmds[0][0]).stem.lower() == "npm"
                and base_cmds[0][1:] == _VITEST_COVERAGE):
            if not _vitest_exact(run, records, final_gen_contents):
                return None
        if len(base_cmds) == 1 and base_cmds[0] and Path(base_cmds[0][0]).stem.lower() in {"go","dotnet","cargo"}:
            # An ignored selection filter or an empty match cannot prove a C result.
            counts = run.get("test_counts") or {}
            if (not run.get("counts_reliable") or
                    sum(counts.get(k, 0) for k in ("passed","failed","errors","skipped"))
                    != sum(len(items) for items in records.values())):
                return None
        return run

    def _suite_c_exec_info_from_run(run: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "exit_code": run["exit_code"],
            "test_counts": run["test_counts"],
            "counts_reliable": run["counts_reliable"],
            "wall_seconds": run["wall_seconds"],
            "timed_out": bool(run.get("timed_out")),
            "command_missing": bool(run.get("command_missing")),
            "call_trace": run.get("call_trace") or {
                "requested": bool(trace_spec), "available": False, "mode": "", "calls": {},
                "node_calls": {}, "phase_calls": {}},
            "test_attribution": run.get("test_attribution") or {
                "requested": bool(trace_spec), "available": False, "session_finished": False,
                "tests": {}, "docs_count": 0, "exitstatuses": [], "framework": "pytest" if trace_spec else ""},
        }

    if not existing_test_files:
        # 空基线下，Suite B 本身即等同于 Suite C（仅新生成测试）；为用例级目标归因补跑带调用跟踪/结果的 Suite C
        suite_c_snapshot = final_b_snapshot
        if trace_spec:
            suite_c_run = _run_suite_c("suite_c_generated_only")
            if suite_c_run is not None:
                suite_c_exec_info = _suite_c_exec_info_from_run(suite_c_run)
    elif is_maven and existing_test_files and staged.is_dir() and cov_commands and final_gen_contents:
        # Maven 下 attempt 被 configure_surefire 限制为仅生成测试（即 Suite C）；补跑不限制的合并 Suite B！
        suite_c_snapshot = final_b_snapshot
        combined_b_run = _run_isolated_suite(
            staged,
            work_parent / "suite_b_combined",
            extra_test_files=final_gen_contents,
            commands=cov_commands,
            timeout_seconds=cov_timeout,
            known_source_files=known_source_files,
            analyze_console_fn=analyze_console_fn,
        )
        extra_wall += float(combined_b_run["wall_seconds"])
        combined_exec = {key: combined_b_run[key] for key in
                         ("exit_code", "test_counts", "counts_reliable", "timed_out", "command_missing")}
        # Never present a generated-only Maven run as a merged suite when
        # the separate combined execution did not produce a report.
        final_b_snapshot = combined_b_run["coverage"]
    elif existing_test_files and staged.is_dir() and final_gen_contents:
        suite_c_run = _run_suite_c("suite_c_generated_only")
        if suite_c_run is not None:
            suite_c_snapshot = suite_c_run["coverage"] if cov_commands else None
            suite_c_exec_info = _suite_c_exec_info_from_run(suite_c_run)

    any_cov_available = bool(final_b_snapshot.get("available"))
    branch_supported = bool(final_b_snapshot.get("branch_supported") or suite_a_snapshot.get("branch_supported"))
    target_execution = _build_target_execution_evidence(
        source_root=static_root_for_target, target_unit=target_unit,
        suite_c_snapshot=suite_c_snapshot, suite_c_exec_info=suite_c_exec_info,
        final_b_snapshot=final_b_snapshot, orig_b_snapshot=orig_b_snapshot,
        baseline_available=baseline_available, precomputed_static=py_target_static)
    target_test_attribution = _build_target_test_attribution(
        target_unit=target_unit, static=py_target_static,
        suite_c_exec_info=suite_c_exec_info,
        generated_files=list(final_gen_contents.keys()),
    )
    target_execution["test_attribution"] = target_test_attribution
    gen_only_abnormal = not (suite_c_snapshot or {}).get("available")
    gen_only_reason = "generated_only_coverage_unavailable" if gen_only_abnormal else ""
    if isinstance(suite_c_exec_info, Mapping):
        if suite_c_exec_info.get("timed_out") or suite_c_exec_info.get("command_missing"):
            gen_only_abnormal = True
            gen_only_reason = "generated_only_suite_execution_error"
        elif suite_c_exec_info.get("exit_code") not in (0, None) \
                and not suite_c_exec_info.get("counts_reliable") and not suite_c_exec_info.get("test_counts"):
            gen_only_abnormal = True
            gen_only_reason = "generated_only_suite_failed_without_reliable_report"
    if not any_cov_available:
        comparable = False
        comp_status = "unavailable"
        comp_reason = "coverage_tool_unavailable" if not cov_commands else "coverage_report_unavailable"
        comparison_kind = ("empty_baseline_vs_combined" if not existing_test_files else "baseline_vs_combined")
    elif not existing_test_files:
        comparable = True
        comp_status = "comparable"
        comp_reason = ""
        comparison_kind = "empty_baseline_vs_combined"
    elif baseline_status == "passed" and not baseline_abnormal and baseline_available:
        comparable = True
        comp_status = "comparable"
        comp_reason = ""
        comparison_kind = "baseline_vs_combined"
    else:
        comparable = False
        comp_status = "not_comparable"
        comparison_kind = "baseline_vs_combined"
        if baseline_status == "failed":
            comp_reason = ("baseline_no_tests_collected" if baseline_classification == "no_tests_collected"
                           else "baseline_failed")
        elif baseline_status == "all_skipped":
            comp_reason = "baseline_all_tests_skipped"
        elif baseline_status == "execution_error":
            comp_reason = ("baseline_command_missing" if baseline_detail.get("command_missing")
                           else "baseline_execution_error")
        elif baseline_status == "not_executed_missing_staged_snapshot":
            comp_reason = "baseline_snapshot_unavailable"
        elif not baseline_available:
            comp_reason = "baseline_coverage_unavailable"
        else:
            comp_reason = "baseline_abnormal"
    if combined_exec and (combined_exec.get("timed_out") or combined_exec.get("command_missing")
                          or combined_exec.get("exit_code") != 0):
        comparable, comp_status, comp_reason = False, "not_comparable", "combined_execution_failed"
    comparability = {
        "comparable": bool(comparable),
        "status": comp_status,
        "reason": comp_reason,
        "comparison_kind": comparison_kind,
        "baseline_status": baseline_status,
        "baseline_classification": baseline_classification,
        "baseline_abnormal": bool(baseline_abnormal),
        "baseline_exit_code": baseline_exit_code,
        "baseline_test_counts": dict(baseline_test_counts) if isinstance(baseline_test_counts, Mapping) else None,
        "baseline_coverage_available": bool(baseline_available and suite_a_snapshot.get("available")),
        "combined_coverage_available": any_cov_available,
        "observed_coverage_available": any_cov_available,
        "branch_supported": branch_supported,
        "generated_only_comparable": not gen_only_abnormal,
        "generated_only_reason": gen_only_reason,
        "empty_baseline": len(existing_test_files) == 0,
        "notes": [x for x in [
            ("" if comparable else
             "原始基线异常或覆盖证据不足：保留观测覆盖数据，但覆盖贡献差值不可作为可靠提升结论，不参与正常提升统计。"),
            gen_only_reason,
            ("" if branch_supported else "branch_coverage_not_supported"),
        ] if x],
    }

    predicates = _scope_predicates_v351(focus_files)
    scopes_final: dict[str, Any] = {}
    scopes_before_repair: dict[str, Any] = {}
    for scope_name, pred in predicates.items():
        span_for_scope = target_span if (scope_name == "target" and target_span is not None) else None
        scopes_final[scope_name] = compute_scope_contribution(
            suite_a_snapshot,
            final_b_snapshot,
            suite_c=suite_c_snapshot,
            file_predicate=pred,
            line_span=span_for_scope,
            baseline_available=baseline_available,
            comparable=comparable,
        )
        scopes_before_repair[scope_name] = compute_scope_contribution(
            suite_a_snapshot,
            orig_b_snapshot,
            suite_c=None,
            file_predicate=pred,
            line_span=span_for_scope,
            baseline_available=baseline_available,
            comparable=comparable,
        )

    if comparable and not scopes_final["project"]["comparable"]:
        comparable = False
        comp_reason = "source_scope_mismatch"
        comparability.update(comparable=False, status="not_comparable", reason=comp_reason)
    primary = "statement" if final_b_snapshot.get("unit") == "statement" else "line"
    observed = scopes_final["project"][primary]
    if not gen_only_abnormal and observed.get("available") and observed.get("generated_only_covered_count") is None:
        gen_only_abnormal = True
        gen_only_reason = "generated_only_source_scope_mismatch"
        comparability.update(generated_only_comparable=False, generated_only_reason=gen_only_reason)
    # 区分“新增测试原始带来的覆盖贡献”与“自动修复带来的覆盖增量”
    repair_delta_by_scope: dict[str, Any] = {}
    for scope_name in ("target", "file", "module", "project"):
        pre_s = scopes_before_repair[scope_name]
        fin_s = scopes_final[scope_name]
        pre_added = pre_s["line"].get("added_count")
        fin_added = fin_s["line"].get("added_count")
        pre_br_added = pre_s["branch"].get("added_count")
        fin_br_added = fin_s["branch"].get("added_count")
        repair_delta_by_scope[scope_name] = {
            "comparable": bool(comparable and pre_s["comparable"] and fin_s["comparable"]),
            "pre_repair_added_lines": pre_added,
            "post_repair_added_lines": fin_added,
            "repair_added_line_delta": (
                fin_added - pre_added if (isinstance(pre_added, int) and isinstance(fin_added, int)) else None
            ),
            "pre_repair_added_branches": pre_br_added,
            "post_repair_added_branches": fin_br_added,
            "repair_added_branch_delta": (
                fin_br_added - pre_br_added if (isinstance(pre_br_added, int) and isinstance(fin_br_added, int)) else None
            ),
        }

    total_wall = round(time.monotonic() - t0, 3)

    report = {
        "schema_version": "3.5.3",
        "coverage_scope": "indexed_project_sources",
        "unit": final_b_snapshot.get("unit", "line"),
        "combined": combined_exec,
        "available": any_cov_available,
        "comparable": bool(comparable),
        "comparability": comparability,
        "branch_supported": branch_supported,
        "basis": (
            "same_source_snapshot_set_difference(B_combined - A_baseline)"
            if comparable else
            ("observed_only_baseline_not_comparable(" + (comp_reason or "unknown") + ")"
             if any_cov_available else "no_verifiable_coverage_report")
        ),
        "observed_basis": ("same_source_snapshot_set_difference(B_combined - A_baseline)"
                           if any_cov_available else "no_verifiable_coverage_report"),
        "baseline": {
            "status": baseline_status,
            "classification": baseline_classification,
            "empty_baseline": len(existing_test_files) == 0,
            "baseline_abnormal": baseline_abnormal,
            "existing_test_files": existing_test_files,
            "existing_test_file_count": len(existing_test_files),
            "exit_code": baseline_exit_code,
            "timed_out": bool(baseline_detail.get("timed_out")),
            "command_missing": bool(baseline_detail.get("command_missing")),
            "test_counts": dict(baseline_test_counts) if isinstance(baseline_test_counts, Mapping) else None,
            "counts_reliable": bool(baseline_detail.get("counts_reliable")),
            "coverage_available": baseline_available and (any_cov_available or bool(suite_a_snapshot.get("available"))),
        },
        "observed": {
            "baseline": {"status": baseline_status, "classification": baseline_classification,
                         "exit_code": baseline_exit_code,
                         "coverage_available": bool(suite_a_snapshot.get("available"))},
            "combined_coverage_available": any_cov_available,
            "generated_only_coverage_available": bool(isinstance(suite_c_snapshot, Mapping)
                                                      and suite_c_snapshot.get("available")),
            "note": ("原始观测覆盖数据保留在此；comparable=false 或范围不完整时 scopes 的 added_*/percent_delta 为 null，"
                     "原始观测差仅保留在 observed_delta。"),
        },
        "generated": {
            "generated_test_files": gen_files,
            "generated_test_file_count": len(gen_files),
            "generated_only_suite_executed": bool(suite_c_snapshot is not None or suite_c_exec_info is not None),
            "generated_only_execution": suite_c_exec_info,
            "generated_only_comparable": not gen_only_abnormal,
            "generated_only_abnormal_reason": gen_only_reason,
        },
        "target_execution": target_execution,
        "target_attribution": target_test_attribution,
        "scopes": scopes_final,
        "before_repair_scopes": scopes_before_repair,
        "repair_vs_new_test_attribution": repair_delta_by_scope,
        "collection_wall_seconds": total_wall,
        "extra_suite_wall_seconds": round(extra_wall, 3),
    }
    try:
        (exp_dir / "coverage_contribution.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return report


# ---------------------------------------------------------------------------
# 三、目标函数体实际执行证据（P1-C）与目标符号覆盖核验（P1-04 延续）
# ---------------------------------------------------------------------------
_TARGET_TRACE_SITECUSTOMIZE = r'''
import atexit
import json
import os
import sys

_utt_target_runtime = {
    "mode": "none",
    "calls": {},
    "node_calls": {},
    "phase_calls": {},
    "current_test": "",
    "current_phase": "",
    "_dump": None,
}


def _utt_flush_trace():
    fn = _utt_target_runtime.get("_dump")
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _utt_install():
    raw = os.environ.get("UTT_CALL_TRACE_TARGET") or ""
    out = os.environ.get("UTT_CALL_TRACE_OUT") or ""
    if not raw or not out:
        return
    try:
        spec = json.loads(raw)
    except Exception:
        return
    try:
        if int(spec.get("parent_pid") or -1) != os.getppid():
            return
    except Exception:
        return
    names = set(str(x) for x in (spec.get("qualnames") or []))
    first_lines = set(int(x) for x in (spec.get("first_lines") or []))
    suffix = str(spec.get("file_suffix") or "").replace("\\", "/").lower().lstrip("/")
    runtime = _utt_target_runtime

    def _dump():
        try:
            target = out + "." + str(os.getpid()) + ".json"
            payload = {
                "mode": runtime.get("mode") or "none",
                "calls": dict(runtime.get("calls") or {}),
                "node_calls": {str(k): dict(v) for k, v in (runtime.get("node_calls") or {}).items()},
                "phase_calls": {
                    str(k): {str(ph): dict(vals) for ph, vals in v.items()}
                    for k, v in (runtime.get("phase_calls") or {}).items()
                },
            }
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False)
            os.replace(tmp, target)
        except Exception:
            pass

    runtime["_dump"] = _dump
    atexit.register(_dump)
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is None:
        return
    for tool in (4, 3):
        try:
            monitoring.use_tool_id(tool, "utt-target-trace")
        except Exception:
            continue
        try:
            events = monitoring.events

            def _on_start(code, offset, _m=monitoring):
                try:
                    fn = str(getattr(code, "co_filename", "") or "").replace("\\", "/").lower()
                    if suffix and not (fn == suffix or fn.endswith("/" + suffix)):
                        return _m.DISABLE
                    qual = str(getattr(code, "co_qualname", "") or getattr(code, "co_name", "") or "")
                    fl = int(getattr(code, "co_firstlineno", -1) or -1)
                    if (qual in names) or (fl in first_lines):
                        calls = runtime.setdefault("calls", {})
                        calls[qual] = calls.get(qual, 0) + 1
                        nid = str(runtime.get("current_test") or "")
                        if nid:
                            node_calls = runtime.setdefault("node_calls", {})
                            node_map = node_calls.setdefault(nid, {})
                            node_map[qual] = node_map.get(qual, 0) + 1
                            phase = str(runtime.get("current_phase") or "call") or "call"
                            phase_calls = runtime.setdefault("phase_calls", {})
                            per_phase = phase_calls.setdefault(nid, {}).setdefault(phase, {})
                            per_phase[qual] = per_phase.get(qual, 0) + 1
                        # 目标函数保持启用以统计每次入口命中；非目标代码禁用回调降低开销
                        return None
                except Exception:
                    pass
                return _m.DISABLE

            monitoring.register_callback(tool, events.PY_START, _on_start)
            monitoring.set_events(tool, events.PY_START)
            runtime["mode"] = "sys.monitoring.PY_START"
            return
        except Exception:
            try:
                monitoring.free_tool_id(tool)
            except Exception:
                pass


_utt_install()
'''


_PYTEST_ATTRIB_PLUGIN = r'''
"""Suite C per-test target call attribution plugin (loaded only in isolated scratch copy)."""
import json
import os
import sys
import time


def _runtime():
    mod = sys.modules.get("sitecustomize")
    rt = getattr(mod, "_utt_target_runtime", None) if mod is not None else None
    return rt if isinstance(rt, dict) else None


def _set_context(nodeid=None, phase=None):
    rt = _runtime()
    if rt is None:
        return
    if nodeid is not None:
        rt["current_test"] = str(nodeid or "")
    if phase is not None:
        rt["current_phase"] = str(phase or "")


_STATE = {"tests": {}, "session_finished": False, "exitstatus": None, "started": time.time(),
          "plugin_loaded": True, "seen_items": [], "xfail_nodes": set()}


def _classify(phases):
    outcomes = list(phases.values())
    if any(x in ("failed", "error") for x in outcomes):
        return "failed"
    if any(x in ("xpass",) for x in outcomes):
        return "xpass"
    if any(x == "xfail" for x in outcomes):
        return "xfail"
    if phases.get("setup") == "skipped" or phases.get("call") == "skipped":
        return "skipped"
    if phases.get("call") == "passed" and "failed" not in outcomes:
        return "passed"
    if phases.get("setup") == "passed" and phases.get("call") is None and phases.get("teardown") == "passed":
        return "unknown"
    return "unknown"


def _write():
    out = os.environ.get("UTT_ATTRIB_OUT") or ""
    if not out:
        return
    try:
        payload = {
            "schema": "utt-pytest-attribution/1",
            "pid": os.getpid(),
            "plugin_loaded": True,
            "session_finished": bool(_STATE.get("session_finished")),
            "exitstatus": _STATE.get("exitstatus"),
            "tests": {
                nid: {
                    "nodeid": nid,
                    "outcome": item.get("outcome") or "unknown",
                    "phases": dict(item.get("phases") or {}),
                    "reports_count": int(item.get("reports_count") or 0),
                }
                for nid, item in _STATE.get("tests", {}).items()
            },
        }
        target = out + "." + str(os.getpid()) + ".json"
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False)
        os.replace(tmp, target)
    except Exception:
        pass


try:
    import pytest
except Exception:
    pytest = None


if pytest is not None:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(item, nextitem):
        try:
            if item.get_closest_marker("xfail") is not None:
                _STATE.setdefault("xfail_nodes", set()).add(str(item.nodeid))
        except Exception:
            pass
        _set_context(str(item.nodeid), "")
        try:
            yield
        finally:
            _set_context("", "")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_setup(item):
        _set_context(str(item.nodeid), "setup")
        yield

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(item):
        _set_context(str(item.nodeid), "call")
        yield

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_teardown(item, nextitem):
        _set_context(str(item.nodeid), "teardown")
        try:
            yield
        finally:
            _set_context(str(item.nodeid), "teardown")

    def pytest_runtest_logreport(report):
        try:
            nid = str(getattr(report, "nodeid", "") or "")
            if not nid:
                return
            item = _STATE["tests"].setdefault(nid, {"phases": {}, "reports_count": 0, "outcome": "unknown"})
            item["reports_count"] = int(item.get("reports_count") or 0) + 1
            when = str(getattr(report, "when", "") or "call")
            outcome = str(getattr(report, "outcome", "") or "unknown")
            wasxfail = getattr(report, "wasxfail", None)
            if outcome == "failed":
                phase_out = "failed"
            elif outcome == "skipped":
                phase_out = "xfail" if wasxfail else "skipped"
            elif outcome == "passed":
                marked_xfail = when == "call" and nid in (_STATE.get("xfail_nodes") or set())
                phase_out = "xpass" if (wasxfail or marked_xfail) else "passed"
            else:
                phase_out = outcome
            item["phases"][when] = phase_out
            item["outcome"] = _classify(item["phases"])
            _write()
        except Exception:
            pass

    def pytest_runtest_logstart(nodeid, location):
        try:
            _STATE.setdefault("seen_items", []).append(str(nodeid))
            _set_context(str(nodeid), "setup")
        except Exception:
            pass

    def pytest_sessionfinish(session, exitstatus):
        try:
            _STATE["session_finished"] = True
            _STATE["exitstatus"] = int(exitstatus)
            _set_context("", "")
            _write()
        except Exception:
            pass

    def pytest_unconfigure(config):
        try:
            _set_context("", "")
            _write()
        except Exception:
            pass
'''


def _python_target_static_analysis(source_root: Path, target_unit: Mapping[str, Any]) -> dict[str, Any]:
    """静态分析 Python 目标函数/方法/类：区分定义/装饰器行与函数体可执行候选行。"""
    unit = dict(target_unit or {})
    target_kind = str(unit.get("target_kind") or "").strip().lower()
    symbol = str(unit.get("symbol") or "").strip()
    target_file = _norm_rel(str(unit.get("target") or ""))
    if not target_file:
        files = unit.get("files") or []
        target_file = _norm_rel(files[0]) if files else ""
    suffix = PurePosixPath(target_file).suffix.lower() if target_file else ""
    if target_file and suffix != ".py":
        return {"available": False, "reason": "non_python_target", "language": suffix.lstrip(".") or "other",
                "file": target_file, "symbol": symbol}
    src_path = Path(source_root) / target_file if source_root is not None and target_file else None
    if src_path is None or not src_path.is_file():
        return {"available": False, "reason": "target_source_not_found", "language": "python",
                "file": target_file, "symbol": symbol}
    try:
        text = src_path.read_text(encoding="utf-8-sig")
        tree = ast.parse(text)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "target_source_parse_error", "language": "python",
                "file": target_file, "symbol": symbol, "error": str(exc)[:160]}
    found: dict[tuple[str, str, int], tuple[str, str, ast.AST]] = {}

    def _walk(nodes: list[ast.AST], prefix: str) -> None:
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                q = f"{prefix}.{n.name}" if prefix else n.name
                if target_kind == "class" and (q == symbol or (not prefix and n.name == symbol)):
                    found[("class", q, int(n.lineno))] = ("class", q, n)
                _walk(n.body, q)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q = f"{prefix}.{n.name}" if prefix else n.name
                is_method = bool(prefix)
                if target_kind in {"function", "method", ""}:
                    if target_kind == "method" and not is_method:
                        continue
                    if q == symbol or (not is_method and n.name == symbol):
                        found[("method" if is_method else "function", q, int(n.lineno))] = (
                            "method" if is_method else "function", q, n)

    _walk(list(tree.body), "")
    matches = list(found.values())
    if not matches:
        return {"available": False, "reason": "target_symbol_not_found", "language": "python",
                "file": target_file, "symbol": symbol}
    if len(matches) > 1:
        return {"available": False, "reason": "target_symbol_ambiguous", "language": "python",
                "file": target_file, "symbol": symbol,
                "matches": [{"qualname": m[1], "lineno": int(m[2].lineno)} for m in matches[:6]]}
    kind, qual, node = matches[0]
    decorator_lines: set[int] = set()
    for dec in getattr(node, "decorator_list", []) or []:
        decorator_lines.update(range(int(dec.lineno), int(getattr(dec, "end_lineno", dec.lineno) or dec.lineno) + 1))

    if kind == "class":
        class_body = list(getattr(node, "body", []) or [])
        if not class_body:
            return {"available": False, "reason": "target_class_empty", "language": "python",
                    "file": target_file, "symbol": symbol}
        header_lines = set(range(int(node.lineno), min(int(class_body[0].lineno), int(node.lineno) + 200) + 1))
        definition_lines = ({int(node.lineno)} | decorator_lines |
                            set(range(int(node.lineno), int(class_body[0].lineno))))
        method_body_lines: set[int] = set()
        method_qualnames: list[str] = []
        method_found = False
        for child in class_body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                method_found = True
                method_qualnames.append(f"{qual}.{child.name}")
                ch_body = list(child.body or [])
                if not ch_body:
                    continue
                first = ch_body[0]
                if int(first.lineno) <= int(child.lineno):
                    continue  # single-line method: line coverage cannot separate def/body
                for st in ch_body:
                    method_body_lines.update(range(int(st.lineno), int(getattr(st, "end_lineno", st.lineno) or st.lineno) + 1))
        if not method_found or not method_body_lines:
            return {"available": False, "reason": "class_has_no_separable_method_body_lines",
                    "language": "python", "file": target_file, "symbol": symbol}
        return {
            "available": True, "language": "python", "file": target_file, "symbol": symbol,
            "resolved_kind": "class", "qualnames": [qual],
            "trace_qualnames": sorted(dict.fromkeys(method_qualnames)),
            "node_lineno": int(node.lineno),
            "definition_lines": sorted(definition_lines), "body_lines": sorted(method_body_lines),
            "single_line_function": False,
            "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }

    body_stmts = list(getattr(node, "body", []) or [])
    if not body_stmts:
        return {"available": False, "reason": "target_function_empty", "language": "python",
                "file": target_file, "symbol": symbol}
    def_line = int(node.lineno)
    first_stmt = body_stmts[0]
    if int(first_stmt.lineno) <= def_line:
        single_line = True
        definition_lines = {def_line} | decorator_lines
        body_lines: set[int] = set()
    else:
        single_line = False
        definition_lines = set(range(def_line, int(first_stmt.lineno))) | decorator_lines
        raw_body: set[int] = set()
        for st in body_stmts:
            raw_body.update(range(int(st.lineno), int(getattr(st, "end_lineno", st.lineno) or st.lineno) + 1))
        body_lines = raw_body - definition_lines
    return {
        "available": True, "language": "python", "file": target_file, "symbol": symbol,
        "resolved_kind": kind, "qualnames": [qual], "trace_qualnames": [qual],
        "node_lineno": def_line,
        "definition_lines": sorted(definition_lines), "body_lines": sorted(body_lines),
        "single_line_function": bool(single_line),
        "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _build_target_execution_evidence(
    *,
    source_root: Path | None,
    target_unit: Mapping[str, Any] | None,
    suite_c_snapshot: Mapping[str, Any] | None,
    suite_c_exec_info: Mapping[str, Any] | None,
    final_b_snapshot: Mapping[str, Any] | None,
    orig_b_snapshot: Mapping[str, Any] | None,
    baseline_available: bool,
    precomputed_static: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建目标符号的函数体实际执行证据（可靠优先；无法判断返回 unknown；不夸大断言质量）。"""
    unit = dict(target_unit or {})
    target_kind = str(unit.get("target_kind") or "").strip().lower()
    symbol = str(unit.get("symbol") or "").strip()
    target_file = _norm_rel(str(unit.get("target") or ""))
    base: dict[str, Any] = {
        "schema": "utt-target-execution-evidence/1",
        "target_kind": target_kind, "symbol": symbol, "target": target_file,
        "span": unit.get("span"), "applicable": False,
    }
    if target_kind not in {"function", "method", "class"} or not symbol:
        return {**base, "verdict": "not_symbol_target", "reason": "target_not_symbol_level",
                "language": "", "evidence_basis": "none", "evidence_quality": "not_applicable"}
    static_root = Path(source_root) if source_root is not None else None
    if precomputed_static is not None:
        static = dict(precomputed_static)
    else:
        static = _python_target_static_analysis(static_root, unit) if static_root is not None else {
            "available": False, "reason": "target_source_root_unavailable", "language": "python",
            "file": target_file, "symbol": symbol}
    base["language"] = static.get("language") or ("python" if target_file.lower().endswith(".py") else "other")
    base["applicable"] = True
    base["static"] = static
    if not static.get("available"):
        if static.get("reason") == "non_python_target":
            return {**base, "verdict": "unknown",
                    "reason": f"insufficient_language_runtime_evidence:{static.get('language') or 'other'}",
                    "evidence_basis": "none", "evidence_quality": "unknown"}
        return {**base, "verdict": "unknown",
                "reason": f"target_static_analysis_unavailable:{static.get('reason')}",
                "evidence_basis": "none", "evidence_quality": "unknown"}
    file_key = str(static.get("file") or "")
    body_lines = {int(x) for x in (static.get("body_lines") or [])}
    single_line = bool(static.get("single_line_function"))
    qualnames = list(static.get("qualnames") or [])
    trace_qualnames = list(static.get("trace_qualnames") or qualnames)
    primary_qual = qualnames[0] if qualnames else ""

    def _file_item(snapshot: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        if not isinstance(snapshot, Mapping) or not snapshot.get("available"):
            return None
        files = snapshot.get("files") or {}
        item = files.get(file_key)
        if item is not None:
            return item
        for k, v in files.items():
            if _norm_rel(k) == file_key:
                return v
        return None

    c_item = _file_item(suite_c_snapshot)
    c_exec_lines = {int(x) for x in (c_item.get("executable_lines") or [])} if c_item else set()
    c_cov_lines = {int(x) for x in (c_item.get("covered_lines") or [])} if c_item else set()
    body_exec_lines = body_lines & c_exec_lines if c_item else set()
    body_covered_c = body_lines & c_cov_lines if c_item else set()
    suite_c_exec = dict(suite_c_exec_info or {}) if isinstance(suite_c_exec_info, Mapping) else {}
    trace_info = suite_c_exec.get("call_trace") if isinstance(suite_c_exec.get("call_trace"), Mapping) else {}
    trace_available = bool(trace_info.get("available"))
    trace_calls_map = trace_info.get("calls") if isinstance(trace_info.get("calls"), Mapping) else {}
    trace_calls = (sum(int(trace_calls_map.get(q, 0) or 0) for q in trace_qualnames)
                   if trace_available else 0)
    suite_c_abnormal = ""
    if suite_c_exec:
        if suite_c_exec.get("timed_out") or suite_c_exec.get("command_missing"):
            suite_c_abnormal = "generated_only_suite_execution_error"
        elif suite_c_exec.get("exit_code") not in (0, None) and not suite_c_exec.get("counts_reliable") \
                and not suite_c_exec.get("test_counts"):
            suite_c_abnormal = "generated_only_suite_failed_without_reliable_report"
    extra_added_body: set[int] = set()
    if baseline_available:
        b_item = _file_item(final_b_snapshot)
        a_item = _file_item(orig_b_snapshot)
        if b_item is not None:
            b_cov = {int(x) for x in (b_item.get("covered_lines") or [])}
            a_cov = {int(x) for x in (a_item.get("covered_lines") or [])} if a_item is not None else set()
            extra_added_body = body_lines & (b_cov - a_cov)
    basis_parts: list[str] = []
    executed = False
    if body_covered_c:
        executed = True
        basis_parts.append("generated_only_body_lines")
    if trace_calls > 0:
        executed = True
        basis_parts.append("python_call_trace")
    if not executed and extra_added_body:
        executed = True
        basis_parts.append("added_body_lines_only_new_tests")
    evidence = {
        "generated_only_suite_available": bool(c_item),
        "generated_only_suite_execution": {k: suite_c_exec.get(k) for k in (
            "exit_code", "test_counts", "counts_reliable", "timed_out", "command_missing", "wall_seconds")}
        if suite_c_exec else None,
        "body_lines_candidate": sorted(body_lines),
        "body_lines_executable_in_generated_only": sorted(body_exec_lines),
        "body_lines_covered_by_generated_only": sorted(body_covered_c),
        "added_body_lines_only_new_tests": sorted(extra_added_body),
        "call_trace_available": trace_available,
        "call_trace_mode": str(trace_info.get("mode") or "") if trace_available else "",
        "call_trace_target_calls": trace_calls if trace_available else None,
        "call_trace_qualified_names": trace_qualnames,
        "single_line_function": single_line,
    }
    if executed:
        basis = "+".join(basis_parts)
        quality = ("direct_runtime_evidence"
                   if ("generated_only_body_lines" in basis_parts or "python_call_trace" in basis_parts)
                   else "derived_from_added_body_lines")
        return {**base, "verdict": "executed", "reason": "target_body_executed",
                "evidence_basis": basis, "evidence_quality": quality, "evidence": evidence}
    if suite_c_abnormal:
        return {**base, "verdict": "unknown", "reason": suite_c_abnormal,
                "evidence_basis": "none", "evidence_quality": "unknown", "evidence": evidence}
    if single_line:
        # 单行函数的定义行与函数体同一行：仅凭行覆盖无法区分“只定义/引用”与“真实执行”。
        if trace_available and trace_calls == 0 and suite_c_exec.get("exit_code") == 0:
            return {**base, "verdict": "not_executed", "reason": "single_line_function_not_called",
                    "evidence_basis": "none", "evidence_quality": "negative_runtime_evidence",
                    "evidence": evidence}
        return {**base, "verdict": "unknown",
                "reason": ("single_line_function_requires_call_trace" if not trace_available
                           else "single_line_function_execution_unconfirmed"),
                "evidence_basis": "none", "evidence_quality": "unknown", "evidence": evidence}
    if c_item and body_exec_lines:
        return {**base, "verdict": "not_executed", "reason": "target_body_not_executed_by_generated_tests",
                "evidence_basis": "none", "evidence_quality": "negative_runtime_evidence", "evidence": evidence}
    if trace_available and trace_calls == 0 and suite_c_exec.get("exit_code") == 0:
        return {**base, "verdict": "not_executed", "reason": "target_call_trace_no_call",
                "evidence_basis": "none", "evidence_quality": "negative_runtime_evidence",
                "evidence": evidence}
    if not c_item:
        return {**base, "verdict": "unknown", "reason": "generated_only_coverage_unavailable",
                "evidence_basis": "none", "evidence_quality": "unknown", "evidence": evidence}
    return {**base, "verdict": "unknown",
            "reason": "no_executable_body_lines_in_generated_only_coverage",
            "evidence_basis": "none", "evidence_quality": "unknown", "evidence": evidence}


def _build_target_test_attribution(
    *,
    target_unit: Mapping[str, Any] | None,
    static: Mapping[str, Any] | None,
    suite_c_exec_info: Mapping[str, Any] | None,
    generated_files: list[str] | None,
) -> dict[str, Any]:
    """把目标函数体实际执行与新增测试用例结果做用例级归因（仅 Python pytest 可靠实现；其余 unknown/null）。

    输出的目标计数仅统计“仅新增测试” Suite C 中真正执行目标函数体的生成测试用例，并按该用例的 pytest
    结果（passed/failed/skipped/xfail/xpass）分类；不会把无关用例或既有测试通过归功于目标。
    """
    unit = dict(target_unit or {})
    kind = str(unit.get("target_kind") or "").strip().lower()
    symbol = str(unit.get("symbol") or "").strip()
    target_file = _norm_rel(str(unit.get("target") or ""))
    base: dict[str, Any] = {
        "schema": "utt-target-test-attribution/1",
        "target_kind": kind, "target": target_file, "symbol": symbol,
        "status": "unknown", "reason": "per_test_attribution_unavailable",
        "attribution_method": "none", "framework": "",
        "target_body_executed": None,
        "target_executed_in_any_test": None,
        "target_executed_test_count": None,
        "target_passed_test_count": None,
        "target_failed_test_count": None,
        "target_skipped_test_count": None,
        "target_xfail_test_count": None,
        "target_xpass_test_count": None,
        "target_passing_test_verified": None,
        "tests_total": None, "outcome_counts": {}, "target_tests": [],
        "session_finished": False, "test_results_complete": False,
        "call_trace_available": False,
        "notes": ("仅统计仅新增测试 Suite C 中实际执行目标函数体的用例；passed 才计入通过目标测试；"
                  "skip/xfail/xpass 不当作通过目标测试；不夸大为断言质量或需求正确性证明。"),
    }
    if kind not in {"function", "method", "class"} or not symbol:
        base["reason"] = "unsupported_target_kind_for_per_test_attribution"
        return base
    if not isinstance(static, Mapping) or not static.get("available") or static.get("language") != "python":
        base["reason"] = "unsupported_language_or_static_target_unavailable"
        return base
    suite_c = dict(suite_c_exec_info or {}) if isinstance(suite_c_exec_info, Mapping) else {}
    attrib = suite_c.get("test_attribution") if isinstance(suite_c.get("test_attribution"), Mapping) else {}
    trace_info = suite_c.get("call_trace") if isinstance(suite_c.get("call_trace"), Mapping) else {}
    base["framework"] = str(attrib.get("framework") or "")
    if suite_c.get("timed_out") or suite_c.get("command_missing"):
        base["reason"] = "generated_only_suite_execution_incomplete"
        return base
    if not attrib or not attrib.get("requested"):
        base["reason"] = "per_test_attribution_not_collected"
        return base
    if not attrib.get("available"):
        base["reason"] = "per_test_attribution_data_missing"
        return base
    session_finished = bool(attrib.get("session_finished"))
    base["session_finished"] = session_finished
    if not session_finished:
        base["reason"] = "generated_only_suite_interrupted_or_incomplete"
        return base
    tests_raw = attrib.get("tests") if isinstance(attrib.get("tests"), Mapping) else None
    if tests_raw is None:
        base["reason"] = "per_test_attribution_tests_missing"
        return base
    gen_norm = {_norm_rel(str(f)) for f in (generated_files or []) if _norm_rel(str(f))}
    if not gen_norm:
        base["reason"] = "generated_test_files_unknown"
        return base
    tests: dict[str, Mapping[str, Any]] = {}
    for nodeid, item in tests_raw.items():
        if not isinstance(item, Mapping):
            continue
        node = str(nodeid)
        file_part = node.split("::", 1)[0]
        if _norm_rel(file_part) not in gen_norm:
            continue
        tests[node] = item
    if not tests:
        base["tests_total"] = 0
        base["outcome_counts"] = {}
        base["reason"] = "no_generated_tests_collected"
        return base
    trace_available = bool(trace_info.get("available"))
    base["call_trace_available"] = trace_available
    node_calls = trace_info.get("node_calls") if isinstance(trace_info.get("node_calls"), Mapping) else None
    phase_calls = trace_info.get("phase_calls") if isinstance(trace_info.get("phase_calls"), Mapping) else {}
    if not trace_available or node_calls is None:
        base["reason"] = "call_trace_unavailable_for_per_test_attribution"
        base["tests_total"] = len(tests)
        return base
    trace_quals = [str(x) for x in (static.get("trace_qualnames") or static.get("qualnames") or [])]
    outcome_keys = ("passed", "failed", "skipped", "xfail", "xpass", "unknown")
    outcome_counts = {k: 0 for k in outcome_keys}
    target_counts = {k: 0 for k in outcome_keys}
    target_tests: list[dict[str, Any]] = []
    target_executed_total = 0
    for nodeid, item in sorted(tests.items()):
        outcome = str(item.get("outcome") or "unknown")
        if outcome not in outcome_counts:
            outcome = "unknown"
        outcome_counts[outcome] += 1
        calls_map = node_calls.get(nodeid) if isinstance(node_calls.get(nodeid), Mapping) else {}
        calls_total = 0
        for qual in trace_quals:
            val = calls_map.get(qual)
            if type(val) is int and val > 0:
                calls_total += int(val)
        if calls_total <= 0:
            continue
        target_counts[outcome] += 1
        target_executed_total += 1
        phase_map = phase_calls.get(nodeid) if isinstance(phase_calls.get(nodeid), Mapping) else {}
        hit_phases: list[str] = []
        for phase, qmap in phase_map.items():
            if not isinstance(qmap, Mapping):
                continue
            if sum(int(qmap.get(q, 0) or 0) for q in trace_quals if type(qmap.get(q)) is int) > 0:
                hit_phases.append(str(phase))
        if len(target_tests) < 200:
            target_tests.append({
                "nodeid": nodeid, "outcome": outcome, "target_calls": calls_total,
                "target_call_phases": sorted(hit_phases),
                "test_phases": dict(item.get("phases") or {}),
            })
    if target_counts["passed"] > 0 and target_counts["failed"] > 0:
        reason = "passing_and_failing_target_tests_attributed"
    elif target_counts["passed"] > 0:
        reason = "passing_target_test_attributed"
    elif target_counts["failed"] > 0:
        reason = "target_executed_only_in_failed_tests"
    elif target_counts["xpass"] > 0:
        reason = "target_executed_only_in_xpass_tests"
    elif target_counts["xfail"] > 0:
        reason = "target_executed_only_in_xfail_tests"
    elif target_counts["skipped"] > 0:
        reason = "target_executed_only_in_skipped_tests"
    elif target_counts["unknown"] > 0:
        reason = "target_executed_only_in_unknown_outcome_tests"
    else:
        global_calls = 0
        for q in trace_quals:
            val = (trace_info.get("calls") or {}).get(q) if isinstance(trace_info.get("calls"), Mapping) else 0
            if type(val) is int and val > 0:
                global_calls += int(val)
        reason = ("target_executed_outside_attributed_test_cases" if global_calls > 0
                  else "target_not_executed_by_generated_tests")
    passed = int(target_counts["passed"])
    base.update({
        "status": "verified" if passed > 0 else "not_verified",
        "reason": reason,
        "attribution_method": "pytest_per_test_call_trace",
        "target_executed_in_any_test": bool(target_executed_total > 0),
        "target_executed_test_count": target_executed_total,
        "target_passed_test_count": passed,
        "target_failed_test_count": int(target_counts["failed"]),
        "target_skipped_test_count": int(target_counts["skipped"]),
        "target_xfail_test_count": int(target_counts["xfail"]),
        "target_xpass_test_count": int(target_counts["xpass"]),
        "target_passing_test_verified": bool(passed > 0),
        "tests_total": len(tests),
        "outcome_counts": outcome_counts,
        "target_tests": target_tests,
        "test_results_complete": True,
    })
    return base


def _symbol_referenced_in_generated(symbol: str, parent_class: str, generated_contents: Mapping[str, str]) -> bool:
    leaf_symbol = symbol.split(".")[-1] if symbol else ""
    for rel_path, content in generated_contents.items():
        if rel_path.lower().endswith(".py"):
            try:
                tree = ast.parse(content)
            except SyntaxError:
                continue
            names_seen: set[str] = set()
            attrs_seen: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    names_seen.add(node.id)
                elif isinstance(node, ast.Attribute):
                    attrs_seen.add(node.attr)
            if leaf_symbol in names_seen or leaf_symbol in attrs_seen:
                if not parent_class or parent_class in names_seen or parent_class in attrs_seen:
                    return True
        else:
            if re.search(rf"\b{re.escape(leaf_symbol)}\b", content):
                return True
    return False


def verify_target_symbol_exercised(
    *,
    target_unit: Mapping[str, Any] | None,
    generated_contents: Mapping[str, str],
    passed_new_test_count: int | None,
    coverage_contribution: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """区分“任务进程正常结束/符号被引用”与“指定目标函数体被新增测试实际执行”。

    - 符号级目标（function/method/class）：仅依据目标函数体在“仅新增测试”套件中的实际可执行行覆盖，
      或可信 Python 调用跟踪（sys.monitoring PY_START）判定；无法可靠判断时返回 None(unknown)；
      不将函数定义行/装饰器/导入覆盖/字符串引用/联合套件任意行覆盖作为执行证据。
    - 非 Python 语言：缺少可靠目标级运行时证据时保守返回 unknown（禁止用字符串匹配冒充）。
    - 文件/整项目目标：维持原有通过用例 + 覆盖率观测的口径（标注 basis）。
    """
    unit = dict(target_unit or {})
    target_kind = str(unit.get("target_kind") or "whole_project")
    symbol = str(unit.get("symbol") or "").strip()
    parent_class = symbol.rsplit(".", 1)[0] if ("." in symbol and target_kind == "method") else ""
    passed_ok = isinstance(passed_new_test_count, int) and passed_new_test_count > 0
    symbol_referenced = (_symbol_referenced_in_generated(symbol, parent_class, generated_contents)
                         if symbol else bool(generated_contents))
    cov_scope = ((coverage_contribution or {}).get("scopes") or {}).get("target") or {} \
        if isinstance(coverage_contribution, Mapping) else {}
    cov_avail = bool(isinstance(coverage_contribution, Mapping) and coverage_contribution.get("available")
                     and cov_scope.get("available"))
    target_cov_lines = (cov_scope.get("line") or {}).get("combined_covered_count")
    target_added_lines = (cov_scope.get("line") or {}).get("added_count")
    target_execution = (coverage_contribution or {}).get("target_execution") \
        if isinstance(coverage_contribution, Mapping) else None
    attribution = target_execution.get("test_attribution") \
        if isinstance(target_execution, Mapping) and isinstance(target_execution.get("test_attribution"), Mapping) \
        else {}
    attribution_status = str(attribution.get("status") or "unknown")
    attribution_reason = str(attribution.get("reason") or "per_test_attribution_unavailable")
    verdict_pre = str(target_execution.get("verdict") or "unknown") \
        if isinstance(target_execution, Mapping) and target_execution.get("applicable") is True else ""
    target_body_executed: bool | None = None
    if verdict_pre == "executed":
        target_body_executed = True
    elif verdict_pre == "not_executed":
        target_body_executed = False
    elif attribution.get("target_executed_in_any_test") is True:
        target_body_executed = True
    attribution_fields = {
        "target_body_executed": target_body_executed,
        "target_executed_in_any_test": attribution.get("target_executed_in_any_test"),
        "target_executed_test_count": attribution.get("target_executed_test_count"),
        "target_passed_test_count": attribution.get("target_passed_test_count"),
        "target_failed_test_count": attribution.get("target_failed_test_count"),
        "target_skipped_test_count": attribution.get("target_skipped_test_count"),
        "target_xfail_test_count": attribution.get("target_xfail_test_count"),
        "target_xpass_test_count": attribution.get("target_xpass_test_count"),
        "target_passing_test_verified": (
            attribution.get("target_passing_test_verified")
            if attribution_status in {"verified", "not_verified"} else None),
        "target_attribution_status": attribution_status,
        "target_attribution_reason": attribution_reason,
        "target_attribution": dict(attribution) if attribution else None,
    }
    common = {
        "target_kind": target_kind, "target": unit.get("target") or "", "symbol": symbol,
        "span": unit.get("span"), "passed_new_test_count": passed_new_test_count,
        "symbol_referenced_in_tests": symbol_referenced,
        "coverage_evidence_available": cov_avail,
        "target_covered_lines": target_cov_lines if cov_avail else None,
        "target_added_covered_lines": target_added_lines if cov_avail else None,
        **attribution_fields,
    }
    if isinstance(target_execution, Mapping) and target_execution.get("applicable") is True:
        verdict = str(target_execution.get("verdict") or "unknown")
        basis = str(target_execution.get("evidence_basis") or "none")
        quality = str(target_execution.get("evidence_quality") or "unknown")
        ev_reason = str(target_execution.get("reason") or "")
        evidence_notes = ("目标函数体实际执行证据与“通过的目标测试”分开统计：目标归因仅统计仅新增 Suite C 中"
                          "实际执行目标函数体的 pytest 用例，并按其 passed/failed/skipped/xfail/xpass 结果分类；"
                          "不把无关测试通过或既有测试通过归功于目标，不夸大为断言质量/需求正确性证明。")
        passing_verified = attribution_fields["target_passing_test_verified"]
        if attribution_status == "verified" and verdict == "executed":
            if passed_new_test_count is None:
                verified = None
                status = "unknown"
                reason = "insufficient_runtime_evidence:passed_new_test_count_unknown"
            elif not passed_ok:
                verified = False
                status = "not_verified"
                reason = "no_passing_new_tests"
            else:
                verified = True
                status = "verified"
                reason = (f"verified_by_generated_test_body_execution:{basis}"
                          f";verified_by_passing_target_test:{attribution_reason}")
        elif attribution_status == "not_verified":
            verified = False
            status = "not_verified"
            if attribution_reason in {"target_not_executed_by_generated_tests",
                                      "target_executed_outside_attributed_test_cases"} and verdict == "not_executed":
                reason = (f"target_symbol_not_referenced:{symbol}" if symbol and not symbol_referenced
                          else f"target_body_not_executed:{ev_reason}")
            else:
                reason = f"target_no_passing_test:{attribution_reason}"
            if passing_verified is None:
                passing_verified = False
                attribution_fields["target_passing_test_verified"] = False
                common["target_passing_test_verified"] = False
        elif verdict == "not_executed":
            # 未执行目标函数体已是否定证据：不存在执行目标的通过测试（用例级计数未知时保持 null）
            verified = False
            status = "not_verified"
            reason = (f"target_symbol_not_referenced:{symbol}" if symbol and not symbol_referenced
                      else f"target_body_not_executed:{ev_reason}")
            if passing_verified is None:
                passing_verified = False
                attribution_fields["target_passing_test_verified"] = False
                attribution_fields["target_executed_in_any_test"] = False
                common["target_passing_test_verified"] = False
                common["target_executed_in_any_test"] = False
        else:
            # 目标可能执行，但缺少可靠用例级归因：不把未知当 True/False
            verified = None
            status = "unknown"
            reason = f"insufficient_runtime_evidence:{attribution_reason}"
        result = {
            **common,
            "target_effectively_tested": verified,
            "status": status,
            "reason": reason,
            "evidence_basis": basis,
            "evidence_quality": quality,
            "evidence_notes": evidence_notes,
            "target_execution": target_execution,
        }
        for key in ("target_executed_in_any_test", "target_passing_test_verified"):
            if key in attribution_fields:
                result[key] = attribution_fields[key]
        return result
    # 非符号目标（file / whole_project）或旧报告无目标执行证据章节的兼容路径
    if target_kind not in {"function", "method", "class"}:
        lines_covered_in_target = bool(isinstance(target_cov_lines, int) and target_cov_lines > 0)
        if passed_new_test_count is None:
            verified = None
            status = "unknown"
            reason = "insufficient_runtime_evidence:passed_new_test_count_unknown"
        elif not passed_ok:
            verified = False
            status = "not_verified"
            reason = "no_passing_new_tests"
        elif symbol and not symbol_referenced:
            verified = False
            status = "not_verified"
            reason = f"target_symbol_not_referenced:{symbol}"
        elif cov_avail and not lines_covered_in_target:
            verified = False
            status = "not_verified"
            reason = "target_lines_zero_coverage"
        else:
            verified = True
            status = "verified"
            reason = ("verified_by_passing_tests_and_coverage" if cov_avail
                      else "verified_by_passing_tests_and_symbol_reference")
        return {**common, "target_effectively_tested": verified, "status": status, "reason": reason,
                "evidence_basis": "legacy_file_or_whole_project_coverage",
                "evidence_quality": "moderate_baseline_legacy",
                "target_attribution_status": "unknown",
                "target_attribution_reason": "unsupported_target_kind_for_per_test_attribution",
                "target_passing_test_verified": None,
                "evidence_notes": "非符号级目标（file/whole_project）维持原口径，不声称精确函数体执行证据。"}
    if not passed_ok:
        return {**common, "target_effectively_tested": False, "status": "not_verified",
                "reason": "no_passing_new_tests", "evidence_basis": "none", "evidence_quality": "unknown",
                "target_attribution_status": "unknown",
                "target_attribution_reason": attribution_reason,
                "target_passing_test_verified": None}
    return {**common, "target_effectively_tested": None, "status": "unknown",
            "reason": "insufficient_runtime_evidence:target_execution_evidence_missing",
            "evidence_basis": "none", "evidence_quality": "unknown",
            "target_attribution_status": "unknown",
            "target_attribution_reason": "target_execution_evidence_missing",
            "target_passing_test_verified": None}
