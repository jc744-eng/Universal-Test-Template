"""One visible dedicated browser for the owner's AUP account. No cookie or credential API."""
import hashlib
import json
import queue
import re
import secrets
import shutil
import stat
import threading
import time
from urllib.parse import urlsplit

from . import aup_readonly as ro, model_inventory
from .deploy_spec import need, Denied
from .attended_progress import Operation

BOOK = "UTT-Deploy.ipynb"
_lock = threading.Lock()
_current = None


def origin(site):
    need(type(site) is str and len(site) <= 260 and
         re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?", site), "请输入本人可信的 HTTPS 站点根地址")
    parsed = urlsplit(site)
    try:
        port = parsed.port
    except ValueError:
        raise Denied("站点端口无效") from None
    need(parsed.hostname and port != 0 and parsed.path in ("","/"), "站点无效")
    return "https://" + parsed.hostname.lower() + (f":{port}" if port not in (None, 443) else "")


def at_site(url, site):
    return url.startswith(site + "/")


def lab_url(url, site):
    return at_site(url,site) and re.fullmatch(r"/user/[^/]+/(?:[^/]+/)?lab(?:/.*)?",urlsplit(url).path)


def progress(text, job):
    """Only project non-sensitive tagged messages. Model text is never a command."""
    events = []
    for line in text.splitlines():
        if not line.startswith("UTT6 "+job+" "):
            continue
        value = line.split(" ",2)[2]
        if value in {"preparing","running","failed","completed","cancelled","rejected","loading","downloading"}:
            events.append(dict(state=value))
        elif re.fullmatch(r"ready [0-9a-f]{40} [A-Za-z0-9_.+-]{1,96}(?: [0-9]{1,16}){4}",value):
            _,commit,license_id,size,total,free,required = value.split()
            events.append(dict(state="ready",commit=commit,license=license_id,size=int(size),
                               total=int(total),free=int(free),required=int(required)))
        elif re.fullmatch(r"row [123](?: [0-9]{1,9}){4}",value):
            events.append(dict(state="row",numbers=list(map(int,value.split()[1:]))))
    states = [e for e in events if e["state"]!="row"]
    result = dict(states[-1]) if states else dict(state="sent")
    if result["state"]=="completed":
        rows = [e["numbers"] for e in events if e["state"]=="row"]
        need([r[0] for r in rows]==[1,2,3] and all(0<=p<=t and t>0 and 0<=c<=n for _,p,t,c,n in rows),
             "结果不完整，请查看工作区原记录，禁止重复运行")
        result["rows"]=rows
    return result


class Window:
    def __init__(self, site):
        self.site = site
        from .managed import Managed
        self.managed=Managed(self)
        self.parts = {}
        self.catalog = None
        self.job = None
        self.sent = False
        self.confirmed = False
        self.folder = None
        self.target = None
        self.last = None
        self.infer_session = None
        self.boot_state = None
        self.interactive_quote = None
        self.operation = Operation()
        self.delete_selection = None
        self.legacy_versions = {}

    def observe(self, response):
        # Only observe the two successful directory responses requested by the official UI.
        if self.sent or self.managed.attempt:
            return
        resp_path = urlsplit(response.url).path if at_site(response.url, self.site) else ""
        if resp_path not in ("/hub/api/resources", "/hub/api/accelerators"):
            return
        name=resp_path.rsplit("/",1)[-1]
        try:
            page=response.frame.page
            if getattr(page,"_utt_quota_only",False) is True:
                return
            if not at_site(page.url,self.site) or not urlsplit(page.url).path.startswith("/hub/"):
                return
            if name in self.parts:
                self.parts.clear()
            if self.catalog is not None and urlsplit(page.url).path != urlsplit(self.catalog[3]).path:
                self.catalog=None
            ro.check(response.request.method=="GET" and response.status==200)
            ro.check((response.header_value("content-type") or "").split(";")[0].lower()=="application/json")
            length=response.header_value("content-length")
            ro.check(length is None or 0<int(length)<=ro.LIMIT)
            data=ro.decode(response.body())
            # Keep the minimum projection between the paired responses, never retain environment or node configuration.
            flags={"success","ok","enabled","allowed","selectable","authorized","accessible","canUse","canSpawn",
                   "available","disabled","hidden","restricted","denied"}
            def take(obj,names=()):
                return {k:v for k,v in obj.items() if k in flags or k in names}
            if name=="accelerators":
                acc_map = data.get("accelerators") if isinstance(data.get("accelerators"), dict) else {}
                data=dict(**take(data),accelerators={k:take(v,{"description","displayName","name"}) for k,v in acc_map.items() if isinstance(v, dict)})
            else:
                rows=[]
                for item in (data.get("resources") if isinstance(data.get("resources"), list) else []):
                    if not isinstance(item, dict):
                        continue
                    req = item.get("requirements") if isinstance(item.get("requirements"), dict) else {}
                    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                    rows.append(dict(**take(item),key=item.get("key"),displayName=model_inventory.resource_title(item),
                                     metadata=take(meta,{"accelerator","acceleratorKeys","resourceType","launchMode"}),
                                     requirements=take(req,{k for k in req if k in ("gpu","cpu","memory") or k.endswith("/gpu")})))
                data=dict(**take(data),acceleratorKeys=data["acceleratorKeys"],resources=rows)
            self.parts[name]=(data,page,time.monotonic(),page.url)
            if len(self.parts)==2:
                a,b=self.parts["resources"],self.parts["accelerators"]
                ro.check(a[1] is b[1] and abs(a[2]-b[2])<30 and urlsplit(a[3]).path==urlsplit(b[3]).path)
                self.catalog=(model_inventory.project(a[0],b[0],with_cards=True,include_cpu=True),page,min(a[2],b[2]),page.url)
                self.parts.clear()
        except Exception:
            self.parts.clear()
            # Keep an existing valid same-path catalog intact when a background reload hits 304/403.

    def clear_inventory(self):
        self.catalog = None
        self.parts.clear()
        self.interactive_quote = None
        self.managed.offer = None

    def inventory_snapshot(self):
        # Status requests run outside the browser thread. Only read the immutable
        # catalog reference here. Never access a Playwright page or renew the TTL.
        cat = self.catalog
        if cat is None:
            return None
        left = int(300 - (time.monotonic() - cat[2]))
        return dict(cat[0], ttl=left) if left > 0 else None

    def inventory(self):
        snapshot = self.inventory_snapshot()
        if snapshot is not None:
            _, page, _, url = self.catalog
            if (not page.is_closed() and at_site(page.url, self.site)
                    and urlsplit(page.url).path == urlsplit(url).path):
                return snapshot
        self.clear_inventory()
        raise Denied("算力目录不可用或已过期，请在 AUP 云端点击「同步余额与算力」，再重新选择规格和查价。")

    def target_page(self):
        pages=[p for p in self.context.pages if lab_url(p.url,self.site)]
        need(len(pages)==1,"请在专用窗口中打开且仅保留一个本人 JupyterLab 页面")
        return pages[0]

    def destination(self):
        page=self.target_page()
        # Use the folder actually selected in the JupyterLab browser. Never enumerate user files.
        crumbs=page.locator(".jp-BreadCrumbs:visible [data-path]")
        need(crumbs.count()>1 and page.locator(".jp-DirListing:visible").count()==1,
             "请在 JupyterLab 左侧打开新建的空文件夹")
        path=crumbs.last.get_attribute("data-path")
        need(path and path.rsplit("/",1)[-1]==self.folder and
             page.locator(".jp-DirListing:visible .jp-DirListing-item").count()==0,
             "请打开指定的本场空目录，检查有无同名文件")
        need(page.get_by_role("button",name="Upload Files",exact=True).count()==1,
             "未识别 JupyterLab 上传控件，请使用英文界面")
        return page, path

    def send(self, settings):
        from .deploy_export import build
        need(not self.sent and settings.get("origin")=="" and "project" in settings, "只可发送一次本人项目")
        if self.managed.attempt:
            self.managed.verify_send(settings)
        page,path=self.destination()
        self.job=secrets.token_hex(16)
        book=build(settings, job=self.job)
        content=json.dumps(book, ensure_ascii=False).encode()
        self.target=page
        self.destination_path=path
        self.base=urlsplit(page.url).path.split("/lab/")[0].removesuffix("/lab")
        self.sent=True
        self.catalog=None
        self.parts.clear()
        try:
            with page.expect_file_chooser(timeout=6000) as event:
                page.get_by_role("button",name="Upload Files",exact=True).click(timeout=4000)
            same,check_path=self.destination()
            need(same is page and check_path==path and event.value.page is page and event.value.element.owner_frame() is page.main_frame, "上传位置变更")
            event.value.set_files(dict(name=BOOK, mimeType="application/x-ipynb+json",buffer=content),timeout=8000)
            # No overwrite confirmation, no execution of a pre-existing kernel or file.
            entry=page.locator(".jp-DirListing:visible").get_by_text(BOOK,exact=True)
            entry.wait_for(timeout=20000)
            need(lab_url(page.url,self.site) and
                 page.locator(".jp-BreadCrumbs:visible [data-path]").last.get_attribute("data-path")==path)
            entry.dblclick(timeout=4000)
        except Exception:
            raise Denied("发送结果未确认，请检查本场文件夹，勿覆盖、重发或重复运行") from None
        return dict(state="sent",digest=hashlib.sha256(content).hexdigest())

    def output(self):
        need(self.sent and self.target is self.target_page(),"请回到发送时的工作区")
        page=self.target
        path=urlsplit(page.url).path
        need(path.split("/lab/")[0]==self.base and path.endswith("/"+self.folder+"/"+BOOK),
             "请在 JupyterLab 打开本场文件并保持标签页选中")
        panel=page.locator(".jp-Notebook:visible")
        need(panel.count()==1, "请打开本场 Jupyter 文件")
        lines=panel.locator(".jp-OutputArea-output").all_inner_texts()
        return panel,progress("\n".join(lines)[-32768:],self.job)

    def handle(self, action, body):
        if action in {"history","usage_history","points","compare","meter","checkout","recheck","declare"}:
            from .point_ledger import handle
            return handle(self,action,body)
        if action in {"quote","start","monitor","cancel","reconcile"}:
            return self.managed.command(action,body)
        if action=="session_cache":
            from .attended_session import call_cache
            return call_cache(self,body)
        if action=="session_memory":
            from .attended_session import call_memory
            return call_memory(self)
        if action=="session_models":
            from .attended_session import call_models
            return call_models(self)
        if action=="session_delete_model":
            from .attended_session import call_models
            return call_models(self, body)
        if action in {"session_discover","session_boot","session_boot_status","session_stop",
                      "session_prepare","session_load","session_status","session_unload","session_infer"}:
            from . import attended_session as _as
            if action=="session_discover":
                return _as.call_discover(self)
            if action=="session_boot":
                return _as.call_boot(self, body)
            if action=="session_boot_status":
                return _as.call_boot_status(self)
            if action=="session_stop":
                return _as.call_stop(self, row_id=body.get("id"))
            if action=="session_prepare":
                return _as.call_remote_prepare(self, body["choice"])
            if action=="session_load":
                if "keep_cache" in body:
                    need(type(body["keep_cache"]) is bool)
                    return _as.call_remote_load(self,body["commit"],body["digest"],body["keep_cache"])
                return _as.call_remote_load(self, body["commit"], body["digest"])
            if action=="session_status":
                return _as.public_session_snapshot(self.infer_session)
            if action=="session_unload":
                return _as.call_remote_unload(self)
            if action=="session_infer":
                return _as.call_remote_infer(
                    self, body["prompt"],
                    max_tokens=body.get("max_tokens", 2048),
                    temperature=body.get("temperature", 0.0),
                    timeout_seconds=body.get("timeout", 450),
                )
        if self.managed.attempt and action=="run":
            self.managed.check_lab()
            self.managed.bind()
            need(self.managed.active and self.managed.state=="working" and not self.managed.cancel and
                 self.managed.end-time.monotonic()>self.managed.settings["choice"]["seconds"],
                 "本场时间不足或已开始停机，禁止启动实验")
        if action=="inventory":
            return self.inventory()
        if action=="send":
            return self.send(body["settings"])
        if action=="status":
            return self.output()[1]
        if action=="run":
            panel,state=self.output()
            need(not self.confirmed and state["state"]=="ready" and state==body["preview"],
                 "工作区预检未完成或已变化，禁止重发")
            box=panel.locator(".jp-Stdin:visible")
            need(box.count()==1 and "RUN3" in box.inner_text(timeout=2000), "请等待本场预检确认提示")
            control=box.locator("input:visible")
            need(control.count()==1 and not control.input_value(timeout=2000),"请核实工作区输入框")
            self.confirmed=True
            control.fill("RUN3",timeout=3000)
            control.press("Enter",timeout=3000)
            return dict(state="submitted")
        raise Denied("未知操作")


def has_pending():
    from .managed import marker
    return marker().exists()


def _default_launch(pw):
    return pw.chromium.launch(headless=False, args=["--disable-background-networking", "--window-size=1480,960"])


launch = _default_launch


def _checked_profile(path):
    from . import config
    data = config.DATA_DIR
    root = data / "aup-browser-profiles"
    reason = "专用窗口目录异常，禁止使用链接、目录联接或越界路径"
    need(path.parent == root and re.fullmatch(r"[0-9a-f]{24}", path.name), reason)
    try:
        for item in (data, root, path):
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            need(stat.S_ISDIR(info.st_mode) and not item.is_symlink()
                 and not getattr(item, "is_junction", lambda: False)()
                 and not getattr(info, "st_file_attributes", 0) & 0x400, reason)
        expected = data.resolve() / root.name
        need(expected == root and root.resolve() == expected
             and path.resolve() == expected / path.name, reason)
    except (OSError, RuntimeError):
        raise Denied(reason) from None
    return path


def profile_dir(site):
    """Only the canonical site's direct child of the managed profile root."""
    from . import config, portal
    digest = portal.fingerprint(origin(site))[:24]
    return _checked_profile(config.DATA_DIR / "aup-browser-profiles" / digest)


def has_saved_profile(site):
    try:
        p = profile_dir(site)
        return p.is_dir() and any(p.iterdir())
    except Exception:
        return False


def clear_saved_profile(site):
    p = profile_dir(site)
    if p.exists():
        shutil.rmtree(_checked_profile(p), ignore_errors=False)
    return dict(cleared=True, profile_saved=False)


def launch_persistent(pw, user_data_dir, *, background=False):
    _checked_profile(user_data_dir).mkdir(parents=True, exist_ok=True)
    _checked_profile(user_data_dir)
    return pw.chromium.launch_persistent_context(
        str(user_data_dir),
        headless=background,
        args=["--disable-background-networking", "--window-size=1480,960"],
        viewport={"width": 1440, "height": 900},
        accept_downloads=False,
        service_workers="block",
    )


def login_state(page, site):
    """Observe only the portal's navigation and visible controls, never form values."""
    url = page.url
    if not at_site(url, site):
        return "unknown"
    path = urlsplit(url).path.rstrip("/")
    if path in ("/hub/login", "/login", "/signin", "/hub/signin"):
        return "signed_out"
    if path not in ("/hub/home", "/hub/spawn", "/hub"):
        return "unknown"
    if page.locator('form input[type="password"]:visible').count():
        return "signed_out"
    for role in ("button", "link"):
        if page.get_by_role(role, name="Logout", exact=True).first.is_visible():
            return "signed_in"
    return "unknown"


def login_entry(page, site):
    """Return a local portal entry path only when sign-in is required."""
    try:
        response = page.goto(site + "/hub/home", wait_until="domcontentloaded", timeout=15000)
        if response and response.status == 401 and at_site(page.url, site):
            return "/hub/login?next=/hub/home"
        if not response or not response.ok:
            raise Denied("AUP 站点响应异常，请检查站点地址或稍后重试。")
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            state = login_state(page, site)
            if state == "signed_in":
                return None
            if state == "signed_out":
                return "/hub/home"
            page.wait_for_timeout(200)
    except Denied:
        raise
    except Exception:
        raise Denied("无法连接 AUP 站点，请检查网络和站点地址后重试。") from None
    raise Denied("未能识别 AUP 的登录页面或登录状态，请核对站点后重试。")


class Session:
    def __init__(self, site, *, persist=False, channel="login"):
        self.channel=channel
        self.key=secrets.token_hex(24)
        self.persist=bool(persist)
        self.window=Window(site)
        self.window.folder="utt-"+secrets.token_hex(5)
        self.commands=queue.Queue(maxsize=1)
        self.closed=threading.Event()
        self.start_error=None
        self.worker=threading.Thread(target=self.guarded,daemon=True)

    def _attach(self, context, persistent):
        context.set_default_timeout(5000)
        self.window.context = context
        context.on("response", self.window.observe)
        return context.pages[0] if persistent and context.pages else context.new_page()

    def loop(self):
        try:
            from playwright.sync_api import Error as BrowserError, sync_playwright
        except ImportError:
            self.start_error = "工作台缺少 Playwright。请在安装目录运行 python -I -B setup_workbench.py --with-aup 后重新启动。"
            self.closed.set()
            return
        try:
            with sync_playwright() as pw:
                browser = None
                context = None
                use_persistent = self.persist and (launch is _default_launch)
                if self.channel=="browser":
                    from .browser_link import BackgroundTabs
                    context=BackgroundTabs(pw,self.window.site)
                    browser=context.browser
                elif use_persistent:
                    if self.channel in ("background", "auto"):
                        context=launch_persistent(pw,profile_dir(self.window.site),background=True)
                    else:
                        context = launch_persistent(pw, profile_dir(self.window.site))
                    browser = context.browser
                else:
                    browser = launch(pw)
                try:
                    if context is None:
                        context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=False, service_workers="block")
                    page = self._attach(context, use_persistent)
                    if self.channel == "auto":
                        # Reuse the same dedicated profile, releasing its lock before showing login.
                        entry = login_entry(page, self.window.site)
                        if entry:
                            context.close()
                            context = launch_persistent(pw, profile_dir(self.window.site))
                            browser = context.browser
                            page = self._attach(context, True)
                            page.goto(self.window.site + entry, wait_until="commit", timeout=15000)
                            self.channel = "login"
                        else:
                            self.channel = "background"
                    else:
                        page.goto(self.window.site+"/hub/home",wait_until="commit",timeout=15000)
                    deadline=time.monotonic()+1800
                    while (browser is None or browser.is_connected()) and context.pages and (self.window.managed.active or (self.window.boot_state or {}).get("active") or time.monotonic()<deadline):
                        self.window.managed.tick()
                        if not context.pages:
                            break
                        context.pages[0].wait_for_timeout(120)
                        if any(time.monotonic()-entry[2] > 30 for entry in self.window.parts.values()):
                            self.window.parts.clear()
                        try:
                            action,body,reply=self.commands.get_nowait()
                        except queue.Empty:
                            continue
                        if action=="close" and (self.window.managed.active or (self.window.boot_state or {}).get("active")):
                            self.window.operation.finish(False)
                            reply.put(Denied("请等待本场停机核实"))
                            continue
                        if action=="close":
                            if self.window.infer_session is not None:
                                try:
                                    from . import attended_session as _as
                                    _as.call_remote_unload(self.window)
                                except Exception:
                                    pass
                            self.window.operation.finish(True)
                            reply.put(dict(closed=True))
                            return
                        if action != "login_state":
                            deadline=time.monotonic()+1800
                        try:
                            if action == "open":
                                value = dict(key=self.key,folder=self.window.folder,site=self.window.site,
                                             pending=has_pending(),persist=self.persist,channel=self.channel)
                            elif action == "login_state":
                                need(self.channel == "login" and self.persist, "当前没有等待登录的专用窗口")
                                value = dict(signed_in=any(login_state(p, self.window.site) == "signed_in"
                                                           for p in context.pages if not p.is_closed()))
                            else:
                                value = self.window.handle(action,body)
                        except Denied as error:
                            value=error
                        except Exception as exc:
                            import sys, traceback
                            frames = [
                                f"{f.filename.rsplit('/',1)[-1].rsplit(chr(92),1)[-1]}:{f.lineno}({f.name})"
                                for f in traceback.extract_tb(exc.__traceback__)
                                if "backend" in f.filename
                            ]
                            print(f"[attended:{action}] {type(exc).__name__} @ {' -> '.join(frames[-3:])}", file=sys.stderr, flush=True)
                            value=Denied("窗口状态未确认，请核对本人工作区，勿重复操作")
                        self.window.operation.finish(not isinstance(value, Denied))
                        reply.put(value)
                        del body,reply,value
                finally:
                    if use_persistent or self.channel=="browser":
                        if context is not None:
                            context.close()
                    elif browser is not None:
                        browser.close()
        except Denied as exc:
            self.start_error = str(exc)
        except BrowserError as exc:
            # Browser diagnostics may contain private paths or URLs. Only report
            # an actionable cause for a missing executable in a dedicated session.
            if self.channel != "browser" and "executable doesn't exist" in str(exc).lower():
                self.start_error = (
                    "缺少与当前 Playwright 版本匹配的 Chromium。请在工作台虚拟环境运行 "
                    "python -m playwright install chromium，完成后重新连接 AUP。"
                )
            else:
                raise
        finally:
            self.closed.set()

    def guarded(self):
        try:
            self.loop()
        except Exception:
            # Browser diagnostics can contain account URLs.
            self.closed.set()
        finally:
            self.window.operation.finish(False)

    def call(self, action, body, *, timeout=48):
        # Only the worker releases the operation. An HTTP timeout/refresh does not stop the GPU.
        self.window.operation.begin(action)
        try:
            reply=queue.Queue()
            self.commands.put_nowait((action,body,reply))
            if action=="open":
                self.worker.start()
        except Exception:
            self.window.operation.finish(False)
            raise
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            try:
                result=reply.get(timeout=0.2)
            except queue.Empty:
                need(not self.closed.is_set(),self.start_error or "专用窗口已关闭或未启动，请检查 Playwright 和 Chromium 安装")
                continue
            if isinstance(result,Denied):
                raise result
            return result
        phase=self.window.operation.snapshot()
        raise Denied(f"{phase.get('title', '云端操作')}尚未确认结果，请查看当前进度，切勿重发")


