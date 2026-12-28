"""Process-local observation leases. No provider calls or execution capabilities."""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from threading import Lock
from time import monotonic

from .directory_evidence import usable

TTL = 300
_lock = Lock()
_active = {}


def require(ok):
    if not ok:
        raise ValueError("Invalid or expired directory preview")


@dataclass(frozen=True)
class Observation:
    binding: bytes
    deadline: float
    data: dict


def start(key):
    marker = object()
    with _lock:
        for profile, entry in list(_active.items()):
            if isinstance(entry, Observation) and monotonic() >= entry.deadline:
                del _active[profile]
        # The newest explicitly authorized lookup supersedes any earlier lookup.
        if len(_active) >= 128 and key not in _active:
            _active.pop(next(iter(_active)))
        _active[key] = marker
    return marker


def publish(key, marker, binding, data):
    with _lock:
        require(_active.get(key) is marker)
        _active[key] = Observation(binding, monotonic() + TTL, data)
    return dict(data, preview_ttl_seconds=TTL)


def use(payload, binding):
    key = payload["profile"]
    action = payload["action"]
    expected = {"profile", "revision", "run_id", "input_sha256", "action"}
    require(action in ("check", "revoke", "preview", "preflight"))
    if action == "preflight":
        expected.update(("selection", "review"))
    require(set(payload) == (expected | {"selection"} if action == "preview" else expected))
    with _lock:
        entry = _active.get(key)
        require(isinstance(entry, Observation))
        data = entry.data
        require(payload["run_id"] == data["run_id"] and payload["input_sha256"] == data["input_sha256"])
        if action == "revoke" or entry.deadline <= monotonic() or binding != entry.binding:
            del _active[key]
            require(action == "revoke")
            return {"revoked": True}
        result = {"can_apply": False, "run_id": data["run_id"], "input_sha256": data["input_sha256"]}
        if action in ("preview", "preflight"):
            from .aup_plan import deployment, plan_record
            require(type(payload["selection"]) is dict)
            fields = dict(payload["selection"])
            options = deployment(fields.pop("deployment", None))
            result.update(quote(data, fields))
            result["environment"] = plan_record(data, result, options)
            if action == "preflight":
                from .aup_plan import proposal
                from .resource_preflight import review
                env = result.pop("environment")
                report = review(env, payload["review"], proposal(data, env))
                require(monotonic() < entry.deadline)
                return dict(can_apply=False, run_id=data["run_id"],
                            input_sha256=data["input_sha256"], preflight=report)
        return result


def quote(data, selection):
    require(type(selection) is dict and set(selection) == {"row", "accelerator", "minutes", "model"})
    i, key, minutes, model = (selection[k] for k in ("row", "accelerator", "minutes", "model"))
    require(type(i) is int and 1 <= i <= len(data["resources"]))
    require(type(minutes) is int and 1 <= minutes < 10**15)
    require(type(model) is str and 0 < len(model) <= 160 and model.isprintable()
            and not any(c.isspace() for c in model))
    row = data["resources"][i-1]
    require(key is None or (type(key) is str and key in row["accelerators"]))
    keys = row["accelerators"] if key is None else [key]
    rates = [data["rates"].get(k) for k in keys]
    estimate = None
    if (data["enabled"] is True and row["gpu_count"] == 1 and rates
            and all(usable(r) for r in rates)):
        with localcontext() as context:
            context.prec = 50
            costs = [Decimal(r) * minutes for r in rates]
            estimate = [format(x, "f") if x else "0" for x in (min(costs), max(costs))]
    return dict(schema="utt.resource-preview/1", selection=selection,
                requirements={k: row[k] for k in ("cpu", "memory", "gpu_count", "vram")},
                candidates=keys, estimated_credits=estimate, source=data["source"],
                observed_at=data["observed_at"], cost_upper=None, charged=None,
                model_verified=False, actual_hardware=None, submitted=False)
