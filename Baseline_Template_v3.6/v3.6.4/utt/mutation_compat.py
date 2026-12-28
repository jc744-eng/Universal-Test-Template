"""v3.3.7 P2-01: isolated mutmut layout adapter.

mutmut 3.10 strips a leading ``src.`` prefix when it derives mutant keys
(``mutmut.utils.format_utils.get_mutant_name``).  When the user project has a
literal top-level package named ``src`` (``src/__init__.py`` or namespace
package) and imports it as ``src.*``, the mutant key loses ``src.`` while the
runtime module is still ``src.calculator``; the trampoline then hits
``record_trampoline_hit``'s explicit assertion and the whole mutation stage
fails.

To keep user sources/tests untouched and keep the installed mutmut unmodified,
the adapter works only inside the disposable execution copy:

1. Detect the conflict from actual absolute imports of top-level ``src``.
2. Rename the execution copy's ``src`` directory to a collision-free alias.
3. Rewrite only import statement module names in execution-copy ``.py`` files
   (tokenisation based, never strings/comments/relative imports).
4. Rewrite existing mutmut config path values (``pyproject.toml``
   ``[tool.mutmut]`` / ``setup.cfg`` ``[mutmut]``) and let the caller write the
   legacy-driven config with the adapted paths.
5. After mutmut runs, preserve raw results, map alias module prefixes back to
   ``src`` in the canonical results file, and keep an explicit adapter record
   for traceability.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import keyword
import os
import posixpath
import re
import shutil
import stat
import tokenize
from configparser import ConfigParser
from pathlib import Path
from typing import Any

BASELINE_COMMAND = ("{python}", "-m", "pytest", "-q")
ADAPTER_ROOT_NAME = ".utt-mutmut-adapter.json"
ADAPTER_RELATIVE = "mutants/utt-mutation-adapter.json"
RAW_RESULTS_RELATIVE = "mutants/mutmut-results.raw.txt"
CANONICAL_RESULTS_RELATIVE = "mutants/mutmut-results.txt"
SCHEMA = "utt-mutation-adapter-1"

_WALK_SKIP_DIRS = {
    "mutants", ".git", "__pycache__", ".pytest_cache", ".venv", "venv", "env",
    "node_modules", "reports", "htmlcov", ".mypy_cache", ".ruff_cache", ".tox",
    ".nox", "build", "dist", ".eggs", "site-packages",
}
_CONFIG_PATH_KEYS = (
    "source_paths", "paths_to_mutate", "only_mutate", "also_copy",
    "do_not_mutate", "tests_dir",
)


def _posix_rel(value: Any) -> str:
    text = str(value).replace("\\", "/")
    text = posixpath.normpath(text)
    return "" if text == "." else text.lstrip("/")


def _iter_python_files(root: Path):
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(
            name for name in dirs
            if name not in _WALK_SKIP_DIRS and not name.endswith(".egg-info")
            and not name.startswith(".utt-mutmut-"))
        for name in sorted(files):
            if name.endswith(".py"):
                yield Path(base) / name


def _read_text_detect(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    return raw.decode(encoding), encoding


def imported_top_level_modules(text: str) -> set[str]:
    """Return absolute top-level modules imported by a Python source text."""
    found: set[str] = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError):
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    found.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if getattr(node, "level", 0) == 0 and node.module:
                found.add(node.module.split(".", 1)[0])
    return found


def _snippet_at(text: str, lineno: int) -> str:
    lines = text.splitlines()
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()[:240]
    return ""


def _dotted_chain(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _find_unsupported_structures(text: str) -> list[dict[str, Any]]:
    """Find dynamic import / runtime module-name mutation constructs that
    cannot be safely rewritten by a static AST import adaptation."""
    issues: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError):
        return issues

    def add(kind: str, node: ast.AST, detail: str) -> None:
        issues.append({
            "kind": kind,
            "line": getattr(node, "lineno", None),
            "col": getattr(node, "col_offset", None),
            "detail": detail,
            "snippet": _snippet_at(text, int(getattr(node, "lineno", 0) or 0)),
        })

    def check_target(target: ast.AST, node: ast.AST) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                check_target(element, node)
            return
        if isinstance(target, ast.Subscript):
            chain = _dotted_chain(target.value)
            if chain == "sys.modules" or chain.endswith(".sys.modules"):
                add("runtime_sys_modules_write", node,
                    f"运行时直接修改模块注册表 {chain}[...]，无法保证重命名后的模块身份一致")
            return
        if isinstance(target, ast.Attribute) and target.attr == "__name__":
            add("runtime_module_name_write", node,
                "运行时修改 __name__ 属性，无法保证适配后模块名称绑定与 mutmut 映射一致")
            return
        if isinstance(target, ast.Name) and target.id == "__name__":
            add("runtime_module_name_write", node,
                "运行时修改模块 __name__，无法保证适配后模块名称绑定与 mutmut 映射一致")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name in {"__import__", "import_module"}:
                arg = node.args[0] if node.args else None
                if arg is None:
                    for keyword_arg in node.keywords:
                        if keyword_arg.arg in {"name", "module"}:
                            arg = keyword_arg.value
                            break
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value == "src" or arg.value.startswith("src."):
                        add("dynamic_import_src", node,
                            f"动态导入直接引用顶层 src 模块（{arg.value!r}）；静态适配无法重写运行时字符串")
                else:
                    add("dynamic_import_unknown", node,
                        "动态导入参数不是可静态确认的字符串，无法确认其不会引用顶层 src")
            elif name in {"exec", "eval"}:
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    code = node.args[0].value
                    if (re.search(r"\bfrom\s+src(?:\b|[.,])", code)
                            or re.search(r"\bimport\s+src(?:\b|[.,])", code)
                            or ("sys.modules" in code and "src" in code)):
                        add("dynamic_code_import_src", node,
                            "exec/eval 字符串中动态导入或改写 src 模块，静态适配无法安全重写")
                elif node.args:
                    add("dynamic_code_unknown", node,
                        "exec/eval 参数不是常量字符串，无法静态审查是否动态导入或改写 src 模块")
            elif name == "setattr" and len(node.args) >= 2:
                attr = node.args[1].value if isinstance(node.args[1], ast.Constant) else None
                if attr == "__name__" or (isinstance(node.args[0], ast.Name)
                                          and node.args[0].id == "sys"):
                    add("runtime_module_name_write", node,
                        "setattr 运行时修改模块名称，无法保证适配后绑定语义一致")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                check_target(target, node)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            check_target(node.target, node)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                check_target(target, node)
    return issues


def analyze_layout(project: Path, focus: list[str]) -> dict[str, Any]:
    """Classify whether this project hits mutmut's literal ``src`` conflict."""
    project = Path(project)
    normalized_focus = [_posix_rel(path) for path in focus if str(path).strip()]
    top_levels = {path.split("/", 1)[0] for path in normalized_focus if "/" in path}
    under_src = "src" in top_levels
    src_dir = project / "src"
    importers: list[str] = []
    unsupported: list[dict[str, Any]] = []
    dynamic_files: list[str] = []
    if under_src and src_dir.is_dir():
        for path in _iter_python_files(project):
            try:
                text, _encoding = _read_text_detect(path)
            except (OSError, UnicodeError, SyntaxError):
                continue
            rel = path.relative_to(project).as_posix()
            if "src" in imported_top_level_modules(text):
                importers.append(rel)
            issues = _find_unsupported_structures(text)
            if issues:
                for issue in issues:
                    unsupported.append({"file": rel, **issue})
                    if issue["kind"] in {
                        "dynamic_import_src", "dynamic_import_unknown",
                        "dynamic_code_import_src", "dynamic_code_unknown",
                        "runtime_module_name_write", "runtime_sys_modules_write",
                    }:
                        dynamic_files.append(rel)
    dynamic_src = any(item["kind"] in {"dynamic_import_src", "dynamic_code_import_src"}
                      for item in unsupported)
    conflict = bool(under_src and src_dir.is_dir() and (importers or dynamic_src))
    unsupported_reason = ""
    if conflict and unsupported:
        kinds = sorted({item["kind"] for item in unsupported})
        files = sorted({item["file"] for item in unsupported})
        unsupported_reason = (
            "检测到无法安全静态适配的动态导入/运行时模块名修改结构（"
            + ", ".join(kinds) + "）：" + ", ".join(files[:8])
            + "；为避免静默执行失真变异测试，拒绝适配并停止变异执行。"
        )
    reason = unsupported_reason or (
        "绝对导入以顶层模块 src 引用（mutmut 会剥离 src. 前缀，与运行时模块名不一致）"
        if conflict else
        "无需适配：未检测到顶层 src 绝对导入冲突"
    )
    return {
        "schema": SCHEMA,
        "conflict": conflict,
        "top_levels": sorted(top_levels),
        "src_importing_files": importers[:80],
        "src_importing_file_count": len(importers),
        "src_is_package": (src_dir / "__init__.py").is_file() if src_dir.is_dir() else False,
        "src_is_dir": src_dir.is_dir(),
        "focus_files": normalized_focus,
        "dynamic_import_files": sorted(set(dynamic_files))[:80],
        "unsupported_structures": unsupported[:80],
        "unsupported_structure_count": len(unsupported),
        "unsupported_reason": unsupported_reason,
        "reason": reason,
    }


