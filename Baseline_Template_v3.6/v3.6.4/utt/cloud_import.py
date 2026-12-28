"""Import cloud workspace 3-practice results into a standard runs_dir for unified comparison.

Supports both:
1. Full cloud `record.json` produced by `lesson/evidence.py` (3 practices with full cards, tokens, device).
2. Local browser summary `UTT-Project-Result.json` (`format == "utt.project-result/1"`).

Strict guarantees:
- Offline, pure stdlib, zero code execution.
- Rejects duplicate JSON keys, non-finite numbers, path traversal, symlinks, and credential patterns.
- Preserves `simulated` faithfully: simulated cloud records NEVER become real GPU evidence.
- Deduplicates imports by (source_sha256, practice_step) so repeat imports never inflate sample counts.
- Keeps cloud billing unit-separated (credits estimate / net / declared) without fabricating zeros.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .storage import atomic_write_json

MAX_IMPORT_BYTES = 16 * 1024 * 1024
PRACTICE_NAMES = {1: ("P1-Base", "baseline", "base", 0),
                  2: ("P2-Rev1", "revision", "rev1", 1),
                  3: ("P3-Opt", "comparison", "cmp", 0)}
_SECRET_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|\b(?:sk|hf|ghp|gho|ghu|ghs|ghr)[_-][A-Za-z0-9_-]{16,}"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{16,})")


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "导入 JSON 存在重复键。")
    return obj


def _nonneg_int(val: Any) -> int | None:
    if type(val) is int and 0 <= val < 2**53:
        return val
    return None


def _safe_slug(text: str, limit: int = 24) -> str:
    clean = re.sub(r"[^A-Za-z0-9-]+", "-", str(text or "").strip()).strip("-")
    return (clean[:limit] or "cloud")


def _parse_ratio_percent(covered: int | None, total: int | None) -> float | None:
    if type(covered) is int and type(total) is int and total > 0 and 0 <= covered <= total:
        return round(100.0 * covered / total, 2)
    return None


def _normalize_billing(points: Any) -> dict[str, Any] | None:
    if not isinstance(points, dict):
        return None
    out: dict[str, Any] = {
        "unit": "积分",
        "estimate": _nonneg_int(points.get("estimate")),
        "opening": _nonneg_int(points.get("opening")),
        "closing": _nonneg_int(points.get("closing")),
        "net": points.get("net") if type(points.get("net")) is int and abs(points["net"]) < 2**53 else None,
        "declared": _nonneg_int(points.get("declared")),
        "resource": str(points.get("resource") or "")[:96] or None,
        "accelerator": str(points.get("accelerator") or "")[:96] or None,
        "minutes": _nonneg_int(points.get("minutes")),
    }
    if isinstance(points.get("rechecks"), list) and points["rechecks"]:
        last = points["rechecks"][-1]
        if isinstance(last, dict) and _nonneg_int(last.get("balance")) is not None:
            out["recheck_balance"] = last["balance"]
            if type(last.get("net")) is int and abs(last["net"]) < 2**53:
                out["recheck_net"] = last["net"]
    return out


def _extract_entries(doc: dict[str, Any], points_row: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalize either `record.json` or `UTT-Project-Result.json` into (shared_meta, practice_entries)."""
    if doc.get("format") == "utt.project-result/1":
        choice = doc.get("choice")
        rows = doc.get("rows")
        _require(isinstance(choice, dict) and isinstance(rows, list) and len(rows) == 3,
                 "UTT-Project-Result.json 格式不完整，需要包含 3 轮实践结果。")
        preview = doc.get("preview") if isinstance(doc.get("preview"), dict) else {}
        card_info = doc.get("card") if isinstance(doc.get("card"), dict) else {}
        billing = _normalize_billing(points_row or doc.get("points"))
        hw = {
            "device": str(card_info.get("name") or card_info.get("accelerator") or "")[:120] or None,
            "vram_bytes": _nonneg_int(preview.get("total")) or _nonneg_int(card_info.get("capacity")),
            "dtype": str(choice.get("dtype") or "")[:32] or None,
            "commit": str(preview.get("commit") or "")[:64] or None,
            "license": str(preview.get("license") or "")[:96] or None,
            "source": "cloud_summary_import",
        }
        shared = {
            "source_format": "utt.project-result/1",
            "model": str(choice.get("repo") or "cloud-model")[:200],
            "model_revision": str(preview.get("commit") or choice.get("ref") or "")[:128],
            "project_sha256": str(choice.get("project_sha256") or "")[:64],
            "project_label": f"{choice.get('target', 'project')}:{choice.get('function', '')}".strip(":"),
            "requirements_sha256": "",
            "framework": "Python / pytest",
            "simulated": None,  # Summary receipt alone cannot prove real GPU vs mock.
            "hardware": hw,
            "billing": billing,
        }
        entries = []
        seen_steps: set[int] = set()
        for idx, row in enumerate(rows, 1):
            _require(isinstance(row, dict), "实践结果行无效。")
            step = row.get("practice", idx)
            _require(type(step) is int and step in (1, 2, 3), "实践编号必须为整数 1、2 或 3。")
            _require(step not in seen_steps, "实践编号重复，必须完整覆盖 1、2、3。")
            seen_steps.add(step)
            passed = _nonneg_int(row.get("passed"))
            total = _nonneg_int(row.get("total"))
            covered = _nonneg_int(row.get("covered"))
            lines = _nonneg_int(row.get("lines"))
            _require(passed is not None and total is not None and total > 0 and passed <= total,
                     "测试用例通过数与总数无效。")
            _require(covered is not None and lines is not None and lines > 0 and covered <= lines,
                     "行覆盖计数无效。")
            entries.append({
                "step": step,
                "passed": passed,
                "use_cases": total,
                "line_covered": covered,
                "line_total": lines,
                "branch_covered": None,
                "branch_total": None,
                "branch_ratio": None,
                "mutation_scores": {},
                "token_total": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "temperature": None,
                "max_tokens": None,
                "valid": passed == total,
                "partial": True,
                "partial_reasons": ["仅导入三实践摘要，缺少完整评分卡与变异明细"],
            })
        _require(seen_steps == {1, 2, 3}, "实践编号必须完整覆盖 1、2、3。")
        return shared, entries

    # Full `record.json` from `lesson/evidence.py`
    exps = doc.get("experiments")
    device = doc.get("device")
    plan = doc.get("plan")
    _require(isinstance(exps, list) and len(exps) == 3 and isinstance(device, dict) and isinstance(plan, dict),
             "云端 record.json 缺少 experiments(3)、device 或 plan 字段。")
    simulated = device.get("simulated")
    _require(type(simulated) is bool, "device.simulated 必须为明确布尔值，拒绝模糊导入。")
    personal = plan.get("personal") if isinstance(plan.get("personal"), dict) else {}
    req_text = str(plan.get("requirements") or "")
    req_sha = hashlib.sha256(req_text.encode("utf-8")).hexdigest() if req_text else ""
    project_sha = str(personal.get("sha256") or "")
    if not project_sha and plan.get("project"):
        project_sha = hashlib.sha256(str(plan["project"]).encode("utf-8")).hexdigest()
    hw = {
        "device": str(device.get("name") or "")[:120] or None,
        "vram_bytes": _nonneg_int(device.get("memory")),
        "dtype": str(device.get("dtype") or "")[:32] or None,
        "commit": str(device.get("commit") or "")[:64] or None,
        "manifest": str(device.get("manifest") or "")[:64] or None,
        "torch": str(device.get("torch") or "")[:64] or None,
        "transformers": str(device.get("transformers") or "")[:64] or None,
        "load_count": _nonneg_int(device.get("load_count")),
        "simulated": simulated,
        "source": "cloud_record_json",
    }
    shared = {
        "source_format": "utt.cloud-record/1",
        "model": str(device.get("model") or (exps[0].get("wire", {}).get("request", {}).get("model")) or "cloud-model")[:200],
        "model_revision": str(device.get("commit") or "")[:128],
        "project_sha256": project_sha[:64],
        "project_label": str(plan.get("source") or plan.get("project") or "cloud-project")[:120],
        "requirements_sha256": req_sha,
        "framework": "Python / pytest",
        "simulated": simulated,
        "hardware": hw,
        "billing": _normalize_billing(points_row),
    }
    entries = []
    for idx, exp in enumerate(exps, 1):
        _require(isinstance(exp, dict) and isinstance(exp.get("card"), dict), f"第 {idx} 轮缺少评分卡。")
        card = exp["card"]
        passed = _nonneg_int(card.get("passed"))
        total = _nonneg_int(card.get("use_cases"))
        covered = _nonneg_int(card.get("line_covered"))
        lines = _nonneg_int(card.get("line_total"))
        _require(passed is not None and total is not None and total > 0 and passed <= total,
                 f"第 {idx} 轮测试计数无效。")
        _require(covered is not None and lines is not None and lines > 0 and covered <= lines,
                 f"第 {idx} 轮行覆盖计数无效。")
        wire_req = (exp.get("wire") or {}).get("request") or {}
        usage = (exp.get("answer") or {}).get("usage") or {}
        p_tok = _nonneg_int(usage.get("prompt_tokens"))
        c_tok = _nonneg_int(usage.get("completion_tokens"))
        t_tok = _nonneg_int(usage.get("total_tokens"))
        if t_tok is None and p_tok is not None and c_tok is not None:
            t_tok = p_tok + c_tok
        temp = wire_req.get("temperature")
        temp = float(temp) if type(temp) in (int, float) and math.isfinite(temp) else None
        max_tok = _nonneg_int(wire_req.get("max_tokens"))
        mut = card.get("mutation_scores") if isinstance(card.get("mutation_scores"), dict) else {}
        branch_ratio = card.get("branch_ratio")
        partial_reasons = []
        if not mut:
            partial_reasons.append("云端未测量变异分数")
        if simulated:
            partial_reasons.append("云端模拟/替身记录（非真实 GPU）")
        entries.append({
            "step": idx,
            "original_name": str(exp.get("name") or "")[:128],
            "passed": passed,
            "use_cases": total,
            "line_covered": covered,
            "line_total": lines,
            "branch_covered": None,
            "branch_total": None,
            "branch_ratio": branch_ratio,
            "mutation_scores": mut,
            "token_total": t_tok,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "temperature": temp,
            "max_tokens": max_tok,
            "valid": bool(card.get("valid", passed == total)),
            "partial": bool(partial_reasons),
            "partial_reasons": partial_reasons,
        })
    return shared, entries


