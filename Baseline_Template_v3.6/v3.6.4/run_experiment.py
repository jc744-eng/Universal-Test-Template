"""通用测试工作台的 Python 与命令行入口，支持实践 1、2、3 和离线恢复。

用法：
    python run_experiment.py <配置.json> [--dry-run]
    python run_experiment.py --resume-reply <实验目录> [--execute]

配置文件示例（实践 1）：
{
  "project": "D:/work/your-java-project",
  "requirements": "",
  "requirements_file": "",
  "model_mode": "api",
  "model": "your-model-id",
  "api_endpoint": "https://.../v1/chat/completions",
  "api_auth": "bearer",
  "api_key_env": "MODEL_API_KEY",
  "max_tokens": 4096,
  "max_prompt_chars": 60000,
  "draft_only": true,
  "api_timeout": 900,
  "options": {
    "variant": "P1-Base",
    "requirements_mode": "exploratory",
    "design_id": "your-project-p1",
    "design_role": "baseline",
    "expected_n": 5
  },
  "planning_batches": [1, 2, 3, 4, 5],
  "defect_limit": 20,
  "defect_seed": 0,
  "test_version": "original"
}

实践 3（单变量对照）：在配置中加入
  "task": "practice3",
  "baseline_run": "<基线实验目录>",
  "strict_single_variable": true,
  "expected_variable": "guidance",
  "options": {"guidance": "只改这一个变量"}
未在配置/options 中填写的字段从基线实验完整继承；严格模式下阻止多变量变更。

实践 2（证据反馈改进）：使用 task=practice2
{
  "task": "practice2",
  "source_experiment": "<已执行实验目录>",
  "revision_variant": "P2-Rev1",
  "revision_goal": "",
  "mutation_page_size": null,
  "evidence_page_size": null,
  "draft_only": false,
  "defect_limit": 20
}
模型、协议、端点和认证方式继承源实验。本机模式使用显式配置的专用密钥。

密钥只从环境变量读取；配置文件不要写密钥本身。
"""
import argparse
import json
import os
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
import project_runner as runner  # noqa: E402
from utt import aup_settings as utt_aup_settings  # noqa: E402
from utt import aup_status as utt_aup_status  # noqa: E402
from utt import cancel as utt_cancel  # noqa: E402
from utt import config_schema as utt_config  # noqa: E402
from utt import model_lab as utt_model_lab  # noqa: E402
from utt import model_output as utt_model_output  # noqa: E402
from utt import sanitize as utt_sanitize  # noqa: E402
from utt.errors import ConfigError, ModelCallError, ModelOutputError, PromptBudgetError  # noqa: E402
from utt.model_providers import AUPCloudProvider, ModelRequest  # noqa: E402

STATE_OPTION_KEYS = (
    "variant", "design_id", "design_role", "model_tag", "focus_files", "guidance",
    "context_depth", "requirements_mode", "test_origin", "pair_id", "expected_n",
    "baseline_command", "coverage_command", "mutation_command", "report_patterns",
    "timeout_seconds", "coverage_timeout_seconds", "mutation_timeout_seconds",
    "mutmut_workers", "max_prompt_chars", "max_tokens", "temperature", "api_timeout",
    "context_files", "defect_limit", "defect_seed", "context_window", "model_retries",
    "retry_ambiguous", "retry_invalid_reply", "stream", "scan_exclude", "run_exclude",
    "mutmut_workers", "mutation_threads", "mutation_timeout_constant", "planning_batches",
    "requirements_mode", "test_dir_override", "framework_override", "test_command_override",
)
TOP_CONFIG_KEYS = ("model_mode", "model", "api_endpoint", "local_endpoint", "local_protocol", "api_protocol", "api_policy", "api_mapping", "api_auth", "api_key_env",
                   "max_tokens", "max_prompt_chars", "api_timeout", "temperature", "defect_limit",
                   "defect_seed", "test_version", "planning_batches", "context_files",
                   "model_retries", "retry_ambiguous", "retry_invalid_reply", "stream", "context_window")


def load_config(path):
    data = runner.read_json(Path(path).expanduser().resolve(strict=True))
    if not isinstance(data, dict):
        raise SystemExit("配置文件须为 JSON 对象。")
    task = str(data.get("task") or "practice1").strip().lower()
    if task not in ("practice1", "practice2", "practice3"):
        raise SystemExit("task 必须是 practice1、practice2 或 practice3。")
    if task == "practice2" and str(data.get("baseline_run") or "").strip():
        raise SystemExit("实践 2 请只填 source_experiment，不要同时填写 baseline_run。")
    is_p3 = task == "practice3" or str(data.get("baseline_run") or "").strip()
    if task == "practice2" and not str(data.get("source_experiment") or "").strip():
        raise SystemExit("实践 2 配置缺少 source_experiment。")
    if is_p3 and not str(data.get("baseline_run") or "").strip():
        raise SystemExit("实践 3 配置缺少 baseline_run。")
    if not is_p3 and task != "practice2" and not str(data.get("project") or "").strip():
        raise SystemExit("配置缺少 project。")
    return data


def experiment_inputs(state):
    """传给生命周期入口的最小配置；完整执行设置仍在各阶段写 run.json。"""
    return {key: state.get(key) for key in (
        "variant", "design_id", "design_role", "model", "model_tag", "focus_files",
        "context_files", "test_dir", "test_dirs", "run_exclude", "model_mode", "aup_batch_mode",
        "project_dir", "framework", "scope_mode", "pair_id", "expected_n",
    )}


def _selected_preset(cfg):
    preset_id = str(cfg.get("preset") or "").strip()
    if not preset_id:
        return None
    preset = next((item for item in runner.load_model_presets() if item["id"] == preset_id), None)
    if preset is None:
        raise SystemExit(f"未知的模型预设：{preset_id}")
    return preset


def apply_model_preset(cfg):
    preset = _selected_preset(cfg)
    return _merge_preset(cfg, preset, defer_credentials=False) if preset else cfg


def _merge_preset(cfg, preset, *, defer_credentials):
    merged = dict(cfg)
    merged.setdefault("model_mode", preset["model_mode"])
    if preset.get("endpoint"):
        if preset["model_mode"] == "local":
            merged.setdefault("local_endpoint", preset["endpoint"])
            merged.setdefault("local_protocol", preset.get("local_protocol"))
        else:
            merged.setdefault("api_endpoint", preset["endpoint"])
    if preset.get("model"):
        merged.setdefault("model", preset["model"])
    if preset["model_mode"] == "api":
        merged.setdefault("api_protocol", preset.get("api_protocol"))
        merged.setdefault("api_mapping", preset.get("api_mapping"))
        merged.setdefault("api_auth", preset.get("api_auth", "bearer"))
    if preset["model_mode"] == "local":
        merged.setdefault("api_auth", preset.get("api_auth","none"))
    target = merged.get("local_endpoint" if preset["model_mode"] == "local" else "api_endpoint")
    if not defer_credentials:
        name = utt_config.preset_credential(preset, dict(merged, endpoint=target))
        if name:
            merged.setdefault("api_key_env", name)
    for key in ("max_tokens", "temperature", "context_window"):
        if preset.get(key) is not None:
            merged.setdefault(key, preset[key])
    if str(merged.get("api_key_env") or "").strip():
        policy_error = utt_sanitize.credential_env_policy_error(merged.get("api_key_env"))
        if policy_error:
            raise SystemExit("模型预设包含不允许的认证环境变量：" + policy_error)
        merged["api_key_env"] = str(merged.get("api_key_env")).strip()
    return merged


def validate_state_or_exit(state):
    report = runner.validate_model_configuration(state)
    if not report["ok"]:
        raise SystemExit("模型配置无效：" + "；".join(report["errors"]))
    return report


def create_experiment(state, project_dir):
    """第一次需要保存实验产物时创建目录，并写入扫描上下文。"""
    output, staged = runner.begin_experiment(
        project_dir, Path(state["runs_dir"]), experiment_inputs(state),
        role=state.get("design_role") or "baseline")
    state.update(output=output, staged=staged)
    runner.save_experiment_context(
        output, state["inventory"], state["requirements"], state.get("baseline") or {},
        state.get("environment") or {})
    return output, staged


def plan_for_run(state, inventory, telemetry):
    """返回 (plan, output, staged)。手动范围直接在实验目录执行，模型计划先规划再逐批生成。"""
    focus = state["focus_files"]
    if str(state.get("model_mode") or "").lower() == "aup" and not focus:
        raise ConfigError(
            "AUP 云端当前仅支持单轮批量推理：请先选择目标源码文件（focus_files），"
            "模型自动规划批次暂不支持；不会为规划与生成重复启动收费 GPU。")
    if focus and not state["project_plan_file"]:
        return ({"batches": [{"title": "手动范围", "goal": "核对指定文件的需求行为",
                              "files": list(focus), "dependencies": [], "functions": [],
                              "reason": "用户直接指定文件。"}]}, None, None)
    prompt, page = runner.plan_page(inventory, state["requirements"], state["max_prompt_chars"],
                                    state["plan_start"], requirements_mode=state["requirements_mode"])
    if state["project_plan_file"]:
        reply = Path(state["project_plan_file"]).read_text(encoding="utf-8-sig")
    else:
        reply_path = state["output"] / "project_plan_reply.txt"
        runner.update_experiment_status(state["output"], "planning", note="模型规划测试计划")
        (state["output"] / "project_plan_prompt.txt").write_text(prompt, encoding="utf-8")
        result = runner.call_model(
            prompt=prompt, endpoint=state["endpoint"], model=state["model"],
            model_mode=state.get("model_mode", "api"), api_key_env=state.get("api_key_env", ""),
            local_protocol=state.get("local_protocol"), api_protocol=state.get("api_protocol"), api_policy=state.get("api_policy"), api_mapping=state.get("api_mapping"), api_auth=state.get("api_auth", "bearer"), api_key=state.get("_model_api_key", ""), max_tokens=state["max_tokens"],
            temperature=float(state.get("temperature") or 0), ollama_json=state.get("ollama_json"),
            timeout=state["api_timeout"], stream=bool(state.get("stream", True)),
            reply_path=reply_path, telemetry=telemetry,
            call_log_path=state["output"] / "model_calls.json", phase="planning",
            max_retries=state.get("model_retries"), retry_ambiguous=bool(state.get("retry_ambiguous")),
            max_prompt_chars=state["max_prompt_chars"], context_window=state.get("context_window"),
        )
        reply = result["text"]
        reply_path.write_text(reply, encoding="utf-8")
    return runner.parse_project_plan(reply, page), None, None


def prompt_context(records, selected_focus, depth, files):
    dependency_paths = runner.select_context(records, selected_focus, depth)
    selected_context = list(dict.fromkeys(
        path for path in (dependency_paths if files is None else files)
        if path not in selected_focus))
    relations = []
    for path in selected_focus:
        for clue in records.get(path, {}).get("relations", [])[:24]:
            relations.append(f"{path}:{clue['line']} {clue.get('owner','')} {clue['kind']} "
                             f"{clue['expr']} → {clue['candidate_files']}")
    return dependency_paths, selected_context, relations


def _batch_prompt(state, project, focus, context, relations, hint=""):
    return runner.build_prompt(project, focus, state["requirements"], state["framework"],
                               state["test_dir"], state["guidance"] + hint,
                               state["max_prompt_chars"], context_files=context,
                               relations="\n".join(relations),
                               requirements_mode=state["requirements_mode"],
                               target_unit=state.get("target_unit"),
                               context_budget_tokens=state.get("context_budget_tokens"))


def build_batch(state, plan, number):
    """为一个批次组装上下文与提示词，返回 (batch_output, staged, selected_focus, context, prompt, plan_hint)。"""
    if state["focus_files"]:
        output, staged = state["output"], state["staged"]
        selected_focus = list(dict.fromkeys(state["focus_files"]))
    else:
        output, staged = runner.open_batch_workspace(state["output"], number)
        selected_focus = list(dict.fromkeys(plan["batches"][number - 1]["files"]))
    records = state["inventory"]["files"]
    dependency_paths, selected_context, relations = prompt_context(
        records, selected_focus, state["context_depth"], state["context_files"])
    context_selection = {"mode": "自动" if state["context_files"] is None else "手动",
                         "files": [{"file": p, "candidate_path": dependency_paths.get(p)}
                                   for p in selected_context]}
    runner.save_json(output / "context_selection.json", context_selection)
    plan_hint = "" if state["focus_files"] else "\n本批计划：" + str(plan["batches"][number - 1])
    prompt = _batch_prompt(state, staged, selected_focus, selected_context, relations, plan_hint)
    return output, staged, selected_focus, selected_context, prompt, plan_hint


def build_settings(state, output, selected_focus, selected_context, digest, number):
    settings = dict(
        model_mode=state["model_mode"], model=state["model"], model_selection=state["model_selection"],
        temperature=state["temperature"], max_tokens=state["max_tokens"],
        max_prompt_chars=state["max_prompt_chars"], api_timeout=state["api_timeout"], prompt_sha256=digest,
        focus_files=selected_focus, context_files=selected_context,
        context_depth=state["context_depth"], guidance=state["guidance"], variant=state["variant"],
        model_tag=state.get("model_tag") or "",
        plan_source=("手动 focus_files" if state["focus_files"] else f"模型计划 batch-{number:02d}"),
        requirements_mode=state["requirements_mode"], test_origin=state["test_origin"],
        design_id=state["design_id"], design_role=state["design_role"], pair_id=state["pair_id"],
        expected_n=state["expected_n"], scope_mode=state["scope_mode"],
        prompt_variant=state["variant"], planning_batch=(None if state["focus_files"] else number),
        framework=state["framework"], test_dir=state["test_dir"],
        baseline_command=state["baseline_command"], test_command=state["test_command"],
        coverage_command=state["coverage_command"], mutation_command=state["mutation_command"],
        report_patterns=state["report_patterns"], scan_exclude=state.get("scan_exclude"),
        run_exclude=state["run_exclude"], planning_batches=state.get("planning_batches") or [],
        timeout_seconds=state["timeout_seconds"],
        coverage_timeout_seconds=state["coverage_timeout_seconds"],
        mutation_timeout_seconds=state["mutation_timeout_seconds"],
        mutmut_workers=state.get("mutmut_workers"),
        mutation_threads=state.get("mutation_threads"),
        mutation_timeout_constant=state.get("mutation_timeout_constant"),
        project_dir=state.get("project_dir"),
        module_roots=state["module_roots"], test_dirs=state["test_dirs"],
        dependencies=state["dependencies"], endpoint=state["endpoint"],
        local_protocol=state.get("local_protocol"), api_protocol=state.get("api_protocol"), api_policy=state.get("api_policy"), api_mapping=state.get("api_mapping"), api_headers=state.get("api_headers"), api_auth=state.get("api_auth", "bearer"), api_key_env=state["api_key_env"], ollama_json=state["ollama_json"],
        environment=state["environment"], template=runner.template_fingerprint(),
        sampled_at=datetime.now().isoformat(timespec="seconds"),
        reply_source="模型连接", prompt_source="本轮组装",
        defect_limit=int(state.get("defect_limit", 20)),
        defect_seed=int(state.get("defect_seed", 0)),
        context_window=state.get("context_window"),
        model_retries=state.get("model_retries", 2),
        retry_ambiguous=bool(state.get("retry_ambiguous", False)),
        retry_invalid_reply=state.get("retry_invalid_reply", True) is True,
        stream=bool(state.get("stream", True)),
        disable_thinking=state.get("disable_thinking") is True,
        source_encoding=state.get("source_encoding") or "",
        v35_repair_enabled=bool(state.get("v35_repair_enabled", True)),
        v35_deterministic_repair=bool(state.get("v35_deterministic_repair", True)),
        v35_model_repair_rounds=(0 if str(state.get("model_mode") or "").lower() == "aup"
                                 else int(state.get("v35_model_repair_rounds") or 0)),
        v35_model_repair_assertion_failures=bool(state.get("v35_model_repair_assertion_failures", False)),
        v35_repair_time_budget_seconds=state.get("v35_repair_time_budget_seconds", 600),
        v35_repair_token_budget=state.get("v35_repair_token_budget", 16384),
        target_selection=state.get("target_selection"),
        target_unit=state.get("target_unit"),
        context_budget_tokens=state.get("context_budget_tokens"),
        parameter_resolution=state.get("parameter_resolution"),
    )
    if str(state.get("model_mode") or "").lower() == "aup":
        for key in utt_aup_settings.AUP_KEYS:
            settings[key] = state.get(key)
        if state.get("aup_transport"):
            settings["aup_transport"] = state["aup_transport"]
        if isinstance(state.get("aup_model_snapshot"), dict) and state.get("aup_model_snapshot"):
            settings["aup_model_snapshot"] = json.loads(json.dumps(state["aup_model_snapshot"], ensure_ascii=False))
        for meta_key in ("platform_kind", "cloud_simulated", "hardware_evidence", "cloud_billing", "aup_session_id",
                         "aup_context_limit"):
            if state.get(meta_key) is not None:
                settings[meta_key] = json.loads(json.dumps(state[meta_key], ensure_ascii=False))
        settings["aup_auto_shutdown"] = state.get("aup_transport") != "attended_session"
        settings["aup_auto_restart"] = False
        settings["stream"] = False
        settings["endpoint"] = ""
        settings["api_key_env"] = ""
    return settings


def _aup_test_dirs(state):
    dirs = state.get("test_dirs")
    if isinstance(dirs, (list, tuple)) and dirs:
        return [str(item) for item in dirs if str(item).strip()] or [state.get("test_dir") or "tests"]
    return [state.get("test_dir") or "tests"]


def _write_aup_status(output):
    try:
        status = utt_aup_status.build_from_directory(Path(output))
        runner.save_json(Path(output) / "aup_status.json", status)
        return status
    except Exception:  # noqa: BLE001 - 状态审计写入失败不掩盖主流程错误
        return {}


