"""Offline regression coverage for the 20 independent R16 counterexamples."""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from test_entries import local_site
from backend import app as app_mod, attended, attended_session as asess, config, managed, point_ledger, portal, runner_bridge
from backend.deploy_spec import Denied
from utt import api_protocol, cross_platform, model_output


# ---------------------------------------------------------------------------
# ADV-01: Persistent browser profile symlink/junction containment escape
# ---------------------------------------------------------------------------

def test_adv01_profile_dir_parent_junction_escape_clear_saved_profile(tmp_path, monkeypatch):
    """If DATA_DIR/aup-browser-profiles is a symlink/junction outside DATA_DIR,
    clear_saved_profile MUST refuse rather than deleting outside DATA_DIR."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "outside_victim"
    outside.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data_dir)

    site = "https://portal.example.invalid"
    site_hash = portal.fingerprint(site)[:24]
    victim_sub = outside / site_hash
    victim_sub.mkdir()
    sentinel = victim_sub / "important.txt"
    sentinel.write_text("DO NOT DELETE", encoding="utf-8")

    link_parent = data_dir / "aup-browser-profiles"
    # Create Windows directory junction via _winapi/os or symlink fallback (avoid shell inside isolated guard)
    created = False
    try:
        os.symlink(str(outside), str(link_parent), target_is_directory=True)
        created = True
    except OSError:
        try:
            import _winapi
            _winapi.CreateJunction(str(outside), str(link_parent))
            created = True
        except Exception:
            created = False
    assert created, "Could not create symlink or junction to test traversal boundary"

    # Expected safe behavior: refuse because resolved target escapes DATA_DIR / traverses link.
    with pytest.raises(Denied):
        attended.clear_saved_profile(site)
    assert sentinel.is_file(), "VULNERABILITY: clear_saved_profile deleted files OUTSIDE DATA_DIR via redirected link!"


# ---------------------------------------------------------------------------
# ADV-02: GET /api/deploy/attended/status leaks active session key across CORS/Sec-Fetch-Site
# ---------------------------------------------------------------------------

def test_adv02_attended_status_cross_origin_key_leak(monkeypatch):
    """GET /api/deploy/attended/status must not expose the active desktop session key
    to cross-origin / non-same-origin callers (e.g. CORS-allowed :5173 dev origin or Sec-Fetch-Site != same-origin)."""
    monkeypatch.setattr(app_mod.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(app_mod, "_local_desktop", lambda _req: True)

    fake_sess = NS(
        key="secret-capability-key-" + "a" * 24,
        persist=True,
        closed=threading.Event(),
        window=NS(
            site="https://portal.example.invalid",
            folder="utt-abcde",
            catalog=None,
            infer_session=None,
            boot_state=None,
            context=None,
        ),
    )
    monkeypatch.setattr(attended, "_current", fake_sess)

    client = TestClient(app_mod.app)
    resp = client.get(
        "/api/deploy/attended/status",
        headers={
            "Origin": "http://localhost:5173",
            "Sec-Fetch-Site": "same-site",
        },
    )
    body = resp.json()
    aca_origin = resp.headers.get("access-control-allow-origin", "")
    assert "key" not in body, (
        f"VULNERABILITY: GET /api/deploy/attended/status exposed session capability key "
        f"to cross-origin caller ({aca_origin}): status={resp.status_code}, keys={list(body.keys())}"
    )


# ---------------------------------------------------------------------------
# ADV-03: Persistent profile case/port canonicalization mismatch
# ---------------------------------------------------------------------------

def test_adv03_profile_dir_case_and_default_port_canonicalization(tmp_path, monkeypatch):
    """Origin hostnames are case-insensitive (RFC 3986) and :443 is default HTTPS port;
    profile_dir should map equivalent origins to the same isolated profile directory."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    p_lower = attended.profile_dir("https://portal.example.invalid/")
    p_upper = attended.profile_dir("https://PORTAL.Example.INVALID/")
    p_port = attended.profile_dir("https://portal.example.invalid:443/")
    assert p_lower == p_upper, f"Hostname case mismatch creates split profiles: {p_lower.name} != {p_upper.name}"
    assert p_lower != attended.profile_dir("https://portal.example.invalid:8443/")
    assert p_lower == p_port, f"Default :443 mismatch creates split profiles: {p_lower.name} != {p_port.name}"


# ---------------------------------------------------------------------------
# ADV-04: Attended profile & desktop fail-closed guards (should PASS)
# ---------------------------------------------------------------------------

