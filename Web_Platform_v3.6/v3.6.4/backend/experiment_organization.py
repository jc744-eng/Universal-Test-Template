"""Local display metadata. Never edit a run, its design, or the evidence it produced."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import unicodedata

from . import config
from utt.storage import atomic_write_json

INDEX = ".utt-experiments.json"
LIMITS = {"title": 80, "group": 48, "note": 600}
FIELDS = {"title": "实验名称", "group": "实验分组", "note": "实验备注"}


class Conflict(ValueError):
    """An edit was based on a stale row."""


def clean(fields):
    if not isinstance(fields, dict) or fields.keys() - LIMITS.keys():
        raise ValueError("只能编辑实验名称、分组和备注。")
    result = {}
    for key, value in fields.items():
        if not isinstance(value, str):
            raise ValueError(f"{FIELDS[key]}请填写文字。")
        value = unicodedata.normalize("NFC", value.replace("\r\n", "\n").strip())
        check = value.replace("\n", "") if key == "note" else value
        if len(value) > LIMITS[key] or not check.isprintable():
            raise ValueError(f"{FIELDS[key]}限 {LIMITS[key]} 个可见字符。")
        if key == "group" and value == "未分组":
            value = ""
        result[key] = value
    return result


def supported(root):
    return (root.parent == config.DEFAULT_RUNS_DIR and root.is_dir() and root.resolve() == root
            and not root.is_symlink() and not (root / "run.json").exists()
            and not (root / "attempts").is_dir() and not config.SERVER_MODE)


def _read(root):
    path = root / INDEX
    if not os.path.lexists(path):
        return {"schema": 1, "last": 0, "entries": {}}
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("实验分组文件异常，已停止写入。")
    try:
        doc = json.loads(path.read_bytes())
        if (doc["schema"] != 1 or type(doc["last"]) is not int or doc["last"] < 0
                or not isinstance(doc["entries"], dict)):
            raise ValueError
        used = set()
        for entry in doc["entries"].values():
            number = entry["number"]
            if (type(number) is not int or number in used or not 1 <= number <= doc["last"]
                    or not isinstance(entry["generation"], str)
                    or clean({k: entry[k] for k in LIMITS}) != {k: entry[k] for k in LIMITS}):
                raise ValueError
            used.add(number)
        return doc
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("实验分组文件损坏，已保留原件。请先检查备份。") from None


def _record(path):
    if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
        return {}
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _records(root):
    records = {}
    for folder in root.iterdir():
        if (folder.name in {"derived", "revision-drafts", "__pycache__"} or not folder.is_dir()
                or folder.resolve() != folder or folder.is_symlink()):
            continue
        if not (folder / "run.json").is_file() and not (folder / "attempts").is_dir():
            continue
        run = _record(folder / "run.json")
        base = _record(folder / "baseline.json")
        parent = run.get("parent_experiment")
        if isinstance(parent, dict):
            parent = parent.get("experiment") or parent.get("name")
        source = parent or base.get("experiment") or ""
        records[folder.name] = {
            "created": str(run.get("created_at") or ""),
            "generation": str(run.get("generation_id") or ""),
            "source": source if isinstance(source, str) else "",
            "source_generation": str(base.get("generation_id") or "") if source == base.get("experiment") else "",
        }
    return records


def _version(space, name, entry):
    return hashlib.sha256(json.dumps([space, name, entry], sort_keys=True).encode()).hexdigest()


def _snapshot(root):
    config.ensure_workspace_active(root)
    doc = _read(root)
    records = _records(root)
    entries = doc["entries"]
    for name in list(entries):
        if name not in records:
            del entries[name]
    new = set()
    for name in sorted(records, key=lambda key: (records[key]["created"], key)):
        generation = records[name]["generation"]
        previous = entries.get(name)
        if previous and (not generation or previous["generation"] == generation):
            continue
        doc["last"] += 1
        new.add(name)
        entries[name] = dict(number=doc["last"], generation=generation, title="", group="", note="")
    def source_of(name):
        record = records[name]
        source = record["source"]
        parent = entries.get(source)
        if not parent or source == name:
            return ""
        if record["source_generation"] and record["source_generation"] != parent["generation"]:
            return ""
        return source

    # Only newly arrived children inherit. Moving an existing parent never moves its children.
    for name in new:
        ancestor = source_of(name)
        seen = {name}
        while ancestor in new and ancestor not in seen:
            seen.add(ancestor)
            ancestor = source_of(ancestor)
        if ancestor and ancestor not in seen:
            entries[name]["group"] = entries[ancestor]["group"]
    view = {}
    space = (str(root), root.stat().st_ino)
    for name, entry in entries.items():
        source = source_of(name)
        parent = entries.get(source)
        view[name] = {
            **{k: entry[k] for k in LIMITS}, "number": entry["number"],
            "source_number": parent["number"] if parent else None,
            "source_name": source if parent else "",
            "version": _version(space, name, entry),
        }
    return doc, view


def auto_title(run):
    """A short human label. The original statistical variant always stays available."""
    target = run.get("target_selection")
    raw = target.get("value") if isinstance(target, dict) else None
    short = raw.split("::")[-1].replace("\\", "/").rsplit("/", 1)[-1] if isinstance(raw, str) else ""
    variant = str(run.get("variant") or "")
    parts = [short or variant or "实验"]
    if run.get("design_role") == "revision":
        parts.append(f"改进 {run.get('revision_round') or 1}")
    elif run.get("sample_index") is not None:
        parts.append(f"采样 {run['sample_index']}")
    if type(run.get("temperature")) in (float, int):
        parts.append(f"温度 {run['temperature']:g}")
    return " · ".join(parts)


def listing(root):
    # Read-only even for a pre-existing space. Pin the order on the first write.
    if not supported(root):
        return {}
    with config._PROJECT_LOCK:
        return _snapshot(root)[1]


def prepare(directory, fields):
    """Check display fields separately, before starting or authorizing any work."""
    fields = clean(fields if fields is not None else {})
    root = Path(directory)
    if not supported(root):
        if fields:
            raise ValueError("请先选择本机工作台的实验空间，再填写名称或分组。")
        return {}
    with config._PROJECT_LOCK:
        _read(root)
    return fields


def register(root, output=None, fields=None, source=None):
    """Pin stable numbers at creation, including drafts and failed attempts."""
    if not supported(root):
        return
    with config.history_lock(root), config._PROJECT_LOCK:
        doc, _ = _snapshot(root)
        if output is not None:
            if output.parent != root or output.name not in doc["entries"]:
                raise ValueError("无法在当前空间登记实验。")
            entry = doc["entries"][output.name]
            if source and source.parent == root and source.name in doc["entries"]:
                entry["group"] = doc["entries"][source.name]["group"]
            entry.update(clean(fields or {}))
        atomic_write_json(root / INDEX, doc)


def organize(payload):
    directory = payload.get("runs_dir")
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise ValueError("请选择当前实验空间。")
    root = Path(directory)
    items = payload.get("items")
    changes = clean(payload.get("changes"))
    if (not isinstance(items, list) or not items or not changes
            or (len(items) > 1 and set(changes) != {"group"})):
        raise ValueError("请选择实验。批量操作只支持修改分组。")
    with config.history_lock(root), config._PROJECT_LOCK:
        if not supported(root):
            raise ValueError("只能整理当前工作台的实验空间。")
        doc, rows = _snapshot(root)
        names = set()
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if (not isinstance(name, str) or name not in rows or name in names
                    or rows[name]["version"] != item.get("version")):
                raise Conflict("实验或分组已发生变化，请刷新列表后重试。")
            names.add(name)
        for name in names:
            doc["entries"][name].update(changes)
        # The next edit may start before a refreshed list arrives. Return
        # just the fields written in this request and their committed versions.
        space = (str(root), root.stat().st_ino)
        versions = {name: _version(space, name, doc["entries"][name]) for name in sorted(names)}
        atomic_write_json(root / INDEX, doc)
        return {"updated": len(names), "changes": changes, "versions": versions}
