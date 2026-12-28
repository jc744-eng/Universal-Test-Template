"""候选缺陷人工裁决：把生成后测试的失败逐条判为真缺陷 / 测试错误 / 环境问题。

用法：
    python defect_adjudication.py <执行目录> [--list]
    python defect_adjudication.py <执行目录> --set D01 --reviewer 张三 --verdict real --note "最小复现见 ..."
    python defect_adjudication.py <执行目录> --set D02,D03 --reviewer 李四 --verdict test_error
    python defect_adjudication.py <执行目录> --report [--sync]

`--set` 可重复执行，每位评审各自登记；两名评审都登记后可计算一致率与 Cohen's kappa。
`--report` 生成 `缺陷裁决.md`；加 `--sync` 把汇总写回 `scorecard.json` 与 `Quality_Analysis.md`。
候选清单由第 7 节在生成后测试失败时写入 `candidate_defects.json`。
"""
import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import project_runner as runner  # noqa: E402

VERDICTS = {
    "real": "real", "真缺陷": "real", "defect": "real",
    "test_error": "test_error", "test": "test_error", "测试错误": "test_error",
    "environment": "environment", "env": "environment", "环境问题": "environment",
    "pending": "pending", "待判定": "pending",
}
LABELS = {"real": "真缺陷", "test_error": "测试错误", "environment": "环境问题", "pending": "待判定"}


def canonical(value):
    key = str(value or "").strip().casefold().replace("-", "_").replace(" ", "_")
    if key not in VERDICTS:
        raise SystemExit(f"未知判定 {value!r}；可用 real、test_error、environment、pending。")
    return VERDICTS[key]


def load(attempt):
    path = Path(attempt) / "candidate_defects.json"
    if not path.is_file():
        raise SystemExit(f"未找到 {path}。第 7 节只有在生成后测试失败时才生成候选缺陷清单。")
    data = runner.read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), list):
        raise SystemExit(f"{path} 格式不对：需要 candidates 列表。")
    return path, data


def latest_review(candidate):
    reviews = candidate.get("reviews") or {}
    if not isinstance(reviews, dict) or not reviews:
        return None
    # Use insertion order to break ties, including same-second corrections.
    return max(reversed(reviews.values()), key=lambda entry: str(entry.get("reviewed_at") or ""))


def table(data):
    rows = ["| 编号 | 用例 | 文件 | 判定（评审） | 备注 |", "| --- | --- | --- | --- | --- |"]
    for item in data["candidates"]:
        reviews = item.get("reviews") or {}
        verdict = "；".join(
            f"{LABELS.get(review.get('verdict'), '待判定')}（{name}）"
            for name, review in reviews.items()) or "待判定"
        note = "；".join(str(review.get("note", "")) for review in reviews.values() if review.get("note"))
        rows.append("| {id} | {case} | {file} | {verdict} | {note} |".format(
            id=item.get("id", ""),
            case=str(item.get("case", "")).replace("|", "\\|"),
            file=str(item.get("file", "")).replace("|", "\\|"),
            verdict=verdict.replace("|", "\\|"),
            note=note.replace("|", "\\|")))
    return "\n".join(rows)


def summarize(data):
    candidates = data["candidates"]
    counts = {key: 0 for key in LABELS}
    reviewers = sorted({name for item in candidates for name in (item.get("reviews") or {})})
    for item in candidates:
        review = latest_review(item)
        counts[(review or {}).get("verdict") or "pending"] += 1
    summary = {"total": len(candidates), "counts": counts, "reviewers": reviewers,
               "pending": counts["pending"], "reviewed": len(candidates) - counts["pending"]}
    if len(reviewers) >= 2:
        left, right = reviewers[0], reviewers[1]
        pairs = []
        for item in candidates:
            reviews = item.get("reviews") or {}
            if all(name in reviews and reviews[name]["verdict"] != "pending" for name in (left, right)):
                pairs.append((reviews[left]["verdict"], reviews[right]["verdict"]))
        if pairs:
            agree = sum(1 for a, b in pairs if a == b)
            observed = agree / len(pairs)
            labels = sorted({value for pair in pairs for value in pair})
            expected = sum((sum(1 for pair in pairs if pair[0] == label) / len(pairs))
                           * (sum(1 for pair in pairs if pair[1] == label) / len(pairs))
                           for label in labels)
            kappa = round((observed - expected) / (1 - expected), 3) if expected < 1 else None
            summary.update({"pair": [left, right], "paired": len(pairs), "agreement": round(observed, 3),
                            "kappa": kappa})
    return summary


