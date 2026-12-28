"""Single-GPU teaching deployment. All comparisons use bytes, never rounded display units."""
import json
import math
import re
from decimal import Decimal
from pathlib import Path

from utt import large_model_catalog as policy
from .deploy_spec import need, MIB

GIB = 1024 * MIB
PROMPT_ALLOWANCE = 4096  # planning envelope only; the real prompt is measured before each generation


def positive(n):
    return type(n) is int and 0 < n < 2**53


def limit_bytes(choice):
    if "vram_gib" not in choice:
        return None
    value = choice["vram_gib"]
    need(type(value) is str and re.fullmatch(r"(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,3})?", value)
         and Decimal(value) > 0, "单卡显存上限须为正数，最多三位小数，单位 GiB")
    return int(Decimal(value)*GIB)


def geometry(config):
    layers = config.get("num_hidden_layers")
    heads = config.get("num_attention_heads")
    kv_heads = config.get("num_key_value_heads", heads)
    hidden = config.get("hidden_size")
    context = config.get("max_position_embeddings")
    need(all(positive(x) for x in (layers, heads, kv_heads, hidden, context)) and
         heads % kv_heads == 0, "无法核实注意力结构，不能预估显存")
    dim = config.get("head_dim")
    if dim is None:
        need(hidden % heads == 0, "无法核实注意力头维度")
        dim = hidden // heads
    need(positive(dim), "注意力头维度无效")
    return dict(layers=layers, kv_heads=kv_heads, head_dim=dim, context=context)


def planning_tokens(context):
    lesson = json.loads((Path(__file__).resolve().parents[1]/"lesson/study.json").read_bytes())
    outputs = max(lesson[k]["max_tokens"] for k in ("baseline", "variant"))
    return min(context, PROMPT_ALLOWANCE + outputs)


def estimate(weights, geo, tokens):
    need(all(positive(n) for n in (weights, geo["layers"], geo["kv_heads"], geo["head_dim"],
                                   geo["context"], tokens)) and tokens <= geo["context"], "显存估算参数无效")
    # Single sequence, K + V, both supported deployment precisions use two bytes.
    kv = 2 * 2 * geo["layers"] * geo["kv_heads"] * geo["head_dim"] * tokens
    return _estimate_bytes(weights, kv, tokens)


def _estimate_bytes(weights, kv, tokens):
    overhead = math.ceil(max(policy.ACTIVATION_BASE_MIN_GIB*GIB, weights*policy.ACTIVATION_BASE_WEIGHTS_RATIO)
                         + tokens/1024*policy.ATTENTION_WORKSPACE_GIB_PER_1024_TOKENS*GIB)
    runtime = max(GIB, kv + overhead)
    need(positive(weights + runtime), "显存估算超出范围")
    # Keep the previous 1 GiB floor, plus the catalog's safety fraction.
    required = math.ceil((weights + runtime) / (1 - policy.DEFAULT_SAFETY_RATIO))
    need(positive(required), "显存估算超出范围")
    return dict(weights=weights, tokens=tokens, kv=kv, overhead=overhead,
                reserve=required-weights-kv-overhead, required=required)


def check_memory(plan, free, total, *, tokens=None, allocated=0):
    need(positive(total) and type(free) is int and 0 <= free <= total and
         type(allocated) is int and 0 <= allocated <= total, "无法核实单卡总显存或空闲显存")
    need(plan["total"] == total, "单卡显存规格已变化，请重新预检")
    cap = plan["cap"]
    need(cap is None or positive(cap), "显存上限无效")
    ceiling = min(total, cap if cap is not None else total)
    used = max(plan["weights"], allocated)
    demand = estimate(used, plan["geometry"], plan["tokens"] if tokens is None else tokens)
    # After loading, model allocations already reduce free VRAM. Do not count them twice.
    headroom = min(free, ceiling - used) if tokens is not None else min(free, ceiling)
    needed = demand["required"] - (used if tokens is not None else 0)
    need(headroom >= needed,
         f"显存不足。{'推理还' if tokens is not None else '预计'}需 {needed/GIB:.3f} GiB，"
         f"可用预算 {max(0,headroom)/GIB:.3f} GiB。请选更小的模型或核实单卡额度")
    return dict(**demand, budget=headroom, spare=headroom-needed, cap=cap,
                tight=needed > headroom * policy.TIGHT_VRAM_FRACTION)


def make_plan(choice, manifest, total):
    size = sum(f["bytes"] for f in manifest["files"].values())
    geo = manifest["geometry"]
    return dict(weights=max(size, manifest.get("weight_floor", 0)), geometry=geo,
                tokens=planning_tokens(geo["context"]), cap=limit_bytes(choice), total=total)


def host_loading_ram(weights):
    need(positive(weights), "权重字节数无效")
    return math.ceil(weights * (1 + policy.HOST_LOADING_OVERHEAD_RATIO)
                     + policy.HOST_LOADING_FIXED_OVERHEAD_GIB * GIB)


