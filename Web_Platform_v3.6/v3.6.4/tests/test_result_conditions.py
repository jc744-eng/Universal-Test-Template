"""An experiment name, successful process or raw percentage cannot establish comparability."""
import csv
import io

import pytest

import aggregate
import project_runner as runner
from backend import system_service


def injection(*results):
    cases = [dict(file="src/fee.py", line=line, column=5, original="17", replacement="18",
                  kind="Numeric_Constant", verdict=result) for line, result in results]
    return runner.defect_payload(dict(cases=cases, status="完成", test_scope="all", baseline_tests=3,
        detected=sum(r == "检出" for _, r in results),
        judged=sum(r in ("检出", "未检出") for _, r in results)))


def test_new_and_old_defect_evidence_distinguish_identity_from_outcome():
    a = injection((1, "检出"), (2, "未检出"), (3, "无效运行"))
    b = injection((2, "检出"), (3, "编译失败"), (1, "检出"))
    c = injection((1, "检出"), (2, "无效运行"), (3, "未检出"))
    assert a["sample_sha256"] == b["sample_sha256"] and a["rate"] != b["rate"]
    assert a["sample_sha256"] != c["sample_sha256"] and a["rate"] == c["rate"]
    assert runner.ledger_metrics({"defect": a})["defect_sample_sha256"] == a["sample_sha256"]
    old = runner.defect_payload(dict(status="完成", cases=[{}], judged=1, detected=1))
    assert old["rate"] == 100 and not old.get("sample_sha256")
    assert not injection((1, "检出"), (1, "未检出")).get("sample_sha256")


def test_unverified_defect_panel_cannot_be_interpreted_as_progress(tmp_path):
    a = injection((1, "未检出"), (2, "未检出"))
    b = injection((1, "检出"), (2, "未检出"))
    c = injection((5, "检出"), (2, "未检出"))
    def delta(other):
        report = runner.compare_experiments(tmp_path/"A/attempts/run-1", tmp_path/"B/attempts/run-1",
                                            {"defect": a}, {"defect": other})
        return next(r for r in report["rows"] if r["key"] == "defect_rate")
    assert delta(b)["change"] == 50
    assert delta(c)["change"] is None and "注入" in delta(c)["status"]
    assert delta(dict(rate=100,judged=1,detected=1,injected=1))["change"] is None


def test_different_defect_panels_block_only_the_dependent_metric():
    def group():
        return [dict(status="ok", expected_n=5, independence_verified=True, model="label",
                     evaluation_sha256="a"*64, defect_sample_sha256="c"*64, temperature=0.0,
                     values={"passed":2, "defect_rate":50}) for _ in range(5)]
    def limits(rows):
        return {key:reason for (_,key),reason in aggregate.comparison_limits(
            {"a":group(),"b":rows},"a",["passed","defect_rate"]).items()}
    values = group()
    assert not any(limits(values).values())
    values[-1]["defect_sample_sha256"] = "d"*64
    assert not limits(values)["passed"] and "注入" in limits(values)["defect_rate"]
    values[-1].pop("defect_sample_sha256")
    assert "未核实" in limits(values)["defect_rate"]


@pytest.mark.parametrize("fmt", ["single", "long", "wide"])
def test_csv_treats_experiment_and_model_labels_as_text(tmp_path, fmt):
    variant, model = "+fixture", "\ufeff \u200b ＝fixture"
    if fmt == "single":
        _, _, text = system_service.export_experiment_detail(
            dict(name="Sample", run_json=dict(variant=variant, model=model)), "csv")
        row = dict(values for values in csv.reader(io.StringIO(text)) if len(values) == 2)
    else:
        path = tmp_path/"table.csv"
        data = dict(experiment="Sample", attempt="run-1", variant=variant, model=model,
                    sample_index=0, temperature=0.0, plan_source="", template="", sampled_at="",
                    status="ok", values={"passed":0})
        (aggregate.write_wide if fmt=="wide" else aggregate.write_long)([data], path)
        with path.open(encoding="utf-8-sig",newline="") as fp:
            row = next(csv.DictReader(fp))
        assert row["temperature"] == "0.0" and data["variant"] == variant
    assert row["variant"] == "'" + variant
    assert row["model"] == "'" + model


def test_compare_retains_real_scope_and_execution_identity(client, project_copy, mock_model, tmp_path):
    from test_backend_v31 import _run_basic
    import json
    root = tmp_path / "runs"
    name, attempt, _ = _run_basic(client, mock_model, project_copy, root, variant="ScopeA",
        coverage_command=[["python", "-m", "coverage", "run", "--branch", "-m", "pytest", "-q"],
                          ["python", "-m", "coverage", "xml", "-o", "coverage.xml"]])
    exp = next(p for p in root.rglob(name) if (p/"run.json").exists())
    att = exp / "attempts" / attempt
    sc = json.loads((att/"scorecard.json").read_bytes())
    assert sc["coverage_scope"] == "focus_files"
    response = client.get("/api/compare", params=dict(runs_dir=str(exp.parent), experiments=name))
    assert response.status_code == 200
    row, = response.json()["experiments"]
    assert row["coverage_scope"] == sc["coverage_scope"]
    assert len(row["evaluation_sha256"]) == 64


