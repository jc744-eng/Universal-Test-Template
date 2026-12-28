"""跨实验聚合：把多次执行扫成 long 表，按配置组统计，并给出独立样本检验与效应量。

用法：
    python aggregate.py <runs 目录> [--out derived] [--baseline 配置组名] [--bootstrap 2000]

产出（默认写到 <runs 目录>/derived/）：
    results.csv       long 表，唯一真源：一行一个「执行 × 指标」
    results_wide.csv  展示层，一行一次执行
    Summary.md        分组统计 + 与基准组的独立样本比较 + 口径说明
    aggregation.json  本次聚合身份、状态、报告与作废清单的 SHA-256
另外在 <runs 目录>/实验索引.md 生成目录清单：角色、轮次、页、采样号、状态与对比基准。

约定：
- 缺失值写 NA，绝不当成 0；读不到评分卡的执行单列为 no_scorecard，不参与统计。
- 评分卡按完整／部分／无效三态区分；部分样本按已有指标参与统计，缺失指标记 NA。
- <runs>/excluded.json 列出的执行标记为 excluded，不参与分组与检验。
- 每个实验路径只取首个未作废原稿，核验稿和重复执行仅保留明细。
- 两个配置组是独立运行的样本，用 Mann-Whitney U 检验，不按序号配对。
- 基线组少于 2 条、任一组少于 5 条，或实际样本未达 `run.json` 的 `expected_n` 时，分组表标为描述性。
- `design_role`、`pair_id`、`expected_n`、`scope_mode` 随 long/wide 表和实验索引一起输出。
- 双侧秩和检验按两组合计有效数选算法，口径写入汇总和清单。
"""
import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import statistics
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import project_runner as runner  # noqa: E402
from utt.sanitize import csv_row_writer
from utt.comparability import digest_field, evaluation_limit, group_conditions, metric_limit
from utt import storage  # noqa: E402

METRICS = (
    ("use_cases", "用例数", "条", True),
    ("passed", "通过用例", "条", True),
    ("generated_test_total", "生成用例数", "条", True),
    ("generated_test_passed", "生成通过", "条", True),
    ("assertions", "断言数", "个", True),
    ("assertions_per_case", "静态断言数 ÷ 全部执行用例数（兼容值）", "个/条", True),
    ("line_ratio", "行覆盖率", "百分点", True),
    ("statement_ratio", "语句覆盖率", "百分点", True),
    ("branch_ratio", "分支覆盖率", "百分点", True),
    ("coverage_gaps", "覆盖缺口条数", "条", False),
    ("mutation_gaps", "存活或无覆盖变异体", "个", False),
    ("defect_rate", "缺陷注入检出率", "百分点", True),
    ("provenance_ratio", "断言字面量可追溯", "百分点", True),
    ("token_total", "token 用量", "token", False),
    ("execution_seconds", "执行总时长", "秒", False),
    ("model_seconds", "模型等待时长", "秒", False),
    ("retry_count", "模型格式重试", "次", False),
)
HIGHER_IS_BETTER = {key: better for key, _, _, better in METRICS}


def metric_rows(scorecard):
    """把评分卡摊平成 {指标: 数值}，缺失一律 None。"""
    return observation_values(runner.ledger_metrics(scorecard))


usage_total = runner.ledger_token_total


def experiment_dirs(runs):
    """保留全部执行明细。合并稿与来源批次的入组资格由两种入口统一判断。"""
    runs = Path(runs)
    found = []
    for attempts in sorted(runs.rglob("attempts")):
        if not attempts.is_dir():
            continue
        if "project" in attempts.relative_to(runs).parts:
            continue
        found.append(attempts.parent)
    return found


def exclusion_snapshot(runs):
    """读取 <runs>/excluded.json 的作废清单。

    条目可用 experiment（目录名）或 path（相对 runs 的路径）指定实验；
    attempt 省略表示该实验下所有执行都作废。
    """
    path = Path(runs) / "excluded.json"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode(runner.detect_encoding(raw)))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as exc:
        raise SystemExit(f"作废清单读取失败：{path}：{exc}")
    entries = data.get("excluded") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise SystemExit(f"作废清单格式不对：{path} 需要 excluded 列表。")
    for entry in entries:
        if not isinstance(entry, dict) or not (entry.get("path") or entry.get("experiment")):
            raise SystemExit(f"作废清单条目缺少 path 或 experiment：{entry!r}")
        if entry.get("path") is not None and not isinstance(entry["path"], str):
            raise SystemExit("作废清单的 path 应为相对路径字符串。")
    return entries, hashlib.sha256(raw).hexdigest()


def load_exclusions(runs):
    return exclusion_snapshot(runs)[0]


def exclusion_for(path, experiment, attempt, exclusions):
    """提供相对路径时只按路径匹配。未提供路径才按实验名匹配。"""
    for entry in exclusions:
        if entry.get("attempt") and entry["attempt"] != attempt:
            continue
        if entry.get("path"):
            if str(entry["path"]).replace("\\", "/").removeprefix("./") == path:
                return entry
        elif entry.get("experiment") == experiment:
            return entry
    return None


def _attempt_api_evidence(experiment: Path, attempt: Path, fallback_settings=None):
    """Bind unique model_calls.json api_evidence & configured max_tokens for an attempt."""
    def _num(val):
        return val if type(val) in (int, float) and math.isfinite(val) else None

    summary_path = attempt / "execution_summary.json"
    summary = {}
    if summary_path.is_file():
        try:
            loaded = runner.read_json(summary_path)
            if isinstance(loaded, dict):
                summary = loaded
        except (OSError, ValueError):
            summary = {}
    settings = summary.get("settings") if isinstance(summary.get("settings"), dict) else (
        fallback_settings if isinstance(fallback_settings, dict) else {})
    configured_temp = _num(settings.get("temperature"))
    configured_max_tokens = _num(settings.get("max_tokens"))
    api_ev = None
    prompt_sha = summary.get("prompt_sha256")
    reply_sha = summary.get("model_reply_sha256")
    calls_path = experiment / "model_calls.json"
    if (all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in (prompt_sha, reply_sha))
            and calls_path.is_file()):
        try:
            calls_doc = runner.read_json(calls_path)
            calls = calls_doc.get("calls") if isinstance(calls_doc, dict) else None
            if isinstance(calls, list):
                from utt import call_evidence, model_lab
                matched = [
                    c for c in calls
                    if isinstance(c, dict) and c.get("status") == "ok"
                    and c.get("prompt_sha256") == prompt_sha
                    and c.get("raw_reply_sha256") == reply_sha
                ]
                repeated = model_lab.group_calls(calls)[1]
                if (len(matched) == 1
                        and not (isinstance(matched[0].get("call_id"), str) and matched[0]["call_id"] in repeated)):
                    call = matched[0]
                    model_ok = not settings.get("model") or call.get("requested_model") == settings["model"]
                    endpoint_ok = not settings.get("endpoint") or call.get("endpoint") == settings["endpoint"]
                    if model_ok and endpoint_ok and call.get("api_evidence") is not None:
                        ev = call_evidence.project(call)
                        if ev and not ev.get("evidence_conflict") and ev.get("request_sha256"):
                            api_ev = ev
                    if api_ev is None and call.get("simulation_source") == "fixture":
                        api_ev = {"simulated": True, "source": "fixture"}
        except (OSError, ValueError, RuntimeError, OverflowError):
            pass
    return api_ev, configured_temp, configured_max_tokens


def scan(runs, exclusions=None):
    """每次执行从自己的快照读取，外层生命周期配置只作显式回退。"""
    runs = Path(runs)
    if exclusions is None:
        exclusions = load_exclusions(runs)
    records = []
    for experiment in experiment_dirs(runs):
        rel = experiment.relative_to(runs).as_posix()
        attempts = experiment / "attempts"
        for attempt in sorted(path for path in attempts.glob("run-*") if path.is_dir()):
            card = runner.attempt_scorecard(attempt)
            entry = runner.ledger_observation(attempt, card, runs=runs)
            rec = observation_record({**entry, "path": rel}, exclusions, card)
            rec["_exp_dir"] = str(experiment)
            for candidate in (attempt / "inputs" / "run.json", experiment / "run.json"):
                if candidate.is_file():
                    try:
                        snap = runner.read_json(candidate)
                        if isinstance(snap, dict):
                            rec["_run_settings"] = snap
                            break
                    except (OSError, ValueError):
                        pass
            api_ev, cfg_temp, cfg_max_tok = _attempt_api_evidence(
                experiment, attempt, rec.get("_run_settings"))
            if api_ev is not None:
                rec["_api_evidence"] = api_ev
            if cfg_temp is not None:
                rec["_configured_temperature"] = cfg_temp
            if cfg_max_tok is not None:
                rec["_configured_max_tokens"] = cfg_max_tok
            records.append(rec)
    return records


