"""Python source evidence shared by prompt previews and generated-test diagnostics.

Only reason about statically bound, unambiguous names. Never evaluate annotations,
defaults, decorators or module code. An unknown signature is not an empty one.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from importlib.util import resolve_name


def dotted(expr):
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = dotted(expr.value)
        return base + "." + expr.attr if base else ""
    return ""


def imports(tree):
    """Local binding, provider and original symbol. Keep relative imports relative."""
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for item in node.names:
                yield item.asname or item.name, "." * node.level + (node.module or ""), item.name
        elif isinstance(node, ast.Import):
            for item in node.names:
                yield item.asname or item.name.split(".")[0], item.name, ""


def _flag(call, key, default):
    if not isinstance(call, ast.Call):
        return default
    if any(k.arg is None for k in call.keywords):
        return None
    for k in call.keywords:
        if k.arg == key:
            return k.value.value if isinstance(k.value, ast.Constant) and type(k.value.value) is bool else None
    return default


def _param(name, ann, kind, required):
    return dict(name=name, annotation=ast.unparse(ann)[:80] if ann else "", kind=kind, required=required)


def constructor(cls, tree):
    if cls.keywords or any(dotted(b) != "object" for b in cls.bases):
        return None
    # A second binding can replace the class object exported at runtime.
    for n in tree.body:
        if n is cls:
            continue
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == cls.name:
            return None
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and any(
                isinstance(t, ast.Name) and t.id == cls.name for t in getattr(n, "targets", [getattr(n, "target", None)])):
            return None
    providers = {name: mod + "." + symbol if symbol else mod for name, mod, symbol in imports(tree)}

    def resolve(expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            try:
                expr = ast.parse(expr.value, mode="eval").body
            except (SyntaxError, ValueError, RecursionError):
                return ""
        name = dotted(expr.value if isinstance(expr, ast.Subscript) else expr)
        base, sep, suffix = name.partition(".")
        return providers.get(base, "") + sep + suffix

    if len(cls.decorator_list) > 1:
        return None
    deco = next(iter(cls.decorator_list), None)
    if deco and resolve(deco.func if isinstance(deco, ast.Call) else deco) != "dataclasses.dataclass":
        return None
    methods = [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
    init = [m for m in methods if m.name == "__init__"]
    if any(m.name == "__new__" for m in methods) or len(init) > 1:
        return None
    params = []
    if init:
        if init[0].decorator_list or isinstance(init[0], ast.AsyncFunctionDef):
            return None
        a = init[0].args
        pos = a.posonlyargs + a.args
        if not pos:
            return None
        for i, p in enumerate(pos[1:], 1):
            params.append(_param(p.arg, p.annotation, "posonly" if i < len(a.posonlyargs) else "pos",
                                 i < len(pos) - len(a.defaults)))
        for p, default in zip(a.kwonlyargs, a.kw_defaults):
            params.append(_param(p.arg, p.annotation, "kw", default is None))
        return dict(params=params, varargs=bool(a.vararg), kwargs=bool(a.kwarg))
    if not deco or not _flag(deco, "init", True):
        return None
    kw_only = _flag(deco, "kw_only", False)
    if kw_only is None:
        return None
    for field in cls.body:
        if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
            continue
        ann = resolve(field.annotation)
        if ann in ("typing.ClassVar", "typing_extensions.ClassVar"):
            continue
        if ann == "dataclasses.KW_ONLY":
            kw_only = True
            continue
        value = field.value
        kw = kw_only
        required = value is None or resolve(value) == "dataclasses.MISSING"
        if isinstance(value, ast.Call) and resolve(value.func) == "dataclasses.field":
            include = _flag(value, "init", True)
            kw = _flag(value, "kw_only", kw_only)
            if include is None or kw is None:
                return None
            if not include:
                continue
            required = not any(k.arg in ("default", "default_factory") and
                               resolve(k.value) != "dataclasses.MISSING" for k in value.keywords)
        params.append(_param(field.target.id, field.annotation, "kw" if kw else "pos", required))
    if len({p["name"] for p in params}) != len(params):
        return None
    return dict(params=params, varargs=False, kwargs=False)


def describe(cls, tree):
    sig = constructor(cls, tree)
    required = []
    for p in (sig or {}).get("params", []):
        if p["required"]:
            label = p["name"] + (": " + p["annotation"] if p["annotation"] else "")
            required.append(label + {"kw": " (仅关键字)", "posonly": " (仅位置)", "pos": ""}[p["kind"]])
    return f"# {cls.name} 必填 " + ", ".join(required) if required else ""


class ImportPaths:
    """Resolve the module identity actually used by the test and its dependencies."""
    def __init__(self, tree, index):
        self.aliases = index.get("alias_to_module", {})
        self.modules = index.get("modules", {})
        self.collisions = set(index.get("ambiguous_modules", []))
        self.loaded = set()
        self.bound = defaultdict(set)
        self.styles = defaultdict(set)
        for name, mod, sym in imports(tree):
            full = (mod + "." + sym) if sym else mod
            path = full if full in self.aliases else mod
            if path not in self.aliases:
                continue
            canonical = self.aliases[path]
            self.loaded.add(path)
            self.bound[name].add(full if sym or name != mod.split(".")[0] else name)
            variants = self.modules[canonical]["aliases"]
            if len(variants) == 2:
                self.styles[variants[-1].split(".")[0]].add(variants.index(path))

    def origins(self, canonical, symbol):
        variants = self.modules[canonical]["aliases"]
        actual = set()
        for path in self.loaded:
            dep = self.modules[self.aliases[path]]
            package = path if dep["path"].endswith("/__init__.py") else path.rpartition(".")[0]
            for _, mod, name in dep.get("source_imports", []):
                if name and name != symbol:
                    continue
                try:
                    resolved = resolve_name(mod, package) if mod.startswith(".") else mod
                except (ValueError, ImportError):
                    continue
                if resolved in variants:
                    actual.add(resolved)
        return actual

    def choose(self, canonical, symbol, hint=""):
        if canonical in self.collisions:
            return None
        variants = self.modules[canonical]["aliases"]
        if len(variants) == 1:
            return variants[0]
        actual = self.origins(canonical, symbol)
        if actual:
            return next(iter(actual)) if len(actual) == 1 else None
        style = self.styles[variants[-1].split(".")[0]]
        if len(style) > 1:
            return None
        if style:
            return variants[next(iter(style))]
        if hint and hint.startswith("src.") and variants[0].startswith("src."):
            return variants[0]
        return canonical

    def lookup(self, name):
        head, sep, tail = name.partition(".")
        if len(self.bound[head]) != 1:
            return None
        path, _, cls = (next(iter(self.bound[head])) + sep + tail).rpartition(".")
        canonical = self.aliases.get(path)
        if not canonical or canonical in self.collisions:
            return None
        return self.modules[canonical]["classes"].get(cls)


def _binding_errors(call, cls):
    sig = cls["constructor"]
    params = sig["params"]
    positional = [p["name"] for p in params if p["kind"] != "kw"]
    provided = set(positional[:len(call.args)])
    named = {p["name"] for p in params if p["kind"] != "posonly"}
    if len(call.args) > len(positional) and not sig["varargs"]:
        yield "too_many_positional", f"位置参数最多 {len(positional)} 个", {}
    for keyword in call.keywords:
        name = keyword.arg
        if name in named:
            if name in provided:
                yield "duplicate_argument", f"参数 {name} 重复赋值", {}
            provided.add(name)
        elif not sig["kwargs"]:
            if name in positional:
                yield "positional_only", f"{name} 只能按位置传入", {}
            else:
                yield "unexpected_keyword", f"不接受关键字 {name}", {}
    missing = [p for p in params if p["required"] and p["name"] not in provided]
    if missing:
        labels = [p["name"] + (": " + p["annotation"] if p["annotation"] else "") for p in missing]
        yield "missing_arguments", "缺少必填参数 " + ", ".join(labels), dict(missing=[p["name"] for p in missing])


def call_issues(tree, paths):
    # If any scope shadows an import, abstain rather than attribute a call to another object.
    shadowed = set()
    exempt = set()
    top = set(tree.body)
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            shadowed.add(n.id)
        elif isinstance(n, ast.arg):
            shadowed.add(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)) and n not in top:
            shadowed.update(a.asname or a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.With):
            for item in n.items:
                expr = item.context_expr
                if (isinstance(expr, ast.Call) and dotted(expr.func).split(".")[-1] in ("raises", "assertRaises")
                        and expr.args and dotted(expr.args[0]) in ("TypeError", "builtins.TypeError", "Exception")):
                    exempt.update(ast.walk(n))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            test = node.test
            if (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                    and isinstance(test.left, ast.Call) and ast.dump(test.left) == ast.dump(test.comparators[0])):
                yield dict(code="self_reference_assertion", severity="error", line=node.lineno,
                           message="断言两侧重复同一调用，缺少独立预期值。")
        if not isinstance(node, ast.Call) or node in exempt:
            continue
        name = dotted(node.func)
        if (not name or name.split(".")[0] in shadowed or any(isinstance(a, ast.Starred) for a in node.args)
                or any(k.arg is None for k in node.keywords)):
            continue
        cls = paths.lookup(name)
        if cls and cls.get("constructor"):
            for code, message, details in _binding_errors(node, cls):
                yield dict(code="constructor_" + code, severity="error", line=node.lineno, class_name=cls["name"],
                           message=cls["name"] + " " + message, **details)