def report_markdown(data, summary):
    lines = ["# 候选缺陷裁决", "",
             f"候选 {summary['total']} 条；已判定 {summary['reviewed']} 条，待判定 {summary['pending']} 条。", "",
             "| 判定 | 数量 |", "| --- | ---: |"]
    lines += [f"| {LABELS[key]} | {summary['counts'][key]} |" for key in LABELS]
    if "kappa" in summary:
        lines += ["", f"评审 {summary['pair'][0]} 与 {summary['pair'][1]} 共同判定 {summary['paired']} 条，"
                      f"一致率 {summary['agreement']:.1%}。"]
        if summary["kappa"] is None:
            lines.append("两人只使用了同一类别，期望一致率为 100%，无法计算 Cohen's kappa。")
        else:
            lines.append(f"Cohen's kappa {summary['kappa']:.3f}。")
    elif len(summary["reviewers"]) >= 2:
        lines += ["", "前两位评审没有共同完成判定的条目，无法计算评审间一致性。"]
    elif summary["reviewers"]:
        lines += ["", "只有一位评审登记，无法计算评审间一致性。"]
    lines += ["", table(data)]
    if summary["counts"]["real"]:
        lines += ["", "「真缺陷」条目应附最小复现；报告引用时同时给候选总数，不能只报真缺陷数。"]
    return "\n".join(lines) + "\n"


def sync(attempt, summary):
    attempt = Path(attempt)
    changed = []
    scorecard_path = attempt / "scorecard.json"
    if scorecard_path.is_file():
        scorecard = runner.read_json(scorecard_path)
        if isinstance(scorecard, dict):
            scorecard["candidate_adjudication"] = summary
            runner.save_json(scorecard_path, scorecard)
            changed.append("scorecard.json")
    quality_path = attempt / "Quality_Analysis.md"
    section = ("## 候选缺陷裁决\n\n候选 %d 条；已判定 %d 条，待判定 %d 条。"
               "真缺陷 %d、测试错误 %d、环境问题 %d。详见 `缺陷裁决.md`。"
               % (summary["total"], summary["reviewed"], summary["pending"],
                  summary["counts"]["real"], summary["counts"]["test_error"],
                  summary["counts"]["environment"]))
    if quality_path.is_file():
        text = quality_path.read_text(encoding="utf-8", errors="replace")
        text, count = re.subn(r"## 候选缺陷裁决\n\n.*?(?=\n## |\Z)", section, text,
                              count=1, flags=re.S)
        if not count:
            text = text.rstrip() + "\n\n" + section + "\n"
        quality_path.write_text(text, encoding="utf-8")
        changed.append("Quality_Analysis.md")
    ledger = runner.append_ledger(attempt)
    if ledger:
        changed.append("runs.jsonl")
    return changed


def main():
    parser = argparse.ArgumentParser(description="候选缺陷人工裁决")
    parser.add_argument("attempt", help="第 7 节生成的执行目录（含 candidate_defects.json）")
    parser.add_argument("--list", action="store_true", help="只打印候选清单")
    parser.add_argument("--set", default="", help="候选编号，多个用逗号分隔")
    parser.add_argument("--reviewer", default="", help="评审人名称")
    parser.add_argument("--verdict", default="", help="real / test_error / environment / pending")
    parser.add_argument("--note", default="", help="判定说明或最小复现")
    parser.add_argument("--report", action="store_true", help="生成 缺陷裁决.md")
    parser.add_argument("--sync", action="store_true", help="把汇总写回评分卡与质量分析")
    args = parser.parse_args()

    path, data = load(args.attempt)
    if args.set:
        if not args.reviewer.strip():
            raise SystemExit("--set 需要同时提供 --reviewer。")
        verdict = canonical(args.verdict)
        ids = {item.strip() for item in args.set.split(",") if item.strip()}
        known = {item.get("id") for item in data["candidates"]}
        missing = sorted(ids - known)
        if missing:
            raise SystemExit(f"候选编号不存在：{'、'.join(missing)}")
        now = datetime.now().isoformat(timespec="seconds")
        for item in data["candidates"]:
            if item.get("id") in ids:
                reviews = item.setdefault("reviews", {})
                reviews.pop(args.reviewer.strip(), None)
                reviews[args.reviewer.strip()] = {
                    "verdict": verdict, "note": args.note.strip(), "reviewed_at": now}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已登记 {args.reviewer}：{len(ids)} 条 → {LABELS[verdict]}")

    summary = summarize(data)
    print(table(data))
    print(f"\n候选 {summary['total']} 条；已判定 {summary['reviewed']} 条，待判定 {summary['pending']} 条。")
    if args.list and not (args.report or args.sync):
        return
    if args.report or args.sync:
        (Path(args.attempt) / "缺陷裁决.md").write_text(report_markdown(data, summary), encoding="utf-8")
        print("已写出", Path(args.attempt) / "缺陷裁决.md")
    if args.sync:
        changed = sync(args.attempt, summary)
        print("已同步：" + ("、".join(changed) if changed else "没有可同步的文件"))


if __name__ == "__main__":
    main()
