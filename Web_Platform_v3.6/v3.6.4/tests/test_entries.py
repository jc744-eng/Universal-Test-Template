"""Exercise the production UI over loopback, using a fresh temporary workspace."""
import socket
import threading
import time

import pytest
import uvicorn


from playwright.sync_api import expect, sync_playwright

from backend import app as web


def select_model_panel(page, mode):
    label = {"api": "外部 API", "local": "本地模型"}[mode]
    panel = page.locator(".v4-tile").filter(has_text=label)
    panel.click()
    expect(panel).to_have_attribute("aria-pressed", "true")


def new_profile(page, mode):
    select_model_panel(page, mode)
    page.get_by_role("button", name="新建模型", exact=True).click()
    expect(page.locator("#mp-mode")).to_have_value(mode)


def tune_saved_profile(page, index=1):
    select = page.get_by_label("选择已保存模型")
    select.select_option(index=index)
    page.get_by_text("调整参数与认证", exact=True).click()
    expect(page.get_by_text("收起参数", exact=True)).to_be_visible()


@pytest.fixture
def local_site():
    from legacy_check import with_single_fixture
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
        server = uvicorn.Server(uvicorn.Config(with_single_fixture(web.app), host=host, port=port,
                                                log_level="error", access_log=False,
                                                timeout_graceful_shutdown=4))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(150):
                if server.started:
                    break
                time.sleep(.04)
            assert server.started
            yield f"http://{host}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()



from backend import config


@pytest.mark.parametrize("stale_error", [True, False])
def test_refresh_uses_latest_status(local_site, tmp_path, monkeypatch, stale_error):
    """Deliver two overlapping refreshes in reverse order, then reconnect."""
    monkeypatch.setattr(config, "DEFAULT_RUNS_DIR", tmp_path / "runs")
    config.DEFAULT_RUNS_DIR.mkdir()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page(viewport={"width": 1360, "height": 820})
            tab.goto(local_site + "/#/overview", wait_until="networkidle")
            env = tab.request.get(local_site + "/api/env").json()
            queued = []
            tab.route("**/api/env", lambda route: queued.append(route))
            refresh = tab.get_by_role("button", name="刷新数据")
            retry = tab.get_by_role("button", name="重新连接")
            for index in range(2):
                with tab.expect_request("**/api/env"):
                    refresh.click()
                for _ in range(80):
                    if len(queued) > index:
                        break
                    tab.wait_for_timeout(25)
                assert len(queued) == index + 1
            for route, error in [(queued[1], not stale_error), (queued[0], stale_error)]:
                with tab.expect_response("**/api/env"):
                    if error:
                        route.fulfill(status=503, json={"detail": "offline"})
                    else:
                        route.fulfill(status=200, json=env)
                if route is queued[1] and error:
                    expect(retry).to_be_visible()
            tab.wait_for_load_state("networkidle")
            tab.wait_for_timeout(300)
            assert retry.is_visible() is (not stale_error)
            tab.unroute("**/api/env")
            if not stale_error:
                retry.click()
                expect(retry).not_to_be_visible()
        finally:
            browser.close()


@pytest.mark.parametrize('number', [1, 2, 3])
def test_lesson_entry(local_site, tmp_path, number, monkeypatch):
    monkeypatch.setattr(config, 'DEFAULT_RUNS_DIR', tmp_path / 'runs')
    config.DEFAULT_RUNS_DIR.mkdir()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            tab = browser.new_page(viewport={'width': 1360, 'height': 820})
            errors = []
            tab.on('pageerror', lambda exc: errors.append(str(exc)))
            tab.goto(local_site + f'/#/practice-{number}', wait_until='networkidle')
            expect(tab.locator('.nav-item[aria-current=page]')).to_contain_text(f'实践 {number}')
            title, label, steps = {
                1: ('基线测试生成', '新建任务步骤', ['项目识别', '模型与语言框架', '需求与执行参数', '预检与提交']),
                2: ('改进测试', '改进测试步骤', ['选择来源', '改进目标', '预检与提交']),
                3: ('多参数优化', '调整参数步骤', ['选择基线', '调整变量', '预检与提交']),
            }[number]
            main = tab.get_by_role('main')
            expect(main.get_by_role('heading', name=title, level=1, exact=True)).to_be_visible()
            nav = main.get_by_role('navigation', name=label, exact=True)
            expect(nav).to_be_visible()
            buttons = nav.get_by_role('button')
            expect(buttons).to_have_count(len(steps))
            for index, step in enumerate(steps):
                expect(buttons.nth(index)).to_be_visible()
                expect(buttons.nth(index)).to_contain_text(step)
                expect(buttons.nth(index)).to_have_attribute('type', 'button')
            assert not errors
            out = config.TEMPLATE_DIR / 'evidence' / 'screens'
            out.mkdir(parents=True, exist_ok=True)
            tab.screenshot(path=str(out / f'practice-{number}.png'))
        finally:
            browser.close()



