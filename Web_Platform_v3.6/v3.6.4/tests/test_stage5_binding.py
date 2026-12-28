"""A comparison must identify the execution, not a subsequently edited root model."""
import json
from copy import deepcopy

from backend import runner_bridge as bridge
from test_api_evidence import send
from test_http_mapping import MAP, MODEL, reply, url


def test_comparison_identity(tmp_path, mock_model):
    folder = tmp_path / "history"
    attempt = folder / "attempts/run-001"
    attempt.mkdir(parents=True)
    mock_model.push(dict(json_body=reply()))
    row = send(mock_model, endpoint=url(mock_model), api_mapping=MAP,
               reply_path=tmp_path/"reply.txt")["record"]
    summary = dict(settings=dict(model=MODEL, temperature=0, max_tokens=4096),
                   prompt_sha256=row["prompt_sha256"], model_reply_sha256=row["raw_reply_sha256"])
    (attempt/"execution_summary.json").write_text(json.dumps(summary))
    (folder/"run.json").write_text(json.dumps(dict(model="later/model", model_mode="api")))

    def check(calls, expected):
        (folder/"model_calls.json").write_text(json.dumps(dict(calls=calls)))
        result, = bridge._compare_items(tmp_path, [folder.name], {folder.name: dict(attempt=attempt.name)})
        assert result["model"] == MODEL and result["request_protocol"] == expected

    check([row], "mapped-json")
    check([], None)
    check([row, row], None)
    check([dict(row, status="error")], None)
    check([dict(row, requested_model="later/model")], None)
    check([dict(row, prompt_sha256="0"*64)], None)
    check([dict(row, raw_reply_sha256="0"*64)], None)
    swapped = deepcopy(row)
    swapped["api_evidence"]["protocol"] = "chat-completions"
    check([swapped], None)
    summary["settings"]["endpoint"] = mock_model.url
    (attempt/"execution_summary.json").write_text(json.dumps(summary))
    check([row], None)
    summary["settings"]["endpoint"] = url(mock_model)
    (attempt/"execution_summary.json").write_text(json.dumps(summary))
    check([row], "mapped-json")
    assert len(mock_model.requests) == 1
