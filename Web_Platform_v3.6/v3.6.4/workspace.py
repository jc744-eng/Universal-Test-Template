"""Dedicated workspace website entry. Use the built workspace.pyz with python -I."""
import argparse
import getpass
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
import time
import zipfile
from backend.workspace_site import Session, Demo, serve, require


def assets(read):
    html = read("workspace.html")
    require(html.count(b'data-workspace="guide"') == 1)
    result = {"workspace.html":(html.replace(b'data-workspace="guide"',b'data-workspace="attached"'),
                                "text/html; charset=utf-8")}
    for ref in re.findall(rb'"\./(assets/[\w.-]+\.(?:css|js))"',html):
        name = ref.decode()
        result[name] = (read(name),"text/javascript" if name.endswith(".js") else "text/css")
    return result


def main():
    parser=argparse.ArgumentParser(description="One attended generation on the workspace loopback only.")
    parser.add_argument("mode",choices=["demo","gpu"])
    parser.add_argument("--port",type=int,default=0)
    parser.add_argument("--origin",default="",help="Trusted external HTTPS origin, no path")
    parser.add_argument("--prefix",default="/",help="Approved, session-specific URL path with trailing slash")
    parser.add_argument("--strip-prefix",action="store_true")
    parser.add_argument("--seconds",type=int,default=300)
    parser.add_argument("--manifest",type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--device")
    parser.add_argument("--dtype",choices=["bfloat16","float16"])
    parser.add_argument("--allow-download",action="store_true")
    parser.add_argument("--grant",help="Fresh 16-32 hex authorization ID for this single attended session")
    args=parser.parse_args()
    require(30<=args.seconds<=600 and (args.port==0 or 1024<=args.port<=65535))
    require(not args.origin or args.port)
    require(re.fullmatch(r"/(?:[A-Za-z0-9_~-]+/)*",args.prefix))
    require(not args.origin or re.fullmatch(r"https://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?",args.origin))
    with zipfile.ZipFile(sys.argv[0]) as z:
        pages=assets(z.read)
    demo=args.mode=="demo"
    if demo:
        require(not args.allow_download and not args.grant and not args.manifest and not args.origin)
        # Synthetic CLI demo only. No model keys or cloud account.
        password=secrets.token_hex(10)
        print("模拟演示 · 临时本机口令",password,flush=True)
    else:
        require(sys.platform=="linux" and sys.stdin.isatty() and sys.flags.isolated)
        require(args.device and args.dtype and args.sha256 and args.manifest and args.grant
                and re.fullmatch("[0-9a-f]{16,32}",args.grant))
        require(not args.manifest.is_symlink() and args.manifest.is_file() and args.manifest.stat().st_size<32768)
        raw=args.manifest.read_bytes()
        print("只在已授权、可信且已运行的独占工作区使用。服务器费用另计。请为本页面单独设置口令。")
        password=getpass.getpass("专用口令，至少 16 位 ASCII，禁止使用账号密码或 Token > ")
        require(password.isascii() and password.isprintable() and len(password.strip())>=16)
        require(input("确认预算、剩余时间、停止责任、固定修订和一次加载及生成权限，输入本次授权编号 > ")==args.grant)
        os.umask(0o077)
        with (Path.home()/(".utt_ws_"+args.grant)).open("x") as marker:
            marker.write(args.sha256)
        signal.alarm(args.seconds)
    deadline=time.monotonic()+args.seconds
    with tempfile.TemporaryDirectory(prefix="utt-ws-") as temp:
        if demo:
            model=Demo()
        else:
            from backend.workspace_model import GPU
            model=GPU(Path(temp),raw,args.sha256,args.device,args.dtype,args.allow_download)
        session=Session(model,password,deadline)
        require(session.active())
        with serve(session,pages,args.port,args.origin,args.prefix,args.strip_prefix) as url:
            print("仅工作区验证页，按 Ctrl+C 退出。退出程序不会停止云端计费。",flush=True)
            print(url if not args.origin else "请使用站点已授权的转发地址",flush=True)
            try:
                while session.active():
                    time.sleep(.25)
            except KeyboardInterrupt:
                pass
            finally:
                print("本次计数",session.snapshot()["counts"],"请立即核对官网停机状态。",flush=True)


if __name__=="__main__":
    try:
        main()
    except (Exception,KeyboardInterrupt) as error:
        print("已停止，未自动重试。请检查配置、依赖、缓存、授权编号或剩余时间并核实停机。",type(error).__name__)
        raise SystemExit(1)
