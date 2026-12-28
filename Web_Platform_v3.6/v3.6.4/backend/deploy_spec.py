"""Shared model selection and immutable snapshot policy. No account or site defaults."""
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

DEFAULT_HUB_BASE = "https://huggingface.co"
MIB = 1024**2
REQUIRED = {"config.json", "tokenizer_config.json", "tokenizer.json"}
OPTIONAL = {"merges.txt", "vocab.json", "generation_config.json"}
INDEX = "model.safetensors.index.json"
SINGLE = "model.safetensors"
SHARD = re.compile(r"model-(\d{5})-of-(\d{5})\.safetensors", re.ASCII)


class Denied(ValueError):
    """Only controlled messages are safe to surface."""


def need(test, message="模型清单不完整或文件校验失败"):
    if not test:
        raise Denied(message)


def unique(items):
    need(len(items) == len(dict(items)))
    return dict(items)


def validate_hub_base(url=None):
    raw = (url if url is not None else os.environ.get("UTT_MODEL_HUB_BASE") or DEFAULT_HUB_BASE)
    need(type(raw) is str and 8 <= len(raw) <= 240 and not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw),
         "模型仓库地址无效")
    cleaned = raw.strip().rstrip("/")
    need(re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", cleaned), "模型仓库地址须为合法的 HTTPS 根地址")
    try:
        p = urlsplit(cleaned)
        port = p.port
    except ValueError:
        raise Denied("模型仓库地址端口无效") from None
    need(p.hostname and port != 0 and p.username is None and p.password is None
         and "@" not in p.netloc and p.path in ("", "/"),
         "模型仓库地址不能包含凭据、路径或查询参数")
    return cleaned


def validate_choice(data):
    from .deploy_memory import limit_bytes
    need(type(data) is dict and set(data)-{"vram_gib","hub_base","device_mode"} == {"repo", "ref", "dtype", "seconds"})
    limit_bytes(data)
    mode = data.get("device_mode", "gpu")
    need(mode in ("gpu", "cpu"), "运行设备模式只能是 gpu 或 cpu")
    out = dict(data)
    if "hub_base" in data and data["hub_base"] is not None:
        out["hub_base"] = validate_hub_base(data["hub_base"])
    for key in ("repo", "ref"):
        v = data[key]
        need(type(v) is str and len(v) <= 193 and ".." not in v and
             all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}", p) and not p.endswith(".")
                 for p in v.split("/")) and v.count("/") == int(key == "repo"),
             "请填组织/模型以及分支、标签或完整提交号")
    allowed_dtypes = ("float16", "bfloat16", "float32") if mode == "cpu" else ("float16", "bfloat16")
    need(type(data["seconds"]) is int and 150 <= data["seconds"] <= 600
         and data["dtype"] in allowed_dtypes, "请选择精度和 150 到 600 秒的实验时限")
    return out


def validate_files(files):
    names = set(files)
    weights = names - REQUIRED - OPTIONAL
    need(REQUIRED <= names, "缺少配置或快速分词器")
    if weights != {SINGLE}:
        shards = weights - {INDEX}
        need(INDEX in weights and 1 <= len(shards) <= 256 and
             shards == {f"model-{i:05d}-of-{len(shards):05d}.safetensors"
                        for i in range(1, len(shards)+1)}, "需要完整的标准 safetensors 权重和分片索引")
    for item in files.values():
        need(type(item["bytes"]) is int and 0 < item["bytes"] < 2**48
             and re.fullmatch("[0-9a-f]{40}", item["blob"])
             and re.fullmatch("[0-9a-f]{64}", item["sha256"]))


def check_index(raw, files):
    table = json.loads(raw, object_pairs_hook=unique)["weight_map"]
    need(type(table) is dict and set(table.values()) == {n for n in files if SHARD.fullmatch(n)},
         "权重索引与实际分片不一致")