_test_session_override = None


def set_test_session(snapshot, infer_fn=None):
    """Offline test hook only: inject a simulated attended GPU session and inference callback."""
    global _test_session_override
    if snapshot is None:
        _test_session_override = None
    else:
        _test_session_override = (dict(snapshot), infer_fn)


def active_inference_session():
    """Read-only snapshot of the current ready/prepared attended AUP GPU inference session."""
    from . import attended_session as _as
    if _test_session_override is not None:
        return _as.public_session_snapshot(_test_session_override[0])
    with _lock:
        cur = _current
    if cur is None or cur.closed.is_set():
        return {"active": False, "ready": False, "state": "none"}
    sess = cur.window.infer_session
    if not isinstance(sess, dict):
        return {"active": False, "ready": False, "state": "none", "window_open": True, "site": cur.window.site}
    snap = _as.public_session_snapshot(sess)
    boot = _as.boot_snapshot(cur.window)
    if boot.get("id") and not snap.get("session_id"):
        snap["session_id"] = boot["id"]
    if boot.get("card") and not snap.get("boot_card"):
        snap["boot_card"] = boot["card"]
    if boot.get("minutes") and not snap.get("boot_minutes"):
        snap["boot_minutes"] = boot["minutes"]
    if boot.get("started_at") and not snap.get("boot_started_at"):
        snap["boot_started_at"] = boot["started_at"]
    snap["window_open"] = True
    return snap


