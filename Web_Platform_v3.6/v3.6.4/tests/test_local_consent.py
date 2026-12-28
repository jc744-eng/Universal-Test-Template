"""Real submit controls and conservative local evidence."""
import json
import subprocess
import sys

import pytest
from playwright.sync_api import sync_playwright, expect
from conftest import TEMPLATE
from test_entries import local_site
from test_local_billing import RATES, response, send
from test_local_inference import setup, MODEL
from utt import cancel, config_schema as cs, model_lab as ml, call_evidence as ce


def test_prices(local_site, mock_model, tmp_path, monkeypatch):
    from conftest import managed_runs
    managed_runs(tmp_path, monkeypatch)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(local_site+"/#/practice-1", wait_until="networkidle")
            page.locator("select:has(option[value=local])").first.select_option("local")
            page.locator("#run-local-endpoint").fill(mock_model.url)
            page.get_by_test_id("api-policy").locator("summary").click()
            submit = page.get_by_test_id("submit-btn")
            expect(submit).to_contain_text("确认推理")
            expect(page.get_by_text("提交即确认本次实验推理", exact=False)).to_be_visible()
            for name, value in [("currency","EUR"), ("input","2"), ("output","4"), ("limit","0")]:
                page.locator("#price-"+name).fill(value)
            expect(submit).to_be_disabled()
            page.locator("#run-local-endpoint").fill(mock_model.url.replace("/v1/", "/alternate/"))
            for field in ["input","output","currency"]:
                expect(page.locator("#price-"+field)).to_have_value("")
            expect(page.locator("#price-limit")).to_have_value("0")
            expect(submit).to_be_disabled()
            page.locator("#price-limit").fill("")
            expect(submit).to_be_enabled()
            assert not mock_model.requests
        finally:
            browser.close()


@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
def test_cli_cost(mock_model, project_copy, tmp_path, protocol):
    cfg = setup(mock_model, protocol, "none")
    cfg.pop("api_key")
    cfg.update(project=str(project_copy), requirements="Check division", model_retries=0, defect_limit=0,
               local_endpoint=cfg.pop("endpoint"), api_policy=dict(rates=RATES),
               options=dict(focus_files=["src/calc.py"], runs_dir=str(tmp_path/"runs"),
                            coverage_command=[], mutation_command=[]))
    file = tmp_path/"cfg.json"
    def run(*flags):
        file.write_text(json.dumps(cfg), encoding="utf8")
        return subprocess.run([sys.executable, "-B", "run_experiment.py", str(file), *flags],
                              cwd=TEMPLATE, capture_output=True, timeout=90)
    cfg["options"]["api_policy"] = dict(limit=1)
    assert run().returncode != 0
    del cfg["options"]["api_policy"]
    assert run("--dry-run").returncode == 0
    assert not mock_model.requests
    mock_model.push(dict(json_body=response(protocol, usage=dict(prompt_tokens=2, completion_tokens=4))))
    result = run()
    assert result.returncode == 0, result.stderr[-500:]
    assert len(mock_model.requests) == 1
    path, = (tmp_path/"runs").rglob("model_calls.json")
    row, = ml.load_call_log(path)["calls"]
    assert ce.project(row)["cost"]["estimate"] == "0.000024"


@pytest.mark.parametrize("field", ["endpoint","model","api_auth","local_protocol"])
def test_no_stale_rates(mock_model, field):
    cfg = setup(mock_model, "ollama", "none")
    cfg["api_policy"] = dict(rates=RATES)
    assert not cs.resolve_inheritance(cfg, {field:"other"})[0]["api_policy"]
    assert cs.resolve_inheritance(cfg, {"temperature":0})[0]["api_policy"] == cfg["api_policy"]
    cfg["api_policy"]["limit"] = 0
    with pytest.raises(ValueError, match="上限"):
        cs.resolve_inheritance(cfg, {"api_policy":None})


def test_interrupted_cancel(mock_model, monkeypatch, tmp_path):
    def stop(*args, **kw):
        wire = kw["wire"]
        wire["response_received"] = True
        ce.capture_usage(wire, dict(eval_count=4, usage=dict(actual_cost=0.25)))
        raise cancel.CancelledError()
    import project_runner
    monkeypatch.setattr(project_runner, "post_json", stop)
    path = tmp_path/"log.json"
    with pytest.raises(cancel.CancelledError):
        send(mock_model, "ollama", call_log_path=path)
    row, = ml.load_call_log(path)["calls"]
    data = ce.project(row)
    assert row["error_kind"] == "cancelled" and data["charge_uncertain"]
    assert data["tokens"]["completion_tokens"] == 4 and data["cost"]["actual"] == 0.25


@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
def test_false_confirmation(mock_model, protocol):
    mock_model.push(dict(json_body=response(protocol)))
    row = send(mock_model, protocol)
    row["api_evidence"]["parameters"]["temperature"].update(state="confirmed", confirmed=0.34)
    row["wire"]["server_confirmed"]["temperature"] = 0.34
    data = ce.project(row)
    assert data["evidence_conflict"] and data["parameters"]["temperature"]["confirmed"] is None
