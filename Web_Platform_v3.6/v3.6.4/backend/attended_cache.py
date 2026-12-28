"""File handling for the isolated Linux Jupyter worker. No browser-supplied paths."""
CACHE_SOURCE = r'''
import contextlib

# Capture the user's original Hub paths before Transformers is switched to a temporary offline HOME.
def _hub_places():
    home = Path.home()
    places = []
    for key, sub in (("HF_HUB_CACHE",""),("HUGGINGFACE_HUB_CACHE",""),("HF_HOME","hub"),
                     ("XDG_CACHE_HOME","huggingface/hub")):
        if os.environ.get(key):
            p = Path(os.environ[key]) / sub
            if p.is_absolute() and ".." not in p.parts and len(p.parts) >= 3 and len(p.parts) <= 32:
                places.append(p)
    return tuple(dict.fromkeys([*places, home/".cache"/"huggingface"/"hub"]))

_HUB_PLACES = _UTT_STATE.setdefault("hub_places_v4", _hub_places())
_SAFE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}")
_PIN = re.compile(r"[0-9a-f]{40}")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_DIR_FLAGS = os.O_RDONLY | getattr(os,"O_DIRECTORY",0) | getattr(os,"O_NOFOLLOW",0)
_IGNORED = re.compile(r"^(research|experiment|data|local-only|node_modules|\.git)$", re.I)


def _valid_component(s):
    return (isinstance(s,str) and _SAFE_ID.fullmatch(s) and ".." not in s and not _IGNORED.fullmatch(s)
            and not re.search(r"hf_|sk-|AKIA|secret|password|token=", s, re.I))


def _known_file(name):
    return name in _REQUIRED | _OPTIONAL | {_INDEX, _SINGLE} or bool(_SHARD.fullmatch(name))


def _signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_uid


@contextlib.contextmanager
def _open_dir(path, *, owned=False):
    """Never follow a link, even if an ancestor is swapped between listing and opening."""
    path = Path(path)
    _req(path.is_absolute() and ".." not in path.parts and len(path.parts) <= 48, "模型目录无效")
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            parent, fd = fd, os.open(part,_DIR_FLAGS,dir_fd=fd)
            os.close(parent)
        st = os.fstat(fd)
        if owned:
            _req(_can_delete(st), "目录不属于当前用户、只读或允许其他用户写入。请在工作区核查权限。")
        yield fd
    finally:
        os.close(fd)


def _can_delete(st):
    return st.st_uid == os.getuid() and st.st_mode & 0o300 == 0o300 and not st.st_mode & 0o022


def _regular(st):
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0


def _identity(m):
    return hashlib.sha256(json.dumps([m["repo"],m["commit"]]).encode()).hexdigest()


def _safe_parts(m):
    parts = m["repo"].split("/")
    _req(len(parts)==2 and all(_valid_component(n) for n in parts) and _PIN.fullmatch(m["commit"]), "模型名或提交号无效")
    return (*parts, m["commit"])


def _workspace(m):
    return Path.home().joinpath("UTT-Models", *_safe_parts(m))


def _legacy(m):
    return Path.home()/".utt-v4-cache"/_identity(m)


def _user_library(m):
    owner, name, version = _safe_parts(m)
    base = Path.home()/"models"/owner/name
    return (base/version, base)


def _directories(m):
    yield "workspace", _workspace(m)
    yield "legacy", _legacy(m)
    for folder in _user_library(m):
        yield "library", folder
    for hub in _HUB_PLACES:
        yield "hub", hub/("models--"+m["repo"].replace("/","--"))


def _matching_file(m, name, item):
    """Match exact planned object IDs and lengths. Actual content is verified on every read."""
    _req(_known_file(name), "未登记的模型文件")
    for origin, folder in _directories(m):
        if origin=="hub":
            candidates = [folder/"blobs"/v for v in (item.get("sha256"), item.get("blob")) if v and _OID.fullmatch(v)]
            candidates.append(folder/"snapshots"/m["commit"]/name)
        else:
            candidates = [folder/name]
        for path in candidates:
            try:
                with _open_dir(path.parent) as fd:
                    st=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
                    if _regular(st) and st.st_size == item["bytes"]:
                        return origin, path, _signature(st)
            except OSError:
                continue
    return None


@contextlib.contextmanager
def _source_file(source):
    _, path, signature=source
    with _open_dir(path.parent) as fd:
        flags=os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name,flags,dir_fd=fd),"rb") as src:
            st=os.fstat(src.fileno())
            _req(_regular(st) and _signature(st)==signature, "模型文件已变化，请重新预检")
            yield src
            _req(_signature(os.fstat(src.fileno()))==signature, "读取期间模型文件变化，请重新预检")


def _presence(m):
    hits={}
    for name,item in m["files"].items():
        match = _matching_file(m, name, item)
        if match:
            hits[name]=match
    copied=sum(m["files"][k]["bytes"] for k in hits)
    total=sum(row["bytes"] for row in m["files"].values())
    retain=sum(row["bytes"] for k,row in m["files"].items() if k not in hits or hits[k][0]!="workspace")
    return hits, dict(reusable_files=len(hits), reusable_bytes=copied, missing_files=len(m["files"])-len(hits),
                      missing_bytes=total-copied, retained_bytes=total-retain, retain_bytes=retain,
                      cache_sources=sorted({x[0] for x in hits.values()}))


@contextlib.contextmanager
def _cache_slot(m, *, create=True):
    import fcntl
    home = Path.home()
    with _open_dir(home) as base:
        desc = []
        try:
            parent = base
            for part in ("UTT-Models", *_safe_parts(m)):
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=parent)
                    except FileExistsError:
                        pass
                fd=os.open(part,_DIR_FLAGS,dir_fd=parent)
                desc.append(fd)
                st=os.fstat(fd)
                _req(st.st_uid==os.getuid() and not st.st_mode & 0o077, "UTT-Models 目录权限异常，请核实是否为本人私有目录")
                parent=fd
            fcntl.flock(parent,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield parent
        finally:
            for fd in reversed(desc):
                os.close(fd)


def _slot_scan(fd, manifest):
    found={}
    for name in os.listdir(fd):
        _req(name in manifest["files"] and _known_file(name), "缓存含未登记文件，拒绝修改")
        st=os.stat(name,dir_fd=fd,follow_symlinks=False)
        _req(_regular(st) and st.st_uid==os.getuid() and st.st_size==manifest["files"][name]["bytes"],"缓存文件异常，请先在云端模型列表核实")
        found[name]=_signature(st)
    return found


def _store_cache(m,snap):
    with _cache_slot(m) as fd:
        existing=_slot_scan(fd,m)
        todo=[(n,x) for n,x in m["files"].items() if n not in existing]
        total=sum(item["bytes"] for _,item in todo)
        done=0
        for i,(name,item) in enumerate(todo,1):
            _req(_known_file(name), "模型文件名不受支持")
            with (snap/name).open("rb") as src:
                dst=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400,dir_fd=fd)
                started=os.fstat(dst)
                try:
                    with os.fdopen(dst,"wb") as out:
                        _verify_stream(src,item,out,("cache",done,total,i,len(todo),name))
                except BaseException:
                    cur=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    if (cur.st_dev,cur.st_ino)==(started.st_dev,started.st_ino):
                        os.unlink(name,dir_fd=fd)
                    raise
            done+=item["bytes"]

def _hub_object(folder, leaf, fd):
    link=os.readlink(leaf,dir_fd=fd)
    m=re.fullmatch(r"\.\./\.\./blobs/([a-f0-9]{40}|[a-f0-9]{64})",link)
    _req(m,"快照含非标准链接，拒绝处理")
    return folder.parent.parent/"blobs"/m[1]


def _model_entries(kind, folder):
    """Only recognize the standard public-weight layout. Ignore readmes and other user files."""
    files={}
    with _open_dir(folder) as fd:
        for entry in os.scandir(fd):
            name=entry.name
            if not _known_file(name):
                continue
            _req(len(files)<272,"模型文件数量超限")
            st=os.stat(name,dir_fd=fd,follow_symlinks=False)
            target=None
            if kind=="hub" and stat.S_ISLNK(st.st_mode):
                target=_hub_object(folder,name,fd)
                with _open_dir(target.parent) as parent:
                    st2=os.stat(target.name,dir_fd=parent,follow_symlinks=False)
            else:
                st2=st
            _req(_regular(st2), "含未受支持的模型文件，请到工作区核查")
            files[name]=(_signature(st),_signature(st2),target)
    return files


def _candidates(hints,stats):
    deadline=time.monotonic()+6.0
    def dirs(path):
        try:
            with _open_dir(path) as fd, os.scandir(fd) as names:
                for item in names:
                    stats["visited"]+=1
                    if stats["visited"]>3000 or time.monotonic()>deadline:
                        stats["limited"]=True
                        return
                    if item.is_dir(follow_symlinks=False) and not _IGNORED.fullmatch(item.name):
                        yield item.name
        except FileNotFoundError:
            pass
        except (OSError,RuntimeError):
            stats["skipped"]+=1
    home=Path.home()
    known={}
    for m in hints:
        if m:
            known[_identity(m)]=(m["repo"], m["commit"])
    for kind,root in (("workspace",home/"UTT-Models"), ("library",home/"models")):
        for owner in dirs(root):
            if not _valid_component(owner):
                continue
            for name in dirs(root/owner):
                if not _valid_component(name):
                    continue
                repo=owner+"/"+name
                base=root/owner/name
                if kind=="library":
                    yield kind,base,repo,""
                for commit in dirs(base):
                    if _PIN.fullmatch(commit):
                        known[_identity(dict(repo=repo,commit=commit))]=(repo,commit)
                        yield kind,base/commit,repo,commit
    for hub in _HUB_PLACES:
        for folder in dirs(hub):
            parts=folder.split("--")
            if len(parts)!=3 or parts[0]!="models" or not all(_valid_component(n) for n in parts[1:]):
                continue
            repo="/".join(parts[1:])
            base=hub/folder/"snapshots"
            for commit in dirs(base):
                if _PIN.fullmatch(commit):
                    known[_identity(dict(repo=repo,commit=commit))]=(repo,commit)
                    yield "hub",base/commit,repo,commit
    root=home/".utt-v4-cache"
    for folder in dirs(root):
        if re.fullmatch("[0-9a-f]{64}",folder):
            repo, commit = known.get(folder, ("",""))
            yield "legacy",root/folder,repo,commit


def _model_key(kind,folder):
    return hashlib.sha256((kind+"\0"+str(folder)).encode()).hexdigest()


def _entry_info(kind,folder,repo,commit,items):
    names=set(items)
    if not names or not any(n.endswith(".safetensors") for n in names):
        return
    weight_names=names-_REQUIRED-_OPTIONAL
    split=sorted(n for n in names if _SHARD.fullmatch(n))
    shapes=weight_names=={_SINGLE} or bool(
        _INDEX in names and split and _SINGLE not in names and len(split)<=256 and
        all(v==f"model-{i:05d}-of-{len(split):05d}.safetensors" for i,v in enumerate(split,1)))
    owned=all(st[5]==os.getuid() and blob[5]==os.getuid() for st,blob,_ in items.values())
    with _open_dir(folder) as fd:
        owned=owned and _can_delete(os.fstat(fd))
    row=dict(key=_model_key(kind,folder),source=kind,repo=repo,commit=commit,
             location=folder.name[:12] if kind=="legacy" else "",
             size=sum(row[1][2] for row in items.values()),count=len(names),
             layout_complete=bool(_REQUIRED<=names and shapes),owned=owned)
    if kind=="legacy":
        # Public repo/commit digest, independent of the path-derived operation key.
        row["legacy_id"]=folder.name
    return row


def _shared_blobs(folder,targets):
    # Standard Hub snapshots may share the exact same blob. Never unlink a referenced object.
    shared=set()
    if not targets:
        return shared
    with _open_dir(folder.parent,owned=True) as fd,os.scandir(fd) as snapshots:
        budget=10000
        for snap in snapshots:
            _req(_PIN.fullmatch(snap.name) and snap.is_dir(follow_symlinks=False), "存在非标准快照目录，无法核对共享文件")
            with _open_dir(folder.parent/snap.name,owned=True) as sid,os.scandir(sid) as entries:
                for entry in entries:
                    budget-=1
                    _req(budget>=0 and not entry.is_dir(follow_symlinks=False),"快照目录复杂，请到工作区核对共享文件")
                    if not entry.is_symlink() or (snap.name==folder.name and _known_file(entry.name)):
                        continue
                    path=_hub_object(folder,entry.name,sid)
                    if path in targets:
                        shared.add(path)
    return shared


def _delete_version(kind,folder,info,ticket):
    import fcntl
    _req(not _UTT_STATE.get("loaded"), "请先卸载模型再管理云端文件")
    _req(info["owned"],"云端文件所有者不一致，拒绝删除")
    with contextlib.ExitStack() as stack:
        fd=stack.enter_context(_open_dir(folder,owned=True))
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        items=_model_entries(kind,folder)
        targets={b:bs for _,bs,b in items.values() if b}
        shared=_shared_blobs(folder,targets)
        exclusive={k:v for k,v in targets.items() if k not in shared}
        plan=[(fd,name,items[name][0]) for name in sorted(items)]
        if exclusive:
            bd=stack.enter_context(_open_dir(folder.parent.parent/"blobs",owned=True))
            plan.extend((bd,p.name,exclusive[p]) for p in sorted(exclusive))
        _req(items and len(items)==info["count"] and all(st[5]==os.getuid() for _,_,st in plan),
             "文件已变化，请刷新列表")
        # Include path identities, inode, owner, size and timestamps, including retained shared objects.
        identity=(info["key"],_signature(os.fstat(fd)),
                  [(n,a,b,t.name if t else "") for n,(a,b,t) in sorted(items.items())],
                  sorted(p.name for p in shared))
        signature=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if not ticket:
            size=sum(st[2] for name,(st,_,target) in items.items() if not target)+sum(st[2] for st in exclusive.values())
            return dict(ok=True,version=info,signature=signature,shared=len(shared),size=size,count=len(items))
        _req(ticket==signature,"模型目录、文件或共享状态已变化，请刷新后重新确认")
        def check(d,n,st):
            curr=os.stat(n,dir_fd=d,follow_symlinks=False)
            _req(_signature(curr)==st and curr.st_nlink==1 and curr.st_uid==os.getuid(),"文件在删除前发生变化")
        for row in plan:
            check(*row)
        for d,n,st in plan:
            check(d,n,st)
            os.unlink(n,dir_fd=d)
        # Do not recurse. Keep references and any user files outside this allowlist.
        try:
            with _open_dir(folder.parent,owned=True) as parent:
                if os.path.samestat(os.fstat(fd), os.stat(folder.name,dir_fd=parent,follow_symlinks=False)):
                    os.rmdir(folder.name,dir_fd=parent)
        except (OSError,RuntimeError):
            pass
        _UTT_STATE["prepared"]=None
        return dict(ok=True,removed=len(items),shared=len(shared))


def utt_model_files(key="",ticket="",hints=()):
    stats={"visited":0,"limited":False,"skipped":0}
    rows=[]
    prep=_UTT_STATE.get("prepared") or {}
    hints=(*hints,prep.get("manifest"))
    for kind,folder,repo,commit in _candidates(hints,stats):
        if key and _model_key(kind,folder)!=key:
            continue
        try:
            items=_model_entries(kind,folder)
            info=_entry_info(kind,folder,repo,commit,items)
        except (OSError,RuntimeError):
            stats["skipped"]+=1
            continue
        if not info:
            continue
        if key:
            return _delete_version(kind,folder,info,ticket)
        if len(rows)>=64:
            stats["limited"]=True
            break
        rows.append(info)
    _req(not key, "该版本不存在或文件已发生变化，请刷新已有模型")
    rows.sort(key=lambda r:(r["repo"].lower(),r["commit"],r["source"]))
    return dict(ok=True,models=rows,limited=stats["limited"],skipped=stats["skipped"])
'''
