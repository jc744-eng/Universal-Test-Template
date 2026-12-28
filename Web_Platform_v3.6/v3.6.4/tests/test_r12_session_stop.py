"""R12 offline verification: generic session attribution, two-step stop confirmation,
delayed balance settlement, ledger locking, network drops, RUN3 uncertainty, and recovery.
All portals, accounts, cards, balances, and projects are synthetic and intercepted offline.
"""
import json
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import app as web, attended as a, managed, point_ledger as pl, portal
from backend.config import TEMPLATE_DIR
from backend.deploy_spec import Denied
from test_attended import CHOICE, PROJECT
from test_entries import local_site
from test_managed import CARD, OWNER, QUOTE, SETTINGS, SITE, policy as base_policy

TWO_STEP_SITE = "https://campus-two-step.invalid"
TWO_STEP_CARD = dict(resource="gpu", accelerator="card_x", name="DemoGPU", capacity=8 * 2**30, label="8 GiB")
TWO_STEP_OWNER = portal.fingerprint("campus_user")


def two_step_policy(**overrides):
    data = dict(
        site=TWO_STEP_SITE,
        account_sha256=TWO_STEP_OWNER,
        rate=2,
        expires=int(time.time()) + 3600,
        hard_total=True,
        enforced_minutes=True,
        exclusive_default=True,
        evidence="simulated two-step contract",
        status="ACTIVE",
        stop_button="Stop My Server",
        stop_confirm_button="Stop Server",
        count_on_complete=True,
        resource="gpu",
        accelerator="card_x",
    )
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# 1. Generic policy validation & default-off guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("field,value", [
    ("count_on_complete", 1),
    ("count_on_complete", "true"),
    ("count_on_complete", None),
    ("stop_confirm_button", "Launch Server"),
    ("stop_confirm_button", ""),
    ("stop_confirm_button", 123),
    ("unknown_extra_key", True),
])
def test_policy_rejects_invalid_r12_fields(field, value):
    bad = two_step_policy(**{field: value})
    with pytest.raises(Denied):
        portal.verify(bad)


def test_policy_accepts_optional_r12_fields_and_default_off(monkeypatch):
    p = two_step_policy()
    portal.verify(p)
    monkeypatch.setattr(portal, "policy", None)
    assert not portal.coverage(TWO_STEP_SITE, TWO_STEP_CARD, dict(minutes=10, cost=20, balance=1095), TWO_STEP_OWNER)


# ---------------------------------------------------------------------------
# 2. Unique session binding (count_on_complete, non-first-row, prior_starts, sid)
# ---------------------------------------------------------------------------

def test_binding_count_on_complete_and_session_id():
    now = time.time()
    t_new = datetime.fromtimestamp(now, timezone.utc).isoformat()
    t_old = "2020-01-01T00:00:00+00:00"
    rec = (TWO_STEP_OWNER, 49, [(t_new, "card_x", "ACTIVE", "sess-99")])

    # count_on_complete=True expects total_sessions == before (49) during active runtime.
    start, sid = portal.bind_session(
        rec, TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE",
        count_on_complete=True, prior_starts={t_old},
    )
    assert start == t_new and sid == "sess-99"

    # Unexpected total_sessions increment while active on count_on_complete=True site is rejected.
    with pytest.raises(Denied):
        portal.bind_session(
            (TWO_STEP_OWNER, 50, [(t_new, "card_x", "ACTIVE", "sess-99")]),
            TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE", count_on_complete=True,
        )

    # Pre-existing start_time in prior_starts is rejected even within launch window.
    with pytest.raises(Denied):
        portal.bind_session(
            rec, TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE",
            count_on_complete=True, prior_starts={t_new},
        )

    # Replacement session with different session_id is rejected.
    with pytest.raises(Denied):
        portal.bind_session(
            (TWO_STEP_OWNER, 49, [(t_new, "card_x", "ACTIVE", "sess-100")]),
            TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE",
            count_on_complete=True, expected_start=t_new, expected_id="sess-99",
        )

    # Fuzzy status or wrong case is rejected.
    for bad_status in ("RUNNING", "active", "ACTIVE_ISH"):
        with pytest.raises(Denied):
            portal.bind_session(
                (TWO_STEP_OWNER, 49, [(t_new, "card_x", bad_status, "sess-99")]),
                TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE", count_on_complete=True,
            )

    # Multiple active sessions are always rejected (never pick first row).
    t_other = datetime.fromtimestamp(now + 0.5, timezone.utc).isoformat()
    with pytest.raises(Denied):
        portal.bind_session(
            (TWO_STEP_OWNER, 49, [(t_new, "card_x", "ACTIVE", "s1"), (t_other, "card_x", "ACTIVE", "s2")]),
            TWO_STEP_OWNER, 49, "card_x", now, "ACTIVE", count_on_complete=True,
        )


