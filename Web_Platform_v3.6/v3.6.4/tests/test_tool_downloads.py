"""Offline exercise of downloads. No real package, network resolver or installer."""
import hashlib

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from backend import app as web
from backend import tool_download as dl
from test_entries import local_site

BASE = "http://127.0.0.1:8040"
HEADERS = {"Origin": BASE, "Sec-Fetch-Site": "same-origin", "X-UTT-Download": "1"}
DATA = b"PK\x03\x04" + b"synthetic file for download checks"
SHA = hashlib.sha256(DATA).hexdigest()


def data(url):
    if "pypi.org/" in url:
        name = url.split("/")[-2]
        return {"urls": [dict(packagetype="bdist_wheel",filename=f"{name}-1.2-py3-none-any.whl",
                             url="https://files.pythonhosted.org/test.whl",digests={"sha256":SHA})]}
    if "adoptium" in url:
        return [dict(binary=dict(package=dict(name="jdk.zip",checksum=SHA,
            link="https://github.com/adoptium/temurin21-binaries/releases/download/test/jdk.zip")))]
    if "gradle.org" in url:
        return {"version":"9.1.0"}
    if "nodejs.org" in url:
        return [dict(version="v22.21.1",files=["win-x64-msi"])]
    if "go.dev" in url:
        return [dict(stable=True,files=[dict(os="windows",arch="amd64",kind="installer",
                        filename="go1.27.4.windows-amd64.msi",sha256=SHA)])]
    if "api.github.com" in url:
        repo=url.split("/repos/")[1].split("/releases")[0]
        return dict(tag_name="v1",assets=[dict(name="tool-windows-amd64.zip",
                 browser_download_url=f"https://github.com/{repo}/releases/download/v1/file.zip")])
    if "dotnet" in url:
        return {"latest-sdk":"8.0.428","releases":[{"sdk":dict(version="8.0.428",files=[
                dict(rid="win-x64",url="https://builds.dotnet.microsoft.com/sdk.exe",hash="1"*128)])}]}
    raise AssertionError(url)


@pytest.mark.parametrize('tool',sorted(dl.TOOLS))
def test_catalog(tool):
    spec=dl.resolve(tool,data,lambda url:SHA+"  node-v22.21.1-x64.msi")
    assert spec.filename.endswith(('.zip','.whl','.exe','.msi'))
    assert dl.checked_url(spec.url).scheme=='https'
    if tool in ('npm','npx'):
        assert spec.filename=='node-v22.21.1-x64.msi'


def test_source_label_and_arch():
    assert dl.resolve("gremlins",lambda _:dict(assets=[],tag_name="v1.0"),None).filename.endswith('-source.zip')
    wrong=data("https://pypi.org/pypi/pytest/json")
    wrong["urls"][0]["requires_python"]=">=99"
    with pytest.raises(dl.Unavailable):
        dl.wheel("pytest",wrong)


@pytest.mark.parametrize("url",["http://www.python.org/a", "https://nodejs.org.attacker.invalid/a",
    "https://localhost/download", "file:///test", "https://user@nodejs.org/a","https://nodejs.org:8443/a"])
def test_host_filter(url):
    with pytest.raises(dl.Unavailable):
        dl.checked_url(url)


def test_large_pypi_catalog_still_has_a_separate_bound(monkeypatch):
    from io import BytesIO
    seen=[]
    body=b"PK\x03\x04small"
    def fetch(url,limit,deadline):
        seen.append((url,limit))
        if url.endswith("/json"):
            yield b" " * 8566716 + b"{}"
        elif url.endswith("/index.json"):
            yield b"{}"
        else:
            yield body
    def resolve(name,metadata,text):
        assert metadata("https://pypi.org/pypi/coverage/json")=={}
        assert metadata("https://nodejs.org/index.json")=={}
        return dl.Artifact("demo.whl","https://files.pythonhosted.org/demo.whl",hashlib.sha256(body).hexdigest())
    monkeypatch.setattr(dl, "chunks", fetch)
    monkeypatch.setattr(dl, "resolve", resolve)
    assert dl.prepare("coverage",BytesIO())[1]==len(body)
    assert 8566718 <= seen[0][1] <= 32*1024*1024
    assert seen[1][1] == 8*1024*1024 and seen[2][1] == dl.MAX_FILE


def test_redirect_check(monkeypatch):
    calls=[]
    class Redirect:
        status=302
        def __init__(self,host,timeout):calls.append(host)
        def getresponse(self):return self
        def request(self,*a,**kw):pass
        def getheader(self,key):return 'https://example.invalid/tool.zip'
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def close(self):pass
    monkeypatch.setattr(dl.http.client,'HTTPSConnection',Redirect)
    with pytest.raises(dl.Unavailable):
        list(dl.chunks('https://nodejs.org/a',1024,dl.time.monotonic()+5))
    assert calls==['nodejs.org']


