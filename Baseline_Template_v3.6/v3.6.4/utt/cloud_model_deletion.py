"""v3.4.4 云端模型管理：受管缓存安全删除（归属校验、链接/联接防护、共享引用保护、审计）。

原则：
- 只允许删除注册表登记且通过清单证明归属的单个模型固定 revision 快照文件；
- 不接受客户端传入任意路径，不递归删除缓存根/Home/工作区根/仓库根/其他 revision；
- 符号链接/目录联接/重解析点：快照链接仅允许指向本仓库 blobs；任何越界或目录链接拒绝；
- 共享 blob（被其他 revision/快照引用、硬链接、其他登记同 hash）保留不删；
- 快照中存在未登记文件（哨兵）时拒绝删除并说明原因；
- 执行后由调用方重新检查实际缓存，确认目标消失后才更新注册表状态；审计保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .cloud_model_cache import (
    PART_SUFFIX, cache_key, cache_namespace, hash_file, inspect_cache, is_link_like,
    manifest_entries, repo_dir, safe_repo_dirname, snapshot_dir,
)
from .cloud_model_metadata import is_safe_relative_path
from .cloud_model_spec import validate_repo_id
from .storage import atomic_write_json

GIB = 1024 ** 3
DELETE_PLAN_VERSION = "cache-delete-safety-v1"
AUDIT_CLIENT_FILENAME = "cloud_model_audit.jsonl"


class CacheRootSafetyError(ValueError):
    pass


def validate_cache_root(cache_root: Path | str, *, protected_paths: Iterable[Path | str] = (),
                        allow_create: bool = False) -> dict[str, Any]:
    """校验受管缓存根目录是否安全（不是根/Home/工作区根/系统目录/链接）。"""
    if cache_root is None or str(cache_root).strip() == "":
        raise CacheRootSafetyError("缺少受管缓存根目录配置。")
    raw_path = Path(str(cache_root))
    if is_link_like(raw_path):
        raise CacheRootSafetyError("受管缓存根目录本身不能是符号链接或目录联接。")
    resolved = raw_path.expanduser().resolve()
    if not resolved.exists():
        if allow_create:
            resolved.mkdir(parents=True, exist_ok=True)
        else:
            return {"ok": False, "error": "受管缓存根目录不存在。", "resolved": str(resolved)}
    if not resolved.is_dir():
        raise CacheRootSafetyError("受管缓存根路径不是目录。")
    if resolved.parent == resolved:
        raise CacheRootSafetyError("拒绝把文件系统根目录作为受管缓存根。")
    parts = [p for p in resolved.parts if p not in (resolved.anchor, "\\", "/")]
    if len(parts) < 2:
        raise CacheRootSafetyError("受管缓存根目录层级过浅，拒绝使用。")
    try:
        home = Path.home().resolve()
    except Exception:  # noqa: BLE001
        home = None
    if home is not None and (resolved == home or resolved in home.parents):
        raise CacheRootSafetyError("受管缓存根不能是用户 Home 或其上级目录。")
    forbidden_names = {".", ".."}
    if resolved.name.lower() in forbidden_names:
        raise CacheRootSafetyError("受管缓存根目录名称非法。")
    system_roots = []
    for env_name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        value = os.environ.get(env_name)
        if value:
            try:
                system_roots.append(Path(value).resolve())
            except Exception:  # noqa: BLE001
                pass
    for root in (Path("/"), Path("/etc"), Path("/usr"), Path("/var"), Path("/home"), Path("/root"),
                 Path("/bin"), Path("/sbin"), Path("/opt")):
        if root.exists():
            try:
                system_roots.append(root.resolve())
            except Exception:  # noqa: BLE001
                pass
    for root in system_roots:
        if resolved == root or resolved in root.parents:
            raise CacheRootSafetyError(f"拒绝使用系统/受保护目录作为受管缓存根：{resolved}")
    for protected in protected_paths or ():
        if not protected:
            continue
        try:
            prot = Path(str(protected)).expanduser().resolve()
        except Exception:  # noqa: BLE001
            continue
        if resolved == prot or resolved in prot.parents:
            raise CacheRootSafetyError(f"受管缓存根不能是受保护目录（项目/工作区/模板/网站根）或其上级：{resolved}")
    return {"ok": True, "error": "", "resolved": str(resolved), "name": resolved.name}


def _within(child: Path, parent: Path) -> bool:
    try:
        return child.resolve().is_relative_to(parent.resolve())
    except Exception:  # noqa: BLE001
        return False


def _active_ref_label(ref: Any) -> str:
    if isinstance(ref, Mapping):
        kind = str(ref.get("kind") or ref.get("operation") or "任务")
        model_id = str(ref.get("model_id") or "")
        repo = str(ref.get("repository_id") or ref.get("model_name") or "")
        rev = str(ref.get("resolved_revision") or ref.get("revision") or "")
        return f"{kind}:{model_id or repo}@{rev[:12] if rev else ''}"
    return str(ref)


def _ref_matches(ref: Any, repository_id: str, revision: str, model_id: str = "") -> bool:
    if isinstance(ref, Mapping):
        ref_model = str(ref.get("model_id") or "")
        ref_repo = str(ref.get("repository_id") or ref.get("model_name") or "")
        ref_rev = str(ref.get("resolved_revision") or ref.get("revision") or "").lower()
        if ref_model and model_id and ref_model == model_id:
            return True
        if ref_repo and ref_rev:
            return ref_repo.casefold() == repository_id.casefold() and (
                not ref_rev or ref_rev == revision.lower())
        if ref_repo:
            return ref_repo.casefold() == repository_id.casefold()
        return False
    return False


def _walk_snapshot_entries(snapshot: Path) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool, list[str]]:
    """遍历目标快照；任何目录列举/lstat 失败都记录到 errors（fail-closed，不可当作空目录）。"""
    files: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    dirs: list[dict[str, Any]] = []
    errors: list[str] = []
    truncated = False

    def _onerror(exc: OSError) -> None:
        errors.append(f"遍历快照目录失败（{type(exc).__name__}）：{getattr(exc, 'filename', None) or snapshot}")

    try:
        for dirpath, dirnames, filenames in os.walk(snapshot, followlinks=False, onerror=_onerror):
            current = Path(dirpath)
            kept = []
            for name in sorted(dirnames):
                child = current / name
                rel = child.relative_to(snapshot).as_posix()
                try:
                    info = os.lstat(str(child))
                except OSError as exc:
                    errors.append(f"无法读取快照子目录信息（{type(exc).__name__}）：{rel}")
                    continue
                if is_link_like(child):
                    links.append({"path": rel, "kind": "dir_link"})
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    errors.append(f"快照子路径不是普通目录：{rel}")
                    continue
                kept.append(name)
                dirs.append({"path": rel})
            dirnames[:] = kept
            for name in sorted(filenames):
                child = current / name
                rel = child.relative_to(snapshot).as_posix()
                try:
                    info = os.lstat(str(child))
                except OSError as exc:
                    errors.append(f"无法读取快照文件信息（{type(exc).__name__}）：{rel}")
                    continue
                if is_link_like(child):
                    links.append({"path": rel, "kind": "file_link"})
                elif stat.S_ISREG(info.st_mode):
                    files.append({"path": rel, "size": int(info.st_size),
                                  "mtime_ns": int(getattr(info, "st_mtime_ns", 0))})
                else:
                    links.append({"path": rel, "kind": "non_regular"})
                if len(files) + len(links) >= 5000:
                    truncated = True
                    break
            if truncated:
                break
    except OSError as exc:
        errors.append(f"遍历快照失败（{type(exc).__name__}）：{exc}")
    return files, links, dirs, truncated, errors


def _scan_blob_references(repo: Path, *, exclude_revision: str) -> dict[str, Any]:
    """扫描同仓库其他快照对 blobs 的引用（不跟随链接遍历；任何异常/不确定均标记 complete=False）。

    返回 {"complete": bool, "errors": [str], "refs": {blob_name: [snapshot_rev...]}}。
    complete=False 表示无法证明“无其他引用”，调用方必须拒绝删除或保留共享文件，绝不能按零引用处理。
    """
    result: dict[str, Any] = {"complete": True, "errors": [], "refs": {}}
    snapshots = repo / "snapshots"
    blobs = repo / "blobs"
    try:
        if is_link_like(snapshots):
            result["complete"] = False
            result["errors"].append("snapshots 目录是符号链接/目录联接，无法确认共享 blob 引用。")
            return result
        if not os.path.lexists(str(snapshots)):
            return result
        if not snapshots.is_dir():
            result["complete"] = False
            result["errors"].append("snapshots 路径不是目录，无法确认共享 blob 引用。")
            return result
        try:
            children = sorted(snapshots.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            result["complete"] = False
            result["errors"].append(f"无法枚举 snapshots 目录（{type(exc).__name__}），不能确认共享引用。")
            return result
        try:
            blobs_real = Path(os.path.realpath(str(blobs)))
        except OSError as exc:
            result["complete"] = False
            result["errors"].append(f"无法解析 blobs 目录真实路径（{type(exc).__name__}）。")
            return result
    except OSError as exc:
        result["complete"] = False
        result["errors"].append(f"扫描其他快照引用失败（{type(exc).__name__}）：{exc}")
        return result
    for child in children:
        if child.name == exclude_revision:
            continue
        try:
            child_info = os.lstat(str(child))
        except OSError as exc:
            result["complete"] = False
            result["errors"].append(f"无法读取其他快照条目 {child.name}（{type(exc).__name__}）。")
            continue
        if is_link_like(child) or not stat.S_ISDIR(child_info.st_mode):
            result["complete"] = False
            result["errors"].append(f"其他快照条目 {child.name} 为链接/非目录，无法确认其 blob 引用。")
            continue

        def _onerror(exc: OSError, _child: Path = child) -> None:
            result["complete"] = False
            result["errors"].append(
                f"遍历其他快照 {_child.name} 失败（{type(exc).__name__}）：{getattr(exc, 'filename', '') or ''}")

        try:
            for dirpath, dirnames, filenames in os.walk(child, followlinks=False, onerror=_onerror):
                current = Path(dirpath)
                kept_dirs: list[str] = []
                for name in sorted(dirnames):
                    sub = current / name
                    try:
                        sub_info = os.lstat(str(sub))
                    except OSError as exc:
                        result["complete"] = False
                        result["errors"].append(
                            f"无法读取其他快照 {child.name} 子目录 {name}（{type(exc).__name__}）。")
                        continue
                    if is_link_like(sub) or not stat.S_ISDIR(sub_info.st_mode):
                        result["complete"] = False
                        result["errors"].append(
                            f"其他快照 {child.name} 包含链接/非目录子路径 {name}，无法确认 blob 引用。")
                        continue
                    kept_dirs.append(name)
                dirnames[:] = kept_dirs
                for name in sorted(filenames):
                    entry = current / name
                    try:
                        file_info = os.lstat(str(entry))
                    except OSError as exc:
                        result["complete"] = False
                        result["errors"].append(
                            f"无法读取其他快照文件 {child.name}/{name}（{type(exc).__name__}）。")
                        continue
                    if stat.S_ISDIR(file_info.st_mode):
                        # os.walk 的 DirEntry.is_dir() 在权限异常时可能返回 False，导致目录落在 filenames；
                        # 此时不能当普通文件跳过，必须按扫描不完整处理（fail-closed）。
                        result["complete"] = False
                        result["errors"].append(
                            f"其他快照 {child.name} 包含无法遍历的子目录 {name}，无法确认其 blob 引用。")
                        continue
                    if not is_link_like(entry):
                        # 普通文件不是共享 blob 的链接引用；硬链接共享由执行时 nlink 复核兜底。
                        continue
                    try:
                        real = Path(os.path.realpath(str(entry)))
                        inside = real.is_relative_to(blobs_real) and real != blobs_real
                    except Exception as exc:  # noqa: BLE001
                        result["complete"] = False
                        result["errors"].append(
                            f"无法解析其他快照 {child.name} 的链接目标（{type(exc).__name__}）。")
                        continue
                    if not inside:
                        result["complete"] = False
                        result["errors"].append(
                            f"其他快照 {child.name} 含指向 blobs 之外或无法确认的链接：{name}。")
                        continue
                    result["refs"].setdefault(real.name, []).append(child.name)
        except OSError as exc:
            result["complete"] = False
            result["errors"].append(f"遍历其他快照 {child.name} 失败（{type(exc).__name__}）：{exc}")
    return result


def _blob_references(repo: Path, *, exclude_revision: str) -> dict[str, list[str]]:
    """兼容旧调用：返回已确认的其他快照引用；扫描失败时由 _scan_blob_references 处理。"""
    return dict(_scan_blob_references(repo, exclude_revision=exclude_revision).get("refs") or {})


def _other_registered_hashes(registry_records: Iterable[Mapping[str, Any]], *, repository_id: str,
                             revision: str, model_id: str = "") -> set[str]:
    hashes: set[str] = set()
    for record in registry_records or ():
        if not isinstance(record, Mapping):
            continue
        rec_repo = str(record.get("repository_id") or "")
        rec_rev = str(record.get("resolved_revision") or "").lower()
        rec_id = str(record.get("model_id") or "")
        if rec_id and model_id and rec_id == model_id:
            continue
        if rec_repo.casefold() != repository_id.casefold():
            continue
        if rec_rev == revision.lower():
            continue
        for item in record.get("required_files") or []:
            if isinstance(item, Mapping) and item.get("sha256"):
                hashes.add(str(item["sha256"]).lower())
    return hashes


def plan_cache_deletion(cache_root: Path | str, repository_id: Any, revision: Any,
                        manifest: Any, *, registry_records: Iterable[Mapping[str, Any]] = (),
                        active_refs: Iterable[Any] = (), protected_paths: Iterable[str] = (),
                        model_id: str = "") -> dict[str, Any]:
    """生成受管缓存安全删除计划（只读，不执行删除）。"""
    checked_at = datetime.now().isoformat(timespec="seconds")
    result: dict[str, Any] = {
        "allowed": False, "not_present": False, "requires_confirmation": True,
        "plan_version": DELETE_PLAN_VERSION, "checked_at": checked_at,
        "repository_id": str(repository_id or ""), "resolved_revision": str(revision or ""),
        "model_id": str(model_id or ""), "reasons": [], "warnings": [],
        "targets": [], "target_files": [], "preserved_shared_blobs": [],
        "release_bytes": 0, "release_gib": 0.0, "plan_digest": "",
        "risk": "仅删除该模型固定 revision 的受管缓存；其他模型、其他 revision 与共享引用保留；删除后不可恢复，需重新下载并验证。",
    }
    ok_repo, repo_id = validate_repo_id(repository_id)
    if not ok_repo:
        result["reasons"].append("仓库 ID 非法：" + repo_id)
        return result
    rev = str(revision or "").strip().lower()
    if len(rev) != 40 or any(c not in "0123456789abcdef" for c in rev):
        result["reasons"].append("固定 revision 必须是 40 位十六进制 commit SHA。")
        return result
    try:
        key = cache_key(repo_id, rev)
        namespace = cache_namespace(repo_id, rev)
    except Exception as exc:  # noqa: BLE001
        result["reasons"].append(str(exc))
        return result
    result["cache_key"] = key
    result["cache_namespace"] = namespace
    try:
        root_check = validate_cache_root(cache_root, protected_paths=protected_paths)
    except CacheRootSafetyError as exc:
        result["reasons"].append(str(exc))
        return result
    if not root_check.get("ok"):
        result["reasons"].append(root_check.get("error") or "受管缓存根不可用。")
        return result
    root = Path(cache_root)
    repo = repo_dir(root, repo_id)
    snap = snapshot_dir(root, repo_id, rev)
    result["snapshot_relative"] = f"{safe_repo_dirname(repo_id)}/snapshots/{rev}"

    # 活跃引用保护（含下载/验证/推理任务）
    for ref in active_refs or ():
        if _ref_matches(ref, repo_id, rev, model_id=model_id):
            result["reasons"].append(f"模型正被运行中的云端任务/操作引用（{_active_ref_label(ref)}），拒绝删除。")
            return result

    if not repo.exists() and not is_link_like(repo):
        result["not_present"] = True
        result["reasons"].append("未发现该模型的受管缓存（无需删除）。")
        return result
    # 逐级链接/联接检查：cache_root -> repo_dir -> snapshots -> revision
    current = root
    for component in repo.relative_to(root).parts:
        current = current / component
        if is_link_like(current):
            result["reasons"].append(f"缓存路径包含符号链接/目录联接（{component}），无法证明安全归属，拒绝删除。")
            return result
    snapshots_root = repo / "snapshots"
    if snapshots_root.exists() and is_link_like(snapshots_root):
        result["reasons"].append("snapshots 目录是符号链接/联接，拒绝删除。")
        return result
    if not snap.exists() and not is_link_like(snap):
        # 只有空仓库目录/其他 revision 时，不把它当作目标；视为不存在
        result["not_present"] = True
        result["reasons"].append("该模型固定 revision 的缓存快照不存在（可能已删除）。")
        return result
    if is_link_like(snap) or not snap.is_dir():
        result["reasons"].append("目标快照路径是链接或非目录，拒绝删除。")
        return result

    entries = manifest_entries(manifest)
    expected = [item for item in entries if item.get("present", True)]
    if not expected:
        result["reasons"].append("缺少受管文件清单，无法证明缓存归属，拒绝删除。")
        return result
    invalid = [item["path"] for item in expected if not is_safe_relative_path(item["path"])]
    if invalid:
        result["reasons"].append("文件清单含非法路径，拒绝删除：" + "、".join(invalid[:4]))
        return result
    expected_paths = {item["path"] for item in expected}
    allowed_part_paths = {path + PART_SUFFIX for path in expected_paths}

    files, links, dirs, truncated, walk_errors = _walk_snapshot_entries(snap)
    if walk_errors:
        result["reasons"].append(
            "遍历缓存快照目录/文件失败，无法确认归属完整（fail-closed）：" + "；".join(walk_errors[:3]))
        result["scan_complete"] = False
        return result
    if truncated:
        result["reasons"].append("缓存快照文件数量超限，拒绝删除。")
        result["scan_complete"] = False
        return result

    try:
        blobs_real = Path(os.path.realpath(str(repo / "blobs")))
    except OSError as exc:
        result["reasons"].append(f"无法解析 blobs 目录真实路径（{type(exc).__name__}），拒绝删除。")
        result["scan_complete"] = False
        return result
    blob_links: dict[str, Path] = {}
    unexpected: list[str] = []
    for link in links:
        rel = link["path"]
        full = snap / rel
        if link["kind"] != "file_link":
            result["reasons"].append(f"快照包含目录/非普通文件链接（{rel}），无法证明安全归属，拒绝删除。")
            return result
        if rel not in expected_paths:
            unexpected.append(rel)
            continue
        try:
            real = Path(os.path.realpath(str(full)))
            inside = real.is_relative_to(blobs_real) and real != blobs_real
        except Exception:  # noqa: BLE001
            inside = False
            real = None
        if real is None or not inside or not real.is_file() or is_link_like(real):
            result["reasons"].append(f"快照链接指向受管 blobs 之外或非法目标（{rel}），拒绝删除。")
            return result
        blob_links[rel] = real
    for item in files:
        rel = item["path"]
        if rel in expected_paths:
            continue
        if rel in allowed_part_paths:
            continue
        unexpected.append(rel)
    if unexpected:
        result["reasons"].append(
            "缓存快照存在未登记/未完成归属证明的文件（哨兵保护）：" + "、".join(sorted(unexpected)[:6])
            + "；拒绝删除。")
        return result

    there_are_any = bool(files or blob_links or dirs)
    if not there_are_any:
        result["not_present"] = True
        result["reasons"].append("缓存快照为空（无需删除）。")
        return result

    # 共享 blob 引用扫描：任何枚举/遍历/解析失败都不得按“零引用”处理（fail-closed）。
    scan = _scan_blob_references(repo, exclude_revision=rev)
    if not scan.get("complete"):
        result["scan_complete"] = False
        result["scan_errors"] = list(scan.get("errors") or [])[:10]
        result["reasons"].append(
            "无法完整扫描其他快照的共享 blob 引用（引用关系不明），为避免误删共享权重拒绝删除："
            + "；".join(result["scan_errors"][:3]))
        return result
    blob_refs = scan.get("refs") or {}
    other_hashes = _other_registered_hashes(registry_records, repository_id=repo_id, revision=rev,
                                            model_id=model_id)
    manifest_hash_by_path = {item["path"]: (str(item.get("sha256") or "").lower() or None) for item in entries}

    targets: list[dict[str, Any]] = []
    target_files: list[str] = []
    release_bytes = 0
    deleted_blobs: set[str] = set()
    preserved: list[dict[str, Any]] = []

    file_by_path = {item["path"]: item for item in files}
    for rel in sorted(expected_paths):
        if rel in file_by_path:
            size = int(file_by_path[rel]["size"])
            rel_to_root = f"{safe_repo_dirname(repo_id)}/snapshots/{rev}/{rel}"
            full = snap.joinpath(*rel.split("/"))
            try:
                nlink = int(os.lstat(str(full)).st_nlink)
            except OSError:
                nlink = 1
            sha = manifest_hash_by_path.get(rel)
            sha_shared = bool(sha and sha in other_hashes)
            targets.append({"action": "unlink_file", "relative_path": rel_to_root, "size": size,
                            "mtime_ns": int(file_by_path[rel].get("mtime_ns") or 0)})
            target_files.append(rel_to_root)
            if nlink > 1 or sha_shared:
                # 仅移除本快照的目录项；硬链接/共享内容数据仍被其他引用持有，不计入可释放空间
                preserved.append({
                    "blob": rel_to_root, "size": size, "referenced_by": [],
                    "hardlink_count": nlink, "hash_shared_with_registered_revision": sha_shared,
                    "reason": "快照文件为硬链接或与其它已登记 revision 共享内容哈希：只移除本快照目录项，共享数据保留不释放。",
                })
            else:
                release_bytes += size
        elif rel in blob_links:
            blob = blob_links[rel]
            blob_name = blob.name
            rel_to_root = f"{safe_repo_dirname(repo_id)}/blobs/{blob_name}"
            targets.append({"action": "unlink_snapshot_link",
                            "relative_path": f"{safe_repo_dirname(repo_id)}/snapshots/{rev}/{rel}",
                            "size": 0, "blob": blob_name})
            target_files.append(f"{safe_repo_dirname(repo_id)}/snapshots/{rev}/{rel}")
            if blob_name in deleted_blobs:
                continue
            refs_from_others = blob_refs.get(blob_name, [])
            try:
                nlink = int(os.lstat(str(blob)).st_nlink)
            except OSError:
                nlink = 1
            sha_shared = bool(manifest_hash_by_path.get(rel) and manifest_hash_by_path[rel] in other_hashes)
            if refs_from_others or nlink > 1 or sha_shared:
                try:
                    blob_size = int(blob.stat().st_size) if blob.exists() else 0
                except OSError:
                    blob_size = 0
                preserved.append({
                    "blob": blob_name, "size": blob_size,
                    "referenced_by": sorted(set(refs_from_others)),
                    "hardlink_count": nlink, "hash_shared_with_registered_revision": sha_shared,
                    "reason": "共享 blob 仍被其他 revision/快照/登记引用，保留不删。",
                })
            else:
                try:
                    size = int(blob.stat().st_size) if blob.exists() else 0
                except OSError as exc:
                    result["reasons"].append(f"无法读取共享 blob 大小（{type(exc).__name__}），拒绝删除。")
                    result["scan_complete"] = False
                    return result
                deleted_blobs.add(blob_name)
                targets.append({"action": "unlink_blob", "relative_path": rel_to_root, "size": size})
                target_files.append(rel_to_root)
                release_bytes += size
    for rel in sorted(allowed_part_paths - expected_paths):
        if rel in file_by_path:
            size = int(file_by_path[rel]["size"])
            rel_to_root = f"{safe_repo_dirname(repo_id)}/snapshots/{rev}/{rel}"
            targets.append({"action": "unlink_partial_file", "relative_path": rel_to_root, "size": size,
                            "mtime_ns": int(file_by_path[rel].get("mtime_ns") or 0)})
            target_files.append(rel_to_root)
            release_bytes += size

    # 空目录清理（只允许精确的空快照目录；不含 snapshots/repo/cache 根）
    snapshots_dirs = [d["path"] for d in dirs]
    for rel_dir in sorted(snapshots_dirs, key=lambda p: p.count("/"), reverse=True):
        targets.append({"action": "remove_empty_dir",
                        "relative_path": f"{safe_repo_dirname(repo_id)}/snapshots/{rev}/{rel_dir}", "size": 0})
    targets.append({"action": "remove_empty_dir",
                    "relative_path": f"{safe_repo_dirname(repo_id)}/snapshots/{rev}", "size": 0})

    result.update({
        "allowed": True,
        "targets": targets,
        "target_files": target_files,
        "preserved_shared_blobs": preserved,
        "release_bytes": release_bytes,
        "release_gib": round(release_bytes / GIB, 4),
        "file_count": len([t for t in targets if t["action"].startswith("unlink")]),
        "shared_file_count": len(preserved),
        "risk": ("仅删除该模型固定 revision 的受管缓存快照"
                 + (f"及 {len(deleted_blobs)} 个无共享引用 blob" if deleted_blobs else "")
                 + "；其他模型、其他 revision 与共享引用保留；删除后不可恢复，需重新下载并验证。"),
    })
    digest_material = {
        "plan_version": DELETE_PLAN_VERSION, "repository_id": repo_id, "resolved_revision": rev,
        "model_id": str(model_id or ""), "cache_key": key,
        "targets": targets, "preserved_shared_blobs": preserved,
        "release_bytes": release_bytes,
    }
    result["plan_digest"] = hashlib.sha256(
        json.dumps(digest_material, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if preserved:
        result["warnings"].append(
            f"检测到 {len(preserved)} 个共享缓存文件仍被其他 revision/引用使用，将保留不删。")
    return result


def execute_cache_deletion(cache_root: Path | str, plan: Mapping[str, Any], *,
                           fault_after_files: int | None = None,
                           protected_paths: Iterable[str] = ()) -> dict[str, Any]:
    """按安全计划逐项 unlink/rmdir；绝不递归 rmtree、绝不接受计划外路径。"""
    result: dict[str, Any] = {
        "ok": False, "completed": False, "interrupted": False, "deleted_count": 0,
        "deleted_targets": [], "freed_bytes": 0, "errors": [], "remaining_targets": [],
        "executed_at": datetime.now().isoformat(timespec="seconds"), "plan_digest": str(plan.get("plan_digest") or ""),
    }
    if not isinstance(plan, Mapping) or not plan.get("allowed"):
        result["errors"].append("删除计划未通过安全校验，拒绝执行。")
        return result
    try:
        validate_cache_root(cache_root, protected_paths=protected_paths)
    except CacheRootSafetyError as exc:
        result["errors"].append(str(exc))
        return result
    root = Path(cache_root)
    repo_name = safe_repo_dirname(plan.get("repository_id"))
    repo_root = root / repo_name
    revision = str(plan.get("resolved_revision") or "").strip().lower()
    targets = list(plan.get("targets") or [])
    # 共享引用（硬链接/同哈希）仅移除本快照目录项，不把其大小计入实际释放字节
    shared_paths = {
        str(item.get("blob") or "")
        for item in (plan.get("preserved_shared_blobs") or []) if isinstance(item, Mapping)
    }
    try:
        blobs_real = Path(os.path.realpath(str(repo_root / "blobs")))
    except OSError:
        blobs_real = None
    remaining: list[dict[str, Any]] = []
    deleted_ops = 0

    def _abort(message: str, from_index: int) -> None:
        result["errors"].append(message)
        remaining.append(target)
        for later in targets[from_index + 1:]:
            remaining.append(later)

    for index, target in enumerate(targets):
        if fault_after_files is not None and deleted_ops >= int(fault_after_files):
            result["interrupted"] = True
            remaining = targets[index:]
            result["errors"].append("模拟删除中断（安全测试故障注入）：已停止后续删除。")
            break
        rel = str(target.get("relative_path") or "")
        action = str(target.get("action") or "")
        if not is_safe_relative_path(rel):
            result["errors"].append(f"删除目标路径非法：{rel}")
            continue
        full = root.joinpath(*rel.split("/"))
        try:
            if not full.resolve().is_relative_to(root.resolve()):
                result["errors"].append(f"删除目标越界：{rel}")
                continue
            if not full.resolve().is_relative_to(repo_root.resolve()):
                result["errors"].append(f"删除目标不在目标仓库受管目录内：{rel}")
                continue
        except Exception:  # noqa: BLE001
            result["errors"].append(f"删除目标路径无法解析：{rel}")
            continue
        rel_parts = rel.split("/")
        # 父路径不能是链接/联接；只允许目标自身为链接（unlink 删除链接本身）
        parent = root
        parent_link = ""
        for part in rel_parts[:-1]:
            parent = parent / part
            if is_link_like(parent):
                parent_link = part
                break
        if parent_link:
            result["errors"].append(f"删除目标父路径包含符号链接/联接（{parent_link}），拒绝执行：{rel}")
            continue
        try:
            if action in {"unlink_file", "unlink_snapshot_link", "unlink_partial_file", "unlink_blob"}:
                if not os.path.lexists(str(full)):
                    continue
                if action in {"unlink_file", "unlink_partial_file"}:
                    # 计划与执行之间重新校验：目标必须是普通文件且大小/mtime 未变（防止并发替换）。
                    try:
                        info = os.lstat(str(full))
                    except OSError as exc:
                        _abort(f"无法读取目标文件状态（{type(exc).__name__}），拒绝删除：{rel}", index)
                        break
                    if is_link_like(full) or not stat.S_ISREG(info.st_mode):
                        _abort(f"目标在计划生成后变为链接/非普通文件，拒绝删除：{rel}", index)
                        break
                    expected_size = target.get("size")
                    expected_mtime = target.get("mtime_ns")
                    if (type(expected_size) is int and int(info.st_size) != expected_size) or (
                            type(expected_mtime) is int and expected_mtime != 0
                            and int(getattr(info, "st_mtime_ns", 0)) != expected_mtime):
                        _abort(f"目标在计划生成后发生变化（并发修改），拒绝删除：{rel}", index)
                        break
                elif action == "unlink_snapshot_link":
                    if not is_link_like(full):
                        _abort(f"计划删除的快照链接实际已变为普通文件/不存在链接，拒绝删除：{rel}", index)
                        break
                    if blobs_real is None:
                        _abort(f"无法解析受管 blobs 目录，拒绝删除链接：{rel}", index)
                        break
                    try:
                        link_real = Path(os.path.realpath(str(full)))
                        inside = link_real.is_relative_to(blobs_real) and link_real != blobs_real
                    except Exception:  # noqa: BLE001
                        inside = False
                        link_real = None
                    expected_blob = str(target.get("blob") or "")
                    if (not inside or link_real is None or not link_real.is_file()
                            or is_link_like(link_real)
                            or (expected_blob and link_real.name != expected_blob)):
                        _abort(f"快照链接在计划生成后指向变化或越界，拒绝删除：{rel}", index)
                        break
                elif action == "unlink_blob":
                    if is_link_like(full) or full.is_dir():
                        _abort(f"目标 blob 变为链接或目录，拒绝删除：{rel}", index)
                        break
                    scan = _scan_blob_references(repo_root, exclude_revision=revision)
                    blob_name = full.name
                    if not scan.get("complete"):
                        _abort(f"执行前复核无法完整扫描共享引用，保留 blob 不删除：{rel}", index)
                        break
                    if (scan.get("refs") or {}).get(blob_name):
                        _abort(f"执行前复核发现其他快照新增对共享 blob 的引用，保留不删除：{rel}", index)
                        break
                    try:
                        nlink_now = int(os.lstat(str(full)).st_nlink)
                    except OSError:
                        nlink_now = 2
                    if nlink_now > 1:
                        _abort(f"执行前复核 blob 仍存在其他硬链接引用，保留不删除：{rel}", index)
                        break
                if full.is_dir() and not is_link_like(full):
                    result["errors"].append(f"目标不是文件而是目录，拒绝删除：{rel}")
                    continue
                size = 0
                try:
                    if not is_link_like(full):
                        size = int(os.lstat(str(full)).st_size)
                except OSError:
                    size = 0
                os.unlink(str(full))
                result["deleted_count"] += 1
                result["deleted_targets"].append(rel)
                if rel not in shared_paths:
                    result["freed_bytes"] += size
                deleted_ops += 1
            elif action == "remove_empty_dir":
                if not os.path.lexists(str(full)):
                    continue
                if is_link_like(full) or not full.is_dir():
                    result["errors"].append(f"目标不是可清理的空目录：{rel}")
                    continue
                try:
                    full.rmdir()  # 仅空目录；非空会抛出异常，绝不递归
                except OSError:
                    # 目录内仍有共享/其他文件时保留，不算错误
                    pass
            else:
                result["errors"].append(f"未知删除动作：{action}")
        except OSError as exc:
            _abort(f"删除失败 {rel}：{exc}", index)
            break
    result["remaining_targets"] = remaining
    result["completed"] = not result["errors"] and not result["interrupted"]
    result["ok"] = bool(result["completed"])
    return result


def deletion_audit_entry(plan: Mapping[str, Any], execution: Mapping[str, Any], *,
                         actor: str = "", cache_state_after: str = "") -> dict[str, Any]:
    """构造安全删除审计记录（相对路径，无凭据）。"""
    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "event": "delete_cloud_cache",
        "actor": str(actor or "")[:80],
        "model_id": str(plan.get("model_id") or ""),
        "repository_id": str(plan.get("repository_id") or ""),
        "resolved_revision": str(plan.get("resolved_revision") or ""),
        "cache_key": str(plan.get("cache_key") or ""),
        "plan_digest": str(plan.get("plan_digest") or ""),
        "release_bytes_planned": plan.get("release_bytes"),
        "freed_bytes": execution.get("freed_bytes"),
        "deleted_count": execution.get("deleted_count"),
        "deleted_targets": list(execution.get("deleted_targets") or []),
        "preserved_shared_blobs": [
            {"blob": item.get("blob"), "size": item.get("size"), "referenced_by": item.get("referenced_by")}
            for item in (plan.get("preserved_shared_blobs") or []) if isinstance(item, Mapping)
        ],
        "completed": bool(execution.get("completed")),
        "interrupted": bool(execution.get("interrupted")),
        "errors": list(execution.get("errors") or [])[:10],
        "cache_state_after": str(cache_state_after or ""),
    }


def append_deletion_audit(audit_path: Path | str, entry: Mapping[str, Any]) -> None:
    path = Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(dict(entry), ensure_ascii=False) + "\n")
        stream.flush()
        try:
            os.fsync(stream.fileno())
        except OSError:
            pass


def verify_deletion_targets(root: Path | str, target_files: Iterable[str]) -> dict[str, Any]:
    root = Path(root)
    remaining = []
    for rel in target_files or ():
        if not is_safe_relative_path(rel):
            remaining.append(rel)
            continue
        full = root.joinpath(*str(rel).split("/"))
        if os.path.lexists(str(full)):
            remaining.append(rel)
    return {"all_absent": not remaining, "remaining_files": remaining}


def write_delete_plan_snapshot(path: Path | str, plan: Mapping[str, Any]) -> None:
    atomic_write_json(Path(path), dict(plan))
