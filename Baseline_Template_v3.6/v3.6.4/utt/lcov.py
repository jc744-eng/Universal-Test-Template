"""LCOV file summaries and line locations are separate kinds of evidence."""
from __future__ import annotations


def _count(token, field):
    token = token.strip()
    if not token.isascii() or not token.isdecimal():
        raise ValueError(f"LCOV {field} 计数无效")
    return int(token)


def _records(text):
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        field, sep, value = line.partition(":")
        if field == "SF" or line == "end_of_record":
            if current is not None:
                yield current
            current = None
            if field == "SF":
                if not value.strip():
                    raise ValueError("LCOV 缺少源文件名")
                current = {"file": value.strip().replace("\\", "/"), "lines": {}, "branches": {}, "summary": {}}
        elif current is None or not sep:
            continue
        elif field in {"DA", "BRDA"}:
            fields = value.split(",")
            if len(fields) < (2 if field == "DA" else 4):
                raise ValueError(f"LCOV {field} 明细不完整")
            number = _count(fields[0], field)
            if not number:
                raise ValueError(f"LCOV {field} 行号无效")
            if field == "DA":
                key, hits, token = number, current["lines"], fields[1]
            else:
                key = (number, fields[1].strip(), fields[2].strip())
                hits, token = current["branches"], fields[3]
                if token.strip() == "-":
                    token = "0"
            hits[key] = _count(token, field) > 0 or hits.get(key, False)
        elif field in {"LF", "LH", "BRF", "BRH"}:
            count = _count(value, field)
            if current["summary"].setdefault(field, count) != count:
                raise ValueError(f"LCOV {field} 存在相互矛盾的重复汇总")
    if current is not None:
        yield current


def _summary(record, key, hit, found):
    totals, details = record["summary"], record[key]
    measured = sum(details.values()), len(details)
    if hit not in totals and found not in totals:
        return measured
    if hit not in totals or found not in totals or totals[hit] > totals[found]:
        raise ValueError(f"LCOV {hit}/{found} 汇总不完整或计数无效")
    return totals[hit], totals[found]


def _summarize(record):
    result = {}
    for kind, key, hit, found in (("line", "lines", "LH", "LF"), ("branch", "branches", "BRH", "BRF")):
        covered, total = _summary(record, key, hit, found)
        result["covered_" + key] = covered
        result["num_statements" if kind == "line" else "num_branches"] = total
        positions = record[key]
        observed = sum(positions.values())
        if (observed, len(positions)) != (covered, total):
            result.setdefault("lcov_detail", {})[kind] = {"covered": observed, "total": len(positions)}
    result["missing_lines"] = sorted(n for n, seen in record["lines"].items() if not seen)
    result["missing_branches"] = [[key[0], -1] for key, seen in sorted(record["branches"].items()) if not seen]
    return result


def files(text):
    """Merge repeated SF records by position. Never add shard summaries together."""
    merged = {}
    for record in _records(text.lstrip("\ufeff")):
        name = record["file"]
        old = merged.get(name)
        if old is None:
            merged[name] = record
        elif old != record:
            if "lcov_detail" in _summarize(record) or "lcov_detail" in _summarize(old):
                raise ValueError("LCOV 同一文件有多份记录且汇总与明细不符，无法可靠合并")
            for key in ("lines", "branches"):
                for position, taken in record[key].items():
                    old[key][position] = taken or old[key].get(position, False)
            old["summary"] = {}
    for name, record in merged.items():
        yield name, _summarize(record), record["lines"], record["branches"]


def audit(files):
    """Return only mismatched axes, with numeric summaries suitable for a public report."""
    issues = {}
    for key, total in (("line", "num_statements"), ("branch", "num_branches")):
        values = [row for row in files.values() if isinstance(row, dict)]
        if not any(key in (row.get("lcov_detail") or {}) for row in values):
            continue
        pairs = []
        for row in values:
            declared = (row.get("covered_" + key + "s", 0), row.get(total, 0))
            detail = (row.get("lcov_detail") or {}).get(key)
            observed = (detail["covered"], detail["total"]) if detail else declared
            if not all(type(n) is int and n >= 0 for n in (*declared, *observed)):
                raise ValueError("LCOV 证据计数无效")
            pairs.append((*declared, *observed))
        issues[key] = tuple(map(sum, zip(*pairs)))
    return issues


def describe(key, counts):
    hit, total, observed, positions = counts
    label, summary, details = ("行", "LH/LF", "DA") if key == "line" else ("分支", "BRH/BRF", "BRDA")
    return (f"LCOV {label}汇总 {summary} 为 {hit}/{total}，明细 {details} 为 {observed}/{positions}。"
            "存在文件的汇总与明细不一致。按汇总展示，缺口仅列出可定位的记录。")
