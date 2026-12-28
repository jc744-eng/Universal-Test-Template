"""Verified safetensors loader for an attended, private GPU workspace."""
import hashlib, ipaddress, json, os, re, shutil, stat
from pathlib import Path
from urllib.parse import urljoin, urlsplit

def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)

def emit(*items):
    print("UTT1", *items, flush=True)

def _is_ip_literal(host):
    try:
        ipaddress.ip_address(str(host or "").strip("[]"))
        return True
    except ValueError:
        return False

def _host_allowed(host, hub_base=None):
    if hub_base:
        target = (urlsplit(hub_base).hostname or "").lower()
        if not target:
            return False
        if _is_ip_literal(target):
            return host == target
        return host == target or host.endswith("." + target)
    return host == "huggingface.co" or host.endswith((".hf.co", ".huggingface.co"))


def public_read(url, consume, *, hub_base=None):
    import requests
    with requests.Session() as http:
        http.trust_env = False
        for hop in range(6):
            p = urlsplit(url)
            try:
                req_port = p.port
            except ValueError:
                require(False, "redirect")
            h = (p.hostname or "").lower()
            hub_port = urlsplit(hub_base).port if hub_base else None
            allowed_ports = (hub_port,) if hub_port not in (None, 443) else (None, 443)
            require(p.scheme == "https" and p.username is None and p.password is None
                    and "@" not in p.netloc and req_port != 0 and req_port in allowed_ports
                    and "\\" not in url and _host_allowed(h, hub_base), "redirect")
            http.cookies.clear()
            with http.get(url, allow_redirects=False, stream=True, timeout=(8,30),
                          headers={"Accept-Encoding":"identity"}) as response:
                if response.status_code in (301,302,303,307,308):
                    url = urljoin(url, response.headers["location"])
                    continue
                emit("http", response.status_code)
                require(response.status_code == 200, "http")
                return consume(response.raw)
        raise ValueError("redirects")

def get_public(url, out, item, *, hub_base=None):
    if hub_base:
        return public_read(url, lambda stream: verify(stream, item, out), hub_base=hub_base)
    return public_read(url, lambda stream: verify(stream, item, out))


def verify(src, item, out=None):
    digest = hashlib.sha256()
    left = item["bytes"]
    while True:
        part = src.read(min(1024**2, left+1))
        if not part:
            break
        left -= len(part)
        require(left >= 0, "length")
        digest.update(part)
        if out:
            out.write(part)
    require(left == 0 and digest.hexdigest() == item["sha256"], "digest")

def cached(path):
    # Check only fixed filenames in the selected public repository.
    for entry in [*reversed(path.parents), path]:
        if entry.is_symlink() or getattr(entry,"is_junction",lambda:False)() or not entry.exists():
            return False
    return stat.S_ISREG(path.lstat().st_mode) and path.lstat().st_nlink == 1

def stage(m, root, cache, allow_fetch):
    repo, rev = m["repo"], m["commit"]
    require(re.fullmatch(r"[\w-]+/[\w.-]+",repo) and not repo.endswith("/..")
            and not repo.endswith("/.") and re.fullmatch("[a-f0-9]{40}",rev),"revision")
    from .deploy_spec import validate_files
    validate_files(m["files"])
    for name,item in m["files"].items():
        require(re.fullmatch("[0-9a-f]{40}",item["blob"]) and re.fullmatch("[0-9a-f]{64}",item["sha256"])
                and type(item["bytes"]) is int and item["bytes"] > 0, "manifest")
        source = next((f for f in (cache/"blobs"/item["sha256"], cache/"blobs"/item["blob"],
                      cache/"snapshots"/rev/name) if cached(f)),None)
        emit("file",name,"cache" if source else "missing")
        with (root/name).open("xb") as out:
            if source:
                with os.fdopen(os.open(source, os.O_RDONLY | getattr(os,"O_NOFOLLOW",0)), "rb") as src:
                    verify(src,item,out)
            else:
                require(allow_fetch is True, "no_download")
                hub = m.get("hub_base")
                base = (hub or "https://huggingface.co").rstrip("/")
                if hub:
                    get_public(f"{base}/{repo}/resolve/{rev}/{name}",out,item,hub_base=hub)
                else:
                    get_public(f"{base}/{repo}/resolve/{rev}/{name}",out,item)
        (root/name).chmod(0o400)
    for name,item in m["files"].items():
        with (root/name).open("rb") as src:
            verify(src,item)
        if name in ("config.json","tokenizer_config.json"):
            spec=json.loads((root/name).read_bytes())
            require(not spec.get("auto_map") and not spec.get("quantization_config"),"custom")
    if "model.safetensors.index.json" in m["files"]:
        from .deploy_spec import check_index
        check_index((root/"model.safetensors.index.json").read_bytes(), m["files"])
    emit("verified",len(m["files"]))