def _project_identifiers(project: Path) -> set[str]:
    """Collect identifier tokens in project Python sources to avoid keyword/scope collisions."""
    names: set[str] = set()
    for path in _iter_python_files(project):
        try:
            text, _encoding = _read_text_detect(path)
        except (OSError, UnicodeError, SyntaxError):
            continue
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.NAME:
                    names.add(tok.string)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, TypeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    names.add(node.id)
                elif isinstance(node, ast.arg):
                    names.add(node.arg)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(node.name)
    return names


def choose_alias(project: Path, preferred: str = "utt_mut_src") -> str:
    """Choose a collision-free top-level alias against existing files/packages and identifiers."""
    project = Path(project)
    existing: set[str] = set()
    for entry in project.iterdir():
        existing.add(entry.name.lower())
        existing.add(entry.stem.lower())
    existing.update(name.lower() for name in _project_identifiers(project))
    candidate = preferred
    suffix = 1
    while (candidate.lower() == "src" or keyword.iskeyword(candidate)
           or candidate.lower() in existing or candidate.startswith("__")):
        suffix += 1
        candidate = f"{preferred}_{suffix}"
    return candidate


def _is_src_module(name: str) -> bool:
    return bool(name) and (name == "src" or name.startswith("src."))


def _map_module(name: str, alias: str) -> str:
    if name == "src":
        return alias
    if name.startswith("src."):
        return alias + name[len("src"):]
    return name


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _ast_pos_index(text: str, starts: list[int], lineno: int, col_bytes: int) -> int:
    line_start = starts[lineno - 1]
    line_end = starts[lineno] if lineno < len(starts) else len(text)
    line = text[line_start:line_end]
    raw = line.encode("utf-8")
    prefix = raw[:col_bytes].decode("utf-8", errors="ignore")
    return line_start + len(prefix)


