"""Explicit desktop downloads only. No installer, package manager or project is executed."""
import hashlib
import http.client
import json
import re
import sys
import sysconfig
import tempfile
import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

TOOLS = frozenset("python pytest coverage mutmut java mvn gradle node npm npx go gremlins cargo cargo-mutants dotnet".split())
MAX_FILE = 512 * 1024 * 1024
MAX_META = 8 * 1024 * 1024
# PyPI's project JSON also enumerates all releases and wheel variants.
# coverage already exceeds 8 MiB. Other metadata endpoints keep their original budget.
MAX_PYPI_META = 32 * 1024 * 1024
SLOTS = threading.BoundedSemaphore(2)
RELEASE_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
                 "github-releases.githubusercontent.com", "codeload.github.com"}
HOSTS = RELEASE_HOSTS | {
    "www.python.org", "pypi.org", "files.pythonhosted.org", "api.adoptium.net",
    "repo.maven.apache.org", "services.gradle.org", "downloads.gradle.org",
    "nodejs.org", "go.dev", "dl.google.com", "api.github.com",
    "static.rust-lang.org", "builds.dotnet.microsoft.com", "download.visualstudio.microsoft.com",
}


class Unavailable(Exception):
    pass


def require(ok):
    if not ok:
        raise Unavailable()


@dataclass(frozen=True)
class Artifact:
    filename: str
    url: str
    digest: str = ""


def checked_url(url):
    require(isinstance(url, str) and 0 < len(url) < 8192 and
            not re.search(r"[\x00-\x20\\\x7f]", url))
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.netloc in HOSTS and not parts.fragment)
    return parts


