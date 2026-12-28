"""Run commands in a stripped, offline-guarded environment rooted inside v3.6.4.

Usage:
    python scripts/run_isolated.py --cwd <subdir> --log <name> -- <command...>

- Removes inherited credential-like environment variables before launching the child.
- Redirects TEMP/TMP/TMPDIR and UTT_DATA_DIR into the new template work area.
- Installs a sitecustomize audit hook (via PYTHONPATH) that blocks any non-loopback
  network name resolution / connect / bind in the child and its Python descendants.
- Tees child stdout/stderr to evidence/logs/<name>.log (unless --no-log).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT.parent.parent / "Web_Platform_v3.6" / ROOT.name

GUARD_SOURCE = r'''
import sys, os, subprocess


def _loopback(host):
    if host is None:
        return False
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii", "replace")
        except Exception:
            return False
    host = str(host).strip().lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _managed(path):
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    raw = os.fsdecode(path)
    if os.path.normcase(raw) in (os.path.normcase(os.devnull), os.path.normcase(os.path.abspath(os.devnull))):
        return
    if os.name == "nt" and raw.startswith("\\\\?\\"):
        raw = raw[4:]
    path = os.path.normcase(os.path.abspath(raw))
    if (not any(path == root or path.startswith(root + os.sep) for root in _work_roots)
            or (os.name == "nt" and ":" in path[2:])):
        raise PermissionError("Offline test writes are restricted to the paired version.")
    # An existing junction can redirect a new file even before the file itself exists.
    # Windows can report an extended path while another process creates
    # a missing parent. Never accept that spelling directly. Repeat every
    # component check once, then require the original exact comparison.
    for attempt in range(2):
        cursor = path
        while cursor not in _work_roots:
            try:
                info = os.lstat(cursor)
            except FileNotFoundError:
                pass
            else:
                import stat
                if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
                        or (cursor == path and stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
                    raise PermissionError("Offline writes cannot use links or reparse points.")
            cursor = os.path.dirname(cursor)
        resolved = os.path.normcase(os.path.realpath(path))
        if resolved == path:
            return
        if os.name != "nt" or attempt or resolved != "\\\\?\\" + path:
            raise PermissionError("Redirected output path.")


def _guard(event, args):
    if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        _managed(args[0])
    elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.truncate",
                   "os.utime", "os.chown", "os.chdir"):
        if event == "os.rmdir" and getattr(os.path, "isjunction", lambda p: False)(args[0]):
            # Removing the junction itself does not traverse its target.
            _managed(os.path.dirname(os.path.abspath(args[0])))
        elif (os.name == "posix" and event == "os.remove" and args[1] == -1
              and isinstance(args[0], str) and args[0] == os.path.abspath(args[0])
              and os.path.basename(args[0]) == "node_modules" and os.path.islink(args[0])):
            # unlink removes only the leaf. Check both real directories and
            # never admit opens, descendant writes, dir_fd or redirected parents.
            _managed(os.path.dirname(args[0]))
            _managed(os.path.realpath(args[0]))
        else:
            _managed(args[0])
    elif event in ("os.rename", "os.link", "os.symlink"):
        _managed(args[0])
        _managed(args[1])
    elif event in ("os.system", "os.exec", "os.posix_spawn", "os.startfile"):
        raise PermissionError("Offline commands must use the isolated process launcher.")
    try:
        if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
                     "socket.gethostbyaddr", "socket.getnameinfo"):
            host = args[0] if args else None
            if not _loopback(host):
                raise PermissionError("OFFLINE_GUARD_BLOCKED: %s -> %r" % (event, host))
        elif event in ("socket.connect", "socket.bind", "socket.sendto"):
            addr = args[1] if len(args) > 1 else None
            if isinstance(addr, tuple) and addr:
                host = addr[0]
                if not _loopback(host):
                    raise PermissionError("OFFLINE_GUARD_BLOCKED: %s -> %r" % (event, addr))
    except PermissionError:
        raise
    except Exception:
        pass


if not getattr(sys, "_utt_offline_guard_installed", False):
    sys._utt_offline_guard_installed = True
    sys.addaudithook(_guard)
    guard_dir = os.path.dirname(__file__)
    import shutil
    _allowed_executables = {os.path.normcase(os.path.realpath(file)) for file in
                            (sys.executable, shutil.which("python"), shutil.which("python3")) if file}
    _protected_env = {k: os.environ[k] for k in (
        "TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
        "XDG_CACHE_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NPM_CONFIG_OFFLINE",
        "NPM_CONFIG_CACHE", "PIP_NO_INDEX", "DOTNET_CLI_HOME", "DOTNET_CLI_TELEMETRY_OPTOUT",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "JAVA_TOOL_OPTIONS", "GRADLE_USER_HOME",
        "CARGO_HOME", "GOPROXY", "GOTELEMETRY") if k in os.environ}
    original_init = subprocess.Popen.__init__
    def isolated_init(self, args, *a, **kw):
        argv = [os.fsdecode(arg) for arg in args] if isinstance(args, (list, tuple)) else []
        if not argv or kw.get("shell") or kw.get("executable"):
            raise PermissionError("Offline subprocess requires a direct command.")
        _managed(kw.get("cwd") or os.getcwd())
        program = os.path.normcase(os.path.realpath(shutil.which(argv[0]) or argv[0]))
        if program in _allowed_executables:
            if any(flag in ("-I", "-S", "-E") for flag in argv[1:]):
                raise PermissionError("Cannot disable the offline guard in a child.")
        else:
            # Only the installed browser driver and exact version probes need native execution.
            driver = False
            if "playwright" in sys.modules and len(argv) >= 3:
                from playwright._impl._driver import compute_driver_executable
                binary, cli = compute_driver_executable()
                driver = (program == os.path.normcase(os.path.realpath(binary))
                          and argv[1:] == [str(cli), "run-driver"])
            probe = any(argv[1:] == [flag] and program == os.path.normcase(os.path.realpath(exe))
                        for name, flag in (("java","-version"), ("node","-v"), ("dotnet","--version"),
                                           ("go","version"), ("cargo","--version"))
                        if (exe := shutil.which(name)))
            if not (driver or probe):
                # Only the exact built-in Node test commands. No shell, hooks or
                # caller-supplied flags, loaders, paths, or additional permissions.
                direct = argv == ["node", "--test"]
                if argv[:3] == ["node", "--test", "--experimental-test-coverage"]:
                    raise PermissionError("V8 coverage is unavailable under the isolated Node permission model.")
                if not direct and argv not in (["npm.cmd", "test"], ["npm", "test"]):
                    raise PermissionError("Native command is outside the offline allowlist.")
                import json
                work = os.path.abspath(kw.get("cwd") or os.getcwd())
                manifest = os.path.join(work, "package.json")
                _managed(manifest)
                with open(manifest, encoding="utf-8-sig") as stream:
                    scripts = json.load(stream).get("scripts", {})
                if (not isinstance(scripts, dict) or (not direct and scripts.get("test") != "node --test") or "pretest" in scripts
                        or "posttest" in scripts or not shutil.which("node")):
                    raise PermissionError("Only isolated node --test can run offline.")
                args = [shutil.which("node"), "--permission", "--allow-fs-read=" + work,
                        "--allow-fs-read=" + guard_dir, "--require", os.path.join(guard_dir, "offline.cjs"),
                        "--test", "--experimental-test-isolation=none"]
        env = dict(kw.get("env") if kw.get("env") is not None else os.environ)
        env.update(_protected_env)
        pp = [p for p in env.get("PYTHONPATH","").split(os.pathsep) if p and p != guard_dir]
        env["PYTHONPATH"] = os.pathsep.join([guard_dir] + pp)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for k in ("TMP", "TEMP", "TMPDIR"):
            env[k] = os.environ[k]
        kw["env"] = env
        original_init(self, args, *a, **kw)
    subprocess.Popen.__init__ = isolated_init
    if os.environ.get("UTT_OFFLINE_BROWSER") == "1" and "pytest" in str(getattr(sys,"orig_argv",[])):
        from playwright.sync_api import BrowserType
        orig_launch = BrowserType.launch
        def isolated_launch(self, **opts):
            opts["args"] = list(opts.get("args") or []) + [
                "--disable-gpu", "--disable-webgl", "--disable-webgpu", "--disable-background-networking", "--disable-quic",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                "--proxy-server=http://127.0.0.1:1", "--proxy-bypass-list=localhost;127.0.0.1;[::1]"]
            return orig_launch(self, **opts)
        BrowserType.launch = isolated_launch
    sys._utt_offline_ready = True
'''

def guard_source(template: Path) -> str:
    # 产品的用例归因也依赖 sitecustomize。在同一模块挂载已知模板中的追踪代码。
    import ast
    src = (template / "utt/coverage_contribution.py").read_text(encoding="utf-8")
    trace = next(ast.literal_eval(node.value) for node in ast.parse(src).body
                 if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_TARGET_TRACE_SITECUSTOMIZE")
    roots = tuple(os.path.normcase(str(p)) for p in (ROOT, WEB))
    scope = f"_workspace = {os.path.normcase(str(ROOT.parent.parent))!r}\n_work_roots = {roots!r}\n"
    return scope + GUARD_SOURCE + "\n" + trace


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--log", default="")

    parser.add_argument("--no-log", action="store_true")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("no command supplied", file=sys.stderr)
        return 2

    import tempfile
    for d in (ROOT / "_work", ROOT / "evidence" / "logs"):
        if d.resolve() != d:
            raise ValueError("Refusing redirected output directory")
        d.mkdir(parents=True, exist_ok=True)
    iso_root = Path(tempfile.mkdtemp(prefix="i", dir=ROOT / "_work"))
    if args.cwd == "web":
        (iso_root / "budget.new").write_bytes(os.urandom(32))
    tmp_dir = iso_root / "t"
    # The template self-check has a positive control for a short Windows checkout.
    # Give just this process a short, unique temporary path within the same version.
    short_tmp = None
    if args.cwd in (".", "template") and cmd in (["python", "-B", "package.py", "--self-check"],
                                                  ["python", "-B", "self_check.py"]):
        short_tmp = ROOT / "t"
        short_tmp.mkdir(exist_ok=False)
        tmp_dir = short_tmp

    data_dir = iso_root / "d"
    guard_dir = iso_root / "g"
    for d in ((data_dir, guard_dir) if short_tmp else (tmp_dir, data_dir, guard_dir)):
        d.mkdir(parents=True, exist_ok=False)
    template = ROOT
    cwd = {".": ROOT, "template": ROOT, "web": WEB, "frontend": WEB / "frontend"}[args.cwd]
    if cwd.resolve() != cwd or not cwd.is_dir():
        raise ValueError("invalid work directory")
    if cmd[0] == "python" and not any(f in ("-S", "-E", "-I") for f in cmd[1:]):
        cmd[0] = sys.executable
    elif cwd == WEB / "frontend" and cmd == ["node", "node_modules/vite/bin/vite.js", "build"]:
        import shutil
        # Node resolves directory grants at launch, including the first clean build.
        dist = cwd / "dist"
        if dist.resolve() != dist or (dist.exists() and (dist.is_symlink() or
                getattr(dist, "is_junction", lambda: False)())):
            raise ValueError("Refusing redirected frontend output")
        dist.mkdir(exist_ok=True)
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Local Node is required")
        cmd = [node, "--permission", "--allow-addons", "--allow-child-process",
               f"--allow-fs-read={cwd}", f"--allow-fs-read={iso_root}",
               f"--allow-fs-write={cwd / 'dist'}", f"--allow-fs-write={cwd / 'node_modules'}",
               f"--allow-fs-write={iso_root}", *cmd[1:]]
    else:
        raise PermissionError("Use guarded Python or the pinned offline frontend build.")
    (guard_dir / "sitecustomize.py").write_text(guard_source(template), encoding="utf-8")
    (guard_dir / "offline.cjs").write_text("""
