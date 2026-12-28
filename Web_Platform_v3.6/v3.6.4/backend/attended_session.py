"""Persistent single-GPU inference session over a normal user's AUP JupyterLab browser window.

Design guarantees:
- Normal-user permissions only: uses standard Jupyter Server `/api/kernels` + WebSocket
  `/api/kernels/<id>/channels` strictly inside the already-authenticated Playwright page.
  Never extracts browser cookies or Hub tokens to backend memory or disk.
- Fail-closed hardware & VRAM preflight before downloading any model weights:
  measures live GPU total/free VRAM, Host RAM, disk space, exact safetensors bytes,
  KV/overhead/reserve budget, and estimated remaining VRAM.
- Downloads public safetensors with exact byte-length + SHA-256 verification and loads the
  model ONCE (`load_count = 1`, `local_files_only=True`, `trust_remote_code=False`).
- Exposes `AttendedSessionAupBackend`, implementing `utt.model_providers.CloudBatchBackend`
  so Practice 1, Practice 2, and Practice 3 execute directly on ANY local project (Python,
  Java, etc.) using the full Universal Test Template pipeline.
"""
from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .attended_cache import CACHE_SOURCE
from .deploy_spec import DEFAULT_HUB_BASE, Denied, need, validate_hub_base

# Self-contained worker executed inside the user's own AUP JupyterLab Python 3 kernel.
REMOTE_WORKER_SOURCE = r'''
import gc, hashlib, ipaddress, json, os, re, shutil, stat, tempfile, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_MIB = 1024 ** 2
_GIB = 1024 ** 3
_REQUIRED = {"config.json", "tokenizer_config.json", "tokenizer.json"}
_OPTIONAL = {"merges.txt", "vocab.json", "generation_config.json"}
_INDEX = "model.safetensors.index.json"
_SINGLE = "model.safetensors"
_SHARD = re.compile(r"model-(\d{5})-of-(\d{5})\.safetensors", re.ASCII)

_UTT_STATE = globals().setdefault("_UTT_CLOUD_SESSION_STATE", {
    "prepared": None,
    "loaded": None,
    "work_dir": None,
})


def _req(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def _is_ip(host):
    try:
        ipaddress.ip_address(str(host or "").strip("[]"))
        return True
    except ValueError:
        return False


def _host_ok(host, hub_base):
    if hub_base:
        target = (urlsplit(hub_base).hostname or "").lower()
        if not target:
            return False
        if _is_ip(target):
            return host == target
        return host == target or host.endswith("." + target)
    return host == "huggingface.co" or host.endswith((".hf.co", ".huggingface.co"))


def _public_read(url, consume, hub_base=None):
    import requests
    with requests.Session() as http:
        http.trust_env = False
        for _ in range(6):
            p = urlsplit(url)
            try:
                req_port = p.port
            except ValueError:
                _req(False, "模型仓库重定向端口无效")
            h = (p.hostname or "").lower()
            hub_port = urlsplit(hub_base).port if hub_base else None
            allowed_ports = (hub_port,) if hub_port not in (None, 443) else (None, 443)
            _req(p.scheme == "https" and p.username is None and p.password is None
                 and "@" not in p.netloc and req_port != 0 and req_port in allowed_ports
                 and "\\" not in url and _host_ok(h, hub_base), "模型仓库重定向地址不在白名单内")
            http.cookies.clear()
            with http.get(url, allow_redirects=False, stream=True, timeout=(15, 60),
                          headers={"Accept-Encoding": "identity"}) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    url = urljoin(url, resp.headers["location"])
                    continue
                _req(resp.status_code == 200, f"模型仓库返回 HTTP {resp.status_code}")
                return consume(resp.raw)
        raise RuntimeError("模型仓库重定向次数过多")


def _fetch_bytes(url, cap, hub_base=None):
    raw = _public_read(url, lambda s: s.read(cap + 1), hub_base=hub_base)
    _req(0 < len(raw) <= cap, "模型元数据尺寸异常")
    return raw


def _read_host_ram():
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="ascii", errors="ignore") as fp:
            for line in fp:
                m = re.match(r"^(MemTotal|MemAvailable|MemFree):\s+(\d+)\s+kB", line)
                if m:
                    info[m.group(1)] = int(m.group(2)) * 1024
        total = info.get("MemTotal")
        free = info.get("MemAvailable", info.get("MemFree"))
        if total and free is not None:
            return free, total
    except OSError:
        pass
    return None, None


def _probe_gpu(dtype):
    import torch
    _req(torch.cuda.is_available() and torch.cuda.device_count() >= 1, "当前工作区未检测到可用 GPU")
    if dtype == "bfloat16":
        _req(torch.cuda.is_bf16_supported(), "当前 GPU 不支持 BF16，请改选 FP16")
    dev = torch.device("cuda:0")
    props = torch.cuda.get_device_properties(dev)
    free, total = torch.cuda.mem_get_info(dev)
    ram_free, ram_total = _read_host_ram()
    work_probe = _UTT_STATE.get("work_dir") or tempfile.gettempdir()
    disk_free = shutil.disk_usage(work_probe).free
    return {
        "device": props.name,
        "vram_total": int(total),
        "vram_free": int(free),
        "host_ram_total": int(ram_total) if ram_total is not None else None,
        "host_ram_free": int(ram_free) if ram_free is not None else None,
        "disk_free": int(disk_free),
        "torch_version": str(torch.__version__),
    }


def _estimate_memory(weights_bytes, cfg, dtype, context_tokens=8192):
    elem = 2 if dtype in ("bfloat16", "float16") else 4
    layers = int(cfg.get("num_hidden_layers") or 24)
    hidden = int(cfg.get("hidden_size") or 2048)
    heads = int(cfg.get("num_attention_heads") or 16)
    kv_heads = int(cfg.get("num_key_value_heads") or heads)
    head_dim = int(cfg.get("head_dim") or max(1, hidden // max(1, heads)))
    ctx = min(int(cfg.get("max_position_embeddings") or 8192), int(context_tokens))
    kv_bytes = int(2 * layers * kv_heads * head_dim * ctx * elem)
    overhead_bytes = int(max(512 * _MIB, int(weights_bytes * 0.15)))
    reserve_bytes = int(1 * _GIB)
    required = int(weights_bytes + kv_bytes + overhead_bytes + reserve_bytes)
    return {
        "weights_bytes": int(weights_bytes),
        "kv_bytes": kv_bytes,
        "overhead_bytes": overhead_bytes,
        "reserve_bytes": reserve_bytes,
        "required_vram": required,
        "context_limit": int(cfg.get("max_position_embeddings") or 8192),
    }


def _progress(phase,done=0,total=0,index=0,count=0,name=""):
    marker=globals().get("_utt_progress_marker")
    if marker:
        print(marker+json.dumps([phase,done,total,index,count,name],separators=(",",":")),flush=True)


def _verify_stream(src, item, out=None, progress=None):
    last=time.monotonic()
    h = hashlib.sha256()
    left = int(item["bytes"])
    while True:
        part = src.read(min(_MIB, left + 1))
        if not part:
            break
        left -= len(part)
        _req(left >= 0, "下载文件长度超出清单声明")
        h.update(part)
        if out is not None:
            out.write(part)
        if progress and time.monotonic()-last>=0.45 and left:
            phase,base,total,index,count,name=progress
            _progress(phase,base+item["bytes"]-left,total,index,count,name)
            last=time.monotonic()
    _req(left == 0 and h.hexdigest() == item["sha256"], "模型文件摘要不符，请核对版本并重新预检")
    if progress:
        phase,base,total,index,count,name=progress
        _progress(phase,base+item["bytes"],total,index,count,name)


def utt_prepare(repo, ref, dtype="bfloat16", hub_base=""):
    repo = str(repo or "").strip()
    ref = str(ref or "main").strip()
    dtype = str(dtype or "bfloat16").strip().lower()
    _req(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}", repo) and ".." not in repo,
         "模型 ID 格式无效，请填写 组织/模型")
    _req(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}", ref) and ".." not in ref, "版本或提交号无效")
    _req(dtype in ("bfloat16", "float16"), "单卡 GPU 精度须为 bfloat16 或 float16")
    hub = str(hub_base or "").strip().rstrip("/") or "https://huggingface.co"
    custom_hub = hub if hub != "https://huggingface.co" else None
    _req(all(_valid_component(x) for x in repo.split("/")), "模型 ID 含不受支持的名称")
    _req(not _UTT_STATE.get("loaded"), "请先卸载模型")
    _UTT_STATE["prepared"]=None
    _progress("resources")
    hw = _probe_gpu(dtype)
    _progress("manifest")
    meta = json.loads(_fetch_bytes(f"{hub}/api/models/{repo}/revision/{ref}?blobs=true", 4 * _MIB, hub_base=custom_hub))
    _req(meta.get("id") == repo and meta.get("private") is False and meta.get("gated") is False and not meta.get("disabled"),
         "仅支持公开、无需申请的公共模型仓库")
    commit = str(meta.get("sha") or "")
    _req(re.fullmatch(r"[0-9a-f]{40}", commit), "无法核实不可变提交号")
    _req(not _PIN.fullmatch(ref) or ref==commit, "模型仓库返回的提交与所选版本不符")
    license_id = str((meta.get("cardData") or {}).get("license") or "unknown")
    files = {}
    cfg_obj = {}
    index_obj = None
    total_meta = 0
    for row in meta.get("siblings") or []:
        name = row.get("rfilename")
        if name not in (_REQUIRED | _OPTIONAL | {_INDEX, _SINGLE}) and not _SHARD.fullmatch(str(name or "")):
            continue
        size = row.get("size")
        blob = row.get("blobId")
        _req(name not in files and type(size) is int and 0 < size < 2**48 and re.fullmatch(r"[0-9a-f]{40}", str(blob or "")),
             f"模型清单条目异常：{name}")
        lfs = row.get("lfs") or {}
        digest = lfs.get("sha256")
        if lfs:
            _req(type(lfs.get("size")) is int and lfs["size"] == size and re.fullmatch(r"[0-9a-f]{64}", str(digest or "")),
                 f"LFS 摘要异常：{name}")
        if name.endswith(".safetensors"):
            _req(bool(digest), f"权重文件缺少 SHA-256：{name}")
        else:
            total_meta += size
            _req(total_meta <= 64 * _MIB, "配置与分词器文件过大")
            _progress("metadata",0,0,0,0,name)
            source=_matching_file({"repo":repo,"commit":commit},name,{"bytes":size,"blob":blob,"sha256":digest})
            if source:
                with _source_file(source) as src:
                    raw=src.read(size+1)
            else:
                raw = _fetch_bytes(f"{hub}/{repo}/resolve/{commit}/{name}", size, hub_base=custom_hub)
            actual = hashlib.sha256(raw).hexdigest()
            _req(len(raw) == size and (actual == digest if lfs else
                 hashlib.sha1(f"blob {size}\0".encode() + raw).hexdigest() == blob), f"元数据文件校验失败：{name}")
            digest = actual
            if name == _INDEX:
                index_obj = json.loads(raw)
            elif name == "config.json":
                cfg_obj = json.loads(raw)
                _req(not cfg_obj.get("auto_map") and not cfg_obj.get("quantization_config"),
                     "暂不加载含自定义代码（auto_map）或量化配置的仓库")
            elif name == "tokenizer_config.json":
                tok_cfg = json.loads(raw)
                _req(not tok_cfg.get("auto_map"), "暂不加载含自定义分词器代码的仓库")
        files[name] = {"bytes": size, "blob": blob, "sha256": digest}
    _req(_REQUIRED <= set(files), "仓库缺少 config.json / tokenizer_config.json / tokenizer.json")
    weight_names = set(files) - _REQUIRED - _OPTIONAL
    if weight_names != {_SINGLE}:
        shards = weight_names - {_INDEX}
        _req(_INDEX in weight_names and 1 <= len(shards) <= 256 and isinstance(index_obj, dict),
             "需要完整的标准 safetensors 权重文件")
        wmap = index_obj.get("weight_map") if isinstance(index_obj, dict) else None
        _req(isinstance(wmap, dict) and set(wmap.values()) == shards, "分片索引与实际 safetensors 文件不一致")
    weights_bytes = sum(int(x["bytes"]) for x in files.values())
    mem = _estimate_memory(weights_bytes, cfg_obj, dtype)
    rem_vram = hw["vram_free"] - mem["required_vram"]
    fits_vram = rem_vram >= 0
    fits_ram = hw["host_ram_free"] is None or hw["host_ram_free"] >= weights_bytes + 512 * _MIB
    fits_disk = hw["disk_free"] >= weights_bytes + 128 * _MIB
    manifest = {
        "repo": repo, "ref": ref, "commit": commit, "license": license_id, "dtype": dtype,
        "hub_base": custom_hub, "files": files, "device": hw["device"],
        "context_limit": mem["context_limit"],
    }
    _progress("match")
    hits, presence=_presence(manifest)
    extra=presence["retain_bytes"]
    shared=(os.stat(tempfile.gettempdir()).st_dev==os.stat(Path.home()).st_dev)
    keep_fits=(shutil.disk_usage(Path.home()).free>=extra+128*_MIB and
               hw["disk_free"]>=weights_bytes+(extra if shared else 0)+128*_MIB)
    raw_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(raw_manifest).hexdigest()
    _UTT_STATE["prepared"] = {
        "manifest": manifest, "digest": digest, "hits": hits, "hw": hw, "mem": mem,
        "fits_vram": fits_vram, "fits_ram": fits_ram, "fits_disk": fits_disk,
    }
    return {
        "ok": True,
        "state": "prepared", "fits_retention": keep_fits, **presence,
        "repo": repo, "ref": ref, "commit": commit, "license": license_id, "dtype": dtype,
        "digest": digest,
        "file_count": len(files),
        "device": hw["device"],
        "vram_total": hw["vram_total"],
        "vram_free": hw["vram_free"],
        "weights_bytes": mem["weights_bytes"],
        "kv_bytes": mem["kv_bytes"],
        "overhead_bytes": mem["overhead_bytes"],
        "reserve_bytes": mem["reserve_bytes"],
        "required_vram": mem["required_vram"],
        "estimated_remaining_vram": rem_vram,
        "host_ram_total": hw["host_ram_total"],
        "host_ram_free": hw["host_ram_free"],
        "disk_free": hw["disk_free"],
        "context_limit": mem["context_limit"],
        "fits_vram": fits_vram,
        "fits_ram": fits_ram,
        "fits_disk": fits_disk,
        "can_load": bool(fits_vram and fits_ram and fits_disk),
        "simulated": False,
    }


def utt_unload():
    loaded = _UTT_STATE.get("loaded")
    _UTT_STATE["loaded"] = None
    if loaded is not None:
        try:
            del loaded["model"]
            del loaded["tokenizer"]
        except Exception:
            pass
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    wd = _UTT_STATE.get("work_dir")
    _UTT_STATE["work_dir"] = None
    if wd and os.path.isdir(wd):
        shutil.rmtree(wd, ignore_errors=True)
    return {"ok": True, "state": "unloaded"}


# The scoped cache and catalog helpers are appended below in CACHE_SOURCE.


def utt_cache(action, ticket):
    _req(not _UTT_STATE.get("loaded") and _UTT_STATE.get("prepared"), "请卸载并预检目标模型")
    p=_UTT_STATE["prepared"]
    m=p["manifest"]
    with _cache_slot(m) as fd:
        found=_slot_scan(fd,m)
        if action=="preview":
            token=os.urandom(20).hex()
            _UTT_STATE["deletion"]=(token,p["digest"],time.monotonic(),found)
            return dict(ok=True,ticket=token,count=len(found),size=sum(x[2] for x in found.values()))
        plan=_UTT_STATE.pop("deletion",None)
        _req(action=="delete" and plan and plan[0]==ticket and plan[1]==p["digest"] and time.monotonic()-plan[2]<60 and plan[3]==found,"计划过期或内容已变更")
        for name in found:
            os.unlink(name,dir_fd=fd)
        return dict(ok=True,removed=len(found))


def _materialize(m, prep, wd, snap_dir, keep_cache):
    hub=(m.get("hub_base") or "https://huggingface.co").rstrip("/")
    custom_hub=m.get("hub_base")
    hits, info = _presence(m)
    # Missing previously recognized files must not silently turn a reuse into a download.
    _req(all(hits.get(name)==src for name,src in prep["hits"].items()),
         "云端缓存已变化，未重新下载，请重新预检")
    total=prep["mem"]["weights_bytes"]
    extra=info["retain_bytes"] if keep_cache else 0
    shared=(os.stat(wd).st_dev==os.stat(Path.home()).st_dev)
    _req(shutil.disk_usage(wd).free>=total+(extra if shared else 0)+128*_MIB,"工作区临时空间不足")
    if keep_cache and extra:
        _req(shutil.disk_usage(Path.home()).free>=extra+128*_MIB,"工作区缓存空间不足")
        with _cache_slot(m) as fd:
            _slot_scan(fd,m)
    completed=0
    for index,(name,item) in enumerate(m["files"].items(),1):
        source = hits.get(name)
        target = snap_dir/name
        progress=("reuse" if source else "download",completed,total,index,len(m["files"]),name)
        _progress(*progress)
        with target.open("xb") as out:
            if source is not None:
                with _source_file(source) as src:
                    _verify_stream(src,item,out,progress)
            else:
                _public_read(f"{hub}/{m['repo']}/resolve/{m['commit']}/{name}",
                             lambda stream: _verify_stream(stream,item,out,progress),hub_base=custom_hub)
        completed+=item["bytes"]
        target.chmod(0o400)
    if keep_cache and extra:
        _store_cache(m,snap_dir)
    return len(hits),len(m["files"])-len(hits)


def utt_load(expected_commit, expected_digest, keep_cache=False):
    prep=_UTT_STATE.get("prepared")
    _req(isinstance(prep, dict), "尚未执行显存与模型预检")
    m=prep["manifest"]
    _req(m["commit"]==expected_commit and prep["digest"]==expected_digest,"预检摘要已变化，请重新预检")
    _req(_UTT_STATE.get("loaded") is None,"模型已经就绪，请先卸载后再更换")
    _req(prep["fits_vram"], "空闲显存不足以加载该模型，已阻止下载")
    _req(prep["fits_ram"], "宿主机可用内存不足，已阻止下载")
    _req(prep["fits_disk"], "工作区可用磁盘空间不足，已阻止下载")
    _progress("resources")
    hw_before=_probe_gpu(m["dtype"])
    _req(hw_before["device"]==m["device"],"GPU 设备已变化，请重新预检")
    _req(hw_before["vram_free"]>=prep["mem"]["required_vram"],"当前空闲显存已不足，已阻止下载")
    _req(hw_before["host_ram_free"] is None or hw_before["host_ram_free"]>=prep["mem"]["weights_bytes"]+512*_MIB,
         "当前宿主机内存不足，请重新预检")
    wd=tempfile.mkdtemp(prefix="utt-session-")
    os.chmod(wd,0o700)
    _UTT_STATE["work_dir"]=wd
    snap_dir=Path(wd)/"snapshot"
    snap_dir.mkdir(mode=0o700)
    try:
        reused,downloaded=_materialize(m,prep,wd,snap_dir,keep_cache)
        return _load_snapshot(prep,hw_before,wd,snap_dir,reused,downloaded,keep_cache)
    except BaseException:
        utt_unload()
        raise


def _load_snapshot(prep,hw_before,wd,snap_dir,reused_files,downloaded_files,keep_cache):
    m=prep["manifest"]
    _progress("tokenizer")
    os.environ.update(
        HF_HOME=str(Path(wd) / "hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DISABLE_TELEMETRY="1",
        TOKENIZERS_PARALLELISM="false", TRANSFORMERS_VERBOSITY="error",
    )
    import torch, transformers
    dev = torch.device("cuda:0")
    precision = {"bfloat16": torch.bfloat16, "float16": torch.float16}[m["dtype"]]
    tokenizer = transformers.AutoTokenizer.from_pretrained(str(snap_dir), local_files_only=True, trust_remote_code=False)
    _progress("weights")
    try:
        model = transformers.AutoModelForCausalLM.from_pretrained(
            str(snap_dir), use_safetensors=True, dtype=precision, local_files_only=True, trust_remote_code=False
        )
    except TypeError:
        model = transformers.AutoModelForCausalLM.from_pretrained(
            str(snap_dir), use_safetensors=True, torch_dtype=precision, local_files_only=True, trust_remote_code=False
        )
    _progress("gpu")
    model.to(dev).eval()
    _progress("verify")
    torch.cuda.synchronize()
    vram_free_after, vram_total = torch.cuda.mem_get_info(dev)
    vram_used = max(0, int(hw_before["vram_free"]) - int(vram_free_after))
    ram_free, ram_total = _read_host_ram()
    meta = {
        "repo": m["repo"], "ref": m["ref"], "commit": m["commit"], "license": m["license"],
        "dtype": m["dtype"], "digest": prep["digest"], "device": hw_before["device"],
        "vram_total": int(vram_total), "vram_free_before": int(hw_before["vram_free"]),
        "vram_free": int(vram_free_after), "vram_used": int(vram_used),
        "host_ram_total": int(ram_total) if ram_total is not None else hw_before["host_ram_total"],
        "host_ram_free": int(ram_free) if ram_free is not None else hw_before["host_ram_free"],
        "context_limit": int(m["context_limit"]),
        "load_count": 1, "request_count": 0,
        "retained": keep_cache, "reused_files": reused_files, "downloaded_files": downloaded_files,
        "simulated": False,
    }
    _UTT_STATE["loaded"] = {"model": model, "tokenizer": tokenizer, "dev": dev, "meta": meta}
    return {"ok": True, "state": "ready", **meta}


def utt_infer(prompt, max_tokens=2048, temperature=0.0, repetition_penalty=1.05):
    slot = _UTT_STATE.get("loaded")
    _req(isinstance(slot, dict) and slot.get("model") is not None, "云端模型尚未加载就绪")
    import torch
    tok = slot["tokenizer"]
    net = slot["model"]
    dev = slot["dev"]
    meta = slot["meta"]
    t0 = time.monotonic()
    messages = [{"role": "user", "content": str(prompt or "")}]
    if getattr(tok, "chat_template", None):
        rendered = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    else:
        rendered = str(prompt or "")
    inputs = tok(rendered, return_tensors="pt", add_special_tokens=False).to(dev)
    prompt_tokens = int(inputs["input_ids"].shape[1])
    ctx_limit = int(meta.get("context_limit") or 8192)
    req_max = int(max(1, min(int(max_tokens or 2048), 16384)))
    _req(prompt_tokens + 16 < ctx_limit, f"提示词 Token 数（{prompt_tokens}）超过模型上下文上限（{ctx_limit}）")
    effective_max = min(req_max, ctx_limit - prompt_tokens)
    temp = float(temperature or 0.0)
    rep_pen = float(repetition_penalty if repetition_penalty is not None else 1.05)
    gen_kwargs = {
        "max_new_tokens": effective_max,
        "num_beams": 1,
        "num_return_sequences": 1,
        "return_dict_in_generate": False,
    }
    if 1.0 < rep_pen <= 2.0:
        gen_kwargs["repetition_penalty"] = rep_pen
    if temp > 0.0:
        gen_kwargs.update(do_sample=True, temperature=temp, top_p=0.95)
    else:
        gen_kwargs.update(do_sample=False)
    with torch.inference_mode():
        out = net.generate(**inputs, **gen_kwargs)
    torch.cuda.synchronize()
    values = out[0, prompt_tokens:].tolist()
    answer = tok.decode(values, skip_special_tokens=True).strip()
    eos = getattr(net.generation_config, "eos_token_id", None)
    eos_set = set(eos) if isinstance(eos, (list, tuple)) else ({eos} if eos is not None else set())
    ended = bool(values and values[-1] in eos_set)
    finish_reason = "length" if (len(values) >= effective_max and not ended) else "stop"
    vram_free, vram_total = torch.cuda.mem_get_info(dev)
    meta["vram_free"] = int(vram_free)
    meta["request_count"] = int(meta.get("request_count") or 0) + 1
    elapsed = round(time.monotonic() - t0, 3)
    return {
        "ok": True,
        "text": answer,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": len(values),
        "total_tokens": prompt_tokens + len(values),
        "finish_reason": finish_reason,
        "truncated": finish_reason == "length",
        "elapsed_seconds": elapsed,
        "device": meta["device"],
        "vram_total": int(vram_total),
        "vram_free": int(vram_free),
        "vram_used": int(meta["vram_used"]),
        "host_ram_total": meta["host_ram_total"],
        "host_ram_free": meta["host_ram_free"],
        "repo": meta["repo"],
        "commit": meta["commit"],
        "license": meta["license"],
        "dtype": meta["dtype"],
        "load_count": int(meta["load_count"]),
        "request_count": int(meta["request_count"]),
        "simulated": False,
    }
'''


