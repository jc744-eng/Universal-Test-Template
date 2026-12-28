"""Preview trust boundaries. All records are temporary, all endpoints loopback."""
import json
import shutil
from pathlib import Path

import pytest
from backend import runner_bridge as bridge
from test_backend_v31 import FAIL_TEST, _run_basic, wait_job


@pytest.fixture
def origin(client, mock_model, project_copy, tmp_path):
    root = tmp_path / "runs"
    name, _, _ = _run_basic(client, mock_model, project_copy, root, content=FAIL_TEST)
    url = f"/api/runs/{name}"
    preview = client.get(url + "/feedback", params={"runs_dir": str(root)}).json()
    payload = dict(runs_dir=str(root), draft_only=True, source_attempt=preview["attempt"],
                   preview_sha256=preview["preview_sha256"])
    return root, name, payload, len(mock_model.requests)


def test_bound_source_changes(client, mock_model, origin):
    root, name, payload, count = origin
    url = f"/api/runs/{name}/revise"
    for override in ({"source_attempt": "run-999"}, {"preview_sha256": "f"*64},
                     {"source_attempt": None}, {"preview_sha256": None}):
        result = client.post(url, json={**payload, **override})
        assert result.status_code == 400 and "刷新反馈预览" in result.text
    other = root.parent / "different"
    shutil.copytree(root / name, other / name)
    result = client.post(url, json=dict(payload, runs_dir=str(other)))
    assert result.status_code == 400 and "刷新反馈预览" in result.text
    att = root / name / "attempts" / payload["source_attempt"]
    summary = att / "execution_summary.json"
    snapshot = summary.read_bytes()
    data = json.loads(snapshot)
    data["stages"]["生成后测试"]["diagnosis"] = "changed evidence"
    summary.write_text(json.dumps(data), encoding="utf8")
    assert client.post(url, json=payload).status_code == 400
    summary.write_bytes(snapshot)
    path = att / "executed_tests" / next(iter(data["executed_sha256"]))
    path.write_bytes(path.read_bytes()+b"# different bytes\n")
    assert client.post(url, json=payload).status_code == 400
    assert len(mock_model.requests) == count
    assert {d.name for d in root.iterdir() if (d/"run.json").is_file()} == {name}


@pytest.mark.parametrize("phase", ["queued", "dispatch"])
def test_changes_before_model_call(client, mock_model, origin, monkeypatch, phase):
    root, name, payload, count = origin
    target = root/name/"requirements.txt"
    def change_source():
        target.write_text("changed requirements", encoding="utf8")

    if phase == "queued":
        execute = bridge.execute_practice_2
        def delayed(*args, **kwargs):
            change_source()
            return execute(*args, **kwargs)
        monkeypatch.setattr(bridge, "execute_practice_2", delayed)
    else:
        create = bridge.upractice.create_revision_experiment
        def staged(*args, **kwargs):
            result = create(*args, **kwargs)
            change_source()
            return result
        monkeypatch.setattr(bridge.upractice, "create_revision_experiment", staged)
    resp = client.post(f"/api/runs/{name}/revise", json=payload)
    assert resp.status_code == 200, resp.text
    done = wait_job(client, resp.json()["id"])
    assert done["status"] == "failed" and "刷新反馈预览" in done["error"], done
    assert len(mock_model.requests) == count
    for child in root.iterdir():
        if child.name != name and (child/"run.json").is_file():
            assert not (child/"generated_files.json").exists()
            assert json.loads((child/"run.json").read_bytes())["status"] == "failed"