const blocked = () => { throw new Error('Offline Node test: network disabled') }
const net = require('node:net')
net.Socket.prototype.connect = net.Server.prototype.listen = blocked
require('node:dgram').createSocket = blocked
for (const dns of [require('node:dns'), require('node:dns/promises')]) {
  for (const name of Object.keys(dns)) if (/^(lookup|resolve|reverse)/.test(name)) dns[name] = blocked
}
globalThis.fetch = blocked
require('node:module').syncBuiltinESMExports()
""", encoding="utf-8")

    allowed = {"SYSTEMROOT", "WINDIR", "PATH", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
               "PROCESSOR_ARCHITECTURE", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE",
               "PROGRAMDATA", "COMMONPROGRAMFILES"}
    env = {k: os.environ[k] for k in os.environ if k.upper() in allowed}
    if "pytest" in cmd:
        if any(arg.startswith("--basetemp") for arg in cmd):
            raise PermissionError("The isolated launcher owns pytest's temporary directory.")
        cmd.append("--basetemp=" + str(iso_root / "p"))
    if "pytest" in cmd and sys.platform == "win32":
        env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(
            Path(os.environ["LOCALAPPDATA"]) / "ms-playwright")
    elif "pytest" in cmd and sys.platform.startswith("linux"):
        cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
        if cache and os.path.isabs(cache) and os.path.isdir(cache):
            env["PLAYWRIGHT_BROWSERS_PATH"] = cache
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME"):
        env[name] = str(iso_root)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if "pytest" in cmd and cwd == WEB:
        env["UTT_OFFLINE_BROWSER"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["HTTP_PROXY"] = env["HTTPS_PROXY"] = "http://127.0.0.1:1"
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["UTT_DATA_DIR"] = str(data_dir)
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env["HF_DATASETS_OFFLINE"] = "1"
    env["PIP_NO_INDEX"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(guard_dir)
    env["UTT_TEMPLATE_DIR"] = str(template)
    env["UTT_RUNS_DIR"] = str(data_dir / "runs")
    env["UTT_AUDIT_ARTIFACTS"] = str(iso_root)
    env["UTT_OFFLINE_ROOT"] = str(iso_root)
    env.update(DOTNET_CLI_HOME=str(iso_root), DOTNET_CLI_TELEMETRY_OPTOUT="1",
               DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", GRADLE_USER_HOME=str(iso_root / "gradle"),
               JAVA_TOOL_OPTIONS=f'-Duser.home="{iso_root}" -XX:-UsePerfData',
               CARGO_HOME=str(iso_root / "cargo"), GOPROXY="off", GOTELEMETRY="off")
    env["NPM_CONFIG_OFFLINE"] = "true"
    env["NPM_CONFIG_CACHE"] = str(iso_root / "npm-cache")
    log_path = ROOT / "evidence" / "logs" / (Path(args.log).name + ".log")
    started = time.time()
    from contextlib import nullcontext
    with (log_path.open("x", encoding="utf-8") if args.log and not args.no_log else nullcontext()) as out:
        def emit(line):
            print(line, end="", flush=True)
            if out:
                out.write(line)
                out.flush()
        emit(f"[run_isolated] cwd={cwd} env=allowlist offline=loopback-only cmd={cmd}\n")
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        for line in proc.stdout:
            emit(line)
        code = proc.wait()
        import json
        for pattern, tag in (("mock-*.json", "MockCloud"), ("registry-*.json", "MockAupServer")):
            samples = [json.loads(p.read_text(encoding="utf-8")) for p in iso_root.glob(pattern)]
            emit(f"\n[{tag}] closed={len(samples)} start_posts={sum(x['posts'] for x in samples)} "
                 f"simulated_running_at_close={sum(x['running'] for x in samples)} "
                 f"fail_500={sum(x.get('stop_failure', False) for x in samples)} "
                 f"thread_alive={sum(x['alive'] for x in samples)}\n")
        emit(f"\n[run_isolated] exit_code={code} elapsed_sec={time.time()-started:.1f}\n")
    if short_tmp:
        dest = iso_root / "t"
        if short_tmp.resolve() != ROOT / "t" or dest.resolve() != dest or not dest.is_relative_to(ROOT / "_work"):
            raise ValueError("Unexpected short test directory")
        short_tmp.rename(dest)  # keep any Java and Node caches with this run
    return code


if __name__ == "__main__":
    raise SystemExit(main())
