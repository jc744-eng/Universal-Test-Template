"""Provider boundary simulations. No real resource or charge."""
from dataclasses import asdict, replace
from unittest.mock import Mock
import pytest

from test_aup_row_guard import fixture
from test_launch_ownership import case, claim, core, user, parse_user_state


def empty():
    return parse_user_state(dict(name="owner", servers={}))


@pytest.mark.parametrize("runner", [False, True])
@pytest.mark.parametrize("mode", ["replaced", "timeout", "disabled"])
def test_stop_target_after_last_read(case, runner, mode):
    c, job, receipt = case
    claim(c, job)
    actual_stops = []
    node = ["node-a"]

    def last_read(request):
        node[0] = "node-b"
        return receipt

    def compare_and_stop(target):
        assert target == receipt
        if mode == "timeout":
            raise TimeoutError
        if target.instance_id != node[0]:
            return dict(status_code=409, accepted=False)
        actual_stops.append(node[0])
        return dict(status_code=204, accepted=True)

    c.hub.verified_launch_receipt.side_effect = last_read
    c.hub.supports_conditional_stop = mode != "disabled"
    c.hub.stop_instance.side_effect = compare_and_stop
    if runner:
        c.store.try_acquire_control.return_value = None
        assert isinstance(c.stop_server(job["job_id"]), core.StopFailedError)
        c.store.request_cancel.assert_called_once()
    else:
        with pytest.raises(core.StopFailedError):
            c._stop_owned_server(job, c.config, "owner")
    assert c.hub.stop_instance.call_count == int(mode != "disabled")
    c.hub.stop_server.assert_not_called()
    assert not actual_stops and job["server"]["stop_alert"]
    assert not job["server"].get("stopped")
    assert c._ledger_entry_commitment(job, job["launch_ledger"]["launches"][0])[0] == 31


@pytest.mark.parametrize("race", ["cancelled", "running", "wrong", "late", "timeout", "unknown"])
def test_cancel_after_lost_response_on_restart(case, race):
    c, job, receipt = case
    job["cancel_requested"] = True
    server = job["server"]
    server["ownership"] = {"acquiring": True, "acquired": False}
    c.config.safety.stop_timeout_s = 4
    c._sleep = Mock()
    request = c._launch_request(job)
    c.hub.cancel_launch.return_value = receipt
    c.hub.get_user.side_effect = [empty(), user(), user(), empty()]
    if race == "cancelled":
        c.hub.cancel_launch.return_value = core.CancelReceipt(request)
    elif race == "wrong":
        c.hub.cancel_launch.return_value = replace(receipt, request_id="foreign")
    elif race == "late":
        c.hub.get_user.side_effect = [empty(), user(instance="node-b")]
    elif race == "timeout":
        c.hub.cancel_launch.side_effect = TimeoutError
    elif race == "unknown":
        c.hub.cancel_launch.return_value = None

    def paired_stop(target):
        assert target == receipt
        c.hub.verified_launch_receipt.return_value = replace(receipt, released=True)
        return dict(status_code=202, accepted=True)

    c.hub.stop_instance.side_effect = paired_stop
    c._job_summary = Mock(return_value={})
    result = c.recover_job(job["job_id"], restart=True)
    c.hub.cancel_launch.assert_called_once_with(request)
    if race == "running":
        assert result["ok"] and server["stopped"]
        c.hub.stop_instance.assert_called_once_with(receipt)
    elif race == "cancelled":
        assert result["ok"] and server["cancel_confirmed"]
        assert not server.get("stopped")
    else:
        assert isinstance(result, core.AupError) and server["stop_alert"]
    if race != "running":
        c.hub.stop_instance.assert_not_called()
    assert c._ledger_entry_commitment(job, job["launch_ledger"]["launches"][0])[0] == 31
    for op in (c.hub.stop_server, c.hub.submit_launch, c._make_server_client, c._execute_attempt):
        op.assert_not_called()


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("interrupt", [False, True])
def test_reserved_then_single_submit_to_conditional_shutdown(case, lost, interrupt):
    c, _, _ = case
    cfg, doc, quota = fixture()
    cfg.safety.server_ready_timeout_s = 80
    cfg.safety.http_timeout_s = 5
    cfg.safety.poll_interval_s = 1
    cfg.safety.stop_timeout_s = 10
    cfg.safety.stop_retries = 1
    c.config = cfg
    c._sleep = Mock()
    c._deadline_anchors = {}
    c._deadline_request_mono = {}
    c.launch_guard = None
    c.hub.supports_launch_receipts = True
    c.hub.get_resources.return_value = doc
    c.hub.get_quota_snapshot.return_value = quota
    c.hub.get_user.return_value = empty()
    job = dict(job_id="flow-1", max_credits=100, server={}, quota={},
               config_snapshot=dict(cloud=c._options(cfg)), launch_ledger=c._new_ledger(100))
    c.store.load_job.return_value = job
    actions = []

    def submit(request, options):
        assert request == c._launch_request(job)
        assert c._summarize_ledger(job)["committed_total"] == 80
        c._save_job.assert_called_with(job)
        actions.append("apply")
        c.hub.get_user.return_value = parse_user_state(dict(name="owner", servers={"": dict(
            instance_id="sample-9", started=core.iso_from_epoch(c._now()),
            user_options=options, ready=True, url="/user/owner/")}))
        c.hub.verified_launch_receipt.return_value = core.LaunchReceipt(**asdict(request), instance_id="sample-9")
        if lost:
            raise TimeoutError
        return dict(status_code=201)

    def stop(target):
        assert target == c.hub.verified_launch_receipt.return_value
        actions.append("stop")
        c.hub.verified_launch_receipt.return_value = replace(target, released=True)
        c.hub.get_user.return_value = empty()
        return dict(status_code=204, accepted=True)

    c.hub.submit_launch.side_effect = submit
    c.hub.stop_instance.side_effect = stop
    job["job_type"] = "server_only"
    c.store.job_exists.return_value = False
    c.store.load_all_jobs.return_value = ([], [])
    c._job_id_factory = lambda: job["job_id"]
    c._new_job = Mock(return_value=job)
    c._safe_save_job.return_value = None
    c._job_summary = Mock(return_value={})
    if interrupt:
        # Simulate process loss after readiness but before the first stop.
        finish = c._finish_resource_check
        c._finish_resource_check = Mock(side_effect=SystemExit)
        with pytest.raises(SystemExit):
            c.check_resource_cycle(100)
        c._finish_resource_check = finish
        assert job["close_after_claim"] and actions == ["apply"]
        result = c.recover_job(job["job_id"], restart=True)
    else:
        result = c.check_resource_cycle(100)
    assert result["ok"] and result["data"]["resource_check"]["released"]
    assert not result["data"]["resource_check"]["billing_confirmed"]
    assert job["server"]["start_ambiguous"] is lost
    c._make_server_client.assert_not_called()
    c._execute_attempt.assert_not_called()
    assert job["server"]["stopped"] and actions == ["apply", "stop"]
    assert c._summarize_ledger(job)["committed_total"] == 80
    c.hub.start_server.assert_not_called()
    c.hub.stop_server.assert_not_called()