@pytest.fixture
def launcher_module():
    """Load the command-line entry without starting a service or reading any user data."""
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "start.py"
    spec = spec_from_file_location("test_launcher", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_port_probe_never_connects_to_an_unrelated_listener(launcher_module):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        assert launcher_module.available_loopback_port(port) is None
        other.setblocking(False)
        with pytest.raises(BlockingIOError):
            other.accept()
    assert launcher_module.available_loopback_port(port) == port


@pytest.mark.parametrize("available, expected", [({8043: 8043}, 8043), ({0: 51099}, 51099), ({}, None)])
def test_busy_port_advice_checks_the_replacement(launcher_module, monkeypatch, available, expected):
    probes = []

    def probe(port):
        probes.append(port)
        return available.get(port)

    monkeypatch.setattr(launcher_module, "available_loopback_port", probe)
    for entry in ("desktop.py", "start.py"):
        probes.clear()
        text = launcher_module.port_conflict(8041, entry)
        assert "8041" in text and "已有服务保持不变" in text
        assert 8040 not in probes and 8041 not in probes
        assert probes == ([8042, 8043] if expected == 8043 else [*range(8042, 8061), 0])
        if expected is not None:
            assert f"{entry} --port {expected}" in text
        else:
            assert "--port" not in text and "未找到" in text


def test_port_reservation_reaches_server_without_rebinding(launcher_module, monkeypatch, tmp_path):
    """The server receives the original socket, including while the app is still loading."""
    import sys

    runtime = launcher_module
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(runtime, "verify_files", lambda: None)
    monkeypatch.setattr(runtime, "configure", lambda args: None)
    monkeypatch.setattr(runtime, "WEB", tmp_path)
    seen = []
    with socket.socket() as reserved:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            reserved.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]

        def load(_data):
            with socket.socket() as competitor, pytest.raises(OSError):
                competitor.bind(("127.0.0.1", port))
            return object()

        def run(server, sockets):
            assert server.config.host == "127.0.0.1" and server.config.port == port
            assert not server.config.proxy_headers and not server.config.access_log
            assert server.config.timeout_graceful_shutdown == 30
            assert sockets == [reserved]
            sockets[0].listen()
            seen.append(sockets[0].getsockname())
            server.started = True

        monkeypatch.setattr(runtime, "load", load)
        monkeypatch.setattr(uvicorn.Server, "run", run)
        runtime.main(runtime.arguments(["--port", str(port)]), reservation=reserved)
        assert seen == [("127.0.0.1", port)]
    assert runtime.available_loopback_port(port) == port


@pytest.mark.parametrize("mismatch", ["wrong_port", "datagram", "unbound", "closed"])
def test_port_reservation_rejects_mismatch_before_loading(launcher_module, monkeypatch, tmp_path, mismatch):
    import sys

    runtime = launcher_module
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(runtime, "verify_files", lambda: None)
    monkeypatch.setattr(runtime, "configure", lambda args: None)
    monkeypatch.setattr(runtime, "WEB", tmp_path)
    monkeypatch.setattr(runtime, "load", lambda _data: pytest.fail("invalid socket reached the application"))
    with socket.socket(type=socket.SOCK_DGRAM if mismatch == "datagram" else socket.SOCK_STREAM) as sock:
        port = 8041
        if mismatch != "unbound":
            sock.bind(("127.0.0.1", 0))
            actual = sock.getsockname()[1]
            port = actual if mismatch != "wrong_port" else (8041 if actual != 8041 else 8042)
        if mismatch == "closed":
            sock.close()
        with pytest.raises(SystemExit, match="预留"):
            runtime.main(runtime.arguments(["--port", str(port)]), reservation=sock)


