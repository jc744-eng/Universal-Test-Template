"""R16 regression suite:
1. Generic declarative non-secret custom HTTP headers (`api_headers`) across template & web.
2. Unified normal-user AUP Cloud GPU session (`attended_session`) directly inside Practice 1, 2, and 3
   plus cross-platform comparison and reconciled billing attachment.
3. R15 P3 closures (A-02 IP literal host check in workspace_model).
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT.parents[1] / "Baseline_Template_v3.6" / "v3.6.4"
for p in (str(ROOT), str(TEMPLATE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from utt import api_protocol, config_schema, model_lab
from backend import app as web_app, attended, runner_bridge, workspace_model
from test_entries import local_site  # noqa: F401


def _wait_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = client.get(f"/api/jobs/{job_id}").json()
        if row.get("status") in {"succeeded", "completed", "failed", "cancelled"}:
            return row
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


def _make_sample_project(base: Path) -> Path:
    proj = base / "sample_math"
    (proj / "src").mkdir(parents=True)
    (proj / "tests").mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n', encoding="utf-8")
    (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "calc.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    (proj / "tests" / "test_smoke.py").write_text(
        "from src.calc import clamp\n\ndef test_smoke():\n    assert clamp(5, 0, 10) == 5\n",
        encoding="utf-8",
    )
    return proj


# ---------------------------------------------------------------------------
# 1. Generic non-secret api_headers validation & transport
# ---------------------------------------------------------------------------

def test_r16_api_headers_validation_and_secret_blocking():
    ok = api_protocol.validate_api_headers({
        "x-opencode-session": "ses_0123456789abcdef0123456789abcdef",
        "HTTP-Referer": "https://example.invalid/app",
        "X-Title": "UTT-Benchmark",
    })
    assert ok == {
        "x-opencode-session": "ses_0123456789abcdef0123456789abcdef",
        "HTTP-Referer": "https://example.invalid/app",
        "X-Title": "UTT-Benchmark",
    }
    assert api_protocol.validate_api_headers(None) == {}

    # Blocked sensitive / hop-by-hop header names
    for bad_name in ("Authorization", "Cookie", "X-API-Key", "api-key", "x-goog-api-key", "Host", "Content-Type", "X-My-Secret"):
        with pytest.raises(ValueError):
            api_protocol.validate_api_headers({bad_name: "harmless"})

    # Blocked secret-shaped values (runtime concatenated so push protection never false-positives)
    for bad_val in (
        "Bearer " + "opaque-secret-value-12345",
        "sk-" + "proj-" + "1234567890abcdef123456",
        "AIza" + "SyD1234567890abcdef1234567890abcde",
        "ghp_" + "1234567890abcdef1234567890",
        "val\r\nInjected: yes",
    ):
        with pytest.raises(ValueError):
            api_protocol.validate_api_headers({"X-Trace-Id": bad_val})

    # Protected headers cannot be overwritten
    merged = api_protocol.merge_custom_headers(
        {"Authorization": "Bearer real", "Content-Type": "application/json"},
        {"X-Session-Id": "ses_abc123"},
    )
    assert merged["Authorization"] == "Bearer real"
    assert merged["Content-Type"] == "application/json"
    assert merged["X-Session-Id"] == "ses_abc123"


def test_r16_api_headers_sent_over_http_and_cleared_on_endpoint_switch():
    seen_headers = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            seen_headers.clear()
            for k, v in self.headers.items():
                seen_headers[k.lower()] = v
            body = json.dumps({
                "id": "cmpl-1",
                "model": "demo-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        res = model_lab.call_model(
            prompt="hello",
            endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
            model="demo-model",
            model_mode="api",
            api_key="ephemeral-key",
            api_auth="bearer",
            api_headers={"x-opencode-session": "ses_aabbccddeeff00112233445566778899"},
            stream=False,
            max_retries=0,
        )
        assert res["text"] == "OK"
        assert seen_headers.get("x-opencode-session") == "ses_aabbccddeeff00112233445566778899"
        assert seen_headers.get("authorization") == "Bearer ephemeral-key"
    finally:
        srv.shutdown()
        srv.server_close()

    # Inheritance resets api_headers when switching endpoint
    base = {
        "model_mode": "api", "model": "m1",
        "endpoint": "https://a.invalid/v1/chat/completions",
        "api_headers": {"x-opencode-session": "ses_11111111111111111111111111111111"},
    }
    resolved_same, _ = config_schema.resolve_inheritance(base, {"temperature": 0.5})
    assert resolved_same["api_headers"] == base["api_headers"]
    resolved_diff, _ = config_schema.resolve_inheritance(base, {"endpoint": "https://b.invalid/v1/chat/completions"})
    assert resolved_diff["api_headers"] is None


# ---------------------------------------------------------------------------
# 2. Unified normal-user AUP Cloud GPU session directly in Practice 1 / 2 / 3
# ---------------------------------------------------------------------------

def test_r16_attended_aup_session_direct_practice_1_2_3_and_compare(tmp_path, monkeypatch):
    proj = _make_sample_project(tmp_path)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()

    infer_calls = []

    def fake_infer(prompt, *, max_tokens=2048, temperature=0.0):
        infer_calls.append({"max_tokens": max_tokens, "temperature": temperature, "len": len(prompt)})
        n = len(infer_calls)
        if n == 1:
            # Practice 1: covers lo branch only, leaves hi branch uncovered so Practice 2 has genuine feedback!
            code = (
                "from src.calc import clamp\n\n"
                "# origin: requirement\n"
                "def test_clamp_low():\n"
                "    assert clamp(-5, 0, 10) == 0\n"
            )
        elif n == 2:
            # Practice 2: adds hi branch coverage!
            code = (
                "from src.calc import clamp\n\n"
                "# origin: requirement\n"
                "def test_clamp_low():\n"
                "    assert clamp(-5, 0, 10) == 0\n\n"
                "# origin: requirement\n"
                "def test_clamp_high():\n"
                "    assert clamp(15, 0, 10) == 10\n"
            )
        else:
            # Practice 3: single-variable temperature comparison
            code = (
                "from src.calc import clamp\n\n"
                "# origin: requirement\n"
                "def test_clamp_all():\n"
                "    assert clamp(-1, 0, 10) == 0\n"
                "    assert clamp(5, 0, 10) == 5\n"
                "    assert clamp(99, 0, 10) == 10\n"
            )
        reply = json.dumps({"files": [{"path": "tests/test_calc.py", "content": code}]}, ensure_ascii=False)
        return {
            "ok": True,
            "text": reply,
            "prompt_tokens": 120,
            "completion_tokens": 60,
            "total_tokens": 180,
            "finish_reason": "stop",
            "truncated": False,
            "elapsed_seconds": 0.42,
            "device": "DemoGPU-Radeon-64G",
            "vram_total": 64 * 1024**3,
            "vram_free": 60 * 1024**3,
            "vram_used": 3 * 1024**3,
            "host_ram_total": 32 * 1024**3,
            "host_ram_free": 24 * 1024**3,
            "repo": "Qwen/Qwen2.5-1.5B-Instruct",
            "commit": "a" * 40,
            "license": "apache-2.0",
            "dtype": "bfloat16",
            "load_count": 1,
            "request_count": n,
            "simulated": True,
        }

    attended.set_test_session({
        "state": "ready", "ready": True, "site": "https://demo-aup.invalid", "session_id": "test-session",
        "repo": "Qwen/Qwen2.5-1.5B-Instruct", "ref": "main", "commit": "a" * 40,
        "license": "apache-2.0", "dtype": "bfloat16", "device": "DemoGPU-Radeon-64G",
        "vram_total": 64 * 1024**3, "vram_free": 60 * 1024**3, "vram_used": 3 * 1024**3,
        "host_ram_total": 32 * 1024**3, "host_ram_free": 24 * 1024**3,
        "context_limit": 8192, "load_count": 1, "request_count": 0, "simulated": True,
    }, fake_infer)

    try:
        monkeypatch.setattr(web_app.app.state, "personal_desktop", True, raising=False)
        client = TestClient(web_app.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000),
                            headers={"Sec-Fetch-Site": "same-origin"})
        # Verify status endpoint reports ready session
        st = client.get("/api/aup/attended-session").json()
        assert st["ready"] is True
        assert st["repo"] == "Qwen/Qwen2.5-1.5B-Instruct"

        # Verify preflight & prompt preview succeed cleanly for attended_session
        pf = client.post("/api/preflight", json={
            "runs_dir": str(runs_dir),
            "project_dir": str(proj),
            "focus_files": ["src/calc.py"],
            "requirements": "clamp(x, lo, hi) clamps x into [lo, hi].",
            "model_mode": "aup",
            "aup_transport": "attended_session",
            "model": "Qwen/Qwen2.5-1.5B-Instruct",
            "temperature": 0.7,
            "max_tokens": 1024,
        })
        assert pf.status_code == 200, pf.text
        pf_data = pf.json()
        assert pf_data["ok"] is True, pf_data
        assert "专用窗口推理会话" in pf_data["info"]["auth_source"]

        pp = client.post("/api/prompt/preview", json={
            "project_dir": str(proj),
            "focus_files": ["src/calc.py"],
            "requirements": "clamp(x, lo, hi) clamps x into [lo, hi].",
            "model_mode": "aup",
            "aup_transport": "attended_session",
            "max_tokens": 1024,
        })
        assert pp.status_code == 200, pp.text
        assert "clamp" in pp.json().get("prompt", "")

        # Practice 1 directly via /api/runs/start with model_mode="aup" (NO AUP_API_TOKEN!)
        p1_resp = client.post("/api/runs/start", json={
            "runs_dir": str(runs_dir),
            "project_dir": str(proj),
            "focus_files": ["src/calc.py"],
            "requirements": "clamp(x, lo, hi) clamps x into [lo, hi].",
            "variant": "Cloud-P1",
            "model_mode": "aup",
            "aup_transport": "attended_session",
            "aup_model_source": "attended_session",
            "model": "Qwen/Qwen2.5-1.5B-Instruct",
            "temperature": 0.7,
            "max_tokens": 1024,
            "aup_batch_mode": "merged",
            "defect_limit": 0,
        })
        assert p1_resp.status_code == 200, p1_resp.text
        p1_job = _wait_job(client, p1_resp.json()["id"])
        assert p1_job["status"] == "succeeded", p1_job
        p1_exp = p1_job["result"]["experiment"]
        p1_rj = json.loads((runs_dir / p1_exp / "run.json").read_text(encoding="utf-8"))
        assert p1_rj["model_mode"] == "aup"
        assert p1_rj["aup_transport"] == "attended_session"
        assert p1_rj["platform_kind"] == "cloud"
        assert p1_rj["hardware_evidence"]["gpu_name"] == "DemoGPU-Radeon-64G"
        assert p1_rj["cloud_simulated"] is True

        # Practice 2 directly via /api/runs/{p1_exp}/revise (reusing SAME loaded AUP GPU session!)
        fb = client.get(f"/api/runs/{p1_exp}/feedback", params={"runs_dir": str(runs_dir)}).json()
        assert fb["coverage_gap_count"] >= 1
        p2_resp = client.post(f"/api/runs/{p1_exp}/revise", json={
            "runs_dir": str(runs_dir),
            "source_attempt": fb["attempt"],
            "preview_sha256": fb["preview_sha256"],
            "revision_variant": "Cloud-P2",
            "defect_limit": 0,
        })
        assert p2_resp.status_code == 200, p2_resp.text
        p2_job = _wait_job(client, p2_resp.json()["id"])
        assert p2_job["status"] == "succeeded", p2_job
        p2_exp = p2_job["result"]["experiment"]

        # Practice 3 directly via /api/runs/start with strict_single_variable temperature override!
        p3_resp = client.post("/api/runs/start", json={
            "runs_dir": str(runs_dir),
            "baseline_run": p1_exp,
            "variant": "Cloud-P3",
            "strict_single_variable": True,
            "expected_variable": "temperature",
            "overrides": {"temperature": 0.4},
            "defect_limit": 0,
        })
        assert p3_resp.status_code == 200, p3_resp.text
        p3_job = _wait_job(client, p3_resp.json()["id"])
        assert p3_job["status"] == "succeeded", p3_job
        p3_exp = p3_job["result"]["experiment"]
        assert [c["temperature"] for c in infer_calls] == [0.7, 0.7, 0.4]

        for name in (p1_exp, p2_exp, p3_exp):
            assert json.loads((runs_dir / name / "run.json").read_bytes())["aup_session_id"] == "test-session"
        # Attach reconciled cloud billing row & check secret rejection
        bad_bill = client.post("/api/runs/attach-cloud-billing", json={
            "runs_dir": str(runs_dir),
            "experiments": [p1_exp],
            "points_row": {"id": "test-session", "note": "sk-" + "proj-" + "1234567890abcdef123456"},
        })
        assert bad_bill.status_code == 400
        # Only the settled server-side ledger is authoritative. The client
        # selects the observation and cannot substitute a different price.
        def settled(number):
            assert number == "test-session"
            return {"id":number, "estimate":120, "opening":1090, "closing":1072,
                    "net":18, "declared":None, "unit":"积分"}
        monkeypatch.setattr(attended, "settled_session_row", settled)
        ok_bill = client.post("/api/runs/attach-cloud-billing", json={
            "runs_dir": str(runs_dir),
            "experiments": [p1_exp, p2_exp, p3_exp],
            "points_row": {"id": "test-session", "net": 999},
        })
        assert ok_bill.status_code == 200, ok_bill.text

        # Compare all 3 cloud runs in /api/compare
        cmp = client.get("/api/compare", params={"runs_dir": str(runs_dir), "experiments": f"{p1_exp},{p2_exp},{p3_exp}"}).json()
        assert len(cmp["experiments"]) == 3
        costs = [row["cost_summary"] for row in cmp["experiments"]]
        assert [v["net"] for v in costs] == [18, None, None]
        assert "净减 18" in costs[0]["display"]
        assert all(v.get("shared_reference") for v in costs[1:])
        for row in cmp["experiments"]:
            assert row["platform_kind"] == "cloud"
            assert "DemoGPU-Radeon-64G" in row["hardware_summary"]
            assert "64.0 GiB" in row["hardware_summary"]
            assert row["simulated_evidence"] is True
    finally:
        attended.set_test_session(None)


# ---------------------------------------------------------------------------
# 3. R15 P3 A-02: IP literal subdomain protection in workspace_model
# ---------------------------------------------------------------------------

def test_r16_workspace_model_ip_literal_host_allowed():
    assert workspace_model._host_allowed("192.0.2.10", "https://192.0.2.10") is True
    assert workspace_model._host_allowed("evil.192.0.2.10", "https://192.0.2.10") is False
    assert workspace_model._host_allowed("sub.mirror.example.invalid", "https://mirror.example.invalid") is True


def test_r16_cloud_models_clean_default_ui(local_site):
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 960})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            view = page.locator(".cloud-frame")
            expect(view.get_by_label("AUP 站点")).to_be_visible()
            expect(view.locator("#cloudRepo")).to_have_count(0)
            page.get_by_role("button",name="新建模型",exact=True).click()
            expect(page.locator("#mp-mode")).to_have_value("aup")
            expect(page.locator("#mp-model")).to_be_visible()
            expect(page.locator("#mp-aup-retain")).to_be_checked()
            expect(view.get_by_test_id("legacy-cloud-modes")).to_have_count(0)
            expect(page.get_by_test_id("legacy-token-panel")).to_have_count(0)
            assert not errors, errors
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 4. In-platform ordinary-user boot/stop + live-test bug regressions (P1/P2/P3)
# ---------------------------------------------------------------------------

def test_r16_defect_injection_clears_pyc_same_second(tmp_path):
    """P1 regression: same-length Python mutation within the same second must not hit stale .pyc."""
    import project_runner as pr
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "tests").mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n', encoding="utf-8")
    (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "math_ops.py").write_text(
        "def double_eq(a: int, b: int) -> int:\n"
        "    if a == b:\n"
        "        return 2 * a\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    attempt = tmp_path / "attempt"
    (attempt / "executed_tests" / "tests").mkdir(parents=True)
    (attempt / "inputs").mkdir(parents=True)
    (attempt / "executed_tests" / "tests" / "test_ops.py").write_text(
        "from src.math_ops import double_eq\n\n"
        "def test_eq():\n"
        "    assert double_eq(3, 3) == 6\n"
        "    assert double_eq(3, 4) == 7\n",
        encoding="utf-8",
    )
    (attempt / "inputs" / "run.json").write_text(json.dumps({
        "framework": "Python / pytest",
        "test_command": [["{python}", "-m", "pytest", "-o", "junit_family=xunit1", "--junitxml=reports/junit.xml"]],
        "timeout_seconds": 60,
    }), encoding="utf-8")
    (attempt / "inputs" / "generated_files.json").write_text(json.dumps(["tests/test_ops.py"]), encoding="utf-8")
    res = pr.defect_injection(attempt, proj, ["src/math_ops.py"], limit=5, seed=1, progress=lambda *_: None)
    assert res["status"] == "完成"
    assert res["judged"] >= 2
    assert res["detected"] == res["judged"], f"Expected 100% detection without stale .pyc: {res}"


def test_r16_cross_platform_reads_requirements_txt_and_scan_lines(tmp_path):
    """P2/P3 regression: enrich_comparison_row hashes requirements.txt; scan_project_dir reports lines > 0."""
    from utt import cross_platform
    proj = _make_sample_project(tmp_path)
    scanned = runner_bridge.scan_project_dir(str(proj))
    calc_entry = next(f for f in scanned["files"] if f["path"] == "src/calc.py")
    assert calc_entry["lines"] == 6

    e1 = tmp_path / "exp_local"
    e2 = tmp_path / "exp_api"
    for d in (e1, e2):
        d.mkdir()
        (d / "requirements.txt").write_text("Verify clamp(x, lo, hi) bounds.", encoding="utf-8")
    r1 = cross_platform.enrich_comparison_row(
        {"name": "local", "model": "m1", "model_mode": "local", "configured_temperature": 0.2, "configured_max_tokens": 2048},
        {"model_mode": "local", "project_dir": str(proj), "focus_files": ["src/calc.py"]},
        exp_dir=e1,
    )
    r2 = cross_platform.enrich_comparison_row(
        {"name": "api", "model": "m2", "model_mode": "api", "configured_temperature": 0.2, "configured_max_tokens": 2048},
        {"model_mode": "api", "project_dir": str(proj), "focus_files": ["src/calc.py"]},
        exp_dir=e2,
    )
    assert r1["requirements_fingerprint"] and r1["requirements_fingerprint"] == r2["requirements_fingerprint"]
    audit = cross_platform.audit_cross_platform([r1, r2])
    assert audit["same_requirements"] is True
    assert audit["attribution_verdict"] == "controlled_comparable", audit


def test_r16_attended_boot_and_stop_lifecycle(tmp_path, monkeypatch):
    """In-platform ordinary-user boot/stop enforces consent, budget, pending lock, modal stop, and two-pass Stopped."""
    from types import SimpleNamespace as NS
    from backend import attended_session as asess, config, managed, point_ledger, portal
    from backend.deploy_spec import Denied

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    SITE = "https://aup.example.invalid"
    OWNER = portal.fingerprint("alice")
    CARD = {"resource": "gpu-basic", "accelerator": "gpu-a", "name": "Demo 64G", "label": "64 GB", "capacity": 64 * 10**9}
    QUOTE = {"minutes": 15, "budget": 45, "cost": 30, "balance": 1000, "gpu": "Demo 64G", "blocked": False}

    clicks = {"launch": 0, "stop": 0, "confirm": 0}
    state = {"running": False, "balance": 1000}

    class FakeLoc:
        def __init__(self, kind, visible=True, enabled=True, count=1):
            self._kind, self._visible, self._enabled, self._count = kind, visible, enabled, count
        def count(self): return self._count
        def is_visible(self): return self._visible
        def is_enabled(self): return self._enabled
        def all(self): return [self] if self._count else []
        @property
        def first(self): return self
        def get_by_role(self, _role, name="", exact=False):
            if self._kind == "aside" and name == "Launch Server":
                return FakeLoc("launch", visible=True, enabled=True, count=1)
            if self._kind == "dialog" and name == "Stop Server":
                return FakeLoc("confirm", visible=True, enabled=True, count=1)
            return FakeLoc("none", visible=False, enabled=False, count=0)
        def click(self, **_kw):
            if self._kind == "launch":
                clicks["launch"] += 1
                state["running"] = True
            elif self._kind == "stop":
                clicks["stop"] += 1
            elif self._kind == "confirm":
                clicks["confirm"] += 1
                state["running"] = False
                state["balance"] = 985

    class FakePage:
        def __init__(self, url):
            self.url = url
            self._closed = False
        def is_closed(self): return self._closed
        def close(self): self._closed = True
        def wait_for_timeout(self, _ms): pass
        def goto(self, url, **_kw): self.url = url
        def locator(self, sel):
            if "aside" in sel: return FakeLoc("aside")
            if "dialog" in sel: return FakeLoc("dialog", visible=bool(clicks["stop"] and state["running"]), count=1 if (clicks["stop"] and state["running"]) else 0)
            return FakeLoc("none", visible=False, count=0)
        def get_by_text(self, text, exact=False):
            return FakeLoc("stopped", visible=(not state["running"]), count=0 if state["running"] else 1)
        def get_by_role(self, _role, name="", exact=False):
            if name == "Stop Server" and state["running"]:
                return FakeLoc("stop", visible=True, enabled=True, count=1)
            return FakeLoc("none", visible=False, count=0)
        def evaluate(self, _js, _arg=None):
            return "status" if "kernelspecs" in _js else True

    spawn_page = FakePage(SITE + "/hub/spawn")
    win = attended.Window(SITE)
    win.context = NS(pages=[spawn_page], new_page=lambda: FakePage(SITE + "/hub/home"))
    win.catalog = ({"cards": [CARD], "max_bytes": CARD["capacity"]}, spawn_page, time.monotonic(), spawn_page.url)

    monkeypatch.setattr(portal, "home", lambda _ctx, _site: FakePage(SITE + "/hub/home"))
    monkeypatch.setattr(portal, "usage_history", lambda *a, **kw: {"count": 5, "recent": []})
    monkeypatch.setattr(portal, "identify", lambda _p: OWNER)
    monkeypatch.setattr(portal, "configure_card", lambda _p, _s, _c, _m, _b: dict(QUOTE))
    monkeypatch.setattr(portal, "stopped", lambda _ctx, _s: (OWNER, 5))
    monkeypatch.setattr(point_ledger, "observe", lambda _w, stopped=False: (
        (_ for _ in ()).throw(Denied("未停机")) if (stopped and state["running"]) else (OWNER, state["balance"])
    ))

    # Missing risk acknowledgement must fail closed without clicking Launch Server
    with pytest.raises(Denied):
        asess.call_boot(win, {"card": CARD, "minutes": 15, "budget": 45, "authorize": True, "ack_risk": False})
    assert clicks["launch"] == 0
    assert not managed.marker().exists()

    # Valid ordinary-user boot writes marker + ledger and clicks Launch Server once
    res = asess.call_boot(win, {"card": CARD, "minutes": 15, "budget": 45, "authorize": True, "ack_risk": True})
    assert res["ok"] is True and res["boot"]["phase"] == "starting"
    assert clicks["launch"] == 1
    assert managed.marker().is_file()
    assert len(res["rows"]) == 1 and res["rows"][0]["closing"] is None

    # Duplicate boot while active must be rejected
    with pytest.raises(Denied):
        asess.call_boot(win, {"card": CARD, "minutes": 15, "budget": 45, "authorize": True, "ack_risk": True})
    assert clicks["launch"] == 1

    # Simulate reaching JupyterLab -> boot_status reports lab_ready=True
    spawn_page.url = SITE + "/user/alice/lab"
    st = asess.call_boot_status(win)
    assert st["lab_ready"] is True and st["phase"] == "ready"

    # One-click stop handles Stop Server + confirmation modal, verifies Stopped twice, clears marker & closes ledger
    stopped = asess.call_stop(win)
    assert stopped["ok"] is True and stopped["stopped"] is True
    assert clicks["stop"] == 1 and clicks["confirm"] == 1
    assert not managed.marker().exists()
    assert stopped["balance"] == 985
    assert stopped["closed_row"]["net"] == 15
    assert stopped["delayed_billing_hint"] is False
    assert win.catalog is None and not win.parts and win.interactive_quote is None
    with pytest.raises(Denied, match="同步余额与算力"):
        win.inventory()
    assert clicks["launch"] == 1


def test_r16_portal_share_matches_official_aup_and_rejects_unsafe():
    """Official AUP shareableUrl omits gpu_count while legacy/mock portals include gpu_count=1."""
    from backend import portal

    card = {"resource": "Course-LLM", "accelerator": "strix-halo-8060s", "name": "Radeon 8060S"}
    assert portal._share_matches({"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"]}, card) is True
    assert portal._share_matches(
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["1"]}, card
    ) is True
    assert portal._share_matches(
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["2"]}, card
    ) is False
    assert portal._share_matches({"resource": ["Course-LLM"], "accelerator": ["auto"]}, card) is False
    assert portal._share_matches(
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "autostart": ["true"]}, card
    ) is False


def test_r16_triple_quoted_trailing_artifact_recovery():
    """Small models (e.g. 1.5B) sometimes emit a stray trailing triple-quote after the closed JSON envelope."""
    from utt import model_output

    raw = (
        '```json\n'
        '{\n'
        '  "files": [\n'
        '    {\n'
        '      "path": "tests/test_manacher.py",\n'
        '      "content": """\n'
        'from src.manacher import manacher\n\n'
        'def test_empty():\n'
        '    assert manacher("") == ""\n'
        '"""\n'
        '    }\n'
        '  ]\n'
        '}\n'
        '"""\n'
        '```'
    )
    parsed = model_output.parse_reply(raw, allowed_test_dirs=["tests"])
    assert len(parsed["files"]) == 1
    assert parsed["files"][0]["path"] == "tests/test_manacher.py"
    assert 'assert manacher("") == ""' in parsed["files"][0]["content"]
    repair_types = [r["type"] for r in parsed["parse"]["repairs"]]
    assert "triple_quoted_content_raw" in repair_types
    assert "trailing_triple_quote_ignored" in repair_types

    # Arbitrary trailing non-triple-quote content must still be rejected
    bad = raw.replace('\n"""\n```', '\n{"extra": 1}\n```')
    with pytest.raises(model_output.ModelOutputParseError):
        model_output.parse_reply(bad, allowed_test_dirs=["tests"])


