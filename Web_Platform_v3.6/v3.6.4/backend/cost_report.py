"""Read-only, user-supplied cost evidence. Never a receipt or spending authority."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json
import re
import sys

LIMIT = 2_000_000
HOURS = {"minute": 60, "hour": 1, "second": 3600, "local_hour": 1}
METERS = {*HOURS, "token", "free"}


def require(ok):
    if not ok:
        raise ValueError("Invalid or conflicting cost evidence")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def fields(obj, required, optional=""):
    require(type(obj) is dict and set(required.split()) <= obj.keys() <= set((required+" "+optional).split()))


def label(value):
    require(type(value) is str and value == value.strip() and 0 < len(value) <= 96 and value.isprintable())
    return value


def number(value, integer=False):
    require(type(value) in (int, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,12})?", str(value)))
    n = Fraction(value)
    require(not integer or n.denominator == 1)
    return n


def fmt(n):
    if n is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 76 if 10**24 % n.denominator == 0 else 18
        d = Decimal(n.numerator) / Decimal(n.denominator)
        return format(d.normalize(), "f")


def ratio(a, b):
    return fmt(a / b) if a is not None and b else None


def snapshot(s):
    fields(s, "source at rates basis")
    label(s["source"])
    stamp = label(s["at"])
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", stamp)
            and not stamp.endswith("-00:00"))
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    require(s["basis"] in ("bundle","per_card","unknown"))
    require(type(s["rates"]) is dict and 0 < len(s["rates"]) <= 512)
    return {label(k): number(v) if v is not None else None for k,v in s["rates"].items()}


def assess(row):
    fields(row, "unit meter status", "id requested used selected actual candidates cards snapshot model gpu experiment link usage_unit")
    unit, meter = label(row["unit"]), label(row["meter"])
    require(meter in METERS)
    for k in ("id","selected","actual","model","gpu","experiment","link","usage_unit","status"):
        if row.get(k) is not None:
            label(row[k])
    label(row["status"])
    if meter != "free":
        require("usage_unit" not in row)
    if meter == "free":
        label(row.get("usage_unit"))
    candidates = row.get("candidates", [])
    require(type(candidates) is list and len(candidates) <= 512)
    require(len({label(x) for x in candidates}) == len(candidates))
    pick, actual = row.get("selected"), row.get("actual")
    if candidates and pick:
        require(pick in candidates)
    request, used = [number(row[k], meter == "token") if row.get(k) is not None else None
                     for k in ("requested","used")]
    cards = number(row["cards"],True) if row.get("cards") is not None else None
    require(cards is None or cards > 0)
    require(not row.get("gpu") or actual)
    snap = row.get("snapshot")
    rates = snapshot(snap) if snap is not None else {}
    if meter == "free":
        require(all(v in (None,0) for v in rates.values()))
    factor = None
    if snap and snap["basis"] == "bundle":
        factor = 1
    elif snap and snap["basis"] == "per_card":
        factor = cards
    def bounds(keys, qty):
        if qty is None or not keys or not factor or any(rates.get(k) is None for k in keys):
            return None
        values = [qty * factor * rates[k] for k in keys]
        return min(values), max(values)

    planned = bounds([pick] if pick else candidates, request)
    realized = None
    reason = None
    if row["status"] == "planned":
        require(used is None and actual is None)
        reason = "仅试算，不计入会话"
    elif not row.get("id"):
        reason = "缺少唯一计费记录编号"
    elif row["status"] != "completed":
        reason = "未确认完成"
    elif used is None:
        reason = "缺少统计用量"
    elif not snap or not factor:
        reason = "缺费率快照或计价规则"
    elif actual and candidates and actual not in candidates:
        reason = "实际分配不在快照候选内"
    elif not actual and pick:
        reason = "未确认实际配置"
    else:
        realized = bounds([actual] if actual else candidates, used)
        if not realized:
            reason = "缺少适用配置或费率"
        elif not actual:
            reason = "自动分配未确认，仅列候选范围"
    cost = realized[0] if realized and actual else None
    exp = row.get("experiment") if row.get("id") and row.get("link") and row["status"] != "planned" else None
    return dict(unit=unit, meter=meter, id=row.get("id"), planned=planned, realized=realized,
                cost=cost, reason=reason, experiment=exp,
                model=row.get("model"), gpu=row.get("gpu") if actual else None,
                hours=used/HOURS[meter] if meter in HOURS and cost is not None else None)


def summarize(rows):
    known = [r["cost"] for r in rows if r["cost"] is not None]
    total, count = len(rows), len(known)
    subtotal = sum(known, Fraction()) if known else None
    hours = sum((r["hours"] for r in rows), Fraction()) if all(r["hours"] is not None for r in rows) else None
    return dict(total=total, known=count, unknown=total-count, intervals=sum(
        r["cost"] is None and r["realized"] is not None for r in rows),
        coverage=ratio(Fraction(count*100), total), subtotal=fmt(subtotal),
        per_hour=ratio(subtotal,hours), unallocated=sum(not r["experiment"] for r in rows))


def analyze(doc):
    fields(doc, "scope sessions", "experiments")
    label(doc["scope"])
    inputs, meta = doc["sessions"], doc.get("experiments",{})
    require(type(inputs) is list and len(inputs) <= 4096 and type(meta) is dict)
    for key, item in meta.items():
        label(key)
        fields(item,"source","valid quality metric basis before")
        for k in ("source","metric","basis","before"):
            if k in item:
                label(item[k])
        for k in ("quality","valid"):
            if k in item:
                number(item[k],k=="valid")
        require(item.get("before") != key)
    seen, groups, details = {}, defaultdict(list), []
    duplicates = 0
    for row in inputs:
        r = assess(row)
        key = r["id"]
        if key and key in seen:
            require(seen[key] == row)
            duplicates += 1
            continue
        if key:
            seen[key] = row
        if row["status"] != "planned":
            groups[r["unit"]].append(r)
        details.append(dict(record=row, estimate=list(map(fmt,r["planned"])) if r["planned"] else None,
            inferred=list(map(fmt,r["realized"])) if r["realized"] else None, reason=r["reason"],
            assigned=r["experiment"], actual_charge=None))
    units = defaultdict(set)
    for unit, rows in groups.items():
        for r in rows:
            units[r["experiment"]].add(unit)
    summaries = []
    for unit, rows in groups.items():
        splits = []
        for axis in ("experiment","model","gpu"):
            buckets = defaultdict(list)
            for r in rows:
                if r[axis]:
                    buckets[r[axis]].append(r)
            totals = {k:sum((r["cost"] for r in v),Fraction()) for k,v in buckets.items()
                      if all(r["cost"] is not None for r in v)}
            for name, part in buckets.items():
                stats = summarize(part)
                result = dict(axis=axis,name=name,**stats)
                if axis=="experiment":
                    info = meta.get(name,{})
                    amount = totals.get(name)
                    valid = number(info["valid"],True) if "valid" in info else None
                    mixed = len(units[name]) > 1
                    result.update(mixed=mixed,per_valid=ratio(amount,valid) if not mixed else None,before=info.get("before"))
                    prev = info.get("before")
                    old = meta.get(prev,{})
                    if (not mixed and len(units.get(prev, ())) == 1 and prev in totals and amount is not None and info.get("basis")
                            and info["basis"] == old.get("basis")):
                        change = amount-totals[prev]
                        result.update(delta=fmt(change),percent=ratio(change*100,totals[prev]))
                        if ("quality" in info and "quality" in old and info.get("metric")
                                and info["metric"]==old.get("metric")):
                            gain = number(info["quality"])-number(old["quality"])
                            result.update(metric=info["metric"],gain=fmt(gain),gain_per_unit=ratio(gain,amount))
                splits.append(result)
        summaries.append(dict(unit=unit,**summarize(rows),groups=splits))
    return dict(scope=doc["scope"], source="user_supplied", duplicates=duplicates,
                experiments=meta, summaries=summaries, details=details)


# JSON numbers are decoded as binary64 by browsers. Keep unsafe integers
# exact in every nested evidence field, after validation and deduplication.
MAX_SAFE_INTEGER = (1 << 53) - 1


def transport_value(value):
    if type(value) is int and abs(value) > MAX_SAFE_INTEGER:
        return str(value)
    if isinstance(value, dict):
        return {key: transport_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [transport_value(item) for item in value]
    return value


def parse(raw):
    require(0 < len(raw) <= LIMIT)
    doc=json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique)
    return dict(transport_value(analyze(doc)), input_sha256=sha256(raw).hexdigest())


if __name__=="__main__":
    try:
        print(json.dumps(parse(sys.stdin.buffer.read(LIMIT+1)),ensure_ascii=True))
    except Exception:
        sys.exit("Invalid or conflicting cost evidence")
