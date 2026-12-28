"""One confirmed practice-2 request through the standard AUP worker."""
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
import hashlib
import uuid

from utt import aup_status, cancel, model_lab
from utt.model_providers import AUPCloudProvider, ModelRequest
from utt.storage import atomic_write_bytes, atomic_write_json

from . import aup_service, cloud_model_service
from .jobs import job_manager


def generate_revision_attended(state, output, prompt, digest, label, log, set_stage):
    """Run one Practice 2 revision directly on the user's already-loaded AUP GPU session."""
    from . import runner_bridge as bridge
    from .attended_session import AttendedSessionAupBackend

    request = ModelRequest(
        request_id="revision-01", prompt=prompt, max_tokens=int(state["max_tokens"]),
        temperature=float(state.get("temperature") or 0.0),
        metadata={"phase": "revision", "request_label": label, "targets": state["focus_files"],
                  "batch_mode": "merged", "request_index": 1, "prompt_sha256": digest})
    atomic_write_json(output / "batch_requests.json", {
        "batch_mode": "merged", "request_count": 1, "targets": state["focus_files"],
        "requests": [dict(request.metadata, request_id=request.request_id, prompt_path="prompt.txt")]})
    backend = AttendedSessionAupBackend(state, log=log, set_stage=set_stage)
    cancel.check_cancelled()
    started = datetime.now().isoformat(timespec="seconds")
    results = AUPCloudProvider(backend).generate_batch(
        [request], settings=state, context={"output_dir": str(output), "request_label": label,
                                            "prompt_sha256": digest, "batch_mode": "merged"})
    summary = dict(backend.last_summary or {"ok": False, "mode": "attended_session"})
    attention = {"required": False, "billing_risk": False}
    if len(results) != 1 or results[0].request_id != request.request_id:
        raise ValueError("云端改进结果未匹配本轮请求。")
    result = results[0]
    text = result.text or ""
    raw = text.encode("utf-8")
    reply = None
    if text.removeprefix("\ufeff").strip():
        reply = output / "model_reply.txt"
        atomic_write_bytes(reply, raw)
    elif result.ok:
        result = replace(result, ok=False, error_kind="empty_response", error_message="云端改进返回空正文。")
    model_lab.record_call(output / "model_calls.json", bridge.rexp._aup_call_record(
        state, request, result, started, datetime.now().isoformat(timespec="seconds"), reply,
        hashlib.sha256(raw).hexdigest() if reply else "", reply is not None))
    if result.error_kind == "cancelled":
        raise cancel.CancelledError("云端改进已取消。")
    if not summary.get("ok") or not result.ok or reply is None or len(raw) > state["max_reply_bytes"]:
        raise ValueError(result.error_message or "云端改进回答无效或超过大小限制。")
    meta = dict(result.extra or {}, usage=result.usage or {})
    if meta.get("truncated"):
        meta["finish_reason"] = "length"
    return {"text": result.text, "meta": meta}, summary, attention


def generate_revision(state, output, prompt, digest, label, log, set_stage):
    from . import runner_bridge as bridge
    if state.get("aup_transport") == "attended_session":
        return generate_revision_attended(state, output, prompt, digest, label, log, set_stage)

    job_id = job_manager.current_job_id() or "revision-" + uuid.uuid4().hex
    snapshot = state["aup_model_snapshot"]
    request = ModelRequest(
        request_id="revision-01", prompt=prompt, max_tokens=state["max_tokens"],
        temperature=state["temperature"],
        metadata={"phase": "revision", "request_label": label, "targets": state["focus_files"],
                  "batch_mode": "merged", "request_index": 1, "prompt_sha256": digest})
    atomic_write_json(output / "batch_requests.json", {
        "batch_mode": "merged", "request_count": 1, "targets": state["focus_files"],
        "requests": [dict(request.metadata, request_id=request.request_id, prompt_path="prompt.txt")]})
    with ExitStack() as cleanup:
        acquired, error = cloud_model_service.acquire_task_reference(job_id, snapshot)
        if not acquired:
            raise ValueError(error or "无法锁定已验证的登记模型。")
        cleanup.callback(cloud_model_service.release_task_reference, job_id)
        locked, _ = aup_service.try_acquire_account(
            job_id, model_id=snapshot["model_id"], model_name=state["model"],
            model_revision=state["aup_model_revision"])
        if not locked:
            raise ValueError("AUP 账户有其他任务正在执行。")
        cleanup.callback(aup_service.release_account, job_id)
        backend = aup_service.AupRunBackend(state, platform_job_id=job_id, log=log, set_stage=set_stage)
        cancel.check_cancelled()
        started = datetime.now().isoformat(timespec="seconds")
        aup_service.update_run_record(job_id, experiment=output.name, experiment_output_dir=str(output),
                                      owner_id=aup_service.owner_id(), mode=aup_service.runtime_mode(), status="running")
        try:
            results = AUPCloudProvider(backend).generate_batch(
                [request], settings=state, context={"output_dir": str(output), "request_label": label,
                                                   "prompt_sha256": digest, "batch_mode": "merged"})
        finally:
            summary, attention = bridge._aup_attention_for_output(output, backend)
            if backend.cloud_call_started:
                aup_service.note_gpu_launch_outcome(
                    summary, scope="practice2", platform_job_id=job_id,
                    aup_job_id=str(backend.aup_job_id or summary.get("aup_job_id") or ""),
                    reserved_upper_bound=state["aup_max_credits"],
                    fallback_needs_attention=not summary or bool(attention.get("required")))
            if not summary and backend.cloud_call_started:
                attention = {"required": True, "billing_risk": True, "kind": "aup_shutdown_unconfirmed",
                             "message": "未取得关机摘要，请核查云端实例和账单。"}
                summary = {"attention": attention, "needs_attention": True, "ok": False}
                atomic_write_json(output / "aup_execution.json", summary)
                aup_service.update_run_record(job_id, status="needs_attention", needs_attention=True,
                                              attention=attention, error=attention["message"])
            elif not summary:
                aup_service.update_run_record(job_id, status="failed")
            if attention.get("required"):
                bridge._attach_aup_attention_to_experiment(output, attention, summary, status="needs_attention")

    if len(results) != 1 or results[0].request_id != request.request_id:
        raise ValueError("云端改进结果未匹配本轮请求。")
    result = results[0]
    text = result.text or ""
    raw = text.encode("utf-8")
    reply = None
    if text.removeprefix("\ufeff").strip():
        reply = output / "model_reply.txt"
        atomic_write_bytes(reply, raw)
    elif result.ok:
        result = replace(result, ok=False, error_kind="empty_response", error_message="云端改进返回空正文。")
    model_lab.record_call(output / "model_calls.json", bridge.rexp._aup_call_record(
        state, request, result, started, datetime.now().isoformat(timespec="seconds"), reply,
        hashlib.sha256(raw).hexdigest() if reply else "", reply is not None))
    if not attention.get("required"):
        if result.error_kind == "cancelled":
            raise cancel.CancelledError("云端改进已取消。")
        if not summary or not result.ok or reply is None or len(raw) > state["max_reply_bytes"]:
            raise ValueError(result.error_message or "云端改进回答无效或超过大小限制。")
    meta = dict(result.extra or {}, usage=result.usage or {})
    if meta.get("truncated"):
        meta["finish_reason"] = "length"
    return {"text": result.text, "meta": meta}, summary, attention


