"""Attended launcher for an existing private Linux GPU workspace only."""
import base64, hashlib, io, json, os, platform, shutil, subprocess, sys, tempfile, zipfile
from pathlib import Path

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def unpack(notebook, app):
    blob = base64.b64decode(json.loads(notebook.read_bytes())["metadata"]["utt_bundle"], validate=True)
    require(hashlib.sha256(blob).hexdigest() == PACKAGE, "内嵌运行包校验失败")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        z.extractall(app)
    project = json.loads(notebook.read_bytes())["metadata"].get("utt_project")
    if "project_sha256" in SETTINGS:
        content = base64.b64decode(project, validate=True)
        require(len(content) <= 65536 and hashlib.sha256(content).hexdigest() == SETTINGS["project_sha256"],
                "项目已变更，禁止运行")
        with (app/"project.json").open("xb") as fp:
            fp.write(content)
    else:
        require(project is None, "未知项目")

def stage_dependencies(box, env, deadline):
    import time
    def tool(*args, timeout=120):
        timeout=min(timeout, deadline-time.monotonic())
        require(timeout>0,"准备超时")
        result=subprocess.run(args, cwd=box, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        require(result.returncode==0, "依赖准备失败，步骤 "+str(args[0])+"。请先停机核账。")
    py=shutil.which("python3",path=env["PATH"])
    require(py,"缺 python3")
    tool(py,"-I","-m","venv","--system-site-packages","--without-pip","v")
    v=str(box/"v/bin/python")
    pip=(py,"-I","-m","pip","--isolated","--python",v,"install","--no-cache-dir",
         "--only-binary=:all:","--index-url","https://pypi.org/simple")
    tool(*pip,"fastapi>=0.115","uvicorn>=0.32","python-multipart","websocket-client>=1.8","playwright==1.56.0","cryptography>=42","requests>=2.31,<3")
    tool(*pip,"--ignore-installed","coverage==7.18.0","pytest==8.4.2")
    tool(v,"-I","-B","-c","import torch,transformers,pytest,coverage,uvicorn,fastapi,multipart,websocket,cryptography")
    tool(v,"-I","-m","playwright","install","chromium","--only-shell")
    if platform.freedesktop_os_release().get("VERSION_CODENAME")=="noble" and platform.machine()=="x86_64":
        print("在临时目录解包 Ubuntu 24.04 浏览器依赖和中文字体。")
        for name in ("lists/partial","archives/partial","libs","fonts-cache"):
            (box/name).mkdir(parents=True)
        (box/"deps.list").write_text("deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu noble main\n")
        apt=("apt-get","-o",f"Dir::Etc::SourceList={box}/deps.list","-o","Dir::Etc::SourceParts=-",
             "-o",f"Dir::State::lists={box}/lists","-o",f"Dir::Cache={box}",
             "-o",f"Dir::Cache::archives={box}/archives","-o","Debug::NoLocking=true",
             "-o","APT::Get::List-Cleanup=false","-o","Acquire::Languages=none")
        tool(*apt,"update")
        tool(*apt,"-y","--download-only","--no-install-recommends","install","libnss3","libatk1.0-0t64",
             "libatk-bridge2.0-0t64","libcups2t64","libxcomposite1","libxdamage1","libxrandr2","libgbm1",
             "libxkbcommon0","libasound2t64","libpango-1.0-0","libcairo2","fonts-liberation","fonts-noto-cjk")
        for deb in (box/"archives").glob("*.deb"):
            tool("dpkg-deb","-x",str(deb),str(box/"libs"))
        env["LD_LIBRARY_PATH"]=os.pathsep.join(filter(None,[str(box/"libs/usr/lib/x86_64-linux-gnu"),
                                 str(box/"libs/lib/x86_64-linux-gnu"),env.get("LD_LIBRARY_PATH")]))
        (box/"fonts.conf").write_text(f"<fontconfig><dir>{box}/libs/usr/share/fonts</dir><dir>/usr/share/fonts</dir><cachedir>{box}/fonts-cache</cachedir></fontconfig>")
        env["FONTCONFIG_FILE"]=str(box/"fonts.conf")
    return v


def signal_website(*fields):
    if SETTINGS.get("job"):
        print("UTT6", SETTINGS["job"], *fields, flush=True)


def run():
    import getpass, re, time
    require(sys.platform == "linux" and os.geteuid() != 0, "仅限本人独占 Linux 普通用户 GPU 工作区")
    notebook = Path("UTT-Deploy.ipynb")
    require(notebook.is_file() and not notebook.is_symlink(), "请保留文件名 UTT-Deploy.ipynb 并核对当前目录")
    choice = SETTINGS["choice"]
    origin = SETTINGS["origin"]
    print("选定", choice["repo"], choice["ref"], choice["dtype"], "实验上限", choice["seconds"], "秒")
    print("单卡显存上限", choice["vram_gib"]+" GiB" if "vram_gib" in choice else "未填写，按实测空闲量检查")
    if "project_sha256" in SETTINGS:
        print("本人项目", SETTINGS["target"], SETTINGS["function"], SETTINGS["project_sha256"])
        print("将执行可信源码，使用模型生成的输入与预期结果。请勿使用涉密项目。")
    else:
        print("仅用随包教学项目。")
    print("最多加载一次，三项实践各生成一次。算力可能持续计费，不自动停机或封顶。")
    print("依赖来自 PyPI、Playwright 和适用的 Ubuntu 官方源。仓库预检读取 Hugging Face 元数据和分词器。")
    if origin:
        print("仅供站点允许的私有回环转发。授权配对的本人网站", origin, "在本场选择兼容模型并经网页确认执行。")
    session = input("本次开机编号（年月日时分，共 12 位）。断线或失败不得换号重发 ").strip()
    require(re.fullmatch("[0-9]{12}", session), "开机编号无效")
    marker = Path.home()/(".utt-three-notebook-"+session)
    archive = Path.cwd()/("utt-deploy-"+session)
    require(not marker.exists() and not archive.exists(), "该场已有记录，请停机核账")
    window = input("扣除手动停机预留后，允许准备、等待及执行的总秒数 ").strip()
    require(window.isascii() and window.isdigit() and choice["seconds"] < int(window) <= 86400, "时长不足或无效")
    deadline = time.monotonic()+int(window)
    password = getpass.getpass("自设本次专用随机配对口令，至少 16 位可打印 ASCII，不要使用账号密码 ") if origin else ""
    require(not origin or (password.isascii() and password.isprintable() and len(password.strip()) >= 16),
            "配对口令无效")
    require(input("确认费用、授权来源与下载依赖，允许预检请输入 PREPARE ").strip()=="PREPARE", "已取消")
    with tempfile.TemporaryDirectory(prefix="utt-deploy-") as name:
        box = Path(name)
        app = box/"app"
        unpack(notebook, app)
        env = {k:v for k,v in os.environ.items() if k in ("PATH","HOME","LANG","LC_ALL","LD_LIBRARY_PATH",
               "CUDA_VISIBLE_DEVICES","HIP_VISIBLE_DEVICES","ROCR_VISIBLE_DEVICES","ROCM_PATH","CUDA_HOME",
               "UTT_MODEL_HUB_BASE")}
        env.update(PLAYWRIGHT_BROWSERS_PATH=str(box/"browsers"), PIP_CONFIG_FILE=os.devnull,
                   PYTHONNOUSERSITE="1", TMPDIR=str(box), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        with marker.open("x") as f:
            grant=hashlib.sha256(("utt-three-"+session).encode()).hexdigest()[:24]
            f.write(grant)
        archive.mkdir(mode=0o700)
        signal_website("preparing")
        v = stage_dependencies(box, env, deadline-choice["seconds"])
        require(deadline-time.monotonic()>choice["seconds"], "可用时间不足，请停机")
        with subprocess.Popen([v,"-I","-B","-u",str(app/"deploy.py")], cwd=app, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                              text=True, errors="replace") as proc:
            try:
                def send(value):
                    proc.stdin.write(value+"\n")
                    proc.stdin.flush()
                send(json.dumps(dict(choice=choice, origin=origin, deadline=deadline, password=password, grant=grant, project_sha256=SETTINGS.get("project_sha256"))))
                del password
                for line in proc.stdout:
                    if line.startswith("PORT "):
                        print("工作区回环端口", int(line.split()[1]), "。仅用站点允许的私有转发，回到网站填写本地端口和口令。")
                    elif line.startswith("PREVIEW "):
                        p=json.loads(line[8:])
                        print("修订", p["commit"], "许可", p["license"], "清单 SHA-256", p["manifest"])
                        print("设备", p["device"], "模型字节", p["size"], "可用显存", p["free"], "可用磁盘", p["disk"])
                        mem=p["memory"]
                        print("单卡总显存 / 空闲 / 本次预算 / 预计所需 / 余量（GiB）",
                              [round(n/2**30,3) for n in (p["total"],p["free"],mem["budget"],mem["required"],mem["spare"])])
                        if mem["tight"]:
                            print("显存紧张，建议取消并改用更小的模型。")
                        require(time.monotonic()+choice["seconds"] < deadline, "时间不足")
                        signal_website("ready",p["commit"],p["license"],p["size"],p["total"],p["free"],mem["required"])
                        answer=input("请核实许可、费用与剩余时长。确认下载权重、加载并执行三实践请输入 RUN3 ")
                        signal_website("running" if answer.strip()=="RUN3" else "cancelled")
                        send("RUN3" if answer.strip()=="RUN3" else "CANCEL")
                    elif line.startswith("RESULT "):
                        r=json.loads(line[7:])
                        print("状态", r["state"], r.get("error",""))
                        for i,row in enumerate(r.get("rows",[]),1):
                            print("实践",i,"通过",row["passed"],"/",row["use_cases"],"行覆盖",row["line_covered"],"/",row["line_total"])
                        if r.get("state") == "completed":
                            for i,row in enumerate(r["rows"],1):
                                signal_website("row",i,row["passed"],row["use_cases"],row["line_covered"],row["line_total"])
                        r.pop("ticket",None)
                        with (archive/"summary.json").open("x") as f:
                            json.dump(r,f)
                        signal_website(r["state"])
                    elif line.startswith(("UTT1 ", "GEN ", "VERIFIED ")):
                        if line.startswith("UTT1 file "):
                            signal_website("downloading")
                        if line.startswith("UTT1 verified "):
                            signal_website("loading")
                        print(line.strip(),flush=True)
                require(proc.wait()==0,"未完整确认成功，禁止重发")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(8)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                for rel in ["lesson-result/p"+str(i)+suffix for i in (1,2,3)
                            for suffix in ("-generation.json","-output.json","-report.json")] + ["chosen.json"]+["lesson-result/"+n for n in (
                    "test_p1.py","test_p2.py","test_p3.py","p2-compare.csv","p3-compare.csv","p2-compare.md","p3-compare.md",
                    "counts.json","device.json","record.json","browser.json","p1-report.png","p2-report.png",
                    "p3-report.png","p2-compare.png","p3-compare.png")]:
                    path=app/rel
                    if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(app.resolve()):
                        with (archive/path.name).open("xb") as saved:
                            saved.write(path.read_bytes())
                print("本场私有记录目录",archive.name)

if __name__ == "__main__":
    try:
        run()
    except BaseException:
        signal_website("failed")
        raise
    finally:
        print("请立即去官网停止本人本次实例，确认 Stopped 并核账。关闭页面无法停费。")
