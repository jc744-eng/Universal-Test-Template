"""Interactive entry that reuses only a desktop server for this installation."""
import http.client
import json
from pathlib import Path
import sys
import threading
import time
import webbrowser

if not sys.flags.isolated:
    raise SystemExit("请运行 python -I -B desktop.py")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import start


def listener(port, identity):
    """Return one of free, matching and occupied. Never redirect the user to another copy."""
    # A refused loopback connection can take several seconds on Windows. Test
    # whether this exact address can be bound before contacting another server.
    if start.available_loopback_port(port) is not None:
        return "free"
    return "matching" if matches(port, identity) else "occupied"


def matches(port, identity):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/api/v4/ready")
        response = conn.getresponse()
        if (response.status == 200 and response.getheader("X-UTT-Installation") == identity
                and json.loads(response.read(200)) == {"app": "utt-desktop", "version": "4.0"}):
            return True
    except (ValueError, OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return False


def open_page(port):
    url = f"http://127.0.0.1:{port}/#/overview"
    if not webbrowser.open(url):
        print(f"请在浏览器打开 {url}", flush=True)


def open_when_ready(port, identity):
    for _ in range(120):
        if matches(port, identity):
            open_page(port)
            return
        time.sleep(.25)
    print("工作台尚未就绪，请查看控制台信息。", flush=True)


def main(*, reservation=None):
    args = start.arguments()
    if args.check:
        start.main(args)
        return
    identity = start.installation_id()
    state = listener(args.port, identity) if reservation is None else "reserved"
    if state == "occupied":
        raise SystemExit(start.port_conflict(args.port, "desktop.py"))
    if state == "matching":
        if args.browser_port or args.aup_site or args.managed_policy:
            raise SystemExit("当前工作台已在运行。请先核实任务与云端状态，新启动参数需要重启才能生效。")
        open_page(args.port)
        return
    threading.Thread(target=open_when_ready, args=(args.port, identity), daemon=True).start()
    start.main(args, reservation=reservation)


if __name__ == "__main__":
    main()
