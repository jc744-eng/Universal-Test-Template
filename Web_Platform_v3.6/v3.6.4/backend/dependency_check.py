"""Bounded, read-only hints for the current environment. No imports or installs."""
import ast
from importlib.machinery import PathFinder
from itertools import islice
import json
from pathlib import Path
import re
import stat
import sys


def _plain(root: Path, path: Path) -> bool:
    # Reject junctions as well as symbolic links, including intermediate components.
    cur = root
    try:
        for part in path.relative_to(root).parts:
            if part in {"..", ".", ""}:
                return False
            cur = cur / part
            st = cur.lstat()
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 1024:
                return False
        return True
    except (ValueError, OSError):
        return False


def check(root: Path, analysis: dict) -> dict:
    issues, checked, incomplete = [], 0, bool(analysis.get("incomplete"))
    language = analysis["primary_language"]
    scope = "未检查该生态的依赖安装状态。"
    if language == "Python":
        scope = "检查当前 Python 环境中的顶层导入。未检查动态导入、可选依赖或版本约束。"
        sources = [root / f["path"] for f in analysis["files"] if f["language"] == "Python"]
        local = {p.stem for p in sources if p.parent in {root, root / "src"}}
        src_members = set()
        for path in sources:
            parts = path.relative_to(root).parts
            if parts[0] == "src":
                # The runner exposes both the project root and the src layout.
                if parts == ("src", "__init__.py"):
                    local.add("src")
                elif len(parts) >= 2:
                    src_members.add(parts[1] if len(parts) > 2 else path.stem)
                parts = parts[1:]
            if len(parts) > 1:
                local.add(parts[0])
        tests = []
        for rel in analysis["excluded"]["tests"]["paths"]:
            path = root / rel
            if not _plain(root, path):
                incomplete = True
                continue
            if path.is_dir():
                tests.extend(islice(path.glob("*.py"), 101))
            elif path.suffix == ".py":
                tests.append(path)
        candidates = list(dict.fromkeys(tests + sources))
        incomplete |= len(candidates) > 200 or len(tests) < analysis["excluded"]["tests"]["files"]
        seen = set()
        for path in candidates[:200]:
            try:
                if not _plain(root, path) or not path.is_file() or path.stat().st_size > 256_000:
                    incomplete = True
                    continue
                nodes = ast.parse(path.read_bytes()).body
            except (ValueError, OSError, SyntaxError, RecursionError, UnicodeError):
                incomplete = True
                continue
            checked += 1
            for node in nodes:
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    if node.module == "src" and all(a.name in src_members for a in node.names):
                        continue
                    names = [node.module]
                else:
                    continue
                for name in names:
                    key = name.partition(".")[0]
                    # A namespace package needs evidence of this member, not just a src/ folder.
                    if name.startswith("src.") and name.split(".", 2)[1] in src_members:
                        continue
                    if key in local or key in seen or key in getattr(sys, "stdlib_module_names", ()):
                        continue
                    seen.add(key)
                    if len(seen) > 512:
                        incomplete = True
                        break
                    if PathFinder.find_spec(key) is None:
                        issues.append(dict(name=key, file=path.relative_to(root).as_posix(),
                            action="核对本地模块路径和依赖清单，在隔离环境中安装清单指定的发行包，再复检。"))
    elif language in {"TypeScript", "JavaScript"} and _plain(root, root / "package.json"):
        scope = "仅检查根目录 node_modules 中的直接依赖。工作区、PnP 和版本约束需要另行核对。"
        try:
            manifest = root / "package.json"
            if manifest.stat().st_size > 512_000:
                raise ValueError()
            doc = json.loads(manifest.read_text(encoding="utf-8-sig"))
            if not isinstance(doc, dict):
                raise ValueError()
            names = set()
            for section in ("dependencies", "devDependencies"):
                if not isinstance(doc.get(section, {}), dict):
                    raise ValueError()
                names.update(doc.get(section, {}))
            checked = 1
            incomplete |= len(names) > 512
            for name in sorted(names)[:512]:
                if not re.fullmatch(r"(?:@[a-zA-Z0-9_-][\w.-]*/)?[a-zA-Z0-9_-][\w.-]*", name):
                    incomplete = True
                    continue
                dep = root / "node_modules" / name / "package.json"
                if not _plain(root, dep) or not dep.is_file():
                    issues.append(dict(name=name, file="package.json",
                        action="核对 package.json 和锁文件，在隔离副本中按项目包管理器安装依赖，禁用安装脚本。"))
        except (OSError, UnicodeError, ValueError, RecursionError):
            incomplete = True
    return dict(status="attention" if issues else "not_checked" if not checked else
                "partial" if incomplete else "no_issue_found", scope=scope, checked_files=checked,
                incomplete=incomplete, issues=issues[:30], issue_count=len(issues))
