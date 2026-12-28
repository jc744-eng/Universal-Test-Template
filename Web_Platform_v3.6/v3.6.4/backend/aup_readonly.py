"""AUP read-only diagnostics. No execution, account binding or quote issuance."""
import json
import re
import sys
import unicodedata
from decimal import Decimal

from integrations.aup_cloud.aup_auto.config import load_config, load_token
from integrations.aup_cloud.aup_auto.transport import HttpTransport

LIMIT = 2_000_000


def check(condition):
    if not condition:
        raise ValueError("Invalid read-only response")


def unique(items):
    result = dict(items)
    check(len(result) == len(items))
    return result


def reject(_):
    raise ValueError("Invalid number")


def decode(raw):
    check(0 < len(raw) <= LIMIT)
    obj = json.loads(raw.decode("utf8"), object_pairs_hook=unique,
                     parse_float=Decimal, parse_constant=reject)
    check(type(obj) is dict and not {"error", "errors", "failure"} & obj.keys())
    return obj


def flags():
    return dict(identity_verified=False, can_apply=False, cost_upper=None,
                billing_period=None, rounding=None, extra_fees=None)


def endpoint(config):
    # A session name is insufficient for the persistent account binding in S1.
    cloud = config.cloud
    check(cloud.base_url.startswith("https://"))
    prefix = cloud.hub_api_prefix.rstrip("/")
    check(all(p not in (".", "..") for p in prefix.split("/")))
    return cloud.base_url.rstrip("/") + prefix


def read_json(client, base, path):
    check(path in ("/user", "/resources", "/accelerators", "/quota/rates", "/stats/me"))
    client.response_limit = LIMIT
    response = client.request("GET", base + path)
    check(response.status_code == 200)
    check(response.content_type.partition(";")[0].strip().lower() == "application/json")
    return decode(response.body)


# Observations only. A field name is never an assertion of ownership.
SUBJECT_FIELDS = ("id", "sub", "subject", "account_id", "user_id", "uuid", "oid")
TENANT_FIELDS = ("tenant", "tenant_id", "tid")
ISSUER_FIELDS = ("issuer", "iss")
OBSERVED_FIELDS = ("name", "created") + SUBJECT_FIELDS + TENANT_FIELDS + ISSUER_FIELDS


def valid_label(value):
    return (type(value) is str and bool(value) and value == value.strip()
            and all(unicodedata.category(c) not in ("Cc", "Cf", "Cs") for c in value))


def evidence(user):
    def present(keys):
        return any(user.get(k) is not None for k in keys)
    return dict(subject_field_present=present(SUBJECT_FIELDS),
                tenant_field_present=present(TENANT_FIELDS),
                issuer_field_present=present(ISSUER_FIELDS),
                non_reuse_verified=False, ownership_verified=False)


def continuity(user):
    # Exact, typed comparison. Missing, null, integer and text remain distinct.
    return tuple((k, user[k]) for k in OBSERVED_FIELDS if k in user)


def read_user(client, base):
    user = read_json(client, base, "/user")
    check(user.get("success", True) is True and user.get("ok", True) is True)
    check(user.get("kind") == "user" and valid_label(user.get("name")))
    for key in OBSERVED_FIELDS:
        value = user.get(key)
        if value is not None:
            numeric = key not in ISSUER_FIELDS and type(value) is int and value >= 0
            check(numeric or valid_label(value))
    return user


def identity(config):
    base = endpoint(config)
    token = load_token(config)
    with HttpTransport(config, token) as client:
        user = read_user(client, base)
    check(load_token(config) == token)
    return dict(source="identity_get", name_present=True, **evidence(user), **flags())


def number(value):
    check(type(value) in (int, Decimal) and 0 <= value <= 10**15)
    check(not value or value >= Decimal("1e-12"))
    return str(value)


def identifiers(keys):
    check(type(keys) is list and len(keys) <= 512)
    check(all(type(k) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", k)
              for k in keys))
    check(len(set(keys)) == len(keys))
    return set(keys)


def cpu_count(raw):
    if raw is None:
        return None
    check(isinstance(raw, str) and re.fullmatch(r"[0-9]{1,6}", raw))
    return int(raw) or None


def catalog(raw):
    """Only projected catalogue data. Deliberately omit images, env and identifiers."""
    return project(decode(raw))


def project(pair):
    check(set(pair) == {"catalog", "tariff"})
    doc, tariff = pair["catalog"], pair["tariff"]
    check(type(doc) is dict and set(doc) == {"resources", "acceleratorKeys"})
    check(type(tariff) is dict and set(tariff) == {"enabled", "rates", "minimum_to_start"})
    check(type(tariff["enabled"]) is bool)
    rates = tariff["rates"]
    check(type(rates) is dict and rates)
    identifiers(list(rates))
    values = {key: number(value) for key, value in rates.items()}
    keys = identifiers(doc["acceleratorKeys"])
    rows = doc["resources"]
    check(type(rows) is list and 0 < len(rows) <= 4096)
    projected = []
    for row in rows:
        check(type(row) is dict and set(row) == {"requirements", "metadata"})
        req, meta = row["requirements"], row["metadata"]
        check(type(req) is dict and type(meta) is dict)
        check(set(req) <= {"cpu", "memory"} and set(meta) == {"acceleratorKeys"})
        options = identifiers(meta["acceleratorKeys"])
        check(options <= keys)
        memory = req.get("memory")
        if memory is not None:
            check(isinstance(memory, str) and re.fullmatch(r"[0-9]{1,8}(Mi|Gi|Ti)", memory))
            if not int(memory[:-2]):
                memory = None
        projected.append(dict(cpu=cpu_count(req.get("cpu")), memory=memory, vram=None,
                              accelerators=sorted(options), available=None, authorized=None))
    return dict(source="offline_projection", resources=projected, rates=values,
                enabled=tariff["enabled"], minimum_to_start=number(tariff["minimum_to_start"]),
                missing_rates=sorted(keys-values.keys()), **flags())


def main(args):
    try:
        if args == ["--catalog-stdin"]:
            result = catalog(sys.stdin.buffer.read(LIMIT+1))
        elif args == ["--audit-stdin"]:
            from .directory_evidence import review
            from hashlib import sha256
            raw = sys.stdin.buffer.read(LIMIT+1)
            result = dict(source="offline_projection", can_apply=False,
                          input_sha256=sha256(raw).hexdigest(), readiness=review(catalog(raw)))
        elif args == ["--read-directory"]:
            from .aup_directory import inspect_directory
            result = inspect_directory(load_config())
        elif len(args) == 2 and args[0] == "--check-identity":
            result = identity(load_config(args[1]))
        else:
            print("Use --catalog-stdin, --audit-stdin, --read-directory or --check-identity TRUSTED_CONFIG.toml", file=sys.stderr)
            return 2
    except Exception:
        # No response bodies, names, paths or transport exceptions in diagnostics.
        print('{"error":"read_only_check_failed","can_apply":false}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
