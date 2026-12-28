"""Optional local catalog lookup. Never start inference, forward secrets or follow redirects."""
import argparse
import http.client
import json
import re
import socket
from urllib.parse import urlsplit

PROTOCOLS = ("ollama", "chat-completions")
MAX_BYTES = 2 * 1024 * 1024


class CatalogError(ValueError):
    pass


def _target(endpoint, protocol):
    if protocol not in PROTOCOLS:
        raise ValueError("不支持该本机目录协议。")
    if not isinstance(endpoint, str) or re.search(r"[\x00-\x20\x7f\\?#@%]", endpoint):
        raise ValueError("本机地址不能包含凭据、查询参数、转义或片段。")
    try:
        p = urlsplit(endpoint)
        port = p.port
    except ValueError:
        raise ValueError("本机地址或端口格式错误。") from None
    if (p.scheme not in ("http","https") or p.hostname not in ("127.0.0.1","localhost","::1")
            or port == 0 or not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", p.netloc, re.I)):
        raise ValueError("仅支持本机回环 HTTP(S) 地址。")
    if "//" in p.path or set(p.path.split("/")) & {".",".."} or not p.path.isascii():
        raise ValueError("请核对本机接口路径。")
    path = p.path.rstrip("/")
    if protocol == "chat-completions":
        if not path.endswith("/chat/completions"):
            raise ValueError("兼容目录需要完整的 /chat/completions 接口地址。")
        return p, path.removesuffix("/chat/completions") + "/models"
    if path not in ("", "/api/chat", "/v1/chat/completions"):
        raise ValueError("Ollama 目录仅支持服务根地址、/api/chat 或 /v1/chat/completions。")
    return p, "/api/tags"


def _fetch(p, path, model=None):
    cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
    conn = cls(p.hostname, p.port, timeout=4)
    # Pin localhost before connecting, retaining its Host header and TLS name.
    if p.hostname == "localhost":
        conn._create_connection = lambda address, *args, **kwargs: socket.create_connection(
            ("127.0.0.1", address[1]), *args, **kwargs)
    try:
        headers = {"Accept": "application/json"}
        if model is None:
            conn.request("GET", path, headers=headers)
        else:
            conn.request("POST", "/api/show", json.dumps({"model":model}),
                         {**headers, "Content-Type":"application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise CatalogError(f"本机接口返回 HTTP {response.status}。")
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise CatalogError("本机响应超过大小限制。")
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise CatalogError("本机响应格式错误。")
        # A service may return HTTP 200 and a placeholder list on failure.
        # Never expose the service's raw error text, even for model metadata.
        error = obj.get("error")
        if isinstance(error, str):
            error = error.strip()
        if error:
            raise CatalogError("本机服务报告错误，无法确认查询结果。")
        return obj
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
        if isinstance(exc, CatalogError):
            raise
        raise CatalogError("无法读取本机服务响应，请核对协议和地址。") from None
    finally:
        conn.close()


def _entries(payload, key, field):
    entries = payload.get(key)
    if not isinstance(entries, list):
        raise CatalogError("模型列表格式错误。")
    result = {}
    for item in entries:
        name = item.get(field) if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip() or not name.isprintable() or name != name.strip():
            raise CatalogError("模型列表包含无效 ID。")
        result.setdefault(name, item)
    return result


def discover(endpoint, protocol, *, inspect_model=""):
    p, path = _target(endpoint, protocol)
    native = protocol == "ollama"
    if inspect_model and not native:
        raise ValueError("仅 Ollama 支持读取原生模型信息。")
    result = dict(base_url=p._replace(path="").geturl(), protocol=protocol, inference="unknown")
    try:
        entries = _entries(_fetch(p, path), *(("models","name") if native else ("data","id")))
        if inspect_model:
            if inspect_model not in entries:
                return {"error":"目录中没有该模型，请核对 ID。"}
            info = _fetch(p, "/api/show", inspect_model).get("model_info")
            family = info.get("general.architecture") if isinstance(info, dict) else None
            window = info.get(f"{family}.context_length") if isinstance(family, str) else None
            if type(window) is not int or not 0 < window <= 10_000_000:
                return {"error":"本机模型未声明有效的上下文上限，请手动填写。"}
            return {"context_limit":window, "output_limit":None, "source":"本机 Ollama 模型信息"}
        running = None
        if native:
            try:
                running = _entries(_fetch(p,"/api/ps"), "models","name")
            except CatalogError:
                pass
        models = []
        for name,item in entries.items():
            row = dict(name=name, running=None if running is None else name in running)
            if native:
                size = item.get("size")
                details = item.get("details")
                if type(size) is int and 0 < size < 2**63:
                    row.update(size=size, size_gb=round(size / 2**30, 2))
                if isinstance(details, dict):
                    for key in ("family","parameter_size"):
                        if isinstance(details.get(key),str):
                            row[key] = details[key]
                if isinstance(item.get("modified_at"),str):
                    row["modified_at"] = item["modified_at"]
            models.append(row)
        return dict(result, available=True, models=models, error="")
    except CatalogError as exc:
        return dict(result, available=False, models=[], error=f"{exc} 可手填模型 ID，尚未验证推理。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读本机目录，不推理。请先确认本机服务的转发与费用规则。")
    parser.add_argument("--protocol", required=True, choices=PROTOCOLS)
    parser.add_argument("--endpoint", required=True)
    args = parser.parse_args(argv)
    try:
        result = discover(args.endpoint, args.protocol)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result))
    return 0 if result["available"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
