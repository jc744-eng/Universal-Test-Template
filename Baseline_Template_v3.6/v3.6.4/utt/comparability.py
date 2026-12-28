"""Common controls for comparing independent results and labelling descriptive summaries."""
from __future__ import annotations

import re


def digest_field(row, field):
    value = row.get(field)
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) else None


def evaluation_limit(members):
    """A variant name alone does not identify the evaluated project or its runner."""
    identities = set()
    for row in members:
        sig = digest_field(row, "evaluation_sha256")
        if not sig:
            return "执行条件未核实"
        identities.add(sig)
    return "项目、需求或执行条件不同，需分层" if len(identities) > 1 else ""


def group_conditions(members):
    # Model and temperature may intentionally differ between groups.
    # Do not treat a mixture within one named group as a single treatment.
    for key, title in (("model", "模型"), ("temperature", "温度"), ("scope_mode", "范围模式"),
                       ("test_scope", "测试执行范围")):
        known = {str(r.get(key)) for r in members if r.get(key) not in (None, "")}
        if key == "temperature":
            try:
                known = {float(value) for value in known}
            except (ValueError, OverflowError):
                return "组内温度记录异常"
            if any(not (0 <= value <= 2) for value in known):
                return "组内温度记录异常"
        if len(known) > 1:
            return "组内" + title + "不一致，需拆组"
    return evaluation_limit(members)


def coverage_limit(members, key):
    if key not in ("line_ratio", "statement_ratio", "branch_ratio"):
        return ""
    kind = "branch_total" if key == "branch_ratio" else "line_total"
    denominators = set()
    for row in members:
        if row["values"].get(key) is None:
            continue
        total, scope, unit = row.get(kind), row.get("coverage_scope"), row.get("coverage_unit")
        if (type(total) is not int or total <= 0 or scope not in ("focus_files", "report_totals")
                or unit not in ("line", "statement") or (key != "branch_ratio" and key != unit + "_ratio")):
            return "覆盖口径或分母未核实"
        denominators.add((scope, unit, total))
    return "覆盖口径或分母不同" if len(denominators) > 1 else ""


def defect_limit(members):
    identities = set()
    for row in members:
        if row["values"].get("defect_rate") is None:
            continue
        sig = digest_field(row, "defect_sample_sha256")
        if not sig:
            return "注入样本未核实"
        identities.add(sig)
    return "注入位置、可判定集合或执行范围不同" if len(identities) > 1 else ""


def metric_limit(members, key):
    if key == "defect_rate":
        return defect_limit(members)
    return coverage_limit(members, key)
