"""R3 controls for ambiguous targets and mixed valid/disputed call IDs."""
from copy import deepcopy

from check_destinations import peers
from check_records import observe, row, store
from test_backend_v31 import base_payload


def test_disagreeing_explicit_addresses_stop_before_send(client, tmp_path, project_copy, peers):
    a, b, preset = peers
    payload = base_payload(project_copy, a, tmp_path / "runs", model_preset=preset["id"],
                           endpoint=b.url, api_auth="x-api-key", api_key="synthetic-only-inline")
    assert payload["api_endpoint"] != payload["endpoint"]
    pre = client.post("/api/preflight", json=payload)
    assert pre.json()["ok"] is False and "api_endpoint" in pre.text
    start = client.post("/api/runs/start", json=payload)
    assert start.status_code == 400 and "api_endpoint" in start.text
    assert not a.requests and not b.requests


def test_partial_dispute_only_excludes_matching_id(client, tmp_path, row):
    other = deepcopy(row)
    other.update(call_id="distinct-disputed-id", prompt_sha256="a" * 64)
    partial = deepcopy(other)
    del partial["status"]
    partial["usage"]["cost"]["actual_charge"] = 2
    path = store(tmp_path, row, [partial, row, other])
    export, detail, totals, comparison = observe(client, path)
    for view in (export, detail, totals):
        assert view["duplicate_ids"] == view["disputed_ids"] == 1
    assert export["total_calls"] is None and export["retained"] == totals["model_calls"] == 1
    assert totals["total_tokens"] == row["usage"]["total_tokens"]
    assert detail["calls"][0]["call_id"] == row["call_id"]
    assert export["calls"][0]["cost"]["actual"] == row["usage"]["cost"]["actual_charge"]
    assert comparison["request_protocol"] and not comparison["evidence_warning"]
