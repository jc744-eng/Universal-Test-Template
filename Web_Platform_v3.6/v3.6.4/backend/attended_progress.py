"""Thread-safe, nonblocking progress for one dedicated AUP browser window."""
import json
import re
import secrets
import threading
import time

from .deploy_spec import Denied


_ACTIONS = {
    "open": "连接 AUP", "close": "断开连接", "login_state": "检查登录",
    "session_discover": "同步余额与算力", "session_boot": "申请开机",
    "session_boot_status": "核实工作区状态", "session_stop": "停机并核账",
    "session_models": "识别云端已有模型", "session_memory": "读取 GPU 显存",
    "session_prepare": "预检模型", "session_load": "加载模型", "session_unload": "卸载模型",
    "session_cache": "核对模型缓存", "session_infer": "运行云端推理",
    "session_delete_model": "核对云端模型文件",
    "compare": "查询官网报价", "history": "读取积分账本", "points": "核实余额",
    "usage_history": "读取官网使用历史", "checkout": "核账", "recheck": "复核扣费",
    "declare": "登记实扣", "reconcile": "确认停机", "inventory": "读取算力目录",
    "session_status": "查询模型状态", "send": "发送工作区文件", "run": "执行工作区任务",
    "quote": "核对报价", "start": "启动工作区", "cancel": "取消任务", "monitor": "核实任务状态",
}
_PHASES = {
    "kernel": "连接工作区内核", "catalog": "查找已下载的版本", "resources": "核对显存、内存和磁盘",
    "manifest": "核对仓库版本与文件清单", "metadata": "校验配置与分词器", "match": "比对云端文件",
    "download": "下载并校验模型文件", "reuse": "校验并复用云端文件", "cache": "保存云端缓存",
    "tokenizer": "加载分词器", "weights": "读取模型权重", "gpu": "将模型载入显存", "verify": "确认模型就绪",
    "unload": "卸载模型并释放显存", "shutdown": "等待官网确认停机", "billing": "核对本场积分",
}
_FILE = re.compile(r"(?:config\.json|tokenizer(?:_config)?\.json|generation_config\.json|merges\.txt|vocab\.json|"
                   r"model(?:-\d{5}-of-\d{5})?\.safetensors(?:\.index\.json)?)", re.ASCII)


class Operation:
    """Only stage codes, approved filenames and counters can cross the progress boundary."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {"active": False}
        self._start = self._updated = 0.0

    def begin(self, action):
        with self._lock:
            now = time.monotonic()
            if self._data["active"]:
                elapsed = int(now - self._start)
                raise Denied(f"正在{self._data['title']}，已用 {elapsed} 秒。请查看当前进度，无需重复提交。")
            self._start = self._updated = now
            label = _ACTIONS.get(action, "处理云端操作")
            self._data = dict(id=secrets.token_hex(8), active=True, action=action, label=label,
                              phase="start", title=label, elapsed=0, quiet=0)

    def stage(self, phase, done=0, total=0, index=0, count=0, name=""):
        if not isinstance(phase, str) or phase not in _PHASES:
            return
        if any(type(n) is not int or not 0 <= n < 2**53 for n in (done, total, index, count)):
            return
        if done > total or index > count or count > 512 or not isinstance(name, str) or (name and not _FILE.fullmatch(name)):
            return
        with self._lock:
            if self._data["active"]:
                self._updated = time.monotonic()
                self._data.update(phase=phase, title=_PHASES[phase], done=done, total=total,
                                  index=index, count=count, file=name)

    def update(self, line):
        if not isinstance(line, str) or len(line) > 220:
            return
        try:
            fields = json.loads(line)
            if isinstance(fields, list) and len(fields) == 6:
                self.stage(*fields)
        except (ValueError, TypeError, RecursionError):
            pass

    def finish(self, success):
        with self._lock:
            if self._data["active"]:
                self._data.update(active=False, succeeded=bool(success),
                                  elapsed=int(time.monotonic() - self._start))

    def snapshot(self):
        with self._lock:
            result = self._data.copy()
            if result["active"]:
                now = time.monotonic()
                result.update(elapsed=int(now-self._start), quiet=int(now-self._updated))
            return result