STATUS_LABELS = {"ok": "完整", "partial": "部分", "invalid_run": "编译/运行失败",
                 "no_scorecard": "缺评分卡", "excluded": "已作废"}


def experiment_round(name, settings):
    try:
        explicit = int(settings.get("revision_round") or 0)
    except (TypeError, ValueError):
        explicit = 0
    if explicit:
        return explicit
    match = re.search(r"(?:^|_)(?:改进|revision)-R(\d+)(?:-p\d+)?", name)
    if match:
        return int(match.group(1))
    match = re.search(r"(?:^|_)rev(\d+)(?:p\d+)?(_|$)", name)
    if match:
        return int(match.group(1))
    match = re.search(r"-R(\d+)(?:-|$)", str(settings.get("variant") or ""))
    if match:
        return int(match.group(1))
    return 0


def experiment_role(name, settings):
    match = re.search(r"_revision-R(\d+)(?:-p(\d+))?(_|$)", name)
    if match:
        page = f" · 第 {match.group(2)} 页" if match.group(2) else ""
        return f"改进稿（第 {match.group(1)} 轮{page}）"
    match = re.search(r"(?:^|_)rev(\d+)(?:p(\d+))?(_|$)", name)
    if match:
        page = f" · 第 {match.group(2)} 页" if match.group(2) else ""
        return f"改进稿（第 {match.group(1)} 轮{page}）"
    match = re.search(r"_sample-(\d+)(_|$)", name)
    if match:
        return f"第 {int(match.group(1))} 次采样"
    match = re.search(r"(?:^|_)samp(\d+)(_|$)", name)
    if match:
        return f"第 {int(match.group(1))} 次采样"
    if re.search(r"_baseline(_|$)", name) or re.search(r"_base(_|$)", name):
        return "基线实验"
    if re.search(r"_comparison(_|$)", name) or re.search(r"_cmp(_|$)", name):
        return "人工对照"
    match = re.search(r"改进-R(\d+)-p(\d+)", name)
    if match:
        return f"改进稿（第 {match.group(1)} 轮 · 第 {match.group(2)} 页）"
    if re.fullmatch(r"batch-\d+", name):
        return "模型规划批次"
    round_no = experiment_round(name, settings)
    sample = settings.get("sample_index")
    if sample not in (None, ""):
        return f"第 {round_no} 轮采样" if round_no else "基线采样"
    if round_no:
        return f"第 {round_no} 轮改进"
    return "实验"


def index_dirs(runs):
    """索引要列出所有实验目录，包括还没执行过的改进稿草稿。"""
    runs = Path(runs)
    dirs = set(experiment_dirs(runs))
    for run_json in runs.rglob("run.json"):
        folder = run_json.parent
        parts = folder.relative_to(runs).parts
        if any(part in {"project", "generated_tests", "executed_tests", "attempts"} for part in parts):
            continue
        dirs.add(folder)
    return sorted(dirs, key=lambda folder: folder.relative_to(runs).as_posix())


def aggregation_inputs_digest(runs, source="scan"):
    """Bind a report to its ledger and the metadata that actually feeds the scan and index."""
    if source not in {"scan", "ledger"}:
        raise ValueError("未知的聚合数据源。")
    runs = Path(runs).resolve()
    digest = hashlib.sha256(("inputs-v1/" + source).encode())

    def add(path, *, directory=False):
        label = path.relative_to(runs).as_posix().encode("utf-8")
        if path.resolve() != path:
            raise ValueError("聚合输入存在重定向。")
        if directory:
            checksum = b"dir"
        else:
            try:
                with path.open("rb") as file:
                    content = hashlib.sha256()
                    for chunk in iter(lambda: file.read(1024 * 256), b""):
                        content.update(chunk)
                    checksum = content.digest()
            except FileNotFoundError:
                return
        digest.update(len(label).to_bytes(8, "big") + label + checksum)

    for ledger in (runs / "revision-drafts" / "runs.jsonl", runs / "runs.jsonl"):
        add(ledger)
    if source == "scan":
        for folder in index_dirs(runs):
            add(folder, directory=True)
            for name in ("run.json", "model_calls.json", "merged_batches.json", "baseline.json",
                         "parent_attempt.json", "prompt.txt", "model_reply.txt"):
                add(folder / name)
            for attempt in sorted((folder / "attempts").glob("run-*")):
                if attempt.is_dir():
                    add(attempt, directory=True)
                    for name in ("execution_summary.json", "scorecard.json", "inputs/run.json",
                                 "inputs/merged_batches.json", "inputs/prompt.txt", "inputs/model_reply.txt"):
                        add(attempt / name)
    return digest.hexdigest()


def baseline_label(folder):
    for filename in ("baseline.json", "parent_attempt.json"):
        path = folder / filename
        if not path.is_file():
            continue
        try:
            pointer = runner.read_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(pointer, dict) and pointer.get("experiment"):
            attempt = pointer.get("attempt") or ""
            return f'{pointer["experiment"]}/{attempt}' if attempt else str(pointer["experiment"])
    return ""


def short_time(value):
    text = str(value or "").strip()
    return text.replace("T", " ")[:16] if text else "—"


def index_markdown(runs, records):
    runs = Path(runs)
    by_path = {}
    for record in records:
        by_path.setdefault(record["path"], []).append(record)
    lines = [
        "# 实验索引", "",
        "由 `aggregate.py` 生成。v3.0 新目录名格式为 "
        "`<YYYYMMDD>_<配置组>_<角色>[_<模型>]_<4位ID>`；`第N次` 与 `改进-RN` 是旧目录，保留原名。"
        "**状态、开始和结束时间以当前 run.json 为准**。配置组、计划和采样号按入组执行显示，"
        "未入组时按首条执行显示。草稿使用当前配置。",
        "",
        "**轮次规则**：第 N 轮以完成第 6 节执行为准。第 8 节选 1 只生成第 N+1 轮草稿，当前实验不变；"
        "选 2 把草稿设为当前实验，仍未执行；执行完第 6 节才产生第 N+1 轮结果。",
        "",
        "| 目录 | 显示名 | 角色（设计角色） | 配置组 | 计划样本 | 轮次 | 采样号 | 状态 | 开始 | 结束 | 对比基准 | 备注 |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | --- | --- | --- | --- | --- |",
    ]
    for folder in index_dirs(runs):
        rel = folder.relative_to(runs).as_posix()
        settings = {}
        run_path = folder / "run.json"
        if run_path.is_file():
            try:
                settings = runner.read_json(run_path)
            except (OSError, ValueError):
                settings = {}
        if not isinstance(settings, dict):
            settings = {}
        rows = by_path.get(rel) or []
        selected = next((row for row in rows if row.get("sample_role") == "selected"), None)
        if rows:
            snapshot = selected or rows[0]
            for key in ("display_name", "variant", "sample_index", "expected_n", "design_role"):
                if key in snapshot:
                    settings[key] = snapshot[key]
        counts = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        state = runner.round_state(folder)
        life = runner.experiment_lifecycle(folder)
        count_text = "、".join(f"{STATUS_LABELS.get(status, status)} {count}"
                               for status, count in counts.items())
        status_text = f"{life['status_label']} · {count_text}" if count_text else life["status_label"]
        notes = []
        if selected:
            notes.append(f"入组执行 {selected['attempt']}")
        for row in rows:
            if row.get("exclude_reason"):
                notes.append(row["exclude_reason"])
            elif row.get("partial_reasons"):
                notes.append("；".join(row["partial_reasons"]))
        if life.get("status") == "failed" and life.get("failure_reason"):
            notes.append(f"{life.get('failure_stage') or '失败'}：{life['failure_reason']}")
        note_text = " ".join("；".join(dict.fromkeys(notes)).replace("|", "\\|").split())
        round_no = state["round"] or experiment_round(folder.name, settings)
        sample = settings.get("sample_index")
        role_text = experiment_role(folder.name, settings)
        design_role = str(settings.get("design_role") or "")
        role_cell = f"{role_text}（{design_role}）" if design_role else role_text
        display = (settings.get("display_name")
                   or (f"{settings.get('variant')} · {role_text}" if settings.get("variant") else folder.name))
        cells = [rel, display, role_cell,
                 str(settings.get("variant") or "未记录"),
                 str(settings.get("expected_n") if settings.get("expected_n") not in (None, "") else "—"),
                 str(round_no) if round_no else "—",
                 str(sample) if sample not in (None, "") else "—",
                 status_text, short_time(life.get("started_at")), short_time(life.get("finished_at")),
                 baseline_label(folder), note_text]
        lines.append("| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |")
    return "\n".join(lines) + "\n"


