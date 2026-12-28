"""v3.4.4 云端模型管理：Hugging Face 元数据与 Safetensors 结构安全解析（不执行仓库代码）。

输入只有：Mock HF / HF 元数据接口返回的配置 JSON、tokenizer 配置、索引与
Safetensors 头部（不加载完整权重字节）；本模块不会执行任何远程仓库 Python 代码，
不会反序列化 pickle/.bin 权重。
"""
from __future__ import annotations

import json
import math
import struct
from typing import Any

from .cloud_model_spec import DTYPE_BYTES, DTYPE_LABELS, normalize_dtype

MAX_HEADER_BYTES = 16 * 1024 * 1024
MAX_TENSORS = 200_000
MAX_RANK = 8
MAX_DIM = 10 ** 15

SAFETENSORS_EXT = ".safetensors"
UNSAFE_WEIGHT_EXTS = (".bin", ".pt", ".pth", ".ckpt", ".pkl", ".pickle", ".msgpack", ".gguf", ".onnx")
METADATA_FILE_NAMES = (
    "config.json", "tokenizer_config.json", "tokenizer.json", "generation_config.json",
    "model.safetensors.index.json",
)
# v3.4.5 P1-2：真实公开模型（如 Qwen2.5-Coder 0.5B/1.5B 的 tokenizer.json 约 7 MB）
# 的元数据文件大小按类型区分上限；下载适配器与本地解析共用同一组上限。
METADATA_FILE_LIMITS = {
    "config.json": 2 * 1024 * 1024,
    "generation_config.json": 2 * 1024 * 1024,
    "tokenizer_config.json": 4 * 1024 * 1024,
    "tokenizer.json": 32 * 1024 * 1024,
    "model.safetensors.index.json": 16 * 1024 * 1024,
}

# 仅用于静态兼容性预检的已知因果语言模型架构表（可按实际依赖版本更新；非实时网络信息）。
SUPPORTED_ARCHITECTURES: dict[str, dict[str, Any]] = {
    "qwen2": {"family": "Qwen2", "min_transformers": "4.37.0", "class_markers": ("Qwen2",)},
    "qwen2_moe": {"family": "Qwen2-MoE", "min_transformers": "4.40.0", "class_markers": ("Qwen2Moe",)},
    "qwen3": {"family": "Qwen3", "min_transformers": "4.51.0", "class_markers": ("Qwen3",)},
    "llama": {"family": "Llama", "min_transformers": "4.28.0", "class_markers": ("Llama",)},
    "mistral": {"family": "Mistral", "min_transformers": "4.28.0", "class_markers": ("Mistral",)},
    "mixtral": {"family": "Mixtral", "min_transformers": "4.36.0", "class_markers": ("Mixtral",)},
    "gemma": {"family": "Gemma", "min_transformers": "4.28.0", "class_markers": ("Gemma",)},
    "gemma2": {"family": "Gemma2", "min_transformers": "4.42.0", "class_markers": ("Gemma2",)},
    "phi": {"family": "Phi", "min_transformers": "4.28.0", "class_markers": ("Phi",)},
    "phi3": {"family": "Phi3", "min_transformers": "4.40.0", "class_markers": ("Phi3",)},
    "gpt2": {"family": "GPT-2", "min_transformers": "4.20.0", "class_markers": ("GPT2",)},
    "gpt_neox": {"family": "GPT-NeoX", "min_transformers": "4.28.0", "class_markers": ("GPTNeoX",)},
    "starcoder2": {"family": "StarCoder2", "min_transformers": "4.38.0", "class_markers": ("Starcoder2",)},
    "codegen": {"family": "CodeGen", "min_transformers": "4.28.0", "class_markers": ("CodeGen",)},
    "falcon": {"family": "Falcon", "min_transformers": "4.28.0", "class_markers": ("Falcon",)},
    "mpt": {"family": "MPT", "min_transformers": "4.30.0", "class_markers": ("Mpt",)},
    "opt": {"family": "OPT", "min_transformers": "4.26.0", "class_markers": ("OPT",)},
    "bloom": {"family": "BLOOM", "min_transformers": "4.26.0", "class_markers": ("Bloom",)},
    "deepseek_v2": {"family": "DeepSeek-V2", "min_transformers": "4.40.0", "class_markers": ("DeepseekV2",)},
    "deepseek_v3": {"family": "DeepSeek-V3", "min_transformers": "4.48.0", "class_markers": ("DeepseekV3",)},
}


