"""v3.5.5 AUP 上下文容量预算解析与本地精确 Token 计数（规划/预检/派发前共用，离线、不联网、不下载）。

- `resolve_context_budget(settings)`：复用 `aup_service._dynamic_runtime_binding` 与
  `aup_service._runtime_adaptation`（与 `build_runtime_config` / cloud_worker 实际执行配置同源），
  返回模型 `context_limit`、worker 实际强制的 `max_total_tokens`、推荐上下文与每请求输出上限；
  不再把所有模型写死为 8192（legacy 固定基线为 8192，动态登记模型按快照/模型目录配置）。
- `count_input_tokens_exact(prompt, settings, budget=None)`：仅当本地已有可用 tokenizer 时做精确计数
  （tokenizer 的聊天模板渲染 + tokenizer(..., add_special_tokens=False)，与云端 worker 的
  `_apply_chat_template` / `tokenizer(prompt, add_special_tokens=False)` 口径一致）；
  `local_files_only=True`，绝不联网下载 tokenizer 或模型；不可用时返回 None 由调用方回退到估算并标明不确定性。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Mapping

BUDGET_SCHEMA = "utt-context-budget/1"
TOKENIZER_ENV_VAR = "UTT_AUP_LOCAL_TOKENIZER_DIR"

_TOKENIZER_CACHE: dict[str, dict[str, Any]] = {}
_TOKENIZER_LOCK = threading.Lock()


def resolve_context_budget(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """解析当前 AUP 设置实际会使用的上下文/输出预算（与 build_runtime_config 同源；不联网）。"""
    try:
        from . import aup_service  # noqa: WPS433 - 延迟导入避免循环
        aset = aup_service._aup_settings()
        raw = dict(settings or {})
        norm = aset.normalize_aup_settings(raw)
        try:
            binding = aup_service._dynamic_runtime_binding(raw, norm)
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "schema": BUDGET_SCHEMA, "budget_source": "unavailable",
                    "error": f"dynamic_binding_failed: {type(exc).__name__}: {str(exc)[:200]}"}
        dynamic = binding is not None
        snapshot = raw.get("aup_model_snapshot") if isinstance(raw.get("aup_model_snapshot"), Mapping) else {}
        if dynamic:
            # 动态登记模型的上下文上限必须来自实际快照/模型目录配置；二者都缺失/非法时 fail-closed，
            # 不把 _runtime_adaptation 内部的 8192 兜底当作“已配置的模型上限”。
            snap_limit = snapshot.get("context_limit")
            prof = None
            try:
                prof = aup_service._catalog_profile_for_model(str(norm.get("aup_model_name") or ""))
            except Exception:  # noqa: BLE001
                prof = None
            prof_limit = prof.get("context_window") if isinstance(prof, Mapping) else None
            valid_limits = [v for v in (snap_limit, prof_limit) if type(v) is int and v > 0]
            if not valid_limits:
                return {"available": False, "schema": BUDGET_SCHEMA,
                        "budget_source": "cloud_model_registry:missing_context_limit",
                        "error": (f"dynamic_model_context_limit_missing（snapshot.context_limit={snap_limit!r}, "
                                  f"catalog.context_window={prof_limit!r}）")}
        gen_adapt, _model_adapt, info = aup_service._runtime_adaptation(
            name=str(norm.get("aup_model_name") or ""), snapshot=snapshot, norm=norm, dynamic=dynamic)
        max_total = int(gen_adapt.get("max_total_tokens") or 0)
        if max_total <= 0:
            return {"available": False, "schema": BUDGET_SCHEMA, "budget_source": "unavailable",
                    "error": "max_total_tokens_invalid"}
        if dynamic:
            context_limit = int(info.get("context_limit") or 0) or int(snapshot.get("context_limit") or 0)
            recommended = int(info.get("recommended_context_tokens") or 0) or None
            source = f"cloud_model_registry:{info.get('profile_source') or 'snapshot'}:{info.get('profile_id') or ''}".strip(":")
        else:
            context_limit = max_total
            recommended = None
            source = "legacy_defaults"
        if context_limit <= 0:
            return {"available": False, "schema": BUDGET_SCHEMA, "budget_source": "unavailable",
                    "error": "context_limit_invalid"}
        try:
            tmpl_kwargs = json.loads(str(gen_adapt.get("chat_template_kwargs_json") or "{}"))
        except Exception:  # noqa: BLE001
            tmpl_kwargs = {}
        if not isinstance(tmpl_kwargs, dict):
            tmpl_kwargs = {}
        return {
            "available": True, "schema": BUDGET_SCHEMA,
            "context_limit": context_limit,
            "max_total_tokens": max_total,
            "recommended_context_tokens": recommended,
            "max_new_tokens_cap": int(norm.get("aup_max_new_tokens") or 4096),
            "budget_source": source[:160],
            "model": str(norm.get("aup_model_name") or ""),
            "model_revision": str(norm.get("aup_model_revision") or "").lower(),
            "dtype": str(norm.get("aup_dtype") or "").lower(),
            "dynamic": bool(dynamic),
            "chat_template": str(gen_adapt.get("chat_template") or ""),
            "model_family": str(gen_adapt.get("model_family") or ""),
            "chat_template_kwargs": tmpl_kwargs,
            "note": "max_total_tokens 与 aup_service._runtime_adaptation / cloud_worker 实际执行配置同源",
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "schema": BUDGET_SCHEMA, "budget_source": "unavailable",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


# ---------------------------------------------------------------------------
# 本地 tokenizer（仅在本地已有文件时使用；绝不下载）
# ---------------------------------------------------------------------------

def _has_tokenizer_files(path: Path) -> bool:
    try:
        return path.is_dir() and ((path / "tokenizer_config.json").is_file() or (path / "tokenizer.json").is_file())
    except OSError:
        return False


def local_tokenizer_source(settings: Mapping[str, Any] | None) -> tuple[str, str]:
    """返回 (本地 tokenizer 目录, 来源)；未找到返回 ("", "")。只做本地文件存在性检查，不联网。"""
    env_dir = os.getenv(TOKENIZER_ENV_VAR, "").strip()
    if env_dir:
        p = Path(env_dir)
        if _has_tokenizer_files(p):
            return str(p), f"env:{TOKENIZER_ENV_VAR}"
    raw = settings if isinstance(settings, Mapping) else {}
    snap = raw.get("aup_model_snapshot") if isinstance(raw.get("aup_model_snapshot"), Mapping) else {}
    if str(snap.get("source") or "") == "cloud_model_registry":
        try:
            from . import cloud_model_service  # noqa: WPS433
            from utt import cloud_model_cache as cm_cache  # noqa: WPS433
            root = cloud_model_service.cache_root()
            sd = cm_cache.snapshot_dir(root, str(snap.get("repository_id") or ""),
                                       str(snap.get("resolved_revision") or ""))
            if _has_tokenizer_files(sd):
                return str(sd), "cloud_model_registry_local_cache"
        except Exception:  # noqa: BLE001
            pass
    return "", ""


def _load_local_tokenizer(path: str) -> dict[str, Any]:
    with _TOKENIZER_LOCK:
        cached = _TOKENIZER_CACHE.get(path)
        if cached is not None:
            return cached
    result: dict[str, Any]
    try:
        import transformers  # type: ignore  # noqa: WPS433
        tok = transformers.AutoTokenizer.from_pretrained(
            path, local_files_only=True, trust_remote_code=False)
        result = {"tokenizer": tok, "error": ""}
    except Exception as exc:  # noqa: BLE001
        result = {"tokenizer": None, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    with _TOKENIZER_LOCK:
        _TOKENIZER_CACHE[path] = result
    return result


def _manual_chat_prompt(prompt: str, family: str) -> str:
    """与 cloud_worker._manual_chat_prompt（单条 user 消息）一致的回退拼接。"""
    fam = str(family or "").lower()
    if fam == "mistral":
        return "[INST] " + prompt + " [/INST]"
    if fam in {"qwen2", "qwen3", "chatml", ""}:
        return f"<|im_start|>user\n{prompt}<|im_end|>\n<|im_start|>assistant\n"
    return prompt


def _render_chat_prompt(tokenizer: Any, prompt: str, budget: Mapping[str, Any] | None) -> tuple[str, str]:
    """与 cloud_worker._apply_chat_template 对单条 user 消息的口径保持一致。"""
    info = budget if isinstance(budget, Mapping) else {}
    family = str(info.get("chat_template") or info.get("model_family") or "").lower()
    tmpl_kwargs = info.get("chat_template_kwargs") if isinstance(info.get("chat_template_kwargs"), Mapping) else {}
    messages = [{"role": "user", "content": prompt}]
    has_template = bool(getattr(tokenizer, "chat_template", None)) and hasattr(tokenizer, "apply_chat_template")
    if has_template:
        try:
            rendered = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True, **dict(tmpl_kwargs))
            if isinstance(rendered, str) and rendered.strip():
                return rendered, "tokenizer_chat_template"
        except TypeError:
            try:
                rendered = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
                if isinstance(rendered, str) and rendered.strip():
                    return rendered, "tokenizer_chat_template_default_kwargs"
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass
    return _manual_chat_prompt(prompt, family), "manual_fallback:" + (family or "generic")


def count_input_tokens_with_tokenizer(tokenizer: Any, prompt: str,
                                       budget: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """用给定 tokenizer 对象统计（聊天模板渲染后的）输入 token 数（与云端 worker 同口径）。"""
    rendered, template_mode = _render_chat_prompt(tokenizer, prompt, budget)
    ids = tokenizer(rendered, return_tensors=None, add_special_tokens=False)
    input_ids = ids["input_ids"] if isinstance(ids, Mapping) else getattr(ids, "input_ids", ids)
    if hasattr(input_ids, "tolist"):
        input_ids = input_ids.tolist()
    if isinstance(input_ids, (list, tuple)) and input_ids and isinstance(input_ids[0], (list, tuple)):
        input_ids = input_ids[0]
    if not isinstance(input_ids, (list, tuple)) or not input_ids:
        raise ValueError("tokenizer 未返回有效 input_ids")
    return {"exact_input_tokens": int(len(input_ids)), "template_mode": template_mode,
            "prompt_chars": len(prompt)}


def count_input_tokens_exact(prompt: str, settings: Mapping[str, Any] | None,
                             budget: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """本地已有可用 tokenizer 时精确计数；未找到本地 tokenizer 返回 None（调用方回退估算）。"""
    path, source = local_tokenizer_source(settings)
    if not path:
        return None
    loaded = _load_local_tokenizer(path)
    tok = loaded.get("tokenizer")
    if tok is None:
        return {"available": False, "error": str(loaded.get("error") or "local_tokenizer_unavailable"),
                "tokenizer_source": source}
    try:
        counted = count_input_tokens_with_tokenizer(tok, prompt, budget)
        return {
            "available": True,
            "exact_input_tokens": int(counted["exact_input_tokens"]),
            "count_method": "exact_local_tokenizer_apply_chat_template",
            "template_mode": counted.get("template_mode") or "",
            "tokenizer_source": source,
            "prompt_chars": counted.get("prompt_chars"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "tokenizer_source": source}
