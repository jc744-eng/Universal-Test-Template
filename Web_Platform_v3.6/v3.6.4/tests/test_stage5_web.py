"""Offline cross-project browser acceptance. All jobs originate in the shipped UI."""
import csv
import io
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import runner_bridge as bridge
from conftest import TEMPLATE
from test_entries import local_site, new_profile, select_model_panel
from test_backend_v31 import reply_text

# Test-only boundary mutation driver. Run actual pytest against an in-memory mutant.
# Output uses the mutmut-compatible report format. No mutmut installation required.
PROBE = r'''
from pathlib import Path
import ast, importlib, json, sys
import pytest

path, = [p for p in Path("src").glob("*.py") if p.stem != "__init__"]
name = "src." + path.stem
sys.path.insert(0, str(Path.cwd()))
target = importlib.import_module(name)
tree = ast.parse(path.read_text(encoding="utf-8"))
change = {ast.Lt: ast.LtE, ast.Gt: ast.GtE}
node, = [n for n in ast.walk(tree) if isinstance(n, ast.Compare) and type(n.ops[0]) in change]
op = change[type(node.ops[0])]
node.ops[0] = op()
exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), target.__dict__)
class Check:
    failures = []
    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.failures.append(report.when)
check = Check()
rc = pytest.main(["-q", "-p", "no:cacheprovider", "tests"], plugins=[check])
if rc not in (0, 1) or (rc and set(check.failures) != {"call"}):
    raise SystemExit("invalid mutant execution")
status = "killed" if rc else "survived"
out = Path("mutants")
out.mkdir(exist_ok=True)
label = name + ".boundary_" + op.__name__
print("Fixture mutation", label, status, "pytest", int(rc))
(out/"mutmut-results.txt").write_text(label + ": " + status + "\n")
(out/"mutmut-cicd-stats.json").write_text(json.dumps({status: 1, "total": 1}))
'''

MAPPING = dict(request=dict(model="target.id", prompt="payload.question", temperature="tuning.heat",
                            max_tokens="tuning.cap"),
               response=dict(model="target.id", text="result.code", prompt_tokens="meter.inCount",
                             completion_tokens="meter.outCount", total_tokens="meter.sum",
                             confirmed_temperature="echo.heat", confirmed_max_tokens="echo.cap"))
CASES = {
    "credit": ("credit", "adjust", "if x < 0:", "return 0", "return x + 2",
             (3, 5), (-1, 0), (0, 2), "boundary_LtE"),
    "parcel": ("parcel", "route", "if x > 10:", "return 'cargo'", "return 'post'",
             (6, "post"), (12, "cargo"), (10, "post"), "boundary_GtE"),
}


MODELS = ["atlas", "fir"]