def test_descriptive_means_warn_about_different_controls_and_denominators():
    from backend.runner_bridge import _comparison_notes
    def record():
        return dict(evaluation_sha256="a"*64, model="same", configured_temperature=0,
                    test_scope="all", coverage_scope="focus_files", coverage_unit="line",
                    line_total=6, line_covered=3, metric_states={"line_coverage":"measured"})
    a, b = record(), record()
    assert _comparison_notes([a,b], same_group=True) == []
    b.update(configured_temperature=0.6)
    assert _comparison_notes([a,b], same_group=False) == []
    assert "组内温度" in " ".join(_comparison_notes([a,b],same_group=True))
    b.update(evaluation_sha256="b"*64, line_total=18)
    notes = " ".join(_comparison_notes([a,b],same_group=False))
    assert "需分层" in notes and "分母" in notes
    b.update(evaluation_sha256=None, line_total=6, test_scope="generated_only")
    notes = " ".join(_comparison_notes([a,b],same_group=False))
    assert "未核实" in notes and "执行范围" in notes
    assert not _comparison_notes([a],same_group=True)


def test_pair_report_cannot_claim_progress_under_a_different_runner(tmp_path):
    import json
    from test_round_review import evidence
    left, right = evidence(covered=4), evidence(covered=6)
    a, b = [tmp_path/name/"attempts"/"run-001" for name in ("A","B")]
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a/"execution_summary.json").write_text(json.dumps(left["summary"]),encoding="utf8")
    def compare():
        (b/"execution_summary.json").write_text(json.dumps(right["summary"]),encoding="utf8")
        report = runner.compare_experiments(a, b, left["score"], right["score"])
        return report, next(row for row in report["rows"] if row["key"]=="line_ratio")
    assert compare()[1]["change"] > 0
    right["summary"]["execution_context"]["pytest"] = "7.4.0"
    report, row = compare()
    assert row["change"] is None and "执行条件" in row["status"]
    assert not report["config_single_variable_ok"]
    assert "执行条件" in runner.comparison_markdown(report)
    right["summary"].pop("execution_context")
    assert compare()[1]["change"] is None


@pytest.mark.parametrize("key", ["test_scope", "coverage_scope", "coverage_unit"])
def test_matching_unrecognized_labels_are_not_verified(key):
    from test_round_review import evidence, review
    a, b = evidence(), evidence()
    for e in (a, b):
        e["summary" if key == "test_scope" else "score"][key] = "unknown"
    result = review.compare(a,b)
    assert result["same_metrics"] is None and result["needs_review"]


@pytest.mark.parametrize("line, module, name", [
    ("from utt import comparability", "utt.comparability", "Baseline_Template_v3.6/v3.6.4/utt/comparability.py"),
    ("import backend.runner_bridge", "backend.runner_bridge", "Web_Platform_v3.6/v3.6.4/backend/runner_bridge.py"),
])
def test_packaging_never_drops_a_required_local_module(tmp_path, line, module, name):
    import importlib.util
    from pathlib import Path

    source = Path(__file__).resolve().parents[3] / "release_files.py"
    if not source.is_file():
        pytest.skip("standalone backend tree")
    spec = importlib.util.spec_from_file_location("release_files_check", source)
    files = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(files)
    (tmp_path / "sample.py").write_text(line, encoding="utf8")
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_text("# present on disk", encoding="utf8")
    files.verify_imports({"sample.py", name}, root=tmp_path)
    with pytest.raises(ValueError) as failure:
        files.verify_imports({"sample.py"}, root=tmp_path)
    assert module in str(failure.value)


# Reports may contain tool-wide counts without any per-file records.
def _reported_mutants(alive=2, uncovered=1, name="mutmut-cicd-stats.json"):
    data = dict(type="mutmut", measured=1+alive, killed_percentage=100 / (1+alive),
                statuses={"KILLED": 1, "SURVIVED": alive, "NO_TESTS": uncovered})
    report = "mutation/reports/"+name
    row = runner.mutation_summary(report, data)
    return {report: data}, row


