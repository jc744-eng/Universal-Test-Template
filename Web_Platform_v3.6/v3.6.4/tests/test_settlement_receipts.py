"""Offline billing registry and independent release evidence for launch accounting."""
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_launch_ownership import case, claim, core, OPTIONS, parse_user_state, user


@pytest.fixture
def bill(case):
    c, job, launch = case
    claim(c, job)
    job.update(max_credits=100, config_snapshot=dict(cloud=OPTIONS))
    ledger = job["launch_ledger"]
    ledger.update(schema_version=core._LEDGER_SCHEMA_VERSION, max_credits=100)
    entry = ledger["launches"][0]
    block = job["server"]
    block.update(estimated_cost=34, rate_per_minute=2)
    start = block["start_requested_at"]
    entry.update(**OPTIONS, attempt_number=1, rate_per_minute=2, billable_gpu_count=1,
                 billing_rule=core._BILLING_RULE, money_precision=6, money_rounding="ROUND_HALF_UP",
                 estimated_upper_bound=34, estimated_cost=34, start_requested_at=start,
                 claim_window_seconds=61, claim_deadline_epoch=start+61,
                 claim_deadline_iso=core.iso_from_epoch(start+61), outcome="accepted",
                 start_response_status=201)
    job["quota"] = dict(before_history=[dict(launch_id="L1", estimated_upper_bound=34,
                        rate_per_minute=2, runtime_minutes=17, gpu_count=1)],
                        total_estimated_upper_bound=34, estimated_upper_bound=34)
    release = replace(launch, released=True)
    invoice = core.SettlementReceipt(release, "closed-1", "invoice-1", 12.5, "platform_billing")
    c.hub.verified_launch_receipt.reset_mock()
    c.hub.verified_launch_receipt.return_value = release
    c.hub.verified_local_settlement.return_value = invoice
    c.hub.get_user.return_value = parse_user_state(dict(name="owner", servers={}))
    c._job_summary = Mock(return_value={})
    c._ok = lambda cmd, data, **kw: data
    c.store.save_job.side_effect = lambda saved: setattr(c.store.load_job, "return_value", saved)
    return c, job, invoice


def submit(c, amount=12.5):
    return c.record_verified_settlement("task-7", "L1", amount, reference="invoice-1")


@pytest.mark.parametrize("amount", [0, 12.5])
def test_proof_and_idempotence(bill, amount):
    c, _, inv = bill
    c.hub.verified_local_settlement.return_value = replace(inv, actual_cost=amount)
    result = submit(c, amount)
    assert isinstance(result, dict), repr(result)
    assert result["settlement"]["committed_total"] == amount
    assert submit(c, amount)["settlement"]["idempotent"]
    c.store.save_job.assert_called_once()
    assert isinstance(submit(c, 1), core.AupError)
    assert c._summarize_ledger(c.store.load_job.return_value)["committed_total"] == amount


@pytest.mark.parametrize("bad", ["missing", "timeout", "billing", "cost", "ref", "source",
                         "visible", "pending", "switched", "live_timeout", "wrong_bill",
                         "origin", "account", "job_id", "launch_id", "request_id", "instance_id"])
def test_cannot_settle(bill, bad):
    c, job, inv = bill
    local = c.hub.verified_local_settlement
    if bad == "missing":
        local.return_value = None
    elif bad == "timeout":
        local.side_effect = TimeoutError
    elif bad == "live_timeout":
        c.hub.verified_launch_receipt.side_effect = TimeoutError
    elif bad == "billing":
        local.return_value = replace(inv, billing_stop_reference="")
    elif bad == "wrong_bill":
        local.return_value = replace(inv, release=replace(inv.release, request_id="elsewhere"))
    elif bad == "cost":
        local.return_value = replace(inv, actual_cost=1)
    elif bad == "ref":
        local.return_value = replace(inv, final_reference="different")
    elif bad == "source":
        local.return_value = replace(inv, source="other")
    elif bad == "visible":
        c.hub.get_user.return_value = user()
    elif bad in ("pending", "switched"):
        c.hub.get_user.return_value = parse_user_state(dict(
            name="owner" if bad == "pending" else "new", servers={},
            pending="spawn" if bad == "pending" else None))
    else:
        c.hub.verified_launch_receipt.return_value = replace(inv.release, **{bad: "other"})
    assert isinstance(submit(c), core.SettlementRejectedError)
    assert job["alerts"][-1]["type"] == "settlement_blocked"
    assert not job["server"].get("stopped")
    c.store.save_job.assert_not_called()
    assert c._summarize_ledger(job)["committed_total"] == 34