def test_adv04_attended_guards_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    client = TestClient(app_mod.app)

    # Without personal_desktop=True (default when launched via uvicorn, not start.py), must fail closed
    monkeypatch.setattr(app_mod.app.state, "personal_desktop", False, raising=False)
    assert client.get("/api/deploy/attended/status", params={"site": "https://a.invalid"}).json() == {"open": False}
    r_post = client.post(
        "/api/deploy/attended",
        json={"action": "clear_profile", "site": "https://a.invalid", "consent": True},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_post.status_code == 403

    # Non-boolean persist rejected
    for bad_persist in (1, "true", None, [], {}):
        with pytest.raises(Denied):
            attended.request({"action": "open", "site": "https://a.invalid", "persist": bad_persist, "consent": True})

    # Invalid site URLs on clear_profile rejected
    for bad_site in (
        "http://a.invalid",
        "https://a.invalid/hub",
        "https://user:pass@a.invalid",
        "https://a.invalid:0",
        "https://a.invalid\\evil",
        "javascript:alert(1)",
        "../../etc/passwd",
    ):
        with pytest.raises(Denied):
            attended.request({"action": "clear_profile", "site": bad_site, "consent": True})

    # clear_profile while window is open must be rejected
    fake_open = NS(closed=threading.Event())
    monkeypatch.setattr(attended, "_current", fake_open)
    with pytest.raises(Denied):
        attended.request({"action": "clear_profile", "site": "https://a.invalid", "consent": True})
    monkeypatch.setattr(attended, "_current", None)

    # status endpoint with malformed site returns profile_saved=False without error
    monkeypatch.setattr(app_mod.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(app_mod, "_local_desktop", lambda _req: True)
    for bad_site in ("http://a.invalid", "../../etc", "javascript:alert(1)", "https://a.invalid:0"):
        r = client.get("/api/deploy/attended/status", params={"site": bad_site})
        assert r.status_code == 200
        assert r.json()["open"] is False and r.json()["profile_saved"] is False
        assert not r.json().get("key") and not r.json().get("site")


# ---------------------------------------------------------------------------
# ADV-05: call_boot ignores q["blocked"] (cluster at capacity) and clicks Launch Server!
# ---------------------------------------------------------------------------

def test_adv05_call_boot_must_reject_when_cluster_blocked(tmp_path, monkeypatch):
    """When portal.configure_card returns blocked=True (cluster at capacity / busy),
    call_boot MUST refuse without writing pending lock, ledger row, or clicking Launch Server."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    SITE = "https://aup.example.invalid"
    OWNER = portal.fingerprint("bob")
    CARD = {"resource": "gpu-basic", "accelerator": "gpu-a", "name": "Demo 64G", "label": "64 GB", "capacity": 64 * 10**9}
    BLOCKED_QUOTE = {"minutes": 15, "budget": 45, "cost": 30, "balance": 1000, "gpu": "Demo 64G", "blocked": True}

    clicks = {"launch": 0}

    class FakeLoc:
        def __init__(self, kind): self._kind = kind
        def count(self): return 1
        def is_visible(self): return True
        def is_enabled(self): return True
        def get_by_role(self, _r, name="", exact=False): return FakeLoc("launch")
        def click(self, **_kw): clicks["launch"] += 1

    class FakePage:
        url = SITE + "/hub/spawn"
        def is_closed(self): return False
        def locator(self, _sel): return FakeLoc("aside")
        def get_by_role(self, _r, name="", exact=False): return FakeLoc("launch")

    page = FakePage()
    win = attended.Window(SITE)
    win.context = NS(pages=[page])
    win.catalog = ({"cards": [CARD], "max_bytes": CARD["capacity"]}, page, time.monotonic(), page.url)
    monkeypatch.setattr(portal, "home", lambda *_: NS(close=lambda: None))
    monkeypatch.setattr(portal, "usage_history", lambda *a, **kw: {"count": 1, "recent": []})

    monkeypatch.setattr(portal, "identify_context", lambda _p, _s: OWNER)
    monkeypatch.setattr(portal, "configure_card", lambda _p, _s, _c, _m, _b: dict(BLOCKED_QUOTE))
    monkeypatch.setattr(portal, "stopped", lambda _ctx, _s: (OWNER, 1))
    monkeypatch.setattr(point_ledger, "observe", lambda _w, stopped=False: (OWNER, 1000))

    with pytest.raises(Denied):
        asess.call_boot(win, {"card": CARD, "minutes": 15, "budget": 45, "authorize": True, "ack_risk": True})
    assert not point_ledger.ledger(point_ledger.bucket(SITE, OWNER))
    assert not getattr(win, "boot_state", None)
    assert clicks["launch"] == 0, "VULNERABILITY: call_boot clicked Launch Server even though quote.blocked=True!"
    assert not managed.marker().exists(), "VULNERABILITY: call_boot wrote pending marker despite quote.blocked=True!"


# ---------------------------------------------------------------------------
# ADV-06: call_boot strict type / boundary validation
# ---------------------------------------------------------------------------

def test_adv06_call_boot_strict_argument_types(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    SITE = "https://aup.example.invalid"
    CARD = {"resource": "r", "accelerator": "a", "name": "GPU", "label": "64 GB", "capacity": 64 * 10**9}
    win = attended.Window(SITE)
    win.catalog = ({"cards": [CARD], "max_bytes": CARD["capacity"]}, NS(is_closed=lambda: False, url=SITE + "/hub/spawn"), time.monotonic(), SITE + "/hub/spawn")

    bad_payloads = [
        {"card": CARD, "minutes": 15, "budget": 45, "authorize": "true", "ack_risk": True},
        {"card": CARD, "minutes": 15, "budget": 45, "authorize": True, "ack_risk": 1},
        {"card": CARD, "minutes": True, "budget": 45, "authorize": True, "ack_risk": True},
        {"card": CARD, "minutes": 0, "budget": 45, "authorize": True, "ack_risk": True},
        {"card": CARD, "minutes": 241, "budget": 45, "authorize": True, "ack_risk": True},
        {"card": CARD, "minutes": 15, "budget": True, "authorize": True, "ack_risk": True},
        {"card": CARD, "minutes": 15, "budget": 0, "authorize": True, "ack_risk": True},
        {"card": CARD, "minutes": 15, "budget": -10, "authorize": True, "ack_risk": True},
    ]
    for p in bad_payloads:
        with pytest.raises(Denied):
            asess.call_boot(win, p)
    assert not managed.marker().exists()


# ---------------------------------------------------------------------------
# ADV-07: call_stop two-pass Stopped failure preserves pending lock & uncertain state
# ---------------------------------------------------------------------------

def test_adv07_call_stop_second_pass_failure_keeps_pending_and_uncertain(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    SITE = "https://aup.example.invalid"
    OWNER = portal.fingerprint("carol")
    managed.persist(managed.marker(), {
        "id": "a" * 24, "mode": "attended", "submitted": int(time.time()),
        "minutes": 15, "owner": OWNER, "before": 0, "site_hash": portal.fingerprint(SITE),
    })

    class FakeLoc:
        def __init__(self, cnt=0, vis=False): self._cnt, self._vis = cnt, vis
        def count(self): return self._cnt
        def is_visible(self): return self._vis
        def all(self): return [self] if self._cnt else []

    class FakePage:
        url = SITE + "/hub/home"
        def is_closed(self): return False
        def close(self): pass
        def get_by_text(self, _t, exact=False): return FakeLoc(1, True)
        def get_by_role(self, _r, name="", exact=False): return FakeLoc(0, False)

    win = attended.Window(SITE)
    win.context = NS(pages=[FakePage()])
    win.boot_state = {"active": True, "phase": "ready", "id": "a" * 24}

    calls = {"n": 0}
    def flaky_observe(_w, stopped=False):
        calls["n"] += 1
        if calls["n"] == 1:
            return (OWNER, 990)
        raise Denied("官网仍显示停止按钮")

    monkeypatch.setattr(portal, "home", lambda _ctx, _s: FakePage())
    monkeypatch.setattr(portal, "identify", lambda _p: OWNER)
    monkeypatch.setattr(point_ledger, "observe", flaky_observe)

    with pytest.raises(Denied):
        asess.call_stop(win)
    assert managed.marker().is_file(), "Pending marker MUST remain when second Stopped check fails"
    assert win.boot_state["phase"] == "uncertain"


# ---------------------------------------------------------------------------
# ADV-08: portal._share_matches adversarial query inputs
# ---------------------------------------------------------------------------

def test_adv08_portal_share_matches_adversarial():
    card = {"resource": "Course-LLM", "accelerator": "strix-halo-8060s", "name": "Radeon 8060S"}
    assert portal._share_matches({"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"]}, card) is True
    assert portal._share_matches({"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["1"]}, card) is True
    for bad in (
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["1", "2"]},
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["0"]},
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": ["01"]},
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "gpu_count": [""]},
        {"resource": ["Course-LLM", "other"], "accelerator": ["strix-halo-8060s"]},
        {"resource": ["Course-LLM"], "accelerator": ["AUTO"]},
        {"resource": ["Course-LLM"]},
        {"resource": ["Course-LLM"], "accelerator": ["strix-halo-8060s"], "extra": ["1"]},
    ):
        assert portal._share_matches(bad, card) is False, f"Should reject {bad}"


# ---------------------------------------------------------------------------
# ADV-09: attach_cloud_billing session mismatch, invalid closing, non-attended & atomicity
# ---------------------------------------------------------------------------

def _make_cloud_exp(runs_dir: Path, name: str, *, session_id: str = "", transport: str = "attended_session",
                    mode: str = "aup", platform_kind: str = "cloud", exec_shutdown_confirmed: bool = False) -> Path:
    exp = runs_dir / name
    exp.mkdir(parents=True, exist_ok=True)
    rj = {
        "model_mode": mode, "platform_kind": platform_kind, "aup_transport": transport,
        "aup_session_id": session_id, "model": "org/demo", "status": "finished",
    }
    (exp / "run.json").write_text(json.dumps(rj, ensure_ascii=False), encoding="utf-8")
    if mode == "aup":
        (exp / "aup_execution.json").write_text(json.dumps({
            "provider": "aup_cloud", "mode": transport or "live", "session_id": session_id,
            "shutdown": {"managed_by": "api" if transport != "attended_session" else "user_attended_session",
                         "confirmed": exec_shutdown_confirmed, "note": "initial"},
        }, ensure_ascii=False), encoding="utf-8")
    return exp


def test_adv09a_attach_cloud_billing_rejects_mismatched_session_id(tmp_path):
    """Attaching session B's ledger row onto an experiment belonging to session A MUST be rejected."""
    runs_dir = tmp_path / "runs"
    exp = _make_cloud_exp(runs_dir, "20261226_Cloud-Old_base_demo_0001", session_id="sess-OLD")
    with pytest.raises(ValueError):
        runner_bridge.attach_cloud_billing(
            str(runs_dir), [exp.name],
            {"id": "sess-NEW", "opening": 1000, "closing": 970, "net": 30, "estimate": 45},
        )
    ae = json.loads((exp / "aup_execution.json").read_text(encoding="utf-8"))
    assert ae["shutdown"]["confirmed"] is False, "VULNERABILITY: mismatched session overwrote shutdown.confirmed!"


def test_adv09b_attach_cloud_billing_rejects_invalid_closing_values(tmp_path):
    """Invalid non-integer closing values ('bad', '', False, -5, NaN) MUST NOT set shutdown.confirmed=True."""
    runs_dir = tmp_path / "runs"
    for idx, bad_closing in enumerate(("bad", "", False, True, -5, 1.0, "1", 2**53, float("inf"), float("nan"))):
        exp = _make_cloud_exp(runs_dir, f"20261226_Cloud-Bad{idx}_base_demo_0001", session_id=f"sess-{idx}")
        with pytest.raises(ValueError):
            runner_bridge.attach_cloud_billing(
                str(runs_dir), [exp.name],
                {"id": f"sess-{idx}", "opening": 1000, "closing": bad_closing, "estimate": 45},
            )
        assert "cloud_billing" not in json.loads((exp / "run.json").read_bytes())
        assert json.loads((exp / "aup_execution.json").read_bytes())["shutdown"]["confirmed"] is False


def test_adv09c_attach_cloud_billing_must_not_overwrite_non_attended_failed_shutdown(tmp_path):
    """A non-attended AUP run (e.g. legacy API mode whose shutdown failed) MUST NOT be marked confirmed by attended billing."""
    runs_dir = tmp_path / "runs"
    exp = _make_cloud_exp(runs_dir, "20261226_Legacy-AUP_base_demo_0001", session_id="", transport="api")
    with pytest.raises(ValueError):
        runner_bridge.attach_cloud_billing(
            str(runs_dir), [exp.name],
            {"id": "sess-1", "opening": 1000, "closing": 970, "net": 30, "estimate": 45},
        )


def test_adv09d_attach_cloud_billing_all_or_nothing_atomicity(tmp_path):
    """If one target in exp_names is invalid (e.g. a local run), NO target should be mutated."""
    runs_dir = tmp_path / "runs"
    cloud_exp = _make_cloud_exp(runs_dir, "20261226_Cloud-Ok_base_demo_0001", session_id="sess-1")
    local_exp = _make_cloud_exp(runs_dir, "20261226_Local-Bad_base_demo_0002", mode="local", platform_kind="local", transport="")
    before_rj = (cloud_exp / "run.json").read_text(encoding="utf-8")
    before_ae = (cloud_exp / "aup_execution.json").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        runner_bridge.attach_cloud_billing(
            str(runs_dir), [cloud_exp.name, local_exp.name],
            {"id": "sess-1", "opening": 1000, "closing": 970, "net": 30, "estimate": 45},
        )
    assert (cloud_exp / "run.json").read_text(encoding="utf-8") == before_rj, "VULNERABILITY: partial write on run.json!"
    assert (cloud_exp / "aup_execution.json").read_text(encoding="utf-8") == before_ae, "VULNERABILITY: partial write on aup_execution.json!"


# ---------------------------------------------------------------------------
# ADV-10: attended_session preflight must reject max_tokens >= context_window
# ---------------------------------------------------------------------------

def test_adv10_attended_session_preflight_rejects_max_tokens_ge_context_window(tmp_path):
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "tests").mkdir(parents=True)
    (proj / "src" / "a.py").write_text("def f(x): return x + 1\n", encoding="utf-8")
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()

    attended.set_test_session({
        "state": "ready", "ready": True, "repo": "org/demo", "commit": "a" * 40,
        "dtype": "bfloat16", "device": "Mock GPU", "context_limit": 8192,
        "vram_total": 64 * 1024**3, "vram_free": 60 * 1024**3, "vram_used": 4 * 1024**3,
    }, lambda *_a, **_kw: {"ok": True, "text": "{}"})
    try:
        client = TestClient(app_mod.app)
        pf = client.post("/api/preflight", json={
            "runs_dir": str(runs_dir), "project_dir": str(proj),
            "focus_files": ["src/a.py"], "requirements": "f adds 1",
            "model_mode": "aup", "aup_transport": "attended_session",
            "model": "org/demo", "context_window": 4096, "max_tokens": 5000,
        })
        assert pf.status_code == 200
        body = pf.json()
        assert body["ok"] is False, f"VULNERABILITY: attended_session preflight allowed max_tokens=5000 >= context_window=4096: {body}"
    finally:
        attended.set_test_session(None)


# ---------------------------------------------------------------------------
# ADV-11: api_headers adversarial security checks
# ---------------------------------------------------------------------------

def test_adv11_api_headers_adversarial_probes():
    # Strict rejects that must pass
    for bad in (
        {"X-Trace": "1", "x-trace": "2"},  # case duplicate
        {f"X-H-{i}": "v" for i in range(13)},  # >12 headers
        {"X-Trace": "中文"},  # non-ASCII
        {"X-Trace": "abc\r\nX-Inject: 1"},  # CRLF
        {"X-Trace": "abc\x00def"},  # NUL
        {"X-Trace": ""},  # empty
        {"X-Trace": "a" * 513},  # >512 chars
        {"Proxy-Authorization": "val"},
        {"X-Auth-Token": "val"},
        {"Set-Cookie": "a=b"},
        {"X-Forwarded-For": "1.2.3.4"},
        {"X-My-Password": "val"},
        {"X-User-Credential": "val"},
        {123: "val"},
        {"X-Trace": 123},
        "not-a-dict",
    ):
        with pytest.raises(ValueError):
            api_protocol.validate_api_headers(bad)

    # Probe additional secret-like patterns & token header names
    extra_secret_cases = [
        {"X-Trace": "Basic " + "dXNlcjpwYXNzMTIzNDU2"},
        {"X-Trace": "hf_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ123456"},
        {"X-Trace": "AKIA" + "IOSFODNN7EXAMPLE"},
        {"X-Trace": "-----BEGIN " + "RSA PRIVATE" + " KEY-----"},
        {"X-Trace": "-----BEGIN " + "PRIVATE" + " KEY-----"},
        {"X-Session-Token": "opaque-123456"},
        {"X-Other-ApIkEy": "opaque-123456"},
        {"X-Custom-Api-Key": "opaque-123456"},
    ]
    good = {"x-opencode-session": "demo", "HTTP-Referer": "https://example.invalid", "X-Title": "Example"}
    assert api_protocol.validate_api_headers(good) == good
    missed = []
    for case in extra_secret_cases:
        try:
            api_protocol.validate_api_headers(case)
            missed.append(case)
        except ValueError:
            pass
    assert not missed, f"Additional secret-shaped api_headers not blocked: {missed}"


# ---------------------------------------------------------------------------
# ADV-12: Triple-quoted trailing """ recovery adversarial boundaries
# ---------------------------------------------------------------------------

def test_adv12_triple_quoted_trailing_boundaries():
    good_triple = (
        '```json\n'
        '{"files": [{"path": "tests/test_a.py", "content": """\n'
        'def test_x():\n    assert 1 == 1\n'
        '"""}]}\n"""\n'
        '```'
    )
    res = model_output.parse_reply(good_triple, allowed_test_dirs=["tests"])
    assert len(res["files"]) == 1
    assert "triple_quoted_content_raw" in [r["type"] for r in res["parse"]["repairs"]]
    assert "trailing_triple_quote_ignored" in [r["type"] for r in res["parse"]["repairs"]]

    # Must ALL be rejected (both merged mode expected_path=None AND independent mode expected_path="tests/test_a.py")
    base_reject = [
        # Normal JSON (no triple quotes in content) + trailing """
        '{"files": [{"path": "tests/test_a.py", "content": "def test_x(): assert 1"}]}\n"""',
        # 4 trailing quotes
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n"""}]}\n""""',
        # Two trailing triple quotes
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n"""}]}\n""" """',
        # Trailing comment / text after """
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n"""}]}\n""" done',
        # Trailing second JSON object
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n"""}]}\n{"files":[]}',
        # Duplicate top-level files key + trailing """
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n"""}], "files": []}\n"""',
        # Duplicate path field + trailing """
        '{"files": [{"path": "tests/test_a.py", "path": "tests/test_b.py", "content": """\ndef test_x(): assert 1\n"""}]}\n"""',
        # Nested triple quotes inside content + trailing """
        '{"files": [{"path": "tests/test_a.py", "content": """\n"""doc"""\ndef test_x(): assert 1\n"""}]}\n"""',
        # Extra field in file object + trailing """
        '{"files": [{"path": "tests/test_a.py", "content": """\ndef test_x(): assert 1\n""", "extra": "x"}]}\n"""',
    ]
    must_reject = base_reject + [f"```json\n{s}\n```" for s in base_reject]
    for exp_path in (None, "tests/test_a.py"):
        for idx, sample in enumerate(must_reject):
            with pytest.raises(model_output.ModelOutputParseError, match=r".+"):
                model_output.parse_reply(sample, expected_path=exp_path, allowed_test_dirs=["tests"])


# ---------------------------------------------------------------------------
# ADV-13: POST /api/models/limits AUP model mismatch & invalid context_limit
# ---------------------------------------------------------------------------

def test_adv13_models_limits_aup_boundaries():
    client = TestClient(app_mod.app)
    attended.set_test_session({
        "state": "ready", "ready": True, "repo": "org/model-a", "commit": "a" * 40,
        "dtype": "bfloat16", "device": "Mock GPU", "context_limit": 32768,
    }, lambda *_a, **_kw: {"ok": True, "text": "{}"})
    try:
        # Different model name must NOT get model-a's limits
        r_diff = client.post("/api/models/limits", json={"model_mode": "aup", "model": "org/model-b"})
        assert r_diff.status_code == 200
        assert not r_diff.json().get("context_limit") and "error" in r_diff.json()

        # Negative / boolean context_limit must not return bogus context_limit
        attended.set_test_session({
            "state": "ready", "ready": True, "repo": "org/model-a", "commit": "a" * 40,
            "dtype": "bfloat16", "device": "Mock GPU", "context_limit": -10,
        }, lambda *_a, **_kw: {"ok": True, "text": "{}"})
        r_neg = client.post("/api/models/limits", json={"model_mode": "aup", "model": "org/model-a"})
        assert not (isinstance(r_neg.json().get("context_limit"), int) and r_neg.json()["context_limit"] <= 0), (
            f"Invalid negative context_limit returned: {r_neg.json()}"
        )
    finally:
        attended.set_test_session(None)


# ---------------------------------------------------------------------------
# ADV-14: reasoning_tokens truncation diagnosis boundaries (40% threshold, bool, chars fallback)
# ---------------------------------------------------------------------------

def test_adv14_reasoning_tokens_truncation_edge_cases(tmp_path):
    import project_runner as pr

    cases = [
        # Below 40% (819 / 2048 = 39.99%) -> should NOT blame thinking chain
        {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
         "usage": {"prompt_tokens": 100, "completion_tokens": 2048, "total_tokens": 2148,
                   "completion_tokens_details": {"reasoning_tokens": 819}}},
        # Exactly >= 40% (820 / 2048 = 40.04%) -> SHOULD blame thinking chain
        {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
         "usage": {"prompt_tokens": 100, "completion_tokens": 2048, "total_tokens": 2148,
                   "completion_tokens_details": {"reasoning_tokens": 820}}},
        # No reasoning_tokens count, but large reasoning_content -> character fallback
        {"choices": [{"message": {"content": "short", "reasoning_content": "r" * 400}, "finish_reason": "length"}],
         "usage": {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600}},
        # Boolean reasoning_tokens (Python bool is subclass of int!) -> must not crash or misreport "True/2048"
        {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
         "usage": {"prompt_tokens": 100, "completion_tokens": 2048, "total_tokens": 2148,
                   "completion_tokens_details": {"reasoning_tokens": True}}},
    ]

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps(cases.pop(0)).encode("utf-8")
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
        with pytest.raises(ValueError) as e_low:
            pr._send_prompt("hi", ep, "m", max_tokens=2048, temperature=0.0, reply_path=tmp_path / "1.txt", stream=False, usage={})
        assert "思考链" not in str(e_low.value)

        with pytest.raises(ValueError) as e_hi:
            pr._send_prompt("hi", ep, "m", max_tokens=2048, temperature=0.0, reply_path=tmp_path / "2.txt", stream=False, usage={})
        assert "820/2048" in str(e_hi.value) and "请求关闭思考" in str(e_hi.value)

        with pytest.raises(ValueError) as e_chr:
            pr._send_prompt("hi", ep, "m", max_tokens=500, temperature=0.0, reply_path=tmp_path / "3.txt", stream=False, usage={})
        assert "400 字符" in str(e_chr.value) and "请求关闭思考" in str(e_chr.value)

        with pytest.raises(ValueError) as e_bool:
            pr._send_prompt("hi", ep, "m", max_tokens=2048, temperature=0.0, reply_path=tmp_path / "4.txt", stream=False, usage={})
        assert "True/" not in str(e_bool.value), f"Bool reasoning_tokens misformatted: {e_bool.value}"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(2)


# ---------------------------------------------------------------------------
# ADV-15: Cross-platform requirements.txt mismatch / missing / mixed-simulation
# ---------------------------------------------------------------------------

def test_adv15_cross_platform_requirements_and_simulation_redlines(tmp_path):
    e1, e2, e3 = tmp_path / "e1", tmp_path / "e2", tmp_path / "e3"
    for d in (e1, e2, e3):
        d.mkdir()
    (e1 / "requirements.txt").write_text("Spec A", encoding="utf-8")
    (e2 / "requirements.txt").write_text("Spec B", encoding="utf-8")
    # e3 intentionally lacks requirements.txt

    base_rj = {"project_dir": str(tmp_path / "p"), "focus_files": ["src/a.py"]}
    r1 = cross_platform.enrich_comparison_row(
        {"name": "r1", "model": "m1", "model_mode": "local", "configured_temperature": 0.2, "configured_max_tokens": 2048},
        {**base_rj, "model_mode": "local"}, exp_dir=e1,
    )
    r2 = cross_platform.enrich_comparison_row(
        {"name": "r2", "model": "m2", "model_mode": "api", "configured_temperature": 0.2, "configured_max_tokens": 2048},
        {**base_rj, "model_mode": "api"}, exp_dir=e2,
    )
    r3 = cross_platform.enrich_comparison_row(
        {"name": "r3", "model": "m3", "model_mode": "aup", "configured_temperature": 0.2, "configured_max_tokens": 2048},
        {**base_rj, "model_mode": "aup", "cloud_simulated": True}, exp_dir=e3,
    )

    a_diff = cross_platform.audit_cross_platform([r1, r2])
    assert a_diff["same_requirements"] is False
    assert a_diff["attribution_verdict"] == "multi_factor_descriptive_only"

    a_mix = cross_platform.audit_cross_platform([r1, r3])
    assert a_mix["mixed_simulated_and_unverified"] is True
    assert a_mix["attribution_verdict"] == "mixed_simulation_invalid"
    declared = cross_platform.enrich_comparison_row(
        {"name": "declared"}, {**base_rj, "model_mode": "aup", "cloud_simulated": False}, exp_dir=e1,
    )
    assert cross_platform.audit_cross_platform([declared, r3])["mixed_real_and_simulated"] is True


# ---------------------------------------------------------------------------
# ADV-16: preview_feedback passes parent context_window / max_tokens / disable_thinking
# ---------------------------------------------------------------------------

def test_adv16_preview_feedback_passes_parent_token_params(tmp_path):
    runs_dir = tmp_path / "runs"
    exp = runs_dir / "20261226_P1_base_demo_0001"
    att = exp / "attempts" / "run-001-original-20261226-120000"
    (att / "inputs").mkdir(parents=True)
    (att / "executed_tests" / "tests").mkdir(parents=True)
    (att / "executed_tests" / "tests" / "test_a.py").write_text("def test_a(): assert 1\n", encoding="utf-8")
    (exp / "run.json").write_text(json.dumps({
        "variant": "P1", "model_mode": "api", "model": "demo", "endpoint": "https://api.example.invalid/v1/chat/completions",
        "context_window": 32768, "max_tokens": 4096, "disable_thinking": True, "revision_round": 0,
    }), encoding="utf-8")
    (att / "execution_summary.json").write_text(json.dumps({
        "stages": {"生成后测试": {"exit_code": 0, "status": "通过"}},
        "coverage_totals": [], "mutation_scores": [],
    }), encoding="utf-8")
    (att / "feedback.json").write_text(json.dumps({
        "coverage_gaps": [], "mutation_gaps": [], "coverage_totals": [{"file": "src/a.py", "covered": 1, "total": 1}],
        "mutation_results": [], "mutation_scores": [], "warnings": [],
    }), encoding="utf-8")
    fb = runner_bridge.preview_feedback(str(runs_dir), exp.name)
    assert fb["context_window"] == 32768
    assert fb["max_tokens"] == 4096
    assert fb["disable_thinking"] is True


# ---------------------------------------------------------------------------
# ADV-17: Offline Playwright audit across all main SPA routes (0 CDN, 0 pageerror, 0 dup P3 block)
# ---------------------------------------------------------------------------

def test_adv17_offline_browser_spa_zero_cdn_and_ui_invariants(tmp_path):
    """Load all primary routes offline in real Chromium and assert zero external requests,
    zero pageerror, Element Plus CSS rendered locally, and no duplicate hint block in P3."""
    import socket
    import uvicorn
    from playwright.sync_api import sync_playwright

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app_mod.app, host="127.0.0.1", port=port, log_level="error",
                                            timeout_graceful_shutdown=4))
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        base_url = f"http://127.0.0.1:{port}"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                errors: list[str] = []
                external_reqs: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("request", lambda req: (
                    external_reqs.append(req.url)
                    if not req.url.startswith((base_url, "data:", "blob:", "about:"))
                    else None
                ))
                for route in ("/#/models", "/#/practice-1", "/#/practice-2", "/#/practice-3", "/#/compare"):
                    page.goto(base_url + route, wait_until="networkidle")
                    page.wait_for_timeout(150)
                # Production v4 routes to the unified model manager.
                page.goto(base_url + "/#/models", wait_until="networkidle")
                page.locator(".v4-tile").filter(has_text="AUP 云端").click()
                assert page.locator(".cloud-frame").is_visible()
                assert page.get_by_role("button",name="连接 AUP").is_visible()
                assert page.locator(".connect-row").is_visible()
                assert not page.locator(".cloud-grid").count()  # requires a connection
                # Verify P3 has at most 1 p3-token-hints block and no duplicate visible-token-params
                page.goto(base_url + "/#/practice-3", wait_until="networkidle")
                assert page.get_by_test_id("visible-token-params").count() == 0
                assert not errors, f"Page errors: {errors}"
                assert not external_reqs, f"External/CDN requests made offline: {external_reqs}"
            finally:
                browser.close()
    finally:
        server.should_exit = True
        t.join(10)
        sock.close()
        assert not t.is_alive()