def test_inspect_stats_allows_zero_total_with_one_active_row():
    from contextlib import nullcontext
    t_now = datetime.now(timezone.utc).isoformat()
    payload = dict(
        username="campus_user",
        total_sessions=0,
        recent_sessions=[dict(id="s-0", start_time=t_now, end_time=None, accelerator_type="card_x", status="ACTIVE")],
    )

    class FakePage:
        url = TWO_STEP_SITE + "/hub/home"
        main_frame = object()

        def expect_response(self, *args, **kwargs):
            return nullcontext(NS(value=NS(status=200, body=lambda: json.dumps(payload).encode(), frame=self.main_frame)))

        def get_by_role(self, *args, **kwargs):
            return self

        def click(self):
            pass

    orig_id = portal.identify
    portal.identify = lambda *_: TWO_STEP_OWNER
    try:
        info = portal.inspect_stats(FakePage(), TWO_STEP_SITE)
        assert info["count"] == 0 and info["active"] == [(t_now, "card_x", "ACTIVE", "s-0")]
    finally:
        portal.identify = orig_id


def test_inspect_stats_rejects_conflicting_ids():
    from contextlib import nullcontext
    t_now = datetime.now(timezone.utc).isoformat()
    payload = dict(
        username="campus_user",
        total_sessions=1,
        recent_sessions=[dict(id="a", session_id="b", start_time=t_now, end_time=None,
                              accelerator_type="card_x", status="ACTIVE")],
    )

    class FakePage:
        url = TWO_STEP_SITE + "/hub/home"
        main_frame = object()

        def expect_response(self, *args, **kwargs):
            return nullcontext(NS(value=NS(status=200, body=lambda: json.dumps(payload).encode(), frame=self.main_frame)))

        def get_by_role(self, *args, **kwargs):
            return self

        def click(self):
            pass

    orig_id = portal.identify
    portal.identify = lambda *_: TWO_STEP_OWNER
    try:
        with pytest.raises(Denied):
            portal.inspect_stats(FakePage(), TWO_STEP_SITE)
    finally:
        portal.identify = orig_id


# ---------------------------------------------------------------------------
# 3. Full two-step portal simulator (count_on_complete + modal Stop Server + delayed balance)
# ---------------------------------------------------------------------------

