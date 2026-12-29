"""同一配置重复采样：同一份提示词或同一份项目计划重复 N 次，各自执行、评分并登记对比基准。

用法（与 Notebook 放在同一目录）：
    python repeat_sampling.py <实验目录> [--times 3] [--variant A] [--defect-limit 20] [--start 1]
                                    [--timeout 900] [--baseline <对比基准实验目录>]

每次采样的 `Comparison_Analysis.md` 默认与<实验目录>自己比；填了 `--baseline` 就改为与那个实验比，
实践 3 想让每次采样都直接对齐对照组时用得上。跨组统计仍以 `aggregate.py` 为准。

前提：<实验目录> 已经完成 Notebook 第 5 节，目录里有 run.json、prompt.txt。
      若它是包含 merged_batches.json 的合并目录，还要有 project_plan.json 与 batches/batch-*；
      脚本会逐批重放提示词、合并后再执行。
      基准实验最好也完成了第 6 节，这样每次采样都会自动生成与基准的对比。

为什么需要这个脚本：temperature=0 也不能保证输出确定，单次结果撑不起「质量如何」的结论。
实践 1 至少跑 3 到 5 次，报均值、中位数和离散度；实践 2、3 的前后对比同理。

认证：Notebook 里用隐藏输入框填的密钥只在内核内存中，独立进程读不到。本脚本在
      run.json 记的密钥变量为空时会自己提示隐藏输入，不会把密钥写到磁盘。

限制：自定义 report_adapters 是运行时函数，无法从 run.json 还原；用了适配器请在 Notebook 里重跑。
"""
import argparse
import hashlib
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from getpass import getpass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import project_runner as runner  # noqa: E402


def resolve_api_key(settings):
    """按 run.json 记录的变量名取密钥；本地模型仅使用显式绑定的凭据。"""
    normalized = runner.normalize_practice_settings(settings)
    if normalized.get("model_mode") == "local" and not normalized.get("local_protocol"):
        raise SystemExit("旧实验缺少本机推理协议，请先用已确认的配置创建新实验。")
    name = str(normalized.get("api_key_env") or "").strip()
    if name:
        policy_error = runner.credential_env_policy_error(name)
        if policy_error:
            raise SystemExit(policy_error)
    if not name or os.getenv(name):
        return ""
    if not sys.stdin.isatty():
        raise SystemExit(f"未设置环境变量 {name}，当前也不是交互终端。"
                         "请先在终端里设置该变量，或改用 Notebook 第 9 节运行"
                         "（那里会把内核里的密钥传给子进程，不落盘）。")
    return getpass(f"请输入 {name}（隐藏输入，不会写盘）：").strip()


def _call_text(state, prompt, reply_path, *, telemetry, usage=None, timeout=None,
               phase="repeat_sampling", call_log_path=None, request_label=""):
    """统一走 utt.model_lab.call_model：预算预检、错误分类、可重试、用量归一。"""
    normalized = runner.normalize_practice_settings(state)
    mode = normalized.get("model_mode", "api")
    api_proto = normalized.get("api_protocol")
    default_stream = not (
        normalized.get("api_mapping") is not None
        or api_proto in ("anthropic-messages", "gemini-generate-content")
        or (mode == "local" and normalized.get("local_protocol") == "ollama")
    )
    stream_flag = bool(state["stream"]) if "stream" in state and state["stream"] is not None else default_stream
    caps = dict(normalized.get("model_capabilities") or normalized.get("capabilities") or {})
    if normalized.get("disable_thinking") is True or state.get("disable_thinking") is True:
        caps["disable_thinking"] = True
    return runner.call_model(
        prompt=prompt, endpoint=state.get("endpoint") or normalized.get("endpoint") or "",
        model=state.get("model") or normalized.get("model") or "", model_mode=mode,
        local_protocol=normalized.get("local_protocol"),
        api_protocol=api_proto,
        api_auth=normalized.get("api_auth", "bearer"), api_key_env=normalized.get("api_key_env", ""),
        api_key=state.get("_model_api_key", ""),
        api_policy=normalized.get("api_policy"), api_mapping=normalized.get("api_mapping"),
        api_headers=normalized.get("api_headers"),
        max_tokens=int(state.get("max_tokens") or 4096),
        temperature=float(state.get("temperature") or 0),
        ollama_json=bool(state.get("ollama_json")), timeout=int(timeout or state.get("api_timeout") or 900),
        stream=stream_flag, reply_path=reply_path, usage=usage, telemetry=telemetry,
        call_log_path=call_log_path, phase=phase, request_label=request_label,
        max_retries=state.get("model_retries"), retry_ambiguous=bool(state.get("retry_ambiguous")),
        max_prompt_chars=state.get("max_prompt_chars"), context_window=state.get("context_window"),
        capabilities=caps or None,
    )["text"]