@pytest.mark.parametrize("bad", ["old", "missing", "mismatch", "timeout", "tamper"])
def test_historical_recheck_offline(bill, bad):
    c, _, inv = bill
    assert isinstance(submit(c), dict)
    saved = c.store.load_job.return_value
    ev = saved["launch_ledger"]["launches"][0]["settlement_evidence"]
    if bad == "old":
        ev["evidence_version"] = 2
        ev["stop_confirmation"]["method"] = "hub_user_absent_verified"
        ev.pop("provider_evidence")
    if bad == "missing":
        c.hub.verified_local_settlement.return_value = None
    if bad == "mismatch":
        c.hub.verified_local_settlement.return_value = replace(inv, actual_cost=0)
    if bad == "timeout":
        c.hub.verified_local_settlement.side_effect = TimeoutError
    if bad == "tamper":
        ev["provider_evidence"]["release"]["request_id"] = "foreign"
    original = deepcopy(saved)
    c.hub.reset_mock()
    summary = c._summarize_ledger(saved)
    row = summary["launches"][0]
    assert summary["committed_total"] == 34
    assert row["settlement_status"] == "unsettled" and row["warning"]
    assert row["actual_cost"] is None and row["settlement_evidence"] is None
    assert saved == original
    c.hub.get_user.assert_not_called()
    c.hub.verified_launch_receipt.assert_not_called()


def test_prior_launch_uses_own_receipt(bill):
    c, job, inv = bill
    old = job["server"]
    job["server_history"] = [old]
    new = job["server"] = deepcopy(old)
    new.update(launch_id="L2", request_id="second")
    new["ownership"]["request_id"] = "second"
    entries = job["launch_ledger"]["launches"]
    entries.append(dict(deepcopy(entries[0]), launch_id="L2", attempt_number=2, request_id="second"))
    for identity in (new["identity"], new["ownership"]["identity"], entries[1]["observed_identity"]):
        identity["instance_id"] = "node-b"
    quota = job["quota"]
    quota["total_estimated_upper_bound"] = 68
    quota["before_history"].append(dict(quota["before_history"][0], launch_id="L2"))
    assert c._summarize_ledger(job)["committed_total"] == 68
    result = submit(c)
    assert isinstance(result, dict), repr(result)
    assert result["settlement"]["committed_total"] == 46.5
    c.hub.verified_launch_receipt.assert_called_once_with("nonce")
    saved = c.store.load_job.return_value
    assert not saved["server"].get("stopped") and saved["server_history"][0]["stopped"]


@pytest.mark.parametrize("sequence", [(True, False, True), (True, True, False)])
def test_loss_before_save(bill, sequence):
    c, job, inv = bill
    c.hub.verified_local_settlement.side_effect = [inv if ok else None for ok in sequence]
    assert isinstance(submit(c), core.SettlementRejectedError)
    c.store.save_job.assert_not_called()
    assert not job["server"].get("stopped")
    assert job["alerts"][-1]["reason"] == "proof_changed_before_save"
    assert c._summarize_ledger(job)["committed_total"] == 34


@pytest.mark.parametrize("raw", [True, False])
def test_web_does_not_trust_old_summary(bill, raw):
    from backend.cloud_model_live import _build_billing_summary
    c, _, _ = bill
    assert isinstance(submit(c), dict)
    job = c.store.load_job.return_value
    summary = c._summarize_ledger(job)
    data = dict(job, launch_ledger=summary)
    assert _build_billing_summary(data, {})["committed_credits"] == 12.5
    old = job if raw else data
    old["launch_ledger"]["launches"][0]["settlement_evidence"]["evidence_version"] = 2
    view = _build_billing_summary(old, {})
    assert view["committed_credits"] == 34
    assert view["settlement_status"] == "unsettled"
    assert view["settled_actual_credits"] is None


@pytest.mark.parametrize("amount", [0, 12.5])
@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("state", ["confirmed", "lost", "ledger_error"])
def test_final_response_uses_one_snapshot(bill, tmp_path, amount, repeat, state):
    c, job, inv = bill
    for method in ("_job_summary", "_ok", "_fail"):
        delattr(c, method)
    c.store.job_dir.return_value = tmp_path
    c.hub.verified_local_settlement.return_value = replace(inv, actual_cost=amount)
    if repeat:
        assert submit(c, amount)["ok"]
    read = c._ledger_summary_for_output

    def final_snapshot(current):
        if state == "ledger_error":
            return {"error": {"code": "BUDGET_LEDGER_INVALID"}}
        if state == "lost":
            c.hub.verified_local_settlement.return_value = None
        return read(current)

    c._ledger_summary_for_output = Mock(side_effect=final_snapshot)
    response = submit(c, amount)
    c._ledger_summary_for_output.assert_called_once()
    c.store.save_job.assert_called_once()
    data = response["data"]
    status, ledger = data["settlement"], data["launch_ledger"]
    assert status["record_saved"] is True and status["resubmit"] is False
    assert status["idempotent"] is repeat
    assert status["settlement_confirmed"] is response["ok"] is (state == "confirmed")
    for field in ("committed_total", "remaining_budget"):
        assert status[field] == ledger.get(field)
    if state == "confirmed":
        assert status["committed_total"] == amount
        assert status["remaining_budget"] == 100 - amount
    else:
        assert "actual_cost" not in status
        assert response["error"]["details"]["retryable"] is False
        assert status["remaining_budget"] == (66 if state == "lost" else None)
        assert status["committed_total"] == (34 if state == "lost" else None)
