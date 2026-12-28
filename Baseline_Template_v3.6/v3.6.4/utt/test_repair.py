"""v3.5.0 有限自动修复引擎（确定性修复 + 可配置有限模型修复 + 独立复测与审计）。

核心保证（对应需求 P0）：
- 原始模型回答、提取后的测试代码、修复前后代码、修复原因与差异、每轮执行结果全部独立保留；
- 原始通过率与修复后通过率分开计算，**永不**把修复后成功计为原始生成成功；
- 禁止：删除失败测试、跳过/xfail 失败测试、擅自修改断言预期值、写入 assert True 等无效断言、修改被测业务源码；
- 禁止无意义重复调用：相同 prompt + 相同生成参数只调用一次；有界轮次（硬上限 3，默认 1）；
- 基础设施故障/超时不计入模型能力失败，也不自动进入模型修复；
- 修复在独立 `attempts/run-*-repair-*` 目录执行并单独记录 `repair_report.json`，不覆盖原始 attempt/scorecard。
"""
from __future__ import annotations

import ast
import copy
import hashlib
import difflib
import sys
import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from . import error_classification as ec
from . import output_diagnostics as od
from . import round_review

SCHEMA_VERSION = "3.5.0"
DEFAULT_MODEL_REPAIR_ROUNDS = 0  # An additional inference must be explicitly requested.
HARD_MAX_MODEL_REPAIR_ROUNDS = 3
DEFAULT_REPAIR_WALL_BUDGET_SECONDS = 600
DEFAULT_REPAIR_TOKEN_BUDGET = 16384
REQUIRED_TEST_PATTERNS = ("test_",)
SKIP_MARKER_RE = re.compile(
    r"(?:@pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.skip\(|pytest\.xfail\(|"
    r"@unittest\.skip\w*|unittest\.skip\w*|self\.skipTest\b|"
    r"\.(?:skip|only)\s*\(|\b(?:it|test|describe)\.(?:skip|only)\s*\(|"
    r"@Disabled\b|@Ignore\b|\bxit\s*\(|\bxdescribe\s*\(|\btest\.todo\s*\()")
TRIVIAL_ASSERT_RE = re.compile(r"^\s*assert\s+(?:True|1|['\"].+['\"]|True\s*==\s*True|\(True\))\s*$", re.M)
TRIVIAL_JAVA_RE = re.compile(r"\bassertTrue\s*\(\s*true\s*\)|\bassert\s+true\s*;|\bassertEquals\s*\(\s*1\s*,\s*1\s*\)")
TRIVIAL_JS_RE = re.compile(r"\bassert(?:\.ok|\.strictEqual|\.equal)?\s*\(\s*true\b|\bexpect\s*\(\s*true\s*\)\.toBe\s*\(\s*true\s*\)")
_FORBIDDEN_NEW_ISSUE_CODES = {
    "trivial_assertion", "empty_test", "test_class_has_init", "nested_test_not_collected",
    "no_tests_found", "no_assertion_test", "undefined_name", "nonexistent_imported_symbol",
    "nonexistent_method", "nonexistent_attribute", "wrong_module_path", "missing_import",
    "ambiguous_missing_import",
}
_PY_SKIP_ATTRS = {"skip", "skipif", "skipIf", "skipUnless", "skipTest", "xfail"}
_NP_ASSERT_LINE_RE = re.compile(r"\b(?:assert[A-Z]?\w*|Assertions\.[A-Za-z]+|expect)\b|\bassert\s*\(")
_NP_LITERAL_RE = re.compile(
    r'''(?:\b(?:true|false|null|True|False|None)\b|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|-?\b\d+(?:\.\d+)?\b)''')


def _runner():
    import project_runner as runner
    return runner


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _rel(path: str) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def _language(path: str) -> str:
    return od._language_from_path(path)


# ---------------------------------------------------------------------------
# 规则校验：候选测试代码不得削弱原始测试
# ---------------------------------------------------------------------------

def _literal_expectation(
    node: ast.AST | None,
    bindings: Mapping[str, str] | None = None,
    _seen: frozenset[str] = frozenset(),
) -> str:
    """断言/参数“预期值”签名：常量/容器保留值，标识符递归解析局部/类/模块常量绑定（防止 expected=3->4 间接篡改）。"""
    if node is None:
        return "UNPACK"
    if isinstance(node, ast.Constant):
        return f"C:{type(node.value).__name__}:{node.value!r}"
    if isinstance(node, ast.Name) and bindings is not None and node.id in bindings and node.id not in _seen:
        return f"V:{node.id}={bindings[node.id]}"
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and bindings is not None:
        qkey = f"{node.value.id}.{node.attr}"
        if qkey in bindings and qkey not in _seen:
            return f"ATTR:{qkey}={bindings[qkey]}"
        if node.value.id in {"self", "cls"} and f"__class__.{node.attr}" in bindings:
            return f"CLS:{node.attr}={bindings[f'__class__.{node.attr}']}"
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        tag = type(node).__name__[0]
        return f"{tag}[" + ",".join(_literal_expectation(e, bindings, _seen) for e in node.elts) + "]"
    if isinstance(node, ast.Dict):
        return "{" + ",".join(
            f"{_literal_expectation(k, bindings, _seen)}:{_literal_expectation(v, bindings, _seen)}"
            for k, v in zip(node.keys, node.values)
        ) + "}"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)) \
            and isinstance(node.operand, ast.Constant) \
            and isinstance(node.operand.value, (int, float, complex)) \
            and not isinstance(node.operand.value, bool):
        value = -node.operand.value if isinstance(node.op, ast.USub) else +node.operand.value
        return f"C:{type(value).__name__}:{value!r}"
    if isinstance(node, ast.BinOp):
        return (
            f"BIN:{type(node.op).__name__}("
            f"{_literal_expectation(node.left, bindings, _seen)},"
            f"{_literal_expectation(node.right, bindings, _seen)})"
        )
    if isinstance(node, ast.Subscript):
        return (
            f"SUB({_literal_expectation(node.value, bindings, _seen)}["
            f"{_literal_expectation(node.slice, bindings, _seen)}])"
        )
    if isinstance(node, ast.Call):
        args_sig = ",".join(_literal_expectation(a, bindings, _seen) for a in node.args)
        kw_sig = ",".join(
            f"{k.arg or '**'}={_literal_expectation(k.value, bindings, _seen)}"
            for k in sorted(node.keywords, key=lambda kw: kw.arg or "")
        )
        # 注意：如果是 helper 函数调用，保留调用名与参数；被测函数名错误修复允许在顶层调用位点修正函数名，但参数值签名不可篡改
        callee_name = ""
        if isinstance(node.func, ast.Name):
            callee_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee_name = node.func.attr
        if bindings is not None and f"__helper__.{callee_name}" in bindings:
            return f"HELPER:{callee_name}({args_sig};{kw_sig})->{bindings[f'__helper__.{callee_name}']}"
        return f"CALL_ARGS({args_sig};{kw_sig})"
    if isinstance(node, ast.Compare):
        return "CMP(" + ",".join(_literal_expectation(c, bindings, _seen) for c in node.comparators) + ")"
    try:
        return "E:" + ast.unparse(node)
    except Exception:  # noqa: BLE001
        try:
            return "S:" + ast.dump(node) if isinstance(node, ast.AST) else "R:" + repr(node)
        except Exception:  # noqa: BLE001
            return "S:<unprintable>"


def _assert_signature(sub: ast.Assert, bindings: Mapping[str, str] | None = None) -> str:
    test = sub.test
    if isinstance(test, ast.Compare):
        ops = ",".join(type(op).__name__ for op in test.ops)
        left_sig = _literal_expectation(test.left, bindings)
        comp_sig = ",".join(_literal_expectation(c, bindings) for c in test.comparators)
        return f"cmp:{ops}:L={left_sig}:R={comp_sig}"
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return f"not:{_literal_expectation(test.operand, bindings)}"
    resolved = _literal_expectation(test, bindings)
    return f"truth:{resolved}"


def _assign_targets_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_assign_targets_names(elt))
        return names
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        return [f"{target.value.id}.{target.attr}"]
    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
        try:
            return [f"{target.value.id}[{ast.unparse(target.slice)}]"]
        except Exception:  # noqa: BLE001
            return [target.value.id]
    return []


def _is_fixture_decorator(dec: ast.AST) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name):
        return target.id == "fixture"
    if isinstance(target, ast.Attribute):
        return target.attr == "fixture"
    return False


def _is_parametrize_decorator(dec: ast.AST) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name):
        return target.id in {"parametrize", "data", "unpack"}
    if isinstance(target, ast.Attribute):
        return target.attr in {"parametrize", "data", "unpack"}
    return False


def _module_import_bindings(tree: ast.Module) -> dict[str, list[str]]:
    """收集模块级 import 绑定：绑定名 -> 按出现顺序的来源签名列表（用于检测 import 重绑定/替换）。"""
    bindings: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                sig = f"import:{alias.name}" + ("@alias" if alias.asname else "@root")
                bindings.setdefault(bound, []).append(sig)
        elif isinstance(node, ast.ImportFrom):
            level = int(node.level or 0)
            mod = str(node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    bindings.setdefault("*", []).append(f"star:{level}:{mod}")
                else:
                    bound = alias.asname or alias.name
                    bindings.setdefault(bound, []).append(f"from:{level}:{mod}:{alias.name}")
    return bindings


def _import_sig_structure(sig: str) -> tuple:
    """import 签名的结构部分（不含模块路径），仅用于确定性修模块路径时放行结构未变的绑定。"""
    if sig.startswith("import:"):
        return ("import", "alias" if sig.endswith("@alias") else "root")
    if sig.startswith("star:"):
        parts = sig.split(":", 2)
        return ("star", parts[1] if len(parts) > 1 else "")
    if sig.startswith("from:"):
        parts = sig.split(":", 3)
        return ("from", parts[1] if len(parts) > 1 else "", parts[3] if len(parts) > 3 else "")
    return ("?",)


def _module_assign_target_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                names.update(_assign_targets_names(tgt))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            names.update(_assign_targets_names(node.target))
    return names


def _module_other_statement_dumps(tree: ast.Module) -> list[str]:
    """除 import / def / class / 赋值 / docstring 之外的模块级可执行语句签名。"""
    dumps: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef, ast.Assign, ast.AnnAssign, ast.AugAssign)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        try:
            dumps.append(ast.dump(node, include_attributes=False))
        except Exception:  # noqa: BLE001
            dumps.append(ast.unparse(node))
    return dumps


