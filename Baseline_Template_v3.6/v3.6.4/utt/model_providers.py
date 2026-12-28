"""统一模型提供者抽象（Local / External API / AUP Cloud）。

设计要点：
- 本地模型与外部 API 保留 v3.2.3 已验证的单请求 `utt.model_lab.call_model` 行为，
  提供者只做能力声明与统一结果封装，不改变原有请求参数、重试和脱敏语义。
- AUP 云端 GPU 不伪装成普通 OpenAI HTTP 接口：它必须通过同一受控云端会话内的
  批量推理协调器执行（一次 GPU 启动/一次模型加载，逐条映射结果）。
- 不同提供者保留真实能力差异（是否流式、是否支持单请求、是否支持多轮反馈等）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

from . import aup_settings
from .errors import ConfigError
from .sanitize import redact_text


@dataclass
class ModelRequest:
    request_id: str
    prompt: str
    max_tokens: int = 4096
    temperature: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelResult:
    request_id: str
    ok: bool
    text: str = ""
    error_kind: str = ""
    error_message: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    latency_seconds: float | None = None
    raw_path: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "ok": bool(self.ok),
            "text": self.text if self.ok else "",
            "error_kind": self.error_kind,
            "error_message": redact_text(self.error_message),
            "usage": dict(self.usage or {}),
            "latency_seconds": self.latency_seconds,
            "raw_path": self.raw_path,
            "extra": dict(self.extra or {}),
        }


class ModelProvider:
    """Base provider. Sub-classes expose real capability differences."""

    mode = "generic"
    provider_id = "generic"
    display_name = "Generic provider"
    supports_batch = False
    supports_single_call = True

    def capabilities(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "supports_batch": self.supports_batch,
            "supports_single_call": self.supports_single_call,
        }

    def generate(self, request: ModelRequest, *, settings: dict[str, Any] | None = None) -> ModelResult:
        raise ConfigError(f"模型提供者 {self.provider_id} 不支持单请求调用。")

    def generate_batch(self, requests: Iterable[ModelRequest], *, settings: dict[str, Any] | None = None,
                       progress: Callable[[dict[str, Any]], None] | None = None,
                       cancel_check: Callable[[], bool] | None = None,
                       context: dict[str, Any] | None = None) -> list[ModelResult]:
        return [self.generate(req, settings=settings) for req in requests]


class _OpenAICompatibleProvider(ModelProvider):
    """Local / External single-call providers backed by utt.model_lab.call_model."""

    supports_batch = True  # batch = sequential independent single calls for these providers

    def generate(self, request: ModelRequest, *, settings: dict[str, Any] | None = None) -> ModelResult:
        from . import cancel as cancel_mod
        from . import model_lab as ml

        settings = dict(settings or {})
        reply_path = request.metadata.get("reply_path") or settings.get("reply_path")
        call_log_path = request.metadata.get("call_log_path") or settings.get("call_log_path")
        usage: dict[str, Any] = {}
        telemetry: dict[str, Any] = {}
        try:
            result = ml.call_model(
                prompt=request.prompt,
                endpoint=str(settings.get("endpoint") or ""),
                model=str(settings.get("model") or ""),
                model_mode=self.mode,
                local_protocol=settings.get("local_protocol"), api_protocol=settings.get("api_protocol"),
                api_headers=settings.get("api_headers"),
                api_policy=settings.get("api_policy"),
                api_mapping=settings.get("api_mapping"),
                api_auth=settings.get("api_auth", "bearer"),
                api_key_env=str(settings.get("api_key_env") or ""),
                api_key=str(settings.get("api_key") or settings.get("_model_api_key") or ""),
                max_tokens=int(request.max_tokens or settings.get("max_tokens") or 4096),
                temperature=float(request.temperature if request.temperature is not None else settings.get("temperature") or 0),
                ollama_json=bool(settings.get("ollama_json")),
                timeout=int(settings.get("api_timeout") or 900),
                stream=bool(settings.get("stream", True)),
                reply_path=reply_path,
                usage=usage,
                telemetry=telemetry,
                call_log_path=call_log_path,
                phase=str(request.metadata.get("phase") or settings.get("phase") or "generation"),
                request_label=str(request.metadata.get("request_label") or ""),
                max_retries=settings.get("model_retries"),
                retry_ambiguous=bool(settings.get("retry_ambiguous")),
                max_prompt_chars=settings.get("max_prompt_chars"),
                context_window=settings.get("context_window"),
                max_reply_bytes=settings.get("max_reply_bytes"),
                capabilities=settings.get("model_capabilities") or settings.get("capabilities"),
                extra_meta={"provider": self.provider_id, "request_id": request.request_id},
            )
            meta = result.get("meta") or {}
            return ModelResult(
                request_id=request.request_id, ok=True, text=str(result.get("text") or ""),
                usage=dict(meta.get("usage") or usage or {}),
                latency_seconds=meta.get("latency_seconds"),
                raw_path=str(meta.get("raw_reply_path") or reply_path or ""),
                extra={"provider": self.provider_id, "call_id": result.get("call_id"),
                       "finish_reason": meta.get("finish_reason"),
                       "response_model": meta.get("response_model"),
                       "parameter_adjustments": meta.get("parameter_adjustments") or []},
            )
        except cancel_mod.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - classify without masking cancellation
            info = ml.classify_exception(exc)
            return ModelResult(
                request_id=request.request_id, ok=False,
                error_kind=str(info.get("kind") or "unknown"),
                error_message=redact_text(str(exc))[:600],
                usage=usage, extra={"provider": self.provider_id,
                                    "ambiguous": bool(info.get("ambiguous")),
                                    "recovery_hint": ml.recovery_hint(str(info.get("kind") or ""))},
            )


class LocalModelProvider(_OpenAICompatibleProvider):
    mode = "local"
    provider_id = "local"
    display_name = "本地模型（Ollama / 本机 OpenAI 兼容服务）"
    supports_single_call = True

    def capabilities(self) -> dict[str, Any]:
        caps = super().capabilities()
        caps.update({
            "local_only": True,
            "carries_external_credentials": False,
            "supports_multi_round": True,
            "requires_manual_focus": False,
            "supports_stream": True,
        })
        return caps


class ExternalAPIProvider(_OpenAICompatibleProvider):
    mode = "api"
    provider_id = "external_api"
    display_name = "外部 OpenAI 兼容 API"
    supports_single_call = True

    def capabilities(self) -> dict[str, Any]:
        caps = super().capabilities()
        caps.update({
            "local_only": False,
            "carries_external_credentials": True,
            "supports_multi_round": True,
            "requires_manual_focus": False,
            "supports_stream": True,
        })
        return caps


class CloudBatchBackend(Protocol):
    def generate_batch(self, requests: list[ModelRequest], *,
                       progress: Callable[[dict[str, Any]], None] | None = None,
                       cancel_check: Callable[[], bool] | None = None,
                       context: dict[str, Any] | None = None) -> list[ModelResult]:
        ...


# Keep existing imports working for integrations built against the AUP interface.
AUPBatchBackend = CloudBatchBackend


class CloudBatchProvider(ModelProvider):
    """Trusted application code supplies the backend. Never import one from user input."""
    mode = "cloud"
    provider_id = "cloud_batch"
    display_name = "受控云端批处理"
    supports_batch = True
    supports_single_call = False
    missing_backend = "未配置受控云端批处理执行器。"

    def __init__(self, backend: CloudBatchBackend | None = None):
        self.backend = backend

    def capabilities(self) -> dict[str, Any]:
        return {**super().capabilities(), "backend_configured": self.backend is not None}

    def generate_batch(self, requests: Iterable[ModelRequest], *, settings: dict[str, Any] | None = None,
                       progress: Callable[[dict[str, Any]], None] | None = None,
                       cancel_check: Callable[[], bool] | None = None,
                       context: dict[str, Any] | None = None) -> list[ModelResult]:
        items = list(requests)
        seen: set[str] = set()
        for item in items:
            if (type(item.request_id) is not str or not item.request_id.strip()
                    or item.request_id in seen):
                raise ConfigError("批量请求 ID 缺失、无效或重复。")
            seen.add(item.request_id)
        if not items:
            return []
        if self.backend is None:
            raise ConfigError(self.missing_backend)
        ids = tuple(item.request_id for item in items)
        results = self.backend.generate_batch(items, progress=progress, cancel_check=cancel_check,
                                              context=context if context is not None else {})
        return _normalize_batch_results(ids, results)


class AUPCloudProvider(CloudBatchProvider):
    mode = "aup"
    provider_id = "aup_cloud"
    display_name = "AUP 云端 GPU 全自动推理"
    missing_backend = "AUP 云端适配器未配置，请在网站后端配置受控执行器。"

    def capabilities(self) -> dict[str, Any]:
        caps = aup_settings.aup_capabilities()
        caps["backend_configured"] = self.backend is not None
        return caps

    def generate(self, request: ModelRequest, *, settings: dict[str, Any] | None = None) -> ModelResult:
        raise ConfigError(
            "AUP 云端模型必须通过批量推理协调器在单次受控 GPU 会话内执行，不支持逐条伪装为普通 Chat Completions 请求。")


def _normalize_batch_results(ids: tuple[str, ...], results: Iterable[ModelResult]) -> list[ModelResult]:
    """Guarantee one result per request id in input order; missing/duplicate results become explicit errors."""
    by_id: dict[str, ModelResult] = {}
    duplicates: set[str] = set()
    expected = set(ids)
    for item in results if results is not None else ():
        if (not isinstance(item, ModelResult) or type(item.request_id) is not str
                or item.request_id not in expected or type(item.ok) is not bool):
            raise ConfigError("云端批处理返回未知请求 ID 或无效结果，拒绝使用本批结果。")
        rid = item.request_id
        if rid in by_id:
            duplicates.add(rid)
        else:
            by_id[rid] = item
    ordered: list[ModelResult] = []
    for rid in ids:
        if rid in duplicates:
            ordered.append(ModelResult(request_id=rid, ok=False, error_kind="result_mapping_conflict",
                                       error_message="批处理结果中同一请求 ID 出现重复记录，未采用任何一条。"))
        elif rid in by_id:
            ordered.append(by_id[rid])
        else:
            ordered.append(ModelResult(request_id=rid, ok=False, error_kind="result_missing",
                                       error_message="批处理结果中缺少该请求 ID 的记录。"))
    return ordered


def provider_for_mode(mode: str, *, backend: AUPBatchBackend | None = None) -> ModelProvider:
    normalized = str(mode or "").strip().lower()
    if normalized == "local":
        return LocalModelProvider()
    if normalized == "api":
        return ExternalAPIProvider()
    if normalized == "aup":
        return AUPCloudProvider(backend=backend)
    raise ConfigError("model_mode 只能是 local、api 或 aup。")


def describe_providers() -> list[dict[str, Any]]:
    return [
        LocalModelProvider().capabilities(),
        ExternalAPIProvider().capabilities(),
        AUPCloudProvider().capabilities(),
    ]