def test_r16_attended_status_get_readonly(client):
    """GET /api/deploy/attended/status is read-only and returns open=False when no window is active."""
    r = client.get("/api/deploy/attended/status")
    assert r.status_code == 200
    assert r.json() == {"open": False}


def test_r16_model_limits_for_aup_attended_session_readonly(client):
    """POST /api/models/limits supports model_mode=aup read-only from active attended session config.json."""
    r_empty = client.post("/api/models/limits", json={"model_mode": "aup", "model": "org/demo"})
    assert r_empty.status_code == 200
    assert "error" in r_empty.json() and not r_empty.json().get("context_limit")

    attended.set_test_session(
        {
            "state": "ready", "ready": True, "repo": "org/demo-7b", "commit": "a" * 40,
            "dtype": "bfloat16", "device": "Mock GPU 64G", "context_limit": 32768,
            "vram_total": 64 * 1024**3, "vram_free": 56 * 1024**3, "vram_used": 8 * 1024**3,
            "session_id": "sess-demo-01", "boot_minutes": 15,
            "boot_card": {"resource": "Course-LLM", "accelerator": "gpu-x"},
        },
        lambda prompt, max_tokens=2048, temperature=0.0: {"ok": True, "text": "{}"},
    )
    try:
        r_ok = client.post("/api/models/limits", json={"model_mode": "aup", "model": "org/demo-7b"})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["context_limit"] == 32768
        assert body["output_limit"] == 16384
        assert "config.json" in body["source"]
    finally:
        attended.set_test_session(None)


