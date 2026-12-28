"""Control against conflating provider aliasing, shared text, and genuine record conflicts."""
import json
from audit_routes import A,KA,KB,auth,pair,push,wait_job,digest
from test_api_evidence import send
from test_backend_v31 import reply_text
from backend import runner_bridge as bridge
from test_entries import local_site
from playwright.sync_api import sync_playwright,expect

def test_distinct_ids_and_alias(tmp_path,client,mock_model):
    alias="seed/router"; actual="seed/router-2026"
    endpoint=mock_model.url.replace("/v1/","/south/rose/")
    calls=[]
    root=tmp_path/"base"
    root.mkdir()
    for i in range(2):
        mock_model.push(dict(model=actual,content=reply_text()))
        row=send(mock_model,endpoint=endpoint,model=alias,api_auth="api-key",api_key=KA,
                 reply_path=tmp_path/f"reply{i}.txt")["record"]
        calls.append(row)
    assert len(mock_model.requests)==2 and mock_model.body_digests[0]==mock_model.body_digests[1]
    (root/"model_calls.json").write_text(json.dumps(dict(calls=calls)))
    res=client.get("/api/runs/base/api-evidence",params={"runs_dir":str(tmp_path)}).json()
    assert res["total_calls"]==2 and len(set(c["call_id_sha256"] for c in res["calls"]))==2
    for c in res["calls"]:
        assert c["model_sha256"]==digest(alias) and c["response_model_sha256"]==digest(actual)
        assert not c["evidence_conflict"]
    print("distinct IDs and legitimate response alias preserved")

def test_mixed_control(pair,client):
    a,b,folder,base=pair
    for i,(endpoint,secret) in enumerate([(a.url,""),(b.url,KB)]):
        server=[a,b][i]
        push(server,A)
        res=client.post("/api/runs/start",json=dict(base,model_preset="oak",variant="Joined"+str(i),
             overrides=dict(endpoint=endpoint,temperature=0.63),api_key=secret))
        assert res.status_code==200,res.text[:150]
        job=wait_job(client,res.json()["id"])
        assert job["status"]=="succeeded"
        assert auth(server.requests[-1])=={"api-key":secret or KA}
        print("control",i,"correct auth",True)
    assert len(a.requests)==2 and len(b.requests)==1

def test_visible_form(local_site,mock_model):
    with sync_playwright() as pw:
        br=pw.chromium.launch(headless=True)
        try:
            p=br.new_page()
            p.set_default_timeout(7500)
            p.goto(local_site+"/#/practice-1",wait_until="networkidle")
            p.locator("#run-api-endpoint").fill(mock_model.url)
            p.locator("#run-api-auth").select_option("api-key")
            p.locator("#run-api-env").fill("OLD_FOREST_API_KEY")
            p.locator("#run-api-key").fill(KA)
            d=p.get_by_test_id("api-policy")
            if not d.locator("summary").is_visible():p.locator("summary").filter(has_text="高级执行设置").click()
            d.locator("summary").click()
            for key,val in dict(currency="CHF",input="9",output="17",limit="3").items():
                p.locator("#price-"+key).fill(val)
            p.locator("#run-api-endpoint").fill(mock_model.url.replace("/v1/","/tree/dusk/"))
            for field in ["price-input","price-output","price-currency","run-api-env","run-api-key"]:
                expect(p.locator("#"+field)).to_have_value("")
            expect(p.locator("#price-limit")).to_have_value("3")
            assert not mock_model.requests
            print("browser target change: binding, temporary secret and prices cleared, cap kept. requests=0")
        finally:br.close()

