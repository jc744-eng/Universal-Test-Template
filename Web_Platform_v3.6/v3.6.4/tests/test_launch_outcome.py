"""Offline AUP-PH1-01. Real JobStore, synthetic launch and conditional stop."""
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from backend.cloud_model_live import _build_billing_summary
from integrations.aup_cloud.aup_auto.state import JobStore, is_job_unsettled
from test_bound_operations import case, core, empty, fixture, parse_user_state


@pytest.fixture
def cycle(case, tmp_path):
    c, _, _ = case
    cfg, doc, quota = fixture(key="arbitrary-slot")
    cfg.safety.server_ready_timeout_s = 80
    cfg.safety.http_timeout_s = 5
    cfg.safety.poll_interval_s = 1
    cfg.safety.stop_timeout_s = 10
    cfg.safety.stop_retries = 1
    c.config = cfg
    c.launch_guard = None
    c._deadline_anchors = {}
    c._deadline_request_mono = {}
    clock = [c._now()]
    c._now = lambda: clock[0]
    c._sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    c.store = JobStore(tmp_path)
    del c._save_job, c._safe_save_job
    c._job_id_factory = lambda: "probe-1"
    c._new_job = Mock(return_value=dict(
        job_id="probe-1", job_type="server_only", max_credits=100, server={}, quota={},
        config_snapshot=dict(cloud=c._options(cfg)), launch_ledger=c._new_ledger(100)))
    c.hub.supports_launch_receipts = True
    c.hub.get_resources.return_value = doc
    c.hub.get_quota_snapshot.return_value = dict(quota, unlimited=False)
    c.hub.get_user.return_value = empty()
    c.hub.verified_launch_receipt.return_value = None
    c.hub.cancel_launch.return_value = None
    c.reload = lambda: JobStore(tmp_path).load_job("probe-1")

    def allocate(req, options):
        persisted = c.reload()
        assert c._launch_request(persisted) == req
        assert c._summarize_ledger(persisted)["committed_total"] == 80
        row = dict(instance_id="unit-23", started=core.iso_from_epoch(c._now()),
                   user_options=options, ready=True, url="/user/owner/")
        c.hub.get_user.return_value = parse_user_state(dict(name="owner", servers={"": row}))
        receipt = core.LaunchReceipt(**asdict(req), instance_id=row["instance_id"])
        c.hub.verified_launch_receipt.return_value = receipt
        return receipt

    def stop(target):
        assert c.hub.verified_launch_receipt.return_value == target
        assert target.instance_id == c.hub.get_user.return_value.servers[""].instance_id
        c.hub.get_user.return_value = empty()
        c.hub.verified_launch_receipt.return_value = replace(target, released=True)
        return dict(status_code=204, accepted=True)

    c.allocate = allocate
    c.hub.stop_instance.side_effect = stop
    yield c
    c.hub.submit_launch.assert_called_once()
    for op in (c.hub.start_server, c.hub.stop_server, c._make_server_client, c._execute_attempt):
        op.assert_not_called()


def assert_reserved(c, job):
    ledger = c._summarize_ledger(job)
    assert ledger["committed_total"] == ledger["unsettled_upper_bound_total"] == 80
    assert ledger["remaining_budget"] == 20
    assert ledger["launches"][0]["actual_cost"] is None
    assert _build_billing_summary(dict(job, launch_ledger=ledger), {})["committed_credits"] == 80


@pytest.mark.parametrize("status,code,retryable", [
    (408, None, True), (409, None, True), (429, None, True), (403, None, False),
    (403, "START_REJECTED", True), (408, "START_REJECTED", False),
    (409, "START_REJECTED", False), (429, "START_REJECTED", False),
    (425, "START_REJECTED", False), (503, "START_REJECTED", False),
    (403, "START_REJECTED", False), (False, None, True), ("409", None, False),
])
def test_created_before_error_is_reclaimed_once(cycle, status, code, retryable):
    c = cycle

    def submit(req, options):
        c.allocate(req, options)
        raise core.HubAPIError(code=code, retryable=retryable, details={"status": status})

    c.hub.submit_launch.side_effect = submit
    c.check_resource_cycle(100)
    job = c.reload()
    assert_reserved(c, job)
    assert job["server"]["start_ambiguous"] and job["server"]["stopped"]
    assert job["launch_ledger"]["launches"][0]["outcome"] == "ambiguous"
    assert not is_job_unsettled(job)
    c.recover_job("probe-1", restart=True)
    c.hub.stop_instance.assert_called_once()


