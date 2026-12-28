"""Single-user loopback launcher. Only the interactive console may enroll a viewer."""
import getpass
import hashlib
import re
import secrets
import socket
import sys
import threading
import time
import warnings

from . import cloud_accounts as accounts, cloud_runtime as runtime, config
from .usage_history import Grant, require_grant, reply


class ConsoleAccess:
    def __init__(self):
        self.lock = threading.RLock()
        self.used = set()
        self.generation = 0
        self.retry_at = self.failures = 0
        self.current = None

    def revoke(self):
        with self.lock:
            self.current = None
            self.generation += 1

    def discard(self, grant):
        with self.lock:
            if self.current is grant:
                self.revoke()

    def issue(self, key, selected, code, personal_secret, *, enrollment=None):
        with self.lock:
            self.revoke()
            if (config.SERVER_MODE or not re.fullmatch("[0-9a-f]{32}", code)
                    or code in self.used or not personal_secret):
                raise PermissionError
            def active():
                if self.current is not grant:
                    return False
                if enrollment is not None:
                    from . import view_password
                    try:
                        if view_password.read_record() != enrollment:
                            return False
                        view_password.valid(enrollment)
                    except Exception:
                        with self.lock:
                            if self.current is grant and view_password.read_record() == enrollment:
                                view_password.disable(self)
                        return False
                return self.current is grant
            grant = Grant(key, selected, runtime.revision(), accounts._proof(personal_secret),
                          time.monotonic() + 300, active)
            self.current = grant
            try:
                require_grant(grant)
            except Exception:
                self.revoke()
                raise
            self.used.add(code)
            self.code = code

    def resolve(self, request, revoke=False):
        values = request.headers.getlist("x-usage-session")
        if not values:
            return None
        if len(values) != 1 or not re.fullmatch("[0-9a-f]{64}", values[0]):
            raise PermissionError
        digest = hashlib.sha256(values[0].encode("ascii")).hexdigest()[:32]
        with self.lock:
            grant = self.current
            if grant is None or not secrets.compare_digest(digest, self.code):
                return None
            try:
                require_grant(grant)
            except Exception:
                self.revoke()
                raise PermissionError from None
            if revoke:
                self.revoke()
            return grant


def console_for(request):
    console = getattr(request.app.state, "personal_view", None)
    if console is None:
        return None
    origin = request.headers.get("origin")
    if (config.SERVER_MODE or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (origin is not None and origin != f"{request.url.scheme}://{request.headers.get('host')}")):
        raise PermissionError
    return console


def pairing(request, local):
    try:
        if not local or request.query_params:
            raise PermissionError
        console = console_for(request)
        if request.method == "GET":
            data = {"enabled": console is not None}
            if console is not None:
                from .view_password import read_record
                try:
                    record = read_record()
                    if record:
                        data["enrollment"] = record["salt"]
                except Exception:
                    pass  # Damaged local registration never enables web unlock.
            return reply(data)
        if console is None or not console.resolve(request, revoke=True):
            raise PermissionError
        return reply({"revoked": True})
    except Exception:
        return reply({"detail": "本次配对不可用。"}, 403)


def authorize(console, *, setup=False):
    console.revoke()
    choices = [(key, p) for key, p in accounts.profiles().items()
               if accounts.ADAPTERS[p["platform"]].usage_reader
               and not accounts.ADAPTERS[p["platform"]].simulated]
    if not choices:
        print("没有支持本人用量的档案。请先在云端模型管理创建档案。")
        return
    for i, (_, p) in enumerate(choices, 1):
        print(i, p["name"], p["platform"], p["tenant"], p["alias"])
    index = int(input("选择本人档案序号 > "))
    if not 1 <= index <= len(choices):
        raise ValueError
    key, selected = choices[index - 1]
    if setup:
        from .view_password import enroll
        if input("仅限专用电脑。确认以此本人凭据替换本机查看绑定，输入 YES > ") != "YES":
            return
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            personal = getpass.getpass("本人平台凭据（不回显，仅本次核验）> ")
            password = getpass.getpass("设置独立查看口令（15 至 128 字符，不可复用密钥）> ")
            if password != getpass.getpass("再次输入查看口令 > "):
                raise PermissionError
            enroll(console, key, selected, personal, password)
        print("已设置。刷新历史用量页，用查看口令解锁。尚未查询平台。")
        return
    code = input("仅从刚才启动的本机网页复制自己的配对码，切勿使用他人提供的码 > ").strip()
    if input("确认是本人专用凭据、本人标签页且只读本人近期用量，输入 YES > ") != "YES":
        return
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        console.issue(key, selected, code, getpass.getpass("在本机重新输入该档案的个人凭据（不回显）> "))
    print("已授权 5 分钟，请在原标签页检查授权。还未查询平台。")


def main():
    if config.SERVER_MODE or not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("仅限专用本机交互终端。")
    import uvicorn
    from .app import app
    console = ConsoleAccess()
    app.state.personal_view = console
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", config.DEFAULT_PORT))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                proxy_headers=False, access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started and thread.is_alive():
                time.sleep(.05)
            if not server.started:
                raise SystemExit("网站未成功启动。")
            print(f"仅限单人可信电脑，不得共享或转发。打开 http://127.0.0.1:{port}/#/usage")
            while thread.is_alive():
                action = input("s 设置网页口令 / x 删除绑定 / p 临时配对 / r 撤销 / q 退出 > ").strip()
                if action == "q":
                    break
                if action == "r":
                    console.revoke()
                    print("已撤销。")
                if action == "x":
                    from .view_password import disable
                    disable(console)
                    print("本机查看绑定已删除，当前授权已撤销。")
                if action in ("p", "s"):
                    try:
                        authorize(console, setup=action == "s")
                    except (EOFError, KeyboardInterrupt):
                        raise
                    except Exception:
                        console.revoke()
                        print("操作未完成，请核对本人档案、凭据和口令或配对码。")
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            console.revoke()
            server.should_exit = True
            thread.join(timeout=5)
            del app.state.personal_view


if __name__ == "__main__":
    main()
