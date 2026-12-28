"""Drive the regular website via a private, ephemeral Chromium context."""
from pathlib import Path
import json,os,secrets,socket,time,threading
from http.server import ThreadingHTTPServer
import uvicorn
from playwright.sync_api import sync_playwright,expect
from .service import Steps,Receiver,check,save as record

D=Path(__file__).resolve().parent
W=D.parent
T=W.parents[1]/'Baseline_Template_v3.6/v3.6.4'

def emit(line):print(line,flush=True)

def run(model,out,limit,plan):
    steps=Steps(model,plan,out,limit)
    project=D/plan["project"]
    check(project.is_dir() and project.resolve().parent==D,"project")
    os.environ.update(UTT_TEMPLATE_DIR=str(T),UTT_DATA_DIR=str(out/'isolated'),UTT_RUNS_DIR=str(out/'new_runs'),
        UTT_AUP_MODE='disabled',UTT_SERVER_MODE='0',LESSON_SERVICE_API_KEY=steps.key)
    try:
        with ThreadingHTTPServer(('127.0.0.1',0),Receiver) as server:
            server.steps=steps
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                ui(model,out,limit,plan,steps,project,server.server_port)
            finally:
                server.shutdown()
    finally:
        os.environ.pop("LESSON_SERVICE_API_KEY",None)
        record(out/"counts.json",dict(simulated=model.simulated,posts=steps.post_count,
               generations=steps.generated,completed=steps.next-1))

