"""One attended deployment on a user-owned, already running workspace."""
import hashlib
import json
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from .deploy_spec import Denied, MIB, need, resolve, validate_choice
from .deploy_memory import (
    check_cpu_memory, check_host_ram, check_memory, limit_bytes, make_plan, positive, read_host_ram,
)
from .workspace_site import Handler, LocalServer, PrivateChannel, unique

FINAL = {"failed", "cancelled", "completed"}


def hardware(root, dtype, *, device_mode="gpu"):
    import torch
    ram_free, ram_total = read_host_ram()
    disk = shutil.disk_usage(root).free
    if device_mode == "cpu":
        need(positive(ram_total) and type(ram_free) is int and 0 <= ram_free <= ram_total,
             "无法核实 CPU 主机内存容量")
        return dict(device="CPU", device_mode="cpu", free=ram_free, total=ram_total,
                    host_ram_free=ram_free, host_ram_total=ram_total, disk=disk)
    need(torch.cuda.is_available() and torch.cuda.device_count() == 1, "需要一张可用的 GPU")
    need(dtype != "bfloat16" or torch.cuda.is_bf16_supported(), "当前设备不支持所选精度")
    free, total = torch.cuda.mem_get_info(0)
    result = dict(device=torch.cuda.get_device_properties(0).name, free=free, total=total, disk=disk)
    if ram_free is not None and ram_total is not None:
        result.update(host_ram_free=ram_free, host_ram_total=ram_total)
    return result


def capacity(root, choice, manifest):
    mode = choice.get("device_mode", "gpu")
    stats = hardware(root, choice["dtype"], device_mode=mode) if mode == "cpu" else hardware(root, choice["dtype"])
    size = sum(x["bytes"] for x in manifest["files"].values())
    need(positive(stats.get("total")) and positive(stats.get("disk")), "无法核实显存或磁盘容量")
    plan = make_plan(choice, manifest, stats["total"])
    if "memory_plan" in manifest:
        need(plan == manifest["memory_plan"], "设备容量或预检配置已变化")
    if mode == "cpu":
        memory = check_cpu_memory(plan, stats["free"], stats["total"])
        host_ram = dict(required_ram=memory["required"], budget_ram=memory["budget"],
                        spare_ram=memory["spare"], tight_ram=memory["tight"])
    else:
        memory = check_memory(plan, stats["free"], stats["total"])
        host_ram = None
        if stats.get("host_ram_free") is not None:
            host_ram = check_host_ram(plan["weights"], stats["host_ram_free"],
                                      total_ram=stats.get("host_ram_total"))
    need(stats["disk"] >= size + 128*MIB, "可用磁盘不足")
    out = dict(**stats, size=size, memory=memory)
    if host_ram is not None:
        out["host_ram"] = host_ram
    return out


