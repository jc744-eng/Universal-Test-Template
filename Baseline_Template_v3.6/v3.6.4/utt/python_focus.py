"""Static evidence for a single Python symbol. Never import the subject or follow new paths."""
from __future__ import annotations

import ast
from . import python_contracts as contracts
from collections import defaultdict
from pathlib import PurePosixPath

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _unique(body, name, types):
    found = [n for n in body if isinstance(n, types) and n.name == name]
    return found[0] if len(found) == 1 else None


def _fields(fn):
    """Describe only access patterns visible in the target, not inferred runtime types."""
    args = fn.args
    names = {p.arg for p in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    fields = defaultdict(set)
    keys = defaultdict(set)
    traversals = defaultdict(int)
    methods = set()
    typed = {p.arg for p in [*args.posonlyargs, *args.args, *args.kwonlyargs] if p.annotation}
    loops = []

    def iteration(gen, scope):
        if (isinstance(gen.iter, ast.Name) and scope.get(gen.iter.id) == gen.iter.id
                and isinstance(gen.target, ast.Name)):
            loops.append(gen)
            traversals[gen.iter.id] += 1
            scope[gen.target.id] = gen.iter.id + "[]"
        elif isinstance(gen.target, ast.Name):
            scope.pop(gen.target.id, None)

    def inspect(expr, bindings):
        if isinstance(expr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return
        if isinstance(expr, (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)):
            scope = bindings.copy()
            for gen in expr.generators:
                inspect(gen.iter, scope)
                if not isinstance(gen.target, ast.Name):
                    return
                iteration(gen, scope)
                for cond in gen.ifs:
                    inspect(cond, scope)
            for part in ([expr.key, expr.value] if isinstance(expr, ast.DictComp) else [expr.elt]):
                inspect(part, scope)
            return
        if isinstance(expr, ast.For):
            scope = bindings.copy()
            if not isinstance(expr.target, ast.Name):
                return
            inspect(expr.iter, bindings)
            iteration(expr, scope)
            for item in expr.body:
                inspect(item, scope)
            return
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            methods.add(expr.func)
        if isinstance(expr, (ast.Attribute, ast.Subscript)) and isinstance(expr.value, ast.Name):
            key = bindings.get(expr.value.id)
            if key and isinstance(expr.ctx, ast.Load):
                if isinstance(expr, ast.Attribute) and expr not in methods:
                    fields[key].add(expr.attr)
                elif isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant):
                    if isinstance(expr.slice.value, str):
                        keys[key].add(repr(expr.slice.value))
        for child in ast.iter_child_nodes(expr):
            inspect(child, bindings)

    for stmt in fn.body:
        inspect(stmt, {name: name for name in names - {"self", "cls"}})
    out = []
    for key in sorted(fields.keys() | keys.keys()):
        if fields[key]:
            out.append(f"{key} 读取属性 {', '.join(sorted(fields[key]))}。字典的同名键不能提供点号属性。")
            if (key.endswith("[]") and not keys[key] and key[:-2] not in typed
                    and not any(isinstance(m.value, ast.Name) and m.value.id in
                                {n.target.id for n in loops if n.iter.id == key[:-2]} for m in methods)):
                out.append("优先使用已知类型。仅需普通数据属性且无类型限制时，可用标准库 types.SimpleNamespace 构造元素。")
        if keys[key]:
            out.append(f"{key} 按键 {', '.join(sorted(keys[key]))} 取值。")
    for name, count in sorted(traversals.items()):
        if count > 1:
            out.append(f"{name} 有多次迭代，使用可重复遍历的容器。")
    return out


def _module_path(path, imp, sources):
    if not imp.module:
        return None
    suffix = imp.module.replace(".", "/")
    if imp.level:
        parts = PurePosixPath(path).parts
        if imp.level >= len(parts):
            return None
        suffix = "/".join([*parts[:-imp.level], suffix])
    endings = (suffix + ".py", suffix + "/__init__.py")
    matches = [s for s in sources if s in endings or
               (not imp.level and any(s.endswith("/" + e) for e in endings))]
    return matches[0] if len(matches) == 1 else None


def _snippet(lines, node):
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return "\n".join(lines[first-1:node.end_lineno])


def _type_details(lines, cls, tree):
    """Show actual fields, decorators and construction, not a fabricated signature."""
    parts = [_snippet(lines, n) for n in cls.body if isinstance(n, ast.AnnAssign)
             or (isinstance(n, _FUNCTIONS) and (n.name == "__init__" or
                 any(isinstance(d, ast.Name) and d.id == "property" for d in n.decorator_list)))]
    header = ["@" + ast.unparse(d) for d in cls.decorator_list]
    hint = contracts.describe(cls, tree)
    return "\n".join(filter(None, [hint, *header, lines[cls.lineno-1], *parts]))


def _setup_methods(cls, seen):
    """Only include unique public writers to collections read along the selected call chain."""
    def member(node):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            return node.attr
        return None

    reads = {member(n) for method in seen for n in ast.walk(method)
             if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load) and member(n)}
    writers = defaultdict(set)
    for method in cls.body:
        if not isinstance(method, _FUNCTIONS) or method.name.startswith("_"):
            continue
        for expr in ast.walk(method):
            if isinstance(expr, ast.Subscript) and isinstance(expr.ctx, ast.Store):
                field = member(expr.value)
            elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                  and expr.func.attr in {"append", "extend", "add", "insert", "update"}):
                field = member(expr.func.value)
            else:
                continue
            if field in reads:
                writers[field].add(method)
    unique = {next(iter(group)) for group in writers.values() if len(group) == 1}
    return sorted(unique - seen, key=lambda method: method.lineno)[:2]


