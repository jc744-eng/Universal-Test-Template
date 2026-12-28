"""v3.4.4 云端模型受管操作的远端 Worker（经 AUP 受控实例 Kernel 执行）。

设计约束：
- 仅使用 Python 标准库；真实 GPU 验证时才在受控实例内导入 torch/transformers。
- 受管缓存根固定为 Jupyter 根目录下的 `utt_cloud_model_cache`；写入仅限该目录内
  `models--<owner>--<name>/{snapshots/<revision>,blobs}`，拒绝符号链接越界与未知文件。
- 下载逐文件写入 `<file>.utt_part`，记录 SHA-256 并在完成后原子落入 blobs 与快照链接；
  任何大小/哈希不一致都不得进入 CACHED。
- 删除前完整扫描其他快照的共享引用；扫描/枚举/遍历任一失败都会拒绝删除（fail-closed），
  共享 blob 保留不删；执行前逐项复核类型/大小/时间/所有权。
- 进度输出 `AUP_PROGRESS <json>`，最终结果 `AUP_RESULT <json>` 由服务端收集。
- 不读取/输出任何 Token；配置仅包含受管模型信息与受管缓存参数。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

SCHEMA = 1
PART_SUFFIX = ".utt_part"
DEFAULT_CACHE_DIR_NAME = "utt_cloud_model_cache"
DEFAULT_OP_ROOT = "aup_model_ops"
MAX_SCAN_ENTRIES = 20000
MAX_INSPECT_FILES = 400
READ_CHUNK = 256 * 1024
DISK_SAFETY_MARGIN = 16 * 1024 * 1024
USER_AGENT = "UniversalTestTemplate-CloudModel-Worker/3.5.0"

OFFLINE_ATTESTATION = "live_path_offline_substitute_no_real_gpu"
REAL_ATTESTATION = "live_aup_real_gpu"

CACHE_STATE_LABELS = {
    "NOT_DOWNLOADED": "未下载", "DOWNLOADING": "下载中", "PARTIAL": "部分下载",
    "CACHED": "缓存完整", "CORRUPTED": "缓存损坏", "MISSING": "缓存丢失",
    "DELETING": "删除中", "ERROR": "检查失败", "UNKNOWN": "未知",
}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _wall_time() -> float:
    return time.time()


def _mono_time() -> float:
    return time.monotonic()


_REPARSE_ATTR = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _is_reparse_stat(st: os.stat_result) -> bool:
    """Windows 目录联接/重解析点检测（os.path.islink 对 junction 返回 False）。"""
    try:
        attrs = int(getattr(st, "st_file_attributes", 0) or 0)
        if attrs & _REPARSE_ATTR:
            return True
        tag = int(getattr(st, "st_reparse_tag", 0) or 0)
        if tag:
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _is_link_or_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or _is_reparse_stat(st)


def _emit_progress(event: dict[str, Any]) -> None:
    payload = {"source": "cloud_model_worker", "at": _now()}
    payload.update(event)
    try:
        print("AUP_PROGRESS " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)
    except Exception:  # noqa: BLE001
        pass


def _emit_result(result: dict[str, Any]) -> None:
    payload = dict(result)
    payload.setdefault("schema", SCHEMA)
    payload.setdefault("source", "cloud_model_worker")
    payload.setdefault("timestamp", _now())
    try:
        print("AUP_RESULT " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)
    except Exception:  # noqa: BLE001
        pass


class WorkerError(Exception):
    def __init__(self, code: str, message: str, *, state: str = "FAILED",
                 extra: dict[str, Any] | None = None, fatal: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.state = state
        self.extra = dict(extra or {})
        self.fatal = fatal


class _WorkerTimeout(WorkerError):
    def __init__(self, message: str = "达到本次操作运行时间上限，已停止后续写入。") -> None:
        super().__init__("RUNTIME_LIMIT_REACHED", message, state="FAILED")


class _RedirectBlocked(Exception):
    pass


def _safe_rel_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 500:
        return False
    if value.startswith(("/", "\\")) or "\\" in value or "\x00" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return True


def _is_within(child: str, parent: str) -> bool:
    try:
        child_n = os.path.normcase(os.path.abspath(child))
        parent_n = os.path.normcase(os.path.abspath(parent))
        return os.path.commonpath([child_n, parent_n]) == parent_n and child_n != parent_n
    except (ValueError, OSError):
        return False


def _safe_repo_id(value: Any) -> str:
    repo = str(value or "").strip()
    if len(repo) > 200 or not _REPO_RE.match(repo) or repo.lower().endswith(".git"):
        raise WorkerError("INVALID_MANIFEST", "模型仓库 ID 非法，拒绝执行。")
    return repo


def _safe_revision(value: Any) -> str:
    rev = str(value or "").strip().lower()
    if not _REVISION_RE.match(rev):
        raise WorkerError("INVALID_MANIFEST", "模型 revision 不是固定 40 位 commit SHA，拒绝执行。")
    return rev


def _validate_manifest(config: dict[str, Any]) -> list[dict[str, Any]]:
    raw = config.get("required_files")
    if not isinstance(raw, list) or not raw:
        raise WorkerError("INVALID_MANIFEST", "缺少必需文件清单，拒绝执行。")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise WorkerError("INVALID_MANIFEST", "文件清单项格式非法，拒绝执行。")
        if item.get("present", True) is False:
            continue
        rel = item.get("path")
        if not _safe_rel_path(rel):
            raise WorkerError("INVALID_MANIFEST", "文件清单包含不安全的相对路径，拒绝执行。")
        size = item.get("size")
        sha = str(item.get("sha256") or "").strip().lower()
        if type(size) is not int or size < 0 or not _SHA256_RE.match(sha):
            raise WorkerError(
                "INVALID_MANIFEST",
                f"文件清单缺少有效的固定大小或 SHA-256（{rel}），无法校验完整性，拒绝执行。")
        if rel in seen:
            raise WorkerError("INVALID_MANIFEST", f"文件清单存在重复路径：{rel}")
        seen.add(rel)
        entries.append({"path": rel, "size": int(size), "sha256": sha,
                        "role": str(item.get("role") or "")})
    if not entries:
        raise WorkerError("INVALID_MANIFEST", "没有可校验的必需文件，拒绝执行。")
    entries.sort(key=lambda item: item["path"])
    return entries


def _manifest_digest(entries: list[dict[str, Any]]) -> str:
    material = [{"path": e["path"], "role": e.get("role") or "", "size": e["size"],
                 "sha256": e["sha256"], "present": True} for e in sorted(entries, key=lambda x: x["path"])]
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_context(config: dict[str, Any]) -> dict[str, Any]:
    op_id = str(config.get("operation_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", op_id):
        raise WorkerError("INVALID_CONFIG", "操作 ID 非法。")
    op_root = str(config.get("op_root") or DEFAULT_OP_ROOT)
    cache_dir_name = str(config.get("cache_dir_name") or DEFAULT_CACHE_DIR_NAME)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", cache_dir_name) or cache_dir_name in {".", ".."}:
        raise WorkerError("INVALID_CONFIG", "受管缓存目录名非法。")
    cwd = os.path.abspath(os.getcwd())
    if os.path.basename(cwd) != op_id or os.path.basename(os.path.dirname(cwd)) != op_root:
        raise WorkerError("INVALID_WORKDIR", "远端工作目录不在预期的受管操作目录下，拒绝执行。")
    jupyter_root = os.path.dirname(os.path.dirname(cwd))
    cache_root = os.path.join(jupyter_root, cache_dir_name)
    if not _is_within(cache_root, jupyter_root) or os.path.normcase(cache_root) == os.path.normcase(jupyter_root):
        raise WorkerError("UNSAFE_CACHE_ROOT", "受管缓存根目录路径非法。")
    def _unsafe_managed_path(path: str) -> bool:
        try:
            if not os.path.lexists(path):
                return False
            lst = os.lstat(path)
        except OSError:
            return True
        return _is_link_or_reparse(lst)
    if _unsafe_managed_path(cache_root):
        raise WorkerError("UNSAFE_CACHE_ROOT", "受管缓存根目录是符号链接/重解析点，拒绝执行。")
    repo = _safe_repo_id(config.get("repository_id"))
    revision = _safe_revision(config.get("resolved_revision"))
    repo_dir = os.path.join(cache_root, "models--" + repo.replace("/", "--"))
    snapshots_root = os.path.join(repo_dir, "snapshots")
    snapshot_dir = os.path.join(snapshots_root, revision)
    blobs_dir = os.path.join(repo_dir, "blobs")
    # 受管操作涉及的每一级目录（仓库/快照根/目标快照/blobs）均不得为链接/联接/重解析点
    for probe, label in ((repo_dir, "repository"), (snapshots_root, "snapshots"),
                         (snapshot_dir, "snapshot"), (blobs_dir, "blobs")):
        if _unsafe_managed_path(probe):
            raise WorkerError("UNSAFE_CACHE_STRUCTURE",
                              f"受管缓存目录/文件为符号链接、联接或重解析点（{label}），拒绝执行。")
    return {
        "operation_id": op_id, "jupyter_root": jupyter_root, "cache_root": cache_root,
        "repo": repo, "revision": revision, "repo_dir": repo_dir,
        "snapshots_root": snapshots_root, "snapshot_dir": snapshot_dir,
        "blobs_dir": blobs_dir,
        "cache_dir_name": cache_dir_name,
        "_config": config,
        "simulated": bool(config.get("offline_substitute")),
        "execution_environment": str(config.get("execution_environment")
                                    or ("offline_substitute_cloud" if config.get("offline_substitute")
                                        else "live_aup_cloud")),
    }


def _hash_file(path: str, *, abort_check: Callable[[], None] | None = None,
               config: Mapping[str, Any] | None = None) -> tuple[str, int]:
    """流式 SHA-256（1 MiB 分块），不把大权重整体读入内存；支持截止时间中止与离线测试延迟。"""
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as stream:
        while True:
            if abort_check is not None:
                abort_check()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
            if config is not None:
                delay = _offline_test_faults(config).get("hash_delay_seconds")
                if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay > 0:
                    time.sleep(min(float(delay), 5.0))
            if abort_check is not None:
                abort_check()
    return digest.hexdigest(), total


_OFFLINE_TEST_FAULT_CACHE: dict[str, Any] = {}


def _offline_test_faults(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """离线替代测试环境专用故障注入（仅返回测试配置，不伪造任何成功路径）。"""
    if not isinstance(config, Mapping) or not config.get("offline_substitute"):
        return {}
    if "parsed" not in _OFFLINE_TEST_FAULT_CACHE:
        raw = os.environ.get("UTT_CLOUD_MODEL_WORKER_TEST_FAULTS", "").strip()
        parsed: dict[str, Any] = {}
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    parsed = loaded
            except Exception:  # noqa: BLE001
                parsed = {}
        _OFFLINE_TEST_FAULT_CACHE["parsed"] = parsed
    return _OFFLINE_TEST_FAULT_CACHE["parsed"]


def _integrity_deadline_guard(config: Mapping[str, Any]):
    """由绝对 wall 截止时间与单调时间预算共同约束完整校验/加载；墙钟变更不能延长预算。"""
    wall_raw = config.get("deadline_epoch")
    budget_raw = config.get("time_budget_seconds")
    now_wall = _wall_time()
    now_mono = _mono_time()
    wall_deadline: float | None = None
    candidates: list[float] = []
    if wall_raw is not None:
        if isinstance(wall_raw, bool) or not isinstance(wall_raw, (int, float))                 or not math.isfinite(float(wall_raw)) or float(wall_raw) <= 0:
            raise WorkerError("INVALID_TIME_BUDGET", "操作截止时间非法，拒绝执行模型完整性校验。")
        wall_deadline = float(wall_raw)
        candidates.append(now_mono + max(0.0, wall_deadline - now_wall))
    if budget_raw is not None:
        if isinstance(budget_raw, bool) or not isinstance(budget_raw, (int, float))                 or not math.isfinite(float(budget_raw)) or float(budget_raw) < 0:
            raise WorkerError("INVALID_TIME_BUDGET", "操作剩余时间预算非法，拒绝执行模型完整性校验。")
        candidates.append(now_mono + float(budget_raw))
    mono_deadline = min(candidates) if candidates else None

    def check() -> None:
        if wall_deadline is not None and _wall_time() >= wall_deadline:
            raise WorkerError("MODEL_INTEGRITY_TIMEOUT", "模型完整性校验或加载超过操作安全截止时间，拒绝继续。")
        if mono_deadline is not None and _mono_time() >= mono_deadline:
            raise WorkerError("MODEL_INTEGRITY_TIMEOUT", "模型完整性校验或加载超过操作安全截止时间，拒绝继续。")

    def remaining() -> float | None:
        vals: list[float] = []
        if wall_deadline is not None:
            vals.append(wall_deadline - _wall_time())
        if mono_deadline is not None:
            vals.append(mono_deadline - _mono_time())
        return min(vals) if vals else None

    return check, remaining


_WINAPI_STATE: dict[str, Any] | None = None


def _winapi_state() -> dict[str, Any]:
    """Lazily bind Win32 FileBasicInfo.ChangeTime (100ns ticks) without third-party deps."""
    global _WINAPI_STATE
    if _WINAPI_STATE is not None:
        return _WINAPI_STATE
    import ctypes
    from ctypes import wintypes

    class _FILE_BASIC_INFO(ctypes.Structure):
        # LARGE_INTEGER (8-byte aligned) fields; struct size is 40 bytes on x64.
        _fields_ = [
            ("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
            ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
            ("FileAttributes", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    _WINAPI_STATE = {
        "ctypes": ctypes, "k32": k32, "info": _FILE_BASIC_INFO,
        "invalid": ctypes.c_void_p(-1).value,
    }
    return _WINAPI_STATE


def _windows_change_time_ns(path: str) -> int | None:
    try:
        api = _winapi_state()
        ctypes = api["ctypes"]
        k32 = api["k32"]
        handle = k32.CreateFileW(
            os.fspath(path), 0, 7, None, 3,
            0x02000000 | 0x00200000, None,
        )
        if not handle or handle == api["invalid"]:
            return None
        try:
            info = api["info"]()
            if not k32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                return None
            return int(info.ChangeTime) * 100
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def _lstat_identity(st: os.stat_result, path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    ident = {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns),
             "ctime_ns": int(st.st_ctime_ns), "ino": int(getattr(st, "st_ino", 0) or 0),
             "dev": int(getattr(st, "st_dev", 0) or 0), "mode": int(st.st_mode)}
    if os.name == "nt" and path is not None:
        change_ns = _windows_change_time_ns(os.fspath(path))
        if change_ns is None:
            if not os.path.lexists(os.fspath(path)):
                raise WorkerError("MODEL_FILE_MISSING",
                                  f"受管路径在读取身份期间消失：{os.fspath(path)[:160]}")
            raise WorkerError("MODEL_INTEGRITY_FAILED",
                              "无法读取受管路径的 Windows ChangeTime，拒绝继续。")
    else:
        change_ns = int(st.st_ctime_ns)
    ident["change_time_ns"] = int(change_ns)
    return ident


def _entry_identity(snapshot_dir: str, rel: str, blobs_real: str) -> dict[str, Any]:
    """读取单个登记文件的当前路径/链接/目标属性；越界链接或联接一律拒绝。"""
    if not _safe_rel_path(rel):
        raise WorkerError("MODEL_PATH_UNSAFE", f"登记文件路径非法：{rel}", state="FAILED")
    parts = rel.split("/")
    current = snapshot_dir
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        if index < len(parts) - 1:
            if not os.path.lexists(current):
                raise WorkerError("MODEL_FILE_MISSING", f"缺少登记目录：{'/'.join(parts[:index + 1])}")
            lst = os.lstat(current)
            if _is_reparse_stat(lst) or stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise WorkerError("MODEL_PATH_UNSAFE", f"登记目录为链接/重解析点或不是目录：{rel}")
    if not os.path.lexists(current):
        raise WorkerError("MODEL_FILE_MISSING", f"缺少登记文件：{rel}")
    lst = os.lstat(current)
    is_link = stat.S_ISLNK(lst.st_mode)
    if not is_link and _is_reparse_stat(lst):
        raise WorkerError("MODEL_PATH_UNSAFE", f"登记文件路径为联接/重解析点：{rel}")
    if not is_link and not stat.S_ISREG(lst.st_mode):
        raise WorkerError("MODEL_PATH_UNSAFE", f"登记文件不是普通文件：{rel}")
    if is_link:
        raw_target = os.readlink(current)
        joined = raw_target if os.path.isabs(raw_target) else os.path.join(os.path.dirname(current), raw_target)
        normalized = os.path.abspath(joined)
        if os.path.normcase(os.path.dirname(normalized)) != os.path.normcase(blobs_real):
            raise WorkerError("MODEL_PATH_UNSAFE", f"快照链接目标越界（仅允许受管 blobs 目录）：{rel}")
        if not os.path.lexists(normalized):
            raise WorkerError("MODEL_FILE_MISSING", f"快照链接目标缺失：{rel}")
        target_lst = os.lstat(normalized)
        if stat.S_ISLNK(target_lst.st_mode) or _is_reparse_stat(target_lst) or not stat.S_ISREG(target_lst.st_mode):
            raise WorkerError("MODEL_PATH_UNSAFE", f"快照链接目标不是受管普通文件：{rel}")
        return {"rel": rel, "kind": "link", "target": normalized,
                "link": _lstat_identity(lst, current), "stat": _lstat_identity(target_lst, normalized)}
    return {"rel": rel, "kind": "file", "target": None,
            "link": None, "stat": _lstat_identity(lst, current)}


def _capture_snapshot_identity(ctx: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
    chain: dict[str, Any] = {}
    for label, path in (("cache_root", ctx["cache_root"]), ("repo_dir", ctx["repo_dir"]),
                        ("snapshots_root", ctx["snapshots_root"]), ("snapshot_dir", ctx["snapshot_dir"])):
        if not os.path.lexists(path):
            raise WorkerError("MODEL_FILE_MISSING", f"受管缓存路径缺失（{label}）")
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
            raise WorkerError("MODEL_PATH_UNSAFE", f"受管缓存路径为符号链接/联接/重解析点（{label}）")
        chain[label] = _lstat_identity(lst, path)
    blobs_dir = ctx["blobs_dir"]
    if os.path.lexists(blobs_dir):
        blobs_lst = os.lstat(blobs_dir)
        if stat.S_ISLNK(blobs_lst.st_mode) or _is_reparse_stat(blobs_lst) or not stat.S_ISDIR(blobs_lst.st_mode):
            raise WorkerError("MODEL_PATH_UNSAFE", "受管缓存路径为符号链接/联接/重解析点（blobs_dir）")
        chain["blobs_dir"] = _lstat_identity(blobs_lst, blobs_dir)
    blobs_real = os.path.abspath(blobs_dir)
    records = {entry["path"]: _entry_identity(ctx["snapshot_dir"], entry["path"], blobs_real) for entry in entries}
    return {"chain": chain, "entries": records}


def _recheck_snapshot_identity(ctx: dict[str, Any], entries: list[dict[str, Any]],
                               expected_identity: Mapping[str, Any]) -> None:
    try:
        _snapshot_tree_exact(ctx["snapshot_dir"], entries, ctx["blobs_dir"])
        _validate_index_against_manifest(ctx["snapshot_dir"], entries)
        current = _capture_snapshot_identity(ctx, entries)
    except WorkerError:
        raise
    if JSON_STABLE_DUMP(current) != JSON_STABLE_DUMP(dict(expected_identity)):
        raise WorkerError("MODEL_SNAPSHOT_CHANGED",
                          "校验完成后受管快照路径/文件内容属性发生变化，拒绝加载或推理。")


def JSON_STABLE_DUMP(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _snapshot_tree_exact(snapshot_dir: str, entries: list[dict[str, Any]],
                         blobs_dir: str) -> None:
    """任务加载前要求快照目录只包含清单登记的文件，避免索引/权重被额外文件改变加载行为。"""
    expected_paths = {entry["path"] for entry in entries}
    found: list[str] = []
    for root, dirs, files in os.walk(snapshot_dir, topdown=True, followlinks=False):
        rel_root = os.path.relpath(root, snapshot_dir)
        rel_root = "" if rel_root == "." else rel_root.replace(os.sep, "/")
        for name in list(dirs):
            full = os.path.join(root, name)
            lst = os.lstat(full)
            if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
                raise WorkerError("MODEL_PATH_UNSAFE", "快照目录中存在链接/联接目录，拒绝加载。")
        for name in files:
            rel = f"{rel_root}/{name}" if rel_root else name
            if rel not in expected_paths:
                raise WorkerError("MODEL_INTEGRITY_UNEXPECTED_FILE",
                                  f"快照包含未登记文件，拒绝加载：{rel[:120]}")
            found.append(rel)
    if set(found) != expected_paths:
        missing = sorted(expected_paths - set(found))
        raise WorkerError("MODEL_FILE_MISSING", "快照缺少登记文件：" + "、".join(missing[:5]))


def _validate_index_against_manifest(snapshot_dir: str, entries: list[dict[str, Any]]) -> None:
    paths = {entry["path"] for entry in entries}
    index_entries = [entry for entry in entries
                     if entry.get("role") in {"safetensors_index", "weight_index"}
                     or entry["path"].endswith(".safetensors.index.json")]
    weight_entries = [entry for entry in entries
                      if entry.get("role") in {"weight_shard", "weight"} or entry["path"].endswith(".safetensors")]
    if len(weight_entries) > 1 and not index_entries:
        raise WorkerError("MODEL_WEIGHT_INDEX_MISMATCH", "多分片权重缺少已登记索引文件，拒绝加载。")
    if len(index_entries) > 1:
        raise WorkerError("MODEL_WEIGHT_INDEX_MISMATCH", "登记清单包含多个权重索引文件，拒绝加载。")
    if not index_entries:
        if not weight_entries:
            raise WorkerError("MODEL_MANIFEST_INVALID", "登记清单缺少权重文件，拒绝加载。")
        return
    index_rel = index_entries[0]["path"]
    index_path = os.path.join(snapshot_dir, *index_rel.split("/"))
    try:
        with open(index_path, "r", encoding="utf-8") as fp:
            index = json.load(fp)
    except Exception as exc:  # noqa: BLE001
        raise WorkerError("MODEL_WEIGHT_INDEX_INVALID", f"权重索引无法解析：{type(exc).__name__}") from exc
    weight_map = index.get("weight_map") if isinstance(index, dict) else None
    if not isinstance(weight_map, dict) or not weight_map:
        raise WorkerError("MODEL_WEIGHT_INDEX_INVALID", "权重索引缺少有效 weight_map。")
    referenced: set[str] = set()
    for target in weight_map.values():
        if not isinstance(target, str) or not _safe_rel_path(target) or not target.endswith(".safetensors"):
            raise WorkerError("MODEL_WEIGHT_INDEX_MISMATCH", "权重索引包含非法分片文件名。")
        referenced.add(target)
    manifest_weights = {entry["path"] for entry in weight_entries}
    if not referenced or not referenced.issubset(manifest_weights) or manifest_weights != referenced:
        raise WorkerError("MODEL_WEIGHT_INDEX_MISMATCH", "权重索引引用的分片集合与登记清单不一致。")
    _ = paths


def _offline_test_scandir_exception(config: Mapping[str, Any] | None, directory: str) -> OSError | None:
    faults = _offline_test_faults(config).get("scandir_errors")
    if not isinstance(faults, list):
        return None
    norm = str(directory).replace("\\", "/")
    for item in faults:
        if not isinstance(item, dict):
            continue
        sub = str(item.get("substring") or "").replace("\\", "/")
        if sub and sub not in norm:
            continue
        ends = str(item.get("endswith") or "").replace("\\", "/")
        if ends and not norm.endswith(ends):
            continue
        try:
            left = int(item.get("times", 1))
        except Exception:  # noqa: BLE001
            left = 1
        if left <= 0:
            continue
        item["times"] = left - 1
        name = str(item.get("error") or "PermissionError")
        message = f"injected offline-substitute worker scandir fault: {name}"
        if name == "OSError":
            return OSError(5, message)
        if name == "FileNotFoundError":
            return FileNotFoundError(2, message)
        return PermissionError(13, message)
    return None


def _list_scandir(directory: str, config: Mapping[str, Any] | None = None) -> list[Any]:
    exc = _offline_test_scandir_exception(config, directory)
    if exc is not None:
        raise exc
    with os.scandir(directory) as it:
        return list(it)


def _scan_tree(root: str, *, limit: int = MAX_SCAN_ENTRIES,
               config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """严格递归枚举目录：不跟随链接；任何权限/IO/特殊文件错误都记录 errors。"""
    result: dict[str, Any] = {"files": [], "links": {}, "dirs": [], "errors": [], "truncated": False}
    count = 0

    def _walk(directory: str, rel_prefix: str) -> None:
        nonlocal count
        try:
            entries = _list_scandir(directory, config)
        except OSError as exc:
            result["errors"].append(f"无法枚举目录 {rel_prefix or '.'}：{type(exc).__name__}")
            return
        for entry in entries:
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if not _safe_rel_path(rel):
                result["errors"].append(f"目录中存在非法文件名：{name[:80]}")
                continue
            count += 1
            if count > limit:
                result["truncated"] = True
                result["errors"].append("目录项数量超过扫描上限，扫描不完整。")
                return
            path = os.path.join(directory, name)
            try:
                lst = os.lstat(path)
            except OSError as exc:
                result["errors"].append(f"无法读取条目 {rel}：{type(exc).__name__}")
                continue
            mode = lst.st_mode
            if _is_reparse_stat(lst):
                result["errors"].append(f"目录中存在符号链接/联接/重解析点：{rel}")
                continue
            if stat.S_ISLNK(mode):
                result["links"][rel] = path
            elif stat.S_ISDIR(mode):
                result["dirs"].append(rel)
                _walk(path, rel)
            elif stat.S_ISREG(mode):
                result["files"].append(rel)
            else:
                result["errors"].append(f"目录中存在特殊文件：{rel}")

    try:
        lst = os.lstat(root)
    except FileNotFoundError:
        result["exists"] = False
        return result
    except OSError as exc:
        result["errors"].append(f"无法读取目录属性：{type(exc).__name__}")
        return result
    if _is_reparse_stat(lst):
        result["errors"].append("受管路径是联接/重解析点，拒绝扫描/跟随")
        return result
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        result["errors"].append("受管路径不是普通目录（可能是链接或文件）")
        return result
    result["exists"] = True
    _walk(root, "")
    return result


def _view_base(entry: dict[str, Any]) -> dict[str, Any]:
    return {"path": entry["path"], "role": entry.get("role") or "", "expected_size": entry["size"],
            "expected_sha256": entry["sha256"], "exists": False, "is_link": False,
            "status": "", "actual_size": None, "actual_sha256": None, "error": ""}


def _cache_check(config: dict[str, Any], entries: list[dict[str, Any]],
                 ctx: dict[str, Any], *, abort_check: Callable[[], None] | None = None,
                 capture_identity: bool = False) -> dict[str, Any]:
    checked_at = _now()
    status_default = "NOT_DOWNLOADED"
    result: dict[str, Any] = {
        "checked_at": checked_at, "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
        "repository_revision": f"{ctx['repo']}@{ctx['revision']}",
        "status": status_default, "cache_state": status_default,
        "label": CACHE_STATE_LABELS[status_default],
        "snapshot_exists": False, "path_safe": True,
        "files": [], "verified_files": [], "missing_files": [], "mismatched_files": [],
        "corrupt_files": [], "partial_files": [], "unexpected_files": [], "unexpected_dirs": [],
        "issues": [], "warnings": [], "disk_usage": {},
        "manifest_digest": _manifest_digest(entries), "manifest_entries": len(entries),
        "expected_files": [e["path"] for e in entries],
        "complete": False, "hashes_verified": False, "last_recorded_state": "",
        "source": ("live_aup_offline_substitute_worker" if ctx["simulated"] else "live_aup_remote_worker"),
        "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
        "note": "缓存状态来自云端受控实例内对实际文件的检查；缓存完整不等于验证通过。",
    }
    snapshot = ctx["snapshot_dir"]
    blobs = ctx["blobs_dir"]
    root = ctx["cache_root"]
    try:
        snapshot_lst = os.lstat(snapshot)
        result["snapshot_exists"] = stat.S_ISDIR(snapshot_lst.st_mode) and not stat.S_ISLNK(snapshot_lst.st_mode)
        if stat.S_ISLNK(snapshot_lst.st_mode):
            result["issues"].append("快照目录是符号链接，拒绝使用该缓存。")
    except FileNotFoundError:
        result["snapshot_exists"] = False
    except OSError as exc:
        result["issues"].append(f"无法读取快照目录属性：{type(exc).__name__}")

    if not result["snapshot_exists"] and not result["issues"]:
        result["missing_files"] = [e["path"] for e in entries]
        result["disk_usage"] = {
            "snapshot_logical_bytes": 0, "snapshot_file_count": 0,
            "blobs_total_bytes": _safe_blobs_bytes(blobs, config=config),
            "unique_disk_bytes": _safe_blobs_bytes(blobs, config=config), "shared_with_other_revisions_bytes": 0,
            "note": "目标快照不存在；仅统计仓库 blobs 目录占用。",
        }
        return result

    scan = _scan_tree(snapshot, config=config)
    result["issues"].extend(scan["errors"])
    if scan.get("exists") is False and not scan["errors"]:
        result["missing_files"] = [e["path"] for e in entries]
        return result

    file_set = set(scan["files"])
    link_set = set(scan["links"].keys())
    expected_paths = {e["path"] for e in entries}
    expected_parts = {e["path"] + PART_SUFFIX for e in entries}
    unexpected = sorted((file_set | link_set) - expected_paths - expected_parts)
    unexpected_dirs = sorted(d for d in scan["dirs"] if d not in {
        os.path.dirname(p) for p in expected_paths if "/" in p})
    result["unexpected_files"] = unexpected
    result["unexpected_dirs"] = unexpected_dirs

    verified: list[str] = []
    missing: list[str] = []
    mismatched: list[str] = []
    corrupt: list[str] = []
    partial_files: list[str] = []
    views: list[dict[str, Any]] = []
    snapshot_entries_meta: list[dict[str, Any]] = []
    blobs_real = os.path.abspath(blobs)

    for part in sorted(p for p in (file_set | link_set) if p.endswith(PART_SUFFIX)):
        base = part[:-len(PART_SUFFIX)]
        if base not in expected_paths:
            continue
        if part in link_set:
            result["issues"].append(f"临时文件 {part} 是符号链接，拒绝使用。")
            continue
        partial_files.append(part)

    for entry in entries:
        rel = entry["path"]
        view = _view_base(entry)
        final_path = os.path.join(snapshot, *rel.split("/"))
        part_path = final_path + PART_SUFFIX
        actual_path: str | None = None
        is_link = False
        if rel in link_set:
            link_path = os.path.join(snapshot, *rel.split("/"))
            view["exists"] = True
            view["is_link"] = True
            try:
                raw_target = os.readlink(link_path)
                joined = raw_target if os.path.isabs(raw_target) else os.path.join(os.path.dirname(link_path), raw_target)
                normalized = os.path.abspath(joined)
                # 目标必须直接位于受管 blobs 目录内
                if os.path.normcase(os.path.dirname(normalized)) != os.path.normcase(blobs_real):
                    result["issues"].append(f"快照链接 {rel} 指向受管 blobs 目录之外，拒绝使用。")
                    view["status"] = "unsafe"; view["error"] = "链接越界"
                    mismatched.append(rel); corrupt.append(rel); views.append(view)
                    continue
                actual_path = normalized
                try:
                    target_lst = os.lstat(actual_path)
                except OSError as exc:
                    view["status"] = "corrupt"
                    view["error"] = f"链接目标不存在或不可读：{type(exc).__name__}"
                    mismatched.append(rel); corrupt.append(rel); views.append(view)
                    continue
                if not stat.S_ISREG(target_lst.st_mode) or stat.S_ISLNK(target_lst.st_mode):
                    result["issues"].append(f"快照链接 {rel} 的目标不是普通文件。")
                    view["status"] = "unsafe"; view["error"] = "链接目标非普通文件"
                    mismatched.append(rel); corrupt.append(rel); views.append(view)
                    continue
                st = target_lst
            except OSError as exc:
                result["issues"].append(f"无法读取快照链接 {rel}：{type(exc).__name__}")
                view["status"] = "unsafe"; view["error"] = "链接读取失败"
                mismatched.append(rel); corrupt.append(rel); views.append(view)
                continue
        elif rel in file_set:
            actual_path = final_path
            view["exists"] = True
            try:
                st = os.lstat(actual_path)
            except OSError as exc:
                result["issues"].append(f"无法读取文件属性 {rel}：{type(exc).__name__}")
                view["status"] = "error"; mismatched.append(rel); corrupt.append(rel); views.append(view)
                continue
            if not stat.S_ISREG(st.st_mode):
                mismatched.append(rel); corrupt.append(rel)
                view["status"] = "corrupt"; view["error"] = "不是普通文件"
                views.append(view)
                continue
        else:
            view["status"] = "missing"
            if os.path.lexists(part_path):
                view["partial"] = True
            missing.append(rel)
            views.append(view)
            continue

        size = int(st.st_size)
        view["actual_size"] = size
        size_bad = size != int(entry["size"])
        hash_bad = False
        identity_before: dict[str, Any] | None = None
        if capture_identity:
            identity_before = _entry_identity(snapshot, rel, blobs_real)
        try:
            actual_sha, _ = _hash_file(actual_path, abort_check=abort_check, config=config)
            view["actual_sha256"] = actual_sha
            hash_bad = actual_sha.lower() != entry["sha256"]
            if capture_identity:
                if abort_check is not None:
                    abort_check()
                identity_after = _entry_identity(snapshot, rel, blobs_real)
                if JSON_STABLE_DUMP(identity_after) != JSON_STABLE_DUMP(identity_before):
                    raise WorkerError("MODEL_SNAPSHOT_CHANGED",
                                      f"校验过程中文件被替换或修改（{rel}），拒绝继续。")
                if not isinstance(result.get("snapshot_identity"), dict):
                    result["snapshot_identity"] = {"chain": {}, "entries": {}}
                result["snapshot_identity"]["entries"][rel] = identity_after
        except WorkerError:
            raise
        except OSError as exc:
            view["error"] = f"哈希校验失败：{type(exc).__name__}"
            hash_bad = True
        if size_bad or hash_bad:
            view["status"] = "corrupt"
            view["error"] = ("大小与清单不一致；" if size_bad else "") + ("SHA-256 与清单不一致" if hash_bad else "")
            mismatched.append(rel); corrupt.append(rel)
        else:
            view["status"] = "verified"
            verified.append(rel)
            snapshot_entries_meta.append({"path": rel, "size": size, "is_link": view["is_link"]})
        views.append(view)

    if capture_identity:
        if not isinstance(result.get("snapshot_identity"), dict):
            result["snapshot_identity"] = {"chain": {}, "entries": {}}
        try:
            chain = {}
            for label, path in (("cache_root", root), ("repo_dir", os.path.dirname(os.path.dirname(snapshot))),
                                ("snapshots_root", os.path.dirname(snapshot)), ("snapshot_dir", snapshot)):
                lst = os.lstat(path)
                if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
                    raise WorkerError("MODEL_PATH_UNSAFE", f"受管缓存路径为符号链接/联接/重解析点（{label}）")
                chain[label] = _lstat_identity(lst, path)
            if os.path.lexists(blobs):
                blobs_lst = os.lstat(blobs)
                if stat.S_ISLNK(blobs_lst.st_mode) or _is_reparse_stat(blobs_lst) or not stat.S_ISDIR(blobs_lst.st_mode):
                    raise WorkerError("MODEL_PATH_UNSAFE", "受管缓存路径为符号链接/联接/重解析点（blobs_dir）")
                chain["blobs_dir"] = _lstat_identity(blobs_lst, blobs)
            result["snapshot_identity"]["chain"] = chain
        except WorkerError as exc:
            result["issues"].append(exc.message)
    blobs_bytes = 0
    blobs_scan = _scan_tree(blobs, config=config) if os.path.isdir(blobs) else None
    if blobs_scan is not None:
        result["issues"].extend(f"blobs 目录扫描异常：{err}" for err in blobs_scan["errors"])
        blobs_bytes = sum(int(os.lstat(os.path.join(blobs, *rel.split("/"))).st_size)
                          for rel in blobs_scan["files"])
    snapshot_bytes = sum(int(m["size"]) for m in snapshot_entries_meta)
    unique_snapshot = sum(int(m["size"]) for m in snapshot_entries_meta if not m["is_link"])
    result["files"] = views[:MAX_INSPECT_FILES]
    if len(views) > MAX_INSPECT_FILES:
        result["files_truncated"] = True
    result["verified_files"] = verified
    result["missing_files"] = missing
    result["mismatched_files"] = mismatched
    result["corrupt_files"] = corrupt
    result["partial_files"] = partial_files
    result["hashes_verified"] = bool(verified) and not missing and not mismatched
    result["disk_usage"] = {
        "snapshot_logical_bytes": snapshot_bytes,
        "snapshot_file_count": len(snapshot_entries_meta),
        "blobs_total_bytes": blobs_bytes,
        "unique_disk_bytes": unique_snapshot + blobs_bytes,
        "shared_with_other_revisions_bytes": 0,
        "note": "由云端受控实例实际检查统计；shared_with_other_revisions_bytes 未单独归属，不等于可释放空间。",
    }
    if partial_files:
        result["warnings"].append("存在未完成的 .utt_part 临时文件：缓存不完整，可安全续传。")
    if unexpected:
        result["warnings"].append("缓存快照含未登记文件（不会自动删除）：" + "、".join(unexpected[:6]))

    if result["issues"]:
        status = "ERROR"
    elif unexpected or unexpected_dirs:
        status = "CORRUPTED"
    elif corrupt or mismatched:
        status = "CORRUPTED"
    elif missing or partial_files:
        if not verified and not partial_files and len(missing) == len(entries):
            status = "NOT_DOWNLOADED"
        else:
            status = "PARTIAL"
    else:
        status = "CACHED"
    result["status"] = result["cache_state"] = status
    result["label"] = CACHE_STATE_LABELS.get(status, status)
    result["complete"] = status == "CACHED"
    return result


def _safe_blobs_bytes(blobs_dir: str, config: Mapping[str, Any] | None = None) -> int:
    if not os.path.isdir(blobs_dir) or os.path.islink(blobs_dir):
        return 0
    scan = _scan_tree(blobs_dir, config=config)
    if scan["errors"]:
        return 0
    total = 0
    for rel in scan["files"]:
        try:
            total += int(os.lstat(os.path.join(blobs_dir, *rel.split("/"))).st_size)
        except OSError:
            pass
    return total


def _disk_free_bytes(path: str, config: dict[str, Any]) -> int:
    # 仅离线替代测试环境允许通过环境变量模拟磁盘容量受限（故障注入，不会伪造成功）。
    if config.get("offline_substitute"):
        raw = os.environ.get("UTT_CLOUD_MODEL_WORKER_TEST_DISK_FREE_BYTES", "").strip()
        if raw:
            try:
                return max(0, int(raw))
            except ValueError:
                pass
    try:
        usage = shutil.disk_usage(path)
        return int(usage.free)
    except OSError:
        return -1


def _allowed_redirect(config: dict[str, Any], base_url: str):
    parsed_base = urllib.parse.urlsplit(base_url)
    try:
        base_port_raw = parsed_base.port
    except ValueError:
        base_port_raw = 0
    base_origin = (parsed_base.scheme.lower(), (parsed_base.hostname or "").lower(), base_port_raw)

    def _is_ip(h: str) -> bool:
        return bool(h) and (":" in h or all(part.isdigit() for part in h.split(".")))

    def _allowed(url: str) -> bool:
        if "\\" in str(url or "") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in str(url or "")):
            return False
        try:
            p = urllib.parse.urlsplit(url)
            req_port = p.port
        except ValueError:
            return False
        if p.username is not None or p.password is not None or "@" in p.netloc or p.fragment or req_port == 0:
            return False
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower()
        if not host:
            return False
        if config.get("offline_substitute"):
            port = req_port or (80 if scheme == "http" else 443)
            return (scheme == base_origin[0] and host in _LOOPBACK_HOSTS
                    and (scheme, host, port) == (base_origin[0], base_origin[1], base_origin[2] or port))
        base_scheme, base_host, raw_base_port = base_origin
        if scheme != "https" or base_scheme != "https" or not base_host or raw_base_port == 0:
            return False
        port = req_port or 443
        base_port = raw_base_port or 443
        if base_host in ("huggingface.co", "hf.co") and base_port == 443:
            return (port == 443
                    and (host == "huggingface.co" or host.endswith(".huggingface.co")
                         or host == "hf.co" or host.endswith(".hf.co")))
        return (port == base_port
                and (host == base_host or (not _is_ip(base_host) and host.endswith("." + base_host))))
    return _allowed


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed) -> None:
        super().__init__()
        self._allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not self._allowed(target):
            raise _RedirectBlocked(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _build_opener(config: dict[str, Any], base_url: str):
    allowed = _allowed_redirect(config, base_url)
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect(allowed)), allowed


def _parse_content_range(value: str) -> tuple[int, int, int | None] | None:
    m = re.match(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", str(value or ""), re.IGNORECASE)
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    return start, end, total


def _download_request(config: dict[str, Any], base_url: str, rel: str, *, offset: int):
    if not base_url:
        raise WorkerError("HF_UNAVAILABLE", "未配置云端模型文件下载地址，拒绝下载。")
    repo = _safe_repo_id(config.get("repository_id"))
    revision = _safe_revision(config.get("resolved_revision"))
    url = (base_url.rstrip("/") + "/" + urllib.parse.quote(repo, safe="/") +
           "/resolve/" + urllib.parse.quote(revision, safe="") + "/" + urllib.parse.quote(rel, safe="/"))
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity",
               "X-UTT-Client": "cloud-model-worker"}
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener, allowed = _build_opener(config, base_url)
    if not allowed(url):
        raise WorkerError("HF_REDIRECT_BLOCKED", "下载地址不在允许的云端域内，拒绝请求。")
    try:
        return opener.open(request, timeout=30.0)
    except _RedirectBlocked as exc:
        raise WorkerError("HF_REDIRECT_BLOCKED", "下载被重定向到不允许的地址，拒绝继续。") from exc
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            exc.read(2048)
        except Exception:  # noqa: BLE001
            pass
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        if status == 404:
            raise WorkerError("MODEL_FILE_NOT_FOUND", f"云端模型仓库缺少文件 {rel}（revision 固定为 {revision[:12]}）。") from exc
        if status in (401, 403):
            raise WorkerError("GATED_OR_PRIVATE", f"下载 {rel} 被云端拒绝（HTTP {status}），模型可能受限或私有。") from exc
        if status == 416:
            return exc  # 由调用方处理续传偏移无效
        if status == 429 or 500 <= status <= 599:
            raise WorkerError("HF_UNAVAILABLE", f"云端模型文件服务暂时不可用（HTTP {status}）。", extra={"retryable": True}) from exc
        raise WorkerError("HF_DOWNLOAD_FAILED", f"下载 {rel} 失败（HTTP {status}）。") from exc
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), _RedirectBlocked):
            raise WorkerError("HF_REDIRECT_BLOCKED", "下载被重定向到不允许的地址，拒绝继续。") from exc
        raise WorkerError("HF_UNAVAILABLE", "无法连接云端模型文件服务（网络异常）；已保留 .utt_part 可续传。", extra={"retryable": True}) from exc
    except TimeoutError as exc:
        raise WorkerError("HF_UNAVAILABLE", "下载连接超时；已保留 .utt_part 可续传。", extra={"retryable": True}) from exc
    except Exception as exc:  # noqa: BLE001
        raise WorkerError("HF_UNAVAILABLE", f"下载连接失败（{type(exc).__name__}）；已保留 .utt_part 可续传。",
                          extra={"retryable": True}) from exc


def _promote_to_snapshot(part_path: str, blob_path: str, final_path: str, *, sha: str, size: int) -> None:
    os.makedirs(os.path.dirname(blob_path), exist_ok=True)
    os.makedirs(os.path.dirname(final_path), exist_ok=True)
    if os.path.lexists(blob_path):
        lst = os.lstat(blob_path)
        if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode):
            raise WorkerError("UNSAFE_CACHE_STRUCTURE", "受管 blobs 目标不是普通文件，拒绝复用/覆盖。")
        existing_sha, existing_size = _hash_file(blob_path)
        if existing_size != size or existing_sha != sha:
            raise WorkerError("BLOB_CORRUPTED", "受管 blobs 中现有共享文件校验不一致，拒绝覆盖或复用。")
        try:
            os.unlink(part_path)
        except OSError:
            pass
    else:
        os.replace(part_path, blob_path)
    if os.path.lexists(final_path):
        raise WorkerError("CONCURRENT_CHANGE", "目标快照文件在下载期间被并发创建，拒绝覆盖。")
    rel_target = os.path.relpath(blob_path, os.path.dirname(final_path))
    try:
        os.symlink(rel_target, final_path)
    except (OSError, NotImplementedError):
        try:
            os.link(blob_path, final_path)
        except OSError:
            tmp = final_path + ".utt_copy_tmp"
            try:
                shutil.copyfile(blob_path, tmp)
                os.replace(tmp, final_path)
            except OSError as exc:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise WorkerError("SNAPSHOT_LINK_FAILED", f"无法创建快照链接/硬链接/副本：{type(exc).__name__}") from exc


def _download_base_result(entries: list[dict[str, Any]], ctx: dict[str, Any], config: dict[str, Any],
                          started: float, progress: dict[str, Any]) -> dict[str, Any]:
    result = {
        "ok": False, "completed": False, "already_cached": False, "integrity_verified": False,
        "state": "FAILED", "cache_state": "UNKNOWN",
        "error_code": "", "error": "",
        "files_total": len(entries),
        "files_completed": int(progress.get("files_completed") or 0),
        "bytes_total": sum(int(e["size"]) for e in entries),
        "bytes_downloaded": int(progress.get("bytes_downloaded") or 0),
        "resumed_files": int(progress.get("resumed_files") or 0),
        "resumed_bytes": int(progress.get("resumed_bytes") or 0),
        "current_file": str(progress.get("current_file") or ""),
        "elapsed_seconds": round(max(0.0, time.monotonic() - started), 3),
        "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
        "runtime_policy": "offline_substitute" if config.get("offline_substitute") else "live_gpu",
    }
    return result


def _emit_download_progress(progress: dict[str, Any], ctx: dict[str, Any], config: dict[str, Any],
                            *, phase: str = "DOWNLOADING", message: str = "") -> None:
    total = progress["bytes_total"]
    done = progress["bytes_downloaded"]
    elapsed = max(1e-6, time.monotonic() - progress["started"])
    speed = done / elapsed if done > 0 else None
    eta = None
    if speed and speed > 0 and total >= done:
        eta = round((total - done) / speed, 1)
    event = {
        "mode": "download", "phase": phase, "operation_id": ctx["operation_id"],
        "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
        "current_file": progress.get("current_file") or "",
        "files_total": progress["files_total"], "files_completed": progress["files_completed"],
        "bytes_downloaded": done, "bytes_total": total,
        "speed_bytes_per_second": speed, "eta_seconds": eta,
        "elapsed_seconds": round(elapsed, 3),
        "resumed_files": progress["resumed_files"], "resumed_bytes": progress["resumed_bytes"],
        "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
        "message": message,
    }
    _emit_progress(event)


def run_download(config: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    ctx = _resolve_context(config)
    entries = _validate_manifest(config)
    total_bytes = sum(e["size"] for e in entries)
    progress: dict[str, Any] = {
        "started": started, "files_total": len(entries), "files_completed": 0,
        "bytes_total": total_bytes, "bytes_downloaded": 0, "resumed_files": 0,
        "resumed_bytes": 0, "current_file": "",
    }
    base_result = _download_base_result(entries, ctx, config, started, progress)
    initial = _cache_check(config, entries, ctx)
    if initial["status"] == "CACHED":
        progress["bytes_downloaded"] = total_bytes
        progress["files_completed"] = len(entries)
        _emit_download_progress(progress, ctx, config, phase="COMPLETED", message="受管缓存已完整，无需下载。")
        res = _download_base_result(entries, ctx, config, started, progress)
        res.update({"ok": True, "completed": True, "already_cached": True, "integrity_verified": True,
                    "state": "CACHED", "cache_state": "CACHED", "cache_inspection": initial,
                    "message": "云端受管缓存已完整且校验通过。"})
        return res

    # 预检：未登记文件/结构异常一律不覆盖、不删除
    if initial.get("unexpected_files") or initial.get("unexpected_dirs"):
        base_result.update({"error_code": "UNEXPECTED_FILES",
                            "error": "云端受管缓存存在未登记文件/目录，拒绝自动覆盖或删除。",
                            "cache_state": initial["status"], "cache_inspection": initial})
        return base_result
    if initial.get("issues"):
        base_result.update({"error_code": "UNSAFE_CACHE_STATE",
                            "error": "云端受管缓存结构异常：" + "；".join(initial["issues"][:3]),
                            "cache_state": initial["status"], "cache_inspection": initial})
        return base_result

    verified_now = {v["path"] for v in initial.get("files", []) if v.get("status") == "verified"}
    progress["bytes_downloaded"] = sum(e["size"] for e in entries if e["path"] in verified_now)
    progress["files_completed"] = len(verified_now)
    try:
        os.makedirs(ctx["snapshot_dir"], exist_ok=True)
        os.makedirs(ctx["blobs_dir"], exist_ok=True)
    except OSError as exc:
        base_result.update({"error_code": "CACHE_WRITE_FAILED", "error": f"无法创建受管缓存目录：{type(exc).__name__}",
                            "cache_state": initial["status"], "cache_inspection": initial})
        return base_result

    deadline = config.get("deadline_epoch")
    deadline = float(deadline) if isinstance(deadline, (int, float)) and deadline > 0 else None
    hf_base = str(config.get("hf_base_url") or "").strip()
    _emit_download_progress(progress, ctx, config, phase="DOWNLOADING", message="开始下载受管模型文件。")
    current: dict[str, Any] = base_result

    def _remaining_required() -> int:
        done_rel = {e["path"] for e in entries if _path_verified(e)}
        remaining = 0
        for item in entries:
            if item["path"] in done_rel:
                continue
            remaining += item["size"]
        return remaining

    def _path_verified(entry: dict[str, Any]) -> bool:
        return entry["path"] in verified_now

    try:
        for entry in entries:
            rel = entry["path"]
            size = entry["size"]
            sha = entry["sha256"]
            if _path_verified(entry):
                continue
            progress["current_file"] = rel
            final_path = os.path.join(ctx["snapshot_dir"], *rel.split("/"))
            part_path = final_path + PART_SUFFIX
            blob_path = os.path.join(ctx["blobs_dir"], sha)

            if deadline is not None and time.time() >= deadline:
                raise _WorkerTimeout("达到本次运行时上限，停止下载；已保留可续传的 .utt_part。")

            # 已存在但校验不一致的旧目标文件：仅允许移除普通文件/快照内链接
            if os.path.lexists(final_path):
                lst = os.lstat(final_path)
                if stat.S_ISDIR(lst.st_mode) or not (stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode)):
                    raise WorkerError("UNSAFE_CACHE_STATE", f"目标快照路径 {rel} 不是普通文件/链接，拒绝覆盖。")
                os.unlink(final_path)

            offset = 0
            resumed_here = False
            if os.path.lexists(part_path):
                plst = os.lstat(part_path)
                if not stat.S_ISREG(plst.st_mode) or stat.S_ISLNK(plst.st_mode):
                    raise WorkerError("UNSAFE_CACHE_STATE", f"临时文件 {rel}.utt_part 不是普通文件，拒绝续传。")
                offset = int(plst.st_size)
                if offset > size:
                    os.unlink(part_path)
                    offset = 0
                elif offset == size:
                    part_sha, part_len = _hash_file(part_path)
                    if part_len == size and part_sha == sha:
                        _promote_to_snapshot(part_path, blob_path, final_path, sha=sha, size=size)
                        verified_now.add(rel)
                        progress["files_completed"] += 1
                        progress["bytes_downloaded"] += size
                        _emit_download_progress(progress, ctx, config, phase="DOWNLOADING",
                                                message=f"已复用并校验临时文件：{rel}")
                        continue
                    os.unlink(part_path)
                    offset = 0
                elif offset > 0:
                    resumed_here = True
            os.makedirs(os.path.dirname(final_path), exist_ok=True)

            remaining_bytes = 0
            for later in entries:
                if later["path"] in verified_now:
                    continue
                if later["path"] == rel:
                    remaining_bytes += max(0, later["size"] - offset)
                else:
                    remaining_bytes += later["size"]
            free_bytes = _disk_free_bytes(ctx["snapshot_dir"], config)
            if free_bytes < 0:
                raise WorkerError("DISK_CHECK_FAILED", "无法读取云端受管磁盘剩余空间，拒绝写入。")
            if free_bytes < remaining_bytes + DISK_SAFETY_MARGIN:
                raise WorkerError(
                    "INSUFFICIENT_DISK",
                    f"云端受管磁盘空间不足：剩余 {free_bytes} 字节，至少需要 {remaining_bytes + DISK_SAFETY_MARGIN} 字节。")

            if resumed_here:
                resumed_attempts = progress["resumed_files"]
                progress["resumed_files"] += 1
                progress["resumed_bytes"] += offset
                progress["bytes_downloaded"] += offset
                _ = resumed_attempts

            attempts = 0
            while True:
                attempts += 1
                current_offset = offset
                resp = _download_request(config, hf_base, rel, offset=current_offset)
                if isinstance(resp, urllib.error.HTTPError) and int(getattr(resp, "code", 0)) == 416:
                    try:
                        resp.close()
                    except Exception:  # noqa: BLE001
                        pass
                    if current_offset > 0 and attempts == 1:
                        try:
                            os.unlink(part_path)
                        except OSError:
                            pass
                        offset = 0
                        resumed_here = False
                        progress["bytes_downloaded"] -= current_offset
                        progress["resumed_bytes"] -= current_offset
                        if progress["resumed_files"] > 0:
                            progress["resumed_files"] -= 1
                        continue
                    raise WorkerError("HF_DOWNLOAD_FAILED", f"下载 {rel} 时 Range 请求被拒绝（HTTP 416）。")
                break

            try:
                status = int(getattr(resp, "status", 0) or resp.getcode())
                final_url = resp.geturl()
                allowed_fn = _allowed_redirect(config, hf_base)
                if not allowed_fn(final_url):
                    raise WorkerError("HF_REDIRECT_BLOCKED", "下载最终地址不在允许的云端域内，拒绝读取。")
                if status == 206:
                    cr = _parse_content_range(resp.headers.get("Content-Range", ""))
                    if cr is None:
                        raise WorkerError("HF_RESPONSE_INVALID", "Range 响应缺少合法 Content-Range，拒绝写入。")
                    cr_start, cr_end, cr_total = cr
                    if cr_start != offset or cr_end < cr_start or cr_end >= size:
                        raise WorkerError("DOWNLOAD_INTEGRITY_FAILED", "Range 响应范围与请求不一致，拒绝写入。")
                    if cr_total is not None and cr_total != size:
                        raise WorkerError("DOWNLOAD_INTEGRITY_FAILED",
                                          f"云端文件总大小与固定清单不一致（{cr_total} != {size}），拒绝写入。")
                    write_mode = "r+b" if offset > 0 and os.path.exists(part_path) else "wb"
                elif status == 200:
                    if offset > 0:
                        progress["bytes_downloaded"] -= offset
                        progress["resumed_bytes"] -= offset
                        if progress["resumed_files"] > 0:
                            progress["resumed_files"] -= 1
                        resumed_here = False
                        offset = 0
                    write_mode = "wb"
                else:
                    raise WorkerError("HF_RESPONSE_INVALID", f"下载返回非预期状态码 HTTP {status}。")

                if write_mode == "r+b":
                    stream = open(part_path, "r+b")
                    stream.seek(offset)
                    stream.truncate(offset)
                else:
                    stream = open(part_path, "wb")
                written = offset
                last_emit = 0.0
                try:
                    while True:
                        if deadline is not None and time.time() >= deadline:
                            raise _WorkerTimeout("达到本次运行时上限，停止下载；已保留可续传的 .utt_part。")
                        chunk = resp.read(READ_CHUNK)
                        if not chunk:
                            break
                        if written + len(chunk) > size:
                            raise WorkerError("DOWNLOAD_INTEGRITY_FAILED",
                                              f"云端返回数据超过清单声明大小（{rel}），拒绝写入。")
                        stream.write(chunk)
                        stream.flush()
                        written += len(chunk)
                        # 按已完成文件 + 当前文件真实字节计算下载进度
                        done_completed = sum(e["size"] for e in entries if e["path"] in verified_now)
                        progress["bytes_downloaded"] = done_completed + max(0, written)
                        now_mono = time.monotonic()
                        if now_mono - last_emit >= 0.25:
                            last_emit = now_mono
                            _emit_download_progress(progress, ctx, config, phase="DOWNLOADING",
                                                    message=f"正在下载 {rel}")
                finally:
                    stream.close()
            except WorkerError:
                raise
            except TimeoutError as exc:
                raise WorkerError("HF_UNAVAILABLE", "下载读取超时；已保留 .utt_part 可续传。",
                                  extra={"retryable": True}) from exc
            except Exception as exc:  # noqa: BLE001
                raise WorkerError("HF_UNAVAILABLE", f"下载中断（{type(exc).__name__}）；已保留 .utt_part 可续传。",
                                  extra={"retryable": True}) from exc
            finally:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass

            # 完整性：先校验大小，再校验完整 SHA-256；不一致不得落入 blobs
            try:
                actual_size = int(os.lstat(part_path).st_size)
            except OSError as exc:
                raise WorkerError("DOWNLOAD_INTEGRITY_FAILED", f"无法读取下载临时文件大小：{type(exc).__name__}") from exc
            if actual_size != size:
                raise WorkerError(
                    "DOWNLOAD_INCOMPLETE",
                    f"文件 {rel} 传输未完成（已写入 {actual_size}/{size} 字节）；已保留 .utt_part 供安全续传。",
                    extra={"retryable": True})
            actual_sha, hashed_size = _hash_file(part_path)
            if hashed_size != size or actual_sha != sha:
                try:
                    os.unlink(part_path)
                except OSError:
                    pass
                raise WorkerError(
                    "DOWNLOAD_INTEGRITY_FAILED",
                    f"文件 {rel} 下载完成后 SHA-256/大小与固定清单不一致；已删除损坏临时文件，不写入缓存。",
                    extra={"path": rel, "actual_sha256": actual_sha, "expected_sha256": sha})
            _promote_to_snapshot(part_path, blob_path, final_path, sha=sha, size=size)
            verified_now.add(rel)
            progress["files_completed"] += 1
            done_completed = sum(e["size"] for e in entries if e["path"] in verified_now)
            progress["bytes_downloaded"] = done_completed
            _emit_download_progress(progress, ctx, config, phase="VERIFYING_INTEGRITY",
                                    message=f"文件校验通过并已落入受管缓存：{rel}")

        final = _cache_check(config, entries, ctx)
        last = _download_base_result(entries, ctx, config, started, progress)
        last["cache_inspection"] = final
        last["cache_state"] = final["status"]
        if final["status"] == "CACHED":
            last.update({"ok": True, "completed": True, "integrity_verified": True, "state": "CACHED",
                         "message": "全部必需文件已下载并通过固定大小/SHA-256 校验；实际缓存检查为完整。"})
        else:
            last.update({"ok": False, "completed": False, "integrity_verified": False,
                         "error_code": "INTEGRITY_CHECK_FAILED",
                         "error": f"下载结束但实际缓存检查为 {final['status']}，未标记下载完成。"})
        _emit_download_progress(progress, ctx, config, phase="COMPLETED" if last["ok"] else "VERIFYING_INTEGRITY",
                                message=last.get("message") or last.get("error") or "")
        return last
    except WorkerError as exc:
        failed = _download_base_result(entries, ctx, config, started, progress)
        final = _cache_check(config, entries, ctx)
        failed.update({"ok": False, "completed": False, "integrity_verified": False,
                       "error_code": exc.code, "error": exc.message, "state": exc.state,
                       "cache_state": final["status"], "cache_inspection": final,
                       "retryable": bool(exc.extra.get("retryable")) or exc.code == "HF_UNAVAILABLE"})
        if exc.code == "DOWNLOAD_INTEGRITY_FAILED":
            failed["state"] = "FAILED"
        _emit_download_progress(progress, ctx, config, phase="DOWNLOADING", message=f"下载失败：{exc.message}")
        return failed
    except Exception as exc:  # noqa: BLE001
        failed = _download_base_result(entries, ctx, config, started, progress)
        try:
            final = _cache_check(config, entries, ctx)
        except Exception:  # noqa: BLE001
            final = {"status": "UNKNOWN", "issues": ["缓存检查异常"]}
        failed.update({"ok": False, "completed": False, "integrity_verified": False,
                       "error_code": "WORKER_INTERNAL_ERROR",
                       "error": f"下载 Worker 内部错误：{type(exc).__name__}",
                       "cache_state": final.get("status", "UNKNOWN"), "cache_inspection": final})
        return failed


def _is_oom(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return ("outofmemory" in name or type(exc).__name__ == "_CudaOOM"
            or "out of memory" in text or "hip out of memory" in text)


def _inspection_failure_code(inspection: Mapping[str, Any], entries: list[dict[str, Any]]) -> str:
    """把缓存检查的具体失败映射为可区分的完整性错误码。"""
    if not inspection.get("snapshot_exists") or inspection.get("missing_files"):
        return "MODEL_FILE_MISSING"
    by_path = {str(entry.get("path")): entry for entry in entries}
    views = {}
    for view in inspection.get("files") or []:
        if isinstance(view, Mapping) and view.get("path"):
            views[str(view["path"])] = view
    mismatched = list(inspection.get("mismatched_files") or []) + list(inspection.get("corrupt_files") or [])
    for rel in mismatched:
        entry = by_path.get(str(rel))
        view = views.get(str(rel))
        if entry and view and view.get("actual_size") is not None:
            try:
                if int(view["actual_size"]) != int(entry["size"]):
                    return "MODEL_SIZE_MISMATCH"
            except (TypeError, ValueError):
                pass
    if mismatched:
        return "MODEL_SHA256_MISMATCH"
    if inspection.get("unexpected_files"):
        return "MODEL_INTEGRITY_UNEXPECTED_FILE"
    if inspection.get("unexpected_dirs"):
        return "MODEL_PATH_UNSAFE"
    if inspection.get("issues"):
        return "MODEL_INTEGRITY_FAILED"
    return "CACHE_NOT_READY"


def _place_weights(model, torch_mod, *, block_bytes=32 * 1024 * 1024):
    """Avoid handing file-backed mmap pages directly to the ROCm copy engine.

    Both workers are uploaded as standalone files. Keep this helper identical.
    Stage one bounded block at a time, with blocking copies before buffer reuse.
    Module._apply is the same traversal used by Module.to, including buffers.
    """
    hip = getattr(getattr(torch_mod, "version", None), "hip", None)
    if not hip or not callable(getattr(model, "_apply", None)):
        model.to("cuda")
        strategy = "module_to"
    else:
        try:
            buf = torch_mod.empty(block_bytes, dtype=torch_mod.uint8, pin_memory=True)
            strategy = "rocm_pinned_blocks"
        except RuntimeError:
            # Some containers restrict locked host memory. Still bound host usage.
            buf = torch_mod.empty(block_bytes, dtype=torch_mod.uint8)
            strategy = "rocm_cpu_blocks"

        def move(src):
            if src.device.type != "cpu" or not src.is_contiguous() or not src.numel():
                return src.to("cuda")
            dest = torch_mod.empty_like(src, device="cuda")
            flat, out = src.view(-1), dest.view(-1)
            block = buf.view(src.dtype)
            for start in range(0, flat.numel(), block.numel()):
                stop = min(start + block.numel(), flat.numel())
                chunk = block[:stop-start]
                chunk.copy_(flat[start:stop])
                out[start:stop].copy_(chunk, non_blocking=False)
            return dest

        with torch_mod.no_grad():
            model._apply(move)
    sync = getattr(torch_mod.cuda, "synchronize", None)
    if callable(sync):
        sync()
    return strategy


def run_verify(config: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    ctx = _resolve_context(config)
    entries = _validate_manifest(config)
    offline = ctx["simulated"]
    runtime_policy = "offline_substitute" if offline else "live_gpu"
    dtype_name = str(config.get("dtype") or "float16").lower()
    if dtype_name not in {"float16", "bfloat16", "float32"}:
        dtype_name = "float16"
    max_new_tokens = config.get("max_new_tokens")
    max_new_tokens = int(max_new_tokens) if type(max_new_tokens) is int and 0 < max_new_tokens <= 512 else 8
    max_new_tokens = min(8, max_new_tokens)
    base_env: dict[str, Any] = {
        "mode": "live_offline_substitute" if offline else "live",
        "simulated": offline,
        "execution_environment": ctx["execution_environment"],
        "gpu_selection": "r9700",
        "gpu_name": "", "count": 1, "vram_bytes": None,
        "pytorch_version": "", "rocm_version": "", "transformers_version": "",
        "environment_source": "live_aup_offline_substitute_worker" if offline else "live_aup_real_worker",
        "attestation": OFFLINE_ATTESTATION if offline else REAL_ATTESTATION,
        "observed_at": _now(), "reference_only": False, "runtime_policy": runtime_policy,
    }
    base_result: dict[str, Any] = {
        "ok": False, "state": "FAILED", "verification_state": "FAILED",
        "timestamp": _now(), "metrics": {}, "checks": [], "minimal_inference": {},
        "output_preview": "", "environment": base_env, "simulated": offline,
        "execution_environment": ctx["execution_environment"],
        "attestation": base_env["attestation"], "runtime_policy": runtime_policy,
        "error_code": "", "error": "", "dtype": dtype_name,
        "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
        "model_fingerprint": "", "manifest_digest": "", "verified_manifest": [],
        "cache_inspection": None,
    }

    def _emit(phase: str, message: str) -> None:
        _emit_progress({"mode": "verify", "phase": phase, "operation_id": ctx["operation_id"],
                        "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
                        "simulated": offline, "execution_environment": ctx["execution_environment"],
                        "message": message})

    _emit("CHECKING_CACHE", "检查云端受管缓存完整性（只加载校验通过的实际文件）。")
    computed_digest = _manifest_digest(entries)
    expected_digest = str(config.get("manifest_digest") or "").strip().lower()
    checks: list[dict[str, Any]] = []
    inspection: dict[str, Any] | None = None
    guard = None
    remaining_fn = None
    identity_before: dict[str, Any] | None = None
    try:
        if len(expected_digest) != 64 or any(ch not in "0123456789abcdef" for ch in expected_digest):
            raise WorkerError("MODEL_MANIFEST_DIGEST_MISSING",
                              "缺少调用方提供的可信文件清单摘要，拒绝执行云端模型验证。")
        if expected_digest != computed_digest:
            raise WorkerError("MODEL_MANIFEST_DIGEST_MISMATCH",
                              "文件清单摘要与调用方提供的可信历史清单不一致，拒绝执行验证。")
        guard, remaining_fn = _integrity_deadline_guard(config)
        guard()
        inspection = _cache_check(config, entries, ctx, abort_check=guard, capture_identity=True)
        identity_before = inspection.get("snapshot_identity")
        if not isinstance(identity_before, dict):
            raise WorkerError("MODEL_SNAPSHOT_CHANGED", "未能捕获受管快照的完整性身份，拒绝加载。")
    except WorkerError as exc:
        if inspection is not None:
            base_result["cache_inspection"] = inspection
        checks = [{"id": "cache_check", "status": "fail", "detail": exc.code},
                  {"id": "load_to_gpu", "status": "skipped", "detail": "完整性校验未通过"},
                  {"id": "inference", "status": "skipped", "detail": "完整性校验未通过"}]
        base_result.update({
            "ok": False, "state": "FAILED", "error_code": exc.code, "error": exc.message,
            "checks": checks, "manifest_digest": computed_digest,
        })
        _emit("COMPLETED", exc.message)
        return base_result
    base_result["cache_inspection"] = inspection
    checks = [{"id": "cache_check", "status": "pass" if inspection["status"] == "CACHED" else "fail",
               "detail": f"status={inspection['status']}"}]
    base_result["checks"] = checks
    if inspection["status"] != "CACHED":
        failure_code = _inspection_failure_code(inspection, entries)
        base_result.update({
            "ok": False, "state": "FAILED",
            "error_code": failure_code,
            "error": (f"云端受管缓存检查未通过（{inspection['status']}/{failure_code}），禁止加载模型或推理；"
                      "请先重新下载/修复并重新验证。"),
        })
        checks.append({"id": "cache_integrity", "status": "fail", "detail": failure_code})
        base_result["checks"] = checks
        _emit("COMPLETED", base_result["error"])
        return base_result

    model_fp = str(inspection.get("manifest_digest") or computed_digest)
    if model_fp != expected_digest:
        checks.append({"id": "cache_check", "status": "fail", "detail": "MODEL_MANIFEST_DIGEST_MISMATCH"})
        base_result.update({"ok": False, "state": "FAILED", "error_code": "MODEL_MANIFEST_DIGEST_MISMATCH",
                            "error": "缓存检查摘要与可信历史清单摘要不一致，禁止加载模型。"})
        _emit("COMPLETED", base_result["error"])
        return base_result
    verified_manifest = [{"path": e["path"], "role": e.get("role") or "", "size": e["size"],
                          "sha256": e["sha256"], "present": True} for e in entries]
    base_result["manifest_digest"] = model_fp
    base_result["verified_manifest"] = verified_manifest
    checks.append({"id": "integrity", "status": "pass",
                   "detail": f"SHA-256 流式校验 {len(entries)} 个文件，清单摘要 {model_fp[:16]}…"})
    base_result["checks"] = checks

    integrity_state: dict[str, Any] = {
        "initial_sha256_completed": bool(inspection.get("hashes_verified")),
        "before_load_recheck_performed": False,
        "before_load_recheck_passed": False,
        "after_load_recheck_performed": False,
        "after_load_recheck_passed": False,
        "loader_entered": False,
        "generation_entered": False,
        "error_code": "",
        "error_phase": "",
    }
    snapshot_identity_sha256 = (
        hashlib.sha256(JSON_STABLE_DUMP(identity_before).encode("utf-8")).hexdigest()
        if isinstance(identity_before, dict) else "")

    def _integrity_summary() -> dict[str, Any]:
        before_ok = bool(integrity_state["before_load_recheck_performed"]
                         and integrity_state["before_load_recheck_passed"])
        after_ok = bool(integrity_state["after_load_recheck_performed"]
                        and integrity_state["after_load_recheck_passed"])
        out: dict[str, Any] = {
            "algorithm": "sha256", "streamed": True,
            "files_verified": len(entries),
            "bytes_verified": sum(int(e["size"]) for e in entries),
            "manifest_digest": model_fp,
            "snapshot_identity_sha256": snapshot_identity_sha256,
            "initial_sha256_completed": bool(integrity_state["initial_sha256_completed"]),
            "before_load_recheck_performed": bool(integrity_state["before_load_recheck_performed"]),
            "before_load_recheck_passed": bool(integrity_state["before_load_recheck_passed"]),
            "after_load_recheck_performed": bool(integrity_state["after_load_recheck_performed"]),
            "after_load_recheck_passed": bool(integrity_state["after_load_recheck_passed"]),
            "loader_entered": bool(integrity_state["loader_entered"]),
            "generation_entered": bool(integrity_state["generation_entered"]),
            "snapshot_rechecked_before_and_after_load": bool(before_ok and after_ok),
        }
        if integrity_state["error_code"]:
            out["error_code"] = str(integrity_state["error_code"])
            out["phase"] = str(integrity_state["error_phase"] or "")
        return out

    torch_mod = None
    transformers = None
    try:
        import torch as _torch  # type: ignore[import-not-found]
        torch_mod = _torch
    except Exception as exc:  # noqa: BLE001
        base_result.update({"state": "DEPENDENCY_MISSING", "error_code": "DEPENDENCY_MISSING",
                            "error": f"云端实例无法导入 PyTorch/ROCm 依赖：{type(exc).__name__}",
                            "checks": checks + [{"id": "load_to_gpu", "status": "fail",
                                                  "detail": "torch import failed"}]})
        _emit("COMPLETED", base_result["error"])
        return base_result
    try:
        import transformers as _transformers  # type: ignore[import-not-found]
        transformers = _transformers
    except Exception as exc:  # noqa: BLE001
        base_result.update({"state": "DEPENDENCY_MISSING", "error_code": "DEPENDENCY_MISSING",
                            "error": f"云端实例无法导入 Transformers 依赖：{type(exc).__name__}",
                            "checks": checks + [{"id": "load_to_gpu", "status": "fail",
                                                  "detail": "transformers import failed"}]})
        _emit("COMPLETED", base_result["error"])
        return base_result

    def _safe_cuda_call(fn, default=None):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    gpu_available = bool(_safe_cuda_call(lambda: torch_mod.cuda.is_available(), False))
    gpu_name = str(_safe_cuda_call(lambda: torch_mod.cuda.get_device_name(0), "") or "")
    mem_info = _safe_cuda_call(lambda: torch_mod.cuda.mem_get_info(0), None)
    vram_total = None
    if isinstance(mem_info, (tuple, list)) and len(mem_info) >= 2:
        try:
            vram_total = int(mem_info[1])
        except (TypeError, ValueError):
            vram_total = None
    rocm_version = ""
    try:
        rocm_version = str(getattr(torch_mod.version, "hip", "") or "")
    except Exception:  # noqa: BLE001
        rocm_version = ""
    pytorch_version = str(getattr(torch_mod, "__version__", "") or "")
    transformers_version = str(getattr(transformers, "__version__", "") or "")
    env = dict(base_env)
    env.update({"gpu_name": gpu_name, "vram_bytes": vram_total,
                "pytorch_version": pytorch_version, "rocm_version": rocm_version,
                "transformers_version": transformers_version, "observed_at": _now()})
    base_result["environment"] = env

    if not gpu_available:
        checks.append({"id": "load_to_gpu", "status": "fail", "detail": "GPU 不可用"})
        base_result.update({"ok": False, "state": "INCOMPATIBLE", "error_code": "GPU_UNAVAILABLE",
                            "error": "云端受控实例未检测到可用 GPU（torch.cuda.is_available() 为 False），未加载模型。",
                            "checks": checks})
        _emit("COMPLETED", base_result["error"])
        return base_result

    dtype_obj = getattr(torch_mod, dtype_name, None)
    if dtype_obj is None:
        checks.append({"id": "load_to_gpu", "status": "fail", "detail": "不支持的 dtype"})
        base_result.update({"ok": False, "state": "FAILED", "error_code": "INVALID_DTYPE",
                            "error": f"不支持的推理精度：{dtype_name}", "checks": checks})
        _emit("COMPLETED", base_result["error"])
        return base_result

    def _fail_integrity(exc: WorkerError, phase: str = "integrity") -> dict[str, Any]:
        integrity_state["error_code"] = exc.code
        integrity_state["error_phase"] = phase
        checks.append({"id": "integrity", "status": "fail", "detail": exc.code})
        checks.append({"id": "load_to_gpu", "status": "skipped", "detail": "完整性校验失败，禁止加载模型"})
        checks.append({"id": "inference", "status": "skipped", "detail": "完整性校验失败，禁止推理"})
        base_result.update({"ok": False, "state": "FAILED", "error_code": exc.code,
                            "error": exc.message, "checks": checks,
                            "model_fingerprint": model_fp, "manifest_digest": model_fp,
                            "verified_manifest": [], "integrity": _integrity_summary()})
        _emit("COMPLETED", exc.message)
        return base_result

    min_inference = float(config.get("min_inference_seconds", 1.0) or 0.0)

    def _pre_load_check(phase: str) -> None:
        integrity_state["before_load_recheck_performed"] = True
        integrity_state["before_load_recheck_passed"] = False
        try:
            assert guard is not None and identity_before is not None
            guard()
            _validate_index_against_manifest(ctx["snapshot_dir"], entries)
            _recheck_snapshot_identity(ctx, entries, identity_before)
            rem = remaining_fn() if callable(remaining_fn) else None
            if rem is not None and (rem <= 0.0 or rem < max(0.0, min_inference)):
                raise WorkerError("MODEL_INTEGRITY_TIMEOUT",
                                  "完整性校验后剩余时间不足以完成加载与最小推理，拒绝加载模型。")
            integrity_state["before_load_recheck_passed"] = True
        except WorkerError as exc:
            integrity_state["error_code"] = exc.code
            integrity_state["error_phase"] = phase
            raise

    try:
        _pre_load_check("pre_load_recheck")
    except WorkerError as exc:
        return _fail_integrity(exc, "pre_load_recheck")

    _emit("LOADING_MODEL", "从受管缓存快照加载分词器。")
    snapshot_dir = ctx["snapshot_dir"]
    load_started = time.monotonic()
    tokenizer = None
    model = None
    load_phase = "before_tokenizer"
    try:
        _pre_load_check("before_tokenizer")
        integrity_state["loader_entered"] = True
        tokenizer = transformers.AutoTokenizer.from_pretrained(
            snapshot_dir, local_files_only=True, trust_remote_code=False)
        tokenizer_done = time.monotonic()
        load_phase = "before_model"
        _pre_load_check("before_model")
        _emit("LOADING_WEIGHTS", "正在从快照加载模型权重。")
        model = transformers.AutoModelForCausalLM.from_pretrained(
            snapshot_dir, torch_dtype=dtype_obj, local_files_only=True, trust_remote_code=False,
            use_safetensors=True)
        weights_ready = time.monotonic()
        _emit("MOVING_TO_GPU", "正在将权重转入显存。")
        strategy = _place_weights(model, torch_mod)
        device_ready = time.monotonic()
        if hasattr(model, "eval"):
            model.eval()
        # 加载完成后再复核同一声明快照未被替换，确保“校验的即加载的”。
        _emit("RECHECKING_MODEL", "正在复核加载后的快照身份。")
        load_phase = "post_load_recheck"
        integrity_state["after_load_recheck_performed"] = True
        assert guard is not None and identity_before is not None
        guard()
        _recheck_snapshot_identity(ctx, entries, identity_before)
        integrity_state["after_load_recheck_passed"] = True
        load_seconds = round(max(0.0, time.monotonic() - load_started), 3)
    except WorkerError as exc:
        try:
            if model is not None:
                del model
            if tokenizer is not None:
                del tokenizer
        except Exception:  # noqa: BLE001
            pass
        return _fail_integrity(exc, load_phase)
    except Exception as exc:  # noqa: BLE001
        load_seconds = round(max(0.0, time.monotonic() - load_started), 3)
        if integrity_state.get("loader_entered"):
            integrity_state["after_load_recheck_performed"] = True
            integrity_state["after_load_recheck_passed"] = False
            try:
                _validate_index_against_manifest(ctx["snapshot_dir"], entries)
                _recheck_snapshot_identity(ctx, entries, identity_before)
            except WorkerError as inf:
                try:
                    if model is not None:
                        del model
                    if tokenizer is not None:
                        del tokenizer
                except Exception:  # noqa: BLE001
                    pass
                return _fail_integrity(inf, "load_failure_recheck")
            else:
                integrity_state["after_load_recheck_passed"] = True
        try:
            if model is not None:
                del model
            if tokenizer is not None:
                del tokenizer
        except Exception:  # noqa: BLE001
            pass
        oom = _is_oom(exc)
        code = "INSUFFICIENT_VRAM" if oom else "MODEL_LOAD_FAILED"
        state = "INSUFFICIENT_VRAM" if oom else "FAILED"
        integrity_state["error_code"] = code
        integrity_state["error_phase"] = "model_load"
        checks.append({"id": "load_to_gpu", "status": "fail",
                       "detail": "CUDA OOM" if oom else f"{type(exc).__name__}"})
        checks.append({"id": "inference", "status": "skipped", "detail": "模型加载失败"})
        base_result.update({"ok": False, "state": state, "error_code": code,
                            "error": ("GPU 显存不足，模型加载失败（CUDA OOM）。" if oom
                                      else f"模型加载到 GPU 失败：{type(exc).__name__}"),
                            "checks": checks, "metrics": {"load_seconds": load_seconds},
                            "model_fingerprint": model_fp, "verified_manifest": [],
                            "integrity": _integrity_summary()})
        _emit("COMPLETED", base_result["error"])
        return base_result

    checks.append({"id": "load_to_gpu", "status": "pass",
                   "detail": f"dtype={dtype_name} load_seconds={load_seconds}"})
    _emit("RUNNING_INFERENCE", "执行最小推理验证（固定短提示词、贪心解码、限制输出长度）。")

    # v3.5.0：验证推理优先使用 tokenizer 聊天模板（Qwen3 关闭思考），模板缺失时安全回退原始短提示词，
    # 避免“验证通过但真实任务因模板/思考模式失败”的假兼容结论。
    prompt = "Hello"
    try:
        _messages = [{"role": "user", "content": "Hello"}]
        if getattr(tokenizer, "chat_template", None) and hasattr(tokenizer, "apply_chat_template"):
            for _kwargs in ({"enable_thinking": False}, {}):
                try:
                    _candidate = tokenizer.apply_chat_template(
                        _messages, tokenize=False, add_generation_prompt=True, **_kwargs)
                    if isinstance(_candidate, str) and _candidate.strip():
                        prompt = _candidate
                        break
                except TypeError:
                    continue
                except Exception:
                    break
    except Exception:
        prompt = "Hello"
    try:
        # 加载完成后、开始推理前复核截止时间；推理结束后再次复核，超时结果不得标记通过。
        if guard is not None:
            guard()
        encoded = tokenizer(prompt, return_tensors="pt")
        if hasattr(encoded, "to"):
            encoded = encoded.to("cuda")
        input_len = int(encoded["input_ids"].shape[-1])
        synchronize = getattr(torch_mod.cuda, "synchronize", None)
        if callable(synchronize):
            try:
                synchronize()
            except Exception:  # noqa: BLE001
                pass
        infer_started = time.monotonic()
        no_grad_ctx = getattr(torch_mod, "no_grad", None) or getattr(torch_mod, "inference_mode", None)
        integrity_state["generation_entered"] = True
        if callable(no_grad_ctx):
            with no_grad_ctx():
                generated = model.generate(**encoded, max_new_tokens=max_new_tokens, do_sample=False)
        else:
            generated = model.generate(**encoded, max_new_tokens=max_new_tokens, do_sample=False)
        if callable(synchronize):
            try:
                synchronize()
            except Exception:  # noqa: BLE001
                pass
        if guard is not None:
            guard()
        inference_seconds = round(max(1e-9, time.monotonic() - infer_started), 3)
        tokens = generated[0, input_len:].tolist()
        if not isinstance(tokens, list):
            tokens = list(tokens)
        tokens = [int(t) for t in tokens]
        output_text = str(tokenizer.decode(tokens, skip_special_tokens=True) or "").strip()
        if not output_text:
            raise WorkerError("INFERENCE_FAILED", "最小推理输出为空，不能视为验证通过。", state="FAILED")
    except WorkerError as exc:
        integrity_state["error_code"] = exc.code
        integrity_state["error_phase"] = "inference"
        checks.append({"id": "inference", "status": "fail", "detail": exc.code})
        base_result.update({"ok": False, "state": exc.state, "error_code": exc.code, "error": exc.message,
                            "checks": checks,
                            "metrics": {"load_seconds": load_seconds, "inference_seconds": None},
                            "model_fingerprint": model_fp,
                            "integrity": _integrity_summary(),
                            **({"verified_manifest": []} if str(exc.code).startswith("MODEL_") else {})})
        _emit("COMPLETED", base_result["error"])
        return base_result
    except Exception as exc:  # noqa: BLE001
        oom = _is_oom(exc)
        code = "INSUFFICIENT_VRAM" if oom else "INFERENCE_FAILED"
        state = "INSUFFICIENT_VRAM" if oom else "FAILED"
        integrity_state["error_code"] = code
        integrity_state["error_phase"] = "inference"
        checks.append({"id": "inference", "status": "fail",
                       "detail": "CUDA OOM" if oom else f"{type(exc).__name__}"})
        base_result.update({"ok": False, "state": state, "error_code": code,
                            "error": ("最小推理时 GPU 显存不足（CUDA OOM）。" if oom
                                      else f"最小推理失败：{type(exc).__name__}"),
                            "checks": checks,
                            "metrics": {"load_seconds": load_seconds, "inference_seconds": None},
                            "model_fingerprint": model_fp, "integrity": _integrity_summary()})
        _emit("COMPLETED", base_result["error"])
        return base_result

    peak = _safe_cuda_call(lambda: torch_mod.cuda.max_memory_allocated(0), None)
    try:
        peak_bytes = int(peak) if peak is not None and int(peak) >= 0 else None
    except (TypeError, ValueError):
        peak_bytes = None
    checks.append({"id": "inference", "status": "pass",
                   "detail": f"output_tokens={len(tokens)} inference_seconds={inference_seconds}"})
    metrics = {
        "load_seconds": load_seconds, "inference_seconds": inference_seconds,
        "load_strategy": strategy, "tokenizer_seconds": round(tokenizer_done-load_started, 3),
        "weight_open_seconds": round(weights_ready-tokenizer_done, 3),
        "device_copy_seconds": round(device_ready-weights_ready, 3),
        "tokens_generated": len(tokens), "input_tokens": input_len,
        "tokens_per_second": round(len(tokens) / max(inference_seconds, 1e-9), 3),
        "peak_vram_bytes": peak_bytes, "vram_total_bytes": vram_total,
    }
    preview = output_text[:300]
    base_result.update({
        "ok": True, "state": "VERIFIED", "verification_state": "VERIFIED",
        "timestamp": _now(), "metrics": metrics, "checks": checks,
        "minimal_inference": {"prompt": prompt, "output_text": output_text,
                              "output_preview": preview, "output_tokens": len(tokens),
                              "max_new_tokens": max_new_tokens, "do_sample": False,
                              "dtype": dtype_name},
        "output_preview": preview, "environment": env,
        "error_code": "", "error": "", "model_fingerprint": model_fp,
        "manifest_digest": model_fp, "verified_manifest": verified_manifest,
        "verified_model_identity": {
            "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
            "dtype": dtype_name, "manifest_digest": model_fp,
            "verification_environment": env,
        },
        "integrity": _integrity_summary(),
        "elapsed_seconds": round(max(0.0, time.monotonic() - started), 3),
    })
    _emit("COMPLETED", "模型加载与最小推理验证通过。")
    return base_result


def _scan_other_snapshot_refs(ctx: dict[str, Any]) -> dict[str, Any]:
    """扫描其他所有 revision 快照对 blob 的引用；任何不完整/异常均 complete=False。"""
    out: dict[str, Any] = {"complete": True, "errors": [], "refs": {}, "ids": set()}
    snapshots_root = ctx["snapshots_root"]
    config = ctx.get("_config") if isinstance(ctx.get("_config"), Mapping) else None
    blobs_dir_real = os.path.abspath(ctx["blobs_dir"])
    try:
        root_lst = os.lstat(snapshots_root)
    except FileNotFoundError:
        return out
    except OSError as exc:
        out["complete"] = False
        out["errors"].append(f"无法读取 snapshots 目录属性：{type(exc).__name__}")
        return out
    if _is_reparse_stat(root_lst):
        out["complete"] = False
        out["errors"].append("snapshots 根是联接/重解析点，拒绝扫描")
        return out
    if stat.S_ISLNK(root_lst.st_mode) or not stat.S_ISDIR(root_lst.st_mode):
        out["complete"] = False
        out["errors"].append("snapshots 根不是普通目录（可能为符号链接）")
        return out
    try:
        children = _list_scandir(snapshots_root, config)
    except OSError as exc:
        out["complete"] = False
        out["errors"].append(f"无法枚举 snapshots 根目录：{type(exc).__name__}")
        return out
    count = 0
    for child in children:
        if child.name == ctx["revision"]:
            continue
        path = os.path.join(snapshots_root, child.name)
        try:
            lst = os.lstat(path)
        except OSError as exc:
            out["complete"] = False
            out["errors"].append(f"无法读取其他快照条目 {child.name[:80]}：{type(exc).__name__}")
            continue
        if _is_reparse_stat(lst) or stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            out["complete"] = False
            out["errors"].append(f"snapshots 中存在链接/联接/非目录条目：{child.name[:80]}")
            continue
        stack = [path]
        while stack:
            directory = stack.pop()
            try:
                entries = _list_scandir(directory, config)
            except OSError as exc:
                out["complete"] = False
                out["errors"].append(f"无法遍历其他快照目录：{type(exc).__name__}")
                continue
            for entry in entries:
                count += 1
                if count > MAX_SCAN_ENTRIES:
                    out["complete"] = False
                    out["errors"].append("其他快照条目数量超过扫描上限，无法确认引用关系。")
                    return out
                ep = os.path.join(directory, entry.name)
                try:
                    elst = os.lstat(ep)
                except OSError as exc:
                    out["complete"] = False
                    out["errors"].append(f"无法读取其他快照条目属性：{type(exc).__name__}")
                    continue
                mode = elst.st_mode
                if _is_reparse_stat(elst):
                    out["complete"] = False
                    out["errors"].append(f"其他快照含联接/重解析点：{entry.name[:80]}")
                    continue
                if stat.S_ISLNK(mode):
                    try:
                        raw_target = os.readlink(ep)
                        joined = raw_target if os.path.isabs(raw_target) else os.path.join(os.path.dirname(ep), raw_target)
                        normalized = os.path.abspath(joined)
                        if _is_within(normalized, blobs_dir_real) or os.path.normcase(normalized).startswith(
                                os.path.normcase(blobs_dir_real) + os.sep):
                            blob_name = os.path.basename(normalized)
                            out["refs"].setdefault(blob_name, []).append(f"{child.name}/{entry.name}")
                        else:
                            resolved = os.path.realpath(ep)
                            if _is_within(resolved, blobs_dir_real):
                                out["refs"].setdefault(os.path.basename(resolved), []).append(
                                    f"{child.name}/{entry.name}")
                    except OSError as exc:
                        out["complete"] = False
                        out["errors"].append(f"无法解析其他快照链接：{type(exc).__name__}")
                elif stat.S_ISDIR(mode):
                    stack.append(ep)
                elif stat.S_ISREG(mode):
                    out["ids"].add((int(elst.st_dev), int(elst.st_ino)))
                else:
                    out["complete"] = False
                    out["errors"].append(f"其他快照含特殊文件：{entry.name[:80]}")
    return out


def _delete_base(config: dict[str, Any], ctx: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": False, "completed": False, "interrupted": False, "not_present": False,
        "deleted_count": 0, "freed_bytes": 0, "deleted_targets": [], "preserved_shared_blobs": [],
        "remaining_files": [], "errors": [], "verified_absent": False,
        "error_code": "", "error_message": "",
        "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
        "manifest_digest": _manifest_digest(entries),
        "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
        "cache_inspection": None,
    }


def _relative_snapshot_target(ctx: dict[str, Any], rel: str) -> str:
    return f"snapshots/{ctx['revision']}/{rel}"


def _unsafe_delete_context_result(config: Mapping[str, Any], exc: WorkerError,
                                  started: float) -> dict[str, Any]:
    """受管路径/结构安全检查拒绝删除时返回明确失败与实际缓存状态 ERROR（不执行任何删除）。"""
    offline = bool(config.get("offline_substitute"))
    exec_env = str(config.get("execution_environment")
                   or ("offline_substitute_cloud" if offline else "live_aup_cloud"))
    repo = str(config.get("repository_id") or "")
    rev = str(config.get("resolved_revision") or "")
    return {
        "ok": False, "completed": False, "interrupted": False, "not_present": False,
        "deleted_count": 0, "freed_bytes": 0, "deleted_targets": [],
        "preserved_shared_blobs": [], "remaining_files": [], "errors": [exc.message],
        "verified_absent": False, "error_code": exc.code, "error_message": exc.message,
        "repository_id": repo, "resolved_revision": rev,
        "simulated": offline, "execution_environment": exec_env,
        "cache_inspection": {
            "checked_at": _now(), "status": "ERROR", "cache_state": "ERROR",
            "label": CACHE_STATE_LABELS["ERROR"], "issues": [exc.message],
            "snapshot_exists": None, "repository_id": repo, "resolved_revision": rev,
            "source": ("live_aup_offline_substitute_worker" if offline else "live_aup_remote_worker"),
            "simulated": offline, "execution_environment": exec_env,
            "offline_substitute": offline,
            "note": "受管缓存路径/结构安全检查失败（链接/联接/重解析点/非法路径），未执行删除。",
        },
        "elapsed_seconds": round(max(0.0, time.monotonic() - started), 3),
    }


def run_delete(config: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        ctx = _resolve_context(config)
    except WorkerError as exc:
        if exc.code in {"UNSAFE_CACHE_ROOT", "UNSAFE_CACHE_STRUCTURE"}:
            return _unsafe_delete_context_result(config, exc, started)
        raise
    entries = _validate_manifest(config)
    base = _delete_base(config, ctx, entries)
    snapshot_dir = ctx["snapshot_dir"]
    blobs_dir = ctx["blobs_dir"]
    blobs_real = os.path.abspath(blobs_dir)

    def _finish(result: dict[str, Any], *, emit_phase: str = "COMPLETED") -> dict[str, Any]:
        try:
            result["cache_inspection"] = _cache_check(config, entries, ctx)
        except Exception as exc:  # noqa: BLE001
            result.setdefault("errors", []).append(f"删除后缓存检查异常：{type(exc).__name__}")
        result["elapsed_seconds"] = round(max(0.0, time.monotonic() - started), 3)
        _emit_progress({"mode": "delete", "phase": emit_phase, "operation_id": ctx["operation_id"],
                        "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
                        "completed": bool(result.get("completed")),
                        "deleted_count": int(result.get("deleted_count") or 0),
                        "freed_bytes": int(result.get("freed_bytes") or 0),
                        "verified_absent": bool(result.get("verified_absent")),
                        "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
                        "message": result.get("error_message") or "受管缓存安全删除完成。"})
        return result

    _emit_progress({"mode": "delete", "phase": "DELETING", "operation_id": ctx["operation_id"],
                    "repository_id": ctx["repo"], "resolved_revision": ctx["revision"],
                    "simulated": ctx["simulated"], "execution_environment": ctx["execution_environment"],
                    "message": "开始检查目标快照与共享引用（fail-closed）。"})

    # 1) 检查目标快照是否存在（不存在/非链接前先验证每一级目录不是链接）
    try:
        try:
            snap_lst = os.lstat(snapshot_dir)
        except FileNotFoundError:
            base.update({"ok": True, "completed": True, "not_present": True, "verified_absent": True,
                         "message": "目标固定 revision 的受管缓存快照不存在，无需删除。"})
            return _finish(base)
        if _is_reparse_stat(snap_lst) or stat.S_ISLNK(snap_lst.st_mode) or not stat.S_ISDIR(snap_lst.st_mode):
            base.update({"error_code": "DELETE_UNSAFE",
                         "error_message": "目标快照路径不是普通目录（可能为符号链接/联接/重解析点/文件），拒绝删除。"})
            return _finish(base, emit_phase="DELETING")
    except OSError as exc:
        base.update({"error_code": "DELETE_UNSAFE",
                     "error_message": f"无法读取目标快照属性：{type(exc).__name__}，拒绝删除。"})
        return _finish(base, emit_phase="DELETING")

    # 2) 严格扫描目标快照结构
    scan = _scan_tree(snapshot_dir, config=ctx.get("_config"))
    if scan["errors"]:
        base.update({"error_code": "DELETE_UNSAFE",
                     "error_message": "目标快照扫描失败/结构异常，拒绝删除：" + "；".join(scan["errors"][:3]),
                     "errors": list(scan["errors"][:20])})
        return _finish(base, emit_phase="DELETING")
    file_set = set(scan["files"])
    link_set = set(scan["links"].keys())
    expected_paths = {e["path"] for e in entries}
    expected_parts = {e["path"] + PART_SUFFIX for e in entries}
    unexpected = sorted((file_set | link_set) - expected_paths - expected_parts)
    if unexpected:
        base.update({"error_code": "DELETE_UNSAFE",
                     "error_message": "目标快照包含未登记/未预期文件，无法证明安全归属，拒绝删除："
                                      + "、".join(unexpected[:5]),
                     "errors": ["unexpected_files: " + ",".join(unexpected[:20])]})
        return _finish(base, emit_phase="DELETING")

    # 3) 解析目标条目：普通文件 / 受管 blob 链接 / .utt_part
    snapshot_items: list[dict[str, Any]] = []
    blob_targets: dict[str, dict[str, Any]] = {}
    for entry in entries:
        rel = entry["path"]
        for suffix in ("", PART_SUFFIX):
            target_rel = rel + suffix
            target_path = os.path.join(snapshot_dir, *target_rel.split("/"))
            if target_rel in link_set:
                if suffix:
                    base.update({"error_code": "DELETE_UNSAFE",
                                 "error_message": f"临时文件 {target_rel} 是符号链接，拒绝删除。"})
                    return _finish(base, emit_phase="DELETING")
                try:
                    raw_target = os.readlink(target_path)
                    joined = raw_target if os.path.isabs(raw_target) else os.path.join(os.path.dirname(target_path), raw_target)
                    normalized = os.path.abspath(joined)
                    if os.path.normcase(os.path.dirname(normalized)) != os.path.normcase(blobs_real):
                        raise WorkerError("DELETE_UNSAFE", f"快照链接 {target_rel} 指向受管 blobs 之外，拒绝删除。")
                    blob_name = os.path.basename(normalized)
                    if not _SHA256_RE.match(blob_name):
                        raise WorkerError("DELETE_UNSAFE", f"快照链接 {target_rel} 的 blob 名称非法，拒绝删除。")
                    blob_lst = os.lstat(normalized)
                    if not stat.S_ISREG(blob_lst.st_mode) or stat.S_ISLNK(blob_lst.st_mode):
                        raise WorkerError("DELETE_UNSAFE", f"快照链接 {target_rel} 的目标不是普通文件，拒绝删除。")
                    item = {"action": "unlink_link", "rel": target_rel, "path": target_path,
                            "size": int(blob_lst.st_size), "blob_path": normalized, "blob_name": blob_name,
                            "blob_dev": int(blob_lst.st_dev), "blob_ino": int(blob_lst.st_ino),
                            "blob_mtime_ns": int(getattr(blob_lst, "st_mtime_ns", 0)),
                            "link_target": raw_target}
                    snapshot_items.append(item)
                    binfo = blob_targets.setdefault(blob_name, {
                        "path": normalized, "size": int(blob_lst.st_size), "dev": int(blob_lst.st_dev),
                        "ino": int(blob_lst.st_ino),
                        "mtime_ns": int(getattr(blob_lst, "st_mtime_ns", 0)),
                        "nlink": int(blob_lst.st_nlink)})
                    _ = binfo
                except OSError as exc:
                    base.update({"error_code": "DELETE_UNSAFE",
                                 "error_message": f"无法读取快照链接 {target_rel}：{type(exc).__name__}，拒绝删除。"})
                    return _finish(base, emit_phase="DELETING")
                except WorkerError as exc:
                    base.update({"error_code": exc.code, "error_message": exc.message})
                    return _finish(base, emit_phase="DELETING")
            elif target_rel in file_set:
                try:
                    flst = os.lstat(target_path)
                except OSError as exc:
                    base.update({"error_code": "DELETE_UNSAFE",
                                 "error_message": f"无法读取目标文件 {target_rel}：{type(exc).__name__}，拒绝删除。"})
                    return _finish(base, emit_phase="DELETING")
                if _is_reparse_stat(flst) or not stat.S_ISREG(flst.st_mode):
                    base.update({"error_code": "DELETE_UNSAFE",
                                 "error_message": f"目标条目 {target_rel} 不是普通文件（或为联接/重解析点），拒绝删除。"})
                    return _finish(base, emit_phase="DELETING")
                snapshot_items.append({"action": "unlink_file", "rel": target_rel, "path": target_path,
                                       "size": int(flst.st_size),
                                       "mtime_ns": int(getattr(flst, "st_mtime_ns", 0)),
                                       "dev": int(flst.st_dev), "ino": int(flst.st_ino)})
                # 快照文件为受管 blob 的硬链接（或硬链接不可用时的受管副本）：
                # 记录对应 blobs/<sha256>，待删除快照链接后再扫描其他引用并按需回收/保留。
                if not suffix:
                    blob_name = str(entry.get("sha256") or "").lower()
                    if _SHA256_RE.match(blob_name) and blob_name not in blob_targets:
                        blob_path = os.path.join(blobs_dir, blob_name)
                        try:
                            blst = os.lstat(blob_path)
                        except OSError:
                            blst = None
                        # 名字为清单 SHA-256 的受管 blobs/<sha>：即使内容/大小已被损坏也属于
                        # 本 revision 的受管缓存；回收前仍会复核无其他快照引用、nlink 与属性未变。
                        if (blst is not None and stat.S_ISREG(blst.st_mode)
                                and not stat.S_ISLNK(blst.st_mode)
                                and not _is_reparse_stat(blst)):
                            blob_targets[blob_name] = {
                                "path": blob_path, "size": int(blst.st_size),
                                "dev": int(blst.st_dev), "ino": int(blst.st_ino),
                                "mtime_ns": int(getattr(blst, "st_mtime_ns", 0)),
                                "nlink": int(blst.st_nlink)}

    # 4) 其他 revision 共享引用完整扫描（失败则绝不删除任何文件）
    refs = _scan_other_snapshot_refs(ctx)
    if not refs["complete"]:
        base.update({"error_code": "SHARED_REFERENCE_SCAN_FAILED",
                     "error_message": "无法完整扫描其他快照的共享 blob 引用（引用关系不明），为避免误删共享权重拒绝删除："
                                      + "；".join(refs["errors"][:3]),
                     "errors": list(refs["errors"][:20])})
        return _finish(base, emit_phase="DELETING")

    # 5) 逐项复核后删除快照内目标（仅本 revision 的清单文件与 .utt_part）
    deleted = 0
    freed = 0
    deleted_targets: list[str] = []
    remaining: list[str] = []
    interrupted = False
    abort_code = ""
    abort_message = ""
    for item in snapshot_items:
        path = item["path"]
        try:
            lst = os.lstat(path)
        except FileNotFoundError:
            remaining.append(_relative_snapshot_target(ctx, item["rel"]))
            continue
        except OSError as exc:
            interrupted = True
            abort_code = "DELETE_CONCURRENT_CHANGE"
            abort_message = f"删除前无法复核目标条目：{type(exc).__name__}；已停止后续删除。"
            remaining.append(_relative_snapshot_target(ctx, item["rel"]))
            break
        if item["action"] == "unlink_link":
            if not stat.S_ISLNK(lst.st_mode):
                interrupted = True
                abort_code = "DELETE_CONCURRENT_CHANGE"
                abort_message = "目标快照链接在删除前发生变化（不再是链接）；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            try:
                if os.readlink(path) != item["link_target"]:
                    raise ValueError("link changed")
            except (OSError, ValueError):
                interrupted = True
                abort_code = "DELETE_CONCURRENT_CHANGE"
                abort_message = "目标快照链接目标在删除前发生变化；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            link_size = item.get("size") or 0
            try:
                os.unlink(path)
            except OSError as exc:
                interrupted = True
                abort_code = "DELETE_FAILED"
                abort_message = f"删除快照链接失败：{type(exc).__name__}；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            deleted += 1
            deleted_targets.append(_relative_snapshot_target(ctx, item["rel"]))
            _ = link_size
        else:
            if not stat.S_ISREG(lst.st_mode):
                interrupted = True
                abort_code = "DELETE_CONCURRENT_CHANGE"
                abort_message = "目标文件在删除前发生变化（不再是普通文件）；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            if (int(getattr(lst, "st_mtime_ns", 0)) != item.get("mtime_ns")
                    or int(lst.st_size) != item.get("size")):
                interrupted = True
                abort_code = "DELETE_CONCURRENT_CHANGE"
                abort_message = "目标文件在删除前大小/修改时间发生变化；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            try:
                os.unlink(path)
            except OSError as exc:
                interrupted = True
                abort_code = "DELETE_FAILED"
                abort_message = f"删除快照文件失败：{type(exc).__name__}；已停止后续删除。"
                remaining.append(_relative_snapshot_target(ctx, item["rel"]))
                break
            deleted += 1
            freed += int(item.get("size") or 0)
            deleted_targets.append(_relative_snapshot_target(ctx, item["rel"]))

    # 6) 回收无共享引用的 blob（执行前再次完整扫描引用并复核 inode/nlink/大小/时间）
    preserved: list[str] = []
    if not interrupted and blob_targets:
        refs2 = _scan_other_snapshot_refs(ctx)
        if not refs2["complete"]:
            interrupted = True
            abort_code = "SHARED_REFERENCE_SCAN_FAILED"
            abort_message = ("删除前复核其他快照共享引用失败，无法确认可安全回收的 blob；"
                             "已保留全部 blobs：" + "；".join(refs2["errors"][:3]))
            preserved.extend(sorted(blob_targets.keys()))
        else:
            for blob_name in sorted(blob_targets.keys()):
                binfo = blob_targets[blob_name]
                blob_path = binfo["path"]
                if blob_name in refs2["refs"] or (binfo["dev"], binfo["ino"]) in refs2["ids"]:
                    preserved.append(blob_name)
                    continue
                try:
                    blst = os.lstat(blob_path)
                except FileNotFoundError:
                    preserved.append(blob_name)
                    continue
                except OSError:
                    interrupted = True
                    abort_code = "DELETE_CONCURRENT_CHANGE"
                    abort_message = "无法复核受管 blob 属性；已保留剩余 blob。"
                    preserved.append(blob_name)
                    break
                if (not stat.S_ISREG(blst.st_mode) or stat.S_ISLNK(blst.st_mode)
                        or int(blst.st_size) != binfo["size"]
                        or int(getattr(blst, "st_mtime_ns", 0)) != binfo["mtime_ns"]
                        or (int(blst.st_dev), int(blst.st_ino)) != (binfo["dev"], binfo["ino"])):
                    interrupted = True
                    abort_code = "DELETE_CONCURRENT_CHANGE"
                    abort_message = "受管 blob 在删除前发生变化（并发写入/替换）；已保留该文件及剩余 blob。"
                    preserved.append(blob_name)
                    break
                if int(blst.st_nlink) > 1:
                    preserved.append(blob_name)
                    continue
                try:
                    os.unlink(blob_path)
                except OSError as exc:
                    interrupted = True
                    abort_code = "DELETE_FAILED"
                    abort_message = f"删除受管 blob 失败：{type(exc).__name__}；已保留剩余缓存。"
                    preserved.append(blob_name)
                    break
                deleted += 1
                freed += int(binfo["size"])
                deleted_targets.append(f"blobs/{blob_name}")

    # 7) 仅移除非空检查后的空目录（非递归删除任何未知内容）
    if not interrupted:
        for d in sorted(scan["dirs"], key=lambda p: p.count("/"), reverse=True):
            dpath = os.path.join(snapshot_dir, *d.split("/"))
            try:
                os.rmdir(dpath)
            except OSError:
                pass
        try:
            os.rmdir(snapshot_dir)
        except OSError as exc:
            if os.path.lexists(snapshot_dir):
                interrupted = True
                abort_code = abort_code or "DELETE_INCOMPLETE"
                abort_message = abort_message or f"快照目录未能清空（可能被并发写入）：{type(exc).__name__}"

    verified_absent = not os.path.lexists(snapshot_dir)
    if os.path.isdir(snapshot_dir) and not os.path.islink(snapshot_dir):
        try:
            remaining = sorted(
                (f"{ctx['revision']}/{e.name}" for e in _list_scandir(snapshot_dir, ctx.get("_config"))))[:50] + remaining
        except OSError:
            remaining.append("snapshots/" + ctx["revision"] + "/<无法枚举>")
    completed = bool(verified_absent and not interrupted)
    base.update({
        "ok": completed, "completed": completed, "interrupted": bool(interrupted),
        "not_present": False, "deleted_count": deleted, "freed_bytes": freed,
        "deleted_targets": deleted_targets[:400],
        "preserved_shared_blobs": preserved[:200],
        "remaining_files": remaining[:50], "verified_absent": bool(verified_absent),
        "error_code": abort_code if interrupted else ("" if completed else "DELETE_INCOMPLETE"),
        "error_message": abort_message if interrupted else (
            "" if completed else "目标快照目录仍存在残留文件，删除未完成。"),
    })
    return _finish(base, emit_phase="VERIFYING" if not completed else "COMPLETED")


def run_worker(config: dict[str, Any]) -> dict[str, Any]:
    mode = str(config.get("mode") or "").strip().lower()
    if mode == "download":
        return run_download(config)
    if mode == "verify":
        return run_verify(config)
    if mode == "delete":
        return run_delete(config)
    if mode == "cache_check":
        ctx = _resolve_context(config)
        entries = _validate_manifest(config)
        result = _cache_check(config, entries, ctx)
        result.update({"ok": result["status"] == "CACHED", "mode": "cache_check"})
        return result
    raise WorkerError("INVALID_MODE", f"不支持的 Worker 模式：{mode}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            raise WorkerError("INVALID_CONFIG", "缺少 Worker 配置文件参数。")
        cfg_path = args[0]
        if not os.path.isabs(cfg_path):
            cfg_path = os.path.join(os.getcwd(), cfg_path)
        with open(cfg_path, "r", encoding="utf-8") as stream:
            config = json.load(stream)
        if not isinstance(config, dict) or config.get("schema") != SCHEMA:
            raise WorkerError("INVALID_CONFIG", "Worker 配置格式或版本无效。")
        result = run_worker(config)
    except WorkerError as exc:
        result = {"ok": False, "completed": False, "state": exc.state,
                  "error_code": exc.code, "error": exc.message, "simulated": None}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "completed": False, "state": "FAILED",
                  "error_code": "WORKER_INTERNAL_ERROR", "error": f"Worker 内部错误：{type(exc).__name__}"}
    _emit_result(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
