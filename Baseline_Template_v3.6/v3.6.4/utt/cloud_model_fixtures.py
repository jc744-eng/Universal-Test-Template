"""v3.4.4 离线验证夹具工厂：人工模型元数据与小型模拟 Safetensors 权重。

- 仅用于本地 Mock HF / 离线测试 / 验收脚本；真实云端验证路径不会导入或使用本模块；
- 权重文件为人工构造的“小型模拟载荷 + 声明参数规模的 Safetensors 头部”，不包含任何真实模型
  权重或用户历史数据；所有 revision 为人工生成的固定 40 位 SHA-256 前缀（非真实 HF commit）；
- 覆盖 12 类以上验证模型：已验证 7B、小型 3B、兼容 8B（多分片）、显存较紧 14B、显存不足 32B、
  缺权重分片、权重损坏、需要远程代码、不支持架构、受限需认证、私有、revision 不存在、同模型不同
  revision、不安全权重格式、高版本依赖、缺 tokenizer。
"""
from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from typing import Any


def mock_revision(label: str) -> str:
    """人工固定的 40 位十六进制 commit revision（SHA-256 前 40 位，仅用于离线夹具）。"""
    return hashlib.sha256(f"utt-v340-mock-fixture:{label}".encode("utf-8")).hexdigest()[:40]


REVISIONS = {
    "qwen_7b": "c03e6d358207e414f1eca0bb1891e29f1db0e242",  # 历史固定基线 revision（人工复用标识）
    "tiny_v1": mock_revision("acme/TinyCode-3B@v1"),
    "tiny_v2": mock_revision("acme/TinyCode-3B@v2"),
    "medium_8b": mock_revision("acme/Medium-Coder-8B@main"),
    "tight_14b": mock_revision("acme/Tight-Coder-14B@main"),
    "large_32b": mock_revision("acme/Large-Coder-32B@main"),
    "missing_shard": mock_revision("acme/MissingShard-3B@main"),
    "corrupt_weights": mock_revision("acme/CorruptWeights-3B@main"),
    "remote_code": mock_revision("acme/RemoteCode-3B@main"),
    "unsupported_arch": mock_revision("acme/UnsupportedArch-3B@main"),
    "gated": mock_revision("acme/Gated-Coder-3B@main"),
    "private": mock_revision("acme/Private-Coder-3B@main"),
    "no_such_revision_repo": mock_revision("acme/NoSuchRevision-3B@main"),
    "unsafe_weights": mock_revision("acme/UnsafeWeights-3B@main"),
    "dependency_high": mock_revision("acme/DependencyHigh-3B@main"),
    "tokenizer_missing": mock_revision("acme/TokenizerMissing-3B@main"),
    "invalid_repo": "f" * 40,
}

