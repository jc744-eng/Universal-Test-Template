"""Explicit source selection only. No archive extraction, recursive scan or user commands."""
import ast
import hashlib
import json
import keyword
import re

from .deploy_spec import need

MODULE = re.compile(r"[A-Za-z][A-Za-z_0-9]{0,63}")
PRIVATE = re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password|passwd|authorization|access_key)\s*[:=]|"
                     r"-----BEGIN .*PRIVATE KEY|(?:sk-|hf_|ghp_)[a-zA-Z0-9_-]{16,}")
SAFE_LIBS = {"math", "statistics", "decimal", "fractions", "itertools", "functools", "typing",
             "collections", "re", "string", "datetime", "bisect", "operator", "dataclasses", "enum"}
DENIED = {"open", "eval", "exec", "compile", "globals", "locals", "vars", "input", "help",
          "breakpoint", "getattr", "setattr", "delattr", "exit", "quit", "memoryview"}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def inspect_project(obj):
    need(type(obj) is dict and set(obj) == {"files", "target", "function", "requirements", "trusted"}
         and obj["trusted"] is True, "请核对源码，确认本人有权在独占工作区执行并发送至所选模型")
    files, target, name, spec = (obj[k] for k in ("files", "target", "function", "requirements"))
    need(type(files) is dict and 1 <= len(files) <= 12 and type(target) is str and target in files,
         "请选择 1 至 12 个同级 Python 文件及目标模块")
    need(type(name) is str and MODULE.fullmatch(name) and not keyword.iskeyword(name)
         and type(spec) is str and 5 <= len(spec.strip()) <= 2000, "请提供函数名与行为说明（5 至 2000 字）")
    need(len(encode(obj)) <= 65536 and not PRIVATE.search(spec), "项目过大或说明中疑似包含凭据")
    seen = set()
    entry = None
    for file, source in files.items():
        stem = file.removesuffix(".py")
        need(file == stem+".py" and MODULE.fullmatch(stem) and not keyword.iskeyword(stem)
             and stem.lower() not in seen | {"conftest", "secrets", "credentials", "sitecustomize",
                                             "usercustomize", "aux", "nul", "prn", "con"}
             and not re.fullmatch(r"(?i)(com|lpt)[0-9]", stem), "文件名须为唯一的 Python 模块名")
        seen.add(stem.lower())
        need(type(source) is str and source.strip() and not PRIVATE.search(source)
             and "\x00" not in source and not re.search(r"(?im)^[ \t]*#.*coding[:=]", source),
             "仅接受无凭据、无编码指令的 UTF-8 源文件")
        try:
            tree = ast.parse(source)
            compile(tree, file, "exec")
        except (SyntaxError, RecursionError, ValueError, OverflowError):
            need(False, "源码无法解析，请检查 Python 版本和语法")
        # Conservative admission checks. The owner must still trust their own source.
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                paths = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                need(not getattr(node, "level", 0) and all(p in SAFE_LIBS or
                     (p and p.startswith("src.") and p[4:]+".py" in files) for p in paths),
                     "仅支持纯函数项目的基础标准库，模块间请使用 from src.模块名 import 函数名")
                need(all(not a.name.startswith("_") and a.name != "*" for a in node.names), "不支持私有或星号导入")
            if isinstance(node, (ast.Name, ast.Attribute)):
                key = node.id if isinstance(node, ast.Name) else node.attr
                need(not key.startswith("__") and key not in DENIED, "项目包含不支持的动态调用、文件操作或私有成员")
        if file == target:
            found = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == name]
            need(len(found) == 1 and not found[0].decorator_list, "目标须为唯一的无装饰器顶层同步函数")
            args = found[0].args
            n = len(args.posonlyargs) + len(args.args)
            need(not (args.kwonlyargs or args.vararg or args.kwarg) and n <= 12,
                 "目标应使用至多 12 个位置参数")
            entry = [n-len(args.defaults), n]
    return dict(sha256=hashlib.sha256(encode(obj)).hexdigest(), arity=entry, size=len(encode(obj)))


def materialize(obj, directory, digest, defaults):
    info = inspect_project(obj)
    need(info["sha256"] == digest, "项目摘要变化")
    root = directory/"selected"
    root.mkdir(mode=0o700)
    (root/"src").mkdir()
    (root/"tests").mkdir()
    (root/"pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="ascii")
    (root/"tests/test_contract.py").write_text("# pytest discovery only. No synthetic cases.\n", encoding="ascii")
    for name, source in obj["files"].items():
        with (root/"src"/name).open("xb") as f:
            f.write(source.encode())
    (root/"src/__init__.py").touch(exist_ok=False)
    return dict(project="selected", personal=info, source="src/"+obj["target"], function=obj["function"],
                requirements=obj["requirements"], baseline=defaults["baseline"],
                variant=defaults["variant"], seed=defaults["seed"])
