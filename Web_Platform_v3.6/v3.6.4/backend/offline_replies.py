"""Review one independent batch response, without replaying a cloud or model request.

Never change the parent run or trust an absolute path from its telemetry. A reviewed
candidate becomes a separate, local-only draft. It never counts as acceptance of
the rejected request.
"""
from __future__ import annotations

import ast
import codeop
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import tokenize
from zipfile import BadZipFile, ZipFile

from . import runner_bridge as bridge
from utt import model_output, sanitize

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_FENCE = re.compile(r"\A[ \t]*" + chr(96)*3 + r"(?:python|py)?[ \t]*\r?\n", re.I)
_PY_DEF = re.compile(r"^(?:async +)?def +(test\w*) *\(")
_FILES = ("batch_requests.json", "batch_results.json")


def _hash(buf):
    return hashlib.sha256(buf).hexdigest()


def _file(root, rel):
    path = root / rel
    if (path.resolve() != path or any(bridge.runner._is_link_like(p)
            for p in (root, path.parent, path)) or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("恢复文件缺失或路径异常，不能读取。")
    return path


def _read(root, rel, limit):
    with _file(root, rel).open("rb") as fh:
        raw = fh.read(limit+1)
    if len(raw)>limit:
        raise ValueError("本地记录超过恢复大小限制。")
    return raw


def _snapshot_digest(root):
    path = _file(root, "project_snapshot.zip")
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unique(pairs):
    result = {}
    for k,v in pairs:
        if k in result:
            raise ValueError("记录有重复字段。")
        result[k] = v
    return result


def _record(root, name):
    doc = json.loads(_read(root, name, 16*1024*1024), object_pairs_hook=_unique)
    if not isinstance(doc, dict):
        raise ValueError("批次记录格式异常。")
    return doc


def _index(doc):
    rows = doc.get("requests")
    if (doc.get("batch_mode")!="independent" or not isinstance(rows,list)
            or type(doc.get("request_count")) is not int or len(rows)!=doc["request_count"]):
        raise ValueError("请求数量不一致或不属于独立批次。")
    by_id = {}
    for row in rows:
        rid = row.get("request_id") if isinstance(row,dict) else None
        if not isinstance(rid,str) or not _ID.fullmatch(rid) or rid.casefold() in by_id:
            raise ValueError("请求编号不合法或重复。")
        by_id[rid.casefold()] = row
    return by_id


def _pairs(plan, results):
    wanted, got = _index(plan), _index(results)
    if (wanted.keys()!=got.keys() or results.get("duplicate_result_ids")
            or results.get("unknown_result_ids")):
        raise ValueError("批次请求无法唯一对应。")
    for key, item in wanted.items():
        other = got[key]
        if any(not isinstance(item.get(k), str) or not item[k] or item[k]!=other.get(k)
               for k in ("request_id","target","allowed_output_path","prompt_sha256")):
            raise ValueError("请求、目标、提示词或允许路径与计划不一致。")
        if any(row.get("platform_allowed_path", item["allowed_output_path"]) != item["allowed_output_path"]
               for row in (item, other)):
            raise ValueError("平台允许路径与计划不符。")
        if other.get("status") == "rejected" and other.get("raw_reply_sha256"):
            yield other


def _candidate(root, rec):
    rid = rec["request_id"]
    raw = _read(root,Path("batch_replies")/(rid+".txt"),bridge.MAX_MODEL_REPLY_BYTES)
    sha = _hash(raw)
    if not raw or rec["raw_reply_sha256"]!=sha or rec.get("output_sha256",sha)!=sha:
        raise ValueError("原始回复与批次摘要不符，停止恢复。")
    text = raw.decode("utf-8-sig")
    if not text.strip():
        raise ValueError("原始回复为空，停止恢复。")
    if text!=sanitize.redact_text(text) or "\0" in text:
        raise ValueError("回复包含敏感或非法内容，已阻止预览。")
    settings_bytes = _read(root, "run.json", 16 * 1024 * 1024)
    settings = json.loads(settings_bytes, object_pairs_hook=_unique)
    if not isinstance(settings, dict):
        raise ValueError("实验配置格式异常。")
    dirs = settings.get("test_dirs") or settings.get("test_dir") or "tests"
    rel = model_output.validate_test_path(rec["allowed_output_path"],dirs)
    target = model_output.validate_relative_project_path(rec["target"])
    return text, sha, settings_bytes, dirs, rel, target


def choices(root):
    """Only offer replies that still satisfy the preview's identity and content checks."""
    invalid = (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError)
    try:
        rows = list(_pairs(*(_record(root, name) for name in _FILES)))
    except invalid:
        return []
    offered = []
    for row in rows:
        try:
            _candidate(root, row)
        except invalid:
            continue
        offered.append({"id": row["request_id"], "target": sanitize.redact_text(row["target"]),
                        "truncated": row.get("truncated") is True or row.get("finish") == "length"})
    return offered


def stopped_before_reply(root, status):
    """Require a terminal generation history and no evidence of tests or a saved answer."""
    if status not in ("failed", "cancelled") or any(os.path.lexists(root / name) for name in (
            "generated_files.json", "generated_tests", "reviewed_tests", "attempts",
            "batch_requests.json", "batch_results.json", "aup_execution.json", "model_reply_parse.json")):
        return False
    try:
        record = _record(root, "run.json")
        history = [item["status"] for item in record.get("status_history") or []]
        if (record.get("status") != status or history[-2:] != ["generating", status]
                or any(s not in {"created", "planning", "planned", "prompt_ready", "generating"}
                       for s in history[:-1])):
            return False
        blank = os.path.lexists(root / "model_reply.txt")
        if blank and _file(root, "model_reply.txt").stat().st_size != 0:
            return False
        if not os.path.lexists(root / "model_calls.json"):
            return status == "cancelled" and not blank
        log = _record(root, "model_calls.json")
        calls = log.get("calls")
        return (isinstance(calls, list) and bool(calls) and not log.get("discarded_count")
                and all(isinstance(call, dict) and call.get("status") == "error"
                        and call.get("response_saved") is False for call in calls)
                and (not blank or calls[-1].get("error_kind") == "empty_response"))
    except (OSError, ValueError, TypeError, RecursionError, KeyError):
        return False


def single_reply_rejected(root):
    """Only a bound, rejected reply can explain the absence of a local execution."""
    if any(os.path.lexists(root / name) for name in (
            "generated_files.json", "generated_tests", "reviewed_tests", "attempts",
            "batch_requests.json", "batch_results.json", "aup_execution.json")):
        return False
    try:
        parsed = _record(root, "model_reply_parse.json")
        if (parsed.get("mode") != "rejected" or not parsed.get("error_code")
                or parsed.get("files_count") != 0 or parsed.get("recovered") is not False):
            return False
        history = _record(root, "run.json").get("status_history") or []
        if any(not isinstance(item, dict) or item.get("status") in (
                "generated", "executing", "executed", "scoring", "finished") for item in history):
            return False
        reply = _read(root, "model_reply.txt", bridge._effective_max_reply_bytes())
        return (bool(reply.strip()) and parsed.get("raw_sha256") == _hash(reply)
                and bridge._reply_content_state(root) is True)
    except (OSError, ValueError, TypeError, RecursionError, KeyError):
        return False


def rejected_before_execution(root):
    """Only classify generation when all requests have explicit pre-write rejections."""
    if any(os.path.lexists(root / name) for name in
           ("generated_files.json", "generated_tests", "reviewed_tests", "attempts")):
        return False
    try:
        plan, results = (_record(root, f) for f in _FILES)
        rows = list(_pairs(plan, results))
        return (bool(rows) and len(rows) == plan["request_count"]
                and results.get("accepted_request_count", 0) == 0
                and results.get("failed_request_count", len(rows)) == len(rows)
                and all(row.get("failure_stage") in ("格式解析", "输出完整性检查") for row in rows))
    except (OSError, ValueError, TypeError, RecursionError, KeyError):
        return False


def _module(src, *, partial=False):
    # Parsing and compilation only. No imports or execution of the returned source.
    tree = ast.parse(src)
    compile(tree, "<offline-preview>", "exec")
    tests = [f for f in tree.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
             and f.name.startswith("test")]
    names = [f.name for f in tests]
    # A reply can stop at a syntactically valid assignment or docstring.
    # For truncated Python accept only ordinary tests with a visible check.
    if partial:
        for test in tests:
            if not any(isinstance(n, ast.Assert) or (
                    isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("raises", "warns", "fail"))
                    for n in ast.walk(test)):
                raise ValueError("截断回复中存在无法确认完整的测试。")
    if not names or len(names)!=len(set(names)):
        raise ValueError("无法识别独立且不重名的顶层测试函数，请人工检查。")
    return len(names)


def _prefix(text):
    """Only remove a provably incomplete final test, never repair its assertions."""
    opening = _FENCE.match(text)
    body = text[opening.end():] if opening else text
    if re.search(r"(?m)^[ \t]*"+chr(96)*3, body) or len(body)>300_000:
        raise ValueError("无法安全区分多个代码块或回复过长。")
    try:
        return body, "", _module(body, partial=True)
    except SyntaxError as error:
        line = error.lineno
    # Token positions exclude comments, strings, and indented functions.
    starts = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(body).readline):
            if tok.start[1]==0 and tok.type==tokenize.NAME and _PY_DEF.match(tok.line):
                starts.append(tok.start[0])
    except tokenize.TokenError:
        pass
    if len(starts)<2 or not line or line<starts[-1]:
        raise ValueError("未找到可证明完整的测试前缀。")
    lines = body.splitlines(keepends=True)
    prefix = "".join(lines[:starts[-1]-1])
    tail = "".join(lines[starts[-1]-1:])
    if codeop.compile_command(tail,symbol="exec") is not None:
        raise ValueError("末尾并非单独截断的测试函数。")
    count = _module(prefix, partial=True)
    if count != len(starts)-1:
        raise ValueError("测试边界不明确。")
    return prefix,tail,count