def infer_active_session(prompt, *, max_tokens=2048, temperature=0.0, timeout=450):
    """Dispatch one single-GPU inference request to the already-loaded attended AUP session."""
    if _test_session_override is not None:
        snap, fn = _test_session_override
        need(bool(snap.get("ready")) and callable(fn), "AUP 云端推理会话未就绪")
        return fn(prompt, max_tokens=int(max_tokens or 2048), temperature=float(temperature or 0.0))
    with _lock:
        cur = _current
    need(cur is not None and not cur.closed.is_set(), "AUP 专用窗口未连接或已关闭，请先在「云端模型管理」连接并加载模型")
    wait = max(90, min(int(timeout or 450) + 45, 960))
    return cur.call(
        "session_infer",
        {"prompt": str(prompt or ""), "max_tokens": int(max_tokens or 2048),
         "temperature": float(temperature or 0.0), "timeout": int(timeout or 450)},
        timeout=wait,
    )


def settled_session_row(row_id):
    """Look up the exact local observation for the connected account, ignoring browser totals."""
    from . import point_ledger
    need(isinstance(row_id, str) and re.fullmatch("[0-9a-f]{24}", row_id), "场次编号无效")
    with _lock:
        cur = _current
        need(cur is not None and not cur.closed.is_set(), "请连接本人的 AUP 账号并刷新账本")
        owner = getattr(cur.window, "points_owner", None)
        need(owner is not None, "请先刷新本机积分账本")
        scope = point_ledger.bucket(cur.window.site, owner)
    row = next((item for item in point_ledger.ledger(scope) if item["id"] == row_id), None)
    need(row and row["mode"] == "attended" and row["closing"] is not None and row["checked"] is not None,
         "本账号账本中未找到已停机核账的对应场次，请先核对官网状态和余额")
    with _lock:
        need(_current is cur and not cur.closed.is_set() and cur.window.points_owner == owner,
             "AUP 连接已变化，请重新核对账本")
    return row


