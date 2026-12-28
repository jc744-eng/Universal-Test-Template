"""AUP read-only adapter: derive requirements from the selected directory row only."""
import sys
from .environment_evidence import fingerprint, seal
from .directory_evidence import usable

STEPS = {
    "unspecified": ["choose_source"],
    "existing_service": ["verify_service_owner", "verify_protocol", "verify_served_revision"],
    "registry": ["check_license", "pin_revision", "verify_storage", "verify_weights", "check_runtime"],
    "artifact": ["verify_file_owner", "verify_digest", "verify_mount", "check_runtime"],
}
FIELDS = ("revision", "framework", "quantization", "precision")
FILTERS = ("min_cpu", "min_cards", "min_vram_mib")


def deployment(raw):
    if raw is None:
        return dict(source="unspecified", **dict.fromkeys(FIELDS + FILTERS))
    if type(raw) is not dict or set(raw) != {"source", *FIELDS, *FILTERS} or raw["source"] not in tuple(STEPS):
        raise ValueError("Unknown deployment fields")
    for k in FIELDS:
        v = raw[k]
        if v is not None and not (isinstance(v, str) and 0 < len(v) <= 96 and v.strip() == v
                                  and v.isprintable() and "://" not in v):
            raise ValueError("Invalid model metadata")
    for k in FILTERS:
        v = raw[k]
        if v is not None and not (type(v) is int and 0 < v < 2**31):
            raise ValueError("Invalid filter")
    return raw


def plan_record(data, preview, options):
    selection = preview["selection"]
    row = preview["requirements"]
    keys = preview["candidates"]
    rates = {k: data["rates"].get(k) for k in keys}
    problems = []
    if not data["enabled"]:
        problems.append("pricing_disabled")
    if row["gpu_count"] != 1:
        problems.append("single_card_unproven")
    if not keys:
        problems.append("no_candidates")
    if not all(usable(v) for v in rates.values()):
        problems.append("rate_incomplete")
    results = {}
    # Directory memory is system RAM. No verified per-device VRAM is available.
    for name, available in zip(FILTERS, (row["cpu"], row["gpu_count"], None)):
        minimum = options[name]
        results[name] = ("not_requested" if minimum is None else "unknown" if available is None
                         else "below" if available < minimum else "meets_directory")
    missing = [key for key in FIELDS if options[key] is None]
    if options["source"] == "unspecified":
        missing.append("source")
    # A temporary identity, a rate or an estimate cannot satisfy any execution gate.
    gates = ["stable_owner", "authorization", "capacity", "enforceable_limit",
             "queue_cancel", "stop_billing", "final_invoice", "model_access", "runtime_compatibility"]
    # Keep the complete evidence inventory for earlier consumers. Only the
    # current route determines which items the operator needs to address.
    instance = {"capacity", "queue_cancel", "stop_billing"}
    if options["source"] == "existing_service":
        platform_only = [g for g in gates if g in instance]
    elif options["source"] == "unspecified":
        platform_only = gates.copy()
    else:
        platform_only = []
    route_checks = [g for g in gates if g not in platform_only]
    fit = ("below" if "below" in results.values() else
           "unknown" if "unknown" in results.values() else
           "meets_directory" if "meets_directory" in results.values() else "not_requested")
    plan = dict(route_checks=route_checks, platform_only=platform_only,
                catalog_key_sha256=data["resources"][selection["row"]-1].get("key_sha256"),
                fit=fit, row=selection["row"], minutes=selection["minutes"],
                accelerator=selection["accelerator"], candidates=keys,
                minimums={k: options[k] for k in FILTERS}, checks=results,
                available=None, authorized=None, queue_state=None,
                pricing_issues=problems, missing_metadata=missing, unproven=gates,
                deployment_steps=STEPS[options["source"]], submitted=False, model_verified=False,
                estimate_scope="directory_resource_only")
    model = dict(source=options["source"], id_sha256=fingerprint(selection["model"]),
                 revision_sha256=fingerprint([selection["model"],options["revision"]])
                 if options["revision"] is not None else None,
                 framework_sha256=fingerprint(options["framework"]) if options["framework"] else None,
                 precision=options["precision"], quantization=options["quantization"])
    offline = getattr(sys, "_utt_offline_guard_installed", False) is True
    return seal(source="fixture_plan" if offline else "directory_plan", simulated=offline, platform="aup", plan=plan,
                links=dict(run_id=data["run_id"], projection_sha256=data["input_sha256"],
                           ticket=None, experiment_id=None, execution=None, call_id=None,
                           prompt_digest=None, result_digest=None, closure=None),
                model=model, hardware=dict(request=None, requirements=row, actual=None),
                parameters=dict(configured=None, sent=None, confirmed=None),
                billing=dict(unit="credit", basis=dict(rates=rates, meter="minute",
                             enabled=data["enabled"], minimum_to_start=data["minimum_to_start"]),
                             estimate=preview["estimated_credits"], amount=None,
                             upper_bound=None, status="planned"),
                stages=[dict(reason="directory_observed", at=data["observed_at"])])


def proposal(data, environment):
    """Describe legacy adapter fields, not a wire payload or verified API mapping."""
    plan = environment["plan"]
    row = data["resources"][plan["row"]-1]
    source = environment["model"]["source"]
    route = ("reuse" if source == "existing_service" else
             "undecided" if source == "unspecified" else "new_resource")
    fields = None
    if route == "new_resource":
        fields = dict(resource_type=None,
                      gpu_selection=plan["accelerator"], gpu_count=row.get("gpu_count"),
                      runtime_minutes=plan["minutes"])
    return dict(route=route, catalog_key_sha256=row.get("key_sha256"),
                adapter_fields=fields, mapping_verified=False,
                selection_mode=("manual" if plan["accelerator"] else "auto") if fields else None,
                candidates=plan["candidates"] if fields else [],
                requirements=environment["hardware"]["requirements"],
                filters=plan["minimums"], actual=None)