def _preview(root, rid):
    if not isinstance(rid,str) or not _ID.fullmatch(rid):
        raise ValueError("请求编号无效。")
    plan, results = (_record(root,f) for f in _FILES)
    rec = {r["request_id"]: r for r in _pairs(plan, results)}.get(rid)
    if rec is None:
        raise ValueError("未找到对应的已拒绝回复。")
    text, sha, settings_bytes, dirs, rel, target = _candidate(root, rec)
    truncated = rec.get("finish")=="length" or rec.get("truncated") is True
    info = dict(request_id=rid, path=rel, target=target, sha256=sha, raw=text,
                truncated=truncated, test_count=None, code="", discarded="", issue="")
    tail = ""
    count = None
    try:
        if (rec.get("conflicts") or rec.get("failure_stage") not in ("格式解析", "输出完整性检查")
                or rec.get("error_kind") in ("degenerate_generation", "empty_output")):
            raise ValueError("存在路径冲突。")
        if truncated:
            if not rel.lower().endswith(".py") or rec.get("error_kind") not in (
                    "truncated_code_fence","truncated_output"):
                raise ValueError("截断格式不支持。")
            code, tail, count = _prefix(text)
            candidate = code
        else:
            candidate = text
        parsed = model_output.parse_reply(candidate, expected_path=rel, allowed_test_dirs=dirs)
        checked = model_output.validate_files_for_target(parsed["files"],test_dirs=dirs,
                      expected_path=rel, target=target, strict_expected=True)
        if len(checked)!=1 or checked[0]["path"]!=rel:
            raise ValueError("输出目标不唯一。")
        if not truncated:
            code=checked[0]["content"]
            if rel.lower().endswith(".py"):
                count=_module(code)
        elif checked[0]["content"].strip()!=code.strip():
            raise ValueError("预览内容发生变化。")
    except (SyntaxError,ValueError,RecursionError,OverflowError,model_output.ModelOutputParseError,
            model_output.ModelOutputValidationError):
        info["issue"]="无法无歧义地提取完整测试，已保留原文。请人工检查，不能直接执行。"
        return info
    info.update(code=code,discarded=tail,test_count=count)
    snapshot_sha = _snapshot_digest(root) if (root / "project_snapshot.zip").is_file() else ""
    info.update(snapshot_sha256=snapshot_sha, settings_sha256=_hash(settings_bytes),
                prompt_sha256=rec["prompt_sha256"], can_save=bool(snapshot_sha))
    bind = [root.name, rid, rel, target, info["prompt_sha256"], sha, _hash(code.encode()),
            info["settings_sha256"], snapshot_sha]
    info["preview_id"] = _hash(json.dumps(bind).encode())
    return info


