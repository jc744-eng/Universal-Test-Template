"""跨入口共享的业务流程：生成、改进稿构造、终评归档与离线恢复。

Notebook / CLI(run_experiment.py) / Web 后端都调用这里的函数，避免三处重复拼接提示词、
重复调用模型、重复写评分卡与归档。底层仍调用 project_runner 的公开函数（保持兼容）。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from . import cancel as cancel_mod
from . import config_schema
from . import round_review
from . import sanitize
from .errors import ConfigError, ModelCallError, ModelOutputError
from .model_lab import call_model
from .model_providers import provider_for_mode


def _runner():
    import project_runner as runner
    return runner


def revision_generation(state, overrides):
    """Apply only generation controls. Never change a revision's destination or credentials."""
    from . import call_evidence
    result = dict(state)
    for field in ("max_tokens", "max_prompt_chars", "context_window"):
        value = overrides.get(field)
        if value is not None:
            if type(value) is not int or value <= 0:
                raise ConfigError(f"{field} 须为正整数。")
            result[field] = value
    temperature = overrides.get("temperature")
    if temperature is not None:
        if type(temperature) not in (float, int) or not 0 <= temperature <= 2:
            raise ConfigError("temperature 须为 0 至 2 之间的数字。")
        result["temperature"] = temperature
    stream = overrides.get("stream")
    if stream is not None:
        if type(stream) is not bool:
            raise ConfigError("stream 须为布尔值。")
        result["stream"] = stream
    try:
        call_evidence.validate(result.get("api_policy"), stream=result["stream"])
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if result["stream"] and (result.get("ollama_json") or result.get("api_mapping")
                             or result.get("api_protocol") in ("anthropic-messages", "gemini-generate-content")):
        raise ConfigError("源实验协议仅支持非流式响应，请关闭流式输出。")
    return result


# ---------------------------------------------------------------------------
# 生成（实践 1 / 实践 2 改进稿共用）
# ---------------------------------------------------------------------------