@pytest.mark.parametrize("status", [401, 403])
def test_explicit_final_denial_releases_only_matching_request(cycle, status):
    c = cycle
    c.hub.submit_launch.side_effect = core.HubAPIError(code="START_REJECTED", details={"status": status})
    c.check_resource_cycle(100)
    job = c.reload()
    entry = job["launch_ledger"]["launches"][0]
    assert c._summarize_ledger(job)["committed_total"] == 0
    assert not is_job_unsettled(job)
    assert entry["rejection_evidence"]["request"] == asdict(c._launch_request(job))
    c.hub.cancel_launch.assert_not_called()
    c.hub.stop_instance.assert_not_called()
    entry["rejection_evidence"]["request"]["request_id"] = "unrelated"
    assert_reserved(c, job)
    assert is_job_unsettled(job)


@pytest.mark.parametrize("mode", ["unknown", "interrupted", "wrong_account", "foreign_receipt", "cancelled"])
def test_missing_reply_recovery_is_cleanup_only(cycle, mode):
    c = cycle
    c.hub.submit_launch.side_effect = core.HubAPIError(details={"status": 409}, retryable=True)
    if mode == "interrupted":
        c._wait_for_owned_server = Mock(side_effect=SystemExit)
        with pytest.raises(SystemExit):
            c.check_resource_cycle(100)
    else:
        c.check_resource_cycle(100)
    job = c.reload()
    req = c._launch_request(job)
    assert_reserved(c, job)
    assert job["server"]["start_ambiguous"] and job["server"]["stop_alert"]
    assert is_job_unsettled(job)
    c.hub.stop_instance.assert_not_called()
    c._job_id_factory = lambda: "probe-2"
    assert isinstance(c.check_resource_cycle(100), core.ActiveJobRequiresRecoveryError)
    c.hub.cancel_launch.reset_mock()
    if mode == "cancelled":
        c.hub.cancel_launch.return_value = core.CancelReceipt(req)
    else:
        receipt = c.allocate(req, job["server"]["options"])
        c.hub.cancel_launch.return_value = receipt
        if mode == "wrong_account":
            c.hub.get_user.return_value = parse_user_state(dict(name="other", servers={}))
        if mode == "foreign_receipt":
            c.hub.verified_launch_receipt.return_value = replace(receipt, request_id="foreign")
    c.recover_job("probe-1", restart=True)
    now = c.reload()
    assert_reserved(c, now)
    if mode in ("wrong_account", "foreign_receipt"):
        assert is_job_unsettled(now) and now["server"]["stop_alert"]
        c.hub.stop_instance.assert_not_called()
        if mode == "wrong_account":
            c.hub.cancel_launch.assert_not_called()
    else:
        assert not is_job_unsettled(now)
        assert not now["server"]["stop_alert"]
        if mode == "cancelled":
            assert now["server"]["cancel_confirmed"]
            c.hub.stop_instance.assert_not_called()
        else:
            assert now["server"]["stopped"]
            c.hub.stop_instance.assert_called_once_with(receipt)


@pytest.mark.parametrize("phase_only", [True, False])
@pytest.mark.parametrize("status", [403, 408, 409, 429])
def test_old_failed_record_cannot_silently_release_or_restart(cycle, status, phase_only):
    c = cycle
    c.hub.submit_launch.side_effect = SystemExit
    with pytest.raises(SystemExit):
        c.check_resource_cycle(100)
    job = c.reload()
    job.update(state="FAILED", close_after_claim=phase_only)
    server = job["server"]
    server["ownership"]["acquiring"] = False
    server.update(start_response_status=status, stop_alert=False, start_ambiguous=False,
                  start_error=dict(code="HUB_API_ERROR", retryable=True, details=dict(status=status)))
    row = job["launch_ledger"]["launches"][0]
    row.update(outcome="rejected", rejection_confirmed=True, rejection_reason="HUB_API_ERROR",
               start_response_status=status, settlement_status="not_created")
    c.store.save_job(job)
    assert is_job_unsettled(c.reload())
    assert_reserved(c, c.reload())
    assert c._summarize_ledger(job)["warnings"][0]["warning"] == "release_evidence_insufficient"
    old_view = c._summarize_ledger(job)
    old_view["launches"][0].update(effective_status="not_created", settlement_status="not_created", commitment=0)
    assert _build_billing_summary(dict(job, launch_ledger=old_view), {})["committed_credits"] == 80
    req = c._launch_request(job)
    receipt = c.allocate(req, server["options"])
    c.hub.cancel_launch.return_value = receipt
    c.recover_job("probe-1", restart=True)
    saved = c.reload()
    assert saved["server"]["stopped"] and not is_job_unsettled(saved)
    assert saved["launch_ledger"]["launches"][0]["outcome"] == "ambiguous"
    assert_reserved(c, saved)
    c.hub.stop_instance.assert_called_once_with(receipt)


