"""No real provider, credentials, downloads, GPU or inference."""
import json
from types import SimpleNamespace
import pytest
import requests
from playwright.sync_api import sync_playwright, expect
from backend import model_inventory as inv
from backend.config import TEMPLATE_DIR
from test_entries import local_site

SITE = "https://gpu.example.invalid:9443"


def snapshot():
    def row(k, **meta):
        return dict(key="private-"+k, requirements={"vendor.com/gpu":"1","memory":"512Gi"},
                    metadata={"accelerator":"GPU","acceleratorKeys":[k],"resourceType":"notebook",
                              "acceleratorOverrides":{"global":{}}, **meta})
    rows = [row("a"),row("b"),row("c",allowed=False),row("ide",resourceType="browser-ide"),
            row("unknown",resourceType=None),row("many"),row("cpu"),row("disabled"),row("absent")]
    rows[5]["requirements"]["vendor.com/gpu"] = 2
    rows[6]["requirements"] = {"memory":"400GB"}
    rows[7]["disabled"] = True
    keys = ["global"]+[r["metadata"]["acceleratorKeys"][0] for r in rows[:-1]]
    catalog = {key:dict(description="XX | 120GB GDDR6",env={"private":"hidden"}) for key in keys+["absent"]}
    catalog["a"]["description"] = "Test 3.5 | Compute Units 40 | 64GB LPDDR5X"
    catalog["b"]["description"] = "Test | 32GB GDDR6"
    return dict(resources=rows,acceleratorKeys=keys),dict(accelerators=catalog)


@pytest.mark.parametrize("text",["system RAM 64GB","unknown","16GB + 16GB","2x 24GB","0GB","32 | 64 Gb",
                                "640GB RAM","GPU 4GB | 8GiB","64GB / 32GB","64GB LPDDR5X | system","-8GiB",None])
def test_ambiguous(text):
    assert inv.capacity(dict(description=text)) is None


def test_directory():
    doc, specs = snapshot()
    assert inv.project(doc,specs) == dict(label="64 GB",max_bytes=64*10**9,known=2,incomplete=True,
                                           stock_verified=False,permission_verified=False)
    doc["resources"] = doc["resources"][:2]
    specs["accelerators"]["a"]["description"]="VRAM | 32768MiB HBM3E"
    assert inv.project(doc,specs)["max_bytes"] == 32*2**30
    assert not inv.project(doc,specs)["incomplete"]
    specs["accelerators"]["a"]["enabled"]=False
    specs["accelerators"]["b"]["description"]="?"
    assert inv.project(doc,specs)["max_bytes"] is None
    doc["resources"] *= 2
    with pytest.raises(ValueError):inv.project(doc,specs)


@pytest.mark.parametrize("site",["http://host.invalid","https://a.invalid?token=x","https://a.invalid#x",
                                  "https://u:p@host.invalid","https://host.invalid/other","https://host.invalid:99999"])
def test_reject_unsafe_site(site,monkeypatch):
    monkeypatch.setenv("AUP_API_TOKEN","synthetic-only")
    with pytest.raises(ValueError):inv.configure(site)


@pytest.fixture
def provider(monkeypatch):
    doc, specs = snapshot()
    state = SimpleNamespace(events=[],changed=False,doc=doc,specs=specs)
    class Provider:
        def __init__(self,config,token):
            assert token=="synthetic-only" and config.cloud.trusted_hosts==("gpu.example.invalid",)
            self.count=0
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def request(self,method,url):
            assert method=="GET" and url.startswith(SITE+"/hub/api/")
            self.count+=1
            key=url.split("/")[-1]
            state.events.append(key)
            who="changed" if state.changed and self.count==4 else "private-user"
            data=dict(user=dict(kind="user",name=who),resources=doc,accelerators=specs)[key]
            return SimpleNamespace(body=json.dumps(data).encode(),status_code=200,content_type="application/json")
    monkeypatch.setattr(inv.ro,"HttpTransport",Provider)
    monkeypatch.setattr(inv,"site_origin",None)
    monkeypatch.setattr(inv,"_reader",None)
    monkeypatch.setenv("AUP_API_TOKEN","synthetic-only")
    inv.configure(SITE)
    monkeypatch.delenv("AUP_API_TOKEN")
    return state


def test_consent(local_site,provider):
    url=local_site+"/api/deploy/inventory"
    ok=dict(site=SITE,consent=True)
    def send(body,origin=local_site):
        return requests.post(url,json=body,headers={"Origin":origin},timeout=4)
    assert send(ok,"https://other.invalid").status_code==403
    for denied in ({},dict(ok,consent=1),dict(ok,token="x"),dict(ok,site="https://other.invalid")):
        assert send(denied).status_code==400
    assert not provider.events
    res=send(ok)
    assert res.status_code==200 and res.headers["Cache-Control"]=="no-store"
    assert res.json()["label"]=="64 GB" and not any(x in res.text for x in ["private","hidden","synthetic"])
    assert provider.events==["user","resources","accelerators","user"]
    provider.changed=True
    res=send(ok)
    assert res.status_code==409 and "private" not in res.text and "64 GB" not in res.text