def make_two_step_site(events):
    """Generic portal mock reproducing:
    - ACTIVE row appears in recent_sessions (NOT at index 0) while total_sessions stays at before;
    - Stop My Server opens a confirmation dialog containing Stop Server;
    - total_sessions increments ONLY after Stop Server is confirmed;
    - Optional delayed balance (balance stays at opening right after stop);
    - Configurable fault injections for two-step stop, pre-existing active rows, and network drops.
    """
    def mock(pw):
        browser = pw.chromium.launch(headless=True, args=["--disable-background-networking"])
        original = browser.new_context

        def new(**kwargs):
            context = original(**kwargs)

            def handle(route):
                req = route.request
                if not req.url.startswith(TWO_STEP_SITE + "/hub/") or req.method != "GET":
                    return route.abort()
                if events.get("drop_network"):
                    return route.abort()
                name = req.url.split("/")[-1]
                nav = '<nav><ul><li>campus_user <button>Change Password</button><button>Logout</button></li></ul></nav>'
                if name == "home" and not events["opened"]:
                    events["opened"] = True
                    html = nav + """<script>history.replaceState({},'', '/hub/spawn?resource=gpu')
                    fetch('/hub/api/resources');fetch('/hub/api/accelerators')</script>
                    <input id="gpu" type="radio" checked>
                    <aside>
                    <div class="sidebar-gpu-card selected"><input type="radio" checked class="sidebar-gpu-radio">
                    <div class="sidebar-gpu-name">DemoGPU</div>
                    <div class="sidebar-gpu-desc">GenX | Compute Units 16 | 8GiB LPDDR5X</div></div>
                    <select id="gpu-count" disabled><option value="1">1 GPU</option></select>
                    <input class="sidebar-runtime-input" type="number" min="10" max="60" step="5" value="10">
                    <p>Est. cost: <strong>20</strong> · Remaining: 1075</p>
                    <button onclick="fetch('/hub/begin').then(openLab)">Launch Server</button>
                    <p>Quota: 1095</p>
                    <code>SITE/hub/spawn?resource=gpu&amp;accelerator=card_x&amp;gpu_count=1</code></aside><script>
                    function openLab() {
                      history.replaceState({},'', '/user/campus_user/lab/tree/personal/FOLDER')
                      document.body.innerHTML='<div class="jp-BreadCrumbs"><span data-path="/">home</span><span data-path="personal/FOLDER">FOLDER</span></div><div style="height:70px" class="jp-DirListing"></div><button>Upload Files</button><input type="file" hidden>'
                      const f=document.querySelector('input')
                      document.querySelector('button').onclick=()=>f.click()
                      f.onchange=async()=>{
                        const book=JSON.parse(await f.files[0].text())
                        const project=JSON.parse(atob(book.metadata.utt_project))
                        if(project.function!=='triple') return
                        const key=book.cells[1].source[1].match(/'job': '([a-f0-9]+)'/)[1]
                        const btn=document.createElement('button')
                        document.querySelector('.jp-DirListing').appendChild(btn)
                        btn.textContent=f.files[0].name
                        btn.ondblclick=()=>{
                          history.replaceState({},'',location.pathname+'/'+f.files[0].name)
                          document.body.innerHTML='<div class="jp-Notebook"><pre class="jp-OutputArea-output"></pre><div class="jp-Stdin">RUN3<input></div></div>'
                          const out=document.querySelector('pre'),input=document.querySelector('input')
                          const signal=s=>out.textContent+='UTT6 '+key+' '+s+'\\n'
                          signal('ready '+'e'.repeat(40)+' mit 34567 8589934592 8000000000 2000000000')
                          input.onkeydown=e=>{
                            if(e.key==='Enter' && input.value==='RUN3'){
                              signal('running')
                              signal('row 1 3 3 3 4');signal('row 2 4 4 4 4');signal('row 3 2 3 3 4');signal('completed')
                            }
                          }
                        }
                      }
                    }
                    </script>"""
                    if events.get("warning"):
                        html = "<div>Cluster at capacity</div>" + html
                    html = html.replace("SITE", TWO_STEP_SITE).replace("FOLDER", a._current.window.folder)
                    return route.fulfill(content_type="text/html; charset=utf-8", body="<html><body>" + html + "</body></html>")

                if name == "home":
                    if events.get("drop_home"):
                        return route.abort()
                    mode = events.get("stop_mode", "modal")
                    if events.get("fuzzy_stopped_with_button"):
                        status = '<span>Stopped</span><button>Stop My Server</button>'
                    elif events["running"]:
                        if mode == "modal":
                            status = (
                                '<button id="first-stop" onclick="fetch(\'/hub/stop-open\').then(()=>document.getElementById(\'dlg\').style.display=\'block\')">Stop My Server</button>'
                                '<div id="dlg" role="dialog" style="display:none"><p>Confirm stop?</p>'
                                '<button>Cancel</button>'
                                '<button onclick="fetch(\'/hub/stop-confirm\')">Stop Server</button></div>'
                            )
                        elif mode == "no_modal":
                            status = '<button onclick="fetch(\'/hub/stop-open\')">Stop My Server</button>'
                        elif mode == "duplicate_modal":
                            status = (
                                '<button onclick="fetch(\'/hub/stop-open\').then(()=>document.getElementById(\'dlg\').style.display=\'block\')">Stop My Server</button>'
                                '<div id="dlg" role="dialog" style="display:none">'
                                '<button onclick="fetch(\'/hub/stop-confirm\')">Stop Server</button>'
                                '<button onclick="fetch(\'/hub/stop-confirm\')">Stop Server</button></div>'
                            )
                        elif mode == "same_label_no_dialog":
                            status = '<button onclick="fetch(\'/hub/stop-open\')">Stop Server</button>'
                        elif mode == "pre_existing_confirm":
                            status = (
                                '<button onclick="fetch(\'/hub/stop-open\')">Stop My Server</button>'
                                '<button onclick="fetch(\'/hub/stop-confirm\')">Stop Server</button>'
                            )
                        elif mode == "duplicate_stop_button":
                            status = (
                                '<button onclick="fetch(\'/hub/stop-open\')">Stop My Server</button>'
                                '<button onclick="fetch(\'/hub/stop-open\')">Stop My Server</button>'
                            )
                        else:
                            status = '<button onclick="fetch(\'/hub/stop-confirm\')">Stop My Server</button>'
                    else:
                        status = "<span>Stopped</span>"
                    quota = '<span class="lb-quota-inline"> · Quota: ' + str(events["balance"]) + " min remaining</span>"
                    return route.fulfill(
                        content_type="text/html; charset=utf-8",
                        body=nav + status + quota + '<button onclick="fetch(\'/hub/api/stats/me\')">Usage</button>',
                    )

                if name == "begin":
                    events["start"] += 1
                    events["running"] = True
                    events["start_time"] = datetime.now(timezone.utc).isoformat()
                    events["session_id"] = f"sess-{events['start']}"
                    return route.fulfill(body="OK")

                if name == "stop-open":
                    events["stop_open"] += 1
                    if events.get("replace_before_confirm"):
                        events["start_time"] = datetime.fromtimestamp(time.time() + 1, timezone.utc).isoformat()
                        events["session_id"] = "sess-replaced"
                    return route.fulfill(body="OK")

                if name == "stop-confirm":
                    events["stop_confirm"] += 1
                    events["running"] = False
                    events["completed"] += 1
                    return route.fulfill(body="OK")

                if name == "me":
                    if events.get("drop_stats"):
                        return route.abort()
                    rows = [dict(
                        id="sess-old",
                        start_time="2020-02-01T01:00:00Z",
                        end_time="2020-02-01T01:12:00Z",
                        accelerator_type="old_card",
                        status="COMPLETED",
                    )]
                    if events.get("preexisting_active"):
                        rows.append(dict(
                            id="sess-pre",
                            start_time="2025-01-01T01:00:00Z",
                            end_time=None,
                            accelerator_type="card_x",
                            status="ACTIVE",
                        ))
                    if events["running"]:
                        # Intentionally NOT at index 0 to prove no first-row reliance.
                        rows.append(dict(
                            id=events["session_id"],
                            start_time=events["start_time"],
                            end_time=None,
                            accelerator_type="card_x",
                            status="ACTIVE",
                        ))
                    elif events["completed"]:
                        rows.append(dict(
                            id=events["session_id"],
                            start_time=events["start_time"],
                            end_time=datetime.now(timezone.utc).isoformat(),
                            accelerator_type="card_x",
                            status="COMPLETED",
                        ))
                    total = events["base_sessions"] + events["completed"]
                    return route.fulfill(json=dict(username="campus_user", total_sessions=total, recent_sessions=rows))

                if name == "resources":
                    return route.fulfill(json=dict(acceleratorKeys=["card_x"], resources=[
                        dict(key="gpu", metadata=dict(accelerator="GPU", resourceType="notebook", acceleratorKeys=["card_x"]),
                             requirements={"vendor/gpu": "1"})]))

                if name == "accelerators":
                    return route.fulfill(json={"accelerators": {
                        "card_x": {"name": "DemoGPU", "description": "GenX | Compute Units 16 | 8GiB LPDDR5X"}}})

                route.abort()

            context.route("**/*", handle)
            return context

        browser.new_context = new
        return browser

    return mock


