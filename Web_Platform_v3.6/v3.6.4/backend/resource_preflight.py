"""Local planning only. No provider client, submission, spending or ledger access."""
from decimal import Decimal
import re
from .environment_evidence import fingerprint


def compare_budget(limit, unit, billing):
    """Compare an optional decimal-string limit with a forecast in its own unit."""
    if unit != billing["unit"] or type(unit) is not str:
        raise ValueError("Budget unit mismatch")
    if limit is not None and (type(limit) is not str or
            not re.fullmatch(r"(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,12})?", limit)):
        raise ValueError("Invalid budget")
    estimate = billing["estimate"]
    status = "not_set" if limit is None else "unknown"
    if estimate is not None and limit is not None:
        low, high = map(Decimal, estimate)
        if not (low.is_finite() and high.is_finite() and 0 <= low <= high):
            raise ValueError("Invalid estimate")
        status = ("over" if low > Decimal(limit) else
                  "partial" if high > Decimal(limit) else "within_estimate")
    return dict(limit=limit, unit=unit, comparison=status, estimate=estimate,
                enforceable=False, actual=None, upper_bound=None, reserved=False)


def review(environment, supplied, proposal):
    """The caller supplies only a plan reference and budget, never proof of readiness."""
    if (type(supplied) is not dict or set(supplied) != {"plan_sha256", "limit", "unit"}
            or supplied["plan_sha256"] != environment["sha256"]):
        raise ValueError("Stale plan")
    plan = environment["plan"]
    budget = compare_budget(supplied["limit"], supplied["unit"], environment["billing"])
    if proposal["route"] == "reuse":
        budget.update(comparison="service_unknown", estimate=None)
    elif proposal["route"] == "undecided":
        budget.update(comparison="source_unknown", estimate=None)
    if proposal["route"] == "new_resource":
        budget["basis"] = environment["billing"]["basis"]
    blockers = list(plan["unproven"])
    if proposal["route"] == "new_resource":
        blockers.append("adapter_mapping")
    if plan["fit"] in ("below", "unknown"):
        blockers.append("filter_" + plan["fit"])
    if plan["missing_metadata"]:
        blockers.append("incomplete_model")
    if plan["pricing_issues"] and proposal["route"] == "new_resource":
        blockers.append("incomplete_pricing")
    if budget["comparison"] != "within_estimate":
        blockers.append("budget_" + budget["comparison"])
    # "blockers" remains the full legacy list. Split off unrelated catalog
    # conditions rather than treating them as a service setup requirement.
    platform_only = plan["platform_only"]
    reference = [key for key in blockers if key.startswith("filter_") and proposal["route"] != "new_resource"]
    groups = dict(current=[key for key in blockers if key not in platform_only and key not in reference],
                  platform_only=platform_only, directory_only=reference)
    report = dict(checks=groups, schema="utt.preflight/1", source=environment["source"],
                  simulated=environment["simulated"], platform=environment["platform"],
                  plan_sha256=environment["sha256"], links=environment["links"],
                  observed_at=environment["stages"][0]["at"], row=plan["row"],
                  proposal=proposal, budget=budget, blockers=blockers,
                  deployment_steps=plan["deployment_steps"], model_source=environment["model"]["source"],
                  directory_checks=plan["checks"], can_apply=False, submitted=False,
                  research_eligible=False, verified_live=False, status="blocked")
    report["sha256"] = fingerprint(report)
    return report
