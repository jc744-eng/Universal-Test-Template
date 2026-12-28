"""R13 offline verification:
1. Cloud CPU + single-GPU discovery, Host RAM + VRAM dual preflight, configurable HTTPS Model Hub.
2. Local hardware probe + Cloud-to-Local runs_dir importer (record.json & UTT-Project-Result.json).
3. Unified 3-platform comparison (Local / External API / Cloud) + confounding/simulation audit + CompareView UI.
4. Native External API protocols (Anthropic Messages & Google Gemini + x-goog-api-key) + ModelManagerView UI.

Strictly offline: loopback mock servers only, zero external network calls, zero secrets.
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

import aggregate
from backend import app as web, deploy_job, deploy_memory, deploy_spec, model_inventory, runner_bridge as bridge, workspace_model
from backend.deploy_spec import Denied
from conftest import wait_job
from test_backend_v31 import _run_basic, reply_text
from test_entries import local_site
from utt import api_protocol, call_evidence, cloud_import, config_schema, cross_platform, hardware_probe, model_lab


# ---------------------------------------------------------------------------
# Helpers: synthetic loopback HTTP servers & cloud records
# ---------------------------------------------------------------------------

class _NativeMockServer:
    """Loopback-only HTTP server capturing raw requests and returning scripted JSON responses."""

    def __init__(self):
        self.requests: list[dict] = []
        self._queue: list[tuple[int, dict | str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = raw.decode("utf-8", errors="replace")
                parent.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                status, payload = parent._queue.pop(0) if parent._queue else (500, {"error": "empty queue"})
                data = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def push(self, payload: dict | str, status: int = 200):
        self._queue.append((status, payload))

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def native_mock():
    srv = _NativeMockServer()
    try:
        yield srv
    finally:
        srv.close()


def _sample_cloud_record(*, simulated: bool = False, model: str = "demo-org/cloud-coder-7b",
                         project_sha: str = "a" * 64, req_text: str = "计算加减乘除与边界条件") -> dict:
    return {
        "device": {
            "name": "DemoGPU-24G",
            "memory": 24 * 1024 ** 3,
            "dtype": "bfloat16",
            "model": model,
            "commit": "1234567890abcdef1234567890abcdef12345678",
            "manifest": "b" * 64,
            "torch": "2.4.0",
            "transformers": "4.45.0",
            "load_count": 1,
            "simulated": simulated,
        },
        "plan": {
            "source": "calc.py",
            "requirements": req_text,
            "personal": {"sha256": project_sha},
        },
        "experiments": [
            {
                "name": "20260401_P1_base",
                "wire": {"request": {"model": model, "temperature": 0.0, "max_tokens": 512}},
                "answer": {"usage": {"prompt_tokens": 180, "completion_tokens": 120, "total_tokens": 300}},
                "card": {"passed": 4, "use_cases": 4, "line_covered": 18, "line_total": 20, "valid": True},
            },
            {
                "name": "20260401_P2_rev1",
                "wire": {"request": {"model": model, "temperature": 0.0, "max_tokens": 512}},
                "answer": {"usage": {"prompt_tokens": 220, "completion_tokens": 140, "total_tokens": 360}},
                "card": {"passed": 5, "use_cases": 5, "line_covered": 19, "line_total": 20, "valid": True},
            },
            {
                "name": "20260401_P3_opt",
                "wire": {"request": {"model": model, "temperature": 0.4, "max_tokens": 768}},
                "answer": {"usage": {"prompt_tokens": 180, "completion_tokens": 160, "total_tokens": 340}},
                "card": {"passed": 5, "use_cases": 5, "line_covered": 20, "line_total": 20, "valid": True},
            },
        ],
    }


def _sample_summary_receipt() -> dict:
    return {
        "format": "utt.project-result/1",
        "choice": {
            "repo": "demo-org/small-model",
            "ref": "main",
            "dtype": "bfloat16",
            "target": "calc.py",
            "function": "add",
            "project_sha256": "c" * 64,
        },
        "preview": {"commit": "fedcba987654", "license": "apache-2.0", "total": 16 * 1024 ** 3},
        "card": {"resource": "gpu", "accelerator": "card_demo", "name": "DemoGPU-16G", "capacity": 16 * 1024 ** 3},
        "rows": [
            {"practice": 1, "passed": 3, "total": 4, "covered": 15, "lines": 20},
            {"practice": 2, "passed": 4, "total": 4, "covered": 18, "lines": 20},
            {"practice": 3, "passed": 4, "total": 4, "covered": 19, "lines": 20},
        ],
    }


# ---------------------------------------------------------------------------
# 1. Cloud CPU + GPU Discovery, Host RAM + VRAM Dual Preflight, Hub Origin
# ---------------------------------------------------------------------------

def test_cloud_inventory_cpu_and_gpu_projection():
    doc = {
        "acceleratorKeys": ["gpu_a"],
        "resources": [
            {
                "key": "jupyter_gpu",
                "enabled": True,
                "metadata": {"resourceType": "notebook", "accelerator": "GPU", "acceleratorKeys": ["gpu_a"]},
                "requirements": {"gpu": 1, "cpu": 4, "memory": "16Gi"},
            },
            {
                "key": "jupyter_cpu",
                "enabled": True,
                "metadata": {"resourceType": "notebook", "accelerator": "CPU"},
                "requirements": {"cpu": 8, "memory": "32Gi"},
            },
            {
                "key": "disabled_cpu",
                "enabled": False,
                "metadata": {"resourceType": "notebook", "accelerator": "CPU"},
                "requirements": {"cpu": 16, "memory": "64Gi"},
            },
        ],
    }
    catalog = {
        "accelerators": {
            "gpu_a": {"name": "CardA", "description": "24 GiB HBM", "enabled": True},
        },
    }
    # Backward-compatible default omits cpu_profiles & resource_limits
    compat = model_inventory.project(doc, catalog, with_cards=True)
    assert "cpu_profiles" not in compat and "resource_limits" not in compat
    assert len(compat["cards"]) == 1 and compat["cards"][0]["capacity"] == 24 * 1024 ** 3

    # Opt-in include_cpu exposes CPU profiles & Host RAM limits
    full = model_inventory.project(doc, catalog, with_cards=True, include_cpu=True)
    assert len(full["cards"]) == 1
    assert len(full["cpu_profiles"]) == 1
    cpu_p = full["cpu_profiles"][0]
    assert cpu_p["resource"] == "jupyter_cpu"
    assert cpu_p["cpu_cores"] == 8
    assert cpu_p["capacity"] == 32 * 1024 ** 3
    assert full["resource_limits"]["jupyter_gpu"]["host_ram_bytes"] == 16 * 1024 ** 3
    assert full["resource_limits"]["jupyter_gpu"]["cpu_cores"] == 4


def test_host_ram_and_cpu_memory_preflight(monkeypatch, tmp_path):
    # GPU fits (24 GiB free), weights = 10 GiB -> Host RAM loading needs ~10.7 GiB
    # Only 8 GiB Host RAM available -> must block BEFORE downloading weights!
    with pytest.raises(Denied, match="主机内存不足"):
        deploy_memory.check_host_ram(10 * 1024 ** 3, 8 * 1024 ** 3)
    ok_ram = deploy_memory.check_host_ram(10 * 1024 ** 3, 20 * 1024 ** 3)
    assert ok_ram["budget_ram"] == 20 * 1024 ** 3
    assert ok_ram["required_ram"] > 10 * 1024 ** 3

    # CPU inference mode check
    geo = {"layers": 24, "kv_heads": 4, "head_dim": 128, "context": 8192}
    plan_big = {"weights": 8 * 1024 ** 3, "geometry": geo, "tokens": 4096, "cap": None, "total": 16 * 1024 ** 3}
    with pytest.raises(Denied, match="CPU 主机内存不足"):
        deploy_memory.check_cpu_memory(plan_big, 6 * 1024 ** 3, 16 * 1024 ** 3)
    plan_small = {"weights": 2 * 1024 ** 3, "geometry": geo, "tokens": 4096, "cap": None, "total": 16 * 1024 ** 3}
    cpu_plan = deploy_memory.check_cpu_memory(plan_small, 14 * 1024 ** 3, 16 * 1024 ** 3)
    assert cpu_plan["device_mode"] == "cpu" and cpu_plan["spare"] > 0

    # deploy_job.capacity blocks GPU job when Host RAM is too small even if VRAM fits
    dev_gpu_low_ram = {
        "device": "DemoGPU", "total": 24 * 1024 ** 3, "free": 22 * 1024 ** 3,
        "disk": 100 * 1024 ** 3, "host_ram_free": 4 * 1024 ** 3,
        "host_ram_total": 16 * 1024 ** 3,
    }
    manifest = {"files": {"model.safetensors": {"bytes": 6 * 1024 ** 3}}, "geometry": geo}
    monkeypatch.setattr(deploy_job, "hardware", lambda *a, **kw: dict(dev_gpu_low_ram))
    with pytest.raises(Denied, match="主机内存不足"):
        deploy_job.capacity(tmp_path, {"repo": "o/m", "ref": "main", "dtype": "bfloat16", "seconds": 300}, manifest)

    # deploy_job.capacity succeeds in CPU mode when Host RAM suffices
    dev_cpu = {
        "device": "CPU", "device_mode": "cpu", "total": 32 * 1024 ** 3, "free": 24 * 1024 ** 3,
        "disk": 100 * 1024 ** 3, "host_ram_free": 24 * 1024 ** 3, "host_ram_total": 32 * 1024 ** 3,
    }
    small_manifest = {"files": {"model.safetensors": {"bytes": 2 * 1024 ** 3}}, "geometry": geo}
    monkeypatch.setattr(deploy_job, "hardware", lambda *a, **kw: dict(dev_cpu))
    cap_res = deploy_job.capacity(
        tmp_path, {"repo": "o/m", "ref": "main", "dtype": "float32", "seconds": 300, "device_mode": "cpu"},
        small_manifest,
    )
    assert cap_res["memory"]["device_mode"] == "cpu" and cap_res["memory"]["required"] < 24 * 1024 ** 3


def test_configurable_hub_base_and_device_mode():
    # Valid HTTPS mirror accepted & normalized (trailing slash removed)
    c = deploy_spec.validate_choice({
        "repo": "org/model-a", "ref": "main", "dtype": "bfloat16", "seconds": 300,
        "hub_base": "https://hf-mirror.example.invalid/",
    })
    assert c["hub_base"] == "https://hf-mirror.example.invalid"
    assert c.get("device_mode", "gpu") == "gpu"

    # CPU mode allows float32; GPU mode rejects float32
    c_cpu = deploy_spec.validate_choice({
        "repo": "org/model-a", "ref": "main", "dtype": "float32", "seconds": 300,
        "device_mode": "cpu",
    })
    assert c_cpu["device_mode"] == "cpu" and c_cpu["dtype"] == "float32"
    with pytest.raises(Denied):
        deploy_spec.validate_choice({"repo": "org/model-a", "ref": "main", "dtype": "float32", "seconds": 300})

    # Insecure / malformed hub_base rejected
    for bad in ("http://hf-mirror.invalid", "https://user:pass@hf.invalid", "https://hf.invalid?x=1",
                "https://hf.invalid/path", "ftp://hf.invalid"):
        with pytest.raises(Denied):
            deploy_spec.validate_hub_base(bad)

    # Host allowlist pins custom mirror only when configured
    assert workspace_model._host_allowed("hf-mirror.example.invalid", "https://hf-mirror.example.invalid")
    assert not workspace_model._host_allowed("evil.example.invalid", "https://hf-mirror.example.invalid")
    assert workspace_model._host_allowed("huggingface.co")
    assert not workspace_model._host_allowed("hf-mirror.example.invalid")


# ---------------------------------------------------------------------------
# 2. Local Hardware Probe & Cloud Result Importer
# ---------------------------------------------------------------------------

def test_hardware_probe_privacy_and_formatting():
    hw = hardware_probe.probe_local_hardware()
    assert hw["source"] == "local_probe"
    assert hw["os"] and hw["python_version"]
    assert "hostname" not in hw and "node" not in hw and "user" not in hw
    label = hardware_probe.format_hardware_label(hw, platform_kind="local")
    assert "CPU" in label or "RAM" in label
    assert hardware_probe.format_hardware_label(None, platform_kind="external_api") == "API 服务（后端硬件待核实）"
    cloud_label = hardware_probe.format_hardware_label(
        {"device": "DemoGPU", "vram_bytes": 24 * 1024 ** 3, "dtype": "bfloat16"}, platform_kind="cloud")
    assert "DemoGPU" in cloud_label and "24.0 GiB" in cloud_label and "bfloat16" in cloud_label


def test_cloud_importer_record_summary_dedup_security_and_delete(client, tmp_path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()

    # 1) Full record.json import + points_row via HTTP API
    rec = _sample_cloud_record(simulated=False)
    pts = {"estimate": 15, "opening": 1000, "closing": 985, "net": -15, "declared": 15,
           "resource": "gpu", "accelerator": "demo_gpu", "minutes": 10}
    resp = client.post("/api/runs/import-cloud", json={
        "runs_dir": str(runs_dir), "record": rec, "points_row": pts, "label": "cloud-aup",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["imported"]) == 3 and len(body["skipped_duplicates"]) == 0 and body["simulated"] is False
    imported_names = [item["name"] for item in body["imported"]]
    assert len(imported_names) == 3

    # Verify runs_root is set accurately so delete_experiment works cleanly
    first_rj = json.loads((runs_dir / imported_names[0] / "run.json").read_text(encoding="utf-8"))
    assert Path(first_rj["runs_root"]).resolve() == runs_dir.resolve()
    assert first_rj["platform_kind"] == "cloud"
    assert first_rj["cloud_simulated"] is False
    assert first_rj["cloud_billing"]["declared"] == 15

    # 2) Re-importing the exact same record must deduplicate (0 new, 3 skipped)
    resp2 = client.post("/api/runs/import-cloud", json={"runs_dir": str(runs_dir), "record": rec})
    assert resp2.status_code == 200
    assert len(resp2.json()["imported"]) == 0 and len(resp2.json()["skipped_duplicates"]) == 3

    # 3) UTT-Project-Result.json summary import keeps simulated=None (honest unknown)
    resp3 = client.post("/api/runs/import-cloud", json={
        "runs_dir": str(runs_dir), "record": _sample_summary_receipt(),
    })
    assert resp3.status_code == 200, resp3.text
    assert len(resp3.json()["imported"]) == 3 and resp3.json()["simulated"] is None

    # 4) Reject duplicate JSON keys & secret patterns
    dup_json = '{"format": "utt.project-result/1", "format": "utt.project-result/1"}'
    assert client.post("/api/runs/import-cloud", json={"runs_dir": str(runs_dir), "record": dup_json}).status_code == 400
    secret_rec = _sample_cloud_record(req_text="Bearer " + "sk_live_" + "1234567890abcdef12345678")
    assert client.post("/api/runs/import-cloud", json={"runs_dir": str(runs_dir), "record": secret_rec}).status_code == 400

    # 5) Imported experiment can be deleted via standard delete API
    del_resp = client.delete(f"/api/runs/{imported_names[2]}", params={"runs_dir": str(runs_dir)})
    assert del_resp.status_code == 200, del_resp.text


# ---------------------------------------------------------------------------
# 3. Unified 3-Platform Comparison + Confounding/Simulation Audit + UI
# ---------------------------------------------------------------------------

def test_three_platform_comparison_and_simulation_redline(client, mock_model, project_copy, tmp_path):
    root = tmp_path / "runs"

    # Run 1: Local model run (loopback mock, local_protocol=chat-completions)
    local_name, _, _ = _run_basic(
        client, mock_model, project_copy, root,
        model_mode="local", local_protocol="chat-completions", api_auth="none",
        api_key="", api_key_env="", model_retries=0,
        endpoint=mock_model.url, model="local/coder-8b", variant="Local-P1",
        temperature=0.0, max_tokens=512,
    )
    folder = next(root.rglob(local_name)).parent
    local_rj = json.loads((folder / local_name / "run.json").read_text(encoding="utf-8-sig"))
    assert isinstance(local_rj.get("hardware_evidence"), dict)

    # Run 2: External API run with user unit pricing (USD)
    api_name, _, _ = _run_basic(
        client, mock_model, project_copy, root,
        model_mode="api", api_auth="x-api-key", api_key="fake-api-key-1234",
        model="ext/model-pro", variant="API-P1", temperature=0.0, max_tokens=512,
        api_policy={"rates": {"input": 3.0, "output": 15.0, "currency": "USD"}},
    )

    # Run 3: Imported Real Cloud record
    cloud_real = cloud_import.import_cloud_record(
        json.dumps(_sample_cloud_record(simulated=False)).encode("utf-8"),
        folder,
        points_row={"estimate": 20, "net": -18, "declared": 18},
    )
    cloud_real_name = cloud_real["imported"][0]["name"]

    # Run 4: Imported Simulated Cloud record (for Red Line mixed test)
    cloud_sim = cloud_import.import_cloud_record(
        json.dumps(_sample_cloud_record(simulated=True, model="demo/sim-7b")).encode("utf-8"),
        folder,
    )
    cloud_sim_name = cloud_sim["imported"][0]["name"]

    # Local and API modes alone cannot attest to model authenticity.
    names_3 = f"{local_name},{api_name},{cloud_real_name}"
    cmp_json = client.get("/api/compare", params={"runs_dir": str(folder), "experiments": names_3, "format": "json"}).json()
    audit = cmp_json["cross_platform_audit"]
    assert audit["is_cross_platform"] is True
    assert set(audit["platforms"]) == {"local", "external_api", "cloud"}
    assert audit["mixed_real_and_simulated"] is False
    # Different projects/requirements -> descriptive only, never falsely claiming single-variable control!
    assert audit["attribution_verdict"] == "multi_factor_descriptive_only"
    assert any("费用单位不同" in c for c in audit["confounders"])

    rows_by_name = {r["name"]: r for r in cmp_json["experiments"]}
    assert rows_by_name[local_name]["cost_summary"]["unit"] == "local_time"
    assert rows_by_name[api_name]["cost_summary"]["unit"] == "USD"
    assert rows_by_name[cloud_real_name]["cost_summary"]["unit"] == "积分"
    assert "DemoGPU-24G" in rows_by_name[cloud_real_name]["hardware_summary"]

    # Markdown & CSV exports carry cross-platform provenance & unit-separated costs
    md = client.get("/api/compare", params={"runs_dir": str(folder), "experiments": names_3, "format": "md"}).text
    assert "## 跨平台对照与一致性核对" in md and "本地模型" in md and "外部 API" in md and "云端算力" in md
    csv_text = client.get("/api/compare", params={"runs_dir": str(folder), "experiments": names_3, "format": "csv"}).text
    csv_rows = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert len(csv_rows) == 3
    assert {r["platform_kind"] for r in csv_rows} == {"local", "external_api", "cloud"}
    assert {r["cost_unit"] for r in csv_rows} == {"local_time", "USD", "积分"}

    # Aggregate CLI summary also includes cross-platform audit section
    records = aggregate.scan(folder)
    groups = aggregate.independent_groups(records, folder.resolve())
    agg_md = aggregate.summary_markdown(records, groups, min(groups, default=""))
    assert "跨平台对照与一致性核对" in agg_md

    # Red Line test: mixing real run + simulated cloud run MUST flag mixed_simulation_invalid
    pending = client.get("/api/compare", params={
        "runs_dir": str(folder), "experiments": f"{local_name},{cloud_sim_name}", "format": "json"
    }).json()["cross_platform_audit"]
    assert pending["mixed_simulated_and_unverified"] is True
    assert pending["attribution_verdict"] == "mixed_simulation_invalid"
    mixed_names = f"{cloud_real_name},{cloud_sim_name}"
    mixed = client.get("/api/compare", params={"runs_dir": str(folder), "experiments": mixed_names, "format": "json"}).json()
    assert mixed["cross_platform_audit"]["mixed_real_and_simulated"] is True
    assert mixed["cross_platform_audit"]["attribution_verdict"] == "mixed_simulation_invalid"


def test_compare_view_cloud_import_and_three_platform_ui(local_site, client, mock_model, project_copy, tmp_path, monkeypatch):
    from backend import config as web_cfg
    from conftest import managed_runs
    proj_space = managed_runs(tmp_path, monkeypatch, "demo_proj")

    local_name, _, _ = _run_basic(
        client, mock_model, project_copy, proj_space,
        model_mode="local", local_protocol="chat-completions", api_auth="none",
        api_key="", api_key_env="", model_retries=0,
        endpoint=mock_model.url, model="local/coder-8b", variant="UI-Local",
    )
    api_name, _, _ = _run_basic(
        client, mock_model, project_copy, proj_space,
        model_mode="api", api_auth="bearer", api_key="fake-ui-key",
        model="ext/coder-api", variant="UI-API",
    )
    cloud_file = tmp_path / "cloud_record.json"
    cloud_file.write_text(json.dumps(_sample_cloud_record(simulated=False), ensure_ascii=False), encoding="utf-8")

    out_dir = web_cfg.TEMPLATE_DIR / "evidence" / "screens"
    out_dir.mkdir(parents=True, exist_ok=True)
    shot_path = out_dir / "r13-cross-platform-compare.png"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 960})
            page.set_default_timeout(10000)
            page.goto(local_site + "/#/compare", wait_until="networkidle")
            expect(page.locator(f"input[type='checkbox'][value='{local_name}']")).to_be_visible()

            # Import cloud record.json using the CompareView file input
            with page.expect_response("**/api/runs/import-cloud") as imp_ev:
                page.get_by_test_id("import-cloud-btn").locator("input[type='file']").set_input_files(str(cloud_file))
            imp_body = imp_ev.value.json()
            assert len(imp_body["imported"]) == 3
            cloud_p1 = imp_body["imported"][0]["name"]
            expect(page.locator(f"input[type='checkbox'][value='{cloud_p1}']")).to_be_visible()

            # Select all 3 platforms and click "开始对比"
            for exp_name in (local_name, api_name, cloud_p1):
                page.locator(f"input[type='checkbox'][value='{exp_name}']").check()
            with page.expect_response("**/api/compare**"):
                page.get_by_role("button", name="开始对比").click()

            audit_box = page.get_by_test_id("cross-platform-audit")
            expect(audit_box).to_be_visible()
            expect(audit_box).to_contain_text("跨平台对照与一致性核对")
            overview = page.get_by_test_id("quick-compare")
            expect(overview).to_be_visible()
            expect(overview.locator(".open-run")).to_have_count(3)
            expect(overview.locator("thead th").filter(has_text="变化")).to_have_count(0)
            tbl = page.get_by_label("实验指标明细，可横向滚动", exact=True).locator("table")
            expect(tbl).to_be_visible()
            expect(tbl).to_contain_text("本地模型")
            # mock_model 接收的是回环请求。API 模式不能证明外部硬件或真实调用。
            api_row = tbl.locator("tbody tr").filter(has_text="UI-API")
            expect(api_row).to_contain_text("API（本机回环）")
            expect(api_row).to_contain_text("后端硬件待核实")
            expect(api_row).to_contain_text("真实性待核实")
            expect(api_row).not_to_contain_text("外部 API")
            expect(tbl).to_contain_text("云端算力")
            expect(tbl).to_contain_text("DemoGPU-24G")
            page.screenshot(path=str(shot_path), full_page=True)
            assert shot_path.is_file() and shot_path.read_bytes().startswith(b"\x89PNG")
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 4. Native External API Protocols (Anthropic Messages & Google Gemini)
# ---------------------------------------------------------------------------

def test_anthropic_messages_wire_thinking_usage_and_guards(native_mock, tmp_path):
    url = native_mock.url("/v1/messages")
    token = "fake-anthropic-secret-987654"
    reply_file = tmp_path / "anth_reply.txt"
    call_log = tmp_path / "model_calls.json"

    # 1) Normal call with separate thinking block + cache usage
    native_mock.push({
        "id": "msg_demo_01",
        "type": "message",
        "role": "assistant",
        "model": "claude-demo-sonnet",
        "content": [
            {"type": "thinking", "thinking": "Step 1: inspect edge cases."},
            {"type": "text", "text": reply_text()},
        ],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 120, "output_tokens": 80, "cache_read_input_tokens": 40},
    })
    res = model_lab.call_model(
        prompt="Generate pytest tests",
        endpoint=url,
        model="claude-demo-sonnet",
        model_mode="api",
        api_protocol="anthropic-messages",
        api_auth="x-api-key",
        api_key=token,
        max_tokens=1024,
        temperature=0.2,
        stream=False,
        reply_path=reply_file,
        call_log_path=call_log,
        max_retries=0,
    )
    assert "Step 1: inspect edge cases." not in res["text"]
    assert res["meta"]["reasoning_content"] == "Step 1: inspect edge cases."
    assert Path(res["meta"]["reasoning_path"]).read_text(encoding="utf-8") == "Step 1: inspect edge cases."
    assert res["meta"]["usage"]["prompt_tokens"] == 120
    assert res["meta"]["usage"]["completion_tokens"] == 80
    assert res["meta"]["usage"]["total_tokens"] == 200
    assert res["meta"]["finish_reason"] == "stop"

    req = native_mock.requests[-1]
    assert req["path"] == "/v1/messages"
    assert req["headers"]["x-api-key"] == token
    assert req["headers"]["anthropic-version"] == api_protocol.ANTHROPIC_VERSION
    assert req["body"]["model"] == "claude-demo-sonnet"
    assert req["body"]["max_tokens"] == 1024 and req["body"]["temperature"] == 0.2

    # Projected evidence must be conflict-free and carry exact protocol & auth
    projected = call_evidence.project(res["record"])
    assert projected is not None and projected["evidence_conflict"] is False
    assert projected["protocol"] == "anthropic-messages" and projected["auth"] == "x-api-key"
    assert projected["tokens"] == {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200}
    assert token.encode() not in call_log.read_bytes()

    # 2) stream=True is explicitly rejected (no silent downgrade)
    with pytest.raises(ValueError, match="非流式"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="claude-demo-sonnet", model_mode="api",
            api_protocol="anthropic-messages", api_auth="x-api-key", api_key=token, stream=True,
        )

    # 3) max_tokens stop_reason raises truncation error
    native_mock.push({
        "type": "message", "model": "claude-demo-sonnet",
        "content": [{"type": "text", "text": "partial output"}],
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 10, "output_tokens": 1024},
    })
    with pytest.raises(model_lab.ModelCallError, match="输出上限"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="claude-demo-sonnet", model_mode="api",
            api_protocol="anthropic-messages", api_auth="x-api-key", api_key=token,
            stream=False, max_retries=0,
        )

    # 4) Credential echo in response is rejected
    native_mock.push({
        "type": "message", "model": "claude-demo-sonnet",
        "content": [{"type": "text", "text": f"leaked {token}"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 10},
    })
    with pytest.raises(model_lab.ModelCallError, match="凭据"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="claude-demo-sonnet", model_mode="api",
            api_protocol="anthropic-messages", api_auth="x-api-key", api_key=token,
            stream=False, max_retries=0,
        )


def test_gemini_generate_content_wire_thoughts_usage_and_guards(native_mock, tmp_path):
    url = native_mock.url("/v1beta/models/gemini-demo-pro:generateContent")
    token = "fake-gemini-secret-654321"
    reply_file = tmp_path / "gem_reply.txt"
    call_log = tmp_path / "model_calls.json"

    # 1) Normal call with thought part + thoughtsTokenCount + disable_thinking
    native_mock.push({
        "modelVersion": "gemini-demo-pro-001",
        "candidates": [{
            "finishReason": "STOP",
            "content": {
                "role": "model",
                "parts": [
                    {"text": "Internal reasoning trace", "thought": True},
                    {"text": reply_text()},
                ],
            },
        }],
        "usageMetadata": {
            "promptTokenCount": 200,
            "candidatesTokenCount": 90,
            "thoughtsTokenCount": 60,
            "totalTokenCount": 350,
        },
    })
    res = model_lab.call_model(
        prompt="Generate pytest tests",
        endpoint=url,
        model="gemini-demo-pro",
        model_mode="api",
        api_protocol="gemini-generate-content",
        api_auth="x-goog-api-key",
        api_key=token,
        max_tokens=2048,
        temperature=0.1,
        stream=False,
        reply_path=reply_file,
        call_log_path=call_log,
        max_retries=0,
        capabilities={"disable_thinking": True},
    )
    assert "Internal reasoning trace" not in res["text"]
    assert res["meta"]["reasoning_content"] == "Internal reasoning trace"
    # completion_tokens includes thoughtsTokenCount (90 + 60 = 150) so prompt + completion == total (350)
    assert res["meta"]["usage"]["prompt_tokens"] == 200
    assert res["meta"]["usage"]["completion_tokens"] == 150
    assert res["meta"]["usage"]["total_tokens"] == 350
    assert res["meta"]["usage"]["reasoning_tokens"] == 60
    assert res["meta"]["response_model"] == "gemini-demo-pro-001"

    req = native_mock.requests[-1]
    assert req["path"] == "/v1beta/models/gemini-demo-pro:generateContent"
    assert req["headers"]["x-goog-api-key"] == token
    assert req["body"]["generationConfig"]["maxOutputTokens"] == 2048
    assert req["body"]["generationConfig"]["temperature"] == 0.1
    assert req["body"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    projected = call_evidence.project(res["record"])
    assert projected is not None and projected["evidence_conflict"] is False
    assert projected["protocol"] == "gemini-generate-content" and projected["auth"] == "x-goog-api-key"
    assert token.encode() not in call_log.read_bytes()

    # 2) Tampered usageMetadata (prompt + candidates != total) raises InconsistentUsageError
    native_mock.push({
        "modelVersion": "gemini-demo-pro-001",
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50, "totalTokenCount": 999},
    })
    with pytest.raises(model_lab.ModelCallError, match="矛盾"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="gemini-demo-pro", model_mode="api",
            api_protocol="gemini-generate-content", api_auth="x-goog-api-key", api_key=token,
            stream=False, max_retries=0,
        )

    # 3) MAX_TOKENS finishReason raises truncation error
    native_mock.push({
        "modelVersion": "gemini-demo-pro-001",
        "candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "cut"}]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20, "totalTokenCount": 30},
    })
    with pytest.raises(model_lab.ModelCallError, match="输出上限"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="gemini-demo-pro", model_mode="api",
            api_protocol="gemini-generate-content", api_auth="x-goog-api-key", api_key=token,
            stream=False, max_retries=0,
        )

    # 4) Credential echo rejected
    native_mock.push({
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": f"echo {token}"}]}}],
    })
    with pytest.raises(model_lab.ModelCallError, match="凭据"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="gemini-demo-pro", model_mode="api",
            api_protocol="gemini-generate-content", api_auth="x-goog-api-key", api_key=token,
            stream=False, max_retries=0,
        )

    # 5) stream=True explicitly rejected
    with pytest.raises(ValueError, match="非流式"):
        model_lab.call_model(
            prompt="x", endpoint=url, model="gemini-demo-pro", model_mode="api",
            api_protocol="gemini-generate-content", api_auth="x-goog-api-key", api_key=token,
            stream=True,
        )


def test_native_protocols_end_to_end_web_run_and_catalog(client, native_mock, project_copy, tmp_path):
    # Catalog check returns no_catalog without touching network
    for proto, ep, auth in (
        ("anthropic-messages", native_mock.url("/v1/messages"), "x-api-key"),
        ("gemini-generate-content", native_mock.url("/v1beta/models/demo:generateContent"), "x-goog-api-key"),
    ):
        chk = client.post("/api/models/connection", json={
            "endpoint": ep, "model": "demo", "api_protocol": proto, "api_auth": auth, "api_key": "fake-key",
        }).json()
        assert chk["code"] == "no_catalog" and chk["network_called"] is False

    runs = tmp_path / "native_runs"
    # Full Practice 1 run via Web API using Anthropic Messages
    native_mock.push({
        "type": "message", "model": "claude-e2e", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": reply_text()}],
        "usage": {"input_tokens": 110, "output_tokens": 90},
    })
    start_a = client.post("/api/runs/start", json={
        "runs_dir": str(runs), "project_dir": str(project_copy),
        "requirements": "测试加减乘除与边界条件", "variant": "Anthropic-P1",
        "model_mode": "api", "api_protocol": "anthropic-messages",
        "api_endpoint": native_mock.url("/v1/messages"), "model": "claude-e2e",
        "api_auth": "x-api-key", "api_key": "fake-e2e-anth-key",
        "stream": False, "defect_limit": 0, "focus_files": ["src/calc.py"],
    })
    assert start_a.status_code == 200, start_a.text
    job_a = wait_job(client, start_a.json()["id"])
    assert job_a["status"] == "succeeded", job_a

    # Full Practice 1 run via Web API using Google Gemini
    native_mock.push({
        "modelVersion": "gemini-e2e",
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": reply_text()}]}}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 80, "totalTokenCount": 180},
    })
    start_g = client.post("/api/runs/start", json={
        "runs_dir": str(runs), "project_dir": str(project_copy),
        "requirements": "测试加减乘除与边界条件", "variant": "Gemini-P1",
        "model_mode": "api", "api_protocol": "gemini-generate-content",
        "api_endpoint": native_mock.url("/v1beta/models/gemini-e2e:generateContent"), "model": "gemini-e2e",
        "api_auth": "x-goog-api-key", "api_key": "fake-e2e-gem-key",
        "stream": False, "defect_limit": 0, "focus_files": ["src/calc.py"],
    })
    assert start_g.status_code == 200, start_g.text
    job_g = wait_job(client, start_g.json()["id"])
    assert job_g["status"] == "succeeded", job_g

    # Compare the two native-protocol runs
    exp_a, exp_g = job_a["result"]["experiment"], job_g["result"]["experiment"]
    cmp = client.get("/api/compare", params={"runs_dir": str(runs), "experiments": f"{exp_a},{exp_g}"}).json()
    protos = {r["name"]: r["request_protocol"] for r in cmp["experiments"]}
    assert protos == {exp_a: "anthropic-messages", exp_g: "gemini-generate-content"}


def test_config_schema_api_protocol_compat_and_audit():
    # Legacy baseline (api_protocol omitted) equals chat-completions (no false diff)
    base = {"model_mode": "api", "model": "m", "endpoint": "https://unit.invalid/v1/chat/completions", "temperature": 0}
    same = {**base, "api_protocol": "chat-completions"}
    diff_same = config_schema.diff_configuration(base, same)
    assert "api_protocol" not in diff_same["changed_primary"]

    # Changing to anthropic-messages is audited as a primary change
    changed = {**base, "api_protocol": "anthropic-messages", "endpoint": "https://unit.invalid/v1/messages"}
    diff_chg = config_schema.diff_configuration(base, changed)
    assert "api_protocol" in diff_chg["changed_primary"]

    # preset_credential enforces api_protocol match
    preset = {"model_mode": "api", "endpoint": "https://unit.invalid/v1/messages",
              "api_auth": "x-api-key", "api_protocol": "anthropic-messages", "api_key_env": "MY_ANTH_KEY"}
    assert config_schema.preset_credential(preset, dict(preset)) == "MY_ANTH_KEY"
    assert config_schema.preset_credential(preset, {**preset, "api_protocol": "chat-completions"}) == ""


def test_model_manager_native_protocols_ui(local_site):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            page.set_default_timeout(10000)
            page.goto(local_site + "/#/models", wait_until="networkidle")

            page.locator(".v4-tile").filter(has_text="外部 API").click()
            # Create Anthropic Messages profile
            page.get_by_role("button", name="新建模型", exact=True).click()
            page.locator("#mp-label").fill("Demo Anthropic")
            page.locator("#mp-protocol").select_option("anthropic-messages")
            page.locator("#mp-endpoint").fill("https://api.example-anth.invalid/v1/messages")
            page.locator("#mp-model").fill("claude-demo-1")
            page.locator("#mp-auth").select_option("x-api-key")
            page.locator("#mp-env").fill("DEMO_ANTH_KEY")
            page.wait_for_timeout(450)
            page.get_by_role("button", name="保存为浏览器档案").click()
            expect(page.get_by_text("Demo Anthropic", exact=True)).to_be_visible()

            page.get_by_role("button",name="新建模型",exact=True).click()
            # Create Google Gemini profile
            page.locator("#mp-label").fill("Demo Gemini")
            page.locator("#mp-protocol").select_option("gemini-generate-content")
            page.locator("#mp-endpoint").fill("https://generativelanguage.example-gem.invalid/v1beta/models/gemini-demo:generateContent")
            page.locator("#mp-model").fill("gemini-demo-1")
            page.locator("#mp-auth").select_option("x-goog-api-key")
            page.locator("#mp-env").fill("DEMO_GEM_KEY")
            page.wait_for_timeout(450)
            page.get_by_role("button", name="保存为浏览器档案").click()
            expect(page.get_by_text("Demo Gemini", exact=True)).to_be_visible()

            # Reload and verify persistence without leaking any secrets
            page.reload(wait_until="networkidle")
            stored = json.loads(page.evaluate("() => localStorage.getItem('utt_model_profiles_v32')"))
            by_label = {item["label"]: item for item in stored}
            assert by_label["Demo Anthropic"]["api_protocol"] == "anthropic-messages"
            assert by_label["Demo Anthropic"]["api_auth"] == "x-api-key"
            assert by_label["Demo Gemini"]["api_protocol"] == "gemini-generate-content"
            assert by_label["Demo Gemini"]["api_auth"] == "x-goog-api-key"
            assert all("api_key" not in item for item in stored)
        finally:
            browser.close()
