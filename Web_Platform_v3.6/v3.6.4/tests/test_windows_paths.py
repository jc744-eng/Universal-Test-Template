"""Real filesystem and HTTP regressions for short Windows installation paths."""
import os
import re
from types import SimpleNamespace
import pytest
import project_runner as runner
from test_backend_v31 import base_payload

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows path policy")


def test_short_id_preserves_title_and_history(project_copy, tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    old = runs / "e11111111"
    old.mkdir(parents=True)
    (old / "run.json").write_bytes(b"{}")
    ids = iter(["1", "2", "3"])
    monkeypatch.setattr(runner, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(ids) * 32)))
    title = "完整实验名称" * 10
    out, snapshot = runner.begin_experiment(project_copy, runs, {"variant": title, "model": "example"})
    assert re.fullmatch("e22222222", out.name)
    record = runner.read_json(out / "run.json")
    assert title in record["display_name"] and record["experiment_name"] == out.name
    assert snapshot.is_file() and (old / "run.json").read_bytes() == b"{}"


def test_utf16_and_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "windows_long_paths_enabled", lambda: False)
    assert runner.path_units("中🧪") == 3
    remaining = 250 - runner.projected_path_length(tmp_path, 0)
    assert runner.check_path_budget(tmp_path, remaining) == 250
    with pytest.raises(runner.PathBudgetError, match="251"):
        runner.check_path_budget(tmp_path, remaining + 1)


def test_snapshot_and_excluded_directories(project_copy, tmp_path):
    for name in ("node_modules", "target", "omit-me"):
        folder = project_copy / name
        folder.mkdir()
        (folder / ("long" * 19)).write_text("test")
    snap = tmp_path / "project_snapshot.zip"
    runner.pack_project_snapshot(project_copy, snap)
    for root in (project_copy, snap):
        assert runner.longest_relative_path(root, ["omit-*", "target"]) < 70
        assert runner.longest_relative_path(root) >= 80


@pytest.mark.parametrize("case", ["test_dir", "dependency"])
def test_block_before_model_or_creation(client, project_copy, mock_model, tmp_path, monkeypatch, case):
    runs = tmp_path / "out"
    payload = base_payload(project_copy, mock_model, runs)
    if case == "test_dir":
        payload["test_dir"] = "tests/" + "long" * 55
    else:
        monkeypatch.setattr(runner, "windows_long_paths_enabled", lambda: False)
        folder = project_copy / "deps" / ("a" * 74)
        os.makedirs(runner.long_path(folder))
        runner.write_bytes_long(folder / ("z" * 158 + ".txt"), b"resource")
    report = client.post("/api/preflight", json=payload).json()
    assert not report["ok"] and "安全上限" in str(report["errors"]), report["errors"]
    response = client.post("/api/runs/start", json=payload)
    assert response.status_code in (400, 422) and "安全上限" in response.text, response.text
    assert not mock_model.requests and not list(runs.glob("*/run.json"))


def test_short_ids_do_not_rename_old_experiments(project_copy, tmp_path):
    out, _ = runner.begin_experiment(project_copy, tmp_path / "runs", {}, name="existing-label")
    assert out.name == "existing-label"
    auto = runner.experiment_folder_name({"variant": "x" * 100})
    assert re.fullmatch(r"e[0-9a-f]{8}", auto)


def test_exact_independent_paths_and_recheck(project_copy, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "effective_path_limit", lambda: 1000)
    focus = ["alpha/value.py", "beta/value.py"]
    state = dict(focus_files=focus, test_dir="tests", model_mode="aup", aup_batch_mode="independent")
    plan = runner.utt_aup_settings.plan_batch_requests(focus, "independent")
    names = list(plan["allowed_output_paths"].values())
    assert len(set(names)) == 2
    predicted = runner.preflight_paths(project_copy, tmp_path, state)
    assert predicted == runner.projected_path_length(tmp_path, max(map(len, names)))
    actual = runner.preflight_paths(project_copy, tmp_path, state, generated=["tests/" + "a" * 95 + ".py"])
    assert actual > predicted