def select(sources, target, unit, budget):
    """Return the focus and bounded dependencies or None for the existing full-context path."""
    if (not unit or unit.get("target_kind") not in {"method", "function"}
            or unit.get("target") != target or unit.get("target_truncated")
            or not target.endswith(".py") or target not in sources):
        return None
    symbol = str(unit.get("symbol") or "")
    owner, _, name = symbol.rpartition(".")
    owner = owner or str(unit.get("parent_class") or "")
    try:
        tree = ast.parse(sources[target])
    except (SyntaxError, ValueError, RecursionError):
        return None
    cls = _unique(tree.body, owner, ast.ClassDef) if owner else None
    if owner and not cls:
        return None
    fn = _unique(cls.body if cls else tree.body, name, _FUNCTIONS)
    if not fn or (unit.get("line") and unit["line"] not in
                  {fn.lineno, *(d.lineno for d in fn.decorator_list)}):
        return None
    lines = sources[target].splitlines()
    focus = _snippet(lines, fn)
    # Large symbols stay on the full prompt/capacity path. Never truncate them to gain admission.
    if len(focus) > min(budget // 2, 4096):
        return None
    helpers, imports, definitions = [], [], []
    refs = set()
    queue = [(fn, 0)]
    if cls:
        hint = contracts.describe(cls, tree)
        if hint:
            helpers.append(hint)
        init = _unique(cls.body, "__init__", _FUNCTIONS)
        if init and init != fn:
            helpers.append(_snippet(lines, init))
    seen = set()
    for node, depth in queue:
        if node in seen:
            continue
        seen.add(node)
        if node is not fn:
            helpers.append(_snippet(lines, node))
        for expr in ast.walk(node):
            if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
                refs.add(expr.id)
            if depth >= 2 or len(queue) >= 16 or not isinstance(expr, ast.Call):
                continue
            f = expr.func
            callee = None
            if isinstance(f, ast.Name):
                callee = _unique(tree.body, f.id, _FUNCTIONS)
            elif (cls and isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                  and f.value.id in ("self", "cls")):
                callee = _unique(cls.body, f.attr, _FUNCTIONS)
            if callee is not None and callee not in seen:
                queue.append((callee, depth+1))
    if cls:
        for writer in _setup_methods(cls, seen):
            example = _snippet(lines, writer)
            if len(example) <= 512:
                helpers.append("# 公开方法写入了相关集合，可用于准备数据，检查其前置条件\n" + example)
    for item in tree.body:
        if isinstance(item, (ast.ImportFrom, ast.Import)):
            used = [a for a in item.names if (a.asname or a.name.split(".")[0]) in refs]
            if not used:
                continue
            imports.append(ast.unparse(ast.ImportFrom(item.module, used, item.level)
                                       if isinstance(item, ast.ImportFrom) else ast.Import(used)))
            path = _module_path(target, item, sources) if isinstance(item, ast.ImportFrom) else None
            if not path:
                continue
            try:
                ext = ast.parse(sources[path])
            except (SyntaxError, ValueError, RecursionError):
                continue
            for alias in used:
                dep = _unique(ext.body, alias.name, (*_FUNCTIONS, ast.ClassDef))
                if dep:
                    body = sources[path].splitlines()
                    text = _type_details(body, dep, ext) if isinstance(dep, ast.ClassDef) else _snippet(body, dep)
                    definitions.append(f"# {path}\n{text}")
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            lhs = item.targets if isinstance(item, ast.Assign) else [item.target]
            if any(isinstance(n, ast.Name) and n.id in refs for n in lhs):
                definitions.append(_snippet(lines, item))
        elif isinstance(item, ast.ClassDef) and item != cls and item.name in refs:
            definitions.append(_type_details(lines, item, tree))
    evidence = "\n".join([*imports, *helpers, *definitions, *_fields(fn)])
    if len(evidence) + len(focus) > budget:
        return None
    return focus, evidence


def instructions(limit, exploratory):
    """Give one concrete output format; keep product requirements separate from packaging."""
    if type(limit) is not int or limit < 1:
        raise ValueError("输出 Token 上限必须为正整数")
    origin = "source-inferred" if exploratory else "requirement"
    basis = ("依据目标函数及它实际调用的依赖推导结果，其他接口的校验规则不能移植到此目标。"
             if exploratory else "依据明确需求独立推导预期，不把当前实现当作需求，未规定的行为不作断言。")
    scale = ("只写 1 个短小测试，选择最少且有效的输入，先完成一个有区分度的断言，避免复杂准备。"
             if limit <= 512 else "先完成一个有区分度的主行为测试，预算允许时再补有依据的边界用例。")
    return (f"输出最多 {limit} tokens，{scale}\n{basis}不要猜测异常。只有能说明触发条件和异常类型时才验证异常。"
            "逐次核对构造调用，提供全部必填参数，遵守仅位置和仅关键字限制。显式导入异常类，按被测模块解析相对路径，勿混用包前缀。\n"
            "预期值独立计算，不要用被测调用生成预期值。必须调用指定目标。\n"
            f"每个测试函数上方写注释 # origin: {origin}。只输出一个完整测试文件的 Python 源码，"
            "不加围栏、路径标题、JSON 或解释。此格式优先于资料中的格式示例，完成断言后及时结束。")
