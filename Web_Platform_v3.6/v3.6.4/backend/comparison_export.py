"""Share measured fields without copying the workspace navigation records."""
from __future__ import annotations

import re

from utt.round_review import GROUPS
from utt.sanitize import spreadsheet_cell as spreadsheet_cell


# Columns are appended to keep the order of all historical CSV fields.
_REVIEW_FIELDS = ("same_prompt", "same_reply", "same_generated_pair", "same_generated",
                  "same_tests", "same_cases", "same_metrics", "reviewed_diff")
EXTRA_COLUMNS = ("attempt", "comparison_position", "comparison_role", "test_scope",
                 "comparison_sha256", "review_verdict", "case_delta_state",
                 *("delta_" + key for key in GROUPS), "evaluation_sha256", "defect_sample_sha256",
                 "comparison_notes", "group_notes", *("review_" + key for key in _REVIEW_FIELDS),
                 "mutation_note", "defect_detected", "defect_judged", "defect_injected")
_LOCAL_FIELDS = {"runs_dir", "project_dir", "baseline_path", "listing", "workspace_dir",
                 "aup_job_id", "aup_session_id", "local_path"}
# Also handle common absolute paths in free-form diagnostics. Do not rewrite
# relative project filenames, ratios such as 5/6 or URLs in technical notes.
_PATH = re.compile(
    r"""(?<![\w:/])(?:[A-Za-z]:[\\/]|\\\\[^\\/\s]+[\\/]|/(?:home|Users|root|tmp|var|mnt|opt|private|workspace|srv)/)[^\r\n"'<>\x60|]*""",
    re.IGNORECASE,
)


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if k not in _LOCAL_FIELDS}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        return _PATH.sub("[本机路径已隐藏]", value)
    return value


def _obj(x):
    return x if isinstance(x, dict) else {}


def _count(x):
    return type(x) is int and 0 <= x <= 2**53 - 1


def _reason(row):
    """Translate only recorded signals. Never export free-form diagnostic text here."""
    state = _obj(row.get("metric_states")).get("mutation")
    if state in ("zero", "measured"):
        return "measured", ""
    labels = {"disabled":"已关闭", "cancelled":"任务已取消", "not_applicable":"不适用",
              "interrupted":"任务已中断", "partial":"变异报告不完整", "inconsistent":"变异数据不一致",
              "stale":"变异数据已过期", "parse_error":"无法读取变异报告", "parse_failed":"无法读取变异报告"}
    if type(state) is str and state in labels:
        return state, labels[state]
    stages = row.get("stages")
    cards = [_obj(item) for item in stages] if isinstance(stages, list) else []
    summary = _obj(row.get("execution_summary"))
    saved = _obj(summary.get("stages"))
    def stage(key, title):
        return next((c for c in cards if c.get("key") == key), _obj(saved.get(title)))
    mut = stage("mutation", "变异测试")
    reason = _obj(_obj(row.get("metric_details")).get("mutation")).get("reason")
    reason = reason if isinstance(reason, str) else ""
    attempted = row.get("attempt")
    listing = _obj(row.get("listing"))
    if not attempted or attempted != listing.get("attempt"):
        listing = {}
    skipped = (mut.get("skipped") is True or "已跳过" in (mut.get("status"), mut.get("diagnosis"))
               if mut else listing.get("mutation_skipped") is True or state == "skipped"
               or reason.startswith("变异测试阶段证据不可用（已跳过")
               or _obj(_obj(row.get("scorecard")).get("diagnosis")).get("变异测试") == "已跳过")
    if skipped and state in (None, "not_executed", "skipped"):
        counts = _obj(row.get("test_counts"))
        causes = []
        baseline = stage("baseline", "原项目基线") or _obj(saved.get("基线测试"))
        if (type(baseline.get("exit_code")) is int and baseline["exit_code"] != 0):
            causes.append("原项目基线未通过")
        for field, label in (("failed", "失败"), ("errors", "出错")):
            n = counts.get(field)
            if _count(n) and n:
                causes.append(f"{n} 条测试{label}")
        if causes:
            return "tests_failed", "已跳过（" + "，".join(causes) + "）"
        if stage("test", "生成后测试").get("diagnosis") == "全部跳过":
            return "tests_skipped", "已跳过（生成后测试全部跳过）"
        if any(isinstance(mut.get(k), str) and mut[k].startswith("原项目基线未通过，跳过变异测试")
               for k in ("key_error", "detail")):
            return "tests_failed", "已跳过（原项目基线未通过）"
        if any(isinstance(mut.get(k), str) and mut[k].startswith("生成后测试未全部通过")
               for k in ("key_error", "detail")):
            return "prerequisite", "已跳过（前置测试未通过）"
        return "skipped", "已跳过（未记录原因）"
    # Prefer the selected stage over a cached note. Comparison rows often
    # have only the verified scorecard reason, not the full execution.
    if state == "timeout":
        return "timeout", "变异测试超时"
    for note in (mut.get("diagnosis"), mut.get("detail"), reason):
        if not isinstance(note, str):
            continue
        if re.search(r"超时|timed out|timeout", note, re.I):
            return "timeout", "变异测试超时"
        if re.search("变异工具不可用|工具未安装|未找到变异工具|找不到可执行文件|命令不存在", note):
            return "tool_missing", "未找到变异工具"
    if state == "execution_failed":
        return "execution_failed", "变异命令执行失败"
    if state in ("not_executed", "skipped"):
        cmd = _obj(summary.get("settings")).get("mutation_command")
        if (cmd == [] if isinstance(cmd, list) else listing.get("mutation_command_empty") is True):
            return "no_command", "未执行（没有设置变异测试命令）"
        return "not_executed", "未执行（未记录原因）"
    return "unknown", "没有可核实的变异报告"


