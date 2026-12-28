"""Conservative signals about test intent; never import or execute submitted code."""
from __future__ import annotations

import ast
import re
from bisect import bisect_right

# The same lexical rules are used to find code in the non-Python runner.
LEX = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`""")

# Non-Python hints intentionally cover simple idioms only. Avoid evaluating
# property getters or deciding that two expressions have the same semantics.
_SKIP = {
    ".js": r"\b(?:(?:it|test|describe)\.(?:skip|only|todo)|xit|xdescribe)\s*\(",
    ".java": r"@(?:[\w.]+\.)?(?:Disabled|Ignore)\b",
    ".cs": r"\[\s*(?:Ignore|Explicit)\b|\[\s*(?:Fact|Theory)\s*\([^]]*\bSkip\s*=",
    ".go": r"\b\w+\.Skip(?:Now|f)?\s*\(",
    ".rs": r"#\[\s*ignore\b",
}
_ID = r"(?P<value>[A-Za-z_$][\w$]{0,100})"
_ARGS = _ID + r"\s*,\s*(?P=value)\s*(?=[,)])"
_EQUAL = {
    ".js": (r"\bassert\.(?:equal|strictEqual|deepEqual|deepStrictEqual)\s*\(\s*" + _ARGS,
            r"\bexpect\s*\(\s*" + _ID + r"\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual|to\.equal)\s*\(\s*(?P=value)\s*\)"),
    ".java": (r"\b(?:assertEquals|assertSame|assertArrayEquals)\s*\(\s*" + _ARGS,
              r"\bassertThat\s*\(\s*" + _ID + r"\s*\)\s*\.isEqualTo\s*\(\s*(?P=value)\s*\)"),
    ".cs": (r"\bAssert\.(?:Equal|AreEqual|Same|AreSame)\s*\(\s*" + _ARGS,),
    ".go": (r"\b(?:assert|require)\.(?:Equal|EqualValues|Same)\s*\(\s*\w+\s*,\s*" + _ARGS,),
    ".rs": (r"\b(?:debug_)?assert_eq!\s*\(\s*" + _ARGS,),
}
_ALWAYS = {
    ".js": r"\b(?:assert(?:\.ok)?\s*\(\s*true\s*(?=[,)])|expect\s*\(\s*true\s*\)\s*\.toBeTruthy\s*\()",
    ".java": r"\bassertTrue\s*\(\s*true\s*(?=[,)])",
    ".cs": r"\bAssert\.(?:True|IsTrue)\s*\(\s*true\s*(?=[,)])",
    ".go": r"\b(?:assert|require)\.True\s*\(\s*\w+\s*,\s*true\s*(?=[,)])",
    ".rs": r"\b(?:debug_)?assert!\s*\(\s*true\s*(?=[,)])",
}


def native_hints(content, suffix):
    if suffix in {".ts", ".cjs", ".mjs", ".jsx", ".tsx", ".cts", ".mts"}:
        suffix = ".js"
    if suffix not in _SKIP:
        return
    code = LEX.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), content)
    starts = [0, *(m.end() for m in re.finditer("\n", code))]
    findings = []
    checks = [("skip", _SKIP[suffix]), ("constant", _ALWAYS[suffix])]
    checks.extend(("self_compare", expr) for expr in _EQUAL[suffix])
    for kind, pattern in checks:
        for match in re.finditer(pattern, code):
            findings.append((match.start(), kind))
    for pos, kind in sorted(findings):
        yield kind, bisect_right(starts, pos)


def same_call_lines(fn):
    """Only follow adjacent calls assigned to plain, distinct local names."""
    calls = {}
    for stmt in fn.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            call = stmt.value
            if (isinstance(call, ast.Call) and isinstance(call.func, (ast.Name, ast.Attribute))
                    and not any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(call))):
                # A third assignment or intervening statement may have changed state.
                if len(calls) >= 2 or name in calls:
                    calls.clear()
                calls[name] = ast.dump(call)
                continue
        pair = None
        if isinstance(stmt, ast.Assert):
            test = stmt.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.Is)):
                pair = test.left, test.comparators[0]
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if (isinstance(call.func, ast.Attribute) and len(call.args) >= 2
                    and call.func.attr in {"assertIs", "assertEqual", "assertAlmostEqual"}):
                pair = call.args[:2]
        if calls and pair and ast.dump(pair[0]) != ast.dump(pair[1]):
            def resolve(node):
                if isinstance(node, ast.Name):
                    return calls.get(node.id)
                if isinstance(node, ast.Call):
                    return ast.dump(node)
                return None
            a, b = map(resolve, pair)
            if a and a == b:
                yield stmt.lineno
        calls.clear()


# Keep all values and expressions inside the static analysis. Only the new
# line number is returned to the caller. No names in the project are resolved.
_FLIP = {ast.Eq: ast.Eq, ast.NotEq: ast.NotEq, ast.IsNot: ast.IsNot,
         ast.Gt: ast.Lt, ast.Lt: ast.Gt, ast.GtE: ast.LtE, ast.LtE: ast.GtE}
_METHOD = {"assertEqual": ast.Eq, "assertNotEqual": ast.NotEq,
           "assertGreater": ast.Gt, "assertGreaterEqual": ast.GtE, "assertIn": ast.In,
           "assertLess": ast.Lt, "assertLessEqual": ast.LtE}
_UNKNOWN = object()


def _literal(expr):
    if isinstance(expr, ast.Constant) and type(expr.value) in (int, float, str, type(None)):
        return expr.value
    if (isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub)
            and isinstance(expr.operand, ast.Constant) and type(expr.operand.value) in (int, float)):
        return -expr.operand.value
    return _UNKNOWN


def _condition(stmt):
    """Extract one direct assert or its common unittest equivalent."""
    if isinstance(stmt, ast.Assert):
        test = stmt.test
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self" and not call.keywords):
            return None
        name = call.func.attr
        if name in _METHOD and len(call.args) == 2:
            test = ast.Compare(call.args[0], [_METHOD[name]()], [call.args[1]])
        elif name == "assertIsNotNone" and len(call.args) == 1:
            test = ast.Compare(call.args[0], [ast.IsNot()], [ast.Constant(None)])
        elif name == "assertTrue" and len(call.args) == 1:
            test = call.args[0]
        else:
            return None
    else:
        return None
    return test


def _check(test):
    """Normalize a condition to (expression, operation, literal)."""
    subjects = (ast.Name, ast.Call, ast.Attribute, ast.Subscript)
    if isinstance(test, subjects):
        return ast.dump(test), bool, None
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or type(test.ops[0]) not in _FLIP:
        return None
    expr, op, other = test.left, type(test.ops[0]), test.comparators[0]
    if isinstance(other, subjects):
        expr, op, other = other, _FLIP[op], expr
    value = _literal(other)
    if isinstance(expr, subjects) and value is not _UNKNOWN:
        return ast.dump(expr), op, value
    return None


def _allows_alternatives(test, subject, expected):
    """Handle literal membership or a two-sided integer interval without evaluating code."""
    if not isinstance(test, ast.Compare):
        return False
    if len(test.ops) == 1 and isinstance(test.ops[0], ast.In):
        group = test.comparators[0]
        if (ast.dump(test.left) != subject or not isinstance(group, (ast.Tuple, ast.List, ast.Set))
                or not 2 <= len(group.elts) <= 64):
            return False
        values = [_literal(item) for item in group.elts]
        return (_UNKNOWN not in values and expected in values
                and any(value != expected for value in values))
    if (len(test.ops) != 2 or type(expected) is not int
            or ast.dump(test.comparators[0]) != subject):
        return False
    low, high = _literal(test.left), _literal(test.comparators[1])
    if type(low) is not int or type(high) is not int:
        return False
    left, right = map(type, test.ops)
    if left in (ast.Gt, ast.GtE) and right in (ast.Gt, ast.GtE):
        low, high = high, low
        left, right = _FLIP[right], _FLIP[left]
    if left not in (ast.Lt, ast.LtE) or right not in (ast.Lt, ast.LtE):
        return False
    # A strict bound excludes its endpoint, so 10 < n < 12 admits just one integer.
    if left is ast.Lt:
        low += 1
    if right is ast.Lt:
        high -= 1
    return low < high and low <= expected <= high


def relaxed_assertion_line(before, after):
    """Hint only when one changed check still accepts the old exact literal."""
    if (type(before) is not type(after) or len(before.body) != len(after.body)
            or ast.dump(before.args) != ast.dump(after.args)
            or list(map(ast.dump, before.decorator_list)) != list(map(ast.dump, after.decorator_list))):
        return None
    changed = [(a, b) for a, b in zip(before.body, after.body) if ast.dump(a) != ast.dump(b)]
    if len(changed) != 1:
        return None
    first, last = changed[0]
    old = _check(_condition(first))
    if not old or old[1] is not ast.Eq or old[2] is None:
        return None
    test = _condition(last)
    if _allows_alternatives(test, old[0], old[2]):
        return last.lineno
    new = _check(test)
    if not new or old[0] != new[0]:
        return None
    expected, op, bound = old[2], new[1], new[2]
    if ((op is bool and expected) or (op is ast.IsNot and bound is None)
            or (op is ast.NotEq and expected != bound)):
        return last.lineno
    if type(expected) in (int, float) and type(bound) in (int, float):
        if ((op is ast.Gt and expected > bound) or (op is ast.GtE and expected >= bound)
                or (op is ast.Lt and expected < bound) or (op is ast.LtE and expected <= bound)):
            return last.lineno
    return None
