"""Regression tests for profile-bound status and conflicting 200 responses."""
import json
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from test_entries import local_site, new_profile
from test_local_catalog import peer
from utt.local_catalog import main


@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
@pytest.mark.parametrize("error", [None, "", "  ", {}, [], False, 0])
def test_empty_error_is_not_a_failure(client, peer, protocol, error):
    native = protocol == "ollama"
    path, key = ("/api/tags", "models") if native else ("/v1/models", "data")
    peer.responses[path] = (200, {key: [], "error": error})
    body = dict(endpoint=peer.base+"/v1/chat/completions", protocol=protocol)
    res = client.post("/api/models/local", json=body).json()
    assert res["available"] and res["models"] == [] and not res["error"]


@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
@pytest.mark.parametrize("error", ["private-detail", {"message":"private-detail"}, ["private-detail"], True, 403])
def test_conflicting_nonempty_directory(client, peer, protocol, error, capsys):
    path = "/api/tags" if protocol == "ollama" else "/edge/v2/models"
    endpoint = peer.base+"/api/chat" if protocol=="ollama" else peer.endpoint
    peer.responses[path][1]["error"] = error
    result = client.post("/api/models/local", json=dict(endpoint=endpoint,protocol=protocol)).json()
    assert not result["available"] and not result["models"] and result["inference"]=="unknown"
    assert result["error"] and "private-detail" not in str(result)
    assert main(["--endpoint",endpoint,"--protocol",protocol]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == result and not output.err
    assert peer.calls == [("GET",path,None)]*2


@pytest.mark.parametrize("error,expected", [("private-detail",None), ({"code":500},None), ("",True), (None,True)])
def test_running_conflict(client,peer,error,expected):
    peer.responses["/api/ps"]=(200,{"error":error,"models":[{"name":"other:tag"}]})
    r=client.post("/api/models/local",json=dict(endpoint=peer.base,protocol="ollama")).json()
    assert r["available"] and r["models"][0]["running"] is expected
    assert "private-detail" not in str(r)
    assert peer.calls==[("GET","/api/tags",None),("GET","/api/ps",None)]


def test_conflicting_limits(client, peer):
    peer.responses["/api/show"]=(200,{"error":"private-detail","model_info":{
        "general.architecture":"family","family.context_length":2048}})
    r=client.post("/api/models/limits",json=dict(model_mode="local",model="other:tag",
                                                endpoint=peer.base+"/v1/chat/completions")).json()
    assert r["error"] and "private-detail" not in str(r) and not r.get("context_limit")


@pytest.mark.parametrize("replacement,expected", [("planet/two","未运行"), ("absent-id","目录未列出此 ID")])
@pytest.mark.parametrize("late", [False,True])
def test_readonly_change(local_site, peer, replacement, expected, late):
    original="planet/one"
    peer.responses["/api/tags"]=(200,{"models":[{"name":original},{"name":"planet/two"}]})
    waiting,release=threading.Event(),threading.Event()

    def states():
        waiting.set()
        if late:
            release.wait(3.5)
        return {"models":[{"name":original}]}

    peer.responses["/api/ps"]=(200,states)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page()
            page.set_default_timeout(5000)
            page.goto(local_site+"/#/models",wait_until="networkidle")
            new_profile(page, "local")
            page.locator("#mp-label").fill("Local directory")
            page.locator("#mp-endpoint").fill(peer.base+"/v1/chat/completions")
            page.locator("#mp-model").fill(original)
            page.get_by_role("button",name="保存为浏览器档案").click()
            card=page.locator(".model-profile-card")
            card.get_by_text("接口与能力", exact=True).click()
            card.locator("select[id$='-catalog']").select_option("ollama")
            query=card.get_by_role("button",name="查询目录")
            status=card.locator(".catalog [role=status]")
            query.click()
            assert waiting.wait(1)
            if not late:
                expect(status).to_contain_text("运行中")
            card.get_by_role("button",name="编辑").click()
            page.locator("#mp-model").fill(replacement)
            page.get_by_role("button",name="保存修改").click()
            expect(card).to_contain_text(replacement)
            expect(query).to_be_enabled()
            if late:
                with page.expect_response("**/api/models/local") as response:
                    release.set()
                assert response.value.json()["models"][0]["running"] is True
                page.wait_for_load_state("networkidle")
            expect(status).to_have_count(0)
            assert peer.calls==[("GET","/api/tags",None),("GET","/api/ps",None)]
            query.click()
            expect(status).to_contain_text(expected)
            assert len(peer.calls)==4
        finally:
            release.set()
            browser.close()


def test_editable_form_keeps_directory(local_site,peer):
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page()
            page.goto(local_site+"/#/models",wait_until="networkidle")
            new_profile(page, "local")
            page.locator("#mp-endpoint").fill(peer.endpoint)
            page.locator("#mp-catalog").select_option("chat-completions")
            page.locator("#mp-discover").click()
            select=page.locator("#mp-installed")
            select.select_option("alpha/new")
            field=page.locator("#mp-model")
            expect(field).to_have_value("alpha/new")
            field.fill("manually-typed")
            expect(select).to_contain_text("alpha/new")
            expect(field).to_have_value("manually-typed")
            assert len(peer.calls)==1
        finally:
            browser.close()
