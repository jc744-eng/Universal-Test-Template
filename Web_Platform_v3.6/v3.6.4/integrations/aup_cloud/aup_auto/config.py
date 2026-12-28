"""Configuration loading and validation for the AUP automatic inference module.

Only non-secret settings live here.  The JupyterHub API token is read
exclusively from the environment variable named by ``cloud.token_env``
(default ``AUP_API_TOKEN``) in :func:`load_token`.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .errors import ConfigError, TokenMissingError

try:  # Python >= 3.11
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


MAX_SEQUENCE_TOKENS = 10_000_000  # Matches the model metadata sanity range.
MAX_OUTPUT_TOKENS = MAX_SEQUENCE_TOKENS - 1


DEFAULT_DEPENDENCIES: dict[str, str] = {
    "transformers": "4.51.3",
    "huggingface-hub": "0.36.2",
    "safetensors": "0.8.0",
    "sentencepiece": "0.2.3",
}

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._/-]*$")


@dataclass(frozen=True)
class CloudConfig:
    base_url: str = ""
    hub_api_prefix: str = "/hub/api"
    trusted_hosts: tuple[str, ...] = ()
    token_env: str = "AUP_API_TOKEN"
    resource_type: str = "gpu"
    gpu_selection: str = "r9700"
    gpu_count: int = 1
    runtime_minutes: int = 20
    expected_gpu_name: str = "R9700"
    remote_root: str = "aup_jobs"
    dependency_versions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_DEPENDENCIES))
    allow_insecure_localhost: bool = False


@dataclass(frozen=True)
class ModelConfig:
    name: str = "Qwen/Qwen2.5-Coder-7B-Instruct"
    revision: str = "c03e6d358207e414f1eca0bb1891e29f1db0e242"
    dtype: str = "float16"
    attn_implementation: str = "sdpa"
    trust_remote_code: bool = False
    use_safetensors: bool = True
    cache_dirs: tuple[str, ...] = (
        "/home/jovyan/aup7b-cache",
        "/home/jovyan/.cache/huggingface/hub",
    )
    min_free_vram_gib: float = 18.0
    min_disk_free_gib: float = 5.0
    download_min_disk_free_gib: float = 20.0
    min_model_size_gib: float = 12.0
    model_load_estimate_cached_seconds: int = 90
    model_download_estimate_seconds: int = 420
    # v3.4.2：动态登记模型的已验证文件清单绑定（legacy 固定模型保持 False/空值）。
    require_verified_manifest: bool = False
    verified_manifest_json: str = ""
    verified_manifest_digest: str = ""
    verified_model_identity_json: str = ""
    # v3.5.0：模型目录/注册表身份（用于结果复用隔离与运行配置绑定；旧版固定模型保持空字符串）
    model_profile_id: str = ""
    registry_model_id: str = ""


@dataclass(frozen=True)
class GenerationConfig:
    do_sample: bool = False
    num_beams: int = 1
    max_total_tokens: int = 8192
    max_new_tokens_cap: int = 4096
    generation_tps_floor: float = 8.0
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    # v3.5.0 中大型模型适配：重复控制/停止条件/聊天模板/思考模式（默认值保持旧版行为不变）
    repetition_penalty: float = 1.0
    no_repeat_ngram_size: int = 0
    stop_sequences: tuple[str, ...] = ()
    eos_token: str = ""
    chat_template: str = ""
    chat_template_kwargs_json: str = "{}"
    thinking_enabled: bool = False
    parse_thinking: bool = False
    model_family: str = ""


@dataclass(frozen=True)
class SafetyConfig:
    reserve_download_seconds: int = 60
    reserve_shutdown_seconds: int = 45
    min_inference_seconds: int = 30
    server_ready_timeout_s: float = 180.0
    kernel_start_timeout_s: float = 60.0
    kernel_stop_timeout_s: float = 30.0
    http_timeout_s: float = 20.0
    poll_interval_s: float = 1.0
    stop_timeout_s: float = 90.0
    stop_retries: int = 3
    stop_retry_backoff_s: float = 2.0
    kernel_idle_grace_s: float = 10.0
    max_runtime_minutes: int = 240
    min_runtime_minutes: int = 1
    allow_auto_renew: bool = False
    allow_auto_restart: bool = False
    cleanup_remote_job_dir: bool = False
    max_input_bytes: int = 20 * 1024 * 1024
    max_result_bytes: int = 50 * 1024 * 1024
    max_log_bytes: int = 5 * 1024 * 1024
    max_upload_bytes: int = 20 * 1024 * 1024


@dataclass(frozen=True)
class AupConfig:
    cloud: CloudConfig = field(default_factory=CloudConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    generation: GenerationConfig = field(default_factory=GenerationConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    jobs_dir: Path = Path("jobs")


_SECTIONS: dict[str, type[Any]] = {
    "cloud": CloudConfig,
    "model": ModelConfig,
    "generation": GenerationConfig,
    "safety": SafetyConfig,
}


def _merge_section(cls: type[Any], table: Any, section: str) -> Any:
    if table is None:
        return cls()
    if not isinstance(table, Mapping):
        raise ConfigError(f"配置节 [{section}] 必须是表（table）")
    defaults = cls()
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(table) - known)
    if unknown:
        raise ConfigError(f"配置节 [{section}] 包含未知字段: {', '.join(unknown)}")
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        default = getattr(defaults, f.name)
        value = table.get(f.name, default)
        if isinstance(default, tuple):
            if not isinstance(value, (list, tuple)) or not all(isinstance(x, str) for x in value):
                raise ConfigError(f"配置项 {section}.{f.name} 必须是字符串数组")
            value = tuple(value)
        elif isinstance(default, dict):
            if not isinstance(value, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                raise ConfigError(f"配置项 {section}.{f.name} 必须是字符串映射")
            value = dict(value)
        elif isinstance(default, bool):
            if type(value) is not bool:
                raise ConfigError(f"配置项 {section}.{f.name} 必须是布尔值")
        elif isinstance(default, int):
            if type(value) is not int:
                raise ConfigError(f"配置项 {section}.{f.name} 必须是整数")
        elif isinstance(default, float):
            if type(value) not in (int, float) or isinstance(value, bool):
                raise ConfigError(f"配置项 {section}.{f.name} 必须是数字")
            value = float(value)
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise ConfigError(f"配置项 {section}.{f.name} 必须是字符串")
        kwargs[f.name] = value
    # Optional numeric fields default to None and need explicit handling.
    for name, kind in (("temperature", "float"), ("top_p", "float"), ("top_k", "int")):
        if name in known and name in table:
            raw = table[name]
            if raw is None:
                kwargs[name] = None
            elif kind == "float":
                if type(raw) not in (int, float) or isinstance(raw, bool):
                    raise ConfigError(f"配置项 {section}.{name} 必须是数字")
                kwargs[name] = float(raw)
            else:
                if type(raw) is not int:
                    raise ConfigError(f"配置项 {section}.{name} 必须是整数")
                kwargs[name] = raw
    return cls(**kwargs)


def _validate_config(config: AupConfig) -> AupConfig:
    c = config.cloud
    m = config.model
    g = config.generation
    s = config.safety

    # --- cloud endpoint security ------------------------------------------------
    if not c.base_url or not c.base_url.strip():
        raise ConfigError("未配置 cloud.base_url（请在 TOML 配置或环境变量 UTT_AUP_BASE_URL 中填写受信任的 HTTPS 站点根地址）")
    if "\\" in c.base_url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in c.base_url):
        raise ConfigError("cloud.base_url 包含非法字符（反斜杠、空白或控制字符）")
    try:
        parsed = urlsplit(c.base_url)
        port = parsed.port
    except ValueError:
        raise ConfigError("cloud.base_url 不是合法 URL 或端口无效") from None
    if not parsed.scheme or not parsed.hostname or port == 0:
        raise ConfigError("cloud.base_url 不是合法 URL 或端口无效")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ConfigError("cloud.base_url 不允许包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise ConfigError("cloud.base_url 不允许包含查询字符串或片段")
    if parsed.path not in ("", "/"):
        raise ConfigError("cloud.base_url 只能是站点根地址；API 前缀请配置在 cloud.hub_api_prefix")
    hosts = tuple(h.strip().lower() for h in c.trusted_hosts if h.strip())
    if not hosts:
        raise ConfigError("cloud.trusted_hosts 不能为空")
    hostname = parsed.hostname.lower()
    if hostname not in hosts:
        raise ConfigError("cloud.base_url 的主机不在 cloud.trusted_hosts 白名单中，拒绝发送认证信息")
    loopback = {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "https":
        pass  # TLS verification is always enabled by the transport.
    elif parsed.scheme == "http":
        if not (c.allow_insecure_localhost and hostname in loopback):
            raise ConfigError("仅 https 允许用于真实云端；http 只允许显式开启的本地回环模拟服务")
    else:
        raise ConfigError("cloud.base_url 仅支持 https（或本地回环 http 模拟）")
    if not _PREFIX_RE.fullmatch(c.hub_api_prefix.rstrip("/") or "/"):
        raise ConfigError("cloud.hub_api_prefix 格式非法")
    if not _ENV_NAME_RE.fullmatch(c.token_env):
        raise ConfigError("cloud.token_env 不是合法的环境变量名")
    if not _SAFE_NAME_RE.fullmatch(c.resource_type):
        raise ConfigError("cloud.resource_type 格式非法")
    if not _SAFE_NAME_RE.fullmatch(c.gpu_selection):
        raise ConfigError("cloud.gpu_selection 格式非法")
    if not (type(c.gpu_count) is int and 1 <= c.gpu_count <= 8):
        raise ConfigError("cloud.gpu_count 必须是 1..8 的整数")
    if not s.min_runtime_minutes <= c.runtime_minutes <= s.max_runtime_minutes:
        raise ConfigError(
            f"cloud.runtime_minutes 必须在 {s.min_runtime_minutes}..{s.max_runtime_minutes} 之间"
        )
    if not (0 < len(c.expected_gpu_name) <= 120):
        raise ConfigError("cloud.expected_gpu_name 必须为非空字符串")
    if not _SAFE_REL_PATH_RE.fullmatch(c.remote_root) or ".." in c.remote_root.split("/"):
        raise ConfigError("cloud.remote_root 必须是安全的相对路径")
    for dist, version in c.dependency_versions.items():
        if not dist or not version or any(ch in dist + version for ch in "\r\n\t "):
            raise ConfigError("cloud.dependency_versions 包含非法条目")

    # --- model -----------------------------------------------------------------
    if not m.name or len(m.name) > 200 or ".." in m.name.split("/"):
        raise ConfigError("model.name 格式非法")
    if not _REVISION_RE.fullmatch(m.revision):
        raise ConfigError("model.revision 必须是 40 位小写十六进制提交哈希")
    if m.trust_remote_code is not False:
        raise ConfigError("安全策略禁止 model.trust_remote_code=true")
    if m.dtype not in {"float16", "bfloat16", "float32"}:
        raise ConfigError("model.dtype 仅支持 float16 / bfloat16 / float32")
    if not re.fullmatch(r"[a-z0-9_]{1,32}", m.attn_implementation):
        raise ConfigError("model.attn_implementation 格式非法")
    if not m.cache_dirs or any(not d or any(ch in d for ch in "\r\n") for d in m.cache_dirs):
        raise ConfigError("model.cache_dirs 必须是非空路径列表")
    if not (0 <= m.min_free_vram_gib <= 1024):
        raise ConfigError("model.min_free_vram_gib 超出范围")
    if not (0 <= m.min_disk_free_gib <= 1024 and 0 <= m.download_min_disk_free_gib <= 1024):
        raise ConfigError("model 磁盘空间阈值超出范围")
    if not (0 <= m.min_model_size_gib <= 1024):
        raise ConfigError("model.min_model_size_gib 超出范围")
    if m.model_load_estimate_cached_seconds < 0 or m.model_download_estimate_seconds < 0:
        raise ConfigError("model 加载耗时预估不能为负数")
    if m.require_verified_manifest:
        if (len(m.verified_manifest_digest) != 64
                or any(ch not in "0123456789abcdef" for ch in m.verified_manifest_digest)):
            raise ConfigError("model.verified_manifest_digest 必须为 64 位小写十六进制 SHA-256")
        if not m.verified_manifest_json.strip() or not m.verified_model_identity_json.strip():
            raise ConfigError("动态模型缺少已验证文件清单或模型身份绑定")
    for _id_name in ("model_profile_id", "registry_model_id"):
        _id_value = getattr(m, _id_name)
        if not isinstance(_id_value, str) or len(_id_value) > 128 or (
                _id_value and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", _id_value)):
            raise ConfigError(f"model.{_id_name} 格式非法")

    # --- generation ------------------------------------------------------------
    if type(g.max_total_tokens) is not int or not 1 <= g.max_total_tokens <= MAX_SEQUENCE_TOKENS:
        raise ConfigError("generation.max_total_tokens 超出范围")
    if (type(g.max_new_tokens_cap) is not int
            or not 1 <= g.max_new_tokens_cap <= MAX_OUTPUT_TOKENS
            or g.max_new_tokens_cap >= g.max_total_tokens):
        raise ConfigError("generation.max_new_tokens_cap 超出范围或未给模型输入留出空间")
    if not (1 <= g.num_beams <= 16):
        raise ConfigError("generation.num_beams 必须在 1..16 之间")
    if g.do_sample:
        if g.num_beams != 1:
            raise ConfigError("do_sample=true 时 num_beams 必须为 1")
        if g.temperature is None or not (0 < g.temperature <= 5):
            raise ConfigError("do_sample=true 时需要 0 < generation.temperature <= 5")
        if g.top_p is None or not (0 < g.top_p <= 1):
            raise ConfigError("do_sample=true 时需要 0 < generation.top_p <= 1")
        if g.top_k is not None and g.top_k < 0:
            raise ConfigError("generation.top_k 不能为负数")
    else:
        if g.num_beams < 1:
            raise ConfigError("generation.num_beams 必须 >= 1")
    if not (0 < g.generation_tps_floor <= 100000):
        raise ConfigError("generation.generation_tps_floor 必须为正数")
    if type(g.repetition_penalty) not in (int, float) or isinstance(g.repetition_penalty, bool) \
            or not (0.0 < float(g.repetition_penalty) <= 5.0):
        raise ConfigError("generation.repetition_penalty 必须在 (0, 5] 范围内")
    if type(g.no_repeat_ngram_size) is not int or not (0 <= g.no_repeat_ngram_size <= 32):
        raise ConfigError("generation.no_repeat_ngram_size 必须在 0..32 之间")
    if not isinstance(g.stop_sequences, (list, tuple)) or len(g.stop_sequences) > 16 or any(
            not isinstance(item, str) or not item or len(item) > 64 for item in g.stop_sequences):
        raise ConfigError("generation.stop_sequences 必须是最多 16 个非空字符串（每个 <=64 字符）")
    if not isinstance(g.eos_token, str) or len(g.eos_token) > 128:
        raise ConfigError("generation.eos_token 必须是不超过 128 字符的字符串")
    if not isinstance(g.chat_template, str) or (g.chat_template and not re.fullmatch(r"[a-z0-9_]{1,32}", g.chat_template)):
        raise ConfigError("generation.chat_template 必须是安全名称（a-z0-9_，<=32）或空字符串")
    if not isinstance(g.chat_template_kwargs_json, str) or len(g.chat_template_kwargs_json) > 2000:
        raise ConfigError("generation.chat_template_kwargs_json 必须是不超过 2000 字符的 JSON 对象字符串")
    try:
        _tmpl_kwargs = json.loads(g.chat_template_kwargs_json or "{}")
    except Exception as exc:  # noqa: BLE001
        raise ConfigError("generation.chat_template_kwargs_json 不是合法 JSON") from exc
    if not isinstance(_tmpl_kwargs, dict) or any(
            not isinstance(k, str) or not isinstance(v, (str, int, float, bool)) for k, v in _tmpl_kwargs.items()):
        raise ConfigError("generation.chat_template_kwargs_json 必须是字符串键、标量值的 JSON 对象")
    if type(g.thinking_enabled) is not bool or type(g.parse_thinking) is not bool:
        raise ConfigError("generation.thinking_enabled / parse_thinking 必须是布尔值")
    if not isinstance(g.model_family, str) or (g.model_family and not re.fullmatch(r"[a-z0-9_]{1,32}", g.model_family)):
        raise ConfigError("generation.model_family 必须是安全名称或空字符串")

    # --- safety ----------------------------------------------------------------
    if s.allow_auto_renew or s.allow_auto_restart:
        raise ConfigError("安全策略禁止自动续费与自动重新启动（allow_auto_renew / allow_auto_restart 必须为 false）")
    if s.reserve_download_seconds < 0 or s.reserve_shutdown_seconds < 0:
        raise ConfigError("预留下载/关机时间不能为负数")
    if s.min_inference_seconds < 1:
        raise ConfigError("safety.min_inference_seconds 必须 >= 1")
    usable = c.runtime_minutes * 60 - s.reserve_download_seconds - s.reserve_shutdown_seconds
    if usable < s.min_inference_seconds:
        raise ConfigError("runtime_minutes 过短：扣除下载和关机预留后不足以完成最短推理")
    if not (0 <= s.stop_retries <= 10):
        raise ConfigError("safety.stop_retries 必须在 0..10 之间")
    if s.stop_retry_backoff_s < 0:
        raise ConfigError("safety.stop_retry_backoff_s 不能为负数")
    for name in (
        "server_ready_timeout_s",
        "kernel_start_timeout_s",
        "kernel_stop_timeout_s",
        "http_timeout_s",
        "poll_interval_s",
        "stop_timeout_s",
        "kernel_idle_grace_s",
    ):
        if not (getattr(s, name) > 0):
            raise ConfigError(f"safety.{name} 必须为正数")
    for name in ("max_input_bytes", "max_result_bytes", "max_log_bytes", "max_upload_bytes"):
        if not (getattr(s, name) > 0):
            raise ConfigError(f"safety.{name} 必须为正数")
    if s.cleanup_remote_job_dir:
        # Supported but off by default; no extra validation needed.
        pass
    if not str(config.jobs_dir):
        raise ConfigError("jobs_dir 不能为空")

    return config


def _load_toml(path: str | os.PathLike[str]) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"配置文件不存在: {p}")
    try:
        with p.open("rb") as fp:
            data = tomllib.load(fp)
    except Exception as exc:
        raise ConfigError(f"无法解析 TOML 配置: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是表（table）")
    return data


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> AupConfig:
    """Load configuration from defaults + optional TOML file + overrides.

    ``overrides`` accepts flat keys: ``jobs_dir``, ``gpu_selection``,
    ``runtime_minutes``, ``model_name`` and ``revision``.
    """
    data: dict[str, Any] = {}
    if path is not None:
        data = _load_toml(path)
        allowed_top = {"jobs_dir", *_SECTIONS.keys()}
        unknown_top = sorted(set(data) - allowed_top)
        if unknown_top:
            raise ConfigError(f"配置文件包含未知顶层配置节: {', '.join(unknown_top)}")

    sections = {
        name: _merge_section(cls, data.get(name), name) for name, cls in _SECTIONS.items()
    }
    jobs_dir = data.get("jobs_dir", "jobs")
    if not isinstance(jobs_dir, str) or not jobs_dir.strip():
        raise ConfigError("jobs_dir 必须是非空字符串")
    cloud = sections["cloud"]
    model = sections["model"]
    jobs = Path(jobs_dir)

    if overrides:
        allowed = {"jobs_dir", "gpu_selection", "runtime_minutes", "model_name", "revision",
                   "base_url", "trusted_hosts"}
        unknown = sorted(set(overrides) - allowed)
        if unknown:
            raise ConfigError(f"未知配置覆盖项: {', '.join(unknown)}")
        if "jobs_dir" in overrides and overrides["jobs_dir"] is not None:
            jobs = Path(str(overrides["jobs_dir"]))
        if "base_url" in overrides and overrides["base_url"] is not None:
            cloud = replace(cloud, base_url=str(overrides["base_url"]).strip().rstrip("/"))
        if "trusted_hosts" in overrides and overrides["trusted_hosts"] is not None:
            raw_hosts = overrides["trusted_hosts"]
            if not isinstance(raw_hosts, (list, tuple)) or not all(isinstance(h, str) for h in raw_hosts):
                raise ConfigError("trusted_hosts 必须是字符串数组")
            cloud = replace(cloud, trusted_hosts=tuple(raw_hosts))
        if "gpu_selection" in overrides and overrides["gpu_selection"] is not None:
            cloud = replace(cloud, gpu_selection=str(overrides["gpu_selection"]))
        if "runtime_minutes" in overrides and overrides["runtime_minutes"] is not None:
            val = overrides["runtime_minutes"]
            if type(val) is not int:
                raise ConfigError("runtime_minutes 必须是整数")
            cloud = replace(cloud, runtime_minutes=val)
        if "model_name" in overrides and overrides["model_name"] is not None:
            model = replace(model, name=str(overrides["model_name"]))
        if "revision" in overrides and overrides["revision"] is not None:
            model = replace(model, revision=str(overrides["revision"]))

    if not cloud.base_url:
        raw_env_base = os.getenv("UTT_AUP_BASE_URL", "")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_env_base):
            raise ConfigError("UTT_AUP_BASE_URL 包含控制字符")
        env_base = raw_env_base.strip().rstrip("/")
        if env_base:
            parsed_env = urlsplit(env_base)
            hosts = cloud.trusted_hosts or ((parsed_env.hostname.lower(),) if parsed_env.hostname else ())
            cloud = replace(cloud, base_url=env_base, trusted_hosts=hosts)
    elif not cloud.trusted_hosts:
        parsed_base = urlsplit(cloud.base_url)
        if parsed_base.hostname:
            cloud = replace(cloud, trusted_hosts=(parsed_base.hostname.lower(),))

    config = AupConfig(
        jobs_dir=jobs, cloud=cloud, model=model,
        generation=sections["generation"], safety=sections["safety"],
    )
    return _validate_config(config)


def load_token(config: AupConfig) -> str:
    """Read the API token from the configured environment variable only."""
    raw = os.environ.get(config.cloud.token_env)
    if raw is None or not raw.strip():
        raise TokenMissingError(
            f"环境变量 {config.cloud.token_env} 未设置或为空；本模块不会从配置文件、命令行或日志读取 Token"
        )
    token = raw.strip()
    if len(token) > 4096:
        raise TokenMissingError("Token 长度超出上限")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in token):
        raise TokenMissingError("Token 包含空白或控制字符，拒绝使用")
    return token


def config_snapshot(config: AupConfig) -> dict[str, Any]:
    """Return a JSON-safe snapshot that never contains secrets."""
    snap = asdict(config)
    snap["jobs_dir"] = str(config.jobs_dir)
    for section in _SECTIONS:
        for key, value in snap[section].items():
            if isinstance(value, tuple):
                snap[section][key] = list(value)
            elif isinstance(value, Path):
                snap[section][key] = str(value)
    return snap


def config_fingerprint_material(config: AupConfig) -> dict[str, Any]:
    """Subset of configuration that affects reuse of generated answers."""
    return {
        "cloud": {
            "base_url": config.cloud.base_url,
            "resource_type": config.cloud.resource_type,
            "gpu_selection": config.cloud.gpu_selection,
            "gpu_count": config.cloud.gpu_count,
            "expected_gpu_name": config.cloud.expected_gpu_name,
            "allow_insecure_localhost": bool(config.cloud.allow_insecure_localhost),
        },
        "model": {
            "name": config.model.name,
            "revision": config.model.revision,
            "dtype": config.model.dtype,
            "attn_implementation": config.model.attn_implementation,
            "trust_remote_code": config.model.trust_remote_code,
            "use_safetensors": config.model.use_safetensors,
            "model_profile_id": config.model.model_profile_id,
            "registry_model_id": config.model.registry_model_id,
            "require_verified_manifest": config.model.require_verified_manifest,
            "verified_manifest_digest": config.model.verified_manifest_digest,
            "cache_dirs": list(config.model.cache_dirs),
        },
        "generation": {
            "do_sample": config.generation.do_sample,
            "num_beams": config.generation.num_beams,
            "max_total_tokens": config.generation.max_total_tokens,
            "max_new_tokens_cap": config.generation.max_new_tokens_cap,
            "temperature": config.generation.temperature,
            "top_p": config.generation.top_p,
            "top_k": config.generation.top_k,
            "repetition_penalty": float(config.generation.repetition_penalty),
            "no_repeat_ngram_size": int(config.generation.no_repeat_ngram_size),
            "stop_sequences": list(config.generation.stop_sequences),
            "eos_token": config.generation.eos_token,
            "chat_template": config.generation.chat_template,
            "chat_template_kwargs_json": config.generation.chat_template_kwargs_json,
            "thinking_enabled": bool(config.generation.thinking_enabled),
            "parse_thinking": bool(config.generation.parse_thinking),
            "model_family": config.generation.model_family,
        },
    }


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
