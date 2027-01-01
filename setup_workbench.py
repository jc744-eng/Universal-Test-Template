"""Install the desktop workbench into an isolated virtual environment next to the launcher."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import venv

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def main():
    parser = argparse.ArgumentParser(description="为本目录创建或更新独立 Python 环境", allow_abbrev=False)
    parser.add_argument("--with-aup", action="store_true", help="同时使用 Playwright 安装 Chromium 浏览器")
    parser.add_argument("--wheel-dir", type=Path, help="只从指定的本机 Wheel 目录安装 Python 包")
    parser.add_argument("--locked", action="store_true", help="使用已验收的 Windows x64 CPython 3.14 依赖和 Wheel 哈希")
    parser.add_argument("--verify-env", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not sys.flags.isolated:
        parser.error("请使用 python -I -B setup_workbench.py")
    if sys.version_info < (3, 11):
        parser.error("请使用 64 位 Python 3.11 或更高版本")
    if os.name == "nt" and not args.verify_env:
        sys.path.insert(0, str(ROOT))
        from start import check_windows_installation
        check_windows_installation()
    if args.locked and (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 14)
                        or sysconfig.get_platform() != "win-amd64" or sysconfig.get_config_var("Py_GIL_DISABLED")):
        parser.error("--locked 仅适用于标准 Windows x64 CPython 3.14。其他环境请省略此选项。")
    if args.verify_env:
        if sys.prefix == sys.base_prefix or Path(sys.prefix).resolve() != ENV:
            parser.error("无效的工作台虚拟环境。请在新的解压目录安装。")
        return
    if args.wheel_dir:
        if not args.wheel_dir.is_dir():
            parser.error("Wheel 目录不存在")
        if args.with_aup:
            parser.error("离线安装请勿同时使用 --with-aup，浏览器可稍后单独安装")
    if ENV.resolve() != ENV or ENV.is_symlink() or getattr(ENV, "is_junction", lambda: False)():
        parser.error("请使用本目录自己的 .venv，不能指向其他位置")
    if not ENV.exists():
        print("正在创建 .venv，原有 Python 环境不受影响。", flush=True)
        venv.EnvBuilder(with_pip=True, symlinks=False).create(ENV)
    elif not (ENV / "pyvenv.cfg").is_file() or not PYTHON.is_file():
        parser.error("现有 .venv 不完整。请在新目录重新解压并安装，保留原有文件。")

    def run(*command):
        subprocess.run([str(PYTHON), "-I", "-B", "-X", "utf8", *command], cwd=ROOT, check=True)

    run("setup_workbench.py", "--verify-env", *(["--locked"] if args.locked else []))
    pip = ["-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir"]
    source = (["--no-index", "--find-links", str(args.wheel_dir.resolve())] if args.wheel_dir
              else ["--index-url", "https://pypi.org/simple"])
    print("从本机 Wheel 目录安装。" if args.wheel_dir else "从 PyPI 安装工作台和 Python 测试依赖。", flush=True)
    spec = ["--require-hashes", "-r", "requirements-windows-cp314.lock"] if args.locked else ["-r", "requirements.txt"]
    run(*pip, "install", "--only-binary=:all:", *source, *spec)
    run(*pip, "check")
    if args.with_aup:
        run("-m", "playwright", "install", "chromium")
    run("start.py", "--check")
    launcher = r".\.venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    print(f"安装完成。启动命令 {launcher} -I -B start.py", flush=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"安装或自检失败（退出码 {exc.returncode}）。请核对上面的错误和 README.md。") from None
    except OSError as exc:
        raise SystemExit(f"无法准备本地环境。请检查目录权限、磁盘空间和 Python 的 venv 组件。{exc}") from None