def parse_version_tuple(text: Any) -> tuple[int, ...]:
    value = str(text or "").strip().split("+")[0]
    parts: list[int] = []
    for piece in value.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else ()


def version_at_least(actual: Any, minimum: Any) -> bool:
    have = parse_version_tuple(actual)
    need = parse_version_tuple(minimum)
    if not have or not need:
        return False
    width = max(len(have), len(need))
    return have + (0,) * (width - len(have)) >= need + (0,) * (width - len(need))


def is_safe_relative_path(path: Any) -> bool:
    text = str(path or "")
    if not text or len(text) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return False
    if text.startswith(("/", "\\")) or "\\" in text or ":" in text:
        return False
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return True


def parse_safetensors_header(raw: bytes | bytearray | memoryview | None, *,
                             max_header_bytes: int = MAX_HEADER_BYTES) -> dict[str, Any]:
    """解析 Safetensors 文件头（只读 JSON 头，不反序列化张量数据）。"""
    result: dict[str, Any] = {
        "ok": False, "error": "", "header_bytes": 0, "tensor_count": 0,
        "parameter_count": 0, "dtype_counts": {}, "data_bytes": 0, "metadata": {},
    }
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        result["error"] = "缺少 Safetensors 头部字节。"
        return result
    data = bytes(raw)
    if len(data) < 8:
        result["error"] = "Safetensors 文件头长度不足 8 字节。"
        return result
    header_len = struct.unpack("<Q", data[:8])[0]
    if header_len <= 0 or header_len > max_header_bytes:
        result["error"] = f"Safetensors 头部长度非法（{header_len} 字节），拒绝解析。"
        return result
    if 8 + header_len > len(data):
        result["error"] = "Safetensors 头部数据不完整。"
        return result
    body = data[8:8 + header_len]
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        result["error"] = "Safetensors 头部不是合法 UTF-8 JSON。"
        return result
    if not isinstance(parsed, dict):
        result["error"] = "Safetensors 头部须为 JSON 对象。"
        return result
    metadata = parsed.get("__metadata__")
    if metadata is not None and not isinstance(metadata, dict):
        result["error"] = "Safetensors __metadata__ 格式无效。"
        return result
    safe_meta = {}
    for key, value in list((metadata or {}).items())[:64]:
        safe_meta[str(key)[:100]] = str(value)[:300]
    tensor_count = 0
    parameter_count = 0
    dtype_counts: dict[str, int] = {}
    max_end = 0
    for name, spec in parsed.items():
        if name == "__metadata__":
            continue
        tensor_count += 1
        if tensor_count > MAX_TENSORS:
            result["error"] = "Safetensors 张量数量超过解析上限。"
            return result
        if not isinstance(name, str) or not name or len(name) > 512:
            result["error"] = "Safetensors 张量名称无效。"
            return result
        if not isinstance(spec, dict):
            result["error"] = f"Safetensors 张量 {name} 描述无效。"
            return result
        dtype = str(spec.get("dtype") or "").upper()
        shape = spec.get("shape")
        offsets = spec.get("data_offsets")
        if not dtype or not isinstance(shape, list) or len(shape) > MAX_RANK:
            result["error"] = f"Safetensors 张量 {name} 的 dtype/shape 无效。"
            return result
        numel = 1
        for dim in shape:
            if type(dim) is not int or dim < 0 or dim > MAX_DIM:
                result["error"] = f"Safetensors 张量 {name} 的 shape 非法。"
                return result
            numel *= dim
        if (
            not isinstance(offsets, list) or len(offsets) != 2
            or any(type(v) is not int or v < 0 for v in offsets)
            or offsets[0] > offsets[1]
        ):
            result["error"] = f"Safetensors 张量 {name} 的 data_offsets 非法。"
            return result
        parameter_count += numel
        dtype_counts[dtype] = dtype_counts.get(dtype, 0) + numel
        max_end = max(max_end, offsets[1])
    result.update({
        "ok": True, "header_bytes": header_len, "tensor_count": tensor_count,
        "parameter_count": parameter_count, "dtype_counts": dtype_counts,
        "data_bytes": max_end, "metadata": safe_meta,
    })
    return result


