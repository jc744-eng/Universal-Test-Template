"""Sampling must reject raw budget constraints before normalization and allocation."""
import json
import subprocess
import sys

import pytest

import repeat_sampling
from backend.app import job_manager
from conftest import TEMPLATE, wait_job
from test_local_billing import response
from test_local_s3r2 import experiment


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_sample_format_failure_tracks_current_attempt(tmp_path, monkeypatch, planned, retry):
    base = tmp_path / "runs" / "base"
    (base / "project").mkdir(parents=True)
    (base / "attempts").mkdir()
    (base / "project" / "app.py").write_text("x = 1", encoding="utf8")
    settings = dict(model_mode="api", model="probe", framework="Python / pytest",
                    test_dir="tests", focus_files=["app.py"], variant="Probe",
                    retry_invalid_reply=retry, defect_limit=0, defect_seed=17)
    (base / "run.json").write_text(json.dumps(settings), encoding="utf8")
    (base / "prompt.txt").write_text("probe", encoding="utf8")
    if planned:
        source = base / "batches" / "batch-01"
        source.mkdir(parents=True)
        # The current sample policy supersedes the historical batch policy.
        (source / "run.json").write_text(json.dumps({**settings, "retry_invalid_reply": not retry}), encoding="utf8")
        (source / "prompt.txt").write_text("probe", encoding="utf8")
    requests = []

    def invalid(state, prompt, reply_path, **kw):
        requests.append(kw["phase"])
        reply_path.write_text('{"files": [', encoding="utf8")
        return '{"files": ['

    monkeypatch.setattr(repeat_sampling, "_call_text", invalid)
    fn = repeat_sampling.sample_plan_once if planned else repeat_sampling.sample_once
    with pytest.raises(ValueError, match="回复|JSON"):
        fn(base, {"batches": [{}]} if planned else "probe", settings, 1, defect_limit=1, base_attempt=None)
    out, = (p for p in base.parent.iterdir() if p.is_dir() and p != base)
    assert requests == (["repeat_sampling", "repeat_sampling_repair"] if retry else ["repeat_sampling"])
    for folder in ([out, out / "batches" / "batch-01"] if planned else [out]):
        row = json.loads((folder / "run.json").read_bytes())
        assert row["status"] == "failed" and row["failure_stage"]
        assert row["defect_limit"] == 1 and row["defect_seed"] == 17
        assert row["retry_invalid_reply"] is retry
    assert json.loads((base / "run.json").read_bytes()) == settings


def test_cancelled_sampling_only_closes_its_own_unfinished_rows(tmp_path, monkeypatch):
    from backend import runner_bridge as bridge
    root = tmp_path / "runs"
    origin = root / "base"
    origin.mkdir(parents=True)
    (origin / "run.json").write_text('{"model_mode":"api"}', encoding="utf8")
    untouched = (origin / "run.json").read_bytes()
    monkeypatch.setattr(bridge, "_resolve_experiment_dir", lambda *a: origin)

    def stop(cmd, cwd, env, log):
        ref = env["UTT_SAMPLE_JOB_REF"]
        for name, owner, status, parent in (("new", ref, "generating", "base"),
                                           ("simultaneous", "other", "generating", "base"),
                                           ("prior", ref, "finished", "base"),
                                           ("unrelated", ref, "generating", "another")):
            folder = root / name
            folder.mkdir()
            row = dict(experiment_name=name, sample_job_ref=owner, status=status, design_role="sample",
                       runs_root=str(root), parent_experiment=parent)
            (folder / "run.json").write_text(json.dumps(row), encoding="utf8")
        raise bridge.utt_cancel.CancelledError("user cancelled")

    monkeypatch.setattr(bridge, "_stream_subprocess", stop)
    with pytest.raises(bridge.utt_cancel.CancelledError):
        bridge.execute_repeat_sampling(str(root), "base", {"times": 2}, lambda msg: None, lambda stage: None)
    assert (origin / "run.json").read_bytes() == untouched
    statuses = {p.name: json.loads((p / "run.json").read_bytes())["status"]
                for p in root.iterdir() if p != origin}
    assert statuses == {"new":"cancelled", "simultaneous":"generating", "prior":"finished", "unrelated":"generating"}


def cli(folder):
    return subprocess.run(
        [sys.executable, "-B", "repeat_sampling.py", str(folder), "--times", "2", "--defect-limit", "0"],
        cwd=TEMPLATE, capture_output=True, timeout=90, stdin=subprocess.DEVNULL,
    )


def test_sampling_side_effects(experiment, client, mock_model, monkeypatch):
    folder, route, params = experiment
    source = folder / "run.json"
    original = source.read_bytes()
    body = dict(params, times=2, defect_limit=0)
    initial = set(folder.parent.iterdir())
    prior = len(mock_model.requests)

    def forbidden(*args, **kwargs):
        pytest.fail("budgeted sampling entered the queue")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(job_manager, "submit", forbidden)
            for layer in (None, "options", "overrides"):
                for limit in (0, 3.75):
                    cfg = json.loads(original)
                    cfg["api_policy"] = {"rates": {"currency": "EUR", "input": 2, "output": 4}}
                    target = cfg if layer is None else cfg.setdefault(layer, {})
                    target["api_policy"] = {"limit": limit}
                    raw = json.dumps(cfg).encode()
                    source.write_bytes(raw)
                    web = client.post(route+"/sample", json=body)
                    assert web.status_code == 400 and "上限" in web.text
                    proc = cli(folder)
                    assert proc.returncode != 0 and "上限" in proc.stderr.decode("utf8", "replace")
                    assert len(mock_model.requests) == prior
                    assert set(folder.parent.iterdir()) == initial
                    assert source.read_bytes() == raw
                    print(cfg["local_protocol"], layer, limit, web.status_code, proc.returncode,
                          "no new requests or experiment directories")
    finally:
        source.write_bytes(original)

    protocol = json.loads(original)["local_protocol"]
    mock_model.push(*(dict(json_body=response(protocol)) for _ in range(4)))
    for entry in ("cli", "web"):
        existing = set(folder.parent.iterdir())
        start = len(mock_model.requests)
        if entry == "cli":
            proc = cli(folder)
            assert proc.returncode == 0, proc.stderr[-400:]
        else:
            web = client.post(route+"/sample", json=body)
            assert web.status_code == 200
            job = wait_job(client, web.json()["id"])
            assert job["status"] == "succeeded", job.get("error")
        created = set(folder.parent.iterdir()) - existing
        assert len([p for p in created if (p/"run.json").is_file()]) == 2
        assert len(mock_model.requests) - start == 2
        print(protocol, entry, "unlimited control, two samples and two calls")


@pytest.mark.parametrize("layer", ["options", "overrides"])
@pytest.mark.parametrize("limit", [0, 1, None])
def test_before_normalization(tmp_path, monkeypatch, layer, limit):
    source = tmp_path/"run.json"
    source.write_text(json.dumps({layer: {"api_policy": {"limit": limit}}}), encoding="utf8")
    (tmp_path/"prompt.txt").write_text("fixture", encoding="utf8")
    (tmp_path/"merged_batches.json").write_text("{}", encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["repeat_sampling.py", str(tmp_path)])
    monkeypatch.setattr(repeat_sampling.runner, "normalize_practice_settings",
                        lambda settings: pytest.fail("normalization before budget check"))
    with pytest.raises(SystemExit, match="上限"):
        repeat_sampling.main()