@pytest.mark.parametrize("method", ["cancel_launch", "stop_instance", "submit_launch"])
def test_unverified_provider_does_not_dispatch(case, method):
    c, job, receipt = case
    transport = Mock()
    hub = core.HubClient(c.config, transport)
    key = c._launch_request(job)
    args = {"cancel_launch": (key,), "stop_instance": (receipt,), "submit_launch": (key, {})}
    with pytest.raises(core.AuthorizationError):
        getattr(hub, method)(*args[method])
    transport.request.assert_not_called()


@pytest.mark.parametrize("change", ["origin", "old", "duplicate", "account"])
def test_recovery_rejects_unbound_cancellation(case, change):
    c, job, _ = case
    job["close_after_claim"] = True
    job["server"]["ownership"] = dict(acquiring=True)
    if change == "origin":
        c.hub.hub_api_base = "https://second.invalid"
    if change == "old":
        job["server"].pop("request_id")
    if change == "duplicate":
        job["launch_ledger"]["launches"].insert(0, dict(request_id="nonce"))
    if change == "account":
        c.hub.get_user.return_value = user(account="other")
    c._job_summary = Mock(return_value={})
    assert isinstance(c.recover_job(job["job_id"]), core.AupError)
    assert job["server"]["stop_alert"]
    c.hub.cancel_launch.assert_not_called()
    c.hub.stop_instance.assert_not_called()
    c.hub.submit_launch.assert_not_called()


@pytest.mark.parametrize("missing", ["supports_conditional_stop", "supports_request_cancel"])
def test_incomplete_capabilities_block_before_reservation(case, missing):
    c, _, _ = case
    cfg, doc, quota = fixture()
    c.config = cfg
    c.launch_guard = None
    c.hub.supports_launch_receipts = True
    setattr(c.hub, missing, False)
    c.hub.get_resources.return_value = doc
    c.hub.get_quota_snapshot.return_value = quota
    c.hub.get_user.return_value = empty()
    job = dict(job_id="no-submit", max_credits=100, server={}, quota={},
               config_snapshot=dict(cloud=c._options(cfg)), launch_ledger=c._new_ledger(100))
    with pytest.raises(core.OwnershipError):
        c._start_server_for_job(job, cfg, 100)
    assert not job["launch_ledger"]["launches"]
    c.hub.submit_launch.assert_not_called()


def test_billing_observation_without_release_never_proves_stop(case):
    c, job, receipt = case
    claim(c, job)
    job["quota"] = dict(before=100, after=90, observed_debit=10)
    c.hub.get_user.return_value = empty()
    c.hub.verified_local_settlement.return_value = core.SettlementReceipt(
        replace(receipt, released=True), "close-ref", "final-ref", 10, "platform_billing")
    with pytest.raises(core.OwnershipError):
        c._stop_owned_server(job, c.config, "owner")
    assert not job["server"].get("stopped") and job["server"]["stop_alert"]
    assert c._ledger_entry_commitment(job, job["launch_ledger"]["launches"][0])[0] == 31
    c.hub.stop_instance.assert_not_called()
