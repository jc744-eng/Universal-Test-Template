"""Only these fixed functions may be sent to a dedicated CPython kernel. No project code."""


def prepare(data):
    import hashlib
    import os
    import pathlib
    import shutil
    import time

    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      HF_HUB_DISABLE_IMPLICIT_TOKEN="1")
    import psutil
    import torch
    import transformers
    from huggingface_hub import try_to_load_from_cache

    plan = data["model"]
    folder = pathlib.Path.cwd()
    capacity = max(plan["disk_bytes"], 2 * sum(item["bytes"] for item in plan["files"].values()))
    if folder.name != data["directory"] or shutil.disk_usage(folder).free < capacity:
        raise RuntimeError("disk")
    device = plan["device"]
    if device == "cpu":
        available = psutil.virtual_memory().available
        hardware = "cpu"
    else:
        available = torch.cuda.mem_get_info(device)[0]
        hardware = torch.cuda.get_device_name(device)
    if available < plan["memory_bytes"]:
        raise RuntimeError("memory")
    root = folder / "snapshot"
    root.mkdir(exist_ok=False)

    def remaining():
        seconds = data["cutoff"] - time.time()
        if seconds <= 0:
            raise TimeoutError()
        return min(15, seconds)

    def verified_copy(stream, target, item):
        left = item["bytes"]
        digest = hashlib.sha256()
        with target.open("xb") as f:
            while True:
                remaining()
                block = stream.read(min(1024 * 1024, left + 1))
                if not block:
                    break
                left -= len(block)
                if left < 0:
                    raise ValueError("size")
                digest.update(block)
                f.write(block)
        if left or digest.hexdigest() != item["sha256"]:
            raise ValueError("manifest")

    def public_file(name, target, item):
        # Public HF HTTPS only. No credentials, cookies, proxy, netrc or automatic retries.
        import requests
        import urllib.parse as urls
        url = "https://huggingface.co/" + plan["repo"] + "/resolve/" + plan["commit"] + "/" + name
        with requests.Session() as client:
            client.trust_env = False
            for _ in range(5):
                parts = urls.urlsplit(url)
                host = parts.hostname or ""
                if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                        or parts.port not in (None, 443) or "\\" in url or
                        not (host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co")))):
                    raise ValueError("redirect")
                client.cookies.clear()
                with client.get(url, timeout=remaining(), stream=True, allow_redirects=False,
                                headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        url = urls.urljoin(url, response.headers["location"])
                        continue
                    if response.status_code != 200:
                        raise ValueError("download")
                    verified_copy(response.raw, target, item)
                    return
            raise ValueError("redirect")

    for name, item in plan["files"].items():
        remaining()
        if plan["source"] == "cache":
            cached = try_to_load_from_cache(plan["repo"], name, revision=plan["commit"])
            if not isinstance(cached, str):
                raise ValueError("cache_miss")
            with open(cached, "rb") as stream:
                verified_copy(stream, root / name, item)
        else:
            public_file(name, root / name, item)
    # Reject local shard references outside the approved manifest.
    import json
    for index in root.glob("*.index.json"):
        mapping = json.loads(index.read_text("utf8"))["weight_map"]
        if not all(v in plan["files"] and v.endswith(".safetensors") for v in mapping.values()):
            raise ValueError("index")
    return dict(source=plan["source"], verified=len(plan["files"]), hardware=hardware,
                torch=str(torch.__version__), transformers=str(transformers.__version__))


def load(data):
    """Self-contained kernel step. Never give a loader the mutable preparation path."""
    import hashlib
    import json
    import os
    import pathlib
    import secrets
    import shutil
    import stat
    import time

    cwd = pathlib.Path.cwd()
    source = cwd / "snapshot"
    files = data["model"]["files"]

    def deadline():
        if cwd.name != data["directory"] or time.time() >= data["cutoff"]:
            raise ValueError("expired")

    def signature(entry, directory=False):
        kind = stat.S_ISDIR if directory else stat.S_ISREG
        if (not kind(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 1024
                or not directory and entry.st_nlink != 1):
            raise ValueError("snapshot link or type")
        return (entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size,
                entry.st_mtime_ns, entry.st_ctime_ns)

    def inventory(folder):
        deadline()
        start = signature(folder.lstat(), True)
        names = {entry.name for entry in folder.iterdir()}
        if names != files.keys():
            raise ValueError("snapshot membership")
        marks = {}
        for name in names:
            if not name or any(c in name for c in "/\\:") or name in (".", ".."):
                raise ValueError("snapshot path")
            marks[name] = signature((folder / name).lstat())
            if marks[name][3] != files[name]["bytes"]:
                raise ValueError("snapshot size")
        if signature(folder.lstat(), True) != start:
            raise ValueError("snapshot changed")
        return start, marks

    def read_verified(path, expected, output=None):
        # Bind the opened file to its lstat identity, including on systems without O_NOFOLLOW.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        if signature(path.lstat()) != expected:
            raise ValueError("snapshot changed")
        total = 0
        digest = hashlib.sha256()
        index = bytearray() if path.name.endswith(".index.json") else None
        with os.fdopen(os.open(path, flags), "rb") as opened:
            opened_mark = signature(os.fstat(opened.fileno()))
            # Some Windows runtimes give path stat and fd stat different ctime
            # semantics. Compare ctime within each API, not across the two.
            if opened_mark[:5] != expected[:5]:
                raise ValueError("snapshot rebound")
            while True:
                deadline()
                chunk = opened.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > expected[3]:
                    raise ValueError("snapshot size")
                digest.update(chunk)
                if output is not None:
                    output.write(chunk)
                if index is not None:
                    index.extend(chunk)
            if signature(os.fstat(opened.fileno())) != opened_mark or signature(path.lstat()) != expected:
                raise ValueError("snapshot changed")
        if total != expected[3] or digest.hexdigest() != files[path.name]["sha256"]:
            raise ValueError("snapshot hash")
        if index is not None:
            def unique(items):
                value = dict(items)
                if len(value) != len(items):
                    raise ValueError("duplicate index key")
                return value
            document = json.loads(index, object_pairs_hook=unique)
            refs = document.get("weight_map") if type(document) is dict else None
            if not isinstance(refs, dict) or not refs or any(
                    type(v) is not str or v not in files or not v.endswith(".safetensors")
                    for v in refs.values()):
                raise ValueError("snapshot shard")

    original = inventory(source)
    if shutil.disk_usage(cwd).free < sum(item["bytes"] for item in files.values()):
        raise RuntimeError("disk")
    # Keep this copy in the already authorized private directory. No remote cleanup.
    root = cwd / ("load_" + secrets.token_hex(16))
    root.mkdir(mode=0o700, exist_ok=False)
    root_id = signature(root.lstat(), True)[:2]
    for name, mark in original[1].items():
        if signature(root.lstat(), True)[:2] != root_id:
            raise ValueError("load directory changed")
        with (root / name).open("xb") as out:
            read_verified(source / name, mark, out)
            out.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o400)
    if os.name == "posix":
        root.chmod(0o500)
    pinned = inventory(root)
    if pinned[0][:2] != root_id:
        raise ValueError("load directory changed")
    for name, mark in pinned[1].items():
        read_verified(root / name, mark)

    def confirm():
        if inventory(source) != original or inventory(root) != pinned:
            raise ValueError("snapshot changed")
        deadline()

    import transformers
    from transformers import AutoModelForCausalLM, AutoTokenizer
    options = dict(local_files_only=True, trust_remote_code=False)
    confirm()
    config = transformers.AutoConfig.from_pretrained(root, **options)
    if getattr(config, "quantization_config", None) or getattr(config, "auto_map", None):
        raise ValueError("unsupported loader")
    confirm()
    tokenizer = AutoTokenizer.from_pretrained(root, **options)
    confirm()
    model = AutoModelForCausalLM.from_pretrained(root, use_safetensors=True, config=config, **options)
    confirm()
    model.to(data["model"]["device"]).eval()
    confirm()
    return tokenizer, model


def infer(data, loaded):
    import hashlib
    import time
    import torch
    tokenizer, model = loaded
    text = data["challenge"]
    inputs = tokenizer(text, return_tensors="pt").to(model.device)
    if time.time() >= data["cutoff"]:
        raise TimeoutError()
    with torch.inference_mode():
        result = model.generate(**inputs, max_new_tokens=1, num_return_sequences=1, do_sample=False)
    if result.shape != (1, inputs["input_ids"].shape[1] + 1):
        raise ValueError("output")
    token = int(result[0, -1])
    return dict(input_digest=hashlib.sha256(text.encode()).hexdigest(), output_token=token)
