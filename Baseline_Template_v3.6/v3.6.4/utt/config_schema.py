"""实践 2/3 配置继承、差异预览、单变量审计与默认值兼容（后端统一口径）。

配置字段按审计策略分为四类（FIELD_CATEGORIES）：
- primary：直接改变模型输入、被测范围、测试/覆盖率/变异命令或质量度量口径的“主要变量”；
- run_control：超时、重试、流式开关、并发/worker 等运行控制参数（影响复现与执行，但不作为
  单变量实验的自变量；严格模式下同样不得静默变化，必须显式归因）；
- derived：由其他字段或项目检测结果派生的字段（如 scope_mode、test_dirs、plan_source、
  ollama_json、model_selection、dependencies）；
- metadata：仅用于标识/展示、不影响实际运行行为的字段（如 model_tag）。

约定：
- 未出现在覆盖字典中的键 = 继承基线；
- 显式 None = 回到系统默认值；
- 显式 "" / 0 / False / [] = 用户明确填写的值（不会被当成“未填写”）；
- 存在明确默认值的字段按规范化后的有效值比较；历史配置缺失且默认值无法确定时给出提示，
  不虚构历史配置，也不将其误判为目标变量变化。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

from . import aup_settings

# 从基线继承的完整字段集合（实践 3 严格单变量对照必须逐项继承）
INHERITABLE_KEYS = (
    "model_mode", "model", "model_tag", "model_selection", "endpoint", "local_protocol", "api_protocol", "api_policy", "api_mapping", "api_headers", "api_auth", "api_key_env", "ollama_json",
    "aup_transport",
    "temperature", "context_depth", "max_tokens", "max_prompt_chars", "api_timeout",
    "context_window", "model_retries", "retry_ambiguous", "retry_invalid_reply", "stream", "disable_thinking",
    "target_selection", "context_budget_tokens",
    "focus_files", "context_files", "requirements", "requirements_mode", "guidance",
    "defect_limit", "defect_seed",
    "framework", "test_dir", "test_dirs", "test_command", "baseline_command", "coverage_command",
    "mutation_command", "report_patterns", "scan_exclude", "run_exclude",
    "timeout_seconds", "coverage_timeout_seconds", "mutation_timeout_seconds",
    "mutmut_workers", "mutation_threads", "mutation_timeout_constant",
    "test_origin", "source_encoding", "project_dir", "scope_mode", "planning_batches",
    "dependencies",
) + aup_settings.AUP_KEYS

# 每次实验独立生成的元数据，不参与“单变量”比较
METADATA_KEYS = (
    "variant", "design_id", "design_role", "pair_id", "expected_n", "prompt_variant",
    "revision_round", "page", "sample_index", "prompt_sha256", "template", "sampled_at",
    "experiment_name", "display_name", "status", "status_history", "created_at", "started_at",
    "finished_at", "failure_stage", "failure_reason", "parent_experiment", "parent_attempt",
    "runs_root", "round_state", "model_telemetry", "token_usage", "model_calls",
    "defect_limit_source", "inherited_from", "strict_single_variable",
    "hardware_evidence", "platform_kind", "cloud_billing", "cloud_simulated", "cloud_provenance",
)

# 与 project_runner 保持一致的历史默认值（tests/test_v31_fix_audit.py 校验一致性，避免漂移）。
DEFAULT_RUN_EXCLUDE = ["target", "build", "dist", "htmlcov", ".nyc_output", ".pitest", "mutants"]
DEFAULT_SCAN_EXCLUDE = ["target", "build", "dist", "test", "tests", "coverage", "htmlcov", "bin", "obj"]
DEFAULT_REPORT_PATTERNS = [
    "**/target/site/jacoco/**/*", "**/pit-reports/**/*",
    "mutants/mutmut-cicd-stats.json", "mutants/mutmut-results.txt",
    "reports/**/*", "coverage.json", "**/surefire-reports/TEST-*.xml",
    "**/failsafe-reports/TEST-*.xml", "**/test-results/**/TEST-*.xml",
    "**/testng-results.xml", "**/test-output/testng-results.xml",
    "**/surefire-reports/testng-results.xml", "**/failsafe-reports/testng-results.xml",
    "**/target/site/jacoco/jacoco.xml", "**/build/reports/jacoco/**/*.xml",
    "**/pit-reports/**/mutations.xml",
    "**/lcov.info", "**/coverage/lcov.info", "**/coverage-final.json",
    "**/cobertura-coverage.xml", "**/coverage/cobertura-coverage.xml", "**/coverage.cobertura.xml",
    "**/stryker-report/mutation-report.json", "**/reports/mutation/mutation.json",
    "**/StrykerOutput/**/mutation-report.json",
    "gremlins.json", "**/gremlins.json",
    "**/mutants.out/outcomes.json",
    "**/TestResults/*.trx", "**/bin/**/*.trx",
    "**/cover.out", "cover.out", "**/coverage.out",
]

# 有明确默认值的字段（缺省按有效默认值比较；显式 None 表示重置为默认值）
DEFAULT_CONFIG = {
    "model_mode": "api",
    "model": "",
    "model_tag": "",
    "endpoint": "",
    "local_protocol": None,
    "api_protocol": None,
    "api_policy": None,
    "api_mapping": None,
    "api_headers": None,
    "aup_transport": None,
    "api_auth": "bearer",
    "api_key_env": "",
    "ollama_json": False,
    "temperature": 0,
    "context_depth": 1,
    "max_tokens": 4096,
    "max_prompt_chars": 60000,
    "api_timeout": 900,
    "context_window": None,
    "model_retries": 2,
    "retry_ambiguous": False,
    "retry_invalid_reply": True,  # Legacy API calls permitted one format correction.
    "stream": True,
    "disable_thinking": False,
    "focus_files": [],
    "context_files": None,
    "requirements": "",
    "requirements_mode": "spec",
    "guidance": "",
    "defect_limit": 20,
    "defect_seed": 0,
    "test_dir": "tests",
    "baseline_command": [],
    "report_patterns": DEFAULT_REPORT_PATTERNS,
    "scan_exclude": DEFAULT_SCAN_EXCLUDE,
    "run_exclude": DEFAULT_RUN_EXCLUDE,
    "timeout_seconds": 300,
    "coverage_timeout_seconds": 900,
    "mutation_timeout_seconds": 1800,
    "mutmut_workers": None,
    "mutation_threads": None,
    "mutation_timeout_constant": 3000,
    "test_origin": "",
    "planning_batches": [],
}

# 没有配置层默认值、需由项目检测/运行时决定的字段：基线缺失时提示历史默认未知，不虚构历史值。
UNKNOWN_DEFAULT_KEYS = (
    "framework", "test_command", "coverage_command", "mutation_command",
    "source_encoding", "project_dir", "dependencies",
)

UNSET = object()


def _clone(value):
    if isinstance(value, list):
        return [copy.deepcopy(item) for item in value]
    if isinstance(value, dict):
        return copy.deepcopy(value)
    return value


# ---------------------------------------------------------------------------
# 字段标签与审计分类
# ---------------------------------------------------------------------------

# 聚焦展示顺序沿用 v3.2 既有字段顺序（self_check 依赖 guidance 在 context_depth 之前），
# 新增/此前遗漏的可继承字段追加在末尾并全部纳入审计。
CONFIG_FIELD_DEFS = (
    ("model", "模型", "primary"),
    ("temperature", "temperature", "primary"),
    ("max_tokens", "max_tokens", "primary"),
    ("max_prompt_chars", "max_prompt_chars", "primary"),
    ("guidance", "guidance", "primary"),
    ("context_depth", "context_depth", "primary"),
    ("context_files", "上下文文件", "primary"),
    ("target_selection", "模块或函数范围", "primary"),
    ("context_budget_tokens", "范围上下文预算", "primary"),
    ("focus_files", "目标源码", "primary"),
    ("framework", "框架", "primary"),
    ("test_dir", "测试目录", "primary"),
    ("test_command", "测试命令", "primary"),
    ("coverage_command", "覆盖率命令", "primary"),
    ("mutation_command", "变异命令", "primary"),
    ("plan_source", "范围模式", "derived"),
    ("template_sha256", "模板代码指纹", "derived"),
    ("prompt_sha256", "提示词指纹", "derived"),
    ("model_mode", "模型来源", "primary"),
    ("endpoint", "API 地址", "primary"),
    ("local_protocol", "本机推理协议", "primary"),
    ("api_protocol", "外部 API 协议", "primary"),
    ("api_policy", "模型能力与费用约束", "run_control"),
    ("api_mapping", "接口协议与字段映射", "primary"),
    ("api_headers", "自定义非敏感请求头", "primary"),
    ("aup_transport", "AUP 传输会话模式", "derived"),
    ("api_auth", "API 认证头", "primary"),
    ("api_key_env", "密钥环境变量名", "primary"),
    ("requirements_mode", "需求模式", "primary"),
    ("requirements", "需求正文", "primary"),
    ("defect_limit", "缺陷注入条数", "primary"),
    ("defect_seed", "缺陷注入种子", "primary"),
    ("test_origin", "测试来源口径", "primary"),
    ("baseline_command", "基线命令", "primary"),
    ("timeout_seconds", "测试超时(秒)", "run_control"),
    ("coverage_timeout_seconds", "覆盖率超时(秒)", "run_control"),
    ("mutation_timeout_seconds", "变异超时(秒)", "run_control"),
    ("context_window", "模型上下文窗口", "primary"),
    ("model_retries", "模型重试次数", "run_control"),
    ("retry_ambiguous", "不确定故障自动重试", "run_control"),
    ("retry_invalid_reply", "允许一次格式修正请求", "run_control"),
    # ---- 此前遗漏、现全部纳入审计 ----
    ("api_timeout", "API 超时(秒)", "run_control"),
    ("stream", "流式响应", "run_control"),
    ("disable_thinking", "请求关闭思考", "primary"),
    ("scan_exclude", "扫描排除列表", "primary"),
    ("run_exclude", "执行排除列表", "primary"),
    ("report_patterns", "报告收集模式", "primary"),
    ("mutmut_workers", "mutmut 并发数", "run_control"),
    ("mutation_threads", "变异测试线程数", "run_control"),
    ("mutation_timeout_constant", "变异超时常量", "run_control"),
    ("source_encoding", "测试源码编码", "primary"),
    ("project_dir", "项目目录", "primary"),
    ("planning_batches", "计划批次", "primary"),
    ("model_tag", "模型标签", "metadata"),
    ("model_selection", "模型选择记录", "derived"),
    ("ollama_json", "Ollama JSON 模式", "derived"),
    ("test_dirs", "测试目录列表(派生)", "derived"),
    ("scope_mode", "范围模式(派生)", "derived"),
    ("dependencies", "依赖清单(派生)", "derived"),
    # ---- v3.3 AUP 云端 GPU 配置（仅 model_mode=aup 时生效） ----
    ("aup_gpu_selection", "AUP GPU 型号", "primary"),
    ("aup_gpu_count", "AUP GPU 数量", "primary"),
    ("aup_model_name", "AUP 模型名称", "primary"),
    ("aup_model_revision", "AUP 模型 revision", "primary"),
    ("aup_dtype", "AUP 推理精度", "primary"),
    ("aup_max_new_tokens", "AUP 最大输出 Token", "primary"),
    ("aup_do_sample", "AUP 采样开关", "primary"),
    ("aup_temperature", "AUP temperature", "primary"),
    ("aup_top_p", "AUP top_p", "primary"),
    ("aup_top_k", "AUP top_k", "primary"),
    ("aup_runtime_minutes", "AUP 运行时间(分钟)", "primary"),
    ("aup_max_credits", "AUP 单次积分上限", "primary"),
    ("aup_batch_mode", "AUP 批量模式", "primary"),
    ("aup_cache_strategy", "AUP 缓存策略", "run_control"),
    ("aup_allow_model_download", "AUP 允许模型下载", "run_control"),
    ("aup_auto_shutdown", "AUP 自动关机", "run_control"),
    ("aup_auto_restart", "AUP 自动重启", "run_control"),
    ("aup_task_timeout_seconds", "AUP 任务超时(秒)", "run_control"),
    ("aup_reserve_shutdown_seconds", "AUP 预留关机时间(秒)", "run_control"),
    # ---- v3.5.0：显式模型选择绑定与思考模式 ----
    ("aup_model_id", "AUP 动态模型 ID", "primary"),
    ("aup_model_source", "AUP 模型来源绑定", "primary"),
    ("aup_model_key", "AUP 模型选择键(派生)", "derived"),
    ("aup_thinking_mode", "AUP 思考模式", "primary"),
)

CONFIG_FIELDS = tuple((key, label, category in {"derived", "metadata"}) for key, label, category in CONFIG_FIELD_DEFS)
FIELD_LABELS = {key: label for key, label, _ in CONFIG_FIELD_DEFS}
FIELD_CATEGORIES = {key: category for key, _label, category in CONFIG_FIELD_DEFS}
PRIMARY_VARIABLE_KEYS = tuple(key for key, _label, category in CONFIG_FIELD_DEFS if category == "primary")
PRIMARY_VARIABLE_LABELS = {key: label for key, label, category in CONFIG_FIELD_DEFS if category == "primary"}
RUN_CONTROL_LABELS = {key: label for key, label, category in CONFIG_FIELD_DEFS if category == "run_control"}


def _audit_label(key: str) -> str:
    label = FIELD_LABELS.get(key, key)
    return label if key in label else f"{label}({key})"


def _labels_with_keys(keys) -> str:
    return "、".join(_audit_label(key) for key in keys)


def _endpoint_is_local(endpoint: str) -> bool:
    text = str(endpoint or "").strip().lower()
    return any(host in text for host in ("://localhost", "://127.0.0.1", "://[::1]", "://::1"))


def infer_model_mode(settings: dict) -> str:
    mode = str((settings or {}).get("model_mode") or "").strip().lower()
    if mode in {"local", "api", "aup"}:
        return mode
    if any(key in (settings or {}) for key in aup_settings.AUP_KEYS):
        return "aup"
    if (settings or {}).get("ollama_json"):
        return "local"
    endpoint = str((settings or {}).get("endpoint") or "")
    return "local" if endpoint and _endpoint_is_local(endpoint) else "api"


def _normalize_test_dir(value):
    if value is None or value == "":
        return value
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return value


def normalize_settings(raw) -> dict:
    """把任意版本（含 v3.0 旧实验/人工缺字段配置）的 run.json 归一化为统一有效口径。

    - 不修改输入；
    - 已知默认值字段缺省时补默认值（有效默认值）；
    - 无法确定历史默认值的字段保持缺省（不虚构），由差异比较给出提示；
    - 保留显式 "" / 0 / False / []。
    """
    raw = dict(raw or {})
    out = {}
    for key in INHERITABLE_KEYS:
        if key == "test_dir":
            if raw.get("test_dir") is not None:
                out["test_dir"] = raw["test_dir"]
            elif raw.get("test_dirs") is not None:
                out["test_dir"] = _normalize_test_dir(raw.get("test_dirs"))
            continue
        if key == "test_dirs":
            continue
        if key in raw and raw[key] is not None:
            out[key] = _clone(raw[key])
    if "requirements" not in out and isinstance(raw.get("requirements_text"), str):
        out["requirements"] = raw["requirements_text"]
    mode = infer_model_mode(raw)
    out["model_mode"] = mode
    if mode == "aup":
        out["retry_invalid_reply"] = False
    if mode == "local":
        if not out.get("local_protocol"):
            out["api_key_env"] = ""
            out["api_auth"] = "none"
        else:
            out.setdefault("api_auth", "none")
            out.setdefault("api_key_env", "")
    elif mode == "aup":
        out.update(api_auth="bearer", api_protocol=None, api_policy=None, api_mapping=None, api_headers=None)
        # AUP 云端：Token 只从服务端环境变量读取；不继承外部模型 endpoint / api_key_env
        out["api_key_env"] = ""
        out["endpoint"] = ""
        out["ollama_json"] = False
    else:
        if "api_key_env" not in out:
            out["api_key_env"] = str(raw.get("api_key_env") or "") if raw.get("api_key_env") is not None else ""
        out["ollama_json"] = False
    for key, default in DEFAULT_CONFIG.items():
        if key in {"ollama_json", "api_key_env", "model_mode"}:
            continue
        if key not in out:
            out[key] = _clone(default)
        elif out.get(key) is None and key not in {"context_files", "context_window",
                                                  "mutmut_workers", "mutation_threads"}:
            out[key] = _clone(default)
    for key in ("context_files", "context_window", "mutmut_workers", "mutation_threads"):
        out.setdefault(key, None)
    if out["requirements_mode"] not in {"spec", "exploratory"}:
        out["requirements_mode"] = "spec"
    if not out.get("test_origin"):
        out["test_origin"] = "source_inferred" if out["requirements_mode"] == "exploratory" else "requirement"
    # 派生字段统一由规范字段计算，避免继承过期派生值
    out["test_dir"] = _normalize_test_dir(out.get("test_dir", DEFAULT_CONFIG["test_dir"])) or ["tests"]
    out["test_dirs"] = list(out["test_dir"]) if isinstance(out["test_dir"], list) else [out["test_dir"]]
    out["scope_mode"] = "manual_focus" if out.get("focus_files") else "model_plan"
    out["ollama_json"] = out.get("local_protocol") == "ollama" if mode == "local" else False
    out["plan_source"] = "手动 focus_files" if out.get("focus_files") else "模型计划"
    if mode == "aup":
        if raw.get("aup_transport") == "attended_session":
            out["aup_transport"] = "attended_session"
            out["aup_model_source"] = "attended_session"
            out["model"] = str(raw.get("model") or raw.get("aup_model_name") or "").strip()
            out["aup_model_name"] = out["model"]
            out["aup_model_revision"] = str(raw.get("aup_model_revision") or "").strip()
            out["aup_dtype"] = str(raw.get("aup_dtype") or "bfloat16").strip()
            out["aup_model_id"] = str(raw.get("aup_model_id") or "").strip()
            out["max_tokens"] = int(raw.get("max_tokens") or raw.get("aup_max_new_tokens") or 2048)
            out["stream"] = False
            out["api_key_env"] = ""
            out["endpoint"] = ""
            out["ollama_json"] = False
        else:
            aup_norm = aup_settings.normalize_aup_settings(raw)
            for key in aup_settings.AUP_KEYS:
                out[key] = aup_norm.get(key)
            # 保持 model / max_tokens / stream 与 AUP 设置一致，供通用预算与记录复用
            out["model"] = str(aup_norm.get("aup_model_name") or "")
            out["max_tokens"] = aup_norm.get("aup_max_new_tokens")
            out["stream"] = False
            out["api_key_env"] = ""
            out["endpoint"] = ""
            out["ollama_json"] = False
    if isinstance(out.get("model_selection"), dict):
        out["model_selection"] = dict(out["model_selection"])
    return out


def _coerce_overrides(overrides) -> dict:
    return {str(k): v for k, v in dict(overrides or {}).items()}


def preset_credential(preset, target):
    """A preset authorizes a binding only for its own final transport and destination."""
    mode = target.get("model_mode")
    if mode not in ("api", "local") or mode != preset.get("model_mode"):
        return ""
    if mode == "local":
        if not target.get("endpoint") or any(target.get(k) != preset.get(k)
                                             for k in ("endpoint", "api_auth", "local_protocol")):
            return ""
    else:
        if not target.get("endpoint") or any(target.get(k) != preset.get(k)
                                             for k in ("endpoint", "api_auth", "api_mapping")):
            return ""
        if (target.get("api_protocol") or "chat-completions") != (preset.get("api_protocol") or "chat-completions"):
            return ""
    return str(preset.get("api_key_env") or "").strip()


def resolve_inheritance(baseline_raw, overrides, *, override_sources=None, credential_preset=None) -> tuple[dict, dict]:
    """由基线配置 + 显式覆盖解析最终配置。

    返回 (resolved_settings, provenance)。provenance[key] = {
        "source": "inherited" | "explicit" | "reset_default" | "default" | "unrecorded" | "normalized_local" | "preset" | "derived",
        "raw_present": bool, "baseline_value": ..., "value": ..., "known_default": bool
    }
    """
    raw = dict(baseline_raw or {})
    baseline_norm = normalize_settings(raw)
    resolved = {}
    provenance = {}
    for key in INHERITABLE_KEYS:
        if key == "test_dirs":
            resolved[key] = list(baseline_norm.get("test_dirs") or [])
            provenance[key] = {"source": "derived", "raw_present": key in raw and raw[key] is not None,
                               "baseline_value": resolved[key], "value": resolved[key],
                               "known_default": False, "derived_from": "test_dir"}
            continue
        raw_has = key in raw and raw[key] is not None
        if raw_has:
            resolved[key] = _clone(baseline_norm.get(key, raw.get(key)))
            provenance[key] = {"source": "inherited", "raw_present": True,
                               "baseline_value": resolved[key], "value": resolved[key],
                               "known_default": key in DEFAULT_CONFIG}
        elif key in DEFAULT_CONFIG:
            value = _clone(baseline_norm.get(key, DEFAULT_CONFIG[key]))
            resolved[key] = value
            provenance[key] = {"source": "default", "raw_present": False,
                               "baseline_value": value, "value": value,
                               "known_default": True}
        else:
            value = baseline_norm.get(key)
            resolved[key] = _clone(value)
            provenance[key] = {"source": "unrecorded", "raw_present": False,
                               "baseline_value": None, "value": value,
                               "known_default": False}
    overrides = _coerce_overrides(overrides)
    sources = dict(override_sources or {})
    for key, value in overrides.items():
        if key not in INHERITABLE_KEYS:
            continue
        if key == "test_dirs":
            # 派生别名：显式覆盖保留来源记录，但有效值仍由 test_dir 派生
            provenance[key] = {"source": sources.get(key, "explicit"), "raw_present": True,
                               "baseline_value": provenance.get(key, {}).get("baseline_value"),
                               "value": resolved.get("test_dirs"), "known_default": False,
                               "derived_from": "test_dir", "overridden_value": _clone(value),
                               "note": "派生字段，实际以 test_dir 为准"}
            continue
        if value is None:
            resolved[key] = _clone(DEFAULT_CONFIG.get(key))
            provenance[key] = {"source": "reset_default", "raw_present": True,
                               "baseline_value": baseline_norm.get(key), "value": resolved[key],
                               "known_default": key in DEFAULT_CONFIG}
        else:
            resolved[key] = _clone(value)
            provenance[key] = {"source": sources.get(key, "explicit"), "raw_present": True,
                               "baseline_value": baseline_norm.get(key), "value": _clone(value),
                               "known_default": key in DEFAULT_CONFIG}
    # 派生字段按规范字段/模型模式统一计算，避免继承过期派生值导致执行与预览不一致
    if resolved.get("test_dir") in (None, ""):
        resolved["test_dir"] = _clone(DEFAULT_CONFIG["test_dir"])
    resolved["test_dir"] = _normalize_test_dir(resolved.get("test_dir")) or ["tests"]
    resolved["test_dirs"] = list(resolved["test_dir"]) if isinstance(resolved["test_dir"], list) else [resolved["test_dir"]]
    if provenance.get("test_dirs", {}).get("raw_present"):
        provenance["test_dirs"]["value"] = resolved["test_dirs"]
    resolved["scope_mode"] = "manual_focus" if resolved.get("focus_files") else "model_plan"
    if "scope_mode" in provenance:
        provenance["scope_mode"] = {**provenance["scope_mode"], "source": "derived", "value": resolved["scope_mode"]}
    # Never inherit a credential binding when changing transport or destination.
    modes = (resolved.get("model_mode"), baseline_norm.get("model_mode"))
    if "local" in modes or "api" in modes:
        reset_source = "normalized_local" if "local" in modes else "service_changed"
        changed = any(resolved.get(k) != baseline_norm.get(k) for k in
                      ("model_mode", "endpoint", "local_protocol", "api_protocol", "api_auth", "api_mapping"))
        policy = baseline_norm.get("api_policy")
        if isinstance(policy, dict) and "limit" in policy:
            raise ValueError("原实验设置了无法强制执行的费用上限，禁止继承执行。")
        if ((changed or resolved.get("model") != baseline_norm.get("model"))
                and "api_policy" not in overrides and isinstance(policy, dict) and "rates" in policy):
            # Prices belong to the old service/model, not to the new target.
            resolved["api_policy"] = {k: v for k, v in policy.items() if k != "rates"} or None
            provenance["api_policy"] = {"source": reset_source, "value": resolved["api_policy"],
                                        "baseline_value": policy}
        if "api_key_env" not in overrides and (credential_preset or (changed and resolved.get("api_key_env"))):
            name = preset_credential(credential_preset or {}, resolved)
            resolved["api_key_env"] = name
            provenance["api_key_env"] = {"source": "preset" if name else reset_source, "value": name,
                                         "baseline_value": baseline_norm.get("api_key_env")}
        if changed and "api_headers" not in overrides and resolved.get("api_headers"):
            resolved["api_headers"] = None
            provenance["api_headers"] = {"source": reset_source, "value": None,
                                         "baseline_value": baseline_norm.get("api_headers")}
        if resolved.get("model_mode") != "local":
            resolved["local_protocol"] = None
    resolved["ollama_json"] = resolved.get("model_mode") == "local" and resolved.get("local_protocol") == "ollama"
    if "ollama_json" in provenance:
        provenance["ollama_json"] = {**provenance["ollama_json"], "source": "derived",
                                     "value": resolved["ollama_json"]}
    resolved["plan_source"] = "手动 focus_files" if resolved.get("focus_files") else "模型计划"
    return resolved, provenance


# ---------------------------------------------------------------------------
# 差异比较（有效值 + 来源/默认值区分）
# ---------------------------------------------------------------------------

def _normalize_compare(key, value):
    """比较前做无害归一化（不改变字段语义，只消除表示形式差异）。"""
    if key == "test_dir":
        if value is None or value == "":
            return value
        if isinstance(value, str):
            return [value]
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value]
        return value
    if key == "test_dirs":
        return _normalize_test_dir(value)
    if key == "requirements" and isinstance(value, str):
        return value.strip()
    if key == "endpoint" and isinstance(value, str):
        return value.strip().rstrip("/")
    if key == "api_protocol":
        return None if value in (None, "", "chat-completions") else str(value).strip()
    if key in {"model", "api_key_env", "model_tag"} and isinstance(value, str):
        return value.strip()
    if key == "requirements_mode" and isinstance(value, str):
        return value.strip().lower()
    if key == "test_origin" and isinstance(value, str):
        return value.strip().casefold().replace("-", "_")
    if key == "model_selection":
        if isinstance(value, dict):
            return {"model": str(value.get("model") or "").strip()}
        if value is None:
            return None
        return value
    if key == "plan_source" and isinstance(value, str):
        text = value.strip()
        if text.startswith("手动"):
            return "manual_focus"
        if text.startswith("模型计划") or text.startswith("模型规划"):
            return "model_plan"
    if key.startswith("aup_"):
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            return value.strip()
    return value


def _canonical(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _display(value, key=""):
    if key == "api_mapping":
        if value is None:
            return "默认协议"
        import hashlib
        return "自定义 JSON · SHA-256 " + hashlib.sha256(_canonical(value).encode()).hexdigest()[:16]
    if key == "requirements" and value == "":
        return "明确为空"
    if value is None or value == "":
        return "未记录"
    text = _canonical(value)
    if key.endswith("_sha256") and len(text) == 64:
        return text[:12] + "…"
    return text if len(text) <= 96 else text[:93] + "…"


def _config_value(settings, key):
    if key == "template_sha256":
        template = settings.get("template")
        if isinstance(template, dict) and template.get("sha256"):
            return template["sha256"]
        environment = settings.get("environment")
        if isinstance(environment, dict):
            return environment.get("template_sha256") or ""
        return ""
    if key == "plan_source":
        value = settings.get(key)
        if value:
            return value
        role = str(settings.get("scope_mode") or "")
        return {"manual_focus": "手动 focus_files", "model_plan": "模型计划"}.get(role, "")
    return settings.get(key)


def _effective_for_key(raw, norm, key):
    """按统一口径取某个字段的有效值（供比较与显示）。"""
    if key == "template_sha256":
        return _config_value(raw or {}, key)
    if key == "prompt_sha256":
        value = (raw or {}).get("prompt_sha256")
        return value if value is not None else None
    if key == "plan_source":
        return "手动 focus_files" if norm.get("focus_files") else "模型计划"
    if key == "scope_mode":
        return "manual_focus" if norm.get("focus_files") else "model_plan"
    if key == "test_dirs":
        return _normalize_test_dir(norm.get("test_dir")) or ["tests"]
    if key == "ollama_json":
        return norm.get("local_protocol") == "ollama" if norm.get("model_mode") == "local" else False
    if key == "model_selection":
        return {"model": str(norm.get("model") or "").strip()}
    if key in {"framework", "test_command", "coverage_command", "mutation_command",
               "source_encoding", "project_dir", "dependencies"}:
        return norm.get(key)
    return norm.get(key)


def _baseline_recorded(raw, key):
    if key in {"template_sha256", "prompt_sha256"}:
        return bool(_config_value(raw or {}, key))
    return key in (raw or {}) and (raw or {}).get(key) is not None


def config_changes(before, after, *, explicit_overrides=None, after_provenance=None):
    """逐项比较两份配置，输出可直接渲染的差异行（保留旧接口字段并补充分类/来源）。"""
    before = dict(before or {}) if before is not None else {}
    after = dict(after or {}) if after is not None else {}
    explicit = set(explicit_overrides or [])
    before_norm = normalize_settings(before)
    after_norm = normalize_settings(after)
    changes = []
    for key, label, derived in CONFIG_FIELDS:
        category = FIELD_CATEGORIES[key]
        left = _normalize_compare(key, _effective_for_key(before, before_norm, key))
        right = _normalize_compare(key, _effective_for_key(after, after_norm, key))
        if key == "endpoint" and (before_norm.get("api_mapping") is not None or after_norm.get("api_mapping") is not None
                                   or before_norm.get("api_protocol") in ("anthropic-messages", "gemini-generate-content")
                                   or after_norm.get("api_protocol") in ("anthropic-messages", "gemini-generate-content")):
            left, right = (str(item.get(key) or "").strip() for item in (before_norm, after_norm))
        before_recorded = _baseline_recorded(before, key)
        after_recorded = key in after and after[key] is not None
        known_default = key in DEFAULT_CONFIG
        special_known = key in {"template_sha256", "prompt_sha256"}
        unknown_baseline = False
        if special_known:
            known = bool(left and right)
            changed = known and _canonical(left) != _canonical(right)
        elif known_default or key in {"scope_mode", "test_dirs", "plan_source", "ollama_json", "model_selection"}:
            changed = _canonical(left) != _canonical(right)
        elif before_recorded:
            changed = _canonical(left) != _canonical(right)
        else:
            # 基线未记录且无明确默认值：不得虚构历史配置
            unknown_baseline = True
            if explicit_overrides is not None:
                treated_explicit = key in explicit
            else:
                # 未提供显式覆盖集合（直接调用 diff/audit）时，以候选是否填写了非空值判断
                treated_explicit = key in after and after.get(key) is not None
            if treated_explicit:
                # 基线未记录历史默认值：显式给出非默认值时按变化处理并提示
                changed = _canonical(left) != _canonical(right) and right not in (None, "", [], {})
            else:
                # 继承/项目检测得到的缺省有效值不虚构为历史配置，也不视为用户造成的变更
                changed = False
        # 展示值保留“基线原始记录/未记录”的区分；同时给出有效值用于准确比较
        raw_left = before.get(key) if key in before and before[key] is not None else None
        raw_right = after.get(key) if key in after and after[key] is not None else None
        if key in {"template_sha256", "prompt_sha256", "plan_source", "scope_mode", "test_dirs"}:
            raw_left = _config_value(before, key) if before_recorded or key in {"plan_source", "scope_mode", "test_dirs"} else None
            raw_right = _config_value(after, key) if after_recorded or key in {"plan_source", "scope_mode", "test_dirs"} else None
            if key == "scope_mode":
                raw_left = before.get("scope_mode") or ("manual_focus" if before_norm.get("focus_files") else "model_plan")
                raw_right = after.get("scope_mode") or ("manual_focus" if after_norm.get("focus_files") else "model_plan")
            if key == "test_dirs":
                raw_left = _normalize_test_dir(before.get("test_dir") or before.get("test_dirs")) if before.get("test_dir") is not None or before.get("test_dirs") is not None else None
                raw_right = _normalize_test_dir(after.get("test_dir") or after.get("test_dirs")) if after.get("test_dir") is not None or after.get("test_dirs") is not None else None
        before_text = _display(raw_left, key)
        after_text = _display(raw_right, key)
        before_effective = _normalize_compare(key, _effective_for_key(before, before_norm, key))
        after_effective = _normalize_compare(key, _effective_for_key(after, after_norm, key))
        b_source = "recorded" if before_recorded else ("default" if known_default else "unrecorded")
        if after_provenance and key in after_provenance:
            a_source = after_provenance[key].get("source", "effective")
        else:
            a_source = "recorded" if after_recorded else ("default" if known_default else "unrecorded")
        before_eff_text = _display(before_effective, key)
        after_eff_text = _display(after_effective, key)
        if not before_recorded and known_default:
            before_eff_text += "（默认值）"
        if not after_recorded and known_default:
            after_eff_text += "（默认值）"
        if key == "requirements":
            if before.get("_requirements_unknown"):
                before_effective = None
                before_text = before_eff_text = "无法核实"
                b_source = "unrecorded"
                unknown_baseline = True
                changed = False
            if after.get("_requirements_unknown"):
                after_effective = None
                after_text = after_eff_text = "无法核实"
                a_source = "unrecorded"
                changed = False
        changes.append({
            "key": key, "label": label, "category": category, "derived": derived,
            "changed": bool(changed),
            "before": before_effective, "after": after_effective,
            "before_text": before_text, "after_text": after_text,
            "before_effective": before_effective, "after_effective": after_effective,
            "before_effective_text": before_eff_text, "after_effective_text": after_eff_text,
            "before_source": b_source, "after_source": a_source,
            "known_default": bool(known_default), "baseline_unknown": bool(unknown_baseline),
        })
    return changes


def diff_configuration(before_raw, after_raw, *, explicit_overrides=None, after_provenance=None):
    """面向实践 3 预检/执行的完整配置差异（含分类、有效值、来源与未知历史默认提示）。"""
    changes = config_changes(before_raw, after_raw, explicit_overrides=explicit_overrides,
                             after_provenance=after_provenance)
    changed_rows = [row for row in changes if row["changed"]]
    changed_primary = [row["key"] for row in changed_rows if row["category"] == "primary"]
    changed_run_control = [row["key"] for row in changed_rows if row["category"] == "run_control"]
    changed_derived = [row["key"] for row in changed_rows if row["category"] == "derived"]
    changed_metadata = [row["key"] for row in changed_rows if row["category"] == "metadata"]
    unknown_fields = [row["key"] for row in changes if row.get("baseline_unknown")]
    warnings = []
    for row in changed_rows:
        key = row["key"]
        if key == "template_sha256":
            warnings.append("模板代码指纹不同：两轮使用了不同版本的模板核心，结果差异可能来自代码改动。")
        elif key in {"model", "model_mode", "endpoint", "local_protocol", "api_protocol", "api_mapping", "api_auth", "api_key_env"}:
            warnings.append(f"模型来源/模型发生变化（{_audit_label(key)}）：需确认这是否为预期变量。")
        elif key == "requirements_mode":
            warnings.append("需求模式变化（spec/exploratory）：断言可追溯率等指标口径不同，不可直接比较。")
        elif key in {"focus_files", "context_files", "context_depth"}:
            warnings.append(f"上下文/目标源码变化（{_audit_label(key)}）：提示词范围不同。")
        elif key == "requirements":
            warnings.append("需求正文发生变化（requirements）：模型提示词输入已改变，需确认这是否为预期变量。")
        elif key in {"run_exclude", "scan_exclude"}:
            warnings.append(f"文件范围/排除列表变化（{_audit_label(key)}）：被测范围或提示词上下文不同。")
        elif row["category"] == "run_control":
            warnings.append(f"运行控制参数发生变化（{_audit_label(key)}）：影响执行与复现，严格模式同样要求显式归因。")
        elif row["category"] == "metadata":
            warnings.append(f"元数据字段变化（{_audit_label(key)}）：不影响运行行为，仅记录。")
    for key in UNKNOWN_DEFAULT_KEYS:
        row = next((item for item in changes if item["key"] == key), None)
        if not row or not row.get("baseline_unknown"):
            continue
        if row["changed"]:
            warnings.append(f"字段 {_audit_label(key)} 在基线中未记录（历史默认值未知），"
                            f"本次显式设置为 {row['after_effective_text']}，按配置变化处理。")
        elif row["after_effective"] not in (None, "", [], {}):
            warnings.append(f"字段 {_audit_label(key)} 在基线中未记录（历史默认值未知），"
                            f"候选实际生效值为 {row['after_effective_text']}；未将其虚构为历史配置或计为变更。")
    return {
        "rows": changes,
        "changed_rows": changed_rows,
        "changed_primary": changed_primary,
        "changed_run_control": changed_run_control,
        "changed_derived": changed_derived,
        "changed_metadata": changed_metadata,
        "changed_behavior": changed_primary + changed_run_control,
        "changed_primary_labels": [PRIMARY_VARIABLE_LABELS.get(k, k) for k in changed_primary],
        "changed_run_control_labels": [RUN_CONTROL_LABELS.get(k, k) for k in changed_run_control],
        "changed_metadata_labels": [FIELD_LABELS.get(k, k) for k in changed_metadata],
        "unknown_baseline_fields": unknown_fields,
        "warnings": warnings,
        "before_normalized": normalize_settings(before_raw),
        "after_normalized": normalize_settings(after_raw),
    }


def audit_single_variable(before_raw, after_raw, *, strict=True, expected_variable="",
                          explicit_overrides=None, after_provenance=None):
    """单变量审计：严格模式阻止主变量或运行控制参数的非预期变化；自由模式只记录与警告。"""
    diff = diff_configuration(before_raw, after_raw, explicit_overrides=explicit_overrides,
                              after_provenance=after_provenance)
    changed_primary = list(diff["changed_primary"])
    changed_run_control = list(diff["changed_run_control"])
    expected = str(expected_variable or "").strip()
    violations = []
    warnings = list(diff["warnings"])
    uncertain = any((side or {}).get("_requirements_unknown") for side in (before_raw, after_raw))
    revision = any(is_feedback_revision(side) for side in (before_raw, after_raw))
    for condition, message in ((uncertain, UNKNOWN_REQUIREMENTS_NOTE), (revision, REVISION_NOTE)):
        if condition:
            (violations if strict else warnings).append(message)
    if diff["changed_metadata"]:
        warnings.append("元数据字段变化（不影响运行行为）："
                        + "、".join(_audit_label(k) for k in diff["changed_metadata"]))
    if strict:
        if expected:
            if expected not in PRIMARY_VARIABLE_LABELS:
                violations.append(f"预期的单变量 {_audit_label(expected)} 不是可比较的主变量。")
                unexpected_primary = list(changed_primary)
            else:
                if expected not in changed_primary:
                    violations.append(f"预期只修改 {_audit_label(expected)}，但实际未修改该变量。")
                unexpected_primary = [key for key in changed_primary if key != expected]
            if unexpected_primary:
                violations.append("严格单变量模式阻止：预期只修改 "
                                  f"{_audit_label(expected)}，但还修改了 {_labels_with_keys(unexpected_primary)}。")
            if changed_run_control:
                violations.append("严格单变量模式阻止：除预期主变量外还修改了运行控制参数（"
                                  f"{_labels_with_keys(changed_run_control)}）。")
        else:
            if len(changed_primary) == 0:
                if changed_run_control:
                    violations.append("严格单变量模式阻止：未修改任何主变量，但修改了运行控制参数（"
                                      f"{_labels_with_keys(changed_run_control)}）。")
                else:
                    violations.append("严格单变量模式阻止：未确认任何主变量发生变化。")
            elif len(changed_primary) > 1:
                violations.append("严格单变量模式阻止：同时修改了 "
                                  f"{len(changed_primary)} 个主变量（{_labels_with_keys(changed_primary)}）。")
            if changed_run_control:
                violations.append("严格单变量模式阻止：同时修改了运行控制参数（"
                                  f"{_labels_with_keys(changed_run_control)}），运行参数变化也必须显式归因。")
        audit_ok = not violations
    else:
        # 自由对比模式：允许多变量，但完整保留差异与归因警告
        if len(changed_primary) > 1:
            warnings.append("自由对比模式：本次同时修改了 "
                            f"{len(changed_primary)} 个主变量（{_labels_with_keys(changed_primary)}），单变量归因不成立。")
        if len(changed_primary) == 0 and not uncertain and not revision:
            warnings.append("配置与基线的主变量完全相同；除非只做重复采样，否则没有可归因的变量变化。")
        if changed_run_control:
            warnings.append("自由对比模式：同时修改了运行控制参数（"
                            f"{_labels_with_keys(changed_run_control)}），单变量归因不成立，但已完整记录差异。")
        if expected:
            if expected not in PRIMARY_VARIABLE_LABELS:
                violations.append(f"声明的预期变量 {_audit_label(expected)} 不是可比较的主变量。")
            else:
                unexpected = [key for key in changed_primary if key != expected]
                if unexpected:
                    violations.append(f"声明的预期变量为 {_audit_label(expected)}，但还修改了 "
                                      + "、".join(_audit_label(k) for k in unexpected) + "。")
                elif expected not in changed_primary:
                    violations.append(f"声明的预期变量为 {_audit_label(expected)}，但实际未修改该变量。")
        audit_ok = not violations
    return {
        "requirements_unknown": uncertain, "feedback_revision": revision,
        "strict": bool(strict),
        "ok": bool(audit_ok),
        "expected_variable": expected,
        "changed_primary": changed_primary,
        "changed_primary_labels": [PRIMARY_VARIABLE_LABELS.get(k, k) for k in changed_primary],
        "changed_run_control": changed_run_control,
        "changed_run_control_labels": [RUN_CONTROL_LABELS.get(k, k) for k in changed_run_control],
        "changed_derived": diff["changed_derived"],
        "changed_metadata": diff["changed_metadata"],
        "changed_behavior": diff["changed_behavior"],
        "unknown_baseline_fields": diff["unknown_baseline_fields"],
        "violations": violations,
        "warnings": warnings,
        "diff": diff,
    }


def classify_baseline_role(settings: dict) -> dict:
    """把实验分类为原始基线 / 改进实验 / 对比实验 / 重复采样，供基线下拉框分组。"""
    settings = settings or {}
    role = str(settings.get("design_role") or "baseline").strip()
    round_no = int(settings.get("revision_round") or 0)
    variant = str(settings.get("variant") or "")
    if role == "revision" or round_no > 0 or "-Rev" in variant or "-R" in variant and "-Fix" in variant:
        category = "revision"
        label = f"改进实验 R{round_no or 1}"
    elif role == "comparison":
        category = "comparison"
        label = "对比实验"
    elif role == "sample" or settings.get("sample_index") is not None:
        category = "sample"
        label = "重复采样"
    elif role == "baseline":
        category = "baseline"
        label = "原始基线"
    else:
        category = "other"
        label = role or "其他"
    return {"category": category, "label": label, "role": role, "revision_round": round_no,
            "group_rank": {"baseline": 0, "revision": 1, "comparison": 2, "sample": 3, "other": 4}.get(category, 4)}


UNKNOWN_REQUIREMENTS_NOTE = "无法核实需求正文，不能判定单变量对照。"
REVISION_NOTE = ("实践 2 修订包含执行反馈和原测试稿，人工改进目标（如有）也会影响提示词。"
                 "不能将差异归因到单个因素。")


def is_feedback_revision(settings):
    settings = settings or {}
    return (settings.get("design_role") == "revision"
            or settings.get("revision_round") not in (None, "", 0, "0")
            or settings.get("prompt_source") == "模型改进反馈")


def bind_requirements(settings, directory):
    """Only reconcile sources from one directory. Empty text is positive evidence."""
    raw = dict(settings)
    candidates = [raw.pop(k) for k in ("requirements", "requirements_text") if k in raw]
    raw.pop("_requirements_unknown", None)
    path = Path(directory) / "requirements.txt"
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if path.is_symlink() or not path.is_file() or info.st_nlink != 1 or info.st_size > 16 * 1024 * 1024:
                raise ValueError("Invalid requirements snapshot")
            candidates.append(path.read_text(encoding="utf-8-sig"))
        if not candidates or not all(isinstance(v, str) for v in candidates):
            raise ValueError("Missing or invalid requirements")
        values = {v.replace("\r\n", "\n").replace("\r", "\n").strip() for v in candidates}
        if len(values) != 1:
            raise ValueError("Conflicting requirements")
        raw["requirements"] = values.pop()
    except (OSError, ValueError):
        raw["_requirements_unknown"] = True
    return raw


def read_experiment_config(experiment_dir) -> dict:
    """读取基线实验配置：优先 run.json，补充 requirements.txt 文本（旧实验兼容）。"""
    experiment = Path(experiment_dir)
    raw = {}
    path = experiment / "run.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                raw = data
        except (OSError, ValueError):
            raw = {}
    # A merged run saves the materialized file list in run.json. Inherit
    # automatic mode only when the companion record confirms that exact list.
    # The report and revision code still read the original run and its files.
    if isinstance(raw.get("context_files"), list):
        selection = experiment / "context_selection.json"
        try:
            if (selection.is_file() and selection.resolve() == selection.absolute()
                    and selection.stat().st_nlink == 1):
                evidence = json.loads(selection.read_bytes())
                if (isinstance(evidence, dict) and evidence.get("mode") == "自动"
                        and isinstance(evidence.get("files"), list)
                        and all(isinstance(item, dict) and isinstance(item.get("file"), str)
                                for item in evidence["files"])
                        and [item["file"] for item in evidence["files"]] == raw["context_files"]):
                    raw["context_files"] = None
        except (OSError, ValueError, RuntimeError):
            pass
    return bind_requirements(raw, experiment) if raw else {}
