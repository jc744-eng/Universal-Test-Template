"""S4 route guidance, original file verification and isolation regressions."""
import json
import os
import threading
from types import SimpleNamespace
import pytest
from playwright.sync_api import sync_playwright, expect
from backend.environment_evidence import fingerprint
from test_directory_preview import env, local_site, directory
from test_resource_preflight import request_for


@pytest.mark.parametrize("source",["existing_service","artifact","registry","unspecified"])
def test_guidance(env,source):
    r=directory.local_preview(request_for(env,source=source))["preflight"]
    groups=r["checks"]
    instance={"capacity","queue_cancel","stop_billing"}
    assert sorted(sum(groups.values(),[]))==sorted(r["blockers"])
    if source in ("artifact","registry"):
        assert instance <= set(groups["current"])
        assert not groups["platform_only"]
    else:
        assert not instance.intersection(groups["current"])
        assert instance <= set(groups["platform_only"])
        assert r["proposal"]["adapter_fields"] is None
    assert r["status"]=="blocked" and r["can_apply"] is False
    assert len(env.events)==4


def edit_hash(doc):
    doc["sha256"]=fingerprint({k:v for k,v in doc.items() if k!="sha256"})


@pytest.mark.parametrize("source",["existing_service","artifact","registry","unspecified"])
def test_verify_browser(env,local_site,source):
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page()
        page.set_default_timeout(5000)
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        s=page.locator('section.directory')
        s.locator('select').first.select_option(env.ids['RED'])
        s.get_by_text('授权本次只读查询').click()
        s.locator('.deployment summary').click()
        d=s.locator('.deployment')
        d.locator('select').select_option(source)
        d.get_by_label('精度').fill('精度示例')
        q=s.locator('.quote')
        q.locator('input').first.fill('21')
        q.locator('input').last.fill('demo/private')
        q.get_by_role('button',name='核对配置',exact=True).click()
        box=s.locator('.preflight')
        box.locator('input').fill('42')
        box.get_by_text('复核申请条件').click()
        if source=='existing_service':
            expect(box.locator('.current')).not_to_contain_text('排队取消')
            expect(box.locator('.current')).to_contain_text('模型访问权限')
            box.locator('summary').click()
            expect(box.locator('details')).to_contain_text('排队取消')
        with page.expect_download() as download:
            box.get_by_text('下载计划与复核合并文件').click()
        raw=download.value.path().read_bytes()
        assert b'demo/private' not in raw
        s.get_by_text('清除快照').click()
        expect(box).to_have_count(0)
        review=page.locator('.review-files')
        review.locator('summary').click()
        def submit(data,valid=False):
            review.locator('input').set_input_files(dict(name='check.json',mimeType='application/json',buffer=data))
            expect(review.get_by_role('status')).to_contain_text('模拟样本' if valid else '无法核对')
            review.get_by_text('清除核对结果').click()
            expect(review.get_by_role('status')).to_have_count(0)
        requests=[]
        page.on('request',lambda req:requests.append(req.url))
        submit(raw,True)
        submit(raw.replace(b'"blocked"',b'"submitted"'))
        submit(b'{"environment":null,'+raw[1:])
        obj=json.loads(raw)
        report=obj['preflight']
        report['plan_sha256']='a'*64
        edit_hash(report)
        submit(json.dumps(obj,indent=2,ensure_ascii=False).encode())
        obj=json.loads(raw)
        report=obj['preflight']
        report['budget']['comparison']='over'
        edit_hash(report)
        submit(json.dumps(obj,indent=2,ensure_ascii=False).encode())
        assert not requests and len(env.events)==4
        browser.close()


def test_actual_link(tmp_path):
    old=tmp_path/'original.txt'
    old.write_bytes(b'initial')
    alias=tmp_path/'alias.txt'
    os.link(old,alias)
    with pytest.raises(PermissionError):alias.write_bytes(b'changed')
    assert old.read_bytes()==b'initial'