def test_two_step_stop_count_on_complete_and_delayed_balance(local_site, monkeypatch, tmp_path):
    """Full browser end-to-end: ACTIVE row with unchanged total_sessions until completed,
    two-step Stop My Server -> Stop Server modal, delayed balance kept open on auto settle,
    early manual checkout preserved + delayed recheck appended without overwriting original."""
    monkeypatch.setattr(pl, "database", lambda: tmp_path / "r12.sqlite3")
    monkeypatch.setattr(managed, "marker", lambda: tmp_path / "pending.json")
    monkeypatch.setattr(portal, "policy", two_step_policy())
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)

    events = dict(opened=False, start=0, stop_open=0, stop_confirm=0, completed=0,
                  running=False, base_sessions=49, balance=1095)
    monkeypatch.setattr(a, "launch", make_two_step_site(events))

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--disable-background-networking"])
        page = b.new_page(viewport={"width": 1350, "height": 2300}, service_workers="block")
        page.on("dialog", lambda d: d.accept())
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith((local_site + "/", "blob:")) else r.abort())
        from legacy_check import mount_legacy
        mount_legacy(page,local_site)
        view = page.get_by_test_id("deployment")
        btn = lambda s: view.get_by_role("button", name=s, exact=True)

        view.get_by_test_id("legacy-cloud-modes").locator("> summary").click()
        view.get_by_label("AUP 站点").fill(TWO_STEP_SITE)
        btn("打开官网登录窗口").click()
        expect(btn("关闭专用窗口")).to_be_visible()
        page.wait_for_timeout(650)

        btn("读取 AUP 显存并筛选").click()
        view.get_by_label("运行配置").select_option("0")
        view.get_by_label("项目源文件").set_input_files(
            dict(name="maths.py", mimeType="text/plain", buffer=PROJECT["files"]["maths.py"].encode()))
        view.get_by_label("被测函数").fill("triple")
        view.get_by_label("行为与边界条件").fill(PROJECT["requirements"])
        view.get_by_label("Hugging Face 模型 ID").fill(CHOICE["repo"])
        view.get_by_label("我有权发送", exact=False).check()
        btn("开机前检查项目").click()
        view.get_by_label("整场时长").fill("10")
        view.get_by_label("积分上限").fill("25")
        btn("读取官网报价").click()
        view.get_by_label("我已核实本人独占账号", exact=False).check()

        btn("确认开机并在结束后自动停机").click()
        section = view.get_by_test_id("lifecycle")
        expect(section).to_contain_text("本人工作区已就绪", timeout=15000)
        # While ACTIVE, total_sessions has NOT incremented yet (still 49).
        assert events["start"] == 1 and events["completed"] == 0 and events["running"]
        assert a._current.window.managed.before == 49
        assert a._current.window.managed.session_id == "sess-1"

        btn("发送项目到本人 AUP").click()
        view.get_by_label("已核对本人实例").check(timeout=17000)
        btn("确认下载并运行三实践").click()

        # Stop requires BOTH Stop My Server and modal Stop Server, then total_sessions -> 50.
        expect(section).to_contain_text("官网已两次确认停止", timeout=22000)
        assert events["stop_open"] == 1 and events["stop_confirm"] == 1
        assert events["completed"] == 1 and not events["running"]
        assert not managed.marker().exists()

        # Balance is STILL 1095 (delayed settlement): auto settle must NOT close with net=0!
        expect(section).to_contain_text("延迟结算")
        scope = pl.bucket(TWO_STEP_SITE, TWO_STEP_OWNER)
        rows = pl.ledger(scope)
        assert len(rows) == 1 and rows[0]["closing"] is None and rows[0]["net"] is None and rows[0]["declared"] is None

        # Early manual checkout while balance is still 1095 records closing=1095, net=0.
        box = view.get_by_test_id("points")
        btn("停机后核对余额").click()
        expect(box).to_contain_text("暂未变化")
        expect(btn("补采余额")).to_be_visible()

        # Portal later settles to 1093: recheck appends without overwriting original closing=1095.
        events["balance"] = 1093
        btn("补采余额").click()
        expect(box).to_contain_text("补采 1093")
        expect(box).to_contain_text("补采 净减 2 积分")
        with page.expect_download() as dl:
            btn("导出积分记录").click()
        exported = json.loads(dl.value.path().read_bytes())
        row = exported["rows"][0]
        assert row["opening"] == 1095 and row["closing"] == 1095 and row["net"] == 0 and row["declared"] is None
        assert len(row["rechecks"]) == 1 and row["rechecks"][0]["balance"] == 1093 and row["rechecks"][0]["net"] == 2
        assert "campus_user" not in json.dumps(exported) and not errors

        view.screenshot(path=str(TEMPLATE_DIR / "evidence/r12-two-step-delayed.png"))
        btn("关闭专用窗口").click()
        expect(btn("打开官网登录窗口")).to_be_visible()
        b.close()