def write_index(runs, records):
    path = Path(runs) / "实验索引.md"
    path.write_text(index_markdown(runs, records), encoding="utf-8")
    return path


AUDIT_FIELDS = ("design_role", "pair_id", "expected_n", "scope_mode", "api_error", "path",
                "test_version", "sample_role", "settings_source", "exclude_reason", "evidence_status",
                "design_id", "template_sha256", "prompt_sha256", "generation_id", "generation_key",
                "lineage_limited", "independence_verified", "metric_issues", "executed_modified_file_count",
                "evaluation_sha256", "coverage_scope", "coverage_unit", "line_total", "branch_total", "test_scope",
                "defect_sample_sha256", "defect_injected", "defect_judged", "defect_detected")


def write_long(records, path):
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        write_row = csv_row_writer(stream)
        write_row(["experiment", "attempt", "variant", "sample_index", "model", "temperature",
                         "plan_source", "template", "sampled_at", "metric", "value", "unit", "status",
                         *AUDIT_FIELDS])
        for record in records:
            fields = [(key, unit) for key, _, unit, _ in METRICS]
            fields.extend((key, "百分点") for key in sorted(record["values"]) if key.startswith("mutation:"))
            for key, unit in fields:
                value = record["values"].get(key)
                status = record["status"] if record["status"] not in {"ok", "partial"} else (
                    "ok" if value is not None else "missing")
                write_row([record["experiment"], record["attempt"], record["variant"],
                                 record["sample_index"], record["model"], record["temperature"],
                                 record["plan_source"], record["template"],
                                 record["sampled_at"], key, "" if value is None else value, unit, status,
                                 *(record.get(field, "") for field in AUDIT_FIELDS)])


def write_wide(records, path):
    keys = [key for key, _, _, _ in METRICS]
    for record in records:
        keys.extend(sorted(key for key in record["values"] if key.startswith("mutation:")))
    keys = list(dict.fromkeys(keys))
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        write_row = csv_row_writer(stream)
        write_row(["experiment", "attempt", "variant", "sample_index", "model", "temperature",
                         "plan_source", "template", "sampled_at", "status", *keys,
                         *AUDIT_FIELDS])
        for record in records:
            write_row([record["experiment"], record["attempt"], record["variant"],
                             record["sample_index"], record["model"], record["temperature"],
                             record["plan_source"], record["template"], record["sampled_at"],
                             record["status"], *("" if record["values"].get(key) is None
                                                 else record["values"][key] for key in keys),
                             *(record.get(field, "") for field in AUDIT_FIELDS)])


def cliffs_delta(left, right):
    """left 相对 right 的优势量；正值表示 left 整体更大，范围 -1 到 1。

    任一组少于 2 个有效值时返回 None：单样本算不出有意义的效应量，
    直接给 ±1 会被引用成「效应量 1.0」。
    """
    if len(left) < 2 or len(right) < 2:
        return None
    greater = sum(1 for a in left for b in right if a > b)
    less = sum(1 for a in left for b in right if a < b)
    return round((greater - less) / (len(left) * len(right)), 3)


BOOTSTRAP = 2000
BOOTSTRAP_SEED = 0
EXACT_MAX_TOTAL = 50  # Resource bound for rank-sum dynamic programming, not a power threshold.


def statistical_settings():
    return {"schema": 1, "bootstrap_replicates": max(200, BOOTSTRAP), "seed": BOOTSTRAP_SEED,
            "bootstrap_input": "sorted", "interval": "percentile-median-95",
            "two_sided": "absolute-distance-from-null-center", "exact_max_total": EXACT_MAX_TOTAL,
            "small_sample": "conditional-label-permutation-midrank",
            "large_sample": "normal-ties-continuity", "multiplicity": "holm-per-contrast"}


def bootstrap_ci(values, *, confidence=0.95):
    """对中位数做 bootstrap 置信区间；次数由全局 BOOTSTRAP 控制。"""
    if len(values) < 2:
        return None
    # The same records may arrive in different orders via scan and ledger.
    values = sorted(values)
    rng = random.Random(BOOTSTRAP_SEED)
    n = max(200, BOOTSTRAP)
    estimates = sorted(statistics.median(rng.choices(values, k=len(values))) for _ in range(n))
    tail = int((1 - confidence) / 2 * n)
    return round(estimates[tail], 3), round(estimates[-1 - tail], 3)


def normal_cdf(value):
    return 0.5 * (1 + math.erf(value / math.sqrt(2)))


def valid_probability(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


def _permutation_p(ranks2, size, distance):
    """Count all fixed-size assignments. Equal observations are still distinct units."""
    n = len(ranks2)
    size = min(size, n - size)  # The complement reverses the sign of the centered sum.
    counts = [{0: 1}] + [{} for _ in range(size)]
    for seen, rank in enumerate(ranks2, 1):
        for k in range(min(seen, size), 0, -1):
            row = counts[k]
            for s, ways in counts[k - 1].items():
                row[s + rank] = row.get(s + rank, 0) + ways
    center = size * (n + 1)
    extreme = sum(ways for s, ways in counts[size].items() if abs(s - center) >= distance)
    return extreme / math.comb(n, size)


def mann_whitney_p(left, right):
    """独立样本 Mann-Whitney U 检验（双侧），返回 (p, 方法说明)。

    两个配置组是各自独立跑出来的，样本之间没有配对关系，不能用配对检验。
    零假设下要求标签可交换。使用距零假设中心至少与观测同样远的两侧。
    """
    left = [value for value in left if value is not None]
    right = [value for value in right if value is not None]
    if len(left) < 2 or len(right) < 2:
        return None, "样本不足（每组少于 2 个有效值）"
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in left + right):
        return None, "观测值无效，未检验"
    # All label permutations produce the same U at the null center. The exact
    # two-sided tail is one; no normal approximation with zero variance is needed.
    if all(v == left[0] for v in left + right):
        return 1.0, "Mann-Whitney U（全并列，所有置换的 U 相同，双侧 P=1）"
    combined = sorted([(value, 0) for value in left] + [(value, 1) for value in right],
                      key=lambda item: item[0])
    ranks2, ties, index = [0] * len(combined), 0, 0
    while index < len(combined):
        end = index
        while end + 1 < len(combined) and combined[end + 1][0] == combined[index][0]:
            end += 1
        average2 = index + end + 2
        for position in range(index, end + 1):
            ranks2[position] = average2
        size = end - index + 1
        ties += size ** 3 - size
        index = end + 1
    n1, n2 = len(left), len(right)
    rank_sum2 = sum(rank for rank, (_, group) in zip(ranks2, combined) if group == 0)
    total = n1 + n2
    distance = abs(rank_sum2 - n1 * (total + 1))
    if total <= EXACT_MAX_TOTAL:
        p = _permutation_p(ranks2, n1, distance)
        return p, "Mann-Whitney U（双侧精确置换，含并列）"
    variance = n1 * n2 / 12 * ((total + 1) - ties / (total * (total - 1)))
    if variance <= 0:
        return None, "并列校正方差无效，未纳入 Holm 校正"
    z_value = max(0, distance - 1) / (2 * math.sqrt(variance))
    # 直接计算尾概率，避免 1 - cdf 在极小的 P 值处丢失精度。
    pvalue = math.erfc(abs(z_value) / math.sqrt(2))
    return pvalue, "Mann-Whitney U（正态近似，含并列与连续性校正）"


def holm(items):
    """Holm 逐步校正；items 为 [(标签, p)]，返回 [(标签, p, 校正后 p)]。"""
    ordered = sorted((item for item in items if valid_probability(item[1])), key=lambda item: item[1])
    total, adjusted, previous = len(ordered), [], 0.0
    for index, (label, pvalue) in enumerate(ordered):
        value = min(1.0, (total - index) * pvalue)
        previous = max(previous, value)
        adjusted.append((label, pvalue, previous))
    return adjusted


def format_p(value):
    if not valid_probability(value):
        return "NA"
    return f"{value:.7g}" if value else "<1e-300"


def describe(values, *, intervals=True):
    values = [value for value in values if value is not None]
    if not values:
        return None
    return {"n": len(values), "median": round(statistics.median(values), 3),
            "mean": round(statistics.mean(values), 3),
            "sd": round(statistics.stdev(values), 3) if len(values) > 1 else None,
            "min": min(values), "max": max(values),
            "ci": bootstrap_ci(values) if intervals else None}


MIN_SAMPLES = 5


