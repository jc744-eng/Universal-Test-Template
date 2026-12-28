"""AUP-specific projection of the current credential's statistics only."""
from dataclasses import replace
from datetime import datetime, timedelta
import re
from . import aup_readonly as ro


def count(value):
    ro.check(value is None or (type(value) is int and 0 <= value <= 2**53-1))
    return value


def label(value):
    if value is None:
        return None
    ro.check(ro.valid_label(value) and len(value)<=200)
    return value


def timestamp(value):
    if value is not None:
        label(value)
        ro.check(len(value)>=16 and value[10] in (" ", "T"))
        datetime.fromisoformat(value.replace("Z","+00:00"))
    return value


def duration_check(start, end, minutes, status):
    """Compare the displayed span, never infer consumption, rounding policy or charges."""
    def result(code, reference=None):
        return {"code": code, "reference_minutes": reference}

    if not start or not end:
        if status == "completed" and not end:
            return result("completed_missing_end")
        return result("missing_start" if not start else "missing_end")

    # Keep displaying all accepted platform strings. Only compare an unambiguous
    # subset (including at most microsecond precision) without silent truncation.
    shape = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}"
             r"(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?"
             r"(Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])?")
    stamps = [re.fullmatch(shape, value) for value in (start, end)]
    if not all(stamps):
        return result("unsupported_format")
    zones = [stamp.group(1) for stamp in stamps]
    if any(z in ("-00:00", "-0000") for z in zones) or (None in zones and any(zones)):
        return result("unknown_zone")
    a, b = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start, end)]
    span = b - a
    if None in zones:
        if status == "completed" and span >= timedelta(0):
            return result("wall_only", span // timedelta(minutes=1))
        return result("unknown_zone")
    if span < timedelta(0):
        return result("reversed")
    if status != "completed":
        return result("status_unconfirmed")
    if minutes is None:
        return result("missing_minutes")
    reference = span // timedelta(minutes=1)
    return result("match" if reference == minutes else "different", reference)


def project(raw):
    rows=raw["recent_sessions"]
    ro.check(type(rows) is list and len(rows)<=4096)
    sessions=[]
    for row in rows:
        ro.check(type(row) is dict)
        item = dict(
            resource=label(row.get("resource_display")) or label(row.get("resource_type")),
            accelerator=label(row.get("accelerator_display")),
            accelerator_type=label(row.get("accelerator_type")),
            start=timestamp(row.get("start_time")), end=timestamp(row.get("end_time")),
            minutes=count(row.get("duration_minutes")), status=label(row.get("status")),
            estimated=None, charged=None, settled=None)
        item["duration_check"] = duration_check(item["start"], item["end"], item["minutes"], item["status"])
        # Statistics are not an independently linked billing receipt.
        item["charge_evidence"] = "unverified"
        sessions.append(item)
    return dict(total_minutes=count(raw.get("total_minutes")), total_sessions=count(raw.get("total_sessions")),
                sessions=sessions, period=None)


def read(env, guard):
    config=ro.load_config()
    config=replace(config,cloud=replace(config.cloud,token_env=env))
    base=ro.endpoint(config)
    token=ro.load_token(config)
    def check_access():
        guard(token)

    with ro.HttpTransport(config,token) as client:
        check_access()
        first=ro.read_user(client,base)
        check_access()
        raw=ro.read_json(client,base,"/stats/me")
        ro.check(raw.get("success",True) is True and raw.get("ok",True) is True)
        ro.check(raw.get("username")==first["name"])
        check_access()
        last=ro.read_user(client,base)
        check_access()
        ro.check(ro.continuity(first)==ro.continuity(last) and ro.load_token(config)==token)
    result=project(raw)
    # Do not echo identifiers or credentials smuggled into display fields.
    for row in result["sessions"]:
        for key, value in row.items():
            if key == "charge_evidence":  # local constant, never an upstream field
                continue
            if isinstance(value,str):
                ro.check(token not in value and not re.search(r"(?<!\w)" + re.escape(first["name"]) + r"(?!\w)", value))
    return result
