"""v3.3 系统服务边界：环境健康、模型档案与离线模拟校验、结果导出、实验筛选。

把新增的只读/导出/校验逻辑从 app.py 与 runner_bridge.py 中独立出来，
避免两个大模块继续膨胀；不改变既有实验执行路径与公开接口。
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import socket
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config as cfg
from . import runner_bridge as bridge
from . import comparison_export
from utt.sanitize import csv_row_writer
from utt import languages as langs
from utt import aup_status as utt_aup_status
from utt import aup_timing as utt_aup_timing
from utt import model_lab as ml
from utt.model_capabilities import advertised_capabilities

TOOL_SUGGESTIONS = {
    "java": "安装 JDK 17/21+ 并确保 java 在 PATH；否则 Java 项目只能静态识别，无法真实执行。",
    "mvn": "安装 Maven 3.9+ 并确保 mvn/mvn.cmd 可执行；也可在项目内提供 Maven Wrapper。",
    "gradle": "安装 Gradle 或为项目提供 gradlew/gradlew.bat；当前 Gradle 构建未真实验证。",
    "node": "安装 Node.js 20/22+ 并确保 node 在 PATH；JS/TS 测试需要 Node 运行时。",
    "npm": "随 Node.js 安装 npm，并在项目内声明 package.json 脚本。",
    "npx": "随 npm 安装 npx；离线环境优先在项目内安装测试/覆盖率工具。",
    "go": "安装 Go 工具链并确保 go 在 PATH。",
    "cargo": "安装 Rust/Cargo 并确保 cargo 在 PATH。",
    "cargo-mutants": "如需 Rust 变异测试，请用户确认后单独安装 cargo-mutants；系统不会自动安装。",
    "gremlins": "如需 Go 变异测试，请用户确认后单独安装 Gremlins；系统不会自动安装。",
    "dotnet": "安装 .NET SDK 8+ 并确保 dotnet 在 PATH。",
    "pytest": "在模板 Python 环境安装 pytest（以及项目需要的依赖）。",
    "coverage": "如需 Python 行/分支覆盖率，安装 coverage.py。",
    "mutmut": "如需 Python 变异测试，请用户确认后单独安装 mutmut；系统不会自动安装。",
}

EXECUTION_SECURITY_NOTICE = (
    "执行不可信项目会运行其构建脚本与测试命令。平台使用临时副本、净化环境变量并支持取消进程树，"
    "但不提供强沙箱；请仅在可信项目或隔离环境中运行，系统不会自动安装系统工具链。"
)

REAL_CONNECTIVITY_NOTE = (
    "保存模型档案时自动检查配置，不访问模型服务。"
    "点击“检查连通性”可读取模型列表，不执行推理。"
)


def _default_port_in_use() -> bool:
    port = int(cfg.DEFAULT_PORT)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        probe.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        try:
            probe.close()
        except OSError:
            pass


_TOOL_DIRS = ("JAVA_HOME", "GRADLE_HOME", "MAVEN_HOME", "M2_HOME", "NODE_HOME",
              "GOROOT", "GOPATH", "GOBIN", "CARGO_HOME", "RUSTUP_HOME", "DOTNET_ROOT")
_tool_refresh_lock = threading.Lock()
_loaded_dirs = set()


def _read_tool_settings():
    """Read only persisted tool locations, never import the entire registry environment."""
    import winreg

    def read(hive, path):
        values = {}
        with winreg.OpenKey(hive, path) as key:
            for name in ("PATH", *_TOOL_DIRS):
                try:
                    value, kind = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    continue
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value.strip():
                    values[name] = value.strip()
        return values

    machine = read(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")
    try:
        user = read(winreg.HKEY_CURRENT_USER, "Environment")
    except FileNotFoundError:
        user = {}
    return machine, user


def _refresh_windows_tools():
    """Update the desktop process so Windows executable lookup and child tasks agree."""
    from utt.sanitize import clean_subprocess_env
    machine, user = _read_tool_settings()
    if not machine.get("PATH"):
        raise ValueError("Missing system PATH")
    base = clean_subprocess_env()
    for key in _loaded_dirs:
        base.pop(key, None)
    base["PATH"] = ""

    def expand(text):
        return re.sub(r"%([^%]+)%", lambda m: base.get(m[1].upper(), m[0]), text)

    dirs = {}
    for settings in (machine, user):
        for key in _TOOL_DIRS:
            if key in settings:
                dirs[key] = base[key] = expand(settings[key])
        path = expand(settings.get("PATH", ""))
        base["PATH"] = ";".join(filter(None, (base["PATH"], path)))
    entries = [item.strip().strip('"') for item in base["PATH"].split(";")]
    path = ";".join(dict.fromkeys(item for item in entries if os.path.isabs(item)))
    if not path or any(len(v) >= 32767 or "\0" in v for v in (path, *dirs.values())):
        raise ValueError("Invalid tool environment")
    # Keep process-only overrides unless a previously loaded setting was removed.
    for key in _loaded_dirs.difference(dirs):
        os.environ.pop(key, None)
    os.environ.update(dirs, PATH=path)
    _loaded_dirs.clear()
    _loaded_dirs.update(dirs)


def environment_health(*, serving_port: int | None = None, desktop: bool = False) -> dict[str, Any]:
    """汇总环境健康状态、工具链版本、缺失建议与首次使用引导（只读、不安装工具）。"""
    path_refreshed = None
    if desktop and sys.platform == "win32":
        with _tool_refresh_lock:
            try:
                _refresh_windows_tools()
                path_refreshed = True
            except (OSError, ValueError):
                path_refreshed = False
    snapshot = langs.tool_snapshot(refresh=True)
    available, versions = snapshot["available"], snapshot["versions"]
    missing = sorted(k for k, state in snapshot["status"].items() if state == "missing")
    suggestions = [{"tool": name, "suggestion": TOOL_SUGGESTIONS.get(name, "按需安装该工具；系统不会自动修改全局环境。")}
                   for name in missing]
    template_dir = Path(cfg.TEMPLATE_DIR)
    data_dir = Path(cfg.DATA_DIR)
    checks: list[dict[str, Any]] = []

    def add(name: str, label: str, ok: bool, detail: str, severity: str = "error") -> None:
        checks.append({"name": name, "label": label, "ok": bool(ok),
                       "severity": "ok" if ok else severity, "detail": detail})

    template_ok = template_dir.is_dir() and (template_dir / "project_runner.py").is_file()
    add("template", "模板核心目录", template_ok,
        str(template_dir) if template_ok else f"未找到模板目录或 project_runner.py：{template_dir}")
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        import tempfile
        with tempfile.NamedTemporaryFile(dir=data_dir, prefix=".write_probe_") as probe:
            probe.write(b"ok")
        writable = True
    except OSError as exc:
        writable = False
        detail = str(exc)
    add("data_dir", "独立数据目录可写", writable, detail if not writable else f"数据目录：{data_dir}")
    python_info = f"Python {sys.version.split()[0]}"
    add("python", "Python 运行时", bool(sys.executable), python_info)
    port = int(cfg.DEFAULT_PORT)
    # A request received on this port already proves that this server is listening.
    # Standalone checks and requests on another port still need a bind probe.
    port_warning = None
    if serving_port == port:
        port_detail = f"本服务正在使用端口 {port}，运行正常。"
    elif _default_port_in_use():
        port_warning = f"默认端口 {port} 被占用或无法绑定，请检查监听进程或设置 UTT_PORT。"
        port_detail = port_warning
    else:
        port_detail = f"默认端口 {port} 可用。"
    add("port", "默认端口检查", port_warning is None, port_detail, severity="warning")
    add("server_mode", "运行模式与访问控制", not cfg.SERVER_MODE or bool(cfg.ACCESS_TOKEN),
        "服务器模式且已设置访问口令" if cfg.SERVER_MODE and cfg.ACCESS_TOKEN else
        ("服务器模式缺少访问口令" if cfg.SERVER_MODE else
         "本机回环模式（默认仅监听本机，请勿直接暴露到公网）"))
    warnings: list[str] = []
    if cfg.SERVER_MODE and not cfg.ACCESS_TOKEN:
        warnings.append("服务器模式未设置 UTT_ACCESS_TOKEN。")
    if port_warning:
        warnings.append(port_warning)
    if missing:
        warnings.append("部分可选工具未安装：缺失项只影响对应语言/阶段，不会伪造结果，也不会自动安装。")
    return {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "path_refreshed": path_refreshed,
        "overall_ok": all(item["ok"] for item in checks if item["severity"] == "error"),
        "checks": checks,
        "warnings": warnings,
        "tools_available": available,
        "tool_status": snapshot["status"],
        "tool_versions": versions,
        "missing_tools": missing,
        "tool_suggestions": suggestions,
        "python_version": sys.version.split()[0],
        "template_version": getattr(bridge.runner, "TEMPLATE_VERSION", "3.5.5"),
        "template_dir": str(template_dir),
        "data_dir": str(data_dir),
        "default_port": port,
        "server_mode": bool(cfg.SERVER_MODE),
        "auth_required": bool(cfg.ACCESS_TOKEN),
        "docker_available": bool(os.environ.get("PATH")) and _which_docker(),
        "docker_policy": "本平台不会自动启动 Docker 或安装系统软件；Docker 配置仅作为可选手动部署示例。",
        "language_capabilities": langs.capability_matrix(available).get("languages", []),
        "security_notice": EXECUTION_SECURITY_NOTICE,
        "real_connectivity_note": REAL_CONNECTIVITY_NOTE,
        "first_run_steps": [
            "确认工具链与环境健康（缺失工具按建议由用户自行安装，不强制安装无关工具）。",
            "在“模型配置管理”添加本地或外部模型，保存时自动检查配置。需要时可点击“检查连通性”。",
            "在“新建实验”扫描/上传项目，确认自动识别的语言、框架、测试命令，必要时手动修改。",
            "先预检配置与提示词预算，再提交任务；在“任务日志”查看阶段耗时与取消/重试。",
            "在“实验与报告”查看结果、对比并导出 JSON/CSV/Markdown。",
        ],
    }


def _which_docker() -> bool:
    import shutil
    return bool(shutil.which("docker") or shutil.which("docker.exe"))


def model_profiles() -> dict[str, Any]:
    """返回模型配置档案（预设 + 能力声明 + 离线模拟结果 + 真实验证入口说明）。"""
    presets = bridge.get_presets()["presets"]
    profiles = []
    for preset in presets:
        settings_for_validation = {
            key: preset.get(key) for key in
            ("id", "label", "model_mode", "endpoint", "model", "local_protocol", "api_protocol", "api_mapping", "api_headers", "api_auth", "api_key_env", "max_tokens",
             "temperature", "context_window", "notes")
        }
        settings_for_validation["stream"] = (
            settings_for_validation.get("api_mapping") is None
            and preset.get("api_protocol") not in ("anthropic-messages", "gemini-generate-content")
            and preset.get("local_protocol") != "ollama"
        )
        simulation = ml.simulate_connectivity(settings_for_validation, capabilities=preset.get("capabilities"), profile_only=True)
        profiles.append({
            **preset,
            "category": "local" if preset.get("model_mode") == "local" else "external",
            "capabilities_advertised": advertised_capabilities(
                preset.get("capabilities"), model_mode=preset.get("model_mode", "api"),
                endpoint=preset.get("endpoint", "")),
            "simulation": simulation,
        })
    return {
        "profiles": profiles,
        "source": str(cfg.MODEL_PRESETS_FILE),
        "secret_policy": "档案只保存密钥环境变量名（api_key_env），不保存真实 API Key；真实 Key 不进入日志、前端持久化、导出或发布包。",
        "simulation_policy": REAL_CONNECTIVITY_NOTE,
        "real_verification_entry": {
            "template_cli": "python run_experiment.py <config.json>（显式配置真实模型并设置密钥环境变量）",
            "template_notebook": "universal_project_test.ipynb 的模型配置单元格",
            "executed_in_this_release": False,
        },
    }


def simulate_model_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """对用户提供的模型配置执行离线模拟校验；密钥仅用于本次内存校验，不保存、不回显。"""
    if not isinstance(payload, dict):
        return {"ok": False, "simulated": True, "network_called": False,
                "errors": ["请求体须为 JSON 对象。"], "warnings": [], "checks": []}
    allowed = {
        "model_mode", "endpoint", "model", "local_protocol", "api_protocol", "api_mapping", "api_headers", "api_auth", "api_key_env", "api_key", "max_tokens",
        "temperature", "context_window", "stream", "ollama_json", "capabilities",
        "parameter_profile", "max_prompt_chars", "api_timeout", "id", "label",
    }
    if bridge.is_example_endpoint(payload.get("endpoint")):
        return {"ok": False, "simulated": True, "network_called": False, "code": "example_endpoint",
                "message": "请先配置接口。", "errors": [bridge.EXAMPLE_ENDPOINT_MESSAGE],
                "warnings": [], "checks": []}
    settings = {key: payload.get(key) for key in allowed if key in payload}
    if "api_key" in settings and settings["api_key"]:
        settings["_model_api_key"] = str(settings.pop("api_key"))
    report = ml.simulate_connectivity(settings, capabilities=payload.get("capabilities"),
                                      profile_only=payload.get("profile_only") is True)
    # 额外防御：即使未来 validate 输出变化，也不让任何密钥样字段出现在响应中
    text = json.dumps(report, ensure_ascii=False)
    for secret in (payload.get("api_key"), payload.get("_model_api_key")):
        if isinstance(secret, str) and len(secret) >= 4:
            text = text.replace(secret, "***REDACTED***")
    return json.loads(text)


def filter_experiments(listing: dict[str, Any], *, status: str = "", role: str = "",
                       query: str = "", model: str = "", framework: str = "") -> dict[str, Any]:
    """按状态/角色/关键字/模型/框架筛选实验列表，返回相同结构并附带过滤统计。"""
    items = listing.get("experiments") or []
    status_value = str(status or "").strip().lower()
    role_value = str(role or "").strip().lower()
    model_value = str(model or "").strip().lower()
    framework_value = str(framework or "").strip().lower()
    q = str(query or "").strip().lower()
    filtered = []
    for item in items:
        if status_value and str(item.get("status") or "").lower() != status_value:
            continue
        if role_value and str(item.get("role_category") or "").lower() != role_value:
            continue
        if model_value and model_value not in str(item.get("model") or "").lower():
            continue
        if framework_value and framework_value not in str(item.get("framework") or "").lower():
            continue
        if q:
            haystack = " ".join(str(item.get(key) or "") for key in
                                ("name", "variant", "model", "framework", "project_name", "failure_reason"))
            info = item.get("organization") or {}
            haystack += " " + " ".join(str(info.get(key) or "") for key in ("group", "title", "note"))
            if info.get("number"):
                haystack += f" #{info['number']:03d}"
            if q not in haystack.lower():
                continue
        filtered.append(item)
    result = dict(listing)
    result["experiments"] = filtered
    result["count"] = len(filtered)
    result["total_count"] = len(items)
    result["filters"] = {"status": status_value, "role": role_value, "q": q,
                         "model": model_value, "framework": framework_value}
    return result


_AUP_TIMING_MEASURE_ROWS = (
    ("server_start_seconds", "aup_server_start_seconds", "云端服务器启动"),
    ("environment_setup_seconds", "aup_environment_setup_seconds", "云端环境准备"),
    ("model_download_seconds", "aup_model_download_seconds", "模型下载"),
    ("model_load_seconds", "aup_model_load_seconds", "模型加载"),
    ("single_inference_seconds", "aup_single_inference_seconds", "单次推理"),
    ("inference_seconds_total", "aup_inference_seconds_total", "批量推理总耗时"),
    ("file_transfer_seconds", "aup_file_transfer_seconds", "文件传输"),
    ("shutdown_seconds", "aup_shutdown_seconds", "自动关机"),
    ("task_elapsed_seconds", "aup_task_elapsed_seconds", "整个任务总耗时"),
)


def _aup_timing_missing_text(measure: Any, *, no_record: bool = False) -> str:
    if not isinstance(measure, dict):
        return "未获取（无 AUP 记录）" if no_record else "未获取（未记录）"
    value = measure.get("value")
    if utt_aup_timing.is_valid_seconds(value):
        return utt_aup_timing.seconds_text(value)
    state = str(measure.get("state") or "")
    if state == "invalid":
        return "未获取（记录无效）"
    if state == "missing":
        return "未获取（未记录）"
    return "未获取"


def _aup_timing_csv_value(measure: Any, *, no_record: bool = False) -> Any:
    if isinstance(measure, dict):
        if utt_aup_timing.is_valid_seconds(measure.get("value")):
            return measure.get("value")
        rows = _aup_timing_by_attempt_rows(measure)
        if len(rows) > 1:
            return _aup_timing_by_attempt_text(measure)
    return _aup_timing_missing_text(measure, no_record=no_record)


def _aup_timing_by_attempt_rows(measure: Any) -> list[dict[str, Any]]:
    if not isinstance(measure, dict):
        return []
    rows: list[dict[str, Any]] = []
    for item in measure.get("by_attempt") or []:
        if not isinstance(item, dict):
            continue
        rows.append({
            "attempt_id": item.get("attempt_id"),
            "value": item.get("value") if utt_aup_timing.is_valid_seconds(item.get("value")) else None,
            "state": item.get("state"),
            "source": item.get("source"),
            "conflict": bool(item.get("conflict")),
            "conflicting_values": item.get("conflicting_values") or [],
        })
    return rows


def _aup_timing_by_attempt_text(measure: Any) -> str:
    parts = []
    for item in _aup_timing_by_attempt_rows(measure):
        if item.get("value") is not None:
            parts.append(f"{item.get('attempt_id') or 'attempt'}: {utt_aup_timing.seconds_text(item.get('value'))}")
        else:
            state = item.get("state")
            label = "记录无效" if state == "invalid" else "未记录"
            parts.append(f"{item.get('attempt_id') or 'attempt'}: 未获取（{label}）")
    return "；".join(parts)


def _metric_summary(detail: dict[str, Any]) -> dict[str, Any]:
    """An allowlist of counters and enums. Never include raw project or model fields."""
    def obj(value):
        return value if isinstance(value, dict) else {}

    def enum(value, allowed):
        return value if type(value) is str and value in allowed else "unknown"

    def count(value):
        return value if type(value) is int and 0 <= value <= 2**53 - 1 else None

    def number(value):
        return value if type(value) in (int, float) and 0 <= value <= 2**53 - 1 and math.isfinite(value) else None

    card = obj(detail.get("scorecard"))
    settings = obj(detail.get("run_json"))
    raw_states = obj(detail.get("metric_states"))
    states = {k: enum(raw_states.get(k), {
        "measured", "zero", "not_executed", "not_measured", "execution_failed", "not_applicable",
        "disabled", "parse_failed", "parse_error", "partial", "inconsistent", "interrupted", "timeout", "invalid", "missing",
    }) for k in ("tests", "line_coverage", "branch_coverage", "mutation", "defect_injection")}

    def coverage(prefix):
        if states[prefix + "_coverage"] not in ("measured", "zero"):
            return None
        numerator = count(card.get(prefix + "_covered"))
        denominator = count(card.get(prefix + "_total"))
        if not denominator or numerator is None or numerator > denominator:
            return None
        return {"covered": numerator, "total": denominator}

    raw_counts = obj(detail.get("test_counts"))
    counts = {k: count(raw_counts.get(k)) for k in ("total", "passed", "failed", "errors", "skipped")}
    valid_counts = (states["tests"] in ("measured", "zero") and None not in counts.values()
                    and counts["total"] == sum(counts[k] for k in ("passed", "failed", "errors", "skipped")))
    digest = settings.get("prompt_sha256")
    fingerprint = (hashlib.sha256(("utt.summary.prompt/1:" + digest).encode("ascii")).hexdigest()[:24]
                   if type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest) else None)
    unchanged = detail.get("revision_unchanged")
    usage = obj(detail.get("usage"))
    tool_names = {"PIT", "mutmut", "Stryker", "Gremlins", "cargo-mutants"}
    mutation_counts = {}
    for item in detail.get("mutation_tools") or []:
        tool = obj(item).get("tool")
        if type(tool) is str and tool in tool_names:
            mutation_counts[tool] = {key: count(item.get(key)) for key in (
                "total", "killed", "survived", "effective_denominator", "no_coverage", "timeout", "undetermined")}
            ignored = count(obj(item.get("other_statuses")).get("IGNORED"))
            suspicious = count(item.get("suspicious"))
            if (ignored or 0) + (suspicious or 0) <= (mutation_counts[tool]["undetermined"] or 0):
                if ignored:
                    mutation_counts[tool]["ignored"] = ignored
                if suspicious:
                    mutation_counts[tool]["suspicious"] = suspicious
    return {
        "schema": "utt.metrics-summary/1",
        "test_version": enum(obj(detail.get("execution_summary")).get("test_version"), {"original", "reviewed", "mixed"}),
        "executed_modified_file_count": count(detail.get("executed_modified_file_count")),
        "role": enum(obj(detail.get("role")).get("category"), {"baseline", "revision", "comparison"}),
        "status": enum(detail.get("status"), {"finished", "failed", "generated", "cancelled", "running", "draft"}),
        "evidence": enum(card.get("evidence_status"), {"ok", "partial", "invalid"}),
        "prompt_fingerprint": fingerprint,
        "revision_unchanged": unchanged if type(unchanged) is bool else None,
        "configured": {"temperature": number(settings.get("temperature")),
                       "max_tokens": count(settings.get("max_tokens")),
                       "max_prompt_chars": count(settings.get("max_prompt_chars")),
                       "context_window": count(settings.get("context_window")),
                       "stream": settings.get("stream") if type(settings.get("stream")) is bool else None},
        "metric_states": states,
        "tests": counts if valid_counts else None,
        "test_scope": enum(detail.get("test_scope"), {"all", "generated_only"}),
        "generated_tests": bridge.generated_counts(detail),
        **bridge.metric_basis(detail),
        "project_contribution": bridge.contribution_totals(detail.get("coverage_contribution")),
        "coverage_unit": enum(card.get("coverage_unit"), {"line", "statement", "mixed"}),
        "coverage": coverage("line"),
        "branches": coverage("branch"),
        "mutation_counts": mutation_counts or None,
        "mutation_reason_code": comparison_export.mutation_reason_code(detail),
        "mutation_rates": {k: number(v) for k, v in obj(card.get("mutation_rates")).items() if k in tool_names}
                          if states["mutation"] in ("measured", "zero") else None,
        "defect_rate": number(obj(card.get("defect")).get("rate"))
                       if states["defect_injection"] in ("measured", "zero") else None,
        "tokens": {k: count(usage.get(k)) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
    }


def export_experiment_detail(detail: dict[str, Any], fmt: str = "markdown") -> tuple[str, str, str]:
    """Full local exports may include source, paths and logs. Summary is allowlisted."""
    fmt = str(fmt or "markdown").lower()
    if fmt == "summary":
        return ("application/json; charset=utf-8", "experiment-metrics.json",
                json.dumps(_metric_summary(detail), ensure_ascii=False, indent=2, allow_nan=False))
    if fmt == "md":
        fmt = "markdown"
    if fmt not in {"json", "csv", "markdown"}:
        raise ValueError("导出格式只支持 summary / json / csv / markdown。")
    safe = dict(bridge._sanitize_for_api(detail), mutation_note=comparison_export.mutation_note(detail))
    name = str(safe.get("name") or "experiment")
    filename_stem = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)[:80] or "experiment"
    scorecard = safe.get("scorecard") or {}
    test_counts = safe.get("test_counts") if isinstance(safe.get("test_counts"), dict) else (
        scorecard.get("test_counts") if isinstance(scorecard.get("test_counts"), dict) else {})
    run_json = safe.get("run_json") or {}
    usage = safe.get("usage") or {}
    aup = safe.get("aup") if isinstance(safe.get("aup"), dict) else {}
    if aup:
        try:
            aup = utt_aup_timing.normalize_aup_summary_timing(aup)
        except Exception as exc:  # noqa: BLE001
            aup = dict(aup)
            aup["timing"] = {"schema": utt_aup_timing.TIMING_SCHEMA,
                             "state": "invalid", "reason": f"timing_normalize_failed:{type(exc).__name__}"}
        safe["aup"] = aup
    aup_timing = aup.get("timing") if isinstance(aup.get("timing"), dict) else {}
    aup_attention = safe.get("aup_attention") if isinstance(safe.get("aup_attention"), dict) else {}
    if not aup_attention and isinstance(aup.get("attention"), dict):
        aup_attention = aup.get("attention") or {}
    aup_shutdown = safe.get("aup_shutdown") if isinstance(safe.get("aup_shutdown"), dict) else {}
    if not aup_shutdown and isinstance(aup.get("shutdown"), dict):
        aup_shutdown = aup.get("shutdown") or {}
    aup_batch = safe.get("aup_batch") if isinstance(safe.get("aup_batch"), dict) else {}
    raw_aup_status = safe.get("aup_status")
    aup_status = raw_aup_status if isinstance(raw_aup_status, dict) else {}
    has_status_context = bool(
        "aup_status" in safe or raw_aup_status is not None or aup or aup_batch
        or safe.get("aup_attention") or safe.get("aup_shutdown"))
    status_rebuild_errors: list[str] = []
    if has_status_context:
        shape_errors = utt_aup_status.status_shape_errors(aup_status)
        if shape_errors:
            status_rebuild_errors.append("aup_status_invalid_shape:" + ",".join(shape_errors))
            aup_status = {}
        if not aup_status:
            generated_for_status = [str(t.get("path")) for t in (safe.get("generated_tests") or [])
                                    if isinstance(t, dict) and t.get("path")]
            try:
                rebuilt = utt_aup_status.build_status(
                    aup=aup, batch=aup_batch,
                    batch_requests=safe.get("aup_batch_requests") if isinstance(
                        safe.get("aup_batch_requests"), dict) else {},
                    run_json=run_json, scorecard=scorecard,
                    execution_summary=safe.get("execution_summary") if isinstance(
                        safe.get("execution_summary"), dict) else {},
                    generated_files=generated_for_status)
                if utt_aup_status.status_is_usable(rebuilt):
                    aup_status = rebuilt
                else:
                    errs = utt_aup_status.status_shape_errors(rebuilt)
                    status_rebuild_errors.append("rebuilt_status_invalid:" + ",".join(errs))
                    aup_status = utt_aup_status.error_status(
                        "导出统一状态重建结果不完整：" + ",".join(errs))
            except Exception as exc:  # noqa: BLE001
                status_rebuild_errors.append(f"rebuild_exception:{type(exc).__name__}: {exc}")
                aup_status = utt_aup_status.error_status(
                    f"导出统一状态解析失败：{type(exc).__name__}: {exc}")
        safe["aup_status"] = aup_status
        if status_rebuild_errors:
            logs = safe.get("system_export_logs")
            if not isinstance(logs, list):
                logs = []
            logs.append({"event": "aup_status_rebuilt", "reasons": list(status_rebuild_errors)})
            safe["system_export_logs"] = logs
    status_generation = aup_status.get("generation") if isinstance(aup_status.get("generation"), dict) else {}
    status_files = aup_status.get("files_preserved") if isinstance(aup_status.get("files_preserved"), dict) else {}
    aup_needs_attention = bool(aup_attention.get("required") or safe.get("aup_needs_attention"))
    # 所有导出格式统一只读取经校验/重建的统一状态，禁止退回旧 aup/aup_batch 计数混用口径
    aup_partial_failure = status_generation.get("partial_failure") if status_generation else None
    aup_request_count = status_generation.get("request_count") if status_generation else None
    aup_accepted_count = status_generation.get("accepted_request_count") if status_generation else None
    aup_failed_count = status_generation.get("failed_request_count") if status_generation else None
    aup_validated_count = status_generation.get("validated_request_count") if status_generation else None
    aup_conflict_count = status_generation.get("conflict_count") if status_generation else None
    aup_cloud_ok_count = status_generation.get("cloud_inference_ok_count") if status_generation else None
    aup_cloud_failed_count = status_generation.get("cloud_inference_failed_count") if status_generation else None
    aup_materialized_count = status_generation.get("materialized_file_count") if status_generation else None
    aup_files_preserved_claim = (bool(status_files.get("claim_allowed")) if status_files else None)
    aup_files_preserved_text = str(status_files.get("text") or "") if status_files else ""
    if fmt == "json":
        return ("application/json; charset=utf-8", f"{filename_stem}.json",
                json.dumps(safe, ensure_ascii=False, indent=2))
    rows = [
        ("experiment", name),
        ("variant", run_json.get("variant") or ""),
        ("status", safe.get("status_label") or safe.get("status") or ""),
        ("framework", run_json.get("framework") or ""),
        ("model", run_json.get("model") or ""),
        ("model_mode", run_json.get("model_mode") or ""),
        ("project_dir", run_json.get("project_dir") or ""),
        ("use_cases", scorecard.get("use_cases")),
        ("passed", scorecard.get("passed")),
        ("test_scope", bridge.execution_scope(safe.get("test_scope"))),
        ("test_total", test_counts.get("total")),
        ("test_passed", test_counts.get("passed")),
        ("test_failed", test_counts.get("failed")),
        ("test_errors", test_counts.get("errors")),
        ("test_skipped", test_counts.get("skipped")),
        ("test_pass_rate", test_counts.get("pass_rate")),
        *bridge.result_columns(detail).items(),
        ("assertions", scorecard.get("assertions")),
        ("revision_unchanged", safe.get("revision_unchanged")),
        ("test_version", (safe.get("execution_summary") or {}).get("test_version") or "unknown"),
        ("coverage_unit", scorecard.get("coverage_unit") or "unknown"),
        ("line_covered", scorecard.get("line_covered")),
        ("line_total", scorecard.get("line_total")),
        ("line_ratio", scorecard.get("line_ratio")),
        ("branch_covered", scorecard.get("branch_covered")),
        ("branch_total", scorecard.get("branch_total")),
        ("branch_ratio", scorecard.get("branch_ratio")),
        ("mutation_rates", json.dumps(scorecard.get("mutation_rates") or {}, ensure_ascii=False)),
        ("mutation_tools", json.dumps(safe.get("mutation_tools") or [], ensure_ascii=False)),
        ("coverage_gaps", scorecard.get("coverage_gaps")),
        ("mutation_gaps", scorecard.get("mutation_gaps")),
        ("defect_rate", (scorecard.get("defect") or {}).get("rate") if isinstance(scorecard.get("defect"), dict) else None),
        ("evidence_status", scorecard.get("evidence_status")),
        ("metric_states", json.dumps(scorecard.get("metric_states") or {}, ensure_ascii=False)),
        ("metric_details", json.dumps(scorecard.get("metric_details") or {}, ensure_ascii=False)),
        ("metric_source", scorecard.get("scorecard_source") or scorecard.get("cache_provenance") or ""),
        ("scorecard_source", scorecard.get("scorecard_source") or ""),
        ("cache_provenance", scorecard.get("cache_provenance") or ""),
        ("execution_summary_status", (safe.get("execution_summary_read") or {}).get("status") or ""),
        ("execution_summary_reason", (safe.get("execution_summary_read") or {}).get("reason") or ""),
        ("prompt_tokens", usage.get("prompt_tokens")),
        ("completion_tokens", usage.get("completion_tokens")),
        ("total_tokens", usage.get("total_tokens")),
        ("model_calls", (safe.get("model_calls") or {}).get("count")),
        ("wall_seconds", (safe.get("execution_summary") or {}).get("wall_seconds")),
        ("aup_provider", aup.get("provider") or ""),
        ("aup_mode", aup.get("mode") or ""),
        ("aup_job_id", aup.get("aup_job_id") or ""),
        ("aup_state", aup.get("state") or ""),
        ("aup_ok", aup.get("ok")),
        ("aup_needs_attention", aup_needs_attention),
        ("aup_attention_kind", aup_attention.get("kind") or ""),
        ("aup_attention_message", aup_attention.get("message") or ""),
        ("aup_billing_risk", bool(aup_attention.get("billing_risk"))),
        ("aup_attention_reasons", json.dumps(aup_attention.get("reasons") or [], ensure_ascii=False)),
        ("aup_stop_attempts", aup_attention.get("stop_attempts") if aup_attention.get("stop_attempts") is not None else aup_shutdown.get("stop_attempts")),
        ("aup_last_stop_error", aup_attention.get("last_stop_error") or aup_shutdown.get("last_error") or ""),
        ("aup_shutdown_text", aup_shutdown.get("text") or ""),
        ("aup_stopped", aup_shutdown.get("stopped")),
        ("aup_stop_confirmed", aup_shutdown.get("stop_confirmed") if "stop_confirmed" in aup_shutdown else aup_shutdown.get("stopped")),
        ("aup_stop_alert", aup_shutdown.get("stop_alert")),
        ("aup_recovery_hint", aup_attention.get("recovery_hint") or ((aup.get("recovery") or {}).get("hint") if isinstance(aup.get("recovery"), dict) else "") or ""),
        ("aup_batch_mode", aup.get("batch_mode") or run_json.get("aup_batch_mode") or aup_batch.get("batch_mode") or ""),
        ("aup_request_count", aup_request_count),
        ("aup_accepted_request_count", aup_accepted_count),
        ("aup_failed_request_count", aup_failed_count),
        ("aup_conflict_count", aup_conflict_count),
        ("aup_partial_failure", aup_partial_failure),
        ("aup_acceptance_scope", "template_accepted_requests_with_cloud_inference_stats" if status_generation else "not_evaluated"),
        ("aup_cloud_inference_ok_count", aup_cloud_ok_count),
        ("aup_cloud_inference_failed_count", aup_cloud_failed_count),
        ("aup_materialized_file_count", aup_materialized_count),
        ("aup_files_preserved_claim", aup_files_preserved_claim),
        ("aup_files_preserved_text", aup_files_preserved_text),
        ("aup_generation_state", status_generation.get("state") if status_generation else ""),
        ("aup_generation_state_label", status_generation.get("state_label") if status_generation else ""),
        ("aup_data_completeness", status_generation.get("data_completeness") if status_generation else "unknown"),
        ("aup_missing_fields", json.dumps(status_generation.get("missing_fields") or [], ensure_ascii=False)),
        ("aup_invalid_fields", json.dumps(status_generation.get("invalid_fields") or [], ensure_ascii=False)),
        ("aup_inconsistent_fields", json.dumps(status_generation.get("inconsistent_fields") or [], ensure_ascii=False)),
        ("aup_accepted_request_count_state", status_generation.get("accepted_request_count_state") if status_generation else "unknown"),
        ("aup_failed_request_count_state", status_generation.get("failed_request_count_state") if status_generation else "unknown"),
        ("aup_outcome_state", (aup_status.get("outcome") or {}).get("state") if aup_status else ""),
        ("aup_outcome_label", (aup_status.get("outcome") or {}).get("label") if aup_status else ""),
        ("aup_test_execution_status",
         ((aup_status.get("stages") or {}).get("test_execution") or {}).get("status")
         if isinstance(aup_status.get("stages"), dict) else ""),
        ("aup_test_execution_data_quality",
         ((aup_status.get("stages") or {}).get("test_execution") or {}).get("data_quality")
         if isinstance(aup_status.get("stages"), dict) else ""),
        ("aup_quota_verified_settlement", ((aup.get("quota") or {}).get("verified_settlement") if isinstance(aup.get("quota"), dict) else "") or ""),
        ("aup_validated_request_count", aup_validated_count),
        ("aup_cloud_state", status_generation.get("cloud_state") if status_generation else ""),
        ("aup_cloud_data_quality", status_generation.get("cloud_data_quality") if status_generation else "not_recorded"),
        ("aup_cloud_complete", status_generation.get("cloud_complete") if status_generation else False),
        ("aup_cloud_cancelled_count", status_generation.get("cloud_cancelled_count") if status_generation else None),
        ("aup_cloud_timeout_count", status_generation.get("cloud_timeout_count") if status_generation else None),
        ("aup_cloud_pending_count", status_generation.get("cloud_pending_count") if status_generation else None),
        ("aup_cloud_unknown_count", status_generation.get("cloud_unknown_count") if status_generation else None),
        ("aup_cloud_missing_status_count", status_generation.get("cloud_missing_status_count") if status_generation else None),
        ("aup_cloud_missing_record_count", status_generation.get("cloud_missing_record_count") if status_generation else None),
        ("aup_cloud_duplicate_count", status_generation.get("cloud_duplicate_count") if status_generation else None),
        ("aup_cloud_excess_record_count", status_generation.get("cloud_excess_record_count") if status_generation else None),
        ("aup_generation_integrity_state", status_generation.get("materialization_integrity_state") if status_generation else "not_recorded"),
        ("aup_generated_files_complete", status_generation.get("generated_files_complete") if status_generation else None),
        ("aup_reviewed_tests_complete", status_generation.get("reviewed_tests_complete") if status_generation else None),
        ("aup_reviewed_tests_missing", status_generation.get("reviewed_tests_missing") if status_generation else None),
        ("aup_missing_generated_files", json.dumps(status_generation.get("missing_generated_files") or [], ensure_ascii=False)),
        ("aup_missing_reviewed_files", json.dumps(status_generation.get("missing_reviewed_files") or [], ensure_ascii=False)),
        ("aup_reviewed_modified_files", json.dumps(status_generation.get("reviewed_modified_files") or [], ensure_ascii=False)),
        ("aup_available_generated_file_count", status_generation.get("available_generated_file_count") if status_generation else None),
        ("aup_written_file_count", status_generation.get("written_file_count") if status_generation else None),
        ("aup_materialization_recovery_hint", status_generation.get("materialization_recovery_hint") if status_generation else ""),
        ("aup_contradiction_fields", json.dumps(status_generation.get("contradiction_fields") or [], ensure_ascii=False)),
        ("aup_status_rebuild_errors", json.dumps(status_rebuild_errors, ensure_ascii=False)),
        ("aup_timing_schema", aup_timing.get("schema") if aup_timing else ""),
        ("aup_timing_unit", aup_timing.get("unit") if aup_timing else ""),
        ("aup_timing", json.dumps(aup_timing, ensure_ascii=False) if aup_timing else ""),
    ]
    for _measure_key, _row_key, _label in _AUP_TIMING_MEASURE_ROWS:
        _measure = aup_timing.get(_measure_key) if aup_timing else None
        rows.append((_row_key, _aup_timing_csv_value(_measure, no_record=not bool(aup))))
        rows.append((f"{_row_key}_state",
                     (_measure.get("state") if isinstance(_measure, dict) else ("missing" if aup else "no_record"))))
        rows.append((f"{_row_key}_source",
                     ((_measure.get("source") if isinstance(_measure, dict) else None) or "")))
        if _measure_key == "model_load_seconds":
            rows.append(("aup_model_load_seconds_alias", _aup_timing_csv_value(_measure, no_record=not bool(aup))))
            rows.append(("aup_model_load_seconds_conflict",
                         bool(_measure.get("conflict")) if isinstance(_measure, dict) else False))
            rows.append(("aup_model_load_seconds_conflicting_values",
                         json.dumps(_measure.get("conflicting_values") or [], ensure_ascii=False)
                         if isinstance(_measure, dict) else "[]"))
            rows.append(("aup_model_load_seconds_by_attempt",
                         json.dumps(_aup_timing_by_attempt_rows(_measure), ensure_ascii=False)))
            rows.append(("aup_model_load_seconds_by_attempt_text",
                         _aup_timing_by_attempt_text(_measure)))
            rows.append(("aup_model_load_attempts_raw",
                         json.dumps([{
                             "attempt_id": item.get("attempt_id"),
                             "state": item.get("load_seconds_state"),
                             "source": item.get("load_seconds_source"),
                             "conflict": bool(item.get("load_seconds_conflict")),
                             "conflicting_values": item.get("load_seconds_conflicting_values") or [],
                             "raw_sources": item.get("load_seconds_raw_sources") or [],
                         } for item in (aup.get("attempts") or []) if isinstance(item, dict)],
                             ensure_ascii=False) if aup else ""))
    rows.append(("mutation_note", safe["mutation_note"]))
    defect_counts = comparison_export.defect_totals({"metric_states": safe.get("metric_states"),
                                                      "defect_counts": bridge._defect_counts(scorecard)})
    rows.extend(("defect_" + key, defect_counts.get(key)) for key in ("detected", "judged", "injected"))
    review = safe.get("round_review")
    review = review if isinstance(review, dict) else {}
    if fmt == "csv":
        if review:
            rows.extend(("round_" + field, review.get(field)) for field in (
                "verdict", "reference_kind", "reference_attempt", "same_prompt", "same_generated",
                "same_tests", "same_cases", "same_metrics", "needs_review", "same_reply", "same_generated_pair",
                "reviewed_diff"))
            delta = review.get("case_delta") or {}
            rows.append(("round_case_evidence", delta.get("state") or "unavailable"))
            if delta.get("state") == "matched":
                rows.extend(("round_" + key, group["count"]) for key, group in delta["groups"].items())
            rows.append(("round_parameters", json.dumps(review.get("parameters", []), ensure_ascii=False)))
            rows.append(("round_repeat", (review.get("repeat") or {}).get("state")))
        buffer = io.StringIO()
        write_row = csv_row_writer(buffer)
        write_row(["field", "value"])
        unknown_aup_fields = {
            "aup_request_count", "aup_accepted_request_count", "aup_failed_request_count",
            "aup_validated_request_count", "aup_conflict_count",
            "aup_cloud_inference_ok_count", "aup_cloud_inference_failed_count",
            "aup_materialized_file_count", "aup_partial_failure",
            "aup_available_generated_file_count", "aup_written_file_count",
        }
        for key, value in rows:
            if value is None and key in unknown_aup_fields:
                write_row([key, "未记录"])
            else:
                write_row([key, "" if value is None else value])
        write_row([])
        write_row(["stage", "diagnosis", "exit_code", "wall_seconds"])
        for stage in safe.get("stages") or []:
            write_row([stage.get("key") or stage.get("title") or "",
                             stage.get("diagnosis") or stage.get("status") or "",
                             stage.get("exit_code") if stage.get("exit_code") is not None else "",
                             stage.get("wall_seconds") if stage.get("wall_seconds") is not None else ""])
        status_requests = aup_status.get("requests") if isinstance(aup_status.get("requests"), list) else []
        if status_requests:
            write_row([])
            write_row(["aup_request_id", "target", "expected_path", "cloud_inference",
                             "format_parse", "target_path_validation", "conflict_check",
                             "materialization", "final_state", "failure_stage", "error_kind",
                             "reason", "recovery_hint", "accepted_files"])
            for item in status_requests:
                if not isinstance(item, dict):
                    continue
                write_row([
                    item.get("request_id") or "", item.get("target") or "",
                    item.get("expected_path") or "",
                    (item.get("cloud_inference") or {}).get("status") or "",
                    (item.get("format_parse") or {}).get("status") or "",
                    (item.get("target_path_validation") or {}).get("status") or "",
                    (item.get("conflict_check") or {}).get("status") or "",
                    (item.get("materialization") or {}).get("status") or "",
                    item.get("final_state") or "", item.get("failure_stage") or "",
                    item.get("error_kind") or "", item.get("reason") or "",
                    item.get("recovery_hint") or "",
                    ";".join(str(x) for x in (item.get("accepted_files") or [])),
                ])
        aup_requests = aup.get("request_results") if isinstance(aup.get("request_results"), list) else []
        if aup_requests:
            write_row([])
            write_row(["aup_request_id", "status", "target", "prompt_sha256", "output_sha256",
                             "reused", "error_kind", "error"])
            for item in aup_requests:
                if not isinstance(item, dict):
                    continue
                write_row([
                    item.get("id") or "", item.get("status") or "",
                    item.get("target") or "", item.get("prompt_sha256") or "",
                    item.get("output_sha256") or "", "true" if item.get("reused") else "false",
                    item.get("error_kind") or "", item.get("error") or "",
                ])
        return "text/csv; charset=utf-8-sig", f"{filename_stem}.csv", buffer.getvalue()
    # Markdown 人类可读摘要
    modified_count = detail.get("executed_modified_file_count")
    if type(modified_count) is not int:
        modified_count = "未核实"
    compact = {**scorecard, **bridge.result_columns(detail),
               "organization": safe.get("organization"), "metric_states": safe.get("metric_states"),
               "test_counts": test_counts, "defect_counts": defect_counts,
               "mutation_note": safe["mutation_note"],
               "mutation_tools": {m["tool"]: m for m in safe.get("mutation_tools") or []
                                  if isinstance(m, dict) and isinstance(m.get("tool"), str)}}
    lines = [
        f"# 实验导出：{name}",
        "",
        *comparison_export.overview([compact], bridge.runner.mutation_effective_text),
        "## 本次设置",
        "",
        f"- 配置组：{run_json.get('variant') or name}",
        f"- 状态：{safe.get('status_label') or safe.get('status') or '未知'}",
        f"- 本轮执行版本　{(safe.get('execution_summary') or {}).get('test_version') or '未记录'}",
        f"- 测试执行范围　{bridge.execution_scope_label(safe.get('test_scope'))}",
        f"- 相对原稿改动文件数　{modified_count}",
        f"- 框架：{run_json.get('framework') or '未记录'}",
        f"- 模型：{run_json.get('model') or '未记录'}（{run_json.get('model_mode') or 'api'}）",
        f"- 导出时间：{datetime.now().isoformat(timespec='seconds')}",
        "",
    ]
    digest = bridge.round_review.digest_text(review)
    if digest:
        lines += ["## 本轮核对", "", digest, ""]
    if aup or aup_status:
        lines += ["## AUP 云端推理状态", ""]
        lines.append(f"- 云端任务/状态：{aup.get('aup_job_id') or '未获取'} · {aup.get('state') or '未获取'} · ok={aup.get('ok')} · 模式 {aup.get('mode') or '未获取'}")
        if status_generation:
            def count_text(value):
                return "未记录（未知）" if value is None else str(value)
            cloud_ok_disp = count_text(aup_cloud_ok_count)
            cloud_fail_disp = count_text(aup_cloud_failed_count)
            mat_disp = count_text(aup_materialized_count)
            conflict_disp = count_text(aup_conflict_count)
            lines.append(
                f"- 批量模式：{aup.get('batch_mode') or run_json.get('aup_batch_mode') or aup_batch.get('batch_mode') or '未记录'}"
                f" · 请求总数 {count_text(aup_request_count)}"
                f" · 云端推理成功 {cloud_ok_disp} / 失败 {cloud_fail_disp}"
                f" · 测试文件接受 {count_text(aup_accepted_count)} 条 / 失败 {count_text(aup_failed_count)} 条 / 冲突 {conflict_disp} 个"
                f" · 已落盘 {mat_disp} 个")
            lines.append(
                f"- 统计口径说明：模板接受 {count_text(aup_accepted_count)} 条（已通过校验 {count_text(aup_validated_count)} 条），"
                f"云端明确失败 {cloud_fail_disp} 条，云端推理成功不等于模板接受或文件落盘")
            cloud_quality = str(status_generation.get("cloud_data_quality") or "not_recorded")
            if cloud_quality != "complete" or status_generation.get("cloud_complete") is False:
                lines.append(
                    f"- 云端请求记录数据质量：{cloud_quality}"
                    f"（声明 {count_text(status_generation.get('cloud_declared_count'))} 条 / 记录 "
                    f"{count_text(status_generation.get('cloud_recorded_count'))} 条 / 缺失记录 "
                    f"{count_text(status_generation.get('cloud_missing_record_count'))} 条 / 缺 status "
                    f"{count_text(status_generation.get('cloud_missing_status_count'))} 条 / 未知状态 "
                    f"{count_text(status_generation.get('cloud_unknown_count'))} 条 / 重复 ID "
                    f"{count_text(status_generation.get('cloud_duplicate_count'))} 条 / 超出声明 "
                    f"{count_text(status_generation.get('cloud_excess_record_count'))} 条；缺失/未知不计为失败）")
            if status_generation.get("contradiction_fields"):
                lines.append("- 统计矛盾：" + "、".join(status_generation.get("contradiction_fields") or [])
                             + "（统一标记为统计口径不一致，不宣称成功）")
            integrity_disp = str(status_generation.get("materialization_integrity_state") or "not_recorded")
            if integrity_disp != "complete":
                lines.append(
                    f"- 材料化完整性：{integrity_disp}"
                    f" · 生成副本完整={status_generation.get('generated_files_complete')}"
                    f" · 审阅副本完整={status_generation.get('reviewed_tests_complete')}"
                    f" · 可用生成文件 {count_text(status_generation.get('available_generated_file_count'))} 个"
                    f" · 缺失生成文件 {json.dumps(status_generation.get('missing_generated_files') or [], ensure_ascii=False)}"
                    f" · 缺失审阅文件 {json.dumps(status_generation.get('missing_reviewed_files') or [], ensure_ascii=False)}"
                    f" · 人工审阅修改 {json.dumps(status_generation.get('reviewed_modified_files') or [], ensure_ascii=False)}"
                    + (f" · 恢复提示：{status_generation.get('materialization_recovery_hint')}"
                       if status_generation.get("materialization_recovery_hint") else ""))
            if status_rebuild_errors:
                if any(str(x).startswith("rebuild_exception") or "重建结果不完整" in str(x)
                       for x in status_rebuild_errors):
                    lines.append("- 导出统一状态解析失败，已降级为未核实（不推断成功/失败、不回退旧云端计数）")
                lines.append("- 导出状态重建：原 aup_status 对象残缺/无效，已按统一规则重建（"
                             + "；".join(status_rebuild_errors)[:300] + "）")
            lines.append("- 统一口径：云端推理成功 ≠ 测试文件接受 ≠ 文件落盘 ≠ 本地测试通过；未进入阶段显示未执行/未评估/未记录。")
            if status_generation.get("data_completeness") != "complete":
                lines.append(
                    "- 数据完整性：" + str(status_generation.get("data_completeness") or "incomplete") + "（未核实/未知）"
                    + " · 状态 " + str(status_generation.get("state") or "incomplete")
                    + " · 缺失字段 " + ("、".join(status_generation.get("missing_fields") or []) or "无")
                    + " · 非法字段 " + ("、".join(status_generation.get("invalid_fields") or []) or "无")
                    + " · 矛盾字段 " + ("、".join(status_generation.get("inconsistent_fields") or []) or "无"))
            outcome_info = aup_status.get("outcome") if isinstance(aup_status.get("outcome"), dict) else {}
            test_stage_info = ((aup_status.get("stages") or {}).get("test_execution")
                               if isinstance(aup_status.get("stages"), dict) else {}) or {}
            lines.append(
                f"- 最终结果：{outcome_info.get('label') or outcome_info.get('state') or '未评估'}（{outcome_info.get('state') or 'not_evaluated'}）"
                f" · 测试执行：{test_stage_info.get('status') or 'not_recorded'}"
                f"（数据质量 {test_stage_info.get('data_quality') or 'unknown'}）")
            lines.append(f"- 文件保留：{aup_files_preserved_text or '未生成/未落盘任何可接受测试文件（无成功文件可保留）'}")
            if aup_partial_failure is None:
                lines.append("- 部分请求失败状态：未记录/未知（接受或失败计数不完整，不推断为成功或失败）")
            elif aup_partial_failure:
                if aup_files_preserved_claim:
                    lines.append(f"- **部分请求失败/冲突**：{aup_files_preserved_text}；失败/冲突请求未覆盖先到结果，明细见下表；未自动重试或重新启动实例。")
                else:
                    lines.append("- **部分请求失败/冲突**：未生成/未落盘任何可接受测试文件（无成功文件可保留）；失败/冲突请求未写入；未自动重试或重新启动实例。")
            else:
                lines.append(f"- 生成阶段结果：{status_generation.get('state_label') or status_generation.get('state') or '未评估'}（{status_generation.get('state') or '未评估'}）")
        else:
            lines.append(f"- 批量模式：{aup.get('batch_mode') or run_json.get('aup_batch_mode') or '未记录'} · 请求总数 {aup_request_count if aup_request_count is not None else '未获取'}（接受/成功 {aup_accepted_count if aup_accepted_count is not None else '未获取'} · 失败 {aup_failed_count if aup_failed_count is not None else '未获取'} · 冲突 {aup_batch.get('conflict_count', run_json.get('aup_conflict_count', '未获取'))}）")
            lines.append("- 统一口径：历史数据缺少阶段字段时显示未记录，不推断为成功；云端推理成功不等于测试文件接受/落盘/本地测试通过。")
            if aup_partial_failure:
                lines.append("- **部分请求失败**：详见下方请求表；未自动重试或重新启动实例。")
        if aup_needs_attention:
            lines.append(f"- **待人工处理（{aup_attention.get('kind_label') or aup_attention.get('kind') or '云端关机未确认'}）**：{aup_attention.get('stage') or '待人工处理：云端服务器关闭未确认'}｜{aup_attention.get('message') or ''}")
            lines.append(f"  - 原因：{'；'.join(aup_attention.get('reasons') or []) or '云端服务器未确认停止'}")
            lines.append(f"  - 关机尝试次数：{aup_attention.get('stop_attempts') if aup_attention.get('stop_attempts') is not None else '未获取'} · 最后关机错误：{aup_attention.get('last_stop_error') or '未获取'}")
            lines.append(f"  - 计费风险：{'可能仍在运行并持续计费，需立即核实/人工处理' if aup_attention.get('billing_risk') else '需核实'}；恢复建议：{aup_attention.get('recovery_hint') or '执行只读恢复检查并确认服务器状态'}")
        lines.append(f"- 关机确认：{aup_shutdown.get('text') or '未获取'} · 自动关机开启 · 自动重启关闭 · 已核实结算：{((aup.get('quota') or {}).get('verified_settlement') if isinstance(aup.get('quota'), dict) else '') or '未核实（需平台账单/人工确认）'}")
        if status_generation:
            lines += ["", "### AUP 阶段结果（统一口径）", "", "| 阶段 | 状态 | 说明 |", "| --- | --- | --- |"]
            for stage_row in utt_aup_status.stage_table_rows(aup_status):
                detail_text = str(stage_row.get("detail") or "").replace("|", "/").replace("\n", " ")
                lines.append(f"| {stage_row.get('label') or ''} | {stage_row.get('status') or ''} | {detail_text} |")
            status_requests = aup_status.get("requests") if isinstance(aup_status.get("requests"), list) else []
            if status_requests:
                lines += ["", "### AUP 逐请求处理结果", "",
                          "| 请求 ID | 目标源码 | 平台允许输出路径 | 云端推理 | 格式解析 | 目标/路径校验 | 冲突检查 | 测试文件落盘 | 最终处理 | 失败阶段 | 原因 | 恢复提示 |",
                          "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
                for item in status_requests:
                    if not isinstance(item, dict):
                        continue
                    def cell(value):
                        return str(value if value is not None else "").replace("|", "/").replace("\n", " ")[:300]
                    lines.append(
                        f"| {cell(item.get('request_id'))} | {cell(item.get('target') or '—')} | {cell(item.get('expected_path') or '—')} | "
                        f"{cell((item.get('cloud_inference') or {}).get('status'))} | "
                        f"{cell((item.get('format_parse') or {}).get('status'))} | "
                        f"{cell((item.get('target_path_validation') or {}).get('status'))} | "
                        f"{cell((item.get('conflict_check') or {}).get('status'))} | "
                        f"{cell((item.get('materialization') or {}).get('status'))} | "
                        f"{cell(item.get('final_state'))} | {cell(item.get('failure_stage') or '—')} | "
                        f"{cell(item.get('reason') or '—')} | {cell(item.get('recovery_hint') or '—')} |")
                accepted_files = [f for x in status_requests if isinstance(x, dict)
                                  for f in (x.get("accepted_files") or [])]
                if accepted_files:
                    lines.append("")
                    lines.append("- 已落盘测试文件：" + "、".join(f"`{f}`" for f in accepted_files))
        aup_requests = aup.get("request_results") if isinstance(aup.get("request_results"), list) else []
        if aup_requests and not status_generation:
            lines += ["", "| 请求 ID | 状态 | 目标源码 | 输入/输出 Token | 复用 | 错误 |", "| --- | --- | --- | --- | --- | --- |"]
            for item in aup_requests:
                if not isinstance(item, dict):
                    continue
                lines.append(
                    f"| {item.get('id') or ''} | {item.get('status') or ''} | {item.get('target') or '—'} | "
                    f"{item.get('input_tokens') if item.get('input_tokens') is not None else '—'}/"
                    f"{item.get('output_tokens') if item.get('output_tokens') is not None else '—'} | "
                    f"{'是' if item.get('reused') else '否'} | {item.get('error_kind') or ''} {item.get('error') or ''} |")
        lines.append("")
    if aup or aup_timing:
        lines += ["", "## AUP 耗时记录（分项，不互相替代）", ""]
        load_measure = aup_timing.get("model_load_seconds") if aup_timing else None
        load_rows = _aup_timing_by_attempt_rows(load_measure)
        if isinstance(load_measure, dict) and utt_aup_timing.is_valid_seconds(load_measure.get("value")):
            lines.append(f"- 模型加载耗时：{utt_aup_timing.seconds_text(load_measure.get('value'))}（来源 {load_measure.get('source') or '未记录'}）")
            if load_measure.get("conflict"):
                lines.append("- 模型加载耗时来源冲突：" + "、".join(
                    utt_aup_timing.seconds_text(v) for v in (load_measure.get("conflicting_values") or []))
                    + "（已按优先级取值，原始冲突已保留）")
        elif len(load_rows) > 1:
            lines.append("- 模型加载耗时（多个 attempt 分别记录，不合并）：")
            for item in load_rows:
                if item.get("value") is not None:
                    text = utt_aup_timing.seconds_text(item.get("value"))
                    extra = f"（来源 {item.get('source') or '未记录'}）"
                else:
                    text = "未获取（记录无效）" if item.get("state") == "invalid" else "未获取（未记录）"
                    extra = ""
                lines.append(f"  - {item.get('attempt_id') or 'attempt'}：{text}{extra}")
        else:
            lines.append(f"- 模型加载耗时：{_aup_timing_missing_text(load_measure, no_record=not bool(aup))}")
        lines += ["", "| 耗时项 | 值 | 状态 | 来源 | 说明 |", "| --- | --- | --- | --- | --- |"]
        for _measure_key, _row_key, _label in _AUP_TIMING_MEASURE_ROWS:
            _measure = aup_timing.get(_measure_key) if aup_timing else None
            if not isinstance(_measure, dict):
                _display = "未获取（无 AUP 记录）" if not aup else "未获取（未记录）"
                lines.append(f"| {_label} | {_display} | no_record | — | 不推断、不以其他耗时替代 |")
                continue
            _display = _aup_timing_csv_value(_measure, no_record=not bool(aup))
            if isinstance(_display, (int, float)) and not isinstance(_display, bool):
                _display_text = utt_aup_timing.seconds_text(_display)
            else:
                _display_text = str(_display)
            _note = str(_measure.get("reason") or "").replace("|", "/")
            if (_measure_key == "model_load_seconds" and _measure.get("value") is None
                    and len(_aup_timing_by_attempt_rows(_measure)) > 1):
                _note = (_note + "；" if _note else "") + _aup_timing_by_attempt_text(_measure)
            if _measure.get("conflict"):
                _note = (_note + "；" if _note else "") + "来源冲突：" + "、".join(
                    utt_aup_timing.seconds_text(v) for v in (_measure.get("conflicting_values") or []))
            lines.append(
                f"| {_label} | {_display_text} | {_measure.get('state') or 'missing'} | "
                f"{str(_measure.get('source') or '—').replace('|', '/')} | {_note.replace('|', '/')} |")
    mutation_tools = [item for item in (safe.get("mutation_tools") or []) if isinstance(item, dict)]
    if mutation_tools:
        def _other_status_text(tool_row):
            parts = []
            for key, label in (("segfault", "segfault"), ("caught_by_type_check", "caught_by_type_check"),
                               ("check_was_interrupted_by_user", "interrupted"), ("not_checked", "not_checked")):
                if tool_row.get(key):
                    parts.append(f"{label}:{tool_row.get(key)}")
            others = tool_row.get("other_statuses") if isinstance(tool_row.get("other_statuses"), dict) else {}
            for key, value in others.items():
                if value:
                    parts.append(f"{key}:{value}")
            return "、".join(parts) or "—"
        lines += ["", "## 变异测试（按工具分别展示，不合并状态口径）", "",
                  "| 工具 | 有效杀死率 | 有效分母 | killed | survived | no_coverage | timeout | suspicious | skipped | 其他状态 | undetermined | total |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for tool_row in mutation_tools:
            def _mv(key):
                value = tool_row.get(key)
                return "—" if value is None else str(value)
            rate = tool_row.get("effective_rate")
            rate_text = f"{rate}%" if isinstance(rate, (int, float)) and not isinstance(rate, bool) else "未测得（—）"
            measured = _mv("effective_denominator")
            lines.append(
                f"| {tool_row.get('tool') or ''} | {rate_text} | {measured} | {_mv('killed')} | {_mv('survived')} | "
                f"{_mv('no_coverage')} | {_mv('timeout')} | {_mv('suspicious')} | {_mv('skipped')} | "
                f"{_other_status_text(tool_row)} | {_mv('undetermined')} | {_mv('total')} |")
        lines.append("")
        lines.append("- 有效杀死率 = killed / (killed + survived)。超时、未覆盖与其他未判定项不计入分母。其他未判定项已包含可疑和跳过，避免重复相加。")
    lines += [
        "## 指标摘要",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
    ]
    for key, value in rows[7:]:
        display = "—" if value is None or value == "" else str(value)
        lines.append(f"| {key} | {display.replace('|', '/')} |")
    states = scorecard.get("metric_states") or {}
    if states:
        lines += ["", "## 指标口径状态", ""]
        for key, value in states.items():
            lines.append(f"- `{key}`：{value}")
    stages = safe.get("stages") or []
    if stages:
        lines += ["", "## 执行阶段", "", "| 阶段 | 判定 | 退出码 | 耗时(s) |", "| --- | --- | --- | --- |"]
        for stage in stages:
            lines.append(f"| {stage.get('title') or stage.get('key') or ''} | "
                         f"{stage.get('diagnosis') or stage.get('status') or ''} | "
                         f"{stage.get('exit_code') if stage.get('exit_code') is not None else '—'} | "
                         f"{stage.get('wall_seconds') if stage.get('wall_seconds') is not None else '—'} |")
    comparison = safe.get("comparison_markdown") or ""
    if comparison:
        lines += ["", "## 改进前后对比", "", comparison]
    native = safe.get("native_reports") or []
    if native:
        lines += ["", "## 原生报告", ""]
        for item in native:
            lines.append(f"- {item.get('label') or item.get('path')}: `{item.get('path')}`")
    return "text/markdown; charset=utf-8", f"{filename_stem}.md", "\n".join(lines) + "\n"