def preview(root, rid):
    try:
        return _preview(root,rid)
    except (OSError,UnicodeError,TypeError,RecursionError,KeyError) as exc:
        raise ValueError("批次文件缺失或格式异常。") from exc


def save_draft(root, rid, preview_id):
    """Revalidate on confirmation. Publish only a complete sibling, never modify the failed run."""
    info = preview(root,rid)
    if not preview_id or info.get("preview_id")!=preview_id or not info.get("can_save"):
        raise ValueError("预览已失效或快照缺失，请重新预览。")
    return _publish(root, rid, preview_id, info)


def _publish(root, rid, preview_id, info):
    rename = "renames" in info
    targets = info["focus_files"] if rename else [info["target"]]
    source_bytes = _read(root, "run.json", 16 * 1024 * 1024)
    if _hash(source_bytes) != info["settings_sha256"]:
        raise ValueError("实验配置已经变化，请重新预览。")
    source = json.loads(source_bytes, object_pairs_hook=_unique)
    destination = root.parent/("offline-"+preview_id[:24])
    if os.path.lexists(destination):
        raise ValueError("该离线草稿已存在，请刷新实验列表。")
    runner = bridge.runner
    # Copy only the configuration for evaluating a local snapshot, never credentials,
    # model replies, payment state, attempts or a model endpoint.
    keys = ("framework","test_dir","test_dirs","source_encoding","test_command","coverage_command",
            "mutation_command","baseline_command","report_patterns","run_exclude","timeout_seconds",
            "coverage_timeout_seconds","mutation_timeout_seconds","mutmut_workers","defect_limit",
            "defect_seed","requirements_mode","test_origin","language","scan_exclude","project_name",
            "module_roots","mutation_threads","mutation_timeout_constant","test_scope")
    settings = {k:source[k] for k in keys if k in source}
    settings.update(variant="离线恢复 · "+rid,model_mode="offline",model="本地恢复草稿",
                    focus_files=targets, status="generated", offline_recovery=True,
                    runs_root=str(root.parent), template_version=runner.TEMPLATE_VERSION)
    with tempfile.TemporaryDirectory(dir=root.parent,prefix=".restore-") as tmp:
        draft = Path(tmp) / destination.name
        draft.mkdir()
        snapshot=draft/"project_snapshot.zip"
        shutil.copyfile(_file(root,"project_snapshot.zip"),snapshot)
        if _snapshot_digest(draft) != info["snapshot_sha256"]:
            raise ValueError("快照已变化，请重新预览。")
        try:
            with ZipFile(snapshot) as archive:
                for target in targets:
                    archive.getinfo(target)
        except (BadZipFile, KeyError) as exc:
            raise ValueError("快照损坏或缺少目标源码，已阻止保存。") from exc
        files = info["payload"] if rename else [{"path":info["path"],"content":info["code"]}]
        payload=json.dumps({"files":files},ensure_ascii=False)
        runner.save_tests(draft,snapshot,payload,settings.get("test_dirs") or settings.get("test_dir") or "tests",
                          expected_path=info.get("path"),target=info.get("target",""))
        # A recovered draft is not a second generation. Preserve the bound
        # prompt when available, otherwise label the local provenance explicitly.
        prompt_hash = info["prompt_sha256"]
        if not re.fullmatch("[0-9a-f]{64}",prompt_hash):
            raise ValueError("提示词摘要无效。")
        rel_prompt = Path("batch_prompts") / f"{rid}-{prompt_hash[:12]}.txt"
        if rename:
            rel_prompt = Path("prompt.txt")
        if os.path.lexists(root/rel_prompt):
            prompt = _read(root,rel_prompt,bridge.MAX_MODEL_REPLY_BYTES)
            if _hash(prompt)!=prompt_hash:
                raise ValueError("原始提示词与摘要不一致。")
        else:
            prompt = f"离线恢复记录，未重新生成。原始提示词未附带，原 SHA-256 {prompt_hash}".encode()
        (draft/"prompt.txt").write_bytes(prompt)
        settings["prompt_sha256"]=_hash(prompt)
        if os.path.lexists(root/"requirements.txt"):
            (draft/"requirements.txt").write_bytes(_read(root,"requirements.txt",bridge.MAX_MODEL_REPLY_BYTES))
        if rename:
            inputs = draft/"requirements.txt"
            if (_hash(inputs.read_bytes()) if inputs.exists() else None) != info["requirements_sha256"]:
                raise ValueError("需求已变化，请重新预览。")
            settings["file_renames"] = info["renames"]
            settings["rename_reason"] = info["reason"]
            settings["recovery_parent"] = root.name
            settings["original_reply_sha256"] = info["sha256"]
        for name in ("coverage_command","baseline_command","mutation_command"):
            settings.setdefault(name,[])
        settings.setdefault("defect_limit", 0)
        settings.setdefault("timeout_seconds",120)
        settings.setdefault("report_patterns",[])
        if not settings.get("test_command"):
            raise ValueError("缺少本地测试命令，请下载代码并核对。")
        runner.save_experiment_settings(draft,settings)
        audit = dict(parent=root.name,request_id=rid,original_sha256=info["sha256"],preview_id=preview_id)
        if rename:
            if preview_rename(root)["preview_id"] != preview_id:
                raise ValueError("来源记录已变化，请重新预览。")
            from datetime import datetime, timezone
            audit.update({k:info[k] for k in ("renames","reason","snapshot_sha256","settings_sha256",
                        "requirements_sha256","prompt_sha256","suggestions","focus_files")})
            audit.update(confirmed_at=datetime.now(timezone.utc).isoformat(), new_model_calls=0,
                         files_sha256={item["path"]:_hash((draft/"generated_tests"/item["path"]).read_bytes())
                                       for item in files})
            runner.preflight_attempt(draft)
        else:
            audit.update(draft_sha256=_hash(info["code"].encode()),truncated=info["truncated"],
                         discarded_chars=len(info["discarded"]),test_count=info["test_count"])
        runner.save_json(draft/"offline_recovery.json", audit)
        if os.path.lexists(destination):
            raise ValueError("该离线草稿已存在，请刷新实验列表。")
        draft.rename(destination)
    return {"experiment":destination.name,"executed":False}


