"""Synthetic provider evidence only. No live resource operations."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from integrations.aup_cloud.aup_auto import pipeline as core
from integrations.aup_cloud.aup_auto.hub_client import HubClient, LaunchReceipt, parse_user_state


def user(account="owner", instance="node-a"):
    row = dict(ready=True, started="2026-01-02T11:00:00+00:00",
               url="/user/owner/", user_options=OPTIONS)
    if instance:
        row["instance_id"] = instance
    return parse_user_state(dict(name=account, servers={"": row}))


OPTIONS = dict(resource_type="lab", gpu_selection="chip", runtime_minutes=17, gpu_count=1)


@pytest.fixture
def case(monkeypatch):
    clock = datetime.fromisoformat("2026-01-02T11:00:00+00:00").timestamp()
    c = object.__new__(core.AupCloudClient)
    c.redactor = core.SecretRedactor()
    c._now = lambda: clock + 1
    c.config = NS(safety=NS(server_ready_timeout_s=10, poll_interval_s=1, stop_retries=2))
    c.hub = Mock(supports_conditional_stop=True, supports_request_cancel=True, hub_api_base="https://example.invalid/hub/api")
    c.hub.get_user.return_value = user()
    c._hub_for = lambda cfg: c.hub
    c.store = Mock()
    for method in ("_log_event", "_safe_log_event", "_safe_save_job", "_save_job",
                   "_make_server_client", "_prepare_remote", "_execute_attempt", "_salvage_remote"):
        setattr(c, method, Mock())
    monkeypatch.setattr(core, "_config_from_job_snapshot", lambda cfg, snap: cfg)
    j = dict(job_id="task-7", username="owner", state="STARTING",
             preflight=dict(server_idle_before_start=True),
             server=dict(provider_origin=c.hub.hub_api_base, account="owner", launch_id="L1", request_id="nonce",
                         start_requested_at=clock-1, claim_deadline_epoch=clock+60,
                         options=OPTIONS, start_ambiguous=True),
             launch_ledger=dict(launches=[dict(provider_origin=c.hub.hub_api_base, launch_id="L1", request_id="nonce", estimated_upper_bound=31, settlement_status="unsettled")]))
    c.store.load_job.return_value = j
    c._fail = lambda cmd, exc, **kwargs: exc
    receipt = LaunchReceipt(c.hub.hub_api_base, "owner", "task-7", "L1", "nonce", "node-a")
    c.hub.verified_launch_receipt.return_value = receipt
    return c, j, receipt


def blocked(c, j):
    assert j["server"]["stop_alert"] and not j["server"].get("stopped")
    assert c._ledger_entry_commitment(j, j["launch_ledger"]["launches"][0]) == (31, "unsettled", None)
    for fn in (c._make_server_client, c._prepare_remote, c._execute_attempt,
               c._salvage_remote, c.hub.stop_instance, c.hub.stop_server, c.hub.start_server):
        fn.assert_not_called()


@pytest.mark.parametrize("ambiguous", [False, True])
@pytest.mark.parametrize("instance", [None, "node-a"])
def test_same_configuration_is_not_a_receipt(case, ambiguous, instance):
    c, j, _ = case
    c.hub.get_user.return_value = user(instance=instance)
    c.hub.verified_launch_receipt.return_value = None
    with pytest.raises(core.OwnershipError):
        c._wait_for_owned_server("owner", j, OPTIONS, ambiguous)
    assert not j["server"]["ownership"].get("acquired")
    blocked(c, j)


@pytest.mark.parametrize("key", ["origin", "account", "job_id", "launch_id", "request_id", "instance_id"])
def test_other_launch_during_recovery(case, key):
    c, j, receipt = case
    c.hub.verified_launch_receipt.return_value = replace(receipt, **{key: "other"})
    err = c.recover_job(j["job_id"], restart=True)
    assert isinstance(err, core.OwnershipError), repr(err)
    c._safe_save_job.assert_called()
    blocked(c, j)


def claim(c, j):
    entry = c._wait_for_owned_server("owner", j, OPTIONS, True)
    assert entry.instance_id == "node-a"
    assert j["server"]["ownership"]["acquired"]
    c._verify_owned_instance(j, c.config, "owner")


@pytest.mark.parametrize("change", ["account", "replacement", "lost", "absent", "legacy", "ledger"])
def test_restart_revalidates_before_remote_work(case, change):
    c, j, receipt = case
    claim(c, j)
    if change == "account":
        c.hub.get_user.return_value = user(account="changed")
    if change == "replacement":
        c.hub.get_user.return_value = user(instance="new")
    if change == "lost":
        c.hub.verified_launch_receipt.side_effect = TimeoutError()
    if change == "absent":
        c.hub.get_user.return_value = parse_user_state(dict(name="owner", servers={}))
    if change == "legacy":
        del j["server"]["ownership"]["request_id"]
    if change == "ledger":
        j["launch_ledger"]["launches"][0]["request_id"] = "changed"
    err = c.recover_job(j["job_id"])
    assert err.code in ("OWNERSHIP_UNCONFIRMED", "OWNERSHIP_MISMATCH"), repr(err)
    with pytest.raises(core.AupError):
        c._stop_owned_server(j, c.config, "owner")
    blocked(c, j)


def test_404_keeps_reservation(case):
    c, j, _ = case
    claim(c, j)
    c.hub.stop_instance.return_value = dict(status_code=404, accepted=False, unconfirmed=True)
    with pytest.raises(core.StopFailedError):
        c._stop_owned_server(j, c.config, "owner")
    c.hub.stop_instance.assert_called_once()
    assert j["server"]["stop_alert"] and not j["server"].get("stopped")
    assert c._ledger_entry_commitment(j, j["launch_ledger"]["launches"][0]) == (31, "unsettled", None)
    c.hub.get_quota_snapshot.assert_not_called()


def test_no_remote_delete_or_synthetic_fallback():
    transport = Mock()
    hub = HubClient(NS(cloud=NS(base_url="https://example.invalid", allow_insecure_localhost=True)), transport)
    assert hub.verified_launch_receipt("nonce") is None
    with pytest.raises(core.AupError):
        hub.stop_server("owner")
    transport.request.assert_not_called()

@pytest.mark.parametrize("visible", [True, False])
def test_unclaimed_after_lost_response(case, visible):
    c, j, _ = case
    c.hub.verified_launch_receipt.return_value = None
    if not visible:
        c.hub.get_user.return_value = parse_user_state(dict(name="owner", servers={}))
    err = c.recover_job(j["job_id"], restart=True)
    assert err.code == "OWNERSHIP_UNCONFIRMED"
    assert j["server"]["ownership_status"] == "unknown"
    blocked(c, j)


@pytest.mark.parametrize("status", [202, 204])
def test_accepted_then_absent_does_not_prove_release(case, status):
    c, j, receipt = case
    claim(c, j)
    c.config.safety.stop_timeout_s = 3
    c._sleep = Mock()
    c.hub.stop_instance.return_value = dict(status_code=status, accepted=True)
    c.hub.get_user.side_effect = [user(), parse_user_state(dict(name="owner", servers={}))]
    with pytest.raises(core.OwnershipError):
        c._stop_owned_server(j, c.config, "owner")
    c.hub.stop_instance.assert_called_once()
    assert j["server"]["stop_alert"] and not j["server"].get("stopped")
    c.hub.verified_launch_receipt.return_value = replace(receipt, released=True)
    c._require_release_receipt(j)
    assert c._ledger_entry_commitment(j, j["launch_ledger"]["launches"][0]) == (31, "unsettled", None)
