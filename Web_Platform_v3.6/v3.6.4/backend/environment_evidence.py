"""Read-only environment evidence. Digests are reproducibility checks, not authorization."""
from copy import deepcopy
from hashlib import sha256
import json

SCHEMA = "utt.environment/1"


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def seal(*, source, simulated, platform, links, model, hardware, parameters, billing, stages,
         plan=None):
    record = deepcopy(dict(schema=SCHEMA, source=source, simulated=simulated, platform=platform,
                           can_apply=False, research_eligible=False, links=links, model=model,
                           hardware=hardware, parameters=parameters, billing=billing,
                           stages=stages, plan=plan))
    record["sha256"] = fingerprint(record)
    return record


def simulation_records(history, snapshots):
    """One record per synthetic ticket. Preserve append order even for equal timestamps."""
    from .offline_budget import ORIGIN, check
    grouped = {}
    for item in history:
        if not item.get("snapshot"):
            continue
        check(item["source"] == ORIGIN and item["simulated"] is True)
        grouped.setdefault(item["ticket"], []).append(item)
    records = []
    for row in snapshots:
        items = grouped[row["ticket"]]
        snap = items[0]["snapshot"]
        stages = []
        previous = None
        for item in items:
            check(item["snapshot"] == snap and item["owner"] == row["owner"]
                  and item["operation"] == row["operation"])
            stage = dict(sequence=len(stages)+1, at=item["at"], reason=item["reason"],
                         resource=item["resource"], billing=item["billing"],
                         experiment=item["experiment"], previous=previous,
                         event_sha256=fingerprint(item))
            previous = stage["sha256"] = fingerprint(stage)
            stages.append(stage)
        records.append(seal(
            source=ORIGIN, simulated=True, platform=row["platform"],
            links={k: row[k] for k in ("ticket","experiment_id","execution","call_id",
                                         "prompt_digest","result_digest","closure")},
            model=dict(source="fixture", id_sha256=row["model"], revision_sha256=row["revision"],
                       framework_sha256=row["framework"], precision=row["precision"],
                       quantization=row["quantization"]),
            hardware=dict(request=row["request"], requirements=row["hardware"], actual=row["actual"]),
            parameters={k: row[k] for k in ("configured","sent","confirmed")},
            billing=dict(unit=row["unit"], basis=snap["tariff"], status=row["billing"],
                         amount=row["amount"]), stages=stages))
    return records
