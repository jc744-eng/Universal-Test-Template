"""Anonymous read-only GitHub source import. No Git subprocess or inherited credentials."""
import hashlib
from http.client import HTTPSConnection, HTTPException
import io
import re
import stat
import ntpath
import zipfile
from pathlib import PureWindowsPath

from . import config, runner_bridge

_REPO = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_-][A-Za-z0-9_.-]{0,99})")
_SHA = re.compile(r"[0-9a-f]{40}")
_BLOCKED = {"research", "experiment", ".env", ".git", ".ssh"}


def _get(host: str, path: str, limit: int) -> bytes:
    # Fixed origins only. Do not follow Location headers, use cookies or load .netrc.
    conn = HTTPSConnection(host, timeout=15)
    try:
        conn.request("GET", path, headers={"User-Agent": "UTT-public-source", "Accept-Encoding": "identity"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"GitHub 返回 HTTP {response.status}，请确认公开仓库地址和提交。")
        if response.length is not None and response.length > limit:
            raise ValueError("仓库响应超过大小限制。")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("仓库响应超过大小限制。")
        return body
    except (OSError, HTTPException) as exc:
        raise ValueError("GitHub 请求失败，未自动重试。可使用本地 ZIP 导入。") from exc
    finally:
        conn.close()


def _reserved(name: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def _check_archive(data: bytes, revision: str) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if z.comment != revision.encode("ascii"):
            raise ValueError("源码归档提交标识与固定版本不一致。")
        for entry in z.infolist():
            name = entry.orig_filename
            parts = name.rstrip("/").split("/")
            if any(a.casefold().startswith("web_platform") and b.casefold() == "data"
                   for a, b in zip(parts, parts[1:])):
                raise ValueError("归档含有受保护的运行目录。")
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if (not parts[0].endswith("-" + revision) or "\\" in name or ":" in name
                    or re.search(r"[\x00-\x1f]", name) or entry.external_attr & 1024
                    or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or any(not p or p.endswith((" ", ".")) or p.casefold() in _BLOCKED
                           or _reserved(p) for p in parts)):
                raise ValueError("公开归档含有受保护目录、链接或不安全路径，未导入。")


def import_public(payload: dict) -> dict:
    if payload.get("confirm_public") is not True:
        raise ValueError("请明确确认仅匿名下载公开源码。")
    url = str(payload.get("url") or "").strip().removesuffix("/").removesuffix(".git")
    match = _REPO.fullmatch(url)
    if not match or url.endswith(".") or match[2].casefold() in _BLOCKED:
        raise ValueError("请填写公开仓库地址 https://github.com/所有者/仓库。")
    repo = "/".join(match.groups())
    revision = str(payload.get("revision", "")).strip().lower()
    if not revision:
        # Anonymous Git smart HTTP ref advertisement, protocol v0, no pack negotiation.
        refs = _get("github.com", f"/{repo}.git/info/refs?service=git-upload-pack", 4*1024*1024)
        head = re.match(rb"001e# service=git-upload-pack\n0000[0-9a-f]{4}([0-9a-f]{40}) HEAD\x00", refs)
        if not head:
            raise ValueError("无法解析默认分支，请明确填写完整提交 SHA。")
        revision = head[1].decode("ascii")
    if not _SHA.fullmatch(revision) or revision == "0"*40:
        raise ValueError("提交标识必须是 40 位十六进制 SHA。")
    data = _get("codeload.github.com", f"/{repo}/zip/{revision}", min(config.MAX_UPLOAD_BYTES, 32*1024*1024))
    try:
        _check_archive(data, revision)
        result = runner_bridge.extract_uploaded_project(data, match[2] + ".zip")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, OSError) as exc:
        raise ValueError("归档无法完整解压，未执行项目。") from exc
    return dict(result, repository=url, revision=revision, archive_sha256=hashlib.sha256(data).hexdigest())
