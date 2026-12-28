"""Describe a validated public projection. Never authorizes an operation."""
from decimal import Decimal


def usable(rate):
    """Only nonnegative decimal rates representable in the quote file."""
    if rate is None:
        return False
    value = Decimal(rate)
    if not value.is_finite() or value.is_signed() or value > 10**15:
        return False
    _, digits, exponent = value.as_tuple()
    # Strip trailing zeros without rounding through the Decimal context.
    return value.is_zero() or exponent >= -12 or not any(digits[exponent+12:])


def review(directory):
    evidence = directory.get("identity_evidence", {})
    rates = directory["rates"]
    valid = {k for k, v in rates.items() if usable(v)}
    candidates = set()
    rows = []
    for index, item in enumerate(directory["resources"], 1):
        keys = set(item["accelerators"])
        candidates.update(keys)
        cards = item.get("gpu_count")
        missing = len(keys.difference(rates))
        unsupported = len(keys.intersection(rates).difference(valid))
        priced = len(keys) - missing - unsupported
        reasons = []
        if directory["enabled"] is not True:
            reasons.append("pricing_disabled")
        if not keys:
            reasons.append("no_candidates")
        if cards is None:
            reasons.append("count_unknown")
        elif type(cards) is not int or cards != 1:
            reasons.append("card_rule_unknown")
        selectable = priced if not reasons else 0
        if missing:
            reasons.append("missing_rate")
        if unsupported:
            reasons.append("unsupported_rate")
        rows.append(dict(row=index, candidates=len(keys), missing=missing,
                         unsupported=unsupported, selectable=selectable,
                         auto=not reasons, reasons=reasons))
    return dict(
        schema=1, can_apply=False,
        observed_fields={key:evidence.get(key+"_field_present") is True
                         for key in ("subject","tenant","issuer")},
        # These proofs are outside the read-only directory contract. Field
        # presence, quota settings and client flags cannot establish them.
        outstanding=dict(
            identity=["instance_tenant","non_reuse","credential_owner"],
            billing=["billing_period","rounding","additional_fees","enforceable_cap"],
            lifecycle=["request_correlation","cancel_finality","billing_stop","final_settlement"]),
        total=len(rows), auto_rows=sum(r["auto"] for r in rows),
        manual_rows=sum(r["selectable"] > 0 for r in rows),
        rates_outside_rows=len(set(rates)-candidates), rows=rows)