@contextmanager
def _sample_workspace(base, settings, index, defect_limit):
    if type(defect_limit) is not int or defect_limit < 0:
        raise ValueError("缺陷注入条数须为非负整数。")
    current = dict(settings, defect_limit=defect_limit, defect_seed=int(settings.get("defect_seed") or 0),
                   retry_invalid_reply=settings.get("retry_invalid_reply", True) is True)
    output, staged = runner.begin_experiment(
        runner.project_snapshot_path(base), runner.experiment_runs_root(base), current,
        role="sample", sample_index=index, parent=base)
    try:
        yield output, staged, current
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        try:
            runner.settle_unfinished_sample(output, cancelled=isinstance(exc, KeyboardInterrupt), error=exc)
        except (OSError, ValueError, TypeError) as status_error:
            print(f"采样终态写入失败：{type(status_error).__name__}", file=sys.stderr)
        raise


def sample_once(base, prompt, settings, index, *, defect_limit, base_attempt, api_key="",
                progress=print, compare_to=None, timeout=900, expected_n=0):
    """生成一次采样并完整执行到对比。返回 (实验目录, 执行目录, 评分卡)。"""
    with _sample_workspace(base, settings, index, defect_limit) as (output, staged, current):
        current.update({
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "reply_source": f"重复采样（第 {index} 次）",
            "variant": settings.get("variant") or base.name,
            "sample_index": index,
            "design_id": settings.get("design_id") or base.name,
            "design_role": "sample",
            "pair_id": settings.get("pair_id") or settings.get("design_id") or base.name,
            "expected_n": expected_n or 0,
            "scope_mode": settings.get("scope_mode") or (
                "model_plan" if str(settings.get("plan_source") or "").startswith("模型计划")
                else ("manual_focus" if settings.get("focus_files") else "model_plan")),
            "prompt_variant": settings.get("prompt_variant") or settings.get("variant") or base.name,
            "sampled_at": datetime.now().isoformat(timespec="seconds"),
        })
        runner.save_experiment_settings(output, current)
        compare_base = Path(compare_to) if compare_to is not None else base
        runner.save_baseline(output, runner.baseline_pointer(
            compare_base, source=f"重复采样基准（第 {index} 次）"))
        for name in ("requirements.txt", "project_inventory.json", "context_selection.json", "project_plan.json"):
            source = base / name
            if source.is_file():
                (output / name).write_bytes(source.read_bytes())
        (output / "prompt.txt").write_bytes(prompt.encode("utf-8"))
        runner.update_experiment_status(output, "prompt_ready", note=f"采样 {index} 提示词已保存")

        # 第 8 节的改进提示词只要求返回修改/新增文件；采样这种提示词时，
        # 必须把源实验的完整测试作为 base_tests 合并，否则样本会只剩模型返回的
        # 少量补丁，用例数和覆盖率会被系统性低估。
        base_tests = {}
        if current.get("prompt_source") == "模型改进反馈" or (base / "parent_attempt.json").is_file():
            files_path = base / "generated_files.json"
            if files_path.is_file():
                try:
                    for name in runner.read_json(files_path):
                        source = base / "generated_tests" / runner.relative_path(name)
                        if source.is_file():
                            base_tests[name] = runner.read_source(source)[0]
                except (OSError, ValueError):
                    base_tests = {}
            if base_tests:
                progress(f"  合并源实验测试 {len(base_tests)} 个文件")

        telemetry = {}
        retry_state = {"retries": 0}

        call_state = dict(current, _model_api_key=api_key)

        def request(text, reply_path):
            retry_state["retries"] += 1
            return _call_text(call_state, text, reply_path, telemetry=telemetry, timeout=timeout,
                              phase="repeat_sampling_repair", call_log_path=output / "model_calls.json",
                              request_label=f"sample-{index}-repair")

        usage = {}
        runner.update_experiment_status(output, "generating", note=f"采样 {index} 调用模型生成测试")
        reply = _call_text(call_state, prompt, output / "model_reply.txt", telemetry=telemetry,
                           usage=usage, timeout=timeout, phase="repeat_sampling",
                           call_log_path=output / "model_calls.json", request_label=f"sample-{index}")
        if usage:
            current["token_usage"] = usage
            runner.save_experiment_settings(output, current)
            progress(f"  token 用量 {usage}")
        runner.save_model_tests(output, staged, reply, current["test_dir"],
                                request=request if current["retry_invalid_reply"] else None,
                                max_prompt_chars=current.get("max_prompt_chars"),
                                base_tests=base_tests or None,
                                editable_tests=list(base_tests) if base_tests else (),
                                allow_new=True)
        runner.update_experiment_status(output, "generated", note=f"采样 {index} 测试已生成")
        telemetry["retry_count"] = retry_state["retries"]
        current["model_telemetry"] = telemetry
        runner.save_experiment_settings(output, current)
        attempt, scorecard = finalize_sample(
            output, staged, current, base=base, base_attempt=base_attempt,
            defect_limit=defect_limit, compare_to=compare_to, progress=progress)
        return output, attempt, scorecard


