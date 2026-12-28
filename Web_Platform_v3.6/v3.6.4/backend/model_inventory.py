"""A finite, consented read of the current account's AUP Jupyter GPU choices."""
from dataclasses import replace
from decimal import Decimal
import re
import threading
from urllib.parse import urlsplit

from . import aup_readonly as ro

_UNITS = {"GB": 10**9, "GiB": 2**30, "Gi": 2**30, "MB": 10**6, "MiB": 2**20, "Mi": 2**20}
_REQ_MEM = re.compile(r"^\s*([1-9]\d{0,6}(?:\.\d{1,3})?)\s*(GiB|Gi|GB|MiB|Mi|MB)\s*$", re.ASCII)
_REQ_CPU = re.compile(r"^\s*([1-9]\d{0,3}(?:\.\d{1,2})?)\s*$", re.ASCII)
_MEMORY = re.compile(r"([1-9]\d{0,6}(?:\.\d{1,3})?)\s*(GiB|GB|MiB|MB)"
                     r"(?:\s+(?:LPDDR|GDDR|HBM)[0-9A-Z]*)?", re.ASCII)
# An accelerator description can also discuss host or aggregate memory.
# Only permit known separators between the accelerator heading and capacity.
_DETAIL = re.compile(r"(?:compute units?\s*:?\s*[0-9]+|[0-9]+\s*compute units?|vram|"
                     r"(?:gpu|video|device)\s+memory|显存|顯存)", re.I | re.ASCII)
_OTHER_SCOPE = re.compile(
    r"\b(?:host|system|cpu|ram|dram|main|shared|unified|storage|disk|ssd|hdd|swap|"
    r"total|combined|aggregate|server|node|cache|ddr[0-9]*|memory)\b|"
    r"(?:host|system|cpu|main|shared|unified)(?:memory|ram)|"
    r"\b(?:[2-9]|[1-9][0-9]+)\s*(?:x\b|×|gpus?\b|cards?\b)|"
    r"内存|記憶體|主机|主機|系统|系統|共享|共用|合计|合計|总计|總計|磁盘|磁碟|硬盘|硬碟",
    re.I | re.ASCII)
_lock = threading.Lock()
_reader = None
site_origin = None


def capacity(spec):
    if type(spec) is not dict or not enabled(spec):
        return None
    text = spec.get("description")
    if type(text) is not str or len(text) > 1024:
        return None
    # Accept only the accelerator's dedicated capacity segment. No RAM fallback.
    if len(re.findall(r"(?i)\d\s*(?:[GMKT]i?B)", text)) != 1:
        return None
    parts = [s.strip() for s in text.split("|")]
    if any(not _DETAIL.fullmatch(x) for x in parts[1:-1]):
        return None
    if len(parts) > 1:
        heading = parts[0]
        if not heading or (not _DETAIL.fullmatch(heading) and _OTHER_SCOPE.search(heading.replace("_", " "))):
            return None
    match = _MEMORY.fullmatch(parts[-1])
    if not match:
        return None
    value, unit = match.groups()
    count = int(Decimal(value)*_UNITS[unit])
    if count * 1000 >= 2**30 and count < 2**53:
        return count, f"{value} {unit}"


def enabled(obj):
    return (all(obj.get(k, True) is True for k in ("enabled", "allowed", "selectable", "authorized",
                                                 "accessible", "canUse", "canSpawn", "available"))
            and all(obj.get(k, False) is False for k in ("disabled", "hidden", "restricted", "denied")))


def keys(values):
    ro.check(type(values) is list and all(type(k) is str and re.fullmatch(r"[\w.-]{1,128}", k, re.ASCII)
                                         for k in values) and len(set(values)) == len(values))
    return set(values)


def parse_memory_requirement(value):
    if type(value) is int and 0 < value < 2**53:
        return value, f"{value / 2**30:.2f} GiB"
    if type(value) is not str:
        return None
    m = _REQ_MEM.fullmatch(value)
    if not m:
        return None
    num, unit = m.groups()
    count = int(Decimal(num) * _UNITS[unit])
    if 0 < count < 2**53:
        return count, f"{num} {unit}"
    return None


def parse_cpu_requirement(value):
    if type(value) is int and 0 < value <= 4096:
        return value
    if type(value) is str:
        m = _REQ_CPU.fullmatch(value)
        if m:
            n = Decimal(m.group(1))
            return int(n) if n == int(n) else float(n)
    return None


def resource_title(item):
    """Keep a short UI label, not arbitrary metadata, image paths or environment values."""
    def label(value):
        if not isinstance(value,str):
            return None
        value=value.strip()
        if (not re.fullmatch(r"[\w .,+/()·\-（）→]{1,96}",value)
                or re.search(r"(?i)(?:^|[ /])(?:sk-|hf_|gh[pousr]_|github_pat_|bearer |[a-z0-9_-]{44,})",value)):
            return None
        return value
    meta=item.get("metadata") if isinstance(item.get("metadata"),dict) else {}
    direct=label(item.get("displayName")) or label(meta.get("displayName")) or label(item.get("name"))
    if direct:
        return direct
    title=label(meta.get("description"))
    group=label(meta.get("group"))
    if group and title and group.casefold() not in title.casefold() and len(group)+len(title)+3<=96:
        return group+" → "+title
    return title