def sample_plan(members):
    """0 表示明确未设计划。旧账本未记录计划，不能据此判断已达标。"""
    plans, unknown = set(), False
    for record in members:
        value = record.get("expected_n")
        if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
            value = int(value)
        if type(value) is int and value >= 0:
            plans.add(value)
        else:
            unknown = True
    if len(plans) > 1:
        return 0, "计划冲突 " + "/".join(str(n) for n in sorted(plans))
    if unknown:
        return 0, "计划未知"
    return next(iter(plans), 0), ""


def group_expected_n(members):
    return sample_plan(members)[0]


def provenance_limit(members):
    if any(row.get("lineage_limited") for row in members):
        return "旧合并清单无法核实叶批次"
    if not all(row.get("independence_verified") is True for row in members):
        return "独立性未核实"
    return ""


def sample_limit(members):
    """组级门槛和逐指标门槛在概况、比较与检验中共用。"""
    expected, problem = sample_plan(members)
    if problem:
        return problem
    if expected and len(members) < expected:
        return f"{len(members)}/{expected}"
    if len(members) < MIN_SAMPLES:
        return f"n={len(members)}<{MIN_SAMPLES}"
    if sum(record["status"] == "ok" for record in members) < 2:
        return "完整样本少于 2"
    return provenance_limit(members) or group_conditions(members)


def conclusion_level(members):
    limit = sample_limit(members)
    return f"描述性（{limit}）" if limit else "按指标判断"


def comparison_limits(groups, baseline, labels):
    """逐项判断可比性，只有双方都达到门槛的指标才进入检验和 Holm 校正。"""
    limits = {}
    base = groups.get(baseline, [])
    baseline_limit = sample_limit(base)
    for name, members in groups.items():
        if name == baseline:
            continue
        group_limit = sample_limit(members)
        reason = f"基准组 {baseline_limit}" if baseline_limit else group_limit
        pooled = [*base, *members]
        reason = reason or evaluation_limit(pooled)
        thresholds = [max(MIN_SAMPLES, group_expected_n(g)) for g in (members, base)]
        for key in labels:
            counts = [sum(r["values"].get(key) is not None for r in g) for g in (members, base)]
            text = f"有效 n={counts[0]}/{counts[1]}（对比/基准）"
            reason_for_metric = reason or metric_limit(pooled, key)
            if reason_for_metric:
                text += f"，{reason_for_metric}"
            elif any(n < threshold for n, threshold in zip(counts, thresholds)):
                text += f"，需分别达到 {thresholds[0]}/{thresholds[1]}"
            else:
                text = ""
            limits[name, key] = text
    return limits


def load_ledger(runs):
    """读取追加式账本，按 (path, attempt) 保留最后一条。

    v3.0 起改进稿/采样也写顶层 `runs.jsonl`；旧版 `revision-drafts/runs.jsonl`
    仍读一次做兼容，不再作为新账本位置。
    """
    runs = Path(runs)
    legacy = runs / "revision-drafts" / "runs.jsonl"
    entries, lines = {}, 0
    for path in (legacy, runs / "runs.jsonl"):
        try:
            for item in runner.ledger_rows(path):
                lines += 1
                if path == legacy and not item["path"].startswith("revision-drafts/"):
                    item["path"] = "revision-drafts/" + item["path"]
                entries[(item["path"], item["attempt"])] = item
        except FileNotFoundError:
            continue
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        except OSError as exc:
            raise SystemExit(f"账本读取失败：{path}，{exc}") from exc
    return entries, lines


def observation_values(entry):
    entry = runner.checked_observation(entry)
    values = {key: entry.get(key) for key, *_ in METRICS}
    # Legacy ledgers used line_ratio for both Go statements and lines.
    # Without an explicit unit these cannot participate in either mean.
    if entry.get("coverage_unit") != "line":
        values["line_ratio"] = None
    if entry.get("coverage_unit") != "statement":
        values["statement_ratio"] = None
    if "execution_seconds" not in entry:
        values["execution_seconds"] = entry.get("wall_seconds")
    rates = entry.get("mutation_rates")
    if isinstance(rates, dict):
        for tool, rate in rates.items():
            values[f"mutation:{tool}"] = rate
            HIGHER_IS_BETTER.setdefault(f"mutation:{tool}", True)
    for key, value in values.items():
        if type(value) not in (int, float) or not math.isfinite(value):
            values[key] = None
    return values