def _parse_json_value(value: Any, *, max_bytes: int = 2 * 1024 * 1024) -> tuple[bool, Any, str]:
    if value is None:
        return False, None, "缺失"
    if isinstance(value, dict):
        return True, value, ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) > max_bytes:
            return False, None, "文件超过元数据解析上限"
        try:
            return True, json.loads(raw.decode("utf-8-sig")), ""
        except Exception:  # noqa: BLE001
            return False, None, "不是合法 UTF-8 JSON"
    if isinstance(value, str):
        if len(value.encode("utf-8", errors="ignore")) > max_bytes:
            return False, None, "文件超过元数据解析上限"
        try:
            return True, json.loads(value), ""
        except Exception:  # noqa: BLE001
            return False, None, "不是合法 JSON"
    return False, None, "类型无效"


def _first_int(*candidates: Any) -> int | None:
    for value in candidates:
        if type(value) is int and value > 0:
            return int(value)
    return None


def _get_nested(config: dict[str, Any], key: str) -> Any:
    if key in config:
        return config.get(key)
    text_config = config.get("text_config")
    if isinstance(text_config, dict) and key in text_config:
        return text_config.get(key)
    return None


def _recommended_dtype(config: dict[str, Any]) -> tuple[str, str]:
    for key in ("torch_dtype", "dtype"):
        raw = config.get(key)
        if isinstance(raw, str) and raw.strip():
            ok, normalized, _err = normalize_dtype(raw)
            if ok and normalized in {"float16", "bfloat16", "float32"}:
                return normalized, raw.strip()
            return "float16", raw.strip()
    return "float16", ""


def _architectures(config: dict[str, Any]) -> list[str]:
    raw = config.get("architectures")
    if isinstance(raw, list):
        return [str(item) for item in raw[:8] if isinstance(item, str) and str(item).strip()][:8]
    return []


def _check_architecture(model_type: str, architectures: list[str]) -> tuple[bool, str, str]:
    info = SUPPORTED_ARCHITECTURES.get(model_type)
    if not model_type:
        return False, "缺少 model_type", ""
    if info is None:
        return False, f"架构 model_type=“{model_type}” 不在受支持清单中", ""
    if architectures:
        markers = info.get("class_markers") or ()
        if not any(any(marker.lower() in arch.lower() for marker in markers) for arch in architectures):
            return False, f"架构类 {architectures[0]} 未在受支持清单中（model_type={model_type}）", ""
    return True, "", str(info.get("min_transformers") or "")


def _quantization_summary(config: dict[str, Any]) -> dict[str, Any] | None:
    raw = config.get("quantization_config")
    if not isinstance(raw, dict) or not raw:
        return None
    method = raw.get("quant_method") or raw.get("method") or raw.get("load_in_4bit") and "4bit" or "unknown"
    summary = {"present": True, "method": str(method)[:80]}
    for key in ("bits", "load_in_4bit", "load_in_8bit", "bnb_4bit_quant_type", "group_size"):
        if key in raw and isinstance(raw.get(key), (int, float, str, bool)):
            summary[key] = raw[key]
    return summary


def _context_limit(config: dict[str, Any], tokenizer_config: dict[str, Any] | None) -> int | None:
    candidates = [
        _get_nested(config, "max_position_embeddings"),
        _get_nested(config, "n_positions"),
        _get_nested(config, "seq_length"),
        _get_nested(config, "max_sequence_length"),
    ]
    value = _first_int(*candidates)
    if value and value <= 10_000_000:
        return value
    if isinstance(tokenizer_config, dict):
        tok_max = tokenizer_config.get("model_max_length")
        if type(tok_max) is int and 0 < tok_max <= 10_000_000:
            return tok_max
    return None