# ---------------------------------------------------------------------------
# 4. Two-step stop failure modes & anti-mis-stop protection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stop_mode,replace_before_confirm", [
    ("modal", True),                 # Instance replaced between Stop My Server & Stop Server
    ("no_modal", False),             # Modal never appears
    ("duplicate_modal", False),      # Two identical Stop Server buttons in modal
    ("same_label_no_dialog", False), # Same label without dialog container
    ("pre_existing_confirm", False), # Unrelated visible Stop Server outside modal
    ("duplicate_stop_button", False),# Two Stop My Server buttons on /hub/home
])
def test_two_step_stop_aborts_safely_on_ambiguity(monkeypatch, tmp_path, stop_mode, replace_before_confirm):
    monkeypatch.setattr(managed, "marker", lambda: tmp_path / "pending.json")
    events = dict(
        opened=True, start=1, stop_open=0, stop_confirm=0, completed=0, running=True,
        base_sessions=49, balance=1095, start_time=datetime.now(timezone.utc).isoformat(),
        session_id="sess-1", stop_mode=stop_mode, replace_before_confirm=replace_before_confirm,
    )
    stop_label = "Stop Server" if stop_mode == "same_label_no_dialog" else "Stop My Server"
    with sync_playwright() as pw:
        browser = make_two_step_site(events)(pw)
        try:
            ctx = browser.new_context()
            win = a.Window(TWO_STEP_SITE)
            win.context = ctx
            m = win.managed
            m.attempt = True
            m.state = "working"
            m.owner = TWO_STEP_OWNER
            m.before = 49
            m.since = time.time() - 1
            m.status = "ACTIVE"
            m.stop_button = stop_label
            m.stop_confirm_button = "Stop Server"
            m.count_on_complete = True
            m.card = TWO_STEP_CARD
            m.started = events["start_time"]
            m.session_id = "sess-1"
            m.number = "a" * 24
            managed.persist(managed.marker(), dict(id=m.number, submitted=int(m.since), minutes=10,
                                                   owner=m.owner, before=49, site_hash=portal.fingerprint(TWO_STEP_SITE)))
            with pytest.raises(Exception):
                m.finish()
            # Never clicked Stop Server on any ambiguous/replaced state!
            assert events["stop_confirm"] == 0
            assert m.state == "uncertain" and not m.stop_confirmed
            assert m.stop_sent == (stop_mode != "duplicate_stop_button")
            if stop_mode == "duplicate_stop_button":
                assert events["stop_open"] == 0
            assert managed.marker().exists()
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 5. Pre-existing instance, fuzzy Stopped text, and cluster-busy isolation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["preexisting_active", "fuzzy_stopped_with_button"])
def test_preexisting_instance_blocks_launch_and_manual_checkout(monkeypatch, tmp_path, fault):
    monkeypatch.setattr(pl, "database", lambda: tmp_path / "pre.sqlite3")
    events = dict(opened=True, start=0, stop_open=0, stop_confirm=0, completed=0,
                  running=False, base_sessions=10, balance=1095, **{fault: True})
    with sync_playwright() as pw:
        browser = make_two_step_site(events)(pw)
        try:
            ctx = browser.new_context()
            with pytest.raises(Denied):
                portal.stopped(ctx, TWO_STEP_SITE)
            if fault == "fuzzy_stopped_with_button":
                win = a.Window(TWO_STEP_SITE)
                win.context = ctx
                with pytest.raises(Denied):
                    pl.observe(win, True)
        finally:
            browser.close()


