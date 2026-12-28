"""One explicitly requested AUP snapshot, never a persistent identity or quote."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import uuid

from . import aup_readonly as ro


def projection(doc, tariff):
    for raw in (doc, tariff):
        ro.check(raw.get("ok", True) is True and raw.get("success", True) is True)
    ro.check(type(doc["resources"]) is list)
    rows, counts, resource_keys = [], [], set()
    for row in doc["resources"]:
        key = row["key"]
        ro.check(type(key) is str and key.strip() and key not in resource_keys)
        resource_keys.add(key)
        req = row["requirements"]
        ro.check(type(req) is dict)
        counts.append(ro.cpu_count(req.get("amd.com/gpu")))
        rows.append({"requirements": {k: req[k] for k in ("cpu", "memory") if k in req},
                     "metadata": {"acceleratorKeys": row["metadata"]["acceleratorKeys"]}})
    pair = {"catalog": {"resources": rows, "acceleratorKeys": doc["acceleratorKeys"]},
            "tariff": {k: tariff[k] for k in ("rates", "enabled", "minimum_to_start")}}
    result = ro.project(pair)
    for row, count in zip(result["resources"], counts):
        row["gpu_count"] = count
    # Preserve row identity for comparisons without exposing raw private catalog keys.
    for row, raw in zip(result["resources"], doc["resources"]):
        row["key_sha256"] = sha256(raw["key"].encode("utf8")).hexdigest()
    result["global_accelerators"] = sorted(doc["acceleratorKeys"])
    return result


def inspect_directory(config, *, expected_proof=None):
    base = ro.endpoint(config)
    token = ro.load_token(config)
    if expected_proof is not None:
        from . import cloud_accounts as accounts
        ro.check(accounts._proof(token) == expected_proof)
    with ro.HttpTransport(config, token) as client:
        user = ro.read_user(client, base)
        first = ro.continuity(user)
        observation = ro.evidence(user)
        del user
        def get(path):
            ro.check(ro.load_token(config) == token)
            return ro.read_json(client, base, path)
        doc = get("/resources")
        tariff = get("/quota/rates")
        ro.check(ro.load_token(config) == token)
        last = ro.continuity(ro.read_user(client, base))
        ro.check(first == last and ro.load_token(config) == token)
    result = projection(doc, tariff)
    result.update(source="aup_directory", identity_level="temporary", stable_binding=False,
                  identity_evidence=observation)
    from .directory_evidence import review
    result["readiness"] = review(result)
    # Only the public projection enters the evidence digest.
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    ro.check(token not in encoded.decode())
    return dict(result, run_id=uuid.uuid4().hex, input_sha256=sha256(encoded).hexdigest(),
                observed_at=datetime.now(timezone.utc).isoformat())


def _context(payload):
    from . import cloud_accounts as accounts, cloud_runtime as runtime
    profile_id = payload["profile"]
    ro.check(type(profile_id) is str and payload["revision"] == runtime.revision())
    profile = accounts.profiles()[profile_id]
    ro.check(profile["platform"] == "aup" and not accounts.ADAPTERS["aup"].simulated)
    env = accounts.credential_name("aup", profile["alias"])
    config = ro.load_config()
    config = replace(config, cloud=replace(config.cloud, token_env=env))
    token_proof = accounts._proof(ro.load_token(config))
    proof = accounts._proof(json.dumps([profile_id, profile, payload["revision"],
                                       ro.endpoint(config), token_proof.hex()], sort_keys=True))
    return config, proof, token_proof


def for_profile(payload):
    from . import cloud_accounts as accounts, cloud_runtime as runtime, directory_preview as previews
    with runtime.request_slot() as admitted:
        ro.check(admitted)
        key = payload["profile"]
        ro.check(type(key) is str and key in accounts.profiles()
                 and runtime.revision() == payload["revision"])
        marker = previews.start(key)
        config, proof, token_proof = _context(payload)
        result = inspect_directory(config, expected_proof=token_proof)
        ro.check(_context(payload)[1] == proof)
        return previews.publish(key, marker, proof, result)


def local_preview(payload):
    from . import cloud_runtime as runtime, directory_preview as previews
    with runtime.request_slot() as admitted:
        ro.check(admitted)
        try:
            proof = _context(payload)[1]
        except Exception:
            proof = None
        return previews.use(payload, proof)
