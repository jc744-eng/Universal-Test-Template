"""Targeted controls for the service evidence review. Synthetic loopback only."""
from copy import deepcopy
import json

from backend import runner_bridge as bridge, v35_service
from test_api_evidence import RATES, send
from test_backend_v31 import reply_text
from utt import model_lab


def test_duplicate_rows_and_disputed_id(mock_model, tmp_path):
    rows = []
    for _ in range(2):
        mock_model.push(dict(content=reply_text(), model="resolved-alias",
                             usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6,
                                        actual_cost=0.125, currency="EUR")))
        rows.append(send(mock_model, api_policy=dict(rates=RATES))["record"])
    assert len(mock_model.requests) == 2 and len(set(mock_model.body_digests)) == 1
    first, other = rows
    path = tmp_path / "model_calls.json"
    for dispute in (False, True):
        copy = deepcopy(first)
        if dispute:
            copy["usage"]["cost"]["actual_charge"] = 3
        raw = json.dumps(dict(calls=[first, other, copy])).encode()
        path.write_bytes(raw)
        summary = bridge._call_log_summary(tmp_path)
        export = bridge.external_evidence(tmp_path)
        counts = model_lab.call_log_counts(model_lab.load_call_log(path))
        totals = v35_service._tokens_and_time(tmp_path)
        n = 1 if dispute else 2
        for view in (summary, export, counts):
            assert view["retained_rows"] == 3 and view["duplicate_ids"] == 1
            assert view["warning"] and view["disputed_ids"] == int(dispute)
        assert export["retained"] == summary["count"] == counts["count"] == totals["model_calls"] == n
        assert export["total_calls"] == counts["total_count"] == (None if dispute else 2)
        assert totals["total_tokens"] == n * 6
        assert sum(call["cost"]["actual"] for call in export["calls"]) == 0.125 * n
        assert len({c["call_id_sha256"] for c in export["calls"]}) == n
        assert path.read_bytes() == raw


def test_detail_and_export_retract_disputed_identity(mock_model, tmp_path):
    mock_model.push(dict(content=reply_text(), model="resolved-alias",
                         usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)))
    source = send(mock_model, api_policy=dict(rates=RATES))["record"]
    for key in ("requested_model", "response_model", "auth", "configured_max_tokens", "configured_stream"):
        rec = deepcopy(source)
        if key == "auth":
            rec["params"]["api_auth"] = "x-api-key"
        elif key.startswith("configured_"):
            rec["api_evidence"]["parameters"][key[11:]]["configured"] = 0
        else:
            rec[key] = "different"
        path = tmp_path / "model_calls.json"
        raw = json.dumps(dict(calls=[rec])).encode()
        path.write_bytes(raw)
        call, = bridge._call_log_summary(tmp_path)["calls"]
        proof, = bridge.external_evidence(tmp_path)["calls"]
        assert proof == call["api_evidence"] and key in proof["conflict_fields"]
        assert not proof["endpoint_sha256"] and not proof["request_sha256"]
        assert proof["cost"]["estimate"] is None and proof["tokens"]["total_tokens"] == 6
        assert call["params"] is None and proof["auth"] is None
        if key.endswith("_model"):
            assert call[key] is None
        assert path.read_bytes() == raw
    assert len(mock_model.requests) == 1