def _from_module_span(segment: str) -> tuple[int, int] | None:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(segment).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    lines = segment.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))

    def offset(pos: tuple[int, int]) -> int:
        row, col = pos
        return starts[row - 1] + col

    seen_from = False
    start = end = None
    for tok in tokens:
        ttype, tstr, tok_start, tok_end, _line = tok
        if ttype in (tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT,
                     tokenize.INDENT, tokenize.DEDENT):
            continue
        if not seen_from:
            if ttype == tokenize.NAME and tstr == "from":
                seen_from = True
            continue
        if start is None:
            if ttype == tokenize.NAME:
                start = tok_start
                end = tok_end
                continue
            return None
        if ttype == tokenize.NAME and tstr == "import":
            break
        if ttype == tokenize.NAME or (ttype == tokenize.OP and tstr == "."):
            end = tok_end
            continue
    if start is None or end is None:
        return None
    return offset(start), offset(end)


def _preserve_newlines(replacement: str, newlines: int, newline_text: str) -> str:
    if newlines <= 0:
        return replacement
    parts = replacement.split("; ")
    out = parts[0]
    remaining = newlines
    for part in parts[1:]:
        if remaining > 0:
            out += "; \\" + newline_text + part
            remaining -= 1
        else:
            out += "; " + part
    while remaining > 0:
        if "import " in out:
            out = out.replace("import ", "import \\" + newline_text, 1)
        else:
            out += " \\" + newline_text
        remaining -= 1
    return out


def _render_import_statement(node: ast.Import, alias: str) -> tuple[str, int]:
    pieces: list[str] = []
    count = 0
    for item in node.names:
        name = item.name
        asname = item.asname
        if _is_src_module(name):
            mapped = _map_module(name, alias)
            count += 1
            if asname is not None:
                # import src.calculator as calc: bind only calc to the submodule.
                pieces.append(f"import {mapped} as {asname}")
            else:
                # Bare import src / import src.calculator binds the *top-level*
                # package name (src).  Import under the collision-free alias,
                # bind the original name to that package, then remove only the
                # temporary alias binding from this scope.
                pieces.append(f"import {mapped}")
                pieces.append(f"src = {alias}")
                pieces.append(f"del {alias}")
        else:
            pieces.append(f"import {name}" + (f" as {asname}" if asname else ""))
    return "; ".join(pieces), count