REMOTE_WORKER_SOURCE += "\n" + CACHE_SOURCE


def _lab_base_path(page_url: str) -> str:
    path = urlsplit(page_url).path
    match = re.fullmatch(r"(/user/[^/]+(?:/[^/]+)?)/lab(?:/.*)?", path)
    if match:
        return match.group(1)
    raise Denied("请在专用窗口中保持本人 JupyterLab 页面打开")


def _lab_api_ready(page) -> str | None:
    """Check the signed-in server, without starting a kernel or returning its configuration."""
    return page.evaluate(
        r"""async ({base}) => {
            const token = document.cookie.match(/(?:^|;\s*)_xsrf=([^;]+)/);
            const headers = {Accept:'application/json'};
            if (token) headers['X-XSRFToken'] = decodeURIComponent(token[1]);
            for (const path of ['status', 'kernelspecs']) {
                const abort = new AbortController();
                const timer = setTimeout(() => abort.abort(), 3500);
                try {
                    const r = await fetch(base + '/api/' + path, {
                        headers, credentials: 'same-origin', cache: 'no-store',
                        redirect: 'error', mode: 'same-origin', signal: abort.signal
                    });
                    if (!r.ok || !/^application\/json\b/i.test(r.headers.get('content-type') || '')) continue;
                    const data = await r.json();
                    if (path === 'status' && Number.isInteger(data?.kernels) && data.kernels >= 0) return path;
                    if (path === 'kernelspecs' && typeof data?.default === 'string' &&
                        data.default && Object.prototype.hasOwnProperty.call(data.kernelspecs, data.default)) return path;
                } catch {} finally { clearTimeout(timer); }
            }
            return null;
        }""",
        {"base": _lab_base_path(page.url)},
    )


