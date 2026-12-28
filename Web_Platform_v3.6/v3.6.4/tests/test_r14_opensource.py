"""R14 open-source readiness, de-hardcoding, externalized catalog, and privacy/license audit tests.

Strictly offline: zero network calls, zero secrets.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from backend import aup_service, cloud_model_live, config as web_cfg
from integrations.aup_cloud.aup_auto import config as aup_cfg
from test_entries import local_site
from utt import aup_settings, large_model_catalog, model_lab

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_zero_hardcoded_taipei_or_personal_paths_in_runtime_sources():
    """Open-source hygiene: ALL repository files (including tests & dist) must never embed
    hardcoded site domains, personal OS home paths, or live secret literals."""
    taipei_pattern = re.compile(r"(?i)\b" + "tpe" + r"\." + "aupcloud" + r"\." + "io" + r"\b")
    win_user_pattern = re.compile(r"(?i)\b[A-Z]:\\" + "Users" + r"\\[A-Za-z0-9._-]+")
    unix_user_pattern = re.compile(
        r"(?i)(?:/" + "Users" + r"/[A-Za-z0-9._-]+|/" + "home" + r"/(?!jovyan\b)[A-Za-z0-9._-]+)")
    secret_pattern = re.compile(
        r"(?:-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:sk_live|ghp|AIzaSy)[A-Za-z0-9_-]{16,})")
    forbidden = {
        "hardcoded_site_domain": taipei_pattern,
        "personal_windows_path": win_user_pattern,
        "personal_unix_path": unix_user_pattern,
    }
    violations: list[str] = []
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if any(skip in rel for skip in (
            "frontend/node_modules/", "third_party/", "package-lock.json", "_work/", "evidence/",
        )):
            continue
        if path.suffix.lower() not in (".py", ".js", ".vue", ".json", ".md", ".txt", ".html", ".css", ".toml"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for kind, rx in forbidden.items():
            if rx.search(text):
                violations.append(f"{kind}: {rel}")
        # Secret literal scan skips synthetic test fixtures in /tests/
        if "/tests/" not in rel and "lesson/test_" not in rel:
            if secret_pattern.search(text):
                violations.append(f"secret_literal: {rel}")
    assert not violations, f"Open-source hygiene violations found: {violations}"


def test_aup_config_and_live_state_fail_closed_without_hardcoded_site(monkeypatch):
    """AUP live config never defaults to a hardcoded site; requires explicit HTTPS UTT_AUP_BASE_URL."""
    monkeypatch.delenv("UTT_AUP_BASE_URL", raising=False)
    monkeypatch.delenv("UTT_MODEL_HUB_BASE", raising=False)
    monkeypatch.delenv("UTT_CLOUD_REMOTE_ROOT", raising=False)
    monkeypatch.delenv("UTT_CLOUD_MODEL_LIVE_OFFLINE_SUBSTITUTE", raising=False)

    # 1) aup_auto.config.load_config fails closed when no site is configured
    with pytest.raises(aup_cfg.ConfigError, match="UTT_AUP_BASE_URL"):
        aup_cfg.load_config()

    # 2) Passing explicit HTTPS site via UTT_AUP_BASE_URL works and auto-derives trusted_hosts
    monkeypatch.setenv("UTT_AUP_BASE_URL", "https://campus-aup.example.invalid/")
    cfg = aup_cfg.load_config()
    assert cfg.cloud.base_url == "https://campus-aup.example.invalid"
    assert cfg.cloud.trusted_hosts == ("campus-aup.example.invalid",)

    # 3) cloud_model_live.live_state reports error & blocks live cloud when UTT_AUP_BASE_URL missing
    monkeypatch.setenv("UTT_AUP_MODE", "live")
    monkeypatch.setattr(aup_service, "runtime_mode", lambda: "live")
    monkeypatch.setattr(aup_service, "token_configured", lambda: True)
    monkeypatch.setattr(aup_service, "deps_status", lambda: {"available": True, "error": ""})
    monkeypatch.delenv("UTT_AUP_BASE_URL", raising=False)
    st_missing = cloud_model_live.live_state()
    assert st_missing["aup_base_url"] == ""
    assert st_missing["real_cloud_allowed"] is False
    assert any("UTT_AUP_BASE_URL" in e for e in st_missing["errors"])

    # 4) Rejects insecure http:// or credential-bearing UTT_AUP_BASE_URL
    for bad in ("http://campus.invalid", "https://u:p@campus.invalid", "https://campus.invalid/path"):
        monkeypatch.setenv("UTT_AUP_BASE_URL", bad)
        st_bad = cloud_model_live.live_state()
        assert st_bad["aup_base_url"] == "" and st_bad["errors"]

    # 5) Valid HTTPS UTT_AUP_BASE_URL + custom UTT_MODEL_HUB_BASE + UTT_CLOUD_REMOTE_ROOT succeed
    monkeypatch.setenv("UTT_AUP_BASE_URL", "https://campus-aup.example.invalid")
    monkeypatch.setenv("UTT_MODEL_HUB_BASE", "https://hub-mirror.example.invalid/")
    monkeypatch.setenv("UTT_CLOUD_REMOTE_ROOT", "/workspace/user")
    st_ok = cloud_model_live.live_state()
    assert st_ok["errors"] == []
    assert st_ok["aup_base_url"] == "https://campus-aup.example.invalid"
    assert st_ok["hf_base_url"] == "https://hub-mirror.example.invalid"
    assert st_ok["managed_cache_dir"] == "/workspace/user/utt_cloud_model_cache"
    assert st_ok["real_cloud_allowed"] is True


def test_externalized_limits_catalog_and_aup_defaults(monkeypatch, tmp_path):
    # 1) External UTT_ENDPOINT_LIMITS_FILE overrides/extends provider_limits cleanly
    custom_limits = tmp_path / "limits.json"
    custom_limits.write_text(json.dumps([{
        "hosts": ["api.custom-provider.invalid"],
        "paths": ["/v1/chat/completions"],
        "models": ["custom-model-1m"],
        "limits": {"context_limit": 262144, "output_limit": 32768, "source": "Custom Docs"},
    }]), encoding="utf-8")
    monkeypatch.setenv("UTT_ENDPOINT_LIMITS_FILE", str(custom_limits))
    found = model_lab.provider_limits("https://api.custom-provider.invalid/v1/chat/completions", "custom-model-1m")
    assert found["context_limit"] == 262144 and found["output_limit"] == 32768

    # 2) External UTT_MODEL_CATALOG_FILE redirects large_model_catalog.catalog_path()
    default_cat = large_model_catalog.catalog_path()
    copy_cat = tmp_path / "custom_catalog.json"
    copy_cat.write_bytes(default_cat.read_bytes())
    monkeypatch.setenv("UTT_MODEL_CATALOG_FILE", str(copy_cat))
    assert large_model_catalog.catalog_path() == copy_cat
    assert large_model_catalog.load_catalog()["schema_version"] == large_model_catalog.SCHEMA_VERSION

    # 3) aup_settings.runtime_defaults honors env overrides without breaking legacy constants
    monkeypatch.setenv("UTT_AUP_DEFAULT_GPU", "custom_gpu")
    monkeypatch.setenv("UTT_AUP_DEFAULT_MODEL", "org/custom-coder")
    defs = aup_settings.runtime_defaults()
    assert defs["aup_gpu_selection"] == "custom_gpu"
    assert defs["aup_model_name"] == "org/custom-coder"


def test_open_source_root_files_present_and_valid():
    required = [
        "LICENSE", "README.md", "ARCHITECTURE.md", "SECURITY.md",
        "CONTRIBUTING.md", "THIRD_PARTY_NOTICES.md", ".gitignore",
    ]
    for name in required:
        p = REPO_ROOT / name
        assert p.is_file(), f"Missing open-source root file: {name}"
        text = p.read_text(encoding="utf-8")
        assert len(text.strip()) >= 80, f"Open-source file too short: {name}"
    assert "MIT License" in (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".env", "local-only/", "node_modules/", "*.sqlite3"):
        assert pattern in gitignore


def test_cloud_models_primary_flow_guide_ui(local_site):
    out_dir = web_cfg.TEMPLATE_DIR / "evidence" / "screens"
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / "r14-cloud-models-clean.png"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            from legacy_check import mount_legacy
            mount_legacy(page, local_site, "manager")
            guide = page.get_by_test_id("cloud-flow-guide")
            expect(guide).to_be_visible()
            expect(guide).to_contain_text("推荐主流程")
            expect(page.get_by_test_id("deployment")).to_be_visible()
            assert not errors, f"Page errors: {errors}"
            page.screenshot(path=str(shot))
            assert shot.is_file() and shot.read_bytes().startswith(b"\x89PNG")
        finally:
            browser.close()
