"""Local result files, run reports and safe export."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .batch import unique_result_fields, request_summaries, rows_to_jsonl_bytes, sha256_bytes
from .config import AupConfig
from .errors import ConfigError, ResultIntegrityError
from .state import atomic_write_bytes, atomic_write_json, atomic_write_text, utc_now_iso

_RESULT_EXPORT_FILES = (
    "answers.jsonl",
    "pending.jsonl",
    "errors.jsonl",
    "run_report.json",
    "run_report.md",
)


def write_results_files(job_dir: Path, rows: list[Mapping[str, Any]], merged: Mapping[str, Any]) -> dict[str, Any]:
    """Atomically write answers.jsonl / pending.jsonl / errors.jsonl (batch.py compatible)."""
    job_dir = Path(job_dir)
    answers_bytes = rows_to_jsonl_bytes(merged["answers"])
    errors_bytes = rows_to_jsonl_bytes(merged["errors"])
    pending_bytes = rows_to_jsonl_bytes(merged["pending"])
    files = {
        "answers.jsonl": answers_bytes,
        "errors.jsonl": errors_bytes,
        "pending.jsonl": pending_bytes,
    }
    hashes: dict[str, Any] = {}
    for name, data in files.items():
        atomic_write_bytes(job_dir / name, data)
        hashes[name] = {"sha256": sha256_bytes(data), "bytes": len(data)}
    return hashes


def read_result_records(job_dir: Path) -> list[dict[str, Any]]:
    job_dir = Path(job_dir)
    records: list[dict[str, Any]] = []
    for name in ("answers.jsonl", "errors.jsonl"):
        path = job_dir / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if not raw.strip():
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResultIntegrityError(f"本地结果文件 {name} 不是有效 UTF-8") from exc
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line, object_pairs_hook=unique_result_fields)
            except json.JSONDecodeError as exc:
                raise ResultIntegrityError(
                    f"本地结果文件 {name} 第 {line_no} 行损坏", details={"file": name, "line": line_no}
                ) from exc
            if not isinstance(obj, dict):
                raise ResultIntegrityError(f"本地结果文件 {name} 第 {line_no} 行不是对象")
            records.append(obj)
    return records


def _fmt_num(value: Any, digits: int = 2) -> str:
    if isinstance(value, bool) or value is None:
        return "-"
    if isinstance(value, (int, float)):
        if isinstance(value, float):
            return f"{value:.{digits}f}"
        return str(value)
    return str(value)


def build_markdown_report(report: Mapping[str, Any]) -> str:
    stats = (report.get("results") or {}).get("stats") or {}
    cost = report.get("cost") or {}
    server = report.get("server") or {}
    ownership = server.get("ownership") or {}
    model = report.get("model") or {}
    gpu = report.get("gpu") or {}
    workload = report.get("workload") or {}
    lines: list[str] = []
    lines.append(f"# AUP 自动推理运行报告 `{report.get('job_id')}`")
    lines.append("")
    lines.append(f"- 生成时间（UTC）：{report.get('generated_at')}")
    lines.append(f"- 最终状态：**{report.get('state')}**")
    lines.append(f"- 任务类型：{report.get('job_type')}")
    lines.append(f"- 模型：`{model.get('name')}`")
    lines.append(f"- 固定 revision：`{model.get('revision')}`")
    lines.append(f"- 请求 GPU：`{gpu.get('requested')}`（期望型号包含 `{gpu.get('expected_name')}`）")
    lines.append(f"- 实际 GPU（云端检查）：{gpu.get('actual_device') or '未获取'}")
    lines.append("")
    lines.append("## 结果统计")
    lines.append("")
    lines.append(f"- 总请求数：{stats.get('total', 0)}")
    lines.append(f"- 成功（ok）：{stats.get('ok', 0)}")
    lines.append(f"- 失败（error）：{stats.get('error', 0)}")
    lines.append(f"- 未完成（pending.jsonl 行数，含 error）：{stats.get('pending', 0)}")
    lines.append(f"- 真正未处理（无 ok/error 记录）：{stats.get('unresolved', 0)}")
    truncated = (report.get("results") or {}).get("truncated_ids") or []
    lines.append(f"- 输出达到长度上限（finish=length，已标记 truncated）：{truncated if truncated else '无'}")
    lines.append(f"- 输入 token 合计：{stats.get('input_tokens', 0)}")
    lines.append(f"- 输出 token 合计：{stats.get('output_tokens', 0)}")
    lines.append(f"- 生成耗时合计：{_fmt_num(stats.get('inference_seconds'), 2)} 秒")
    lines.append(f"- 平均生成速度：{_fmt_num(stats.get('average_tokens_per_second'), 2)} token/s")
    lines.append(f"- 峰值显存（torch.cuda.max_memory_allocated）：{_fmt_num(stats.get('peak_vram_allocated_gib'), 2)} GiB")
    lines.append("")
    lines.append("## 成本与积分")
    lines.append("")
    lines.append(f"- 单次任务积分上限（max_credits）：{_fmt_num(report.get('max_credits'))}")
    lines.append(f"- 运行分钟数（runtime_minutes）：{_fmt_num(cost.get('runtime_minutes'))}")
    lines.append(f"- 初始费率：{_fmt_num(cost.get('rate_initial'))} 积分/分钟")
    lines.append(f"- 启动前重新校验费率：{_fmt_num(cost.get('rate_confirmed'))} 积分/分钟")
    lines.append(f"- 费用上界（runtime_minutes × 费率）：{_fmt_num(cost.get('estimated_upper_bound'))} 积分")
    lines.append(f"- 启动前余额：{_fmt_num(cost.get('quota_before'))}")
    lines.append(f"- 关闭确认后余额：{_fmt_num(cost.get('quota_after'))}")
    lines.append(f"- 观测到的积分变化：{_fmt_num(cost.get('observed_debit'))} 积分（余额差值，可能包含并发交易影响；仅作参考，不用于预算释放或结算）")
    lines.append("- 说明：平台实际扣费以整分钟向下取整或平台结算为准；预算占用以任务内每次启动的账本为准，未核验结算的启动按估算上界全额占用。")
    lines.append("")
    lines.append("## 服务器所有权与生命周期")
    lines.append("")
    lines.append(f"- 启动前确认无已有服务器：{ownership.get('pre_start_idle')}")
    lines.append(f"- 已获得服务器所有权：{ownership.get('acquired')}")
    lines.append(f"- 所有权账号：{ownership.get('account')}")
    identity = ownership.get("identity") or {}
    if identity:
        lines.append(
            f"- 实例身份标记：started={identity.get('started')}，url={identity.get('url')}"
        )
    lines.append(f"- 所有权证据：{ownership.get('evidence')}")
    lines.append(f"- 启动请求时间（UTC）：{server.get('start_requested_iso')}")
    lines.append(f"- 服务器就绪时间（UTC）：{server.get('ready_iso')}")
    lines.append(f"- 服务器已确认关闭：{server.get('stopped')}")
    lines.append(f"- 关机尝试次数：{server.get('stop_attempts')}")
    lines.append(f"- 关机告警：{server.get('stop_alert')}")
    if server.get("stop_error"):
        lines.append(f"- 关机错误：{server.get('stop_error')}")
    lines.append("")
    ledger = report.get("launch_ledger") or {}
    if isinstance(ledger, dict) and ledger.get("launches"):
        lines.append("## 启动账本与预算占用")
        lines.append("")
        lines.append(f"- 任务原始积分上限：{_fmt_num(ledger.get('max_credits'))}")
        lines.append("- 余额差值策略：仅作参考，绝不用于释放预算（reference_only_never_used_for_budget_release）")
        for entry in ledger.get("launches") or []:
            lines.append(f"- 启动 `{entry.get('launch_id')}`：{json.dumps(entry, ensure_ascii=False, sort_keys=True)}")
        lines.append("")
    lines.append("## 云端执行与尝试")
    lines.append("")
    env = report.get("environment") or {}
    if env:
        lines.append(f"- 云端 Python：{env.get('python_version')}")
        lines.append(f"- PyTorch：{env.get('torch_version')}（ROCm HIP {env.get('rocm_hip_version')}）")
        lines.append(f"- 依赖：{json.dumps(env.get('dependencies', {}).get('packages', {}), ensure_ascii=False)}")
        lines.append(f"- 模型缓存模式：{env.get('cache_mode')}，缓存目录：{env.get('cache_dir')}")
        lines.append(f"- 环境检查时可用显存：{env.get('gpu_free_gib')} GiB / {env.get('gpu_total_gib')} GiB")
    attempts = report.get("attempts") or []
    if attempts:
        for a in attempts:
            lines.append(
                f"- 尝试 `{a.get('attempt_id')}`：请求 {a.get('request_count')} 条，"
                f"ok={a.get('ok_count')}，error={a.get('error_count')}，"
                f"manifest 状态={a.get('manifest_status')}，客户端结果={a.get('client_outcome')}"
            )
    else:
        lines.append("- 本次未执行云端推理尝试。")
    lines.append("")
    lines.append("## 文件完整性（SHA-256）")
    lines.append("")
    for name, meta in ((report.get("results") or {}).get("files") or {}).items():
        if isinstance(meta, dict):
            lines.append(f"- `{name}`：{meta.get('sha256')}（{meta.get('bytes')} 字节）")
    lines.append("")
    if report.get("last_error"):
        lines.append("## 最终错误")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(report["last_error"], ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
    alerts = report.get("alerts") or []
    if alerts:
        lines.append("## 告警")
        lines.append("")
        for alert in alerts:
            lines.append(f"- {json.dumps(alert, ensure_ascii=False)}")
        lines.append("")
    persistence_errors = report.get("persistence_errors") or []
    if persistence_errors:
        lines.append("## 本地持久化错误")
        lines.append("")
        for item in persistence_errors:
            lines.append(f"- {json.dumps(item, ensure_ascii=False)}")
        lines.append("")
    reuse = report.get("reuse") or {}
    if reuse:
        lines.append("## 复用已完成结果")
        lines.append("")
        lines.append(f"- 复用成功记录数：{reuse.get('count', 0)}")
        lines.append(f"- 来源任务：{reuse.get('from_job_ids', [])}")
        lines.append("")
    rec = report.get("recovery") or {}
    if rec.get("count"):
        lines.append("## 恢复记录")
        lines.append("")
        for item in rec.get("history", []):
            lines.append(f"- {json.dumps(item, ensure_ascii=False)}")
        lines.append("")
    lines.append("## 安全说明")
    lines.append("")
    lines.append("- 云端只生成文本，不执行模型生成的任意代码；生成文本仍需在隔离的本地环境中验证。")
    lines.append("- 本报告不包含 `AUP_API_TOKEN`，Token 仅从环境变量读取并只放在认证请求头中。")
    lines.append("")
    return "\n".join(lines)


def write_reports(
    job_dir: Path,
    job: Mapping[str, Any],
    rows: list[Mapping[str, Any]],
    merged: Mapping[str, Any],
    file_hashes: Mapping[str, Any],
) -> dict[str, Any]:
    job_dir = Path(job_dir)
    stats = merged["stats"]
    state = job.get("state")
    cost_quota = job.get("quota") or {}
    server = job.get("server") or {}
    env = job.get("environment") or {}
    cfg_snap = job.get("config_snapshot") or {}
    model_snap = cfg_snap.get("model") or {}
    gen_snap = cfg_snap.get("generation") or {}
    cloud_snap = cfg_snap.get("cloud") or {}
    report = {
        "schema": "aup-run-report-1",
        "generated_at": utc_now_iso(),
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type"),
        "state": state,
        "ok": state in {"COMPLETED", "COMPLETED_WITH_ERRORS"},
        "timeline": {
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            "completed_at": job.get("completed_at"),
        },
        "workload": {
            "input_sha256": job.get("input_sha256"),
            "request_count": job.get("request_count", len(rows)),
            "workload_fingerprint": job.get("workload_fingerprint"),
            "reused_count": (job.get("reuse") or {}).get("count", 0),
        },
        "reuse": job.get("reuse"),
        "model": {
            "name": model_snap.get("name"),
            "revision": model_snap.get("revision"),
            "dtype": model_snap.get("dtype"),
            "attn_implementation": model_snap.get("attn_implementation"),
            "trust_remote_code": model_snap.get("trust_remote_code"),
            "do_sample": gen_snap.get("do_sample"),
            "num_beams": gen_snap.get("num_beams"),
            "max_total_tokens": gen_snap.get("max_total_tokens"),
            "max_new_tokens_cap": gen_snap.get("max_new_tokens_cap"),
        },
        "gpu": {
            "requested": cloud_snap.get("gpu_selection"),
            "expected_name": cloud_snap.get("expected_gpu_name"),
            "actual_device": env.get("gpu_device") or server.get("gpu_device"),
        },
        "max_credits": job.get("max_credits"),
        "cost": {
            "runtime_minutes": cloud_snap.get("runtime_minutes"),
            "rate_initial": cost_quota.get("rate_initial"),
            "rate_confirmed": cost_quota.get("rate_confirmed"),
            "estimated_upper_bound": cost_quota.get("estimated_upper_bound"),
            "total_estimated_upper_bound": cost_quota.get("total_estimated_upper_bound"),
            "quota_before": cost_quota.get("before"),
            "quota_after": cost_quota.get("after"),
            "observed_debit": cost_quota.get("observed_debit"),
            "observed_debit_reference_only": True,
            "balance_difference_used_for_budget": False,
            "rate_confirmation": job.get("rate_confirmation"),
        },
        "launch_ledger": job.get("launch_ledger"),
        "persistence_errors": job.get("persistence_errors") or [],
        "server": server,
        "server_history": job.get("server_history") or [],
        "kernel": job.get("kernel"),
        "environment": env,
        "attempts": job.get("attempts") or [],
        "results": {
            "stats": stats,
            "truncated_ids": merged["truncated_ids"],
            "per_request": request_summaries(rows, merged),
            "files": dict(file_hashes),
            "downloads": job.get("downloads") or [],
        },
        "recovery": {
            "count": job.get("recovery_count", 0),
            "history": job.get("recovery_history") or [],
        },
        "cancel_requested": bool(job.get("cancel_requested")),
        "last_error": job.get("last_error"),
        "alerts": job.get("alerts") or [],
        "config_snapshot": cfg_snap,
    }
    atomic_write_json(job_dir / "run_report.json", report)
    md = build_markdown_report(report)
    atomic_write_text(job_dir / "run_report.md", md)
    report_hashes = {
        "run_report.json": {
            "sha256": sha256_bytes((job_dir / "run_report.json").read_bytes()),
            "bytes": (job_dir / "run_report.json").stat().st_size,
        },
        "run_report.md": {
            "sha256": sha256_bytes((job_dir / "run_report.md").read_bytes()),
            "bytes": (job_dir / "run_report.md").stat().st_size,
        },
    }
    file_hashes.update(report_hashes)
    return report


def prepare_output_dir(output_dir: str | Path) -> Path:
    target = Path(output_dir)
    if target.exists():
        if not target.is_dir():
            raise ConfigError("output_dir 已存在且不是目录", details={"path": str(target)})
        if any(target.iterdir()):
            raise ConfigError("output_dir 非空，拒绝覆盖已有文件", details={"path": str(target)})
    else:
        target.mkdir(parents=True, exist_ok=False)
    return target


def export_results(job_dir: Path, output_dir: str | Path) -> dict[str, Any]:
    job_dir = Path(job_dir)
    target = Path(output_dir)
    if not target.exists():
        target.mkdir(parents=True, exist_ok=False)
    elif not target.is_dir():
        raise ConfigError("output_dir 不是目录", details={"path": str(target)})
    existing = sorted(p.name for p in target.iterdir())
    if existing:
        for name in _RESULT_EXPORT_FILES:
            if (target / name).exists():
                raise ConfigError("目标输出目录中已存在同名文件，拒绝覆盖", details={"path": str(target / name)})
        if existing:
            raise ConfigError("目标输出目录非空，拒绝覆盖", details={"path": str(target)})
    exported: list[dict[str, Any]] = []
    for name in _RESULT_EXPORT_FILES:
        src = job_dir / name
        if not src.is_file():
            continue
        data = src.read_bytes()
        atomic_write_bytes(target / name, data)
        exported.append({"name": name, "path": str(target / name), "sha256": sha256_bytes(data), "bytes": len(data)})
    return {"output_dir": str(target), "files": exported}