def _lab_ready(window, page, via="kernel"):
    st = getattr(window, "boot_state", None)
    if isinstance(st, dict) and st.get("active"):
        st.update(phase="ready", lab_ready=True, page=page, ready_via=via,
                  message="GPU 工作区已就绪，可刷新显存或预检模型。")


def _js_ensure_kernel(page, lab_base: str) -> str:
    """Start one Python 3 kernel using Jupyter Server REST API inside the browser's own authenticated context."""
    result = page.evaluate(
        """async ({ labBase }) => {
            const m = document.cookie.match(/(?:^|;\\s*)_xsrf=([^;]+)/);
            const xsrf = m ? decodeURIComponent(m[1]) : '';
            const headers = { 'Content-Type': 'application/json' };
            if (xsrf) headers['X-XSRFToken'] = xsrf;
            async function startKernel(name) {
                const body = name ? JSON.stringify({ name }) : JSON.stringify({});
                return await fetch(labBase + '/api/kernels', {
                    method: 'POST', credentials: 'same-origin', headers, body,
                });
            }
            let resp = await startKernel('python3');
            if (!resp.ok) {
                try {
                    const ks = await fetch(labBase + '/api/kernelspecs', { credentials: 'same-origin' });
                    if (ks.ok) {
                        const info = await ks.json();
                        const defName = (info && info.default) || Object.keys((info && info.kernelspecs) || {})[0] || '';
                        if (defName && defName !== 'python3') {
                            resp = await startKernel(defName);
                        }
                    }
                } catch {}
            }
            if (!resp.ok) {
                return { ok: false, error: 'HTTP ' + resp.status };
            }
            const data = await resp.json();
            if (!data || !data.id) {
                return { ok: false, error: 'missing kernel id' };
            }
            return { ok: true, id: String(data.id) };
        }""",
        {"labBase": lab_base},
    )
    need(isinstance(result, dict) and result.get("ok") and result.get("id"),
         f"无法在 JupyterLab 启动推理内核（{(result or {}).get('error') or '未知错误'}），请确认工作区已就绪")
    return str(result["id"])


def _js_shutdown_kernel(page, lab_base: str, kernel_id: str) -> None:
    try:
        page.evaluate(
            """async ({ labBase, kernelId }) => {
                const m = document.cookie.match(/(?:^|;\\s*)_xsrf=([^;]+)/);
                const xsrf = m ? decodeURIComponent(m[1]) : '';
                const headers = {};
                if (xsrf) headers['X-XSRFToken'] = xsrf;
                await fetch(labBase + '/api/kernels/' + encodeURIComponent(kernelId), {
                    method: 'DELETE',
                    credentials: 'same-origin',
                    headers,
                });
            }""",
            {"labBase": lab_base, "kernelId": kernel_id},
        )
    except Exception:
        pass


