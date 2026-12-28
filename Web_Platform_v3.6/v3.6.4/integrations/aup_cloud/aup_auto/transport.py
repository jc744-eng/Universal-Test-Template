"""HTTP transport with strict endpoint, TLS and redirect policy.

Rules enforced here (not configurable by callers):

* The ``Authorization`` header is only sent to hosts explicitly present in
  ``cloud.trusted_hosts``; the configured base URL must itself pass the check.
* Redirects are never followed (``allow_redirects=False`` everywhere).
* TLS certificate verification is always on for HTTPS.  Plain HTTP is only
  accepted for loopback mock servers when ``allow_insecure_localhost`` is
  explicitly enabled in configuration.
* Environment proxies and ``.netrc`` credentials are ignored
  (``session.trust_env = False``), so the token cannot be forwarded to a
  third-party proxy or host.
* The token is never placed in URLs or logs.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests

from .config import AupConfig
from .errors import (
    NetworkError,
    NetworkTimeoutError,
    UnexpectedRedirectError,
    UntrustedEndpointError,
)
from .redact import SecretRedactor


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: bytes
    content_type: str = ""


def _is_loopback(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_endpoint(
    url: str,
    config: AupConfig,
    *,
    allowed_schemes: tuple[str, ...] | None = None,
) -> None:
    """Validate a URL before any credential is attached to it."""
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.hostname:
        raise UntrustedEndpointError("请求地址不是合法 URL")
    if parsed.username or parsed.password:
        raise UntrustedEndpointError("请求地址不允许包含用户信息")
    hostname = parsed.hostname.lower()
    trusted = {h.strip().lower() for h in config.cloud.trusted_hosts if h.strip()}
    if hostname not in trusted:
        raise UntrustedEndpointError(
            "目标主机不在可信主机白名单中，拒绝发送任何认证信息",
            details={"host": hostname},
        )
    schemes = allowed_schemes or ("https",)
    if parsed.scheme not in schemes:
        raise UntrustedEndpointError(
            "请求协议不允许",
            details={"scheme": parsed.scheme},
        )
    if parsed.scheme == "http":
        if not (config.cloud.allow_insecure_localhost and _is_loopback(hostname)):
            raise UntrustedEndpointError("禁止通过明文 HTTP 向非回环地址发送认证信息")


def _resolve_socket_host(hostname: str, port: int) -> None:
    """Optional DNS sanity check (kept best-effort; requests still resolves)."""
    # We intentionally do not pin IPs - that would break CDNs - but we do
    # reject obvious localhost aliasing for non-loopback trusted hosts.
    if hostname.lower() in {"localhost", "localhost.localdomain"} and not _is_loopback(hostname):
        raise UntrustedEndpointError("可疑的主机名")
    _ = (socket.getaddrinfo, port)  # documentation hook; no extra DNS query


class HttpTransport:
    def __init__(self, config: AupConfig, token: str, redactor: SecretRedactor | None = None) -> None:
        self._config = config
        self._token = token
        self._redactor = redactor or SecretRedactor(token)
        self._session = requests.Session()
        # Do not use proxies/.netrc from the environment.
        self._session.trust_env = False
        self._session.headers.clear()
        self._monotonic_deadline: float | None = None

    response_limit: int | None = None

    @staticmethod
    def _reject_redirect(response, *args, **kwargs):
        # Requests may otherwise consume a redirect body to prepare a next request.
        if 300 <= response.status_code < 400:
            response.close()
            raise UnexpectedRedirectError("禁止重定向")

    def set_monotonic_deadline(self, deadline: float | None) -> None:
        """限制后续 HTTP 请求不得超过统一操作安全截止时间（单调时钟，不受墙钟跳变影响）。"""
        self._monotonic_deadline = deadline

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "HttpTransport":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        json_body: Any | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        validate_endpoint(url, self._config, allowed_schemes=("https", "http"))
        headers = {
            "Authorization": f"token {self._token}",
            "Accept": "application/json",
        }
        if extra_headers:
            for key, value in extra_headers.items():
                # Never allow callers to override/shadow Authorization.
                if key.lower() in {"authorization", "host", "cookie"}:
                    continue
                headers[key] = value
        request_timeout = timeout if timeout is not None else self._config.safety.http_timeout_s
        if self._monotonic_deadline is not None:
            remaining = self._monotonic_deadline - time.monotonic()
            if remaining <= 0.05:
                raise NetworkTimeoutError(
                    f"请求超时: {method.upper()} {urlsplit(url).path}（已超过统一操作安全截止时间）",
                    details={"method": method.upper(), "path": urlsplit(url).path,
                             "timeout": round(max(0.0, remaining), 3), "deadline_stage": "pre_request"},
                )
            request_timeout = min(float(request_timeout), max(0.05, remaining))
        try:
            response = self._session.request(
                method.upper(),
                url,
                json=json_body,
                params=dict(params) if params else None,
                headers=headers,
                timeout=request_timeout,
                allow_redirects=False,
                verify=True,
                stream=self.response_limit is not None,
                **({"hooks": {"response": self._reject_redirect}} if self.response_limit is not None else {}),
            )
            try:
                status = int(response.status_code)
                content_type = response.headers.get("Content-Type", "")
                if self.response_limit is None:
                    body = response.content
                else:
                    buf = bytearray()
                    for chunk in response.iter_content(chunk_size=16384):
                        if len(buf) + len(chunk) > self.response_limit:
                            raise ValueError("只读响应超过上限")
                        buf.extend(chunk)
                    body = bytes(buf)
            finally:
                response.close()
        except requests.Timeout as exc:
            raise NetworkTimeoutError(
                f"请求超时: {method.upper()} {urlsplit(url).path}",
                details={"method": method.upper(), "path": urlsplit(url).path, "timeout": request_timeout},
            ) from exc
        except requests.ConnectionError as exc:
            raise NetworkError(
                f"网络连接失败: {method.upper()} {urlsplit(url).path}",
                details={"method": method.upper(), "path": urlsplit(url).path},
            ) from exc
        except requests.RequestException as exc:
            raise NetworkError(
                f"网络请求失败: {method.upper()} {urlsplit(url).path}",
                details={"method": method.upper(), "path": urlsplit(url).path},
            ) from exc
        finally:
            # JupyterHub API auth is header-based; do not carry cookies around.
            try:
                self._session.cookies.clear()
            except Exception:
                pass

        if 300 <= status < 400:
            # Do not include Location (it could contain a token-bearing URL).
            raise UnexpectedRedirectError(
                "服务器返回重定向，安全策略拒绝跟随",
                details={"method": method.upper(), "path": urlsplit(url).path, "status": status},
            )
        return HttpResponse(status_code=status, body=body, content_type=content_type)

    def redact(self, value: Any) -> Any:
        return self._redactor(value)

    @property
    def timeout(self) -> float:
        return self._config.safety.http_timeout_s