def import_cloud_record(raw_bytes: bytes, runs_dir: Path, *,
                        points_row: dict[str, Any] | None = None,
                        label: str = "") -> dict[str, Any]:
    """Validate and write standard run directories into `runs_dir`. Idempotent on re-import."""
    _require(isinstance(raw_bytes, (bytes, bytearray)) and 2 <= len(raw_bytes) <= MAX_IMPORT_BYTES,
             "云端记录大小超出限制（最多 16 MiB）。")
    text = bytes(raw_bytes).decode("utf-8-sig")
    _require(not _SECRET_RE.search(text), "导入文件疑似包含私钥或访问令牌，已拒绝。")
    if points_row is not None:
        _require(isinstance(points_row, dict), "积分账本行须为 JSON 对象。")
        pts_text = json.dumps(points_row, ensure_ascii=False, allow_nan=False)
        _require(not _SECRET_RE.search(pts_text), "积分账本数据疑似包含私钥或访问令牌，已拒绝。")
    if label and _SECRET_RE.search(str(label)):
        raise ValueError("标签文本疑似包含凭据，已拒绝。")
    doc = json.loads(text, object_pairs_hook=_unique_pairs)
    _require(isinstance(doc, dict), "导入内容必须为 JSON 对象。")

    source_sha = hashlib.sha256(raw_bytes).hexdigest()
    shared, entries = _extract_entries(doc, points_row)

    root = Path(runs_dir).resolve()
    _require(root.exists() and root.is_dir() and not root.is_symlink(), "目标实验空间目录无效。")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    ts_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    attempt_name = f"run-001-original-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    model_slug = _safe_slug(shared["model"].split("/")[-1], 8)
    label_prefix = _safe_slug(label, 10) if label.strip() else "Cloud"

    existing_by_key: dict[tuple[str, int], str] = {}
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        rj_file = child / "run.json"
        if not rj_file.is_file() or rj_file.is_symlink():
            continue
        try:
            prev = json.loads(rj_file.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(prev, dict) and prev.get("cloud_import_sha256") and prev.get("cloud_practice_step") in (1, 2, 3):
            existing_by_key[(str(prev["cloud_import_sha256"]), int(prev["cloud_practice_step"]))] = child.name

    # Pre-validate all target paths before creating any directory (all-or-nothing atomicity).
    planned: list[tuple[dict[str, Any], str, str, int, str, Path]] = []
    skipped_duplicates: list[str] = []
    seen_targets: set[str] = set()
    for entry in entries:
        step = entry["step"]
        dup_name = existing_by_key.get((source_sha, step))
        if dup_name is not None:
            skipped_duplicates.append(dup_name)
            continue
        base_variant, design_role, role_tag, rev_round = PRACTICE_NAMES[step]
        variant = f"{label_prefix}-{base_variant}"
        exp_name = f"{stamp}_{variant}_{role_tag}_{model_slug}_{source_sha[:6]}p{step}"
        _require(exp_name not in seen_targets, f"导入批次内存在重复目标目录 {exp_name}。")
        seen_targets.add(exp_name)
        exp_dir = root / exp_name
        _require(exp_dir.parent == root and not exp_dir.is_symlink(), "实验目录路径异常。")
        if exp_dir.exists():
            raise ValueError(f"目标目录已存在同名实验 {exp_name}，拒绝覆盖。")
        planned.append((entry, variant, design_role, rev_round, exp_name, exp_dir))

    imported: list[dict[str, Any]] = []
    created_dirs: list[Path] = []
    try:
        for entry, variant, design_role, rev_round, exp_name, exp_dir in planned:
            step = entry["step"]
            att_dir = exp_dir / "attempts" / attempt_name
            inputs_dir = att_dir / "inputs"
            inputs_dir.mkdir(parents=True, exist_ok=False)
            created_dirs.append(exp_dir)

            line_pct = _parse_ratio_percent(entry["line_covered"], entry["line_total"])
            failed_count = max(0, entry["use_cases"] - entry["passed"])
            pass_rate = round(100.0 * entry["passed"] / entry["use_cases"], 2) if entry["use_cases"] else None
            status = "finished"
            evidence_status = "partial" if entry["partial"] else "ok"

            run_json: dict[str, Any] = {
                "runs_root": str(root),
                "display_name": f"{variant} · {shared['model']}",
                "variant": variant,
                "design_role": design_role,
                "revision_round": rev_round,
                "model_mode": "aup",
                "platform_kind": "cloud",
                "model": shared["model"],
                "model_revision": shared["model_revision"],
                "framework": shared["framework"],
                "project_dir": shared["project_label"],
                "project_sha256": shared["project_sha256"],
                "requirements_sha256": shared["requirements_sha256"],
                "temperature": entry["temperature"],
                "max_tokens": entry["max_tokens"],
                "status": status,
                "started_at": ts_iso,
                "finished_at": ts_iso,
                "cloud_simulated": shared["simulated"],
                "cloud_import_sha256": source_sha,
                "cloud_import_format": shared["source_format"],
                "cloud_practice_step": step,
                "hardware_evidence": shared["hardware"],
                "cloud_billing": shared["billing"],
                "token_usage": {
                    "prompt_tokens": entry["prompt_tokens"],
                    "completion_tokens": entry["completion_tokens"],
                    "total_tokens": entry["token_total"],
                } if entry["token_total"] is not None else {},
                "model_usage": {
                    "prompt_tokens": entry["prompt_tokens"],
                    "completion_tokens": entry["completion_tokens"],
                    "total_tokens": entry["token_total"],
                    "token_source": "reported" if entry["token_total"] is not None else "missing",
                },
            }

            scorecard: dict[str, Any] = {
                "valid": entry["valid"],
                "use_cases": entry["use_cases"],
                "passed": entry["passed"],
                "failed": failed_count,
                "errors": 0,
                "skipped": 0,
                "pass_rate": pass_rate,
                "test_counts": {
                    "total": entry["use_cases"],
                    "passed": entry["passed"],
                    "failed": failed_count,
                    "errors": 0,
                    "skipped": 0,
                    "pass_rate": pass_rate,
                },
                "assertions": None,
                "line_covered": entry["line_covered"],
                "line_total": entry["line_total"],
                "line_ratio": f"{line_pct:.2f}%（{entry['line_covered']}/{entry['line_total']}）" if line_pct is not None else None,
                "branch_covered": entry["branch_covered"],
                "branch_total": entry["branch_total"],
                "branch_ratio": entry["branch_ratio"],
                "coverage_gaps": max(0, entry["line_total"] - entry["line_covered"]),
                "mutation_scores": entry["mutation_scores"],
                "mutation_gaps": None,
                "evidence_status": evidence_status,
                "partial_reasons": entry["partial_reasons"],
                "metric_states": {
                    "tests": "measured",
                    "line_coverage": "measured" if entry["line_total"] else "not_measured",
                    "branch_coverage": "measured" if entry["branch_ratio"] is not None else "not_measured",
                    "mutation": "measured" if entry["mutation_scores"] else "not_measured",
                    "defect_injection": "not_measured",
                },
                "cloud_simulated": shared["simulated"],
            }

            execution_summary = {
                "attempt": attempt_name,
                "test_version": "original",
                "status": status,
                "requires_scorecard": True,
                "wall_seconds": None,
                "settings": run_json,
                "cloud_imported": True,
                "cloud_simulated": shared["simulated"],
            }

            provenance = {
                "source_sha256": source_sha,
                "source_format": shared["source_format"],
                "imported_at": ts_iso,
                "practice_step": step,
                "simulated": shared["simulated"],
                "hardware": shared["hardware"],
                "billing": shared["billing"],
                "project_sha256": shared["project_sha256"],
                "requirements_sha256": shared["requirements_sha256"],
            }

            atomic_write_json(exp_dir / "run.json", run_json)
            atomic_write_json(inputs_dir / "run.json", run_json)
            atomic_write_json(att_dir / "scorecard.json", scorecard)
            atomic_write_json(att_dir / "execution_summary.json", execution_summary)
            atomic_write_json(att_dir / "cloud_provenance.json", provenance)
            imported.append({"name": exp_name, "variant": variant, "step": step, "simulated": shared["simulated"]})
    except Exception:
        for created in created_dirs:
            shutil.rmtree(created, ignore_errors=True)
        raise

    return {
        "source_sha256": source_sha,
        "source_format": shared["source_format"],
        "simulated": shared["simulated"],
        "imported": imported,
        "skipped_duplicates": skipped_duplicates,
        "runs_dir": str(root),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将云端工作区三实践记录导入本机统一实验空间。")
    parser.add_argument("--input", required=True, type=Path, help="record.json 或 UTT-Project-Result.json 路径")
    parser.add_argument("--runs-dir", required=True, type=Path, help="目标 runs 目录")
    parser.add_argument("--points", type=Path, default=None, help="可选：UTT-Points.json 账本文件")
    parser.add_argument("--label", default="", help="可选：配置组前缀标签")
    args = parser.parse_args(argv)
    raw = args.input.read_bytes()
    points_row = None
    if args.points is not None:
        pts = json.loads(args.points.read_bytes(), object_pairs_hook=_unique_pairs)
        rows = pts.get("rows") if isinstance(pts, dict) else None
        if isinstance(rows, list) and rows:
            points_row = rows[0]
    result = import_cloud_record(raw, args.runs_dir, points_row=points_row, label=args.label)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
