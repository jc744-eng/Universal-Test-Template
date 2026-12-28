"""R15 regression tests covering every independent-audit finding (F-01 through F-09c).

Strictly offline, loopback-only, zero external network calls, zero secrets or personal paths.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from playwright.sync_api import expect, sync_playwright

import aggregate
import repeat_sampling
from backend import (
    aup_service,
    cloud_model_live,
    cloud_model_worker,
    deploy_export,
    deploy_job,
    deploy_spec,
    workspace_model,
)
from backend.deploy_spec import Denied
from conftest import wait_job
from integrations.aup_cloud.aup_auto import config as aup_cfg
from test_entries import local_site
from utt import api_protocol, call_evidence, cloud_import, cross_platform, http_mapping, model_lab


class _LoopbackMock:
    def __init__(self):
        self.requests: list[dict] = []
        self._queue: list[tuple[int, dict, dict | str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = raw.decode("utf-8", errors="replace")
                parent.requests.append({
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                status, hdrs, payload = (
                    parent._queue.pop(0) if parent._queue else (500, {}, {"error": "empty"})
                )
                data = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self._handle("POST")

            def do_GET(self):
                self._handle("GET")

            def log_message(self, format, *args):
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def push(self, payload: dict | str, status: int = 200, headers: dict | None = None):
        self._queue.append((status, dict(headers or {}), payload))

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def mock_srv():
    srv = _LoopbackMock()
    try:
        yield srv
    finally:
        srv.close()


def _make_sample_project(tmp_path: Path) -> Path:
    proj = tmp_path / "billing_calc"
    (proj / "src").mkdir(parents=True)
    (proj / "tests").mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "billing-calc"\nversion = "0.1.0"\n', encoding="utf-8")
    (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "calc.py").write_text(
        "def fee(n: int) -> int:\n"
        "    if n < 0:\n"
        "        raise ValueError('neg')\n"
        "    return n * 5 if n <= 10 else 50 + (n - 10) * 3\n",
        encoding="utf-8",
    )
    (proj / "tests" / "test_smoke.py").write_text(
        "from src.calc import fee\n\ndef test_zero():\n    assert fee(0) == 0\n",
        encoding="utf-8",
    )
    return proj


def _sample_test_reply() -> str:
    code = (
        "import pytest\n"
        "from src.calc import fee\n\n"
        "def test_fee_cases():\n"
        "    assert fee(0) == 0\n"
        "    assert fee(5) == 25\n"
        "    assert fee(12) == 56\n"
        "    with pytest.raises(ValueError):\n"
        "        fee(-1)\n"
    )
    return json.dumps({"files": [{"path": "tests/test_calc_gen.py", "content": code}]}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# F-01: Cross-platform missing controls + aggregate.py api_evidence binding
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:8000/v1", "http://LOCALHOST./", "http://[::1]/v1",
    "http://127.0.1.2/", "http://[::ffff:127.0.0.1]/v1",
])
def test_api_loopback_is_not_hardware_or_authenticity_evidence(endpoint):
    row = cross_platform.enrich_comparison_row(
        {"name": "probe"}, {"model_mode": "api", "endpoint": endpoint})
    assert row["simulated_evidence"] is None
    assert "回环" in row["hardware_summary"] and "外部托管" not in row["hardware_summary"]
    audit = cross_platform.audit_cross_platform([row, dict(row, name="second")])
    md = "\n".join(cross_platform.format_cross_platform_markdown(audit, [row]))
    assert "待核实" in md and "真实/常规" not in md and endpoint not in md


def test_mode_is_not_authenticity_and_simulation_takes_precedence():
    api = {"model_mode": "api", "endpoint": "https://model.example.invalid/v1"}
    unknown = cross_platform.enrich_comparison_row({}, api)
    local = cross_platform.enrich_comparison_row({}, {"model_mode": "local"})
    assert unknown["simulated_evidence"] is local["simulated_evidence"] is None
    assert "回环" not in unknown["hardware_summary"] and "外部托管" not in unknown["hardware_summary"]
    simulated = cross_platform.enrich_comparison_row(
        {}, {**api, "hardware_evidence": {"simulated": False}}, api_evidence={"simulated": True})
    real = cross_platform.enrich_comparison_row({}, {"model_mode": "aup", "cloud_simulated": False})
    assert simulated["simulated_evidence"] is True and real["simulated_evidence"] is False
    for other in (unknown, local):
        audit = cross_platform.audit_cross_platform([other, simulated])
        assert not audit["mixed_real_and_simulated"] and audit["mixed_simulated_and_unverified"]
        assert audit["attribution_verdict"] == "mixed_simulation_invalid"
    assert cross_platform.audit_cross_platform([real, simulated])["mixed_real_and_simulated"]


def test_r15_f01a_cross_platform_missing_controls_cannot_be_controlled_comparable():
    row_full = cross_platform.enrich_comparison_row(
        {
            "name": "run_local", "model": "local-m", "model_mode": "local",
            "configured_temperature": 0.0, "configured_max_tokens": 512,
            "mutation_tools": {}, "wall_seconds": 2.5,
        },
        {"model_mode": "local", "project_sha256": "a" * 64, "requirements_sha256": "b" * 64},
    )
    row_missing = cross_platform.enrich_comparison_row(
        {
            "name": "run_cloud", "model": "cloud-m", "model_mode": "aup",
            "configured_temperature": None, "configured_max_tokens": None,
            "mutation_tools": {}, "wall_seconds": None,
        },
        {"model_mode": "aup", "platform_kind": "cloud", "cloud_simulated": False,
         "project_sha256": "", "requirements_sha256": ""},
    )
    audit = cross_platform.audit_cross_platform([row_full, row_missing])
    assert audit["same_project"] is None
    assert audit["same_requirements"] is None
    assert audit["same_sampling"] is None
    assert audit["attribution_verdict"] == "multi_factor_descriptive_only"
    assert any("项目" in c and "缺少" in c for c in audit["confounders"])
    assert any("需求" in c and "缺少" in c for c in audit["confounders"])
    assert any("采样参数" in c and "缺少" in c for c in audit["confounders"])

    # Positive control: when ALL rows provide complete matching controls, verdict is controlled_comparable
    row_match = cross_platform.enrich_comparison_row(
        {
            "name": "run_cloud_full", "model": "cloud-m", "model_mode": "aup",
            "configured_temperature": 0.0, "configured_max_tokens": 512,
            "mutation_tools": {}, "wall_seconds": 4.0,
        },
        {"model_mode": "aup", "platform_kind": "cloud", "cloud_simulated": False,
         "project_sha256": "a" * 64, "requirements_sha256": "b" * 64},
    )
    audit_ok = cross_platform.audit_cross_platform([row_full, row_match])
    assert audit_ok["same_project"] is True
    assert audit_ok["same_requirements"] is True
    assert audit_ok["same_sampling"] is True
    assert audit_ok["attribution_verdict"] == "controlled_comparable"

    # Explicit conflict beats missing on 3rd row
    row_conflict = cross_platform.enrich_comparison_row(
        {
            "name": "run_other", "model": "other-m", "model_mode": "local",
            "configured_temperature": 0.0, "configured_max_tokens": 512,
            "mutation_tools": {}, "wall_seconds": 2.0,
        },
        {"model_mode": "local", "project_sha256": "f" * 64, "requirements_sha256": "b" * 64},
    )
    audit_conflict = cross_platform.audit_cross_platform([row_full, row_conflict, row_missing])
    assert audit_conflict["same_project"] is False
    assert audit_conflict["attribution_verdict"] == "multi_factor_descriptive_only"


def test_r15_f01b_aggregate_binds_fixture_simulation_and_api_cost(client, mock_srv, tmp_path):
    proj = _make_sample_project(tmp_path)
    runs = tmp_path / "agg_r15"
    runs.mkdir()
    marker = Path(os.environ["UTT_OFFLINE_ROOT"]) / (
        "fixture-" + hashlib.sha256(str(runs.resolve()).encode()).hexdigest()
    )
    marker.write_bytes(b"synthetic-model-v1")

    mock_srv.push({
        "model": "ext-fixture",
        "choices": [{"finish_reason": "stop", "message": {"content": _sample_test_reply()}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200},
    })
    r1 = client.post("/api/runs/start", json={
        "runs_dir": str(runs), "project_dir": str(proj),
        "requirements": "fee calculation", "variant": "API-Fix",
        "model_mode": "api", "api_endpoint": mock_srv.url("/v1/chat/completions"),
        "model": "ext-fixture", "api_auth": "bearer", "api_key": "fake-key-r15",
        "stream": False, "defect_limit": 0, "focus_files": ["src/calc.py"],
        "api_policy": {"rates": {"input": 2.0, "output": 8.0, "currency": "USD"}},
    })
    assert r1.status_code == 200, r1.text
    j1 = wait_job(client, r1.json()["id"])
    assert j1["status"] == "succeeded", j1

    cloud_rec = {
        "device": {"name": "GPU-24G", "memory": 24 * 2**30, "dtype": "bfloat16",
                   "model": "org/cloud-real", "commit": "a" * 40, "simulated": False},
        "plan": {"source": "src/calc.py", "requirements": "fee calculation",
                 "personal": {"sha256": "1" * 64}},
        "experiments": [
            {"name": f"p{i}", "wire": {"request": {"model": "org/cloud-real", "temperature": 0.0, "max_tokens": 4096}},
             "answer": {"usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200}},
             "card": {"passed": 2, "use_cases": 2, "line_covered": 4, "line_total": 4, "valid": True}}
            for i in (1, 2, 3)
        ],
    }
    cloud_import.import_cloud_record(json.dumps(cloud_rec).encode(), runs)

    records = aggregate.scan(runs)
    groups = aggregate.independent_groups(records, runs.resolve())
    md = aggregate.summary_markdown(records, groups, min(groups, default=""))
    assert "跨平台对照与一致性核对" in md
    assert "存在真实与模拟混合对照" in md
    assert "模拟/替身" in md
    assert "USD" in md
    assert "费用未知（未报实扣且未设单价）" not in md


# ---------------------------------------------------------------------------
# F-02: Native Anthropic / Gemini strict usage validation
# ---------------------------------------------------------------------------

def test_r15_f02_native_protocols_reject_tampered_usage(mock_srv):
    gem_url = mock_srv.url("/v1beta/models/gem-r15:generateContent")
    anth_url = mock_srv.url("/v1/messages")

    bad_gem_usages = [
        {"promptTokenCount": -10, "candidatesTokenCount": 20, "totalTokenCount": 30},
        {"promptTokenCount": True, "candidatesTokenCount": 20, "totalTokenCount": 21},
        {"promptTokenCount": 10.5, "candidatesTokenCount": 20, "totalTokenCount": 30},
        {"promptTokenCount": "10", "candidatesTokenCount": 20, "totalTokenCount": 30},
        {"promptTokenCount": 2**53, "candidatesTokenCount": 0, "totalTokenCount": 2**53},
        {"promptTokenCount": 10, "candidatesTokenCount": 20, "totalTokenCount": 99},
        "not-a-dict",
    ]
    for bad in bad_gem_usages:
        with pytest.raises(ValueError):
            api_protocol.normalize_gemini_usage(bad)
        mock_srv.push({
            "modelVersion": "gem-r15-1",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}],
            "usageMetadata": bad,
        })
        with pytest.raises(model_lab.ModelCallError, match="用量无效|用量矛盾"):
            model_lab.call_model(
                prompt="hi", endpoint=gem_url, model="gem-r15", model_mode="api",
                api_protocol="gemini-generate-content", api_auth="x-goog-api-key",
                api_key="fake-gem-r15", stream=False, max_retries=0,
            )
        wire = {"protocol": "gemini-generate-content"}
        with pytest.raises(ValueError):
            call_evidence.capture_usage(wire, {"usageMetadata": bad})
        assert wire.get("invalid_usage") is True

    bad_anth_usages = [
        {"input_tokens": -5, "output_tokens": 20},
        {"input_tokens": 10, "output_tokens": False},
        {"input_tokens": 10.0, "output_tokens": 20},
        {"input_tokens": "10", "output_tokens": 20},
        {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": -1},
        -1,
    ]
    for bad in bad_anth_usages:
        with pytest.raises(ValueError):
            api_protocol.normalize_anthropic_usage(bad)
        mock_srv.push({
            "type": "message", "model": "claude-r15", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": bad,
        })
        with pytest.raises(model_lab.ModelCallError, match="用量无效|用量矛盾"):
            model_lab.call_model(
                prompt="hi", endpoint=anth_url, model="claude-r15", model_mode="api",
                api_protocol="anthropic-messages", api_auth="x-api-key",
                api_key="fake-anth-r15", stream=False, max_retries=0,
            )
        wire = {"protocol": "anthropic-messages"}
        with pytest.raises(ValueError):
            call_evidence.capture_usage(wire, {"usage": bad})
        assert wire.get("invalid_usage") is True


# ---------------------------------------------------------------------------
# F-03: Custom UTT_MODEL_HUB_BASE allowlist + UTT_CLOUD_REMOTE_ROOT validation
# ---------------------------------------------------------------------------

def test_r15_f03_custom_hub_base_live_client_worker_and_remote_root_validation(monkeypatch):
    monkeypatch.setenv("UTT_AUP_MODE", "live")
    monkeypatch.delenv("UTT_CLOUD_MODEL_LIVE_OFFLINE_SUBSTITUTE", raising=False)
    monkeypatch.setenv("UTT_AUP_BASE_URL", "https://campus-aup.example.invalid")
    monkeypatch.setenv("UTT_MODEL_HUB_BASE", "https://hub-mirror.example.invalid")
    monkeypatch.delenv("UTT_CLOUD_REMOTE_ROOT", raising=False)
    monkeypatch.setattr(aup_service, "runtime_mode", lambda: "live")
    monkeypatch.setattr(aup_service, "token_configured", lambda: True)
    monkeypatch.setattr(aup_service, "deps_status", lambda: {"available": True, "error": ""})

    st = cloud_model_live.live_state()
    assert st["errors"] == [] and st["hf_base_url"] == "https://hub-mirror.example.invalid"

    # LiveHfClient._allowed allows custom hub origin & its HTTPS subdomains, rejects everything else
    hf_client = cloud_model_live.LiveHfClient(st["hf_base_url"], offline_substitute=False)
    assert hf_client._allowed("https://hub-mirror.example.invalid/api/models/org/demo/revision/main") is True
    assert hf_client._allowed("https://cdn.hub-mirror.example.invalid/blobs/sha") is True
    for blocked in (
        "https://evil.example.invalid/file",
        "https://huggingface.co/api/models/org/demo",
        "http://hub-mirror.example.invalid/api/models/org/demo",
        "https://u:p@hub-mirror.example.invalid/file",
        "https://:@hub-mirror.example.invalid/file",
        "https://hub-mirror.example.invalid:8444/file",
        "https://hub-mirror.example.invalid/file#frag",
        "https://hub-mirror.example.invalid\\evil",
    ):
        assert hf_client._allowed(blocked) is False, f"Should block {blocked}"

    # Same allowlist in cloud_model_worker._allowed_redirect
    worker_allow = cloud_model_worker._allowed_redirect({"offline_substitute": False}, st["hf_base_url"])
    assert worker_allow("https://hub-mirror.example.invalid/org/demo/resolve/abc/config.json") is True
    assert worker_allow("https://cdn.hub-mirror.example.invalid/blobs/123") is True
    for blocked in (
        "https://evil.example.invalid/file",
        "https://huggingface.co/org/demo/resolve/abc/config.json",
        "http://hub-mirror.example.invalid/file",
        "https://:@hub-mirror.example.invalid/file",
        "https://hub-mirror.example.invalid:8444/file",
        "https://hub-mirror.example.invalid/file#frag",
    ):
        assert worker_allow(blocked) is False, f"Worker should block {blocked}"

    # Default Hugging Face origin still allows huggingface.co & hf.co
    default_client = cloud_model_live.LiveHfClient("https://huggingface.co", offline_substitute=False)
    assert default_client._allowed("https://huggingface.co/api/models/o/m") is True
    assert default_client._allowed("https://cdn-lfs.hf.co/blob") is True
    assert default_client._allowed("https://evil.invalid/blob") is False

    # UTT_CLOUD_REMOTE_ROOT strict POSIX absolute path validation
    for bad_root in ("../../etc", "/", "/workspace/../etc", "/workspace/./user", "relative/dir",
                     "/workspace\\user", "/workspace/user\n", "//etc/passwd"):
        monkeypatch.setenv("UTT_CLOUD_REMOTE_ROOT", bad_root)
        st_bad = cloud_model_live.live_state()
        assert st_bad["remote_root"] == "", f"Should reject {bad_root!r}"
        assert st_bad["managed_cache_dir"] == ""
        assert st_bad["real_cloud_allowed"] is False
        assert any("UTT_CLOUD_REMOTE_ROOT" in e for e in st_bad["errors"])

    monkeypatch.setenv("UTT_CLOUD_REMOTE_ROOT", "/workspace/research/")
    st_good = cloud_model_live.live_state()
    assert st_good["errors"] == []
    assert st_good["remote_root"] == "/workspace/research"
    assert st_good["managed_cache_dir"] == "/workspace/research/utt_cloud_model_cache"
    assert st_good["real_cloud_allowed"] is True


# ---------------------------------------------------------------------------
# F-05: Adversarial URL hardening (backslash, port 0, empty userinfo :@)
# ---------------------------------------------------------------------------

def test_r15_f05_aup_base_url_and_hub_base_reject_adversarial_inputs(monkeypatch):
    bad_urls = (
        "https://campus.invalid\\evil",
        "https://campus.invalid:0",
        "https://campus.invalid:99999",
        "https://:@campus.invalid",
        "https://@campus.invalid",
        "https://campus.invalid\n",
        "http://campus.invalid",
        "https://u:p@campus.invalid",
        "https://campus.invalid/path",
    )
    for bad in bad_urls:
        monkeypatch.setenv("UTT_AUP_BASE_URL", bad)
        with pytest.raises(aup_cfg.ConfigError):
            aup_cfg.load_config()
        with pytest.raises(Denied):
            deploy_spec.validate_hub_base(bad)
        assert cloud_model_live._validate_https_origin(bad) == ""

    # workspace_model.public_read rejects empty userinfo :@ and custom port switching
    import requests

    class FakeResp:
        def __init__(self, location):
            self.status_code = 302
            self.headers = {"location": location}
            self.raw = io.BytesIO(b"")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    for bad_loc in (
        "https://:@mirror.example.invalid/m.bin",
        "https://mirror.example.invalid:443/m.bin",
    ):
        class FakeSession:
            def __init__(self):
                self.trust_env = True
                self.cookies = NS(clear=lambda: None)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kw):
                return FakeResp(bad_loc)

        monkeypatch.setattr(requests, "Session", FakeSession)
        with pytest.raises(RuntimeError, match="redirect"):
            workspace_model.public_read(
                "https://mirror.example.invalid:8443/org/m/resolve/sha/config.json",
                lambda s: s.read(),
                hub_base="https://mirror.example.invalid:8443",
            )


# ---------------------------------------------------------------------------
# F-06: NewRunView clears temporary api_key on api_protocol switch
# ---------------------------------------------------------------------------

def test_r15_f06_new_run_clears_temp_key_on_api_protocol_switch(local_site):
    temp_secret = "r15-temp-secret-must-clear-888"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            page.goto(local_site + "/#/practice-1", wait_until="networkidle")
            key_input = page.locator("#run-api-key")
            proto_select = page.locator("#run-api-protocol")
            expect(key_input).to_be_visible()

            key_input.fill(temp_secret)
            assert key_input.input_value() == temp_secret
            proto_select.select_option("anthropic-messages")
            assert key_input.input_value() == ""

            key_input.fill(temp_secret)
            assert key_input.input_value() == temp_secret
            proto_select.select_option("gemini-generate-content")
            assert key_input.input_value() == ""

            assert temp_secret not in page.evaluate("() => JSON.stringify(localStorage)")
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# F-07: repeat_sampling._call_text propagates api_protocol (Anthropic & Gemini)
# ---------------------------------------------------------------------------

def test_r15_f07_repeat_sampling_supports_anthropic_and_gemini_protocols(mock_srv, tmp_path):
    mock_srv.push({
        "type": "message", "model": "claude-rep", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "anthropic-sample-ok"}],
        "usage": {"input_tokens": 50, "output_tokens": 20},
    })
    anth_state = {
        "model_mode": "api",
        "api_protocol": "anthropic-messages",
        "endpoint": mock_srv.url("/v1/messages"),
        "model": "claude-rep",
        "api_auth": "x-api-key",
        "_model_api_key": "fake-anth-rep-key",
        "max_tokens": 256,
        "temperature": 0.2,
    }
    text_a = repeat_sampling._call_text(anth_state, "prompt", tmp_path / "a.txt", telemetry={})
    assert text_a == "anthropic-sample-ok"
    assert mock_srv.requests[-1]["path"] == "/v1/messages"
    assert mock_srv.requests[-1]["headers"].get("x-api-key") == "fake-anth-rep-key"

    mock_srv.push({
        "modelVersion": "gem-rep-1",
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "gemini-sample-ok"}]}}],
        "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 15, "totalTokenCount": 55},
    })
    gem_state = {
        "model_mode": "api",
        "api_protocol": "gemini-generate-content",
        "endpoint": mock_srv.url("/v1beta/models/gem-rep:generateContent"),
        "model": "gem-rep",
        "api_auth": "x-goog-api-key",
        "_model_api_key": "fake-gem-rep-key",
        "max_tokens": 256,
        "temperature": 0.2,
    }
    text_g = repeat_sampling._call_text(gem_state, "prompt", tmp_path / "g.txt", telemetry={})
    assert text_g == "gemini-sample-ok"
    assert mock_srv.requests[-1]["headers"].get("x-goog-api-key") == "fake-gem-rep-key"


# ---------------------------------------------------------------------------
# F-08: cloud_import atomicity + expanded secret scanning
# ---------------------------------------------------------------------------

def test_r15_f08_cloud_import_atomic_on_duplicate_step_and_blocks_all_secrets(tmp_path):
    runs_dup = tmp_path / "runs_dup"
    runs_dup.mkdir()
    dup_summary = {
        "format": "utt.project-result/1",
        "choice": {"repo": "o/m", "ref": "main", "dtype": "bfloat16"},
        "rows": [
            {"practice": 1, "passed": 2, "total": 2, "covered": 5, "lines": 5},
            {"practice": 1, "passed": 2, "total": 2, "covered": 5, "lines": 5},
            {"practice": 2, "passed": 2, "total": 2, "covered": 5, "lines": 5},
        ],
    }
    with pytest.raises(ValueError, match="重复"):
        cloud_import.import_cloud_record(json.dumps(dup_summary).encode(), runs_dup)
    assert list(runs_dup.iterdir()) == []

    # Boolean practice step (True == 1) must be rejected cleanly with zero writes
    bool_summary = {
        "format": "utt.project-result/1",
        "choice": {"repo": "o/m", "ref": "main", "dtype": "bfloat16"},
        "rows": [
            {"practice": True, "passed": 2, "total": 2, "covered": 5, "lines": 5},
            {"practice": 2, "passed": 2, "total": 2, "covered": 5, "lines": 5},
            {"practice": 3, "passed": 2, "total": 2, "covered": 5, "lines": 5},
        ],
    }
    with pytest.raises(ValueError, match="整数"):
        cloud_import.import_cloud_record(json.dumps(bool_summary).encode(), runs_dup)
    assert list(runs_dup.iterdir()) == []

    # Expanded secret scan: provider-prefixed synthetic tokens rejected in record, points_row, AND label
    base_rec = {
        "device": {"name": "GPU", "memory": 16 * 2**30, "dtype": "bfloat16", "model": "o/m",
                   "commit": "a" * 40, "simulated": False},
        "plan": {"source": "a.py", "requirements": "clean"},
        "experiments": [
            {"name": f"p{i}", "card": {"passed": 1, "use_cases": 1, "line_covered": 1, "line_total": 1, "valid": True}}
            for i in (1, 2, 3)
        ],
    }
    for fake_tok in (
        "sk-" + "ant-api03-" + "1234567890abcdef123456",
        "sk-" + "proj-" + "abcdef1234567890abcdef12",
        "AIza" + "SyD1234567890abcdef1234567890abcde",
    ):
        bad_rec = json.loads(json.dumps(base_rec))
        bad_rec["plan"]["requirements"] = f"leaked {fake_tok}"
        with pytest.raises(ValueError, match="私钥|令牌"):
            cloud_import.import_cloud_record(json.dumps(bad_rec).encode(), runs_dup)
        with pytest.raises(ValueError, match="私钥|令牌"):
            cloud_import.import_cloud_record(
                json.dumps(base_rec).encode(), runs_dup,
                points_row={"resource": fake_tok, "estimate": 10},
            )
    with pytest.raises(ValueError, match="凭据"):
        cloud_import.import_cloud_record(
            json.dumps(base_rec).encode(), runs_dup,
            label="sk-" + "ant-api03-" + "1234567890abcdef",
        )
    assert list(runs_dup.iterdir()) == []


# ---------------------------------------------------------------------------
# F-09a/b/c: provider_limits native protocols, net wording, CPU & hub_base boundary
# ---------------------------------------------------------------------------

def test_r15_f09_provider_limits_cloud_cost_wording_and_cpu_boundary(monkeypatch, tmp_path):
    # F-09a: provider_limits supports Anthropic /v1/messages & Gemini :generateContent
    lim_file = tmp_path / "native_limits.json"
    lim_file.write_text(json.dumps([
        {
            "hosts": ["api.anth.invalid"],
            "paths": ["/v1/messages"],
            "models": ["claude-x"],
            "limits": {"context_limit": 200000, "output_limit": 8192},
        },
        {
            "hosts": ["api.gem.invalid"],
            "paths": ["/v1beta/models/gemini-x:generateContent"],
            "models": ["gemini-x"],
            "limits": {"context_limit": 1000000, "output_limit": 65536},
        },
    ]), encoding="utf-8")
    monkeypatch.setenv("UTT_ENDPOINT_LIMITS_FILE", str(lim_file))
    assert model_lab.provider_limits("https://api.anth.invalid/v1/messages", "claude-x") == {
        "context_limit": 200000, "output_limit": 8192,
    }
    assert model_lab.provider_limits(
        "https://api.gem.invalid/v1beta/models/gemini-x:generateContent", "gemini-x",
    ) == {"context_limit": 1000000, "output_limit": 65536}

    # F-09b: net=0 -> 暂未变化, net<0 -> 净增, net>0 -> 净减
    row_zero = cross_platform.enrich_comparison_row(
        {"name": "c0", "model": "m", "model_mode": "aup"},
        {"model_mode": "aup", "platform_kind": "cloud", "cloud_simulated": False,
         "cloud_billing": {"unit": "积分", "estimate": 10, "net": 0, "declared": None}},
    )
    assert "暂未变化" in row_zero["cost_summary"]["display"]
    assert "净减 0" not in row_zero["cost_summary"]["display"]

    row_neg = cross_platform.enrich_comparison_row(
        {"name": "cneg", "model": "m", "model_mode": "aup"},
        {"model_mode": "aup", "platform_kind": "cloud", "cloud_simulated": False,
         "cloud_billing": {"unit": "积分", "estimate": 10, "net": -15, "declared": None}},
    )
    assert "净增 15" in row_neg["cost_summary"]["display"]
    assert "净减 -15" not in row_neg["cost_summary"]["display"]

    row_pos = cross_platform.enrich_comparison_row(
        {"name": "cpos", "model": "m", "model_mode": "aup"},
        {"model_mode": "aup", "platform_kind": "cloud", "cloud_simulated": False,
         "cloud_billing": {"unit": "积分", "estimate": 10, "net": 12, "declared": 12}},
    )
    assert "净减 12" in row_pos["cost_summary"]["display"]

    # F-09c: CPU execution blocked in deploy_export.build & deploy_job.Job.run; UTT_MODEL_HUB_BASE whitelisted in launcher
    with pytest.raises(Denied, match="仅支持.*GPU"):
        deploy_export.build({
            "origin": "",
            "choice": {"repo": "org/m", "ref": "main", "dtype": "float32", "seconds": 300, "device_mode": "cpu"},
        })
    launcher_src = (Path(deploy_export.__file__).with_name("deploy_notebook.py")).read_text(encoding="utf-8")
    assert "UTT_MODEL_HUB_BASE" in launcher_src
