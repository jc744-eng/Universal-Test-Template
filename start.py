"""Launch the loopback-only desktop workbench or check an installation without starting a server."""
import argparse
import hashlib
from importlib import util
import os
from pathlib import Path
import shlex
import signal
import socket
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "Web_Platform_v3.6/v3.6.4"
TEMPLATE = ROOT / "Baseline_Template_v3.6/v3.6.4"
DIST = WEB / "frontend/dist"


def installation_id():
    """Recognize this copy when a second desktop launcher finds an occupied port."""
    # This is a version / location check, not authentication. No raw path is served.
    identity = hashlib.sha256(os.fsencode(os.path.normcase(str(ROOT))))
    marker = WEB / "backend/deploy_hash.py"
    if marker.is_file() and marker.resolve() == marker:
        identity.update(marker.read_bytes())
    return identity.hexdigest()


def available_loopback_port(port):
    """Return a bindable port without sending a request to an existing listener."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            return probe.getsockname()[1]
    except OSError:
        return None


def port_conflict(port, entry):
    """Recommend a checked alternative. Never change an explicitly requested port."""
    reason = f"端口 {port} 已占用或无法绑定。已有服务保持不变。"
    for candidate in (*range(8041, 8061), 0):
        if candidate == port:
            continue
        alternate = available_loopback_port(candidate)
        if alternate is None or alternate < 1024 or alternate in (8040, port):
            continue
        terminal = "命令提示符（cmd）" if os.name == "nt" else "终端"
        executable = f'"{sys.executable}"' if os.name == "nt" else shlex.quote(sys.executable)
        return (reason + f"\n刚检查到端口 {alternate} 可用。请在本目录的{terminal}中重新启动，使用新地址。\n"
                f"{executable} -I -B {entry} --port {alternate}")
    return reason + "\n未找到可用的本机端口。请检查本机的回环网络与端口设置后重试。"


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="通用测试模板 4.0 本机工作台", allow_abbrev=False)
    parser.add_argument("--port", type=int, default=8040, help="本机端口，默认 8040")
    choices = parser.add_mutually_exclusive_group()
    choices.add_argument("--check", action="store_true", help="离线检查安装，不启动服务或访问实验数据")
    choices.add_argument("--browser-port", nargs=2, metavar=("PORT", "SITE"), help="授权浏览器本机端口和站点根地址")
    choices.add_argument("--aup-site", help="可选的 AUP 只读目录站点")
    choices.add_argument("--managed-policy", help="本机已核验的站点政策文件")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("工作台端口须在 1024 至 65535 之间")
    return args


_portable_checked = False


def check_windows_installation(portable_root=None, files=None):
    """Read manifests before creating state. Never change Windows policy or move a workspace."""
    global _portable_checked
    if os.name != "nt" or (_portable_checked and portable_root is None):
        return
    import json
    import winreg
    def units(path):
        return len(str(path).encode("utf-16-le", "surrogatepass")) // 2
    root = portable_root or ROOT
    if portable_root is None:
        names = (ROOT / "deploy_sources.txt").read_text(encoding="utf-8-sig").splitlines()
    else:
        names = list(files)
        addon = root / "program/mutation-tools.json"
        if addon.is_file():
            names.extend("program/" + name for name in json.loads(addon.read_bytes())["files"])
    longest = units(root) + 1 + max(map(units, names), default=0)
    # Reserve room for a typical test file and its report under the default store.
    example = WEB / "local-only/runs/default/e00000000/attempts/run-001-original-20260101-000000"
    predicted = units(example) + 1 + len("tests/") + 32 + 24
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            enabled = winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        enabled = False
    advice = (r"请将原始 ZIP 全部解压到新的可写短目录（如 D:\UTT 或 C:\UTT），"
              "保留旧目录和实验记录。无需改注册表。")
    if not enabled and longest >= 260:
        raise SystemExit(f"安装路径过长。最深的文件需要 {longest} 个字符，当前 Windows 最多支持 259 个。{advice}")
    if longest > 250 or (not enabled and predicted > 250):
        print(f"路径提示  安装文件最长 {longest}，常见实验产物预计 {predicted}。"
              f"深层目录可能影响测试工具。{advice}", flush=True)
    _portable_checked = portable_root is not None


def verify_files():
    if not sys.flags.isolated:
        raise SystemExit("请运行 python -I -B start.py")
    check_windows_installation()
    if sys.version_info < (3, 11):
        raise SystemExit("请使用 Python 3.11 或更高版本。")
    if not (DIST / "index.html").is_file() or not (TEMPLATE / "project_runner.py").is_file():
        raise SystemExit("请从完整测试包解压启动。源码目录需先构建前端，详见 README.md。")
    required = ("fastapi", "uvicorn", "pydantic", "multipart", "cryptography")
    missing = [name for name in required if util.find_spec(name) is None]
    if missing:
        raise SystemExit("缺少 " + "、".join(missing) +
                         "。请先运行「安装依赖.cmd」或 python -I -B setup_workbench.py，再使用 .venv 启动。")


def configure(args):
    if args.browser_port:
        from backend import browser_link, attended
        port, site = args.browser_port
        if not port.isascii() or not port.isdigit() or len(port) > 5 or not 1024 <= int(port) <= 65535:
            raise SystemExit("无效回环端口")
        try:
            browser_link.binding = (attended.origin(site), int(port))
        except attended.Denied as exc:
            raise SystemExit(str(exc)) from None
    elif args.managed_policy is not None or args.aup_site is not None:
        if args.managed_policy is not None:
            from backend.portal import configure as select
        else:
            from backend.model_inventory import configure as select
        try:
            select(args.managed_policy if args.managed_policy is not None else args.aup_site)
        except Exception:
            raise SystemExit("请核实启动参数、只读令牌或本机已核验的站点政策文件。") from None
    for name in list(os.environ):
        if name.startswith(("UTT_", "AUP_")):
            del os.environ[name]
    os.environ.update(UTT_AUP_MODE="disabled", UTT_TEMPLATE_DIR=str(TEMPLATE), UTT_PORT=str(args.port))


def load(data):
    if getattr(data, "is_junction", lambda: False)() or data.is_symlink() or data.resolve() != data:
        raise SystemExit("数据目录异常。")
    os.environ["UTT_DATA_DIR"] = str(data)
    os.chdir(WEB)
    try:
        from backend.app import app
    except ImportError as exc:
        if (exc.name or "").partition(".")[0] in {"backend", "utt", "project_runner", "run_experiment"}:
            raise SystemExit(f"工作台模块缺失或版本不一致（{exc.name}）。请校验压缩包，在新目录完整解压后重试。") from None
        raise SystemExit(f"后端依赖或版本不匹配（{exc.name}）。请按 README.md 重新安装依赖。") from None
    app.state.personal_desktop = True
    app.state.installation_id = installation_id()
    return app


def check():
    import uvicorn
    sys.path.insert(0, str(ROOT))
    from release_files import frontend_files, guide_files
    try:
        frontend = frontend_files()
        guide = guide_files()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise SystemExit(f"安装不完整，请重新解压或构建网页。{exc}") from None
    with tempfile.TemporaryDirectory(prefix="utt-check-") as folder:
        load(Path(folder).resolve())
        sys.path.insert(0, str(TEMPLATE))
        import project_runner
        if Path(project_runner.__file__).resolve() != TEMPLATE / "project_runner.py":
            raise SystemExit("测试内核路径不匹配")
        sample = TEMPLATE / "examples/python"
        try:
            inventory = project_runner.inspect_project(sample)
            if "src/capacity.py" not in inventory["files"] or project_runner.detect_build(sample)[0] != "Python / pytest":
                raise ValueError("示例目录或测试框架不匹配")
        except (OSError, ValueError, KeyError) as exc:
            raise SystemExit(f"Python 示例扫描失败。{exc}") from None
        print(f"工作台 4.0 · Python {sys.version.split()[0]} · Uvicorn {uvicorn.__version__}")
        print(f"内核 {project_runner.TEMPLATE_VERSION}、后端导入和示例扫描正常。网页 {len(frontend)} 个文件，说明书 {len(guide)} 个文件。")
        for name in ("pytest", "coverage", "playwright"):
            print(name, "已安装" if util.find_spec(name) is not None else "未安装，可按需补充")
        print("自检没有调用模型或启动云资源。各语言工具、浏览器和具体项目依赖需要另行检查。")


def main(args=None, *, reservation=None):
    args = args or arguments()
    verify_files()
    sys.path.insert(0, str(WEB))
    configure(args)
    if args.check:
        check()
        return
    if reservation is None:
        if available_loopback_port(args.port) is None:
            raise SystemExit(port_conflict(args.port, "start.py"))
    else:
        # The portable launcher has already bound this port exclusively. Never
        # release and re-bind it while loading the application.
        try:
            valid = (reservation.family == socket.AF_INET
                     and reservation.type == socket.SOCK_STREAM
                     and reservation.getsockname() == ("127.0.0.1", args.port))
        except OSError:
            valid = False
        if not valid:
            raise SystemExit("预留的本机端口与启动参数不一致。")
    data = WEB / "local-only"
    app = load(data)
    if (data / "aup-pending.json").exists():
        print("警告：上场算力可能仍在计费！请立即在本人官网核实状态和账目，本机禁止再次自动开机。", flush=True)
    import uvicorn
    print(f"工作台 http://127.0.0.1:{args.port}/  仅供本人本机访问。退出请按 Ctrl+C。", flush=True)
    # Uvicorn replays Ctrl+Break after shutting down. Treat it like Ctrl+C
    # on Windows without replacing an embedding application's custom handler.
    sig = getattr(signal, "SIGBREAK", None)
    use_interrupt = (sig is not None and threading.current_thread() is threading.main_thread()
                     and signal.getsignal(sig) == signal.SIG_DFL)
    if use_interrupt:
        signal.signal(sig, signal.default_int_handler)
    try:
        # A streaming client or a Windows connection reset can otherwise keep
        # the HTTP shutdown waiting indefinitely after the user presses Ctrl+C.
        options = dict(host="127.0.0.1", port=args.port, proxy_headers=False,
                       access_log=False, timeout_graceful_shutdown=30)
        if reservation is None:
            uvicorn.run(app, **options)
        else:
            server = uvicorn.Server(uvicorn.Config(app, **options))
            server.run(sockets=[reservation])
            if not server.started:
                raise SystemExit("工作台未能启动，请查看上方提示。")
    finally:
        if use_interrupt:
            signal.signal(sig, signal.SIG_DFL)


if __name__ == "__main__":
    main()