def record_revision_output(output, *, names=(), error=None):
    """记录实际解析、校验和保存结果。只用于已返回一条有效云端响应的 P2。"""
    from . import runner_bridge as bridge
    runner = bridge.runner
    request, = runner.read_json(output / "batch_requests.json")["requests"]
    reply = output / "model_reply.txt"
    sha = hashlib.sha256(runner.read_bytes_long(reply)).hexdigest()
    parsed = bridge._safe_read_json(output / "model_reply_parse.json") or {}
    declared = bridge.rexp._parse_declared_paths(parsed)
    saved = list(names)
    if error is None:
        if not saved or runner.read_json(output / "generated_files.json") != saved:
            raise ValueError("改进稿文件清单缺失或不一致。")
        for name in saved:
            rel = runner.relative_path(name)
            for folder in ("generated_tests", "reviewed_tests"):
                runner._check_no_link_components(output / folder, rel)
            if runner.read_bytes_long(output / "generated_tests" / rel) != runner.read_bytes_long(
                    output / "reviewed_tests" / rel):
                raise ValueError("改进稿生成文件与初始核验副本不一致。")
    ok = error is None
    parsed_ok = bool(parsed and not parsed.get("error_code") and parsed.get("mode") != "rejected")
    parse_state = ("recovered" if parsed.get("recovered") else "ok") if parsed_ok else (
        "ok" if ok else "failed")
    cause = getattr(error, "__cause__", None) or error
    reason = runner.redact_secrets(str(cause))[:350] if cause else ""
    write_failure = isinstance(cause, OSError) or (not ok and bool(names))
    conflict = bool(not ok and ("冲突" in reason or "重复路径" in reason))
    stage = ("" if ok else "materialization" if write_failure else "conflict_check" if conflict
             else "target_path_validation" if parsed_ok else "format_parse")
    stages = {"submission": {"status": "ok"}, "cloud_inference": {"status": "ok"},
              "response_return": {"status": "returned"}}
    blocked = False
    for key in ("format_parse", "target_path_validation", "conflict_check", "materialization"):
        if blocked:
            stages[key] = {"status": "not_executed"}
        elif stage == key:
            stages[key] = {"status": "failed", "reason": reason}
            blocked = True
        else:
            stages[key] = {"status": parse_state if key == "format_parse" else "ok"}
    files = saved if ok else []
    if ok:
        stages["materialization"] = {"status": "succeeded", "files": files}
    material = {**stages["materialization"], "attempted": ok or write_failure,
                "files": files, "file_count": len(files), "available_generated_files": files}
    if ok:
        material.update(integrity_state="complete", generated_tests_complete=True,
                        reviewed_tests_complete=True, written_file_count=len(files))
    conflicts = [reason] if conflict else []
    targets = request.get("targets") or []
    row = {**request, "target": ",".join(targets), "targets": targets,
           "output_sha256": sha, "raw_reply_sha256": sha, "raw_reply_path": str(reply),
           "status": "ok" if ok else "rejected", "ok": ok,
           "error_kind": "" if ok else "invalid_tests", "error_message": reason,
           "failure_stage": aup_status.STAGE_LABELS.get(stage, ""),
           "parse_status": parse_state, "parse_mode": parsed.get("mode", ""),
           "parse_recovered": bool(parsed.get("recovered")), "declared_paths": declared,
           "accepted_files": files, "conflicts": conflicts, "stages": stages}
    atomic_write_json(output / "batch_results.json", {
        "schema_version": aup_status.SCHEMA_VERSION, "batch_mode": "merged",
        "request_count": 1, "accepted_request_count": int(ok), "failed_request_count": int(not ok),
        "partial_failure": not ok, "all_requests_ok": ok, "targets": targets,
        "accepted_files": files, "conflict_count": len(conflicts), "conflicts": conflicts,
        "materialization": material, "requests": [row]})