def generate_with_model(*, state, output, staged, prompt, reply_name="model_reply.txt",
                        call_log_path=None, phase="generation", request_label="",
                        usage=None, telemetry=None, retry_state=None,
                        base_tests=None, editable_tests=(), allow_new=True,
                        test_dir=None, max_prompt_chars=None, context_window=None,
                        max_retries=None, retry_backoff=2.0, retry_ambiguous=False,
                        extra_meta=None, max_reply_bytes=None, cloud_result=None):
    """调用模型生成并用 save_model_tests 校验/落盘；返回 (names, result, usage, telemetry)。"""
    runner = _runner()
    provider = provider_for_mode(str(state.get("model_mode") or "api"))
    if cloud_result is not None and (phase != "revision" or state.get("model_mode") != "aup"):
        raise ConfigError("仅云端反馈改进允许使用预先返回的结果。")
    if not provider.supports_single_call and cloud_result is None:
        raise ConfigError(
            "AUP 云端模型使用批量推理路径（AUPCloudProvider），不支持逐条单请求生成；"
            "请通过 AUP 适配器在一次受控云端会话内提交请求。", field="model_mode", kind="aup_batch_required")
    output = Path(output)
    usage = usage if usage is not None else {}
    telemetry = telemetry if telemetry is not None else {}
    retry_state = retry_state if retry_state is not None else {"retries": 0}
    test_dir = test_dir or state.get("test_dir") or "tests"
    max_prompt_chars = state.get("max_prompt_chars") if max_prompt_chars is None else max_prompt_chars
    context_window = state.get("context_window") if context_window is None else context_window
    max_retries = state.get("model_retries") if max_retries is None else max_retries
    if max_reply_bytes is None:
        max_reply_bytes = state.get("max_reply_bytes")
    if retry_ambiguous is False and state.get("retry_ambiguous"):
        retry_ambiguous = True
    cancel_mod.check_cancelled()
    if cloud_result is not None:
        result = cloud_result
        usage.update(result["meta"].get("usage") or {})
        telemetry.update({"model_mode": "aup", "model_calls": 1})
    else:
        result = call_model(
            prompt=prompt, endpoint=state["endpoint"], model=state["model"],
            model_mode=state.get("model_mode", "api"), api_key_env=state.get("api_key_env", ""),
            local_protocol=state.get("local_protocol"), api_protocol=state.get("api_protocol"), api_policy=state.get("api_policy"), api_mapping=state.get("api_mapping"), api_headers=state.get("api_headers"), api_auth=state.get("api_auth", "bearer"), api_key=state.get("_model_api_key", ""), max_tokens=int(state.get("max_tokens") or 4096),
            temperature=float(state.get("temperature") or 0), ollama_json=bool(state.get("ollama_json")),
            timeout=int(state.get("api_timeout") or 900), stream=bool(state.get("stream", True)),
            reply_path=output / reply_name, usage=usage, telemetry=telemetry,
            call_log_path=call_log_path or (output / "model_calls.json"),
            phase=phase, request_label=request_label, max_retries=max_retries,
            retry_backoff=retry_backoff, retry_ambiguous=retry_ambiguous,
            max_prompt_chars=max_prompt_chars, context_window=context_window, extra_meta=extra_meta,
            max_reply_bytes=max_reply_bytes,
            capabilities={**(state.get("model_capabilities") or state.get("capabilities") or {}),
                          "disable_thinking": state.get("disable_thinking") is True},
        )
    reply_path = output / reply_name
    if reply_path.is_file():
        runner.write_bytes_long(reply_path, result["text"].encode("utf-8"))

    # v3.5.0：输出完整性 / 重复退化 / Markdown 围栏 / 静态质量诊断（共享 utt.output_diagnostics）。
    # 截断/重复退化输出不得进入测试文件落盘；能由项目源码唯一确定的静态问题在此记录为诊断，
    # 执行失败后的确定性与有限模型修复由 utt.test_repair 在独立 attempt 中处理。
    from . import output_diagnostics as _utt_diag
    _text = str(result.get("text") or "")
    _meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    _finish = str(_meta.get("finish_reason") or "").strip().lower() or None
    _parsed_for_diag = None
    _parse_error_text = ""
    try:
        from . import model_output as _utt_model_output
        _parsed_for_diag = _utt_model_output.parse_reply(_text, allowed_test_dirs=test_dir)
    except Exception as _parse_exc:  # noqa: BLE001 - 解析失败仍由 save_model_tests 的既有协议处理
        _parse_error_text = str(_parse_exc)
    _diag_files = _parsed_for_diag.get("files") if isinstance(_parsed_for_diag, dict) else None
    _diag = _utt_diag.analyze_generated_reply(
        _text, files=_diag_files, project_dir=state.get("project_dir"),
        finish_reason=_finish, truncated=(_finish == "length"),
        max_tokens=int(state.get("max_tokens") or 0) or None,
        output_tokens=((_meta.get("usage") or {}).get("completion_tokens")
                       if isinstance(_meta.get("usage"), dict) else None),
        parse_error=_parse_error_text or None)
    try:
        out_diag = {
            "schema_version": _utt_diag.SCHEMA_VERSION, "phase": phase, "request_label": request_label,
            "reply_name": reply_name, "reply_sha256": hashlib.sha256(_text.encode("utf-8")).hexdigest(),
            "finish_reason": _finish, "status": _diag.get("status"), "complete": _diag.get("complete"),
            "truncated": _diag.get("truncated"), "degenerate": _diag.get("degenerate"),
            "issue_codes": _diag.get("issue_codes"), "test_count": _diag.get("test_count"),
            "valid_test_count": _diag.get("valid_test_count"), "assertion_count": _diag.get("assertion_count"),
            "missing_imports": _diag.get("missing_imports"),
            "unclosed_fence_recovery": _diag.get("unclosed_fence_recovery"),
            "analysis": _diag.get("analysis"), "issues": _diag.get("issues"),
        }
        diag_path = output / "output_diagnostics.json"
        prev = runner.read_json(diag_path) if diag_path.is_file() else {}
        if not isinstance(prev, dict) or prev.get("schema_version") != _utt_diag.SCHEMA_VERSION:
            prev = {"schema_version": _utt_diag.SCHEMA_VERSION, "entries": []}
        prev["entries"] = [e for e in (prev.get("entries") or []) if e.get("reply_name") != reply_name]
        prev["entries"].append(out_diag)
        prev["latest"] = out_diag
        runner.save_json(diag_path, prev)
    except Exception:  # noqa: BLE001 - 诊断落盘失败不掩盖主流程
        pass
    if _diag.get("degenerate"):
        raise ModelOutputError(
            "模型输出检测到重复/退化生成，不能作为完整测试：" + "；".join((_diag.get("repetition") or {}).get("reasons") or [])[:300],
            kind="degenerate_generation", raw_path=str(reply_path), detail=str(_diag.get("issue_codes") or ""))
    if _diag.get("truncated") and not _diag.get("empty"):
        raise ModelOutputError(
            "模型输出被截断，不能作为完整测试：" + "；".join((_diag.get("truncation_signals") or [])[:3]),
            kind="truncated_output", raw_path=str(reply_path), detail=str(_diag.get("issue_codes") or ""))
    # 仅围栏未闭合但内容语法完整且无截断信号：确定性补全结尾围栏后再按既有协议解析（原始回复保留不动）。
    _fence_recovered_text = None
    _recov = _diag.get("unclosed_fence_recovery") or {}
    if _parsed_for_diag is None and _recov.get("status") == "recoverable" and _recov.get("body"):
        _fence_recovered_text = _text.rstrip("\n") + "\n```\n"
        try:
            from . import model_output as _utt_model_output2
            _reparsed = _utt_model_output2.parse_reply(_fence_recovered_text, allowed_test_dirs=test_dir)
            if not _reparsed.get("files"):
                _fence_recovered_text = None
        except Exception:  # noqa: BLE001
            _fence_recovered_text = None

    def request_retry(text, json_reply_path):
        cancel_mod.check_cancelled()
        retry_state["retries"] = int(retry_state.get("retries") or 0) + 1
        retried = call_model(
            prompt=text, endpoint=state["endpoint"], model=state["model"],
            model_mode=state.get("model_mode", "api"), api_key_env=state.get("api_key_env", ""),
            local_protocol=state.get("local_protocol"), api_protocol=state.get("api_protocol"), api_policy=state.get("api_policy"), api_mapping=state.get("api_mapping"), api_headers=state.get("api_headers"), api_auth=state.get("api_auth", "bearer"), api_key=state.get("_model_api_key", ""), max_tokens=int(state.get("max_tokens") or 4096),
            temperature=float(state.get("temperature") or 0), ollama_json=bool(state.get("ollama_json")),
            timeout=int(state.get("api_timeout") or 900), stream=bool(state.get("stream", True)),
            reply_path=json_reply_path, usage=usage, telemetry=telemetry,
            call_log_path=call_log_path or (output / "model_calls.json"),
            phase="json_retry", request_label=request_label, max_retries=max_retries,
            retry_backoff=retry_backoff, retry_ambiguous=retry_ambiguous,
            max_prompt_chars=max_prompt_chars, context_window=context_window, extra_meta=extra_meta,
            max_reply_bytes=max_reply_bytes,
            capabilities={**(state.get("model_capabilities") or state.get("capabilities") or {}),
                          "disable_thinking": state.get("disable_thinking") is True},
        )
        retried_text = str(retried.get("text") or "")
        retried_meta = retried.get("meta") if isinstance(retried.get("meta"), dict) else {}
        retried_finish = str(retried_meta.get("finish_reason") or "").strip().lower() or None
        retried_parsed = None
        retried_parse_err = ""
        try:
            retried_parsed = _utt_model_output.parse_reply(retried_text, allowed_test_dirs=test_dir)
        except Exception as rp_exc:  # noqa: BLE001
            retried_parse_err = str(rp_exc)
        retried_files = retried_parsed.get("files") if isinstance(retried_parsed, dict) else None
        retried_usage_meta = retried_meta.get("usage") if isinstance(retried_meta.get("usage"), dict) else {}
        retried_diag = _utt_diag.analyze_generated_reply(
            retried_text, files=retried_files, project_dir=state.get("project_dir"),
            finish_reason=retried_finish, truncated=(retried_finish == "length"),
            max_tokens=int(state.get("max_tokens") or 0) or None,
            output_tokens=(retried_usage_meta.get("completion_tokens")
                           if isinstance(retried_usage_meta, dict) else None),
            parse_error=retried_parse_err or None)
        retry_reply_name = Path(json_reply_path).name
        try:
            retry_entry = {
                "schema_version": _utt_diag.SCHEMA_VERSION, "phase": "json_retry",
                "request_label": request_label, "reply_name": retry_reply_name,
                "reply_sha256": hashlib.sha256(retried_text.encode("utf-8")).hexdigest(),
                "finish_reason": retried_finish, "status": retried_diag.get("status"),
                "complete": retried_diag.get("complete"), "truncated": retried_diag.get("truncated"),
                "degenerate": retried_diag.get("degenerate"), "issue_codes": retried_diag.get("issue_codes"),
                "test_count": retried_diag.get("test_count"), "valid_test_count": retried_diag.get("valid_test_count"),
                "missing_imports": retried_diag.get("missing_imports"),
                "unclosed_fence_recovery": retried_diag.get("unclosed_fence_recovery"),
                "analysis": retried_diag.get("analysis"), "issues": retried_diag.get("issues"),
            }
            diag_path = output / "output_diagnostics.json"
            prev_doc = runner.read_json(diag_path) if diag_path.is_file() else {}
            if not isinstance(prev_doc, dict) or prev_doc.get("schema_version") != _utt_diag.SCHEMA_VERSION:
                prev_doc = {"schema_version": _utt_diag.SCHEMA_VERSION, "entries": []}
            prev_doc["entries"] = [e for e in (prev_doc.get("entries") or [])
                                   if e.get("reply_name") != retry_reply_name]
            prev_doc["entries"].append(retry_entry)
            prev_doc["latest"] = retry_entry
            runner.save_json(diag_path, prev_doc)
        except Exception:  # noqa: BLE001
            pass
        if retried_diag.get("degenerate"):
            raise ModelOutputError(
                "模型格式重试回复检测到重复/退化生成，拒绝落盘："
                + "；".join((retried_diag.get("repetition") or {}).get("reasons") or [])[:300],
                kind="degenerate_generation", raw_path=str(json_reply_path),
                detail=str(retried_diag.get("issue_codes") or ""))
        if retried_diag.get("truncated"):
            raise ModelOutputError(
                "模型格式重试回复被截断，拒绝落盘："
                + "；".join((retried_diag.get("truncation_signals") or [])[:3]),
                kind="truncated_output", raw_path=str(json_reply_path),
                detail=str(retried_diag.get("issue_codes") or ""))
        return retried_text

    try:
        names = runner.save_model_tests(
            output, staged, _fence_recovered_text if _fence_recovered_text is not None else result["text"],
            test_dir, request=(request_retry if cloud_result is None
                               and state.get("retry_invalid_reply", True) is True else None),
            max_prompt_chars=max_prompt_chars, base_tests=base_tests,
            editable_tests=editable_tests, allow_new=allow_new,
        )
    except (json.JSONDecodeError, runner.ModelReplyFormatError, ValueError) as exc:
        raw = output / reply_name
        collision = getattr(exc, "code", None) == "existing_file_conflict"
        raise ModelOutputError(
            str(exc) if collision else f"模型返回内容无法解析为合法测试文件：{exc}",
            kind="existing_file_conflict" if collision else "invalid_tests",
            raw_path=str(raw) if raw.is_file() else "", detail=str(exc)) from exc
    return names, result, usage, telemetry


