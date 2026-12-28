"""Read-only local hardware metadata probe for cross-platform experiment provenance.

Never makes network calls, never leaks hostnames, usernames, or private paths.
Missing or unreadable fields stay None (never fabricated as zero).
"""
from __future__ import annotations

import os
import platform
import sys
from typing import Any

GIB = 1024 ** 3


def read_host_ram() -> tuple[int | None, int | None]:
    """Return (available_bytes, total_bytes) using pure stdlib, or (None, None)."""
    try:
        if sys.platform == "win32":
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MemStatus(dwLength=ctypes.sizeof(_MemStatus))
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullAvailPhys), int(st.ullTotalPhys)
        elif os.path.isfile("/proc/meminfo"):
            vals: dict[str, int] = {}
            with open("/proc/meminfo", encoding="ascii", errors="ignore") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                        vals[parts[0]] = int(parts[1]) * 1024
            if "MemTotal:" in vals and "MemAvailable:" in vals:
                return vals["MemAvailable:"], vals["MemTotal:"]
    except Exception:
        pass
    return None, None


def _probe_gpu() -> tuple[str | None, int | None, int | None]:
    """Read GPU name, single-card VRAM bytes, and device count only if torch is already available."""
    try:
        if "torch" not in sys.modules:
            return None, None, None
        torch = sys.modules["torch"]
        if getattr(torch, "cuda", None) and torch.cuda.is_available():
            count = int(torch.cuda.device_count())
            if count > 0:
                props = torch.cuda.get_device_properties(0)
                name = str(getattr(props, "name", "") or "").strip() or None
                vram = getattr(props, "total_memory", None)
                vram = int(vram) if isinstance(vram, int) and vram > 0 else None
                return name, vram, count
    except Exception:
        pass
    return None, None, None


def probe_local_hardware() -> dict[str, Any]:
    """Capture a privacy-safe hardware snapshot for local model runs."""
    avail_ram, total_ram = read_host_ram()
    gpu_name, gpu_vram, gpu_count = _probe_gpu()
    cores = os.cpu_count()
    return {
        "os": platform.system() or None,
        "arch": platform.machine() or None,
        "cpu_cores": int(cores) if isinstance(cores, int) and cores > 0 else None,
        "host_ram_total_bytes": total_ram,
        "host_ram_available_bytes": avail_ram,
        "gpu_name": gpu_name,
        "gpu_vram_bytes": gpu_vram,
        "gpu_count": gpu_count,
        "python_version": platform.python_version() or None,
        "source": "local_probe",
    }


def format_hardware_label(hw: dict[str, Any] | None, *, platform_kind: str = "") -> str:
    if platform_kind == "external_api":
        return "API 服务（后端硬件待核实）"
    if not isinstance(hw, dict) or not hw:
        return "硬件未记录"
    parts: list[str] = []
    gpu = str(hw.get("gpu_name") or hw.get("device") or hw.get("name") or "").strip()
    vram = hw.get("gpu_vram_bytes") or hw.get("vram_bytes") or hw.get("memory")
    if gpu:
        if isinstance(vram, int) and vram > 0:
            parts.append(f"{gpu} ({vram / GIB:.1f} GiB)")
        else:
            parts.append(gpu)
    dtype = str(hw.get("dtype") or "").strip()
    if dtype:
        parts.append(dtype.upper() if dtype in ("fp16", "bf16", "fp32") else dtype)
    cores = hw.get("cpu_cores")
    ram = hw.get("host_ram_total_bytes")
    if cores or (isinstance(ram, int) and ram > 0):
        cpu_bits = []
        if isinstance(cores, int) and cores > 0:
            cpu_bits.append(f"{cores} 核 CPU")
        if isinstance(ram, int) and ram > 0:
            cpu_bits.append(f"{ram / GIB:.1f} GiB RAM")
        parts.append(" / ".join(cpu_bits))
    if not parts:
        return "硬件未记录"
    return " · ".join(parts)