def fixture_transport(monkeypatch):
    calls=[]
    monkeypatch.setattr(web.app.state,"personal_desktop",True,raising=False)
    monkeypatch.setattr(dl.sysconfig,"get_platform",lambda:"win-amd64")
    def file(url,limit,deadline):
        calls.append(url)
        if url.endswith('/current'):
            yield b'{"version":"9.1.0"}'
        elif url.endswith('.sha256'):
            yield SHA.encode()
        elif url.endswith('-bin.zip'):
            yield DATA
        else:
            raise AssertionError(url)
    monkeypatch.setattr(dl,'chunks',file)
    return calls


def test_click_only_and_denials(monkeypatch):
    calls=fixture_transport(monkeypatch)
    url="/api/env/download/gradle"
    with TestClient(web.app,base_url=BASE,client=("127.0.0.1",4321)) as c:
        assert c.get(url).status_code in (404,405)
        for invalid in ({},{**HEADERS,"Origin":"https://example.invalid"},{**HEADERS,"Sec-Fetch-Site":"cross-site"},
                        {**HEADERS,"X-UTT-Download":"0"}):
            assert c.post(url,headers=invalid).status_code==403
        assert c.post(url+"?url=bad",headers=HEADERS).status_code==403
        assert c.post("/api/env/download/nothing",headers=HEADERS).status_code==404
        assert not calls
        r=c.post(url,headers=HEADERS)
        assert r.status_code==200 and r.content==DATA and len(calls)==3
        assert "gradle-9.1.0-bin.zip" in r.headers["content-disposition"]
        for bad in (b"PK\x03\x04wrong content",b"<html>bad download"):
            monkeypatch.setattr(dl,'chunks',lambda *a:iter([bad]))
            monkeypatch.setattr(dl,'resolve',lambda *a:dl.Artifact('gradle.zip','https://services.gradle.org/test',SHA))
            assert c.post(url,headers=HEADERS).status_code==502


def test_all_buttons_and_download(local_site,monkeypatch):
    from backend import system_service
    calls=fixture_transport(monkeypatch)
    monkeypatch.setattr(system_service,"_refresh_windows_tools",lambda:None)
    available={name:name!="gradle" for name in dl.TOOLS}
    original=system_service.environment_health
    def report(**kw):
        return {**original(**kw),"tools_available":available.copy()}
    monkeypatch.setattr(system_service,"environment_health",report)
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        try:
            page=b.new_page(viewport={"width":1400,"height":920})
            failed=[]
            page.on("pageerror",lambda e:failed.append(str(e)))
            page.goto(local_site+"/#/environment",wait_until="networkidle")
            panel=page.get_by_test_id("environment-health")
            checked=set()
            for group in ["Python","Java","JS / TS","Go","Rust","C# / .NET"]:
                panel.get_by_role("button",name=group+" ·").click()
                for row in panel.locator("[data-tool]").all():
                    name=row.get_attribute("data-tool")
                    checked.add(name)
                    if available[name]:
                        done=row.get_by_role("button",name=name+" 已下载",exact=True)
                        expect(done).to_have_text("已下载")
                        expect(done).to_be_disabled()
                        expect(done).to_have_css("background-color","rgb(92, 111, 139)")
                        expect(done).to_have_css("color","rgb(255, 255, 255)")
                        expect(done).to_have_css("opacity","1")
                    else:
                        expect(row.get_by_role("button",name=name+" 一键下载")).to_be_enabled()
            assert checked==dl.TOOLS and not calls
            panel.get_by_role("button",name="Java ·").click()
            btn=panel.get_by_role('button',name='gradle 一键下载')
            with page.expect_download() as pending:
                btn.click()
            result=pending.value
            assert result.suggested_filename=="gradle-9.1.0-bin.zip"
            assert result.path().read_bytes()==DATA and len(calls)==3
            expect(panel.get_by_role("status")).to_contain_text("交给浏览器")
            monkeypatch.setattr(dl,"chunks",lambda *a:iter([b"bad"]))
            btn.click()
            expect(panel.get_by_role("alert")).to_contain_text("校验失败")
            expect(btn).to_be_enabled()
            available["gradle"]=True
            panel.get_by_role("button",name="重新检查环境").click()
            expect(panel.get_by_role("button",name="gradle 已下载")).to_be_disabled()
            expect(btn).to_have_count(0)
            expect(panel.get_by_role("alert")).to_have_count(0)
            page.set_viewport_size(dict(width=390,height=844))
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not failed
        finally:
            b.close()
