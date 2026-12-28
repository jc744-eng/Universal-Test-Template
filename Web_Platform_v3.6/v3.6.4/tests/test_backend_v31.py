import io

import json

import os

import subprocess

import sys

import time

import zipfile

from pathlib import Path

import pytest

from conftest import FIXTURES, ROOT, TEMPLATE, wait_job

GOOD_TEST = (
    "from src.calc import divide\n"
    "import pytest\n\n\n"
    "def test_divide():\n"
    "    assert divide(6, 3) == 2\n"
    "    with pytest.raises(ValueError):\n"
    "        divide(1, 0)\n"
)

FAIL_TEST = (
    "from src.calc import divide\n\n\n"
    "def test_divide_wrong():\n"
    "    assert divide(6, 3) == 2.5\n"
)

def reply_text(content=GOOD_TEST, path="tests/test_generated.py"):
    return json.dumps({"files": [{"path": path, "content": content}]}, ensure_ascii=False)

def base_payload(project, mock_model, runs_dir, **extra):
    payload = {
        "runs_dir": str(runs_dir),
        "project_dir": str(project),
        "requirements": "测试加法和除法。",
        "requirements_mode": "spec",
        "variant": "P1-Web",
        "design_role": "baseline",
        "model_mode": "api",
        "model": "mock-model",
        "model_tag": "mock",
        "api_endpoint": mock_model.url,
        "api_key_env": "",
        "api_key": "demo-placeholder",
        "focus_files": ["src/calc.py"],
        "guidance": "",
        "temperature": 0,
        "context_depth": 0,  # This single-file fixture has no project-internal dependencies.
        "max_tokens": 2048,
        "max_prompt_chars": 60000,
        "api_timeout": 30,
        "defect_limit": 0,
        "defect_seed": 0,
        "framework": "Python / pytest",
        "test_dir": "tests",
        "test_command": [["python", "-m", "pytest", "-q", "--junitxml=reports/junit.xml"]],
        "coverage_command": [],
        "mutation_command": [],
        "baseline_command": [],
        "model_retries": 0,
        "stream": True,
    }
    payload.update(extra)
    return payload

def test_practice1_full_flow_detail_compare_dashboard(client, project_copy, mock_model, tmp_path):
    runs_dir = tmp_path / "runs"
    mock_model.push({"stream": True, "chunks": [reply_text()[:15], reply_text()[15:]],
                     "model": "mock-response-model"})
    payload = base_payload(project_copy, mock_model, runs_dir)
    resp = client.post("/api/runs/start", json=payload)
    assert resp.status_code == 200, resp.text
    job = resp.json()
    assert job["kind"] == "practice1"
    done = wait_job(client, job["id"])
    assert done["status"] == "succeeded", done
    result = done["result"]
    exp_name = result["experiment"]
    assert result["attempt"]

    detail = client.get(f"/api/runs/{exp_name}", params={"runs_dir": str(runs_dir)})
    assert detail.status_code == 200, detail.text
    d = detail.json()
    assert d["status"] == "finished"
    assert d["generated_tests"][0]["path"] == "tests/test_generated.py"
    assert d["executed_tests"][0]["content"] == GOOD_TEST
    assert d["executed_versions"]["tests/test_generated.py"] == "original"
    assert d["scorecard"]["use_cases"] >= 1
    assert d["metric_states"]["line_coverage"] == "not_executed"
    assert d["metric_states"]["defect_injection"] == "disabled"
    assert d["stages"] and any(s["key"] == "test" for s in d["stages"])
    assert "passed" in d["logs"].get("test", "")
    assert d["model_calls"]["count"] >= 1
    assert d["model_calls"]["calls"][0]["requested_model"] == "mock-model"
    assert d["model_calls"]["calls"][0]["response_model"] == "mock-response-model"
    assert d["model_calls"]["calls"][0]["usage"]["total_tokens"] == 13
    assert d["recovery"]["has_saved_reply"] is True
    assert d["recovery"]["can_execute"] is True
    # 密钥不进入任何响应与落盘文件
    exp_dir = Path(d["path"])
    assert "demo-placeholder" not in detail.text
    for path in exp_dir.rglob("*"):
        if path.is_file():
            assert b"demo-placeholder" not in path.read_bytes(), f"secret leaked in {path}"
    listing = client.get("/api/runs", params={"runs_dir": str(runs_dir)}).json()
    assert listing["count"] == 1
    item = listing["experiments"][0]
    assert item["role_category"] == "baseline"
    assert item["metrics"]["use_cases"] >= 1
    assert item["mutation_tools"] == []

    # 仪表盘
    dash = client.get("/api/dashboard", params={"runs_dir": str(runs_dir)}).json()
    assert dash["counts"]["experiments"] == 1 and dash["counts"]["finished"] == 1
    assert dash["averages"]["use_cases"] >= 1
    assert dash["toolchain"]["capability_matrix"]["languages"]

    # 对比与导出
    cmp = client.get("/api/compare", params={"runs_dir": str(runs_dir), "experiments": exp_name})
    assert cmp.status_code == 200
    cdata = cmp.json()
    assert cdata["count"] == 1 and cdata["experiments"][0]["use_cases"] >= 1
    assert cdata["groups"][0]["count"] == 1
    csv_resp = client.get("/api/compare", params={"runs_dir": str(runs_dir), "experiments": exp_name, "format": "csv"})
    assert csv_resp.status_code == 200 and "text/csv" in csv_resp.headers["content-type"]
    assert exp_name in csv_resp.text
    md_resp = client.get("/api/compare", params={"runs_dir": str(runs_dir), "experiments": exp_name, "format": "md"})
    assert md_resp.status_code == 200 and "实验对比报告" in md_resp.text
    json_resp = client.get("/api/compare", params={"runs_dir": str(runs_dir), "experiments": exp_name, "format": "json"})
    assert json_resp.headers["content-type"].startswith("application/json")

    # 保存核验稿：原稿不被修改，执行 reviewed 版本
    edited = GOOD_TEST + "\n\ndef test_extra():\n    assert divide(10, 2) == 5\n"
    save = client.put(f"/api/runs/{exp_name}/tests",
                      json={"runs_dir": str(runs_dir), "files": [{"path": "tests/test_generated.py", "content": edited}]})
    assert save.status_code == 200, save.text
    d2 = client.get(f"/api/runs/{exp_name}", params={"runs_dir": str(runs_dir)}).json()
    assert d2["has_reviewed_diff"] is True
    assert d2["generated_tests"][0]["content"] == GOOD_TEST
    assert d2["reviewed_tests"][0]["content"] == edited
    exec_resp = client.post(f"/api/runs/{exp_name}/execute",
                            json={"runs_dir": str(runs_dir), "test_version": "reviewed", "defect_limit": 0})
    assert exec_resp.status_code == 200
    done2 = wait_job(client, exec_resp.json()["id"])
    assert done2["status"] == "succeeded", done2
    d3 = client.get(f"/api/runs/{exp_name}", params={"runs_dir": str(runs_dir)}).json()
    assert d3["executed_versions"]["tests/test_generated.py"] == "reviewed"
    assert len(d3["attempts"]) == 2
    # 历史执行记录仍可读取
    older = [a for a in d3["attempts"] if a != d3["attempt"]][0]
    old_detail = client.get(f"/api/runs/{exp_name}", params={"runs_dir": str(runs_dir), "attempt": older})
    assert old_detail.status_code == 200 and old_detail.json()["attempt"] == older