def _rewrite_imports_in_text(text: str, alias: str) -> tuple[str, int]:
    """AST/tokenize-aware rewrite of absolute top-level ``src`` imports.

    Binding semantics preserved:
    * ``import src``                         -> alias imported as ``src``
    * ``import src.calculator``              -> mapped submodule imported; ``src`` binds top package
    * ``import src.calculator as calc``      -> ``calc`` binds the mapped submodule
    * ``from src.calculator import add``     -> mapped module, imported names untouched
    All other imports, relative imports, names, attributes, strings, comments
    and docstrings remain byte-for-byte unchanged except replaced module names.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError):
        raise
    starts = _line_starts(text)
    replacements: list[tuple[int, int, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if getattr(node, "level", 0) or not node.module or not _is_src_module(node.module):
                continue
            start = _ast_pos_index(text, starts, node.lineno, node.col_offset)
            end = _ast_pos_index(text, starts, node.end_lineno, node.end_col_offset)
            segment = text[start:end]
            span = _from_module_span(segment)
            if span is None:
                continue
            mapped = _map_module(node.module, alias)
            replacements.append((start + span[0], start + span[1], mapped, 1))
        elif isinstance(node, ast.Import):
            if not any(_is_src_module(item.name) for item in node.names):
                continue
            start = _ast_pos_index(text, starts, node.lineno, node.col_offset)
            end = _ast_pos_index(text, starts, node.end_lineno, node.end_col_offset)
            original = text[start:end]
            newline_text = "\r\n" if "\r\n" in original else "\n"
            new_text, count = _render_import_statement(node, alias)
            if not count:
                continue
            new_text = _preserve_newlines(new_text, original.count("\n"), newline_text)
            replacements.append((start, end, new_text, count))
    if not replacements:
        return text, 0
    replacements.sort(key=lambda item: item[0], reverse=True)
    out = text
    previous_start = len(text) + 1
    total = 0
    for start, end, new_text, count in replacements:
        if end > previous_start:
            raise ValueError("overlapping import rewrite ranges")
        out = out[:start] + new_text + out[end:]
        previous_start = start
        total += count
    ast.parse(out)
    return out, total


def _rewrite_pyproject_mutmut(path: Path, alias: str) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    in_section = False
    replacements = 0
    header = re.compile(r"^\s*\[\s*tool\.mutmut\s*\]\s*(?:#.*)?$")
    any_header = re.compile(r"^\s*\[")
    string_re = re.compile(r"(?P<q>[\"'])(?P<path>src(?:/[^\"']*)?)(?P=q)")

    def repl(match: re.Match[str]) -> str:
        nonlocal replacements
        original = match.group("path")
        mapped = alias if original == "src" else alias + original[len("src"):]
        replacements += 1
        return f"{match.group('q')}{mapped}{match.group('q')}"

    for index, line in enumerate(lines):
        if header.match(line.rstrip("\r\n")):
            in_section = True
            continue
        if in_section:
            if any_header.match(line):
                break
            new_line = string_re.sub(repl, line)
            lines[index] = new_line
    if replacements:
        path.write_text("".join(lines), encoding="utf-8")
    return {"file": "pyproject.toml", "section": "[tool.mutmut]", "replacements": replacements}


def _rewrite_setup_cfg_mutmut(project: Path, alias: str) -> dict[str, Any]:
    path = project / "setup.cfg"
    if not path.is_file():
        return {"file": "setup.cfg", "replacements": 0}
    config = ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8")
    if not config.has_section("mutmut"):
        return {"file": "setup.cfg", "replacements": 0}
    section = config["mutmut"]
    replacements = 0
    for key in _CONFIG_PATH_KEYS:
        if not section.get(key):
            continue
        old_lines = [part.strip() for part in section.get(key).splitlines() if part.strip()]
        new_lines = []
        for item in old_lines:
            if item == "src":
                item = alias
                replacements += 1
            elif item.startswith("src/"):
                item = alias + item[len("src"):]
                replacements += 1
            new_lines.append(item)
        if new_lines != old_lines:
            section[key] = "\n".join(new_lines)
    if replacements:
        with path.open("w", encoding="utf-8") as stream:
            config.write(stream)
    return {"file": "setup.cfg", "section": "[mutmut]", "replacements": replacements}


def _file_hashes(root: Path, relative_paths: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for rel in relative_paths:
        path = root / rel
        if path.is_file():
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def adapt_project(project: Path, focus: list[str]) -> dict[str, Any]:
    """Adapt an execution copy in place when it has the literal src conflict.

    Returns the adapter record.  When no conflict is detected nothing is
    modified and ``status`` is ``not_needed``.
    """
    project = Path(project)
    layout = analyze_layout(project, focus)
    if not layout["conflict"]:
        return {"schema": SCHEMA, "status": "not_needed", "layout": layout}
    if layout.get("unsupported_structures"):
        reason = layout.get("unsupported_reason") or "存在无法安全静态适配的动态导入/运行时模块修改结构"
        record: dict[str, Any] = {
            "schema": SCHEMA,
            "status": "unsupported",
            "tool": "mutmut",
            "layout": layout,
            "reason": reason,
            "unsupported_structures": layout.get("unsupported_structures") or [],
            "rewriter": "ast-import-bindings-v337",
            "originals_modified": False,
            "baseline_pytest_required": False,
            "mutation_skipped": True,
        }
        (project / ADAPTER_ROOT_NAME).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        mutants_dir = project / "mutants"
        mutants_dir.mkdir(exist_ok=True)
        (project / ADAPTER_RELATIVE).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record

    src_dir = project / "src"
    alias = choose_alias(project)
    focus_original = list(layout["focus_files"])
    all_py = list(_iter_python_files(project))
    original_hashes = _file_hashes(project, [path.relative_to(project).as_posix() for path in all_py])
    original_focus = [path for path in focus_original if path.startswith("src/")]

    # Move first; then all .py files (including moved sources) are rewritten.
    src_dir.rename(project / alias)
    all_py_after = list(_iter_python_files(project))
    rewritten_files: list[str] = []
    rewritten_counts: dict[str, int] = {}
    skipped_files: list[dict[str, str]] = []
    for path in all_py_after:
        try:
            text, encoding = _read_text_detect(path)
        except (OSError, UnicodeError, SyntaxError) as exc:
            skipped_files.append({"file": path.relative_to(project).as_posix(),
                                  "reason": f"{type(exc).__name__}: {exc}"})
            continue
        try:
            new_text, count = _rewrite_imports_in_text(text, alias)
        except (SyntaxError, ValueError) as exc:
            skipped_files.append({"file": path.relative_to(project).as_posix(),
                                  "reason": f"import rewrite skipped: {type(exc).__name__}: {exc}"})
            continue
        if count:
            path.write_bytes(new_text.encode(encoding))
            rel = path.relative_to(project).as_posix()
            rewritten_files.append(rel)
            rewritten_counts[rel] = count

    config_changes = []
    pyproject = project / "pyproject.toml"
    if pyproject.is_file():
        try:
            change = _rewrite_pyproject_mutmut(pyproject, alias)
            if change.get("replacements"):
                config_changes.append(change)
        except (OSError, UnicodeError) as exc:
            skipped_files.append({"file": "pyproject.toml", "reason": f"{type(exc).__name__}: {exc}"})
    try:
        change = _rewrite_setup_cfg_mutmut(project, alias)
        if change.get("replacements"):
            config_changes.append(change)
    except Exception as exc:  # configparser errors must be visible, not hidden
        skipped_files.append({"file": "setup.cfg", "reason": f"{type(exc).__name__}: {exc}"})

    focus_adapted = [
        (alias + path[len("src"):]) if path == "src" or path.startswith("src/") else path
        for path in focus_original
    ]
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "status": "adapted",
        "tool": "mutmut",
        "layout": layout,
        "alias": alias,
        "original_root": "src",
        "adapted_root": alias,
        "focus_original": focus_original,
        "focus_adapted": focus_adapted,
        "source_mapping": {
            "module_prefix": {"from": alias, "to": "src"},
            "files_original_to_adapted": {
                path: (alias + path[len("src"):]) for path in original_focus
            },
            "files_adapted_to_original": {
                (alias + path[len("src"):]): path for path in original_focus
            },
        },
        "original_file_sha256": original_hashes,
        "rewriter": "ast-import-bindings-v337",
        "binding_semantics": "bare dotted import binds original top-level name to isolated alias package; explicit aliases and from-import names unchanged",
        "rewritten_files": rewritten_files,
        "rewritten_counts": rewritten_counts,
        "skipped_files": skipped_files,
        "config_changes": config_changes,
        "raw_results": RAW_RESULTS_RELATIVE,
        "canonical_results": CANONICAL_RESULTS_RELATIVE,
        "baseline_pytest_required": True,
        "originals_modified": False,
    }
    (project / ADAPTER_ROOT_NAME).write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def _index_input(root: Path, name: str, budget: int) -> bytes:
    """Read only a bounded regular file below the private execution tree."""
    rel = Path(name)
    if not rel.parts or rel.anchor or ".." in rel.parts or ":" in name:
        raise ValueError("invalid mutation metadata path")
    path = root
    for part in rel.parts:
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("linked mutation metadata")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > budget:
        raise ValueError("invalid mutation metadata")
    with path.open("rb") as stream:
        data = stream.read(budget + 1)
    if len(data) > budget:
        raise ValueError("oversized mutation metadata")
    return data


def line_index(project: Path, output: Path, focus, adapter=None) -> dict:
    """Preserve mutmut's original source line numbers, never its generated Python or raw metadata."""
    try:
        raw = _index_input(output, "reports/" + CANONICAL_RESULTS_RELATIVE, 4 << 20)
    except (OSError, ValueError):
        return {}
    keys = {line.rpartition(":")[0].strip() for line in raw.decode("utf8", "replace").splitlines() if ":" in line}
    alias = adapter.get("alias") if isinstance(adapter, dict) and adapter.get("status") == "adapted" else None
    files = {}
    remaining = 32 << 20
    for name in focus or ():
        if not isinstance(name, str) or not name.endswith(".py") or remaining <= 0:
            continue
        adapted = name
        if name.startswith("src/") and isinstance(alias, str) and alias.isidentifier():
            adapted = alias + name[3:]
        try:
            metadata = _index_input(project, "mutants/" + adapted + ".meta", min(remaining, 8 << 20))
            remaining -= len(metadata)
            data = json.loads(metadata)
            spans = data.get("source_span_by_key") if isinstance(data, dict) else None
            if not isinstance(spans, dict):
                continue
            original = _index_input(project, name, min(remaining, 8 << 20))
            remaining -= len(original)
        except (OSError, ValueError, RecursionError):
            continue
        lines = {}
        for key, span in spans.items():
            if adapted != name and key.startswith(alias + "."):
                key = "src" + key[len(alias):]
            if (key in keys and isinstance(span, list) and len(span) == 4
                    and all(type(n) is int and n >= 0 for n in span) and 0 < span[0] <= span[2]):
                lines[key] = span[0]
        if lines:
            files[name] = {"sha256": hashlib.sha256(original).hexdigest(), "lines": lines}
    if not files:
        return {}
    return {"results_sha256": hashlib.sha256(raw).hexdigest(), "files": files}


