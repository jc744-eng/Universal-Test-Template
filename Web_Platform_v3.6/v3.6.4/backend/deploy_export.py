"""Purely local notebook generation. No remote calls or credentials."""
import base64
import hashlib
import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from .deploy_spec import Denied, need, validate_choice

router = APIRouter()
HERE = Path(__file__).resolve().parent


def build(settings, *, job=None):
    from .deploy_job import local_origin
    from .deploy_hash import ENGINE, LAUNCHER
    need(type(settings) is dict and set(settings) in ({"origin","choice"},{"origin","choice","project"}))
    extra, meta = {}, {}
    if "project" in settings:
        from .own_project import inspect_project, encode
        obj = settings["project"]
        info = inspect_project(obj)
        extra = dict(project_sha256=info["sha256"], target=obj["target"], function=obj["function"])
        meta = dict(utt_project=base64.b64encode(encode(obj)).decode("ascii"))
    choice = validate_choice(settings["choice"])
    need(choice.get("device_mode", "gpu") == "gpu",
         "当前三实践执行包（three.py）仅支持独占单卡 GPU；CPU 规格仅用于目录发现与容量预检。")
    origin = "" if settings["origin"] == "" else local_origin(settings["origin"])
    archive = (HERE.parent/"deployment/engine.zip").read_bytes()
    source = (HERE/"deploy_notebook.py").read_bytes()
    need(hashlib.sha256(archive).hexdigest() == ENGINE and hashlib.sha256(source).hexdigest() == LAUNCHER,
         "运行包或启动脚本已变化，请核对冻结包")
    intro = ("# AUP 工作区 · 选模与三实践\n\n"
             f"选定 **{choice['repo']}** · {choice['ref']} · {choice['dtype']}。"
             + ("仅用站点允许的私人回环转发。请在配对网站确认最终模型。" if origin else
                "无需端口转发。请在下方核对解析后的版本并确认。") +
             "\n\n仅用于本人已开启的独占 Linux 单卡工作区。保留文件名，执行下方单元。"
             "预检会联网，下载权重和实验另需确认。仅运行随包教学项目，模型选择输入，模板生成断言。"
             "**成功、失败或中止均须立即到官网停机核账。** 记录含内部路径，请勿公开。")
    if extra:
        intro = intro.replace("仅运行随包教学项目，模型选择输入，模板生成断言。",
                              f"将执行本人可信源码 {extra['target']} 中的 {extra['function']}。模型生成参数和预期值。文件含源码和需求，仅限个人独占工作区。")
    if job:
        need(extra and not origin)
        extra["job"] = job
    code = f"PACKAGE = {ENGINE!r}\nSETTINGS = {dict(choice=choice, origin=origin, **extra)!r}\n" + source.decode("utf8")
    return dict(nbformat=4, nbformat_minor=5,
                metadata=dict(kernelspec=dict(name="python3", language="python", display_name="Python 3"),
                              utt_bundle=base64.b64encode(archive).decode("ascii"), **meta),
                cells=[dict(cell_type="markdown", id="utt-intro", metadata={}, source=intro.splitlines(True)),
                       dict(cell_type="code", id="utt-entry", metadata={}, source=code.splitlines(True),
                            execution_count=None, outputs=[])])


@router.get("/api/deploy/examples")
def examples():
    from .deploy_hash import EXAMPLES
    from .deploy_memory import reference
    from utt.large_model_catalog import list_models
    estimates = {m["repository_id"]: reference(m) for m in list_models()}
    return [dict(item, estimated_bytes=estimates.get(item["repo"])) for item in EXAMPLES]


@router.post("/api/deploy/notebook")
async def export_notebook(request: Request):
    try:
        from .deploy_spec import unique
        need(request.headers.get("content-type") == "application/json")
        data = bytearray()
        async for part in request.stream():
            need(len(data)+len(part) <= 81920)
            data.extend(part)
        settings = json.loads(data, object_pairs_hook=unique)
        if isinstance(settings,dict) and "project" in settings:
            from .app import _local_desktop
            need(_local_desktop(request) and request.headers.get("origin")==f"{request.url.scheme}://{request.headers.get('host')}"
                 and request.headers.get("sec-fetch-site","same-origin")=="same-origin", "仅限本机同源页面")
        doc = build(settings)
    except Denied as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(400, "配置无效或启动包不完整") from None
    return Response(json.dumps(doc, ensure_ascii=False), media_type="application/x-ipynb+json",
                    headers={"Cache-Control":"no-store", "Content-Disposition":'attachment; filename="UTT-Deploy.ipynb"'})