def finalize_sample(output, staged, current, *, base, base_attempt, defect_limit, compare_to, progress):
    """执行、评分、对比并归档一个采样实验。"""
    runner.update_experiment_status(output, "scoring", note="采样评分、缺陷注入与归档")
    attempt, stages, artifacts, metrics = runner.run_attempt(output, "original")
    for label, result in stages.items():
        progress(f"  {label} · {result.get('diagnosis') or result['status']} · 退出码 {result['exit_code']}")

    focus = current.get("focus_files") or []
    evidence = runner.feedback_evidence(attempt, staged, focus)
    runner.save_json(attempt / "feedback.json", evidence)
    defect = None
    if defect_limit:
        defect = runner.defect_injection(attempt, runner.project_snapshot_path(output), focus, limit=defect_limit,
                                         seed=current.get("defect_seed", 0),
                                         progress=lambda text: progress("  " + text))
    texts = []
    for name in runner.read_json(attempt / "inputs" / "generated_files.json"):
        path = attempt / "executed_tests" / runner.relative_path(name)
        if path.is_file():
            texts.append((name, runner.read_source(path)[0]))
    scorecard = runner.quality_scorecard(metrics, stages, evidence, texts,
                                         (base / "requirements.txt").read_text(encoding="utf-8-sig")
                                         if (base / "requirements.txt").is_file() else "", defect=defect,
                                         requirements_mode=current.get("requirements_mode") or "spec")
    runner.save_json(attempt / "scorecard.json", scorecard)
    if base_attempt is not None:
        comparison = runner.compare_experiments(base_attempt, attempt)
        runner.save_json(attempt / "comparison.json", comparison)
        (attempt / "Comparison_Analysis.md").write_text(runner.comparison_markdown(comparison), encoding="utf-8")
    (attempt / "Quality_Analysis.md").write_text(
        "\n\n".join(["# 测试用例质量分析",
                     f"模型：{current.get('model')}　执行版本：original　"
                     f"配置组：{current.get('variant') or '未命名'}　采样编号：{current.get('sample_index')}",
                     f"测试判定：{stages['生成后测试']['diagnosis']}",
                     "## 质量评分卡", runner.scorecard_markdown(scorecard)]) + "\n", encoding="utf-8")
    runner.write_report(attempt, stages, artifacts, metrics)
    runner.archive_attempt(attempt)
    runner.append_ledger(attempt)
    runner.update_experiment_status(output, "finished", note="采样评分、报告与账本完成")
    return attempt, scorecard


def plan_batch_dirs(base):
    """合并目录的批次可能在 base/batches，也可能在上层实验的 batches/。"""
    for candidate in (base / "batches", base.parent.parent / "batches"):
        if candidate.is_dir():
            batches = sorted(candidate.glob("batch-*"))
            if batches:
                return batches
    return []