def _v35_output_diag(state, text, files, allowed_path, rec):
    """v3.5.0 输出完整性/重复退化/静态质量诊断（AUP 路径共享）。"""
    from utt import output_diagnostics as od
    max_new = state.get("aup_max_new_tokens") or state.get("max_tokens")
    try:
        max_new_int = int(max_new) if max_new else None
    except (TypeError, ValueError):
        max_new_int = None
    out_tokens = rec.get("output_tokens")
    try:
        out_tokens_int = int(out_tokens) if out_tokens is not None else None
    except (TypeError, ValueError):
        out_tokens_int = None
    return od.analyze_generated_reply(
        text, files=files, expected_path=allowed_path,
        project_dir=state.get("project_dir"),
        finish_reason=rec.get("finish"), truncated=bool(rec.get("truncated")),
        max_tokens=max_new_int, output_tokens=out_tokens_int)


def _v35_diag_payload(diag, *, request_id, target, raw_sha=None):
    return {
        "schema_version": diag.get("schema_version"),
        "request_id": request_id, "target": target, "reply_sha256": raw_sha or "",
        "status": diag.get("status"), "complete": diag.get("complete"),
        "truncated": diag.get("truncated"), "truncation_signals": diag.get("truncation_signals"),
        "degenerate": diag.get("degenerate"),
        "repetition": {k: diag.get("repetition", {}).get(k) for k in
                       ("degenerate", "reasons", "max_line_repeat", "duplicate_line_ratio")},
        "fences": diag.get("fences"), "unclosed_fence_recovery": diag.get("unclosed_fence_recovery"),
        "issue_codes": diag.get("issue_codes"), "issues": diag.get("issues"),
        "test_count": diag.get("test_count"), "valid_test_count": diag.get("valid_test_count"),
        "assertion_count": diag.get("assertion_count"), "syntax_ok": diag.get("syntax_ok"),
        "missing_imports": diag.get("missing_imports"),
        "parse_error": diag.get("parse_error"),
    }


def _v35_save_output_diag(output, payload):
    try:
        output = Path(output)
        from utt import output_diagnostics as od
        path = output / "output_diagnostics.json"
        prev = runner.read_json(path) if path.is_file() else {}
        if not isinstance(prev, dict) or prev.get("schema_version") != od.SCHEMA_VERSION:
            prev = {"schema_version": od.SCHEMA_VERSION, "entries": []}
        key = (payload.get("request_id") or "", payload.get("target") or "")
        prev["entries"] = [e for e in (prev.get("entries") or [])
                           if (e.get("request_id") or "", e.get("target") or "") != key]
        prev["entries"].append(payload)
        prev["latest"] = payload
        runner.save_json(path, prev)
    except Exception:  # noqa: BLE001 - 诊断落盘失败不掩盖主流程
        pass


def _v35_static_summary(diag):
    return {
        "status": ("ok" if not diag.get("issue_codes") else "issues"),
        "issue_codes": list(diag.get("issue_codes") or []),
        "missing_imports": list(diag.get("missing_imports") or []),
        "test_count": int(diag.get("test_count") or 0),
        "valid_test_count": int(diag.get("valid_test_count") or 0),
        "assertion_count": int(diag.get("assertion_count") or 0),
        "error_count": int(diag.get("error_count") or 0),
        "warning_count": int(diag.get("warning_count") or 0),
    }


def _make_repair_model_callback(state, output, settings):
    """构造有限模型修复回调（仅 local/api；AUP 单轮云端不自动二次调用模型）。"""
    from utt import model_lab

    def _callback(prompt, meta):
        usage = {}
        telemetry = {}
        round_no = int((meta or {}).get("round") or 1)
        reply_path = Path(output) / "repair" / f"model_reply_round_{round_no:02d}.txt"
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        res = model_lab.call_model(
            prompt=prompt, endpoint=str(state.get("endpoint") or ""), model=str(state.get("model") or ""),
            model_mode=str(state.get("model_mode") or "api"),
            local_protocol=state.get("local_protocol"), api_protocol=state.get("api_protocol"), api_policy=state.get("api_policy"), api_mapping=state.get("api_mapping"), api_auth=state.get("api_auth", "bearer"), api_key_env=str(state.get("api_key_env") or ""),
            api_key=str(state.get("_model_api_key") or ""),
            max_tokens=int(state.get("max_tokens") or settings.get("max_tokens") or 4096),
            temperature=float(state.get("temperature") or 0),
            ollama_json=bool(state.get("ollama_json")),
            timeout=int(state.get("api_timeout") or 900),
            stream=bool(state.get("stream", True)),
            reply_path=reply_path, usage=usage, telemetry=telemetry,
            call_log_path=Path(output) / "model_calls.json",
            phase="repair", request_label=f"repair-round-{round_no}",
            max_retries=0, retry_ambiguous=False,
            max_prompt_chars=state.get("max_prompt_chars"),
            context_window=state.get("context_window"),
            capabilities={**(state.get("model_capabilities") or state.get("capabilities") or {}),
                          "disable_thinking": state.get("disable_thinking") is True},
        )
        result_meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
        final_usage = dict(usage or result_meta.get("usage") or {})
        completion = final_usage.get("completion_tokens")
        return {
            "text": str(res.get("text") or ""),
            "usage": final_usage,
            "finish_reason": result_meta.get("finish_reason"),
            "truncated": str(result_meta.get("finish_reason") or "").lower() in {"length", "max_tokens"},
            "max_tokens": int(state.get("max_tokens") or settings.get("max_tokens") or 4096),
            "output_tokens": int(completion) if isinstance(completion, int) else None,
            "raw_path": str(reply_path),
        }

    return _callback


def _update_batch_after_execution(output, attempt):
    """本地执行完成后，把测试执行阶段写回 batch_results / aup_status，保证报告口径一致。"""
    output = Path(output)
    batch_path = output / "batch_results.json"
    if not batch_path.is_file():
        _write_aup_status(output)
        return
    try:
        batch = runner.read_json(batch_path)
        if not isinstance(batch, dict):
            batch = {}
        status = utt_aup_status.build_from_directory(output, attempt)
        test_stage = dict((status.get("stages") or {}).get("test_execution") or {})
        batch["test_execution"] = test_stage
        batch["schema_version"] = utt_aup_status.SCHEMA_VERSION
        accepted_ids = {str(r.get("request_id") or "") for r in (batch.get("requests") or [])
                        if isinstance(r, dict) and r.get("ok") is True}
        for rec in batch.get("requests") or []:
            if not isinstance(rec, dict):
                continue
            stages = rec.setdefault("stages", {})
            if str(rec.get("request_id") or "") in accepted_ids:
                stages["test_execution"] = test_stage
            else:
                stages.setdefault("test_execution", {"status": "not_applicable"})
        runner.save_json(batch_path, batch)
        _write_aup_status(output)
    except Exception:  # noqa: BLE001
        pass


def _aup_call_record(state, request, result, started_at, finished_at, raw_path, raw_sha, saved):
    usage = dict(result.usage or {})
    ok = bool(result.ok)
    extra = dict(result.extra or {})
    metadata = dict(request.metadata or {})
    target = str(metadata.get("target") or extra.get("target") or "")
    targets = list(metadata.get("targets") or extra.get("targets") or ([target] if target else []))
    batch_mode = str(metadata.get("batch_mode") or extra.get("batch_mode") or "")
    request_index = metadata.get("request_index", extra.get("request_index"))
    record = {
        "call_id": extra.get("call_id") or f"aup-{request.request_id}",
        "phase": metadata.get("phase") or "generation",
        "request_label": metadata.get("request_label") or request.request_id,
        "status": "ok" if ok else "error",
        "requested_model": state.get("model") or "",
        "response_model": state.get("model") or "",
        "endpoint": "aup://cloud-gpu",
        "endpoint_host": "aup_cloud",
        "target": target,
        "targets": targets,
        "batch_mode": batch_mode,
        "request_index": request_index,
        "prompt_sha256": metadata.get("prompt_sha256") or extra.get("prompt_sha256") or "",
        "output_sha256": extra.get("output_sha256") or "",
        "reused": bool(extra.get("reused")),
        "prompt_chars": len(request.prompt),
        "estimated_prompt_tokens": runner.estimate_tokens(request.prompt),
        "params": {"provider": "aup_cloud", "model_mode": "aup", "model": state.get("model") or "",
                   "max_tokens": request.max_tokens, "temperature": request.temperature},
        "attempt_no": 1, "total_attempts": 1,
        "attempts": [{"attempt_no": 1, "status": "ok" if ok else "error",
                      "error_kind": result.error_kind or ""}],
        "started_at": started_at, "finished_at": finished_at,
        "duration_seconds": round(result.latency_seconds or 0.0, 3),
        "error": None if ok else {"kind": result.error_kind or "aup_error",
                                  "message": result.error_message or ""},
        "error_kind": "" if ok else (result.error_kind or "aup_error"),
        "error_message": "" if ok else (result.error_message or ""),
        "recovery_status": "completed" if ok else "failed",
        "recovery_hint": extra.get("recovery_hint") or "",
        "ambiguous": bool(extra.get("ambiguous")),
        "raw_reply_path": str(raw_path) if raw_path else "",
        "raw_reply_sha256": raw_sha or "",
        "response_saved": bool(saved),
        "usage": usage,
        "telemetry": {"calls": 1, "wall_seconds": round(result.latency_seconds or 0.0, 3),
                      "attempts": 1, "provider": "aup_cloud",
                      "aup_job_id": extra.get("aup_job_id") or "",
                      "request_id": request.request_id},
        "extra": {"provider": "aup_cloud", "aup_job_id": extra.get("aup_job_id") or "",
                  "request_id": request.request_id, "target": target, "batch_mode": batch_mode,
                  "reused": bool(extra.get("reused"))},
    }
    return record


def _aup_targets(state):
    targets = []
    for item in state.get("focus_files") or []:
        text = str(item or "").strip()
        if text and text not in targets:
            targets.append(text)
    return targets


def _staged_existing_snapshot(staged):
    """返回项目快照已有文件/目录集合（casefold），用于目标文件冲突检测，绝不覆盖已有文件。"""
    import zipfile
    files: set[str] = set()
    dirs: set[str] = set()
    staged = Path(staged)
    if runner.is_snapshot_zip(staged):
        with zipfile.ZipFile(runner.long_path(staged), "r") as bundle:
            for name in bundle.namelist():
                norm = str(name).replace("\\", "/").strip("/")
                if not norm:
                    continue
                if str(name).endswith("/"):
                    dirs.add(norm.casefold())
                    continue
                key = norm.casefold()
                files.add(key)
                parts = key.split("/")
                for idx in range(1, len(parts)):
                    dirs.add("/".join(parts[:idx]))
        return files, dirs
    if staged.is_dir():
        if hasattr(runner, "_is_link_like"):
            import os as _os
            for directory, dirnames, filenames in _os.walk(staged, topdown=True, followlinks=False):
                base = Path(directory)
                keep = []
                for dirname in dirnames:
                    child = base / dirname
                    try:
                        rel = child.relative_to(staged).as_posix().casefold()
                    except ValueError:
                        continue
                    dirs.add(rel)
                    if not runner._is_link_like(child):
                        keep.append(dirname)
                dirnames[:] = keep
                for filename in filenames:
                    child = base / filename
                    try:
                        files.add(child.relative_to(staged).as_posix().casefold())
                    except ValueError:
                        continue
        else:
            for path in staged.rglob("*"):
                try:
                    rel = path.relative_to(staged).as_posix().casefold()
                except ValueError:
                    continue
                if path.is_dir():
                    dirs.add(rel)
                elif path.is_file():
                    files.add(rel)
    return files, dirs



def _parse_declared_paths(parse_meta: Any) -> list[str]:
    meta = parse_meta if isinstance(parse_meta, dict) else {}
    if "declared_paths" in meta:
        return [str(x) for x in (meta.get("declared_paths") or [])]
    return [str(x) for x in (meta.get("paths") or [])]

def _aup_existing_conflict(existing_files, existing_dirs, rel_posix):
    key = str(rel_posix).casefold()
    parts = key.split("/")
    for idx in range(1, len(parts)):
        if "/".join(parts[:idx]) in existing_files:
            return "父路径已存在同名文件，不能覆盖或改为目录"
    if key in existing_files:
        return "目标路径已存在同名文件，禁止静默覆盖"
    if key in existing_dirs:
        return "目标路径已存在同名目录"
    return ""