def project(doc, catalog, *, with_cards=False, include_cpu=False):
    for obj in (doc, catalog):
        ro.check(obj.get("success", True) is True and obj.get("ok", True) is True and enabled(obj))
    global_keys = keys(doc["acceleratorKeys"])
    specs = catalog["accelerators"]
    ro.check(type(specs) is dict and type(doc["resources"]) is list)
    seen, choices, unknown = set(), set(), 0
    cards = []
    cpu_profiles = []
    resource_limits = {}
    for row in doc["resources"]:
        ro.check(type(row) is dict and ro.valid_label(row.get("key")) and row["key"] not in seen)
        seen.add(row["key"])
        meta, req = row["metadata"], row["requirements"]
        ro.check(type(meta) is dict and type(req) is dict)
        if not all(map(enabled, (row, meta, req))):
            continue
        if meta.get("resourceType") != "notebook" or meta.get("launchMode") == "code-server":
            if meta.get("accelerator") == "GPU" and not meta.get("resourceType"):
                unknown += 1
            continue
        mem_parsed = parse_memory_requirement(req.get("memory"))
        cpu_parsed = parse_cpu_requirement(req.get("cpu"))
        if include_cpu and (mem_parsed or cpu_parsed is not None):
            resource_limits[row["key"]] = dict(
                host_ram_bytes=mem_parsed[0] if mem_parsed else None,
                host_ram_label=mem_parsed[1] if mem_parsed else None,
                cpu_cores=cpu_parsed,
            )
        title=row.get("displayName")
        if include_cpu and isinstance(title,str) and len(title)<=96 and ro.valid_label(title):
            resource_limits.setdefault(row["key"],{})["title"]=title
        gpu = [v for k, v in req.items() if k == "gpu" or k.endswith("/gpu")]
        if meta.get("accelerator") != "GPU":
            if include_cpu and not gpu and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", row["key"]):
                if mem_parsed:
                    label_parts = []
                    if cpu_parsed is not None:
                        label_parts.append(f"{cpu_parsed} CPU")
                    label_parts.append(f"RAM {mem_parsed[1]}")
                    cpu_profiles.append(dict(
                        resource=row["key"], accelerator="cpu", compute_type="cpu",
                        name=f"CPU ({' / '.join(label_parts)})",
                        cpu_cores=cpu_parsed, capacity=mem_parsed[0], label=mem_parsed[1],
                    ))
            continue
        if len(gpu) != 1 or type(gpu[0]) not in (int, str) or not re.fullmatch("[1-9][0-9]*", str(gpu[0])):
            unknown += 1
            continue
        if str(gpu[0]) != "1":
            continue
        offered = keys(meta.get("acceleratorKeys", []))
        if not offered or offered - global_keys:
            unknown += 1
        choices.update(offered & global_keys)
        if with_cards and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", row["key"]):
            for key in sorted(offered & global_keys):
                item = specs.get(key)
                size = capacity(item)
                if not size or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", key) or key.lower()=="auto":
                    continue
                name = item.get("displayName") or item.get("name") or key
                if not ro.valid_label(name) or len(name)>120:
                    name=key
                cards.append(dict(resource=row["key"], accelerator=key, name=name, label=size[1], capacity=size[0]))
    sizes = []
    for key in sorted(choices):
        spec = specs.get(key)
        if type(spec) is dict and not enabled(spec):
            continue
        value = capacity(spec)
        if value:
            sizes.append(value)
        else:
            unknown += 1
    count, label = max(sizes, default=(None, None))
    extra = {}
    if with_cards:
        extra["cards"] = cards
    if include_cpu:
        extra["cpu_profiles"] = cpu_profiles
        extra["resource_limits"] = resource_limits
    return dict(max_bytes=count, label=label, known=len(sizes), incomplete=bool(unknown),
                stock_verified=False, permission_verified=False, **extra)


def configure(site):
    """Only the local launcher supplies a trusted HTTPS origin, never HTTP input."""
    global _reader, site_origin
    ro.check(_reader is None and type(site) is str and
             re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/?", site))
    parsed = urlsplit(site)
    ro.check(parsed.hostname and parsed.port != 0 and parsed.path in ("", "/"))
    config = ro.load_config(overrides={"base_url": site.rstrip("/"), "trusted_hosts": (parsed.hostname,)})
    token = ro.load_token(config)
    site_origin = config.cloud.base_url
    _reader = lambda: inspect(config, token)


def inspect(config, token):
    base = ro.endpoint(config)
    with ro.HttpTransport(config, token) as client:
        first = ro.continuity(ro.read_user(client, base))
        doc = ro.read_json(client, base, "/resources")
        catalog = ro.read_json(client, base, "/accelerators")
        ro.check(first == ro.continuity(ro.read_user(client, base)))
    return project(doc, catalog)


def query():
    ro.check(_reader is not None and _lock.acquire(blocking=False))
    try:
        return _reader()
    finally:
        _lock.release()