def sample_plan_once(base, plan, settings, index, *, defect_limit, base_attempt, api_key="",
                     progress=print, compare_to=None, timeout=900, expected_n=0):
    """按 plan 的批次提示词重放一次完整实验，再执行、评分并归档。

    单批实验仍走 sample_once；只有合并目录带 project_plan.json 时才走这里。
    """
    with _sample_workspace(base, settings, index, defect_limit) as (output, _, current):
        now = datetime.now().isoformat(timespec="seconds")
        current.update({
            "variant": settings.get("variant") or base.name,
            "sample_index": index,
            "design_id": settings.get("design_id") or base.name,
            "design_role": "sample",
            "pair_id": settings.get("pair_id") or settings.get("design_id") or base.name,
            "expected_n": expected_n or 0,
            "scope_mode": settings.get("scope_mode") or "model_plan",
            "prompt_variant": settings.get("prompt_variant") or settings.get("variant") or base.name,
            "sampled_at": now,
            "reply_source": f"重复采样（第 {index} 次）",
        })
        runner.save_experiment_settings(output, current)
        for name in ("requirements.txt", "project_inventory.json", "project_plan.json",
                     "environment.json", "environment.md"):
            source = base / name
            if source.is_file():
                (output / name).write_bytes(source.read_bytes())
        compare_base = Path(compare_to) if compare_to is not None else base
        runner.save_baseline(output, runner.baseline_pointer(
            compare_base, source=f"重复采样基准（第 {index} 次）"))

        batch_telemetry = []
        retry_state = {"retries": 0}

        call_state = dict(current, _model_api_key=api_key)

        def request(text, reply_path):
            retry_state["retries"] += 1
            return _call_text(call_state, text, reply_path, telemetry=batch_telemetry[-1] if batch_telemetry else {},
                              timeout=timeout, phase="repeat_sampling_repair",
                              call_log_path=output / "model_calls.json", request_label=f"sample-{index}-repair")

        source_batches = plan_batch_dirs(base)
        if not source_batches:
            raise ValueError(f"{base} 找不到 batches/batch-*；无法按计划重放。")
        if len(source_batches) != len(plan.get("batches") or []):
            raise ValueError(f"计划有 {len(plan.get('batches') or [])} 批，目录中有 {len(source_batches)} 批。")
        batch_dirs, usages = [], []
        for number, source_batch in enumerate(source_batches, 1):
            if not (source_batch / "prompt.txt").is_file():
                raise ValueError(f"{source_batch} 缺少 prompt.txt。")
            prompt_bytes = (source_batch / "prompt.txt").read_bytes()
            batch, batch_staged = runner.open_batch_workspace(output, number)
            batch_telemetry.append({})
            (batch / "prompt.txt").write_bytes(prompt_bytes)
            runner.update_experiment_status(batch, "prompt_ready", note=f"采样 {index} 第 {number} 批提示词已保存")
            batch_settings = dict(runner.read_json(source_batch / "run.json"))
            for key in ("token_usage", "model_telemetry", "sample_job_ref"):
                batch_settings.pop(key, None)
            batch_settings.update({
                "defect_limit": current["defect_limit"],
                "defect_seed": current["defect_seed"],
                "retry_invalid_reply": current["retry_invalid_reply"],
                "variant": current["variant"],
                "model": current["model"],
                "temperature": current.get("temperature", 0),
                "api_timeout": current.get("api_timeout", timeout),
                "sample_index": index,
                "design_id": current["design_id"],
                "design_role": "sample",
                "pair_id": current["pair_id"],
                "expected_n": current["expected_n"],
                "scope_mode": "model_plan",
                "prompt_variant": current["prompt_variant"],
                "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
                "prompt_source": "按计划重放批次提示词",
                "reply_source": f"重复采样（第 {index} 次）",
                "sampled_at": now,
            })
            runner.save_experiment_settings(batch, batch_settings)
            usage = {}
            runner.update_experiment_status(batch, "generating", note=f"采样 {index} 第 {number} 批调用模型")
            reply = _call_text(
                call_state, prompt_bytes.decode("utf-8-sig"), batch / "model_reply.txt",
                telemetry=batch_telemetry[-1], usage=usage, timeout=timeout, phase="repeat_sampling",
                call_log_path=batch / "model_calls.json", request_label=f"sample-{index}-batch-{number:02d}")
            if usage:
                batch_settings["token_usage"] = usage
                runner.save_experiment_settings(batch, batch_settings)
            runner.save_model_tests(batch, batch_staged, reply, current["test_dir"],
                                    request=request if current["retry_invalid_reply"] else None,
                                    max_prompt_chars=current.get("max_prompt_chars"))
            runner.update_experiment_status(batch, "generated", note=f"采样 {index} 第 {number} 批测试已生成")
            batch_dirs.append(batch)
            usages.append(usage)

        if len(batch_dirs) == 1:
            final_output = batch_dirs[0]
            final_staged = runner.project_snapshot_path(batch_dirs[0])
        else:
            final_output = runner.merge_batch_runs(
                batch_dirs, output / "combined", test_version="original", numbered=False)
            final_staged = runner.project_snapshot_path(final_output)
        final_settings = dict(runner.read_json(final_output / "run.json"))
        final_settings.update({
            "defect_limit": current["defect_limit"],
            "defect_seed": current["defect_seed"],
            "retry_invalid_reply": current["retry_invalid_reply"],
            "variant": current["variant"],
            "sample_index": index,
            "design_id": current["design_id"],
            "design_role": "sample",
            "pair_id": current["pair_id"],
            "expected_n": current["expected_n"],
            "scope_mode": "model_plan",
            "prompt_variant": current["prompt_variant"],
            "sampled_at": now,
            "reply_source": f"重复采样（第 {index} 次）",
            "batch_count": len(batch_dirs),
            "token_usage_by_batch": [
                {"batch": batch.name, "token_usage": usage, "model_telemetry": telemetry}
                for batch, usage, telemetry in zip(batch_dirs, usages, batch_telemetry)
            ],
            "model_telemetry": {
                "calls": sum(item.get("calls", 0) for item in batch_telemetry),
                "wall_seconds": round(sum(item.get("wall_seconds", 0) for item in batch_telemetry), 3),
                "retry_count": retry_state["retries"],
                "api_error": next((item["api_error"] for item in batch_telemetry if item.get("api_error")), ""),
            },
        })
        merged_usage = runner.merge_token_usage(usages)
        if merged_usage:
            final_settings["token_usage"] = merged_usage
        runner.save_experiment_settings(final_output, final_settings)
        runner.save_baseline(final_output, runner.baseline_pointer(
            compare_base, source=f"重复采样基准（第 {index} 次）"))
        attempt, scorecard = finalize_sample(
            final_output, final_staged, final_settings, base=base, base_attempt=base_attempt,
            defect_limit=defect_limit, compare_to=compare_to, progress=progress)
        if final_output.resolve() != output.resolve():
            runner.update_experiment_status(output, "finished", note="采样批次合并与收尾完成")
        return final_output, attempt, scorecard