def operation_snapshot():
    # Never queue a command or touch a browser page to poll a busy session.
    with _lock:
        if _current is None or _current.closed.is_set():
            return {"open": False, "active": False}
        return {"open": True, **_current.window.operation.snapshot()}


def resume_snapshot(site=None):
    """Read-only snapshot of the current desktop attended window (no browser side effects)."""
    from .browser_link import binding
    extra = {"model_catalog": True, "operation": {"active": False}}
    if binding:
        extra["browser_site"] = binding[0]
    if has_pending():
        extra["pending"]=True
    if site:
        extra["profile_saved"] = has_saved_profile(site)
    with _lock:
        if _current is None or _current.closed.is_set():
            return dict(open=False, **extra)
        w = _current.window
        extra.setdefault("pending",False)
        from . import attended_session as _as
        extra["operation"] = w.operation.snapshot()
        return dict(
            open=True,
            key=_current.key,
            folder=w.folder,
            site=w.site,
            persist=_current.persist,
            channel=getattr(_current,"channel","login"),
            inventory=w.inventory_snapshot(),
            boot=_as.boot_snapshot(w),
            infer_session=_as.public_session_snapshot(w.infer_session),
            **extra,
        )


def request(body):
    global _current
    fields={"history":{"key"},"usage_history":{"key"},"points":{"key"},"compare":{"key","card","minutes"},"meter":{"key","card","minutes"},
            "checkout":{"key","id"},"recheck":{"key","id"},"declare":{"key","id","points","confirmed"},"reconcile":{"key"},"quote":{"key","settings","card","minutes","budget"},
            "start":{"key","ticket","settings","authorize"},"monitor":{"key"},"cancel":{"key"},
            "open":{"site"}, "clear_profile":{"site"}, "resume":set(), "validate":{"settings"}, "inventory":{"key"}, "send":{"key","settings"},
            "status":{"key"}, "run":{"key","preview"}, "close":{"key"}, "login_state":{"key"},
            "session_cache":{"key","digest","ticket"},"session_memory":{"key"},"session_discover":{"key"},"session_models":{"key"},
            "session_delete_model":{"key","model_key","ticket"},
            "session_boot":{"key","card","minutes","budget","authorize","ack_risk"},
            "session_boot_status":{"key"},
            "session_stop":{"key"},
            "session_prepare":{"key","choice"}, "session_load":{"key","commit","digest"},
            "session_status":{"key"}, "session_unload":{"key"}}
    need(type(body) is dict and body.get("consent") is True and type(body.get("action")) is str)
    action=body["action"]
    optional = {"session_load":{"keep_cache"}, "session_stop":{"id"}, "open":{"persist","channel"},
                "session_boot":{"quote_id","ack_capacity"}}.get(action,set())
    need(action in fields and fields[action] <= set(body) - {"consent", "action"} <= (fields[action] | optional))
    if action=="validate":
        from .deploy_spec import validate_choice
        from .own_project import inspect_project
        spec=body["settings"]
        need(type(spec) is dict and set(spec)=={"project","choice","origin"} and spec["origin"]=="")
        validate_choice(spec["choice"])
        return inspect_project(spec["project"])
    with _lock:
        if action=="clear_profile":
            need(_current is None or _current.closed.is_set(), "请先关闭专用窗口，再清除已保存的登录态")
            return clear_saved_profile(body["site"])
        if action=="resume":
            if _current is None or _current.closed.is_set():
                return dict(open=False)
            w = _current.window
            return dict(
                open=True,
                key=_current.key,
                folder=w.folder,
                site=w.site,
                pending=has_pending(),
                inventory=w.inventory_snapshot(),
            )
        if action=="open":
            need(_current is None or _current.closed.is_set(), "已打开专用窗口，请先关闭上一窗口")
            persist = body.get("persist", False)
            need(type(persist) is bool, "persist 参数须为布尔值")
            channel=body.get("channel","login")
            from .browser_link import binding
            site=origin(body["site"])
            need(channel in ("browser","login","background","auto"))
            if channel=="auto":
                need(persist and launch is _default_launch, "自动检测需要本站专用登录目录")
            if channel=="browser":
                need(binding and site==binding[0] and not persist,"当前未授权此站点复用浏览器")
            if channel=="background":
                need(persist and has_saved_profile(site),"请先登录并保存本站登录态")
            _current=Session(site,persist=persist,channel=channel) if channel!="login" else Session(site,persist=persist)
        else:
            need(_current is not None and not _current.closed.is_set() and type(body["key"]) is str
                 and secrets.compare_digest(_current.key,body["key"]),"连接已失效，请在官网核实实例状态")
        current=_current
    timeout = 630 if action == "session_load" else (110 if action == "session_prepare" else (90 if action == "session_stop" else (65 if action in ("session_boot", "session_discover", "session_models", "session_delete_model") else 48)))
    return current.call(action,body,timeout=timeout)
