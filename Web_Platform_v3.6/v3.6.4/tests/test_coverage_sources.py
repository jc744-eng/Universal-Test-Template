"""Source-only coverage and read-only legacy diagnostics. No model or cloud."""
import json

import pytest
from playwright.sync_api import expect

from backend import runner_bridge as bridge
from utt import coverage_contribution as coverage
from test_entries import local_site
from test_experiment_organization import record, space
from test_organize_view import browser_page


def write_json(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def sample(hit):
    return {"executed_lines": [1, 2] if hit else [1],
            "missing_lines": [] if hit else [2],
            "executed_branches": [[1, 2]] if hit else [],
            "missing_branches": [] if hit else [[1, 2]],
            "summary": {"covered_lines": 1 + int(hit), "num_statements": 2,
                        "covered_branches": int(hit), "num_branches": 1}}


JACOCO = ('<report name="simple"><package name="lesson"><sourcefile name="Price.java">'
          '<line nr="3" mi="0" ci="1" mb="1" cb="1"/>'
          '</sourcefile></package></report>')


def test_gradle_archived_jacoco_and_count_only_branches(tmp_path):
    path = tmp_path/"coverage/jacoco/test/jacocoTestReport.xml"
    path.parent.mkdir(parents=True)
    path.write_text(JACOCO, "utf8")
    files = ["src/main/java/lesson/Price.java"]
    a = coverage.collect_coverage_snapshot_from_dir(tmp_path, known_source_files=files)
    assert a["available"] and a["branch_supported"]
    # With partial per-line counts alone there is no evidence of branch identity.
    unknown = coverage.compute_scope_contribution(a, a, file_predicate=lambda _: True)
    assert unknown["line"]["added_count"] == 0
    assert unknown["branch"]["added_count"] is None
    assert unknown["branch"]["combined_covered_count"] == 1
    path.write_text(JACOCO.replace('mb="1" cb="1"', 'mb="0" cb="2"'), "utf8")
    b = coverage.collect_coverage_snapshot_from_dir(tmp_path, known_source_files=files)
    known = coverage.compute_scope_contribution(a, b, file_predicate=lambda _: True)
    assert known["branch"]["added_count"] == 1
    assert known["branch"]["added_branches"] is None


@pytest.mark.parametrize("kind,command,file,name,flag", [
    ("Go",["go","test","-v","-coverprofile=cover.out","."],"gen_test.go","TestBoundary","-run"),
    ("C# / .NET",["dotnet","test","Fee.Tests.csproj","--collect:XPlat Code Coverage"],
     "Tests/Gen.cs","Fee.Tests.Generated.Happy","--filter"),
    ("Rust",["cargo","llvm-cov","--lcov","--output-path","lcov.info"],
     "tests/new_case.rs","case_1","--test"),
])
def test_single_suite_requires_verified_selector(kind,command,file,name,flag):
    def pick(cmd,records):
        return coverage._targeted_commands_for_generated_files([cmd],[file],kind,evidence=records)
    records = {file:[{"name":name,"outcome":"passed","report":"test/result"}]}
    assert pick(command, {}) is None
    assert pick(command, {"other":records[file]}) is None
    assert pick(command+[flag,"Other"],records) is None
    selected, = pick(command,records)
    assert selected.count(flag)==1
    arg=selected[selected.index(flag)+1]
    if kind=="Go":
        assert arg=="^(TestBoundary)$"
        assert pick(command[:-1]+["./..."],records) is None
    elif kind=="Rust":
        assert arg=="new_case"
    else:
        assert arg=="FullyQualifiedName="+name
    if kind!="Rust":
        for unsafe in ("","<汇总>",name+"|Other",name+";other"):
            assert pick(command,{file:[dict(records[file][0],name=unsafe)]}) is None


def test_node_selector_only_understands_simple_test_scripts(tmp_path):
    file = "tests/fee.test.ts"
    command = [["npm.cmd", "run", "coverage"]]
    script = ('node --experimental-strip-types --test --experimental-test-coverage '
              '--test-reporter=lcov --test-reporter-destination=lcov.info "tests/*.test.ts"')
    def select(text,**extras):
        (tmp_path/"package.json").write_text(json.dumps({"scripts":{"coverage":text, **extras}}),"utf8")
        return coverage._targeted_commands_for_generated_files(command,[file],"JavaScript / TypeScript",project=tmp_path)
    selected, = select(script)
    assert selected[0]=="node" and selected[-1]==file
    assert "--test-reporter=spec" in selected and "tests/*.test.ts" not in selected
    assert select(script+" && node check.js") is None
    assert select(script, precoverage="node prepare.js") is None
    assert select(script.replace("tests/","other/")) is None
    assert select(script.replace("--test ","--test --require=hook.js ")) is None


def test_vitest_only_unconfigured_command_and_explicit_paths(tmp_path):
    command = ["npm.cmd","test","--","--coverage","--coverage.reporter=lcov"]
    rel = "tests/new.test.ts"
    def select(scripts, paths=(rel,)):
        write_json(tmp_path/"package.json",{"scripts":scripts,"devDependencies":{"vitest":"5.1.2"}})
        return coverage._targeted_commands_for_generated_files(
            [command],list(paths),"JavaScript / TypeScript",project=tmp_path)
    assert select({"test":"vitest run"}) == [command+[rel]]
    assert select({"test":"vitest run","pretest":"node extra.js"}) is None
    assert select({"test":"vitest run lib"}) is None
    assert select({"test":"vitest run"},("--invalid.test.ts",)) is None
    (tmp_path/"vitest.config.ts").touch()
    assert select({"test":"vitest run"}) is None


def test_suite_reuses_only_matching_installed_node_packages(tmp_path,monkeypatch):
    import project_runner as runner
    source = tmp_path/"source"
    staged = tmp_path/"staged"
    scratch = tmp_path/"run"
    for directory in [source,staged]:
        write_json(directory/"package.json",{"name":"sample"})
        write_json(directory/"package-lock.json",{"version":"1"})
    mod = write_json(source/"node_modules/sample/package.json",{"name":"sample","version":"1.2.3"})
    selection = coverage._node_dependency_project(staged, source)
    assert selection == source
    calls=[]
    def observe(cmd, directory, log, *args, **kwargs):
        assert (directory/"node_modules/sample/package.json").resolve() == mod.resolve()
        calls.append(cmd)
        if len(calls)==2:
            raise InterruptedError()
        log.write_text("done","utf8")
        return {"exit_code":0}
    monkeypatch.setattr(runner,"run_command",observe)
    def execute():
        return coverage._run_isolated_suite(
            staged,scratch,extra_test_files=None,dependency_project=selection,
            commands=[["npm","test"]],timeout_seconds=15,known_source_files=[])
    result=execute()
    assert result["exit_code"]==0 and mod.is_file()
    with pytest.raises(InterruptedError):
        execute()
    assert len(calls)==2 and mod.is_file()
    assert not (scratch/"node_modules").exists() and not runner._is_link_like(scratch/"node_modules")
    write_json(source/"package-lock.json",{"version":"2"})
    with pytest.raises(ValueError,match="依赖"):
        coverage._node_dependency_project(staged,source)


def test_offline_cleanup_only_unlinks_a_managed_leaf(tmp_path):
    import os
    if os.name != "posix":
        pytest.skip("POSIX symlink cleanup only")
    source = tmp_path / "source"
    source.mkdir()
    original = source / "keep.txt"
    original.write_text("unchanged", encoding="utf8")
    scratch = tmp_path / "run"
    scratch.mkdir()
    link = scratch / "node_modules"
    link.symlink_to(source, target_is_directory=True)
    with pytest.raises(PermissionError):
        (link / "keep.txt").unlink()
    with pytest.raises(PermissionError):
        (link / "added.txt").write_text("unexpected", encoding="utf8")
    link.unlink()
    assert not link.is_symlink() and original.read_text(encoding="utf8") == "unchanged"


def test_vitest_only_matches_the_verified_suite():
    file="tests/sample.test.ts"
    test={"name":"result","outcome":"passed","report":"test/command.log"}
    evidence={file:[test]}
    obs={"file":file,"name":"result","outcome":"passed"}
    run={"counts_reliable":True,"test_counts":{"passed":1},"vitest_rows":[obs]}
    assert coverage._vitest_exact(run,evidence,[file])
    for rows in ([],[dict(obs,file="old/"+file)],[dict(obs,name="different")],
                 [dict(obs,outcome="failed")],[obs,dict(obs,file="old/"+file)]):
        assert not coverage._vitest_exact(dict(run,vitest_rows=rows),evidence,[file])


def test_gradle_contribution_uses_real_selector_and_fresh_reports(tmp_path,monkeypatch):
    import project_runner as runner
    cmd = ["gradle.bat", "test", "--init-script", runner.GRADLE_INIT]
    rel = "src/test/java/lesson/PriceTest.java"
    def select(commands):
        return coverage._targeted_commands_for_generated_files(commands, [rel], "JVM / Gradle")
    targeted = select([cmd])
    assert targeted == [cmd + ["--tests","lesson.PriceTest"]]
    assert select([cmd+["--tests","Other"]]) is None
    assert select([cmd,["gradle","test"]]) is None
    source = tmp_path / "project"
    dest = tmp_path / "work"
    reports = "build/test-results/test"
    stale = source / reports / "TEST-old.xml"
    stale.parent.mkdir(parents=True)
    stale.write_text('<testsuite tests="1"><testcase classname="Old" name="existing"/></testsuite>',"utf8")
    def execute(command, folder, log, timeout, **kw):
        assert (folder/runner.GRADLE_INIT).read_text("utf8") == runner.GRADLE_INIT_BODY
        assert not (source/runner.GRADLE_INIT).exists()
        assert command == targeted[0]
        (folder/reports/"TEST-lesson.PriceTest.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0" skipped="0">'
            '<testcase classname="lesson.PriceTest" name="price"/></testsuite>',"utf8")
        log.write_text("BUILD SUCCESSFUL", "utf8")
        return {"exit_code": 0}
    monkeypatch.setattr(runner,"run_command",execute)
    result = coverage._run_isolated_suite(source, dest, commands=targeted, timeout_seconds=30,
        extra_test_files={rel:"package lesson; class PriceTest {}"}, known_source_files=[])
    assert result["counts_reliable"] and result["test_counts"]["passed"] == 1


SOURCES = ("src/calc.py", "src/other.py")
NOISE = ("C:/platform/instrumentation/utt_subtest_observer.py", "_utt_trace/utt_attrib_plugin.py",
         "tests/test_calc.py", "tests/src/calc.py", "C:/dependency/foreign.py")


def example(path, extra=False, improved=False):
    files = {s: sample(improved and s == SOURCES[0]) for s in SOURCES}
    if extra:
        files.update({name: sample(True) for name in NOISE})
    return write_json(path / "coverage.json", {"meta":{"branch_coverage":True}, "files":files})


@pytest.mark.parametrize("improved", [False, True])
def test_contribution_ignores_observers_tests_and_unlisted_sources(tmp_path, improved):
    example(tmp_path / "before")
    example(tmp_path / "after", extra=True, improved=improved)
    before, after = [coverage.collect_coverage_snapshot_from_dir(tmp_path / name, known_source_files=SOURCES)
                     for name in ("before", "after")]
    result = coverage.compute_scope_contribution(before, after, file_predicate=lambda name: True)
    assert sorted(result["files_in_scope"]) == sorted(SOURCES)
    assert result["line"]["denominator"] == 4 and result["branch"]["denominator"] == 2
    assert result["line"]["added_count"] == result["branch"]["added_count"] == int(improved)
    if improved:
        assert result["line"]["added_lines"] == ["src/calc.py:2"]
    no_index = coverage.collect_coverage_snapshot_from_dir(tmp_path / "after", known_source_files=[])
    assert not no_index["available"] and not no_index["files"]


def test_contribution_compares_executable_identities_per_metric(tmp_path):
    import copy
    example(tmp_path / "before")
    example(tmp_path / "after", improved=True)
    before, after = [coverage.collect_coverage_snapshot_from_dir(tmp_path / name, known_source_files=SOURCES)
                     for name in ("before", "after")]

    def compare(a, b, c=None):
        return coverage.compute_scope_contribution(a, b, suite_c=c, file_predicate=lambda _: True)

    missing = copy.deepcopy(before)
    del missing["files"][SOURCES[1]]
    partial = compare(missing, after)
    assert not partial["comparable"] and partial["line"]["added_count"] is None
    assert partial["line"]["denominator"] == 4 and partial["line"]["combined_covered_count"] == 3
    assert partial["line"]["baseline_covered_count"] is None
    assert partial["branch"]["added_count"] is None
    moved = copy.deepcopy(before)
    moved["files"][SOURCES[0]]["executable_lines"] = {1, 99}
    assert compare(moved, after)["line"]["added_count"] is None
    extra = copy.deepcopy(after)
    extra["files"]["src/extra.py"] = copy.deepcopy(after["files"][SOURCES[0]])
    c_only = compare(before, after, extra)
    assert c_only["comparable"] and c_only["line"]["denominator"] == 4
    assert c_only["line"]["generated_only_covered_count"] is None
    assert c_only["line"]["added_count"] == 1
    changed = copy.deepcopy(before)
    changed["files"][SOURCES[0]]["executable_branches"] = {"1->99"}
    branch = compare(changed, after)
    assert branch["comparable"] and branch["line"]["added_count"] == 1
    assert not branch["branch"]["comparable"] and branch["branch"]["added_count"] is None
    empty = compare({"empty_baseline": True, "files": {}}, after, after)
    assert empty["line"]["baseline_covered_count"] == 0 and empty["line"]["added_count"] == 3
    assert empty["branch"]["added_count"] == 1


def test_mapped_report_paths_do_not_guess_between_modules():
    paths = ("svc/src/main/java/pkg/A.java", "core/src/main/java/pkg/B.java", "aux/src/main/java/pkg/B.java")
    assert coverage._canonicalize_cov_path("pkg/A.java", paths) == paths[0]
    assert coverage._canonicalize_cov_path("pkg/B.java", paths) is None
    assert coverage._canonicalize_cov_path("root/core/src/main/java/pkg/B.java", paths) == paths[1]
    assert coverage._canonicalize_cov_path(r"C:\build\src\calc.py", SOURCES) == SOURCES[0]
    assert coverage._canonicalize_cov_path("example.org/module/lib/calc.go", ["lib/calc.go"]) == "lib/calc.go"


def test_feedback_project_totals_only_count_known_project_sources(tmp_path):
    project, attempt = tmp_path / "source", tmp_path / "run"
    for path in (*SOURCES, "tests/test_calc.py", "tests/src/calc.py"):
        file = project / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text("x = 1\ny = 2\n", encoding="utf8")
    example(attempt, extra=True, improved=True)
    write_json(attempt / "execution_summary.json", {"stages":{}, "artifacts":["coverage.json"]})
    report = bridge.runner.feedback_evidence(attempt, project, [SOURCES[0]])
    assert {r["file"] for r in report["coverage_project_totals"]} == set(SOURCES)
    assert {r["file"] for r in report["coverage_totals"]} == {SOURCES[0]}
    assert report["coverage_project_meta"]["file_count"] == report["coverage_reports"][0]["file_count"] == 2
    assert report["coverage_reports"][0]["line_total"] == 4
    assert report["coverage_reports"][0]["branch_total"] == 2


def test_history_risk_detected_in_each_artifact_without_writing(client, space):
    base = record(space, "base", 1)
    def read():
        rsp = client.get("/api/runs/base", params={"runs_dir":str(space)})
        assert rsp.is_success
        return rsp.json()["feedback"].get("project_coverage_risk")
    assert not read()
    raw = write_json(base / "coverage_contribution.json",
                     {"scopes":{"project":{"files_in_scope":[SOURCES[0], NOISE[1]]}}})
    before = raw.read_bytes()
    assert read() == {"instrumentation":True, "tests":False}
    assert raw.read_bytes() == before
    write_json(raw, {"scopes":{"project":{"files_in_scope":list(SOURCES)}}})
    assert not read()
    path = write_json(base / "attempts/run-001-original/feedback.json",
                      {"coverage_project_totals":[{"file":f} for f in (*SOURCES, *NOISE)]})
    saved = path.read_bytes()
    assert read() == {"instrumentation":True, "tests":True}
    assert path.read_bytes() == saved
    write_json(path, {"coverage_project_totals":[{"file":"tests/test_calc.py"}]})
    assert read() == {"instrumentation":False, "tests":True}
    write_json(path, {"coverage_project_totals":True})
    write_json(raw, {"scopes":{"project":None}})
    assert not read()


def test_history_tip_is_specific_and_does_not_follow_selection(browser_page, space):
    path = write_json(space / "base" / "attempts/run-001-original/feedback.json",
                      {"coverage_project_totals":[{"file":NOISE[0]}, {"file":NOISE[2]}]})
    saved = path.read_bytes()
    def open_experiment(number):
        row = browser_page.locator("tr").filter(has=browser_page.get_by_label("选择实验 #" + number, exact=True))
        row.get_by_role("button", name="查看").click()
        expect(browser_page.get_by_test_id("report-summary")).to_contain_text("#" + number)
    open_experiment("001")
    tip = browser_page.get_by_test_id("project-coverage-risk")
    expect(tip).to_be_visible()
    expect(tip).to_contain_text("项目覆盖统计")
    expect(tip).to_contain_text("平台插件")
    expect(tip).to_contain_text("测试文件")
    expect(tip).not_to_contain_text("utt_subtest")
    browser_page.get_by_role("button", name="返回列表", exact=False).click()
    open_experiment("002")
    expect(tip).to_have_count(0)
    assert path.read_bytes() == saved