def _extract_module_semantic_bindings(tree: ast.Module) -> dict[str, Any]:
    """提取模块级常量、fixture 定义、辅助函数定义与测试类属性签名。"""
    module_consts: dict[str, str] = {}
    fixtures: dict[str, str] = {}
    helpers: dict[str, str] = {}
    class_attrs: dict[str, dict[str, str]] = {}

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Assign):
            val_sig = _literal_expectation(node.value, module_consts)
            for tgt in node.targets:
                for name in _assign_targets_names(tgt):
                    if name != "pytestmark":
                        module_consts[name] = val_sig
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val_sig = _literal_expectation(node.value, module_consts)
            for name in _assign_targets_names(node.target):
                module_consts[name] = val_sig
        elif isinstance(node, ast.AugAssign):
            val_sig = _literal_expectation(node.value, module_consts)
            for name in _assign_targets_names(node.target):
                module_consts[name] = f"{module_consts.get(name, '?')}+{type(node.op).__name__}:{val_sig}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_fix = any(_is_fixture_decorator(d) for d in node.decorator_list)
            if is_fix:
                fixtures[node.name] = ast.dump(node, include_attributes=False)
                module_consts[f"__fixture__.{node.name}"] = hashlib.sha256(
                    fixtures[node.name].encode("utf-8")
                ).hexdigest()[:16]
            elif not node.name.startswith("test"):
                helpers[node.name] = ast.dump(node, include_attributes=False)
                module_consts[f"__helper__.{node.name}"] = hashlib.sha256(
                    helpers[node.name].encode("utf-8")
                ).hexdigest()[:16]
        elif isinstance(node, ast.ClassDef):
            cattrs: dict[str, str] = {}
            for child in node.body:
                if isinstance(child, ast.Assign):
                    vs = _literal_expectation(child.value, module_consts)
                    for tgt in child.targets:
                        for cname in _assign_targets_names(tgt):
                            cattrs[cname] = vs
                elif isinstance(child, ast.AnnAssign) and child.value is not None:
                    vs = _literal_expectation(child.value, module_consts)
                    for cname in _assign_targets_names(child.target):
                        cattrs[cname] = vs
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and not child.name.startswith("test"):
                    h_dump = ast.dump(child, include_attributes=False)
                    helpers[f"{node.name}.{child.name}"] = h_dump
                    cattrs[f"__method__.{child.name}"] = hashlib.sha256(h_dump.encode("utf-8")).hexdigest()[:16]
            if cattrs or not node.name.startswith("Test"):
                class_attrs[node.name] = cattrs
                for k, v in cattrs.items():
                    module_consts[f"{node.name}.{k}"] = v
            if not node.name.startswith("Test"):
                helpers[f"class:{node.name}"] = ast.dump(node, include_attributes=False)

    return {
        "module_consts": module_consts,
        "fixtures": fixtures,
        "helpers": helpers,
        "class_attrs": class_attrs,
    }