# ---------------------------------------------------------------------------
# 实践 2：构造改进提示词与改进实验目录
# ---------------------------------------------------------------------------

_HOST_DIAGNOSTIC = re.compile(
    r"(?:^\s*rootdir:|generated xml file:|(?:JAVA_TOOL_OPTIONS|PYTHONPATH|HOME|USERPROFILE)=)",
    re.IGNORECASE)
_HOST_PATH = re.compile(
    r"""(?<![\w:/])(?:[A-Za-z]:[\\/]|\\\\[^\\\s]+\\|/(?!/)(?=[\w.~-]+/))[^"'\r\n<>|]*""")


def _portable_diagnostic(text):
    """Keep relative locations and assertions, omit machine-specific directories."""
    def replace(m):
        # Tracebacks commonly append :line:column or File "...", line N.
        # Do not leak a home directory when a diagnostic is truncated.
        location = re.search(
            r"(?i)(?:^|[/\\])([\w.-]+\.(?:py|java|kt|rs|go|cs|[cm]?[jt]sx?))(?=[:\s,)]|$)", m[0])
        if location:
            return "<local>/" + location[1] + re.sub(r"[^:\d].*$", "", m[0][location.end():])
        return "<local>"
    return _HOST_PATH.sub(replace, sanitize.redact_text(text))