def verified_lines(attempt: Path, project: Path, report: str, sources: dict) -> dict:
    """An old or incomplete attempt still reports counts, with no guessed source locations."""
    path = Path(report)
    if path.parts[1:] != ("reports", "mutants", "mutmut-results.txt"):
        return {}
    try:
        manifest = json.loads(_index_input(attempt, path.parts[0] + "/report_manifest.json", 12 << 20))
        index = manifest.get("mutmut_lines", {})
        if not index or index.get("results_sha256") != hashlib.sha256(_index_input(attempt, report, 4 << 20)).hexdigest():
            return {}
        files = index.get("files")
    except (OSError, ValueError, AttributeError, RecursionError):
        return {}
    if not isinstance(files, dict):
        return {}
    verified = {}
    for name, source in sources.items():
        record = files.get(name)
        if not isinstance(record, dict) or not isinstance(record.get("lines"), dict):
            continue
        try:
            if record.get("sha256") != hashlib.sha256(_index_input(project, name, 8 << 20)).hexdigest():
                continue
        except (OSError, ValueError):
            continue
        verified[name] = {key: line for key, line in record["lines"].items()
                          if type(line) is int and 0 < line <= len(source)}
    return verified


def _map_result_lines(raw_text: str, alias: str) -> tuple[str, int, int]:
    mapped = 0
    unmapped = 0
    output_lines = []
    prefix = alias + "."
    for line in raw_text.splitlines():
        mutant, sep, status = line.rpartition(":")
        if not sep:
            output_lines.append(line)
            continue
        stripped = mutant.strip()
        leading = mutant[:len(mutant) - len(mutant.lstrip())]
        if stripped.startswith(prefix):
            new_mutant = prefix and ("src." + stripped[len(prefix):])
            output_lines.append(f"{leading}{new_mutant}:{status}")
            mapped += 1
        else:
            output_lines.append(line)
            if stripped:
                unmapped += 1
    new_text = "\n".join(output_lines) + ("\n" if raw_text.endswith(("\n", "\r\n")) or raw_text else "")
    return new_text, mapped, unmapped


