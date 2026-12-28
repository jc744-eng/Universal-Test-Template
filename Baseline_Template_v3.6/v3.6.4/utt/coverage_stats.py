"""v3.5.4 覆盖率范围统计（目标符号 / 目标文件 / 所属模块 / 整个项目）。

设计原则（对应 P1 修复）：
- 不再把 focus_files 过滤后的反馈行用于模块/项目范围统计；优先使用
  `feedback.json.coverage_project_totals`（完整覆盖率报告逐文件行），其次使用
  `coverage_contribution.json.scopes`（同源码快照最终套件），最后才回退旧版
  `feedback.coverage_totals`，并在可判定“仅 focus 过滤”时把模块/项目标为不可用，
  绝不以局部值冒充全局值。
- 每个指标明确 covered/total/percent/可用性/适用性/来源/口径；无适用分支时 percent=null。
- 跨文件/跨报告按规范路径去重（同一文件同一指标取最大分母，避免重复计数）。
- 全项目汇总按 covered/total 求和，不平均文件百分比。
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

_KIND_MAP = {
    "行": "line", "line": "line", "lines": "line",
    "分支": "branch", "branch": "branch", "branches": "branch",
}

SCOPE_DEFINITIONS = {
    "target_symbol": "目标函数/方法/类（target_unit 的 span 行区间）；来自 coverage_contribution.scopes.target",
    "target_file": "目标文件（focus_files 命中的文件）；行/分支来自最终执行覆盖率报告",
    "module": "目标文件所在目录/包（focus 文件父目录前缀）；来自完整覆盖率报告的该目录下全部文件",
    "project": "整个项目全部被测源码（完整覆盖率报告全部文件，按 covered/total 求和，不平均文件百分比）",
}


def normalize_rel(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def row_matches_file(row_file: str, focus_file: str) -> bool:
    rf = normalize_rel(row_file)
    ff = normalize_rel(focus_file)
    if not rf or not ff:
        return False
    if rf == ff or rf.endswith("/" + ff) or ff.endswith("/" + rf):
        return True
    rf_parts = rf.split("/")
    ff_parts = ff.split("/")
    return len(rf_parts) >= len(ff_parts) and rf_parts[-len(ff_parts):] == ff_parts


def scope_predicates(focus_files: Iterable[Any]) -> dict[str, Any]:
    targets = [normalize_rel(f) for f in (focus_files or []) if str(f or "").strip()]
    module_roots: list[str] = []
    for target in targets:
        parts = target.split("/")
        root = "/".join(parts[:-1]) if len(parts) > 1 else ""
        if root not in module_roots:
            module_roots.append(root)

    def _in_module(path: str) -> bool:
        p = normalize_rel(path)
        for root in module_roots:
            if not root:
                return True
            if p == root or p.startswith(root + "/"):
                return True
        return False

    return {
        "target": lambda path: any(row_matches_file(path, t) for t in targets),
        "module": _in_module if targets else (lambda path: False),
        "project": lambda path: True,
    }, targets, module_roots


def _kind(value: Any) -> str:
    return _KIND_MAP.get(str(value or "").strip().lower(), _KIND_MAP.get(str(value or "").strip(), ""))


def _empty_kind(applicable: bool, *, reason: str, source: str, numerator: str, denominator: str) -> dict[str, Any]:
    return {
        "available": False, "covered": 0, "total": 0, "percent": None,
        "applicable": bool(applicable), "reason": reason,
        "numerator": numerator, "denominator": denominator, "source": source,
    }


def _kind_result(covered: int, total: int, *, source: str, numerator: str, denominator: str,
                 applicable_reason: str = "no_data_in_scope") -> dict[str, Any]:
    if total > 0:
        return {
            "available": True, "covered": int(covered), "total": int(total),
            "percent": round(100.0 * covered / total, 2),
            "applicable": True, "reason": "",
            "numerator": numerator, "denominator": denominator, "source": source,
        }
    return {
        "available": False, "covered": 0, "total": 0, "percent": None,
        "applicable": False, "reason": applicable_reason,
        "numerator": numerator, "denominator": denominator, "source": source,
    }


def scope_from_rows(rows: Iterable[Any], predicate: Callable[[str], bool], *, scope: str, source: str,
                    definition: str | None = None, files_hint: Iterable[str] | None = None,
                    extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """按文件去重后汇总某范围的 line/branch 覆盖率（covered/total 求和，不平均百分比）。"""
    per_file: dict[str, dict[str, tuple[int, int]]] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        file_name = normalize_rel(row.get("file") or "")
        if not file_name or not predicate(file_name):
            continue
        kind = _kind(row.get("kind"))
        if kind not in {"line", "branch"}:
            continue
        covered, total = row.get("covered"), row.get("total")
        if not (type(covered) is int and type(total) is int) or covered < 0 or total < 0 or covered > total:
            continue
        bucket = per_file.setdefault(file_name, {})
        old = bucket.get(kind)
        if old is None or (total, covered) > (old[1], old[0]):
            bucket[kind] = (covered, total)
    line_cov = sum(v.get("line", (0, 0))[0] for v in per_file.values())
    line_total = sum(v.get("line", (0, 0))[1] for v in per_file.values())
    br_cov = sum(v.get("branch", (0, 0))[0] for v in per_file.values())
    br_total = sum(v.get("branch", (0, 0))[1] for v in per_file.values())
    files = sorted(per_file.keys())
    if files_hint is not None:
        for item in files_hint:
            norm = normalize_rel(item)
            if norm and norm not in files and predicate(norm):
                files.append(norm)
        files = sorted(set(files))
    line = _kind_result(line_cov, line_total, source=source,
                        numerator="covered executable lines",
                        denominator="executable lines in scope",
                        applicable_reason="no_executable_lines_in_scope")
    if line_total > 0:
        line["files_with_line_data"] = sum(1 for v in per_file.values() if v.get("line", (0, 0))[1] > 0)
    branch = _kind_result(br_cov, br_total, source=source,
                          numerator="covered branches", denominator="branches in scope",
                          applicable_reason="no_branches_in_scope")
    if br_total > 0:
        branch["files_with_branch_data"] = sum(1 for v in per_file.values() if v.get("branch", (0, 0))[1] > 0)
    result: dict[str, Any] = {
        "scope": scope,
        "definition": definition or SCOPE_DEFINITIONS.get(scope, ""),
        "available": bool(line["available"] or branch["available"]),
        "has_coverage_data": bool(per_file),
        "file_count": len(files),
        "files": files,
        "files_in_scope": list(files),
        "line": line,
        "branch": branch,
        "source": source,
    }
    if extra:
        result.update(dict(extra))
    return result


def _from_contribution_kind(raw: Any, *, phase: str, source: str, numerator: str, denominator: str,
                            kind: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return _empty_kind(False, reason="contribution_scope_missing", source=source,
                           numerator=numerator, denominator=denominator)
    available = bool(raw.get("available"))
    denom = raw.get("denominator")
    if type(denom) is bool or not isinstance(denom, (int, float)):
        denom = 0
    denom = int(denom) if float(denom).is_integer() else int(denom)
    if phase == "baseline":
        covered = raw.get("baseline_covered_count")
        percent = raw.get("baseline_percent")
    else:
        covered = raw.get("combined_covered_count")
        percent = raw.get("combined_percent")
    if type(covered) is bool or not isinstance(covered, (int, float)):
        covered = None
    else:
        covered = int(covered)
    if not available or denom <= 0 or covered is None:
        reason = str(raw.get("reason") or ("no_branches_in_scope" if kind == "branch" else "no_data_in_scope"))
        return {
            "available": False, "covered": covered if covered is not None else 0, "total": denom,
            "percent": None, "applicable": bool(available and denom > 0),
            "reason": reason, "numerator": numerator, "denominator": denominator, "source": source,
        }
    pct = percent if isinstance(percent, (int, float)) and not isinstance(percent, bool) \
        else round(100.0 * covered / denom, 2)
    return {
        "available": True, "covered": covered, "total": denom, "percent": round(float(pct), 2),
        "applicable": True, "reason": "",
        "numerator": numerator, "denominator": denominator, "source": source,
        "added_count": raw.get("added_count"), "comparable": raw.get("comparable"),
    }


def scope_from_contribution(raw_scope: Any, *, scope: str, phase: str, source: str) -> dict[str, Any]:
    raw = raw_scope if isinstance(raw_scope, Mapping) else {}
    line = _from_contribution_kind(raw.get("line"), phase=phase, source=source,
                                   numerator="covered executable lines",
                                   denominator="executable lines in scope", kind="line")
    branch = _from_contribution_kind(raw.get("branch"), phase=phase, source=source,
                                     numerator="covered branches", denominator="branches in scope", kind="branch")
    files = list(raw.get("files_in_scope") or []) if isinstance(raw.get("files_in_scope"), list) else []
    result = {
        "scope": scope,
        "definition": SCOPE_DEFINITIONS.get(scope, ""),
        "available": bool(line["available"] or branch["available"]),
        "has_coverage_data": raw.get("available") is True,
        "file_count": len(files),
        "files": files,
        "files_in_scope": list(files),
        "line": line,
        "branch": branch,
        "source": source,
        "phase": phase,
        "comparable": raw.get("comparable"),
    }
    if raw.get("line_span") is not None:
        result["line_span"] = raw.get("line_span")
    return result


def scopes_from_contribution(cov_report: Mapping[str, Any] | None, phase: str = "combined") -> dict[str, Any] | None:
    """从 coverage_contribution.scopes 构造四种范围；无 scopes 返回 None。"""
    if not isinstance(cov_report, Mapping):
        return None
    raw_scopes = cov_report.get("scopes")
    if not isinstance(raw_scopes, Mapping) or not raw_scopes:
        return None
    source = f"coverage_contribution.scopes({phase})"
    file_raw = raw_scopes.get("file") if isinstance(raw_scopes.get("file"), Mapping) else None
    target_file_raw = file_raw
    if target_file_raw is None:
        # 兼容仅有 target 的旧报告：其 target 语义为目标文件
        target_file_raw = raw_scopes.get("target") if isinstance(raw_scopes.get("target"), Mapping) else {}
    return {
        "target_symbol": scope_from_contribution(raw_scopes.get("target"), scope="target_symbol",
                                                 phase=phase, source=source),
        "target_file": scope_from_contribution(target_file_raw, scope="target_file",
                                               phase=phase, source=source),
        "module": scope_from_contribution(raw_scopes.get("module"), scope="module",
                                          phase=phase, source=source),
        "project": scope_from_contribution(raw_scopes.get("project"), scope="project",
                                           phase=phase, source=source),
    }


def _unavailable_scope(scope: str, *, reason: str, source: str) -> dict[str, Any]:
    return {
        "scope": scope, "definition": SCOPE_DEFINITIONS.get(scope, ""),
        "available": False, "has_coverage_data": False, "file_count": 0, "files": [], "files_in_scope": [],
        "line": _empty_kind(False, reason=reason, source=source,
                            numerator="covered executable lines", denominator="executable lines in scope"),
        "branch": _empty_kind(False, reason=reason, source=source,
                              numerator="covered branches", denominator="branches in scope"),
        "source": source,
    }


def expand_scope_dict(scope_data: Mapping[str, Any]) -> dict[str, Any]:
    """转换为兼容旧接口的 scope 结构（line/branch covered/total/percent + 新字段）。"""
    line = dict(scope_data.get("line") or {})
    branch = dict(scope_data.get("branch") or {})
    line.setdefault("covered", 0)
    line.setdefault("total", 0)
    line.setdefault("percent", None)
    branch.setdefault("covered", 0)
    branch.setdefault("total", 0)
    branch.setdefault("percent", None)
    return {
        "scope": scope_data.get("scope"),
        "definition": scope_data.get("definition"),
        "available": bool(scope_data.get("available")),
        "line": line,
        "branch": branch,
        "file_count": int(scope_data.get("file_count") or 0),
        "files": list(scope_data.get("files") or scope_data.get("files_in_scope") or []),
        "files_in_scope": list(scope_data.get("files_in_scope") or scope_data.get("files") or []),
        "has_coverage_data": bool(scope_data.get("has_coverage_data")),
        "source": scope_data.get("source") or "",
        "comparable": scope_data.get("comparable"),
        **({"line_span": scope_data.get("line_span")} if scope_data.get("line_span") is not None else {}),
    }


def project_has_files_outside_focus(project_dir: Any, focus_files: Iterable[Any], row_files: Iterable[Any]) -> bool:
    """判断旧版仅 focus 过滤的反馈行是否漏掉项目源码文件（用于禁止局部值冒充全局值）。"""
    if not project_dir:
        return False
    try:
        from pathlib import Path
        from . import project_scale as ps
        root = Path(str(project_dir))
        if not root.is_dir():
            return False
        analysis = ps.analyze_project(root, max_files=20000)
        source_paths = {normalize_rel(item.get("path")) for item in (analysis.get("files") or [])
                        if isinstance(item, Mapping)}
        row_set = {normalize_rel(x) for x in row_files if normalize_rel(x)}
        focus_set = {normalize_rel(x) for x in focus_files if normalize_rel(x)}
        # 报告行匹配到的文件（可能带前缀）
        covered_any = set()
        for sp in source_paths:
            for rf in row_set:
                if row_matches_file(sp, rf) or row_matches_file(rf, sp):
                    covered_any.add(sp)
                    break
        missing = source_paths - covered_any
        if not missing:
            return False
        # 若缺失文件全部不在 focus 中，且报告只覆盖 focus 文件 → 说明行集被 focus 过滤
        if row_set and row_set.issubset(focus_set) and missing:
            return True
        return False
    except Exception:  # noqa: BLE001 - 检查失败时不做额外推断
        return False


def compute_coverage_metrics(*, rows_full: Any = None, rows_legacy: Any = None,
                             focus_files: Iterable[Any] = (), cov_report: Mapping[str, Any] | None = None,
                             project_dir: Any = None, target_unit: Mapping[str, Any] | None = None,
                             source_meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """构建 metrics.coverage：四种范围 + 修复前/修复后两套 + 兼容旧键。"""
    predicates, targets, module_roots = scope_predicates(focus_files)
    full_rows = [r for r in rows_full if isinstance(r, Mapping)] if isinstance(rows_full, list) else []
    legacy_rows = [r for r in rows_legacy if isinstance(r, Mapping)] if isinstance(rows_legacy, list) else []
    contribution_scopes = scopes_from_contribution(cov_report, "combined")
    original_scopes = scopes_from_contribution(cov_report, "baseline")

    warnings: list[str] = []
    if full_rows:
        meta = (source_meta or {}).get("feedback_coverage_project_meta")
        if isinstance(meta, Mapping) and meta.get("coverage_scope") == "indexed_project_sources":
            selected = set(targets)
            predicates["target"] = lambda path: normalize_rel(path) in selected
        data_source = "final_attempt_feedback.coverage_project_totals"
        final = {
            "target_file": scope_from_rows(full_rows, predicates["target"], scope="target_file",
                                           source=data_source, files_hint=targets),
            "module": scope_from_rows(full_rows, predicates["module"], scope="module",
                                      source=data_source,
                                      extra={"module_roots": module_roots}),
            "project": scope_from_rows(full_rows, predicates["project"], scope="project",
                                       source=data_source),
        }
        if contribution_scopes is not None:
            final["target_symbol"] = contribution_scopes["target_symbol"]
            # 一致性核对（完整报告行 vs 贡献明细）；不一致记录但不掩盖
            for key in ("module", "project"):
                a = final[key]["line"]
                b = contribution_scopes.get(key, {}).get("line") or {}
                if a.get("available") and b.get("available") and \
                        (a.get("total") != b.get("total") or a.get("covered") != b.get("covered")):
                    warnings.append(
                        f"coverage_source_mismatch:{key}:rows={a.get('covered')}/{a.get('total')}"
                        f"!=contribution={b.get('covered')}/{b.get('total')}")
        else:
            final["target_symbol"] = _unavailable_scope(
                "target_symbol", reason="coverage_contribution_report_missing",
                source="coverage_contribution.scopes(combined)")
    elif contribution_scopes is not None:
        data_source = "coverage_contribution.scopes(final)"
        final = dict(contribution_scopes)
        # 补充 file/module/project 的来源标注与文件数量（贡献明细自带 files_in_scope）
    elif legacy_rows:
        data_source = "legacy_feedback.coverage_totals"
        final = {
            "target_file": scope_from_rows(legacy_rows, predicates["target"], scope="target_file",
                                           source=data_source, files_hint=targets),
            "module": scope_from_rows(legacy_rows, predicates["module"], scope="module",
                                      source=data_source, extra={"module_roots": module_roots}),
            "project": scope_from_rows(legacy_rows, predicates["project"], scope="project",
                                       source=data_source),
            "target_symbol": _unavailable_scope(
                "target_symbol", reason="coverage_contribution_report_missing",
                source="coverage_contribution.scopes(combined)"),
        }
        legacy_files = sorted({normalize_rel(r.get("file")) for r in legacy_rows
                               if normalize_rel(r.get("file"))})
        if project_has_files_outside_focus(project_dir, targets, legacy_files):
            reason = "legacy_feedback_coverage_filtered_to_focus"
            warnings.append("legacy_feedback_coverage_incomplete:module/project 标注为不可用，禁止以 focus 局部值冒充全局值")
            final["module"] = _unavailable_scope("module", reason=reason, source=data_source)
            final["project"] = _unavailable_scope("project", reason=reason, source=data_source)
    else:
        data_source = "none"
        final = {
            "target_symbol": _unavailable_scope("target_symbol", reason="coverage_data_unavailable",
                                                source="none"),
            "target_file": _unavailable_scope("target_file", reason="coverage_data_unavailable",
                                              source="none"),
            "module": _unavailable_scope("module", reason="coverage_data_unavailable", source="none"),
            "project": _unavailable_scope("project", reason="coverage_data_unavailable", source="none"),
        }

    for key in ("target_symbol", "target_file", "module", "project"):
        final.setdefault(key, _unavailable_scope(key, reason="coverage_data_unavailable",
                                                  source=data_source))
    original = original_scopes if original_scopes is not None else None

    if contribution_scopes is not None:
        original_expanded = {k: expand_scope_dict(v) for k, v in original_scopes.items()}
    else:
        original_expanded = None
    final_expanded = {k: expand_scope_dict(v) for k, v in final.items()}

    coverage_available = bool(final_expanded["project"]["available"]
                              or final_expanded["target_file"]["available"]
                              or final_expanded["module"]["available"])
    return {
        "available": coverage_available,
        "source": data_source,
        "scopes": final_expanded,
        "final": final_expanded,
        "original": original_expanded,
        "target": final_expanded["target_file"],
        "module": final_expanded["module"],
        "project": final_expanded["project"],
        "target_symbol": final_expanded["target_symbol"],
        "target_file": final_expanded["target_file"],
        "line": final_expanded["project"]["line"],
        "branch": final_expanded["project"]["branch"],
        "scope_definition": (
            "target_symbol=目标函数/方法/类 span；target_file（兼容键 target）=目标文件；"
            "module=目标文件所在目录/包（完整覆盖率报告该目录全部文件）；"
            "project=整个项目全部被测源码。分子=covered，分母=可执行行/分支总数；按 covered/total 求和，不平均文件百分比；"
            "无适用分支时 percent=null（不显示为 0%）。"),
        "data_source": data_source,
        "source_warnings": warnings,
        "focus_files": list(targets),
        "module_roots": module_roots,
        "target_unit": dict(target_unit) if isinstance(target_unit, Mapping) else None,
        "source_meta": dict(source_meta or {}),
        "metric_fields": {
            "line": {"numerator": "covered executable lines", "denominator": "executable lines in scope"},
            "branch": {"numerator": "covered branches", "denominator": "branches in scope"},
        },
    }
