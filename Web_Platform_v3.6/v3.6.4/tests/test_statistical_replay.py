"""Independent small-sample oracle and order-invariance checks. No scientific dependency."""
import math
import sys
from itertools import combinations
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "Baseline_Template_v3.6/v3.6.4"))
import aggregate as agg


def oracle(left, right):
    """Enumerate labeled observations, compare via direct pairwise wins minus losses."""
    def dist(x, y):
        return abs(sum((a > b) - (a < b) for a in x for b in y))
    all_values = left + right
    size = range(len(all_values))
    observed = dist(left, right)
    extreme = total = 0
    for group in combinations(size, len(left)):
        x = [all_values[i] for i in group]
        y = [all_values[j] for j in size if j not in group]
        extreme += dist(x, y) >= observed
        total += 1
    return extreme / total


@pytest.mark.parametrize("a,b", [
    ([1, 2, 3, 4, 8], [5, 6, 7, 9, 10]),
    ([0, 0, 0, 0, 1], [0, 1, 1, 1, 1]),
    ([0, 0, 0, 1], [1, 1, 1]),
    ([0.5, 0.5, 0.5, 0.5, 1, 3], [-1.5, 3]),
    ([3, 3, 3], [3, 3, 3, 3]),
    ([-3, -1], [-2, 1, 1, 2]),
    ([1, 7], [3, 5]),
])
def test_label_permutation(a, b):
    correct = oracle(a, b)
    for x, y in [(a, b), (b, a), (a[::-1], b[::-1]), ([None, *a], b)]:
        assert agg.mann_whitney_p(x, y)[0] == correct


def test_boundaries():
    n = agg.EXACT_MAX_TOTAL
    a, b = list(range(n//2)), list(range(n//2, n))
    p, method = agg.mann_whitney_p(a, b)
    assert p == 2 / math.comb(n, len(a)) and "精确" in method
    p, method = agg.mann_whitney_p(a, [*b, n])
    assert 0 < p < 1 and "正态" in method
    assert agg.mann_whitney_p([*b, n], a)[0] == p
    assert agg.mann_whitney_p([0]*25 + [1], [0]*25 + [1])[0] == 1
    assert agg.mann_whitney_p([1], b)[0] is None
    for v in (True, math.inf, math.nan, "1"):
        assert agg.mann_whitney_p([v, 2], b)[0] is None


def test_bootstrap_is_order_independent(monkeypatch):
    for n, count in [(8, 200), (10, 2000)]:
        monkeypatch.setattr(agg, "BOOTSTRAP", count)
        a = list(range(n))
        b = a[::2] + a[1::2]
        assert agg.bootstrap_ci(a) == agg.bootstrap_ci(b) == agg.bootstrap_ci(a[::-1])
        assert b == a[::2] + a[1::2]  # do not reorder the audit trail
        assert agg.statistical_settings()["bootstrap_replicates"] == count


def test_results_visible_after_existing_gates(monkeypatch):
    def group(values):
        return [dict(model="fixed", temperature=0, plan_source="manual", scope_mode="file", template="1",
                     status="ok", expected_n=5, independence_verified=True, evaluation_sha256="b"*64,
                     values={"passed": j}) for j in values]
    a = group([1, 2, 3, 4, 8])
    b = group([5, 6, 7, 9, 10])
    monkeypatch.setattr(agg, "BOOTSTRAP", 200)
    text = "\n".join(agg.group_summary_lines({"A": a, "B": b}, a+b, "A"))
    assert text.count(agg.format_p(14/252)) == 2 and "精确置换" in text
    b[0]["independence_verified"] = False
    text = "\n".join(agg.group_summary_lines({"A": a, "B": b}, a+b, "A"))
    assert "仅报告描述性差异" in text and agg.format_p(14/252) not in text

