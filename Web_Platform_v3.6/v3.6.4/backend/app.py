"""FastAPI application（v3.3）：Universal Test Template Web Platform。

运行模式：
- 默认本地可信模式：监听 127.0.0.1，允许访问本机项目目录；
- 服务器模式（UTT_SERVER_MODE=1）+ UTT_ACCESS_TOKEN：限制项目与实验数据在 DATA_DIR 内。
未完成强隔离前，请勿直接把本服务暴露到公网供多人使用。
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import subprocess
import threading
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool, StrictInt

from .config import (
    ACCESS_TOKEN,
    CORS_ORIGINS,
    FRONTEND_DIST,
    MAX_UPLOAD_BYTES,
    SERVER_MODE,
    TEMPLATE_DIR,
    UPLOADS_DIR,
    project_runs_dir,
    create_workspace,
    archived_workspaces,
    resolve_runs_dir,
    validate_local_project_path,
)
from .jobs import job_manager
from . import aup_service, cloud_runtime, cloud_accounts
from . import cloud_model_service
from . import project_picker, system_trash
from . import runner_bridge as bridge
from . import system_service as system
from . import experiment_organization as organization
from . import v35_service

import project_runner as runner  # noqa: E402
from utt import config_schema as cs  # noqa: E402
from utt import cloud_model_registry as cm_registry  # noqa: E402

import utt

WEB_VERSION = "3.6.4"


def _require_matching_template():
    # Check the modules actually imported, including a custom UTT_TEMPLATE_DIR.
    runner_version = getattr(runner, "TEMPLATE_VERSION", None)
    core_version = getattr(utt, "VERSION", None)
    if (runner_version != WEB_VERSION or core_version != WEB_VERSION
            or Path(runner.__file__).resolve().parent != TEMPLATE_DIR
            or Path(utt.__file__).resolve().parent.parent != TEMPLATE_DIR):
        raise RuntimeError(
            f"模板与网站版本或导入路径不匹配。网站 {WEB_VERSION}，模板 {runner_version}，utt {core_version}。"
            "请将 UTT_TEMPLATE_DIR 指向同版完整模板后重启。")


_require_matching_template()
from .single_inference import router as single_router
app = FastAPI(title="Universal Test Template · LLM 测试生成与评估平台", version=WEB_VERSION)
app.include_router(single_router)
from .deploy_export import router as deploy_router
app.include_router(deploy_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def access_token_middleware(request: Request, call_next):
    if ACCESS_TOKEN and request.url.path.startswith("/api/") and request.url.path != "/api/health":
        provided = request.headers.get("X-Access-Token") or request.query_params.get("token") or ""
        if provided != ACCESS_TOKEN:
            return JSONResponse({"detail": "需要访问口令（UTT_ACCESS_TOKEN）。"}, status_code=401)
    path = request.url.path
    # Keep paid and registry entry points on one mode until their worker is registered.
    if (path != "/api/aup/runtime" and
            (path.startswith(("/api/aup/", "/api/cloud-models", "/api/v35/batch")) or
             (request.method == "POST" and path.startswith(("/api/runs/", "/api/preflight"))))):
        with cloud_runtime.request_slot() as admitted:
            if not admitted:
                return JSONResponse({"detail": "正在切换云端连接，请稍后重试。"}, status_code=409)
            private = path.startswith(("/api/aup/", "/api/cloud-models", "/api/v35/batch"))
            write = request.method not in ("GET", "HEAD", "OPTIONS")
            if private and cloud_accounts.current and not cloud_accounts.verified():
                return JSONResponse({"detail": "凭据已变更，请重新核验。"}, status_code=409)
            if private and write and not cloud_accounts.verified():
                return JSONResponse({"detail": "请先核实云端账号。"}, status_code=409)
            if (write and private and
                    request.headers.get("x-cloud-revision") != cloud_runtime.revision()):
                return JSONResponse({"detail": "账号或凭据已变更，请刷新并重新预检。"}, status_code=409)
            if (path.startswith("/api/cloud-models") and request.method in {"POST","PUT","PATCH","DELETE"}
                    and path != "/api/cloud-models/connection" and cloud_runtime.mode() == "disabled"):
                return JSONResponse({"detail": "请先启用云端。"}, status_code=409)
            return await call_next(request)
    return await call_next(request)


# ---------------------------------------------------------------------------
# 请求模型：可选字段用于区分“未填写 / 显式空字符串 / 0 / false / 默认值”
# ---------------------------------------------------------------------------

class ScanRequest(BaseModel):
    project_dir: str


class StartRunRequest(BaseModel):
    organization: dict[str, str] | None = Field(default=None, exclude=True)
    draft_only: StrictBool = False
    options: dict[str, Any] | None = None
    runs_dir: str | None = None
    project_dir: str | None = None
    requirements: str | None = None
    requirements_file: str | None = None
    requirements_mode: str | None = None
    variant: str | None = None
    design_id: str | None = None
    design_role: str | None = None
    pair_id: str | None = None
    expected_n: int | None = None
    baseline_run: str | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)
    strict_single_variable: StrictBool | None = None
    expected_variable: str | None = None
    model_mode: str | None = None
    model: str | None = None
    model_tag: str | None = None
    model_preset: str | None = None
    api_endpoint: str | None = None
    local_endpoint: str | None = None
    local_protocol: str | None = None
    endpoint: str | None = None
    api_protocol: str | None = None
    api_policy: dict[str, Any] | None = None
    api_mapping: dict[str, Any] | None = None
    api_headers: dict[str, str] | None = None
    aup_transport: str | None = None
    api_auth: str | None = None
    api_key_env: str | None = None
    api_key: str | None = None
    temperature: float | None = None
    context_depth: StrictInt | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, strict=True, gt=0)
    max_prompt_chars: int | None = Field(default=None, strict=True, gt=0)
    api_timeout: int | None = None
    context_window: int | None = Field(default=None, strict=True, gt=0)
    model_retries: int | None = None
    retry_ambiguous: StrictBool | None = None
    retry_invalid_reply: StrictBool | None = None
    disable_thinking: StrictBool | None = None
    stream: StrictBool | None = None
    focus_files: list[str] | None = None
    context_files: list[str] | None = None
    guidance: str | None = None
    defect_limit: StrictInt | None = Field(default=None, ge=0)
    defect_seed: int | None = None
    test_origin: str | None = None
    framework: str | None = None
    test_dir: str | list[str] | None = None
    test_command: Any = None
    baseline_command: Any = None
    coverage_command: Any = None
    mutation_command: Any = None
    report_patterns: list[str] | None = None
    timeout_seconds: int | None = None
    coverage_timeout_seconds: int | None = None
    mutation_timeout_seconds: int | None = None
    mutmut_workers: int | None = None
    mutation_threads: int | None = None
    mutation_timeout_constant: int | None = None
    scan_exclude: list[str] | None = None
    run_exclude: list[str] | None = None
    source_encoding: str | None = None
    dependencies: Any = None
    test_dirs: list[str] | None = None
    planning_batches: list[int] | None = None
    # AUP 云端 GPU（v3.3）
    aup_gpu_selection: str | None = None
    aup_gpu_count: int | None = None
    aup_model_name: str | None = None
    aup_model_revision: str | None = None
    aup_dtype: str | None = None
    aup_max_new_tokens: StrictInt | None = None
    aup_do_sample: StrictBool | None = None
    aup_temperature: float | None = None
    aup_top_p: float | None = None
    aup_top_k: int | None = None
    aup_runtime_minutes: int | None = None
    aup_max_credits: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    aup_batch_mode: str | None = None
    aup_cache_strategy: str | None = None
    aup_allow_model_download: StrictBool | None = None
    aup_auto_shutdown: StrictBool | None = None
    aup_auto_restart: StrictBool | None = None
    aup_task_timeout_seconds: int | None = None
    aup_reserve_shutdown_seconds: int | None = None
    aup_confirm_token: str | None = None
    # v3.5.0：显式动态模型选择（与历史固定 Qwen 基线同仓库/revision/dtype 时必须区分绑定路径）
    aup_model_id: str | None = None
    aup_model_source: str | None = None
    aup_model_key: str | None = None
    aup_thinking_mode: str | None = None
    # v3.5.0：输出完整性/静态诊断后的有限自动修复配置
    v35_repair_enabled: StrictBool | None = None
    v35_deterministic_repair: StrictBool | None = None
    v35_model_repair_rounds: StrictInt | None = Field(default=None, ge=0, le=3)
    v35_model_repair_assertion_failures: StrictBool | None = None
    v35_repair_time_budget_seconds: float | None = None
    v35_repair_token_budget: int | None = None
    # v3.5.0：多规模项目目标选择与上下文预算（可选；不填保持原有 focus_files 行为）
    target_selection: Any = None
    context_budget_tokens: int | None = None


class AupPreflightRequest(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


class AupRecoverRequest(BaseModel):
    aup_job_id: str | None = None
    platform_job_id: str | None = None
    restart: StrictBool = False


class ReviseRequest(BaseModel):
    organization: dict[str, str] | None = Field(default=None, exclude=True)
    temperature: float | None = Field(default=None, strict=True, ge=0, le=2, allow_inf_nan=False)
    stream: StrictBool | None = None
    options: dict[str, Any] | None = None
    overrides: dict[str, Any] | None = None
    api_policy: dict[str, Any] | None = None
    source_attempt: str | None = Field(default=None, min_length=1, max_length=255)
    preview_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    aup_confirm_token: str | None = None
    aup_max_credits: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    aup_runtime_minutes: int | None = None
    runs_dir: str | None = None
    revision_variant: str = ""
    revision_goal: str = ""
    draft_only: StrictBool = False
    mutation_page_size: StrictInt | None = Field(default=None, ge=0)
    evidence_page_size: StrictInt | None = Field(default=None, ge=0)
    coverage_start: StrictInt = Field(default=0, ge=0)
    mutation_start: StrictInt = Field(default=0, ge=0)
    defect_limit: StrictInt | None = Field(default=None, ge=0)
    defect_seed: int | None = None
    api_timeout: int | None = None
    api_key: str = ""
    max_tokens: int | None = Field(default=None, strict=True, gt=0)
    max_prompt_chars: int | None = Field(default=None, strict=True, gt=0)
    context_window: int | None = Field(default=None, strict=True, gt=0)


class RecheckBinding(BaseModel):
    model_config = {"extra": "forbid"}
    attempt: str = Field(min_length=1, max_length=255, pattern=r"^run-[0-9]+-[a-zA-Z0-9_.-]+$")
    summary_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    version: Literal["original", "reviewed"]


class ExecuteDraftRequest(BaseModel):
    runs_dir: str | None = None
    test_version: Literal["original", "reviewed"] = "original"
    expected_test_snapshot: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    recheck_of: RecheckBinding | None = None
    defect_limit: StrictInt | None = Field(default=None, ge=0)
    defect_seed: int | None = None


class ContributionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    runs_dir: str = Field(min_length=1)
    attempt: str = Field(min_length=1, max_length=255)
    confirmed: StrictBool


class RenameReplyRequest(BaseModel):
    model_config = {"extra":"forbid"}
    runs_dir: str | None = None
    save: StrictBool = False
    preview_id: str = Field(default="", max_length=64)
    renames: dict[str, str] = Field(default_factory=dict, max_length=256)
    reason: str = Field(default="", max_length=200)


class OfflineBatchReplyRequest(BaseModel):
    runs_dir: str | None = None
    request_id: str = Field(min_length=1, max_length=96)
    save: StrictBool = False
    preview_id: str = Field(default="", max_length=64)

    model_config = {"extra": "forbid"}


class ResumeReplyRequest(BaseModel):
    runs_dir: str | None = None
    execute: StrictBool = False
    test_version: Literal["original", "reviewed"] = "original"
    defect_limit: StrictInt | None = Field(default=None, ge=0)
    defect_seed: int | None = None


class TestFileEdit(BaseModel):
    path: str
    content: str
    expected_sha256: str | None = Field(default=None, pattern=r"^(?:absent|[a-f0-9]{64})$")


class SaveTestsRequest(BaseModel):
    runs_dir: str | None = None
    files: list[TestFileEdit]


class SampleRequest(BaseModel):
    # Sampling replays an existing configuration. Never discard extra constraints.
    model_config = {"extra": "forbid"}
    api_policy: Any = None
    options: Any = None
    overrides: Any = None
    runs_dir: str | None = None
    times: StrictInt = 3
    variant: str = ""
    baseline: str = ""
    defect_limit: StrictInt | None = Field(default=None, ge=0)
    api_key: str = ""


class AggregateRequest(BaseModel):
    runs_dir: str | None = None
    baseline_variant: str = ""


class InheritRequest(BaseModel):
    baseline_run: str
    runs_dir: str | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)
    strict_single_variable: StrictBool = True
    expected_variable: str = ""
    requirements_file: str | None = None
    requirements: str | None = None


class DiffRequest(BaseModel):
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    strict_single_variable: StrictBool = True
    expected_variable: str = ""


def _dedupe_key(kind: str, payload: dict[str, Any]) -> str:
    # Identical configurations in two workspaces must not attach to the same job.
    clean = {k: v for k, v in payload.items() if k not in {"api_key", "aup_confirm_token"}}
    raw = json.dumps({"kind": kind, "payload": clean}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _start_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    overrides = dict(payload.get("overrides") or {})
    for key in cs.INHERITABLE_KEYS:
        if key in payload and key not in overrides:
            value = payload[key]
            if value is None:
                continue
            overrides[key] = value
    if "endpoint" not in overrides:
        mode = str(overrides.get("model_mode") or payload.get("model_mode") or "api").lower()
        endpoint = payload.get("endpoint") or (
            payload.get("local_endpoint") if mode == "local" else payload.get("api_endpoint"))
        if endpoint:
            overrides["endpoint"] = endpoint
    mode = str(overrides.get("model_mode") or payload.get("model_mode") or "").strip().lower()
    if mode == "aup":
        overrides["api_key_env"] = ""
        overrides.pop("api_key", None)
        overrides["endpoint"] = ""
    return overrides


def _baseline_project_dir(baseline_ref: str, runs_dir: str | None) -> str:
    baseline_dir = bridge._baseline_dir_from_ref(baseline_ref, runs_dir)
    return str(cs.read_experiment_config(baseline_dir).get("project_dir") or "")


def _bad_request(message: str, errors: list[str] | None = None, extra: dict | None = None):
    body = {"detail": message, "errors": errors or [message]}
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=400)


# ---------------------------------------------------------------------------
# 基础信息与配置端点
# ---------------------------------------------------------------------------

@app.get("/api/v4/ready")
def desktop_ready(request: Request):
    if not _local_desktop(request) or not getattr(app.state, "personal_desktop", False):
        raise HTTPException(404)
    headers = {"Cache-Control": "no-store"}
    if identity := getattr(app.state, "installation_id", None):
        headers["X-UTT-Installation"] = identity
    return JSONResponse({"app":"utt-desktop","version":"4.0"}, headers=headers)


@app.get("/api/health")
def api_health():
    return {"status": "ok", "version": WEB_VERSION}


def _local_desktop(request: Request) -> bool:
    return (
        not SERVER_MODE
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "localhost", "::1"}
    )


@app.get("/api/env")
def api_env(request: Request):
    return {**bridge.get_environment_info(), "local_project_picker": _local_desktop(request)}


@app.get("/api/env/health")
def api_env_health(request: Request):
    # Use the local socket reported by ASGI. Host headers may refer to a proxy.
    server = request.scope.get("server")
    desktop = (_local_desktop(request) and getattr(app.state, "personal_desktop", False)
               and request.headers.get("sec-fetch-site") == "same-origin")
    health = system.environment_health(serving_port=server[1] if server else None, desktop=desktop)
    return {**health, "aup_runtime": cloud_runtime.snapshot(_local_desktop(request))}


@app.post("/api/env/download/{tool}")
def download_environment_tool(tool: str, request: Request):
    from .tool_download import download
    expected = f"{request.url.scheme}://{request.headers.get('host')}"
    if (not _local_desktop(request) or not getattr(app.state, "personal_desktop", False)
            or request.url.query or request.headers.getlist("origin") != [expected]
            or request.headers.getlist("sec-fetch-site") != ["same-origin"]
            or request.headers.getlist("x-utt-download") != ["1"]):
        raise HTTPException(403, "请在本机工作台中点击下载")
    return download(tool)


@app.post("/api/cost-report")
async def cost_analysis(request: Request):
    from starlette.concurrency import run_in_threadpool
    from . import cost_report
    from .usage_history import reply
    if (not _local_desktop(request) or request.url.query or
            request.headers.get("origin") != f"{request.url.scheme}://{request.headers.get('host')}" or
            request.headers.get("sec-fetch-site", "same-origin") != "same-origin" or
            request.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
        return reply({"detail": "仅允许本机同源分析"}, 403)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk) > cost_report.LIMIT:
            return reply({"detail": "文件超过限制"}, 413)
        raw.extend(chunk)
    try:
        return reply(await run_in_threadpool(cost_report.parse, bytes(raw)))
    except (ValueError, TypeError, RecursionError, OverflowError):
        return reply({"detail": "请检查文件结构、计量单位、时间及重复编号的证据一致性"}, 400)


@app.post("/api/usage-unlock")
async def unlock_personal_view(request: Request):
    from .view_password import handle
    return await handle(request, _local_desktop(request))


@app.get("/api/usage-pairing")
@app.delete("/api/usage-pairing")
async def personal_pairing(request: Request):
    from .personal_view import pairing
    return pairing(request, _local_desktop(request))


@app.get("/api/usage-history")
@app.post("/api/usage-history")
async def personal_usage(request: Request):
    from .usage_history import handle
    return await handle(request, _local_desktop(request))


@app.post("/api/manual-workspace")
async def manual_workspace(request: Request):
    from starlette.concurrency import run_in_threadpool
    from .workspace_session import dispatch
    from .workspace_plan import Blocked, unique
    if (not _local_desktop(request) or request.headers.get("origin") !=
            f"{request.url.scheme}://{request.headers.get('host')}" or
            request.headers.get("sec-fetch-site", "same-origin") != "same-origin" or
            request.headers.get("content-type", "").partition(";")[0].strip() != "application/json" or
            any(key == "forwarded" or key.startswith("x-forwarded-") for key in request.headers)):
        raise HTTPException(403, "仅限本机同源网页。")
    try:
        raw = await request.body()
        if len(raw) > 131072:
            raise ValueError
        body = json.loads(raw.decode(), object_pairs_hook=unique)
        if type(body) is dict and type(body.get("plan")) is dict and type(body["plan"].get("model")) is str:
            body["plan"]["model"] = json.loads(body["plan"]["model"], object_pairs_hook=unique)
            if type(body["plan"]["model"]) is not dict:
                raise ValueError
        result = await run_in_threadpool(dispatch, body)
    except Blocked as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(409, "manual_check") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _desktop_read_allowed(request: Request) -> bool:
    # Same-origin GETs often omit Origin. Reject any conflicting browser signal,
    # including duplicate headers, even if the caller is on our CORS allowlist.
    expected = f"{request.url.scheme}://{request.headers.get('host')}"
    return (_local_desktop(request) and getattr(app.state, "personal_desktop", False)
            and request.headers.getlist("origin") in ([], [expected])
            and request.headers.getlist("sec-fetch-site") in ([], ["same-origin"]))


@app.get("/api/deploy/attended/progress")
async def attended_progress_api(request: Request):
    from .attended import operation_snapshot
    result = operation_snapshot() if _desktop_read_allowed(request) else {"open": False, "active": False}
    return JSONResponse(result, headers={"Cache-Control":"no-store"})


@app.get("/api/deploy/attended/status")
async def attended_status_api(request: Request, site: str = Query(default="")):
    from .attended import resume_snapshot
    if not _desktop_read_allowed(request):
        return JSONResponse({"open": False}, headers={"Cache-Control": "no-store"})
    return JSONResponse(resume_snapshot(site=site.strip() or None), headers={"Cache-Control": "no-store"})


@app.post("/api/deploy/attended")
async def attended_api(request: Request):
    from starlette.concurrency import run_in_threadpool
    from .attended import request as command
    from .deploy_spec import Denied, unique
    if (not _local_desktop(request) or not getattr(app.state,"personal_desktop",False) or
            request.headers.get("origin")!=f"{request.url.scheme}://{request.headers.get('host')}" or
            request.headers.get("sec-fetch-site","same-origin")!="same-origin" or
            request.headers.get("content-type","").partition(";")[0].strip()!="application/json"):
        raise HTTPException(403, "请用本机 start.py 启动并在同源页面操作")
    try:
        buf=bytearray()
        async for block in request.stream():
            if len(buf)+len(block)>81920:
                raise HTTPException(413,"项目内容过大")
            buf.extend(block)
        body=json.loads(buf,object_pairs_hook=unique)
        result=await run_in_threadpool(command,body)
        return JSONResponse(result,headers={"Cache-Control":"no-store"})
    except Denied as exc:
        raise HTTPException(409,str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400,"未能核实操作，请检查专用窗口和本场记录") from None


@app.get("/api/deploy/inventory")
def inventory_site(request: Request):
    from . import model_inventory
    if not _local_desktop(request):
        raise HTTPException(403, "仅限本机。")
    return JSONResponse({"site": model_inventory.site_origin}, headers={"Cache-Control": "no-store"})


@app.post("/api/deploy/inventory")
@app.post("/api/cloud-accounts/directory-preview")
@app.post("/api/cloud-accounts/read-directory")
async def aup_directory_snapshot(request: Request):
    from starlette.concurrency import run_in_threadpool
    from .aup_directory import for_profile, local_preview
    from . import model_inventory
    inventory = request.url.path == "/api/deploy/inventory"
    preview = request.url.path.endswith("/directory-preview")
    if (not _local_desktop(request) or request.headers.get("origin") !=
            f"{request.url.scheme}://{request.headers.get('host')}" or
            request.headers.get("sec-fetch-site", "same-origin") != "same-origin" or
            request.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
        raise HTTPException(403, "仅限本机同源网页。")
    try:
        raw = await request.body()
        if len(raw) > (4096 if preview else 1024):
            raise ValueError
        body = json.loads(raw, object_pairs_hook=aup_service._unique_fields)
        if preview and (type(body) is not dict or any(type(body.get(k)) is not str
                for k in ("profile", "revision", "action", "run_id", "input_sha256"))):
            raise ValueError
        if inventory:
            if (type(body) is not dict or set(body) != {"site", "consent"} or body["consent"] is not True
                    or not model_inventory.site_origin or body["site"] != model_inventory.site_origin):
                raise ValueError
        elif not preview and (type(body) is not dict or set(body) != {"profile", "revision", "consent"}
                or body["consent"] is not True or type(body["profile"]) is not str):
            raise ValueError
    except ValueError:
        raise HTTPException(400, "预览格式无效。" if preview else "请明确授权本次只读查询。") from None
    try:
        if inventory:
            data = await run_in_threadpool(model_inventory.query)
        else:
            data = await run_in_threadpool(local_preview if preview else for_profile, body)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except Exception:
        if inventory:
            raise HTTPException(409, "无法核实显存目录，请检查站点、普通账号的只读权限或稍后重试。") from None
        if preview:
            raise HTTPException(409, "档案或目录已失效，或选择无效。请重新查询。") from None
        raise HTTPException(409, "只读核验未完成，请检查档案、服务端凭据及平台响应。未切换账号。") from None


@app.get("/api/compute-simulation")
@app.post("/api/compute-simulation")
async def compute_simulation(request: Request):
    from .compute_api import simulate
    return await simulate(request, _local_desktop(request))


@app.get("/api/cloud-accounts")
def connection_profiles(request: Request):
    if not _local_desktop(request):
        raise HTTPException(403, "仅限本机。")
    with cloud_runtime.request_slot() as admitted:
        if not admitted:
            raise HTTPException(409, "正在切换账号。")
        try:
            data = cloud_accounts.snapshot()
            data["revision"] = cloud_runtime.revision()
            data["legacy"] = cloud_accounts.legacy_records(aup_service.legacy_owner_id())
            return JSONResponse(data, headers={"Cache-Control": "no-store"})
        except Exception:
            raise HTTPException(409, "连接档案或历史记录无法安全读取。") from None


@app.post("/api/cloud-accounts")
async def change_connection(request: Request):
    from starlette.concurrency import run_in_threadpool
    if (not _local_desktop(request) or request.headers.get("origin") !=
            f"{request.url.scheme}://{request.headers.get('host')}" or
            request.headers.get("sec-fetch-site", "same-origin") != "same-origin" or
            request.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
        raise HTTPException(403, "仅允许从本机同源网页管理档案。")
    try:
        payload = json.loads(await request.body(), object_pairs_hook=aup_service._unique_fields)
        if type(payload) is not dict or set(payload) != {"action", "body", "revision"}:
            raise ValueError
        await run_in_threadpool(cloud_runtime.change_account, payload["action"],
                                payload["body"], payload["revision"])
    except ValueError:
        raise HTTPException(400, "请求格式错误。") from None
    except (cloud_accounts.IdentityError, cloud_runtime.SwitchError) as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True}


@app.get("/api/aup/runtime")
def api_aup_runtime(request: Request):
    return JSONResponse(cloud_runtime.snapshot(_local_desktop(request)), headers={"Cache-Control": "no-store"})


@app.post("/api/aup/runtime")
async def api_switch_aup(request: Request):
    from starlette.concurrency import run_in_threadpool
    origin = f"{request.url.scheme}://{request.headers.get('host')}"
    if (not _local_desktop(request) or request.headers.get("origin") != origin or
            request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
        raise HTTPException(403, "仅允许从本机网站切换云端。")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(400, "请使用网页云端开关。")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "云端开关请求格式错误。") from None
    if (not isinstance(payload, dict) or set(payload) != {"enabled", "revision"}
            or type(payload["enabled"]) is not bool or not isinstance(payload["revision"], str)):
        raise HTTPException(400, "云端开关只接受当前状态版本和启用标记。")
    try:
        await run_in_threadpool(cloud_runtime.switch, payload["enabled"], payload["revision"])
    except cloud_runtime.SwitchError as exc:
        raise HTTPException(409, str(exc)) from None
    return api_aup_runtime(request)


@app.get("/api/models/profiles")
def api_model_profiles():
    return system.model_profiles()


@app.post("/api/models/credential-status")
def api_credential_status(payload: dict[str, Any] = Body(...)):
    from .model_connection import credential_status
    return JSONResponse(credential_status(payload), headers={"Cache-Control": "no-store"})


@app.post("/api/models/environment")
def api_model_environment(request: Request, payload: dict[str, Any] = Body(...)):
    from .model_connection import model_environment_names, model_environment_endpoint
    if (not _desktop_read_allowed(request) or not request.headers.get("origin")
            or request.headers.get("content-type", "").partition(";")[0].strip() != "application/json"):
        raise HTTPException(403, "仅本机工作台支持选择环境变量。")
    headers = {"Cache-Control": "no-store"}
    if not payload:
        return JSONResponse(model_environment_names(), headers=headers)
    if set(payload) != {"name", "protocol"} or not isinstance(payload["protocol"], str):
        raise HTTPException(400, "接口地址变量参数无效。")
    try:
        return JSONResponse(model_environment_endpoint(payload["name"], payload["protocol"]), headers=headers)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400, headers=headers)


@app.post("/api/models/connection")
def api_model_connection(payload: dict[str, Any] = Body(...)):
    from .model_connection import check_api
    return check_api(payload)


@app.post("/api/models/test-connection")
def api_test_model_connection(request: Request, payload: dict):
    from .model_connection import test_inference
    if (not _desktop_read_allowed(request) or not request.headers.get("origin")
            or payload.get("confirmed") is not True or request.query_params):
        raise HTTPException(403, "请在本机工作台确认本次模型测试。")
    return JSONResponse(test_inference(payload), headers={"Cache-Control": "no-store"})


@app.post("/api/models/simulate")
def api_model_simulate(payload: dict[str, Any] = Body(...)):
    return system.simulate_model_profile(payload)


@app.get("/api/models/providers")
def api_model_providers():
    from utt import aup_settings as utt_aup_settings
    ready = aup_service.readiness()
    caps = utt_aup_settings.aup_capabilities()
    return {
        "version": "3.6.4",
        "providers": [
            {"id": "local", "mode": "local", "display_name": "本地模型",
             "supports_single_call": True, "supports_batch": False, "supports_stream": True,
             "supports_multi_round": True, "supports_auto_plan": True, "requires_manual_focus": False,
             "ready": True, "message": "本机模型接口（不携带外部凭据）"},
            {"id": "external_api", "mode": "api", "display_name": "外部 API 模型",
             "supports_single_call": True, "supports_batch": False, "supports_stream": True,
             "supports_multi_round": True, "supports_auto_plan": True, "requires_manual_focus": False,
             "ready": True, "message": "OpenAI 兼容外部 API（密钥由服务端环境变量或一次性临时输入提供）"},
            {"id": "aup_cloud", "mode": "aup", "display_name": caps["display_name"],
             "supports_single_call": False, "supports_batch": True, "supports_stream": False,
             "supports_multi_round": caps["supports_multi_round"], "supports_auto_plan": caps["supports_auto_plan"],
             "requires_manual_focus": caps["requires_manual_focus"],
             "ready": ready["ready"], "enabled": ready["enabled"], "configured": ready["configured"],
             "token_configured": ready["token_configured"], "runtime_mode": ready["mode"], "mock": ready["mock"],
             "message": ready["message"], "capabilities": caps,
             "verified": {"gpu": "r9700 (R9700) ×1", "model": utt_aup_settings.VERIFIED_MODEL_NAME,
                          "revision": utt_aup_settings.VERIFIED_MODEL_REVISION, "dtype": utt_aup_settings.VERIFIED_DTYPE}},
        ],
    }


@app.get("/api/aup/status")
def api_aup_status(probe: bool = Query(default=False)):
    try:
        return aup_service.status_payload(probe=probe)
    except Exception as exc:  # noqa: BLE001
        return _bad_request("AUP 状态读取失败：" + aup_service._safe_redact_text(exc, 300))


@app.get("/api/aup/attended-session")
def api_aup_attended_session(request: Request):
    from . import attended
    if not _desktop_read_allowed(request):
        return JSONResponse({"active": False, "ready": False, "state": "none"},
                            headers={"Cache-Control": "no-store"})
    return JSONResponse(attended.active_inference_session(), headers={"Cache-Control": "no-store"})


@app.post("/api/runs/attach-cloud-billing")
def api_attach_cloud_billing(payload: dict[str, Any] = Body(...)):
    try:
        runs_dir = payload.get("runs_dir")
        experiments = payload.get("experiments")
        points_row = payload.get("points_row")
        if (not isinstance(experiments, list) or not experiments or any(type(x) is not str for x in experiments)
                or not isinstance(points_row, dict)):
            return _bad_request("请提供 experiments 列表与 points_row 积分记录。")
        from . import attended
        settled = attended.settled_session_row(points_row.get("id"))
        return bridge.attach_cloud_billing(runs_dir, experiments, settled)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/aup/preflight")
def api_aup_preflight(req: AupPreflightRequest):
    try:
        payload = _build_start_payload(StartRunRequest(**req.payload).model_dump(exclude_unset=True))
        if str(payload.get("model_mode") or "").strip().lower() != "aup":
            return _bad_request("AUP 预检请求必须选择 model_mode=aup。")
        project_dir = str(payload.get("project_dir") or "").strip()
        if not project_dir:
            return _bad_request("AUP 预检需要项目目录（project_dir）。")
        runs_dir = str(project_runs_dir(project_dir, payload.get("runs_dir")))
        payload["runs_dir"] = runs_dir
        ok, errors, meta = bridge.validate_start_payload(payload, runs_dir)
        payload["_registered_approval"] = meta.get("registered_approval")
        if ok and meta.get("selected_files") and not payload.get("focus_files"):
            payload["focus_files"] = meta["selected_files"]
            if payload.get("baseline_run"):
                payload["_auto_fields"] = [*payload.get("_auto_fields", []), "focus_files"]
        preflight = aup_service.preflight_payload(payload, runs_dir)
        merged_errors = list(dict.fromkeys([*(preflight.get("errors") or []), *(errors or [])]))
        preflight["errors"] = merged_errors
        preflight["ok"] = bool(preflight.get("ok")) and bool(ok) and not merged_errors
        preflight["validation"] = bridge._sanitize_for_api({
            "ok": ok, "errors": errors, "warnings": meta.get("warnings") or [],
            "model": meta.get("model") or "", "model_mode": meta.get("model_mode") or "aup",
            "aup": meta.get("aup") or {},
        })
        if not preflight["ok"]:
            preflight.pop("confirm_token", None)
            preflight.pop("confirm_expires_at", None)
        return bridge._sanitize_for_api(preflight)
    except Exception as exc:  # noqa: BLE001
        message = aup_service._safe_redact_text(exc, 400)
        return JSONResponse({"ok": False, "errors": [message], "warnings": []}, status_code=200)


@app.get("/api/aup/runs")
def api_aup_runs():
    owner = aup_service.owner_id()
    runs = aup_service.list_run_records(owner=owner)
    return bridge._sanitize_for_api({
        "ready": aup_service.readiness(),
        "active": aup_service.active_run(),
        "runs": runs,
        "count": len(runs),
        "owner_scoped": True,
    })


@app.get("/api/aup/runs/{platform_job_id}")
def api_aup_run_detail(platform_job_id: str):
    record = aup_service.load_run_record(platform_job_id)
    if record is None:
        raise HTTPException(status_code=404, detail="找不到 AUP 运行记录。")
    if not aup_service.check_record_owner(record):
        raise HTTPException(status_code=403, detail="无权访问其他会话的 AUP 任务。")
    return bridge._sanitize_for_api(record)


@app.post("/api/aup/recover")
def api_aup_recover(req: AupRecoverRequest):
    if req.restart:
        return _bad_request("安全策略禁止通过恢复接口自动重新启动云端实例（restart 必须为 false）；只允许只读恢复检查与安全关机确认。")
    try:
        result = aup_service.read_only_recover(aup_job_id=str(req.aup_job_id or "").strip(),
                                               platform_job_id=str(req.platform_job_id or "").strip())
        return bridge._sanitize_for_api(result)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(aup_service._safe_redact_text(exc, 300))


@app.get("/api/aup/gpu-launch-guard")
def api_aup_gpu_launch_guard():
    """v3.5.5 问题一：账号级 GPU 启动安全守卫状态（只读查看阻塞条目与恢复路径）。"""
    try:
        from . import gpu_launch_guard
        state = gpu_launch_guard.list_state()
        status = gpu_launch_guard.blocking_status()
        return bridge._sanitize_for_api({"ok": True, "guard": state,
                                         "blocking": {k: status.get(k) for k in
                                                      ("blocked", "corrupt_state", "summary", "message",
                                                       "recovery_hint", "state_file", "audit_file", "entries")}})
    except Exception as exc:  # noqa: BLE001
        return _bad_request("GPU 启动安全守卫状态读取失败：" + aup_service._safe_redact_text(exc, 300))


@app.post("/api/aup/gpu-launch-guard/resolve")
def api_aup_gpu_launch_guard_resolve(payload: dict[str, Any] = Body(...)):
    """v3.5.5 问题一：可审计的逐条恢复（必须说明 + 证据 + 明确确认无运行中实例；写入追加审计日志）。"""
    try:
        from . import gpu_launch_guard
        result = gpu_launch_guard.resolve(
            str(payload.get("guard_id") or ""),
            operator_note=payload.get("operator_note"),
            evidence=payload.get("evidence"),
            confirm_no_running_instance=payload.get("confirm_no_running_instance"),
            resolved_by=str(payload.get("resolved_by") or "operator"))
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        return bridge._sanitize_for_api(result)
    except Exception as exc:  # noqa: BLE001
        return _bad_request("GPU 启动安全守卫恢复失败：" + aup_service._safe_redact_text(exc, 300))


@app.get("/api/config/presets")
def api_config_presets():
    return bridge.get_presets()


@app.post("/api/config/inherit")
def api_config_inherit(req: InheritRequest):
    try:
        return bridge.preview_inheritance(req.baseline_run, req.runs_dir, req.overrides,
                                          strict=req.strict_single_variable,
                                          expected_variable=req.expected_variable,
                                          requirements_file=req.requirements_file,
                                          requirements=req.requirements)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/config/diff")
def api_config_diff(req: DiffRequest):
    try:
        return bridge.config_diff(req.before, req.after, strict=req.strict_single_variable,
                                  expected_variable=req.expected_variable)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/config/validate")
def api_config_validate(payload: dict[str, Any] = Body(...)):
    runs_dir = payload.get("runs_dir")
    try:
        start_payload = _build_start_payload(payload)
        ok, errors, meta = bridge.validate_start_payload(start_payload, runs_dir)
    except (TypeError, ValueError, OSError) as exc:
        return _bad_request(aup_service._safe_redact_text(exc, 400))
    return {"ok": ok, "errors": errors, "warnings": meta.get("warnings") or [],
            "meta": {k: v for k, v in meta.items() if k != "warnings"}}


@app.post("/api/preflight")
def api_preflight(payload: dict[str, Any] = Body(...)):
    try:
        runs_dir = payload.get("runs_dir")
        start_payload = _build_start_payload(payload)
        return bridge.preflight_config(start_payload, runs_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/prompt/preview")
def api_prompt_preview(payload: dict[str, Any] = Body(...)):
    try:
        return bridge.preview_prompt(payload)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/models/limits")
def api_model_limits(request: Request, payload: dict):
    mode = str(payload.get("model_mode") or "").strip().lower()
    endpoint = str(payload.get("endpoint") or "").strip()
    model = str(payload.get("model") or "").strip()
    if mode == "aup":
        from . import attended
        sess = attended.active_inference_session()
        ctx = sess.get("context_limit")
        if sess.get("active") and type(ctx) is int and ctx >= 2:
            sess_repo = str(sess.get("repo") or "").strip()
            if not model or not sess_repo or model == sess_repo:
                return {
                    "context_limit": ctx,
                    "output_limit": min(max(1, ctx - 1), 16384),
                    "source": "AUP 云端已加载模型 config.json 实测",
                    "device": sess.get("device") or "",
                    "vram_free": sess.get("vram_free"),
                    "model": sess_repo or model,
                }
        return {"error": "当前未检测到已加载的 AUP 云端模型，请先在「云端模型管理」加载模型查看真实总 Token 上限。"}
    if not model or not endpoint or len(model) > 256 or len(endpoint) > 2048:
        return _bad_request("请填写有效的接口地址和模型 ID。")
    if mode == "api":
        from .model_connection import lookup_limits
        live = payload.get("query_provider") is True
        desktop = _desktop_read_allowed(request) and bool(request.headers.get("origin"))
        if live and not desktop:
            raise HTTPException(403, "请从本机工作台查询服务商。")
        if not desktop:
            payload.pop("local_only", None)
        result = lookup_limits(endpoint, model, payload, live)
        if not desktop:
            result["query"] = None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    if mode != "local":
        return _bad_request("未知模型来源。")
    try:
        return bridge.discover_local_models(endpoint, inspect_model=model)
    except ValueError as exc:
        return _bad_request(str(exc))


@app.get("/api/models/local")
def api_local_models(endpoint: str = Query(default="http://127.0.0.1:11434/v1/chat/completions"),
                     protocol: str = Query(default="ollama")):
    try:
        return bridge.discover_local_models(endpoint, protocol=protocol)
    except ValueError as exc:
        return _bad_request(str(exc))


@app.post("/api/models/local")
def query_local_catalog(payload: dict):
    if set(payload) != {"endpoint", "protocol"}:
        return _bad_request("请提供本机接口地址和目录协议。")
    return api_local_models(payload["endpoint"], payload["protocol"])


# ---------------------------------------------------------------------------
# 项目扫描与上传
# ---------------------------------------------------------------------------

_picker_lock = threading.Lock()


@app.post("/api/projects/pick-directory")
def api_pick_project_directory(request: Request):
    # Browser POSTs must come from the same local page, even when CORS is enabled.
    origin = f"{request.url.scheme}://{request.headers.get('host')}"
    if (not _local_desktop(request) or request.headers.get("origin") != origin
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
        raise HTTPException(403, "仅本机网站可以选择电脑文件夹，请使用 ZIP 上传。")
    if not _picker_lock.acquire(blocking=False):
        raise HTTPException(409, "已有文件夹选择窗口，请先完成选择或取消。")
    try:
        selected = project_picker.choose_directory()
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "选择文件夹已超时，请重新选择或手动填写项目路径。") from None
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise HTTPException(503, "无法打开系统文件夹窗口，请手动填写项目路径或上传 ZIP。") from None
    finally:
        _picker_lock.release()
    if selected is None:
        return {"project_dir": None}
    try:
        return {"project_dir": str(validate_local_project_path(selected))}
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc))


@app.post("/api/projects/context-depth")
def api_context_depth(payload: dict[str, Any] = Body(...)):
    try:
        return bridge.context_depth_profile(payload)
    except Exception as exc:
        return _bad_request(aup_service._safe_redact_text(exc, 400))


@app.post("/api/projects/resolve-requests")
def api_resolve_requests(payload: dict[str, Any] = Body(...)):
    try:
        return bridge.resolve_aup_requests(payload)
    except Exception as exc:
        return _bad_request(aup_service._safe_redact_text(exc, 400))


@app.post("/api/projects/workspace")
def api_create_workspace(request: Request, payload: dict):
    if not _desktop_read_allowed(request) or not request.headers.get("origin"):
        raise HTTPException(403, "请在本机工作台新建实验空间。")
    try:
        return create_workspace(payload.get("name"))
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc))


@app.post("/api/projects/workspace/{action}")
def api_manage_workspace(action: str, request: Request, payload: dict):
    if not _desktop_read_allowed(request) or not request.headers.get("origin"):
        raise HTTPException(403, "请在本机工作台管理实验空间。")
    try:
        if action == "trash":
            return {"items": archived_workspaces(), "system_trash": system_trash.available()}
        if action not in ("archive", "restore", "delete") or payload.get("confirmed") is not True:
            return _bad_request("请确认本次空间操作。")
        if action == "delete":
            return job_manager.recycle_workspace(str(payload.get("path") or ""), payload.get("title"),
                                                  payload.get("count"), payload.get("archive_version"))
        return job_manager.change_workspace(str(payload.get("path") or ""),
                                            payload.get("title"), action == "archive")
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc))


@app.post("/api/projects/scan")
def api_scan_project(req: ScanRequest):
    try:
        return bridge.scan_project_dir(req.project_dir)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/uploads/cleanup")
def api_cleanup_uploads():
    return bridge.cleanup_uploads()


@app.post("/api/projects/github")
def api_import_public_project(payload: dict[str, Any] = Body(...)):
    from .public_project import import_public
    try:
        return import_public(payload)
    except ValueError as exc:
        return _bad_request(str(exc))


@app.post("/api/projects/upload")
async def api_upload_project(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".zip"):
        return _bad_request("请上传 .zip 格式的项目压缩包。")
    data = bytearray()
    try:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_UPLOAD_BYTES:
                return _bad_request(f"压缩包不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB。")
    finally:
        await file.close()
    try:
        return bridge.extract_uploaded_project(bytes(data), file.filename)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


def _build_start_payload(payload: dict[str, Any]) -> dict[str, Any]:
    from utt.call_evidence import check_policy_sources
    payload = dict(payload)
    check_policy_sources(payload)
    if "api_policy" in (payload.pop("options", None) or {}):
        raise ValueError("网站不支持 options.api_policy，请将外部 API 设置放在顶层。")
    baseline_ref = str(payload.get("baseline_run") or "").strip()
    if baseline_ref:
        payload["baseline_run"] = baseline_ref
        overrides = _start_overrides(payload)
        payload["overrides"] = overrides
        payload.setdefault("strict_single_variable", True)
        # Bind preflight to the actual inherited provider and scope. Inherited
        # fields must not appear as explicit changes in the comparison audit.
        try:
            directory = bridge._baseline_dir_from_ref(baseline_ref, payload.get("runs_dir"))
            # Freeze the input before project_runs_dir chooses a separate output store.
            payload["baseline_run"] = str(directory.resolve())
            raw = cs.read_experiment_config(directory)
        except (FileNotFoundError, ValueError):
            raw = {}
        if raw:
            effective, _ = cs.resolve_inheritance(raw, overrides)
            if effective.get("model_mode") == "aup":
                auto = list(payload.get("_auto_fields") or [])
                for key in ("model_mode", "aup_transport", "model", "focus_files", "target_selection",
                            "context_budget_tokens", "context_window", "max_prompt_chars",
                            "framework", "test_dir", *cs.aup_settings.AUP_KEYS):
                    if effective.get(key) is not None:
                        payload[key] = effective[key]
                        if key not in overrides:
                            auto.append(key)
                payload["_auto_fields"] = auto
                payload["_baseline_digest"] = bridge.baseline_digest(raw)
        if not str(payload.get("project_dir") or "").strip():
            try:
                auto_value = _baseline_project_dir(baseline_ref, payload.get("runs_dir"))
                if auto_value:
                    payload["project_dir"] = auto_value
                    payload["_auto_fields"] = list(payload.get("_auto_fields") or []) + ["project_dir"]
            except Exception:
                pass
    return payload


# ---------------------------------------------------------------------------
# 实验列表 / 详情 / 启动 / 实践 2 / 恢复
# ---------------------------------------------------------------------------

@app.post("/api/runs/organize")
def api_organize_experiments(request: Request, payload: dict):
    if not _desktop_read_allowed(request) or not request.headers.get("origin"):
        raise HTTPException(403, "请在本机工作台整理实验。")
    try:
        return organization.organize(payload)
    except organization.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        return _bad_request(str(exc))
    except OSError:
        return _bad_request("实验分组保存失败，请检查目录权限和磁盘空间。")


@app.get("/api/runs")
def api_list_runs(runs_dir: str | None = Query(default=None),
                  status: str = Query(default=""), role: str = Query(default=""),
                  q: str = Query(default=""), model: str = Query(default=""),
                  framework: str = Query(default="")):
    try:
        listing = bridge.list_experiments(runs_dir)
        if any((status, role, q, model, framework)):
            return system.filter_experiments(listing, status=status, role=role, query=q,
                                             model=model, framework=framework)
        return listing
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


def _authorize_cloud(payload, runs_dir, confirm_token):
    if not cloud_accounts.verified():
        return _bad_request("请先核实云端身份。")
    if aup_service.runtime_mode() == "live" and payload.get("aup_max_credits") is None:
        return _bad_request("请明确填写本次积分上限并重新预检。")
    active = aup_service.active_run()
    if active and active.get("job_id"):
        return _bad_request(
            "同一 AUP 账户已有云端 GPU 任务正在执行（平台任务 "
            f"{active.get('job_id')}）；后端拒绝并发启动第二个收费实例，请等待完成或先取消原任务。",
            extra={"active_aup_job": active.get("job_id")})
    # v3.5.5 问题一：账号级 GPU 启动安全守卫阻塞时，拒绝手动单次付费启动（未创建 job、未调用云端）
    try:
        from . import gpu_launch_guard
        _guard = gpu_launch_guard.paid_status("api_start_run")
    except Exception as exc:  # noqa: BLE001
        _guard = {"blocked": True, "message": "GPU 启动安全守卫不可用（fail-closed）：" + str(exc)[:200],
                  "recovery_hint": ""}
    if _guard.get("blocked"):
        return _bad_request(
            "账号级 GPU 启动安全守卫处于阻塞状态，拒绝启动新的付费云端任务（未调用云端、未产生费用）："
            + str(_guard.get("message") or "")
            + (" 恢复路径：" + str(_guard.get("recovery_hint") or "") if _guard.get("recovery_hint") else ""),
            extra={"gpu_launch_guard": {k: _guard.get(k) for k in
                                        ("blocked", "summary", "message", "recovery_hint", "state_file", "audit_file")}})
    # Practice 2 signs the frozen revision prompt in _revision_binding.
    if "_revision_binding" not in payload:
        payload["_approved_requests"] = aup_service.approved_requests(
            bridge.check_aup_context_capacity(payload, runs_dir))
    fp = aup_service.request_fingerprint(payload, runs_dir)
    tok_ok, tok_msg = aup_service.verify_confirm_token(confirm_token, fp)
    if not tok_ok:
        return _bad_request(tok_msg, [tok_msg])
    return None


@app.post("/api/runs/start")
def api_start_run(req: StartRunRequest):
    payload = req.model_dump(exclude_unset=True)
    confirm_token = str(payload.pop("aup_confirm_token", "") or "")
    try:
        payload = _build_start_payload(payload)
        project_dir = str(payload.get("project_dir") or "").strip()
        if not project_dir:
            return _bad_request("请提供项目目录或先上传项目 ZIP。")
        if (getattr(app.state, "personal_desktop", False) and not SERVER_MODE
                and not str(payload.get("runs_dir") or "").strip()):
            return _bad_request("请先新建或选择实验空间。")
        runs_dir = str(project_runs_dir(project_dir, payload.get("runs_dir")))
        payload["runs_dir"] = runs_dir
        labels = organization.prepare(runs_dir, req.organization)
        ok, errors, meta = bridge.validate_start_payload(payload, runs_dir)
        payload["_registered_approval"] = meta.get("registered_approval")
        if ok and meta.get("selected_files") and not payload.get("focus_files"):
            payload["focus_files"] = meta["selected_files"]
            if payload.get("baseline_run"):
                payload["_auto_fields"] = [*payload.get("_auto_fields", []), "focus_files"]
        if not ok:
            return _bad_request("配置校验未通过：" + "；".join(errors), errors, {
                "warnings": meta.get("warnings") or [], "inheritance": meta.get("inheritance")})
        if meta.get("model_mode") == "aup":
            if payload.get("model_mode") != "aup":
                return _bad_request("AUP 模型来源发生变化，请重新预检。")
            if (meta.get("aup") or {}).get("mode") == "attended_session":
                from . import attended
                sess = attended.active_inference_session()
                if not sess.get("ready"):
                    return _bad_request("AUP 云端推理会话未就绪或已断开，请先在「云端模型管理」加载模型。")
                payload["aup_transport"] = "attended_session"
                payload["aup_model_source"] = "attended_session"
            else:
                denied = _authorize_cloud(payload, runs_dir, confirm_token)
                if denied is not None:
                    return denied
        payload["_approved_mode"] = meta["model_mode"]
        kind = "practice3" if payload.get("baseline_run") else "practice1"
        label = ("实践 3（单变量对照）" if payload.get("strict_single_variable") else "实践 3（参数对照）") if payload.get("baseline_run") else "实践 1（基线生成）"
        variant = str(payload.get("variant") or ("P3-Opt" if kind == "practice3" else "P1-Base"))
        model = str(meta.get("model") or payload.get("model") or "")
        proj_tag = Path(project_dir).name
        title = f"[{proj_tag}] {label} · {variant} · {model}"
        dedupe = _dedupe_key(kind, payload)
        job = bridge.submit_project_job(project_dir,
            kind=kind, title=title, runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_practice_1_or_3(payload, log, stage, labels=labels),
            meta={"variant": variant, "model": model,
                  "baseline_run": payload.get("baseline_run") or "", "runs_dir": runs_dir,
                  "model_mode": meta.get("model_mode") or str(payload.get("model_mode") or "api"),
                  "aup_transport": str(payload.get("aup_transport") or ""),
                  "aup": (str(payload.get("model_mode") or "").strip().lower() == "aup"
                          and str(payload.get("aup_transport") or "") != "attended_session"),
                  "inheritance": meta.get("inheritance")},
            dedupe_key=dedupe,
        )
        return job
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/runs/{exp_name}")
def api_run_detail(exp_name: str, runs_dir: str | None = Query(default=None),
                   attempt: str | None = Query(default=None)):
    try:
        return bridge.get_experiment_detail(runs_dir, exp_name, attempt_name=attempt)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/export/run/{exp_name}")
def api_export_run(exp_name: str, runs_dir: str | None = Query(default=None),
                   attempt: str | None = Query(default=None),
                   format: str = Query(default="markdown")):
    try:
        detail = bridge.get_experiment_detail(runs_dir, exp_name, attempt_name=attempt)
        media, filename, content = system.export_experiment_detail(detail, format)
        headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
        encoded = content.encode("utf-8-sig") if format.lower() == "csv" else content.encode("utf-8")
        return Response(content=encoded, media_type=media, headers=headers)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.delete("/api/runs/{exp_name}")
def api_delete_run(exp_name: str, runs_dir: str | None = Query(default=None)):
    try:
        return bridge.delete_experiment(runs_dir, exp_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/runs/{exp_name}/feedback")
def api_run_feedback(exp_name: str, runs_dir: str | None = Query(default=None),
                     coverage_start: Annotated[int, Query(ge=0)] = 0,
                     mutation_start: Annotated[int, Query(ge=0)] = 0):
    try:
        return bridge.preview_feedback(runs_dir, exp_name, coverage_start=coverage_start, mutation_start=mutation_start)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/runs/{exp_name}/revise/preflight")
def api_revision_preflight(exp_name: str, req: ReviseRequest):
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        payload = req.model_dump(exclude={"aup_confirm_token"})
        plan = bridge.prepare_revision(runs_dir, exp_name, payload, for_preflight=True)
        return bridge.revision_preflight(plan, runs_dir)
    except Exception as exc:
        return _bad_request(aup_service._safe_redact_text(exc, 400))


@app.post("/api/runs/{exp_name}/revise")
def api_run_revise(exp_name: str, req: ReviseRequest):
    if req.api_policy is not None or any("api_policy" in (layer or {}) for layer in (req.options, req.overrides)):
        return _bad_request("实践 2 继承原实验的 API 设置，无法单独替换或强制约束费用上限。")
    payload = req.model_dump(exclude={"aup_confirm_token"})
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
        parent_rj = bridge._safe_read_json(exp_dir / "run.json")
        labels = organization.prepare(runs_dir, req.organization)
        approved = None
        is_attended_cloud = (cs.infer_model_mode(parent_rj) == "aup"
                             and parent_rj.get("aup_transport") == "attended_session")
        if is_attended_cloud:
            from . import attended
            sess = attended.active_inference_session()
            if not sess.get("ready"):
                return _bad_request("AUP 云端推理会话未就绪，请先在「云端模型管理」加载同一模型后再运行实践 2。")
            if parent_rj.get("model") and sess.get("repo") != parent_rj.get("model"):
                return _bad_request(f"当前云端会话模型（{sess.get('repo')}）与源实验（{parent_rj.get('model')}）不一致。")
            bridge.check_attended_version(parent_rj, sess)
            payload["_approved_session"] = sess.get("session_id")
            bridge.bind_revision_submission(exp_dir, payload)
        elif cs.infer_model_mode(parent_rj) == "aup":
            if not req.aup_confirm_token:
                return _bad_request("实践 2 每次只执行单轮改进，请先预检并确认费用。")
            plan = bridge.prepare_revision(runs_dir, exp_name, payload)
            cloud_request = bridge.revision_cloud_request(plan)
            denied = _authorize_cloud(cloud_request, runs_dir, req.aup_confirm_token)
            if denied is not None:
                return denied
            approved = aup_service.request_fingerprint(cloud_request, runs_dir)
            payload.update(source_attempt=plan["attempt"].name,
                           preview_sha256=plan["binding"]["preview_sha256"])
        else:
            bridge.bind_revision_submission(exp_dir, payload)
        next_round = int(parent_rj.get("revision_round") or 0) + 1
        var_label = req.revision_variant.strip() or f"P2-Rev{next_round}"
        model_label = parent_rj.get("model") or ""
        mode_tag = "仅生成草稿" if req.draft_only else "证据反馈改进"
        title = f"实践 2（{mode_tag}） · {var_label}" + (f" · {model_label}" if model_label else "")
        dedupe = _dedupe_key("practice2", {"runs_dir": runs_dir, "exp": exp_name, **payload})
        job = job_manager.submit(
            kind="practice2", title=title, runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_practice_2(runs_dir, exp_name, payload, log, stage,
                                                           approved_fingerprint=approved, labels=labels),
            meta={"parent": exp_name, "revision_variant": var_label, "draft_only": req.draft_only,
                  "aup_transport": str(parent_rj.get("aup_transport") or ""),
                  "aup": bool(approved) and str(parent_rj.get("aup_transport") or "") != "attended_session",
                  "model": model_label, "model_mode": cs.infer_model_mode(parent_rj),
                  "runs_dir": runs_dir},
            dedupe_key=dedupe,
        )
        return job
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.put("/api/runs/{exp_name}/tests")
def api_save_reviewed_tests(exp_name: str, req: SaveTestsRequest):
    try:
        return bridge.save_reviewed_tests(req.runs_dir, exp_name, [f.model_dump() for f in req.files])
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/runs/{exp_name}/execute")
def api_execute_draft(exp_name: str, req: ExecuteDraftRequest):
    payload = req.model_dump()
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
        issue = bridge._generated_issue(exp_dir)
        if issue:
            return _bad_request(issue)
        bridge.runner.check_test_snapshot(exp_dir, req.test_version, req.expected_test_snapshot)
        if req.recheck_of is not None:
            bridge.validate_recheck(exp_dir, payload)
        ver_tag = "核验稿 reviewed" if req.test_version == "reviewed" else "原稿 original"
        title = f"执行测试与评估（{ver_tag}） · {exp_name}"
        if req.recheck_of is not None:
            title = f"同稿复测（{ver_tag}） · {exp_name}"
        dedupe = _dedupe_key("execute_draft", {"runs_dir": runs_dir, "exp": exp_name, **payload})
        job = job_manager.submit(
            kind="execute_draft", title=title, runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_draft_experiment(runs_dir, exp_name, payload, log, stage),
            meta={"experiment": exp_name, "test_version": req.test_version, "runs_dir": runs_dir},
            dedupe_key=dedupe,
        )
        return job
    except bridge.runner.ChangedTestInputs as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/runs/{exp_name}/contribution")
def api_contribution(request: Request, exp_name: str, req: ContributionRequest):
    if not _desktop_read_allowed(request) or not request.headers.get("origin") or not req.confirmed:
        raise HTTPException(403, "请在本机工作台确认本次额外的测试与覆盖率执行。")
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        root = bridge._resolve_experiment_dir(runs_dir, exp_name)
        binding = bridge.contribution_inputs(root, req.attempt)[0]
        return job_manager.submit(
            kind="contribution", title=f"核算覆盖贡献 · {exp_name} · {req.attempt}", runs_dir=runs_dir,
            fn=lambda log, stage: bridge.run_contribution(root, req.attempt, binding, log, stage),
            meta={"experiment": exp_name, "attempt": req.attempt, "runs_dir": runs_dir},
            dedupe_key=_dedupe_key("contribution", {"root":str(root), "binding":binding}))
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc))


@app.post("/api/runs/{exp_name}/rename-reply")
def api_rename_reply(exp_name: str, req: RenameReplyRequest):
    from . import offline_replies
    try:
        runs = resolve_runs_dir(req.runs_dir)
        root = bridge._resolve_experiment_dir(str(runs), exp_name)
        if root != runs / exp_name:
            raise ValueError("不能通过链接恢复原始回复。")
        if req.save:
            return offline_replies.save_rename(root, req.preview_id, req.renames, req.reason)
        return offline_replies.preview_rename(root)
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc) if type(exc) is ValueError else "文件名不可用或输入不完整。请检查路径及重名情况。")


@app.post("/api/runs/{exp_name}/offline-reply")
def api_offline_batch_reply(exp_name: str, req: OfflineBatchReplyRequest):
    from . import offline_replies
    try:
        runs = resolve_runs_dir(req.runs_dir)
        root = bridge._resolve_experiment_dir(str(runs), exp_name)
        if root != runs / exp_name:
            raise ValueError("不能通过链接恢复原始回复。")
        if req.save:
            return offline_replies.save_draft(root, req.request_id, req.preview_id)
        return offline_replies.preview(root, req.request_id)
    except (ValueError, OSError) as exc:
        return _bad_request(str(exc) if type(exc) is ValueError else "无法安全读取回复或保存草稿，请检查本地记录。")


@app.post("/api/runs/{exp_name}/resume-reply")
def api_resume_reply(exp_name: str, req: ResumeReplyRequest):
    payload = req.model_dump()
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
        if not (exp_dir / "model_reply.txt").is_file():
            return _bad_request("该实验没有已保存的 model_reply.txt，无法离线恢复。")
        title = f"离线恢复原始回复 · {exp_name}" + (" · 并执行" if req.execute else "")
        dedupe = _dedupe_key("resume_reply", {"runs_dir": runs_dir, "exp": exp_name, **payload})
        job = job_manager.submit(
            kind="resume_reply", title=title, runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_resume_reply(runs_dir, exp_name, payload, log, stage),
            meta={"experiment": exp_name, "runs_dir": runs_dir, "test_version": req.test_version},
            dedupe_key=dedupe,
        )
        return job
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/runs/{exp_name}/sample")
def api_run_sample(exp_name: str, req: SampleRequest):
    unsupported = {"api_policy", "options", "overrides"}
    if req.model_fields_set & unsupported:
        return _bad_request("重复采样仅继承原实验配置，无法强制执行新的费用上限，不支持 api_policy、options 或 overrides。")
    payload = req.model_dump(exclude=unsupported)
    try:
        runs_dir = str(resolve_runs_dir(req.runs_dir))
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
        from utt.call_evidence import check_policy_sources
        original = bridge._safe_read_json(exp_dir / "run.json")
        check_policy_sources(original)
        if cs.infer_model_mode(original) == "aup":
            return _bad_request(
                "AUP 云端不支持重复采样：可能反复启动收费 GPU 实例，平台禁止自动重启/续费；请改用本地模型或外部 API。")
        if req.times < 1 or req.times > 100:
            return _bad_request("采样次数须在 1–100 之间。")
        title = f"重复采样 ×{req.times} · {req.variant or exp_name}"
        dedupe = _dedupe_key("sampling", {"runs_dir": runs_dir, "exp": exp_name, **payload})
        job = job_manager.submit(
            kind="sampling", title=title, runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_repeat_sampling(runs_dir, exp_name, payload, log, stage),
            meta={"source": exp_name, "times": req.times, "runs_dir": runs_dir},
            dedupe_key=dedupe,
        )
        return job
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/runs/{exp_name}/artifact/{rel_path:path}")
def api_run_artifact(exp_name: str, rel_path: str, runs_dir: str | None = Query(default=None)):
    try:
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=404, detail=str(exc))
    target = (exp_dir / rel_path).resolve()
    if exp_dir.resolve() not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="找不到目标报告文件。")
    media_type, _ = mimetypes.guess_type(str(target))
    return FileResponse(target, media_type=media_type or "application/octet-stream")


@app.get("/api/runs/{exp_name}/api-evidence")
def api_external_evidence(exp_name: str, runs_dir: str | None = Query(default=None)):
    try:
        folder = bridge._resolve_experiment_dir(runs_dir, exp_name)
        data = bridge.external_evidence(folder)
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(status_code=404, detail="没有可用的调用证据。")
    return JSONResponse(data, headers={"Cache-Control": "no-store",
        "Content-Disposition": 'attachment; filename="api-evidence.json"'})


@app.get("/api/runs/{exp_name}/download")
def api_download_archive(exp_name: str, runs_dir: str | None = Query(default=None),
                         attempt: str | None = None):
    try:
        exp_dir = bridge._resolve_experiment_dir(runs_dir, exp_name)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=404, detail=str(exc))
    # Only callers that omit the selection should receive the latest execution.
    attempts = exp_dir / "attempts"
    if attempt:
        att = next((p for p in attempts.iterdir() if p.name == attempt and p.is_dir()), None) if attempts.is_dir() else None
        if att is None:
            raise HTTPException(status_code=404, detail="找不到所选执行记录。")
    else:
        att = bridge._latest_attempt_dir(exp_dir)
    if att is None:
        raise HTTPException(status_code=404, detail="该实验尚无执行记录。")
    zip_path = att.with_suffix(".zip")
    if att.resolve() != att or zip_path.resolve() != zip_path or not zip_path.is_file():
        raise HTTPException(status_code=404, detail="未找到归档 ZIP 文件。")
    return FileResponse(zip_path, filename=f"{exp_dir.name}_{att.name}.zip", media_type="application/zip")


# ---------------------------------------------------------------------------
# 仪表盘、对比、聚合
# ---------------------------------------------------------------------------

@app.get("/api/dashboard")
def api_dashboard(runs_dir: str | None = Query(default=None)):
    try:
        return bridge.get_dashboard(runs_dir)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/runs/import-cloud")
def api_import_cloud(payload: dict[str, Any] = Body(...)):
    try:
        if not isinstance(payload, dict) or "record" not in payload:
            return _bad_request("缺少 record 字段。")
        raw = (payload["record"].encode("utf-8") if isinstance(payload["record"], str)
               else json.dumps(payload["record"], ensure_ascii=False, allow_nan=False).encode("utf-8"))
        points_row = payload.get("points_row") if isinstance(payload.get("points_row"), dict) else None
        label = str(payload.get("label") or "")[:32]
        return bridge.import_cloud_experiment(payload.get("runs_dir"), raw, points_row=points_row, label=label)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/compare")
def api_compare(
    runs_dir: str | None = Query(default=None),
    experiments: str = Query(default=""),
    format: str = Query(default="json"),
    expected_comparison: str | None = Query(default=None, pattern="^[0-9a-f]{64}$"),
    download: bool = Query(default=False),
):
    names = [item.strip() for item in experiments.replace("\n", ",").split(",") if item.strip()]
    try:
        data = bridge.compare_experiments_data(runs_dir, names)
        if expected_comparison is not None and data.get("comparison_sha256") != expected_comparison:
            raise HTTPException(409, "实验记录或对比证据已经变化。为避免导出另一轮的结果，请重新对比后再下载。")
        if format.lower() in {"csv", "md", "markdown"} or (download and format.lower() == "json"):
            media, filename, content = bridge.export_comparison(runs_dir, names, format, checked_data=data)
            headers = {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"}
            return Response(content=content.encode("utf-8-sig") if format.lower() == "csv" else content.encode("utf-8"),
                            media_type=media, headers=headers)
        return data
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.get("/api/aggregate")
def api_get_aggregate(runs_dir: str | None = Query(default=None)):
    try:
        return bridge.get_aggregation_reports(runs_dir)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))


@app.post("/api/aggregate")
def api_run_aggregate(req: AggregateRequest):
    try:
        root = resolve_runs_dir(req.runs_dir)
        bridge.require_aggregation_attempts(root)
        runs_dir = str(root)
        dedupe = _dedupe_key("aggregate", {"runs_dir": runs_dir, "baseline_variant": req.baseline_variant})
        return job_manager.submit(
            kind="aggregate", title=f"跨实验聚合 · 基准 {req.baseline_variant or '默认'}",
            runs_dir=runs_dir,
            fn=lambda log, stage: bridge.execute_aggregate(runs_dir, req.baseline_variant, log, stage),
            meta={"baseline_variant": req.baseline_variant, "runs_dir": runs_dir},
            dedupe_key=dedupe,
        )
    except (ValueError, OSError) as exc:
        return _bad_request(aup_service._safe_redact_text(exc, 400))


@app.get("/api/aggregate/csv")
def api_download_csv(runs_dir: str | None = Query(default=None), aggregation_id: str | None = None):
    try:
        rd = resolve_runs_dir(runs_dir)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(str(exc))
    generation, files, warning = bridge._aggregation_snapshot(rd)
    if warning or (aggregation_id is not None and aggregation_id != generation):
        raise HTTPException(status_code=409, detail=warning or "聚合结果已更新，请刷新预览后下载。")
    if "results.csv" not in files:
        raise HTTPException(status_code=404, detail="尚未生成 results.csv，请先运行聚合。")
    return Response(files["results.csv"], media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="results.csv"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# 任务管理
# ---------------------------------------------------------------------------

@app.get("/api/jobs")
def api_list_jobs():
    return {"jobs": job_manager.list_jobs()}


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str):
    job = job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到任务。")
    record = aup_service.load_run_record(job_id) if cloud_accounts.verified() else None
    if record is not None:
        if aup_service.check_record_owner(record):
            job["aup"] = bridge._sanitize_for_api({
                "platform_job_id": record.get("platform_job_id"),
                "aup_job_id": record.get("aup_job_id") or job.get("aup_job_id"),
                "status": record.get("status"), "aup_state": record.get("aup_state") or "",
                "stage": record.get("stage") or "", "mode": record.get("mode") or aup_service.runtime_mode(),
                "last_event": record.get("last_event"), "events": record.get("events") or [],
                "summary": record.get("summary") or {}, "error": record.get("error") or "",
                "attention": record.get("attention") or (record.get("summary") or {}).get("attention") or {},
                "needs_attention": bool(record.get("needs_attention")
                                        or (record.get("attention") or {}).get("required")
                                        or (record.get("summary") or {}).get("needs_attention")),
                "shutdown": record.get("shutdown") or (record.get("summary") or {}).get("shutdown") or {},
                "experiment": record.get("experiment") or "", "attempt": record.get("attempt") or "",
            })
        else:
            job["aup"] = {"forbidden": True, "message": "无权查看其他会话的 AUP 任务记录。"}
    return job


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: str):
    job = job_manager.cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到任务。")
    return job


@app.post("/api/jobs/clear-finished")
def api_clear_finished_jobs():
    return {"removed": job_manager.clear_finished()}


@app.get("/api/jobs/{job_id}/stream")
async def api_stream_job(job_id: str):
    if job_manager.get_job(job_id, include_logs=False) is None:
        raise HTTPException(status_code=404, detail="找不到任务。")
    return StreamingResponse(
        job_manager.subscribe(job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# v3.4.1 云端模型管理中心 API（后端独占安全/预算/缓存/验证状态；本地 Mock 回环）
# ---------------------------------------------------------------------------

def _cloud_call(fn, *args, **kwargs):
    """统一云端模型 API 错误转换（不泄露 Token/认证头）。"""
    try:
        return fn(*args, **kwargs)
    except cloud_model_service.CloudModelError as exc:
        return JSONResponse(cloud_model_service.error_payload(exc), status_code=int(exc.status or 400))
    except cm_registry.RegistryError as exc:
        payload, status = cloud_model_service.registry_error_response(exc)
        return JSONResponse(payload, status_code=status)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        message = aup_service._safe_redact_text(exc, 400)
        return JSONResponse({
            "ok": False, "detail": message, "errors": [message],
            "error": {"code": "CLOUD_MODEL_INTERNAL_ERROR", "message": message},
        }, status_code=500)


@app.get("/api/cloud-models/overview")
def api_cloud_models_overview(request: Request):
    result = _cloud_call(cloud_model_service.overview)
    if isinstance(result, dict):
        result["aup_runtime"] = cloud_runtime.snapshot(_local_desktop(request))
    return result


@app.get("/api/cloud-models/task-models")
def api_cloud_models_task_models():
    return _cloud_call(cloud_model_service.task_models)


@app.get("/api/cloud-models/service")
def api_cloud_models_service():
    return _cloud_call(lambda: {
        "ok": True, "readiness": cloud_model_service.readiness(),
        "read_only": True, "gpu_started": False, "simulated": True,
        "note": "只读服务配置/就绪状态；不连接真实 AUP/HF、不启动 GPU、不扣费。",
    })


@app.post("/api/cloud-models/connection")
def api_cloud_model_connection(payload: dict[str, Any] = Body(...)):
    return _cloud_call(cloud_model_service.check_connection, payload)


@app.post("/api/cloud-models/check")
def api_cloud_models_check(payload: dict[str, Any] = Body(default={}), preview_only: bool = False):
    return _cloud_call(cloud_model_service.check_model_registration, payload, preview_only=preview_only)


@app.get("/api/cloud-models/export")
def api_cloud_models_export():
    return _cloud_call(lambda: {"ok": True, "manifest": cloud_model_service.export_models(), "simulated": True,
                                "note": "仅导出本地登记清单（已去除凭据类字段）；不含云端缓存文件或验证记录。"})


@app.post("/api/cloud-models/import")
def api_cloud_models_import(payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.import_models, payload)


@app.get("/api/cloud-models/operations")
def api_cloud_models_operations(limit: int = Query(default=50), model_id: str = Query(default=""),
                                status: str = Query(default="")):
    return _cloud_call(cloud_model_service.list_operations, limit=limit, model_id=model_id, status=status)


@app.get("/api/cloud-models/operations/{op_id}")
def api_cloud_models_operation_detail(op_id: str):
    return _cloud_call(cloud_model_service.get_operation, op_id)


@app.post("/api/cloud-models/operations/{op_id}/cancel")
def api_cloud_models_operation_cancel(op_id: str):
    return _cloud_call(cloud_model_service.cancel_operation, op_id)


@app.post("/api/cloud-models/operations/{op_id}/recover")
def api_cloud_models_operation_recover(op_id: str):
    return _cloud_call(cloud_model_service.recover_operation, op_id)


@app.get("/api/cloud-models/audit")
def api_cloud_models_audit(limit: int = Query(default=50)):
    return _cloud_call(cloud_model_service.safety_audit_tail, limit=limit)


@app.get("/api/cloud-models")
def api_cloud_models_list(q: str = Query(default=""), cache_state: str = Query(default=""),
                          compatibility: str = Query(default=""), verified: str = Query(default=""),
                          enabled: str = Query(default=""), sort: str = Query(default="updated_at"),
                          order: str = Query(default="desc")):
    return _cloud_call(cloud_model_service.list_models, q=q, cache_state=cache_state,
                       compatibility=compatibility, verified=verified, enabled=enabled,
                       sort=sort, order=order)


@app.post("/api/cloud-models")
def api_cloud_models_add(payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.add_model, payload)


@app.get("/api/cloud-models/{model_id}")
def api_cloud_models_detail(model_id: str):
    return _cloud_call(cloud_model_service.get_model_detail, model_id)


@app.patch("/api/cloud-models/{model_id}")
def api_cloud_models_update(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.update_model, model_id, payload)


@app.delete("/api/cloud-models/{model_id}")
def api_cloud_models_remove(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.remove_model, model_id, payload)


@app.post("/api/cloud-models/{model_id}/set-default")
def api_cloud_models_set_default(model_id: str):
    return _cloud_call(cloud_model_service.set_default_model, model_id)


@app.post("/api/cloud-models/{model_id}/cache/check")
def api_cloud_models_cache_check(model_id: str):
    return _cloud_call(cloud_model_service.check_model_cache, model_id)


@app.post("/api/cloud-models/{model_id}/preflight")
def api_cloud_models_preflight(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.preflight_model_compatibility, model_id, payload)


@app.post("/api/cloud-models/{model_id}/download/preflight")
def api_cloud_models_download_preflight(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.preflight_download, model_id, payload)


@app.post("/api/cloud-models/{model_id}/download")
def api_cloud_models_download(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.start_download, model_id, payload)


@app.post("/api/cloud-models/{model_id}/verify/preflight")
def api_cloud_models_verify_preflight(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.preflight_verify, model_id, payload)


@app.post("/api/cloud-models/{model_id}/verify")
def api_cloud_models_verify(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.start_verify, model_id, payload)


@app.post("/api/cloud-models/{model_id}/cache/delete/preflight")
def api_cloud_models_delete_preflight(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.preflight_delete_cache, model_id, payload)


@app.post("/api/cloud-models/{model_id}/cache/delete")
def api_cloud_models_delete(model_id: str, payload: dict[str, Any] = Body(default={})):
    return _cloud_call(cloud_model_service.execute_delete_cache, model_id, payload)


# ---------------------------------------------------------------------------
# v3.5.0：多规模项目分析 / 目标选择 / 模型目录 / 批量验证矩阵
# ---------------------------------------------------------------------------

@app.post("/api/v35/projects/analyze")
def api_v35_projects_analyze(payload: dict[str, Any] = Body(...)):
    try:
        include_targets = v35_service._strict_bool(payload, "include_targets", False)
        result = v35_service.analyze_project(
            str(payload.get("project_dir") or ""), boundaries=payload.get("boundaries"),
            exclude=payload.get("exclude"), include_targets=include_targets,
            target_limit=int(payload.get("target_limit") or 500))
        return bridge._sanitize_for_api(result)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/projects/targets")
def api_v35_projects_targets(payload: dict[str, Any] = Body(...)):
    try:
        kinds = payload.get("kinds")
        if kinds is not None and not isinstance(kinds, list):
            return _bad_request("kinds 须为字符串数组或省略。")
        return bridge._sanitize_for_api(v35_service.list_targets(
            str(payload.get("project_dir") or ""), kinds=kinds,
            limit=int(payload.get("limit") or 2000)))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/projects/plan")
def api_v35_projects_plan(payload: dict[str, Any] = Body(...)):
    try:
        plan = v35_service.plan_project(
            str(payload.get("project_dir") or ""), selection=payload.get("selection"),
            context_budget_tokens=payload.get("context_budget_tokens", v35_service.DEFAULT_CONTEXT_BUDGET_TOKENS),
            max_requests=payload.get("max_requests", v35_service.DEFAULT_MAX_REQUESTS),
            max_new_tokens=payload.get("max_new_tokens", v35_service.DEFAULT_MAX_NEW_TOKENS),
            framework=str(payload.get("framework") or ""),
            test_dir=str(payload.get("test_dir") or "tests"))
        return bridge._sanitize_for_api(plan)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.get("/api/v35/models/catalog")
def api_v35_models_catalog():
    try:
        return bridge._sanitize_for_api(v35_service.model_catalog())
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/models/estimate")
def api_v35_models_estimate(payload: dict[str, Any] = Body(...)):
    try:
        return bridge._sanitize_for_api(v35_service.estimate_model_budget(payload))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/batch/preview")
def api_v35_batch_preview(payload: dict[str, Any] = Body(...)):
    try:
        return bridge._sanitize_for_api(v35_service.preview_matrix(payload))
    except ValueError as exc:
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/batch/plan")
def api_v35_batch_plan(payload: dict[str, Any] = Body(...)):
    try:
        persist = v35_service._strict_bool(payload, "persist", False)
        plan = v35_service.plan_batch(payload)
        if plan.get("ok") and persist:
            plan_id = v35_service._store_plan(plan)
            plan["plan_id"] = plan_id
        return bridge._sanitize_for_api(plan) if plan.get("ok") else JSONResponse(
            {"ok": False, "errors": plan.get("errors") or [], "warnings": plan.get("warnings") or []},
            status_code=400)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/batch/start")
def api_v35_batch_start(payload: dict[str, Any] = Body(...)):
    try:
        result = v35_service.start_batch(payload)
        if not result.get("ok"):
            extra = {k: result.get(k) for k in (
                "duplicate_blocked", "duplicate_of", "state_missing_or_corrupt",
                "duplicate_plan_blocked", "duplicate_in_plan",
                "index_protection_blocked", "index_recovery", "index_recovery_write_failed",
                "gpu_launch_guard_blocked", "gpu_launch_guard")
                     if result.get(k) is not None}
            return JSONResponse({"ok": False, "errors": result.get("errors") or [],
                                 "warnings": result.get("warnings") or [],
                                 "state": result.get("state"), **extra}, status_code=400)
        return bridge._sanitize_for_api(result)
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


@app.post("/api/v35/batch/{batch_id}/budget/resolve")
def api_v35_batch_budget_resolve(batch_id: str, payload: dict[str, Any] = Body(...)):
    """人工预算核销：必须提供明确结算或未启动证明；幂等、可审计。"""
    try:
        attempt_id = str(payload.get("attempt_id") or "").strip()
        resolution = str(payload.get("resolution") or "").strip().lower()
        actual = payload.get("actual")
        reason = str(payload.get("reason") or "")
        evidence = str(payload.get("evidence") or "")
        result = v35_service.resolve_budget_attempt(
            batch_id, attempt_id, resolution=resolution, actual=actual,
            reason=reason, evidence=evidence)
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        return bridge._sanitize_for_api(result)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.get("/api/v35/batch")
def api_v35_batch_list(limit: int = Query(default=50)):
    try:
        return bridge._sanitize_for_api(v35_service.list_batches(limit=limit))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.get("/api/v35/batch/{batch_id}")
def api_v35_batch_detail(batch_id: str):
    try:
        return bridge._sanitize_for_api(v35_service.get_batch(batch_id))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.post("/api/v35/batch/{batch_id}/stop")
def api_v35_batch_stop(batch_id: str, payload: dict[str, Any] = Body(default={})):
    try:
        return bridge._sanitize_for_api(v35_service.stop_batch(batch_id, reason=str(payload.get("reason") or "用户全局停止批量任务。")))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.post("/api/v35/batch/{batch_id}/resume")
def api_v35_batch_resume(batch_id: str, payload: dict[str, Any] = Body(default={})):
    try:
        rerun_failed = v35_service._strict_bool(payload, "rerun_failed", True)
        result = v35_service.resume_batch(batch_id, rerun_failed=rerun_failed,
            aup_authorized=v35_service._strict_bool(payload, "aup_authorized", False),
            max_credits_total=payload.get("max_credits_total"))
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        return bridge._sanitize_for_api(result)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.post("/api/v35/batch/{batch_id}/tasks/{task_id}/cancel")
def api_v35_batch_task_cancel(batch_id: str, task_id: str, payload: dict[str, Any] = Body(default={})):
    try:
        result = v35_service.cancel_batch_task(batch_id, task_id, reason=str(payload.get("reason") or "用户取消单个任务。"))
        if not result.get("ok"):
            return JSONResponse(result, status_code=409)
        return bridge._sanitize_for_api(result)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.get("/api/v35/batch/{batch_id}/export")
def api_v35_batch_export(batch_id: str, format: str = Query(default="json")):
    try:
        media, filename, content = v35_service.export_batch(batch_id, format)
        return Response(content=content, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        return _bad_request(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 300))


@app.get("/api/v35/experiment/{exp_name}")
def api_v35_experiment_detail(exp_name: str, runs_dir: str | None = Query(default=None)):
    """v3.5.0 实验详情：原始/修复代码与差异、每轮执行、覆盖率范围与指标（供自动修复展示与对比）。"""
    try:
        runs = resolve_runs_dir(runs_dir)
        exp_dir = bridge._resolve_experiment_dir(str(runs), exp_name)
        run = runner.read_json(exp_dir / "run.json") if (exp_dir / "run.json").is_file() else {}
        repair_report = v35_service._read_json(exp_dir / "repair" / "repair_report.json")
        if repair_report is None and isinstance(run.get("repair"), dict):
            repair_report = {"summary_only": True, "summary": run["repair"]}
        output_diag = v35_service._read_json(exp_dir / "output_diagnostics.json")
        metrics = v35_service.collect_experiment_v35_metrics(
            exp_dir, focus_files=run.get("focus_files"), project_dir=run.get("project_dir"))
        return bridge._sanitize_for_api({
            "ok": True, "experiment": exp_dir.name, "experiment_dir": str(exp_dir),
            "run": {k: run.get(k) for k in ("model", "model_mode", "model_selection", "focus_files",
                                            "context_files", "variant", "design_id", "requirements_mode",
                                            "repair", "v35_repair_enabled", "v35_deterministic_repair",
                                            "v35_model_repair_rounds", "aup_model_source", "aup_model_id",
                                            "aup_thinking_mode", "status", "display_name", "project_dir")},
            "repair_report": repair_report,
            "origin_vs_repaired": {
                "original_reply": (repair_report or {}).get("original", {}).get("reply") if isinstance(repair_report, dict) else None,
                "original_files": (repair_report or {}).get("original", {}).get("files") if isinstance(repair_report, dict) else None,
                "extracted": (repair_report or {}).get("extracted") if isinstance(repair_report, dict) else None,
                "rounds": (repair_report or {}).get("rounds") if isinstance(repair_report, dict) else None,
                "final": (repair_report or {}).get("final") if isinstance(repair_report, dict) else None,
                "original_pass_rate": (repair_report or {}).get("original_pass_rate") if isinstance(repair_report, dict) else metrics.get("original_pass_rate"),
                "repaired_pass_rate": (repair_report or {}).get("repaired_pass_rate") if isinstance(repair_report, dict) else metrics.get("repaired_pass_rate"),
                "not_counted_as_original_success": True,
            },
            "output_diagnostics": output_diag,
            "metrics": metrics,
        })
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return _bad_request(v35_service._safe_text(exc, 400))


# Serve built Vue 3 SPA when frontend/dist exists
if FRONTEND_DIST.is_dir():
    # Ship the same offline handbook with the website and the unpacked package.
    guide_dir = Path(__file__).resolve().parents[3] / "guide"
    if (guide_dir / "index.html").is_file() and guide_dir.resolve() == guide_dir:
        app.mount("/guide", StaticFiles(directory=str(guide_dir), html=True), name="guide")
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = (FRONTEND_DIST / full_path).resolve()
        if full_path and FRONTEND_DIST.resolve() in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        index_html = FRONTEND_DIST / "index.html"
        if index_html.is_file():
            return HTMLResponse(index_html.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Frontend not built yet. Run npm run build in frontend/.</h1>", status_code=503)