def _parse_aup_reply_files(reply, test_dir):
    """解析单条请求回复并校验文件路径（与 materialize_tests 同口径，但不写盘）。"""
    payload = runner.decode_model_files_reply(reply)
    if (not isinstance(payload, dict) or set(payload) != {"files"}
            or not isinstance(payload["files"], list) or not payload["files"]):
        raise runner.ModelReplyFormatError("回复必须包含非空 files 数组。")
    allowed = [runner.relative_path(item)
               for item in (test_dir if isinstance(test_dir, (list, tuple)) else [test_dir])]
    files = []
    seen: set[str] = set()
    for item in payload["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "content"}:
            raise runner.ModelReplyFormatError("每个文件须包含 path 和 content。")
        relative = runner.relative_path(item["path"])
        rel_posix = relative.as_posix()
        key = rel_posix.casefold()
        if key in seen:
            raise runner.ModelReplyFormatError(f"测试路径重复：{rel_posix}")
        seen.add(key)
        if not any(directory in relative.parents for directory in allowed):
            raise runner.ModelReplyFormatError(f"测试路径越界或不位于测试目录：{rel_posix}")
        if ".ipynb_checkpoints" in relative.parts:
            raise runner.ModelReplyFormatError(f"测试路径不允许包含 .ipynb_checkpoints：{rel_posix}")
        if not isinstance(item["content"], str) or not item["content"].strip():
            raise runner.ModelReplyFormatError(f"测试内容为空：{rel_posix}")
        files.append({"path": rel_posix, "content": item["content"]})
    keys = {f["path"].casefold(): f["path"] for f in files}
    for item in files:
        parts = item["path"].casefold().split("/")
        for idx in range(1, len(parts)):
            parent = "/".join(parts[:idx])
            if parent in keys:
                raise runner.ModelReplyFormatError(f"文件路径与目录冲突：{keys[parent]} 与 {item['path']}")
    return files


def _sum_usage(usages):
    return runner.merge_token_usage(usages or [], first_metadata=True)


def _run_aup_batches(state, plan):
    """AUP 云端单轮批量推理：仅支持手动 focus_files 的单个生成批次（不会自动规划或启动多轮收费实例）。"""
    batches = plan["batches"]
    wanted = state["planning_batches"] or list(range(1, len(batches) + 1))
    invalid = [number for number in wanted if not 1 <= number <= len(batches)]
    if invalid:
        raise SystemExit(f"planning_batches 超出计划范围 1–{len(batches)}：{invalid}")
    if not state.get("focus_files"):
        raise ConfigError("AUP 云端当前仅支持单轮批量推理：请先选择目标源码文件（focus_files）。")
    if len(set(wanted)) != 1:
        raise ConfigError("AUP 云端单轮模式当前仅支持 1 个生成批次；多批次会在单次 GPU 会话内合并为批量请求，暂不支持多次独立启动。")
    backend = state.get("aup_backend")
    if backend is None and state.get("_aup_prefetched_results") is None:
        raise ConfigError("AUP 云端模型需要平台后端提供的受控执行器（AUPCloudProvider）；命令行需通过 Web 平台或注入本地 Mock 后端运行。")
    number = wanted[0]
    utt_cancel.check_cancelled()
    targets = _aup_targets(state)
    if not targets:
        raise ConfigError("AUP 云端批量推理需要至少一个有效目标源码文件（focus_files）；空目标列表被拒绝。")
    batch_mode = utt_aup_settings.normalize_batch_mode(state.get("aup_batch_mode"))
    request_plan = utt_aup_settings.plan_batch_requests(targets, batch_mode)
    if request_plan.get("exceeds_limit"):
        raise ConfigError(
            f"AUP 独立请求数量 {request_plan['request_count']} 超过上限 {utt_aup_settings.MAX_BATCH_REQUESTS}；"
            "请减少目标源码文件，或显式选择 aup_batch_mode=merged 合并为一条请求。")
    if batch_mode == "independent":
        return _run_aup_independent_batches(state, plan, number, targets, backend)
    output, staged, selected_focus, selected_context, prompt, _ = build_batch(state, plan, number)
    if (output / "generated_files.json").exists():
        raise SystemExit(f"{output} 已生成测试；请换新实验目录或清理后重跑。")
    prompt_bytes = prompt.encode("utf-8")
    history = output / "batch_prompts"
    history.mkdir(exist_ok=True)
    label = "manual"
    digest = sha256(prompt_bytes).hexdigest()
    (history / f"{label}-{digest[:12]}.txt").write_bytes(prompt_bytes)
    (output / "prompt.txt").write_bytes(prompt_bytes)
    request_id = f"batch-{number:02d}"
    runner.save_json(output / "batch_requests.json", {
        "batch_mode": "merged", "request_count": 1, "targets": list(selected_focus),
        "requests": [{"request_id": request_id, "request_index": 1, "target": ",".join(selected_focus),
                      "targets": list(selected_focus), "batch_mode": "merged",
                      "prompt_sha256": digest, "prompt_chars": len(prompt),
                      "prompt_path": f"batch_prompts/{label}-{digest[:12]}.txt"}],
    })
    runner.update_experiment_status(output, "prompt_ready", note="第 1 批提示词已保存（AUP 云端单轮批量）")
    settings = build_settings(state, output, selected_focus, selected_context, digest, number)
    settings["aup_batch_mode"] = "merged"
    runner.save_experiment_settings(output, settings)
    runner.update_experiment_status(output, "generating", note="AUP 云端 GPU 批量推理生成测试（单轮）")
    provider = AUPCloudProvider(backend)
    request = ModelRequest(
        request_id=request_id, prompt=prompt, max_tokens=int(state["max_tokens"]),
        temperature=float(state.get("temperature") or 0),
        metadata={"phase": "generation", "request_label": label, "target": ",".join(selected_focus),
                  "targets": list(selected_focus), "batch_mode": "merged", "request_index": 1,
                  "prompt_sha256": digest},
    )
    started_at = datetime.now().isoformat(timespec="seconds")
    results = provider.generate_batch(
        [request], settings=state,
        context={"output_dir": str(output), "request_label": label, "prompt_sha256": digest,
                 "batch_mode": "merged"})
    finished_at = datetime.now().isoformat(timespec="seconds")
    if len(results) != 1 or results[0].request_id != request.request_id:
        raise ModelCallError("AUP 云端批量推理未返回与请求 ID 对应的结果。", kind="aup_result_mapping")
    result = results[0]
    usage = dict(result.usage or {})
    reply_path = output / "model_reply.txt"
    saved = False
    raw_sha = ""
    if result.text:
        reply_bytes = result.text.encode("utf-8")
        reply_path.write_bytes(reply_bytes)
        raw_sha = sha256(reply_bytes).hexdigest()
    try:
        utt_model_lab.record_call(output / "model_calls.json", _aup_call_record(
            state, request, result, started_at, finished_at, reply_path if result.text else None, raw_sha, False))
    except OSError:
        pass
    if not result.ok:
        if result.error_kind == "cancelled":
            runner.update_experiment_status(output, "cancelled", note=f"AUP 云端任务已取消：{result.error_message}")
            raise utt_cancel.CancelledError(result.error_message or "AUP 云端任务已取消。")
        exc = ModelCallError(result.error_message or "AUP 云端推理失败。", kind=result.error_kind or "aup_error")
        runner.mark_experiment_failed(output, "AUP 云端批量推理", exc)
        raise exc
    if not result.text.strip():
        exc = ModelCallError("AUP 云端模型返回空正文，未保存任何测试文件。", kind="empty_response")
        runner.mark_experiment_failed(output, "AUP 云端批量推理", exc)
        raise exc
    # v3.5.0：输出完整性 / 重复退化检查（截断或退化回复绝不进入测试文件落盘）
    merged_reply_text = result.text
    try:
        from utt import output_diagnostics as _v35_od_m
        _m_extra = dict(result.extra or {})
        # v3.5.0：合并模式回复为 JSON（换行被转义），必须先提取 files 再对真实代码文本做重复/静态诊断
        _m_files = None
        _m_parse_err = ""
        try:
            _m_parsed = runner.decode_model_files_reply_with_meta(result.text, allowed_test_dirs=state["test_dir"])
            _m_files = _m_parsed.get("files") or None
        except Exception as _m_parse_exc:  # noqa: BLE001
            _m_parse_err = str(_m_parse_exc)
        _m_diag = _v35_od_m.analyze_generated_reply(
            result.text, files=_m_files, expected_path=None, project_dir=state.get("project_dir"),
            finish_reason=_m_extra.get("finish_reason"), truncated=bool(_m_extra.get("truncated")),
            max_tokens=int(state.get("aup_max_new_tokens") or state.get("max_tokens") or 0) or None,
            output_tokens=usage.get("completion_tokens"),
            parse_error=_m_parse_err or None)
        _v35_save_output_diag(output, _v35_diag_payload(
            _m_diag, request_id=request_id, target=",".join(selected_focus), raw_sha=raw_sha))
        if _m_diag.get("truncated") or _m_diag.get("degenerate"):
            if _m_diag.get("truncated"):
                _m_code, _m_msg = "truncated_output", ("模型输出被截断，不能作为完整测试："
                                                       + "；".join((_m_diag.get("truncation_signals") or [])[:4]))
            else:
                _m_code, _m_msg = "degenerate_generation", ("模型输出检测到重复/退化生成，不能作为完整测试："
                                                             + "；".join(((_m_diag.get("repetition") or {}).get("reasons") or [])[:3]))
            _m_exc = ModelCallError(runner.redact_secrets(_m_msg)[:500], kind=_m_code)
            runner.mark_experiment_failed(output, "AUP 云端批量推理", _m_exc)
            raise _m_exc
        if (_m_diag.get("unclosed_fence_recovery") or {}).get("status") == "recoverable":
            merged_reply_text = result.text.rstrip("\n") + "\n```\n"
    except ModelCallError:
        raise
    except Exception:  # noqa: BLE001 - 诊断失败不阻断既有解析/落盘路径
        merged_reply_text = result.text
    try:
        saved_names = runner.save_model_tests(
            output, staged, merged_reply_text, state["test_dir"],
            request=None, max_prompt_chars=state["max_prompt_chars"])
    except Exception as exc:  # noqa: BLE001
        collision = getattr(exc, "code", None) == "existing_file_conflict"
        error = ModelOutputError(str(exc) if collision else f"AUP 模型返回内容无法解析为合法测试文件：{exc}",
                                 kind="existing_file_conflict" if collision else "invalid_tests",
                                 raw_path=str(reply_path))
        try:
            parse_record = runner.read_json(output / "model_reply_parse.json")
        except Exception:  # noqa: BLE001
            parse_record = {}
        is_validation = isinstance(exc, utt_model_output.ModelOutputValidationError)
        stage_key = "target_path_validation" if is_validation else "format_parse"
        stage_label = "文件重名" if collision else ("目标/路径校验" if is_validation else "格式解析")
        reason = runner.redact_secrets(str(exc))[:500]
        runner.save_json(output / "batch_results.json", {
            "schema_version": utt_aup_status.SCHEMA_VERSION,
            "batch_mode": "merged", "request_count": 1, "accepted_request_count": 0,
            "failed_request_count": 1, "conflict_count": 0, "conflicts": [],
            "partial_failure": True, "all_requests_ok": False, "accepted_files": [],
            "materialization": {"status": "not_executed", "attempted": False, "file_count": 0,
                                "files": [], "error": ""},
            "parse": {"failed_count": 1 if not is_validation else 0},
            "targets": list(selected_focus),
            "requests": [{
                "request_id": request_id, "request_index": 1, "target": ",".join(selected_focus),
                "targets": list(selected_focus), "batch_mode": "merged",
                "prompt_sha256": digest, "output_sha256": raw_sha,
                "raw_reply_path": str(reply_path), "raw_reply_sha256": raw_sha,
                "status": "rejected", "ok": False,
                "error_kind": getattr(exc, "code", "") or "invalid_tests",
                "error_message": reason, "failure_stage": stage_label,
                "rejection_reason": reason,
                "parse_status": "failed" if not is_validation else "ok",
                "parse_recovered": bool((parse_record or {}).get("recovered")),
                "parse_mode": str((parse_record or {}).get("mode") or ""),
                "parse": parse_record if isinstance(parse_record, dict) else {},
                "declaration_state": str((parse_record or {}).get("declaration_state") or "") if isinstance(parse_record, dict) else "",
                "declared_paths": _parse_declared_paths(parse_record),
                "accepted_files": [], "conflicts": [],
                "stages": {
                    "submission": {"status": "ok"},
                    "cloud_inference": {"status": "ok"},
                    "response_return": {"status": "returned"},
                    "format_parse": {"status": "ok" if is_validation else "failed",
                                     "reason": "" if is_validation else reason},
                    "target_path_validation": {"status": "failed" if is_validation else "not_executed",
                                               "reason": reason if is_validation else ""},
                    "conflict_check": {"status": "not_executed"},
                    "materialization": {"status": "not_executed"},
                },
            }],
        })
        runner.update_experiment_status(
            output, "failed", note=str(error), aup_batch_mode="merged",
            **({"failure_stage": "测试文件重名","failure_reason": str(error)} if collision else {}),
            aup_request_count=1, aup_accepted_request_count=0,
            aup_failed_request_count=1, aup_partial_failure=True,
            aup_materialized_file_count=0)
        _write_aup_status(output)
        raise error from exc
    saved = True
    try:
        utt_model_lab.record_call(output / "model_calls.json", _aup_call_record(
            state, request, result, started_at, finished_at, reply_path, raw_sha, saved))
    except OSError:
        pass
    saved_names = list(saved_names or [])
    try:
        merged_parse = runner.decode_model_files_reply_with_meta(merged_reply_text)["parse"]
    except Exception:  # noqa: BLE001
        merged_parse = {}
    merged_parse_status = ("recovered" if merged_parse.get("recovered")
                           else ("ok" if merged_parse else "not_recorded"))
    runner.save_json(output / "batch_results.json", {
        "schema_version": utt_aup_status.SCHEMA_VERSION,
        "batch_mode": "merged", "request_count": 1,
        "accepted_request_count": 1 if saved_names else 0,
        "failed_request_count": 0 if saved_names else 1, "conflict_count": 0, "conflicts": [],
        "partial_failure": not bool(saved_names),
        "all_requests_ok": bool(saved_names), "accepted_files": saved_names,
        "targets": list(selected_focus),
        "materialization": {"status": "succeeded" if saved_names else "failed",
                            "attempted": True, "file_count": len(saved_names),
                            "files": saved_names, "error": "" if saved_names else "未落盘任何文件"},
        "parse": {"ok_count": 1 if merged_parse_status == "ok" else 0,
                  "recovered_count": 1 if merged_parse_status == "recovered" else 0,
                  "failed_count": 0},
        "requests": [{
            "request_id": request_id, "request_index": 1, "target": ",".join(selected_focus),
            "targets": list(selected_focus), "batch_mode": "merged",
            "prompt_sha256": digest, "output_sha256": raw_sha,
            "status": "ok" if saved_names else "rejected", "ok": bool(saved_names),
            "error_kind": "" if saved_names else "materialization_failed",
            "error_message": "" if saved_names else "未落盘任何文件",
            "failure_stage": "" if saved_names else "测试文件落盘",
            "reused": bool((result.extra or {}).get("reused")),
            "raw_reply_path": str(reply_path), "raw_reply_sha256": raw_sha,
            "parse_status": merged_parse_status,
            "parse_recovered": bool(merged_parse.get("recovered")),
            "parse_mode": str(merged_parse.get("mode") or ""),
            "parse": merged_parse,
            "declaration_state": str(merged_parse.get("declaration_state") or ""),
            "declared_paths": _parse_declared_paths(merged_parse),
            "accepted_files": saved_names if saved_names else [], "conflicts": [],
            "stages": {
                "submission": {"status": "ok"},
                "cloud_inference": {"status": "ok"},
                "response_return": {"status": "returned"},
                "format_parse": {"status": merged_parse_status},
                "target_path_validation": {"status": "ok" if saved_names else "not_executed"},
                "conflict_check": {"status": "ok" if saved_names else "not_executed"},
                "materialization": {"status": "succeeded" if saved_names else "failed",
                                    "files": saved_names},
            },
        }],
    })
    telemetry = {"calls": 1, "wall_seconds": round(result.latency_seconds or 0.0, 3), "retry_count": 0,
                 "attempts": 1, "provider": "aup_cloud",
                 "aup_job_id": (result.extra or {}).get("aup_job_id") or "",
                 "recovery_status": "completed"}
    if usage:
        settings["token_usage"] = usage
    settings["model_telemetry"] = telemetry
    settings["aup_job_id"] = (result.extra or {}).get("aup_job_id") or ""
    settings["aup_batch_mode"] = "merged"
    settings["prompt_sha256"] = digest
    runner.save_experiment_settings(output, settings)
    runner.update_experiment_status(output, "generated", note="AUP 云端批量推理测试已生成（单轮）",
                                    aup_batch_mode="merged", aup_request_count=1,
                                    aup_accepted_request_count=1 if saved_names else 0,
                                    aup_failed_request_count=0 if saved_names else 1,
                                    aup_partial_failure=not bool(saved_names),
                                    aup_materialized_file_count=len(saved_names))
    _write_aup_status(output)
    print(f"[批 {number}] {output} · AUP 云端任务 {telemetry['aup_job_id'] or '未获取'} · token {tokens if (tokens := runner.ledger_token_total(usage)) is not None else '未获取'}")
    return output, runner.project_snapshot_path(output)


def _prefetched_aup_results(requests, manifest, prefetched):
    """把共享 GPU 会话中为当前实验成员保存的回答注入为 ModelResult 列表（严格校验，不调用云端）。

    prefetched: {local_request_id: {ok, text, error_kind, error_message, usage, latency_seconds,
                prompt_sha256, request_sha256, target, output_sha256, finish, truncated, ...}}
    - prompt_sha256 / request_sha256 / target 与本次重新准备的请求不一致 → ConfigError（拒绝应用错配回答）；
    - 原始回复文本的 SHA-256 与会话记录不一致 → ConfigError；
    - 缺失的请求生成显式失败 ModelResult（不会被静默当作成功或按位置错配）。
    """
    import hashlib
    from utt.model_providers import ModelResult  # noqa: WPS433
    from utt.gpu_session import request_row_sha256  # noqa: WPS433
    mapped = prefetched if isinstance(prefetched, dict) else {}
    results = []
    for req, meta in zip(requests, manifest):
        rid = req.request_id
        target = str(meta.get("target") or "")
        expected_prompt_sha = str(meta.get("prompt_sha256") or "")
        expected_request_sha = request_row_sha256(req.prompt, int(req.max_tokens))
        entry = mapped.get(rid)
        base_extra = {
            "target": target, "targets": [target],
            "prompt_sha256": expected_prompt_sha, "request_index": meta.get("request_index"),
            "batch_mode": "independent",
        }
        if not isinstance(entry, dict):
            results.append(ModelResult(
                request_id=rid, ok=False, error_kind="session_result_missing",
                error_message=f"共享 GPU 会话未返回请求 {rid} 的结果（可能失败、超时或达到截止时间）。",
                usage={}, latency_seconds=0.0,
                extra={**base_extra, "shared_session": True,
                       "gpu_session_id": str(mapped.get("__session_id__") or ""),
                       "recovery_hint": "已成功请求的结果保留；缺失请求不会自动重新启动收费实例，请查看会话记录。"}))
            continue
        if str(entry.get("prompt_sha256") or "") != expected_prompt_sha:
            raise ConfigError(
                f"共享会话回答的 prompt_sha256 与当前准备请求不一致（{rid}）；拒绝应用可能错配/过期的模型回答。")
        if str(entry.get("request_sha256") or "") != expected_request_sha:
            raise ConfigError(
                f"共享会话回答的 request_sha256 与当前准备请求不一致（{rid}）；拒绝应用可能被篡改或错配的模型回答。")
        if str(entry.get("target") or target) != target:
            raise ConfigError(
                f"共享会话回答的目标归属不一致（{rid}: 期望 {target}，实际 {entry.get('target')}）；拒绝应用。")
        text = str(entry.get("text") or "")
        text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        recorded_sha = str(entry.get("output_sha256") or entry.get("raw_reply_sha256") or "")
        if recorded_sha and recorded_sha != text_sha:
            raise ConfigError(
                f"共享会话回答的原始回复哈希不一致（{rid}）；回答可能被篡改，拒绝应用。")
        usage = dict(entry.get("usage") or {})
        results.append(ModelResult(
            request_id=rid, ok=bool(entry.get("ok")), text=text,
            error_kind=str(entry.get("error_kind") or ""),
            error_message=str(entry.get("error_message") or ""),
            usage=usage,
            latency_seconds=entry.get("latency_seconds"),
            extra={**base_extra,
                   "call_id": str(entry.get("call_id") or f"aup-session-{rid}"),
                   "aup_job_id": str(entry.get("aup_job_id") or ""),
                   "gpu_session_id": str(entry.get("gpu_session_id") or ""),
                   "request_uid": str(entry.get("request_uid") or ""),
                   "shared_session": bool(entry.get("shared_session", True)),
                   "session_status": str(entry.get("session_status") or ""),
                   "reused": bool(entry.get("reused", False)),
                   "finish_reason": entry.get("finish"),
                   "truncated": bool(entry.get("truncated", False)),
                   "output_sha256": text_sha if text else "",
                   "recovery_hint": str(entry.get("recovery_hint") or "")}))
    return results


def inspect_aup_target_prompt(state, staged, records, targets, target, allowed_paths, selected_context):
    """The same isolated request contract for preview, estimation and execution."""
    allowed_path = allowed_paths[target]
    # An independent request is bound to one path. Stop before inference if occupied.
    try:
        runner.verify_new_path(allowed_path, *_staged_existing_snapshot(staged))
    except utt_model_output.ModelOutputValidationError:
        return "", [], "", "", f"独立请求的固定测试路径已占用：{allowed_path}。请更换测试目录后预检。"
    relations = []
    for clue in records.get(target, {}).get("relations", [])[:24]:
        relations.append(f"{target}:{clue['line']} {clue.get('owner', '')} {clue['kind']} "
                         f"{clue['expr']} → {clue['candidate_files']}")
    other_targets = [t for t in targets if t != target]
    scoped_requirements = utt_model_output.scope_text_for_target(
        state.get("requirements") or "", target, other_targets, allowed_paths, allowed_path)
    scoped_guidance = utt_model_output.scope_text_for_target(
        state.get("guidance") or "", target, other_targets, allowed_paths, allowed_path)
    raw_tunit = state.get("target_unit") if isinstance(state.get("target_unit"), dict) else None
    scoped_tunit = None
    if raw_tunit is not None:
        if len(targets) == 1 or str(raw_tunit.get("target") or "") == target:
            scoped_tunit = dict(raw_tunit)
        else:
            scoped_tunit = {
                "target_kind": "file",
                "target": target,
                "symbol": "",
                "budget_tokens": state.get("context_budget_tokens") or raw_tunit.get("budget_tokens"),
            }
    prompt = runner.build_prompt(
        staged, [target], scoped_requirements, state["framework"], state["test_dir"],
        scoped_guidance, state["max_prompt_chars"], context_files=selected_context,
        relations="\n".join(relations), requirements_mode=state["requirements_mode"],
        allowed_output_path=allowed_path,
        target_unit=scoped_tunit,
        max_output_tokens=state.get("aup_max_new_tokens") or state.get("max_tokens"),
        context_budget_tokens=state.get("context_budget_tokens"))
    # 最终目标隔离守卫：任何其他目标/其他允许输出路径残留都在调用云端前拒绝
    leaks = utt_model_output.prompt_forbidden_leaks(
        prompt, target, other_targets, allowed_paths)
    for other in other_targets:
        other_path = allowed_paths.get(other, "")
        for needle in (other, other_path):
            if needle and needle.casefold() in prompt.casefold() and needle not in leaks:
                leaks.append(needle)
    isolation_error = ""
    if leaks:
        isolation_error = (f"独立请求提示词目标隔离校验失败：目标 {target} 的提示词仍包含其他目标信息："
                           + "、".join(sorted(set(leaks))[:5]))
    return prompt, other_targets, scoped_requirements, scoped_guidance, isolation_error


def build_aup_target_prompt(state, staged, records, targets, target, allowed_paths, selected_context):
    """An isolated prompt may be used for execution only after all checks pass."""
    prompt, others, requirements, guidance, error = inspect_aup_target_prompt(
        state, staged, records, targets, target, allowed_paths, selected_context)
    if error:
        raise ConfigError(error)
    return prompt, others, requirements, guidance


def _run_aup_independent_batches(state, plan, number, targets, backend):
    """按目标源码文件生成多条独立请求，带目标隔离/平台允许输出路径/事务冲突保护。"""
    output = Path(state["output"])
    staged = state["staged"]
    if (output / "generated_files.json").exists():
        raise SystemExit(f"{output} 已生成测试；请换新实验目录或清理后重跑。")
    test_dirs = _aup_test_dirs(state)
    primary_test_dir = test_dirs[0] if len(test_dirs) == 1 else test_dirs
    request_plan = utt_aup_settings.plan_batch_requests(
        targets, "independent", test_dir=primary_test_dir, framework=state.get("framework") or "")
    allowed_paths = {str(r["target"]): str(r["allowed_output_path"]) for r in request_plan["requests"]}
    records = state.get("inventory", {}).get("files", {})
    target_set = set(targets)
    history = output / "batch_prompts"
    contexts_dir = output / "batch_contexts"
    replies_dir = output / "batch_replies"
    history.mkdir(exist_ok=True)
    contexts_dir.mkdir(exist_ok=True)
    replies_dir.mkdir(exist_ok=True)
    requests = []
    manifest = []
    combined_context_selection = []
    for entry in request_plan["requests"]:
        utt_cancel.check_cancelled()
        rid = str(entry["request_id"])
        target = str(entry["target"])
        index = int(entry["request_index"])
        allowed_path = str(entry["allowed_output_path"])
        if target not in records:
            raise ConfigError(f"目标源码文件不在项目扫描结果中：{target}")
        dependency_paths = runner.select_context(records, [target], state["context_depth"])
        selected_context = list(dict.fromkeys(
            path for path in (dependency_paths if state["context_files"] is None else state["context_files"])
            if path not in target_set and path != target))
        context_selection = {"mode": "自动" if state["context_files"] is None else "手动",
                             "files": [{"file": p, "candidate_path": dependency_paths.get(p)}
                                       for p in selected_context]}
        runner.save_json(contexts_dir / f"{rid}.json", context_selection)
        combined_context_selection.append({"request_id": rid, "target": target, **context_selection})
        prompt, other_targets, scoped_requirements, scoped_guidance = build_aup_target_prompt(
            state, staged, records, targets, target, allowed_paths, selected_context)
        prompt_bytes = prompt.encode("utf-8")
        digest = sha256(prompt_bytes).hexdigest()
        prompt_file = history / f"{rid}-{digest[:12]}.txt"
        prompt_file.write_bytes(prompt_bytes)
        manifest.append({
            "request_id": rid, "request_index": index, "target": target, "targets": [target],
            "batch_mode": "independent", "allowed_output_path": allowed_path,
            "platform_allowed_path": allowed_path,
            "excluded_targets": other_targets,
            "prompt_protocol": "single_target_v333",
            "prompt_isolation": {
                "checked": True, "no_other_targets": True,
                "no_other_output_paths": True, "forbidden_leaks": [],
                "scoped_requirements_chars": len(scoped_requirements),
                "scoped_guidance_chars": len(scoped_guidance),
            },
            "prompt_sha256": digest, "prompt_chars": len(prompt),
            "prompt_path": f"batch_prompts/{prompt_file.name}", "context_files": selected_context,
        })
        requests.append(ModelRequest(
            request_id=rid, prompt=prompt, max_tokens=int(state["max_tokens"]),
            temperature=float(state.get("temperature") or 0),
            metadata={"phase": "generation", "request_label": rid, "target": target,
                      "targets": [target], "batch_mode": "independent", "request_index": index,
                      "allowed_output_path": allowed_path, "prompt_sha256": digest}))
    if len(requests) == 1:
        prompt_bundle = requests[0].prompt.encode("utf-8")
    else:
        sections = []
        for meta, req in zip(manifest, requests):
            sections.append(
                f"===== AUP 独立请求 {meta['request_id']} · 目标 {meta['target']} · "
                f"允许输出 {meta['allowed_output_path']} · prompt_sha256={meta['prompt_sha256']} =====\n"
                f"{req.prompt}\n")
        prompt_bundle = "\n".join(sections).encode("utf-8")
    (output / "prompt.txt").write_bytes(prompt_bundle)
    prompt_txt_digest = sha256(prompt_bundle).hexdigest()
    runner.save_json(output / "context_selection.json", {
        "batch_mode": "independent", "mode": "按目标独立请求", "requests": combined_context_selection})
    runner.save_json(output / "batch_requests.json", {
        "schema_version": utt_aup_status.SCHEMA_VERSION,
        "batch_mode": "independent", "request_count": len(requests), "targets": targets,
        "allowed_output_paths": allowed_paths,
        "requests": manifest})
    manifest_core = {"batch_mode": "independent", "targets": targets,
                     "requests": [{"request_id": m["request_id"], "target": m["target"],
                                   "allowed_output_path": m["allowed_output_path"],
                                   "prompt_sha256": m["prompt_sha256"]} for m in manifest]}
    batch_digest = sha256(json.dumps(manifest_core, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    runner.update_experiment_status(
        output, "prompt_ready", note=f"AUP 云端第 {number} 批提示词已保存（{len(requests)} 条独立请求，单轮）")
    settings = build_settings(state, output, list(targets), [], prompt_txt_digest, number)
    settings["context_files"] = state.get("context_files")
    settings["aup_batch_mode"] = "independent"
    settings["aup_batch_targets"] = list(targets)
    settings["aup_batch_allowed_output_paths"] = allowed_paths
    settings["aup_batch_manifest_sha256"] = batch_digest
    runner.save_experiment_settings(output, settings)
    runner.update_experiment_status(
        output, "generating", note=f"AUP 云端 GPU 批量推理生成测试（{len(requests)} 条独立请求，单轮）")
    provider = AUPCloudProvider(backend)
    started_at = datetime.now().isoformat(timespec="seconds")
    prefetched = state.get("_aup_prefetched_results")
    if prefetched is not None:
        # v3.5.4：共享 GPU 会话成员完成阶段——使用会话已保存的独立请求回答，不再次调用/启动云端；
        # 严格核对 prompt_sha256 / request_sha256 / target / 原始回复哈希，任何不一致 fail-closed。
        results_raw = _prefetched_aup_results(requests, manifest, prefetched)
    else:
        results_raw = provider.generate_batch(
            requests, settings=state,
            context={"output_dir": str(output), "batch_mode": "independent", "targets": list(targets),
                     "allowed_output_paths": allowed_paths})
    finished_at = datetime.now().isoformat(timespec="seconds")

    expected_ids = [r.request_id for r in requests]
    expected_set = set(expected_ids)
    by_id: dict[str, object] = {}
    duplicate_ids: set[str] = set()
    unknown_ids: list[str] = []
    for item in results_raw or []:
        rid = str(getattr(item, "request_id", "") or "")
        if rid in expected_set:
            if rid in by_id:
                duplicate_ids.add(rid)
            else:
                by_id[rid] = item
        elif rid:
            unknown_ids.append(rid)
    from utt.model_providers import ModelResult  # noqa: WPS433

    existing_files, existing_dirs = _staged_existing_snapshot(staged)
    accepted_files: list[dict[str, Any]] = []
    accepted_by_key: dict[str, str] = {}
    conflict_records: list[dict[str, Any]] = []
    result_records: list[dict[str, Any]] = []
    call_items: list[tuple[Any, Any, Path | None, str, bool]] = []
    validated_request_count = 0
    failed_request_count = 0
    any_cancelled = False
    parse_ok_count = 0
    parse_recovered_count = 0
    parse_failed_count = 0

    def cross_conflict(rel_path: str) -> tuple[str, str]:
        key = rel_path.casefold()
        parts = key.split("/")
        if key in accepted_by_key:
            return accepted_by_key[key], "多个请求生成同一文件路径：先到请求拥有，后到请求不覆盖"
        for idx in range(1, len(parts)):
            parent = "/".join(parts[:idx])
            if parent in accepted_by_key:
                return accepted_by_key[parent], "与先前请求已接受的路径构成文件/目录冲突（先到请求拥有，后者不覆盖）"
        prefix = key + "/"
        for existing_key, owner in accepted_by_key.items():
            if existing_key.startswith(prefix):
                return owner, "与先前请求已接受的子路径构成目录/文件冲突（先到请求拥有，后者不覆盖）"
        return "", ""

    for req, meta in zip(requests, manifest):
        rid = req.request_id
        target = meta["target"]
        allowed_path = meta["allowed_output_path"]
        other_allowed_paths = {allowed_paths[t]: t for t in targets if t != target}
        other_allowed_keys = {p.casefold(): t for p, t in other_allowed_paths.items()}
        result = by_id.get(rid)
        if rid in duplicate_ids:
            result = ModelResult(
                request_id=rid, ok=False, error_kind="result_mapping_conflict",
                error_message="批处理结果中同一请求 ID 出现重复记录，未采用任何一条。",
                extra={"target": target, "prompt_sha256": meta["prompt_sha256"]})
        elif result is None:
            result = ModelResult(
                request_id=rid, ok=False, error_kind="result_missing",
                error_message=f"批处理结果中缺少请求 {rid} 的记录；不会按位置错配到其他请求。",
                extra={"target": target, "prompt_sha256": meta["prompt_sha256"]})
        extra = dict(getattr(result, "extra", None) or {})
        rec: dict[str, Any] = {
            "request_id": rid, "request_index": meta["request_index"], "target": target,
            "targets": [target], "batch_mode": "independent",
            "allowed_output_path": allowed_path, "platform_allowed_path": allowed_path,
            "prompt_sha256": meta["prompt_sha256"], "prompt_path": meta["prompt_path"],
            "raw_reply_path": "", "raw_reply_sha256": "", "output_sha256": "",
            "status": "not_evaluated", "ok": False, "error_kind": "", "error_message": "",
            "failure_stage": "", "rejection_reason": "",
            "recovery_hint": str(extra.get("recovery_hint") or ""),
            "reused": bool(extra.get("reused")),
            "call_id": str(extra.get("call_id") or ""),
            "aup_job_id": str(extra.get("aup_job_id") or ""),
            "input_tokens": None, "output_tokens": None, "total_tokens": None,
            "seconds": None, "tokens_per_second": None, "finish": None, "truncated": False,
            "accepted_files": [], "conflicts": [], "declared_paths": [],
            "parse_status": "not_executed", "parse_recovered": False, "parse_mode": "",
            "repair_actions": [], "parse_error": "", "parse": {},
            "stages": {
                "submission": {"status": "ok"},
                "cloud_inference": {"status": "not_recorded"},
                "response_return": {"status": "not_executed"},
                "format_parse": {"status": "not_executed"},
                "target_path_validation": {"status": "not_executed"},
                "conflict_check": {"status": "not_executed"},
                "materialization": {"status": "not_executed"},
                "output_completeness": {"status": "not_executed"},
                "static_validation": {"status": "not_executed"},
            },
        }
        if extra.get("gpu_session_id") or extra.get("shared_session"):
            rec["gpu_session_id"] = str(extra.get("gpu_session_id") or "")
            rec["request_uid"] = str(extra.get("request_uid") or "")
            rec["shared_session"] = bool(extra.get("shared_session"))
            rec["session_status"] = str(extra.get("session_status") or "")
        usage = dict(getattr(result, "usage", None) or {})
        rec["input_tokens"] = usage.get("prompt_tokens")
        rec["output_tokens"] = usage.get("completion_tokens")
        rec["total_tokens"] = runner.ledger_token_total(usage)
        rec["seconds"] = usage.get("seconds") if usage.get("seconds") is not None else getattr(result, "latency_seconds", None)
        rec["tokens_per_second"] = usage.get("tokens_per_second")
        rec["finish"] = extra.get("finish_reason")
        rec["truncated"] = bool(extra.get("truncated"))
        raw_path: Path | None = None
        raw_sha = ""
        text = str(getattr(result, "text", "") or "")
        if text:
            raw_path = replies_dir / f"{rid}.txt"
            raw_path.write_bytes(text.encode("utf-8"))
            raw_sha = sha256(text.encode("utf-8")).hexdigest()
            rec["raw_reply_path"] = str(raw_path)
            rec["raw_reply_sha256"] = raw_sha
            rec["output_sha256"] = raw_sha
        if not result.ok:
            kind = str(getattr(result, "error_kind", "") or "aup_error")
            message = runner.redact_secrets(str(getattr(result, "error_message", "") or "AUP 云端推理失败。"))[:500]
            cancelled = kind == "cancelled"
            if cancelled:
                any_cancelled = True
            rec.update({
                "status": "cancelled" if cancelled else "error",
                "ok": False, "error_kind": kind, "error_message": message,
                "failure_stage": "云端推理",
                "rejection_reason": message,
                "recovery_hint": str(extra.get("recovery_hint") or "") or rec["recovery_hint"],
            })
            rec["stages"]["cloud_inference"] = {"status": "cancelled" if cancelled else "failed",
                                                "error_kind": kind, "reason": message}
            rec["stages"]["response_return"] = {"status": "not_returned"}
            for key in ("format_parse", "target_path_validation", "conflict_check", "materialization"):
                rec["stages"][key] = {"status": "not_executed"}
            failed_request_count += 1
            call_items.append((req, result, raw_path, raw_sha, False))
            result_records.append(rec)
            continue

        rec["stages"]["cloud_inference"] = {"status": "ok"}
        if not text.strip():
            message = "AUP 云端模型返回空正文，未保存该请求的测试文件。"
            rec.update({
                "status": "empty_response", "ok": False, "error_kind": "empty_response",
                "error_message": message, "failure_stage": "回复返回",
                "rejection_reason": message,
            })
            rec["stages"]["response_return"] = {"status": "empty"}
            failed_request_count += 1
            call_items.append((req, result, raw_path, raw_sha, False))
            result_records.append(rec)
            continue
        rec["stages"]["response_return"] = {"status": "returned", "raw_reply_sha256": raw_sha}
        # v3.5.0：Markdown 围栏完整性预检。仅当“单个围栏未闭合但内容语法完整且无长度截断信号”时确定性补全
        # 结尾围栏后再解析（原始回复保持原样保存）；截断/重复退化回复绝不直接认定为完整测试。
        parse_text = text
        _fence_recovery = None
        try:
            from utt import output_diagnostics as _v35_od
            _fences = _v35_od.detect_markdown_fences(text)
            if _fences.get("unclosed"):
                _pre_diag = _v35_od.analyze_generated_reply(
                    text, expected_path=allowed_path, project_dir=state.get("project_dir"),
                    finish_reason=rec.get("finish"), truncated=bool(rec.get("truncated")),
                    max_tokens=int(state.get("aup_max_new_tokens") or state.get("max_tokens") or 0) or None,
                    output_tokens=rec.get("output_tokens"))
                _recov = _pre_diag.get("unclosed_fence_recovery") or {}
                if _recov.get("status") == "recoverable" and not _pre_diag.get("truncated"):
                    parse_text = text.rstrip("\n") + "\n```\n"
                    _fence_recovery = {"status": "recovered", "action": "close_unclosed_fence",
                                       "reason": _recov.get("reason"),
                                       "original_reply_preserved": True}
                    rec["fence_recovery"] = _fence_recovery
        except Exception:  # noqa: BLE001 - 诊断失败不阻断既有解析路径
            parse_text = text
        try:
            parsed = runner.decode_model_files_reply_with_meta(
                parse_text, expected_path=allowed_path, allowed_test_dirs=test_dirs)
        except utt_model_output.ModelOutputParseError as parse_err:
            parse_meta = dict(getattr(parse_err, "parse_record", None) or {})
            message = runner.redact_secrets(str(parse_err))[:500]
            parse_failed_count += 1
            rec.update({
                "status": "rejected", "ok": False, "error_kind": str(getattr(parse_err, "code", "") or "invalid_tests"),
                "error_message": message, "parse_status": "failed", "parse_error": message,
                "parse_mode": str(parse_meta.get("mode") or ""),
                "parse": parse_meta,
                "repair_actions": list(parse_meta.get("repairs") or []),
                "declaration_state": str(parse_meta.get("declaration_state") or ""),
                "declared_paths": _parse_declared_paths(parse_meta),
                "failure_stage": "格式解析", "rejection_reason": message,
            })
            rec["stages"]["format_parse"] = {
                "status": "failed", "error_code": rec["error_kind"], "reason": message,
                "mode": rec["parse_mode"], "candidate_count": parse_meta.get("candidate_count", 0),
                "declaration_state": rec["declaration_state"],
            }
            failed_request_count += 1
            call_items.append((req, result, raw_path, raw_sha, False))
            result_records.append(rec)
            continue

        parsed_files = parsed["files"]
        parse_meta = dict(parsed["parse"])
        parse_recovered = bool(parse_meta.get("recovered"))
        if parse_recovered:
            parse_recovered_count += 1
        else:
            parse_ok_count += 1
        rec.update({
            "parse_status": "recovered" if parse_recovered else "ok",
            "parse_recovered": parse_recovered,
            "parse_mode": str(parse_meta.get("mode") or ""),
            "repair_actions": list(parse_meta.get("repairs") or []),
            "parse": parse_meta,
            "declaration_state": str(parse_meta.get("declaration_state") or ""),
            "declared_paths": [str(f.get("path") or "") for f in parsed_files if isinstance(f, dict)],
        })
        rec["stages"]["format_parse"] = {
            "status": "recovered" if parse_recovered else "ok",
            "mode": rec["parse_mode"], "recovered": parse_recovered,
            "repairs": rec["repair_actions"], "candidate_count": parse_meta.get("candidate_count", 0),
        }
        # v3.5.0：输出完整性 / 重复退化 / 静态质量诊断（截断/退化回复拒绝进入落盘）
        _diag = _v35_output_diag(state, text, parsed_files, allowed_path, rec)
        _diag_payload = _v35_diag_payload(_diag, request_id=rid, target=target, raw_sha=raw_sha)
        if _fence_recovery:
            _diag_payload["fence_recovery"] = _fence_recovery
        _v35_save_output_diag(output, _diag_payload)
        rec["output_completeness"] = {
            "status": _diag.get("status"), "complete": _diag.get("complete"),
            "truncated": _diag.get("truncated"), "truncation_signals": _diag.get("truncation_signals"),
            "degenerate": _diag.get("degenerate"),
            "repetition_reasons": (_diag.get("repetition") or {}).get("reasons") or [],
            "fence_unclosed": (_diag.get("fences") or {}).get("unclosed"),
            "fence_recovery": _fence_recovery,
        }
        rec["static_validation"] = _v35_static_summary(_diag)
        rec["stages"]["output_completeness"] = {
            "status": "failed" if (_diag.get("truncated") or _diag.get("degenerate") or _diag.get("empty")) else "ok",
            "result_status": _diag.get("status"), "complete": _diag.get("complete"),
            "issue_codes": [c for c in (_diag.get("issue_codes") or [])
                            if c in {"truncated_output", "repetitive_degeneration",
                                     "unclosed_markdown_fence", "empty_output"}],
        }
        rec["stages"]["static_validation"] = {
            "status": rec["static_validation"]["status"],
            "issue_codes": rec["static_validation"]["issue_codes"],
            "valid_test_count": rec["static_validation"]["valid_test_count"],
        }
        if _diag.get("truncated") or _diag.get("degenerate") or _diag.get("empty"):
            _code = ("truncated_output" if _diag.get("truncated") else
                     "degenerate_generation" if _diag.get("degenerate") else "empty_output")
            if _code == "truncated_output":
                _msg = "模型输出被截断，不能作为完整测试：" + "；".join((_diag.get("truncation_signals") or [])[:4])
            elif _code == "degenerate_generation":
                _msg = ("模型输出检测到重复/退化生成，不能作为完整测试："
                        + "；".join(((_diag.get("repetition") or {}).get("reasons") or [])[:3]))
            else:
                _msg = "模型输出为空，不能作为测试。"
            _msg = runner.redact_secrets(_msg)[:500]
            rec.update({
                "status": "rejected", "ok": False, "error_kind": _code, "error_message": _msg,
                "failure_stage": "输出完整性检查", "rejection_reason": _msg,
            })
            rec["stages"]["target_path_validation"] = {"status": "not_executed"}
            rec["stages"]["conflict_check"] = {"status": "not_executed"}
            rec["stages"]["materialization"] = {"status": "not_executed"}
            failed_request_count += 1
            call_items.append((req, result, raw_path, raw_sha, False))
            result_records.append(rec)
            continue
        # 先做跨请求/已有文件冲突预检，保留明确冲突记录（不静默丢弃或改写归属）
        pre_conflicts: list[dict[str, Any]] = []
        for raw_rel in rec["declared_paths"]:
            try:
                rel_check = utt_model_output.validate_test_path(raw_rel, test_dirs)
            except utt_model_output.ModelOutputValidationError:
                continue
            existing_reason = _aup_existing_conflict(existing_files, existing_dirs, rel_check)
            if existing_reason:
                pre_conflicts.append({
                    "request_id": rid, "target": target, "path": rel_check, "file": rel_check,
                    "reason": existing_reason, "kind": "existing_file", "winner_request_id": ""})
                continue
            owner, conflict_reason = cross_conflict(rel_check)
            if owner or conflict_reason:
                pre_conflicts.append({
                    "request_id": rid, "target": target, "path": rel_check, "file": rel_check,
                    "reason": conflict_reason, "kind": "cross_request", "winner_request_id": owner})
            elif rel_check.casefold() in other_allowed_keys and rel_check.casefold() != allowed_path.casefold():
                pre_conflicts.append({
                    "request_id": rid, "target": target, "path": rel_check, "file": rel_check,
                    "reason": f"跨目标输出路径：{rel_check} 属于 {other_allowed_keys[rel_check.casefold()]}，拒绝且不覆盖",
                    "kind": "cross_target", "winner_request_id": ""})
        validated_files: list[dict[str, Any]] = []
        validation_error: utt_model_output.ModelOutputValidationError | None = None
        try:
            validated_files = utt_model_output.validate_files_for_target(
                parsed_files, test_dirs=test_dirs, expected_path=allowed_path, target=target,
                existing_files=existing_files, existing_dirs=existing_dirs,
                other_allowed_paths=other_allowed_paths, strict_expected=True,
                allow_legacy_path_stem=False)
        except utt_model_output.ModelOutputValidationError as val_err:
            validation_error = val_err
        if validation_error is not None or pre_conflicts:
            if pre_conflicts:
                rec["conflicts"] = pre_conflicts
                conflict_records.extend(pre_conflicts)
            if validation_error is not None:
                val_code = validation_error.code
                val_reason = str(validation_error)
            elif any(c.get("kind") == "existing_file" for c in pre_conflicts):
                val_code = "existing_file_conflict"
                val_reason = "目标与已有项目文件/目录冲突，禁止静默覆盖"
            else:
                val_code = "file_conflict"
                val_reason = "跨请求/跨目标路径冲突，先到或已有文件优先，不覆盖"
            reasons = [val_reason] + [str(c.get("reason") or "") for c in pre_conflicts if c.get("reason")]
            message = runner.redact_secrets("；".join(dict.fromkeys(x for x in reasons if x)))[:500]
            existing_primary = val_code == "existing_file_conflict" and not any(
                c.get("kind") == "cross_request" for c in pre_conflicts)
            tv_status = "not_executed" if existing_primary and validation_error is not None else "failed"
            rec["stages"]["target_path_validation"] = {
                "status": tv_status, "error_code": val_code if tv_status == "failed" else "",
                "reason": message if tv_status == "failed" else "已有文件冲突优先拒绝",
                "expected_path": allowed_path,
            }
            rec["stages"]["conflict_check"] = {
                "status": "failed",
                "conflict_count": len(pre_conflicts),
                "reason": message,
            }
            rec["stages"]["materialization"] = {"status": "not_executed"}
            rejected_status = ("rejected" if pre_conflicts == [] and val_code == "unexpected_output_path"
                               else "conflict")
            rec.update({
                "status": rejected_status, "ok": False, "error_kind": val_code, "error_message": message,
                "failure_stage": "文件冲突检查" if existing_primary else "目标/路径校验",
                "rejection_reason": message,
            })
            failed_request_count += 1
            call_items.append((req, result, raw_path, raw_sha, False))
            result_records.append(rec)
            continue

        item = validated_files[0]
        rel = item["path"]
        rec["stages"]["target_path_validation"] = {"status": "ok", "expected_path": allowed_path,
                                                    "used_path": rel,
                                                    "path_source": item.get("path_source") or ""}
        rec["stages"]["conflict_check"] = {"status": "ok", "conflict_count": 0}
        rec["stages"]["materialization"] = {"status": "pending_commit", "files": [rel]}
        rec.update({
            "status": "ok", "ok": True, "error_kind": "", "error_message": "",
            "accepted_files": [rel], "used_output_path": rel,
            "path_source": item.get("path_source") or "",
        })
        if item.get("path_source") == "legacy_model_declared_validated" and rel != allowed_path:
            rec["path_compat_warning"] = (
                f"旧版合法 JSON files 协议兼容：模型声明路径 {rel} 通过单文件/目标/冲突校验（平台允许路径 {allowed_path}）")
        accepted_files.append({"path": rel, "content": item["content"], "request_id": rid,
                               "target": target, "path_source": item.get("path_source") or ""})
        accepted_by_key[rel.casefold()] = rid
        validated_request_count += 1
        call_items.append((req, result, raw_path, raw_sha, True))
        result_records.append(rec)

    cancel_requested = False
    try:
        utt_cancel.check_cancelled()
    except utt_cancel.CancelledError:
        cancel_requested = True
    cancelled_overall = bool(any_cancelled or cancel_requested)
    job_id = next((r.get("aup_job_id") for r in result_records if r.get("aup_job_id")), "") or (
        str(getattr(backend, "aup_job_id", "") or ""))
    usage_total = _sum_usage([getattr(item[1], "usage", None) for item in call_items if item[1].ok])

    # 初版批次记录（即使后续落盘失败也必须保留解析/校验/冲突/拒绝原因）
    batch_record: dict[str, Any] = {
        "schema_version": utt_aup_status.SCHEMA_VERSION,
        "batch_mode": "independent", "request_count": len(requests),
        "validated_request_count": validated_request_count,
        "accepted_request_count": validated_request_count,
        "failed_request_count": len(requests) - validated_request_count,
        "conflict_count": len(conflict_records), "conflicts": conflict_records,
        "partial_failure": bool(failed_request_count > 0 or conflict_records),
        "all_requests_ok": bool(not failed_request_count and not conflict_records and not cancelled_overall),
        "accepted_files": [], "targets": list(targets),
        "allowed_output_paths": allowed_paths,
        "unknown_result_ids": sorted(set(unknown_ids)),
        "duplicate_result_ids": sorted(duplicate_ids),
        "aup_job_id": job_id,
        "parse": {"ok_count": parse_ok_count, "recovered_count": parse_recovered_count,
                   "failed_count": parse_failed_count},
        "materialization": {"status": "not_executed", "attempted": False,
                             "file_count": 0, "files": [], "error": ""},
        "requests": result_records,
    }
    runner.save_json(output / "batch_results.json", batch_record)

    planned_names = [str(item["path"]) for item in accepted_files]
    saved_names: list[str] = []
    save_error: Exception | None = None
    save_attempted = bool(accepted_files)
    saved_ok = False
    integrity_complete = False
    materialization: dict[str, Any] = {
        "status": "not_executed", "attempted": False, "file_count": 0, "files": [], "error": "",
        "planned_files": list(planned_names), "available_generated_files": [],
        "available_generated_file_count": 0, "available_reviewed_files": [],
        "available_reviewed_file_count": 0, "written_file_count": 0,
        "reused_generated_file_count": 0, "generated_tests_complete": None,
        "reviewed_tests_complete": None, "reviewed_tests_missing": False,
        "missing_generated_files": [], "missing_reviewed_files": [],
        "reviewed_modified_files": [], "integrity_state": "not_executed",
        "idempotent_reuse": False, "recovery_hint": "",
    }
    if save_attempted:
        combined_reply = json.dumps(
            {"files": [{"path": item["path"], "content": item["content"]} for item in accepted_files]},
            ensure_ascii=False)
        try:
            result_save = runner.save_tests_idempotent(
                output, staged, combined_reply, state["test_dir"],
                allowed_paths=list(allowed_paths.values()))
            result_state = str(result_save.get("state") or "")
            if "available_generated_files" in result_save:
                saved_names = list(result_save.get("available_generated_files") or [])
            else:  # 兼容旧返回结构（仅 names）
                saved_names = list(result_save.get("names") or [])
            explicit_integrity = result_save.get("integrity_state")
            if explicit_integrity is not None:
                integrity_complete = str(explicit_integrity) == "complete"
            else:
                integrity_complete = (result_state in {"created", "complete"}
                                      and not bool(result_save.get("incomplete")))
            available_reviewed = list(
                result_save.get("available_reviewed_files")
                if "available_reviewed_files" in result_save else saved_names)
            missing_generated = list(result_save.get("missing_generated_files") or [])
            missing_reviewed = list(result_save.get("missing_reviewed_files") or [])
            reviewed_modified = list(result_save.get("reviewed_modified_files") or [])
            generated_complete = bool(result_save.get(
                "generated_files_complete",
                not missing_generated and result_state in {"created", "complete", ""}
                if not missing_generated else False))
            reviewed_complete = bool(result_save.get(
                "reviewed_tests_complete",
                not bool(result_save.get("reviewed_tests_missing")) and not missing_reviewed))
            if integrity_complete:
                generated_complete, reviewed_complete = True, True
            hint = str(result_save.get("recovery_hint") or "")
            saved_ok = bool(integrity_complete)
            mat_status = "succeeded" if integrity_complete else "incomplete"
            materialization = {
                "status": mat_status, "attempted": True,
                "file_count": len(saved_names), "files": list(saved_names), "error": "",
                "idempotent_reuse": bool(result_save.get("idempotent_reuse")),
                "integrity_state": "complete" if integrity_complete else "incomplete",
                "planned_files": list(result_save.get("planned_files") or planned_names),
                "available_generated_files": list(saved_names),
                "available_generated_file_count": len(saved_names),
                "available_reviewed_files": available_reviewed,
                "available_reviewed_file_count": len(available_reviewed),
                "written_file_count": int(result_save.get("written_file_count") or 0),
                "reused_generated_file_count": int(
                    result_save.get("reused_generated_file_count")
                    if result_save.get("reused_generated_file_count") is not None
                    else (len(saved_names) if result_save.get("idempotent_reuse") else 0)),
                "generated_tests_complete": generated_complete,
                "reviewed_tests_complete": reviewed_complete,
                "reviewed_tests_missing": bool(result_save.get("reviewed_tests_missing"))
                or bool(missing_reviewed),
                "missing_generated_files": missing_generated,
                "missing_reviewed_files": missing_reviewed,
                "reviewed_modified_files": reviewed_modified,
                "recovery_hint": hint,
            }
            available_set = set(saved_names)
            stage_hint = hint or (
                "测试文件材料化不完整：未确认全部生成/审阅副本完整，不自动重写或覆盖已有文件；"
                "请人工核对清单与副本后在新输出目录重试。")
            for rec in result_records:
                if rec.get("ok") is not True:
                    continue
                rec_files = [str(x) for x in (rec.get("accepted_files") or [])]
                own_missing = [p for p in rec_files if p not in available_set]
                if own_missing:
                    rec["validated_files"] = list(rec_files)
                    err_text = runner.redact_secrets(
                        f"目标生成文件缺失，材料化不完整：{'、'.join(own_missing)}；"
                        f"该请求未落盘，保留其他可用文件。{stage_hint}")[:500]
                    rec.update({
                        "status": "incomplete", "ok": False,
                        "error_kind": "materialization_incomplete", "error_message": err_text,
                        "failure_stage": "测试文件落盘", "rejection_reason": err_text,
                        "recovery_hint": stage_hint, "accepted_files": [],
                    })
                    rec["stages"]["materialization"] = {
                        "status": "incomplete", "files": [],
                        "missing_generated_files": list(missing_generated),
                        "missing_reviewed_files": list(missing_reviewed),
                        "generated_tests_complete": generated_complete,
                        "reviewed_tests_complete": reviewed_complete,
                        "reviewed_tests_missing": bool(
                            result_save.get("reviewed_tests_missing")) or bool(missing_reviewed),
                        "recovery_hint": stage_hint,
                    }
                elif integrity_complete:
                    rec["stages"]["materialization"] = {
                        "status": "ok", "files": list(rec_files),
                    }
                elif generated_complete or not reviewed_complete:
                    # 生成副本本身完整或审阅副本缺失：批次整体不完整，逐请求如实标记
                    rec["stages"]["materialization"] = {
                        "status": "incomplete", "files": list(rec_files),
                        "missing_generated_files": list(missing_generated),
                        "missing_reviewed_files": list(missing_reviewed),
                        "generated_tests_complete": generated_complete,
                        "reviewed_tests_complete": reviewed_complete,
                        "reviewed_tests_missing": bool(
                            result_save.get("reviewed_tests_missing")) or bool(missing_reviewed),
                        "recovery_hint": stage_hint,
                    }
                else:
                    # 其他请求的生成文件真实可用且自身已落盘；只有缺失请求失败
                    rec["stages"]["materialization"] = {
                        "status": "ok", "files": list(rec_files),
                    }
        except Exception as exc:  # noqa: BLE001
            save_error = exc
            int_code = str(getattr(exc, "code", "") or "materialization_failed")
            err_text = runner.redact_secrets(
                f"{type(exc).__name__}[{int_code}]: {exc}")[:500]
            materialization = {
                "status": "failed", "attempted": True, "file_count": 0, "files": [], "error": err_text,
                "integrity_state": "failed", "planned_files": list(planned_names),
                "available_generated_files": [], "available_generated_file_count": 0,
                "available_reviewed_files": [], "available_reviewed_file_count": 0,
                "written_file_count": 0, "reused_generated_file_count": 0,
                "generated_tests_complete": False, "reviewed_tests_complete": False,
                "reviewed_tests_missing": False,
                "missing_generated_files": [], "missing_reviewed_files": [],
                "reviewed_modified_files": [], "idempotent_reuse": False,
                "recovery_hint": str(getattr(exc, "details", {}).get("recovery_hint", "")
                                     if isinstance(getattr(exc, "details", None), dict) else ""),
            }
            saved_names = []
            for rec in result_records:
                if rec.get("ok") is True:
                    rec["validated_files"] = list(rec.get("accepted_files") or [])
                    rec["status"] = "rejected"
                    rec["ok"] = False
                    rec["error_kind"] = int_code
                    rec["error_message"] = err_text
                    rec["failure_stage"] = "测试文件落盘"
                    rec["rejection_reason"] = err_text
                    rec["accepted_files"] = []
                    rec["stages"]["materialization"] = {"status": "failed", "error_code": int_code,
                                                         "reason": err_text}

    missing_generated_list = list(materialization.get("missing_generated_files") or [])
    missing_reviewed_list = list(materialization.get("missing_reviewed_files") or [])
    if save_error is not None:
        accepted_request_count = 0
        failed_request_count = len(requests)
    else:
        accepted_request_count = sum(
            1 for rec in result_records
            if rec.get("ok") is True and rec.get("status") == "ok")
        failed_request_count = len(requests) - accepted_request_count
    partial_failure = bool(
        failed_request_count > 0 or conflict_records
        or (save_attempted and save_error is None and not integrity_complete))
    all_requests_ok = bool(
        save_attempted and save_error is None and integrity_complete
        and not partial_failure and not cancelled_overall)
    integrity_state = str(materialization.get("integrity_state") or "not_executed")
    accepted_available_files = list(saved_names) if save_error is None and save_attempted else []
    batch_record.update({
        "accepted_request_count": accepted_request_count,
        "failed_request_count": failed_request_count,
        "partial_failure": partial_failure,
        "all_requests_ok": all_requests_ok,
        "accepted_files": accepted_available_files,
        "materialization": materialization,
        "integrity_state": integrity_state,
        "planned_files": list(planned_names),
        "available_generated_files": list(accepted_available_files),
        "available_generated_file_count": len(accepted_available_files),
        "written_file_count": int(materialization.get("written_file_count") or 0),
        "generated_files_complete": materialization.get("generated_tests_complete"),
        "reviewed_tests_complete": materialization.get("reviewed_tests_complete"),
        "reviewed_tests_missing": bool(materialization.get("reviewed_tests_missing")),
        "missing_generated_files": missing_generated_list,
        "missing_reviewed_files": missing_reviewed_list,
        "reviewed_modified_files": list(materialization.get("reviewed_modified_files") or []),
        "materialization_recovery_hint": str(materialization.get("recovery_hint") or ""),
    })
    telemetry = {
        "calls": len(requests), "wall_seconds": round(sum(
            float(getattr(item[1], "latency_seconds", 0.0) or 0.0) for item in call_items), 3),
        "retry_count": 0, "attempts": len(requests), "provider": "aup_cloud",
        "aup_job_id": job_id,
        "recovery_status": (
            "cancelled" if cancelled_overall else
            ("partial_failure" if partial_failure or not integrity_complete else "completed")),
        "partial_failure": partial_failure,
        "request_count": len(requests),
        "validated_request_count": validated_request_count,
        "accepted_request_count": accepted_request_count,
        "failed_request_count": failed_request_count,
        "conflict_count": len(conflict_records),
        "materialized_file_count": len(accepted_available_files),
        "integrity_state": integrity_state,
        "missing_generated_file_count": len(missing_generated_list),
        "missing_reviewed_file_count": len(missing_reviewed_list),
    }
    batch_record["telemetry"] = telemetry
    runner.save_json(output / "batch_results.json", batch_record)
    for req, result, raw_path, raw_sha, accepted_flag in call_items:
        try:
            utt_model_lab.record_call(output / "model_calls.json", _aup_call_record(
                state, req, result, started_at, finished_at, raw_path, raw_sha,
                bool(accepted_flag and accepted_request_count > 0 and integrity_complete)))
        except OSError:
            pass
    if usage_total:
        settings["token_usage"] = usage_total
    settings["model_telemetry"] = telemetry
    settings["aup_job_id"] = job_id
    settings["aup_batch_mode"] = "independent"
    batch_summary = {
        "schema_version": utt_aup_status.SCHEMA_VERSION,
        "batch_mode": "independent", "request_count": len(requests),
        "validated_request_count": validated_request_count,
        "accepted_request_count": accepted_request_count,
        "failed_request_count": failed_request_count,
        "conflict_count": len(conflict_records),
        "materialized_file_count": len(accepted_available_files),
        "integrity_state": integrity_state,
        "generated_files_complete": materialization.get("generated_tests_complete"),
        "reviewed_tests_complete": materialization.get("reviewed_tests_complete"),
        "missing_generated_files": missing_generated_list,
        "missing_reviewed_files": missing_reviewed_list,
        "materialization_recovery_hint": str(materialization.get("recovery_hint") or ""),
        "parse_ok_count": parse_ok_count,
        "parse_recovered_count": parse_recovered_count,
        "parse_failed_count": parse_failed_count,
        "partial_failure": partial_failure,
        "all_requests_ok": all_requests_ok,
        "aup_job_id": job_id,
    }
    settings["aup_batch_summary"] = batch_summary
    runner.save_experiment_settings(output, settings)
    _write_aup_status(output)

    extra_status = {
        "aup_batch_mode": "independent",
        "aup_request_count": len(requests),
        "aup_validated_request_count": validated_request_count,
        "aup_accepted_request_count": accepted_request_count,
        "aup_failed_request_count": failed_request_count,
        "aup_conflict_count": len(conflict_records),
        "aup_partial_failure": partial_failure,
        "aup_materialized_file_count": len(accepted_available_files),
        "aup_integrity_state": integrity_state,
        "aup_materialization_state": str(materialization.get("status") or ""),
        "aup_generated_files_complete": materialization.get("generated_tests_complete"),
        "aup_reviewed_tests_complete": materialization.get("reviewed_tests_complete"),
        "aup_reviewed_tests_missing": bool(materialization.get("reviewed_tests_missing")),
        "aup_missing_generated_files": missing_generated_list,
        "aup_missing_reviewed_files": missing_reviewed_list,
        "aup_reviewed_modified_files": list(materialization.get("reviewed_modified_files") or []),
        "aup_available_generated_file_count": len(accepted_available_files),
        "aup_written_file_count": int(materialization.get("written_file_count") or 0),
        "aup_materialization_recovery_hint": str(materialization.get("recovery_hint") or ""),
        "aup_batch_summary": batch_summary,
    }
    if save_error is not None:
        error = ModelOutputError(f"AUP 批量推理结果无法保存为合法测试文件：{save_error}", kind="invalid_tests")
        runner.update_experiment_status(
            output, "failed", note=str(error), failure_stage="测试文件落盘",
            failure_reason=str(error), **extra_status)
        _write_aup_status(output)
        raise error from save_error

    if cancelled_overall:
        note = (f"AUP 云端批量推理已取消（{len(requests)} 条独立请求：已接受并落盘 "
                f"{accepted_request_count} 条，失败/取消 {failed_request_count} 条）")
        if accepted_available_files:
            note += "；已接受请求的可用测试文件已保留"
        if save_attempted and not integrity_complete:
            note += "；但材料化完整性不完整，未宣称完整保留"
        runner.update_experiment_status(output, "cancelled", note=note, **extra_status)
        _write_aup_status(output)
        raise utt_cancel.CancelledError(
            "AUP 云端任务已取消" + ("；已保留部分成功请求的测试文件。" if accepted_available_files else "。"))

    if save_attempted and save_error is None and not integrity_complete:
        kind = "materialization_incomplete" if (
            missing_generated_list or not materialization.get("generated_tests_complete")) else (
            "reviewed_missing")
        hint = str(materialization.get("recovery_hint") or stage_hint)
        if kind == "materialization_incomplete":
            msg = (f"AUP 批量测试文件材料化不完整 [materialization_incomplete]：已通过校验 "
                   f"{validated_request_count} 条，可用生成文件 {len(accepted_available_files)} 个，"
                   f"缺失生成文件 {len(missing_generated_list)} 个（{'、'.join(missing_generated_list) or '无'}）；"
                   f"未将缺失请求计为成功，其他可用文件保留。{hint}")
        else:
            msg = (f"AUP 批量测试文件审阅副本缺失 [reviewed_missing]：生成副本完整 "
                   f"({len(accepted_available_files)} 个)，但缺失审阅文件 "
                   f"{len(missing_reviewed_list)} 个（{'、'.join(missing_reviewed_list) or '无'}）；"
                   f"已阻止宣称全部成功，不自动重建审阅稿。{hint}")
        error = ModelOutputError(msg, kind=kind, detail=json.dumps({
            "integrity_state": integrity_state,
            "validated_request_count": validated_request_count,
            "accepted_request_count": accepted_request_count,
            "failed_request_count": failed_request_count,
            "available_generated_files": accepted_available_files,
            "missing_generated_files": missing_generated_list,
            "missing_reviewed_files": missing_reviewed_list,
            "reviewed_modified_files": list(materialization.get("reviewed_modified_files") or []),
            "recovery_hint": hint,
        }, ensure_ascii=False))
        runner.update_experiment_status(
            output, "failed", note=msg, failure_stage="测试文件落盘",
            failure_reason=msg, **extra_status)
        _write_aup_status(output)
        raise error

    if not saved_ok:
        error = ModelCallError(
            f"AUP 云端批量推理未产生可接受的测试文件（{len(requests)} 条独立请求全部失败/冲突/为空）。",
            kind=(result_records[0].get("error_kind") if result_records else "") or "aup_batch_all_failed")
        runner.update_experiment_status(
            output, "failed", note=str(error), failure_stage="测试文件落盘",
            failure_reason=str(error), **extra_status)
        _write_aup_status(output)
        raise error
    note = f"AUP 云端批量推理测试已生成（{len(requests)} 条独立请求，已接受并落盘 {accepted_request_count} 条"
    if partial_failure:
        note += f"，失败/冲突 {failed_request_count} 条、冲突 {len(conflict_records)} 个"
    note += "）"
    runner.update_experiment_status(output, "generated", note=note, **extra_status)
    _write_aup_status(output)
    print(f"[批 {number}] {output} · AUP 云端任务 {job_id or '未获取'} · 独立请求 {len(requests)} 条 · "
          f"已接受 {accepted_request_count} 条 · 失败/冲突 {failed_request_count} 条 · token {usage_total.get('total_tokens', '未获取')}")
    return output, runner.project_snapshot_path(output)

def run_batches(state, plan):
    if str(state.get("model_mode") or "").lower() == "aup":
        return _run_aup_batches(state, plan)
    batches = plan["batches"]
    wanted = state["planning_batches"] or list(range(1, len(batches) + 1))
    invalid = [number for number in wanted if not 1 <= number <= len(batches)]
    if invalid:
        raise SystemExit(f"planning_batches 超出计划范围 1–{len(batches)}：{invalid}")
    generated = []
    for number in wanted:
        utt_cancel.check_cancelled()
        output, staged, selected_focus, selected_context, prompt, _ = build_batch(state, plan, number)
        if (output / "generated_files.json").exists():
            raise SystemExit(f"{output} 已生成测试；请换新实验目录或清理后重跑。")
        prompt_bytes = prompt.encode("utf-8")
        history = output / "batch_prompts"
        history.mkdir(exist_ok=True)
        label = "manual" if state["focus_files"] else f"batch-{number:02d}"
        digest = sha256(prompt_bytes).hexdigest()
        (history / f"{label}-{digest[:12]}.txt").write_bytes(prompt_bytes)
        (output / "prompt.txt").write_bytes(prompt_bytes)
        runner.update_experiment_status(output, "prompt_ready", note=f"第 {number} 批提示词已保存")
        settings = build_settings(state, output, selected_focus, selected_context, digest, number)
        runner.save_experiment_settings(output, settings)
        telemetry, retry_state, usage = {}, {"retries": 0}, {}
        runner.update_experiment_status(output, "generating", note=f"第 {number} 批调用模型生成测试")
        try:
            names, result, usage, telemetry = runner.generate_with_model(
                state=state, output=output, staged=staged, prompt=prompt,
                call_log_path=output / "model_calls.json", phase="generation",
                request_label=label, usage=usage, telemetry=telemetry, retry_state=retry_state,
                test_dir=state["test_dir"],
            )
        except (ModelCallError, ModelOutputError, PromptBudgetError) as exc:
            runner.mark_experiment_failed(output, "生成（模型调用）", exc)
            raise
        if usage:
            settings["token_usage"] = usage
        telemetry["retry_count"] = retry_state["retries"]
        settings["model_telemetry"] = telemetry
        runner.save_experiment_settings(output, settings)
        runner.update_experiment_status(output, "generated", note=f"第 {number} 批测试已生成")
        generated.append(output)
        print(f"[批 {number}] {output} · token {tokens if (tokens := runner.ledger_token_total(usage)) is not None else '未记录'}")
    if len(generated) == 1:
        return generated[0], runner.project_snapshot_path(generated[0])
    merged = runner.merge_batch_runs(generated, state["output"] / "combined",
                                     test_version=state["test_version"], numbered=False)
    settings = runner.read_json(merged / "run.json")
    settings["model_telemetry"] = {
        "calls": sum((runner.read_json(path / "run.json").get("model_telemetry") or {}).get("calls", 0)
                     for path in generated),
        "wall_seconds": round(sum((runner.read_json(path / "run.json").get("model_telemetry") or {}).get("wall_seconds", 0)
                                  for path in generated), 3),
        "retry_count": sum((runner.read_json(path / "run.json").get("model_telemetry") or {}).get("retry_count", 0)
                           for path in generated),
    }
    runner.save_experiment_settings(merged, settings)
    return merged, runner.project_snapshot_path(merged)


def finalize(state, output, staged):
    settings = runner.read_json(output / "run.json")
    # v3.3.4 P1-02：材料化/审阅副本不完整或落盘失败时，阻止进入本地测试执行，避免把
    # 不完整恢复误报为完整成功，也避免运行未经完整校验的对象。
    try:
        batch_guard = runner.read_json(Path(output) / "batch_results.json")
    except Exception:  # noqa: BLE001
        batch_guard = {}
    if isinstance(batch_guard, dict) and batch_guard:
        mat_guard = batch_guard.get("materialization") if isinstance(
            batch_guard.get("materialization"), dict) else {}
        integrity_guard = str(batch_guard.get("integrity_state") or mat_guard.get("integrity_state") or "")
        mat_status_guard = str(mat_guard.get("status") or "")
        missing_gen_guard = list(mat_guard.get("missing_generated_files") or [])
        missing_rev_guard = list(mat_guard.get("missing_reviewed_files") or [])
        if integrity_guard in {"incomplete", "failed"} or mat_status_guard in {"incomplete", "failed"}:
            kind_guard = (
                "reviewed_missing"
                if integrity_guard == "incomplete" and not missing_gen_guard
                and mat_guard.get("generated_tests_complete") is True and missing_rev_guard
                else "materialization_incomplete")
            hint_guard = str(mat_guard.get("recovery_hint") or batch_guard.get(
                "materialization_recovery_hint") or "")
            detail_guard = {
                "integrity_state": integrity_guard or mat_status_guard,
                "missing_generated_files": missing_gen_guard,
                "missing_reviewed_files": missing_rev_guard,
                "reviewed_modified_files": list(mat_guard.get("reviewed_modified_files") or []),
                "recovery_hint": hint_guard,
            }
            raise ModelOutputError(
                f"阻止本地测试执行：测试文件材料化不完整 [{kind_guard}]，"
                f"缺失生成文件 {len(missing_gen_guard)} 个、缺失审阅文件 {len(missing_rev_guard)} 个。"
                + (hint_guard or "请人工核对并修复后重试。"),
                kind=kind_guard, detail=json.dumps(detail_guard, ensure_ascii=False))
    attempt, stages, artifacts, metrics = runner.run_attempt(
        output, state["test_version"],
        overrides=dict(baseline_command=state["baseline_command"], test_command=state["test_command"],
                       coverage_command=state["coverage_command"], mutation_command=state["mutation_command"],
                       report_patterns=state["report_patterns"], run_exclude=state["run_exclude"],
                       timeout_seconds=state["timeout_seconds"],
                       coverage_timeout_seconds=state["coverage_timeout_seconds"],
                       mutation_timeout_seconds=state["mutation_timeout_seconds"],
                       mutmut_workers=state.get("mutmut_workers"),
                       mutation_threads=state.get("mutation_threads"),
                       mutation_timeout_constant=state.get("mutation_timeout_constant")))
    for label, result in stages.items():
        print(f"  {label} · {result.get('diagnosis') or result['status']} · 退出码 {result['exit_code']}")
    result = runner.finalize_attempt(
        output, attempt, staged=staged, settings=settings,
        defect_limit=int(state.get("defect_limit", 20)), defect_seed=int(state.get("defect_seed", 0)),
        requirements=state["requirements"], requirements_mode=state["requirements_mode"],
        test_origin=state.get("test_origin"), progress=print,
        test_version=state.get("test_version", "original"),
        parent_output=state.get("output") if state.get("output") != output else None,
    )
    _update_batch_after_execution(output, attempt)
    # v3.5.0：原始 attempt/scorecard 完成后再进行有限自动修复评估；修复候选在独立 repair attempt 中执行，
    # 原始通过率与修复后通过率分开保留，失败不影响原始结果。
    repair_report = None
    try:
        repair_report = _run_v35_repair(state, output, attempt, staged, settings)
    except Exception as repair_exc:  # noqa: BLE001
        try:
            rep_dir = Path(output) / "repair"
            rep_dir.mkdir(parents=True, exist_ok=True)
            (rep_dir / "repair_orchestration_error.txt").write_text(
                f"{type(repair_exc).__name__}: {repair_exc}\n", encoding="utf-8")
        except OSError:
            pass
        print(f"  自动修复评估异常（不影响原始结果）：{type(repair_exc).__name__}: {str(repair_exc)[:160]}")
    # v3.5.1 P2-08：在同一份 staged 源码快照与一致覆盖率配置下采集新增测试覆盖率贡献（Suite A vs Suite B vs Suite C）
    try:
        from utt import coverage_contribution as utt_cc
        final_att = attempt
        if isinstance(repair_report, dict) and repair_report.get("repair_applied"):
            for r_item in reversed(repair_report.get("rounds") or []):
                if r_item.get("accepted") and r_item.get("attempt"):
                    cand_att = Path(output) / "attempts" / str(r_item["attempt"])
                    if cand_att.is_dir():
                        final_att = cand_att
                        break
        utt_cc.collect_experiment_coverage_contribution(
            Path(output), staged_dir=Path(staged), settings=settings,
            original_attempt=Path(attempt), final_attempt=Path(final_att),
        )
    except Exception as cov_exc:  # noqa: BLE001
        print(f"  覆盖率贡献采集异常（不影响主流程）：{type(cov_exc).__name__}: {str(cov_exc)[:160]}")
    verdict = result["scorecard"].get("diagnosis") or {}
    print(f"实验结束：{output} · {runner.read_json(output / 'run.json').get('display_name') or output.name}")
    print(f"  测试判定：{verdict.get('生成后测试', '未执行')} · 证据状态 {result['scorecard'].get('evidence_status')}")
    print(f"  评分卡 {attempt / 'scorecard.json'}")
    print(f"  报告 {attempt / 'index.html'}")
    print(f"  归档 {result['archive']}")
    if result.get("comparison"):
        print(f"  对比 {attempt / 'Comparison_Analysis.md'}")
    return attempt


def _run_v35_repair(state, output, attempt, staged, settings):
    """最终修复入口：确定性修复 + 有限模型修复（仅 local/api；AUP 单轮不自动二次调用云端模型）。"""
    from utt import test_repair
    output = Path(output)
    if state.get("v35_repair_enabled") is False or settings.get("v35_repair_enabled") is False:
        return None
    mode = str(state.get("model_mode") or settings.get("model_mode") or "").lower()
    # Historical settings do not authorize a new model call on resume or replay.
    rounds = _requested_repairs(state)
    if mode == "aup":
        # AUP 云端单轮会话：不自动重新启动收费实例做模型二次推理；确定性修复（零模型成本）仍执行。
        rounds = 0
    settings_for_repair = dict(settings)
    settings_for_repair.update({
        "v35_repair_enabled": True,
        "v35_deterministic_repair": bool(state.get("v35_deterministic_repair",
                                                   settings.get("v35_deterministic_repair", True))),
        "v35_model_repair_rounds": rounds,
        "v35_model_repair_assertion_failures": bool(state.get(
            "v35_model_repair_assertion_failures",
            settings.get("v35_model_repair_assertion_failures", False))),
        "v35_repair_time_budget_seconds": state.get("v35_repair_time_budget_seconds",
                                                    settings.get("v35_repair_time_budget_seconds", 600)),
        "v35_repair_token_budget": state.get("v35_repair_token_budget",
                                             settings.get("v35_repair_token_budget", 16384)),
    })
    if not settings_for_repair.get("project_dir"):
        settings_for_repair["project_dir"] = state.get("project_dir") or ""
    model_cb = None
    if rounds > 0 and mode != "aup":
        model_cb = _make_repair_model_callback(state, output, settings_for_repair)
    prompt_text = ""
    try:
        prompt_text = (output / "prompt.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        prompt_text = ""
    report = test_repair.run_repair_rounds(
        output, attempt, settings=settings_for_repair, staged=staged, model_callback=model_cb,
        original_prompt=prompt_text, mutable_state=state)
    summary = test_repair.load_repair_summary(output)
    if summary is not None:
        try:
            live_settings = runner.read_json(output / "run.json")
            if isinstance(live_settings, dict):
                live_settings["repair"] = summary
                runner.save_experiment_settings(output, live_settings)
        except Exception:  # noqa: BLE001
            pass
        try:
            batch_path = output / "batch_results.json"
            if batch_path.is_file():
                batch = runner.read_json(batch_path)
                if isinstance(batch, dict):
                    batch["repair"] = summary
                    batch["test_execution"] = batch.get("test_execution") or {}
                    if isinstance(batch["test_execution"], dict):
                        batch["test_execution"]["original"] = {
                            "passed": summary.get("original_passed"), "total": summary.get("original_total"),
                            "pass_rate": summary.get("original_pass_rate"),
                            "classification": (summary.get("original_classification") or {}).get("category"),
                        }
                        batch["test_execution"]["repaired"] = {
                            "passed": summary.get("repaired_passed"), "total": summary.get("repaired_total"),
                            "pass_rate": summary.get("repaired_pass_rate"),
                            "classification": (summary.get("final_classification") or {}).get("category"),
                            "code_source": summary.get("final_code_source"),
                        }
                    runner.save_json(batch_path, batch)
        except Exception:  # noqa: BLE001
            pass
        try:
            _write_aup_status(output)
        except Exception:  # noqa: BLE001
            pass
    print(f"  自动修复：原始通过 {summary.get('original_passed') if summary else '?'}/"
          f"{summary.get('original_total') if summary else '?'} → 修复后通过 "
          f"{summary.get('repaired_passed') if summary else '?'}/{summary.get('repaired_total') if summary else '?'}"
          f"（采用来源：{summary.get('final_code_source') if summary else '无'}；"
          f"原始通过率保持不变={summary.get('not_counted_as_original_success') if summary else 'n/a'}）")
    return report


def _requested_repairs(cfg):
    value = cfg.get("v35_model_repair_rounds")
    if value is None:
        return 0
    if type(value) is not int or not 0 <= value <= 3:
        raise ConfigError("模型修复轮数须为 0 至 3 的整数，默认 0。")
    return value


def _state_for_cli(cfg, options_extra=None):
    cfg = apply_model_preset(cfg)
    options = dict(cfg.get("options") or {})
    if "context_depth" in cfg:
        options.setdefault("context_depth", cfg["context_depth"])
    if options_extra:
        options.update(options_extra)
    mode = str(cfg.get("model_mode", "api"))
    if mode in {"api", "local"}:
        from utt.call_evidence import validate
        validate(cfg.get("api_policy"), stream=cfg.get("stream", True))
    if mode == "local":
        options.setdefault("model_retries", 0)
    state = runner.notebook_configuration(
        str(cfg.get("project", "")), str(cfg.get("requirements", "")),
        str(cfg.get("requirements_file", "")), mode,
        str(cfg.get("model", "")), str(cfg.get("local_endpoint") or ""),
        str(cfg.get("api_endpoint", "")), str(cfg.get("api_key_env", "")),
        options, None, allow_interactive=False, api_protocol=cfg.get("api_protocol"), api_mapping=cfg.get("api_mapping"), local_protocol=cfg.get("local_protocol"), api_auth=cfg.get("api_auth", "none" if mode=="local" else "bearer"))
    state["model_mode"] = mode
    state["_default_context_depth"] = "context_depth" not in options
    state["v35_model_repair_rounds"] = 0 if mode == "aup" or cfg.get("draft_only") else _requested_repairs(cfg)
    state["api_policy"] = cfg.get("api_policy") if mode in {"api", "local"} else None
    state["max_tokens"] = int(cfg.get("max_tokens", state["max_tokens"]))
    state["max_prompt_chars"] = int(cfg.get("max_prompt_chars", state["max_prompt_chars"]))
    state["api_timeout"] = int(cfg.get("api_timeout", state["api_timeout"]))
    if state["api_timeout"] <= 0:
        raise SystemExit("api_timeout 须为正整数（秒）。")
    state["defect_limit"] = int(cfg.get("defect_limit", state.get("defect_limit", 20)))
    state["defect_seed"] = int(cfg.get("defect_seed", state.get("defect_seed", 0)))
    state["test_version"] = str(cfg.get("test_version", "original"))
    state["planning_batches"] = cfg.get("planning_batches") or []
    if "context_files" in cfg:
        state["context_files"] = cfg.get("context_files", None)
    for key in ("model_retries", "retry_ambiguous", "retry_invalid_reply", "stream", "context_window", "temperature",
                "target_selection", "target_unit", "context_budget_tokens", "parameter_resolution"):
        if key in cfg:
            state[key] = cfg[key]
        elif key in options:
            state[key] = options[key]
    if mode.lower() == "aup":
        merged_options = dict(cfg.get("aup_options") or {})
        if options_extra:
            merged_options.update(options_extra)
        for key in utt_aup_settings.AUP_KEYS:
            if key in merged_options:
                state[key] = merged_options[key]
            elif key in cfg:
                state[key] = cfg[key]
        state.update(utt_aup_settings.normalize_aup_settings(state))
        state["model"] = state["aup_model_name"]
        state["max_tokens"] = int(state["aup_max_new_tokens"])
        state["stream"] = False
        state["api_key_env"] = ""
        state["endpoint"] = ""
    if state["external_model_reply_file"]:
        raise SystemExit("命令行入口不支持 external_model_reply_file 回放；请用 Notebook。")
    if state["fixed_prompt_file"]:
        raise SystemExit("命令行入口暂不支持 fixed_prompt_file；请用 Notebook。")
    validate_state_or_exit(state)
    return state


def _prepare_inventory(state):
    project_dir = state["project_dir"]
    inventory = runner.inspect_project(project_dir, exclude=state["scan_exclude"])
    state["inventory"] = inventory
    focus = list(dict.fromkeys(state["focus_files"]))
    if focus and state["model_mode"] in {"api", "local"}:
        records = inventory["files"]
        fixed = state.get("context_files") is not None
        limit = 0 if fixed else len(runner.context_layer_counts(records, focus))
        if state.get("_default_context_depth"):
            # Keep the CLI's previous automatic selection up to the actual depth.
            state["context_depth"] = min(state["context_depth"], limit)
        if fixed and state["context_depth"] and not state.get("baseline_run"):
            raise ConfigError("固定上下文文件时深度不生效。请设为 0 或改为自动附带。")
        if not fixed and state["context_depth"] > limit:
            raise ConfigError(f"当前范围的上下文深度最多为 {limit} 层。")
        # Dry runs and generation must validate the same source and dependency
        # set. Fail before creating an experiment or submitting a request.
        _, context, relations = prompt_context(records, focus, state["context_depth"], state["context_files"])
        prompt = _batch_prompt(state, project_dir, focus, context, relations)
        utt_model_lab.assert_prompt_budget(prompt, max_prompt_chars=state["max_prompt_chars"],
                                           max_tokens=state["max_tokens"], context_window=state.get("context_window"))
    state["environment"] = state.get("environment") or runner.environment_snapshot(project_dir)
    return inventory


def run_practice1(cfg, dry_run=False):
    from utt.call_evidence import check_policy_sources
    check_policy_sources(cfg, revision=False)
    state = _state_for_cli(cfg)
    if type(cfg.get("draft_only", False)) is not bool:
        raise ConfigError("draft_only 须为布尔值。")
    if cfg.get("draft_only") and state["model_mode"] == "aup":
        raise ConfigError("云端批处理不支持仅生成草稿。请检查执行方式。")
    inventory = _prepare_inventory(state)
    expected = runner.experiment_folder_name(experiment_inputs(state),
                                              role=state.get("design_role") or "baseline")
    if os.name == "nt":
        runner.preflight_paths(state["project_dir"], Path(state["runs_dir"]) / expected, state)
    print("扫描完成 · 尚未创建实验目录 · 预期目录", expected,
          "· 索引文件", len(inventory["files"]), "· API 超时", state["api_timeout"], "秒")
    if dry_run:
        print("dry-run：不创建目录、不调用模型；"
              + ("第 4 节保存提示词时才创建实验目录。" if state["focus_files"]
                 else "第 3 节模型规划时才创建实验目录。"))
        return None
    try:
        if not state["focus_files"]:
            output, staged = create_experiment(state, state["project_dir"])
            runner.update_experiment_status(output, "planning", note="准备测试计划")
        plan, _, _ = plan_for_run(state, inventory, {})
        if state.get("output") is not None:
            runner.save_json(state["output"] / "project_plan.json", plan)
            runner.update_experiment_status(state["output"], "planned", note="测试计划已保存")
        print("计划批次：", "；".join(f"{i}. {batch['title']}" for i, batch in enumerate(plan["batches"], 1)))
        if state.get("output") is None:
            create_experiment(state, state["project_dir"])
        output, staged = run_batches(state, plan)
        if cfg.get("draft_only"):
            print("已保存测试草稿，未执行生成的代码。", output)
            return output
        finalize(state, output, staged)
        return output
    except utt_cancel.CancelledError as exc:
        target = state.get("output")
        if target is not None:
            runner.update_experiment_status(target, "cancelled", note=f"任务被取消：{exc}")
            _write_aup_status(target)
        raise


def _effective_settings_from_state(state):
    """从实际执行 state 提取与 run.json 同口径的有效配置，确保审计对象就是实际执行参数。"""
    snapshot = {}
    for key in utt_config.INHERITABLE_KEYS:
        if key == "test_dirs":
            snapshot[key] = list(state.get("test_dirs") or [])
        elif key == "plan_source":
            snapshot[key] = "手动 focus_files" if state.get("focus_files") else "模型计划"
        elif key == "project_dir":
            snapshot[key] = str(state.get("project_dir") or "")
        elif key in state:
            snapshot[key] = state[key]
        else:
            snapshot[key] = None
    snapshot["requirements"] = state.get("requirements") or ""
    snapshot["model_tag"] = state.get("model_tag") or ""
    snapshot["planning_batches"] = state.get("planning_batches") or []
    snapshot["model_selection"] = state.get("model_selection") or {}
    if str(state.get("model_mode") or "").lower() == "aup" and isinstance(state.get("aup_model_snapshot"), dict):
        snapshot["aup_model_snapshot"] = json.loads(json.dumps(state["aup_model_snapshot"], ensure_ascii=False))
    snapshot["template"] = runner.template_fingerprint()
    snapshot["prompt_sha256"] = None
    return snapshot


def run_practice3(cfg, dry_run=False):
    from utt.call_evidence import check_policy_sources
    check_policy_sources(cfg, revision=False)
    """实践 3：从 baseline_run 完整继承配置，显式覆盖指定变量，严格模式阻止多变量变更。"""
    preset = _selected_preset(cfg)
    if preset:
        cfg = _merge_preset(cfg, preset, defer_credentials=True)
        cfg.pop("preset", None)
    if not str(cfg.get("baseline_run") or "").strip():
        raise ConfigError("实践 3 需要指定 baseline_run 实验目录。")
    baseline_dir = Path(str(cfg["baseline_run"])).expanduser().resolve()
    if not baseline_dir.is_dir():
        raise SystemExit(f"找不到 baseline_run 目录：{baseline_dir}")
    baseline_raw = utt_config.read_experiment_config(baseline_dir)
    runner.verify_api_origin(baseline_raw, runner.latest_attempt(baseline_dir))
    options = dict(cfg.get("options") or {})
    explicit = {}
    # 配置文件中的顶层可继承字段与 options 字段都视为覆盖（保留显式空值/False/0/[]）
    mapping = {"api_endpoint": "endpoint", "local_endpoint": "endpoint"}
    for source_key, target_key in mapping.items():
        if source_key in cfg and cfg[source_key] is not None:
            if target_key == "endpoint" and source_key == "local_endpoint" and str(cfg.get("model_mode") or baseline_raw.get("model_mode") or "") != "local":
                continue
            explicit[target_key] = cfg[source_key]
    for key in utt_config.INHERITABLE_KEYS:
        if key in cfg and (cfg[key] is not None or key in {"context_files", "context_depth"}):
            explicit[key] = cfg[key]
    for key, value in options.items():
        if key == "test_dir_override":
            explicit["test_dir"] = value
        elif key == "test_command_override":
            explicit["test_command"] = value
        elif key == "framework_override":
            explicit["framework"] = value
        elif key in utt_config.INHERITABLE_KEYS and (value is not None or key in {"context_files", "context_depth"}):
            explicit[key] = value
    # 需求文件与需求正文合并后再审计，审计对象即实际提交给模型的需求内容
    req_file = str(cfg.get("requirements_file") or "").strip()
    requirements_file_used = False
    if req_file:
        req_path = Path(req_file).expanduser()
        if not req_path.is_file():
            raise SystemExit(f"找不到需求文件 {req_path}。请检查配置。")
        file_text = runner.read_source(req_path)[0].strip()
        baseline_norm = utt_config.normalize_settings(baseline_raw)
        if "requirements" in explicit:
            current_req = explicit.get("requirements")
            current_req = "" if current_req is None else str(current_req)
        else:
            current_req = str(baseline_norm.get("requirements") or "")
        explicit["requirements"] = (file_text + "\n" + current_req).strip()
        requirements_file_used = True
    resolved, provenance = runner.inherit_practice_configuration(
        baseline_raw, explicit, credential_preset=preset)
    if "context_depth" in explicit:
        depth = explicit["context_depth"]
        if type(depth) is not int or depth < 0:
            raise ConfigError("上下文深度须为非负整数。")
        if resolved.get("context_files") is not None and (
                depth or (baseline_raw.get("context_depth") and "context_files" not in explicit)):
            raise ConfigError("固定上下文文件时修改深度不生效。请先使用自动附带的基线，"
                              "或同时设置 context_files 为 null 并核对多项差异。")
    strict = bool(cfg.get("strict_single_variable", True))
    expected_variable = str(cfg.get("expected_variable") or "").strip()
    # 先按解析后的继承配置拦截明显违规（避免在严格模式失败前做模型预检/网络访问）
    pre_audit = runner.audit_single_variable(
        baseline_raw, resolved, strict=strict, expected_variable=expected_variable,
        explicit_overrides=set(explicit), after_provenance=provenance)
    if strict and not pre_audit["ok"]:
        raise SystemExit("实践 3 严格单变量审计未通过：" + "；".join(pre_audit["violations"]))
    # 用继承后的完整配置驱动同一套实践 1 流水线
    resolved_options = {key: resolved.get(key) for key in STATE_OPTION_KEYS if key in resolved and resolved.get(key) is not None}
    resolved_options["variant"] = str(cfg.get("variant") or options.get("variant") or resolved_options.get("variant") or trail_variant(baseline_raw))
    resolved_options["design_role"] = str(options.get("design_role") or "comparison")
    resolved_options["design_id"] = str(options.get("design_id") or resolved_options["variant"])
    resolved_options["baseline_run"] = str(baseline_dir)
    # 默认与基线实验落在同一个 runs 根目录，便于聚合/对比；配置文件可显式覆盖 runs_dir
    resolved_options["runs_dir"] = str(
        options.get("runs_dir") or cfg.get("runs_dir") or runner.experiment_runs_root(baseline_dir)
    )
    resolved_options["framework_override"] = str(resolved.get("framework") or "")
    resolved_options["test_dir_override"] = resolved.get("test_dir") or ""
    if resolved.get("test_command"):
        resolved_options["test_command_override"] = resolved.get("test_command")
    resolved_options["planning_batches"] = resolved.get("planning_batches") or []
    resolved_options["scan_exclude"] = resolved.get("scan_exclude")
    resolved_options["run_exclude"] = resolved.get("run_exclude")
    resolved_options["mutation_threads"] = resolved.get("mutation_threads")
    resolved_options["mutation_timeout_constant"] = resolved.get("mutation_timeout_constant")
    merged_cfg = dict(cfg)
    merged_cfg.update({
        "project": resolved.get("project_dir"),
        "requirements": resolved.get("requirements") or "",
        "requirements_file": "",
        "model_mode": resolved.get("model_mode", "api"),
        "model": resolved.get("model", ""),
        "local_endpoint": resolved.get("endpoint") or "",
        "local_protocol": resolved.get("local_protocol"),
        "api_endpoint": resolved.get("endpoint") if resolved.get("model_mode") == "api" else "",
        "api_policy": resolved.get("api_policy"),
        "api_protocol": resolved.get("api_protocol"),
        "api_mapping": resolved.get("api_mapping"), "api_auth": resolved.get("api_auth", "bearer"),
        "api_key_env": resolved.get("api_key_env", ""),
        "max_tokens": resolved.get("max_tokens"),
        "max_prompt_chars": resolved.get("max_prompt_chars"),
        "api_timeout": resolved.get("api_timeout"),
        "temperature": resolved.get("temperature"),
        "defect_limit": resolved.get("defect_limit", 20),
        "defect_seed": resolved.get("defect_seed", 0),
        "planning_batches": resolved.get("planning_batches") or cfg.get("planning_batches") or [],
        "context_files": resolved.get("context_files"),
        "options": resolved_options,
    })
    for key in ("model_retries", "retry_ambiguous", "retry_invalid_reply", "stream", "context_window"):
        merged_cfg[key] = resolved.get(key)
    state = _state_for_cli(merged_cfg)
    effective_snapshot = _effective_settings_from_state(state)
    audit = runner.audit_single_variable(
        baseline_raw, effective_snapshot, strict=strict, expected_variable=expected_variable,
        explicit_overrides=set(explicit), after_provenance=provenance)
    if strict and not audit["ok"]:
        raise SystemExit("实践 3 严格单变量审计未通过：" + "；".join(audit["violations"]))
    for warning in audit.get("warnings") or []:
        print("提示：" + warning)
    print("实践 3 继承基线", baseline_dir.name,
          "· 主变量变更", "、".join(audit["changed_primary_labels"]) or "无",
          "· 运行参数变更", "、".join(audit["changed_run_control_labels"]) or "无")
    # 记录继承审计结果，供实验详情与对比审计查看
    state["inherited_from"] = {"experiment": baseline_dir.name, "path": str(baseline_dir),
                               "provenance": provenance,
                               "requirements_file_used": requirements_file_used}
    state["strict_single_variable"] = strict
    state["expected_variable"] = expected_variable
    state["single_variable_audit"] = {k: audit[k] for k in (
        "ok", "strict", "expected_variable", "changed_primary", "changed_primary_labels",
        "changed_run_control", "changed_run_control_labels", "changed_derived", "changed_metadata",
        "changed_behavior", "unknown_baseline_fields", "violations", "warnings")}
    if dry_run:
        inventory = _prepare_inventory(state)
        print("dry-run：继承与单变量审计通过 · 索引文件", len(inventory["files"]))
        print("变更主变量：", audit["changed_primary"])
        return
    new_output = run_practice1(merged_cfg, dry_run=False)
    # 将继承审计结果与完整差异写回新实验目录
    if new_output is not None:
        runner.save_json(Path(new_output) / "config_audit.json", {
            "inherited_from": state["inherited_from"],
            "strict_single_variable": strict,
            "expected_variable": expected_variable,
            "single_variable_audit": state["single_variable_audit"],
            "diff": audit["diff"],
            "baseline_config": utt_config.normalize_settings(baseline_raw),
            "resolved_config": utt_config.normalize_settings(resolved),
            "effective_config": utt_config.normalize_settings(effective_snapshot),
        })
    return new_output


def trail_variant(baseline_raw):
    base_variant = str((baseline_raw or {}).get("variant") or "P3")
    return f"{base_variant}-Opt"


def resolve_api_key_for_state(state):
    """从环境变量取密钥；非交互模式下缺失直接报错。"""
    if state.get("model_mode") not in {"local","api"}:
        return ""
    name = str(state.get("api_key_env") or "").strip()
    if not name:
        return ""
    policy_error = utt_sanitize.credential_env_policy_error(name)
    if policy_error:
        raise SystemExit(policy_error)
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"未设置认证环境变量 {name}。请先在环境中设置后再运行。")
    return value


def run_practice2(cfg, dry_run=False):
    from utt.call_evidence import check_policy_sources
    check_policy_sources(cfg, revision=True)
    if not str(cfg.get("source_experiment") or "").strip():
        raise ConfigError("实践 2 需要指定 source_experiment 实验目录。")
    if type(cfg.get("draft_only", False)) is not bool:
        raise ConfigError("draft_only 须为布尔值。")
    source = Path(str(cfg["source_experiment"])).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"找不到源实验目录：{source}")
    attempt_name = str(cfg.get("attempt") or "").strip()
    if attempt_name and (not attempt_name.startswith("run-") or "/" in attempt_name or "\\" in attempt_name or ":" in attempt_name):
        raise ConfigError("attempt 只能填写源实验 attempts 下的执行轮次名称。")
    attempt = (source / "attempts" / attempt_name) if attempt_name else runner.latest_attempt(source)
    if attempt is not None and (attempt.resolve() != attempt or not attempt.is_relative_to(source)):
        raise ConfigError("执行轮次必须位于源实验内。")
    if attempt is None or not attempt.is_dir():
        raise SystemExit("源实验尚未执行第 6 节，无法进行实践 2 改进。")
    staged = runner.require_revision_snapshot(source)
    raw_settings = runner.read_json(source / "run.json") if (source / "run.json").is_file() else {}
    runner.verify_api_origin(raw_settings, attempt)
    settings = utt_config.normalize_settings(raw_settings)
    settings["requirements"] = utt_config.read_experiment_config(source).get("requirements", "")
    if str(settings.get("model_mode") or "").strip().lower() == "aup":
        raise ConfigError(
            "AUP 云端当前仅支持单轮批量推理：实践 2 的改进请求依赖上一轮反馈与测试证据，"
            "不能与首轮请求合并为独立批次，也不会自动再启动新的收费 GPU 实例。请改用本地模型或外部 API。")
    state = dict(settings)
    state.update({
        "endpoint": settings.get("endpoint") or "", "model": settings.get("model") or "",
        "model_mode": settings.get("model_mode") or "api", "local_protocol": settings.get("local_protocol"), "api_protocol": settings.get("api_protocol"), "api_policy": settings.get("api_policy"), "api_mapping": settings.get("api_mapping"), "api_auth": settings.get("api_auth", "bearer"), "api_key_env": settings.get("api_key_env", ""),
        "ollama_json": settings.get("ollama_json"), "max_tokens": int(settings.get("max_tokens") or 4096),
        "max_prompt_chars": int(settings.get("max_prompt_chars") or 60000),
        "api_timeout": int(cfg.get("api_timeout") or settings.get("api_timeout") or 900),
        "temperature": float(settings.get("temperature") or 0),
        "test_dir": settings.get("test_dir") or "tests",
        "framework": settings.get("framework") or "", "guidance": settings.get("guidance") or "",
        "requirements_mode": settings.get("requirements_mode") or "spec",
        "focus_files": list(settings.get("focus_files") or []),
        "context_files": settings.get("context_files"),
        "test_origin": settings.get("test_origin") or "",
        "defect_limit": int(cfg.get("defect_limit", settings.get("defect_limit", 20))),
        "defect_seed": int(cfg.get("defect_seed", settings.get("defect_seed", 0))),
        "context_window": settings.get("context_window"),
        "model_retries": settings.get("model_retries", 2),
        "retry_ambiguous": bool(settings.get("retry_ambiguous", False)),
        "retry_invalid_reply": settings.get("retry_invalid_reply", True) is True,
        "stream": bool(settings.get("stream", True)),
        "_model_api_key": "",
    })
    from utt.practice import revision_generation
    state = revision_generation(state, cfg)
    state["v35_model_repair_rounds"] = 0 if cfg.get("draft_only") else _requested_repairs(cfg)
    validate_state_or_exit(state)
    requirements = state["requirements"].strip() or "请测试这个项目。"
    # Recompute from reports without modifying the original execution. The new
    # revision gets its own feedback.json and prompt.txt when it is created.
    feedback = runner.feedback_evidence(attempt, staged, state["focus_files"])
    summary = runner.read_json(attempt / "execution_summary.json")
    prior_variant = str(settings.get("variant") or "")
    prior_round = int(settings.get("revision_round") or 0)
    test_result = (summary.get("stages") or {}).get("生成后测试") or {}
    repair_mode = test_result.get("exit_code", 0) != 0
    if repair_mode and prior_round >= 1:
        revision_round = prior_round
        default_var = f"{prior_variant}-Fix" if prior_variant else f"P2-Rev{revision_round}-Fix"
    else:
        revision_round = prior_round + 1
        default_var = f"P2-Rev{revision_round}"
    round_variant = str(cfg.get("revision_variant") or "").strip() or default_var
    previous_tests = {
        name: (attempt / "executed_tests" / runner.relative_path(name)).read_text(encoding="utf-8", errors="replace")
        for name in (summary.get("executed_sha256") or {})
        if (attempt / "executed_tests" / runner.relative_path(name)).is_file()
    }
    initial_prompt = runner.build_prompt(
        staged, state["focus_files"], requirements, state["framework"], state["test_dir"],
        state["guidance"], state["max_prompt_chars"], context_files=state.get("context_files") or (),
        requirements_mode=state["requirements_mode"])
    evidence_page, mutation_page, coverage_page = runner.select_revision_evidence(
        feedback, repair_mode=repair_mode, coverage_start=cfg.get("coverage_start", 0),
        mutation_start=cfg.get("mutation_start", 0),
        mutation_page_size=cfg.get("mutation_page_size"), evidence_page_size=cfg.get("evidence_page_size"))
    if not repair_mode and not mutation_page and not coverage_page:
        raise SystemExit("该实验已无未覆盖缺口或存活变异体，已达到饱和，无需继续改进。")
    editable = list(previous_tests)
    revision_prompt = runner.build_revision_prompt(
        repair_mode=repair_mode, group_tests=previous_tests, evidence_page=evidence_page,
        initial_prompt=initial_prompt, revision_goal=str(cfg.get("revision_goal") or ""))
    revision_bytes = revision_prompt.encode("utf-8")
    digest = sha256(revision_bytes).hexdigest()
    utt_model_lab.assert_prompt_budget(revision_prompt, max_prompt_chars=state["max_prompt_chars"],
                                       max_tokens=state["max_tokens"], context_window=state["context_window"])
    print(f"反馈证据就绪：覆盖缺口 {len(coverage_page)} 条 · 变异体 {len(mutation_page)} 条（repair_mode={repair_mode}）")
    if dry_run:
        print("dry-run：实践 2 提示词", len(revision_prompt), "字符；不创建目录、不调用模型。")
        return
    draft_only = bool(cfg.get("draft_only", False))
    new_output, new_staged, new_settings = runner.create_revision_experiment(
        source_output=source, source_attempt=attempt, staged=staged,
        runs_dir=runner.experiment_runs_root(source), prior_settings=raw_settings,
        revision_round=revision_round, round_variant=round_variant, page=1,
        prompt_text=revision_prompt, initial_prompt=initial_prompt, feedback=feedback,
        prompt_sha256=digest, keep_prior_baseline=repair_mode, round_state="current",
        baseline_source="命令行实践 2 改进链",
        parent_extra={"evidence_selection": runner.revision_selection(
            cfg, repair_mode=repair_mode, coverage_count=len(coverage_page), mutation_count=len(mutation_page))})
    new_settings = {**new_settings, **{k: state[k] for k in
                    ("api_timeout", "max_tokens", "max_prompt_chars", "context_window", "temperature", "stream",
                     "v35_model_repair_rounds")},
                    "defect_limit": state["defect_limit"], "defect_seed": state["defect_seed"]}
    runner.save_experiment_settings(new_output, new_settings)
    usage, telemetry, retry_state = {}, {}, {"retries": 0}
    try:
        runner.generate_with_model(
            state=state, output=new_output, staged=new_staged, prompt=revision_prompt,
            call_log_path=new_output / "model_calls.json", phase="revision",
            request_label=round_variant, usage=usage, telemetry=telemetry, retry_state=retry_state,
            base_tests=previous_tests, editable_tests=editable, allow_new=not repair_mode,
            test_dir=state["test_dir"], max_prompt_chars=state["max_prompt_chars"],
            max_retries=state.get("model_retries"), retry_ambiguous=bool(state.get("retry_ambiguous")),
        )
    except utt_cancel.CancelledError as exc:
        runner.update_experiment_status(new_output, "cancelled", note=f"任务被取消：{exc}")
        raise
    except (ModelCallError, ModelOutputError, PromptBudgetError) as exc:
        runner.mark_experiment_failed(new_output, "实践 2 改进（模型调用）", exc)
        raise
    if usage:
        new_settings["token_usage"] = usage
    telemetry["retry_count"] = retry_state["retries"]
    new_settings["model_telemetry"] = telemetry
    runner.save_experiment_settings(new_output, new_settings)
    runner.update_experiment_status(new_output, "generated", note="改进稿已生成")
    print("改进稿已生成 ·", new_output)
    if draft_only:
        return new_output
    state["output"] = new_output
    state["test_version"] = "original"
    state["inventory"] = {}
    state["environment"] = {}
    state["module_roots"] = new_settings.get("module_roots") or []
    state["test_dirs"] = new_settings.get("test_dirs") or [state["test_dir"]]
    state["baseline_command"] = new_settings.get("baseline_command")
    state["test_command"] = new_settings.get("test_command")
    state["coverage_command"] = new_settings.get("coverage_command")
    state["mutation_command"] = new_settings.get("mutation_command")
    state["report_patterns"] = new_settings.get("report_patterns")
    state["run_exclude"] = new_settings.get("run_exclude")
    state["timeout_seconds"] = new_settings.get("timeout_seconds")
    state["coverage_timeout_seconds"] = new_settings.get("coverage_timeout_seconds")
    state["mutation_timeout_seconds"] = new_settings.get("mutation_timeout_seconds")
    state["mutmut_workers"] = new_settings.get("mutmut_workers")
    state["requirements"] = requirements
    state["requirements_mode"] = new_settings.get("requirements_mode") or "spec"
    state["test_origin"] = new_settings.get("test_origin")
    finalize(state, new_output, new_staged)
    return new_output


def resume_reply(experiment_dir, execute=False):
    """离线恢复：从已保存的 model_reply.txt 重新解析并可选继续执行。"""
    output = Path(experiment_dir).expanduser().resolve()
    if not output.is_dir():
        raise SystemExit(f"找不到实验目录：{output}")
    if not (output / "run.json").is_file():
        raise ConfigError("请选择包含 run.json 的单次实验目录。")
    if not (output / "generated_files.json").exists():
        if any((output / name).exists() for name in ("generated_tests", "reviewed_tests")):
            raise ConfigError("已有测试稿但缺少 generated_files.json。请保留原件并从备份恢复完整实验。")
        names = runner.resume_from_saved_reply(output)
        print("已从原始回复离线恢复生成测试：", "、".join(names))
    else:
        print("实验已有 generated_files.json，跳过解析恢复。")
    settings = utt_config.normalize_settings(runner.read_json(output / "run.json"))
    state = dict(settings)
    state.update({
        "output": output, "test_version": "original",
        "requirements": utt_config.read_experiment_config(output).get("requirements", ""),
        "requirements_mode": settings.get("requirements_mode") or "spec",
        "test_origin": settings.get("test_origin"),
        "defect_limit": int(settings.get("defect_limit", 20)),
        "defect_seed": int(settings.get("defect_seed", 0)),
        "baseline_command": settings.get("baseline_command"), "test_command": settings.get("test_command"),
        "coverage_command": settings.get("coverage_command"), "mutation_command": settings.get("mutation_command"),
        "report_patterns": settings.get("report_patterns"), "run_exclude": settings.get("run_exclude"),
        "timeout_seconds": settings.get("timeout_seconds"),
        "coverage_timeout_seconds": settings.get("coverage_timeout_seconds"),
        "mutation_timeout_seconds": settings.get("mutation_timeout_seconds"),
        "mutmut_workers": settings.get("mutmut_workers"),
    })
    if execute:
        state["v35_model_repair_rounds"] = 0
        staged = runner.project_snapshot_path(output)
        finalize(state, output, staged)
    else:
        print("仅恢复生成稿；加 --execute 可继续执行、评分与归档。")


def main():
    parser = argparse.ArgumentParser(description="通用测试模板 · 三项实践与离线恢复")
    parser.add_argument("config", nargs="?", help="JSON 配置文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只校验配置并打印将执行的批次，不调用模型")
    parser.add_argument("--resume-reply", default="", help="离线恢复：从实验目录已保存的 model_reply.txt 重新解析")
    parser.add_argument("--execute", action="store_true", help="与 --resume-reply 一起使用：恢复后继续执行与评分")
    args = parser.parse_args()
    if args.resume_reply and (args.dry_run or args.config):
        parser.error("恢复操作不得同时指定 --dry-run 或实验配置。")
    if args.execute and not args.resume_reply:
        parser.error("--execute 仅与 --resume-reply 一起使用。")
    if args.resume_reply:
        try:
            resume_reply(args.resume_reply, execute=args.execute)
        except (OSError, ConfigError, ModelOutputError, runner.RevisionSnapshotError, ValueError) as exc:
            raise SystemExit(f"恢复失败：{exc}") from None
        return
    if not args.config:
        parser.error("需要配置文件路径，或使用 --resume-reply <实验目录>")
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"配置文件读取失败：{exc}") from None
    if cfg.get("model_mode") == "local" or cfg.get("baseline_run") or cfg.get("task") in ("practice2", "practice3"):
        print("非 --dry-run 执行将授权本次实验推理。本机服务也可能加载模型、转发源码或计费，请先核对配置和账单。", flush=True)
    task = str(cfg.get("task") or "practice1").strip().lower()
    try:
        if task == "practice2":
            run_practice2(cfg, dry_run=args.dry_run)
        elif task == "practice3" or str(cfg.get("baseline_run") or "").strip():
            run_practice3(cfg, dry_run=args.dry_run)
        else:
            run_practice1(cfg, dry_run=args.dry_run)
    except (ModelCallError, PromptBudgetError, ConfigError, ModelOutputError, runner.RevisionSnapshotError, ValueError) as exc:
        raise SystemExit(f"实验失败：{exc}") from exc


if __name__ == "__main__":
    main()
