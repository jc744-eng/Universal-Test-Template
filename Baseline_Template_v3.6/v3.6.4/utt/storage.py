"""可靠写盘：唯一临时文件 + fsync + 原子替换；追加账本带 fsync。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

_LOCK = threading.Lock()


def _long_path(path) -> str:
    text = os.fspath(path)
    if os.name == "nt":
        absolute = os.path.abspath(text)
        if len(absolute) >= 250 and not absolute.startswith("\\\\?\\"):
            return "\\\\?\\" + absolute
        return absolute
    return text


def atomic_write_bytes(path, data: bytes) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 线程 + 进程 + 随机数三唯一，避免并发写同一文件时临时文件互相覆盖。
    token = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    temporary = path.with_name(f".{path.name}.{token}.tmp")
    try:
        with open(_long_path(temporary), "wb") as stream:
            stream.write(data)
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
        last_error = None
        for attempt in range(60):
            try:
                os.replace(_long_path(temporary), _long_path(path))
                last_error = None
                break
            except PermissionError as exc:  # Windows 上并发替换/短暂占用时重试
                last_error = exc
                time.sleep(0.005 * min(attempt + 1, 10))
        if last_error is not None:
            raise last_error
    finally:
        if os.path.exists(_long_path(temporary)):
            try:
                os.unlink(_long_path(temporary))
            except OSError:
                pass
    return path


def atomic_write_text(path, text: str, encoding: str = "utf-8") -> Path:
    return atomic_write_bytes(path, str(text).encode(encoding))


def atomic_write_json(path, value, *, indent: int = 2) -> Path:
    payload = json.dumps(value, ensure_ascii=False, indent=indent) + "\n"
    return atomic_write_bytes(path, payload.encode("utf-8"))


def append_jsonl(path, entry, *, dedupe_field: str = "") -> bool:
    """追加一行 JSON；dedupe_field 非空时若已有相同字段值则跳过。返回是否写入。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False)
    with _LOCK:
        if dedupe_field and path.is_file():
            key = entry.get(dedupe_field)
            try:
                for old in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    if not old.strip():
                        continue
                    try:
                        if json.loads(old).get(dedupe_field) == key:
                            return False
                    except ValueError:
                        continue
            except OSError:
                pass
        with open(_long_path(path), "a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
    return True