@pytest.mark.parametrize("change", ["missing", "wrong", "retryable", "code", "status", "origin", "server"])
def test_denial_evidence_must_survive_replay(cycle, change):
    c = cycle
    c.hub.submit_launch.side_effect = core.HubAPIError(code="START_REJECTED", details={"status": 403})
    c.check_resource_cycle(100)
    job = c.reload()
    row = job["launch_ledger"]["launches"][0]
    summary = c._job_summary(job, c.config)
    assert _build_billing_summary(summary, {})["committed_credits"] == 0
    if change == "missing":
        del row["rejection_evidence"]
    elif change == "wrong":
        row["rejection_evidence"]["request"]["account"] = "other"
    elif change == "retryable":
        job["server"]["start_error"]["retryable"] = True
    elif change == "code":
        job["server"]["start_error"]["code"] = "HUB_API_ERROR"
    elif change == "status":
        row["start_response_status"] = 409
    elif change == "origin":
        row["provider_origin"] = "https://elsewhere.invalid"
    else:
        job["server"]["start_ambiguous"] = True
    assert_reserved(c, job)
    assert is_job_unsettled(job)
    with pytest.raises(core.ActiveJobRequiresRecoveryError):
        c._start_server_for_job(job, c.config, 100)


@pytest.mark.parametrize("status", [408, 409, 425, 429, 503])
def test_legacy_simulation_never_turns_uncertain_http_into_denial(status):
    cfg, _, _ = fixture()
    cfg.cloud.hub_api_prefix = "/hub/api"
    transport = Mock()
    transport.request.return_value = Mock(status_code=status, body=b"")
    with pytest.raises(core.StartAmbiguousError):
        core.HubClient(cfg, transport, core.SecretRedactor()).start_server("sample", {})
    transport.request.assert_called_once()


@pytest.mark.parametrize("mode", ["active", "replaced", "unverified"])
def test_recover_visible_instance_without_cancel_response(cycle, mode):
    c = cycle
    c.hub.submit_launch.side_effect = core.HubAPIError(details={"status": 408}, retryable=True)
    c.hub.cancel_launch.side_effect = TimeoutError()
    c.check_resource_cycle(100)
    old = c.reload()
    assert is_job_unsettled(old) and old["server"]["stop_alert"]
    request = c._launch_request(old)
    c.hub.cancel_launch.assert_called_once_with(request)
    receipt = c.allocate(request, old["server"]["options"])
    if mode == "replaced":
        c.hub.verified_launch_receipt.return_value = replace(receipt, instance_id="unit-24")
    if mode == "unverified":
        c.hub.verified_launch_receipt.return_value = None
    c.recover_job("probe-1", restart=True)
    current = c.reload()
    assert_reserved(c, current)
    if mode == "active":
        assert current["server"]["stopped"] and not is_job_unsettled(current)
        c.hub.stop_instance.assert_called_once_with(receipt)
    else:
        assert current["server"]["stop_alert"] and is_job_unsettled(current)
        c.hub.stop_instance.assert_not_called()


def test_manual_start_does_not_leave_ambiguous_instance_running(cycle):
    c = cycle

    def submit(req, opts):
        c.allocate(req, opts)
        raise core.HubAPIError(details={"status": 429}, retryable=True)

    c.hub.submit_launch.side_effect = submit
    result = c.start_server(100)
    job = c.reload()
    assert isinstance(result, core.StartAmbiguousError)
    assert job["state"] == "FAILED" and job["server"]["stopped"]
    assert_reserved(c, job)
    c.hub.stop_instance.assert_called_once()


@pytest.mark.parametrize("error", [
    core.HubAPIError(details={"status": 403}),
    core.HubAPIError(code="START_REJECTED", details={"status": 403}, retryable=True),
    core.HubAPIError(code="START_REJECTED", details={"status": 403, "request_id": "foreign"}),
    core.HubAPIError(code="START_REJECTED", details={"status": 403, "pending": True}),
    core.HubAPIError(code="START_REJECTED", details={"status": 408}),
    core.HubAPIError(code="START_REJECTED", details={"status": 409}),
    core.HubAPIError(code="START_REJECTED", details={"status": 429}),
    core.StartAmbiguousError(code="START_REJECTED", details={"status": 403}),
])
def test_absence_cannot_turn_an_uncertain_error_into_rejection(cycle, error):
    c = cycle
    c.hub.submit_launch.side_effect = error
    c.check_resource_cycle(100)
    job = c.reload()
    assert_reserved(c, job)
    assert is_job_unsettled(job) and job["server"]["stop_alert"]
    assert job["state"] == "STOP_FAILED"
    assert not job["server"]["stopped"] and not job["server"].get("cancel_confirmed")
    c.hub.cancel_launch.assert_called_once_with(c._launch_request(job))
    c.hub.stop_instance.assert_not_called()
