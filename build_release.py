"""Package a reviewed source tree without changing it or traversing a user's working directories."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

if not sys.flags.isolated:
    raise SystemExit("请运行 python -I -B build_release.py")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_files import DIST, ROOT, WEB, checked_file, frontend_files, guide_files, verify_imports

BUNDLE = "UTT-v4.0.zip"
GENERATED = {"workspace.pyz", WEB + "deployment/engine.zip", WEB + "backend/deploy_hash.py", "deploy_sources.txt"}
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\..*)?|\.git|\.venv|local-only|runs|project_test_runs|jobs|data|research|"
    r"experiment|evidence|__pycache__|node_modules|aup-browser-profiles|_work|.*\.(?:key|pem|log|db|sqlite3?|pyc|har))($|/)"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sources():
    items = checked_file("deploy_sources.txt").read_text(encoding="utf-8").splitlines()
    if len(set(p.casefold() for p in items)) != len(items):
        raise ValueError("发布清单包含重复或大小写冲突的文件名")
    files = set()
    for name in items:
        path = PurePosixPath(name)
        if (not name or name != str(path) or path.is_absolute() or ".." in path.parts or "\\" in name
                or ":" in name or PRIVATE.search(name)):
            raise ValueError("发布清单包含私有目录或无效路径")
        if name in GENERATED or name.startswith(DIST):
            continue
        checked_file(name)
        files.add(name)
    verify_imports(files, GENERATED)
    if not guide_files().issubset(files):
        raise ValueError("说明书资源不在发布清单内")
    for name in files:
        if name.endswith(".ipynb"):
            cells = json.loads(checked_file(name).read_bytes())["cells"]
            if any(cell.get("outputs") or cell.get("execution_count") is not None for cell in cells):
                raise ValueError("请在干净的代码副本中清除 Notebook 输出，保留个人工作副本。")
    return sorted(files | frontend_files())


def stage(app):
    app.mkdir()
    names = sources()
    for name in names:
        dest = app / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checked_file(name), dest)
    manifest = "\n".join(sorted([*names, "workspace.pyz"])) + "\n"
    (app / "deploy_sources.txt").write_bytes(manifest.encode("utf-8"))
    for command in (["build_workspace.py"], ["freeze_deploy.py", "engine"], ["freeze_deploy.py", BUNDLE]):
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", *command], cwd=app, check=True)
    path = app.parent / BUNDLE
    with zipfile.ZipFile(path) as archive:
        members = archive.namelist()
        if (len(members) != len(set(members)) or set(members) != set(names) | GENERATED
                or archive.testzip() is not None):
            raise ValueError("发布文件与清单不符")
        lines = [digest(path.read_bytes()) + "  " + BUNDLE]
        for name in sorted(members):
            content = archive.read(name)
            if content != checked_file(name, app).read_bytes():
                raise ValueError("归档内容与构建结果不一致")
            lines.append(digest(content) + "  " + name)
    path.with_suffix(".sha256").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return path


def main():
    parser = argparse.ArgumentParser(description="从清单生成源码和预构建网页，不修改安装目录。", allow_abbrev=False)
    parser.add_argument("--output", type=Path, default=ROOT / "release", help="产物目录，已有同名文件不会被覆盖")
    opts = parser.parse_args()
    dest = opts.output.resolve()
    dest.mkdir(exist_ok=True, parents=True)
    archive = dest / BUNDLE
    if archive.exists() or archive.with_suffix(".sha256").exists():
        parser.error("输出目录已有同名文件，请为本次构建指定一个新目录。")
    with tempfile.TemporaryDirectory(prefix="utt-build-") as work:
        staged = stage(Path(work).resolve() / "app")
        for path in (staged, staged.with_suffix(".sha256")):
            with path.open("rb") as source, (dest / path.name).open("xb") as target:
                shutil.copyfileobj(source, target)
    print(f"已生成 {archive} 和逐文件 SHA-256 清单。公开前请人工复查收录文件。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"构建失败。{exc}") from None