class GPU:
    simulated = False

    def __init__(self, directory, raw, expected, device, dtype, download, *, memory_guard=None):
        self.manifest=hashlib.sha256(raw).hexdigest()
        require(self.manifest==expected,"manifest_digest")
        m=json.loads(raw)
        self.model,self.revision=m["repo"],m["commit"]
        require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9._-]*",self.model)
                and re.fullmatch("[0-9a-f]{40}",self.revision),"identity")
        os.environ.update(HF_HOME=str(directory/"hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                          HF_HUB_DISABLE_IMPLICIT_TOKEN="1",HF_HUB_DISABLE_TELEMETRY="1",
                          TOKENIZERS_PARALLELISM="false",TRANSFORMERS_VERBOSITY="error")
        import torch
        import transformers
        self.torch=torch
        require(torch.cuda.is_available() and torch.cuda.device_count()==1,"gpu")
        self.dev=torch.device("cuda:0")
        props=torch.cuda.get_device_properties(self.dev)
        self.device=props.name
        require(self.device==device,"device_mismatch")
        emit("device",self.device,torch.__version__,transformers.__version__)
        self.dtype=dtype
        precision={"bfloat16":torch.bfloat16,"float16":torch.float16}[dtype]
        size=sum(f["bytes"] for f in m["files"].values())
        require(torch.cuda.mem_get_info(self.dev)[0]>=size+1024**3 and
                shutil.disk_usage(directory).free>=size+128*1024**2,"capacity")
        self.memory_guard = memory_guard
        if memory_guard:
            memory_guard(torch.cuda, self.dev)
        root=directory/"snapshot"
        root.mkdir(mode=0o700)
        cache=Path.home()/".cache"/"huggingface"/"hub"/("models--"+self.model.replace("/","--"))
        stage(m,root,cache,download)
        options=dict(local_files_only=True,trust_remote_code=False)
        self.tokenizer=transformers.AutoTokenizer.from_pretrained(str(root),**options)
        require(torch.cuda.mem_get_info(self.dev)[0]>=size+1024**3,"memory")
        if memory_guard:
            memory_guard(torch.cuda, self.dev)
        self.net=transformers.AutoModelForCausalLM.from_pretrained(
            str(root),use_safetensors=True,torch_dtype=precision,**options)
        if memory_guard:
            memory_guard(torch.cuda, self.dev)
        self.net.to(self.dev).eval()
        torch.cuda.synchronize()
        params=list(self.net.parameters())
        require(params and all(t.device==self.dev for t in params+list(self.net.buffers()))
                and all(t.dtype==precision for t in params if t.is_floating_point()),"placement")
        emit("loaded",sum(t.numel() for t in params),self.device,dtype)

    def generate(self,prompt,limit,started):
        tok,torch=self.tokenizer,self.torch
        text=tok.apply_chat_template([dict(role="user",content=prompt)],
                                    tokenize=False,add_generation_prompt=True)
        inputs=tok(text,return_tensors="pt",add_special_tokens=False).to(self.dev)
        n=inputs["input_ids"].shape[1]
        with torch.inference_mode():
            started()
            out=self.net.generate(**inputs,do_sample=False,num_beams=1,num_return_sequences=1,
                                  max_new_tokens=limit,return_dict_in_generate=False)
        torch.cuda.synchronize()
        require(out.device==self.dev and out.shape[0]==1 and n<out.shape[1]<=n+limit
                and torch.equal(out[0,:n],inputs["input_ids"][0]),"shape")
        values=out[0,n:].tolist()
        answer=tok.decode(values,skip_special_tokens=True).strip()
        eos=self.net.generation_config.eos_token_id
        ended=values[-1] in (eos if isinstance(eos,list) else [eos])
        reason="length" if len(values)==limit and not ended else "stop"
        return answer,n,len(values),reason