def chunks(url, limit, deadline):
    # HTTPS only. Validate every redirect before creating a new connection.
    for _ in range(6):
        u = checked_url(url)
        require(time.monotonic() < deadline)
        conn = http.client.HTTPSConnection(u.hostname, timeout=25)
        try:
            conn.request("GET", u.path + ("?" + u.query if u.query else ""),
                         headers={"User-Agent": "UTT-Desktop/4.0", "Accept-Encoding": "identity"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    require(location)
                    url = urljoin(url, location)
                    continue
                require(response.status == 200)
                length = response.getheader("Content-Length")
                require(length is None or 0 < int(length) <= limit)
                size = 0
                while True:
                    require(time.monotonic() < deadline)
                    block = response.read(256 * 1024)
                    if not block:
                        break
                    size += len(block)
                    require(size <= limit)
                    yield block
                require(size and (length is None or size == int(length)))
                return
        finally:
            conn.close()
    raise Unavailable()


def official(url, hosts):
    require(checked_url(url).hostname in hosts)
    return url


def checksum(text, digits=64):
    value = text.strip().split()[0].lower()
    require(re.fullmatch("[0-9a-f]{%d}" % digits, value))
    return value


def wheel(tool, data):
    # Use the interpreter's wheel tags, including ABI and CPU architecture.
    try:
        from packaging.tags import sys_tags
        from packaging.utils import parse_wheel_filename
        from packaging.specifiers import SpecifierSet
    except ImportError:
        from pip._vendor.packaging.tags import sys_tags
        from pip._vendor.packaging.utils import parse_wheel_filename
        from pip._vendor.packaging.specifiers import SpecifierSet
    order = {tag: i for i, tag in enumerate(sys_tags())}
    compatible = []
    for f in data["urls"]:
        if f.get("yanked") or f["packagetype"] != "bdist_wheel":
            continue
        package, _, _, tags = parse_wheel_filename(f["filename"])
        if package != tool or not SpecifierSet(f.get("requires_python") or "").contains(sys.version.split()[0]):
            continue
        match = [order[tag] for tag in tags if tag in order]
        if match:
            compatible.append((min(match), f))
    require(compatible)
    f = min(compatible, key=lambda pair: pair[0])[1]
    return Artifact(f["filename"], official(f["url"], {"files.pythonhosted.org"}), checksum(f["digests"]["sha256"]))


def github_tool(tool, metadata):
    repo = {"gremlins": "go-gremlins/gremlins", "cargo-mutants": "sourcefrog/cargo-mutants"}[tool]
    data = metadata("https://api.github.com/repos/" + repo + "/releases/latest")
    for asset in data["assets"]:
        name = asset["name"]
        low = name.lower()
        if not (low.endswith((".zip", ".exe", ".tar.gz")) and ("windows" in low or "win64" in low)
                and any(token in low for token in ("x86_64", "amd64", "x64", "64bit", "win64"))
                and "arm" not in low):
            continue
        url = asset["browser_download_url"]
        require(url.startswith("https://github.com/" + repo + "/releases/download/"))
        digest = asset.get("digest") or ""
        return Artifact(name, url, checksum(digest[7:]) if digest.startswith("sha256:") else "")
    # A release without Windows builds is offered explicitly as source code.
    tag = data["tag_name"]
    require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", tag))
    return Artifact(f"{tool}-{tag}-source.zip", f"https://github.com/{repo}/archive/refs/tags/{tag}.zip")


def resolve(tool, metadata, text):
    if tool in ("pytest", "coverage", "mutmut"):
        return wheel(tool, metadata(f"https://pypi.org/pypi/{tool}/json"))
    if tool == "python":
        version = "3.14.3"
        name = f"python-{version}-amd64.exe"
        return Artifact(name, f"https://www.python.org/ftp/python/{version}/{name}")
    if tool == "java":
        data = metadata("https://api.adoptium.net/v3/assets/latest/21/hotspot?architecture=x64&image_type=jdk&os=windows")
        package = data[0]["binary"]["package"]
        require(package["link"].startswith("https://github.com/adoptium/temurin21-binaries/releases/download/"))
        return Artifact(package["name"], package["link"], checksum(package["checksum"]))
    if tool == "mvn":
        name = "apache-maven-3.9.9-bin.zip"
        base = "https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/3.9.9/"
        return Artifact(name, base + name)
    if tool == "gradle":
        data = metadata("https://services.gradle.org/versions/current")
        version = data["version"]
        require(re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version))
        name = "gradle-" + version + "-bin.zip"
        url = "https://services.gradle.org/distributions/" + name
        return Artifact(name, url, checksum(text(url + ".sha256")))
    if tool in ("node", "npm", "npx"):
        release = next(x for x in metadata("https://nodejs.org/dist/index.json")
                       if re.fullmatch(r"v22\.\d+\.\d+", x["version"]) and "win-x64-msi" in x["files"])
        version = release["version"]
        name = "node-" + version + "-x64.msi"
        base = "https://nodejs.org/dist/" + version + "/"
        sha = next(row.split()[0] for row in text(base + "SHASUMS256.txt").splitlines()
                   if len(row.split()) == 2 and row.split()[1] == name)
        return Artifact(name, base + name, checksum(sha))
    if tool == "go":
        releases = metadata("https://go.dev/dl/?mode=json")
        file = next(f for r in releases if r.get("stable") for f in r["files"]
                    if f["os"] == "windows" and f["arch"] == "amd64" and f["kind"] == "installer")
        name = file["filename"]
        require(re.fullmatch(r"go[0-9.]+\.windows-amd64\.msi", name))
        return Artifact(name, "https://go.dev/dl/" + name, checksum(file["sha256"]))
    if tool in ("gremlins", "cargo-mutants"):
        return github_tool(tool, metadata)
    if tool == "cargo":
        url = "https://static.rust-lang.org/rustup/dist/x86_64-pc-windows-msvc/rustup-init.exe"
        return Artifact("rustup-init.exe", url, checksum(text(url + ".sha256")))
    if tool == "dotnet":
        data = metadata("https://builds.dotnet.microsoft.com/dotnet/release-metadata/8.0/releases.json")
        sdk = next(r["sdk"] for r in data["releases"] if r.get("sdk", {}).get("version") == data["latest-sdk"])
        f = next(f for f in sdk["files"] if f["rid"] == "win-x64" and f["url"].endswith(".exe"))
        url = official(f["url"], {"builds.dotnet.microsoft.com", "download.visualstudio.microsoft.com"})
        return Artifact("dotnet-sdk-" + sdk["version"] + "-win-x64.exe", url, checksum(f["hash"], 128))
    raise Unavailable()


def prepare(tool, target):
    deadline = time.monotonic() + 600

    def text(url):
        limit = MAX_PYPI_META if checked_url(url).hostname == "pypi.org" else MAX_META
        return b"".join(chunks(url, limit, deadline)).decode("utf-8-sig")

    item = resolve(tool, lambda url: json.loads(text(url)), text)
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{1,178}", item.filename))
    signatures = {".exe": b"MZ", ".msi": bytes.fromhex("d0cf11e0a1b11ae1"),
                  ".zip": b"PK\x03\x04", ".whl": b"PK\x03\x04", ".tar.gz": b"\x1f\x8b"}
    header = next(sig for ext, sig in signatures.items() if item.filename.lower().endswith(ext))
    digest = hashlib.sha512() if len(item.digest) == 128 else hashlib.sha256()
    for block in chunks(item.url, MAX_FILE, deadline):
        digest.update(block)
        target.write(block)
    size = target.tell()
    target.seek(0)
    require(size > len(header) and target.read(len(header)) == header)
    require(not item.digest or item.digest == digest.hexdigest())
    target.seek(0)
    return item, size


class Download(StreamingResponse):
    def __init__(self, target, item, size):
        self.target = target
        super().__init__(iter(lambda: target.read(256 * 1024), b""),
                         media_type="application/octet-stream", headers={
                             "Content-Disposition": f'attachment; filename="{item.filename}"',
                             "Cache-Control": "no-store", "Content-Length": str(size),
                             "X-Content-Type-Options": "nosniff"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.target.close()


def download(tool):
    if tool not in TOOLS:
        raise HTTPException(404, "未提供该工具")
    if sysconfig.get_platform() != "win-amd64":
        raise HTTPException(400, "当前下载目录仅支持 Windows x64 工作台")
    if not SLOTS.acquire(blocking=False):
        raise HTTPException(429, "正在准备其他下载，请稍后重试")
    target = None
    try:
        target = tempfile.TemporaryFile()
        item, size = prepare(tool, target)
        response = Download(target, item, size)
        target = None  # ownership transferred to response
        return response
    except Exception:
        raise HTTPException(502, "未能从官方发布源取得匹配的文件或校验失败，请检查网络后重试。") from None
    finally:
        if target is not None:
            target.close()
        SLOTS.release()