def _suffix(name):
    """Preserve discovery suffixes when proposing a new name."""
    return next((s for s in ("_test.py", "_test.go", ".spec.ts", ".test.ts", ".test.js",
                ".spec.js", ".test.tsx", ".test.jsx", ".test.mjs", ".test.cjs", "Tests.cs",
                "Test.java", "Test.kt") if name.endswith(s)), Path(name).suffix)


def _rename_check(old, new, dirs, code):
    path = Path(model_output.validate_test_path(new, dirs))
    if (path.parent.as_posix() != Path(old).parent.as_posix() or
            new.casefold() == old.casefold() or not new.endswith(_suffix(old)) or
            not re.fullmatch(r"[\w][\w .-]{0,178}", path.name) or
            (new.endswith(".py") and not (path.name.startswith("test_") or path.name.endswith("_test.py")))):
        raise ValueError("请仅在原目录更改测试文件名，保留测试发现规则和原扩展名。")
    if new.endswith(".java") and re.search(r"\bpublic\s+(?:(?:final|abstract|sealed)\s+)*(?:class|enum|interface|record)\b", code):
        raise ValueError("Java public 类型名与文件名绑定，请按新路径重新生成并核对类型。")


def _conflict_noted(root):
    if os.path.lexists(root / "file_conflict.json"):
        return True
    # Older merged AUP runs stored the reason only on the rejected request.
    message = "目标与已有项目文件冲突"
    if message in str(_record(root,"run.json").get("failure_reason","")):
        return True
    if not os.path.lexists(root/"batch_results.json"):
        return False
    batch = _record(root,"batch_results.json")
    return batch.get("batch_mode")=="merged" and any(
        isinstance(r,dict) and message in str(r.get("rejection_reason") or r.get("error_message"))
        for r in (batch.get("requests") or []))