def exercise(page, site, peer, tmp, protocol, case, model, out, session=None):
    module, fn, condition, branch, other, normal, missing, boundary, mutant = CASES[case]
    project = tmp / module
    for folder in ("src", "tests"):
        (project/folder).mkdir(parents=True)
    (project/"src/__init__.py").write_text("")
    source = f"src/{module}.py"
    (project/source).write_text(f"def {fn}(x):\n    {condition}\n        {branch}\n    {other}\n")
    (project/"pytest.ini").write_text("[pytest]\ntestpaths = tests\njunit_family = xunit1\n")
    (project/"tests/probe.py").write_text(PROBE)
    (project/"tests/test_seed.py").write_text(f"from src.{module} import {fn}\ndef test_import(): assert callable({fn})\n")
    snapshot = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    mapped = protocol == "json"
    endpoint = peer.url.split("/v1/")[0] + "/custom/infer" if mapped else peer.url
    key = f"test-only-{case}-{protocol}-{model}"
    local = protocol in ("ollama", "chat-completions")
    native = protocol == "ollama"
    if local:
        endpoint = peer.url.replace("/v1/chat/completions", "/api/chat" if native else "/lab/r8/chat/completions")
    evidence_rows = []
    protocol_id = "mapped-json" if mapped else "chat-completions"
    if local:
        protocol_id = protocol
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    button = lambda text: page.get_by_role("button", name=text, exact=True)
    def visit(view):
        page.goto(site + "/#/" + view, wait_until="networkidle")
    def queue(stage):
        cases = [normal] if stage == 1 else [normal, missing, boundary]
        code = f"from src.{module} import {fn}\n"
        for i, (x,y) in enumerate(cases):
            code += f"\ndef test_{fn}_{i}():\n    assert {fn}({x!r}) == {y!r}\n"
        text = reply_text(code)
        if native:
            peer.push(dict(json_body=dict(model=model, message=dict(content=text), done=True,
                       prompt_eval_count=10, eval_count=5, usage=dict(actual_cost=0.01,currency="EUR"))))
        elif mapped:
            peer.push(dict(json_body=dict(target=dict(id=model), result=dict(code=text),
                       meter=dict(inCount=10, outCount=5, sum=15),
                       usage=dict(actual_cost=0.01, currency="EUR"),
                       echo=dict(heat=0.7 if stage==3 else 0.2, cap=3000 if stage==3 else 2048))))
        else:
            peer.push(dict(content=text, model=model, stream=True, usage=dict(prompt_tokens=10, completion_tokens=5,
                           total_tokens=15, actual_cost=0.01, currency="EUR")))

    def download(link, filename):
        with page.expect_download() as pending:
            link.click()
        target = out/filename
        pending.value.save_as(str(target))
        assert key.encode() not in target.read_bytes()
        return target.read_text(encoding="utf-8-sig")

    def execute(stage, selected=None):
        if session:
            session.open(stage, selected)
        queue(stage)
        submit = button("生成并运行测试") if stage==2 else page.get_by_test_id("submit-btn")
        with page.expect_response("**/revise" if stage==2 else "**/api/runs/start", timeout=15000) as response:
            submit.click()
        assert response.value.status == 200, response.value.text()[:350]
        go = page.locator("button").filter(has_text="查看实验 ")
        go.first.wait_for(timeout=60000)
        name = go.first.inner_text().split(maxsplit=1)[1]
        print(protocol, stage, name, flush=True)
        go.first.click()
        button("导出").click()
        export = page.get_by_test_id("export-api-evidence")
        expect(export).to_be_visible()
        raw = download(export, f"p{stage}-calls.json")
        assert all(value not in raw for value in (model, endpoint, str(project), source, fn + "(x)"))
        data = json.loads(raw)
        report = json.loads(download(page.get_by_text("导出 JSON", exact=True), f"p{stage}-report.json"))
        assert report["name"] == name
        call, = data["calls"]
        assert call["status"] == "ok" and not call["evidence_conflict"]
        assert len(peer.requests) == stage
        req = peer.requests[-1]
        body = req["body"]
        prompt = body["payload"]["question"] if mapped else body["messages"][-1]["content"]
        headers = {k.lower():v for k,v in req["headers"].items()}
        assert headers.get("x-api-key" if mapped or native else "authorization") == (key if mapped or native else "Bearer "+key)
        assert (body["target"]["id"] if mapped else body["model"]) == model
        assert source in prompt
        assert req["path"] == "/" + endpoint.split("/", 3)[-1]
        assert call["request_sha256"] == peer.body_digests[-1]
        assert call["endpoint_sha256"] == digest(endpoint)
        assert call["model_sha256"] == call["response_model_sha256"] == digest(model)
        assert call["protocol"] == protocol_id and call["auth"] == ("x-api-key" if mapped or native else "bearer")
        assert call["phase"] == ("revision" if stage == 2 else "generation")
        assert call["tokens"]["total_tokens"] == 15
        assert call["cost"]["actual"] == 0.01 and call["cost"]["currency"] == "EUR"
        assert call["cost"]["estimate"] == "0.000045" and not call["cost"]["partial"]
        for field, alias, expected in (("temperature","heat",0.7 if stage==3 else 0.2),
                                       ("max_tokens","cap",3000 if stage==3 else 2048)):
            sent = (body["options"]["num_predict" if field=="max_tokens" else field] if native
                    else body["tuning"][alias] if mapped else body[field])
            param = call["parameters"][field]
            assert sent == expected == param["configured"] == param["requested"]
            assert param["confirmed"] == (sent if mapped else None)
            assert param["state"] == ("confirmed" if mapped else "unknown")
        assert call["parameters"]["stream"]["requested"] is (None if mapped else not native)
        if stage==2:
            assert mutant in prompt and branch in prompt
        folder, = (tmp/"stores"/"runs").rglob(name)
        run, = folder.glob("attempts/run-*/inputs/run.json")
        attempt = run.parents[1]
        record, = json.loads((folder/"model_calls.json").read_bytes())["calls"]
        assert call["call_id_sha256"] == digest(record["call_id"])
        assert call["request_sha256"] == record["wire"]["request_sha256"]
        assert key.encode() not in run.read_bytes() + (folder/"model_calls.json").read_bytes()
        assert report["model_calls"]["calls"][0]["api_evidence"] == call
        settings = json.loads(run.read_bytes())
        assert settings["model"] == model and settings["endpoint"] == endpoint
        assert settings.get("api_mapping") == (MAPPING if mapped else None)
        result = json.loads((attempt/"scorecard.json").read_bytes())
        assert result["valid"] and not result["partial_reasons"]
        expected_tests = 2 if stage == 1 else 4
        assert result["passed"] == result["use_cases"] == expected_tests
        assert result["line_total"] == 4 and result["line_covered"] == (3 if stage==1 else 4)
        score, = result["mutation_scores"]
        assert score["measured"] == 1 and score["killed"] == int(stage != 1)
        assert score["survived"] == int(stage == 1)
        for field in ("use_cases", "passed", "line_ratio", "branch_ratio", "mutation_scores"):
            assert report["scorecard"][field] == result[field]
        evidence_rows.append(dict(stage=stage, experiment=name, model=model, protocol=protocol_id,
                                  test_count=expected_tests, line=result["line_ratio"], branch=result["branch_ratio"],
                                  driver="fixture AST boundary probe", mutant=mutant, killed=score["killed"],
                                  body_sha256=peer.body_digests[-1], call_id_sha256=call["call_id_sha256"]))
        page.locator(".tab-btn").filter(has_text="模型调用与用量").click()
        expect(page.get_by_test_id("api-evidence")).to_contain_text(protocol_id)
        if not local:
            expect(page.get_by_test_id("api-evidence")).to_contain_text(digest(endpoint)[:12])
        page.screenshot(path=str(out/f"p{stage}.png"))
        if session:
            session.close(stage, name, call, result, attempt, body)
        return name, run

    visit("models")
    new_profile(page, "local" if local else "api")
    cards = page.locator(".model-profile-card")
    expect(cards).to_have_count(0)
    page.locator("#mp-label").fill("Offline " + protocol)
    if local:
        page.locator("#mp-mode").select_option("local")
        page.locator("#mp-local-protocol").select_option(protocol)
        page.locator("#mp-local-auth").select_option("x-api-key" if native else "bearer")
    else:
        page.locator("#mp-protocol").select_option(protocol)
    page.locator("#mp-endpoint").fill(endpoint)
    page.locator("#mp-model").fill(model)
    page.locator("#mp-max-tokens").fill("2048")
    page.locator("#mp-temp").fill("0.2")
    selected=dict(temperature=float(page.locator("#mp-temp").input_value()),
                  max_tokens=int(page.locator("#mp-max-tokens").input_value()))
    if mapped:
        page.locator("#mp-auth").select_option("x-api-key")
        for section, paths in MAPPING.items():
            for field, path in paths.items():
                page.locator(f"#map-{section}-{field}").fill(path)
    button("保存为浏览器档案").click()
    expect(cards).to_have_count(1)
    visit("practice-1")
    selector = page.get_by_label("选择已保存模型")
    option = selector.locator("option").filter(has_text="Offline " + protocol)
    expect(option).to_have_count(1)
    expect(option).to_be_enabled()
    selector.select_option(value=option.get_attribute("value"))
    page.get_by_text("调整参数与认证", exact=True).click()
    page.locator("#new-project-dir").fill(str(project))
    button("扫描项目").click()
    page.locator(f'input[value="{source}"]').check()
    page.locator('textarea[placeholder*="描述被测行为"]').fill(f"Verify {fn} on integer inputs including the boundary.")
    page.locator("summary").filter(has_text="高级执行设置").click()
    page.locator(".field").filter(has_text="mutation_command").locator("textarea").last.fill(
        json.dumps([["{python}", "tests/probe.py"]]))
    page.get_by_test_id("api-policy").locator("summary").click()
    for field,value in (("currency","CNY"),("input","2"),("output","5")):
        page.locator("#price-" + field).fill(value)
    page.locator("#run-local-key" if local else "#run-api-key").fill(key)
    assert not peer.requests
    base, run = execute(1, selected)
    saved = run.read_bytes()
    saved_digest = hashlib.sha256(saved).hexdigest()
    visit("models")
    select_model_panel(page, "local" if local else "api")
    cards.first.get_by_role("button", name="复制").click()
    button("保存为浏览器档案").click()
    expect(cards).to_have_count(2)
    cards.first.get_by_role("button", name="编辑").click()
    page.locator("#mp-model").fill("changed/unused")
    button("保存修改").click()
    expect(cards.first).to_contain_text("changed/unused")
    for count in (1,0):
        page.once("dialog", lambda d: d.accept())
        cards.first.get_by_role("button", name="删除").click()
        expect(cards).to_have_count(count)
    assert run.read_bytes()==saved and len(peer.requests)==1
    visit("practice-2")
    page.locator("main select").first.select_option(base)
    evidence = page.get_by_test_id("feedback-evidence")
    evidence.locator("summary").click()
    expect(evidence).to_contain_text(mutant)
    expect(evidence).to_contain_text(branch)
    page.screenshot(path=str(out/"feedback.png"), full_page=True)
    page.locator("main input[type=password]").fill(key)
    revised, _ = execute(2, {k:json.loads(saved)[k] for k in selected})
    visit("practice-3")
    page.get_by_label("基线实验", exact=True).select_option(base)
    page.get_by_test_id("strict-mode").uncheck()
    for field,value in [("temperature","0.7"),("max_tokens","3000")]:
        row = page.locator(f'tr[data-field="{field}"]')
        row.locator("input[type=checkbox]").check()
        row.locator("input[type=number]").fill(value)
    button("核对配置差异").click()
    expect(page.get_by_text("实验前配置差异预览")).to_be_visible()
    page.locator("main input[type=password]").fill(key)
    changed={k:cast(page.locator(f'tr[data-field="{k}"] input[type=number]').input_value())
             for k,cast in (("temperature",float),("max_tokens",int))}
    variant, _ = execute(3, changed)
    assert run.read_bytes()==saved
    assert all(p.read_bytes()==data for p,data in snapshot.items())
    assert key not in json.dumps(page.context.storage_state())
    visit("compare")
    expect(page.locator(".compare-item")).to_have_count(3)
    for other_name, number in ((revised,2),(variant,3)):
        if number == 3:
            button("重新选择实验").click()
        button("清空").click()
        for name in (base,other_name):
            page.locator(f'.compare-item input[value="{name}"]').check()
        with page.expect_response("**/api/compare?*"):
            page.get_by_role("button", name="开始对比").click()
        page.get_by_test_id("all-metrics").locator(":scope > summary").click()
        expect(page.get_by_test_id("all-metrics").locator("table").first).to_be_visible()
        page.get_by_test_id("compare-export").locator("summary").click()
        items = page.get_by_test_id("temperature-evidence")
        expect(items).to_have_count(2)
        expect(items.last).to_contain_text(protocol_id)
        expect(items.last).to_contain_text("请求温度 " + ("0.7" if number == 3 else "0.2"))
        expect(items.last).to_contain_text("服务端确认温度 " + (
            ("0.7" if number == 3 else "0.2") if mapped else "未核实"))
        csv_text = download(page.get_by_text("导出 CSV", exact=True), f"compare{number}.csv")
        md = download(page.get_by_text("导出 Markdown", exact=True), f"compare{number}.md")
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        assert [r["experiment"] for r in rows] == [base, other_name]
        assert protocol_id in md and model in md and other_name in md
        assert "不能" in md and "归因" in md
        assert ("同时有 2 个主变量不同" if number==3 else "实践 2 修订包含执行反馈") in md
        for index,row in enumerate(rows):
            assert row["model"] == model and row["request_protocol"] == protocol_id
            assert row["endpoint_sha256"] == digest(endpoint)
            assert int(row["line_covered"]) == 3 + index and row["valid"] == "True"
            assert float(row["mutation_tools"].split(":")[1]) == 100 * index
            changed = index and number==3
            assert float(row["request_temperature"]) == (0.7 if changed else 0.2)
            assert int(row["request_max_tokens"]) == (3000 if changed else 2048)
            for field in ("temperature", "max_tokens"):
                assert row["confirmed_"+field] == (row["request_"+field] if mapped else "")
        page.screenshot(path=str(out/f"compare{number}.png"))
    # A single incoming report selects the reference without hiding the picker.
    quick = page.get_by_test_id("quick-compare")
    quick.locator("button.open-run").first.click()
    page.get_by_test_id("report-compare").click()
    expect(page.get_by_test_id("compare-single")).to_be_visible()
    reference = page.locator(f'.compare-item input[value="{base}"]')
    expect(reference).to_be_checked()
    expect(page.locator(".compare-item input:checked")).to_have_count(1)
    expect(quick).to_have_count(0)
    search = page.get_by_label("搜索要对比的实验")
    search.fill("no-such-experiment-in-fixture")
    expect(page.get_by_text("没有符合条件的实验，请更换分组或搜索词。", exact=True)).to_be_visible()
    search.fill("")
    expect(reference).to_be_checked()
    button("查看结果（1）").click()
    expect(quick.locator("button.open-run")).to_have_count(1)
    expect(quick.locator("thead")).not_to_contain_text("变化")
    page.get_by_test_id("compare-export").locator("summary").click()
    single = json.loads(download(button("导出 JSON"), "compare-one.json"))
    assert [r["name"] for r in single["experiments"]] == [base]
    button("重新选择实验").click()
    expect(reference).to_be_checked()
    page.locator(f'.compare-item input[value="{revised}"]').check()
    expect(page.get_by_test_id("compare-direction")).to_be_visible()
    button("开始对比（2）").click()
    expect(quick.locator("button.open-run")).to_have_count(2)
    assert len(peer.requests)==3 and len({r["call_id_sha256"] for r in evidence_rows})==3
    if local:
        from local_matrix_cli import compare_cli
        compare_cli(peer, tmp, out, project, source, fn, queue, evidence_rows, key, json.loads(saved), mutant, branch)
        (out/"profile.json").write_text(json.dumps(dict(initial=0, created=1, copied=2, edited=True,
            deleted_all=True, before=saved_digest, after=hashlib.sha256(run.read_bytes()).hexdigest())))
    (out/"observations.json").write_text(json.dumps(evidence_rows, indent=2, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("protocol", ["chat", "json"])
@pytest.mark.parametrize("alias", MODELS)
def test_full_web(case, protocol, alias, local_site, mock_model, tmp_path, monkeypatch):
    # A service with POST-only inference rights. Observe every method, including failed GETs.
    handler = mock_model.httpd.RequestHandlerClass
    original_parse = handler.parse_request
    received = []

    def observe(request):
        ok = original_parse(request)
        if ok:
            received.append((request.command, request.path))
        return ok

    monkeypatch.setattr(handler, "parse_request", observe)
    from conftest import managed_runs
    runs = managed_runs(tmp_path, monkeypatch)
    out = TEMPLATE/"evidence"/"stage5"/tmp_path.parents[1].name/f"{case}-{protocol}-{alias}"
    out.mkdir(parents=True, exist_ok=False)
    print("stage5 output", out, flush=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport=dict(width=1450,height=940))
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror",lambda exc:errors.append(str(exc)))
            # Deny the site's cloud registry and resource controls. The independent
            # model profile and the three practices must still work.
            management = []
            def deny(route):
                request = route.request
                if request.method == "GET" and request.url.endswith("/api/aup/runtime"):
                    return route.continue_()
                if request.method != "GET":
                    management.append(request.method)
                route.fulfill(status=403, json={"detail": "No resource permissions"})
            page.route("**/api/aup/**", deny)
            page.route("**/api/cloud-models**", deny)
            exercise(page, local_site, mock_model, tmp_path, protocol, case, "fixture/" + alias, out)
            assert not management
            assert received == [("POST", "/custom/infer" if protocol == "json" else "/v1/chat/completions")] * 3
            assert not errors
        except Exception:
            print("visible",page.locator("main").inner_text()[-780:])
            raise
        finally:
            browser.close()