def mutation_note(row):
    return _reason(row)[1]


def mutation_reason_code(row):
    return _reason(row)[0]


def defect_totals(row):
    """The rates and per-column CSV values must refer to the same usable sample."""
    if _obj(row.get("metric_states")).get("defect_injection") not in ("measured", "zero"):
        return {}
    counts = _obj(row.get("defect_counts"))
    hit, judged, injected = (counts.get(k) for k in ("detected", "judged", "injected"))
    if not (_count(hit) and _count(judged) and hit <= judged):
        return {}
    if injected is not None and not (_count(injected) and judged <= injected):
        return {}
    return {"detected": hit, "judged": judged, "injected": injected}


def overview(rows, format_tool):
    """A compact Markdown table. Keep raw fields available in the detailed section."""
    def ratio(hit, total):
        if not _count(hit) or not _count(total) or not total or hit > total:
            return "—"
        return f"{hit}/{total}"

    def cell(value):
        text = " ".join(str(value).split())
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", r"\|")

    lines = ["## 主要结果", "",
             "| 实验 | 通过/总数 | 其中生成的测试通过/总数 | 代码覆盖 | 分支覆盖 | 变异率 | 缺陷检出 |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for i, r in enumerate(rows, 1):
        def measured(key):
            return _obj(r.get("metric_states")).get(key) in ("zero", "measured")
        def coverage(key):
            if not measured(key + "_coverage"):
                return "—"
            return ratio(r.get(key+"_covered"), r.get(key+"_total"))
        number = _obj(r.get("organization")).get("number")
        label = f"#{number:03d}" if _count(number) else f"第 {i} 项"
        if len(rows) == 2:
            label += " · " + ("基准" if i == 1 else "对照")
        counts = _obj(r.get("test_counts"))
        tests = ratio(counts.get("passed"), counts.get("total")) if measured("tests") else "—"
        generated = ratio(r.get("generated_test_passed"), r.get("generated_test_total")) if measured("tests") else "—"
        coverage_unit = {"line": "行", "statement": "语句"}.get(r.get("coverage_unit"), "")
        coverage_value = coverage("line")
        if coverage_unit and coverage_value != "—":
            coverage_value += " " + coverage_unit
        mut = r.get("mutation_note") or ""
        if measured("mutation"):
            mut = "，".join(f"{tool} {format_tool(info)}" for tool,info in _obj(r.get("mutation_tools")).items()
                           if isinstance(info, dict)) or "缺少工具报告"
        d = defect_totals(r)
        defect = ratio(d.get("detected"), d.get("judged"))
        if _obj(r.get("metric_states")).get("defect_injection") == "disabled":
            defect = "已关闭"
        lines.append("| " + " | ".join(map(cell, (label, tests, generated, coverage_value, coverage("branch"),
                                                    mut or "—", defect))) + " |")
    lines.extend(["", "生成用例单独列出，请勿与总数相加。变异率按工具分别计算，缺陷检出的分母为可判定数。表中“—”表示没有可核实的数值。", ""])
    return lines


def shareable(data):
    """Keep the local comparison digest as a reference, not a file checksum."""
    result = _clean(data)
    rows = result["experiments"]
    by_name = {name: g.get("comparison_notes") for g in result.get("groups", [])
               for name in g.get("experiments", [])}
    for index, row in enumerate(rows):
        row["mutation_note"] = mutation_note(data["experiments"][index])
        row["group_notes"] = by_name.get(row.get("name")) or []
        row["comparison_position"] = index + 1
        row["comparison_role"] = ("base", "target")[index] if len(rows) == 2 else ""
    return result


def additional_cells(data, row):
    # A pair has one transition, not two. An absent report cannot justify a zero.
    pair = data.get("pairwise") or {}
    review = (pair.get("round_review") or {}) if row["comparison_role"] == "target" else {}
    delta = review.get("case_delta") or {}
    groups = (delta.get("groups") or {}) if delta.get("state") == "matched" else {}
    defect = defect_totals(row)
    return (row.get("attempt"), row["comparison_position"], row["comparison_role"], row.get("test_scope"),
            data.get("comparison_sha256"), review.get("verdict"), delta.get("state"),
            *((groups.get(key) or {}).get("count") for key in GROUPS),
            row.get("evaluation_sha256"), row.get("defect_sample_sha256"),
            "。".join(data.get("comparison_notes") or []), "。".join(row.get("group_notes") or []),
            *(value if type(value) is bool else None for value in (review.get(k) for k in _REVIEW_FIELDS)),
            row.get("mutation_note"), *(defect.get(k) for k in ("detected", "judged", "injected")))
