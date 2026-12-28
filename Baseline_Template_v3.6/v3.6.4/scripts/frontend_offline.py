"""Verify and unpack pinned packages from an existing local npm content store."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import platform
import re
import sys
import tarfile


def safe_path(root, relative):
    if (not relative or re.search(r"(?i)(^|/)(research|experiment|data|\.env|\.\.?)(/|$)|[\\:]", relative)
            or PurePosixPath(relative).is_absolute()):
        raise ValueError("Unsafe package path")
    path = root / relative
    if path.resolve() != path or not path.resolve().is_relative_to(root):
        raise ValueError("Unexpected link in package path")
    return path


def main():
    if not getattr(sys, "_utt_offline_ready", False):
        raise RuntimeError("Use scripts/run_isolated.py")
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, required=True, help="Local npm cache containing _cacache")
    args = parser.parse_args()
    template = Path(__file__).resolve().parents[1]
    site = template.parent.parent / "Web_Platform_v3.6" / template.name / "frontend"
    cache = args.cache.absolute() / "_cacache/content-v2/sha512"
    if cache.resolve() != cache or not cache.is_dir() or site.resolve() != site:
        raise ValueError("Missing or redirected cache / frontend")
    system = sys.platform
    machine = platform.machine().lower()
    cpu = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    count = 0
    packages = json.loads((site / "package-lock.json").read_text(encoding="utf8"))["packages"]
    for name, obj in packages.items():
        if not name or system not in obj.get("os", [system]) or cpu not in obj.get("cpu", [cpu]):
            continue
        if not re.fullmatch(r"node_modules/[@A-Za-z0-9._/-]+", name):
            raise ValueError("Unexpected package name")
        dest = safe_path(site, name)
        algo, value = obj["integrity"].split("-", 1)
        if algo != "sha512":
            raise ValueError("Only sha512-pinned packages are supported")
        digest = base64.b64decode(value, validate=True).hex()
        raw = safe_path(cache, f"{digest[:2]}/{digest[2:4]}/{digest[4:]}").read_bytes()
        if hashlib.sha512(raw).hexdigest() != digest:
            raise ValueError("Dependency cache integrity mismatch")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            members = []
            for entry in archive:
                prefix, _, rel = entry.name.partition("/")
                if prefix not in ("package", name.split("/")[-1]):
                    raise ValueError("Unexpected package root")
                if entry.isdir() and not rel:
                    continue
                path = safe_path(dest, rel)
                if entry.isdir():
                    continue
                if not entry.isfile() or entry.size > 80_000_000:
                    raise ValueError("Unsafe package member")
                members.append((entry, path))
            for entry, path in members:
                data = archive.extractfile(entry).read()
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    if path.read_bytes() != data:
                        raise ValueError("Existing dependency does not match the pinned content")
                    continue
                with path.open("xb") as out:
                    out.write(data)
                if entry.mode & 0o111:
                    path.chmod(0o755)
        count += 1
    print("Offline packages checked", count)


if __name__ == "__main__":
    main()
