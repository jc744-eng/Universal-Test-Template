"""Controlled cloud-side worker for AMD AUP Learning Cloud.

This file is uploaded by the local module into the job directory and executed
inside the isolated Jupyter kernel.  It is intentionally self-contained and
uses only the Python standard library at import time; ``torch`` and
``transformers`` are imported only inside the execution functions.

Security properties:

* Only performs environment checks, model loading, token generation and
  writing JSONL results.  It never executes model output.
* Never reads or prints the API token or any environment secret.
* Trusts only the exact model revision and disables ``trust_remote_code``.
* Writes each result record with ``flush`` + ``fsync`` and writes a SHA-256
  manifest when finished so the local side can verify completeness.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping

WORKER_VERSION = "1"
MANIFEST_SCHEMA = "aup-result-manifest-1"
PROGRESS_PREFIX = "AUP_PROGRESS "
RESULT_PREFIX = "AUP_RESULT "


def canonical_digest(obj: Any) -> str:
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _emit_progress(event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    print(PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)


def _emit_result(result: dict[str, Any]) -> None:
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False), flush=True)


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error_code": code, "message": message[:800], **extra}


def _short_exc(exc: BaseException, limit: int = 500) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


def _prepare_workdir(config: dict[str, Any]) -> None:
    workdir = config.get("workdir")
    if not isinstance(workdir, str) or not workdir:
        return
    expected_name = os.path.basename(workdir.rstrip("/\\"))
    if os.path.basename(os.getcwd()) != expected_name and os.path.isdir(workdir):
        os.chdir(workdir)


def _output_cap(generation: dict[str, Any] | None) -> int:
    # The worker is uploaded as a standalone script, without the local config module.
    gen = {} if generation is None else generation
    cap = gen.get("max_new_tokens_cap", 4096)
    total = gen.get("max_total_tokens", 8192)
    if (type(cap) is not int or type(total) is not int or not 1 <= cap < 10_000_000
            or not cap < total <= 10_000_000):
        raise ValueError("generation token limits invalid")
    return cap


def _validate_requests(rows: Any, generation: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cap = _output_cap(generation)
    if not isinstance(rows, list) or not rows:
        raise ValueError("请求文件为空")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    import re

    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {"id", "messages", "max_new_tokens"}:
            raise ValueError(f"第 {i + 1} 条请求字段非法")
        rid = row["id"]
        if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", rid) or rid in seen:
            raise ValueError(f"第 {i + 1} 条请求 id 非法或重复")
        seen.add(rid)
        budget = row["max_new_tokens"]
        if type(budget) is not int or not (1 <= budget <= cap):
            raise ValueError(f"请求 {rid} max_new_tokens 非法")
        msgs = row["messages"]
        if not isinstance(msgs, list) or not msgs or msgs[-1].get("role") != "user":
            raise ValueError(f"请求 {rid} messages 非法")
        for msg in msgs:
            if (
                not isinstance(msg, dict)
                or set(msg) != {"role", "content"}
                or msg.get("role") not in {"user", "assistant", "system"}
                or not isinstance(msg.get("content"), str)
            ):
                raise ValueError(f"请求 {rid} 消息非法")
        out.append(row)
    return out


def _read_requests(path: str, generation: dict[str, Any] | None = None) -> tuple[bytes, list[dict[str, Any]]]:
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    return raw, _validate_requests(rows, generation)


def _wall_time() -> float:
    return time.time()


def _mono_time() -> float:
    return time.monotonic()


_REPARSE_ATTR = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _is_reparse_stat(st: os.stat_result) -> bool:
    try:
        if int(getattr(st, "st_file_attributes", 0) or 0) & _REPARSE_ATTR:
            return True
        return int(getattr(st, "st_reparse_tag", 0) or 0) != 0
    except Exception:  # noqa: BLE001
        return False


class _IntegrityFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _safe_rel(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 500:
        return False
    if value.startswith(("/", "\\")) or "\\" in value or "\x00" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    parts = value.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _stable_dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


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
            0x02000000 | 0x00200000,  # FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT
            None,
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
                raise _IntegrityFailure("MODEL_FILE_MISSING", f"受管路径在读取身份期间消失：{os.fspath(path)[:160]}")
            raise _IntegrityFailure("MODEL_INTEGRITY_FAILED", "无法读取受管路径的 Windows ChangeTime，拒绝继续。")
    else:
        change_ns = int(st.st_ctime_ns)
    ident["change_time_ns"] = int(change_ns)
    return ident


def _canonical_manifest_entries(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单为空或格式非法，拒绝加载。")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单项格式非法。")
        if item.get("present", True) is not True:
            raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单包含未就绪文件。")
        rel = item.get("path")
        if not _safe_rel(rel) or rel in seen:
            raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单包含非法或重复路径。")
        size = item.get("size")
        sha = str(item.get("sha256") or "").strip().lower()
        if type(size) is not int or size < 0 or len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise _IntegrityFailure("MODEL_MANIFEST_INVALID", f"已验证文件清单缺少有效大小/SHA-256（{rel}）。")
        seen.add(rel)
        out.append({"path": rel, "role": str(item.get("role") or ""), "size": int(size),
                    "sha256": sha, "present": True})
    out.sort(key=lambda entry: entry["path"])
    return out


def _manifest_digest(entries: list[dict[str, Any]]) -> str:
    material = [{"path": e["path"], "role": e.get("role") or "", "size": e["size"],
                 "sha256": e["sha256"], "present": True} for e in sorted(entries, key=lambda x: x["path"])]
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _decode_verified_binding(model_cfg: dict[str, Any]) -> dict[str, Any] | None:
    if not bool(model_cfg.get("require_verified_manifest")):
        return None
    try:
        raw_manifest = json.loads(str(model_cfg.get("verified_manifest_json") or ""))
        raw_identity = json.loads(str(model_cfg.get("verified_model_identity_json") or ""))
    except Exception as exc:  # noqa: BLE001
        raise _IntegrityFailure("MODEL_MANIFEST_INVALID", f"已验证文件清单/模型身份 JSON 无法解析：{type(exc).__name__}") from exc
    entries = _canonical_manifest_entries(raw_manifest)
    digest = str(model_cfg.get("verified_manifest_digest") or "").strip().lower()
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise _IntegrityFailure("MODEL_MANIFEST_DIGEST_MISMATCH", "缺少合法可信文件清单摘要，拒绝加载。")
    actual_digest = _manifest_digest(entries)
    if digest != actual_digest:
        raise _IntegrityFailure("MODEL_MANIFEST_DIGEST_MISMATCH", "已验证文件清单与其摘要不一致，拒绝加载。")
    if not isinstance(raw_identity, dict):
        raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "模型身份绑定格式非法。")
    if str(raw_identity.get("repository_id") or "").casefold() != str(model_cfg.get("name") or "").casefold() \
            or str(raw_identity.get("resolved_revision") or "").lower() != str(model_cfg.get("revision") or "").lower() \
            or str(raw_identity.get("dtype") or "").lower() != str(model_cfg.get("dtype") or "float16").lower() \
            or str(raw_identity.get("manifest_digest") or "").lower() != digest:
        raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "模型仓库/revision/精度/清单摘要与已验证身份不一致，拒绝加载。")
    paths = {entry["path"] for entry in entries}
    roles = {entry["role"] for entry in entries}
    if "config.json" not in paths:
        raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单缺少 config.json。")
    if not ({"tokenizer.json", "tokenizer_config.json"} & paths):
        raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单缺少 tokenizer 文件。")
    weights = [e for e in entries if e["role"] in {"weight_shard", "weight"} or e["path"].endswith(".safetensors")]
    if not weights:
        raise _IntegrityFailure("MODEL_MANIFEST_INVALID", "已验证文件清单缺少权重文件。")
    indexes = [e for e in entries if e["role"] in {"safetensors_index", "weight_index"}
               or e["path"].endswith(".safetensors.index.json")]
    if len(weights) > 1 and not indexes:
        raise _IntegrityFailure("MODEL_WEIGHT_INDEX_MISMATCH", "多分片权重缺少已验证的索引文件。")
    _ = roles
    return {"entries": entries, "digest": digest, "identity": raw_identity}


def _entry_identity(snapshot_dir: str, rel: str, blobs_real: str) -> dict[str, Any]:
    if not _safe_rel(rel):
        raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"清单文件路径非法：{rel}")
    parts = rel.split("/")
    current = snapshot_dir
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        if index < len(parts) - 1:
            if not os.path.lexists(current):
                raise _IntegrityFailure("MODEL_FILE_MISSING", f"缺少登记目录：{'/'.join(parts[:index + 1])}")
            lst = os.lstat(current)
            if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
                raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"登记目录为链接/重解析点：{rel}")
    if not os.path.lexists(current):
        raise _IntegrityFailure("MODEL_FILE_MISSING", f"缺少登记文件：{rel}")
    lst = os.lstat(current)
    is_link = stat.S_ISLNK(lst.st_mode)
    if not is_link and _is_reparse_stat(lst):
        raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"登记路径为联接/重解析点：{rel}")
    if not is_link and not stat.S_ISREG(lst.st_mode):
        raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"登记路径不是普通文件：{rel}")
    if is_link:
        raw_target = os.readlink(current)
        joined = raw_target if os.path.isabs(raw_target) else os.path.join(os.path.dirname(current), raw_target)
        normalized = os.path.abspath(joined)
        if os.path.normcase(os.path.dirname(normalized)) != os.path.normcase(blobs_real):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"快照链接目标越界（仅允许受管 blobs 目录）：{rel}")
        if not os.path.lexists(normalized):
            raise _IntegrityFailure("MODEL_FILE_MISSING", f"快照链接目标缺失：{rel}")
        target_lst = os.lstat(normalized)
        if stat.S_ISLNK(target_lst.st_mode) or _is_reparse_stat(target_lst) or not stat.S_ISREG(target_lst.st_mode):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"快照链接目标不是受管普通文件：{rel}")
        return {"rel": rel, "kind": "link", "target": normalized,
                "link": _lstat_identity(lst, current), "stat": _lstat_identity(target_lst, normalized)}
    return {"rel": rel, "kind": "file", "target": None, "link": None,
            "stat": _lstat_identity(lst, current)}


def _capture_snapshot_identity(snapshot_dir: str, entries: list[dict[str, Any]], blobs_dir: str) -> dict[str, Any]:
    chain: dict[str, Any] = {}
    repo_dir = os.path.dirname(os.path.dirname(snapshot_dir))
    cache_root = os.path.dirname(repo_dir)
    for label, path in (("cache_root", cache_root), ("repo_dir", repo_dir),
                        ("snapshots_root", os.path.dirname(snapshot_dir)), ("snapshot_dir", snapshot_dir)):
        if not os.path.lexists(path):
            raise _IntegrityFailure("MODEL_FILE_MISSING", f"受管缓存路径缺失（{label}）")
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"受管缓存路径为符号链接/联接/重解析点（{label}）")
        chain[label] = _lstat_identity(lst, path)
    if os.path.lexists(blobs_dir):
        blobs_lst = os.lstat(blobs_dir)
        if stat.S_ISLNK(blobs_lst.st_mode) or _is_reparse_stat(blobs_lst) or not stat.S_ISDIR(blobs_lst.st_mode):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", "受管缓存路径为符号链接/联接/重解析点（blobs_dir）")
        chain["blobs_dir"] = _lstat_identity(blobs_lst, blobs_dir)
    blobs_real = os.path.abspath(blobs_dir)
    records = {entry["path"]: _entry_identity(snapshot_dir, entry["path"], blobs_real) for entry in entries}
    return {"chain": chain, "entries": records}


def _validate_weight_index(snapshot_dir: str, entries: list[dict[str, Any]]) -> None:
    indexes = [e for e in entries if e["role"] in {"safetensors_index", "weight_index"}
               or e["path"].endswith(".safetensors.index.json")]
    weights = [e for e in entries if e["role"] in {"weight_shard", "weight"} or e["path"].endswith(".safetensors")]
    if len(indexes) > 1:
        raise _IntegrityFailure("MODEL_WEIGHT_INDEX_MISMATCH", "已验证清单包含多个权重索引。")
    if not indexes:
        if len(weights) != 1:
            raise _IntegrityFailure("MODEL_WEIGHT_INDEX_MISMATCH", "多权重文件缺少已验证索引。")
        return
    index_path = os.path.join(snapshot_dir, *indexes[0]["path"].split("/"))
    try:
        with open(index_path, "r", encoding="utf-8") as fp:
            index = json.load(fp)
    except Exception as exc:  # noqa: BLE001
        raise _IntegrityFailure("MODEL_WEIGHT_INDEX_INVALID", f"权重索引无法解析：{type(exc).__name__}") from exc
    weight_map = index.get("weight_map") if isinstance(index, dict) else None
    if not isinstance(weight_map, dict) or not weight_map:
        raise _IntegrityFailure("MODEL_WEIGHT_INDEX_INVALID", "权重索引缺少有效 weight_map。")
    referenced: set[str] = set()
    for target in weight_map.values():
        if not isinstance(target, str) or not _safe_rel(target) or not target.endswith(".safetensors"):
            raise _IntegrityFailure("MODEL_WEIGHT_INDEX_MISMATCH", "权重索引包含非法分片文件名。")
        referenced.add(target)
    manifest_weights = {e["path"] for e in weights}
    if not referenced or referenced != manifest_weights:
        raise _IntegrityFailure("MODEL_WEIGHT_INDEX_MISMATCH", "权重索引引用的分片与已验证清单不一致。")


def _snapshot_only_expected(snapshot_dir: str, entries: list[dict[str, Any]]) -> None:
    expected = {entry["path"] for entry in entries}
    found: set[str] = set()
    for root, dirs, files in os.walk(snapshot_dir, topdown=True, followlinks=False):
        rel_root = os.path.relpath(root, snapshot_dir)
        rel_root = "" if rel_root == "." else rel_root.replace(os.sep, "/")
        for name in list(dirs):
            full = os.path.join(root, name)
            try:
                lst = os.lstat(full)
            except OSError as exc:
                raise _IntegrityFailure("MODEL_FILE_MISSING", f"无法读取快照目录：{name}") from exc
            if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
                raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"快照目录包含链接/联接目录：{name}")
        for name in files:
            rel = f"{rel_root}/{name}" if rel_root else name
            if rel not in expected:
                raise _IntegrityFailure("MODEL_INTEGRITY_UNEXPECTED_FILE", f"快照包含未登记文件，拒绝加载：{rel[:120]}")
            found.add(rel)
    missing = sorted(expected - found)
    if missing:
        raise _IntegrityFailure("MODEL_FILE_MISSING", "快照缺少登记文件：" + "、".join(missing[:5]))


class _ModelIntegrity:
    def __init__(self, entries: list[dict[str, Any]], digest: str, identity: dict[str, Any],
                 snapshot_dir: str, blobs_dir: str, snapshot_identity: dict[str, Any],
                 mono_deadline: float, wall_deadline: float, *,
                 min_inference_seconds: float = 0.0,
                 model_cfg: dict[str, Any] | None = None,
                 cache_dir: str | None = None) -> None:
        self.entries = entries
        self.digest = digest
        self.identity = identity
        self.snapshot_dir = snapshot_dir
        self.blobs_dir = blobs_dir
        self.snapshot_identity = snapshot_identity
        self.mono_deadline = mono_deadline
        self.wall_deadline = wall_deadline
        self.bytes_verified = sum(int(entry["size"]) for entry in entries)
        self.snapshot_identity_sha256 = hashlib.sha256(_stable_dump(snapshot_identity).encode("utf-8")).hexdigest()
        model_cfg = model_cfg or {}
        self.model_name = str(model_cfg.get("name") or "")
        self.model_revision = str(model_cfg.get("revision") or "")
        self.model_dtype = str(model_cfg.get("dtype") or "float16").lower()
        self.entries_dump = _stable_dump(entries)
        self.identity_dump = _stable_dump(identity)
        self.expected_cache_dir = os.path.normcase(os.path.abspath(cache_dir or ""))
        self.expected_snapshot_dir = os.path.normcase(os.path.abspath(snapshot_dir))
        self.expected_blobs_dir = os.path.normcase(os.path.abspath(blobs_dir))
        self.min_inference_seconds = max(0.0, float(min_inference_seconds or 0.0))
        self.verified_file_count = 0
        self.verified_bytes = 0
        self.initial_sha256_completed = False
        self.before_load_recheck_performed = False
        self.before_load_recheck_passed = False
        self.after_load_recheck_performed = False
        self.after_load_recheck_passed = False
        self.loader_entered = False
        self.generation_entered = False
        self.last_error_code: str | None = None
        self.last_error_phase: str | None = None

    def remaining(self) -> float:
        return max(0.0, min(self.mono_deadline - _mono_time(), self.wall_deadline - _wall_time()))

    def check_deadline(self) -> None:
        if self.remaining() <= 0.0:
            raise _IntegrityFailure("MODEL_INTEGRITY_TIMEOUT", "完整性校验或加载超过操作安全截止时间，拒绝继续。")

    def _check_snapshot_time(self, min_remaining: float = 0.0) -> None:
        rem = self.remaining()
        if rem <= 0.0:
            raise _IntegrityFailure("MODEL_INTEGRITY_TIMEOUT", "操作剩余时间已耗尽，拒绝加载或推理。")
        if min_remaining > 0.0 and rem < min_remaining:
            raise _IntegrityFailure(
                "MODEL_INTEGRITY_TIMEOUT",
                "完整性校验后剩余时间不足以完成加载与最短推理，拒绝加载模型或推理。")

    def _record_error(self, inf: _IntegrityFailure, phase: str) -> None:
        self.last_error_code = inf.code
        self.last_error_phase = phase

    def _validate_load_target(self, model_cfg: dict[str, Any], cache: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(model_cfg, dict) or not isinstance(cache, dict):
            raise _IntegrityFailure("MODEL_INTEGRITY_REQUIRED", "模型配置或缓存配置格式非法，拒绝加载。")
        if not bool(model_cfg.get("require_verified_manifest")):
            raise _IntegrityFailure("MODEL_INTEGRITY_REQUIRED", "动态模型缺少已验证完整性绑定，拒绝加载。")
        if (str(model_cfg.get("name") or "") != self.model_name
                or str(model_cfg.get("revision") or "") != self.model_revision
                or str(model_cfg.get("dtype") or "float16").lower() != self.model_dtype):
            raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "加载前模型仓库/revision/dtype 与初始校验不一致，拒绝加载。")
        binding = _decode_verified_binding(model_cfg)
        if binding is None:
            raise _IntegrityFailure("MODEL_INTEGRITY_REQUIRED", "动态模型可信清单绑定缺失，拒绝加载。")
        if (binding["digest"] != self.digest
                or _stable_dump(binding["entries"]) != self.entries_dump
                or _stable_dump(binding["identity"]) != self.identity_dump):
            raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "加载前可信清单/摘要/身份与初始校验不一致，拒绝加载。")
        cache_dir = str(cache.get("cache_dir") or "")
        cache_dirs = [os.path.expanduser(str(p)) for p in (model_cfg.get("cache_dirs", []) or [])]
        if not cache_dir or not any(
                os.path.normcase(os.path.abspath(cache_dir)) == os.path.normcase(os.path.abspath(candidate))
                for candidate in cache_dirs):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", "加载前缓存目录不在受管 cache_dirs 内，拒绝加载。")
        if not cache.get("found"):
            raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "加载前缓存状态不再标记为已找到，拒绝加载。")
        norm_cache = os.path.normcase(os.path.abspath(cache_dir))
        if norm_cache != self.expected_cache_dir:
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", "加载前缓存目录与初始校验路径不一致，拒绝加载。")
        repo_dir = os.path.join(cache_dir, "models--" + self.model_name.replace("/", "--"))
        snapshots_root = os.path.join(repo_dir, "snapshots")
        expected_snapshot = os.path.join(snapshots_root, self.model_revision.lower())
        expected_blobs = os.path.join(repo_dir, "blobs")
        if os.path.normcase(os.path.abspath(expected_snapshot)) != self.expected_snapshot_dir:
            raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "加载前快照路径与仓库/固定 revision 不一致，拒绝加载。")
        if os.path.normcase(os.path.abspath(expected_blobs)) != self.expected_blobs_dir:
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", "加载前 blobs 路径与受管布局不一致，拒绝加载。")
        if os.path.normcase(os.path.abspath(str(cache.get("snapshot_path") or ""))) != self.expected_snapshot_dir:
            raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "加载前 cache.snapshot_path 与固定快照不一致，拒绝加载。")
        return {"snapshot_dir": self.snapshot_dir, "cache_dir": cache_dir,
                "revision": self.model_revision, "repository_id": self.model_name}

    def recheck_unchanged(self) -> None:
        _snapshot_only_expected(self.snapshot_dir, self.entries)
        _validate_weight_index(self.snapshot_dir, self.entries)
        current = _capture_snapshot_identity(self.snapshot_dir, self.entries, self.blobs_dir)
        if _stable_dump(current) != _stable_dump(self.snapshot_identity):
            raise _IntegrityFailure("MODEL_SNAPSHOT_CHANGED", "校验完成后受管快照路径/文件属性/内容身份发生变化，拒绝加载或推理。")

    def before_load_recheck(self, model_cfg: dict[str, Any], cache: dict[str, Any], *,
                            phase: str = "before_load_recheck") -> dict[str, Any]:
        self.before_load_recheck_performed = True
        self.before_load_recheck_passed = False
        try:
            self._check_snapshot_time(self.min_inference_seconds)
            target = self._validate_load_target(model_cfg, cache)
            self._check_snapshot_time(self.min_inference_seconds)
            self.recheck_unchanged()
            self._check_snapshot_time(self.min_inference_seconds)
            self.before_load_recheck_passed = True
            return target
        except _IntegrityFailure as inf:
            self._record_error(inf, phase)
            raise

    def after_load_recheck(self, model_cfg: dict[str, Any], cache: dict[str, Any], *,
                           phase: str = "post_load_recheck") -> dict[str, Any]:
        self.after_load_recheck_performed = True
        self.after_load_recheck_passed = False
        try:
            self._check_snapshot_time(0.0)
            target = self._validate_load_target(model_cfg, cache)
            self.recheck_unchanged()
            self._check_snapshot_time(0.0)
            self.after_load_recheck_passed = True
            return target
        except _IntegrityFailure as inf:
            self._record_error(inf, phase)
            raise

    def after_load_failure_recheck(self, model_cfg: dict[str, Any], cache: dict[str, Any], *,
                                   phase: str = "load_failure_recheck") -> dict[str, Any]:
        self.after_load_recheck_performed = True
        self.after_load_recheck_passed = False
        try:
            target = self._validate_load_target(model_cfg, cache)
            self.recheck_unchanged()
            self.after_load_recheck_passed = True
            return target
        except _IntegrityFailure as inf:
            self._record_error(inf, phase)
            raise

    def summary(self) -> dict[str, Any]:
        before_ok = bool(self.before_load_recheck_performed and self.before_load_recheck_passed)
        after_ok = bool(self.after_load_recheck_performed and self.after_load_recheck_passed)
        out = {
            "algorithm": "sha256", "streamed": True,
            "files_verified": int(self.verified_file_count),
            "bytes_verified": int(self.verified_bytes),
            "manifest_digest": self.digest,
            "snapshot_identity_sha256": self.snapshot_identity_sha256,
            "initial_sha256_completed": bool(self.initial_sha256_completed),
            "before_load_recheck_performed": bool(self.before_load_recheck_performed),
            "before_load_recheck_passed": bool(self.before_load_recheck_passed),
            "after_load_recheck_performed": bool(self.after_load_recheck_performed),
            "after_load_recheck_passed": bool(self.after_load_recheck_passed),
            "loader_entered": bool(self.loader_entered),
            "generation_entered": bool(self.generation_entered),
            "snapshot_rechecked_before_and_after_load": bool(before_ok and after_ok),
        }
        if self.last_error_code:
            out["error_code"] = self.last_error_code
            out["phase"] = self.last_error_phase or ""
        return out


def _integrity_summary_error(code: str, phase: str) -> dict[str, Any]:
    return {
        "algorithm": "sha256", "streamed": True, "files_verified": 0, "bytes_verified": 0,
        "initial_sha256_completed": False,
        "before_load_recheck_performed": False, "before_load_recheck_passed": False,
        "after_load_recheck_performed": False, "after_load_recheck_passed": False,
        "loader_entered": False, "generation_entered": False,
        "snapshot_rechecked_before_and_after_load": False,
        "error_code": code, "phase": phase,
    }


def _verify_model_integrity(model_cfg: dict[str, Any], cache: dict[str, Any], *,
                            deadline_epoch: Any, time_budget_seconds: Any,
                            min_inference_seconds: float) -> _ModelIntegrity | None:
    binding = _decode_verified_binding(model_cfg)
    if binding is None:
        return None
    entries = binding["entries"]
    digest = binding["digest"]
    repo = str(model_cfg.get("name") or "")
    revision = str(model_cfg.get("revision") or "").lower()
    cache_dirs = [os.path.expanduser(str(path)) for path in model_cfg.get("cache_dirs", [])]
    cache_dir = str(cache.get("cache_dir") or "")
    expected_repo_dir = os.path.join(cache_dir, "models--" + repo.replace("/", "--"))
    expected_snapshot = os.path.join(expected_repo_dir, "snapshots", revision)
    blobs_dir = os.path.join(expected_repo_dir, "blobs")
    if not cache_dir or not any(os.path.normcase(os.path.abspath(cache_dir)) == os.path.normcase(os.path.abspath(candidate))
                                for candidate in cache_dirs):
        raise _IntegrityFailure("MODEL_PATH_UNSAFE", "缓存目录不在受管 cache_dirs 内，拒绝加载。")
    if not cache.get("found") or os.path.normcase(os.path.abspath(str(cache.get("snapshot_path") or ""))) != os.path.normcase(expected_snapshot):
        raise _IntegrityFailure("MODEL_IDENTITY_MISMATCH", "快照路径与仓库/revision 受管布局不一致，拒绝加载。")
    snapshot_dir = expected_snapshot
    for label, path in (("cache_root", cache_dir), ("repo_dir", expected_repo_dir),
                        ("snapshots_root", os.path.join(expected_repo_dir, "snapshots")),
                        ("snapshot_dir", snapshot_dir)):
        if not os.path.lexists(path):
            raise _IntegrityFailure("MODEL_FILE_MISSING", f"受管缓存路径缺失（{label}）。")
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or _is_reparse_stat(lst) or not stat.S_ISDIR(lst.st_mode):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", f"受管缓存路径为符号链接/联接/重解析点（{label}）。")
    # 标准 Hugging Face 缓存含 blobs/；模拟/直接拷贝缓存可只有实体快照文件。
    # 若 blobs_dir 存在则必须为受管真实目录；快照内任何链接仍必须指向该目录内的普通文件。
    if os.path.lexists(blobs_dir):
        blobs_lst = os.lstat(blobs_dir)
        if stat.S_ISLNK(blobs_lst.st_mode) or _is_reparse_stat(blobs_lst) or not stat.S_ISDIR(blobs_lst.st_mode):
            raise _IntegrityFailure("MODEL_PATH_UNSAFE", "受管缓存路径为符号链接/联接/重解析点（blobs_dir）。")
    # ---- 时间预算：绝对 wall 截止时间 + 调用方剩余时间（单调时钟）----
    if isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float)) \
            or not math.isfinite(float(deadline_epoch)) or float(deadline_epoch) <= 0:
        raise _IntegrityFailure("INVALID_TIME_BUDGET", "操作截止时间非法或缺失，拒绝执行模型完整性校验。")
    wall_deadline = float(deadline_epoch)
    now_wall = _wall_time()
    now_mono = _mono_time()
    mono_candidates = [now_mono + max(0.0, wall_deadline - now_wall)]
    if time_budget_seconds is not None:
        if isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)) \
                or not math.isfinite(float(time_budget_seconds)) or float(time_budget_seconds) < 0:
            raise _IntegrityFailure("INVALID_TIME_BUDGET", "剩余时间预算非法，拒绝执行模型完整性校验。")
        mono_candidates.append(now_mono + float(time_budget_seconds))
    mono_deadline = min(mono_candidates)
    if min(mono_deadline - now_mono, wall_deadline - now_wall) <= 0:
        raise _IntegrityFailure("MODEL_INTEGRITY_TIMEOUT", "操作剩余时间已耗尽，拒绝执行模型完整性校验。")
    tracker = _ModelIntegrity(entries, digest, binding["identity"], snapshot_dir, blobs_dir,
                              {"chain": {}, "entries": {}}, mono_deadline, wall_deadline,
                              min_inference_seconds=min_inference_seconds,
                              model_cfg=model_cfg, cache_dir=cache_dir)
    try:
        _snapshot_only_expected(snapshot_dir, entries)
        blobs_real = os.path.abspath(blobs_dir)
        identity_entries: dict[str, Any] = {}
        for entry in entries:
            tracker.check_deadline()
            rel = entry["path"]
            before = _entry_identity(snapshot_dir, rel, blobs_real)
            actual_path = before["target"] if before["kind"] == "link" else os.path.join(snapshot_dir, *rel.split("/"))
            digest_obj = hashlib.sha256()
            total = 0
            try:
                with open(actual_path, "rb") as stream:
                    while True:
                        tracker.check_deadline()
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        digest_obj.update(chunk)
                        total += len(chunk)
                        tracker.check_deadline()
            except _IntegrityFailure:
                raise
            except OSError as exc:
                raise _IntegrityFailure("MODEL_FILE_MISSING", f"无法读取登记文件 {rel}：{type(exc).__name__}") from exc
            after = _entry_identity(snapshot_dir, rel, blobs_real)
            if _stable_dump(before) != _stable_dump(after):
                raise _IntegrityFailure("MODEL_SNAPSHOT_CHANGED", f"完整性校验期间文件发生变化：{rel}")
            if total != int(entry["size"]):
                raise _IntegrityFailure("MODEL_SIZE_MISMATCH", f"文件大小与已验证清单不一致：{rel}")
            if digest_obj.hexdigest() != entry["sha256"]:
                raise _IntegrityFailure("MODEL_SHA256_MISMATCH", f"文件 SHA-256 与已验证清单不一致：{rel}")
            identity_entries[rel] = after
            tracker.verified_file_count += 1
            tracker.verified_bytes += total
        tracker.initial_sha256_completed = True
        tracker.check_deadline()
        _validate_weight_index(snapshot_dir, entries)
        tracker.check_deadline()
        captured = _capture_snapshot_identity(snapshot_dir, entries, blobs_dir)
        if _stable_dump(captured.get("entries")) != _stable_dump(identity_entries):
            raise _IntegrityFailure("MODEL_SNAPSHOT_CHANGED", "完整性校验完成后登记文件身份已发生变化，拒绝加载。")
        tracker.snapshot_identity = captured
        tracker.snapshot_identity_sha256 = hashlib.sha256(_stable_dump(tracker.snapshot_identity).encode("utf-8")).hexdigest()
        if tracker.remaining() <= 0.0:
            raise _IntegrityFailure("MODEL_INTEGRITY_TIMEOUT", "完整性校验后剩余时间已耗尽。")
        return tracker
    except _IntegrityFailure as inf:
        tracker.last_error_code = inf.code
        tracker.last_error_phase = "integrity_check"
        inf.integrity_summary = tracker.summary()  # type: ignore[attr-defined]
        raise


def _manifest_cache_candidate(model_config: dict[str, Any]) -> dict[str, Any] | None:
    """为动态模型定位受管快照路径，供完整性复核区分缺失/篡改/非法索引等错误。"""
    model_name = str(model_config.get("name") or "")
    revision = str(model_config.get("revision") or "").lower()
    if not model_name or not revision:
        return None
    repo_dir_name = "models--" + model_name.replace("/", "--")
    for cache_dir in model_config.get("cache_dirs", []) or []:
        cache_dir = os.path.expanduser(str(cache_dir))
        snapshot = os.path.join(cache_dir, repo_dir_name, "snapshots", revision)
        if os.path.lexists(snapshot):
            return {
                "found": True,
                "cache_dir": cache_dir,
                "snapshot_path": snapshot,
                "checked": [{"cache_dir": cache_dir, "reason": "integrity_candidate"}],
            }
    return None


def find_model_cache(model_config: dict[str, Any]) -> dict[str, Any]:
    model_name = str(model_config["name"])
    revision = str(model_config["revision"])
    min_size_gib = float(model_config.get("min_model_size_gib", 12.0))
    min_size = int(min_size_gib * (1024**3))
    repo_dir_name = "models--" + model_name.replace("/", "--")
    cache_dirs = [os.path.expanduser(str(p)) for p in model_config.get("cache_dirs", [])]
    checked: list[dict[str, Any]] = []
    for cache_dir in cache_dirs:
        repo_dir = os.path.join(cache_dir, repo_dir_name)
        snapshot = os.path.join(repo_dir, "snapshots", revision)
        reasons: list[str] = []
        if not os.path.isdir(snapshot):
            checked.append({"cache_dir": cache_dir, "reason": "snapshot 目录不存在"})
            continue
        required = ["config.json"]
        for name in required:
            f = os.path.join(snapshot, name)
            if not (os.path.isfile(f) and os.path.getsize(f) > 0):
                reasons.append(f"缺少 {name}")
        tok_ok = any(
            os.path.isfile(os.path.join(snapshot, name))
            and os.path.getsize(os.path.join(snapshot, name)) > 0
            for name in ("tokenizer.json", "tokenizer_config.json")
        )
        if not tok_ok:
            reasons.append("缺少 tokenizer 文件")
        weight_files: set[str] = set()
        index_path = os.path.join(snapshot, "model.safetensors.index.json")
        single_path = os.path.join(snapshot, "model.safetensors")
        if os.path.isfile(index_path):
            try:
                with open(index_path, "r", encoding="utf-8") as fp:
                    index = json.load(fp)
                weight_map = index.get("weight_map")
                if isinstance(weight_map, dict) and weight_map:
                    weight_files = {str(v) for v in weight_map.values()}
                else:
                    reasons.append("safetensors 索引缺少 weight_map")
            except Exception:
                reasons.append("safetensors 索引损坏")
        elif os.path.isfile(single_path):
            weight_files = {"model.safetensors"}
        else:
            reasons.append("缺少 safetensors 权重")

        # Guard against unexpected path traversal inside a tampered index.
        clean_weights: list[str] = []
        for name in sorted(weight_files):
            if (
                "/" in name
                or "\\" in name
                or name in {"", ".", ".."}
                or not name.endswith(".safetensors")
            ):
                reasons.append("权重文件名非法")
                break
            clean_weights.append(name)
        total_weight_bytes = 0
        if not reasons:
            for name in clean_weights:
                f = os.path.join(snapshot, name)
                if not (os.path.isfile(f) and os.path.getsize(f) > 0):
                    reasons.append(f"缺少权重分片 {name}")
                    break
                total_weight_bytes += os.path.getsize(f)
            if not reasons and total_weight_bytes < min_size:
                reasons.append(
                    f"权重大小 {total_weight_bytes} 字节低于阈值 {min_size} 字节，疑似未下载完整"
                )
        if reasons:
            checked.append({"cache_dir": cache_dir, "reason": "; ".join(reasons[:5])})
            continue
        return {
            "found": True,
            "cache_dir": cache_dir,
            "snapshot_path": snapshot,
            "total_weight_bytes": total_weight_bytes,
            "total_weight_gib": round(total_weight_bytes / (1024**3), 3),
            "weight_files": clean_weights,
            "checked": checked + [{"cache_dir": cache_dir, "reason": "ok"}],
        }
    preferred = cache_dirs[0] if cache_dirs else os.path.expanduser("~/.cache/huggingface/hub")
    return {"found": False, "preferred_cache_dir": preferred, "checked": checked}


_DIST_TO_MODULE = {
    "transformers": "transformers",
    "huggingface-hub": "huggingface_hub",
    "safetensors": "safetensors",
    "sentencepiece": "sentencepiece",
}


def check_dependencies(specs: dict[str, str], *, import_modules: bool = True) -> dict[str, Any]:
    packages: dict[str, Any] = {}
    all_ok = True
    for dist, required in specs.items():
        info: dict[str, Any] = {"required": required, "installed": None, "status": "ok"}
        try:
            installed = importlib.metadata.version(dist)
            info["installed"] = installed
            if installed != required:
                info["status"] = "version_mismatch"
                all_ok = False
        except importlib.metadata.PackageNotFoundError:
            info["status"] = "missing"
            all_ok = False
        except Exception as exc:
            info["status"] = "metadata_error"
            info["error"] = _short_exc(exc, 200)
            all_ok = False
        if import_modules and info["status"] == "ok":
            module_name = _DIST_TO_MODULE.get(dist, dist.replace("-", "_"))
            try:
                importlib.import_module(module_name)
            except Exception as exc:
                info["status"] = "import_error"
                info["error"] = _short_exc(exc, 200)
                all_ok = False
        packages[dist] = info
    return {"ok": all_ok, "packages": packages}


def install_dependencies(
    specs: dict[str, str], *, deadline_epoch: float, min_inference_seconds: float
) -> dict[str, Any]:
    remaining = deadline_epoch - time.time()
    reserve = 60.0
    if remaining < reserve + min_inference_seconds:
        return {
            "ok": False,
            "error_code": "INSUFFICIENT_TIME_FOR_DEPENDENCY_INSTALL",
            "message": "剩余运行时间不足以安装依赖并完成推理",
        }
    requirement_specs = [f"{dist}=={version}" for dist, version in specs.items()]
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--user",
        "--no-cache-dir",
        "--disable-pip-version-check",
        *requirement_specs,
    ]
    timeout = max(10.0, min(300.0, remaining - min_inference_seconds - 5.0))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error_code": "DEPENDENCY_INSTALL_FAILED", "message": "pip 安装依赖超时"}
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "DEPENDENCY_INSTALL_FAILED",
            "message": _short_exc(exc),
        }
    tail = ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-1500:]
    if proc.returncode != 0:
        return {
            "ok": False,
            "error_code": "DEPENDENCY_INSTALL_FAILED",
            "message": f"pip 安装失败，退出码 {proc.returncode}",
            "output_tail": tail,
        }
    return {"ok": True, "output_tail": tail[-500:]}


def _gpu_memory_gib(torch_mod: Any) -> tuple[float | None, float | None, float | None, float | None]:
    allocated = peak = reserved = peak_reserved = None
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None:
        return allocated, peak, reserved, peak_reserved
    try:
        allocated = round(float(cuda.memory_allocated()) / (1024**3), 4)
    except Exception:
        pass
    try:
        peak = round(float(cuda.max_memory_allocated()) / (1024**3), 4)
    except Exception:
        pass
    try:
        reserved = round(float(cuda.memory_reserved()) / (1024**3), 4)
    except Exception:
        pass
    try:
        peak_reserved = round(float(cuda.max_memory_reserved()) / (1024**3), 4)
    except Exception:
        pass
    return allocated, peak, reserved, peak_reserved


def run_preflight(config: dict[str, Any]) -> dict[str, Any]:
    _prepare_workdir(config)
    model_cfg = config["model"]
    gpu_cfg = config.get("expected_gpu_name", "")
    min_inference = float(config.get("min_inference_seconds", 30))
    raw_deadline = config.get("deadline_epoch")
    if isinstance(raw_deadline, bool) or not isinstance(raw_deadline, (int, float)) \
            or not math.isfinite(float(raw_deadline)) or float(raw_deadline) <= 0:
        return _err(
            "INVALID_TIME_BUDGET",
            "任务账本截止时间缺失或非法，拒绝执行环境预检。",
            phase="preflight",
        )
    deadline_epoch = float(raw_deadline)
    started_mono = time.monotonic()
    raw_budget = config.get("time_budget_seconds")
    budget_mono: float | None = None
    if raw_budget is not None:
        if isinstance(raw_budget, bool) or not isinstance(raw_budget, (int, float)) \
                or not math.isfinite(float(raw_budget)) or float(raw_budget) < 0:
            return _err(
                "INVALID_TIME_BUDGET",
                "任务剩余时间预算非法，拒绝执行环境预检。",
                phase="preflight",
            )
        budget_mono = started_mono + float(raw_budget)

    def remaining_time() -> float:
        wall_remaining = deadline_epoch - time.time()
        mono_remaining = (budget_mono - time.monotonic()) if budget_mono is not None else wall_remaining
        return max(0.0, min(wall_remaining, mono_remaining))

    if remaining_time() <= 0.0:
        return _err(
            "RUNTIME_LIMIT_REACHED",
            "已达到任务账本安全截止时间，拒绝执行环境预检或模型加载。",
            phase="preflight",
        )
    allow_model_download = bool(config.get("allow_model_download", False))
    allow_dependency_install = bool(config.get("allow_dependency_install", False))
    deps_specs = dict(config.get("dependencies", {}))

    _emit_progress("env_check_start", cwd=os.getcwd())
    try:
        import torch
    except Exception as exc:
        return _err(
            "GPU_UNAVAILABLE",
            f"无法导入 PyTorch: {_short_exc(exc)}",
            phase="preflight",
            error_type=type(exc).__name__,
        )

    try:
        available = bool(torch.cuda.is_available())
    except Exception as exc:
        return _err(
            "GPU_UNAVAILABLE",
            f"检查 GPU 可用性失败: {_short_exc(exc)}",
            phase="preflight",
        )
    if not available:
        return _err("GPU_UNAVAILABLE", "PyTorch 报告 ROCm/CUDA GPU 不可用", phase="preflight")
    hip_version = getattr(getattr(torch, "version", None), "hip", None)
    if not hip_version:
        return _err("GPU_UNAVAILABLE", "PyTorch 未启用 ROCm (torch.version.hip 为空)", phase="preflight")

    try:
        device_name = str(torch.cuda.get_device_name(0))
    except Exception as exc:
        return _err(
            "GPU_UNAVAILABLE", f"读取 GPU 型号失败: {_short_exc(exc)}", phase="preflight"
        )
    try:
        free_bytes, total_bytes = torch.cuda.mem_get_info(0)
        free_gib = round(float(free_bytes) / (1024**3), 3)
        total_gib = round(float(total_bytes) / (1024**3), 3)
    except Exception as exc:
        return _err(
            "GPU_UNAVAILABLE", f"读取显存信息失败: {_short_exc(exc)}", phase="preflight"
        )

    if gpu_cfg and str(gpu_cfg).casefold() not in device_name.casefold():
        return _err(
            "GPU_MODEL_MISMATCH",
            f"实际 GPU 型号与要求不符: 需要包含 {gpu_cfg!r}，实际为 {device_name!r}",
            phase="preflight",
            gpu_device=device_name,
        )
    min_free_vram = float(model_cfg.get("min_free_vram_gib", 18.0))
    if free_gib < min_free_vram:
        return _err(
            "INSUFFICIENT_VRAM",
            f"可用显存 {free_gib} GiB 低于要求 {min_free_vram} GiB",
            phase="preflight",
            gpu_free_gib=free_gib,
        )

    dependencies = check_dependencies(deps_specs, import_modules=True)
    if not dependencies["ok"] and allow_dependency_install:
        _emit_progress("dependency_install_start")
        install = install_dependencies(
            deps_specs, deadline_epoch=deadline_epoch, min_inference_seconds=min_inference
        )
        if not install.get("ok"):
            return _err(
                install.get("error_code", "DEPENDENCY_INSTALL_FAILED"),
                install.get("message", "依赖安装失败"),
                phase="preflight",
                dependencies=dependencies,
                install=install,
            )
        dependencies = check_dependencies(deps_specs, import_modules=True)
    if not dependencies["ok"]:
        bad = [
            f"{k}={v.get('installed')}({v.get('status')})"
            for k, v in dependencies["packages"].items()
            if v.get("status") != "ok"
        ]
        return _err(
            "DEPENDENCY_MISSING",
            "云端 Python 依赖缺失或版本不匹配: " + ", ".join(bad),
            phase="preflight",
            dependencies=dependencies,
            allow_dependency_install=allow_dependency_install,
        )

    require_manifest = bool(model_cfg.get("require_verified_manifest"))
    cache = find_model_cache(model_cfg)
    if not cache["found"] and require_manifest:
        # find_model_cache 只做轻量结构判断；若目标快照路径存在（例如缺分片/索引非法/
        # 文件被篡改），继续交给完整性复核产出可区分的 MODEL_* 错误码，而不是笼统报缺失。
        candidate = _manifest_cache_candidate(model_cfg)
        if candidate is not None:
            cache = candidate
    try:
        free_disk_gib = round(shutil.disk_usage(os.getcwd()).free / (1024**3), 3)
    except Exception as exc:
        return _err(
            "ENV_CHECK_FAILED", f"读取可用磁盘空间失败: {_short_exc(exc)}", phase="preflight"
        )

    now = time.time()
    remaining = remaining_time()
    integrity_summary: dict[str, Any] | None = None
    verified_digest: str | None = None
    if not cache["found"]:
        if require_manifest or not allow_model_download:
            return _err(
                "MODEL_CACHE_MISSING",
                "未找到完整模型缓存或缺少已验证文件清单；动态登记模型禁止在任务路径自动下载，请先完成下载与验证。",
                phase="preflight",
                cache=cache,
            )
        required_disk = float(model_cfg.get("download_min_disk_free_gib", 20.0))
        if free_disk_gib < required_disk:
            return _err(
                "INSUFFICIENT_DISK",
                f"下载模型需要至少 {required_disk} GiB 可用空间，实际 {free_disk_gib} GiB",
                phase="preflight",
                free_disk_gib=free_disk_gib,
            )
        estimate = float(model_cfg.get("model_download_estimate_seconds", 420))
        if remaining < estimate + min_inference:
            return _err(
                "INSUFFICIENT_TIME_FOR_DOWNLOAD",
                f"剩余 {int(remaining)} 秒不足以完成模型下载、加载和最短推理",
                phase="preflight",
                remaining_seconds=int(remaining),
                estimate_seconds=estimate,
            )
        cache_mode = "download"
        cache_dir = cache["preferred_cache_dir"]
        local_files_only = False
    else:
        required_disk = float(model_cfg.get("min_disk_free_gib", 5.0))
        if free_disk_gib < required_disk:
            return _err(
                "INSUFFICIENT_DISK",
                f"可用磁盘空间 {free_disk_gib} GiB 低于要求 {required_disk} GiB",
                phase="preflight",
                free_disk_gib=free_disk_gib,
            )
        estimate = float(model_cfg.get("model_load_estimate_cached_seconds", 90))
        if remaining < estimate + min_inference:
            return _err(
                "INSUFFICIENT_TIME",
                f"剩余 {int(remaining)} 秒不足以完成模型加载和最短推理",
                phase="preflight",
                remaining_seconds=int(remaining),
                estimate_seconds=estimate,
            )
        cache_mode = "reuse"
        cache_dir = cache["cache_dir"]
        local_files_only = True

    if require_manifest:
        try:
            integrity = _verify_model_integrity(
                model_cfg, cache, deadline_epoch=deadline_epoch,
                # 使用此刻的实际剩余时间作为单调时钟预算，完整性校验不得复用更早的整段预算。
                time_budget_seconds=remaining_time(),
                min_inference_seconds=min_inference,
            )
        except _IntegrityFailure as exc:
            return _err(
                exc.code, exc.message, phase="preflight", cache=cache,
                integrity=getattr(exc, "integrity_summary", None) or _integrity_summary_error(
                    exc.code, "preflight"),
            )
        assert integrity is not None
        rem_after = integrity.remaining()
        if rem_after < min_inference:
            return _err(
                "INSUFFICIENT_TIME",
                f"完整性校验完成后剩余 {int(rem_after)} 秒不足以完成最短推理，未加载模型",
                phase="preflight", cache=cache,
                integrity=integrity.summary(), remaining_seconds=int(rem_after),
            )
        cache["snapshot_path"] = integrity.snapshot_dir
        integrity_summary = integrity.summary()
        verified_digest = integrity.digest
        _emit_progress("model_integrity_ok", manifest_digest=integrity.digest,
                       files_verified=len(integrity.entries), bytes_verified=integrity.bytes_verified)
        # 完整性校验消耗的是同一个任务预算：只用剩余时间判断是否还可加载，绝不重置。
        remaining = min(remaining_time(), integrity.remaining())

    _emit_progress("env_check_done", gpu=device_name, cache_mode=cache_mode)
    payload = {
        "ok": True,
        "phase": "preflight",
        "worker_version": WORKER_VERSION,
        "python_version": sys.version.split()[0],
        "cwd": os.getcwd(),
        "gpu_device": device_name,
        "torch_version": str(getattr(torch, "__version__", "unknown")),
        "rocm_hip_version": str(hip_version),
        "gpu_free_gib": free_gib,
        "gpu_total_gib": total_gib,
        "vram_threshold_gib": min_free_vram,
        "dependencies": dependencies,
        "cache": cache,
        "cache_mode": cache_mode,
        "cache_dir": cache_dir,
        "local_files_only": local_files_only,
        "free_disk_gib": free_disk_gib,
        "remaining_seconds": int(remaining),
    }
    if integrity_summary is not None:
        payload["integrity"] = integrity_summary
        payload["manifest_digest"] = verified_digest
        payload["snapshot_path"] = cache.get("snapshot_path")
    return payload


class _InputTooLong(ValueError):
    pass


class _LoadFailure(Exception):
    def __init__(self, code: str, message: str, error_type: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.error_type = error_type or "ModelLoadError"


def _is_oom(exc: BaseException, torch_mod: Any) -> bool:
    oom_cls = getattr(getattr(torch_mod, "cuda", None), "OutOfMemoryError", None)
    if oom_cls is not None and isinstance(exc, oom_cls):
        return True
    text = f"{type(exc).__name__} {exc}".casefold()
    return "out of memory" in text or "outofmemory" in text


def _write_manifest_atomic(path: Path, manifest: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    data = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with open(tmp, "wb") as fp:
        fp.write(data)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, path)


def _eos_ids(model_obj: Any, tokenizer: Any) -> list[int]:
    eos = None
    gen_cfg = getattr(model_obj, "generation_config", None)
    if gen_cfg is not None:
        eos = getattr(gen_cfg, "eos_token_id", None)
    if eos is None:
        eos = getattr(tokenizer, "eos_token_id", None)
    if eos is None:
        return []
    if isinstance(eos, (list, tuple, set)):
        return [int(x) for x in eos if type(x) is int]
    if type(eos) is int:
        return [eos]
    return []


def _base_record(row: dict[str, Any], cfg: dict[str, Any], env: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "request_sha256": canonical_digest(row),
        "revision": cfg["model"]["revision"],
        "model": cfg["model"]["name"],
        "gpu": env.get("gpu", ""),
        "torch_version": env.get("torch_version", ""),
        "transformers": env.get("transformers", ""),
        "dtype": cfg["model"]["dtype"],
        "do_sample": bool(cfg["generation"]["do_sample"]),
    }


def _resolve_token_id(tokenizer: Any, token: str) -> int | None:
    """把停止词/EOS 字符串解析为单个 token id（失败返回 None，不猜测）。"""
    if not token:
        return None
    try:
        ids = tokenizer.convert_tokens_to_ids(token)
    except Exception:
        ids = None
    unk = getattr(tokenizer, "unk_token_id", None)
    if type(ids) is int and ids >= 0 and ids != unk:
        return ids
    if isinstance(ids, (list, tuple)) and len(ids) == 1 and type(ids[0]) is int and ids[0] != unk:
        return ids[0]
    try:
        enc = tokenizer.encode(token, add_special_tokens=False)
        if isinstance(enc, list) and len(enc) == 1 and type(enc[0]) is int:
            return enc[0]
    except Exception:
        pass
    return None


def _manual_chat_prompt(messages: list[Any], family: str) -> str:
    """tokenizer 无 chat_template 时的安全回退（仅用于已登记模型族；未知族退化为纯文本拼接）。"""
    msgs = [m for m in (messages or []) if isinstance(m, Mapping)]
    fam = str(family or "").lower()
    if fam == "mistral":
        system_text = ""
        user_parts: list[str] = []
        for m in msgs:
            role = str(m.get("role") or "user")
            content = str(m.get("content") or "")
            if role == "system":
                system_text = (system_text + "\n" + content).strip() if system_text else content
            else:
                user_parts.append(content)
        body = "\n\n".join(user_parts)
        if system_text:
            body = system_text + "\n\n" + body
        return "[INST] " + body + " [/INST]"
    if fam in {"qwen2", "qwen3", "chatml", ""}:
        parts = []
        for m in msgs:
            role = str(m.get("role") or "user")
            if role not in {"system", "user", "assistant", "tool"}:
                role = "user"
            parts.append(f"<|im_start|>{role}\n{str(m.get('content') or '')}<|im_end|>\n")
        parts.append("<|im_start|>assistant\n")
        return "".join(parts)
    return "\n".join(str(m.get("content") or "") for m in msgs)


def _apply_chat_template(tokenizer: Any, messages: list[Any], gen_cfg: Mapping[str, Any]) -> tuple[str, str]:
    """按模型目录配置应用聊天模板；优先 tokenizer 自带模板，失败/缺失时按模型族安全回退。"""
    family = str(gen_cfg.get("chat_template") or gen_cfg.get("model_family") or "").lower()
    raw_kwargs = gen_cfg.get("chat_template_kwargs_json") or "{}"
    try:
        tmpl_kwargs = json.loads(raw_kwargs) if isinstance(raw_kwargs, str) else {}
    except Exception:
        tmpl_kwargs = {}
    if not isinstance(tmpl_kwargs, dict):
        tmpl_kwargs = {}
    has_template = bool(getattr(tokenizer, "chat_template", None)) and hasattr(tokenizer, "apply_chat_template")
    if has_template:
        try:
            prompt = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True, **tmpl_kwargs)
            if isinstance(prompt, str) and prompt.strip():
                return prompt, "tokenizer_chat_template"
        except TypeError:
            # 某些模板不接受 enable_thinking 等额外 kwargs：退回默认模板调用
            try:
                prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
                if isinstance(prompt, str) and prompt.strip():
                    return prompt, "tokenizer_chat_template_default_kwargs"
            except Exception:
                pass
        except Exception:
            pass
    return _manual_chat_prompt(messages, family), "manual_fallback:" + (family or "generic")


def _split_thinking_output(text: str, *, parse: bool, thinking_enabled: bool = False) -> tuple[str, str, bool]:
    """把思考模式输出拆分为 (最终正文, 思考内容, 思考是否未闭合)。不执行任何内容。"""
    raw = str(text or "")
    if not parse:
        return raw, "", False
    if "<think>" in raw:
        start = raw.find("<think>")
        before = raw[:start]
        after = raw[start + len("<think>"):]
        if "</think>" in after:
            thinking, _, content = after.partition("</think>")
            return (before + content).strip(), thinking.strip(), False
        return before.strip(), after.strip(), True
    if "</think>" in raw:
        # Qwen3 模板开启思考时，提示词以 <think> 结尾，生成正文只包含思考内容 + </think> + 最终回答
        thinking, _, content = raw.partition("</think>")
        return content.strip(), thinking.strip(), False
    if thinking_enabled:
        # 思考模式已开启但输出中没有闭合标记：全部视为未完成思考，不冒充最终正文
        return "", raw.strip(), True
    return raw, "", False


def _generate_one(
    row: dict[str, Any],
    *,
    tokenizer: Any,
    model_obj: Any,
    torch_mod: Any,
    cfg: dict[str, Any],
    env: dict[str, Any],
    device: str,
) -> dict[str, Any]:
    gen_cfg = cfg["generation"]
    prompt, template_mode = _apply_chat_template(tokenizer, row["messages"], gen_cfg)
    ids = tokenizer(prompt, return_tensors="pt", add_special_tokens=False)
    input_ids = ids["input_ids"] if isinstance(ids, dict) else ids.input_ids
    size = int(input_ids.shape[1])
    max_new = row["max_new_tokens"]
    if type(max_new) is not int or not 1 <= max_new <= _output_cap(gen_cfg):
        raise _InputTooLong("max_new_tokens 超过已确认的输出预算或格式无效")
    max_total = gen_cfg.get("max_total_tokens", 8192)
    if size + max_new > max_total:
        raise _InputTooLong(
            f"输入 {size} token + max_new_tokens {max_new} 超过总预算 {max_total}，未截断"
        )
    if hasattr(ids, "to"):
        ids = ids.to(device)
    elif isinstance(ids, dict):
        ids = {k: v.to(device) for k, v in ids.items()}
    else:
        input_ids = input_ids.to(device)

    eos = _eos_ids(model_obj, tokenizer)
    extra_stop_ids: list[int] = []
    eos_token = str(gen_cfg.get("eos_token") or "")
    if eos_token:
        tid = _resolve_token_id(tokenizer, eos_token)
        if tid is not None:
            extra_stop_ids.append(tid)
    for stop in (gen_cfg.get("stop_sequences") or []):
        tid = _resolve_token_id(tokenizer, str(stop))
        if tid is not None:
            extra_stop_ids.append(tid)
    effective_eos = sorted(set(eos + extra_stop_ids))

    kwargs: dict[str, Any] = {
        "max_new_tokens": max_new,
        "do_sample": bool(gen_cfg.get("do_sample", False)),
        "num_beams": int(gen_cfg.get("num_beams", 1)),
        "pad_token_id": (getattr(tokenizer, "pad_token_id", None)
                         if getattr(tokenizer, "pad_token_id", None) is not None
                         else getattr(tokenizer, "eos_token_id", None)),
    }
    if effective_eos:
        kwargs["eos_token_id"] = effective_eos if len(effective_eos) > 1 else effective_eos[0]
    if kwargs["do_sample"]:
        kwargs["temperature"] = float(gen_cfg["temperature"])
        kwargs["top_p"] = float(gen_cfg["top_p"])
        if gen_cfg.get("top_k") is not None:
            kwargs["top_k"] = int(gen_cfg["top_k"])
    # v3.5.0 重复控制：仅当模型目录/配置显式设置时传入，旧版默认 1.0 / 0 不改变 generate 行为
    try:
        repetition_penalty = float(gen_cfg.get("repetition_penalty", 1.0) or 1.0)
    except (TypeError, ValueError):
        repetition_penalty = 1.0
    if abs(repetition_penalty - 1.0) > 1e-9:
        kwargs["repetition_penalty"] = repetition_penalty
    try:
        no_repeat = int(gen_cfg.get("no_repeat_ngram_size", 0) or 0)
    except (TypeError, ValueError):
        no_repeat = 0
    if no_repeat > 0:
        kwargs["no_repeat_ngram_size"] = no_repeat

    torch_mod.cuda.synchronize()
    start = time.monotonic()
    with torch_mod.inference_mode():
        seq = model_obj.generate(**ids, **kwargs)
    torch_mod.cuda.synchronize()
    elapsed = max(time.monotonic() - start, 1e-9)

    tokens = seq[0, size:].tolist()
    decoded = tokenizer.decode(tokens, skip_special_tokens=True)
    finish_eos = effective_eos or eos
    finish = "eos" if tokens and tokens[-1] in finish_eos else "length"
    truncated = finish == "length"
    parse_thinking = bool(gen_cfg.get("parse_thinking", False))
    thinking_enabled = bool(gen_cfg.get("thinking_enabled", False))
    text, thinking_text, thinking_unclosed = _split_thinking_output(
        decoded, parse=parse_thinking, thinking_enabled=thinking_enabled)
    if thinking_unclosed and not text.strip() and finish == "length":
        # 思考未闭合且长度用尽：保持已有截断标记，不把未完成思考当最终答案
        pass
    output_tokens = len(tokens)
    tokens_per_second = (output_tokens / elapsed) if elapsed > 0 else 0.0
    allocated, peak, reserved, peak_reserved = _gpu_memory_gib(torch_mod)
    record = _base_record(row, cfg, env)
    record.update(
        {
            "status": "ok",
            "text": text,
            "text_sha256": canonical_digest(text),
            "input_tokens": size,
            "output_tokens": output_tokens,
            "seconds": elapsed,
            "tokens_per_second": tokens_per_second,
            "finish": finish,
            "truncated": truncated,
            "vram_allocated_gib": allocated,
            "vram_peak_allocated_gib": peak,
            "vram_reserved_gib": reserved,
            "vram_peak_reserved_gib": peak_reserved,
            "prompt_template": template_mode,
            "thinking_enabled": thinking_enabled,
            "thinking_text": thinking_text,
            "thinking_chars": len(thinking_text),
            "thinking_unclosed": bool(thinking_unclosed),
            "decoded_sha256": canonical_digest(decoded),
        }
    )
    return record


def _error_record(
    row: dict[str, Any],
    cfg: dict[str, Any],
    env: dict[str, Any],
    code: str,
    exc: BaseException | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    text = message if message is not None else _short_exc(exc or RuntimeError("unknown error"))
    rec = _base_record(row, cfg, env)
    rec.update(
        {
            "status": "error",
            "error_code": code,
            "error_type": type(exc).__name__ if exc is not None else code,
            "error": f"{code}: {text}"[:800],
        }
    )
    return rec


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


def _load_model(cfg: dict[str, Any], cache: dict[str, Any], torch_mod: Any,
                integrity_tracker: _ModelIntegrity | None = None) -> dict[str, Any]:
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    model_cfg = cfg["model"]
    require_manifest = bool(model_cfg.get("require_verified_manifest"))
    local_only = True if require_manifest else bool(cache.get("local_files_only", True))
    if local_only:
        os.environ["HF_HUB_OFFLINE"] = "1"
    else:
        os.environ.pop("HF_HUB_OFFLINE", None)
    dtype_name = str(model_cfg.get("dtype", "float16"))
    torch_dtype = getattr(torch_mod, dtype_name, None)
    if torch_dtype is None:
        raise _LoadFailure("MODEL_LOAD_FAILED", f"不支持的 dtype: {dtype_name}", "DtypeError")
    transformers = importlib.import_module("transformers")
    from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore[import-not-found]

    load_started = time.monotonic()
    if require_manifest:
        if integrity_tracker is None:
            raise _IntegrityFailure("MODEL_INTEGRITY_REQUIRED", "动态模型缺少已验证完整性跟踪，拒绝加载。")
        validated = integrity_tracker.before_load_recheck(model_cfg, cache, phase="before_tokenizer")
        opts: dict[str, Any] = {
            "revision": validated["revision"],
            "cache_dir": validated["cache_dir"],
            "trust_remote_code": False,
            "local_files_only": True,
        }
        loader_target = validated["snapshot_dir"]
    else:
        opts = {
            "revision": model_cfg["revision"],
            "cache_dir": cache["cache_dir"],
            "trust_remote_code": False,
            "local_files_only": local_only,
        }
        loader_target = model_cfg["name"]
    try:
        if integrity_tracker is not None:
            integrity_tracker.loader_entered = True
        tokenizer = AutoTokenizer.from_pretrained(loader_target, **opts)
        tokenizer_done = time.monotonic()
        if integrity_tracker is not None:
            validated = integrity_tracker.before_load_recheck(model_cfg, cache, phase="before_model")
            opts = {
                "revision": validated["revision"],
                "cache_dir": validated["cache_dir"],
                "trust_remote_code": False,
                "local_files_only": True,
            }
            loader_target = validated["snapshot_dir"]
        model_obj = AutoModelForCausalLM.from_pretrained(
            loader_target,
            torch_dtype=torch_dtype,
            use_safetensors=bool(model_cfg.get("use_safetensors", True)),
            attn_implementation=model_cfg.get("attn_implementation", "sdpa"),
            **opts,
        )
        weights_ready = time.monotonic()
        strategy = _place_weights(model_obj, torch_mod)
        model_obj.eval()
    except _IntegrityFailure:
        raise
    except Exception as exc:
        if integrity_tracker is not None and integrity_tracker.loader_entered:
            try:
                integrity_tracker.after_load_failure_recheck(model_cfg, cache, phase="load_failure_recheck")
            except _IntegrityFailure as inf:
                raise inf from exc
        if _is_oom(exc, torch_mod):
            raise _LoadFailure("CUDA_OOM", _short_exc(exc), type(exc).__name__) from exc
        raise _LoadFailure("MODEL_LOAD_FAILED", _short_exc(exc), type(exc).__name__) from exc
    load_seconds = time.monotonic() - load_started
    return {
        "tokenizer": tokenizer,
        "model": model_obj,
        "load_seconds": load_seconds,
        "load_breakdown": {"load_strategy": strategy,
                           "tokenizer_seconds": round(tokenizer_done-load_started, 3),
                           "weight_open_seconds": round(weights_ready-tokenizer_done, 3),
                           "device_copy_seconds": round(load_seconds-(weights_ready-load_started), 3)},
        "transformers_version": str(getattr(transformers, "__version__", "unknown")),
        "loaded_from": loader_target,
    }


def run_infer(config: dict[str, Any]) -> dict[str, Any]:
    _prepare_workdir(config)
    attempt_id = str(config["attempt_id"])
    requests_path = Path(str(config["requests_file"]))
    answers_path = Path(str(config["answers_file"]))
    manifest_path = Path(str(config["manifest_file"]))
    min_inference = float(config.get("min_inference_seconds", 30))
    tps_floor = float(config.get("generation_tps_floor", 8.0))
    cache = dict(config["cache"])
    model_cfg = config["model"]
    gen_cfg = config["generation"]

    started_wall = time.time()
    started_mono = time.monotonic()
    started_iso = _now_iso()
    deadline_epoch: float | None = None
    deadline_mono: float | None = None
    deadline_config_error = ""
    try:
        raw_deadline = config["deadline_epoch"]
        if isinstance(raw_deadline, bool) or not isinstance(raw_deadline, (int, float)) \
                or not math.isfinite(float(raw_deadline)) or float(raw_deadline) <= 0:
            raise ValueError("deadline")
        deadline_epoch = float(raw_deadline)
        deadline_mono = started_mono + max(0.0, deadline_epoch - started_wall)
        budget_raw = config.get("time_budget_seconds")
        if budget_raw is not None:
            if isinstance(budget_raw, bool) or not isinstance(budget_raw, (int, float)) \
                    or not math.isfinite(float(budget_raw)) or float(budget_raw) < 0:
                raise ValueError("budget")
            deadline_mono = min(deadline_mono, started_mono + float(budget_raw))
    except Exception:  # noqa: BLE001
        deadline_config_error = "INVALID_TIME_BUDGET"

    def _remaining_time() -> float:
        if deadline_config_error or deadline_epoch is None or deadline_mono is None:
            return 0.0
        return max(0.0, min(deadline_mono - time.monotonic(), deadline_epoch - time.time()))

    integrity_summary: dict[str, Any] | None = None
    fp = None
    manifest_status = "completed"
    manifest_error_code: str | None = None
    manifest_error_message: str | None = None
    result_ok = True
    load_seconds = 0.0
    breakdown = {}
    records_count = 0
    ok_count = 0
    error_count = 0
    truncated_ids: list[str] = []
    inference_seconds_total = 0.0
    requests_sha256 = ""
    env: dict[str, Any] = {"gpu": "", "torch_version": "", "transformers": ""}
    vram_allocated = vram_peak = None

    integrity_tracker: _ModelIntegrity | None = None
    try:
        fp = open(answers_path, "x", encoding="utf-8", newline="\n")
        raw_requests, rows = _read_requests(str(requests_path), gen_cfg)
        requests_sha256 = sha256_bytes(raw_requests)
        _emit_progress("infer_start", attempt_id=attempt_id, requests_count=len(rows))

        if deadline_config_error:
            manifest_status = "load_error"
            manifest_error_code = "INVALID_TIME_BUDGET"
            manifest_error_message = "任务截止时间/剩余时间预算非法，禁止加载模型或推理。"
            result_ok = False
            _emit_progress("model_load_error", error_code=manifest_error_code, error=manifest_error_message)
            loaded = None
        elif _remaining_time() < min_inference:
            manifest_status = "deadline"
            manifest_error_code = "RUNTIME_LIMIT_REACHED"
            manifest_error_message = "剩余时间不足以完成模型加载和最短推理，未加载模型。"
            _emit_progress("deadline_reached_before_load", remaining=int(_remaining_time()))
            loaded = None
        else:
            if bool(model_cfg.get("require_verified_manifest")):
                try:
                    integrity_tracker = _verify_model_integrity(
                        model_cfg, cache, deadline_epoch=deadline_epoch,
                        time_budget_seconds=config.get("time_budget_seconds"),
                        min_inference_seconds=min_inference,
                    )
                except _IntegrityFailure as inf:
                    manifest_status = "load_error"
                    manifest_error_code = inf.code
                    manifest_error_message = inf.message
                    result_ok = False
                    integrity_summary = getattr(inf, "integrity_summary", None) or _integrity_summary_error(
                        inf.code, "integrity_check")
                    _emit_progress("model_integrity_error", error_code=inf.code, error=inf.message[:300])
                    loaded = None
                else:
                    if integrity_tracker is None:
                        manifest_status = "load_error"
                        manifest_error_code = "MODEL_INTEGRITY_REQUIRED"
                        manifest_error_message = "动态模型缺少可信完整性绑定，禁止加载。"
                        result_ok = False
                        integrity_summary = _integrity_summary_error(manifest_error_code, "integrity_check")
                        _emit_progress("model_load_error", error_code=manifest_error_code, error=manifest_error_message)
                        loaded = None
                    else:
                        integrity_summary = integrity_tracker.summary()
                        cache["snapshot_path"] = integrity_tracker.snapshot_dir
                        _emit_progress("model_integrity_ok", manifest_digest=integrity_tracker.digest,
                                       files_verified=len(integrity_tracker.entries),
                                       bytes_verified=integrity_tracker.bytes_verified)
                        if integrity_tracker.remaining() < min_inference:
                            # 完整性校验耗时后只使用剩余运行时间；不足则拒绝加载，绝不重置预算。
                            manifest_status = "deadline"
                            manifest_error_code = "RUNTIME_LIMIT_REACHED"
                            manifest_error_message = "完整性校验后剩余运行时间不足以完成推理，未加载模型。"
                            _emit_progress("deadline_reached_after_integrity",
                                           remaining=int(integrity_tracker.remaining()))
                            loaded = None
                        else:
                            loaded = None
            else:
                loaded = None
            if manifest_status == "completed" and (deadline_config_error == "") and (
                    not bool(model_cfg.get("require_verified_manifest")) or integrity_tracker is not None):
                if not bool(model_cfg.get("require_verified_manifest")) and _remaining_time() < min_inference:
                    manifest_status = "deadline"
                    manifest_error_code = "RUNTIME_LIMIT_REACHED"
                    manifest_error_message = "剩余时间不足以完成模型加载和最短推理，未加载模型。"
                    loaded = None
                elif not (bool(model_cfg.get("require_verified_manifest")) and integrity_tracker is not None
                          and integrity_tracker.remaining() < min_inference):
                    _emit_progress("model_load_start", model=model_cfg["name"], revision=model_cfg["revision"])
                    import torch

                    env["torch_version"] = str(getattr(torch, "__version__", "unknown"))
                    try:
                        loaded = _load_model(config, cache, torch, integrity_tracker=integrity_tracker)
                    except _IntegrityFailure as inf:
                        manifest_status = "load_error"
                        manifest_error_code = inf.code
                        manifest_error_message = inf.message
                        result_ok = False
                        if integrity_tracker is not None and not integrity_tracker.last_error_code:
                            integrity_tracker.last_error_code = inf.code
                            integrity_tracker.last_error_phase = "model_load"
                        _emit_progress("model_integrity_error", error_code=inf.code, error=inf.message[:300])
                        loaded = None
                    except _LoadFailure as lf:
                        manifest_status = "load_error"
                        manifest_error_code = lf.code
                        manifest_error_message = lf.message
                        result_ok = False
                        if integrity_tracker is not None and not integrity_tracker.last_error_code:
                            integrity_tracker.last_error_code = lf.code
                            integrity_tracker.last_error_phase = "model_load"
                        _emit_progress("model_load_error", error_code=lf.code, error=lf.message[:300])
                        loaded = None
            if loaded is not None and integrity_tracker is not None:
                try:
                    integrity_tracker.after_load_recheck(model_cfg, cache)
                except _IntegrityFailure as inf:
                    manifest_status = "load_error"
                    manifest_error_code = inf.code
                    manifest_error_message = inf.message
                    result_ok = False
                    _emit_progress("model_integrity_error", error_code=inf.code, error=inf.message[:300])
                    loaded = None
            if loaded is not None:
                tokenizer = loaded["tokenizer"]
                model_obj = loaded["model"]
                load_seconds = float(loaded["load_seconds"])
                breakdown = loaded.get("load_breakdown", {})
                env["transformers"] = loaded["transformers_version"]
                try:
                    env["gpu"] = str(torch.cuda.get_device_name(0))
                except Exception:
                    env["gpu"] = ""
                vram_allocated, vram_peak, _, _ = _gpu_memory_gib(torch)
                _emit_progress(
                    "model_loaded",
                    load_seconds=round(load_seconds, 3), **breakdown,
                    vram_allocated_gib=vram_allocated,
                    vram_peak_allocated_gib=vram_peak,
                )

                for index, row in enumerate(rows):
                    max_new = int(row["max_new_tokens"])
                    guard_seconds = max_new / tps_floor if tps_floor > 0 else 0.0
                    remaining_now = _remaining_time()
                    if remaining_now <= 0.0 or remaining_now < guard_seconds:
                        manifest_status = "deadline"
                        manifest_error_code = manifest_error_code or "RUNTIME_LIMIT_REACHED"
                        manifest_error_message = manifest_error_message or "达到任务绝对安全截止时间，停止生成后续请求。"
                        _emit_progress(
                            "deadline_reached",
                            completed=records_count,
                            total=len(rows),
                            remaining=len(rows) - index,
                            remaining_seconds=int(remaining_now),
                        )
                        break
                    _emit_progress(
                        "request_start",
                        id=row["id"],
                        index=index + 1,
                        total=len(rows),
                        max_new_tokens=max_new,
                    )
                    rec: dict[str, Any]
                    if integrity_tracker is not None:
                        integrity_tracker.generation_entered = True
                    try:
                        rec = _generate_one(
                            row,
                            tokenizer=tokenizer,
                            model_obj=model_obj,
                            torch_mod=torch,
                            cfg=config,
                            env=env,
                            device="cuda",
                        )
                        ok_count += 1
                        inference_seconds_total += float(rec.get("seconds", 0.0))
                        if rec.get("truncated"):
                            truncated_ids.append(rec["id"])
                    except _InputTooLong as exc:
                        rec = _error_record(
                            row, config, env, "INPUT_TOO_LONG", exc, message=str(exc)
                        )
                        error_count += 1
                    except Exception as exc:
                        code = "CUDA_OOM" if _is_oom(exc, torch) else "GENERATION_ERROR"
                        rec = _error_record(row, config, env, code, exc)
                        error_count += 1
                        if code == "CUDA_OOM":
                            manifest_status = "oom"
                            manifest_error_code = "CUDA_OOM"
                            manifest_error_message = _short_exc(exc)
                    fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fp.flush()
                    os.fsync(fp.fileno())
                    records_count += 1
                    _emit_progress(
                        "request_done",
                        id=row["id"],
                        status=rec["status"],
                        finish=rec.get("finish"),
                        truncated=bool(rec.get("truncated", False)),
                        output_tokens=rec.get("output_tokens"),
                        seconds=round(float(rec.get("seconds", 0.0)), 4),
                        tokens_per_second=round(float(rec.get("tokens_per_second", 0.0)), 3),
                        completed=records_count,
                        total=len(rows),
                        error_code=rec.get("error_code"),
                    )
                    if manifest_status == "oom":
                        break
    except KeyboardInterrupt:
        manifest_status = "cancelled"
        manifest_error_code = "TASK_CANCELLED"
        manifest_error_message = "收到中断信号"
        _emit_progress("cancelled", completed=records_count)
    except Exception as exc:
        manifest_status = "error"
        manifest_error_code = "WORKER_ERROR"
        manifest_error_message = _short_exc(exc)
        result_ok = False
        _emit_progress("worker_error", error=manifest_error_message)
    finally:
        if fp is not None:
            try:
                fp.flush()
                os.fsync(fp.fileno())
            except Exception:
                pass
            try:
                fp.close()
            except Exception:
                pass
        if not answers_path.exists():
            try:
                with open(answers_path, "x", encoding="utf-8", newline="\n"):
                    pass
            except Exception:
                pass
        try:
            answers_bytes = answers_path.read_bytes()
            answers_sha = sha256_bytes(answers_bytes)
            answers_size = len(answers_bytes)
        except Exception:
            answers_sha = ""
            answers_size = 0
        if manifest_status in {"completed", "deadline", "cancelled"}:
            result_ok = True
        elif manifest_status == "load_error":
            result_ok = False
        elif manifest_status == "error":
            result_ok = False
        elif manifest_status == "oom":
            result_ok = False
        if integrity_tracker is not None:
            integrity_summary = integrity_tracker.summary()

        manifest = {
            "schema": MANIFEST_SCHEMA,
            "worker_version": WORKER_VERSION,
            "attempt_id": attempt_id,
            "status": manifest_status,
            "model": model_cfg["name"],
            "revision": model_cfg["revision"],
            "requests_file": requests_path.name,
            "requests_sha256": requests_sha256,
            "answers_file": answers_path.name,
            "answers_sha256": answers_sha,
            "answers_bytes": answers_size,
            "records_count": records_count,
            "ok_count": ok_count,
            "error_count": error_count,
            "truncated_ids": truncated_ids,
            "started_at": started_iso,
            "finished_at": _now_iso(),
            "elapsed_seconds": round(time.time() - started_wall, 3),
            "load_seconds": round(load_seconds, 3), "load_breakdown": breakdown,
            "inference_seconds_total": round(inference_seconds_total, 6),
            "gpu": env.get("gpu", ""),
            "torch_version": env.get("torch_version", ""),
            "transformers": env.get("transformers", ""),
            "vram_allocated_gib": vram_allocated,
            "vram_peak_allocated_gib": vram_peak,
            "error_code": manifest_error_code,
            "error_message": manifest_error_message[:800] if manifest_error_message else None,
            "integrity": integrity_summary,
        }
        try:
            _write_manifest_atomic(manifest_path, manifest)
        except Exception as exc:
            result_ok = False
            manifest_error_code = manifest_error_code or "MANIFEST_WRITE_FAILED"
            manifest_error_message = _short_exc(exc)
        result = {
            "ok": result_ok,
            "phase": "infer",
            "attempt_id": attempt_id,
            "status": manifest_status,
            "manifest_file": manifest_path.name,
            "answers_file": answers_path.name,
            "records_count": records_count,
            "ok_count": ok_count,
            "error_count": error_count,
            "truncated_ids": truncated_ids,
            "load_seconds": round(load_seconds, 3), "load_breakdown": breakdown,
            "error_code": manifest_error_code,
            "message": manifest_error_message,
            "integrity": integrity_summary,
        }
        _emit_progress("done", **{k: result[k] for k in ("status", "records_count", "ok_count", "error_count")})
    return result


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(args) != 2 or args[0] not in {"preflight", "infer"}:
            raise ValueError("用法: worker.py <preflight|infer> <config.json>")
        mode, config_path = args
        with open(config_path, "r", encoding="utf-8") as fp:
            config = json.load(fp)
        if mode == "preflight":
            result = run_preflight(config)
        else:
            result = run_infer(config)
    except Exception as exc:
        result = _err("WORKER_ERROR", _short_exc(exc), phase=args[0] if args else "unknown")
    _emit_result(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    main()
