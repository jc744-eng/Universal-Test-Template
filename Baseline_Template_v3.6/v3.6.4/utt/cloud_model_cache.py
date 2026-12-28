"""v3.4.4 云端模型管理：受管模型缓存语义、HF 风格目录布局与完整性校验。

布局（受管缓存根目录由后端/环境决定，客户端不能指定）：
  <cache_root>/models--<owner>--<name>/
      snapshots/<40位commit>/<repo 相对路径>   # 模型文件（真实文件或指向本仓库 blobs 的相对链接）
      blobs/<sha256>                             # 内容寻址共享文件（若启用共享/符号链接）
      refs/<分支或标签>                          # 固定 commit
      utt_state/<cache_key>.json                 # 平台侧缓存检查记录/下载状态（不写入快照目录）

状态：UNKNOWN / NOT_DOWNLOADED / PARTIAL / DOWNLOADING / CACHED / CORRUPTED / MISSING / DELETING / ERROR
缓存状态与验证状态严格分离：缓存完整不代表已验证可推理；注册表登记不代表已下载。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from .cloud_model_metadata import is_safe_relative_path
from .cloud_model_spec import validate_repo_id

CACHE_STATES = (
    "UNKNOWN", "NOT_DOWNLOADED", "PARTIAL", "DOWNLOADING", "CACHED",
    "CORRUPTED", "MISSING", "DELETING", "ERROR",
)
CACHE_STATE_LABELS = {
    "UNKNOWN": "未知",
    "NOT_DOWNLOADED": "未下载",
    "PARTIAL": "部分下载（可续传）",
    "DOWNLOADING": "下载中",
    "CACHED": "已缓存",
    "CORRUPTED": "缓存损坏",
    "MISSING": "缓存丢失",
    "DELETING": "删除中",
    "ERROR": "缓存错误",
}
PART_SUFFIX = ".utt_part"
STATE_DIR_NAME = "utt_state"
MAX_WALK_FILES = 5000
MAX_HASH_BYTES = 64 * 1024 * 1024 * 1024
HASH_CHUNK = 1024 * 1024


class CachePathError(ValueError):
    """缓存路径/归属错误（拒绝继续操作）。"""


def _require_commit(revision: Any) -> str:
    text = str(revision or "").strip().lower()
    if len(text) != 40 or any(ch not in "0123456789abcdef" for ch in text):
        raise CachePathError("fixed revision 必须是 40 位十六进制 commit SHA。")
    return text


def safe_repo_dirname(repository_id: Any) -> str:
    ok, repo = validate_repo_id(repository_id)
    if not ok:
        raise CachePathError(f"仓库 ID 非法：{repo}")
    return "models--" + repo.replace("/", "--")


def cache_key(repository_id: Any, revision: Any) -> str:
    ok, repo = validate_repo_id(repository_id)
    if not ok:
        raise CachePathError(f"仓库 ID 非法：{repo}")
    rev = _require_commit(revision)
    return hashlib.sha256(f"{repo.casefold()}@{rev}".encode("utf-8")).hexdigest()[:24]


def cache_namespace(repository_id: Any, revision: Any) -> str:
    ok, repo = validate_repo_id(repository_id)
    if not ok:
        raise CachePathError(f"仓库 ID 非法：{repo}")
    rev = _require_commit(revision)
    return f"hf:{repo}@{rev}"


def is_link_like(path: Path | str) -> bool:
    """检测符号链接、Windows 目录联接/重解析点。"""
    try:
        p = Path(path)
        if p.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(str(p)):
            return True
        info = os.lstat(str(p))
        attrs = getattr(info, "st_file_attributes", 0) or 0
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(attrs & reparse_flag)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def repo_dir(cache_root: Path | str, repository_id: Any) -> Path:
    return Path(cache_root) / safe_repo_dirname(repository_id)


def snapshot_dir(cache_root: Path | str, repository_id: Any, revision: Any) -> Path:
    return repo_dir(cache_root, repository_id) / "snapshots" / _require_commit(revision)


def blobs_dir(cache_root: Path | str, repository_id: Any) -> Path:
    return repo_dir(cache_root, repository_id) / "blobs"


def refs_dir(cache_root: Path | str, repository_id: Any) -> Path:
    return repo_dir(cache_root, repository_id) / "refs"


def state_path(cache_root: Path | str, repository_id: Any, revision: Any) -> Path:
    return repo_dir(cache_root, repository_id) / STATE_DIR_NAME / f"{cache_key(repository_id, revision)}.json"


def _within(base: Path, target: Path) -> bool:
    try:
        base_real = Path(os.path.realpath(str(base)))
        target_real = Path(os.path.realpath(str(target)))
        return target_real == base_real or target_real.is_relative_to(base_real)
    except Exception:  # noqa: BLE001
        return False


def _has_link_component(root: Path, parts: list[str]) -> str:
    current = Path(root)
    for index, part in enumerate(parts):
        current = current / part
        if is_link_like(current):
            return "/".join(parts[:index + 1])
    return ""


def hash_file(path: Path, *, max_bytes: int = MAX_HASH_BYTES) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(HASH_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise CachePathError("文件超过可校验大小上限。")
            digest.update(chunk)
    return digest.hexdigest(), total


def read_state_file(cache_root: Path | str, repository_id: Any, revision: Any) -> dict[str, Any]:
    try:
        path = state_path(cache_root, repository_id, revision)
    except CachePathError:
        return {}
    if not path.is_file() or is_link_like(path):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def write_state_file(cache_root: Path | str, repository_id: Any, revision: Any,
                     updates: dict[str, Any]) -> dict[str, Any]:
    from .storage import atomic_write_json

    path = state_path(cache_root, repository_id, revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = read_state_file(cache_root, repository_id, revision)
    current.update(dict(updates or {}))
    current["repository_id"] = str(repository_id)
    current["resolved_revision"] = _require_commit(revision)
    current["updated_at"] = datetime.now().isoformat(timespec="seconds")
    if is_link_like(path.parent) or is_link_like(path):
        raise CachePathError("缓存状态文件路径包含符号链接/联接，拒绝写入。")
    atomic_write_json(path, current)
    return current


def resolve_snapshot_file(repo_root: Path, snapshot: Path, rel_path: str) -> dict[str, Any]:
    """解析快照内文件；仅允许普通文件或指向本仓库 blobs 的链接。"""
    result: dict[str, Any] = {
        "path": rel_path, "exists": False, "is_link": False, "safe": False,
        "actual_path": None, "error": "", "size": None, "sha256": None,
    }
    if not is_safe_relative_path(rel_path):
        result["error"] = f"文件相对路径非法：{rel_path}"
        return result
    parts = rel_path.split("/")
    link_component = _has_link_component(snapshot, parts[:-1])
    if link_component:
        result["error"] = f"快照路径包含符号链接/联接：{link_component}"
        return result
    candidate = snapshot.joinpath(*parts)
    try:
        if not os.path.lexists(str(candidate)):
            result["safe"] = True
            return result
    except OSError as exc:
        result["error"] = f"无法访问文件：{exc}"
        return result
    result["exists"] = True
    if is_link_like(candidate):
        result["is_link"] = True
        real = Path(os.path.realpath(str(candidate)))
        blobs = Path(os.path.realpath(str(repo_root / "blobs")))
        try:
            inside_blobs = real.is_relative_to(blobs) and real != blobs
        except Exception:  # noqa: BLE001
            inside_blobs = False
        if not inside_blobs or not real.is_file() or is_link_like(real):
            result["error"] = f"快照链接指向仓库受管 blobs 之外或非法目标：{rel_path}"
            return result
        result.update(safe=True, actual_path=real)
        return result
    if not candidate.is_file():
        result["error"] = f"快照文件不是普通文件：{rel_path}"
        return result
    if not _within(snapshot, candidate):
        result["error"] = f"快照文件路径越界：{rel_path}"
        return result
    result.update(safe=True, actual_path=candidate)
    return result


def _scan_tree(root: Path, *, skip_dir_names: tuple[str, ...] = ()) -> tuple[list[dict[str, Any]], list[str], bool]:
    """不跟随符号链接遍历，返回 (文件条目, 链接条目, 是否超限)。"""
    files: list[dict[str, Any]] = []
    links: list[str] = []
    truncated = False
    if not root.is_dir() or is_link_like(root):
        if is_link_like(root):
            links.append(str(root))
        return files, links, truncated
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for name in sorted(dirnames):
            child = current / name
            rel = child.relative_to(root).as_posix()
            if is_link_like(child):
                links.append(rel)
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            entry = current / name
            rel = entry.relative_to(root).as_posix()
            if is_link_like(entry):
                links.append(rel)
                continue
            try:
                info = os.lstat(str(entry))
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                links.append(rel)
                continue
            files.append({"path": rel, "size": int(info.st_size)})
            if len(files) >= MAX_WALK_FILES:
                truncated = True
                break
        if truncated:
            break
    return files, links, truncated


def _disk_usage(cache_root: Path, repository_id: str, revision: str,
                snapshot_files: list[dict[str, Any]]) -> dict[str, Any]:
    repo = repo_dir(cache_root, repository_id)
    snap = snapshot_dir(cache_root, repository_id, revision)
    snapshot_bytes = sum(int(item.get("size") or 0) for item in snapshot_files)
    blobs_total = 0
    blobs = repo / "blobs"
    if blobs.is_dir() and not is_link_like(blobs):
        blob_entries, blob_links, _trunc = _scan_tree(blobs)
        blobs_total = sum(int(item["size"]) for item in blob_entries)
    # 统计其它 revision 的链接引用，用于区分共享 blob 占用
    shared_bytes = 0
    other_ref_paths: set[str] = set()
    snapshots_root = repo / "snapshots"
    if snapshots_root.is_dir() and not is_link_like(snapshots_root):
        try:
            for child in snapshots_root.iterdir():
                if child.name == _require_commit(revision) or is_link_like(child) or not child.is_dir():
                    continue
                for item in _scan_tree(child)[0]:
                    other_ref_paths.add(item["path"])
        except OSError:
            pass
    for item in snapshot_files:
        if item.get("is_link") and item.get("path") in other_ref_paths:
            shared_bytes += int(item.get("size") or 0)
    unique_snapshot_bytes = sum(int(item.get("size") or 0) for item in snapshot_files if not item.get("is_link"))
    unique_disk = unique_snapshot_bytes + blobs_total
    return {
        "snapshot_logical_bytes": snapshot_bytes,
        "snapshot_file_count": len(snapshot_files),
        "blobs_total_bytes": blobs_total,
        "unique_disk_bytes": unique_disk,
        "shared_with_other_revisions_bytes": shared_bytes,
        "note": "unique_disk_bytes 为本次 revision 快照实际占用与仓库 blobs 总和；shared_with_other_revisions_bytes 为同时被其他 revision 引用的共享文件大小（不等于可释放空间）。",
    }


def compute_manifest_digest(manifest: Any) -> str:
    entries = []
    if isinstance(manifest, dict):
        raw = manifest.get("required_files")
    elif isinstance(manifest, list):
        raw = manifest
    else:
        raw = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        entries.append({
            "path": str(item.get("path") or ""), "role": str(item.get("role") or ""),
            "size": item.get("size") if type(item.get("size")) is int else None,
            "sha256": str(item.get("sha256") or "").lower() or None,
            "present": bool(item.get("present", True)),
        })
    entries.sort(key=lambda item: item["path"])
    raw_text = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw_text.encode("utf-8")).hexdigest()


def manifest_entries(manifest: Any) -> list[dict[str, Any]]:
    if isinstance(manifest, dict):
        raw = manifest.get("required_files") or manifest.get("files") or []
    elif isinstance(manifest, list):
        raw = manifest
    else:
        raw = []
    entries = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        entries.append({
            "path": str(item.get("path") or ""),
            "role": str(item.get("role") or ""),
            "size": item.get("size") if type(item.get("size")) is int else None,
            "sha256": str(item.get("sha256") or "").strip().lower() or None,
            "present": bool(item.get("present", True)),
        })
    return entries


def inspect_cache(cache_root: Path | str, repository_id: Any, revision: Any,
                  manifest: Any, *, verify_hashes: bool = True,
                  download_state: str | None = None) -> dict[str, Any]:
    """读取真实缓存目录并校验完整性；不信任注册表登记，不跟随越界链接。"""
    checked_at = datetime.now().isoformat(timespec="seconds")
    result: dict[str, Any] = {
        "checked_at": checked_at,
        "repository_id": str(repository_id or ""),
        "resolved_revision": str(revision or ""),
        "cache_key": "", "cache_namespace": "",
        "status": "UNKNOWN", "cache_state": "UNKNOWN",
        "label": CACHE_STATE_LABELS["UNKNOWN"],
        "snapshot_exists": False, "path_safe": True,
        "files": [], "verified_files": [], "missing_files": [], "mismatched_files": [],
        "partial_files": [], "unexpected_files": [], "unexpected_dirs": [],
        "issues": [], "warnings": [], "disk_usage": {},
        "manifest_digest": "", "manifest_entries": 0,
        "complete": False, "hashes_verified": False,
        "download_state_seen": download_state or "",
        "note": "缓存状态来自实际文件检查，与模型验证状态相互独立；缓存完整不代表已验证可推理。",
    }
    try:
        key = cache_key(repository_id, revision)
        result["cache_key"] = key
        result["cache_namespace"] = cache_namespace(repository_id, revision)
    except CachePathError as exc:
        result["issues"].append(str(exc))
        result["status"] = result["cache_state"] = "ERROR"
        result["label"] = CACHE_STATE_LABELS["ERROR"]
        return result

    entries = manifest_entries(manifest)
    result["manifest_digest"] = compute_manifest_digest(manifest)
    result["manifest_entries"] = len(entries)
    expected = [item for item in entries if item.get("present", True)]
    result["expected_files"] = [item["path"] for item in expected]
    state_hint = read_state_file(cache_root, repository_id, revision)
    result["last_recorded_state"] = str(state_hint.get("last_state") or "")
    result["last_success_at"] = str(state_hint.get("last_cached_at") or "")

    if download_state in {"DOWNLOADING", "DELETING"}:
        result["status"] = result["cache_state"] = download_state
        result["label"] = CACHE_STATE_LABELS[download_state]
        result["download_state_seen"] = download_state
        return result

    root = Path(cache_root)
    repo = repo_dir(root, repository_id)
    # 路径每一级检查链接/联接，防止目录别名攻击
    rel_parts = repo.relative_to(root).parts
    linked_component = _has_link_component(root, list(rel_parts) + ["snapshots", _require_commit(revision)])
    if linked_component:
        result["path_safe"] = False
        result["issues"].append(f"缓存路径包含符号链接/目录联接：{linked_component}")
        result["status"] = result["cache_state"] = "ERROR"
        result["label"] = CACHE_STATE_LABELS["ERROR"]
        return result
    snap = snapshot_dir(root, repository_id, revision)
    result["snapshot_exists"] = snap.is_dir()

    if not entries or not expected:
        result["issues"].append("缺少可校验的必需文件清单，无法确认缓存完整性。")
        result["status"] = result["cache_state"] = "ERROR"
        result["label"] = CACHE_STATE_LABELS["ERROR"]
        return result

    if not snap.is_dir():
        if state_hint.get("last_state") in {"CACHED", "MISSING"} or state_hint.get("last_cached_at"):
            status = "MISSING" if state_hint.get("last_state") == "CACHED" or state_hint.get("last_cached_at") else "NOT_DOWNLOADED"
        elif state_hint.get("last_state") == "PARTIAL":
            status = "PARTIAL"
        else:
            status = "NOT_DOWNLOADED"
        result["status"] = result["cache_state"] = status
        result["label"] = CACHE_STATE_LABELS[status]
        result["missing_files"] = [item["path"] for item in entries]
        return result

    snapshot_files_meta: list[dict[str, Any]] = []
    snapshot_walk, snapshot_links, truncated = _scan_tree(snap)
    if truncated:
        result["issues"].append("缓存快照文件数量超过检查上限。")
    present_paths = {item["path"] for item in snapshot_walk}
    expected_paths = {item["path"] for item in expected}
    untracked_links = sorted(set(snapshot_links) - expected_paths)

    missing: list[str] = []
    mismatched: list[str] = []
    corrupt: list[str] = []
    verified: list[str] = []
    file_views: list[dict[str, Any]] = []
    part_files: list[str] = sorted(
        item["path"] for item in snapshot_walk if item["path"].endswith(PART_SUFFIX)
    )
    unexpected = [item["path"] for item in snapshot_walk
                  if item["path"] not in expected_paths and not item["path"].endswith(PART_SUFFIX)]
    unexpected.extend(untracked_links)
    for item in entries:
        rel_path = item["path"]
        if not is_safe_relative_path(rel_path):
            result["issues"].append(f"清单中的文件路径非法：{rel_path}")
            continue
        if not item.get("present", True):
            missing.append(rel_path)
            continue
        resolved = resolve_snapshot_file(repo, snap, rel_path)
        view = {"path": rel_path, "role": item.get("role") or "", "expected_size": item.get("size"),
                "expected_sha256": item.get("sha256"), "exists": resolved["exists"],
                "is_link": resolved["is_link"], "status": "", "actual_size": None,
                "actual_sha256": None, "error": ""}
        if resolved["error"]:
            result["issues"].append(resolved["error"])
            view["status"] = "unsafe"
            view["error"] = resolved["error"]
            mismatched.append(rel_path)
            corrupt.append(rel_path)
            file_views.append(view)
            continue
        if not resolved["exists"]:
            view["status"] = "missing"
            missing.append(rel_path)
            file_views.append(view)
            continue
        actual = resolved["actual_path"]
        try:
            size = int(os.lstat(str(actual)).st_size)
        except OSError as exc:
            result["issues"].append(f"无法读取文件 {rel_path}：{exc}")
            view["status"] = "error"
            mismatched.append(rel_path)
            corrupt.append(rel_path)
            file_views.append(view)
            continue
        view["actual_size"] = size
        size_bad = item.get("size") is not None and size != item.get("size")
        hash_bad = False
        actual_sha = None
        if verify_hashes and item.get("sha256") and item.get("role") in {
            "weight_shard", "config", "tokenizer", "tokenizer_config", "safetensors_index", "generation_config",
        }:
            try:
                actual_sha, _ = hash_file(actual)
                view["actual_sha256"] = actual_sha
                hash_bad = actual_sha.lower() != str(item["sha256"]).lower()
            except Exception as exc:  # noqa: BLE001
                view["error"] = f"哈希校验失败：{exc}"
                hash_bad = True
        if size_bad or hash_bad:
            view["status"] = "corrupt"
            if size_bad:
                view.setdefault("mismatch_reasons", []).append("size_mismatch")
            if hash_bad:
                view.setdefault("mismatch_reasons", []).append("sha256_mismatch")
            view["error"] = "文件大小或 SHA-256 与清单不一致"
            mismatched.append(rel_path)
            corrupt.append(rel_path)
        else:
            view["status"] = "verified"
            verified.append(rel_path)
            if view["is_link"]:
                snapshot_files_meta.append({"path": rel_path, "size": size, "is_link": True})
            else:
                snapshot_files_meta.append({"path": rel_path, "size": size, "is_link": False})
        file_views.append(view)

    result["files"] = file_views
    result["verified_files"] = verified
    result["missing_files"] = missing
    result["mismatched_files"] = mismatched
    result["corrupt_files"] = corrupt
    result["partial_files"] = part_files
    result["hashes_verified"] = bool(verify_hashes and any(
        item.get("sha256") for item in expected if item.get("present", True)))
    result["unexpected_files"] = sorted(set(unexpected))
    if part_files:
        result["warnings"].append("存在未完成的 .utt_part 临时文件：缓存不完整，可安全续传。")
    if result["unexpected_files"]:
        result["warnings"].append("缓存快照含未登记文件（不会自动删除）：" + "、".join(result["unexpected_files"][:6]))

    result["disk_usage"] = _disk_usage(root, repository_id, revision, snapshot_files_meta)

    if result["issues"]:
        status = "ERROR"
    elif corrupt:
        status = "CORRUPTED"
    elif missing or part_files:
        if not verified and not corrupt and not part_files and len(missing) == len(expected):
            if state_hint.get("last_state") == "CACHED" or state_hint.get("last_cached_at"):
                status = "MISSING"
            else:
                status = "NOT_DOWNLOADED"
        else:
            status = "PARTIAL"
    else:
        status = "CACHED"
    result["status"] = result["cache_state"] = status
    result["label"] = CACHE_STATE_LABELS[status]
    result["complete"] = status == "CACHED"
    return result


def record_cache_check(cache_root: Path | str, repository_id: Any, revision: Any,
                       inspection: dict[str, Any]) -> dict[str, Any]:
    status = str(inspection.get("status") or "UNKNOWN")
    updates: dict[str, Any] = {
        "last_state": status,
        "last_checked_at": inspection.get("checked_at") or datetime.now().isoformat(timespec="seconds"),
        "last_manifest_digest": inspection.get("manifest_digest") or "",
        "last_issues": list(inspection.get("issues") or [])[:20],
        "last_missing_files": list(inspection.get("missing_files") or [])[:50],
        "last_mismatched_files": list(inspection.get("mismatched_files") or [])[:50],
    }
    if status == "CACHED":
        updates["last_cached_at"] = inspection.get("checked_at")
    return write_state_file(cache_root, repository_id, revision, updates)


def inspect_snapshot_dir(cache_root: Path | str, repository_id: Any, revision: Any,
                         manifest: Any, **kwargs: Any) -> dict[str, Any]:
    return inspect_cache(cache_root, repository_id, revision, manifest, **kwargs)
