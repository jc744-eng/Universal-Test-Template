"""Single-process, expiring offline quotes, independent of all paid entry points."""
from copy import deepcopy
import json
import secrets
import threading
import time
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import cloud_accounts, cloud_runtime, resource_preview
from .compute import Rejected, confirm_simulation, name, require

_lock=threading.Lock()
_pending={}


def session():
    return cloud_runtime.revision(),cloud_accounts.scope()


def handle(data, now):
    with _lock:
        owner=session()
        for key,(_,plan,stored_owner) in list(_pending.items()):
            if plan["expires"]<=now or owner!=stored_owner:
                del _pending[key]
        if type(data) is dict and set(data)=={"ticket"}:
            ticket=name(data["ticket"],"报价凭证")
            item=_pending.pop(ticket,None)
            require(item is not None,"模拟报价已使用、过期或账号已变更。")
            adapter,plan,_=item
            return confirm_simulation(adapter,plan,now)
        adapter,plan=resource_preview.run(data,now)
        if "request" in plan:
            require(len(_pending)<256,"待确认报价过多，请在过期后重试。")
            ticket=secrets.token_urlsafe(24)
            _pending[ticket]=(adapter,deepcopy(plan),owner)
            return {**plan,"ticket":ticket}
        return plan


async def simulate(request: Request, local):
    if not local:
        raise HTTPException(403,"仅限本机离线模拟。")
    headers={"Cache-Control":"no-store"}
    if request.method=="GET":
        return JSONResponse({"platforms":resource_preview.platforms(),"simulated":True},headers=headers)
    if (request.headers.get("origin")!=f"{request.url.scheme}://{request.headers.get('host')}"
            or request.headers.get("sec-fetch-site","same-origin")!="same-origin"
            or request.headers.get("content-type","").split(";")[0].strip()!="application/json"):
        raise HTTPException(403,"仅限本机同源网页。")
    try:
        raw=await request.body()
        require(len(raw)<=8192,"请求过长。")
        data=json.loads(raw,object_pairs_hook=resource_preview.unique)
        with cloud_runtime.request_slot() as admitted:
            require(admitted,"账号切换中，请刷新。")
            return JSONResponse(handle(data,int(time.time())),headers=headers)
    except Rejected as exc:
        raise HTTPException(409,str(exc)) from None
    except (KeyError,TypeError,ValueError,StopIteration,RecursionError,OverflowError):
        raise HTTPException(400,"请求或模拟响应格式无效。") from None
