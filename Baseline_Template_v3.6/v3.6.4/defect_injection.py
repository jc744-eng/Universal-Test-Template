"""缺陷注入实验的命令行入口：对某一轮执行结果做注入，检验测试能否发现改动。

用法：
    python defect_injection.py <实验目录> [--limit 20] [--timeout 600] [--focus 源码...] [--tests 目录]
                                      [--attempt run-xxxx] [--no-sync]

Notebook 第 7 节已内置同一套逻辑，这个脚本用于单独复跑或对历史实验补做。
核心实现位于 project_runner.defect_injection，判定口径与报告格式与 Notebook 一致。
补跑成功后默认把结果同步回 scorecard.json、Quality_Analysis.md、comparison.json 与Comparison_Analysis.md，
避免「评分卡写未开展、Defect_Injection.md 写有检出」的证据冲突；--no-sync 可关闭。

注意：缺陷注入只替换Numeric_Constant、Equal_Comparison和Boolean_Constant，力度低于 PIT／mutmut／Stryker，
它给出的「检出率」不能与变异分数混为同一个指标。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import project_runner as runner  # noqa: E402

classify = runner.defect_classify  # 供外部脚本或测试引用


def latest_attempt(run_dir):
    """按修改时间取最新一轮执行。

    attempts 目录名由 mkdtemp 生成随机后缀，字典序与时间无关，
    这里统一走 project_runner.latest_attempt，避免选到更早的一轮。
    """
    return runner.latest_attempt(run_dir)


def main():
    parser = argparse.ArgumentParser(description="缺陷注入实验")
    parser.add_argument("run_dir", help="Notebook 生成的实验目录（含 project/ 与 attempts/）")
    parser.add_argument("--attempt", default="", help="指定 attempts 下的执行目录名；默认取最新一轮")
    parser.add_argument("--limit", type=int, default=20,
                        help="注入条数，默认 20；取 6 之类的小样本时检出率波动很大")
    parser.add_argument("--timeout", type=int, default=0, help="单轮超时秒数，默认取 run.json 设置")
    parser.add_argument("--focus", nargs="*", default=None, help="要注入的源码，默认取 run.json 的 focus_files")
    parser.add_argument("--tests", default=None, help="测试目录，默认取该轮 executed_tests")
    parser.add_argument("--no-sync", action="store_true",
                        help="不把补跑结果同步回评分卡、质量分析与前后对比")
    parser.add_argument("--seed", type=int, default=0,
                        help="分层抽样种子，默认 0；同一源码与种子可复现同一组注入点")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    if args.attempt:
        attempt = run_dir / "attempts" / args.attempt
        if not attempt.is_dir():
            raise SystemExit(f"未找到执行目录 {attempt}")
    else:
        attempt = latest_attempt(run_dir)
    if attempt is None:
        raise SystemExit("未找到 attempts/run-* 目录，请先在第 6 节执行本轮测试。")
    settings = runner.read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
    focus = args.focus or settings.get("focus_files") or []
    print(f"实验目录 {run_dir.name} · 执行记录 {attempt.name}")
    result = runner.defect_injection(attempt, runner.project_snapshot_path(run_dir), focus, limit=max(1, args.limit),
                                     timeout=args.timeout or None, tests=args.tests, seed=args.seed)
    if result["status"] != "完成":
        raise SystemExit(result["reason"] or "缺陷注入未完成")
    print(f"\n结果写入 {attempt / 'Defect_Injection.md'}")
    if not args.no_sync:
        synced = runner.sync_defect_evidence(attempt, run_dir)
        labels = [label for key, label in (("scorecard", "评分卡"), ("quality", "质量分析"),
                                           ("comparison", "前后对比"), ("html", "HTML 报告"))
                  if synced[key]]
        print("已同步：" + ("、".join(labels) if labels else "没有可同步的派生文件"))
        if synced["archive"]:
            print("已重新打包", synced["archive"])
        ledger = runner.append_ledger(attempt)
        if ledger:
            print("实验账本已追加", runner.ledger_path(attempt))


if __name__ == "__main__":
    main()