def _rename_inputs(root):
    """Bind an entire single reply. Never turn a feedback patch into a full suite."""
    if any(os.path.lexists(root / p) for p in (
            "generated_files.json", "generated_tests", "reviewed_tests", "attempts", "model_reply_retry.txt", "base_tests.json", "revision_meta.json")):
        raise ValueError("已有执行、测试或多次修复回复，不能按单次生成恢复。")
    source = _record(root, "run.json")
    if (source.get("status") != "failed" or source.get("offline_recovery")
            or source.get("design_role") == "revision" or source.get("revision_round")):
        raise ValueError("只支持失败的完整生成回复，改进补丁不能单独恢复。")
    raw = _read(root, "model_reply.txt", bridge._effective_max_reply_bytes())
    sha = _hash(raw)
    if not raw.strip() or bridge._reply_content_state(root) is not True:
        raise ValueError("无法确认原始回复，请检查记录和摘要。")
    if os.path.lexists(root / "batch_results.json"):
        batch = _record(root, "batch_results.json")
        rows = batch.get("requests")
        if (batch.get("batch_mode") != "merged" or not isinstance(rows, list) or len(rows)!=1
                or rows[0].get("status")!="rejected" or rows[0].get("raw_reply_sha256")!=sha):
            raise ValueError("批次不是可核对的单次拒收记录。")
    if os.path.lexists(root / "file_conflict.json"):
        if _record(root,"file_conflict.json").get("reply_sha256") != sha:
            raise ValueError("回复与重名记录不一致。")
    elif (not _conflict_noted(root)
          or _record(root, "model_reply_parse.json").get("raw_sha256") != sha):
        raise ValueError("无法核实历史重名记录。")
    text = raw.decode("utf-8-sig")
    if "\0" in text or sanitize.redact_text(text) != text:
        raise ValueError("回复含敏感或非法内容，已停止恢复。")
    dirs = source.get("test_dirs") or source.get("test_dir") or "tests"
    parsed = model_output.parse_reply(text, allowed_test_dirs=dirs)
    checked = model_output.validate_files_for_target(parsed["files"], test_dirs=dirs)
    files = {item["path"]:item["content"] for item in checked}
    focus = source.get("focus_files")
    if not isinstance(focus, list) or not focus:
        raise ValueError("无法核实目标源码范围。")
    targets = [model_output.validate_relative_project_path(t) for t in focus]
    with ZipFile(_file(root,"project_snapshot.zip")) as z:
        occupied, folders = bridge.runner.snapshot_names(z)
        for name in targets:
            z.getinfo(name)
    suggestions = {}
    taken = occupied | folders
    reserved = taken | {n.casefold() for n in files}
    for name, code in files.items():
        if any(p.as_posix().casefold() in occupied for p in Path(name).parents):
            raise ValueError("上级目录已被文件占用，不能仅改文件名。")
        if name.casefold() not in taken:
            continue
        suffix = _suffix(name)
        if not suffix:
            raise ValueError("缺少可校验的文件扩展名。")
        for i in range(1,10001):
            new = f"{name[:-len(suffix)]}_{i:03d}{suffix}"
            if suffix == ".py" and not Path(new).name.startswith("test_"):
                new = Path(new).with_name("test_"+Path(new).name).as_posix()
            if new.casefold() not in reserved:
                _rename_check(name, new, dirs, code)
                suggestions[name] = new
                reserved.add(new.casefold())
                break
        else:
            raise ValueError("没有找到可用文件名。")
    if not suggestions:
        raise ValueError("当前项目快照未发现同名文件。")
    prompt = _read(root,"prompt.txt",bridge.MAX_MODEL_REPLY_BYTES)
    if not prompt or source.get("prompt_sha256") != _hash(prompt):
        raise ValueError("原提示词缺失或与记录不一致。")
    requirements = (_read(root,"requirements.txt",bridge.MAX_MODEL_REPLY_BYTES)
                    if os.path.lexists(root/"requirements.txt") else None)
    bound = dict(sha256=sha, settings_sha256=_hash(_read(root,"run.json",16*1024*1024)),
                 snapshot_sha256=_snapshot_digest(root), prompt_sha256=_hash(prompt),
                 requirements_sha256=_hash(requirements) if requirements is not None else None,
                 suggestions=suggestions, focus_files=targets, files=list(files))
    binding = _hash(json.dumps([root.name,bound], sort_keys=True).encode())
    return dict(bound, preview_id=binding), files, dirs, occupied, folders