def _prompt_evidence(value):
    """Work only on diagnostic evidence, never rewrite tested code or local artifacts."""
    if isinstance(value, dict):
        return {k: _prompt_evidence(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_prompt_evidence(v) for v in value
                if not (isinstance(v, str) and _HOST_DIAGNOSTIC.search(v))]
    return _portable_diagnostic(value) if isinstance(value, str) else value


def _is_pytest_step(line):
    """Only trust a recognized runner command, not a string in a traceback."""
    header = re.fullmatch(r"步骤 \d+\s+(.+)", line)
    if not header:
        return False
    try:
        argv = json.loads(header[1])
    except (ValueError, RecursionError):
        return False
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        return False
    executable = argv[0].lower().removesuffix(".exe")
    if executable == "pytest":
        return True
    if not re.fullmatch(r"(?:\{python\}|py|python(?:\d+(?:\.\d+)?)?)", executable):
        return False
    # Includes the normal "-m coverage run ... -m pytest" invocation.
    return argv[1:3] == ["-m", "pytest"] or (
        argv[1:4] == ["-m", "coverage", "run"] and
        any(argv[j:j+2] == ["-m", "pytest"] for j in range(4, len(argv) - 1))
    )


def diagnostic_excerpt(lines):
    """Preserve the original 35-line excerpt without copying earlier command arguments."""
    errors = [line for line in lines if "[ERROR]" in line]
    if errors:
        return {"diagnostics": errors[-35:]}
    excerpt = {"diagnostics": lines[-35:]}
    if len(lines) > 35 and not lines[-35].startswith("步骤 "):
        # Only the nearest preceding step can own the first partial block.
        for i in range(len(lines) - 36, -1, -1):
            if lines[i].startswith("步骤 "):
                if _is_pytest_step(lines[i]):
                    excerpt["pytest_continuation"] = True
                break
    return excerpt


def _pytest_counts(line, *, failed):
    """Return the actual counts from a complete pytest footer, quiet or framed."""
    frame = re.fullmatch(r"={2,} +([^=]+?) +={2,}", line)
    text = frame[1] if frame else line
    footer = re.fullmatch(r"(.+) in [0-9]+(?:\.[0-9]+)?s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?", text)
    if not footer:
        return None
    counts = footer[1]
    if not failed:
        return counts if re.fullmatch(r"[1-9][0-9]* passed", counts) else None
    fields = counts.split(", ")
    if all(re.fullmatch(r"[1-9][0-9]* (?:failed|passed|skipped|deselected|xfailed|xpassed|errors?|warnings?)", item)
           for item in fields) and any(item.endswith(" failed") for item in fields):
        return counts
    return None


def _omit_pytest_duration(page, *, repair_mode):
    """Normalize only a matching step's final summary in the copy sent to the model."""
    if not isinstance(page, dict):
        return
    stages = {"生成后测试": page.get("test_execution")} if repair_mode else page.get("stages")
    if not isinstance(stages, dict):
        return
    for label in ("生成后测试", "覆盖率"):
        stage = stages.get(label)
        if not isinstance(stage, dict):
            continue
        continued = stage.pop("pytest_continuation", False) is True
        code, lines = stage.get("exit_code"), stage.get("diagnostics")
        if type(code) is not int or code != (1 if repair_mode else 0) or not isinstance(lines, list):
            continue
        steps = [i for i, line in enumerate(lines) if isinstance(line, str) and line.startswith("步骤 ")]
        if continued:
            steps.insert(0, -1)
        for start, end in zip(steps, steps[1:] + [len(lines)]):
            if start >= 0 and not _is_pytest_step(lines[start]):
                continue
            last = end - 1
            while last > start and isinstance(lines[last], str) and not lines[last].strip():
                last -= 1
            if last == start or not isinstance(lines[last], str):
                continue
            if repair_mode and not any(isinstance(s, str) and s.startswith("FAILED ") for s in lines[start+1:last]):
                continue
            counts = _pytest_counts(lines[last], failed=repair_mode)
            if counts:
                lines[last] = counts


def build_revision_prompt(*, repair_mode, group_tests, evidence_page, initial_prompt,
                          revision_goal="", task=None):
    """统一的改进提示词模板（Notebook 第 8 节 / Web 实践 2 / CLI 共用）。"""
    evidence_page = _prompt_evidence(sanitize.redact_obj(evidence_page))
    _omit_pytest_duration(evidence_page, repair_mode=repair_mode)
    if task is None:
        task = (
            "根据失败测试和工具诊断，自行定位问题并修复测试。只修改测试文件。保留原有需求场景，并按需求判断预期行为。"
            "若需求允许多个等价合法输出，请按需求不变量或集合关系断言，不要仅按单次实现返回值硬编码耦合细节。"
            if repair_mode else
            "根据执行证据补充测试，覆盖目标分支。逐条考虑提供的变异体，设计能区分原程序与变异行为的输入和断言。"
            "可以让同一用例检查多个变异体。只修改测试文件，保留已有的有效场景。"
        )
    if revision_goal:
        task += "\n本组目标：" + revision_goal
    task += ("\n本组只允许修改列出的失败测试文件。" if repair_mode
             else "\n可以新增测试文件，只允许修改列出的已有文件。")
    task += ("\n保留已通过用例的身份、输入和有效断言，不要删除、跳过、吞掉异常或复制同一测试换名。"
             "预期值应有独立的需求或不变量依据，不要把实际输出抄成期望，或让被测函数替自己计算期望。")
    if not repair_mode:
        task += "优先在新文件补充可区分的边界或反例，不要覆盖旧文件以掩盖失败。"
    else:
        task += "若证据不足，保留争议断言供人工核验，不要猜测。"
    reminder = ""
    if repair_mode:
        execution = evidence_page.get("test_execution") if isinstance(evidence_page, dict) else None
        lines = execution.get("diagnostics") if isinstance(execution, dict) else None
        lines = lines if isinstance(lines, list) else []
        highlights = [s.strip()[:260] for s in lines if isinstance(s, str)
                      and s.lstrip().startswith(("FAILED ", "ERROR ", "E ", "> "))]
        reminder = ("\n\n当前任务是修复失败的测试。上轮的生成指令仅作背景。"
                    "保留测试名、输入、有效断言和通过的场景。不要增删、跳过或放宽测试。"
                    "如遇独立规格与实现冲突，保留规格，不能把失败改成通过。")
        if highlights:
            reminder += "\n失败摘要（执行数据）\n" + "\n".join(highlights[:8])
        if any("DID NOT RAISE" in s for s in highlights):
            reminder += ("\nDID NOT RAISE 说明本次调用没有抛出预期异常。若异常预期仅为源码推断，"
                         "请追踪实际输入下的控制流和返回值，用具体结果断言替换错误的异常预期；"
                         "不要更换参数去触发另一条路径。")
        reminder += '\nfiles 必须是数组，例如 {"files":[{"path":"原文件相对路径","content":"修复后的完整内容"}]}。'
    return (
        task + "\n\n上轮实际执行的测试\n"
        + json.dumps(group_tests, ensure_ascii=False, indent=2)
        + "\n\n执行证据\n" + json.dumps(evidence_page, ensure_ascii=False, separators=(",", ":"))
        + "\n\n原始需求和源码上下文\n" + initial_prompt
        + reminder + "\n\n仅返回本组修改或新增的测试文件，格式为 files JSON。"
    )


def select_revision_evidence(feedback, *, repair_mode, coverage_start=0, mutation_start=0,
                             mutation_page_size=None, evidence_page_size=None):
    """按分页参数截取反馈证据，供 Notebook/Web/CLI 复用。"""
    for key, value in (("coverage_start", coverage_start), ("mutation_start", mutation_start),
                       ("mutation_page_size", mutation_page_size), ("evidence_page_size", evidence_page_size)):
        if value is None and key.endswith("_page_size"):
            continue
        if type(value) is not int or value < 0:
            raise ConfigError(f"{key} 必须是非负整数。", field=key)
    if repair_mode:
        # Only the failing test stage goes into a repair prompt. Do not
        # advertise other evidence as selected in CLI or preflight counts.
        return {"test_execution": (feedback.get("stages") or {}).get("生成后测试", {})}, [], []
    ordered_mutation = sorted(feedback.get("mutation_gaps") or [], key=lambda item: item.get("status") != "SURVIVED")
    mutation_end = None if mutation_page_size is None else mutation_start + mutation_page_size
    coverage_end = None if evidence_page_size is None else coverage_start + evidence_page_size
    mutation_page = ordered_mutation[mutation_start:mutation_end]
    coverage_page = (feedback.get("coverage_gaps") or [])[coverage_start:coverage_end]
    evidence_page = {
        "stages": feedback.get("stages") or {},
        "warnings": feedback.get("warnings") or [],
        "coverage_gaps": coverage_page,
        "mutation_scores": feedback.get("mutation_scores") or [],
        "mutation_gaps": [{k: v for k, v in item.items() if k != "report"} for item in mutation_page],
    }
    return evidence_page, mutation_page, coverage_page


def revision_selection(options, *, repair_mode, coverage_count, mutation_count):
    """Record the actual half-open slices of the source attempt without duplicating its code."""
    return {
        "repair_mode": bool(repair_mode),
        "coverage_start": options.get("coverage_start", 0) if coverage_count else 0,
        "coverage_count": coverage_count,
        "mutation_start": options.get("mutation_start", 0) if mutation_count else 0,
        "mutation_count": mutation_count,
    }


def create_revision_experiment(*, source_output, source_attempt, staged, runs_dir, prior_settings,
                               revision_round, round_variant, page=1, prompt_text="",
                               initial_prompt="", feedback=None, prompt_sha256="",
                               parent_extra=None, keep_prior_baseline=False, round_state="draft",
                               baseline_source="改进链", draft_only=False, cancel_expected=None):
    """创建改进实验目录并写入继承配置、基线指针、反馈与提示词。"""
    runner = _runner()
    source_output = Path(source_output)
    staged = runner.require_revision_snapshot(source_output, staged)
    normalized = config_schema.normalize_settings(prior_settings or {})
    # The revision uses an immutable project snapshot. Preserve its actual
    # module/target metadata without turning detection fields into user overrides.
    for field, kind in (("module_roots", list), ("target_unit", dict)):
        if isinstance((prior_settings or {}).get(field), kind):
            normalized[field] = kind(prior_settings[field])
    new_output, new_staged = runner.begin_experiment(
        staged, Path(runs_dir),
        {
            "variant": round_variant,
            "design_id": round_variant,
            "design_role": "revision",
            "model": normalized.get("model") or "",
            "model_tag": normalized.get("model_tag") or "",
            "focus_files": normalized.get("focus_files") or [],
            "context_files": normalized.get("context_files") or [],
            "test_dir": normalized.get("test_dir"),
            "test_dirs": normalized.get("test_dirs"),
            "run_exclude": normalized.get("run_exclude"),
            "project_dir": str(normalized.get("project_dir") or source_output),
        },
        role="revision", round_no=int(revision_round or 0), page=int(page or 1), parent=source_output,
    )
    new_settings = {
        **normalized,
        "variant": round_variant,
        "revision_round": int(revision_round or 0),
        "prompt_sha256": prompt_sha256,
        "prompt_source": "模型改进反馈",
        "reply_source": "模型连接",
        "design_id": round_variant,
        "design_role": "revision",
        "pair_id": normalized.get("design_id") or source_output.name,
        "prompt_variant": round_variant,
        "round_state": round_state,
        "model_mode": normalized.get("model_mode") or "api",
        "template": runner.template_fingerprint(),
        "sampled_at": datetime.now().isoformat(timespec="seconds"),
    }
    runner.save_experiment_settings(new_output, new_settings)
    prior_baseline = source_output / "baseline.json"
    if keep_prior_baseline and prior_baseline.is_file():
        from .storage import atomic_write_bytes
        atomic_write_bytes(new_output / "baseline.json", prior_baseline.read_bytes())
    else:
        runner.save_baseline(
            new_output,
            runner.baseline_pointer(source_output, attempt=Path(source_attempt).name, source=baseline_source),
        )
    pointer = {"experiment": source_output.name, "attempt": Path(source_attempt).name,
               "revision_round": int(revision_round or 0), "page": int(page or 1)}
    parent_hash = round_review.file_identity(Path(source_attempt) / "execution_summary.json")
    if parent_hash:
        pointer["attempt_sha256"] = parent_hash
    if (prior_settings or {}).get("generation_id"):
        pointer["generation_id"] = prior_settings["generation_id"]
    if parent_extra:
        pointer.update(parent_extra)
    runner.save_json(new_output / "parent_attempt.json", pointer)
    if feedback is not None:
        runner.save_json(new_output / "feedback.json", feedback)
    for name in ("requirements.txt", "project_inventory.json", "context_selection.json", "project_plan.json"):
        old_file = source_output / name
        if old_file.is_file():
            (new_output / name).write_bytes(old_file.read_bytes())
    if initial_prompt:
        (new_output / "initial_prompt.txt").write_bytes(initial_prompt.encode("utf-8"))
    (new_output / "prompt.txt").write_bytes(str(prompt_text).encode("utf-8"))
    runner.update_experiment_status(new_output, "generating", note=f"生成第 {int(revision_round or 0)} 轮改进稿")
    return new_output, new_staged, new_settings


# ---------------------------------------------------------------------------
# 终评：证据、缺陷注入、评分卡、对比、报告、归档、账本（统一实现）
# ---------------------------------------------------------------------------

def finalize_attempt(output, attempt, *, staged=None, settings=None, defect_limit=20, defect_seed=0,
                     requirements=None, requirements_mode=None, test_origin=None, progress=None,
                     quality_notes_override=None, test_version="original", parent_output=None):
    """完成一轮执行后的全部收尾工作；返回结果字典。"""
    runner = _runner()
    output = Path(output)
    attempt = Path(attempt)
    staged = staged or runner.project_snapshot_path(output)
    settings = settings if settings is not None else runner.read_json(output / "run.json")
    settings = settings if isinstance(settings, dict) else {}
    selected_focus = list(settings.get("focus_files") or [])
    if requirements is None:
        req_path = output / "requirements.txt"
        requirements = req_path.read_text(encoding="utf-8", errors="replace").strip() if req_path.is_file() else ""
    requirements_mode = requirements_mode or settings.get("requirements_mode") or "spec"
    test_origin = (test_origin or settings.get("test_origin")
                   or ("source_inferred" if requirements_mode == "exploratory" else "requirement"))
    runner.update_experiment_status(output, "scoring", note="评分、缺陷注入与归档")
    evidence = runner.feedback_evidence(attempt, staged, selected_focus)
    runner.save_json(attempt / "feedback.json", evidence)
    defect_limit = int(defect_limit if defect_limit is not None else 20)
    defect_seed = int(defect_seed or 0)
    if defect_limit > 0:
        defect = runner.defect_injection(
            attempt, staged, selected_focus, limit=defect_limit, seed=defect_seed,
            progress=progress or (lambda *_args, **_kwargs: None))
    else:
        defect = {"status": "已关闭", "reason": "defect_limit 为 0。", "cases": [], "detected": 0,
                  "judged": 0, "detection_rate": None, "baseline_tests": None}
    executed_names = runner.read_json(attempt / "inputs" / "generated_files.json")
    test_texts = []
    for name in executed_names:
        path = attempt / "executed_tests" / runner.relative_path(name)
        if path.is_file():
            test_texts.append((name, runner.read_source(path)[0]))
    summary = runner.read_json(attempt / "execution_summary.json") if (attempt / "execution_summary.json").is_file() else {}
    stages = summary.get("stages") or {}
    artifacts = summary.get("artifacts") or []
    metrics = summary.get("metrics") or {}
    scorecard = runner.quality_scorecard(
        metrics, stages, evidence, test_texts, requirements, defect=defect,
        requirements_mode=requirements_mode, test_origin=test_origin)
    scorecard["feedback_sha256"] = round_review.file_identity(attempt / "feedback.json")
    runner.save_json(attempt / "scorecard.json", scorecard)
    for note in runner.headroom_notes(scorecard):
        print("改进空间提示：" + note)
    comparison = None
    baseline_attempt = runner.resolve_baseline(output)
    if baseline_attempt is not None:
        comparison = runner.compare_experiments(baseline_attempt, attempt)
        runner.save_json(attempt / "comparison.json", comparison)
        (attempt / "Comparison_Analysis.md").write_text(runner.comparison_markdown(comparison), encoding="utf-8")
    review = round_review.analyze_attempt(attempt, summary, scorecard)
    runner.save_json(attempt / "round_review.json", review)
    stage_lines = [f"- {title}：{item.get('diagnosis') or item['status']}（退出码 {item['exit_code']}）"
                   for title, item in stages.items()]
    counts = {name: item["test_counts"] for name, item in metrics.items() if "test_counts" in item}
    coverage_kinds = sorted({item["type"] for item in metrics.values()
                             if item.get("type") in {"JaCoCo", "coverage.py", "LCOV", "Cobertura",
                                                     "istanbul", "Go cover"}})
    requirement_note = (
        "探索式模式：没有独立需求条款，断言字面量可追溯率不适用；测试预期来自公开 API 语义与源码推断。"
        if requirements_mode == "exploratory" else
        f"覆盖率报告：{'、'.join(coverage_kinds) or '未采集'}。本轮范围：{'、'.join(selected_focus)}。"
    )
    quality_notes = {
        "执行范围与失败原因": "\n".join(stage_lines) or "无阶段记录",
        "逐用例核对（需求、输入前提、预期断言、执行结果）":
            "结构化用例计数：" + (json.dumps(counts, ensure_ascii=False) if counts else "未采集")
            + "。逐条对照需求请结合 executed_tests 与测试报告。",
        "需求覆盖与断言核验": requirement_note,
        "缺陷检出证据": runner.mutation_summary_text(evidence["mutation_scores"]),
        "遗漏与总体结论": "未覆盖行与存活变异体见反馈证据；缺口条数以 feedback.json 为准。",
    }
    if quality_notes_override:
        quality_notes.update(quality_notes_override)
    current_variant = settings.get("variant") or ""
    model_name = settings.get("model") or ""
    notes = ["# 测试用例质量分析",
             f"模型：{model_name}　执行版本：{test_version}　配置组：{current_variant or '未命名'}",
             f"测试判定：{stages.get('生成后测试', {}).get('diagnosis', '未执行')}",
             "## 质量评分卡", runner.scorecard_markdown(scorecard)]
    review_text = round_review.digest_text(review)
    if review_text:
        notes += ["## 本轮核对", review_text]
        if progress and review.get("headline"):
            progress("本轮核对 · " + review["headline"])
    notes.extend(f"## {topic}\n\n{note.strip() or '待填写'}" for topic, note in quality_notes.items())
    if defect.get("status") == "完成":
        notes.append("## 缺陷注入\n\n注入 %d 处，可判定 %d 处，检出 %d 处（%s%%）。基线 %s 条用例通过。明细见Defect_Injection.md。"
                     % (len(defect["cases"]), defect["judged"], defect["detected"],
                        defect["detection_rate"], defect["baseline_tests"]))
    else:
        notes.append("## 缺陷注入\n\n已跳过：%s" % (defect.get("reason") or "未启用"))
    if comparison:
        notes.append("## 改进前后对比\n\n详见 `Comparison_Analysis.md` 与 `comparison.json`。\n\n```\n"
                     + runner.comparison_console(comparison) + "\n```")
    else:
        notes.append("## 改进前后对比\n\n本轮未登记对比基准，没有前后差异可报。")
    (attempt / "Quality_Analysis.md").write_text("\n\n".join(notes) + "\n", encoding="utf-8")
    runner.write_report(attempt, stages, artifacts, metrics)
    archive = runner.archive_attempt(attempt)
    ledger = runner.append_ledger(attempt)
    runner.update_experiment_status(output, "finished", note="评分、缺陷注入、报告与账本完成")
    if parent_output is not None:
        parent_output = Path(parent_output)
        if parent_output.resolve() != output.resolve() and output.parent.resolve() in {
                parent_output.resolve(), (parent_output / "batches").resolve()}:
            runner.update_experiment_status(parent_output, "finished", note="批次实验收尾完成")
    return {
        "evidence": evidence, "defect": defect, "scorecard": scorecard, "comparison": comparison,
        "round_review": review,
        "archive": archive, "ledger": ledger,
    }


# ---------------------------------------------------------------------------
# 离线恢复：从已保存的原始回复重新解析（不再调用模型）
# ---------------------------------------------------------------------------

def resume_from_saved_reply(output, staged=None, *, reply_name="model_reply.txt", test_dir=None,
                            base_tests=None, editable_tests=(), allow_new=True):
    runner = _runner()
    output = Path(output)
    staged = staged or runner.project_snapshot_path(output)
    reply_path = output / reply_name
    if not reply_path.is_file():
        raise FileNotFoundError(f"未找到已保存的原始回复：{reply_path}")
    settings = {}
    if (output / "run.json").is_file():
        try:
            settings = runner.read_json(output / "run.json")
        except (OSError, ValueError):
            settings = {}
    test_dir = test_dir or settings.get("test_dir") or "tests"
    reply_text = reply_path.read_bytes().decode("utf-8-sig", errors="replace")
    try:
        names = runner.save_model_tests(
            output, staged, reply_text, test_dir, request=None,
            max_prompt_chars=settings.get("max_prompt_chars"), base_tests=base_tests,
            editable_tests=editable_tests, allow_new=allow_new)
    except (json.JSONDecodeError, runner.ModelReplyFormatError, ValueError) as exc:
        if getattr(exc, "code", None) == "existing_file_conflict":
            raise ModelOutputError(str(exc), kind=exc.code, raw_path=str(reply_path)) from exc
        raise ModelOutputError(f"已保存的原始回复仍无法解析：{exc}", kind="invalid_tests",
                               raw_path=str(reply_path), detail=str(exc)) from exc
    runner.update_experiment_status(output, "generated", note="从已保存的模型原始回复离线恢复")
    return names