@pytest.mark.parametrize('kind',['prefix','redirect','twice','later_link'])
def test_guard_retry(tmp_path,monkeypatch,kind):
    import sitecustomize
    target=os.path.normcase(str(tmp_path/'child'))
    real=os.path.realpath
    calls=[]
    original=os.lstat
    def path(value,*args,**kwargs):
        if value==target:
            calls.append(value)
            if kind=='redirect':return value+'-elsewhere'
            if len(calls)==1 or kind=='twice':return '\\\\?\\'+value
        return real(value,*args,**kwargs)
    def status(value,*args,**kwargs):
        if value==target and calls and kind=='later_link':
            return SimpleNamespace(st_mode=0,st_file_attributes=1024)
        return original(value,*args,**kwargs)
    with monkeypatch.context() as m:
        m.setattr(os.path,'realpath',path)
        m.setattr(os,'lstat',status)
        if kind=='prefix' and os.name=='nt':
            sitecustomize._managed(target)
            assert len(calls)==2
        else:
            with pytest.raises(PermissionError):sitecustomize._managed(target)
    assert not os.path.exists(target)


def test_concurrent_creation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    for n in range(12):
        barrier=threading.Barrier(4)
        def create(index):
            barrier.wait(timeout=10)
            folder=tmp_path/str(n)/str(index)
            folder.mkdir(parents=True)
            return folder.is_dir()
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert all(pool.map(create,range(4)))


@pytest.mark.parametrize("status,limit,source", [
    ("within_estimate", "84", "registry"), ("partial", "42", "registry"),
    ("over", "41", "artifact"), ("not_set", None, "registry"),
    ("unknown", "42", "registry"), ("source_unknown", "42", "unspecified"),
    ("service_unknown", "42", "existing_service"),
    ("within_estimate", "0", "registry"),
    ("within_estimate", "9"*30, "registry"),
])
def test_budget_file_consistency(env, local_site, status, limit, source):
    from copy import deepcopy
    if status == "unknown":
        env.rates = {"x": 2}
    if limit == "0":
        env.rates = {"x": 0, "y": 0}
    body = request_for(env, limit, source)
    report = directory.local_preview(body)["preflight"]
    assert report["budget"]["comparison"] == status
    body.pop("review")
    body["action"] = "preview"
    plan = directory.local_preview(body)["environment"]
    original = dict(environment=plan, preflight=report)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "accounts")
        panel = page.locator(".review-files")
        panel.locator("summary").click()
        requests = []
        page.on("request", lambda req: requests.append(req.url))

        def check(pair, valid=False):
            raw = json.dumps(pair, indent=2, ensure_ascii=False).encode()
            panel.locator("input").set_input_files(dict(name="pair.json", mimeType="application/json", buffer=raw))
            expect(panel.get_by_role("status")).to_contain_text("模拟样本" if valid else "无法核对")
            panel.get_by_text("清除核对结果").click()
            expect(panel.get_by_role("status")).to_have_count(0)

        check(original, True)
        expected = "budget_" + status
        for mode in ("replace", "duplicate", "omit", "move", "conflict"):
            if status == "within_estimate" and mode != "conflict":
                continue
            pair = deepcopy(original)
            r = pair["preflight"]
            current = r["checks"]["current"]
            for items in (current, r["blockers"]):
                if mode in ("replace", "omit"):
                    items.remove(expected)
                if mode in ("replace", "conflict"):
                    items.append("budget_partial" if status != "partial" else "budget_over")
                if mode == "duplicate":
                    items.append(expected)
            if mode == "move":
                current.remove(expected)
                r["checks"]["directory_only"].append(expected)
            edit_hash(r)
            check(pair)

        if status == "partial":
            for suffix, valid in [(".0000000000000", True), (".0000000000001", False)]:
                pair = deepcopy(original)
                e, r = pair["environment"], pair["preflight"]
                for section in (e["billing"], r["budget"]):
                    section["estimate"] = ["42"+suffix, "84"]
                check(pair)  # Even numerically equivalent edits invalidate original digests.
                edit_hash(e)
                r["plan_sha256"] = e["sha256"]
                edit_hash(r)
                check(pair, valid)
            for invalid in ("42.0000000000000", "0"*29+"42"):
                pair = deepcopy(original)
                r = pair["preflight"]
                r["budget"]["limit"] = invalid
                edit_hash(r)
                check(pair)
        assert not requests
        browser.close()
