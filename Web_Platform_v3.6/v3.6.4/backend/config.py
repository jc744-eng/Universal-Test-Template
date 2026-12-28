"""v3.2 网站配置与路径约束。

默认本地可信模式（UTT_SERVER_MODE 未开启）：允许访问本机项目目录，监听 127.0.0.1。
服务器模式（UTT_SERVER_MODE=1）：项目扫描与上传均限制在 DATA_DIR/uploads，且建议设置 UTT_ACCESS_TOKEN；
未完成强隔离前请勿直接暴露到公网。
"""
from __future__ import annotations

import hashlib
import os
import warnings
import threading
import weakref
import uuid
import re
import sys
from pathlib import Path

from . import system_trash

BACKEND_DIR = Path(__file__).resolve().parent
WEB_ROOT = BACKEND_DIR.parent
WORKSPACE_ROOT = WEB_ROOT.parent

TEMPLATE_DIR = Path(
    os.getenv("UTT_TEMPLATE_DIR", str(WORKSPACE_ROOT.parent / "Baseline_Template_v3.6" / "v3.6.4"))
).expanduser().resolve()

DATA_DIR = Path(
    os.getenv("UTT_DATA_DIR", str(WEB_ROOT / "data"))
).expanduser().absolute()
# Reject redirects before resolving or creating any managed subdirectories.
if (DATA_DIR.is_symlink() or getattr(DATA_DIR, "is_junction", lambda: False)()
        or (DATA_DIR.exists() and getattr(DATA_DIR.lstat(), "st_file_attributes", 0) & 0x400)
        or DATA_DIR.resolve() != DATA_DIR):
    raise ValueError("数据目录不能通过链接或目录联接重定向。")

UPLOADS_DIR = DATA_DIR / "uploads"
DEFAULT_RUNS_DIR = Path(
    os.getenv("UTT_RUNS_DIR", str(DATA_DIR / "runs"))
).expanduser().resolve()
JOBS_LOGS_DIR = DATA_DIR / "job_logs"
FRONTEND_DIST = WEB_ROOT / "frontend" / "dist"

DEFAULT_PORT = int(os.getenv("UTT_PORT", os.getenv("PORT", "8020")))
ACCESS_TOKEN = os.getenv("UTT_ACCESS_TOKEN", "").strip()
SERVER_MODE = os.getenv("UTT_SERVER_MODE", "").strip().lower() in {"1", "true", "yes"}
if SERVER_MODE and not ACCESS_TOKEN:
    raise RuntimeError(
        "服务器模式（UTT_SERVER_MODE=1）必须同时设置 UTT_ACCESS_TOKEN；"
        "如仅在本机可信环境使用，请保持 UTT_SERVER_MODE=0 且监听 127.0.0.1。"
    )
CORS_ORIGINS = [
    x.strip()
    for x in os.getenv(
        "UTT_CORS_ORIGINS",
        "http://127.0.0.1:8020,http://localhost:8020,http://127.0.0.1:5173,http://localhost:5173",
    ).split(",")
    if x.strip()
]

# 上传与解压安全限制
MAX_UPLOAD_BYTES = int(os.getenv("UTT_MAX_UPLOAD_MB", "200")) * 1024 * 1024
MAX_SINGLE_FILE_BYTES = int(os.getenv("UTT_MAX_SINGLE_FILE_MB", "50")) * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = int(os.getenv("UTT_MAX_UNCOMPRESSED_MB", "500")) * 1024 * 1024
MAX_ZIP_FILES = int(os.getenv("UTT_MAX_ZIP_FILES", "5000"))
MAX_COMPRESSION_RATIO = float(os.getenv("UTT_MAX_COMPRESSION_RATIO", "150"))
def _env_model_reply_bytes() -> int:
    explicit = os.getenv("UTT_MAX_MODEL_REPLY_BYTES", "").strip()
    if explicit:
        try:
            value = int(explicit)
            if value > 0:
                return value
        except ValueError:
            pass
    try:
        mb = float(os.getenv("UTT_MAX_MODEL_REPLY_MB", "10"))
        if mb > 0:
            return max(1, int(mb * 1024 * 1024))
    except ValueError:
        pass
    return 10 * 1024 * 1024


