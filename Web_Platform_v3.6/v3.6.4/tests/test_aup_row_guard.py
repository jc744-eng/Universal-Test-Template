"""Legacy start evaluation on synthetic arbitrary resource rows. Never contacts a platform."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from integrations.aup_cloud.aup_auto import pipeline as api
from integrations.aup_cloud.aup_auto.hub_client import HubClient
from integrations.aup_cloud.aup_auto.redact import SecretRedactor


def fixture(key="lab-kernel", count=1, selected="chip-beta"):
    cloud = NS(resource_type=key, gpu_count=count, gpu_selection=selected, runtime_minutes=20,
               base_url="http://127.0.0.1:17891", allow_insecure_localhost=True)
    cfg = NS(cloud=cloud, safety=NS(reserve_download_seconds=60, reserve_shutdown_seconds=60))
    row = dict(key=key, requirements={"amd.com/gpu": "1"}, metadata=dict(acceleratorKeys=["chip-beta"]))
    doc = dict(resources=[row], acceleratorKeys=["chip-beta", "chip-other"])
    quota = dict(rate_per_minute=4, quota_enabled=True, balance=500)
    return cfg, doc, quota


def evaluate(cfg, doc, quota):
    return api.AupCloudClient._evaluate_start(None, cfg, quota, doc, 100)


@pytest.mark.parametrize("key", ["gpu", "code-gpu", "lab-kernel", "new-row"])
@pytest.mark.parametrize("case", ["valid", "foreign", "count", "multi", "missing", "duplicate",
                                  "disabled", "no_rate", "ambiguous", "no_keys", "wrong_price"])
def test_row_bound(key, case):
    cfg, doc, quota = fixture(key)
    row = doc["resources"][0]
    if case == "foreign":
        cfg.cloud.gpu_selection = "chip-other"
    elif case == "count":
        cfg.cloud.gpu_count = 2
    elif case == "multi":
        row["requirements"]["amd.com/gpu"] = "2"
        cfg.cloud.gpu_count = 2
        quota["rate_per_minute"] = 1
    elif case == "missing":
        row["requirements"].clear()
    elif case == "duplicate":
        doc["resources"].append(dict(row))
    elif case == "disabled":
        quota["quota_enabled"] = False
    elif case == "no_rate":
        quota["rate_per_minute"] = None
    elif case == "ambiguous":
        row["requirements"]["amd.com/gpu"] = True
    elif case == "no_keys":
        row["metadata"].clear()
    elif case == "wrong_price":
        quota["rates"] = {"chip-beta": 8}
    ev = evaluate(cfg, doc, quota)
    assert ev["can_start"] is (case == "valid")
    if case == "valid":
        assert ev["estimated_cost"] == 80 and ev["billable_gpu_count"] == 1
    elif case in ("multi", "count", "disabled", "wrong_price"):
        assert not ev["cost_bounded"] and ev["estimated_upper_bound"] is None


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize("change", ["model", "card", "rate"])
def test_no_start_on_invalid_snapshot(stage, change):
    cfg, doc, quota = fixture()
    _, bad, bad_rate = fixture()
    if change == "model":
        bad["resources"][0]["metadata"]["acceleratorKeys"] = ["chip-other"]
    elif change == "card":
        bad["resources"][0]["requirements"]["amd.com/gpu"] = "2"
    else:
        bad_rate["rate_per_minute"] = None
    client = object.__new__(api.AupCloudClient)
    client.hub = Mock()
    client.hub.get_user.return_value = NS(username="sample", has_existing_server=lambda: False)
    client.hub.get_resources.side_effect = [doc]*(stage-1)+[bad]
    client.hub.get_quota_snapshot.side_effect = [quota]*(stage-1)+[bad_rate]
    client._hub_for = lambda config: client.hub
    client._clock = lambda: 1
    client._require_ledger_summary = lambda job: {"committed_total": 0}
    client._save_job = client._log_event = Mock()
    with pytest.raises((api.GPUUnavailableError, api.CostUnknownError)):
        client._start_server_for_job(dict(max_credits=100, quota={}), cfg, 100)
    assert client.hub.get_resources.call_count == stage
    client.hub.start_server.assert_not_called()


def test_no_remote_launch():
    cfg, _, _ = fixture()
    cfg.cloud.base_url = "https://service.invalid"
    client = object.__new__(api.AupCloudClient)
    with pytest.raises(api.AuthorizationError):
        client._start_server_for_job({}, cfg, 100)
    transport = Mock()
    with pytest.raises(api.AuthorizationError):
        HubClient(cfg, transport).start_server("sample", {})
    transport.request.assert_not_called()


@pytest.mark.parametrize("amount,expected", [(80, True), (79.9999999, False), (0, False)])
def test_exact_budget(amount, expected):
    cfg, doc, quota = fixture()
    ev = api.AupCloudClient._evaluate_start(None, cfg, quota, doc, amount)
    assert ev["can_start"] is ev["within_budget"] is expected


def test_unknown_is_not_over_budget():
    cfg, doc, quota = fixture()
    quota["rate_per_minute"] = 4.000000001
    ev = evaluate(cfg, doc, quota)
    assert not ev["can_start"] and ev["within_budget"] is None
    assert ev["estimated_upper_bound"] is None
    assert ev["reasons"] == ["RATE_UNAVAILABLE"]


def test_explicit_local_simulation_only():
    cfg, _, _ = fixture()
    cfg.cloud.hub_api_prefix = "/hub/api"
    transport = Mock()
    transport.request.return_value = NS(status_code=201, body=b"")
    hub = HubClient(cfg, transport, redactor=SecretRedactor())
    assert hub.start_server("sample", {})["status_code"] == 201
    transport.request.assert_called_once()
    cfg.cloud.allow_insecure_localhost = False
    with pytest.raises(api.AuthorizationError):
        hub.start_server("sample", {})
    transport.request.assert_called_once()


def test_no_receipt_adapter_blocks_before_reservation():
    cfg, doc, quota = fixture()
    client = object.__new__(api.AupCloudClient)
    client.launch_guard = None
    client.hub = Mock(supports_launch_receipts=False)
    client.hub.get_user.return_value = NS(username="sample", has_existing_server=lambda: False)
    client.hub.get_resources.return_value = doc
    client.hub.get_quota_snapshot.return_value = quota
    client._hub_for = lambda config: client.hub
    client._clock = lambda: 1
    client._require_ledger_summary = lambda job: {"committed_total": 0}
    client._save_job = client._log_event = Mock()
    job = dict(max_credits=100, quota={}, launch_ledger={"launches": []})
    with pytest.raises(api.OwnershipError):
        client._start_server_for_job(job, cfg, 100)
    assert client.hub.get_resources.call_count == 2
    assert job["launch_ledger"]["launches"] == []
    client.hub.start_server.assert_not_called()