def test_shutdown_wait_is_bounded_for_source_entry(launcher_module, tmp_path, monkeypatch):
    import sys
    runtime = launcher_module
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(runtime, "verify_files", lambda: None)
    monkeypatch.setattr(runtime, "configure", lambda args: None)
    monkeypatch.setattr(runtime, "WEB", tmp_path)
    monkeypatch.setattr(runtime, "load", lambda data: object())
    monkeypatch.setattr(runtime, "available_loopback_port", lambda port: port)
    options = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: options.append(kwargs))
    runtime.main(runtime.arguments(["--port", "8124"]))
    assert len(options) == 1 and options[0].get("timeout_graceful_shutdown") == 30



@pytest.mark.parametrize("change", [
    "unchanged", "stop", "disconnect", "replace", "new_boot", "error", "reverse", "unload",
    "stalled", "incomplete", "receipt", "lost_lab", "detected",
])
def test_aup_late_meter(local_site, tmp_path, monkeypatch, change):
    """Only trust the current desktop snapshot. Never send a command to a real GPU."""
    monkeypatch.setattr(config, "DEFAULT_RUNS_DIR", tmp_path / "runs")
    config.DEFAULT_RUNS_DIR.mkdir()
    boot = dict(id='try', active=True, phase='ready', lab_ready=True,
                minutes=17, started_at=int(time.time()) - 30)
    status = dict(open=True, key="test", site="https://example.invalid", channel="background",
                  model_catalog=False, boot=boot, rows=[], inventory=dict(cards=[]),
                  infer_session=dict(active=False, ready=False, state="none"))
    if change == "unload":
        status.update(infer_session=dict(active=True, ready=True, state="ready", session_id="try",
                                        repo="demo/tiny", commit="a" * 40, dtype="float16", load_count=1))
    held, delayed_status, commands, errors = [], [], [], []
    delay = False
    offline = False

    def local(route):
        if "/status" in route.request.url:
            if delay:
                delayed_status.append(route)
                return
            if offline:
                return route.fulfill(status=503, json={"detail": "offline"})
            return route.fulfill(json=status)
        if "/progress" in route.request.url:
            return route.fulfill(json={})
        action = route.request.post_data_json["action"]
        commands.append(action)
        if action in ("session_memory", "session_stop"):
            held.append(route)
            return
        route.fulfill(json=dict(rows=[], models=[]))

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            tab = browser.new_page(viewport={"width": 1420, "height": 900})
            tab.set_default_timeout(10000)
            tab.on("pageerror", lambda exc: errors.append(str(exc)))
            tab.route("**/api/deploy/attended**", local)
            tab.goto(local_site + "/#/models", wait_until="networkidle")
            header = tab.get_by_test_id("aup-clock-link")
            countdown = tab.get_by_test_id("aup-countdown")
            stop = tab.get_by_test_id("btn-session-stop")
            refresh = tab.get_by_role("button", name="刷新数据", exact=True)
            panel = tab.locator(".cloud-frame")
            # On software-emulated browsers the first status can arrive after networkidle.
            # Bound initial readiness separately. Keep every transition assertion unchanged.
            expect(header).to_be_visible(timeout=30_000)
            if change == "unload":
                expect(tab.get_by_test_id("model-ready")).to_be_visible()
            memory = tab.get_by_role("button", name="刷新显存", exact=True)
            if change == "receipt":
                tab.on("dialog", lambda d: d.accept())
                stop.click()
            else:
                memory.click()
            for _ in range(100):
                if held:
                    break
                tab.wait_for_timeout(40)
            assert len(held) == 1
            if change == "reverse":
                delay = True
                with tab.expect_request("**/attended/status*"):
                    refresh.click()
                for _ in range(100):
                    if delayed_status:
                        break
                    tab.wait_for_timeout(40)
                assert len(delayed_status) == 1
                delay = False
            original = status.copy()
            if change in ("stop", "reverse", "receipt"):
                status.update(boot=dict(id="try", active=False, phase="stopped", lab_ready=False))
            elif change == "disconnect":
                status = dict(open=False, pending=True)
            elif change == "replace":
                status.update(key="other", boot=dict(boot, id="new", minutes=23))
            elif change in ("new_boot", "stalled"):
                status.update(boot=dict(boot, id="new", minutes=23, budget=27))
            elif change == "incomplete":
                status = dict(open=True, key="test", boot={})
            elif change in ("lost_lab", "detected"):
                status.update(boot=dict(boot, phase="uncertain", lab_ready=False, lab_detected=False))
            elif change == "unload":
                status.update(infer_session=dict(active=False, ready=False, state="none"))
            elif change == "error":
                offline = True
            with tab.expect_response("**/attended/status*", timeout=5000):
                refresh.click()
            if change in ("stop", "disconnect", "reverse"):
                expect(header).to_have_count(0)
            if change == "reverse":
                delayed_status.pop().fulfill(json=dict(status, boot=boot))
            if change in ("error", "incomplete"):
                expect(countdown).to_contain_text("暂时无法同步")
            if change == "receipt":
                held.pop().fulfill(json=dict(stopped=True, balance=76, rows=[], boot=status["boot"]))
                expect(panel).to_contain_text("余额 76 积分")
                expect(stop).to_have_count(0)
                expect(header).to_have_count(0)
                assert commands.count("session_stop") == 1 and set(commands) <= {"history", "session_stop"}
                assert not errors
                return
            if change == "stalled":
                expect(memory).to_be_enabled()
                memory.click()
                for _ in range(100):
                    if len(held) == 2:
                        break
                    tab.wait_for_timeout(40)
                assert len(held) == 2
                held.pop().fulfill(json=dict(device="fresh", vram_total=8 << 30, vram_free=5 << 30,
                                             updated_at=int(time.time())))
                expect(panel).to_contain_text("5.00 GiB")
            held.pop().fulfill(json=dict(device="fixture", vram_total=8 << 30, vram_free=6 << 30,
                                         updated_at=int(time.time()) - 3))
            tab.wait_for_load_state("networkidle")
            expect(panel).not_to_contain_text("正在读取 GPU")
            expect(tab.locator("button.v4-live")).to_have_count(0)
            if change in ("stop", "disconnect", "reverse"):
                expect(header).to_have_count(0)
                expect(countdown).to_have_count(0)
                expect(stop).to_have_count(0)
                expect(panel).to_contain_text("控制连接已断开" if change == "disconnect" else "已确认停机")
            else:
                expect(header).to_be_visible()
                if change == "replace":
                    expect(panel).to_contain_text("控制连接已变更")
                    expect(stop).to_have_count(0)
                else:
                    expect(stop).to_be_enabled()
                if change == "unload":
                    expect(tab.get_by_test_id("model-ready")).to_have_count(0)
                if change in ("lost_lab", "detected"):
                    expect(countdown).to_contain_text("开机状态未确认")
                    expect(memory).to_be_disabled()
                    expect(panel).not_to_contain_text("工作区已就绪")
                    if change == "detected":
                        status["boot"]["lab_detected"] = True
                        refresh.click()
                        expect(memory).to_be_enabled()
                        expect(panel).not_to_contain_text("工作区已就绪")
                if change in ("new_boot", "stalled"):
                    expect(panel.locator("#minutes")).to_have_value("23")
                    expect(panel.locator("#budget")).to_have_value("27")
                if change in ("error", "incomplete"):
                    offline = False
                    status = original
                    refresh.click()
                    expect(countdown).not_to_contain_text("暂时无法同步")
                    expect(stop).to_be_enabled()
            if change in ("unchanged", "error", "incomplete"):
                expect(panel).to_contain_text("6.00 GiB")
            else:
                expect(panel).not_to_contain_text("6.00 GiB")
            if change == "stalled":
                expect(panel).to_contain_text("5.00 GiB")
            assert commands.count("session_memory") == (2 if change == "stalled" else 1)
            assert set(commands) <= {"session_memory", "history"}
            assert not errors
        finally:
            browser.close()