class Job(PrivateChannel):
    def __init__(self, password, deadline, root, execute, *, exported_choice=None):
        super().__init__(password, deadline)
        self.root, self.execute = root, execute
        self.exported_limit = (exported_choice or {}).get("vram_gib")
        self.cancel = threading.Event()
        self.delivered = threading.Event()
        self.current = dict(state="idle", fee=None, settled=False, simulated=False)
        self.thread = None

    def update(self, **fields):
        with self.lock:
            self.current.update(fields)

    def snapshot(self):
        with self.lock:
            remaining = max(0, int(self.deadline-time.monotonic()))
            return dict(**self.current, remaining=remaining, exported_limit=self.exported_limit)

    def operation(self, op, data):
        with self.lock:
            need(type(data) is dict)
            state = self.current["state"]
            if op == "status" and not data:
                if state in FINAL:
                    self.delivered.set()
                return self.snapshot()
            need(self.active() and not self.cancel.is_set())
            if op == "capacity" and not data and state in {"idle", "ready", "rejected"}:
                stats = hardware(self.root, "float16")
                free, total = stats["free"], stats["total"]
                need(positive(total) and type(free) is int and 0 <= free <= total, "无法核实单卡显存")
                return dict(total=total, free=free)
            if op == "cancel" and data == {} and state not in FINAL:
                self.cancel.set()
                self.update(state="cancelling" if self.thread and self.thread.is_alive() else "cancelled")
            elif op == "preview" and state in {"idle", "ready", "rejected"}:
                need(set(data) == {"choice", "allow_metadata"} and data["allow_metadata"] is True)
                self.current = dict(state="rejected", fee=None, settled=False, simulated=False)
                choice = validate_choice(data["choice"])
                if self.exported_limit is not None:
                    cap = limit_bytes(choice)
                    need(cap is not None and cap <= limit_bytes({"vram_gib": self.exported_limit}),
                         "本次显存上限不能超过导出时的限制")
                need(self.snapshot()["remaining"] > choice["seconds"], "剩余操作窗口不足")
                self.choice = choice
                self.current = dict(state="checking", choice=self.choice, fee=None, settled=False, simulated=False)
                self.start(self.preview)
            elif op == "run" and state == "ready":
                need(set(data) == {"ticket", "confirmed"} and data["confirmed"] is True and
                     isinstance(data["ticket"], str) and secrets.compare_digest(self.current["ticket"], data["ticket"])
                     and time.monotonic() < self.expires and self.snapshot()["remaining"] > self.choice["seconds"],
                     "确认已过期，请重新预检")
                self.current.pop("ticket")
                self.update(state="starting")
                self.start(self.run)
            else:
                raise Denied("状态已变化，请查看本场记录，勿重发")
            return self.snapshot()

    def start(self, action):
        self.thread = threading.Thread(target=self.worker, args=(action,), daemon=True)
        self.thread.start()

    def worker(self, action):
        preview = action == self.preview
        try:
            result = action()
        except Exception as exc:
            result = dict(state="rejected" if preview else "failed",
                          error=str(exc) if isinstance(exc, Denied) else
                          ("未能核实仓库、文件或设备，请检查网络与兼容性" if preview else
                           "运行未完整确认。请检查本场记录并停机核账，禁止重发"))
        with self.lock:
            if self.cancel.is_set() or not self.active():
                result = dict(state="cancelled", error="已中止或超时，已发生的消耗未知。请停机核账")
            self.update(**result)

    def preview(self):
        self.manifest = resolve(self.choice, self.cancel.is_set)
        need(not self.cancel.is_set(), "已取消")
        stats = capacity(self.root, self.choice, self.manifest)
        self.manifest["memory_plan"] = make_plan(self.choice, self.manifest, stats["total"])
        if getattr(self, "project_hash", None):
            self.manifest["project_sha256"] = self.project_hash
        self.raw = json.dumps(self.manifest, sort_keys=True).encode()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.expires = time.monotonic() + 120
        return dict(state="ready", ticket=secrets.token_hex(24), manifest=self.digest,
                    commit=self.manifest["commit"], license=self.manifest["license"], **stats)

    def run(self):
        need(self.choice.get("device_mode", "gpu") == "gpu",
             "当前三实践执行器（three.py）仅支持单卡 GPU；CPU 仅用于目录发现与容量预检。")
        stats = capacity(self.root, self.choice, self.manifest)
        need(stats["device"] == self.current["device"] and self.active() and not self.cancel.is_set(),
             "设备或授权已变化")
        self.update(**stats)
        with (self.root/"chosen.json").open("xb") as fp:
            fp.write(self.raw)
        result = self.execute(self)
        device, counts, rows = result["device"], result["counts"], result["experiments"]
        need(type(device["load_count"]) is int and counts["simulated"] is device["simulated"]
             and all(type(counts[n]) is int for n in ("posts", "generations", "completed"))
             and device["model"] == self.choice["repo"] and device["commit"] == self.manifest["commit"]
             and device["manifest"] == self.digest and device["name"] == stats["device"]
             and device["dtype"] == self.choice["dtype"] and device["load_count"] == 1
             and type(device["simulated"]) is bool and len(rows) == 3
             and counts == dict(simulated=device["simulated"], posts=3, generations=3, completed=3))
        need(all(r["wire"]["request"]["model"] == device["model"] and
                 r["answer"]["simulated"] is device["simulated"] and r["card"]["valid"] is True
                 for r in rows))
        if getattr(self, "project_hash", None):
            need(result["plan"]["personal"]["sha256"] == self.project_hash)
        return dict(state="completed", simulated=device["simulated"],
                    rows=[{k: r["card"][k] for k in ("passed", "use_cases", "line_covered", "line_total",
                                                      "branch_ratio")} for r in rows])


def local_origin(origin):
    need(type(origin) is str and re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[1-9][0-9]{0,4}", origin)
         and 1024 <= int(origin.rsplit(":", 1)[1]) <= 65535, "请从本机网站操作")
    return origin


class Bridge(Handler):
    """Only encrypted commands from the exact local website via a private loopback forward."""
    def valid(self):
        hosts = self.headers.get_all("Host") or []
        return (self.headers.get_all("Origin") == [self.server.origin] and len(hosts) == 1
                and re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", hosts[0])
                and self.path in ("/deploy/id", "/deploy/status", "/deploy/capacity", "/deploy/preview", "/deploy/run", "/deploy/cancel"))

    def end_headers(self):
        if self.valid():
            self.send_header("Access-Control-Allow-Origin", self.server.origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "POST")
        super().end_headers()

    def do_OPTIONS(self):
        self.reply(204 if self.valid() else 403, b"")

    def do_POST(self):
        try:
            need(self.valid())
            packet = json.loads(self.read_body().decode(), object_pairs_hook=unique)
            job = self.server.job
            response = (dict(id=job.session) if self.path == "/deploy/id" and packet == {}
                        else job.exchange(self.path.split("/")[-1], packet))
        except Exception:
            return self.reply(403, {})
        self.reply(200, response)


@contextmanager
def bridge(job, origin):
    with LocalServer(("127.0.0.1", 0), Bridge) as server:
        server.job, server.origin = job, local_origin(origin)
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