@pytest.mark.parametrize("alive,uncovered,located", [(2,1,0), (2,1,1), (2,1,3), (0,1,0), (0,0,0)])
def test_mutation_gap_totals_are_independent_of_localized_details(alive, uncovered, located):
    metrics, row = _reported_mutants(alive, uncovered)
    feedback = {"mutation_scores": [row], "mutation_gaps": [{"status":"SURVIVED"}]*located,
                "coverage_gaps": [], "coverage_totals": []}
    card = runner.quality_scorecard(metrics, {}, feedback, [], "", requirements_mode="exploratory")
    assert card["mutation_gaps"] == alive+uncovered
    assert runner.mutation_gap_summary([row]) == dict(total=alive+uncovered, survived=alive, no_coverage=uncovered)
    assert "存活或无覆盖变异体 "+str(alive+uncovered) in runner.feedback_summary(feedback)
    if alive+uncovered != located:
        assert "可定位 "+str(located) in runner.feedback_summary(feedback)
    # The prompt selection is always the real list, never synthesized from the total.
    from utt.practice import select_revision_evidence
    _, actual, _ = select_revision_evidence(feedback, repair_mode=False)
    assert len(actual)==located


def test_mutation_gap_summary_reuses_logical_report_identity():
    _, row=_reported_mutants()
    _, other=_reported_mutants(0,1,"nested/mutmut-cicd-stats.json")
    clone={**row, "report":row["report"].replace("mutation/","test/")}
    assert runner.mutation_gap_summary([row,clone,other])==dict(total=4,survived=2,no_coverage=2)


@pytest.mark.parametrize("missing", [None, -1, True, "0"])
def test_mutation_gap_summary_never_invents_counts(missing):
    _, row=_reported_mutants()
    bad={**row,"survived":missing}
    assert runner.mutation_gap_summary([bad]) is None
    assert runner.mutation_gap_summary([]) is None
    assert "存活或无覆盖变异体 0" not in runner.feedback_summary({"mutation_scores":[bad]})


def test_mutation_gap_cache_is_reconciled_in_memory(tmp_path):
    metrics, row=_reported_mutants()
    previous={"mutation_scores":[row],"mutation_rates":{"mutmut":33.33},"mutation_gaps":0,
              "metric_states":{"mutation":"measured"},"metrics_digest":runner.metrics_digest(metrics)}
    es={"metrics":metrics,"stages":{}}
    fixed,_,_=runner.resolve_scorecard(previous,es)
    assert fixed["mutation_gaps"]==3
    assert fixed["metric_details"]["mutation"]["value"]["gaps"]==3
    assert previous["mutation_gaps"]==0
    import json
    directory=tmp_path/"runs"/"sample"/"attempts"/"run-001-original"
    directory.mkdir(parents=True)
    for k,data in [("scorecard",previous),("execution_summary",es)]:
        (directory/(k+".json")).write_text(json.dumps(data),encoding="utf8")
    before={p:p.read_bytes() for p in directory.glob("*.json")}
    assert runner.attempt_scorecard(directory)["mutation_gaps"]==3
    assert before=={p:p.read_bytes() for p in before}


def test_mutation_gap_feedback_summary_without_usable_counts():
    assert "数量未知" in runner.feedback_summary({})
    assert runner.mutation_gap_summary([{"type":"PIT","measured":1,"killed_percentage":100}]) is None


def test_mutation_gap_ledger_uses_the_same_counts_as_the_report():
    _, score = _reported_mutants()
    card = {"mutation_scores":[score],"mutation_gaps":0}
    assert runner.ledger_metrics(card)["mutation_gaps"] == 3
    assert aggregate.metric_rows(card)["mutation_gaps"] == 3
    assert card["mutation_gaps"] == 0


@pytest.mark.parametrize("located", [0, 1, 3])
def test_mutation_gap_preview_does_not_invent_records(tmp_path, monkeypatch, located):
    from backend import runner_bridge as bridge
    _, score = _reported_mutants()
    statuses = ["SURVIVED","SURVIVED","NO_TESTS"]
    gaps = [{"status":status, "file":"fee.py", "line":i+1} for i,status in enumerate(statuses[:located])]
    data = {"mutation_scores":[score],"mutation_gaps":gaps,"coverage_gaps":[]}
    record = {"feedback":data, "settings":{"model_mode":"api"},"summary":{"stages":{}}, "fingerprint":"a"*64}
    experiment = tmp_path/"sample"
    monkeypatch.setattr(bridge,"_resolve_experiment_dir",lambda *args:experiment)
    monkeypatch.setattr(bridge,"_latest_attempt_dir",lambda *args:experiment/"attempts"/"run-001-original")
    monkeypatch.setattr(bridge,"_read_revision_source",lambda *args,**kwargs:record)
    preview = bridge.preview_feedback(None,"sample")
    assert preview["mutation_report"] == dict(survived=2,no_coverage=1,total=3)
    assert preview["mutation_gap_count"] == len(preview["mutation_gaps"]) == located
    assert preview["survived_count"]+preview["no_coverage_count"] == located
    assert preview["scores_by_tool"]["mutmut"]["effective_rate"] == 33.33


@pytest.mark.parametrize("patch", [{"total":1},{"total":3},{"total":-1},{"killed":True}])
def test_mutation_gap_conflicting_summary_is_not_a_measurement(patch):
    _, row=_reported_mutants()
    assert runner.mutation_gap_summary([{**row,**patch}]) is None