def observation_record(entry, exclusions, card=None):
    """目录与账本使用同一状态、作废规则和指标。保留作废前的证据等级供对账。"""
    entry = runner.checked_observation(entry)
    path, attempt = entry["path"], entry["attempt"]
    experiment = entry.get("experiment") or path.rsplit("/", 1)[-1]
    excluded = exclusion_for(path, experiment, attempt, exclusions)
    status = {"ok": "ok", "partial": "partial", "invalid": "invalid_run"}.get(
        entry.get("status"), "no_scorecard")
    verified = entry.get("sources_verified", True) is True
    merged = bool(entry.get("source_ids") or entry.get("source_paths"))
    limited = entry.get("lineage_limited", merged)
    if merged and type(limited) is bool:
        limited = (limited or not entry.get("source_ids")
                   or entry.get("source_scheme") != "absolute-v1"
                   or entry.get("generation_lineage") is not True
                   or entry.get("sources_verified") is not True)
    generation = entry.get("generation_key", "")
    try:
        if entry.get("generation_id") and not entry.get("source_ids"):
            if generation != runner.generation_key(entry):
                verified = False
        elif "generation_key" not in entry and not entry.get("source_ids") and not entry.get("source_paths"):
            generation = runner.generation_key(entry)
        if generation != "" and (not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{64}", generation)):
            verified = False
            generation = ""
    except (ValueError, RecursionError):
        verified, generation = False, ""
    return {
        **{key: entry.get(key, "") for key in
           ("sample_index", "model", "temperature", "plan_source", "design_id", "design_role",
            "pair_id", "expected_n", "scope_mode", "template", "template_sha256", "sampled_at",
            "prompt_sha256", "display_name")},
        "path": path, "experiment": experiment, "attempt": attempt,
        "source_paths": entry.get("source_paths"),
        "source_ids": entry.get("source_ids") or [],
        "sources_verified": verified and type(limited) is bool,
        "generation_id": entry.get("generation_id", ""),
        "generation_key": generation,
        "lineage_limited": limited,
        "independence_verified": bool(verified and limited is False
                                      and runner.ledger_test_version(attempt, entry) == "original"
                                      and (merged or (entry.get("generation_id") and generation))),
        "source_scheme": entry.get("source_scheme"),
        "variant": str(entry.get("variant") or experiment),
        "settings_source": entry.get("settings_source", "legacy_ledger"),
        "test_version": runner.ledger_test_version(attempt, entry),
        "executed_modified_file_count": entry.get("executed_modified_file_count"),
        "evaluation_sha256": digest_field(entry, "evaluation_sha256"),
        "test_scope": entry.get("test_scope") if entry.get("test_scope") in ("all", "generated_only") else None,
        "defect_sample_sha256": digest_field(entry, "defect_sample_sha256"),
        **{"defect_" + k: entry["defect_counts"][k] for k in ("injected", "judged", "detected")
           if isinstance(entry.get("defect_counts"), dict) and runner.metric_count(entry["defect_counts"].get(k))},
        "coverage_scope": entry.get("coverage_scope") if entry.get("coverage_scope") in ("focus_files", "report_totals") else None,
        "coverage_unit": entry.get("coverage_unit") if entry.get("coverage_unit") in ("line", "statement") else None,
        "line_total": entry.get("line_total") if type(entry.get("line_total")) is int else None,
        "branch_total": entry.get("branch_total") if type(entry.get("branch_total")) is int else None,
        "metric_issues": "；".join(f"{k}：{v}" for k, v in (
            list((entry.get("metric_issues") or {}).items()) + [
                ("assertions_per_case", entry.get("assertion_mean_note")),
                ("token_total", entry.get("token_note"))]) if v),
        "scorecard": card, "values": observation_values(entry), "api_error": entry.get("api_error") or "",
        "status": "excluded" if excluded else status, "evidence_status": status,
        "diagnosis": ((card or {}).get("diagnosis") or {}).get("生成后测试") or "",
        "partial_reasons": entry.get("partial_reasons") or [],
        "exclude_reason": str((excluded or {}).get("reason") or ""),
    }


def ledger_records(ledger, exclusions=()):
    """只读账本与作废清单，不访问实验目录。"""
    return [observation_record(ledger[key], exclusions) for key in sorted(ledger)]


def merged_sources(records, runs=None):
    """新记录按确切路径匹配。早期账本只有合并计划说明时，限定在该实验的批次目录。"""
    sources, legacy, leaves = set(), set(), set()
    for row in records:
        leaves.update(row.get("source_ids") or ())
        if row.get("source_paths") is not None:
            sources.update(row["source_paths"])
        elif re.fullmatch(r"模型计划 \d+ 批", str(row.get("plan_source") or "")):
            match = re.fullmatch(r"(.+)/combined(?:/[^/]+)?", row["path"])
            if match:
                legacy.add(match.group(1) + "/batches")
    if leaves:
        sources.update(row["path"] for row in records if runner.batch_source_id(row["path"]) in leaves
                       or row.get("generation_key") in leaves
                       or (runs and runner.batch_source_id(runs / row["path"]) in leaves))
    if legacy:
        sources.update(row["path"] for row in records if row["path"].rpartition("/")[0] in legacy)
    return sources


def independent_groups(records, runs=None):
    """每个实验的首个未作废原稿决定归组。选择顺序与评分、完整性、配置无关。"""
    def order(record):
        match = re.match(r"run-(\d+)(?:-|$)", record["attempt"])
        return (record["test_version"] != "original",
                int(match.group(1)) if match else math.inf, record["attempt"], record["path"])

    # 核验到首个未作废原稿为止。此前每个序号都应有核验稿或作废记录。
    ordered = sorted(records, key=order)
    first, accounted = {}, {}
    for record in ordered:
        number = order(record)[1]
        if record["test_version"] == "reviewed" or record["status"] == "excluded":
            accounted.setdefault(record["path"], set()).add(number)
        else:
            first.setdefault(record["path"], number)
    unverified = {path for path, number in first.items()
                  if 1 < number < math.inf
                  and sum(0 < n < number for n in accounted.get(path, ())) < number - 1}
    sources = merged_sources(records, runs)
    for row in records:
        if row["status"] == "excluded":
            continue
        # 旧账本跨根时曾把中间目录摘要记作叶批次。不能仅凭这些摘要确认独立性。
        scheme = row.get("source_scheme")
        ids = set(row.get("source_ids") or ())
        direct = {runner.batch_source_id(path) for path in row.get("source_paths") or ()}
        if (not row.get("sources_verified", True) or scheme not in (None, "absolute-v1")
                or (scheme is None and ids and ids != direct)):
            unverified.add(row["path"])
    groups, seen, used_sources = {}, set(), set()
    for record in ordered:
        path = record["path"]
        # 旧清单只有直接来源。已计入的来源批次不能再贡献独立样本，与输出目录、配置及得分无关。
        paths = record.get("source_paths") or ()
        identity = set(record.get("source_ids") or ())
        if record.get("generation_key"):
            identity.add(record["generation_key"])
        elif (not paths and not identity and record.get("model") and record.get("sample_index")
              and re.fullmatch("[0-9a-fA-F]{64}", str(record.get("prompt_sha256", "")))):
            # A weak legacy match can reduce descriptive duplication, never prove independence.
            identity.add(("legacy", str(record["model"]), str(record["sample_index"]),
                          record["prompt_sha256"].lower()))
        identity.update(map(runner.batch_source_id, paths))
        if runs:
            identity.update(runner.batch_source_id(runs / path) for path in paths)
        if record["status"] == "excluded":
            role = "excluded"
        elif record["path"] in sources:
            role = "merged_source"
        elif record["test_version"] == "reviewed":
            role = "reviewed"
        elif record["path"] in unverified:
            role = "unverified"
        elif path in seen or not identity.isdisjoint(used_sources):
            seen.add(path)
            role = "replay"
        else:
            seen.add(path)
            if identity:
                used_sources.update(identity)
            role = "unusable"
            if record["status"] in {"ok", "partial"}:
                role = "selected"
                groups.setdefault(record["variant"], []).append(record)
        record["sample_role"] = role
    return groups


def ledger_check(records, ledger):
    """核对目录扫描结果与账本；目录可手改，账本追加写入，两者不一致要显式报告。"""
    scanned = {(record["path"], record["attempt"]): record for record in records}
    if not ledger:
        return {"enabled": False, "scanned": len(scanned), "ledger": 0,
                "missing": [], "extra": [], "mismatched": []}
    missing = sorted(set(scanned) - set(ledger))
    extra = sorted(set(ledger) - set(scanned))
    mismatched = []
    for key in sorted(set(scanned) & set(ledger)):
        record, entry = scanned[key], ledger[key]
        status = record.get("evidence_status", record["status"])
        status = "invalid" if status == "invalid_run" else status
        fields = []
        if entry.get("status") and entry["status"] != status:
            fields.append(f'状态 {entry["status"]}→{status}')
        if entry.get("use_cases") != record["values"].get("use_cases"):
            fields.append(f'用例 {entry.get("use_cases")}→{record["values"].get("use_cases")}')
        for metric, label in (("line_ratio","行覆盖"), ("statement_ratio","语句覆盖"),
                              ("generated_test_total","生成用例"), ("generated_test_passed","生成通过")):
            if entry.get(metric) != record["values"].get(metric):
                fields.append(f'{label} {entry.get(metric)}→{record["values"].get(metric)}')
        for name, label in (("variant", "配置组"), ("model", "模型"), ("temperature", "温度"),
                            ("evaluation_sha256", "执行条件指纹"), ("coverage_scope", "覆盖范围"),
                            ("defect_sample_sha256", "注入集合指纹"), ("test_scope", "测试执行范围"),
                            ("line_total", "行或语句分母"), ("branch_total", "分支分母"),
                            ("template", "模板"), ("template_sha256", "模板完整指纹"),
                            ("design_id", "设计编号"), ("sample_index", "采样号"),
                            ("sampled_at", "采样时间"), ("prompt_sha256", "提示词指纹"),
                            ("test_version", "执行版本"), ("expected_n", "计划样本"),
                            ("executed_modified_file_count", "相对原稿改动文件数"),
                            ("scope_mode", "范围模式"), ("token_total", "Token 用量"),
                            ("generation_id", "生成标识"), ("generation_key", "生成来源"),
                            ("lineage_limited", "合并来源限制"), ("sources_verified", "来源核实"),
                            ("source_paths", "合并来源"), ("source_ids", "来源批次身份")):
            if name not in entry:
                continue
            before = entry[name] if name != "variant" else entry[name] or record["experiment"]
            after = record["values"][name] if name == "token_total" else record.get(name)
            if before != after:
                fields.append(f"{label} {before}→{after}")
        if fields:
            mismatched.append((key, fields))
    return {"scanned": len(scanned), "ledger": len(ledger), "missing": missing,
            "extra": extra, "mismatched": mismatched}


def group_summary_lines(groups, usable, baseline):
    lines = []
    names = list(groups)
    labels = [key for key, _, _, _ in METRICS] + sorted(
        {key for record in usable for key in record["values"] if key.startswith("mutation:")})
    display = {key: label for key, label, _, _ in METRICS}
    limits = comparison_limits(groups, baseline, labels)
    lines += ["", "## 分组概况", "",
              "| 配置组 | 入组记录（完整/部分） | 计划样本 | 结论级别 | 模型 | temperature | 计划来源 | 范围模式 | 测试执行范围 | 模板代码 |",
              "| --- | ---: | ---: | --- | --- | --- | --- | --- | --- | --- |"]
    config_warnings = []
    baseline_limit = sample_limit(groups[baseline]) if baseline in groups else ""
    for name, members in groups.items():
        models = "、".join(sorted({str(record["model"]) for record in members if record["model"]})) or "未记录"
        temperatures = "、".join(sorted({str(record["temperature"]) for record in members
                                        if record["temperature"] != ""})) or "未记录"
        modes = "、".join(sorted({str(record["plan_source"]) for record in members
                                  if record["plan_source"]})) or "未记录"
        templates = "、".join(sorted({record["template"] for record in members
                                      if record["template"]})) or "未记录"
        complete_count = sum(1 for record in members if record["status"] == "ok")
        partial_count = len(members) - complete_count
        expected, problem = sample_plan(members)
        level = conclusion_level(members)
        if not sample_limit(members):
            eligible = {key for (group, key), limit in limits.items()
                        if (name == baseline or name == group) and not limit}
            if baseline_limit:
                level = f"描述性（基准组 {baseline_limit}）"
            elif eligible:
                level = f"可做组间比较（仅限达标的 {len(eligible)} 项指标）"
            else:
                level = "描述性（无可比组或指标）"
        scopes = "、".join(sorted({str(r.get("scope_mode") or "未记录") for r in members}))
        execution = {"all": "按项目命令", "generated_only": "仅生成文件"}
        test_modes = "、".join(sorted({execution.get(r.get("test_scope"), "未核实") for r in members}))
        lines.append(f"| {name} | {len(members)}（{complete_count}/{partial_count}） "
                     f"| {problem or expected or '未设'} | {level} | {models} | {temperatures} | {modes} | {scopes} | {test_modes} | {templates} |")
        model_set = {str(record["model"]) for record in members if record["model"]}
        temp_set = {str(record["temperature"]) for record in members if record["temperature"] != ""}
        mode_set = {str(record["plan_source"]) for record in members if record["plan_source"]}
        scope_set = {str(record.get("scope_mode", "")) for record in members if record.get("scope_mode")}
        template_set = {record["template"] for record in members if record["template"]}
        if len(model_set) > 1 or len(temp_set) > 1 or len(mode_set) > 1 or len(scope_set) > 1 or len(template_set) > 1:
            config_warnings.append(
                f"组「{name}」内配置不一致：模型 {'、'.join(sorted(model_set)) or '未记录'}；"
                f"temperature {'、'.join(sorted(temp_set)) or '未记录'}；"
                f"计划来源 {'、'.join(sorted(mode_set)) or '未记录'}；"
                f"范围模式 {'、'.join(sorted(scope_set)) or '未记录'}；"
                f"模板代码 {'、'.join(sorted(template_set)) or '未记录'}。统计已合并，建议按配置拆组。")
    if config_warnings:
        lines += ["", "### 组内配置提示", ""] + [f"- {note}" for note in config_warnings]
    if baseline_limit:
        lines += ["", f"结论级别：描述性。基准组「{baseline}」未满足比较条件（{baseline_limit}），"
                      "本次不做显著性检验。"]
    lines += ["", "## 主指标分组统计", "",
              "中位数 [95% bootstrap 置信区间]（样本数）。缺失值按 NA 处理，没有当成 0。", ""]
    header = "| 指标 | " + " | ".join(names) + " |"
    lines += [header, "| --- |" + " ---: |" * len(names)]
    spread_warnings = []
    for key in labels:
        cells = []
        for name in names:
            values = [record["values"].get(key) for record in groups[name]]
            limited = provenance_limit(groups[name]) or group_conditions(groups[name]) or metric_limit(groups[name], key)
            stats = describe(values, intervals=not limited)
            if stats is None:
                cells.append("NA")
            else:
                interval = f" [{stats['ci'][0]}, {stats['ci'][1]}]" if stats["ci"] else ""
                if stats["n"] > 1 and limited:
                    interval = " 仅描述"
                cells.append(f"{stats['median']}{interval}（n={stats['n']}）")
            clean = [value for value in values if value is not None]
            is_ratio = (key in {"line_ratio", "statement_ratio", "branch_ratio", "defect_rate", "provenance_ratio"}
                        or key.startswith("mutation:"))
            is_count = key in {"use_cases", "passed", "generated_test_total", "generated_test_passed",
                               "assertions", "coverage_gaps", "mutation_gaps"}
            if len(clean) >= 3:
                if is_ratio and max(clean) - min(clean) >= 30:
                    spread_warnings.append(
                        f"组「{name}」的「{display.get(key, key)}」跨度 {min(clean):g}–{max(clean):g}，"
                        "疑似混入不同配置或无效样本；先核对 excluded.json 和组内配置。")
                elif is_count and min(clean) > 0 and max(clean) >= 2 * min(clean):
                    spread_warnings.append(
                        f"组「{name}」的「{display.get(key, key)}」跨度 {min(clean):g}–{max(clean):g}，"
                        "疑似混入不同配置或无效样本；先核对 excluded.json 和组内配置。")
        lines.append(f"| {display.get(key, key)} | " + " | ".join(cells) + " |")
    if spread_warnings:
        lines += ["", "### 组内离散度提示", ""] + [f"- {note}" for note in spread_warnings[:8]]

    if baseline in groups and len(groups) > 1:
        lines += ["", f"## 与基准组「{baseline}」的比较", "",
                  "仅当独立性已核实且满足各项门槛时，使用独立样本 Mann-Whitney U 检验，不做配对。"
                  "执行条件指纹须完整且相同，覆盖率另核对范围、单位和分母，注入检出率另核对实际注入样本。条件混杂时请按项目和环境分层。"
                  "效应量报 Cliff's delta，P 值经 Holm 校正。描述性差异不能单独证明处理效果。", ""]
        for name in names:
            if name == baseline:
                continue
            rows, pending = [], []
            for key in labels:
                left = [r["values"][key] for r in groups[name] if r["values"].get(key) is not None]
                right = [r["values"][key] for r in groups[baseline] if r["values"].get(key) is not None]
                limit = limits[name, key]
                if limit:
                    pvalue, method = None, f"描述性（{limit}）"
                else:
                    pvalue, method = mann_whitney_p(left, right)
                if valid_probability(pvalue):
                    pending.append((key, pvalue))
                elif pvalue is not None:
                    pvalue, method = None, "检验返回无效概率，未纳入 Holm 校正"
                rows.append((key, left, right, pvalue, method))
            corrected = {label: adjusted for label, _, adjusted in holm(pending)}
            lines += [f"### {name} vs {baseline}", "",
                      "| 指标 | Cliff's delta | 中位数差 | P | Holm 校正后 P | 检验 |",
                      "| --- | ---: | ---: | ---: | ---: | --- |"]
            for key, left, right, pvalue, method in rows:
                delta = cliffs_delta(left, right)
                gap = round(statistics.median(left) - statistics.median(right), 3) if left and right else None
                lines.append(f"| {display.get(key, key)} | {'NA' if delta is None else f'{delta:+g}'} "
                             f"| {'NA' if gap is None else f'{gap:+g}'} "
                             f"| {format_p(pvalue)} | {format_p(corrected.get(key))} | {method} |")
            if not pending:
                lines += ["", "没有满足检验条件的指标，仅报告描述性差异。", ""]
    return lines


def summary_markdown(records, groups, baseline, ledger=None, *, ledger_only=False):
    complete = [record for record in records if record["status"] == "ok"]
    partial = [record for record in records if record["status"] == "partial"]
    usable = [record for members in groups.values() for record in members]
    invalid = [record for record in records if record["status"] == "invalid_run"]
    missing = [record for record in records if record["status"] == "no_scorecard"]
    excluded = [record for record in records if record["status"] == "excluded"]
    lines = ["# 实验聚合汇总", "",
             f"执行记录 {len(records)} 条：完整 {len(complete)} 条，部分 {len(partial)} 条，"
             f"编译/运行失败 {len(invalid)} 条，缺评分卡 {len(missing)} 条，已作废 {len(excluded)} 条。"]
    independent = [row for row in usable if row.get("independence_verified")]
    selected_complete = sum(record["status"] == "ok" for record in independent)
    lines.append(f"已核实独立样本 {len(independent)} 条（完整 {selected_complete}，部分 {len(independent) - selected_complete}）。"
                 "每个实验路径只取首个未作废原稿，按执行序号、目录名排序。"
                 "首稿无效时不以重跑替代，核验稿与重跑只列执行明细。"
                 "同一生成的副本或共享来源批次的合并稿最多计一次。")
    if len(independent) != len(usable):
        lines.append(f"无法核实为独立样本 {len(usable) - len(independent)} 条。涉及组仅描述记录分布，"
                     "不报告置信区间或显著性。不同目录不能证明独立生成。")
    if any(row.get("lineage_limited") for row in usable):
        lines.append("旧合并清单无法核实叶批次。跨根旧相对路径按来源根最多保留一份，涉及组仅作描述。")
    for role, label in (("merged_source", "合并稿已有执行，来源批次仅列明细"),
                        ("unverified", "此前执行序号缺失、版本或合并来源无法核实，后续执行不入组")):
        paths = sorted({r["path"] for r in records if r.get("sample_role") == role})
        if paths:
            lines.append(f"{label}（{len(paths)} 个实验）：" + "、".join(paths[:12]))
    if not usable:
        lines.append("没有可用的独立原稿，以下仅供核对执行明细，不做组间检验。")
    unknown = sum(record.get("test_version") == "unknown" for record in records)
    if unknown:
        lines.append(f"{unknown} 条旧记录未标明执行版本。仅在实验没有未作废的明确原稿时，"
                     "按同一顺序选取一条版本未知的记录。")
    if ledger_only:
        lines.append("本次仅使用账本与作废清单，未扫描实验目录，未执行目录对账。")
    for source, description in (("execution_summary.json", "执行摘要中的设置"),
                                ("run.json", "外层 run.json，可能与执行时不同"),
                                ("missing", "无可用配置"), ("legacy_ledger", "旧账本未记录配置来源")):
        count = sum(record.get("settings_source") == source for record in records)
        if count:
            lines.append(f"{count} 条执行缺少可核实的 inputs/run.json 快照，配置来源为{description}。")
    for label, items in (("编译/运行失败", invalid), ("缺评分卡", missing)):
        if items:
            lines.append(f"{label}的执行已单列，不参与统计：" + "、".join(
                f'{record["path"]}/{record["attempt"]}' for record in items[:12]))
    if excluded:
        lines.append("已作废的执行不参与统计：" + "、".join(
            f'{record["path"]}/{record["attempt"]}'
            + (f'（{record["exclude_reason"]}）' if record["exclude_reason"] else "")
            for record in excluded[:12]))
    if partial:
        lines.append("部分证据执行（入组选取后按已有指标统计）：" + "、".join(
            f'{record["path"]}/{record["attempt"]}'
            + (f'（{"；".join(record["partial_reasons"])}）' if record["partial_reasons"] else "")
            for record in partial[:12]))
    rejected_metrics = [r for r in records if r.get("metric_issues")]
    if rejected_metrics:
        lines += ["", "### 异常指标隔离", "",
                  "异常原值不计入有效观测，不补零。原始计数可核实时重算总数或均值。完整原因见 CSV 的 metric_issues 列。"]
        lines.extend(f"- {r['path']}/{r['attempt']}：{r['metric_issues']}" for r in rejected_metrics[:12])
    if usable:
        lines.extend(group_summary_lines(groups, usable, baseline))
        try:
            from utt import cross_platform
            cp_rows = []
            for row in usable:
                rj = row.get("_run_settings") if isinstance(row.get("_run_settings"), dict) else None
                api_ev = row.get("_api_evidence") if isinstance(row.get("_api_evidence"), dict) else None
                vals = row.get("values") if isinstance(row.get("values"), dict) else {}
                temp = row.get("_configured_temperature")
                if temp is None:
                    raw_temp = row.get("temperature")
                    temp = float(raw_temp) if type(raw_temp) in (int, float) and math.isfinite(raw_temp) else None
                max_tok = row.get("_configured_max_tokens")
                if max_tok is None and isinstance(rj, dict):
                    raw_mt = rj.get("max_tokens")
                    max_tok = raw_mt if type(raw_mt) in (int, float) and math.isfinite(raw_mt) else None
                cp_rows.append(cross_platform.enrich_comparison_row(
                    {"name": row.get("path") or row.get("experiment"), "model": row.get("model"),
                     "model_mode": (rj or {}).get("model_mode") or "",
                     "wall_seconds": vals.get("execution_seconds"),
                     "configured_temperature": temp,
                     "configured_max_tokens": max_tok,
                     "request_protocol": (api_ev or {}).get("protocol"),
                     "mutation_tools": {"measured": True} if vals.get("mutation_gaps") is not None else {}},
                    rj,
                    api_evidence=api_ev,
                    exp_dir=row.get("_exp_dir"),
                ))
            cross_platform.group_session_costs(cp_rows)
            audit = cross_platform.audit_cross_platform(cp_rows)
            if (audit.get("is_cross_platform") or audit.get("mixed_real_and_simulated")
                    or audit.get("authenticity_note") or audit.get("mixed_simulated_and_unverified")
                    or any((r.get("cost_summary") or {}).get("scope") == "session" for r in cp_rows)):
                lines.extend(cross_platform.format_cross_platform_markdown(audit, cp_rows))
        except Exception:
            pass
    lines += ["", "## 口径说明", "",
              "- results.csv 与 results_wide.csv 保留每次执行。sample_role 为 selected 表示纳入描述统计。独立性另见 independence_verified。",
              "- 两组都须满足独立样本至少 5 条、完整样本至少 2 条且已达计划量。"
              "各指标有效样本也须分别达到 5 条和计划量。旧账本计划未知或组内计划冲突时仅作描述。",
              "- 完整=测试全通过且已配置的证据阶段都有结果；部分=有用例失败或覆盖率/变异阶段被跳过，"
              "按已有指标参与统计，缺失指标记 NA。",
              "- 已作废的执行由 <runs>/excluded.json 指定，不参与分组和检验。",
              "- 缺失、失败、超时分别记为 missing／no_scorecard，不参与均值计算，也不当成 0。",
              f"- 中位数区间按排序后的样本有放回重抽 {max(200, BOOTSTRAP)} 次，固定种子 {BOOTSTRAP_SEED}。",
              f"- 组间检验用 Mann-Whitney U（独立样本）。每项两组合计有效数不超过 {EXACT_MAX_TOTAL} 时，"
              "按并列平均秩计算偏离中心至少和观测一样远的标签分配比例。零假设下要求标签可交换。"
              "更大样本用带并列和连续性校正的正态近似。组间人数悬殊时需谨慎解读。"
              "每个对比组与基准组之间仅对返回有效概率的指标做 Holm 校正。全并列项以双侧置换 P=1 计入，无法计算的项记为 NA 并排除。",
              "- Cliff's delta 在任一组有效值少于 2 个时记 NA：单样本无法估计效应量，不能写成 ±1。",
              "- 断言数按执行稿源码静态统计，循环和参数化不展开。兼容比值的分母含原项目用例及参数化条目，不能推算每条生成用例执行的断言次数。",
              "- 变异分数使用「杀死/（杀死+存活）」有效口径，超时与可疑变异体不进分母。",
              "- 缺陷注入检出率与变异分数是两个口径，不能混用。",
              "- 覆盖率在分母不同的执行之间不可直接比较；跨语言项目要先确认覆盖口径。"]
    if ledger is not None:
        lines += ["", "## 实验账本核对", ""]
        if not ledger.get("enabled", True):
            lines.append(f"该目录还没有 `runs.jsonl`（旧实验不补账）；目录扫描 {ledger['scanned']} 条，"
                         "新执行会自动追加账本。")
        else:
            lines.append(f"账本条目 {ledger['ledger']} 条，目录扫描 {ledger['scanned']} 条；"
                         "账本是追加写入的审计记录，目录扫描仍是统计口径。")
            if ledger["missing"]:
                lines.append("- 目录中有、账本缺失："
                             + "、".join(f"{path}/{attempt}" for path, attempt in ledger["missing"][:10])
                             + (f" 等 {len(ledger['missing'])} 条" if len(ledger["missing"]) > 10 else ""))
            if ledger["extra"]:
                lines.append("- 账本中有、目录已不存在："
                             + "、".join(f"{path}/{attempt}" for path, attempt in ledger["extra"][:10])
                             + (f" 等 {len(ledger['extra'])} 条" if len(ledger["extra"]) > 10 else ""))
            if ledger["mismatched"]:
                lines.append("- 账本与目录指标不一致：")
                lines.extend(f"  - {path}/{attempt}：" + "；".join(fields)
                             for (path, attempt), fields in ledger["mismatched"][:10])
            if not (ledger["missing"] or ledger["extra"] or ledger["mismatched"]):
                lines.append("- 全部一致。")
    return "\n".join(lines) + "\n"


def ledger_index_markdown(records):
    lines = ["# 实验索引", "", "仅列账本中记录的执行，未扫描实验目录。", "",
             "| 实验路径 | 执行 | 配置组 | 采样号 | 计划样本 | 版本 | 状态 | 作废原因 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in records:
        cells = (row["path"], row["attempt"], row["variant"], row["sample_index"],
                 row["expected_n"], row["test_version"], STATUS_LABELS[row["status"]], row["exclude_reason"])
        lines.append("| " + " | ".join(" ".join(str(v).split()).replace("|", "\\|") for v in cells) + " |")
    return "\n".join(lines) + "\n"


@contextmanager
def aggregation_lock(out):
    """同一输出目录只允许一次写入。进程退出时由系统释放锁，包括意外中断。"""
    with (out / ".aggregation.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("无法锁定输出目录，请检查是否有聚合正在运行。") from exc
        yield


def deletion_stamp(data):
    data = data or b""
    return [len(data), hashlib.sha256(data).hexdigest()]


def pending_deletions(out):
    return [p for p in out.iterdir() if p.name.casefold().startswith(".deleting-")]


def _checked_node(path, directory):
    import stat
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
            or path.resolve() != path or (not directory and info.st_nlink != 1)):
        raise ValueError("删除记录路径异常")
    return info


def _recover_one(root, stage):
    """Caller holds both locks. Preserve the sole copy even after commit."""
    _checked_node(stage, True)
    journal = stage / "operation.json"
    _checked_node(journal, False)
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复的删除记录字段")
        return result

    meta = json.loads(journal.read_bytes(), object_pairs_hook=unique)
    name = meta["target"]
    if (not re.fullmatch(r"\.deleting-[0-9a-f]{32}", stage.name)
            or not name or name in (".", "..") or Path(name).name != name
            or any(c in name for c in ("/", "\\", ":")) or name.rstrip(" .") != name
            or name.casefold() in {"derived", "research", "experiment", "data", "revision-drafts"}
            or meta["root"] != str(root) or meta["stage"] != stage.name):
        raise ValueError("删除记录与运行根不匹配")
    target, saved = root / name, stage / "project"
    staged = os.path.lexists(saved)
    if staged == os.path.lexists(target):
        raise ValueError("暂存目录或原位置存在冲突")
    current = saved if staged else target
    info = _checked_node(current, True)
    _checked_node(current / "run.json", False)
    if (not info.st_ino or [info.st_dev, info.st_ino] != meta["identity"]
            or deletion_stamp((current / "run.json").read_bytes()) != meta["config"]):
        raise ValueError("删除对象已变化")
    ledger = root / "runs.jsonl"
    raw = b""
    if os.path.lexists(ledger):
        _checked_node(ledger, False)
        raw = ledger.read_bytes()
    # An unrelated writer may have appended after the crash. Never rewrite its bytes.
    def matches(stamp):
        size, digest = stamp
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("删除记录摘要无效")
        if size > len(raw):
            return False
        return (deletion_stamp(raw[:size]) == stamp and
                (not size or size == len(raw) or raw[size-1:size] == b"\n" or raw[size:size+1] == b"\n"))
    before, after = matches(meta["before"]), matches(meta["after"])
    if not before and not after:
        raise ValueError("无法核实账本")
    # The retained ledger may itself be a prefix of the original. Prefer a
    # complete preimage. With identical images conservatively restore the files.
    rollback = before
    if not rollback and not staged:
        raise ValueError("账本已提交但原目录仍存在")
    if os.path.lexists(ledger):
        has_rows = any(Path(row["path"]).is_relative_to(Path(name)) for row in runner.ledger_rows(ledger))
        if has_rows != (rollback and meta["before"] != meta["after"]):
            raise ValueError("账本记录与删除阶段冲突")
    if rollback and staged:
        saved.rename(target)
    archive = stage.with_name(".retained-" + uuid.uuid4().hex)
    stage.rename(archive)
    print("已恢复中断删除：" + ("原目录已还原" if rollback else "账本已提交，保留隔离原件") + "，" + archive.name)


def recover_deletions(root):
    try:
        out = root / "derived"
        _checked_node(out, True)
        pending = pending_deletions(out)
        if len(pending) > 1:
            raise ValueError("多笔未完成删除")
        for stage in pending:
            _recover_one(root, stage)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise SystemExit("存在未完成的删除，已停止聚合。请核查暂存原件与账本。") from exc


@contextmanager
def report_transaction(runs, out):
    # A custom output path must not bypass the owning root's deletion lock.
    canonical = runs / "derived"
    if runner._is_link_like(canonical) or canonical.resolve() != canonical:
        raise SystemExit("聚合根目录重定向。")
    canonical.mkdir(exist_ok=True)
    with aggregation_lock(canonical), runner.ledger_transaction(runs):
        recover_deletions(runs)
        if out == canonical:
            yield
        else:
            with aggregation_lock(out):
                yield


def publish_reports(runs, out, stage, state):
    """所有文件准备好后再替换，最后提交清单。写入中断时网站仍会拒绝读取。"""
    targets = {name: out / name for name in ("results.csv", "results_wide.csv", "Summary.md")}
    targets["实验索引.md"] = runs / "实验索引.md"
    digests = {name: hashlib.sha256((stage / name).read_bytes()).hexdigest() for name in targets}
    previous = stage / "previous"
    previous.mkdir()
    written = []
    try:
        for name, target in targets.items():
            if target.is_file():
                shutil.copyfile(target, previous / name)
            if target.parent == out:
                (stage / name).replace(target)
            else:
                # --out 可以与索引位于不同磁盘。
                storage.atomic_write_bytes(target, (stage / name).read_bytes())
            written.append(target)
        if exclusion_snapshot(runs)[1] != state["exclusions_sha256"]:
            raise SystemExit("聚合期间作废清单已变更，请重新聚合。")
        if aggregation_inputs_digest(runs, state["source"]) != state["inputs_sha256"]:
            raise SystemExit("聚合期间实验或账本发生变化，请重新聚合。")
        runner.save_json(out / "aggregation.json", {**state, "status": "ok", "files": digests})
    except BaseException:
        for target in reversed(written):
            old = previous / target.name
            if old.is_file():
                storage.atomic_write_bytes(target, old.read_bytes())
            else:
                target.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description="跨实验聚合")
    parser.add_argument("runs", help="存放各实验目录的父目录")
    parser.add_argument("--out", default="", help="输出目录，默认 <runs>/derived")
    parser.add_argument("--baseline", default="", help="基准配置组名；默认取排序后的第一组")
    parser.add_argument("--bootstrap", type=int, default=2000, help="bootstrap 次数，默认 2000")
    parser.add_argument("--ledger", action="store_true",
                        help="只读 runs.jsonl 账本，不再扫描实验目录（账本为空时报错）")
    parser.add_argument("--aggregation-id", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()

    global BOOTSTRAP
    BOOTSTRAP = max(200, args.bootstrap)
    runs = Path(args.runs).expanduser().resolve(strict=True)
    if not runs.is_dir():
        raise SystemExit(f"不是目录：{runs}")
    out = Path(args.out).expanduser().resolve() if args.out else runs / "derived"
    out.mkdir(parents=True, exist_ok=True)
    with report_transaction(runs, out):
        state = {"aggregation_id": uuid.uuid4().hex, "status": "running", "files": {},
                 "exclusions_sha256": "", "source": "ledger" if args.ledger else "scan",
                 "statistics": statistical_settings()}
        manifest = out / "aggregation.json"
        if args.aggregation_id:
            # A queued web worker must not supersede a newer request or CLI run.
            owner = runner.read_json(manifest)
            if (not isinstance(owner, dict) or owner.get("status") != "running"
                    or args.aggregation_id != owner.get("aggregation_id")):
                raise SystemExit("聚合请求已被取代，请刷新当前报告。")
            state["aggregation_id"] = args.aggregation_id
        runner.save_json(manifest, state)
        try:
            exclusions, state["exclusions_sha256"] = exclusion_snapshot(runs)
            state["inputs_sha256"] = aggregation_inputs_digest(runs, state["source"])
            ledger, ledger_lines = load_ledger(runs)
            if args.ledger:
                if not ledger:
                    raise SystemExit("账本为空或不存在；先跑一轮实验生成 runs.jsonl。")
                records = ledger_records(ledger, exclusions)
                check = None
            else:
                records = scan(runs, exclusions)
                check = ledger_check(records, ledger)
            if not records:
                raise SystemExit("没有找到 attempts/run-* 执行记录。")
            if not any(record["status"] in {"ok", "partial"} for record in records):
                raise SystemExit("没有可用样本：全部为已作废、编译/运行失败或缺评分卡。")
            groups = independent_groups(records, runs.absolute())
            baseline = args.baseline or min(groups, default="")
            if baseline and baseline not in groups:
                raise SystemExit(f"配置组 {baseline} 不存在，可选：{'、'.join(sorted(groups))}")
            with tempfile.TemporaryDirectory(dir=out, prefix=".agg-") as tmp:
                stage = Path(tmp)
                write_long(records, stage / "results.csv")
                write_wide(records, stage / "results_wide.csv")
                summary = summary_markdown(records, groups, baseline, check, ledger_only=args.ledger)
                (stage / "Summary.md").write_text(summary, encoding="utf-8")
                index = ledger_index_markdown(records) if args.ledger else index_markdown(runs, records)
                (stage / "实验索引.md").write_text(index, encoding="utf-8")
                publish_reports(runs, out, stage, state)
        except BaseException:
            runner.save_json(manifest, {**state, "status": "failed"})
            raise
    print(f"已写出 {runs / '实验索引.md'}")
    complete = sum(1 for record in records if record["status"] == "ok")
    partial = sum(1 for record in records if record["status"] == "partial")
    excluded = sum(1 for record in records if record["status"] == "excluded")
    print(f"执行 {len(records)} 条（完整 {complete}，部分 {partial}，已作废 {excluded}），"
          f"配置组 {len(groups)} 个，基准组 {baseline or '无'}")
    for name, members in groups.items():
        complete_n = sum(1 for record in members if record["status"] == "ok")
        print(f"  {name}：入组记录 {len(members)} 条（完整 {complete_n}，部分 {len(members) - complete_n}）")
    if args.ledger:
        print(f"账本 {ledger_lines} 行，未扫描实验目录。")
    elif ledger_lines:
        print(f"账本 {ledger_lines} 行，目录与账本不一致 {len(check['missing']) + len(check['extra']) + len(check['mismatched'])} 项")
    print(f"已写出 {out / 'results.csv'}、{out / 'results_wide.csv'}、{out / 'Summary.md'}")


if __name__ == "__main__":
    main()