MAX_MODEL_REPLY_BYTES = _env_model_reply_bytes()
JOB_MAX_WORKERS = int(os.getenv("UTT_JOB_WORKERS", "2"))


def _env_positive_number(name: str, default: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


JOB_TIMEOUT_SECONDS = _env_positive_number("UTT_JOB_TIMEOUT_SECONDS", 0.0)
MODEL_PRESETS_FILE = Path(
    os.getenv("UTT_MODEL_PRESETS", str(TEMPLATE_DIR / "model_presets.json"))
).expanduser().resolve()

for _d in (DATA_DIR, UPLOADS_DIR, DEFAULT_RUNS_DIR, JOBS_LOGS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

if str(TEMPLATE_DIR) not in sys.path:
    sys.path.insert(0, str(TEMPLATE_DIR))


def _legacy_slug(project_dir: str) -> str:
    name = Path(project_dir.strip()).expanduser().resolve().name
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._").lower()
    return slug[:32] or "default"


def _project_identity(project_dir):
    canonical = os.path.normcase(str(Path(project_dir.strip()).expanduser().resolve()))
    return hashlib.sha256(os.fsencode(canonical)).hexdigest()


def project_slug(project_dir: str) -> str:
    suffix = _project_identity(project_dir)[:20]
    return f"{_legacy_slug(project_dir)[:16]}-{suffix}"


def _within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_local_project_path(project_dir: str) -> Path:
    raw = str(project_dir or "").strip()
    if not raw:
        raise ValueError("请填写项目目录。")
    candidate = Path(raw).expanduser().resolve()
    if SERVER_MODE and (candidate == UPLOADS_DIR or not _within(candidate, UPLOADS_DIR)):
        raise ValueError("服务器模式下只能访问 DATA_DIR/uploads 内已上传的项目；请使用 ZIP 上传。")
    if not candidate.is_dir():
        raise ValueError(f"找不到项目目录：{candidate}")
    if candidate in {DATA_DIR, UPLOADS_DIR, WEB_ROOT, WORKSPACE_ROOT, WORKSPACE_ROOT.parent} or candidate == candidate.parent:
        raise ValueError("出于安全考虑，不能直接扫描磁盘根目录、上传根目录或平台数据目录。")
    return candidate


def resolve_runs_dir(runs_dir: str | None = None) -> Path:
    """解析或回退到受管实验目录；服务器模式下拒绝 DATA_DIR 之外路径。"""
    if runs_dir and str(runs_dir).strip():
        p = Path(str(runs_dir).strip()).expanduser().resolve()
        if SERVER_MODE and p != DATA_DIR and not _within(p, DATA_DIR):
            raise ValueError("服务器模式下 runs_dir 必须位于受控 DATA_DIR 内。")
        if p == DATA_DIR or not (p == DEFAULT_RUNS_DIR or _within(p, DEFAULT_RUNS_DIR) or not SERVER_MODE):
            if SERVER_MODE:
                raise ValueError("服务器模式下 runs_dir 只能位于受管实验目录内。")
        with _PROJECT_LOCK:
            ensure_workspace_active(p)
            p.mkdir(parents=True, exist_ok=True)
        return p
    subdirs = [
        d for d in DEFAULT_RUNS_DIR.iterdir()
        if not _archived(d)
        if d.is_dir() and d.name not in {"derived", "revision-drafts", "__pycache__"}
        and not (d / "run.json").is_file() and not (d / "attempts").is_dir()
    ]
    if subdirs:
        newest = max(subdirs, key=lambda d: d.stat().st_mtime)
        return newest
    return DEFAULT_RUNS_DIR


_PROJECT_LOCK = threading.RLock()
_history_locks = weakref.WeakValueDictionary()
_history_registry = threading.Lock()


def history_lock(directory):
    """Serialize short history operations with a staged deletion in this service.

    Acquire before the job manager or project lock. Never hold while running
    a submitted test. Idle workspaces must not accumulate in the registry.
    """
    key = Path(directory or DATA_DIR).resolve()
    with _history_registry:
        lock = _history_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _history_locks[key] = lock
        return lock


def _claim_project_store(root: Path, identity: str, *, create: bool, title="") -> bool:
    """A directory name is only a hint. Never claim nonempty history on that basis."""
    if _archived(root):
        return False
    marker = root / ".utt-project"
    for path in (root, marker):
        if path.resolve() != path or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("项目归属路径存在重定向，已停止写入。")
    if not root.exists():
        if not create:
            return True
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        return False
    if not marker.exists() and not any(root.iterdir()):
        if not create:
            return True
        try:
            with marker.open("x", encoding="ascii") as stream:
                stream.write(identity + "\n")
            if title:
                with (root / ".utt-title").open("x", encoding="utf-8") as stream:
                    stream.write(title[:48])
        except FileExistsError:
            pass
    if not marker.is_file() or marker.stat().st_size > 80 or marker.stat().st_nlink != 1:
        return False
    return marker.read_bytes().strip() == identity.encode("ascii")


def check_workspace_project(project_dir, directory, *, bind=False):
    """Check an explicit desktop destination. Only a validated submission may bind it."""
    if SERVER_MODE or not directory:
        return
    root = Path(str(directory).strip()).expanduser().absolute()
    if root == DEFAULT_RUNS_DIR:
        raise ValueError("请先新建或恢复一个实验空间。")
    if root.parent != DEFAULT_RUNS_DIR:
        return
    identity = _project_identity(project_dir)
    with _PROJECT_LOCK:
        ensure_workspace_active(root)
        if not _managed_store(root):
            raise ValueError("实验空间不存在或归属不明确，请新建或选择其他空间。")
        key = _store_identity(root)
        if key:
            if key != identity:
                raise ValueError("当前空间已绑定其他项目，请新建空间或选择该项目已有的空间。")
            return
        marker = root / ".utt-project"
        if os.path.lexists(marker) or _count_exps(root) or (root / "runs.jsonl").exists():
            raise ValueError("无法核实该空间的历史项目，请新建空间。")
        if bind:
            with marker.open("x", encoding="ascii") as fp:
                fp.write(identity + "\n")


def project_runs_dir(project_dir: str, explicit_runs_dir: str | None = None, *, create=True) -> Path:
    """Desktop selections are explicit. Keep the original fallback for other callers."""
    if explicit_runs_dir and not SERVER_MODE:
        selected = Path(str(explicit_runs_dir).strip()).expanduser().absolute()
        check_workspace_project(project_dir, selected)
        if selected.parent == DEFAULT_RUNS_DIR:
            return selected
    target = DEFAULT_RUNS_DIR / project_slug(project_dir)
    legacy = DEFAULT_RUNS_DIR / _legacy_slug(project_dir)
    if legacy.exists():
        warnings.warn("发现旧版同名实验目录，项目归属未核实。已隔离，未合并或迁移历史记录。",
                      RuntimeWarning, stacklevel=2)
    if explicit_runs_dir and str(explicit_runs_dir).strip():
        requested = Path(str(explicit_runs_dir).strip()).expanduser().absolute()
        if requested != DEFAULT_RUNS_DIR and requested.parent != DEFAULT_RUNS_DIR:
            # Keep explicitly chosen external locations for trusted local workflows.
            if not SERVER_MODE and not _within(requested, DEFAULT_RUNS_DIR):
                return resolve_runs_dir(str(requested))
    identity = _project_identity(project_dir)
    title = Path(project_dir.strip()).expanduser().resolve().name
    with _PROJECT_LOCK:
        if _claim_project_store(target, identity, create=create, title=title):
            return target
        warnings.warn("项目目录已占用且归属无法核实，保留原目录并改用隔离目录。",
                      RuntimeWarning, stacklevel=2)
        separate = DEFAULT_RUNS_DIR / ("project-" + identity[:24])
        if _claim_project_store(separate, identity, create=create, title=title):
            return separate
    raise ValueError("备用实验目录归属也无法核实，请先核对已有记录。")


def _store_text(path):
    if (path.resolve() != path or path.is_symlink() or not path.is_file()
            or path.stat().st_nlink != 1 or path.stat().st_size > 256):
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _store_identity(root):
    key = _store_text(root / ".utt-project")
    return key if re.fullmatch("[a-f0-9]{64}", key) else ""


def _managed_store(root):
    if (root.parent != DEFAULT_RUNS_DIR or root.resolve() != root or root.is_symlink()
            or not root.is_dir() or (root / "run.json").exists() or (root / "attempts").exists()):
        return False
    # The opaque marker stays stable, including when migrating a legacy space.
    marker = _store_text(root / ".utt-workspace")
    if re.fullmatch(r"space-[0-9a-f]{32}", marker):
        return marker == root.name or _store_text(root / ".utt-title") == root.name
    return bool(_store_identity(root))


def _archived(root):
    return os.path.lexists(root / ".utt-archived")


def ensure_workspace_active(directory):
    path = Path(directory).absolute()
    if path.is_relative_to(DEFAULT_RUNS_DIR) and path != DEFAULT_RUNS_DIR:
        root = DEFAULT_RUNS_DIR / path.relative_to(DEFAULT_RUNS_DIR).parts[0]
        if _archived(root):
            raise ValueError("该实验空间已移至回收站，请先恢复。")
        # A stale tab must not recreate an empty directory where the OS will
        # restore a workspace. Creation belongs to create_workspace / _claim_project_store.
        if not SERVER_MODE and not root.exists():
            raise ValueError("实验空间已移走，请刷新列表或先从系统回收站还原。")


def _create_store(root, title):
    if root.resolve() != root:
        raise ValueError("实验空间目录存在重定向。")
    try:
        root.mkdir()
    except FileExistsError:
        raise ValueError("空间目录名已被占用，请换一个名称。") from None
    with (root / ".utt-workspace").open("x", encoding="ascii") as fp:
        fp.write("space-" + uuid.uuid4().hex)
    with (root / ".utt-title").open("x", encoding="utf-8") as fp:
        fp.write(title)


def workspace_info(root):
    key = _store_identity(root)
    managed = _managed_store(root)
    title = _store_text(root / ".utt-title") if managed else ""
    if not title:
        title = root.name
        if key and title.endswith("-" + key[:20]):
            title = title[:-21]
    count = _count_exps(root)
    return {"label": f"{title} ({count} 条)", "path": str(root), "count": count,
            "project": root.name, "managed": managed, "project_key": key, "title": title}


def create_workspace(title):
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 48 or not title.isprintable():
        raise ValueError("空间名称请填写 1 到 48 个可见字符。")
    title = title.strip()
    # Use the same literal folder name on every supported system. Never
    # silently replace characters, merge folders, or accept a path here.
    if (title.startswith(".") or title.endswith(".") or re.search(r'[<>:"/\\|?*]', title)
            or re.fullmatch(r"con|prn|aux|nul|conin\$|conout\$|clock\$|(?:com|lpt)[0-9¹²³]",
                            title.partition(".")[0].rstrip(), re.IGNORECASE)
            or title.casefold() in {"derived", "revision-drafts", "__pycache__", "batches",
                                     "attempts", "run.json", "runs.jsonl", "project_test_runs"}
            or re.fullmatch(r"space-[0-9a-f]{32}", title, re.IGNORECASE)):
        raise ValueError('空间名称将用作文件夹名。请避开系统保留名、首尾的点和字符 < > : " / \\ | ? *。')
    root = DEFAULT_RUNS_DIR / title
    if root.parent != DEFAULT_RUNS_DIR or root.name != title:
        raise ValueError("请输入空间名称，不能填写路径。")
    with _PROJECT_LOCK:
        if any(d.get("title", "").casefold() == title.casefold()
               for d in discover_preset_runs_dirs() + archived_workspaces()):
            raise ValueError("已有同名实验空间，请切换、从回收站恢复或使用其他名称。")
        if os.path.lexists(root):
            raise ValueError("空间目录名已被占用，请换一个名称。")
        _create_store(root, title)
    return {"workspace": workspace_info(root)}


def _archive_version(root: Path) -> str:
    """Bind the trash row to this directory and this particular archive marker."""
    marker = root / ".utt-archived"
    if _store_text(marker) != root.name:
        return ""
    parts = [root.name]
    for path in (root, marker):
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & 0x400:
            return ""
        parts.extend([info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns])
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def archived_workspaces():
    with _PROJECT_LOCK:
        return [dict(workspace_info(d), archive_version=_archive_version(d))
                for d in DEFAULT_RUNS_DIR.iterdir() if _managed_store(d) and _archived(d)]


def recycle_workspace(directory, title, count, archive_version):
    """Only an unchanged, archived, directly managed store can leave the app."""
    with _PROJECT_LOCK:
        root = Path(directory)
        if (SERVER_MODE or not root.is_absolute() or str(root) != directory
                or root.parent != DEFAULT_RUNS_DIR or root.name in ("", ".", "..")
                or not _managed_store(root) or not _archived(root)
                or type(count) is not int or not archive_version
                or _archive_version(root) != archive_version):
            raise ValueError("空间已变化或归属不明确，请重新打开回收站核对。")
        current = workspace_info(root)
        if not current["managed"] or current["title"] != title or current["count"] != count:
            raise ValueError("空间名称或实验数量已变化，请重新打开回收站核对。")
        # Keep .utt-archived intact. Restoring from the OS returns the entire
        # directory to the in-app trash, never directly into the active list.
        try:
            system_trash.move(root)
        except (OSError, RuntimeError):
            if os.path.lexists(root):
                raise ValueError("无法移至系统回收站，空间仍保留在工作台回收站。请检查文件占用和系统回收站设置。") from None
            raise ValueError("无法确认移动结果，请先到系统回收站核对该文件夹。") from None
        return {"recycled": True, "folder": root.name}


def set_workspace_archived(directory, title, archived):
    root = Path(str(directory or ""))
    with _PROJECT_LOCK:
        if (not root.is_absolute() or root.name in (".", "..") or not _managed_store(root)
                or workspace_info(root)["title"] != title or _archived(root) == archived):
            raise ValueError("空间不存在、状态已变化或归属不明确，请刷新后重试。")
        marker = root / ".utt-archived"
        if archived:
            with marker.open("x", encoding="utf-8") as fp:
                fp.write(root.name)
        elif _store_text(marker) == root.name:
            marker.unlink()
        else:
            raise ValueError("回收站标记异常，无法恢复。")
    return {"workspace": workspace_info(root)}


def _count_exps(folder: Path) -> int:
    if not folder.is_dir():
        return 0
    return sum(
        1 for d in folder.iterdir()
        if d.is_dir() and d.name not in {"derived", "revision-drafts", "__pycache__"}
        and ((d / "run.json").is_file() or (d / "attempts").is_dir())
    )


def discover_preset_runs_dirs() -> list[dict]:
    """只枚举 v3.2 受管数据目录（绝不扫描旧平台 data/ 或科研目录）。"""
    with _PROJECT_LOCK:
        return _list_preset_runs_dirs()


def _list_preset_runs_dirs():
    presets: list[dict] = []
    if DEFAULT_RUNS_DIR.is_dir():
        proj_dirs = sorted(
            (
                d for d in DEFAULT_RUNS_DIR.iterdir()
                if d.is_dir() and d.name not in {"derived", "revision-drafts", "__pycache__"}
                and not (d / "run.json").is_file() and not (d / "attempts").is_dir()
            ),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        for d in proj_dirs:
            if d.resolve() == d and not d.is_symlink() and not getattr(d, "is_junction", lambda: False)() and not _archived(d):
                presets.append(workspace_info(d))
    if not presets:
        presets.append({"label": "默认实验空间 (0 条)" if SERVER_MODE else "请新建或恢复实验空间",
                        "placeholder": not SERVER_MODE, "path": str(DEFAULT_RUNS_DIR), "project": ""})
    return presets