def test_cluster_busy_blocks_auto_allows_manual_without_launch(local_site, monkeypatch, tmp_path):
    monkeypatch.setattr(pl, "database", lambda: tmp_path / "busy.sqlite3")
    monkeypatch.setattr(managed, "marker", lambda: tmp_path / "pending.json")
    monkeypatch.setattr(portal, "policy", two_step_policy())
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    events = dict(opened=False, start=0, stop_open=0, stop_confirm=0, completed=0,
                  running=False, base_sessions=49, balance=1095, warning=True)
    monkeypatch.setattr(a, "launch", make_two_step_site(events))
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--disable-background-networking"])
        page = b.new_page(viewport={"width": 1350, "height": 2000}, service_workers="block")
        page.on("dialog", lambda d: d.accept())
        page.set_default_timeout(12000)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith((local_site + "/", "blob:")) else r.abort())
        from legacy_check import mount_legacy
        mount_legacy(page,local_site)
        view = page.get_by_test_id("deployment")
        btn = lambda s: view.get_by_role("button", name=s, exact=True)
        view.get_by_test_id("legacy-cloud-modes").locator("> summary").click()
        view.get_by_label("AUP 站点").fill(TWO_STEP_SITE)
        btn("打开官网登录窗口").click()
        page.wait_for_timeout(650)
        btn("读取 AUP 显存并筛选").click()
        view.get_by_label("运行配置").select_option("0")
        view.get_by_label("项目源文件").set_input_files(
            dict(name="maths.py", mimeType="text/plain", buffer=PROJECT["files"]["maths.py"].encode()))
        view.get_by_label("被测函数").fill("triple")
        view.get_by_label("行为与边界条件").fill(PROJECT["requirements"])
        view.get_by_label("Hugging Face 模型 ID").fill(CHOICE["repo"])
        view.get_by_label("我有权发送", exact=False).check()
        btn("开机前检查项目").click()
        view.get_by_label("整场时长").fill("10")
        view.get_by_label("积分上限").fill("25")
        btn("读取官网报价").click()
        expect(view.get_by_test_id("lifecycle")).to_contain_text("禁止自动提交")
        assert a._current.window.managed.offer is None
        # Manual recording still allowed and NEVER launches a server.
        btn("手动开机前记账").click()
        expect(btn("停机后核对余额")).to_be_visible()
        assert events["start"] == 0 and not managed.marker().exists()
        btn("关闭专用窗口").click()
        b.close()


# ---------------------------------------------------------------------------
# 6. Network drop, timeout, duplicate launch, and uncertain RUN3 protection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("phase", ["starting", "finish", "stopping"])
def test_network_drop_and_timeout_enter_uncertain_preserving_marker(monkeypatch, tmp_path, phase):
    marker_path = tmp_path / "pending.json"
    monkeypatch.setattr(managed, "marker", lambda: marker_path)
    events = dict(opened=True, start=1, stop_open=0, stop_confirm=0, completed=0,
                  running=True, base_sessions=49, balance=1095,
                  start_time=datetime.now(timezone.utc).isoformat(), session_id="sess-1",
                  drop_network=True)
    with sync_playwright() as pw:
        browser = make_two_step_site(events)(pw)
        try:
            ctx = browser.new_context()
            win = a.Window(TWO_STEP_SITE)
            win.context = ctx
            m = win.managed
            m.attempt = True
            m.owner = TWO_STEP_OWNER
            m.before = 49
            m.since = time.time() - 10
            m.zero = time.monotonic() - 100
            m.end = time.monotonic() + 300
            m.status = "ACTIVE"
            m.stop_button = "Stop My Server"
            m.stop_confirm_button = "Stop Server"
            m.count_on_complete = True
            m.card = TWO_STEP_CARD
            m.started = events["start_time"]
            m.session_id = "sess-1"
            m.number = "b" * 24
            managed.persist(marker_path, dict(id=m.number, submitted=int(m.since), minutes=10,
                                              owner=m.owner, before=49, site_hash=portal.fingerprint(TWO_STEP_SITE)))
            if phase == "starting":
                m.state = "starting"
                m.tick()
                assert m.state == "uncertain" and not m.stop_sent
            elif phase == "finish":
                m.state = "working"
                m.cancel = True
                m.tick()
                assert m.state == "uncertain" and not m.stop_sent
            else:
                m.state = "stopping"
                m.verify_until = time.monotonic() - 1
                m.tick()
                assert m.state == "uncertain"
            assert marker_path.exists()
        finally:
            browser.close()


def test_uncertain_run3_cannot_be_resubmitted():
    """If pressing Enter on RUN3 fails/times out, confirmed stays True and retries are blocked."""
    win = a.Window(TWO_STEP_SITE)
    win.sent = True
    preview = dict(state="ready", commit="e" * 40, license="mit", size=1, total=2, free=2, required=1)
    fills, presses = [], []

    class FlakyInput:
        def count(self):
            return 1

        def input_value(self, **kw):
            return ""

        def fill(self, val, **kw):
            fills.append(val)

        def press(self, key, **kw):
            presses.append(key)
            raise TimeoutError("disconnected right after Enter")

    class FakeBox:
        def count(self):
            return 1

        def inner_text(self, **kw):
            return "确认请输入 RUN3"

        def locator(self, _):
            return FlakyInput()

    class FakePanel:
        def locator(self, _):
            return FakeBox()

    win.output = lambda: (FakePanel(), dict(preview))
    with pytest.raises(TimeoutError):
        win.handle("run", dict(preview=preview))
    assert win.confirmed is True and fills == ["RUN3"] and presses == ["Enter"]

    # Second attempt MUST be rejected before touching the input again!
    with pytest.raises(Denied):
        win.handle("run", dict(preview=preview))
    assert fills == ["RUN3"] and presses == ["Enter"]