def main():
    parser = argparse.ArgumentParser(description="同一配置重复采样")
    parser.add_argument("experiment", help="已生成测试的基准实验目录（含 run.json 与 prompt.txt）")
    parser.add_argument("--times", type=int, default=3, help="采样次数，默认 3")
    parser.add_argument("--variant", default="", help="配置组标签，写进 run.json 便于聚合时分组")
    parser.add_argument("--defect-limit", type=int, default=20,
                        help="每次采样的缺陷注入条数，默认 20；设 0 关闭")
    parser.add_argument("--start", type=int, default=1, help="首次采样的编号，默认 1")
    parser.add_argument("--timeout", type=int, default=None,
                        help="单次模型请求的超时秒数；默认读取 run.json 的 api_timeout，"
                             "旧实验未记录时用 900")
    parser.add_argument("--baseline", default="",
                        help="对比基准实验目录；默认取被采样的实验本身。"
                             "实践 3 想每次采样都和对照组比，就把对照组的实验目录填这里")
    args = parser.parse_args()
    if args.defect_limit < 0:
        raise SystemExit("--defect-limit 须为非负整数，0 表示关闭。")
    if args.times < 1:
        raise SystemExit("--times 须为正整数。")
    if args.start < 1:
        raise SystemExit("--start 须为正整数。")

    base = Path(args.experiment).expanduser().resolve(strict=True)
    if not (base / "run.json").is_file() or not (base / "prompt.txt").is_file():
        raise SystemExit("基准实验须先完成第 5 节：目录里要有 run.json 与 prompt.txt。")
    from utt.call_evidence import check_policy_sources, validate

    raw = runner.read_json(base / "run.json")
    job_ref = os.environ.pop("UTT_SAMPLE_JOB_REF", "")
    # Normalization drops options and overrides. Check the same raw sources as the web entry first.
    try:
        check_policy_sources(raw)
        settings = runner.normalize_practice_settings(raw)
        # The immutable snapshot keeps its detected module scope. This field
        # is intentionally not a user-configurable normalization option.
        roots = raw.get("module_roots")
        if isinstance(roots, list) and all(isinstance(root, str) for root in roots):
            settings["module_roots"] = list(roots)
        if job_ref:
            settings["sample_job_ref"] = job_ref
        if settings.get("model_mode") == "local":
            validate(settings.get("api_policy"), stream=settings.get("stream", True))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if settings.get("model_mode") == "local":
        print("提交重复采样将多次推理。本机服务也可能加载模型、转发源码或计费。", flush=True)
    if args.variant:
        settings["variant"] = args.variant
    for key in ("endpoint", "model", "test_command"):
        if not settings.get(key):
            raise SystemExit(f"run.json 缺少 {key}；请用 2.3 版模板重跑第 5 节。")
    api_timeout = (args.timeout if args.timeout is not None
                   else int(settings.get("api_timeout") or 900))
    if api_timeout <= 0:
        raise SystemExit("--timeout 须为正整数（秒）。")
    settings["api_timeout"] = api_timeout
    plan = None
    if (base / "merged_batches.json").is_file():
        plan_path = base / "project_plan.json"
        if not plan_path.is_file():
            raise SystemExit("合并目录缺少 project_plan.json，无法按计划重放。")
        plan = runner.read_json(plan_path)
        if len(plan.get("batches") or []) < 1:
            raise SystemExit("project_plan.json 没有批次。")
        if not plan_batch_dirs(base):
            raise SystemExit("找不到批次目录 batches/batch-*，无法按计划重放。")
        print(f"多批次全流程采样：{len(plan['batches'])} 批，每批重放原提示词后合并执行。")
    prompt = "" if plan is not None else (base / "prompt.txt").read_text(encoding="utf-8-sig")
    compare_to = Path(args.baseline).expanduser().resolve(strict=True) if args.baseline else base
    if not compare_to.is_dir():
        raise SystemExit(f"找不到对比基准目录：{compare_to}")
    base_attempt = runner.latest_attempt(compare_to)
    if base_attempt is None:
        print("对比基准还没有执行记录：本次采样只产出结果，不与基准对比。")
    api_key = resolve_api_key(settings)
    print(f"采样 {base.name} · {args.times} 次 · 配置组 {settings.get('variant') or '未命名'}"
          + (f" · 对比基准 {compare_to.name}" if args.baseline else ""))
    if plan is not None:
        settings["scope_mode"] = "model_plan"
        settings["plan_source"] = f"模型计划 {len(plan['batches'])} 批"

    for index in range(args.start, args.start + args.times):
        print(f"[{index}] 开始采样")
        if plan is None:
            output, attempt, scorecard = sample_once(
                base, prompt, settings, index, defect_limit=args.defect_limit,
                base_attempt=base_attempt, api_key=api_key, compare_to=compare_to,
                timeout=api_timeout, expected_n=args.start + args.times - 1)
        else:
            output, attempt, scorecard = sample_plan_once(
                base, plan, settings, index, defect_limit=args.defect_limit,
                base_attempt=base_attempt, api_key=api_key, compare_to=compare_to,
                timeout=api_timeout, expected_n=args.start + args.times - 1)
        print(f"[{index}] {output.name} · 用例 {scorecard['use_cases']} · 行覆盖 {scorecard['line_ratio']}")
    print("完成。聚合成表：python aggregate.py", runner.experiment_runs_root(base))


if __name__ == "__main__":
    main()