def _run_basic(client, mock_model, project, runs_dir, *, variant="P1-Web", content=GOOD_TEST, **extra):
    mock_model.push({"stream": True, "content": reply_text(content)})
    payload = base_payload(project, mock_model, runs_dir, variant=variant, **extra)
    resp = client.post("/api/runs/start", json=payload)
    assert resp.status_code == 200, resp.text
    done = wait_job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done
    return done["result"]["experiment"], done["result"]["attempt"], payload

def test_practice3_inheritance_strict_and_free(client, project_copy, mock_model, tmp_path):
    runs_dir = tmp_path / "runs"
    base_name, _, base_payload_used = _run_basic(client, mock_model, project_copy, runs_dir)
    base_dir = runs_dir / base_name
    base_raw = json.loads((base_dir / "run.json").read_text(encoding="utf-8"))

    # 继承预览：只覆盖 guidance，其余从基线完整继承
    preview = client.post("/api/config/inherit", json={
        "baseline_run": base_name, "runs_dir": str(runs_dir),
        "overrides": {"guidance": "只改指导"}, "strict_single_variable": True,
        "expected_variable": "guidance",
    })
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["audit"]["ok"] and pdata["audit"]["changed_primary"] == ["guidance"]
    assert pdata["resolved"]["guidance"] == "只改指导"
    assert pdata["resolved"]["max_tokens"] == base_raw["max_tokens"]
    assert pdata["resolved"]["focus_files"] == ["src/calc.py"]
    assert pdata["provenance"]["guidance"]["source"] == "explicit"
    assert pdata["provenance"]["max_tokens"]["source"] == "inherited"
    assert pdata["baseline"]["role"]["category"] == "baseline"
    row = next(r for r in pdata["diff"]["rows"] if r["key"] == "guidance")
    assert row["changed"] and "只改指导" in row["after_text"]

    # 严格模式阻止多变量变更
    bad = base_payload(project_copy, mock_model, runs_dir, variant="P3-Bad", design_role="comparison",
                       baseline_run=base_name, overrides={"guidance": "改了", "max_tokens": 1024},
                       strict_single_variable=True, expected_variable="guidance")
    resp_bad = client.post("/api/runs/start", json=bad)
    assert resp_bad.status_code == 400
    body = resp_bad.json()
    assert "严格单变量" in json.dumps(body, ensure_ascii=False)
    assert any("max_tokens" in e for e in body["errors"])
    assert not any(p.name.startswith("2026") and "P3-Bad" in p.name for p in runs_dir.iterdir() if p.is_dir())

    # 单变量合法提交：生成新实验，记录继承审计与基线指针
    mock_model.push({"stream": True, "content": reply_text()})
    good = base_payload(project_copy, mock_model, runs_dir, variant="P3-Opt", design_role="comparison",
                        baseline_run=base_name, overrides={"guidance": "只改指导"},
                        strict_single_variable=True, expected_variable="guidance")
    resp_good = client.post("/api/runs/start", json=good)
    assert resp_good.status_code == 200, resp_good.text
    done = wait_job(client, resp_good.json()["id"])
    assert done["status"] == "succeeded", done
    child = done["result"]["experiment"]
    detail = client.get(f"/api/runs/{child}", params={"runs_dir": str(runs_dir)}).json()
    inh = detail["config"]["inheritance"]
    assert inh["single_variable_audit"]["changed_primary"] == ["guidance"]
    assert inh["inherited_from"]["experiment"] == base_name
    assert detail["baseline"]["experiment"] == base_name
    assert detail["config"]["baseline_diff"]["changed_primary"] == ["guidance"]
    assert detail["run_json"]["guidance"] == "只改指导"
    assert detail["run_json"]["max_tokens"] == base_raw["max_tokens"]
    listing = client.get("/api/runs", params={"runs_dir": str(runs_dir)}).json()
    groups = listing["baseline_groups"]
    assert base_name in groups["baseline"] and child in groups["comparison"]

    # 自由模式允许同时改动多个变量但保留警告
    mock_model.push({"stream": True, "content": reply_text()})
    free = base_payload(project_copy, mock_model, runs_dir, variant="P3-Free", design_role="comparison",
                        baseline_run=base_name, overrides={"guidance": "自由", "max_tokens": 1024},
                        strict_single_variable=False, expected_variable="")
    resp_free = client.post("/api/runs/start", json=free)
    assert resp_free.status_code == 200, resp_free.text
    done_free = wait_job(client, resp_free.json()["id"])
    assert done_free["status"] == "succeeded", done_free
    free_detail = client.get(f"/api/runs/{done_free['result']['experiment']}",
                             params={"runs_dir": str(runs_dir)}).json()
    assert set(free_detail["config"]["inheritance"]["single_variable_audit"]["changed_primary"]) == {
        "guidance", "max_tokens"}
    assert free_detail["config"]["inheritance"]["single_variable_audit"]["warnings"]