def test_r16_reasoning_tokens_truncation_diagnosis(tmp_path):
    """When finish_reason=length and reasoning_tokens consumed >=40% of output, error suggests disable_thinking."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import project_runner as pr

    payloads = [
        {
            "id": "c1", "model": "demo-reasoner",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "partial"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 2048, "total_tokens": 2548,
                      "completion_tokens_details": {"reasoning_tokens": 1917}},
        },
        {
            "id": "c2", "model": "demo-plain",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "partial"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 2048, "total_tokens": 2548,
                      "completion_tokens_details": {"reasoning_tokens": 0}},
        },
    ]

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps(payloads.pop(0)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args): pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ep = f"http://127.0.0.1:{srv.server_port}/v1/chat/completions"
        with pytest.raises(ValueError) as exc_reason:
            pr._send_prompt("hi", ep, "demo-reasoner", max_tokens=2048, temperature=0.2,
                            reply_path=tmp_path / "r1.txt", stream=False, usage={})
        assert "模型回复达到输出上限" in str(exc_reason.value)
        assert "1917/2048" in str(exc_reason.value)
        assert "请求关闭思考" in str(exc_reason.value)

        with pytest.raises(ValueError) as exc_plain:
            pr._send_prompt("hi", ep, "demo-plain", max_tokens=2048, temperature=0.2,
                            reply_path=tmp_path / "r2.txt", stream=False, usage={})
        assert "模型回复达到输出上限" in str(exc_plain.value)
        assert "思考链" not in str(exc_plain.value)
    finally:
        srv.shutdown()
        t.join(2)


def test_r16_attach_cloud_billing_confirms_shutdown_and_session_id(tmp_path):
    """Attaching a closed ledger row updates both run.json aup_shutdown and aup_execution.json shutdown.confirmed."""
    runs_dir = tmp_path / "runs"
    exp_dir = runs_dir / "20261226_Cloud-Demo_base_demo_0001"
    exp_dir.mkdir(parents=True)
    (exp_dir / "run.json").write_text(json.dumps({
        "model_mode": "aup", "platform_kind": "cloud", "aup_transport": "attended_session",
        "aup_session_id": "row-abc", "model": "org/demo", "status": "finished",
    }), encoding="utf-8")
    (exp_dir / "aup_execution.json").write_text(json.dumps({
        "provider": "aup_cloud", "mode": "attended_session", "session_id": "row-abc",
        "shutdown": {"managed_by": "user_attended_session", "confirmed": False, "note": "pending"},
    }), encoding="utf-8")

    # Open row (closing=None) must NOT mark shutdown confirmed
    res_open = runner_bridge.attach_cloud_billing(
        str(runs_dir), [exp_dir.name],
        {"id": "row-abc", "opening": 1000, "closing": None, "estimate": 30, "resource": "R", "gpu": "G"},
    )
    assert res_open["shutdown_confirmed"] is False
    assert json.loads((exp_dir / "aup_execution.json").read_text(encoding="utf-8"))["shutdown"]["confirmed"] is False

    # Closed row updates both run.json and aup_execution.json to confirmed=True
    res_closed = runner_bridge.attach_cloud_billing(
        str(runs_dir), [exp_dir.name],
        {"id": "row-abc", "opening": 1000, "closing": 970, "net": 30, "estimate": 45, "resource": "R", "gpu": "G"},
    )
    assert res_closed["shutdown_confirmed"] is True
    rj = json.loads((exp_dir / "run.json").read_text(encoding="utf-8"))
    ae = json.loads((exp_dir / "aup_execution.json").read_text(encoding="utf-8"))
    assert rj["aup_shutdown"]["confirmed"] is True and rj["aup_shutdown"]["reconciled_row_id"] == "row-abc"
    assert ae["shutdown"]["confirmed"] is True and ae["shutdown"]["reconciled_row_id"] == "row-abc"
    listed = runner_bridge.list_experiments(str(runs_dir))
    exps = listed["experiments"] if isinstance(listed, dict) else listed
    assert exps[0]["aup_session_id"] == "row-abc" and exps[0]["has_cloud_billing"] is True


def test_r16_revision_prompt_anti_overfit_guidance():
    """Practice 2 repair prompt guides models toward invariant/set assertions when multiple valid outputs exist."""
    from utt import practice
    prompt = practice.build_revision_prompt(
        repair_mode=True,
        group_tests={"tests/test_x.py": "def test_a(): assert f('babad') == 'bab'"},
        evidence_page={"test_execution": {"diagnostics": ["FAILED test_a"]}},
        initial_prompt="Write tests.",
    )
    assert "保留原有需求场景" in prompt
    assert "不变量或集合关系断言" in prompt


def test_r16_frontend_token_hints_visible_before_run(local_site):
    """Practice 1 exposes total token capacity & real-time anti-truncation hints before running (no details click)."""
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            page.goto(local_site + "/#/practice-1", wait_until="networkidle")
            panel = page.get_by_test_id("visible-token-params")
            expect(panel).to_be_visible()
            limits = page.get_by_test_id("model-limits-panel")
            expect(limits).to_be_visible()

            # Trigger thinking-mode truncation hint at max_tokens=2048
            max_tok_input = panel.locator("input[type='number']").nth(0)
            ctx_input = panel.locator("input[type='number']").nth(1)
            temp_input = panel.locator("input[type='number']").nth(2)
            max_tok_input.fill("2048")
            expect(page.get_by_test_id("token-param-hints")).to_contain_text("请求关闭思考")

            # Trigger high-temperature warning
            temp_input.fill("0.7")
            expect(page.get_by_test_id("token-param-hints")).to_contain_text("temperature=0.7")

            # Trigger overflow error and one-click fix
            ctx_input.fill("4096")
            max_tok_input.fill("5000")
            expect(page.get_by_test_id("token-limit-error")).to_be_visible()
            page.get_by_test_id("btn-fix-output").click()
            expect(page.get_by_test_id("token-limit-error")).to_have_count(0)
            assert int(max_tok_input.input_value()) < 4096
        finally:
            browser.close()


def test_r16_attended_persistent_profile_lifecycle(tmp_path, monkeypatch, client):
    """Dedicated per-site persistent login profile lives strictly under DATA_DIR and can be cleared safely."""
    from backend import app as app_mod, config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app_mod.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(app_mod, "_local_desktop", lambda _req: True)
    SITE = "https://portal.example.invalid"

    pdir = attended.profile_dir(SITE)
    assert pdir.is_relative_to(tmp_path / "aup-browser-profiles")
    assert "portal.example" not in pdir.name
    assert attended.has_saved_profile(SITE) is False

    status = client.get("/api/deploy/attended/status").json()
    assert status["open"] is False and not status.get("key") and not status.get("site")
    r0 = client.get("/api/deploy/attended/status", params={"site": SITE})
    assert r0.status_code == 200 and r0.json()["open"] is False and r0.json()["profile_saved"] is False

    # Simulate saved Chromium profile data
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "Preferences").write_text("{}", encoding="utf-8")
    assert attended.has_saved_profile(SITE) is True
    r1 = client.get("/api/deploy/attended/status", params={"site": SITE})
    assert r1.json()["profile_saved"] is True

    # clear_profile action cleans it up when no window is active
    cleared = attended.request({"action": "clear_profile", "site": SITE, "consent": True})
    assert cleared == {"cleared": True, "profile_saved": False}
    assert not pdir.exists()
    assert attended.has_saved_profile(SITE) is False






@pytest.mark.parametrize('kind', ['changing','unbound','settled','already_closed','unrelated_open'])
def test_stop_only_claims_ledger_update_for_an_actually_closed_record(tmp_path,monkeypatch,kind):
    from types import SimpleNamespace as NS
    from backend import attended_session, config, point_ledger, portal
    monkeypatch.setattr(config,'DATA_DIR',tmp_path)
    site='https://test.invalid'
    owner=portal.fingerprint('independent')
    page=NS(url=site+'/hub/home', is_closed=lambda:False,
            get_by_text=lambda *_a,**_k:NS(count=lambda:1),
            get_by_role=lambda *_a,**_k:NS(all=lambda:[]),close=lambda:None)
    w=attended.Window(site)
    w.context=NS(pages=[page])
    number='1'*24
    w.boot_state={'active':True,'id':number}
    monkeypatch.setattr(portal,'home',lambda *_a:page)
    monkeypatch.setattr(portal,'identify',lambda _p:owner)
    reads=iter([986,985] if kind=='changing' else [985,985])
    def observe(_w,stopped=False):
        assert stopped is True
        return owner,next(reads)
    monkeypatch.setattr(point_ledger,'observe',observe)
    scope=point_ledger.bind(w,owner)
    if kind!='unbound':
        key='2'*24 if kind=='unrelated_open' else number
        point_ledger.ledger(scope,create=(key,'attended',dict(resource='test',accelerator='test'),
                                        dict(minutes=15,cost=30,balance=1000,gpu='test')))
        if kind=='already_closed':
            point_ledger.ledger(scope,close=(key,990))
    before=point_ledger.ledger(scope)
    reply=attended_session.call_stop(w)
    after=point_ledger.ledger(scope)
    assert reply['ok'] and reply['stopped'] and not reply['boot']['active'] and reply['rows']==after
    assert next(reads,None) is None
    msg=reply['boot']['message']
    if kind=='settled':
        assert '并更新积分账本' in msg
        assert reply['closed_row']['net']==15 and after[0]['closing']==985
    else:
        assert after==before and reply['closed_row'] is None
        assert '并更新积分账本' not in msg
        if kind=='changing':assert '核对余额' in msg or '待核账' in msg