def ui(model,out,limit,plan,steps,project,port):
    from backend import app as web
    from backend import config
    # A lesson runs in a dedicated interpreter, never in a personal desktop.
    check(config.DEFAULT_RUNS_DIR == (out/"new_runs").resolve(), "lesson workspace isolation")
    config.create_workspace("三项实践")
    token=secrets.token_hex(32)
    async def private(scope,receive,send):
        if scope["type"]=="http":
            headers=dict(scope["headers"])
            auth=headers.get(b"x-study")==token.encode() or headers.get(b"cookie")==b"study="+token.encode()
            if not auth or headers.get(b"host")!=site[7:].encode():
                await send(dict(type="http.response.start",status=403,headers=[]))
                await send(dict(type="http.response.body",body=b""))
                return
        elif scope["type"]!="lifespan":
            await send({"type":"websocket.close"})
            return
        await web.app(scope,receive,send)
    service=dict(model=model.name,endpoint=f"http://127.0.0.1:{port}/v1/chat/completions")
    def save(name,data):record(out/name,data)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        site="http://127.0.0.1:"+str(sock.getsockname()[1])
        srv=uvicorn.Server(uvicorn.Config(private,proxy_headers=False,host="127.0.0.1",port=sock.getsockname()[1],log_level='error',access_log=False))
        th=threading.Thread(target=srv.run,kwargs={'sockets':[sock]},daemon=True)
        th.start()
        for i in range(100):
            if srv.started:break
            time.sleep(.05)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
            page=browser.new_page(viewport={'width':1440,'height':1000},locale="zh-CN",service_workers="block",extra_http_headers={"x-study":token})
            page.context.add_cookies([dict(name="study",value=token,url=site,httpOnly=True,sameSite="Strict")])
            page.set_default_timeout(12000)
            save("browser.json",{"engine":"chromium","version":browser.version})
            def route(req):
                if req.request.url.startswith((site+'/','blob:'+site+'/')):req.continue_()
                else:req.abort()
            page.route("**/*",route)
            page.on('pageerror',lambda e:emit("browser error "+str(e)[:160]))
            def go(view):page.goto(site+'/#/'+view,wait_until='networkidle')
            def button(label):return page.get_by_role('button',name=label,exact=True)
            def shot(name):
                page.evaluate("window.scrollTo({top:0,behavior:'instant'})")
                page.screenshot(path=str(out/(name+'.png')),full_page=True)
            def download(link,name):
                with page.expect_download(timeout=12000) as dl:link.click()
                dl.value.save_as(str(out/name))
            def configure():
                go('models')
                page.locator(".v4-tile").filter(has_text="本地模型").click()
                check(page.locator(".model-profile-card").count()==0,"fresh profile")
                button("新建模型").click()
                page.locator('#mp-label').fill(("项目实验 · " if "personal" in plan else "教学实验 · ")+service['model'])
                page.locator('#mp-mode').select_option('local')
                page.locator('#mp-local-protocol').select_option('chat-completions')
                page.locator('#mp-local-auth').select_option("bearer")

                for k,v in [('endpoint',service['endpoint']),('model',service['model']),('max-tokens',plan['baseline']['max_tokens']),('context',16384),('temp',plan['baseline']['temperature'])]:
                    page.locator('#mp-'+k).fill(str(v))
                stream=page.get_by_role("checkbox",name="支持流式 stream",exact=True)
                if stream.count() and stream.is_checked():stream.uncheck()
                page.locator("#mp-local-env").fill("LESSON_SERVICE_API_KEY")
                button("保存为浏览器档案").click()
                expect(page.locator(".model-profile-card")).to_have_count(1)
                shot('profile')
            def pick():
                go("practice-1")
                expect(page.locator("#workspace")).to_contain_text("三项实践")
                page.get_by_label("选择已保存模型").select_option(index=1)
                button("调整参数与认证").click()
                expect(page.locator("#run-local-env")).to_have_value("LESSON_SERVICE_API_KEY")
                page.locator("#new-project-dir").fill(str(project))
                button("扫描项目").click()
                page.locator('input[value="'+plan['source']+'"]').check()
                page.locator('textarea[placeholder*="描述被测行为"]').fill(plan['requirements'])
                detail=page.locator("summary").filter(has_text="高级执行设置")
                if not detail.locator('..').get_attribute('open')=='':
                    detail.click()
                mutation = [] if "personal" in plan else [["{python}", "tests/probe.py"]]
                page.locator(".field").filter(has_text="mutation_command").locator("textarea").last.fill(json.dumps(mutation))
                page.locator("summary").filter(has_text="更多高级参数").click()
                retries=page.locator(".field").filter(has_text="model_retries").locator('input').first
                check(retries.input_value()=='0',"retries")
                stream=page.get_by_label("启用 SSE 流式输出")
                if stream.is_checked():stream.uncheck()
            def setup(stage):
                if stage=='p1':
                    configure()
                    pick()
                    return
                key=json.loads((out/'p1.name.json').read_text())['name']
                if stage=='p2':
                    go('practice-2')
                    page.locator("main select").first.select_option(key)
                    feedback=page.get_by_test_id('feedback-evidence')
                    if "personal" in plan:
                        repair=page.get_by_text("失败修复（repair_mode）",exact=True)
                        feedback.or_(repair).first.wait_for()
                        if repair.is_visible():
                            feedback=repair
                        else:
                            feedback.locator('summary').click()
                    else:
                        feedback.locator('summary').click()
                    feedback.wait_for()
                    page.wait_for_timeout(400)
                    save('feedback-view.json',dict(content=feedback.inner_text()))
                    shot('feedback')
                else:
                    go('practice-3')
                    page.get_by_label('基线实验',exact=True).select_option(key)
                    page.get_by_test_id("strict-mode").uncheck()
                    for k,v in plan["variant"].items():
                        row=page.locator(f'tr[data-field="{k}"]')
                        row.locator("input[type=checkbox]").check()
                        row.locator("input[type=number]").fill(str(v))
                    button("核对配置差异").click()
                    expect(page.get_by_text("实验前配置差异预览")).to_be_visible()
            def submit(stage):
                start=button("生成并执行改进实验") if stage=='p2' else page.get_by_test_id('submit-btn')
                expect(start).to_be_enabled(timeout=8000)
                target="**/revise" if stage=='p2' else "**/api/runs/start"
                steps.arm(int(stage[1]))
                with page.expect_response(target, timeout=16000) as response:
                    start.click()
                r=response.value
                emit(stage+" submit "+str(r.status)+" "+ (r.text()[:200] if model.simulated else ""))
                check(r.status==200,"submit failed")
                save(stage+'.submit.json',r.request.post_data_json)
                job=r.json()["id"]
                for i in range(470):
                    if time.monotonic()>=limit-6:raise TimeoutError()
                    j=page.request.get(site+'/api/jobs/'+job).json()
                    if j['status'] in ('failed','succeeded','cancelled','canceled','error'):
                        save(stage+'.job.json',j)
                        emit(stage+" job "+j["status"]+" "+(str(j.get("error"))[:250] if model.simulated else ""))
                        check(j["status"]=="succeeded","execution failed")
                        steps.complete(int(stage[1]))
                        break
                    page.wait_for_timeout(1000)
                else:raise TimeoutError()
                show=page.locator("button").filter(has_text="查看实验 ").first
                show.wait_for(timeout=12000)
                name=show.inner_text().split(maxsplit=1)[1]
                emit(stage+' '+name)
                save(stage+'.name.json',dict(name=name))
                show.click()
                export=page.get_by_test_id('export-api-evidence')
                expect(export).to_be_visible()
                download(export,stage+'-calls.json')
                download(page.get_by_text('导出 JSON',exact=True),stage+'-report.json')
                shot(stage+'-report')
                report=json.loads((out/(stage+'-report.json')).read_bytes())
                card=report['scorecard']
                emit(stage+" result "+str([card.get(k) for k in ("valid","passed","use_cases","line_covered","line_total")]))
                check("personal" in plan or (card["valid"] and card["passed"]),"invalid report")
            def compare(stage):
                go('compare')
                button('清空').click()
                for stem in ('p1',stage):
                    name=json.loads((out/(stem+'.name.json')).read_text())['name']
                    page.locator(f'.compare-item input[value="{name}"]').check()
                with page.expect_response("**/api/compare?*"):
                    page.get_by_role("button",name="开始对比").click()
                for fmt,ext in [('CSV','csv'),('Markdown','md')]:
                    download(page.get_by_text("导出 "+fmt,exact=True),stage+'-compare.'+ext)
                shot(stage+'-compare')
            try:
                for i in (1,2,3):
                    check(limit-time.monotonic()>60,"time remaining")
                    stage=f"p{i}"
                    setup(stage)
                    shot(stage+'-ready')
                    submit(stage)
                    if i>1:compare(stage)
            except Exception:
                if model.simulated:
                    (out/'issue.txt').write_text(page.locator('body').inner_text()[-2400:],encoding="utf8")
                raise
            finally:
                browser.close()
                srv.should_exit=True
                th.join(timeout=10)
