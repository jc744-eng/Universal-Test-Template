"""Local files shared by the installation check and the source distribution."""
import ast
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
WEB = "Web_Platform_v3.6/v3.6.4/"
CORE = "Baseline_Template_v3.6/v3.6.4/"
DIST = WEB + "frontend/dist/"


def checked_file(name, root=ROOT):
    path = root / name
    if (not path.is_relative_to(root) or ".." in path.parts or path.resolve() != path
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError(f"缺少文件或路径异常 {name}")
    return path


def frontend_files(root=ROOT):
    """Read all referenced assets, including lazy pages. Ignore unrelated files in dist."""
    manifest = "entrypoints.json"
    entries = json.loads(checked_file(DIST + manifest, root).read_bytes())
    if not isinstance(entries, dict):
        raise ValueError("无效的前端构建清单")
    assets = set()
    for item in entries.values():
        if not isinstance(item, dict) or not isinstance(item.get("file"), str):
            raise ValueError("前端构建清单缺少文件名")
        names = [item["file"], *item.get("css", []), *item.get("assets", [])]
        for name in names:
            if not re.fullmatch(r"assets/[A-Za-z0-9_.-]+\.(?:css|js|svg|woff2)", name):
                raise ValueError(f"不支持的前端资源 {name}")
            assets.add(name)
        for key in (*item.get("imports", []), *item.get("dynamicImports", [])):
            if key not in entries:
                raise ValueError(f"前端模块缺少依赖 {key}")
    pages = {"workspace.html", "index.html"}
    for name in pages:
        html = checked_file(DIST + name, root).read_text(encoding="utf-8")
        refs = set(re.findall(r'''(?:src|href)=["']\./(assets/[^"']+)["']''', html))
        if not refs.issubset(assets) or not entries.get(name, {}).get("isEntry") or entries[name]["file"] not in refs:
            raise ValueError(f"前端入口与构建清单不符 {name}")
    files = {DIST + name for name in assets | pages | {manifest, "frontend-dependencies.txt"}}
    for name in files:
        checked_file(name, root)
    return files


def guide_files(root=ROOT):
    source = "guide/index.html"
    html = checked_file(source, root).read_text(encoding="utf-8")
    files = {source, "guide/guide.js", "guide/guide.css"}
    for name in re.findall(r'''<img [^>]*src=["']([^"']+)["']''', html):
        if not re.fullmatch(r"\./images/[a-z0-9-]+\.png", name):
            raise ValueError("说明书引用了非本地图片")
        files.add("guide/" + name[2:])
    for name in files:
        checked_file(name, root)
    return files


def verify_imports(files, generated=(), root=ROOT):
    """Reject missing first-party imports without implicitly packaging unreviewed files."""
    roots = {"utt": CORE + "utt/", "backend": WEB + "backend/"}
    allowed = set(files) | set(generated)
    for name in sorted(files):
        if not name.endswith(".py"):
            continue
        tree = ast.parse(checked_file(name, root).read_bytes(), filename=name)
        owner = next((pkg for pkg, directory in roots.items() if name.startswith(directory)), None)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level <= 1:
                package = node.module or ""
                if node.level:
                    if not owner:
                        continue
                    package = owner + ("." + package if package else "")
                # Both local packages import sibling modules by name.
                modules = ([package + "." + item.name for item in node.names if item.name != "*"]
                           if package in roots else [package])
            else:
                continue
            for module in modules:
                pkg, _, child = module.partition(".")
                if pkg not in roots:
                    continue
                rel = roots[pkg] + (child.replace(".", "/") or "__init__")
                if rel + ".py" not in allowed and rel + "/__init__.py" not in allowed:
                    raise ValueError(f"发布清单缺少模块 {module}，引用位置 {name}:{node.lineno}。请审核后更新 deploy_sources.txt。")