def _kv_geometry(config: dict[str, Any]) -> dict[str, Any]:
    layers = _first_int(_get_nested(config, "num_hidden_layers"), _get_nested(config, "n_layer"),
                        _get_nested(config, "num_layers"))
    hidden = _first_int(_get_nested(config, "hidden_size"), _get_nested(config, "n_embd"),
                        _get_nested(config, "d_model"))
    heads = _first_int(_get_nested(config, "num_attention_heads"), _get_nested(config, "n_head"),
                      _get_nested(config, "num_heads"))
    kv_heads = _first_int(_get_nested(config, "num_key_value_heads"), _get_nested(config, "n_head_kv"))
    if kv_heads is None:
        kv_heads = heads
    head_dim = _first_int(_get_nested(config, "head_dim"))
    if head_dim is None and hidden and heads and hidden % heads == 0:
        head_dim = hidden // heads
    complete = bool(layers and hidden and heads and kv_heads and head_dim)
    return {
        "complete": complete, "num_layers": layers, "hidden_size": hidden,
        "num_attention_heads": heads, "num_key_value_heads": kv_heads, "head_dim": head_dim,
    }


def _siblings_index(files: list[Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for item in files or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or item.get("rfilename") or "").strip()
        if not path or not is_safe_relative_path(path):
            continue
        sha = str(item.get("sha256") or item.get("blob_id") or "").strip().lower() or None
        if sha is not None and (len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)):
            sha = None
        size = item.get("size")
        if type(size) is not int or size < 0:
            size = None
        index[path] = {"path": path, "size": size, "sha256": sha}
    return index