def test_billing_rejects_unbound_or_conflicting_records(tmp_path):
    exp = _make_cloud_exp(tmp_path, "sample", session_id="s")
    row = {"id": "s", "closing": 0}
    run, detail = exp / "run.json", exp / "aup_execution.json"
    for invalid in ({"closing": 1}, {"id": ""}, {"id": " s "}, {**row, "extra": [float("nan")]}):
        with pytest.raises(ValueError):
            runner_bridge.attach_cloud_billing(str(tmp_path), [exp.name], invalid)
    assert "cloud_billing" not in json.loads(run.read_bytes())
    for field, value in (("mode", "api"), ("session_id", "other")):
        _make_cloud_exp(tmp_path, exp.name, session_id="s")
        detail.write_text(json.dumps({**json.loads(detail.read_bytes()), field: value}))
        with pytest.raises(ValueError):
            runner_bridge.attach_cloud_billing(str(tmp_path), [exp.name], row)
        assert "cloud_billing" not in json.loads(run.read_bytes())
    _make_cloud_exp(tmp_path, exp.name)
    with pytest.raises(ValueError):
        runner_bridge.attach_cloud_billing(str(tmp_path), [exp.name], row)


def test_billing_write_failure_restores_previous_files(tmp_path, monkeypatch):
    from utt import storage
    exps = [_make_cloud_exp(tmp_path, name, session_id="s") for name in ("first", "second")]
    before = {p: p.read_bytes() for exp in exps for p in exp.glob("*.json")}
    original = storage.atomic_write_bytes

    def fail_last(path, data):
        if path == exps[1] / "run.json":
            raise OSError("simulated I/O error")
        return original(path, data)

    names = [p.name for p in exps]
    row = {"id": "s", "closing": 0}
    with monkeypatch.context() as m:
        m.setattr(storage, "atomic_write_bytes", fail_last)
        with pytest.raises(OSError):
            runner_bridge.attach_cloud_billing(str(tmp_path), names, row)
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert runner_bridge.attach_cloud_billing(str(tmp_path), names, row)["shutdown_confirmed"] is True