FIXTURE_MODELS = {
    "qwen_7b": {"repository_id": "Qwen/Qwen2.5-Coder-7B-Instruct", "revision": REVISIONS["qwen_7b"],
                "tags": ["main"], "params": 7_615_616_000, "model_type": "qwen2",
                "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3584,
                "heads": 28, "kv_heads": 4, "head_dim": 128, "context": 32768,
                "recommended_context": 4096, "max_new_tokens": 2048, "shards": 1,
                "torch_dtype": "float16"},
    "tiny_v1": {"repository_id": "acme/TinyCode-3B", "revision": REVISIONS["tiny_v1"],
                "tags": ["main", "v1.0"], "params": 3_000_000_000, "model_type": "llama",
                "architectures": ["LlamaForCausalLM"], "layers": 28, "hidden": 3072,
                "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                "recommended_context": 4096, "max_new_tokens": 2048, "shards": 1,
                "torch_dtype": "float16"},
    "tiny_v2": {"repository_id": "acme/TinyCode-3B", "revision": REVISIONS["tiny_v2"],
                "tags": ["v2.0"], "params": 3_200_000_000, "model_type": "llama",
                "architectures": ["LlamaForCausalLM"], "layers": 28, "hidden": 3072,
                "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                "recommended_context": 4096, "max_new_tokens": 2048, "shards": 2,
                "torch_dtype": "float16"},
    "medium_8b": {"repository_id": "acme/Medium-Coder-8B", "revision": REVISIONS["medium_8b"],
                  "tags": ["main", "v1.0"], "params": 8_000_000_000, "model_type": "qwen2",
                  "architectures": ["Qwen2ForCausalLM"], "layers": 36, "hidden": 4096,
                  "heads": 32, "kv_heads": 8, "head_dim": 128, "context": 32768,
                  "recommended_context": 4096, "max_new_tokens": 2048, "shards": 2,
                  "torch_dtype": "float16"},
    "tight_14b": {"repository_id": "acme/Tight-Coder-14B", "revision": REVISIONS["tight_14b"],
                  "tags": ["main"], "params": 14_000_000_000, "model_type": "qwen2",
                  "architectures": ["Qwen2ForCausalLM"], "layers": 40, "hidden": 5120,
                  "heads": 40, "kv_heads": 8, "head_dim": 128, "context": 32768,
                  "recommended_context": 4096, "max_new_tokens": 2048, "shards": 1,
                  "torch_dtype": "float16"},
    "large_32b": {"repository_id": "acme/Large-Coder-32B", "revision": REVISIONS["large_32b"],
                  "tags": ["main"], "params": 32_000_000_000, "model_type": "llama",
                  "architectures": ["LlamaForCausalLM"], "layers": 64, "hidden": 5120,
                  "heads": 40, "kv_heads": 8, "head_dim": 128, "context": 32768,
                  "recommended_context": 4096, "max_new_tokens": 2048, "shards": 2,
                  "torch_dtype": "float16"},
    "missing_shard": {"repository_id": "acme/MissingShard-3B", "revision": REVISIONS["missing_shard"],
                      "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
                      "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
                      "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                      "recommended_context": 2048, "max_new_tokens": 1024, "shards": 2,
                      "torch_dtype": "float16", "omit_shard": 2},
    "corrupt_weights": {"repository_id": "acme/CorruptWeights-3B", "revision": REVISIONS["corrupt_weights"],
                        "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
                        "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
                        "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                        "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                        "torch_dtype": "float16", "corrupt": True},
    "remote_code": {"repository_id": "acme/RemoteCode-3B", "revision": REVISIONS["remote_code"],
                    "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
                    "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
                    "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                    "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                    "torch_dtype": "float16", "auto_map": True, "python_files": ["modeling_remote.py"]},
    "unsupported_arch": {"repository_id": "acme/UnsupportedArch-3B", "revision": REVISIONS["unsupported_arch"],
                         "tags": ["main"], "params": 3_000_000_000, "model_type": "future_block",
                         "architectures": ["FutureBlockForCausalLM"], "layers": 24, "hidden": 2048,
                         "heads": 16, "kv_heads": 16, "head_dim": 128, "context": 8192,
                         "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                         "torch_dtype": "float16"},
    "gated": {"repository_id": "acme/Gated-Coder-3B", "revision": REVISIONS["gated"],
              "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
              "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
              "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
              "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
              "torch_dtype": "float16", "gated": True},
    "private": {"repository_id": "acme/Private-Coder-3B", "revision": REVISIONS["private"],
                "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
                "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
                "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                "torch_dtype": "float16", "private": True},
    "no_such_revision": {"repository_id": "acme/NoSuchRevision-3B", "revision": REVISIONS["no_such_revision_repo"],
                         "tags": ["main"], "params": 3_000_000_000, "model_type": "llama",
                         "architectures": ["LlamaForCausalLM"], "layers": 28, "hidden": 3072,
                         "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                         "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                         "torch_dtype": "float16", "extra_tags": {"legacy": "not-a-real-ref"},
                         "missing_refs": ["does-not-exist", "v9.9"]},
    "unsafe_weights": {"repository_id": "acme/UnsafeWeights-3B", "revision": REVISIONS["unsafe_weights"],
                       "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen2",
                       "architectures": ["Qwen2ForCausalLM"], "layers": 28, "hidden": 3072,
                       "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                       "recommended_context": 2048, "max_new_tokens": 1024, "shards": 0,
                       "torch_dtype": "float16", "unsafe_bin": True},
    "dependency_high": {"repository_id": "acme/DependencyHigh-3B", "revision": REVISIONS["dependency_high"],
                        "tags": ["main"], "params": 3_000_000_000, "model_type": "qwen3",
                        "architectures": ["Qwen3ForCausalLM"], "layers": 28, "hidden": 3072,
                        "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                        "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                        "torch_dtype": "float16"},
    "tokenizer_missing": {"repository_id": "acme/TokenizerMissing-3B", "revision": REVISIONS["tokenizer_missing"],
                          "tags": ["main"], "params": 3_000_000_000, "model_type": "llama",
                          "architectures": ["LlamaForCausalLM"], "layers": 28, "hidden": 3072,
                          "heads": 24, "kv_heads": 8, "head_dim": 128, "context": 32768,
                          "recommended_context": 2048, "max_new_tokens": 1024, "shards": 1,
                          "torch_dtype": "float16", "omit_tokenizer": True},
}

FIXTURE_REPOSITORIES = {
    "verified_7b": {"repository_id": "Qwen/Qwen2.5-Coder-7B-Instruct", "revision": REVISIONS["qwen_7b"]},
    "small_3b": {"repository_id": "acme/TinyCode-3B", "revision": REVISIONS["tiny_v1"]},
    "compatible_8b": {"repository_id": "acme/Medium-Coder-8B", "revision": REVISIONS["medium_8b"]},
    "tight_14b": {"repository_id": "acme/Tight-Coder-14B", "revision": REVISIONS["tight_14b"]},
    "insufficient_32b": {"repository_id": "acme/Large-Coder-32B", "revision": REVISIONS["large_32b"]},
    "missing_shard": {"repository_id": "acme/MissingShard-3B", "revision": REVISIONS["missing_shard"]},
    "corrupt_weights": {"repository_id": "acme/CorruptWeights-3B", "revision": REVISIONS["corrupt_weights"]},
    "remote_code": {"repository_id": "acme/RemoteCode-3B", "revision": REVISIONS["remote_code"]},
    "unsupported_arch": {"repository_id": "acme/UnsupportedArch-3B", "revision": REVISIONS["unsupported_arch"]},
    "gated": {"repository_id": "acme/Gated-Coder-3B", "revision": REVISIONS["gated"]},
    "private": {"repository_id": "acme/Private-Coder-3B", "revision": REVISIONS["private"]},
    "revision_missing": {"repository_id": "acme/NoSuchRevision-3B", "revision": REVISIONS["no_such_revision_repo"],
                         "bad_refs": ["does-not-exist", "v9.9", "0" * 40]},
    "same_model_rev1": {"repository_id": "acme/TinyCode-3B", "revision": REVISIONS["tiny_v1"]},
    "same_model_rev2": {"repository_id": "acme/TinyCode-3B", "revision": REVISIONS["tiny_v2"]},
    "unsafe_weights": {"repository_id": "acme/UnsafeWeights-3B", "revision": REVISIONS["unsafe_weights"]},
    "dependency_high": {"repository_id": "acme/DependencyHigh-3B", "revision": REVISIONS["dependency_high"]},
    "tokenizer_missing": {"repository_id": "acme/TokenizerMissing-3B", "revision": REVISIONS["tokenizer_missing"]},
}


def make_safetensors_bytes(numel: int, *, header_dtype: str = "F16", payload_seed: str = "mock",
                           payload_size: int = 192, corrupt: bool = False) -> bytes:
    """人工 Safetensors：头部声明真实参数规模，载荷仅小型确定性字节（仅验证结构/哈希，不是真实权重）。"""
    elem_size = 2 if header_dtype in {"F16", "BF16"} else 4
    header = {
        "__metadata__": {"format": "pt", "utt_mock_fixture": "true"},
        "model.embed_tokens.weight": {
            "dtype": header_dtype, "shape": [int(numel)], "data_offsets": [0, int(numel) * elem_size],
        },
    }
    header_bytes = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    prefix = struct.pack("<Q", len(header_bytes))
    block = hashlib.sha256(("utt-mock-weight:" + payload_seed).encode("utf-8")).digest()
    payload = bytearray((block * ((payload_size // len(block)) + 1))[:payload_size])
    if corrupt and payload:
        payload[-1] = (payload[-1] + 1) % 256
    return prefix + header_bytes + bytes(payload)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _build_config(spec: dict[str, Any]) -> dict[str, Any]:
    config = {
        "architectures": list(spec.get("architectures") or []),
        "model_type": spec["model_type"],
        "hidden_size": spec["hidden"],
        "intermediate_size": spec["hidden"] * 4,
        "num_hidden_layers": spec["layers"],
        "num_attention_heads": spec["heads"],
        "num_key_value_heads": spec["kv_heads"],
        "head_dim": spec["head_dim"],
        "max_position_embeddings": spec["context"],
        "vocab_size": 32000,
        "torch_dtype": spec.get("torch_dtype", "float16"),
        "tie_word_embeddings": False,
    }
    if spec.get("auto_map"):
        config["auto_map"] = {"AutoModelForCausalLM": "modeling_remote.RemoteCoderForCausalLM"}
        config["trust_remote_code"] = False
    return config


def _build_repository(spec: dict[str, Any], root: Path) -> dict[str, Any]:
    repo_id = spec["repository_id"]
    rev = spec["revision"]
    slug = repo_id.replace("/", "--")
    storage_dir = root / "files" / slug / rev
    storage_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []

    def add_file(path: str, served: bytes, *, declared_sha: str | None = None,
                 declared_size: int | None = None) -> None:
        target = storage_dir.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(served)
        files.append({
            "path": path,
            "size": int(declared_size if declared_size is not None else len(served)),
            "sha256": declared_sha or _sha(served),
            "storage_path": target.relative_to(root).as_posix(),
            "actual_size": len(served),
            "actual_sha256": _sha(served),
        })

    add_file("config.json", _json_bytes(_build_config(spec)))
    if not spec.get("omit_tokenizer"):
        tok_class = "Qwen2Tokenizer" if spec["model_type"] in {"qwen2", "qwen3"} else "LlamaTokenizer"
        add_file("tokenizer_config.json", _json_bytes({
            "tokenizer_class": tok_class, "model_max_length": spec["context"],
            "clean_up_tokenization_spaces": False,
        }))
        add_file("tokenizer.json", _json_bytes({
            "version": "1.0", "truncation": None, "padding": None, "added_tokens": [],
            "normalizer": None, "pre_tokenizer": None, "post_processor": None, "decoder": None,
            "model": {"type": "BPE", "vocab": {"<unk>": 0, "<s>": 1, "</s>": 2, "def": 3}, "merges": []},
        }))
    add_file("generation_config.json", _json_bytes({
        "do_sample": False, "max_new_tokens": spec.get("max_new_tokens", 2048),
        "eos_token_id": 2, "bos_token_id": 1, "pad_token_id": 0,
    }))

    shard_count = int(spec.get("shards") or 1)
    params = int(spec["params"])
    if spec.get("unsafe_bin"):
        add_file("pytorch_model.bin", b"PYTORCH-MOCK-UNSAFE-PICKLE-PLACEHOLDER" * 8)
    elif shard_count > 0:
        per = params // shard_count
        weight_map: dict[str, str] = {}
        shards: list[str] = []
        for index in range(1, shard_count + 1):
            count = per if index < shard_count else params - per * (shard_count - 1)
            shard_name = (f"model-{index:05d}-of-{shard_count:05d}.safetensors" if shard_count > 1
                          else "model.safetensors")
            shards.append(shard_name)
            seed = f"{repo_id}@{rev}#{shard_name}"
            good = make_safetensors_bytes(count, payload_seed=seed)
            corrupt = bool(spec.get("corrupt"))
            served = make_safetensors_bytes(count, payload_seed=seed, corrupt=corrupt)
            omit = spec.get("omit_shard") == index
            if omit:
                weight_map[f"model.layers.{index}.weight"] = shard_name
                continue
            weight_map[f"model.layers.{index}.weight"] = shard_name
            if corrupt:
                add_file(shard_name, served, declared_sha=_sha(good), declared_size=len(good))
            else:
                add_file(shard_name, served)
        if shard_count > 1:
            add_file("model.safetensors.index.json", _json_bytes({
                "metadata": {"total_size": params * 2},
                "weight_map": weight_map,
            }))
    for py_file in spec.get("python_files") or []:
        add_file(py_file, b"# Artificial mock repository code; never fetched or executed by the platform.\n")

    return {
        "repository_id": repo_id,
        "provider": "huggingface",
        "gated": bool(spec.get("gated")),
        "private": bool(spec.get("private")),
        "refs": {},
        "revisions": {
            rev: {
                "commit": rev,
                "model_type": spec["model_type"],
                "parameter_count": params,
                "files": files,
            }
        },
    }


def generate_fixture_files(output_dir: Path | str) -> dict[str, Any]:
    """生成 Mock HF 目录（catalog.json + files/）。重复调用幂等覆盖同一夹具目录。"""
    root = Path(output_dir)
    if root.exists():
        # 仅允许覆盖本函数管理的 catalog/files（在调用方提供的全新/专用目录内）
        for name in ("catalog.json",):
            target = root / name
            if target.is_file():
                target.unlink()
    root.mkdir(parents=True, exist_ok=True)
    repos: dict[str, dict[str, Any]] = {}
    for key, spec in FIXTURE_MODELS.items():
        repo_id = spec["repository_id"]
        if repo_id in repos:
            # 同仓库不同 revision：合并到同一仓库对象
            existing = repos[repo_id]
            built = _build_repository(spec, root)
            existing["revisions"].update(built["revisions"])
            for tag in spec.get("tags") or []:
                existing["refs"][tag] = spec["revision"]
            for bad in spec.get("missing_refs") or []:
                existing.setdefault("missing_refs", []).append(bad)
            continue
        repo = _build_repository(spec, root)
        for tag in spec.get("tags") or []:
            repo["refs"][tag] = spec["revision"]
        for bad in spec.get("missing_refs") or []:
            repo.setdefault("missing_refs", []).append(bad)
        repos[repo_id] = repo
    catalog = {
        "version": "1",
        "generated_by": "utt.cloud_model_fixtures",
        "note": "人工模型元数据与小型模拟权重；不包含真实模型权重或真实用户数据。",
        "repositories": sorted(repos.values(), key=lambda item: item["repository_id"]),
    }
    catalog_path = root / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    file_count = sum(len(rev["files"]) for repo in repos.values() for rev in repo["revisions"].values())
    return {
        "root": str(root), "catalog_path": str(catalog_path), "repositories": len(repos),
        "revisions": sum(len(repo["revisions"]) for repo in repos.values()),
        "files": file_count, "catalog": catalog,
    }


def load_fixture_catalog(root: Path | str) -> dict[str, Any]:
    data = json.loads((Path(root) / "catalog.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("repositories"), list):
        raise ValueError("夹具 catalog.json 格式无效。")
    return data