def _verified_rename(root):
    try:
        return _rename_inputs(root)
    except (BadZipFile, KeyError, TypeError, AttributeError, OSError, RecursionError, UnicodeError, RuntimeError) as exc:
        raise ValueError("回复或项目快照无法核实，已停止恢复。") from exc


def preview_rename(root):
    return _verified_rename(root)[0]


def can_rename(root):
    try:
        if not _conflict_noted(root):
            return False
        preview_rename(root)
        return True
    except (TypeError, ValueError, OSError, RecursionError, RuntimeError):
        return False


def save_rename(root, preview_id, mapping, reason):
    info, files, dirs, occupied, folders = _verified_rename(root)
    if preview_id != info["preview_id"]:
        raise ValueError("预览已失效，请重新预览。")
    if (not isinstance(mapping,dict) or set(mapping) != set(info["suggestions"])
            or any(not isinstance(n,str) or sanitize.redact_text(n)!=n for n in mapping.values())):
        raise ValueError("请为每个冲突项指定新文件名，不要修改其他文件。")
    reason = reason.strip()
    if not reason or len(reason)>200 or not reason.isprintable() or reason != sanitize.redact_text(reason):
        raise ValueError("请填写不含凭据的修改原因，最多 200 字。")
    payload = []
    for old, code in files.items():
        name = mapping.get(old,old)
        if old in mapping:
            _rename_check(old,name,dirs,code)
        payload.append(dict(path=name,content=code))
    model_output.validate_files_for_target(payload,test_dirs=dirs,existing_files=occupied,existing_dirs=folders)
    info.update(renames=mapping, reason=reason, payload=payload)
    return _publish(root, "rename", preview_id, info)