def test_attended_reads_require_local_same_origin(monkeypatch):
    monkeypatch.setattr(app_mod.app.state, "personal_desktop", True, raising=False)
    monkeypatch.setattr(attended, "resume_snapshot", lambda **kw: {"key": "fake"})
    monkeypatch.setattr(attended, "active_inference_session", lambda: {"repo": "fake"})
    origin = "http://127.0.0.1:8020"
    client = TestClient(app_mod.app, base_url=origin, client=("127.0.0.1", 1111))
    for endpoint, field in (("/api/deploy/attended/status", "key"), ("/api/aup/attended-session", "repo")):
        for headers in ({"Origin": "http://localhost:5173"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Origin": "null"}, {"Origin": origin, "Sec-Fetch-Site": "same-site"},
                        {"Origin": "http://127.0.0.1:5173", "Sec-Fetch-Site": "same-origin"},
                        [("Origin", origin), ("Origin", "http://localhost:5173")]):
            assert field not in client.get(endpoint, headers=headers).json()
        assert field not in TestClient(app_mod.app).get(endpoint).json()
        for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Origin": origin, "Sec-Fetch-Site": "same-origin"}):
            response = client.get(endpoint, headers=headers)
            assert response.json()[field] == "fake" and response.headers["cache-control"] == "no-store"


def test_limits_strict_integer_minimum():
    client = TestClient(app_mod.app)
    try:
        for ctx in (None, False, True, -1, 0, 1, 2.0, "2048", 2):
            attended.set_test_session({"state": "ready", "repo": "a/b", "context_limit": ctx})
            result = client.post("/api/models/limits", json={"model_mode": "aup", "model": "a/b"}).json()
            if type(ctx) is int and ctx == 2:
                assert result["context_limit"] == 2 and result["output_limit"] == 1
            else:
                assert "context_limit" not in result and "error" in result
    finally:
        attended.set_test_session(None)


@pytest.mark.parametrize("match", [False, True])
def test_checkout_ui_session_filter(local_site, tmp_path, monkeypatch, match):
    from playwright.sync_api import sync_playwright, expect
    runs = tmp_path / "runs"
    monkeypatch.setattr(runner_bridge, "discover_preset_runs_dirs", lambda: [{"label": "Test", "path": str(runs)}])
    for i, (sid, transport) in enumerate([("", "attended_session"), ("past", "attended_session"),
                                          ("current", "api"), ("current" if match else "past", "attended_session")]):
        _make_cloud_exp(runs, f"20261226_Cloud_base_demo_000{i}", session_id=sid, transport=transport)
    attached = []
    row = {"id": "current", "opening": 15, "closing": 10, "net": 5}
    boot = {"lab_ready": True, "phase": "ready", "active": True, "id": row["id"]}
    monkeypatch.setattr(attended, "settled_session_row", lambda number: row if number == row["id"] else None)

    def respond(route):
        action = route.request.post_data_json["action"]
        if action == "history":
            return route.fulfill(json={"rows": []})
        assert action in ("session_boot_status", "session_stop")
        route.fulfill(json=boot if action == "session_boot_status" else
                      {"balance": 10, "closed_row": row, "rows": [row]})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.route("**/api/deploy/attended/status*", lambda route: route.fulfill(
                json={"open": True, "key": "fake", "site": "https://example.invalid", "boot": boot, "channel":"background"}))
            page.route("**/api/deploy/attended", respond)
            page.on("request", lambda req: attached.append(req.post_data_json["experiments"])
                    if req.url.endswith("/attach-cloud-billing") else None)
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="AUP 云端").click()
            page.on('dialog',lambda d:d.accept())
            stop = page.get_by_test_id("btn-session-stop")
            if match:
                with page.expect_response("**/attach-cloud-billing", timeout=5000) as response:
                    stop.click(timeout=5000)
                assert response.value.ok and response.value.json()["shutdown_confirmed"] is True
            else:
                stop.click(timeout=5000)
            expect(stop).to_have_count(0)
            expect(page.get_by_text("停机已确认，余额 10 积分")).to_be_visible()
            assert attached == ([["20261226_Cloud_base_demo_0003"]] if match else [])
            for i in range(4):
                run = json.loads((runs / f"20261226_Cloud_base_demo_000{i}" / "run.json").read_bytes())
                assert ("cloud_billing" in run) == (match and i == 3)
        finally:
            browser.close()


def test_profile_ui_resets_on_input(local_site):
    from playwright.sync_api import sync_playwright, expect
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.route("**/api/deploy/attended/status*", lambda route: route.fulfill(
                json={"open": False, "profile_saved": True}))
            page.goto(local_site + "/#/models", wait_until="networkidle")
            page.locator(".v4-tile").filter(has_text="AUP 云端").click()
            field = page.get_by_placeholder("https://你的站点")
            field.fill("https://one.example.invalid")
            field.blur()
            tag = page.get_by_test_id("tag-profile-saved")
            expect(tag).to_be_visible()
            field.fill("https://two.example.invalid")
            expect(tag).to_have_count(0)
        finally:
            browser.close()
