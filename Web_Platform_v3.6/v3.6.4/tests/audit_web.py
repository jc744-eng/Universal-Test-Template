"""One additional fixture on the packaged three-practice web driver, with all management routes denied."""
import json,hashlib
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from conftest import TEMPLATE
from test_entries import local_site
import test_stage5_web as flow
from backend import runner_bridge as bridge

def test_frost(local_site, mock_model, tmp_path, monkeypatch):
    monkeypatch.setitem(flow.CASES,"frost",("frost","risk","if x < -7:","return 'high'","return 'low'",
        (3,"low"),(-9,"high"),(-7,"low"),"boundary_LtE"))
    mock_model.url=f"http://localhost:{mock_model.port}/north-23/torch/chat/completions"
    target="demo-9/Glacier:8b-r2"
    root=tmp_path/"runs"
    root.mkdir()
    monkeypatch.setattr(bridge,'discover_preset_runs_dirs',lambda:[dict(label="ice",path=str(root))])
    out=TEMPLATE/"evidence"/"frost"/tmp_path.parents[1].name
    out.mkdir(parents=True)
    print("artifacts",out)
    management=[]; peer=[]; errors=[]
    cls=mock_model.httpd.RequestHandlerClass
    parse=cls.parse_request
    def watch(self):
        ok=parse(self)
        if ok:peer.append((self.command,self.path))
        return ok
    monkeypatch.setattr(cls,'parse_request',watch)
    with sync_playwright() as pw:
        br=pw.chromium.launch(headless=True)
        try:
            p=br.new_page(viewport={'width':1450,'height':940})
            p.set_default_timeout(9000)
            p.on("pageerror",lambda exc:errors.append(str(exc)))
            def deny(route):
                req=route.request
                management.append((req.method,urlsplit(req.url).path))
                route.fulfill(status=403,json={"detail":"Inference only"})
            for path in ["**/api/aup/**","**/api/cloud-models**"]:
                p.route(path,deny)
            flow.exercise(p,local_site,mock_model,tmp_path,"chat","frost",target,out)
        finally:
            print("denied",management,"peer",peer,"page errors",errors)
            br.close()
    assert peer==[("POST","/north-23/torch/chat/completions")]*3
    assert management and all(m=="GET" for m,u in management)
    assert not errors
    for idx,req in enumerate(mock_model.requests,1):
        call=json.loads((out/f"p{idx}-calls.json").read_bytes())["calls"][0]
        prompt=req["body"]["messages"][-1]["content"]
        digest=hashlib.sha256(prompt.encode()).hexdigest()
        assert call["prompt_sha256"]==digest
        assert "localhost" not in (out/f"p{idx}-calls.json").read_text()
        assert "x-api-key" not in {h.lower() for h in req["headers"]}
        print(idx,call["call_id_sha256"],digest,call["endpoint_sha256"],call["cost"])
    (out/"monitor.json").write_text(json.dumps(dict(denied=management,peer=peer)))

