"""Command line interface for the AUP Cloud automatic inference module."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import AupConfig, load_config
from .errors import AupError
from .pipeline import AupCloudClient


def _json_print(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _err_print(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aup.py",
        description="AMD AUP Cloud 全自动大模型推理模块（默认 dry-run，真实启动必须显式 --execute）",
    )
    parser.add_argument("--version", action="version", version=f"aup_auto {__version__}")
    parser.add_argument("--config", default=None, help="TOML 配置文件路径（不包含 Token）")
    parser.add_argument("--jobs-dir", default=None, help="本地任务状态目录（默认 jobs）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", dest="sub_config", default=None, help=argparse.SUPPRESS)
        p.add_argument("--jobs-dir", dest="sub_jobs_dir", default=None, help=argparse.SUPPRESS)
        p.add_argument("--json", action="store_true", help="输出完整 JSON 结果（默认人类可读摘要）")
        p.add_argument("--quiet", action="store_true", help="不向 stderr 输出进度事件")

    p = sub.add_parser("status", help="查询账号、服务器、配额与本地任务状态（只读）")
    add_common(p)

    p = sub.add_parser("quota", help="查询配额、费率与 GPU 资源（只读）")
    add_common(p)

    p = sub.add_parser("estimate", help="估算费用与启动可行条件（只读）")
    p.add_argument("--runtime-minutes", type=int, default=None)
    p.add_argument("--gpu", dest="gpu_selection", default=None)
    p.add_argument("--max-credits", type=float, default=None)
    add_common(p)

    p = sub.add_parser("run", help="批量推理：默认 dry-run；真实运行必须显式 --execute")
    p.add_argument("--input", required=True, help="requests.jsonl 路径")
    p.add_argument("--max-credits", type=float, required=True, help="单次任务积分上限（必须是正数）")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读预检与费用估算（默认）")
    mode.add_argument("--execute", action="store_true", help="真实启动服务器并执行推理（会消耗积分）")
    p.add_argument("--allow-model-download", action="store_true", help="允许云端在缓存缺失时下载模型")
    p.add_argument("--allow-dependency-install", action="store_true", help="允许云端 pip --user 安装指定依赖版本")
    p.add_argument("--output-dir", default=None, help="可选：将最终结果导出到空目录")
    add_common(p)

    p = sub.add_parser("start", help="仅显式启动服务器并记录所有权（必须 --execute，且不会自动停止）")
    p.add_argument("--max-credits", type=float, required=True)
    p.add_argument("--runtime-minutes", type=int, default=None)
    p.add_argument("--gpu", dest="gpu_selection", default=None)
    p.add_argument(
        "--execute",
        action="store_true",
        help="确认真实启动收费服务器并消耗积分（必须显式提供；缺省不发送任何云端请求）",
    )
    add_common(p)

    p = sub.add_parser("progress", help="查询任务进度")
    p.add_argument("--job-id", required=True)
    add_common(p)

    p = sub.add_parser("jobs", help="列出本地任务")
    add_common(p)

    p = sub.add_parser("cancel", help="请求取消任务")
    p.add_argument("--job-id", required=True)
    add_common(p)

    p = sub.add_parser("recover", help="恢复中断/遗留任务（默认不自动重启服务器；--restart 必须同时 --execute）")
    p.add_argument("--job-id", required=True)
    p.add_argument(
        "--restart",
        action="store_true",
        help="显式允许在校验累计预算后重新启动服务器（必须同时提供 --execute）",
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="与 --restart 同时使用，确认真实启动新的收费服务器；普通恢复与关机无需该参数",
    )
    add_common(p)

    p = sub.add_parser("stop", help="停止由指定任务启动并记录所有权的服务器")
    p.add_argument("--job-id", required=True)
    add_common(p)

    p = sub.add_parser("download", help="重新校验/下载任务结果，可选导出")
    p.add_argument("--job-id", required=True)
    p.add_argument("--output-dir", default=None)
    add_common(p)

    return parser


def _progress_callback(quiet: bool) -> Callable[[dict[str, Any]], None] | None:
    if quiet:
        return None
    last = {"at": 0.0}

    def callback(event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "event":
            name = event.get("event")
            keep = {
                "job_created",
                "preflight_passed",
                "start_request_sending",
                "start_request_resolved",
                "start_request_ambiguous",
                "server_ownership_acquired",
                "server_ready",
                "attempt_started",
                "kernel_started",
                "kernel_released",
                "infer_starting",
                "attempt_completed",
                "server_stopped_confirmed",
                "job_finalized",
                "cleanup_stop_error",
                "stop_failed_alert",
                "recover_started",
            }
            if name in keep:
                _err_print(f"[aup] {name} {json.dumps({k: v for k, v in event.items() if k not in {'type', 'event', 'job_id'}}, ensure_ascii=False)}")
        elif etype == "worker":
            name = event.get("event")
            if name == "model_load_start":
                _err_print("[aup] 云端加载模型...")
            elif name == "model_loaded":
                _err_print(f"[aup] 模型加载完成，耗时 {event.get('load_seconds')} 秒")
            elif name == "request_done":
                _err_print(
                    f"[aup] 请求 {event.get('id')} 完成 status={event.get('status')} "
                    f"tokens={event.get('output_tokens')} ({event.get('completed')}/{event.get('total')})"
                )
            elif name in {"model_load_error", "deadline_reached", "cancelled", "worker_error"}:
                _err_print(f"[aup] worker 事件: {name}")

    return callback


def _human_summary(command: str, env: dict[str, Any]) -> str:
    data = env.get("data") or {}
    if env.get("ok") is not True and not data:
        return ""
    if command in {"run", "recover", "start", "stop", "cancel", "download"}:
        lines = []
        if data.get("job_id"):
            lines.append(f"job_id: {data['job_id']}")
        if data.get("state"):
            lines.append(f"state: {data['state']}")
        if data.get("dry_run"):
            lines.append(f"dry_run: true  can_start: {data.get('can_start')}  would_start: {data.get('would_start')}")
            est = data.get("estimate") or {}
            lines.append(f"estimated_cost: {est.get('estimated_cost')}  rate/min: {est.get('rate_per_minute')}  runtime_min: {est.get('runtime_minutes')}")
            lines.append(f"max_credits: {(data.get('budget') or {}).get('max_credits')}")
            reuse = data.get("reuse") or {}
            lines.append(f"reuse: {reuse.get('count')}  pending: {len(reuse.get('pending_ids') or [])}")
            for msg in data.get("messages") or []:
                lines.append(f"reason: {msg}")
            lines.append(f"note: {data.get('note')}")
            return "\n".join(lines)
        st = (data.get("results") or {}).get("stats") or {}
        if st:
            lines.append(
                f"results: ok={st.get('ok')} error={st.get('error')} pending={st.get('pending')} "
                f"unresolved={st.get('unresolved')} total={st.get('total')}"
            )
        if data.get("server"):
            s = data["server"]
            lines.append(
                f"server: owned={s.get('ownership_acquired')} stopped={s.get('stopped')} "
                f"stop_alert={s.get('stop_alert')} stop_attempts={s.get('stop_attempts')}"
            )
        if data.get("quota"):
            q = data["quota"]
            lines.append(
                f"quota: before={q.get('before')} after={q.get('after')} "
                f"observed_debit={q.get('observed_debit')} estimated_upper_bound={q.get('estimated_upper_bound')}"
            )
        if data.get("error"):
            e = data["error"]
            lines.append(f"error: {e.get('code')}: {e.get('message')}")
        if data.get("answers_path"):
            lines.append(f"answers: {data['answers_path']}")
        if data.get("report_markdown_path"):
            lines.append(f"report: {data['report_markdown_path']}")
        if data.get("message"):
            lines.append(f"message: {data['message']}")
        if data.get("export"):
            lines.append(f"export_dir: {data['export'].get('output_dir')}")
        return "\n".join(lines)
    if command == "status":
        srv = data.get("server") or {}
        q = data.get("quota") or {}
        lines = [
            f"username: {data.get('username')}",
            f"existing_server: {srv.get('has_existing_server')}  pending: {srv.get('pending')}",
            f"balance: {q.get('balance')}  unlimited: {q.get('unlimited')}  quota_enabled: {q.get('quota_enabled')}",
            f"unsettled_jobs: {[j.get('job_id') for j in data.get('local_unsettled_jobs') or []]}",
            f"control_lock_owner: {data.get('control_lock_owner')}",
        ]
        return "\n".join(lines)
    if command == "quota":
        q = data.get("quota") or {}
        lines = [
            f"username: {data.get('username')}",
            f"balance: {q.get('balance')}  unlimited: {q.get('unlimited')}  quota_enabled: {q.get('quota_enabled')}",
            f"gpu: {(data.get('gpu') or {}).get('gpu_selection')}  rate/min: {data.get('rate_per_minute')}",
            f"runtime_minutes: {data.get('runtime_minutes')}  estimated_cost: {data.get('estimated_cost_for_runtime')}",
            f"minimum_to_start: {data.get('minimum_to_start')}",
        ]
        return "\n".join(lines)
    if command == "estimate":
        ev = data.get("evaluation") or {}
        lines = [
            f"estimated_cost: {data.get('estimated_cost')}  rate/min: {data.get('rate_per_minute')}  runtime_minutes: {data.get('runtime_minutes')}",
            f"max_credits: {data.get('max_credits')}  within_budget: {data.get('within_budget')}  can_start: {data.get('can_start')}",
            f"balance: {data.get('balance')}  unlimited: {data.get('unlimited')}  existing_server: {data.get('existing_server')}",
            f"reasons: {data.get('reasons')}",
        ]
        for msg in ev.get("messages") or []:
            lines.append(f"message: {msg}")
        return "\n".join(lines)
    if command == "progress":
        return (
            f"job_id: {data.get('job_id')}  state: {data.get('state')}  active: {data.get('active')}\n"
            f"ok: {data.get('ok')}  error: {data.get('error')}  pending: {data.get('pending')}  "
            f"unresolved: {data.get('unresolved')}  total: {data.get('total')}  percent: {data.get('percent')}%\n"
            f"last_event: {data.get('last_event')}  phase: {data.get('phase')}\n"
            f"server: owned={((data.get('server') or {}).get('owned'))} stopped={((data.get('server') or {}).get('stopped'))} "
            f"stop_alert={((data.get('server') or {}).get('stop_alert'))}"
        )
    if command == "jobs":
        lines = []
        for item in data.get("jobs") or []:
            lines.append(
                f"{item.get('job_id')}  {item.get('job_type')}  {item.get('state')}  "
                f"ok={item.get('ok')} error={item.get('error')} unsettled={item.get('unsettled')} "
                f"stop_alert={item.get('stop_alert')}"
            )
        return "\n".join(lines) if lines else "(no local jobs)"
    return ""


def _authorization_refusal(args: argparse.Namespace, message: str) -> int:
    """Refuse a paid-start CLI command before loading config/token or touching cloud."""
    error = {
        "code": "EXECUTE_REQUIRED",
        "message": message,
        "details": {"command": args.command, "required_flag": "--execute"},
        "retryable": False,
    }
    if getattr(args, "json", False):
        _json_print({"ok": False, "command": args.command, "job_id": None, "data": {}, "error": error})
    else:
        _err_print(f"拒绝 [{error['code']}]: {message}")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # Authorization gate for every CLI path that can create a paid server.
    # This runs before config loading, client construction and any cloud call.
    if args.command == "start" and not bool(getattr(args, "execute", False)):
        return _authorization_refusal(
            args,
            "start 会创建收费服务器，必须显式提供 --execute；本次未发送任何云端请求。",
        )
    if args.command == "recover" and bool(getattr(args, "restart", False)) and not bool(getattr(args, "execute", False)):
        return _authorization_refusal(
            args,
            "recover --restart 会创建新的收费服务器，必须同时显式提供 --execute；本次未执行恢复或启动。",
        )
    config_path = args.sub_config if getattr(args, "sub_config", None) else args.config
    jobs_dir = args.sub_jobs_dir if getattr(args, "sub_jobs_dir", None) else args.jobs_dir
    overrides: dict[str, Any] = {}
    if jobs_dir is not None:
        overrides["jobs_dir"] = jobs_dir
    try:
        config: AupConfig = load_config(config_path, overrides=overrides or None)
    except AupError as exc:
        env = {"ok": False, "command": args.command, "job_id": None, "data": {}, "error": exc.to_dict()}
        if args.json:
            _json_print(env)
        else:
            _err_print(f"配置错误 [{exc.code}]: {exc.message}")
        return 2
    quiet = bool(args.quiet)
    callback = _progress_callback(quiet) if args.command in {"run", "recover"} else None
    try:
        client = AupCloudClient(config, progress_callback=callback)
    except AupError as exc:
        env = {"ok": False, "command": args.command, "job_id": None, "data": {}, "error": exc.to_dict()}
        if args.json:
            _json_print(env)
        else:
            _err_print(f"初始化失败 [{exc.code}]: {exc.message}")
        return 1
    try:
        if args.command == "status":
            env = client.get_status()
        elif args.command == "quota":
            env = client.get_quota()
        elif args.command == "estimate":
            env = client.estimate_cost(
                runtime_minutes=args.runtime_minutes,
                gpu_selection=args.gpu_selection,
                max_credits=args.max_credits,
            )
        elif args.command == "run":
            if args.execute and args.dry_run:
                raise SystemExit(parser.error("--execute 与 --dry-run 不能同时使用"))
            env = client.run_batch(
                args.input,
                args.max_credits,
                execute=bool(args.execute),
                dry_run=not bool(args.execute),
                allow_model_download=bool(args.allow_model_download),
                allow_dependency_install=bool(args.allow_dependency_install),
                output_dir=args.output_dir,
            )
        elif args.command == "start":
            env = client.start_server(
                args.max_credits,
                runtime_minutes=args.runtime_minutes,
                gpu_selection=args.gpu_selection,
            )
        elif args.command == "progress":  # noqa: SIM114 - explicit dispatch table
            env = client.get_progress(args.job_id)
        elif args.command == "jobs":
            env = client.list_jobs()
        elif args.command == "cancel":
            env = client.cancel_task(args.job_id)
        elif args.command == "recover":
            env = client.recover_job(args.job_id, restart=bool(args.restart))
        elif args.command == "stop":
            env = client.stop_server(args.job_id)
        elif args.command == "download":
            env = client.download_results(args.job_id, output_dir=args.output_dir)
        else:  # pragma: no cover - argparse prevents
            raise SystemExit(2)
    finally:
        client.close()
    if args.json:
        _json_print(env)
    else:
        summary = _human_summary(args.command, env)
        if summary:
            sys.stdout.write(summary + "\n")
        if env.get("ok") is not True:
            err = env.get("error") or {}
            _err_print(f"失败 [{err.get('code')}]: {err.get('message')}")
        elif not summary:
            sys.stdout.write("ok\n")
        sys.stdout.flush()
    return 0 if env.get("ok") is True else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