class _AssertContextVisitor(ast.NodeVisitor):
    """收集测试函数内局部绑定、断言/异常上下文签名、输入参数签名、控制流上下文与提前返回计数。"""

    _CONTROL_LABELS = {
        ast.If: "If", ast.Try: "Try", ast.While: "While", ast.For: "For", ast.AsyncFor: "AsyncFor",
        ast.With: "With", ast.AsyncWith: "AsyncWith", ast.Lambda: "Lambda",
    }
    if hasattr(ast, "Match"):
        _CONTROL_LABELS[ast.Match] = "Match"

    def __init__(self, initial_bindings: Mapping[str, str] | None = None) -> None:
        self.stack: list[str] = []
        self.bindings: dict[str, str] = dict(initial_bindings or {})
        self.local_assignments: list[tuple[str, str, tuple[str, ...]]] = []
        self.local_imports: list[tuple[str, str, tuple[str, ...]]] = []
        self.call_arg_signatures: list[tuple[str, tuple[str, ...]]] = []
        self.entries: list[tuple[str, tuple[str, ...]]] = []
        self.early_exit_count = 0

    def generic_visit(self, node: ast.AST) -> None:  # control-flow wrapper for statement blocks
        label = self._CONTROL_LABELS.get(type(node))
        if label is None:
            super().generic_visit(node)
            return
        self.stack.append(label)
        try:
            super().generic_visit(node)
        finally:
            self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # nested defs
        self.stack.append("NestedDef")
        try:
            self.generic_visit(node)
        finally:
            self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def _record_assignment(self, targets: list[ast.AST], value: ast.AST | None, op_tag: str = "=") -> None:
        val_sig = _literal_expectation(value, self.bindings) if value is not None else "NONE"
        for tgt in targets:
            if isinstance(tgt, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) \
                    and len(tgt.elts) == len(value.elts):
                for sub_t, sub_v in zip(tgt.elts, value.elts):
                    self._record_assignment([sub_t], sub_v, op_tag=op_tag)
                continue
            for name in _assign_targets_names(tgt):
                eff = val_sig if op_tag == "=" else f"{self.bindings.get(name, '?')}{op_tag}{val_sig}"
                self.bindings[name] = eff
                self.local_assignments.append((name, eff, tuple(self.stack)))

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node.value)
        self._record_assignment(node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.generic_visit(node.value)
            self._record_assignment([node.target], node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.generic_visit(node.value)
        self._record_assignment([node.target], node.value, op_tag=type(node.op).__name__)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            self.local_imports.append((bound, f"import:{alias.name}", tuple(self.stack)))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        level = int(node.level or 0)
        mod = str(node.module or "")
        for alias in node.names:
            if alias.name == "*":
                self.local_imports.append(("*", f"star:{level}:{mod}", tuple(self.stack)))
            else:
                self.local_imports.append(
                    (alias.asname or alias.name, f"from:{level}:{mod}:{alias.name}", tuple(self.stack)))

    def visit_Assert(self, node: ast.Assert) -> None:
        self.entries.append((_assert_signature(node, self.bindings), tuple(self.stack)))
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        if "NestedDef" not in self.stack:
            self.early_exit_count += 1
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        args_sig = ",".join(_literal_expectation(a, self.bindings) for a in node.args)
        kws_sig = ",".join(
            f"{k.arg or '**'}={_literal_expectation(k.value, self.bindings)}"
            for k in sorted(node.keywords, key=lambda kw: kw.arg or "")
        )
        self.call_arg_signatures.append((f"({args_sig};{kws_sig})", tuple(self.stack)))
        if isinstance(func, ast.Attribute):
            attr = func.attr
            if attr in {"raises", "warns", "deprecated_call"}:
                args = ",".join(_literal_expectation(a, self.bindings) for a in node.args[:2])
                kws = ",".join(f"{k.arg}={_literal_expectation(k.value, self.bindings)}" for k in node.keywords if k.arg)
                self.entries.append((f"ctx:{attr}:{args}:{kws}", tuple(self.stack)))
            elif attr.startswith("assert") and isinstance(func.value, ast.Name) and func.value.id == "self":
                args = ",".join(_literal_expectation(a, self.bindings) for a in node.args)
                kws = ",".join(f"{k.arg}={_literal_expectation(k.value, self.bindings)}" for k in node.keywords if k.arg)
                self.entries.append((f"self:{attr}:{args}:{kws}", tuple(self.stack)))
        self.generic_visit(node)


def _assert_expectation_signatures(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """兼容旧调用：仅返回断言签名列表（含控制上下文检查请使用 _python_test_entries）。"""
    visitor = _AssertContextVisitor()
    for stmt in node.body:
        visitor.visit(stmt)
    return [sig for sig, _ctx in visitor.entries]


def _decorator_data_signatures(
    decorators: list[ast.AST],
    bindings: Mapping[str, str],
) -> list[str]:
    sigs: list[str] = []
    for dec in decorators:
        if _is_parametrize_decorator(dec):
            if isinstance(dec, ast.Call):
                a_sig = ",".join(_literal_expectation(a, bindings) for a in dec.args)
                k_sig = ",".join(
                    f"{k.arg or '**'}={_literal_expectation(k.value, bindings)}"
                    for k in sorted(dec.keywords, key=lambda kw: kw.arg or "")
                )
                sigs.append(f"param({a_sig};{k_sig})")
            else:
                sigs.append("param()")
    return sigs


def _function_param_signature(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    bindings: Mapping[str, str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    arg_names = tuple(
        [a.arg for a in getattr(node.args, "posonlyargs", [])]
        + [a.arg for a in node.args.args]
        + ([f"*{node.args.vararg.arg}"] if node.args.vararg else [])
        + [a.arg for a in node.args.kwonlyargs]
        + ([f"**{node.args.kwarg.arg}"] if node.args.kwarg else [])
    )
    defaults = tuple(
        _literal_expectation(d, bindings)
        for d in ([*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)])
    )
    return arg_names, defaults


def _python_test_entries(tree: ast.Module) -> dict[str, dict[str, Any]]:
    """返回 {测试名: {entries, early_exits, params, parametrize, local_assignments, call_args}}。"""
    out: dict[str, dict[str, Any]] = {}
    mod_info = _extract_module_semantic_bindings(tree)
    base_bindings = mod_info["module_consts"]

    def collect(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        qual: str,
        cls_bindings: Mapping[str, str] | None = None,
    ) -> None:
        if not node.name.startswith("test"):
            return
        merged_bindings = dict(base_bindings)
        if cls_bindings:
            for k, v in cls_bindings.items():
                merged_bindings[f"__class__.{k}"] = v
                merged_bindings.setdefault(k, v)
        params, defaults = _function_param_signature(node, merged_bindings)
        for pname in params:
            clean_p = pname.lstrip("*")
            if f"__fixture__.{clean_p}" in merged_bindings:
                merged_bindings[clean_p] = f"FIXTURE({clean_p}={merged_bindings[f'__fixture__.{clean_p}']})"
            else:
                merged_bindings.setdefault(clean_p, f"PARAM({clean_p})")
        visitor = _AssertContextVisitor(merged_bindings)
        for stmt in node.body:
            visitor.visit(stmt)
        out[qual] = {
            "entries": sorted(visitor.entries),
            "early_exits": visitor.early_exit_count,
            "params": params,
            "param_defaults": defaults,
            "parametrize": _decorator_data_signatures(node.decorator_list, merged_bindings),
            "local_assignments": list(visitor.local_assignments),
            "local_imports": list(visitor.local_imports),
            "call_args": sorted(visitor.call_arg_signatures),
        }

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            collect(node, node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            cls_b = mod_info["class_attrs"].get(node.name, {})
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                    collect(child, f"{node.name}.{child.name}", cls_bindings=cls_b)
    return out


def _python_test_assertions(tree: ast.Module) -> dict[str, list[str]]:
    """兼容接口：{测试名: [断言签名]}。"""
    return {name: [sig for sig, _ctx in info["entries"]] for name, info in _python_test_entries(tree).items()}


def _count_skips(text: str, *, tree: ast.Module | None = None) -> int:
    regex_count = len(SKIP_MARKER_RE.findall(text or ""))
    ast_count = 0
    if tree is not None:
        # 处理别名导入：from pytest import skip as s / from unittest import skipIf as cond
        skip_call_names: set[str] = set(_PY_SKIP_ATTRS)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and str(node.module or "").split(".")[0] in {"pytest", "unittest"}:
                for alias in node.names:
                    if alias.name in _PY_SKIP_ATTRS:
                        skip_call_names.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in _PY_SKIP_ATTRS:
                ast_count += 1
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id in skip_call_names:
                ast_count += 1
    return max(regex_count, ast_count)


def _count_trivial_assertions(text: str, lang: str) -> int:
    if lang == "python":
        try:
            analysis = od.analyze_python_test_content(text, test_path="tests/_probe.py")
            return len([i for i in analysis.get("issues") or [] if i.get("code") == "trivial_assertion"])
        except Exception:  # noqa: BLE001
            return len(re.findall(r"(?m)^\s*assert\s+(?:True|1|True\s*==\s*True|\(True\))\s*(?:#.*)?$", text or ""))
    if lang == "java":
        return len(TRIVIAL_JAVA_RE.findall(text or ""))
    return len(TRIVIAL_JS_RE.findall(text or ""))


def _issue_counter(analysis: Mapping[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for issue in analysis.get("issues") or []:
        code = str(issue.get("code") or "")
        counts[code] = counts.get(code, 0) + 1
    return counts


def _non_python_assertion_literals(text: str) -> dict[str, int]:
    lits: dict[str, int] = {}
    for line in (text or "").splitlines():
        if not _NP_ASSERT_LINE_RE.search(line):
            continue
        for m in _NP_LITERAL_RE.finditer(line):
            lits[m.group(0)] = lits.get(m.group(0), 0) + 1
    return lits


def _strip_import_only_lines_non_python(text: str, lang: str) -> list[str]:
    """提取 Java / JS / TS 除纯 import / package /顶层 require 模块路径以外的所有有效代码行。"""
    non_import_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        s = raw_line.strip()
        if not s or s.startswith("//"):
            continue
        if lang == "java":
            if re.match(r"^(?:package|import)\s+[\w.*]+\s*;\s*$", s):
                continue
        else:
            if re.match(r"^import\s+.+?from\s+['\"][^'\"]+['\"]\s*;?\s*$", s):
                continue
            if re.match(r"^(?:const|let|var)\s+\{?[A-Za-z0-9_,\s]+\}?\s*=\s*require\(\s*['\"][^'\"]+['\"]\s*\)\s*;?\s*$", s):
                continue
        non_import_lines.append(s)
    return non_import_lines


def _unused_failed_import(content: str, path: str, log: str):
    """Require an exact failed binding in a built-in module and a matching test line."""
    if "cannot import name" not in log or not path.endswith(".py"):
        return None
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return None
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    if used & {"eval", "exec", "globals", "locals", "vars", "__all__", "__import__"}:
        return None
    lines = content.splitlines(keepends=True)
    for node in tree.body:
        if (not isinstance(node, ast.ImportFrom) or node.level or node.lineno != node.end_lineno
                or node.module not in sys.builtin_module_names or node.module not in sys.modules):
            continue
        namespace = vars(sys.modules[node.module])
        if "__getattr__" in namespace:
            continue
        line = lines[node.lineno - 1]
        if line.strip() != ast.get_source_segment(content, node) or line.startswith((" ", "\t")):
            continue
        for alias in node.names:
            bound = alias.asname or alias.name
            if (not bound.isidentifier() or bound in used or alias.name in namespace
                    or len(_module_import_bindings(tree).get(bound, [])) != 1):
                continue
            if any(isinstance(n, ast.Constant) and isinstance(n.value, str) and
                   re.search(r"\b" + re.escape(bound) + r"\b", n.value) for n in ast.walk(tree)):
                continue
            loc = re.escape(_rel(path)) + ":" + str(node.lineno)
            failure = re.escape(f"ImportError: cannot import name '{alias.name}' from '{node.module}'")
            if not re.search(r"(?m)^" + loc + r":(?: in [^\n]*)?\n\s*" + re.escape(line.strip())
                             + r"\s*\nE\s+" + failure, log.replace("\\", "/")):
                continue
            node.names.remove(alias)
            lines[node.lineno - 1] = ast.unparse(node) + "\n" if node.names else "\n"
            return "".join(lines), {"action": "remove_unavailable_unused_import", "path": path,
                                    "name": bound, "line": node.lineno, "module": node.module,
                                    "reason": f"内建模块 {node.module} 未导出 {alias.name}，当前测试未使用此绑定"}
    return None


def validate_repair_candidate(original_files: list[dict[str, Any]], candidate_files: list[dict[str, Any]],
                              *, project_index: Mapping[str, Any] | None = None,
                              project_dir: str | Path | None = None,
                              allow_import_module_rewrite: bool = False, import_log: str = "") -> dict[str, Any]:
    """校验修复候选：保护直接/间接预期值、参数化数据、fixture、辅助函数、类/模块常量、import 绑定与测试输入；无法证明安全性时转人工确认。

    allow_import_module_rewrite 仅由确定性修复（正确的模块路径纠正）传入；模型/外部修复不得改绑既有 import。
    模型修复的通用约定：允许“新增未绑定 import”（补缺失依赖），但既有 import 绑定不得替换/重命名/删除。
    """
    reasons: list[str] = []
    manual_reasons: list[str] = []
    orig_map = {_rel(f["path"]): str(f.get("content") or "") for f in original_files}
    cand_map = {_rel(f["path"]): str(f.get("content") or "") for f in candidate_files}
    if set(orig_map) != set(cand_map):
        missing = sorted(set(orig_map) - set(cand_map))
        extra = sorted(set(cand_map) - set(orig_map))
        reasons.append(f"修复必须保留原测试文件集合且不新增/改名文件（缺失：{missing or '无'}；新增：{extra or '无'}）。")
        return {"ok": False, "safety_proven": False, "requires_manual_confirmation": False,
                "reasons": reasons, "checks": {"file_set_preserved": False}}

    # 规则 11：严禁通过修改被测业务源码（SUT）来“修复”测试失败
    sut_files: set[str] = set()
    if isinstance(project_index, Mapping):
        for m_info in (project_index.get("modules") or {}).values():
            if isinstance(m_info, Mapping) and m_info.get("path"):
                sut_files.add(_rel(str(m_info["path"])))
    if project_dir and Path(project_dir).is_dir():
        try:
            from . import coverage_contribution as cc
            for cand_path in cand_map:
                if cand_path in sut_files or not cc._is_test_rel_path(cand_path):
                    # 允许 tests/ 目录下文件或文件名显式为测试的文件；拒绝 src/ 等业务源码路径
                    if cand_path in sut_files or cand_path.startswith("src/main/") or (
                        cand_path.startswith("src/") and not cc._is_test_rel_path(cand_path)
                    ):
                        reasons.append(f"{cand_path}: 严禁修改被测业务源码修复测试失败。")
        except Exception:  # noqa: BLE001
            pass

    checks: dict[str, Any] = {"file_set_preserved": True, "files": {}}
    for path, old_content in orig_map.items():
        new_content = cand_map[path]
        lang = _language(path)
        file_check: dict[str, Any] = {"language": lang}
        if lang == "python":
            try:
                old_tree = ast.parse(old_content)
                new_tree = ast.parse(new_content)
            except SyntaxError as exc:
                reasons.append(f"{path}: 修复后存在语法错误（第 {exc.lineno} 行）：{exc.msg}")
                checks["files"][path] = {"syntax_ok": False}
                continue

            old_mod = _extract_module_semantic_bindings(old_tree)
            new_mod = _extract_module_semantic_bindings(new_tree)

            # 保护模块级常量 / 全局预期数据
            for cname, old_val in old_mod["module_consts"].items():
                if cname.startswith("__fixture__.") or cname.startswith("__helper__."):
                    continue
                if new_mod["module_consts"].get(cname) != old_val:
                    reasons.append(f"{path}: 修复修改或删除了模块常量/类属性 {cname} 中的预期或输入值（禁止）。")

            # 保护 fixture 中的预期数据
            if old_mod["fixtures"] != new_mod["fixtures"]:
                changed_fx = sorted(
                    k for k in (set(old_mod["fixtures"]) | set(new_mod["fixtures"]))
                    if old_mod["fixtures"].get(k) != new_mod["fixtures"].get(k)
                )
                reasons.append(f"{path}: 修复修改或删除了 fixture 定义中的测试数据/预期值（禁止）：{', '.join(changed_fx)}。")

            # 保护辅助函数与辅助类产生的预期值/输入数据
            if old_mod["helpers"] != new_mod["helpers"]:
                changed_hp = sorted(
                    k for k in (set(old_mod["helpers"]) | set(new_mod["helpers"]))
                    if old_mod["helpers"].get(k) != new_mod["helpers"].get(k)
                )
                reasons.append(f"{path}: 修复修改了测试辅助函数/辅助类（无法证明预期值未被篡改，禁止自动采用）：{', '.join(changed_hp)}。")
                manual_reasons.append(f"{path}: helper changed ({', '.join(changed_hp)})")

            # 保护既有 import 绑定：防止把被测函数改绑到其他函数/Mock（如 from x import divide as add）。
            # 允许新增不重名的 import（补缺失依赖）；仅确定性修模块路径时允许模块路径变化、绑定结构不变。
            old_imports = _module_import_bindings(old_tree)
            new_imports = _module_import_bindings(new_tree)
            removable = _unused_failed_import(old_content, path, import_log) if allow_import_module_rewrite else None
            for bname, old_sigs in old_imports.items():
                if removable and removable[0] == new_content and removable[1]["name"] == bname:
                    continue
                new_sigs = new_imports.get(bname)
                if new_sigs == old_sigs:
                    continue
                if (allow_import_module_rewrite and new_sigs and len(new_sigs) == len(old_sigs)
                        and all(_import_sig_structure(a) == _import_sig_structure(b)
                                for a, b in zip(old_sigs, new_sigs))):
                    continue
                reasons.append(
                    f"{path}: 修复修改/删除/重绑定了既有 import 绑定 {bname}（原始来源 {old_sigs} -> 新来源 {new_sigs}，"
                    "无法证明测试仍调用同一被测符号，禁止自动采用）。")
                manual_reasons.append(f"{path}: existing import binding changed for {bname}")
            for bname, new_sigs in new_imports.items():
                if bname in old_imports:
                    continue
                if bname in old_mod["module_consts"] or bname in old_mod["fixtures"] or bname in old_mod["helpers"]:
                    reasons.append(
                        f"{path}: 修复新增 import 绑定 {bname} 与既有模块常量/辅助定义同名（可能遮蔽被测符号，禁止自动采用）。")
                    manual_reasons.append(f"{path}: new import shadows existing module name {bname}")
                    continue
                for sig in new_sigs:
                    if sig.startswith("star:"):
                        reasons.append(
                            f"{path}: 修复新增通配 import（from ... import *），可能批量遮蔽名称，无法证明安全（禁止自动采用）。")
                        manual_reasons.append(f"{path}: star import added")
                    elif sig.startswith("from:"):
                        parts = sig.split(":", 3)
                        imported_sym = parts[3] if len(parts) > 3 else ""
                        if bname != imported_sym:
                            reasons.append(
                                f"{path}: 修复新增别名 import 绑定 {bname} 指向 {imported_sym}（重命名导入可能用其他符号冒充"
                                "被测目标，禁止自动采用）。")
                            manual_reasons.append(f"{path}: aliased new import {bname}<-{imported_sym}")

            # 保护模块级新增赋值/属性写入/可执行语句（如 add = lambda...、calc.add = MagicMock()、mock.patch(...)）
            old_assign_names = _module_assign_target_names(old_tree)
            new_assign_names = _module_assign_target_names(new_tree)
            added_assign = sorted(new_assign_names - old_assign_names)
            if added_assign:
                reasons.append(
                    f"{path}: 修复新增模块级赋值/属性写入 {added_assign}（可能遮蔽被测符号或改写测试执行环境，禁止自动采用）。")
                manual_reasons.append(f"{path}: new module-level assignments {added_assign}")
            if _module_other_statement_dumps(old_tree) != _module_other_statement_dumps(new_tree):
                reasons.append(
                    f"{path}: 修复修改/新增了模块级可执行语句（属性打补丁、条件执行或环境改写等，无法证明语义保持，禁止自动采用）。")
                manual_reasons.append(f"{path}: module-level non-definition statements changed")

            old_tests = _python_test_entries(old_tree)
            new_tests = _python_test_entries(new_tree)
            removed = sorted(set(old_tests) - set(new_tests))
            if removed:
                reasons.append(f"{path}: 修复删除了原有测试函数：{', '.join(removed)}。")

            for test_name, old_info in old_tests.items():
                new_info = new_tests.get(test_name)
                if new_info is None:
                    continue
                # 保护测试函数参数列表与默认值
                if new_info["params"] != old_info["params"] or new_info["param_defaults"] != old_info["param_defaults"]:
                    reasons.append(f"{path}: 测试 {test_name} 的参数列表或默认参数值被修改/删除（禁止）。")
                # 保护参数化测试数据 (@pytest.mark.parametrize 等)
                if new_info["parametrize"] != old_info["parametrize"]:
                    reasons.append(f"{path}: 测试 {test_name} 的参数化测试数据（parametrize）预期值或输入被修改/删除（禁止）。")
                # 保护局部变量绑定（防止 expected = 3 -> expected = 4 等间接预期值或局部变量输入篡改）
                if new_info["local_assignments"] != old_info["local_assignments"]:
                    reasons.append(
                        f"{path}: 测试 {test_name} 的局部变量赋值/间接预期值被修改（如 expected 值或输入变量变更，禁止自动采用）。"
                    )
                    manual_reasons.append(f"{path}::{test_name}: local variable assignment modified")
                # 保护被测调用输入参数（防止 add(1, 2) -> add(2, 2) 通过改输入凑过失败断言）
                if new_info["call_args"] != old_info["call_args"]:
                    reasons.append(
                        f"{path}: 测试 {test_name} 的调用输入参数或字面量被修改（防止通过修改测试输入规避失败，禁止自动采用）。"
                    )
                    manual_reasons.append(f"{path}::{test_name}: call arguments modified")
                # 保护测试函数内部的函数级 import（防止局部重绑定被测符号）
                if new_info.get("local_imports") != old_info.get("local_imports"):
                    reasons.append(
                        f"{path}: 测试 {test_name} 内新增/修改/删除了函数级 import（可能局部重绑定被测符号，禁止自动采用）。"
                    )
                    manual_reasons.append(f"{path}::{test_name}: local imports modified")

                old_counts: dict[tuple[str, tuple[str, ...]], int] = {}
                for entry in old_info["entries"]:
                    old_counts[entry] = old_counts.get(entry, 0) + 1
                new_counts: dict[tuple[str, tuple[str, ...]], int] = {}
                for entry in new_info["entries"]:
                    new_counts[entry] = new_counts.get(entry, 0) + 1
                missing_sigs = [f"{sig}@{'/'.join(ctx) or 'top'}"
                                for (sig, ctx), cnt in old_counts.items() if new_counts.get((sig, ctx), 0) < cnt]
                if missing_sigs:
                    reasons.append(
                        f"{path}: 测试 {test_name} 的断言被删除、直接或间接预期值被修改、输入被改动或被移入条件/异常处理/嵌套上下文（禁止）：{missing_sigs[:2]}。")
                if int(new_info.get("early_exits") or 0) > int(old_info.get("early_exits") or 0):
                    reasons.append(f"{path}: 测试 {test_name} 新增了 return 提前返回（可能屏蔽后续断言）。")

            old_triv = _count_trivial_assertions(old_content, lang)
            new_triv = _count_trivial_assertions(new_content, lang)
            if new_triv > old_triv:
                reasons.append(f"{path}: 修复新增恒真断言（assert True / 1 == 1 等无效断言）。")
            old_skip = _count_skips(old_content, tree=old_tree)
            new_skip = _count_skips(new_content, tree=new_tree)
            if new_skip > old_skip:
                reasons.append(f"{path}: 修复新增了 skip/xfail/only 标记（禁止跳过失败测试）。")
            old_analysis = od.analyze_python_test_content(old_content, test_path=path, project_index=project_index,
                                                          project_dir=project_dir)
            analysis = od.analyze_python_test_content(new_content, test_path=path, project_index=project_index,
                                                      project_dir=project_dir)
            old_codes, new_codes = _issue_counter(old_analysis), _issue_counter(analysis)
            for code in sorted(_FORBIDDEN_NEW_ISSUE_CODES):
                if new_codes.get(code, 0) > old_codes.get(code, 0):
                    reasons.append(f"{path}: 修复新增静态问题 {code}（{old_codes.get(code, 0)} -> {new_codes.get(code, 0)}）。")
            if int(analysis.get("valid_test_count") or 0) < int(old_analysis.get("valid_test_count") or 0):
                reasons.append(f"{path}: 修复后有效测试数减少（{old_analysis.get('valid_test_count')} -> {analysis.get('valid_test_count')}）。")
            file_check.update({
                "syntax_ok": True, "old_test_count": len(old_tests), "new_test_count": len(new_tests),
                "assertions_preserved": not any(("断言" in r) or ("测试函数" in r) or ("提前返回" in r) or ("预期值" in r) for r in reasons),
                "trivial_assertions": new_triv, "skip_markers": new_skip,
                "static_analysis": {"issue_codes": sorted({i["code"] for i in analysis["issues"]}),
                                    "valid_test_count": analysis["valid_test_count"]},
            })
        else:
            # 非 Python（Java / JS / TS 等）：不具备完整 AST 语义等价证明能力时采取保守策略：
            # 1) 完全不变或仅补全/修正顶层 import/require 模块路径且测试主体与断言一字未改 → 可证明安全；
            # 2) 任何对测试主体、局部变量、输入、断言或辅助代码的改动 → 不声称已证明语义等价，拒绝自动采用并转待人工确认候选！
            def test_decl_count(text: str) -> int:
                if lang == "java":
                    return len(re.findall(r"@Test\b", text))
                return len(re.findall(r"\b(?:it|test)\s*\(\s*['\"`]", text)) + len(re.findall(r"@Test\b", text))
            def assert_count(text: str) -> int:
                if lang == "java":
                    return len(re.findall(r"\bassert[A-Z]\w*\s*\(|\bAssertions\.\w+\s*\(|\bassert\s+", text))
                return len(re.findall(r"\bexpect\s*\(|\bassert(?:\.\w+)?\s*\(", text))
            old_tests, new_tests = test_decl_count(old_content), test_decl_count(new_content)
            old_asserts, new_asserts = assert_count(old_content), assert_count(new_content)
            if new_tests < old_tests:
                reasons.append(f"{path}: 修复删除了测试用例（{old_tests} -> {new_tests}）。")
            if new_asserts < old_asserts:
                reasons.append(f"{path}: 修复减少了断言数量（{old_asserts} -> {new_asserts}）。")
            old_lits = _non_python_assertion_literals(old_content)
            new_lits = _non_python_assertion_literals(new_content)
            changed_lits = [tok for tok, cnt in old_lits.items() if new_lits.get(tok, 0) < cnt]
            if changed_lits:
                reasons.append(f"{path}: 断言中的预期字面量被修改或删除（禁止）：{changed_lits[:5]}。")
            if _count_trivial_assertions(new_content, lang) > _count_trivial_assertions(old_content, lang):
                reasons.append(f"{path}: 修复新增恒真断言。")
            if _count_skips(new_content) > _count_skips(old_content):
                reasons.append(f"{path}: 修复新增 skip/only/ignore 标记。")
            balance = od._bracket_balance(new_content)
            if not balance.get("balanced"):
                reasons.append(f"{path}: 修复后括号/字符串不平衡。")
            if old_content != new_content:
                old_body = _strip_import_only_lines_non_python(old_content, lang)
                new_body = _strip_import_only_lines_non_python(new_content, lang)
                if old_body != new_body:
                    msg = (
                        f"{path}: {lang} 语言缺少充分 AST 语义等价证明能力，检测到非 import 测试主体修改；"
                        "采取保守策略不自动采纳，仅保留为待人工确认候选。"
                    )
                    reasons.append(msg)
                    manual_reasons.append(msg)
            file_check.update({"syntax_ok": bool(balance.get("balanced")), "old_test_count": old_tests,
                               "new_test_count": new_tests, "old_assertions": old_asserts,
                               "new_assertions": new_asserts,
                               "expectation_literals_preserved": not changed_lits,
                               "conservative_non_python_policy": True})
        checks["files"][path] = file_check
    ok = not reasons
    # 语法合法且未删测试/加 skip/恒真断言，但因无法证明语义安全性被拦下的候选 → 归档为待人工确认候选
    hard_violation = any(
        any(kw in r for kw in ("语法错误", "删除了原有测试", "删除了测试用例", "恒真断言", "skip", "修改被测业务源码", "文件集合", "括号/字符串不平衡"))
        for r in reasons
    )
    requires_manual = (not ok) and (not hard_violation)
    return {
        "ok": ok,
        "safety_proven": ok,
        "requires_manual_confirmation": requires_manual,
        "manual_confirmation_reasons": manual_reasons or (reasons if requires_manual else []),
        "reasons": reasons,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 从原始 attempt 提取执行结果与分类
# ---------------------------------------------------------------------------

def summarize_attempt_execution(attempt: str | Path, *, project_index: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """读取一个 attempt 的 execution_summary，给出计数/覆盖率/错误分类（只读）。"""
    runner = _runner()
    attempt = Path(attempt)
    summary_path = attempt / "execution_summary.json"
    summary = runner.read_json(summary_path) if summary_path.is_file() else {}
    stages = summary.get("stages") or {}
    metrics = summary.get("metrics") or {}
    settings = summary.get("settings") or {}
    test_stage = stages.get("生成后测试") or {}
    log_text = ""
    log_rel = str(test_stage.get("log") or "")
    if log_rel:
        log_path = attempt / log_rel
        if log_path.is_file():
            try:
                log_text = runner.read_source(log_path)[0][:400_000]
            except Exception:  # noqa: BLE001
                log_text = ""
    analysis = runner.analyze_test_counts(metrics)
    counts = analysis.get("counts")
    if counts is None:
        counts = None
    coverage = runner._coverage_from_metrics(metrics) if metrics else {
        "line_covered": 0, "line_total": 0, "branch_covered": 0, "branch_total": 0, "reports": []}
    status = str(test_stage.get("status") or "")
    exit_code = test_stage.get("exit_code")
    classification = ec.classify_execution(
        framework=str(settings.get("framework") or ""),
        exit_code=exit_code,
        log_text=log_text,
        test_counts=counts,
        timed_out=(status == "超时"),
        command_missing=(status == "无法启动"),
        project_index=project_index,
    )
    norm_counts = classification.get("counts") or counts or {"total": 0, "passed": 0, "failed": 0,
                                                               "errors": 0, "skipped": 0}
    total = int(norm_counts.get("total") or 0)
    passed = int(norm_counts.get("passed") or 0)
    failed = int(norm_counts.get("failed") or 0) + int(norm_counts.get("errors") or 0)
    pass_rate = round(passed / total, 6) if total > 0 else None
    return {
        "attempt": attempt.name,
        "attempt_dir": str(attempt.resolve()),
        "test_log": log_rel,
        "test_diagnosis": test_stage.get("diagnosis") or status or "",
        "exit_code": exit_code,
        "counts": {"total": total, "passed": passed, "failed": failed,
                   "skipped": int(norm_counts.get("skipped") or 0),
                   "errors": int(norm_counts.get("errors") or 0)},
        "passed": passed, "total": total, "failed": failed,
        "pass_rate": pass_rate,
        "coverage": {
            "line_covered": int(coverage.get("line_covered") or 0),
            "line_total": int(coverage.get("line_total") or 0),
            "branch_covered": int(coverage.get("branch_covered") or 0),
            "branch_total": int(coverage.get("branch_total") or 0),
            "line_percent": (round(100.0 * coverage["line_covered"] / coverage["line_total"], 2)
                             if coverage.get("line_total") else None),
            "branch_percent": (round(100.0 * coverage["branch_covered"] / coverage["branch_total"], 2)
                               if coverage.get("branch_total") else None),
            "reports": list(coverage.get("reports") or []),
        },
        "classification": classification,
        "log_text_sha256": _sha256_text(log_text) if log_text else "",
        "stages": {k: {"diagnosis": v.get("diagnosis"), "status": v.get("status"),
                       "exit_code": v.get("exit_code"), "log": v.get("log") or ""}
                   for k, v in stages.items() if isinstance(v, dict)},
        "settings_framework": str(settings.get("framework") or ""),
    }


# ---------------------------------------------------------------------------
# 独立复测执行（test + coverage，独立 attempt 目录，不覆盖原稿）
# ---------------------------------------------------------------------------

def _new_repair_attempt_dir(output: Path, round_index: int) -> Path:
    attempts = output / "attempts"
    attempts.mkdir(parents=True, exist_ok=True)
    number = round_review.next_attempt_number(attempts)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"run-{number:03d}-repair-{round_index:02d}-{stamp}"
    suffix = 1
    while True:
        candidate = attempts / (base if suffix == 1 else f"{base}-{suffix}")
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            suffix += 1


def execute_repair_candidate(output: str | Path, files: list[dict[str, Any]], *, round_index: int,
                             round_label: str, settings: Mapping[str, Any],
                             staged: str | Path | None = None,
                             project_index: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """在独立执行副本中运行候选测试（test + coverage），返回 attempt 路径与结构化结果。"""
    runner = _runner()
    output = Path(output).resolve()
    staged = Path(staged) if staged is not None else runner.project_snapshot_path(output)
    settings_run = dict(settings)
    attempt = _new_repair_attempt_dir(output, round_index)
    inputs = attempt / "inputs"
    inputs.mkdir()
    for name in ("prompt.txt", "requirements.txt", "run.json", "model_reply.txt", "project_inventory.json",
                 "project_plan.json", "generated_files.json", "context_selection.json", "batch_results.json",
                 "repair_report.json", "output_diagnostics.json"):
        src = output / name
        if src.is_file():
            shutil.copy2(src, inputs / name)
    executed = attempt / "executed_tests"
    executed.mkdir()
    hashes: dict[str, str] = {}
    for item in files:
        rel = runner.relative_path(item["path"])
        dst = executed / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = str(item.get("content") or "").encode("utf-8")
        dst.write_bytes(data)
        hashes[rel.as_posix()] = hashlib.sha256(data).hexdigest()
    (attempt / "generated_files.json").write_text(json.dumps(sorted(hashes), ensure_ascii=False), encoding="utf-8")
    hashes = dict(sorted(hashes.items()))
    runner.save_json(attempt / "repair_execution_meta.json", {
        "schema_version": SCHEMA_VERSION, "round_index": round_index, "round_label": round_label,
        "test_version": f"repair-{round_index:02d}", "executed_sha256": hashes,
        "files": sorted(hashes), "note": "自动修复候选独立复测；不与原始生成稿/人工核验稿混用。"})

    started = time.monotonic()
    stages: dict[str, Any] = {}
    artifacts: list[str] = []
    metrics: dict[str, Any] = {}
    coverage_ok = True
    test_scope = "all"
    runner.clear_reports  # noqa: B018 - 确认模块可用
    with runner.execution_project(staged, attempt, settings_run, executed) as project:
        if str(settings_run.get("framework") or "") == "Java / Maven / JUnit":
            generated_tests = runner.java_generated_tests(hashes)
            if generated_tests:
                try:
                    runner.configure_surefire(project, generated_tests)
                    test_scope = "generated_only"
                except Exception:  # noqa: BLE001
                    test_scope = "unverified"
        for key, title in (("test", "生成后测试"), ("coverage", "覆盖率")):
            command = runner.expand_command(settings_run.get(key + "_command") or [], settings_run)
            if not command:
                if key == "coverage":
                    stages[title] = {"status": "已跳过", "exit_code": None, "diagnosis": "未配置覆盖率命令",
                                     "log": "", "command": []}
                continue
            phase = attempt / key
            if key == "coverage" and not coverage_ok:
                phase.mkdir()
                (phase / "command.log").write_text(
                    "生成后测试未编译或未启动，跳过覆盖率；避免重复编译失败。\n", encoding="utf-8")
                stages[title] = {"status": "已跳过", "exit_code": None, "diagnosis": "测试阶段失败，跳过覆盖率",
                                 "log": "command.log", "command": command}
                continue
            result, names = runner.run_stage_in_project(
                project, phase, command, settings_run,
                timeout=runner.phase_timeout(settings_run, key),
                continue_on_failure=(key == "coverage"))
            paths = [key + "/" + n for n in names]
            artifacts.extend(paths)
            current = runner.report_metrics(attempt, paths, (), pytest_observations=result.get("pytest_observations", ()))
            metrics.update(current)
            log = phase / result["log"]
            if key == "test" and not any("test_counts" in report or report.get("invalid_test_counts")
                                         for report in current.values()):
                try:
                    text = runner.read_source(log)[0]
                except Exception:  # noqa: BLE001
                    text = ""
                analysis = runner.analyze_text_test_counts(text)
                if analysis.get("status") == "ok":
                    current["test/stdout-summary"] = {"type": "文本汇总", "test_counts": analysis["counts"],
                                                      "test_cases": [], "aggregate": True}
                    metrics["test/stdout-summary"] = current["test/stdout-summary"]
            diagnosis, detail = runner.diagnose_test(result, log, current)
            if key == "test":
                coverage_ok = (result.get("exit_code") is not None
                               and diagnosis not in {"编译或语法失败", "无法启动", "超时", "已跳过"})
            result.update({"diagnosis": diagnosis, "key_error": detail, "command": command,
                           "log": log.relative_to(attempt).as_posix(),
                           "wall_seconds": round(time.monotonic() - started, 3)})
            stages[title] = result

    summary = {
        "model": settings_run.get("model") or "", "test_version": f"repair-{round_index:02d}",
        "template": runner.template_fingerprint(), "executed_sha256": hashes,
        "executed_versions": {name: f"repair-{round_index:02d}" for name in hashes},
        "generated_test_classes": runner.java_generated_tests(hashes),
        "test_scope": test_scope,
        "stages": stages, "artifacts": artifacts, "metrics": metrics,
        "wall_seconds": round(time.monotonic() - started, 3), "repair_round": round_label,
    }
    runner.save_json(attempt / "execution_summary.json", summary)
    try:
        _focus = list(settings_run.get("focus_files") or [])
        _evidence = runner.feedback_evidence(attempt, staged, _focus)
        runner.save_json(attempt / "feedback.json", _evidence)
    except Exception:  # noqa: BLE001 - 覆盖率逐文件证据失败不影响修复复测结果
        pass
    execution = summarize_attempt_execution(attempt, project_index=project_index)
    runner.save_json(attempt / "repair_classification.json", {
        "schema_version": SCHEMA_VERSION, "round_index": round_index, "round_label": round_label,
        **execution,
    })
    return {"attempt": attempt, "attempt_name": attempt.name, "execution": execution,
            "stages": stages, "metrics": metrics, "wall_seconds": summary["wall_seconds"]}


def _confirmed_existing_skips(result, staged, settings, files):
    """An import error stopped collection. Compare the full project with a clean run.

    Every pre-existing case must have the same identity and outcome. Every
    generated file must contribute passing cases and no skips or errors.
    """
    from collections import Counter
    runner = _runner()
    def cases(metrics):
        reports = [v for k, v in metrics.items() if k.startswith("test/") and "test_cases" in v]
        if len(reports) != 1 or reports[0].get("invalid_test_counts"):
            return []
        counts = runner.analyze_test_counts(metrics).get("counts") or {}
        rows = [(_rel(c.get("file") or ""), c.get("classname"), c.get("name"), c.get("outcome"))
                for c in reports[0]["test_cases"]]
        if (not rows or any(not r[0] or not r[2] or r[3] not in ("passed", "skipped") for r in rows)
                or any(counts.get(k) != sum(r[3] == k for r in rows) for k in ("skipped", "passed"))):
            return []
        return rows
    rows = cases(result["metrics"])
    paths = {_rel(f["path"]) for f in files}
    added = [r for r in rows if r[0] in paths]
    if not added or {r[0] for r in added} != paths or any(r[3] != "passed" for r in added):
        return False
    root = result["attempt"] / "skip_baseline"
    root.mkdir()
    command = result["stages"]["生成后测试"]["command"]
    executed, names = runner.execute_stage(staged, root / "test", command, settings,
                                            timeout=runner.phase_timeout(settings, "test"))
    if executed["exit_code"] != 0:
        return False
    raw = runner.report_metrics(root, ["test/" + n for n in names],
                                pytest_observations=executed.get("pytest_observations", ()))
    baseline = cases(raw)
    return bool(baseline and Counter(baseline) == Counter(r for r in rows if r[0] not in paths))


def _is_improvement(prev: Mapping[str, Any], new: Mapping[str, Any]) -> tuple[bool, str]:
    """只有在不丢失用例、不增加跳过、且通过/失败证据真实改善时才采用候选（防止丢测试或 skip 伪造通过）。"""
    pp, np_ = int(prev.get("passed") or 0), int(new.get("passed") or 0)
    pt, nt = int(prev.get("total") or 0), int(new.get("total") or 0)
    pf, nf = int(prev.get("failed") or 0), int(new.get("failed") or 0)
    ps = int((prev.get("counts") or {}).get("skipped") or 0)
    ns = int((new.get("counts") or {}).get("skipped") or 0)
    prev_cat = (prev.get("classification") or {}).get("category")
    new_cat = (new.get("classification") or {}).get("category")
    if nt < pt:
        return False, f"修复后收集到的测试总数减少（{pt} → {nt}），拒绝采用（防止丢失/取消收集测试）。"
    if ns > ps:
        return False, f"修复后跳过用例增加（{ps} → {ns}），拒绝采用（禁止用 skip 伪造通过）。"
    if pf and nf > pf:
        return False, "候选稿增加了失败或错误，保留原稿供核对。"
    if new_cat == "skipped" or new_cat == "no_tests_collected":
        return False, "修复后未形成有效通过证据（全部跳过/未收集到测试），拒绝采用。"
    if new_cat == "passed" and prev_cat != "passed":
        if np_ > 0 and nf == 0 and nt >= pt and ns <= ps:
            return True, "修复后测试全部通过"
        return False, "修复后类别虽为通过但未确认有效通过用例数，拒绝采用。"
    if np_ > pp and nt >= pt and ns <= ps:
        return True, f"通过用例数增加（{pp} → {np_}）"
    if np_ == pp and nt >= pt and ns <= ps and nf < pf:
        return True, f"失败用例数减少（{pf} → {nf}）"
    if np_ == pp and nt >= pt and ns <= ps \
            and prev_cat in {"collection_error", "syntax_error", "compile_error", "no_tests_collected"} \
            and new_cat not in {"collection_error", "syntax_error", "compile_error", "no_tests_collected",
                                "skipped", "no_tests_collected", "passed"}:
        return True, f"错误类别改善（{prev_cat} → {new_cat}）"
    if np_ == pp and nf == pf and nt > pt and np_ > 0 and ns <= ps:
        return True, f"新增有效通过用例（总数 {pt} → {nt}）"
    return False, "修复后未观察到通过率/错误类别改善，拒绝采用（保持上一版本）"


def _verify_transitions(previous, candidate, counts, entry, decision):
    """A net increase in passed tests must never hide a previous regression."""
    if not decision[0] or not counts.get("total"):
        # Import/collection repairs may have no prior executable cases.
        return decision
    delta = round_review.attempt_delta(previous, candidate)
    entry["case_delta"] = delta
    if (delta.get("state") != "matched" or delta["before"] != counts["total"]
            or delta["before_passed"] != counts.get("passed")):
        return False, "逐例证据不完整，无法核实原用例，保留候选供人工核对。"
    for key, label in (("regressed", "原通过转失败"), ("missing_passed", "原通过未匹配"),
                       ("now_skipped", "原通过转跳过"), ("missing_other", "其他用例未匹配"),
                       ("failed_to_skipped", "原失败转跳过"), ("skipped_to_failed", "跳过转失败"),
                       ("new_failed", "新增失败"), ("new_skipped", "新增跳过")):
        n = delta["groups"][key]["count"]
        if n:
            return False, f"{label} {n} 条，保留原稿，候选稿需人工核对。"
    return decision


def _snippet_log(execution: Mapping[str, Any], log_path: Path | None) -> str:
    """给模型修复提示词使用的精简失败证据。"""
    diag = (execution.get("classification") or {}).get("diagnostics") or []
    lines = []
    for d in diag[:20]:
        bits = [str(d.get("test") or "")]
        if d.get("line"):
            bits.append(f"line {d['line']}")
        if d.get("exception"):
            bits.append(str(d["exception"]))
        if d.get("message"):
            bits.append(str(d["message"])[:240])
        lines.append(" | ".join(b for b in bits if b))
    if not lines and log_path is not None and log_path.is_file():
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
            lines = tail
        except OSError:
            pass
    return "\n".join(lines)


def build_repair_prompt(*, original_prompt: str, files: list[dict[str, Any]],
                        execution: Mapping[str, Any], static_analysis: Mapping[str, Any] | None,
                        attempt_log_path: Path | None = None) -> str:
    cls = execution.get("classification") or {}
    static_lines: list[str] = []
    if static_analysis:
        for a in static_analysis.get("analysis") or static_analysis.get("analyses") or []:
            for issue in (a.get("issues") or []):
                static_lines.append(f"- [{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}")
    file_blocks = "\n\n".join(
        f"=== FILE: {_rel(f['path'])} ===\n{f.get('content', '')}" for f in files)
    return (
        "你是测试修复助手。下面的测试文件由模型生成，但执行失败或静态校验存在问题。"
        "请只修复测试代码本身，使其能够编译/收集并正确验证被测项目的公开 API。\n"
        "严格规则（违反将被平台拒绝）：\n"
        "1. 只允许修改下列测试文件；不得修改被测业务源码，不得新增或改名测试文件。\n"
        "2. 必须保留全部已有测试函数（不得删除、注释、重命名或跳过/xfail 任何测试）。\n"
        "3. 不得修改/删弱任何断言的预期值；不得新增 assert True 等恒真断言。\n"
        "4. 依据下面的执行错误与项目源码上下文修正 import、模块路径、函数/类/方法名、参数与语法。\n"
        "5. 仅返回 JSON 对象 {\"files\": [{\"path\": \"...\", \"content\": \"完整测试文件内容\"}]}，"
        "包含全部原文件路径。\n\n"
        f"执行失败分类：{cls.get('category')}（{cls.get('category_label')}）\n"
        f"摘要：{cls.get('summary')}\n"
        f"通过数：{execution.get('passed')}/{execution.get('total')}；失败数：{execution.get('failed')}\n"
        "失败证据：\n" + (_snippet_log(execution, attempt_log_path) or "（无逐条诊断）") + "\n\n"
        "静态校验问题：\n" + ("\n".join(static_lines) or "（无）") + "\n\n"
        "当前测试文件：\n" + file_blocks + "\n\n"
        "原始任务与项目源码上下文（如过长请只保留必要部分）：\n" + str(original_prompt or "")[:20000] + "\n"
    )


def _read_original_files(output: Path, attempt: Path, settings: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    runner = _runner()
    warnings: list[str] = []
    names: list[str] = []
    for source in (attempt / "inputs" / "generated_files.json", output / "generated_files.json"):
        if source.is_file():
            try:
                data = runner.read_json(source)
                if isinstance(data, list) and data:
                    names = [str(_rel(x)) for x in data]
                    break
            except Exception:  # noqa: BLE001
                pass
    files: list[dict[str, Any]] = []
    for name in names:
        for root in (attempt / "executed_tests", output / "generated_tests"):
            path = root / name
            if path.is_file():
                try:
                    content = path.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError) as exc:
                    warnings.append(f"无法读取原始测试文件 {name}: {exc}")
                    continue
                files.append({"path": name, "content": content})
                break
        else:
            warnings.append(f"原始测试文件缺失：{name}")
    return files, warnings


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def _repair_policy(settings: Mapping[str, Any]) -> dict[str, Any]:
    enabled = settings.get("v35_repair_enabled", True)
    deterministic = settings.get("v35_deterministic_repair", True)
    raw_rounds = settings.get("v35_model_repair_rounds", DEFAULT_MODEL_REPAIR_ROUNDS)
    try:
        rounds = int(raw_rounds) if raw_rounds is not None else DEFAULT_MODEL_REPAIR_ROUNDS
    except (TypeError, ValueError):
        rounds = DEFAULT_MODEL_REPAIR_ROUNDS
    rounds = max(0, min(HARD_MAX_MODEL_REPAIR_ROUNDS, rounds))
    try:
        wall_budget = float(settings.get("v35_repair_time_budget_seconds", DEFAULT_REPAIR_WALL_BUDGET_SECONDS))
    except (TypeError, ValueError):
        wall_budget = float(DEFAULT_REPAIR_WALL_BUDGET_SECONDS)
    try:
        token_budget = int(settings.get("v35_repair_token_budget", DEFAULT_REPAIR_TOKEN_BUDGET))
    except (TypeError, ValueError):
        token_budget = DEFAULT_REPAIR_TOKEN_BUDGET
    # 纯断言失败默认不进入自动模型修复：自动修改断言预期值被禁止，需人工/新任务基于需求判断；
    # 如调用方显式允许（v35_model_repair_assertion_failures=true）才尝试，且仍受预期值保护校验约束。
    assertion_repair = settings.get("v35_model_repair_assertion_failures", False)
    if assertion_repair is None:
        assertion_repair = False
    elif type(assertion_repair) is not bool:
        raise ValueError("v35_model_repair_assertion_failures 必须为严格布尔值。")
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("v35_repair_enabled 必须为严格布尔值。")
    if deterministic is not None and type(deterministic) is not bool:
        raise ValueError("v35_deterministic_repair 必须为严格布尔值。")
    return {"enabled": True if enabled is None else enabled,
            "deterministic_repair": True if deterministic is None else deterministic,
            "max_model_rounds": rounds, "model_rounds_hard_cap": HARD_MAX_MODEL_REPAIR_ROUNDS,
            "wall_budget_seconds": wall_budget, "token_budget": token_budget,
            "model_repair_assertion_failures": assertion_repair}


def run_repair_rounds(output: str | Path, attempt: str | Path, *, settings: Mapping[str, Any],
                      staged: str | Path | None = None, model_callback: Callable[[str, dict], dict] | None = None,
                      original_prompt: str = "", project_index: Mapping[str, Any] | None = None,
                      mutable_state: dict[str, Any] | None = None) -> dict[str, Any]:
    """执行完整修复流程并返回/落盘 repair_report（不抛出普通修复错误，不影响原始结果）。"""
    runner = _runner()
    output = Path(output).resolve()
    attempt = Path(attempt).resolve()
    settings = dict(settings)
    policy = _repair_policy(settings)
    state = mutable_state if isinstance(mutable_state, dict) else {}
    report_path = output / "repair" / "repair_report.json"
    started = time.monotonic()
    framework = str(settings.get("framework") or "")
    project_dir = str(settings.get("project_dir") or "")
    if not project_dir or not Path(project_dir).is_dir():
        staged_candidate = Path(staged) if staged is not None else runner.project_snapshot_path(output)
        project_dir = str(staged_candidate) if staged_candidate.is_dir() else ""
    if project_index is None and project_dir:
        try:
            project_index = od.build_python_project_index(project_dir)
        except Exception:  # noqa: BLE001
            project_index = None

    original_files, read_warnings = _read_original_files(output, attempt, settings)
    original_exec = summarize_attempt_execution(attempt, project_index=project_index)
    original_reply_info: dict[str, Any] = {"path": "", "sha256": "", "candidates": []}
    for candidate in sorted(output.glob("batch_replies/*.txt")) + [output / "model_reply.txt"]:
        if candidate.is_file():
            try:
                raw = candidate.read_bytes()
                original_reply_info["candidates"].append(
                    {"path": str(candidate.relative_to(output)).replace("\\", "/"),
                     "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
            except OSError:
                continue
    primary_reply = output / "model_reply.txt"
    if primary_reply.is_file():
        original_reply_info["path"] = "model_reply.txt"
        original_reply_info["sha256"] = hashlib.sha256(primary_reply.read_bytes()).hexdigest()
    elif original_reply_info["candidates"]:
        original_reply_info["path"] = original_reply_info["candidates"][0]["path"]
        original_reply_info["sha256"] = original_reply_info["candidates"][0]["sha256"]

    static_original = od.analyze_files_with_repair(original_files, project_dir=project_dir,
                                                    project_index=project_index) if original_files else {
        "analyses": [], "repaired_files": [], "changed": False, "actions": []}
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "policy": policy, "enabled": policy["enabled"],
        "original": {
            "attempt": attempt.name, "reply": original_reply_info,
            "files": [{"path": f["path"], "sha256": _sha256_text(f["content"]), "content": f["content"]}
                      for f in original_files],
            "execution": original_exec,
            "static_validation": {
                "issue_codes": sorted({i["code"] for a in static_original["analyses"] for i in a["issues"]}),
                "analyses": [{k: v for k, v in a.items() if k not in {"tests", "defined_names", "referenced_names"}}
                             for a in static_original["analyses"]],
            },
        },
        "extracted": {"files": [{"path": f["path"], "sha256": _sha256_text(f["content"])} for f in original_files],
                      "read_warnings": read_warnings},
        "rounds": [], "manual_confirmation_candidates": [], "final": {}, "original_pass_rate": original_exec["pass_rate"],
        "original_passed": original_exec["passed"], "original_total": original_exec["total"],
        "repaired_pass_rate": original_exec["pass_rate"], "repaired_passed": original_exec["passed"],
        "repaired_total": original_exec["total"],
        "repair_applied": False, "repair_used": False,
        "not_counted_as_original_success": True,
        "resources": {"model_repair_calls": 0, "input_tokens": 0, "output_tokens": 0,
                      "total_tokens": 0, "inference_seconds": 0.0, "cloud_credits": 0.0,
                      "cloud_credits_note": "离线/本地模型修复不消耗云端积分；AUP 云端任务默认不自动启动额外模型修复轮次。",
                      "repair_wall_seconds": 0.0},
        "stopped_reason": "",
    }
    current_files = copy.deepcopy(original_files)
    current_exec = original_exec
    current_attempt = attempt
    current_analysis = static_original
    accepted_round = None
    failure_reason = ""

    def finish(reason: str = "") -> dict[str, Any]:
        report["final"] = {
            "code_source": ("original" if not report["repair_applied"] else
                            f"{accepted_round['kind']}-round-{accepted_round['round']}"),
            "files": [{"path": f["path"], "sha256": _sha256_text(f["content"])} for f in current_files],
            "execution": current_exec, "passed": current_exec["passed"], "total": current_exec["total"],
            "failed": current_exec["failed"], "pass_rate": current_exec["pass_rate"],
            "coverage": current_exec["coverage"],
        }
        report["repaired_pass_rate"] = current_exec["pass_rate"]
        report["repaired_passed"] = current_exec["passed"]
        report["repaired_total"] = current_exec["total"]
        report["final_coverage"] = current_exec["coverage"]
        report["original_coverage"] = original_exec["coverage"]
        report["resources"]["repair_wall_seconds"] = round(time.monotonic() - started, 3)
        report["stopped_reason"] = reason or failure_reason
        _write_json(report_path, report)
        # 同时写一份便于网站/导出读取的摘要
        summary = {k: report[k] for k in ("schema_version", "enabled", "policy", "original_pass_rate",
                                          "original_passed", "original_total", "repaired_pass_rate",
                                          "repaired_passed", "repaired_total", "repair_applied",
                                          "repair_used", "final_coverage", "original_coverage",
                                          "resources", "stopped_reason", "not_counted_as_original_success",
                                          "manual_confirmation_candidates")}
        summary["rounds"] = [{"round": r["round"], "kind": r["kind"],
                              "accepted": r.get("accepted"), "accepted_reason": r.get("accepted_reason"),
                              "reason": r.get("reason"), "actions": r.get("actions"),
                              "attempt": r.get("attempt"),
                              "before": r.get("before"), "after": r.get("after")} for r in report["rounds"]]
        summary["final_code_source"] = report["final"]["code_source"]
        summary["original_classification"] = {k: original_exec["classification"].get(k)
                                              for k in ("category", "category_label", "summary", "subcategories")}
        summary["final_classification"] = {k: current_exec["classification"].get(k)
                                           for k in ("category", "category_label", "summary", "subcategories")}
        _write_json(output / "repair" / "repair_summary.json", summary)
        return report

    if not policy["enabled"]:
        failure_reason = "disabled_by_config"
        return finish(failure_reason)
    if not original_files:
        failure_reason = "no_generated_test_files"
        return finish(failure_reason)
    if original_exec["classification"].get("category") == "passed":
        failure_reason = "original_already_passed"
        return finish(failure_reason)

    # ---- 第 1 轮：确定性修复（零模型成本；只处理可唯一确定的 import 问题） ----
    if policy["deterministic_repair"] and time.monotonic() - started < policy["wall_budget_seconds"]:
        fix_bundle = od.analyze_files_with_repair(current_files, project_dir=project_dir,
                                                   project_index=project_index)
        import_log = ""
        log_path = attempt / "test" / "command.log"
        if log_path.is_file() and not log_path.is_symlink():
            with log_path.open("rb") as stream:
                import_log = stream.read(400_000).decode("utf-8", errors="replace")
            for rf in fix_bundle["repaired_files"]:
                if rf.get("changed"):
                    continue
                old = rf["content"]
                pruned = _unused_failed_import(old, rf["path"], import_log)
                if pruned:
                    text, action = pruned
                    rf.update(content=text, changed=True, actions=[action],
                              diff="".join(difflib.unified_diff(old.splitlines(True), text.splitlines(True),
                                                               fromfile=rf["path"], tofile=rf["path"])))
                    fix_bundle["actions"].append(action)
        changed_files = [rf for rf in fix_bundle["repaired_files"] if rf.get("changed")]
        round_entry: dict[str, Any] = {
            "round": 1, "kind": "deterministic", "reason": "", "actions": fix_bundle["actions"],
            "accepted": False, "accepted_reason": "", "model_call": None,
            "before": {"files": [{"path": f["path"], "sha256": _sha256_text(f["content"])} for f in current_files],
                       "passed": current_exec["passed"], "total": current_exec["total"],
                       "pass_rate": current_exec["pass_rate"],
                       "classification": current_exec["classification"].get("category")},
        }
        if not changed_files:
            round_entry.update({"after": round_entry["before"], "reason": "没有可确定性修复的问题（无唯一缺失 import/模块路径）。",
                                "accepted": False, "accepted_reason": "no_deterministic_fix"})
            report["rounds"].append(round_entry)
        else:
            candidate_files = [{"path": rf["path"], "content": rf["content"]} for rf in fix_bundle["repaired_files"]]
            validation = validate_repair_candidate(current_files, candidate_files, project_index=project_index,
                                                    project_dir=project_dir, allow_import_module_rewrite=True, import_log=import_log)
            round_entry["validation"] = validation
            round_entry["reason"] = "；".join(str(a.get("reason") or a.get("action")) for a in fix_bundle["actions"])
            round_entry["diff"] = "\n".join(rf["diff"] for rf in changed_files if rf.get("diff"))
            round_entry["after"] = {"files": [{"path": f["path"], "sha256": _sha256_text(f["content"])}
                                              for f in candidate_files]}
            round_dir = output / "repair" / "round-01-deterministic"
            round_dir.mkdir(parents=True, exist_ok=True)
            for rf in fix_bundle["repaired_files"]:
                dst = round_dir / "files" / rf["path"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(rf["content"], encoding="utf-8")
            (round_dir / "changes.diff").write_text(round_entry["diff"], encoding="utf-8")
            if not validation["ok"]:
                round_entry.update({"accepted": False, "accepted_reason": "validation_failed: " + "；".join(validation["reasons"])})
                report["rounds"].append(round_entry)
            else:
                try:
                    result = execute_repair_candidate(output, candidate_files, round_index=1,
                                                      round_label="deterministic", settings=settings,
                                                      staged=staged, project_index=project_index)
                    new_exec = result["execution"]
                    improved, why = _is_improvement(current_exec, new_exec)
                    if (not improved and current_exec["classification"]["category"] in {"import_error", "collection_error"}
                            and new_exec["classification"]["category"] == "passed"
                            and new_exec.get("counts", {}).get("skipped", 0) > 0
                            and new_exec["passed"] > 0 and not new_exec["failed"]
                            and new_exec["total"] >= current_exec["total"]
                            and settings.get("framework") == "Python / pytest"
                            and _confirmed_existing_skips(result, staged, settings, candidate_files)):
                        improved, why = True, "独立基线逐条确认原项目用例及跳过项不变，生成测试均通过"
                        round_entry["skip_baseline"] = "skip_baseline/test"
                    improved, why = _verify_transitions(
                        current_attempt, result["attempt"], current_exec, round_entry, (improved, why))
                    round_entry["execution"] = {k: v for k, v in new_exec.items() if k != "log_text_sha256"}
                    round_entry["attempt"] = result["attempt_name"]
                    round_entry["after"].update({"passed": new_exec["passed"], "total": new_exec["total"],
                                                 "failed": new_exec["failed"], "pass_rate": new_exec["pass_rate"],
                                                 "classification": new_exec["classification"].get("category")})
                    if improved:
                        round_entry.update({"accepted": True, "accepted_reason": why})
                        current_files, current_exec = candidate_files, new_exec
                        current_attempt = result["attempt"]
                        report["repair_applied"] = True
                        report["repair_used"] = True
                        accepted_round = round_entry
                    else:
                        round_entry.update({"accepted": False, "accepted_reason": why})
                except Exception as exc:  # noqa: BLE001
                    round_entry.update({"accepted": False, "accepted_reason": "execution_error",
                                        "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
                report["rounds"].append(round_entry)

    # ---- 第 2+ 轮：有限模型修复（需要调用方提供 model_callback；AUP 云端单轮不提供） ----
    model_rounds_done = 0
    seen_prompts: set[str] = set()
    while (current_exec["classification"].get("category") not in {"passed"}
           and model_rounds_done < policy["max_model_rounds"]
           and model_callback is not None
           and current_exec["classification"].get("repairable")
           and not current_exec["classification"].get("is_infrastructure")
           and current_exec["classification"].get("category") != "timeout"
           and (current_exec["classification"].get("category") != "assertion_failure"
                or policy.get("model_repair_assertion_failures"))
           and time.monotonic() - started < policy["wall_budget_seconds"]):
        model_rounds_done += 1
        round_index = len(report["rounds"]) + 1
        round_entry = {
            "round": round_index, "kind": "model", "model_round": model_rounds_done,
            "reason": "", "actions": [], "accepted": False, "accepted_reason": "",
            "before": {"files": [{"path": f["path"], "sha256": _sha256_text(f["content"])} for f in current_files],
                       "passed": current_exec["passed"], "total": current_exec["total"],
                       "pass_rate": current_exec["pass_rate"],
                       "classification": current_exec["classification"].get("category")},
            "model_call": {},
        }
        round_dir = output / "repair" / f"round-{round_index:02d}-model-{model_rounds_done:02d}"
        round_dir.mkdir(parents=True, exist_ok=True)
        if current_exec["classification"].get("is_infrastructure"):
            round_entry["accepted_reason"] = "infrastructure_error_not_attributed_to_model"
            report["rounds"].append(round_entry)
            break
        # 静态分析（当前版本）
        current_static = od.analyze_files_with_repair(current_files, project_dir=project_dir,
                                                       project_index=project_index)
        _log_rel = str(current_exec.get("test_log") or "")
        attempt_log = (Path(current_exec.get("attempt_dir") or attempt) / _log_rel) if _log_rel else None
        prompt = build_repair_prompt(original_prompt=original_prompt, files=current_files,
                                     execution=current_exec, static_analysis=current_static,
                                     attempt_log_path=attempt_log)
        prompt_sha = _sha256_text(prompt)
        if prompt_sha in seen_prompts:
            round_entry["accepted_reason"] = "duplicate_prompt_skipped_no_meaningless_repeat"
            report["rounds"].append(round_entry)
            break
        seen_prompts.add(prompt_sha)
        remaining_tokens = policy["token_budget"] - int(report["resources"]["total_tokens"] or 0)
        if policy["token_budget"] > 0 and remaining_tokens <= 0:
            round_entry["accepted_reason"] = "token_budget_exhausted"
            report["rounds"].append(round_entry)
            break
        round_entry["prompt_sha256"] = prompt_sha
        try:
            response = model_callback(prompt, {"phase": "repair", "round": model_rounds_done,
                                               "prompt_sha256": prompt_sha}) or {}
        except Exception as exc:  # noqa: BLE001
            round_entry.update({"accepted": False, "accepted_reason": "model_call_failed",
                                "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            report["rounds"].append(round_entry)
            break
        report["resources"]["model_repair_calls"] += 1
        usage = dict(response.get("usage") or {})
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        report["resources"]["input_tokens"] += in_tok
        report["resources"]["output_tokens"] += out_tok
        report["resources"]["total_tokens"] += in_tok + out_tok
        report["resources"]["inference_seconds"] += float(usage.get("seconds") or response.get("latency_seconds") or 0.0)
        round_entry["model_call"] = {
            "usage": usage, "finish_reason": response.get("finish_reason"),
            "truncated": bool(response.get("truncated")), "text_sha256": _sha256_text(str(response.get("text") or "")),
            "raw_path": str(response.get("raw_path") or ""),
        }
        text = str(response.get("text") or "")
        raw_file = round_dir / "model_reply.txt"
        raw_file.write_text(text, encoding="utf-8")
        round_entry["raw_reply"] = str(raw_file.relative_to(output)).replace("\\", "/")
        if not text.strip():
            round_entry["accepted_reason"] = "empty_repair_reply"
            report["rounds"].append(round_entry)
            break
        if bool(response.get("truncated")) or str(response.get("finish_reason") or "").strip().lower() in {"length", "max_tokens"}:
            round_entry.update({"accepted": False, "accepted_reason": "repair_reply_truncated_output",
                                "error": "模型修复回复因长度上限被截断，不能作为修复候选。"})
            report["rounds"].append(round_entry)
            break
        # 解析模型修复回复（复用 v3.3.5 严格协议；必须为 files JSON 且只包含原文件路径）
        try:
            from . import model_output
            parsed = model_output.parse_reply(text, expected_path=current_files[0]["path"] if len(current_files) == 1 else None)
            cand_files = [{"path": _rel(f["path"]), "content": f["content"]} for f in parsed["files"]]
        except Exception as exc:  # noqa: BLE001
            round_entry.update({"accepted": False, "accepted_reason": "repair_reply_parse_failed",
                                "error": str(exc)[:300]})
            report["rounds"].append(round_entry)
            break
        # v3.5.0：修复回复同样经过输出完整性/重复退化诊断（JSON 转义内容需按提取后的代码检测）
        try:
            _repair_max_tokens = response.get("max_tokens")
            _repair_out_tokens = response.get("output_tokens")
            if _repair_out_tokens is None and usage.get("completion_tokens") is not None:
                _repair_out_tokens = int(usage.get("completion_tokens") or 0)
            repair_diag = od.analyze_generated_reply(
                text, files=cand_files,
                expected_path=cand_files[0]["path"] if len(cand_files) == 1 else None,
                project_dir=project_dir,
                finish_reason=response.get("finish_reason"), truncated=bool(response.get("truncated")),
                max_tokens=int(_repair_max_tokens) if isinstance(_repair_max_tokens, int) and _repair_max_tokens > 0 else None,
                output_tokens=int(_repair_out_tokens) if isinstance(_repair_out_tokens, int) and _repair_out_tokens >= 0 else None)
        except Exception as exc:  # noqa: BLE001
            repair_diag = {"status": "invalid", "complete": False, "truncated": False, "degenerate": True,
                           "issue_codes": ["diagnostic_error"], "error": str(exc)[:200]}
        round_entry["output_diagnostics"] = {
            "status": repair_diag.get("status"), "complete": repair_diag.get("complete"),
            "truncated": repair_diag.get("truncated"), "degenerate": repair_diag.get("degenerate"),
            "issue_codes": repair_diag.get("issue_codes"), "truncation_signals": repair_diag.get("truncation_signals"),
        }
        if repair_diag.get("truncated") or repair_diag.get("degenerate") or repair_diag.get("empty"):
            round_entry.update({"accepted": False,
                                "accepted_reason": "repair_reply_truncated_or_degenerate",
                                "error": "模型修复回复被截断或存在重复退化，拒绝采用。"})
            report["rounds"].append(round_entry)
            break
        validation = validate_repair_candidate(current_files, cand_files, project_index=project_index,
                                                project_dir=project_dir)
        round_entry["validation"] = validation
        round_entry["diff"] = "\n".join(
            od.unified_diff(old["content"], new["content"], old["path"])
            for old, new in zip(current_files, cand_files) if old["content"] != new["content"])
        (round_dir / "changes.diff").write_text(round_entry["diff"], encoding="utf-8")
        round_entry["after"] = {"files": [{"path": f["path"], "sha256": _sha256_text(f["content"])}
                                          for f in cand_files]}
        if not validation["ok"]:
            for cf in cand_files:
                dst_cand = round_dir / "candidate_files" / cf["path"]
                dst_cand.parent.mkdir(parents=True, exist_ok=True)
                dst_cand.write_text(cf["content"], encoding="utf-8")
            if validation.get("requires_manual_confirmation"):
                report["manual_confirmation_candidates"].append({
                    "round": round_index,
                    "kind": "model",
                    "status": "pending_manual_confirmation",
                    "candidate_dir": str((round_dir / "candidate_files").relative_to(output)).replace("\\", "/"),
                    "diff_path": str((round_dir / "changes.diff").relative_to(output)).replace("\\", "/"),
                    "reasons": list(validation.get("reasons") or []),
                })
                round_entry["status"] = "pending_manual_confirmation"
            round_entry.update({"accepted": False,
                                "requires_manual_confirmation": bool(validation.get("requires_manual_confirmation")),
                                "accepted_reason": "rejected_unsafe_or_invalid_repair: " + "；".join(validation["reasons"])})
            report["rounds"].append(round_entry)
            break
        try:
            result = execute_repair_candidate(output, cand_files, round_index=round_index,
                                              round_label=f"model-{model_rounds_done:02d}", settings=settings,
                                              staged=staged, project_index=project_index)
            new_exec = result["execution"]
            improved, why = _is_improvement(current_exec, new_exec)
            improved, why = _verify_transitions(
                current_attempt, result["attempt"], current_exec, round_entry, (improved, why))
            round_entry["execution"] = {k: v for k, v in new_exec.items() if k != "log_text_sha256"}
            round_entry["attempt"] = result["attempt_name"]
            round_entry["after"].update({"passed": new_exec["passed"], "total": new_exec["total"],
                                         "failed": new_exec["failed"], "pass_rate": new_exec["pass_rate"],
                                         "classification": new_exec["classification"].get("category")})
            if improved:
                round_entry.update({"accepted": True, "accepted_reason": why})
                current_files, current_exec = cand_files, new_exec
                current_attempt = result["attempt"]
                report["repair_applied"] = True
                report["repair_used"] = True
                accepted_round = round_entry
            else:
                round_entry.update({"accepted": False, "accepted_reason": why})
                # 未改善：停止后续模型轮次，避免对同一起点反复消耗预算
                report["rounds"].append(round_entry)
                break
        except Exception as exc:  # noqa: BLE001
            round_entry.update({"accepted": False, "accepted_reason": "execution_error",
                                "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
        report["rounds"].append(round_entry)

    if current_exec["classification"].get("category") == "passed":
        failure_reason = "repaired_all_passed" if report["repair_applied"] else "original_already_passed"
    elif not report["repair_applied"]:
        failure_reason = "no_improvement_accepted"
    return finish(failure_reason)


def load_repair_summary(output: str | Path) -> dict[str, Any] | None:
    path = Path(output) / "repair" / "repair_summary.json"
    if not path.is_file():
        legacy = Path(output) / "repair_report.json"
        path = legacy if legacy.is_file() else path
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
