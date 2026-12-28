"""Local-only plan parser shared by the manual-workspace UI and its CLI."""
import hashlib
import json
import re
from decimal import Decimal
from urllib.parse import urlsplit


class Blocked(Exception):
    """Only predefined reason codes may leave the server."""


def require(ok, reason="invalid_plan"):
    if not ok:
        raise Blocked(reason)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def label(x):
    return (type(x) is str and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@+-]{0,127}", x)
            and ".." not in x and not x.endswith("."))


def origin(value):
    require(type(value) is str)
    u = urlsplit(value)
    require(u.scheme == "https" and u.hostname and not u.username and not u.password
            and value == "https://" + u.netloc and re.fullmatch(r"[\w.-]+(:[0-9]+)?", u.netloc))
    return value


def check_model(model):
    require(type(model) is dict and set(model) == {
        "repo", "commit", "license", "files", "source", "disk_bytes", "memory_bytes", "device"
    }, "manifest")
    require(type(model["repo"]) is str and len(model["repo"].split("/")) == 2
            and all(label(p) for p in model["repo"].split("/"))
            and type(model["commit"]) is str and re.fullmatch("[a-f0-9]{40}", model["commit"])
            and label(model["license"]) and model["source"] in ("cache", "download")
            and type(model["device"]) is str and re.fullmatch("cpu|cuda:[0-9]{1,3}", model["device"]),
            "manifest")
    files = model["files"]
    require(type(files) is dict and 1 <= len(files) <= 256 and "config.json" in files
            and "tokenizer.json" in files and any(k.endswith(".safetensors") for k in files)
            and len({k.lower() for k in files}) == len(files), "manifest")
    for name, entry in files.items():
        require(label(name) and name.endswith((".json", ".safetensors", ".txt", ".model"))
                and type(entry) is dict and set(entry) == {"bytes", "sha256"}
                and type(entry["bytes"]) is int and 0 < entry["bytes"] < 2**53
                and type(entry["sha256"]) is str and re.fullmatch("[0-9a-f]{64}", entry["sha256"]), "manifest")
    total = sum(r["bytes"] for r in files.values())
    require(all(type(model[k]) is int and 0 < model[k] < 2**53 for k in ("disk_bytes", "memory_bytes"))
            and model["disk_bytes"] >= total * 2, "capacity")
    return total


def validate(plan, now):
    require(type(plan) is dict and set(plan) == {
        "profile", "revision", "site", "owner", "tenant", "target", "server", "begin",
        "cutoff", "end", "budget", "unit", "handoff", "model", "level"
    })
    origin(plan["site"])
    require(all(label(plan[k]) for k in ("profile", "revision", "tenant", "owner", "unit"))
            and (plan["target"] == "default" and plan["server"] == ""
                 or plan["target"] == "named" and label(plan["server"])))
    require(plan["handoff"] is True, "handoff")
    require(type(plan["budget"]) is str and re.fullmatch(r"(0|[1-9]\d{0,11})(\.\d{1,8})?", plan["budget"], re.ASCII)
            and Decimal(plan["budget"]) > 0, "budget")
    require(all(type(plan[k]) is int and 0 < plan[k] < 2**53 for k in ("begin", "cutoff", "end"))
            and plan["begin"] < plan["cutoff"] < plan["end"] and now < plan["cutoff"], "window")
    model = plan["model"]
    require(plan["level"] in ("read", "probe", "predict") and
            (plan["level"] == "predict") == (model is not None), "scope")
    total = check_model(model) if model is not None else None
    return dict(scope=fingerprint(plan), stop_margin_seconds=plan["end"] - plan["cutoff"],
                model_bytes=total, project_access=False, server_control=False,
                start_by="owner", stop_by="owner", actual_charge=None, settlement="unverified",
                balance_difference=None, shutdown_confirmed=False, billing_stopped=None)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


if __name__ == "__main__":
    # stdin only, no HTTP, credential, live session, execution or recovery command.
    import sys
    import time
    try:
        raw = sys.stdin.buffer.read(131073)
        require(len(raw) <= 131072)
        data = json.loads(raw, object_pairs_hook=unique)
        print(json.dumps(validate(data, time.time()), allow_nan=False))
    except Exception:
        sys.exit("Invalid manual workspace plan")