def test_filter(local_site,provider):
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,args=["--disable-background-networking"])
        page=browser.new_page(viewport={"width":1320,"height":1080},service_workers="block")
        page.set_default_timeout(7000)
        errors=[]
        page.on("pageerror",lambda exc:errors.append(str(exc)))
        page.route("**/*",lambda r:r.continue_() if r.request.url.startswith((local_site+"/","blob:")) else r.abort())
        page.clock.install()
        from legacy_check import mount_legacy
        mount_legacy(page, local_site, "deploy")
        view=page.get_by_test_id("deployment")
        def btn(text):return view.get_by_role("button",name=text,exact=True)
        picker=view.get_by_label("选择候选模型")
        opts=picker.locator("option")
        card=view.locator(".inventory")
        assert not provider.events
        btn("读取 AUP 显存并筛选").click()
        expect(card).to_contain_text("64 GB")
        expect(card).to_contain_text("预计够用 4")
        expect(opts).to_have_count(5)
        expect(view.get_by_label("本次可选的单卡显存上限")).to_be_hidden()
        picker.select_option(index=1)
        with page.expect_download() as dl:btn("导出 Jupyter 文件（.ipynb）").click()
        book=json.loads(dl.value.path().read_bytes())
        assert "'vram_gib': '59.604'" in "".join(book["cells"][1]["source"])
        assert all(x not in str(book) for x in ["synthetic-only","private-user",SITE])
        page.clock.fast_forward(301000)
        expect(card).to_contain_text("目录已过期")
        expect(card).not_to_contain_text("64 GB")
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_disabled()
        provider.specs["accelerators"]["a"]["description"]="Card | 18GiB"
        provider.specs["accelerators"]["b"]["description"]="Card | 4GiB"
        btn("刷新显存并筛选").click()
        expect(card).to_contain_text("18 GiB")
        expect(card).to_contain_text("显存紧张 2 · 超限 2")
        expect(opts).to_have_count(1)
        view.screenshot(path=str(TEMPLATE_DIR/"evidence/auto-selection.png"))
        btn("查看全部及原因").click()
        expect(opts).to_have_count(6)
        expect(opts.last).to_have_js_property("disabled", True)
        expect(picker.locator("option[disabled]").filter(has_text="超出上限")).to_have_count(2)
        provider.specs["accelerators"]["a"]["description"]="unavailable"
        btn("刷新显存并筛选").click()
        expect(card).to_contain_text("4 GiB")
        expect(opts).to_have_count(1)
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_disabled()
        provider.changed=True
        btn("刷新显存并筛选").click()
        expect(card).to_contain_text("无法核实显存目录")
        expect(card).not_to_contain_text("4 GiB")
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_disabled()
        btn("清除目录筛选").click()
        expect(btn("导出 Jupyter 文件（.ipynb）")).to_be_enabled()
        assert not errors
        browser.close()


def test_registered():
    from backend.deploy_memory import registered_reference, estimate, planning_tokens
    profile = dict(provider="huggingface", context_limit=8192, parameter_count=10**9, weight_bytes=10**9,
                   compatibility_state="COMPATIBLE_PENDING_VERIFICATION", weight_format="safetensors-sharded",
                   compatibility=dict(vram=dict(dtype="float16",kv_cache_per_token_bytes=4*12*4*64)))
    geo = dict(context=8192,layers=12,kv_heads=4,head_dim=64)
    assert registered_reference(profile, 1) == estimate(2*10**9, geo, planning_tokens(8192))["required"]
    for override in [dict(enabled=False),dict(context_limit=2048),dict(weight_format="unsafe"),
                     dict(compatibility_state="REMOTE_CODE_REJECTED"),dict(compatibility={})]:
        assert registered_reference(dict(profile,**override), 1) is None

@pytest.mark.parametrize("desc", [
    "Host RAM | 64GB", "System memory | 64GiB", "CPU | 64GB GDDR6",
    "Test | System RAM | 64GB", "Test | Host memory | 96GiB",
    "Test | CPU Memory | 64GB LPDDR5X", "Test | 系统内存 | 32GiB HBM3",
    "Test | 主机内存 | 64GB LPDDR5X", "Test | system_ram | 64GB GDDR6",
    "Test | Disk space | 512GB", "Test | 2 x | 48GiB", "Test | System | RAM | 64GiB",
    "Test | 2 cards | 64GB GDDR6", "Test | RAM | 64GB LPDDR5X"
])
def test_memory_scope(desc):
    doc, specs = snapshot()
    doc["resources"] = doc["resources"][:2]
    specs["accelerators"]["a"]["description"] = desc
    specs["accelerators"]["b"]["description"] = "Test | 8192MiB GDDR6"
    result = inv.project(doc, specs)
    assert (result["max_bytes"], result["known"], result["incomplete"]) == (8*2**30, 1, True)