def _js_exec_kernel(page, lab_base: str, kernel_id: str, code: str, *, timeout_ms: int = 120000,
                    progress=None) -> dict[str, Any]:
    """Execute Python code over standard Jupyter Kernel WebSocket inside the authenticated page."""
    nonce = secrets.token_hex(12)
    marker = f"UTT_RPC_{nonce} "
    progress_tag = f"UTT_STEP_{nonce} " if progress else ""
    wrapped = (
        "import json as _utt_json, traceback as _utt_tb\n"
        f"_utt_progress_marker={progress_tag!r}\n"
        "try:\n"
        + "\n".join("    " + line for line in code.splitlines())
        + "\n"
        f"    print({marker!r} + _utt_json.dumps(_utt_ret, ensure_ascii=False), flush=True)\n"
        "except Exception as _utt_exc:\n"
        "    _utt_msg = str(_utt_exc) if type(_utt_exc) in (RuntimeError, ValueError) else ''\n"
        "    if not _utt_msg or len(_utt_msg)>220 or any(x in _utt_msg for x in ('http:', 'https:', '/home/', '/tmp/', 'hf_', 'token=', 'Traceback')):\n"
        "        _utt_msg = '工作区操作失败（'+type(_utt_exc).__name__+'），请核对版本、存储权限、可用空间和网络。'\n"
        f"    print({marker!r} + _utt_json.dumps({{'ok': False, 'error': _utt_msg}}, ensure_ascii=False), flush=True)\n"
        "finally:\n"
        "    _utt_progress_marker=''\n"
    )
    def forward(msg):
        if msg.type == "debug" and msg.text.startswith(progress_tag):
            progress.update(msg.text[len(progress_tag):])

    def exchange():
        return page.evaluate(
        """async ({ labBase, kernelId, code, marker, progressTag, timeoutMs }) => {
            const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
            const wsUrl = proto + location.host + labBase + '/api/kernels/' + encodeURIComponent(kernelId) + '/channels';
            const msgId = 'utt_' + Math.random().toString(16).slice(2) + '_' + Date.now().toString(16);
            const sessionId = 'utt_sess_' + Math.random().toString(16).slice(2);
            return await new Promise((resolve) => {
                let settled = false;
                let stdoutBuf = '';
                let pending = '';
                let errText = null;
                const extractPayload = () => {
                    let found = null;
                    for (const line of stdoutBuf.split(/\\r?\\n/)) {
                        if (line.startsWith(marker)) {
                            found = line.slice(marker.length);
                        }
                    }
                    return found;
                };
                const finish = (obj) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    try { ws.close(); } catch {}
                    resolve(obj);
                };
                const ws = new WebSocket(wsUrl);
                const timer = setTimeout(() => finish({ ok: false, error: '内核执行超时' }), timeoutMs);
                ws.onopen = () => {
                    const frame = {
                        header: {
                            msg_id: msgId, username: 'utt', session: sessionId,
                            msg_type: 'execute_request', version: '5.3',
                        },
                        parent_header: {}, metadata: {},
                        content: {
                            code, silent: false, store_history: false,
                            user_expressions: {}, allow_stdin: false, stop_on_error: true,
                        },
                        channel: 'shell',
                    };
                    ws.send(JSON.stringify(frame));
                };
                ws.onerror = () => finish({ ok: false, error: 'JupyterLab 内核通道连接失败' });
                ws.onclose = () => {
                    if (!settled) {
                        const payloadLine = extractPayload();
                        if (payloadLine !== null) finish({ ok: true, line: payloadLine });
                        else finish({ ok: false, error: errText || 'JupyterLab 内核通道提前关闭' });
                    }
                };
                ws.onmessage = (ev) => {
                    let msg;
                    try { msg = JSON.parse(ev.data); } catch { return; }
                    if (!msg || msg.parent_header?.msg_id !== msgId) return;
                    if (msg.msg_type === 'stream' && msg.content && msg.content.name === 'stdout') {
                        const text = String(msg.content.text || '');
                        stdoutBuf += text;
                        if (progressTag) {
                            const lines = (pending+text).split(/\\r?\\n/);
                            pending = lines.pop().slice(-512);
                            for (const line of lines) {
                                if (line.startsWith(progressTag) && line.length<=260) console.debug(line);
                            }
                        }
                    } else if (msg.msg_type === 'error' && msg.content) {
                        errText = String(msg.content.evalue || msg.content.ename || '内核执行错误');
                    } else if (msg.msg_type === 'status' && msg.content && msg.content.execution_state === 'idle') {
                        const payloadLine = extractPayload();
                        if (payloadLine !== null) finish({ ok: true, line: payloadLine });
                        else finish({ ok: false, error: errText || '内核未返回结构化结果' });
                    }
                };
            });
        }""",
        {"labBase": lab_base, "kernelId": kernel_id, "code": wrapped, "marker": marker,
         "progressTag": progress_tag, "timeoutMs": int(timeout_ms)})

    if progress:
        page.on("console", forward)
    try:
        res = exchange()
    finally:
        if progress:
            page.remove_listener("console", forward)
    need(isinstance(res, dict) and res.get("ok") and isinstance(res.get("line"), str),
         f"云端工作区执行失败：{(res or {}).get('error') or '未知错误'}")
    try:
        parsed = json.loads(res["line"])
    except ValueError as exc:
        raise Denied("云端工作区返回数据无法解析") from exc
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        raise Denied(str((parsed or {}).get("error") or "云端推理工作区操作被拒绝"))
    return parsed


def _install_worker(page, lab_base: str, kernel_id: str) -> None:
    b64 = base64.b64encode(REMOTE_WORKER_SOURCE.encode("utf-8")).decode("ascii")
    code = (
        "import base64 as _b64\n"
        f"_src = _b64.b64decode({b64!r}).decode('utf-8')\n"
        "exec(compile(_src, '<utt_cloud_worker>', 'exec'), globals())\n"
        "_utt_ret = {'ok': True, 'installed': True}\n"
    )
    _js_exec_kernel(page, lab_base, kernel_id, code, timeout_ms=30000)


def call_memory(window):
    page=window.target_page()
    base=_lab_base_path(page.url)
    sess=window.infer_session or {}
    existing=sess.get("kernel_id")
    need(not existing or (page is sess.get("page") and base==sess.get("lab_base")), "工作区已改变")
    kernel=existing or _js_ensure_kernel(page,base)
    try:
        if not existing:
            _install_worker(page,base,kernel)
        reading=_js_exec_kernel(page,base,kernel,"_utt_ret = dict(ok=True, **_probe_gpu('float16'))",timeout_ms=30000)
        free,total=reading.get("vram_free"),reading.get("vram_total")
        need(type(free) is int and type(total) is int and 0<=free<=total and total>0,"设备读数无效")
        result=dict(vram_free=free,vram_total=total,device=str(reading.get("device",""))[:100],updated_at=time.time())
        _lab_ready(window, page)
        if existing:
            sess.update(result)
        return result
    finally:
        if not existing:
            _js_shutdown_kernel(page,base,kernel)


def _legacy_digest(repo, commit):
    return hashlib.sha256(json.dumps([repo,commit]).encode()).hexdigest()


def _model_row(row, known=None):
    need(isinstance(row, dict), "云端模型记录无效")
    origin=row.get("source")
    need(origin in ("workspace","legacy","hub","library"), "未识别的模型来源")
    fields={"key":r"[a-f0-9]{64}", "location":r"(?:[a-f0-9]{12})?",
            "commit":r"(?:[a-f0-9]{40})?",
            "repo":r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95})?"}
    for k,pattern in fields.items():
        need(type(row.get(k)) is str and re.fullmatch(pattern,row[k]), "云端模型标识无效")
    need((row["repo"] or origin=="legacy") and ".." not in row["repo"] and
         not re.search("hf_|sk-|AKIA|secret|password|token=",row["repo"],re.I), "模型标识无法安全显示")
    identity={}
    if origin=="legacy" and "legacy_id" in row:
        digest=row["legacy_id"]
        need(type(digest) is str and re.fullmatch(r"[a-f0-9]{64}",digest) and
             digest[:12]==row["location"] and bool(row["repo"])==bool(row["commit"]),
             "旧缓存编号无效，请刷新列表")
        if row["repo"]:
            need(digest==_legacy_digest(row["repo"],row["commit"]), "模型版本与旧缓存编号不符，请刷新列表")
        elif known and digest in known:
            repo,commit=known[digest]
            # Bound to this connection. Reapply all validations, even to earlier preflight data.
            return _model_row({**row,"repo":repo,"commit":commit})
        identity["legacy_id"]=digest
    need(type(row.get("count")) is int and 0 < row["count"] <= 272 and type(row.get("size")) is int
         and 0 < row["size"] < 2**53, "云端文件数量或大小无效")
    return {**{k:row[k] for k in (*fields,"source","count","size")},**identity,
            "owned":row.get("owned") is True,"layout_complete":row.get("layout_complete") is True}


def call_models(window, body=None):
    """Inspect just model roots in the currently connected lab. No GPU, inference or Hub requests."""
    page=window.target_page()
    base=_lab_base_path(page.url)
    sess=window.infer_session or {}
    existing=sess.get("kernel_id")
    need(not existing or (page is sess.get("page") and base==sess.get("lab_base")), "工作区已改变，请重新连接")
    selection=window.delete_selection
    window.delete_selection=None
    key=ticket=signature=""
    current=(page,base,(window.boot_state or {}).get("id"),getattr(window,"points_owner",None))
    if body is not None:
        key,ticket=body["model_key"],body["ticket"]
        need(type(key) is str and re.fullmatch("[0-9a-f]{64}",key) and type(ticket) is str and
             (not ticket or re.fullmatch("[0-9a-f]{40}",ticket)), "请选择当前云端列表中的模型")
        need(not sess.get("ready"), "请先卸载已加载的模型，再删除云端文件")
        if ticket:
            need(selection and secrets.compare_digest(ticket,selection[0]) and selection[1]==key and
                 selection[2]==current and time.monotonic()<selection[3], "删除确认已过期或工作区已改变，请重新核对")
            signature=selection[4]
    window.operation.stage("kernel")
    kernel=existing or _js_ensure_kernel(page,base)
    try:
        if not existing:
            _install_worker(page,base,kernel)
        if ticket:
            need(time.monotonic()<selection[3], "删除确认已过期，请重新核对")
        else:
            window.operation.stage("catalog")
        res=_js_exec_kernel(page,base,kernel,f"_utt_ret = utt_model_files({key!r},{signature!r})",timeout_ms=25000)
    finally:
        if not existing:
            _js_shutdown_kernel(page,base,kernel)
    known=getattr(window,"legacy_versions",None)
    if not key:
        rows=res.get("models")
        need(isinstance(rows,list) and len(rows)<=64 and type(res.get("skipped")) is int,"工作区模型列表无效")
        return dict(ok=True,models=[_model_row(r,known) for r in rows],limited=res.get("limited") is True,skipped=res["skipped"])
    if ticket:
        if existing:
            call_remote_unload(window)
        need(type(res.get("removed")) is int and res["removed"]>0,"未确认文件删除结果，请刷新")
        return dict(ok=True,removed=res["removed"])
    version=_model_row(res.get("version"),known)
    need(version["key"]==key and version["owned"] and type(res.get("signature")) is str and
         re.fullmatch("[a-f0-9]{64}",res["signature"]) and type(res.get("shared")) is int
         and 0<=res["shared"]<=version["count"] and type(res.get("size")) is int
         and 0<=res["size"]<=version["size"], "删除预览无效，请刷新模型列表")
    token=secrets.token_hex(20)
    window.delete_selection=(token,key,current,time.monotonic()+90,res["signature"])
    return dict(ok=True,ticket=token,version=version,shared=res["shared"],size=res["size"])


def call_cache(window,body):
    sess=window.infer_session or {}
    need(sess.get("state")=="prepared" and not sess.get("ready") and sess.get("digest")==body.get("digest") and
         sess.get("page") is window.target_page(),"请重新预检选定模型")
    ticket=body["ticket"]
    need(type(ticket) is str and (not ticket or re.fullmatch("[a-f0-9]{40}",ticket)))
    action="delete" if ticket else "preview"
    return _js_exec_kernel(sess["page"],sess["lab_base"],sess["kernel_id"],f"_utt_ret = utt_cache({action!r},{ticket!r})",timeout_ms=20000)