def test_practice2_revision_draft_then_execute(client, project_copy, mock_model, tmp_path):
    runs_dir = tmp_path / "runs"
    base_name, _, _ = _run_basic(client, mock_model, project_copy, runs_dir, variant="P1-Fail",
                                 content=FAIL_TEST)
    feedback = client.get(f"/api/runs/{base_name}/feedback", params={"runs_dir": str(runs_dir)})
    assert feedback.status_code == 200
    assert feedback.json()["repair_mode"] is True

    mock_model.push({"stream": True, "content": reply_text(GOOD_TEST)})
    resp = client.post(f"/api/runs/{base_name}/revise", json={
        "runs_dir": str(runs_dir), "revision_variant": "P2-Rev1", "revision_goal": "修复除法断言",
        "draft_only": True, "defect_limit": 0, "api_key": "demo-placeholder",
    })
    assert resp.status_code == 200, resp.text
    done = wait_job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done
    child = done["result"]["experiment"]
    assert done["result"]["draft_only"] is True
    detail = client.get(f"/api/runs/{child}", params={"runs_dir": str(runs_dir)}).json()
    assert detail["run_json"]["design_role"] == "revision"
    assert detail["run_json"]["revision_round"] == 1
    assert detail["generated_tests"][0]["content"] == GOOD_TEST
    assert detail["baseline"]["experiment"] == base_name
    assert detail["recovery"]["can_execute"] is True
    assert detail["status"] == "generated"
    assert "demo-placeholder" not in json.dumps(detail)

    exec_resp = client.post(f"/api/runs/{child}/execute",
                            json={"runs_dir": str(runs_dir), "test_version": "original", "defect_limit": 0})
    assert exec_resp.status_code == 200
    done2 = wait_job(client, exec_resp.json()["id"])
    assert done2["status"] == "succeeded", done2
    detail2 = client.get(f"/api/runs/{child}", params={"runs_dir": str(runs_dir)}).json()
    assert detail2["status"] == "finished"
    assert detail2["comparison"] is not None
    assert (Path(detail2["path"]) / "attempts" / detail2["attempt"] / "Comparison_Analysis.md").is_file()