def analyze_repository(manifest: dict[str, Any] | None) -> dict[str, Any]:
    """分析 HF 仓库元数据，返回架构、参数规模、权重分片、风险标记与必需文件清单。

    只解析配置 JSON 与 Safetensors 头部，不读取/反序列化权重载荷，不执行远程代码。
    """
    manifest = manifest if isinstance(manifest, dict) else {}
    raw_files = manifest.get("raw_files") if isinstance(manifest.get("raw_files"), dict) else {}
    files_map = _siblings_index(list(manifest.get("files") or []))
    warnings: list[str] = []
    errors: list[str] = []

    config: dict[str, Any] | None = None
    if "config.json" not in files_map:
        errors.append("仓库缺少 config.json，无法识别模型架构。")
    parsed_ok, config_value, config_err = _parse_json_value(
        raw_files.get("config.json"), max_bytes=METADATA_FILE_LIMITS["config.json"])
    if "config.json" in files_map and not parsed_ok:
        errors.append(f"config.json 无法解析：{config_err}。")
    elif parsed_ok and not isinstance(config_value, dict):
        errors.append("config.json 须为 JSON 对象。")
    elif parsed_ok:
        config = config_value
    config = config if isinstance(config, dict) else {}

    tokenizer_config: dict[str, Any] | None = None
    if raw_files.get("tokenizer_config.json") is not None:
        ok, tok_cfg, err = _parse_json_value(
            raw_files.get("tokenizer_config.json"),
            max_bytes=METADATA_FILE_LIMITS["tokenizer_config.json"])
        if ok and isinstance(tok_cfg, dict):
            tokenizer_config = tok_cfg
        else:
            warnings.append(f"tokenizer_config.json 解析失败：{err}。")
    tokenizer_json_ok = False
    tokenizer_json_class = ""
    if raw_files.get("tokenizer.json") is not None:
        ok, tok_json, _err = _parse_json_value(
            raw_files.get("tokenizer.json"), max_bytes=METADATA_FILE_LIMITS["tokenizer.json"])
        tokenizer_json_ok = bool(ok and isinstance(tok_json, dict))
        if tokenizer_json_ok:
            tokenizer_json_class = str(tok_json.get("tokenizer_class") or tok_json.get("type") or "")
    generation_config: dict[str, Any] | None = None
    if raw_files.get("generation_config.json") is not None:
        ok, gen_cfg, _err = _parse_json_value(
            raw_files.get("generation_config.json"),
            max_bytes=METADATA_FILE_LIMITS["generation_config.json"])
        if ok and isinstance(gen_cfg, dict):
            generation_config = gen_cfg

    has_tokenizer_config = isinstance(tokenizer_config, dict)
    has_tokenizer = bool(tokenizer_json_ok or has_tokenizer_config)
    tokenizer_type = str(
        (tokenizer_config or {}).get("tokenizer_class")
        or config.get("tokenizer_type")
        or tokenizer_json_class
        or ("present" if has_tokenizer else "missing")
    )[:120]
    if not has_tokenizer:
        warnings.append("仓库缺少可读的 tokenizer.json / tokenizer_config.json，无法完成加载验证。")

    gated = bool(manifest.get("gated"))
    private = bool(manifest.get("private"))
    if gated:
        warnings.append("仓库为受限（gated）模型，需要认证授权；当前仅支持公开模型。")
    if private:
        warnings.append("仓库为私有（private）模型；当前仅支持公开模型。")

    # 远程代码（auto_map）检测：只检测标记，绝不读取/执行仓库 .py 文件。
    auto_map = config.get("auto_map")
    auto_map_present = isinstance(auto_map, dict) and bool(auto_map)
    requires_remote_code = bool(auto_map_present or config.get("trust_remote_code") is True)
    repo_python_files = sorted(
        path for path in files_map if path.lower().endswith(".py")
    )
    if repo_python_files:
        warnings.append("仓库包含 Python 文件（不会被下载或执行）；仅使用 trust_remote_code=False 的安全加载。")
    if requires_remote_code:
        warnings.append("仓库配置要求自定义远程代码（auto_map），默认拒绝执行未知仓库 Python 代码。")

    architectures = _architectures(config)
    model_type = str(config.get("model_type") or "").strip().lower()
    architecture_supported, architecture_reason, min_transformers = _check_architecture(model_type, architectures)
    if not architecture_supported:
        warnings.append("架构暂不支持：" + architecture_reason + "。")

    quantization_config = _quantization_summary(config)
    recommended_dtype, config_dtype_raw = _recommended_dtype(config)
    context_limit = _context_limit(config, tokenizer_config)
    kv_geometry = _kv_geometry(config)

    # ---- 权重清单与 Safetensors 头部解析 -----------------------------------
    index_info: dict[str, Any] | None = None
    index_error = ""
    if "model.safetensors.index.json" in files_map or raw_files.get("model.safetensors.index.json") is not None:
        ok, idx, err = _parse_json_value(
            raw_files.get("model.safetensors.index.json"),
            max_bytes=METADATA_FILE_LIMITS["model.safetensors.index.json"])
        if not ok or not isinstance(idx, dict):
            index_error = f"model.safetensors.index.json 无法解析：{err or '格式无效'}。"
            warnings.append(index_error)
        else:
            index_info = idx
    safetensors_files = sorted(path for path in files_map if path.lower().endswith(SAFETENSORS_EXT))
    unsafe_weight_files = sorted(
        path for path in files_map if path.lower().endswith(UNSAFE_WEIGHT_EXTS)
    )
    expected_shards: list[str] = []
    index_valid = False
    if index_info is not None:
        weight_map = index_info.get("weight_map")
        if not isinstance(weight_map, dict) or not weight_map:
            warnings.append("Safetensors 索引缺少有效 weight_map。")
        else:
            invalid_paths = [str(v) for v in weight_map.values() if not is_safe_relative_path(v) or not str(v).lower().endswith(SAFETENSORS_EXT)]
            if invalid_paths:
                errors.append("Safetensors 索引引用了非法权重路径，拒绝使用。")
            else:
                expected_shards = sorted({str(v) for v in weight_map.values()})
                index_valid = True
    elif safetensors_files:
        expected_shards = list(safetensors_files)

    missing_shards = [path for path in expected_shards if path not in files_map]
    headers_input = manifest.get("safetensors_headers") if isinstance(manifest.get("safetensors_headers"), dict) else {}
    header_results: dict[str, dict[str, Any]] = {}
    parameter_count = 0
    data_bytes_total = 0
    header_failures: list[str] = []
    for shard in expected_shards:
        if shard in missing_shards:
            continue
        raw_header = headers_input.get(shard)
        if isinstance(raw_header, dict):
            parsed = raw_header
        else:
            parsed = parse_safetensors_header(raw_header)
        header_results[shard] = parsed
        if parsed.get("ok"):
            parameter_count += int(parsed.get("parameter_count") or 0)
            data_bytes_total += int(parsed.get("data_bytes") or 0)
        else:
            header_failures.append(f"{shard}: {parsed.get('error') or '头部解析失败'}")
    if header_failures:
        warnings.append("部分 Safetensors 头部无法解析：" + "；".join(header_failures[:4]))
    if missing_shards:
        warnings.append("权重分片缺失（仓库文件清单/索引不一致）：" + "、".join(missing_shards[:6]))

    if expected_shards and not missing_shards and not header_failures:
        weight_format = "safetensors-sharded" if (index_info is not None or len(expected_shards) > 1) else "safetensors"
    elif expected_shards:
        weight_format = "safetensors-incomplete"
    elif unsafe_weight_files:
        weight_format = "unsafe"
    else:
        weight_format = "missing"

    if not expected_shards and unsafe_weight_files:
        warnings.append("仓库仅包含不安全/非 Safetensors 权重格式：" + "、".join(unsafe_weight_files[:4]))
    elif expected_shards and unsafe_weight_files:
        warnings.append("仓库含非 Safetensors 权重文件（已忽略，不会下载）：" + "、".join(unsafe_weight_files[:4]))

    actual_weight_file_bytes = sum(int(files_map[path]["size"] or 0) for path in expected_shards if path in files_map)
    weight_bytes: int | None
    weight_bytes_source = ""
    if parameter_count > 0:
        weight_bytes = int(math.ceil(parameter_count * DTYPE_BYTES.get(recommended_dtype, 2.0)))
        weight_bytes_source = "parameter_count_x_dtype"
    elif data_bytes_total > 0:
        weight_bytes = int(data_bytes_total)
        weight_bytes_source = "safetensors_header_offsets"
    else:
        weight_bytes = actual_weight_file_bytes if actual_weight_file_bytes > 0 else None
        weight_bytes_source = "file_sizes" if weight_bytes is not None else ""

    # ---- 必需文件清单（下载/缓存完整性校验依据，来自仓库文件清单与索引） ----
    required_files: list[dict[str, Any]] = []

    def _add_required(path: str, role: str, *, expected: bool = True) -> None:
        if not is_safe_relative_path(path):
            return
        meta = files_map.get(path)
        required_files.append({
            "path": path, "role": role,
            "size": meta.get("size") if meta else None,
            "sha256": meta.get("sha256") if meta else None,
            "present": bool(meta) if expected else False,
        })

    if "config.json" in files_map:
        _add_required("config.json", "config")
    for name, role in (("tokenizer_config.json", "tokenizer_config"), ("tokenizer.json", "tokenizer"),
                       ("generation_config.json", "generation_config")):
        if name in files_map:
            _add_required(name, role)
    if "model.safetensors.index.json" in files_map:
        _add_required("model.safetensors.index.json", "safetensors_index")
    for shard in expected_shards:
        if shard in files_map:
            _add_required(shard, "weight_shard")
        else:
            required_files.append({"path": shard, "role": "weight_shard", "size": None,
                                   "sha256": None, "present": False})

    metadata_complete = bool(
        config and "config.json" in files_map and not errors
        and expected_shards and not missing_shards and not header_failures and parameter_count > 0
    )
    if index_error:
        metadata_complete = False
    if not has_tokenizer:
        metadata_complete = False

    safe_weights = bool(expected_shards and not missing_shards and not header_failures)
    if not expected_shards and unsafe_weight_files:
        safe_weights = False
    config_summary = {
        "model_type": model_type,
        "architectures": architectures,
        "torch_dtype": config_dtype_raw,
        "num_hidden_layers": kv_geometry.get("num_layers"),
        "hidden_size": kv_geometry.get("hidden_size"),
        "num_attention_heads": kv_geometry.get("num_attention_heads"),
        "num_key_value_heads": kv_geometry.get("num_key_value_heads"),
        "head_dim": kv_geometry.get("head_dim"),
        "max_position_embeddings": context_limit,
        "vocab_size": _first_int(_get_nested(config, "vocab_size")),
        "tie_word_embeddings": config.get("tie_word_embeddings"),
        "auto_map_present": auto_map_present,
        "quantization_config": quantization_config,
    }
    generation_summary = {}
    if isinstance(generation_config, dict):
        for key in ("max_new_tokens", "do_sample", "temperature", "top_p", "top_k", "eos_token_id"):
            if key in generation_config and isinstance(generation_config.get(key), (int, float, bool, str, list)):
                value = generation_config.get(key)
                if isinstance(value, list):
                    value = value[:8]
                generation_summary[key] = value
    return {
        "schema_version": "1",
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "provider": str(manifest.get("provider") or "huggingface"),
        "repository_id": str(manifest.get("repository_id") or ""),
        "requested_revision": str(manifest.get("requested_revision") or ""),
        "resolved_revision": str(manifest.get("resolved_revision") or ""),
        "metadata_source": str(manifest.get("metadata_source") or "mock_huggingface"),
        "gated": gated,
        "private": private,
        "architecture": architectures[0] if architectures else (model_type or "unknown"),
        "architectures": architectures,
        "model_type": model_type,
        "architecture_supported": architecture_supported,
        "architecture_reason": architecture_reason,
        "min_transformers_version": min_transformers,
        "requires_remote_code": requires_remote_code,
        "auto_map_present": auto_map_present,
        "repo_python_files": repo_python_files,
        "parameter_count": parameter_count if parameter_count > 0 else None,
        "weight_format": weight_format,
        "weight_bytes": weight_bytes,
        "weight_bytes_source": weight_bytes_source,
        "logical_safetensors_bytes": data_bytes_total if data_bytes_total > 0 else None,
        "weight_file_bytes": actual_weight_file_bytes if expected_shards else None,
        "recommended_dtype": recommended_dtype,
        "recommended_dtype_label": DTYPE_LABELS.get(recommended_dtype, recommended_dtype),
        "config_torch_dtype": config_dtype_raw,
        "recommended_context_length": context_limit,
        "context_limit": context_limit,
        # A generation default is a preference, not a provider's maximum.
        "output_limit": _first_int(_get_nested(config, "max_output_tokens"),
                                   _get_nested(config, "max_completion_tokens")),
        "generation_defaults": generation_summary,
        "tokenizer": {
            "present": has_tokenizer,
            "has_tokenizer_json": tokenizer_json_ok,
            "has_tokenizer_config": has_tokenizer_config,
            "tokenizer_type": tokenizer_type,
            "model_max_length": (tokenizer_config or {}).get("model_max_length")
            if isinstance((tokenizer_config or {}).get("model_max_length"), int) else None,
        },
        "has_tokenizer": has_tokenizer,
        "tokenizer_type": tokenizer_type,
        "quantization_config": quantization_config,
        "quantized": quantization_config is not None,
        "kv_cache_geometry": kv_geometry,
        "config_summary": config_summary,
        "generation_config": generation_summary,
        "shards": expected_shards,
        "expected_shards": expected_shards,
        "missing_shards": missing_shards,
        "header_failures": header_failures,
        "safe_weights": safe_weights,
        "unsafe_weight_files": unsafe_weight_files,
        "file_count": len(files_map),
        "files": list(files_map.values()),
        "required_files": required_files,
        "metadata_complete": metadata_complete,
        "metadata_complete_reason": (
            "" if metadata_complete else
            (index_error or ("缺少权重分片：" + "、".join(missing_shards[:4]) if missing_shards else
                             ("Safetensors 头部解析失败：" + "；".join(header_failures[:3]) if header_failures else
                              ("缺少 tokenizer 文件" if not has_tokenizer else "元数据不完整或配置无效"))))
        ),
        "hashes_available": all(item.get("sha256") for item in required_files if item.get("present")),
    }


def registry_metadata_summary(analysis: dict[str, Any]) -> dict[str, Any]:
    """提取可持久化到注册表的精简元数据（不含大段原始 tokenizer / 权重载荷）。"""
    keep = (
        "schema_version", "provider", "repository_id", "requested_revision", "resolved_revision",
        "architecture", "architectures", "model_type", "architecture_supported", "architecture_reason",
        "min_transformers_version", "requires_remote_code", "auto_map_present", "repo_python_files",
        "parameter_count", "weight_format", "weight_bytes", "weight_bytes_source",
        "logical_safetensors_bytes", "weight_file_bytes", "recommended_dtype", "recommended_dtype_label",
        "config_torch_dtype", "recommended_context_length", "context_limit", "output_limit", "generation_defaults",
        "tokenizer", "has_tokenizer", "tokenizer_type", "quantization_config", "quantized",
        "kv_cache_geometry", "config_summary", "generation_config", "shards", "expected_shards",
        "missing_shards", "header_failures", "safe_weights", "unsafe_weight_files", "file_count",
        "required_files", "metadata_complete", "metadata_complete_reason", "hashes_available",
        "gated", "private", "metadata_source", "warnings",
    )
    return {key: analysis.get(key) for key in keep if key in analysis}