def call_remote_prepare(window, choice: Mapping[str, Any]) -> dict[str, Any]:
    page = window.target_page()
    lab_base = _lab_base_path(page.url)
    repo = str(choice.get("repo") or "").strip()
    ref = str(choice.get("ref") or "main").strip()
    legacy_id=choice.get("legacy_id","")
    need(type(legacy_id) is str and (not legacy_id or re.fullmatch("[a-f0-9]{64}",legacy_id)),
         "旧缓存编号无效，请刷新列表")
    dtype = str(choice.get("dtype") or "bfloat16").strip().lower()
    hub_base = validate_hub_base(choice.get("hub_base")) if choice.get("hub_base") else validate_hub_base(
        os.environ.get("UTT_MODEL_HUB_BASE") or DEFAULT_HUB_BASE
    )
    need(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}",repo)
         and ".." not in repo and not re.search(r"hf_|sk-|AKIA|secret|password|token=", repo, re.I),
         "请填写完整 Hugging Face 模型 ID（组织名/模型名），或从云端已有模型中选择")
    need(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}",ref) and ".." not in ref
         and not re.search(r"hf_|sk-|AKIA|secret|password|token=",ref,re.I), "请检查版本或提交号")
    need(dtype in ("bfloat16", "float16"), "单卡 GPU 精度须为 BF16 或 FP16")
    need(not (window.infer_session or {}).get("ready"),"请先卸载当前模型")
    window.operation.stage("kernel")
    # Reuse existing kernel on the same JupyterLab page if still bound, otherwise create a fresh one.
    prev = window.infer_session
    if prev and prev.get("page") is page and prev.get("lab_base") == lab_base and prev.get("kernel_id"):
        kernel_id = prev["kernel_id"]
    else:
        kernel_id = _js_ensure_kernel(page, lab_base)
    window.infer_session={"state":"initializing","ready":False,"kernel_id":kernel_id,"page":page,"lab_base":lab_base}
    _install_worker(page, lab_base, kernel_id)
    args_b64 = base64.b64encode(
        json.dumps({"repo": repo, "ref": ref, "dtype": dtype, "hub_base": hub_base}, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    code = (
        "import base64 as _b64, json as _js\n"
        f"_a = _js.loads(_b64.b64decode({args_b64!r}).decode('utf-8'))\n"
        "_utt_ret = utt_prepare(_a['repo'], _a['ref'], _a['dtype'], _a['hub_base'])\n"
    )
    res = _js_exec_kernel(page, lab_base, kernel_id, code, timeout_ms=90000, progress=window.operation)
    commit=res.get("commit")
    need(res.get("repo")==repo and type(commit) is str and re.fullmatch("[a-f0-9]{40}",commit),
         "工作区未能确认所选模型与版本，请重新预检")
    digest=_legacy_digest(repo,commit)
    # Never expose a mismatched prepared session after a page refresh.
    need(not legacy_id or legacy_id==digest,"模型版本与所选旧缓存不匹配，请核对版本或取消匹配")
    known=getattr(window,"legacy_versions",None)
    if known is not None and res.get("simulated") is False:
        known[digest]=(repo,commit)
        if len(known)>128:
            del known[next(iter(known))]
    _lab_ready(window, page)
    window.infer_session = {
        **res,
        "ready": False,
        "site": window.site,
        "lab_base": lab_base,
        "kernel_id": kernel_id,
        "page": page,
        "updated_at": time.time(),
    }
    return public_session_snapshot(window.infer_session)


def call_remote_load(window, commit: str, digest: str, keep_cache=False) -> dict[str, Any]:
    sess = window.infer_session
    need(isinstance(sess, dict) and sess.get("state") == "prepared" and sess.get("kernel_id") and
         not sess.get("ready") and commit==sess.get("commit") and digest==sess.get("digest"),
         "请先预检选定模型。已加载的模型无需重复提交。")
    need(not keep_cache or sess.get("fits_retention") is not False, "云端保存空间不足，请先清理空间或取消保留")
    page = window.target_page()
    need(page is sess.get("page"), "工作区页面已变化，请重新预检")
    args_b64 = base64.b64encode(
        json.dumps({"commit": str(commit), "digest": str(digest)}, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    code = (
        "import base64 as _b64, json as _js\n"
        f"_a = _js.loads(_b64.b64decode({args_b64!r}).decode('utf-8'))\n"
        f"_utt_ret = utt_load(_a['commit'], _a['digest'], {keep_cache is True!r})\n"
    )
    res = _js_exec_kernel(page, sess["lab_base"], sess["kernel_id"], code, timeout_ms=600000,
                          progress=window.operation)
    boot = window.boot_state if isinstance(getattr(window, "boot_state", None), Mapping) else {}
    window.infer_session = {
        **sess,
        **res,
        "ready": True,
        "state": "ready",
        "session_id": str(boot.get("id") or sess.get("session_id") or ""),
        "boot_card": boot.get("card") or sess.get("boot_card"),
        "boot_minutes": boot.get("minutes") or sess.get("boot_minutes"),
        "boot_started_at": boot.get("started_at") or sess.get("boot_started_at"),
        "updated_at": time.time(),
    }
    return public_session_snapshot(window.infer_session)


def call_remote_infer(window, prompt: str, *, max_tokens: int = 2048, temperature: float = 0.0,
                      timeout_seconds: int = 450, repetition_penalty: float = 1.05) -> dict[str, Any]:
    sess = window.infer_session
    need(isinstance(sess, dict) and sess.get("ready") is True and sess.get("kernel_id"),
         "AUP 云端推理模型尚未就绪，请先在「云端模型管理」加载模型")
    page = window.target_page()
    need(page is sess.get("page"), "工作区页面已变化，请核实本人 AUP 实例状态")
    args_b64 = base64.b64encode(
        json.dumps({"prompt": str(prompt or ""), "max_tokens": int(max_tokens or 2048),
                    "temperature": float(temperature or 0.0),
                    "repetition_penalty": float(repetition_penalty if repetition_penalty is not None else 1.05)},
                   ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    code = (
        "import base64 as _b64, json as _js\n"
        f"_a = _js.loads(_b64.b64decode({args_b64!r}).decode('utf-8'))\n"
        "_utt_ret = utt_infer(_a['prompt'], _a['max_tokens'], _a['temperature'], _a.get('repetition_penalty', 1.05))\n"
    )
    res = _js_exec_kernel(page, sess["lab_base"], sess["kernel_id"], code,
                          timeout_ms=max(60000, min(int(timeout_seconds) * 1000, 900000)))
    sess["vram_free"] = res.get("vram_free", sess.get("vram_free"))
    sess["request_count"] = res.get("request_count", sess.get("request_count"))
    sess["updated_at"] = time.time()
    return res


def call_remote_unload(window) -> dict[str, Any]:
    sess = window.infer_session
    window.infer_session = None
    if isinstance(sess, dict) and sess.get("kernel_id") and sess.get("page") is not None:
        try:
            page = sess["page"]
            if not page.is_closed():
                try:
                    _js_exec_kernel(page, sess["lab_base"], sess["kernel_id"],
                                    "_utt_ret = utt_unload()", timeout_ms=20000)
                except Exception:
                    pass
                _js_shutdown_kernel(page, sess["lab_base"], sess["kernel_id"])
        except Exception:
            pass
    return {"ok": True, "state": "none", "ready": False}


def boot_snapshot(window) -> dict[str, Any]:
    st = getattr(window, "boot_state", None)
    lab_ready = False
    try:
        from . import attended
        ctx = getattr(window, "context", None)
        if ctx is not None:
            lab_pages = [p for p in ctx.pages if not p.is_closed() and attended.lab_url(p.url, window.site)]
            lab_ready = len(lab_pages) == 1
    except Exception:
        lab_ready = False
    if not isinstance(st, Mapping):
        return {"active": False, "phase": "ready" if lab_ready else "idle", "lab_ready": lab_ready}
    out = {
        "active": bool(st.get("active")),
        "phase": str(st.get("phase") or ("ready" if lab_ready else "idle")),
        "id": st.get("id"),
        "card": st.get("card"),
        "minutes": st.get("minutes"),
        "budget": st.get("budget"),
        "estimate": st.get("estimate"),
        "opening": st.get("opening"),
        "started_at": st.get("started_at"),
        "message": st.get("message") or "",
        "lab_detected": lab_ready,
        "ready_via": st.get("ready_via"),
        "lab_ready": bool(lab_ready and st.get("lab_ready")),
    }
    return out


def _project_catalog_payloads(res_raw: bytes, acc_raw: bytes) -> dict[str, Any]:
    """Project /hub/api/resources + /hub/api/accelerators with the exact same allowlist as Window.observe."""
    from . import aup_readonly as ro, model_inventory
    res_doc = ro.decode(res_raw)
    acc_doc = ro.decode(acc_raw)
    flags = {"success", "ok", "enabled", "allowed", "selectable", "authorized", "accessible",
             "canUse", "canSpawn", "available", "disabled", "hidden", "restricted", "denied"}

    def take(obj, names=()):
        if not isinstance(obj, dict):
            return {}
        return {k: v for k, v in obj.items() if k in flags or k in names}

    acc_map = acc_doc.get("accelerators") if isinstance(acc_doc.get("accelerators"), dict) else {}
    acc_clean = dict(**take(acc_doc), accelerators={
        k: take(v, {"description", "displayName", "name"})
        for k, v in acc_map.items() if isinstance(v, dict)
    })
    rows = []
    for item in (res_doc.get("resources") if isinstance(res_doc.get("resources"), list) else []):
        if not isinstance(item, dict):
            continue
        req = item.get("requirements") if isinstance(item.get("requirements"), dict) else {}
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        rows.append(dict(
            **take(item),
            key=item.get("key"),displayName=model_inventory.resource_title(item),
            metadata=take(meta, {"accelerator", "acceleratorKeys", "resourceType", "launchMode"}),
            requirements=take(req, {k for k in req if k in ("gpu", "cpu", "memory") or k.endswith("/gpu")}),
        ))
    accel_keys = res_doc.get("acceleratorKeys")
    if not isinstance(accel_keys, list):
        accel_keys = sorted(acc_map.keys())
    res_clean = dict(**take(res_doc), acceleratorKeys=accel_keys, resources=rows)
    return model_inventory.project(res_clean, acc_clean, with_cards=True, include_cpu=True)


def call_discover(window) -> dict[str, Any]:
    """Read live balance + ledger and auto-navigate the logged-in window to /hub/spawn for GPU/CPU discovery."""
    from . import attended, point_ledger
    ctx = window.context
    window.interactive_quote = None
    # Always verify login and read live balance first (read-only, opens/closes a temporary home tab).
    try:
        owner, balance = point_ledger.observe(window, stopped=False)
    except Denied:
        raise Denied("未能核实账号或余额，请检查站点后重试同步，必要时断开并重新连接 AUP。") from None
    scope = point_ledger.bind(window, owner)
    rows = point_ledger.ledger(scope)
    lab_pages = [p for p in ctx.pages if not p.is_closed() and attended.lab_url(p.url, window.site)]
    if len(lab_pages) == 1:
        inv = window.inventory_snapshot()
        boot = call_boot_status(window)
        return {
            "ok": True,
            "balance": balance,
            "observed": int(time.time()),
            "rows": rows,
            "inventory": inv,
            "lab_ready": boot["lab_ready"],
            "already_running": True,
            "boot": boot,
        }
    main_pages = [p for p in ctx.pages if not p.is_closed() and not getattr(p, "_utt_quota_only", False)]
    page = main_pages[0] if main_pages else ctx.new_page()
    window.clear_inventory()
    spawn_url = window.site + "/hub/spawn"
    try:
        page.goto(spawn_url, wait_until="domcontentloaded", timeout=15000)
    except Exception as exc:
        raise Denied("打开官网资源选择页失败，请确认已登录且网络连接正常") from exc
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        cur_url = page.url
        if "/login" in urlsplit(cur_url).path:
            raise Denied("登录已失效，请断开并重新连接 AUP。")
        if attended.lab_url(cur_url, window.site):
            boot = call_boot_status(window)
            return {
                "ok": True,
                "balance": balance,
                "observed": int(time.time()),
                "rows": rows,
                "inventory": window.inventory_snapshot(),
                "lab_ready": boot["lab_ready"],
                "already_running": True,
                "boot": boot,
            }
        if window.catalog is not None:
            break
        page.wait_for_timeout(200)

    # Tier 2: In-page same-origin fetch using the page's own XSRF token (never leaves browser).
    if window.catalog is None and attended.at_site(page.url, window.site):
        cur_path = urlsplit(page.url).path
        if "/login" in cur_path:
            raise Denied("登录已失效，请断开并重新连接 AUP。")
        fetched = page.evaluate(
            """async () => {
                let xsrf = (window.jhdata && window.jhdata.xsrf_token) || '';
                if (!xsrf) {
                    const m = document.cookie.match(/(?:^|;\\s*)_xsrf=([^;]+)/);
                    if (m) xsrf = decodeURIComponent(m[1]);
                }
                async function grab(url) {
                    const headers = xsrf ? { 'X-XSRFToken': xsrf } : {};
                    const r = await fetch(url, { credentials: 'same-origin', cache: 'no-store', headers });
                    const text = await r.text();
                    return { status: r.status, text };
                }
                const [res, acc] = await Promise.all([
                    grab('/hub/api/resources'),
                    grab('/hub/api/accelerators'),
                ]);
                return { path: location.pathname, res, acc };
            }"""
        )
        res_info = fetched.get("res") or {}
        acc_info = fetched.get("acc") or {}
        if res_info.get("status") == 200 and acc_info.get("status") == 200:
            try:
                projected = _project_catalog_payloads(
                    str(res_info.get("text") or "").encode("utf-8"),
                    str(acc_info.get("text") or "").encode("utf-8"),
                )
                window.catalog = (projected, page, time.monotonic(), page.url)
            except Exception as exc:
                raise Denied(
                    f"解析官网算力目录失败（{type(exc).__name__}）。请刷新后重新连接，检查站点返回的目录格式。"
                ) from None

    # Tier 3: Pure read-only DOM discovery on /hub/spawn (when /hub/api/resources is restricted for browser sessions).
    if window.catalog is None and attended.at_site(page.url, window.site):
        from . import aup_readonly as ro, model_inventory, portal
        if urlsplit(page.url).path != "/hub/spawn":
            try:
                page.goto(window.site + "/hub/spawn", wait_until="domcontentloaded", timeout=15000)
            except Exception:
                pass
        cards: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        try:
            # Prefer Basic GPU resource ("gpu") first if present, plus whatever resource radio is already checked.
            candidate_ids: list[str] = []
            gpu_radio = page.locator('input[type=radio][id="gpu"]')
            if gpu_radio.count() == 0:
                search = page.get_by_placeholder("Search resources...", exact=True)
                if search.count() == 1 and search.is_visible():
                    search.fill("gpu")
                    page.wait_for_timeout(350)
            if gpu_radio.count() == 1 and gpu_radio.is_enabled():
                candidate_ids.append("gpu")
            checked = page.locator('input[type=radio][id]:checked')
            if checked.count() >= 1:
                cid = checked.first.get_attribute("id") or ""
                if cid and cid not in candidate_ids:
                    candidate_ids.append(cid)
            if not candidate_ids:
                all_radios = page.locator('input[type=radio][id]')
                for idx in range(min(all_radios.count(), 6)):
                    r = all_radios.nth(idx)
                    rid = r.get_attribute("id") or ""
                    if rid and r.is_enabled():
                        candidate_ids.append(rid)
                        break
            resource_names={}
            for rid in candidate_ids:
                radio = page.locator(f'input[type=radio][id="{rid}"]')
                if radio.count() != 1 or not radio.is_enabled():
                    continue
                try:
                    label_text=radio.evaluate("el => el.labels?.[0]?.innerText || ''").strip().splitlines()[0]
                    if label_text and len(label_text)<96 and ro.valid_label(label_text):
                        resource_names[rid]=label_text
                except Exception:
                    pass
                if not radio.is_checked():
                    radio.click(timeout=4000)
                    page.wait_for_timeout(350)
                aside = page.locator("aside:visible")
                if aside.count() != 1:
                    continue
                items = aside.locator(".sidebar-gpu-card")
                for i in range(items.count()):
                    item = items.nth(i)
                    try:
                        rad = item.locator("input.sidebar-gpu-radio")
                        if rad.count() != 1 or not rad.is_enabled():
                            continue
                        if not rad.is_checked():
                            rad.check(timeout=3000)
                            page.wait_for_timeout(200)
                        name = item.locator(".sidebar-gpu-name").inner_text(timeout=2000).strip()
                        desc = item.locator(".sidebar-gpu-desc").inner_text(timeout=2000).strip()
                        size = model_inventory.capacity({"description": desc})
                        if not size or not ro.valid_label(name):
                            continue
                        qs = portal.share(aside, window.site)
                        res_key = (qs.get("resource") or [rid])[0]
                        acc_key = (qs.get("accelerator") or [""])[0]
                        if rid in resource_names: resource_names[res_key]=resource_names[rid]
                        if not res_key or not acc_key or acc_key.lower() == "auto":
                            continue
                        pair = (res_key, acc_key)
                        if pair in seen_keys:
                            continue
                        seen_keys.add(pair)
                        cards.append({
                            "resource": res_key,
                            "accelerator": acc_key,
                            "name": name,
                            "label": size[1],
                            "capacity": size[0],
                        })
                    except Exception:
                        continue
        except Exception:
            cards = []
        if cards:
            best = max(cards, key=lambda c: c["capacity"])
            projected = {
                "max_bytes": best["capacity"],
                "label": best["label"],
                "known": len(cards),
                "incomplete": False,
                "stock_verified": False,
                "permission_verified": False,
                "cards": cards,
                "cpu_profiles": [],
                "resource_limits": {k:{"title":v} for k,v in resource_names.items()},
                "source": "spawn_dom",
            }
            window.catalog = (projected, page, time.monotonic(), page.url)
        else:
            raise Denied(
                f"未能读取官网可用算力目录（页面 {urlsplit(page.url).path}，API 返回 403 且页面未识别到 GPU 卡片），请检查是否已登录或展开资源分组"
            )

    inv = window.inventory()
    return {
        "ok": True,
        "balance": balance,
        "observed": int(time.time()),
        "rows": rows,
        "inventory": inv,
        "lab_ready": False,
        "already_running": False,
        "boot": boot_snapshot(window),
    }


def call_boot(window, body: Mapping[str, Any]) -> dict[str, Any]:
    """Ordinary-user interactive single-session boot from within our platform with strict pre-boot safety checks."""
    from . import attended, managed, point_ledger, portal
    need(body.get("authorize") is True and body.get("ack_risk") is True,
         "请先勾选当次开机授权与费用/断网风险确认")
    need(not attended.has_pending(),
         "检测到上次未核实停机记录，请先在下方复核停机状态或到官网确认后再开机")
    need(not window.managed.attempt and not (window.boot_state or {}).get("active"),
         "已有进行中的开机或算力会话，禁止重复提交")
    minutes = body.get("minutes")
    budget = body.get("budget")
    need(portal.integer(minutes) and 1 <= minutes <= 240, "整场时长须为 1 至 240 分钟的整数")
    need(portal.integer(budget) and budget >= 1, "请填写本次积分上限（正整数）")
    capacity_ack = body.get("ack_capacity", False)
    need(type(capacity_ack) is bool, "请确认本次官网资源提示")
    offer = getattr(window, "interactive_quote", None)
    window.interactive_quote = None
    quoted = None
    if "quote_id" in body or capacity_ack:
        need(offer and type(body.get("quote_id")) is str and
             body["quote_id"] == offer[1]["quote_id"] and time.monotonic() < offer[2],
             "报价已失效，请重新查询官网报价")
        quoted = offer[1]
        need(quoted["card"] == body.get("card") and quoted["minutes"] == minutes
             and quoted["cost"] <= budget and not quoted["blocked"],
             "规格、时长或预算与报价不符，请重新查价")
        need(capacity_ack == (quoted.get("advisory_only") is True),
             "请核对官网繁忙提示并重新确认开机")
    inv = window.inventory()
    card = next((c for c in inv.get("cards") or [] if c == body.get("card")), None)
    need(card is not None, "所选配置已不在目录中，请点击「同步余额与算力」后重新查价")
    page = window.catalog[1]
    need(not page.is_closed(), "官网资源选择页已关闭，请先点击「同步余额与算力」")

    # Verify the account currently has no running server and capture opening balance.
    owner, before_balance = point_ledger.observe(window, stopped=True)
    scope = point_ledger.bind(window, owner)
    existing_rows = point_ledger.ledger(scope)
    need(all(row["closing"] is not None for row in existing_rows),
         "本机账本存在未核账的上一场记录，请先点击「停机后核对余额」")
    # A visible Stopped label alone cannot prove that Usage is consistent.
    # Wall times without an offset remain display-only, never an ownership match.
    home = portal.home(window.context, window.site)
    try:
        before_count = portal.usage_history(home, window.site, owner, require_ended=True)["count"]
    except Denied:
        raise
    except Exception as exc:
        raise Denied("官网会话状态暂时无法确认，未开机。请刷新官网历史后再试。") from exc
    finally:
        home.close()

    # Sync selection & live quote on the official /hub/spawn form and verify budget.
    options = {"capacity_ack": True} if capacity_ack else {}
    q = portal.configure_card(page, window.site, card, minutes, budget, **options)
    need(q.get("blocked") is False, "官网启动按钮不可用、资源状态或规格已变化，请重新查价")
    need(owner == portal.identify_context(page, window.site), "专用窗口账号已变化，已取消开机")
    if quoted is not None:
        need(scope == offer[0] and time.monotonic() < offer[2] and
             all(q.get(k) == quoted.get(k) for k in ("cost", "balance", "gpu", "minutes", "advisory_only")) and
             portal.read_quote(page, window.site, card, minutes, budget, **options) == q,
             "账号、报价或可用性已变化，未开机，请重新查价")
    need(q["balance"] == before_balance, "官网余额刚刚变化，请重新同步后再开机")
    need(q["cost"] <= budget and q["balance"] - q["cost"] >= 0, "预估费用超出本次积分上限或当前余额不足")
    button = portal._spawn_panel(page).get_by_role("button", name="Launch Server", exact=True)
    need(button.count() == 1 and button.is_visible() and button.is_enabled(),
         "启动按钮当前不可用或未能唯一定位，已阻止开机")
    need(q.get("gpu") == card["name"], "官网选中显卡与请求配置不一致，已阻止开机")

    # The directory can expire during the account, history and quote reads.
    need(card in window.inventory()["cards"] and window.catalog[1] is page,
         "算力目录已变化，请点击「同步余额与算力」后重新查价")

    # Durable reservation BEFORE clicking Launch Server (crash/power-loss safety).
    number = secrets.token_hex(12)
    since = int(time.time())
    marker_path = managed.marker()
    try:
        managed.persist(marker_path, {
            "id": number,
            "mode": "attended",
            "submitted": since,
            "minutes": minutes,
            "owner": owner,
            "before": before_count,
            "site_hash": portal.fingerprint(window.site),
            "balance": q["balance"],
            "resource": card["resource"],
            "accelerator": card["accelerator"],
            "estimate": q["cost"],
        })
    except OSError as exc:
        raise Denied("存在未核实记录或无法写入防重锁，已取消开机") from exc
    try:
        rows = point_ledger.ledger(scope, create=(number, "attended", card, q))
    except Exception:
        try:
            if marker_path.exists() and json.loads(marker_path.read_bytes()).get("id") == number:
                marker_path.unlink()
        except Exception:
            pass
        raise Denied("无法保存开机前积分账目，未启动算力") from None

    # Submit Launch Server ONCE (never blind-retry).
    window.boot_state = {
        "active": True,
        "phase": "starting",
        "id": number,
        "owner": owner,
        "scope": scope,
        "card": card,
        "minutes": minutes,
        "budget": budget,
        "estimate": q["cost"],
        "opening": q["balance"],
        "started_at": since,
        "deadline": time.monotonic() + 210.0,
        "page": page,
        "lab_ready": False,
        "message": "已提交开机申请，正在等待云端分配 GPU 并进入 JupyterLab…",
    }
    try:
        button.click(timeout=5000, no_wait_after=True)
    except Exception:
        window.boot_state["phase"] = "uncertain"
        window.boot_state["message"] = "开机点击回执未确认，请立即核查官网状态，切勿重复开机！"
        raise Denied(window.boot_state["message"]) from None
    return {
        "ok": True,
        "boot": boot_snapshot(window),
        "balance": q["balance"],
        "observed": since,
        "rows": rows,
    }


def call_boot_status(window) -> dict[str, Any]:
    """Poll dedicated window until JupyterLab is ready for kernel inference."""
    from . import attended
    ctx = window.context
    lab_pages = [p for p in ctx.pages if not p.is_closed() and attended.lab_url(p.url, window.site)]
    if len(lab_pages) == 1:
        lab_page = lab_pages[0]
        try:
            api_ok = _lab_api_ready(lab_page)
        except Exception:
            api_ok = False
        if api_ok in ("status", "kernelspecs"):
            _lab_ready(window, lab_page, api_ok)
            return {**boot_snapshot(window), "lab_ready": True, "lab_detected": True}
        st = window.boot_state
        if isinstance(st, dict) and st.get("active") and not st.get("lab_ready"):
            if time.monotonic() > float(st.get("deadline") or 0):
                st["phase"] = "uncertain"
                st["message"] = "已进入 JupyterLab，未确认内核服务。请刷新显存核实，或停机并核账。"
            else:
                st["message"] = "已进入 JupyterLab，正在检查内核服务，也可点「刷新显存」验证。"
            return boot_snapshot(window)
        return {**boot_snapshot(window), "lab_detected": True}

    st = window.boot_state
    if isinstance(st, dict) and st.get("phase") == "starting":
        if time.monotonic() > float(st.get("deadline") or 0):
            st["phase"] = "uncertain"
            st["message"] = "等待进入 JupyterLab 超时，请查看官网状态或点击「一键停机核账」，勿重复开机。"
        else:
            p = st.get("page")
            try:
                if p is not None and not p.is_closed():
                    path = urlsplit(p.url).path
                    if path == "/hub/home" and time.time() - float(st.get("started_at") or 0) > 15:
                        st["phase"] = "uncertain"
                        st["message"] = "页面返回了官网首页，可能启动失败或排队取消，请核对状态并按需停机核账。"
                    elif "spawn-pending" in path:
                        st["message"] = "云端正在拉起 GPU 容器（spawn-pending）…"
            except Exception:
                pass
    return boot_snapshot(window)


def _click_stop_confirm_if_shown(page, clicked_label: str = "", pre_existing_labels: set[str] | None = None) -> bool:
    """Handle portals that display a confirmation dialog after clicking Stop Server."""
    from . import portal
    pre_existing = set(pre_existing_labels or ())
    dialogs = page.locator("[role=dialog]:visible, [role=alertdialog]:visible, dialog[open], .modal:visible, .confirm-modal:visible")
    confirm_labels = ("Stop Server", "Stop My Server", "Stop", "Confirm", "Yes", "确认停机", "确认停止", "确定")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        # If the server already transitioned to Stopped without a modal, stop waiting.
        try:
            if page.get_by_text("Stopped", exact=True).count() > 0:
                if not any(
                    page.get_by_role("button", name=lbl, exact=True).is_visible()
                    for lbl in portal.STOP_BUTTONS
                    if page.get_by_role("button", name=lbl, exact=True).count() == 1
                ):
                    return False
        except Exception:
            pass
        if dialogs.count() > 0:
            for label in confirm_labels:
                scoped = dialogs.get_by_role("button", name=label, exact=True)
                if scoped.count() == 1 and scoped.first.is_visible() and scoped.first.is_enabled():
                    scoped.first.click(timeout=4000, no_wait_after=True)
                    return True
                if scoped.count() > 1:
                    raise Denied("停机确认弹窗出现多个同名按钮，请立即在官网窗口手动确认停机")
        else:
            # Also handle plain overlay modals (without ARIA dialog role) whose confirm button label newly appeared.
            for label in confirm_labels:
                if label == clicked_label or label in pre_existing:
                    continue
                plain = page.get_by_role("button", name=label, exact=True)
                if plain.count() == 1 and plain.first.is_visible() and plain.first.is_enabled():
                    plain.first.click(timeout=4000, no_wait_after=True)
                    return True
        page.wait_for_timeout(150)
    return False


def call_stop(window, row_id: str | None = None) -> dict[str, Any]:
    """Unload model/kernel, stop AUP server via portal (with modal confirmation), verify Stopped twice, and checkout."""
    from . import attended, managed, point_ledger, portal
    boot = window.boot_state or {}
    if row_id is not None and boot.get("active"):
        need(row_id == boot.get("id"), "场次已变化，请刷新当前会话后再决定是否停机")
    # Step 1: Unload model & shut down kernel cleanly (best-effort; never block stopping GPU billing).
    window.operation.stage("unload")
    if window.infer_session is not None:
        try:
            call_remote_unload(window)
        except Exception:
            window.infer_session = None

    # Step 2: Open /hub/home and stop server if still active.
    window.operation.stage("shutdown")
    p = portal.home(window.context, window.site)
    try:
        owner = portal.identify(p)
        scope = point_ledger.bind(window, owner)

        def _is_stopped_on(pg) -> bool:
            try:
                if pg.get_by_text("Stopped", exact=True).count() < 1:
                    return False
                for lbl in portal.STOP_BUTTONS:
                    loc = pg.get_by_role("button", name=lbl, exact=True)
                    if hasattr(loc, "all") and any(item.is_visible() for item in loc.all()):
                        return False
                return True
            except Exception:
                return False

        if not _is_stopped_on(p):
            visible_stop = []
            pre_existing_labels: set[str] = set()
            for lbl in portal.STOP_BUTTONS:
                loc = p.get_by_role("button", name=lbl, exact=True)
                if hasattr(loc, "all"):
                    for item in loc.all():
                        if item.is_visible():
                            pre_existing_labels.add(lbl)
                            if item.is_enabled():
                                visible_stop.append((lbl, item))
            need(len(visible_stop) == 1,
                 "未能在官网首页唯一定位停止按钮，请立即在专用窗口手动停止服务器！")
            clicked_lbl, stop_btn = visible_stop[0]
            stop_btn.click(timeout=5000, no_wait_after=True)
            _click_stop_confirm_if_shown(p, clicked_label=clicked_lbl, pre_existing_labels=pre_existing_labels)
            deadline = time.monotonic() + 45.0
            last_reload = time.monotonic()
            while time.monotonic() < deadline:
                if _is_stopped_on(p):
                    break
                if time.monotonic() - last_reload > 6.0:
                    try:
                        p.goto(window.site + "/hub/home", wait_until="domcontentloaded", timeout=8000)
                        last_reload = time.monotonic()
                    except Exception:
                        pass
                p.wait_for_timeout(300)
    finally:
        try:
            p.close()
        except Exception:
            pass

    # Step 3: Two independent read passes proving Stopped & zero visible stop buttons.
    try:
        first = point_ledger.observe(window, stopped=True)
        second = point_ledger.observe(window, stopped=True)
        need(first[0] == second[0] == owner, "账号变化，无法确认停机")
    except Exception as exc:
        if isinstance(window.boot_state, dict):
            window.boot_state["phase"] = "uncertain"
            window.boot_state["message"] = "未能两次确认官网已停机（Stopped），可能仍在计费！请立即在官网窗口手动停机。"
        raise Denied("未能两次确认官网已停机（Stopped），可能仍在计费！请立即在官网窗口手动停机。") from exc

    # Step 4: Two-pass Stopped confirmed -> clear pending marker & close stale JupyterLab tabs.
    marker_path = managed.marker()
    if marker_path.is_file():
        try:
            rec = json.loads(marker_path.read_bytes())
            if rec.get("owner") == owner and rec.get("site_hash") == portal.fingerprint(window.site):
                archive_path = marker_path.with_name(f"aup-attended-{rec.get('id', 'stop')}.json")
                if not archive_path.exists():
                    managed.persist(archive_path, dict(rec, state="stopped", stopped_at=int(time.time()), charge=None))
                marker_path.unlink()
        except Exception:
            pass

    # Close stale /lab tabs while keeping at least one /hub/home tab alive.
    try:
        home_tabs = [pg for pg in window.context.pages if not pg.is_closed() and not attended.lab_url(pg.url, window.site)]
        if not home_tabs:
            hp = window.context.new_page()
            hp.goto(window.site + "/hub/home", wait_until="domcontentloaded", timeout=8000)
        for pg in list(window.context.pages):
            if not pg.is_closed() and attended.lab_url(pg.url, window.site):
                try:
                    pg.close()
                except Exception:
                    pass
    except Exception:
        pass

    window.clear_inventory()
    # Step 5: Reconcile closing balance into point_ledger.
    window.operation.stage("billing")
    rows = point_ledger.ledger(scope)
    target_id = row_id or (window.boot_state or {}).get("id")
    open_row = next((r for r in rows if r["id"] == target_id and r["closing"] is None), None)
    # An unbound server cannot settle another session's ledger row.

    closing_val = second[1]
    closed_row = None
    delayed_hint = False
    if open_row is not None and first[1] == second[1]:
        if closing_val == open_row["opening"] and (open_row.get("estimate") or 0) > 0:
            # Give portal billing 3s to settle before recording; still keep recheck button available.
            try:
                if window.context.pages:
                    window.context.pages[0].wait_for_timeout(3000)
                third = point_ledger.observe(window, stopped=True)
                if third[0] == owner:
                    closing_val = third[1]
            except Exception:
                pass
        rows = point_ledger.ledger(scope, close=(open_row["id"], closing_val))
        closed_row = next((r for r in rows if r["id"] == open_row["id"]), None)
        delayed_hint = bool(closed_row and closed_row["net"] == 0 and (closed_row.get("estimate") or 0) > 0)

    window.clear_inventory()
    window.boot_state = {
        "active": False,
        "phase": "stopped",
        "id": (window.boot_state or {}).get("id"),
        "lab_ready": False,
        "message": ("已两次确认停机（Stopped）并更新积分账本。" if closed_row is not None else
                    "已两次确认停机（Stopped）。两次余额不同，请在本机积分账本点「核对余额」。" if open_row is not None else
                    "已两次确认停机（Stopped）。本次没有需要结算的匹配记录。"),
    }
    return {
        "ok": True,
        "stopped": True,
        "pending": attended.has_pending(),
        "balance": closing_val,
        "observed": int(time.time()),
        "rows": rows,
        "closed_row": closed_row,
        "delayed_billing_hint": delayed_hint,
        "boot": boot_snapshot(window),
    }


def public_session_snapshot(sess: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(sess, Mapping):
        return {"active": False, "ready": False, "state": "none"}
    keys = (
        "state", "ready", "site", "repo", "ref", "commit", "license", "dtype", "digest",
        "file_count", "device", "vram_total", "vram_free", "vram_free_before", "vram_used",
        "weights_bytes", "kv_bytes", "overhead_bytes", "reserve_bytes", "required_vram",
        "estimated_remaining_vram", "host_ram_total", "host_ram_free", "disk_free",
        "context_limit", "fits_vram", "fits_ram", "fits_disk", "can_load",
        "load_count", "request_count", "reused_files", "downloaded_files",
        "reusable_files", "reusable_bytes", "missing_files", "missing_bytes", "cache_sources",
        "fits_retention", "retain_bytes", "retained", "retained_bytes",
        "session_id", "boot_card", "boot_minutes", "boot_started_at",
        "simulated", "updated_at",
    )
    out = {k: sess.get(k) for k in keys if k in sess}
    out["active"] = bool(out.get("state") in ("prepared", "ready"))
    out["ready"] = bool(out.get("ready") and out.get("state") == "ready")
    return out


def hardware_evidence_from_session(sess: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "platform": "cloud",
        "device": sess.get("device") or "AUP GPU",
        "gpu_name": sess.get("device") or "AUP GPU",
        "gpu_vram_bytes": sess.get("vram_total"),
        "vram_total_bytes": sess.get("vram_total"),
        "vram_free_bytes": sess.get("vram_free"),
        "vram_used_bytes": sess.get("vram_used"),
        "host_ram_total_bytes": sess.get("host_ram_total"),
        "host_ram_free_bytes": sess.get("host_ram_free"),
        "dtype": sess.get("dtype") or "bfloat16",
        "model": sess.get("repo") or "",
        "model_commit": sess.get("commit") or "",
        "model_license": sess.get("license") or "",
        "load_count": int(sess.get("load_count") or 1),
        "simulated": bool(sess.get("simulated", False)),
    }


class AttendedSessionAupBackend:
    """CloudBatchBackend backed by the user's already-loaded AUP JupyterLab GPU session.

    Plugged directly into `AUPCloudProvider` so Practice 1, Practice 2, and Practice 3
    run natively on ANY project language/repository with zero admin privileges.
    """

    def __init__(self, state: Mapping[str, Any], *, log: Callable[[str], None] | None = None,
                 set_stage: Callable[[str], None] | None = None):
        self.state = dict(state or {})
        self.log = log or (lambda _msg: None)
        self.set_stage = set_stage or (lambda _st: None)
        self.aup_job_id = "attended-" + secrets.token_hex(6)
        self.cloud_call_started = False
        self.last_summary: dict[str, Any] = {}

    def generate_batch(self, requests: list[Any], *, progress=None, cancel_check=None,
                       context: Mapping[str, Any] | None = None) -> list[Any]:
        from utt import cancel as utt_cancel
        from utt.model_providers import ModelResult
        from utt.storage import atomic_write_json
        from . import attended

        check_cancel = cancel_check or utt_cancel.check_cancelled
        context = dict(context or {})
        output_dir = Path(str(context.get("output_dir") or "")) if context.get("output_dir") else None
        sess = attended.active_inference_session()
        if not sess or not sess.get("ready"):
            raise ValueError("AUP 云端推理会话未就绪，请先在「云端模型管理」加载模型后再启动实验。")
        if self.state.get("model") and sess.get("repo") and str(self.state["model"]) != str(sess["repo"]):
            raise ValueError(
                f"当前就绪云端模型为 {sess['repo']}，与实验配置的 {self.state['model']} 不一致。"
            )
        session_id = str(sess.get("session_id") or "")
        if self.state.get("aup_session_id", session_id) != session_id:
            raise ValueError("云端推理场次已变化，请重新确认实验配置。")
        results: list[ModelResult] = []
        ok_count = 0
        failed_count = 0
        timeout_sec = int(self.state.get("api_timeout") or 450)
        for idx, req in enumerate(requests, 1):
            check_cancel()
            if str(attended.active_inference_session().get("session_id") or "") != session_id:
                raise ValueError("云端推理场次已变化，已停止发送。")
            self.set_stage(f"AUP 云端 GPU 推理中（{idx}/{len(requests)}）")
            self.log(f"向已就绪的 AUP 云端 GPU（{sess.get('device')} · {sess.get('repo')}）发送请求 {req.request_id}…")
            self.cloud_call_started = True
            try:
                reply = attended.infer_active_session(
                    req.prompt,
                    max_tokens=int(getattr(req, "max_tokens", None) or self.state.get("max_tokens") or 2048),
                    temperature=float(getattr(req, "temperature", None)
                                      if getattr(req, "temperature", None) is not None
                                      else (self.state.get("temperature") or 0.0)),
                    timeout=timeout_sec,
                )
                ok_count += 1
                usage = {
                    "prompt_tokens": int(reply.get("prompt_tokens") or 0),
                    "completion_tokens": int(reply.get("completion_tokens") or 0),
                    "total_tokens": int(reply.get("total_tokens") or 0),
                    "token_source": "reported",
                }
                extra = {
                    "aup_job_id": self.aup_job_id,
                    "response_model": reply.get("repo") or sess.get("repo") or "",
                    "model_commit": reply.get("commit") or sess.get("commit") or "",
                    "device": reply.get("device") or sess.get("device") or "",
                    "vram_total": reply.get("vram_total"),
                    "vram_free": reply.get("vram_free"),
                    "vram_used": reply.get("vram_used"),
                    "dtype": reply.get("dtype") or sess.get("dtype") or "",
                    "load_count": int(reply.get("load_count") or 1),
                    "finish_reason": reply.get("finish_reason") or "stop",
                    "truncated": bool(reply.get("truncated")),
                    "simulated": bool(reply.get("simulated", False)),
                    "transport": "attended_session",
                }
                results.append(ModelResult(
                    request_id=req.request_id, ok=True, text=str(reply.get("text") or ""),
                    usage=usage, latency_seconds=reply.get("elapsed_seconds"), extra=extra,
                ))
                self.log(
                    f"云端推理完成：{usage['prompt_tokens']}+{usage['completion_tokens']}={usage['total_tokens']} tokens"
                    f" · 耗时 {reply.get('elapsed_seconds')}s · 当前空闲显存 "
                    f"{(reply.get('vram_free') or 0) / (1024**3):.2f} GiB"
                )
            except Exception as exc:  # noqa: BLE001
                failed_count += 1
                results.append(ModelResult(
                    request_id=req.request_id, ok=False, error_kind="aup_attended_error",
                    error_message=str(exc)[:400],
                    extra={"aup_job_id": self.aup_job_id, "simulated": bool(sess.get("simulated", False)),
                           "transport": "attended_session"},
                ))
        latest_sess = attended.active_inference_session() or sess
        if str(latest_sess.get("session_id") or "") != session_id:
            latest_sess = sess
        summary = {
            "provider": "aup_cloud",
            "mode": "attended_session",
            "aup_job_id": self.aup_job_id,
            "session_id": str(latest_sess.get("session_id") or ""),
            "state": "completed" if failed_count == 0 else "failed",
            "ok": failed_count == 0,
            "simulated": bool(latest_sess.get("simulated", False)),
            "model": latest_sess.get("repo") or "",
            "commit": latest_sess.get("commit") or "",
            "license": latest_sess.get("license") or "",
            "dtype": latest_sess.get("dtype") or "",
            "device": latest_sess.get("device") or "",
            "context_limit": latest_sess.get("context_limit"),
            "vram_total": latest_sess.get("vram_total"),
            "vram_free": latest_sess.get("vram_free"),
            "vram_used": latest_sess.get("vram_used"),
            "load_count": int(latest_sess.get("load_count") or 1),
            "request_count": len(requests),
            "request_results": [
                {"request_id": r.request_id, "status": "ok" if r.ok else "error",
                 "error_kind": r.error_kind or "", "usage": r.usage or {},
                 "raw_reply_sha256": hashlib.sha256(r.text.encode("utf-8")).hexdigest() if r.ok and r.text else ""}
                for r in results
            ],
            "accepted_request_count": ok_count,
            "failed_request_count": failed_count,
            "cloud_inference_ok_count": ok_count,
            "cloud_inference_failed_count": failed_count,
            "partial_failure": bool(ok_count and failed_count),
            "batch_mode": str(context.get("batch_mode") or "merged"),
            "recorded_at": datetime.now().isoformat(timespec="seconds"),
            "attention": {"required": False, "billing_risk": False},
            "needs_attention": False,
            "shutdown": {
                "managed_by": "user_attended_session",
                "confirmed": False,
                "note": "本场可连续用于三个实践。结束后请在「模型管理 → AUP 云端」点「停机并核账」，并核实官网状态。",
            },
        }
        self.last_summary = summary
        if output_dir is not None and output_dir.is_dir():
            atomic_write_json(output_dir / "aup_execution.json", summary)
        return results