def _map_stats(data: dict[str, Any], alias: str) -> dict[str, Any]:
    raw = data.get("raw")
    if isinstance(raw, dict):
        mapped_raw = {}
        mapped_count = 0
        for key, value in raw.items():
            if isinstance(key, str) and (key == alias or key.startswith(alias + ".")):
                new_key = "src" + key[len(alias):]
                mapped_raw[new_key] = value
                mapped_count += 1
            else:
                mapped_raw[key] = value
        data["raw"] = mapped_raw
        data["mapped_stats_keys"] = mapped_count


def finalize_mutmut_run(project: Path) -> dict[str, Any] | None:
    """Post-process an adapted mutmut run inside its execution copy.

    Copies raw results, rewrites alias module prefixes in the canonical
    results, and writes the adapter record into ``mutants/``.  Any error is
    recorded as ``finalize_failed`` rather than fabricating success.
    """
    project = Path(project)
    record_path = project / ADAPTER_ROOT_NAME
    if not record_path.is_file():
        return None
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("status") != "adapted":
            return record if isinstance(record, dict) else None
        alias = str(record.get("alias") or "")
        mutants = project / "mutants"
        canonical = project / CANONICAL_RESULTS_RELATIVE
        raw_target = project / RAW_RESULTS_RELATIVE
        summary: dict[str, Any] = {
            "schema": SCHEMA,
            "status": "adapted",
            "tool": "mutmut",
            "layout": record.get("layout"),
            "alias": alias,
            "original_root": "src",
            "adapted_root": alias,
            "source_mapping": record.get("source_mapping"),
            "focus_original": record.get("focus_original"),
            "focus_adapted": record.get("focus_adapted"),
            "rewritten_files": record.get("rewritten_files"),
            "rewritten_counts": record.get("rewritten_counts"),
            "config_changes": record.get("config_changes"),
            "originals_modified": False,
            "raw_results": RAW_RESULTS_RELATIVE,
            "canonical_results": CANONICAL_RESULTS_RELATIVE,
        }
        if canonical.is_file():
            raw_text = canonical.read_text(encoding="utf-8", errors="replace")
            mutants.mkdir(exist_ok=True)
            raw_target.write_text(raw_text, encoding="utf-8")
            mapped_text, mapped_count, unmapped_count = (
                _map_result_lines(raw_text, alias) if alias else (raw_text, 0, 0))
            canonical.write_text(mapped_text, encoding="utf-8")
            summary.update({
                "results_state": "present",
                "mapped_result_lines": mapped_count,
                "unmapped_result_lines": unmapped_count,
                "raw_sha256": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
                "canonical_sha256": hashlib.sha256(mapped_text.encode("utf-8")).hexdigest(),
            })
        else:
            summary.update({"results_state": "missing",
                            "reason": "mutmut 未生成 mutmut-results.txt；不伪造结果"})
        stats = mutants / "mutmut-cicd-stats.json"
        if stats.is_file():
            try:
                stats_data = json.loads(stats.read_text(encoding="utf-8"))
                if isinstance(stats_data, dict):
                    _map_stats(stats_data, alias)
                    # mutmut's own stats file is kept as raw; adapter view is recorded
                    # in the adapter JSON (raw per-mutant stats key mapping).
                    summary["stats_raw_keys_mapped"] = stats_data.pop("mapped_stats_keys", 0)
                    summary["raw_stats"] = stats_data.get("raw") if isinstance(
                        stats_data.get("raw"), dict) else None
            except (OSError, ValueError) as exc:
                summary["stats_read_error"] = f"{type(exc).__name__}: {exc}"
        mutants.mkdir(exist_ok=True)
        out_path = project / ADAPTER_RELATIVE
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary
    except Exception as exc:  # never fake success; record the failure explicitly
        failure = {
            "schema": SCHEMA, "status": "finalize_failed",
            "reason": f"{type(exc).__name__}: {exc}",
            "results_state": "unknown",
        }
        try:
            (project / ADAPTER_ROOT_NAME).write_text(
                json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return failure


def copy_adapter_evidence(project: Path, phase: Path) -> list[str]:
    """Copy adapter diagnostics into the phase folder without adding artifacts."""
    copied: list[str] = []
    for relative in (ADAPTER_RELATIVE, RAW_RESULTS_RELATIVE):
        source = Path(project) / relative
        if not source.is_file():
            continue
        destination = Path(phase) / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(source, destination)
            copied.append(relative)
        except OSError:
            continue
    return copied


def read_adapter_record(project: Path) -> dict[str, Any] | None:
    """Read root or mutants adapter record (diagnostic only, never raises)."""
    project = Path(project)
    for relative in (ADAPTER_ROOT_NAME, ADAPTER_RELATIVE):
        path = project / relative
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                return data
    return None


def stage_adapter_info(project: Path, phase: Path, exit_code: int | None, *,
                       step_results=()) -> dict[str, Any] | None:
    """Summarize adapter status/gate for stage result and website diagnostics."""
    root_record = None
    root_path = Path(project) / ADAPTER_ROOT_NAME
    if root_path.is_file():
        try:
            loaded = json.loads(root_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                root_record = loaded
        except (OSError, ValueError):
            root_record = None
    summary_record = None
    summary_path = Path(phase) / ADAPTER_RELATIVE
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary_record = loaded
        except (OSError, ValueError):
            summary_record = None
    record = summary_record or root_record
    if not record:
        return None
    status = record.get("status")
    info: dict[str, Any] = {
        "status": status,
        "alias": record.get("alias"),
        "schema": record.get("schema"),
        "rewriter": record.get("rewriter"),
        "originals_modified": record.get("originals_modified"),
        "reason": record.get("reason") or "",
    }
    if status == "unsupported":
        info.update({
            "reason": record.get("reason") or "动态导入或运行时模块名修改无法安全适配，已停止变异执行。",
            "unsupported_structures": record.get("unsupported_structures") or [],
            "mutation_skipped": True,
            "diagnosis": "变异适配不受支持",
            "diagnostic_code": "mutation_adapter_unsupported",
        })
        return info
    if status == "adapted":
        root = Path(project)
        canonical = Path(phase) / "reports" / "mutants" / "mutmut-results.txt"
        raw = Path(phase) / "reports" / "mutants" / "mutmut-results.raw.txt"
        if not canonical.is_file():
            canonical = root / CANONICAL_RESULTS_RELATIVE
        if not raw.is_file():
            raw = root / RAW_RESULTS_RELATIVE
        mutmut_executed = canonical.is_file() or raw.is_file()
        # An aggregate exit code belongs to the last step, not necessarily pytest.
        gate = step_results[0] if step_results and step_results[0].get("role") == "baseline" else {}
        gate_code = gate.get("exit_code")
        baseline_passed = (gate_code == 0) if type(gate_code) is int else None
        gate_status = "unknown" if baseline_passed is None else ("passed" if baseline_passed else "failed")
        info.update({
            "baseline_pytest_required": bool(record.get("baseline_pytest_required", True)),
            "baseline_pytest_passed": baseline_passed,
            "baseline_gate_status": gate_status,
            "baseline_exit_code": gate_code,
            "mutmut_executed": mutmut_executed,
            "results_state": record.get("results_state") or ("present" if mutmut_executed else "missing"),
        })
        if baseline_passed and len(step_results) > 1 and step_results[1].get("missing_mutmut"):
            info.update({
                "diagnosis": "变异工具不可用",
                "diagnostic_code": "mutation_tool_unavailable",
                "reason": "适配后 pytest 基线已通过，但运行环境缺少 mutmut 模块，未取得变异结果。",
            })
        elif baseline_passed is False:
            info.update({
                "diagnosis": "适配后基线测试失败，已停止变异执行",
                "diagnostic_code": "mutation_adapter_baseline_failed",
                "reason": "适配后的执行副本 pytest 基线未通过；已阻止 mutmut 运行，未生成变异结果。",
            })
        return info
    return info