def fetch(url, cap, *, hub_base=None):
    from .workspace_model import public_read
    if hub_base:
        raw = public_read(url, lambda stream: stream.read(cap + 1), hub_base=hub_base)
    else:
        raw = public_read(url, lambda stream: stream.read(cap + 1))
    need(0 < len(raw) <= cap, "元数据尺寸异常")
    return raw


def resolve(choice, cancelled=lambda: False):
    """Read public metadata and bounded tokenizer/config files only. Never fetch weights here."""
    validate_choice(choice)
    need(not cancelled(), "已取消")
    repo, ref = choice["repo"], choice["ref"]
    hub = validate_hub_base(choice.get("hub_base"))
    custom_hub = hub if hub != DEFAULT_HUB_BASE else None
    base = hub + "/"
    meta = json.loads(fetch(f"{base}api/models/{repo}/revision/{ref}?blobs=true", 4*MIB, hub_base=custom_hub),
                      object_pairs_hook=unique)
    need(meta.get("id") == repo and meta.get("private") is False and meta.get("gated") is False
         and not meta.get("disabled"), "仓库必须公开、无需申请，模型 ID 须完全匹配")
    rev = meta["sha"]
    need(re.fullmatch("[a-f0-9]{40}", rev) and
         (not re.fullmatch("[a-fA-F0-9]{40}", ref) or rev == ref.lower()), "无法确认不可变修订")
    license_id = (meta.get("cardData") or {}).get("license")
    need(type(license_id) is str and re.fullmatch(r"[a-zA-Z0-9._+-]{1,96}", license_id),
         "缺少明确的许可标识，请先核实模型使用权")
    files = {}
    total = 0
    for row in meta["siblings"]:
        name = row["rfilename"]
        if name not in REQUIRED | OPTIONAL | {INDEX, SINGLE} and not SHARD.fullmatch(name):
            continue
        size, blob = row["size"], row["blobId"]
        need(name not in files and type(size) is int and 0 < size < 2**48
             and re.fullmatch("[0-9a-f]{40}", blob))
        lfs = row.get("lfs") or {}
        digest = lfs.get("sha256")
        if lfs:
            need(type(lfs.get("size")) is int and lfs["size"] == size and
                 re.fullmatch("[0-9a-f]{64}", digest))
        if name.endswith(".safetensors"):
            need(digest, "缺少权重 SHA-256")
        else:
            total += size
            need(total <= 64*MIB and size <= (32 if name == "tokenizer.json" else 16)*MIB,
                 "配置和分词器超出预检限制")
            need(not cancelled(), "已取消")
            raw = fetch(f"{base}{repo}/resolve/{rev}/{name}", size, hub_base=custom_hub)
            actual = hashlib.sha256(raw).hexdigest()
            need(len(raw) == size and (actual == digest if lfs else
                 hashlib.sha1(f"blob {size}\0".encode()+raw, usedforsecurity=False).hexdigest() == blob))
            digest = actual
            if name == INDEX:
                index = raw
            if name in ("config.json", "tokenizer_config.json"):
                obj = json.loads(raw, object_pairs_hook=unique)
                need(not obj.get("auto_map") and not obj.get("quantization_config"),
                     "暂不加载自定义代码或量化配置")
                if name == "tokenizer_config.json":
                    need(obj.get("chat_template"), "缺少内置对话模板")
                else:
                    from .deploy_memory import geometry
                    layout = geometry(obj)
                    context = obj.get("max_position_embeddings")
                    need(type(context) is int and context >= 4096, "模型上下文不足或不可核实")
        files[name] = dict(bytes=size, blob=blob, sha256=digest)
    validate_files(files)
    if INDEX in files:
        check_index(index, files)
    counts = meta.get("safetensors") or {}
    count = counts.get("total")
    need(count is None or (type(count) is int and 0 < count < 2**51), "模型参数量无效")
    extra = {"hub_base": custom_hub} if custom_hub else {}
    return dict(repo=repo, commit=rev, license=license_id, files=files,
                geometry=layout, weight_floor=2*count if count is not None else 0, **extra)