def test_desktop_columns_stay_aligned_when_badges_or_experiment_ids_are_absent(local_site):
    """Rows with no warning must not move the result and task columns."""
    from urllib.parse import urlsplit
    folder = "/layout-fixture"
    runs = []
    for index, total in enumerate([3, 2, 5, 20000, None]):
        failed = int(index == 0)
        counts = None if total is None else dict(failed=failed, errors=0, passed=total-failed, skipped=0, total=total)
        runs.append(dict(name=f"run_{index}", variant="Baseline" if index != 3 else "LongLabel"*12,
                         organization={} if index == 1 else {"number": index+1},
                         status="finished" if counts else "created", status_label="已完成" if counts else "待执行",
                         test_counts=counts, saved_review_required=index == 1,
                         model="test-model", framework="pytest", test_version="reviewed" if index == 3 else "original",
                         role_label="原始基线", role_category="baseline", metrics={}, metric_states={}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width":1440, "height":900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def respond(route):
                url = route.request.url
                if not url.startswith(local_site + "/") or route.request.method != "GET":
                    return route.abort()
                path = urlsplit(url).path
                if path == "/api/env":
                    return route.fulfill(json={"server_mode":False,"preset_runs_dirs":[dict(path=folder,label="Layout")]})
                if path == "/api/jobs":
                    return route.fulfill(json={"jobs":[dict(id="sample", title="执行测试", kind="practice1",
                        runs_dir=folder, status="succeeded", stage="已完成",
                        created_at="2026-01-01 10:00:00", finished_at="2026-01-01 10:00:11")]})
                if path == "/api/runs":
                    return route.fulfill(json={"experiments":runs, "runs_dir":folder})
                if path.startswith("/api/"):
                    return route.fulfill(json={})
                return route.continue_()
            page.context.route("**/*", respond)

            def aligned(selector, expected):
                coords = page.locator(selector).evaluate_all(
                    "els => els.filter(e=>e.offsetWidth>0).map(e=>e.getBoundingClientRect().left)")
                assert len(coords) == expected, (selector, coords)
                assert max(coords) - min(coords) <= 0.5, (selector, coords)

            for route in ("overview", "compare"):
                page.goto(local_site + "/#/" + route, wait_until="networkidle")
                expect(page.locator(".history-row" if route == "overview" else ".compare-item")).to_have_count(5)
                for width in (1440, 1366, 1151, 1024, 881, 820, 1920):
                    page.set_viewport_size({"width":width,"height":900})
                    page.evaluate("() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
                    if route == "overview":
                        for col in (".history-count", ".history-label", ".run-state .pill:first-child", "> .ui-icon:last-child"):
                            aligned(".history-row " + col, 5)
                        aligned(".history-row [data-testid=test-outcome]", 2)
                    else:
                        for col in (".choice-name", ".choice-role", ".choice-score", ".choice-cover"):
                            aligned(".compare-item " + col, 5)
                    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

            # A label may fit in a split pane but wrap in the regular table.
            page.goto(local_site + "/#/jobs", wait_until="domcontentloaded")
            log = page.locator(".task-list tbody tr").first.get_by_role("button", name="日志", exact=True)
            expect(log).to_be_visible(timeout=4000)
            for width, height in ((881,820),(960,600),(1366,768),(1440,512)):
                page.set_viewport_size({"width":width, "height":height})
                page.wait_for_function("""() => {
                    const nav=document.querySelector('nav.nav-group')
                    const item=nav.querySelector('[aria-current="page"]').getBoundingClientRect()
                    const view=nav.getBoundingClientRect()
                    return item.bottom <= view.bottom+1 && item.top >= view.top-1 &&
                      (innerHeight<650 || nav.scrollHeight <= nav.clientHeight+1)
                }""", timeout=2000)
                assert log.evaluate("""b => {
                    const text = document.createRange()
                    text.selectNodeContents(b)
                    return text.getClientRects().length === 1 && b.scrollWidth <= b.clientWidth
                }""")
            page.goto(local_site + "/#/experiments", wait_until="domcontentloaded")
            all_visible = page.get_by_role("checkbox", name="选择本组实验 未分组", exact=True)
            expect(all_visible).to_be_visible(timeout=4000)
            all_visible.check()
            expect(page.locator("tr.clickable input:checked")).to_have_count(len(runs))
            all_visible.uncheck()
            expect(page.locator("tr.clickable input:checked")).to_have_count(0)
            page.get_by_label("完整指标", exact=True).check(timeout=4000)
            grid = page.locator(".experiment-table:not(.is-compact)").first
            expect(grid).to_be_visible(timeout=4000)
            for width in (820, 881, 1024, 1152, 1280, 1366, 1440, 1920):
                page.set_viewport_size({"width":width, "height":900})
                assert grid.evaluate("""async grid => {
                    await new Promise(resolve => requestAnimationFrame(resolve))
                    const row=grid.querySelector('tbody tr')
                    const text=document.createRange()
                    text.selectNodeContents(row.querySelector('.role-cell .pill'))
                    if (text.getClientRects().length!==1 || grid.scrollWidth>grid.clientWidth+1) return false
                    const box=grid.getBoundingClientRect()
                    return [...row.cells].every(el => {
                        const rect=el.getBoundingClientRect()
                        return rect.width>0 && rect.left>=box.left && rect.right<=box.right &&
                          el.scrollWidth<=el.clientWidth+1
                    })
                }"""), width
            assert not errors
        finally:
            browser.close()