def test_launch_click_failure_blocks_duplicate_launch(monkeypatch, tmp_path):
    marker_path = tmp_path / "pending.json"
    monkeypatch.setattr(managed, "marker", lambda: marker_path)
    monkeypatch.setattr(pl, "database", lambda: tmp_path / "dup.sqlite3")
    monkeypatch.setattr(portal, "policy", base_policy())
    monkeypatch.setattr(portal, "stopped", lambda *_: (OWNER, 1))
    monkeypatch.setattr(portal, "identify", lambda *_: OWNER)
    monkeypatch.setattr(portal, "read_quote", lambda *_: QUOTE)
    clicks = []

    class FailingButton:
        def locator(self, *a):
            return self

        def get_by_role(self, *a, **kw):
            return self

        def click(self, **kw):
            clicks.append(1)
            raise TimeoutError("click outcome unknown")

    page = FailingButton()
    win = a.Window(SITE)
    win.context = NS(pages=[page])
    win.catalog = ({}, page, 0, SITE)
    monkeypatch.setattr(win, "inventory", lambda: dict(cards=[CARD], ttl=200))
    m = win.managed
    m.offer = (page, OWNER, QUOTE, CARD, SETTINGS, time.monotonic() + 60, "t1")
    res = m.launch(dict(authorize=True, ticket="t1", settings=SETTINGS))
    assert res["phase"] == "uncertain" and clicks == [1] and marker_path.exists()
    # Second launch MUST be blocked.
    with pytest.raises(Denied):
        m.launch(dict(authorize=True, ticket="t1", settings=SETTINGS))
    assert clicks == [1]


# ---------------------------------------------------------------------------
# 7. SQLite ledger locking (manual ops + managed rollback under lock)
# ---------------------------------------------------------------------------