def read_host_ram():
    """Read host RAM (available, total) in bytes using pure stdlib; returns (None, None) if unavailable."""
    import os
    import sys
    try:
        if sys.platform == "win32":
            import ctypes
            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            st = _MemStatus(dwLength=ctypes.sizeof(_MemStatus))
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullAvailPhys), int(st.ullTotalPhys)
        elif os.path.isfile("/proc/meminfo"):
            vals = {}
            with open("/proc/meminfo", encoding="ascii", errors="ignore") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                        vals[parts[0]] = int(parts[1]) * 1024
            if "MemTotal:" in vals and "MemAvailable:" in vals:
                total, avail = vals["MemTotal:"], vals["MemAvailable:"]
                # Respect Linux cgroup memory limit when running inside a cloud container.
                for cg_max, cg_cur in (
                    ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                    ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
                ):
                    if os.path.isfile(cg_max) and os.path.isfile(cg_cur):
                        raw_max = open(cg_max, encoding="ascii").read().strip()
                        if raw_max.isdigit():
                            cg_limit = int(raw_max)
                            cg_used = int(open(cg_cur, encoding="ascii").read().strip())
                            if 0 < cg_limit < total:
                                total = cg_limit
                                avail = min(avail, max(0, cg_limit - cg_used))
                            break
                return avail, total
    except Exception:
        pass
    return None, None


def check_host_ram(weights, available_ram, *, total_ram=None, cap_ram=None):
    need(type(available_ram) is int and 0 <= available_ram < 2**53, "无法核实主机可用内存")
    if total_ram is not None:
        need(positive(total_ram) and available_ram <= total_ram, "主机内存总量异常")
    if cap_ram is not None:
        need(positive(cap_ram), "主机内存上限无效")
    budget_ram = min(available_ram, cap_ram) if cap_ram is not None else available_ram
    required_ram = host_loading_ram(weights)
    need(budget_ram >= required_ram,
         f"主机内存不足，加载权重预计需 {required_ram/GIB:.3f} GiB，当前可用 {max(0,budget_ram)/GIB:.3f} GiB，已阻止以防容器 OOM")
    return dict(required_ram=required_ram, budget_ram=budget_ram,
                spare_ram=budget_ram - required_ram,
                tight_ram=required_ram > budget_ram * policy.TIGHT_VRAM_FRACTION)


def check_cpu_memory(plan, free_ram, total_ram, *, tokens=None):
    need(positive(total_ram) and type(free_ram) is int and 0 <= free_ram <= total_ram,
         "无法核实 CPU 主机内存")
    need(plan["total"] == total_ram, "主机内存规格已变化，请重新预检")
    cap = plan["cap"]
    need(cap is None or positive(cap), "内存上限无效")
    ceiling = min(total_ram, cap if cap is not None else total_ram)
    demand = estimate(plan["weights"], plan["geometry"], plan["tokens"] if tokens is None else tokens)
    required = max(demand["required"], host_loading_ram(plan["weights"]))
    headroom = min(free_ram, ceiling)
    need(headroom >= required,
         f"CPU 主机内存不足。预计需 {required/GIB:.3f} GiB，可用预算 {max(0,headroom)/GIB:.3f} GiB。请选更小的模型或改用 GPU")
    return {**demand, "required": required, "budget": headroom, "spare": headroom - required, "cap": cap,
            "tight": required > headroom * policy.TIGHT_VRAM_FRACTION, "device_mode": "cpu"}


def on_device(plan, cuda, device, tokens=None):
    free, total = cuda.mem_get_info(device)
    allocated = cuda.memory_allocated(device) if tokens is not None else 0
    return check_memory(plan, free, total, tokens=tokens, allocated=allocated)


def reference(model):
    """Offline catalog hint only. Never substitutes for workspace checks."""
    g = model["kv_cache_geometry"]
    geo = dict(layers=g["layers"], kv_heads=g["num_key_value_heads"], head_dim=g["head_dim"],
               context=model["context_window"])
    return estimate(model["parameter_count"]*2, geo, planning_tokens(geo["context"]))["required"]


def registered_reference(record, transfer_bytes):
    """Normalize an existing compatible two-byte profile to the lesson token budget."""
    try:
        vram = record["compatibility"]["vram"]
        context, params = record["context_limit"], record["parameter_count"]
        kv = vram["kv_cache_per_token_bytes"]
        if (record.get("enabled", True) is not True or
                record.get("provider", "huggingface") != "huggingface" or
                record["compatibility_state"] not in ("COMPATIBLE", "COMPATIBLE_PENDING_VERIFICATION",
                                                      "TIGHT_VRAM", "INSUFFICIENT_VRAM") or
                record["weight_format"] not in ("safetensors", "safetensors-sharded") or
                vram["dtype"] not in ("bfloat16", "float16") or
                not all(positive(x) for x in (kv, context, params, record["weight_bytes"])) or context < 4096):
            return None
        tokens = planning_tokens(context)
        weights = max(params*2, record["weight_bytes"], transfer_bytes)
        return _estimate_bytes(weights, kv*tokens, tokens)["required"]
    except (LookupError, TypeError, ValueError, OverflowError, OSError):
        return None