def test_ledger_lock_raises_clean_denied_preserving_history(monkeypatch, tmp_path):
    db_path = tmp_path / "locked.sqlite3"
    monkeypatch.setattr(pl, "database", lambda: db_path)
    scope = pl.bucket(SITE, OWNER)
    pl.ledger(scope, create=("seed", "manual", CARD, QUOTE))
    pl.ledger(scope, close=("seed", 90))

    blocker = sqlite3.connect(db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        for kw in (
            dict(create=("s2", "manual", CARD, QUOTE)),
            dict(recheck=("seed", 88)),
            dict(declare=("seed", 10)),
        ):
            with pytest.raises(Denied, match="锁定"):
                pl.ledger(scope, **kw)
    finally:
        blocker.rollback()
        blocker.close()

    rows = pl.ledger(scope)
    assert len(rows) == 1 and rows[0]["closing"] == 90 and rows[0]["net"] == 10


def test_managed_rollback_under_ledger_lock_never_clicks_launch(monkeypatch, tmp_path):
    db_path = tmp_path / "rb_lock.sqlite3"
    marker_path = tmp_path / "pending.json"
    monkeypatch.setattr(pl, "database", lambda: db_path)
    monkeypatch.setattr(managed, "marker", lambda: marker_path)
    monkeypatch.setattr(portal, "policy", base_policy())
    monkeypatch.setattr(portal, "stopped", lambda *_: (OWNER, 0))
    monkeypatch.setattr(portal, "identify", lambda *_: OWNER)
    monkeypatch.setattr(portal, "read_quote", lambda *_: QUOTE)
    now = [0]
    monkeypatch.setattr(managed, "time", NS(monotonic=lambda: now[0], time=time.time))
    clicks = []
    blocker = sqlite3.connect(db_path)

    class Page:
        def locator(self, *a):
            return self

        def get_by_role(self, *a, **kw):
            return self

        def click(self, **kw):
            clicks.append(1)

    page = Page()
    win = a.Window(SITE)
    win.context = NS(pages=[page])
    win.catalog = ({}, page, 0, SITE)
    monkeypatch.setattr(win, "inventory", lambda: dict(cards=[CARD], ttl=200))
    m = win.managed
    m.offer = (page, OWNER, QUOTE, CARD, SETTINGS, 60, "t-rb")

    orig_record = pl.record

    def record_then_expire_and_lock(mgr):
        orig_record(mgr)
        now[0] = 80  # expires quote right after opening ledger write
        blocker.execute("BEGIN IMMEDIATE")  # locks DB so withdraw rollback also fails

    monkeypatch.setattr(pl, "record", record_then_expire_and_lock)
    try:
        with pytest.raises(Denied, match="未申请算力"):
            m.launch(dict(authorize=True, settings=SETTINGS, ticket="t-rb"))
        assert clicks == [] and not m.attempt and not marker_path.exists()
    finally:
        blocker.rollback()
        blocker.close()
    # Unwithdrawn opening record still exists and blocks new launches until reviewed.
    scope = pl.bucket(SITE, OWNER)
    assert len(pl.ledger(scope)) == 1 and pl.ledger(scope)[0]["closing"] is None


# ---------------------------------------------------------------------------
# 8. Restart recovery (reconcile) with prior_starts & accelerator verification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case,expected_ok", [
    ("matching_completed", True),
    ("never_spawned", True),
    ("wrong_accelerator", False),
    ("only_prior_start", False),
    ("before_expiry", False),
])
def test_reconcile_verifies_session_match(monkeypatch, tmp_path, case, expected_ok):
    marker_path = tmp_path / "pending.json"
    monkeypatch.setattr(managed, "marker", lambda: marker_path)
    submitted = int(time.time()) - (10 if case == "before_expiry" else 1500)
    t_prior = "2020-01-01T00:00:00+00:00"
    t_new = datetime.fromtimestamp(submitted + 5, timezone.utc).isoformat()
    managed.persist(marker_path, dict(
        id="c" * 24, submitted=submitted, minutes=10, owner=TWO_STEP_OWNER, before=49,
        site_hash=portal.fingerprint(TWO_STEP_SITE), accelerator="card_x",
        count_on_complete=True, prior_starts=[t_prior],
    ))
    win = a.Window(TWO_STEP_SITE)
    win.context = NS()

    def fake_stopped(ctx, site, expected=None):
        if case == "never_spawned":
            info = dict(owner=TWO_STEP_OWNER, count=49, active=[], complete=[(t_prior, "old", None)], starts={t_prior})
        elif case == "matching_completed":
            info = dict(owner=TWO_STEP_OWNER, count=50, active=[],
                        complete=[(t_prior, "old", None), (t_new, "card_x", "s1")], starts={t_prior, t_new})
        elif case == "wrong_accelerator":
            info = dict(owner=TWO_STEP_OWNER, count=50, active=[],
                        complete=[(t_prior, "old", None), (t_new, "other_gpu", "s2")], starts={t_prior, t_new})
        else:
            info = dict(owner=TWO_STEP_OWNER, count=50, active=[],
                        complete=[(t_prior, "card_x", None)], starts={t_prior})
        portal._store_detail(ctx, info)
        return info["owner"], info["count"]

    monkeypatch.setattr(portal, "stopped", fake_stopped)
    if expected_ok:
        assert managed.reconcile(win)["checked"] is True
        assert not marker_path.exists()
        archived = json.loads((tmp_path / ("aup-checked-" + "c" * 24 + ".json")).read_bytes())
        assert archived["state"] == "checked_stopped" and archived["charge"] is None
    else:
        with pytest.raises(Denied):
            managed.reconcile(win)
        assert marker_path.exists()


def test_recheck_boundaries_and_non_overwrite(monkeypatch, tmp_path):
    monkeypatch.setattr(pl, "database", lambda: tmp_path / "recheck.sqlite3")
    scope = pl.bucket(TWO_STEP_SITE, TWO_STEP_OWNER)
    other_scope = pl.bucket(TWO_STEP_SITE, OWNER)
    q = dict(minutes=10, cost=20, balance=1095, gpu="DemoGPU")
    pl.ledger(scope, create=("r1", "manual", TWO_STEP_CARD, q))

    # Cannot recheck before initial checkout (closing IS NULL).
    with pytest.raises(Denied):
        pl.ledger(scope, recheck=("r1", 1093))

    # Initial checkout records stale 1095.
    pl.ledger(scope, close=("r1", 1095))

    # Unstable consecutive reads during handle("recheck") must refuse and append nothing.
    win = a.Window(TWO_STEP_SITE)
    seq = iter([(TWO_STEP_OWNER, 1095), (TWO_STEP_OWNER, 1093)])
    monkeypatch.setattr(pl, "observe", lambda *_: next(seq))
    with pytest.raises(Denied):
        pl.handle(win, "recheck", dict(id="r1"))
    assert "rechecks" not in pl.ledger(scope)[0]

    # Wrong scope cannot recheck.
    with pytest.raises(Denied):
        pl.ledger(other_scope, recheck=("r1", 1093))

    # Two identical reads append recheck without overwriting original closing=1095.
    monkeypatch.setattr(pl, "observe", lambda *_: (TWO_STEP_OWNER, 1093))
    out = pl.handle(win, "recheck", dict(id="r1"))
    row = out["rows"][0]
    assert row["opening"] == 1095 and row["closing"] == 1095 and row["net"] == 0
    assert row["rechecks"] == [dict(balance=1093, observed_at=row["rechecks"][0]["observed_at"], net=2)]

    # Once verified bill is declared, further recheck is refused.
    pl.ledger(scope, declare=("r1", 2))
    with pytest.raises(Denied):
        pl.ledger(scope, recheck=("r1", 1091))

