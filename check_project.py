"""Offline checks for a trusted, unpacked release. Run with python -I -B check_project.py."""
import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
if not sys.flags.isolated or not sys.dont_write_bytecode:
    raise SystemExit("请运行 python -I -B check_project.py")
sys.path.insert(0, str(ROOT))
import start
from release_files import checked_file, frontend_files, guide_files

sys.path.insert(0, str(start.WEB))
sys.path.insert(0, str(start.TEMPLATE))


class Guide(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.resources = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if data.get("id"):
            self.ids.append(data["id"])
        if tag == "a":
            self.links.append(data["href"])
        if tag in {"script", "img", "link"}:
            self.resources.append(data["href" if tag == "link" else "src"])


class Workbench(unittest.TestCase):
    """Exercise the same modules and command runner as the website and notebook."""

    def test_distribution(self):
        """前端入口、异步页面、许可与说明书链接"""
        self.assertIn("frontend-dependencies.txt", {Path(f).name for f in frontend_files()})
        licenses = (start.DIST / "frontend-dependencies.txt").read_text(encoding="utf-8")
        for name in re.findall(r" \| ([a-z0-9-]+\.txt)$", licenses, re.MULTILINE):
            checked_file("third_party/" + name)
        guide = Guide()
        guide.feed((ROOT / "guide/index.html").read_text(encoding="utf-8"))
        guide.close()
        self.assertEqual(len(set(guide.ids)), len(guide.ids), "说明书有重复章节 ID")
        self.assertIn("#p1", guide.links)
        self.assertIn("#p2", guide.links)
        self.assertIn("#p3", guide.links)
        for link in guide.links:
            if link.startswith("#"):
                self.assertIn(link[1:], guide.ids)
            else:
                self.assertRegex(link, r"^\.\./#/[a-z0-9-]+$")
        resources = guide_files()
        for link in guide.resources:
            self.assertTrue(link.startswith("./"))
            self.assertIn("guide/" + link[2:], resources)

    def test_notebook(self):
        """Notebook 包含可编译的 Python 单元，分发文件不含运行记录"""
        path = start.TEMPLATE / "universal_project_test.ipynb"
        nb = json.loads(path.read_bytes())
        cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
        self.assertTrue(cells)
        for cell in cells:
            self.assertFalse(cell["outputs"])
            self.assertIsNone(cell["execution_count"])
            compile("".join(cell["source"]), path.name, "exec")

    def test_scan(self):
        """真实扫描随包的 Python 与 Java 源码，核对命令行深度和预算边界"""
        import project_runner as runner
        import run_experiment as cli
        from backend import runner_bridge
        from utt.errors import ConfigError, PromptBudgetError
        self.assertIs(runner, runner_bridge.runner)
        self.assertEqual(Path(runner.__file__).resolve(), start.TEMPLATE / "project_runner.py")
        for example, source, expected in (
            ("python", "src/capacity.py", "Python / pytest"),
            ("java", "src/main/java/lesson/Parcel.java", "Java / Maven / JUnit"),
        ):
            with self.subTest(example=example):
                path = start.TEMPLATE / "examples" / example
                self.assertIn(source, runner.inspect_project(path)["files"])
                self.assertEqual(runner.detect_build(path)[0], expected)
        state = dict(project_dir=start.TEMPLATE / "examples/python", scan_exclude=runner.SCAN_EXCLUDE,
                     model_mode="api", focus_files=["src/capacity.py"], context_files=None, context_depth=0,
                     requirements="检查剩余座位", requirements_mode="spec", framework="Python / pytest",
                     guidance="", test_dir=["tests"], max_prompt_chars=60000, max_tokens=100, context_window=101)
        with self.assertRaises(PromptBudgetError):
            cli._prepare_inventory(state.copy())
        for files in ([], None):
            with self.subTest(context_files=files), self.assertRaisesRegex(ConfigError, "深度"):
                cli._prepare_inventory(dict(state, context_files=files, context_depth=1))

    def test_python(self):
        """在临时副本执行 pytest、读取 JUnit 和 coverage，检查原件未变"""
        import project_runner as runner
        sample = start.TEMPLATE / "examples/python"
        names = ("pyproject.toml", "src/capacity.py")
        originals = {name: checked_file(name, sample).read_bytes() for name in names}
        with tempfile.TemporaryDirectory(prefix="utt-python-") as temp:
            root = Path(temp).resolve()
            project = root / "example"
            for name, data in originals.items():
                output = project / name
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(data)
            framework = runner.marker_framework(project)
            where, test = runner.build_spec(project, framework)
            self.assertEqual(where, "tests")
            (project / where).mkdir()
            (project / where / "test_remaining.py").write_text(PYTHON_CASES, encoding="utf-8")
            settings = {"focus_files": ["src/capacity.py"], "timeout_seconds": 90,
                        "report_patterns": runner.DEFAULT_REPORTS}
            coverage, _ = runner.default_quality_commands(framework, test, project, settings["focus_files"])
            for stage, command in (("test", test), ("coverage", coverage)):
                result, files = runner.run_stage_in_project(
                    project, root / stage, runner.expand_command(command, settings), settings)
                self.assertEqual(result["exit_code"], 0, f"{stage} 阶段失败，请检查 pytest、coverage 与文件权限")
                reports = runner.report_metrics(root, [f"{stage}/{f}" for f in files])
                if stage == "test":
                    counts = runner.test_count_summary(runner.unique_test_counts(reports))
                    self.assertIsNotNone(counts)
                    self.assertEqual((counts["passed"], counts["total"]), (5, 5))
                else:
                    parsed = runner._coverage_from_metrics(reports)
                    self.assertGreater(parsed["line_total"], 0)
                    self.assertEqual(parsed["line_covered"], parsed["line_total"])
            # Keep the same coverage data. A second run could cover different lines.
            result, files = runner.run_stage_in_project(
                project, root / "lcov", [sys.executable, "-m", "coverage", "lcov", "-o", "lcov.info"], settings)
            self.assertEqual(result["exit_code"], 0, "coverage 无法导出 LCOV")
            exported = runner.report_metrics(root, [f"lcov/{f}" for f in files])
            lcov = runner._coverage_from_metrics(exported)
            for key in ("line_total", "line_covered", "branch_total", "branch_covered"):
                self.assertEqual(lcov.get(key), parsed.get(key), key)
            for name, data in originals.items():
                self.assertEqual((sample / name).read_bytes(), data)

    def test_portable_space(self):
        """复制实验空间后只引用副本中的基线和账本，避免回写原目录"""
        import project_runner as runner
        from backend import config
        with tempfile.TemporaryDirectory(prefix="utt-copy-") as temp:
            root = Path(temp).resolve()
            space = root / "space-public"
            config._create_store(space, "迁移自检")
            example = start.TEMPLATE / "examples/python"
            settings = {"focus_files": ["src/capacity.py"]}
            base, _ = runner.begin_experiment(example, space, settings, name="base")
            first = runner.attempt_folder_name(base, "original")
            rev, _ = runner.begin_experiment(example, space, settings, role="revision", name="rev")
            # A directory alone cannot identify a finished execution. Completing it later
            # must not change a reference saved while its summary was still absent.
            runner.save_baseline(rev, runner.baseline_pointer(first))
            self.assertIsNone(runner.resolve_baseline(rev))
            runner.save_json(first / "execution_summary.json", {"status": "finished", "attempt": first.name})
            self.assertIsNone(runner.resolve_baseline(rev))
            runner.save_baseline(rev, runner.baseline_pointer(first))
            self.assertEqual(runner.resolve_baseline(rev), first)
            copied = root / "copy" / space.name
            shutil.copytree(space, copied)
            moved = copied / rev.name
            self.assertEqual(runner.experiment_runs_root(moved), copied)
            self.assertEqual(runner.resolve_baseline(moved), copied / first.relative_to(space))
            self.assertEqual(runner.ledger_path(runner.attempt_folder_name(moved, "original")),
                             copied / "runs.jsonl")
            original = (rev / "run.json").read_bytes()
            runner.update_experiment_status(moved, "created")
            self.assertEqual(Path(runner.read_json(moved / "run.json")["runs_root"]), copied)
            self.assertEqual((rev / "run.json").read_bytes(), original)
            # Move the copied baseline away. The original must remain inaccessible.
            (copied / base.name).rename(copied / "archived")
            self.assertIsNone(runner.resolve_baseline(moved))
            # A new experiment with the same name is a different generation.
            other, _ = runner.begin_experiment(example, copied, settings, name=base.name)
            self.assertNotEqual(runner.read_json(base / "run.json")["generation_id"],
                                runner.read_json(other / "run.json")["generation_id"])
            self.assertIsNone(runner.resolve_baseline(moved))

    def test_generation_parameters(self):
        """实践 2 只合并生成参数，保留父实验与请求目的地"""
        from utt.practice import revision_generation
        from utt.errors import ConfigError
        parent = {"model": "original", "stream": True, "max_prompt_chars": 60_000}
        controls = dict(max_tokens=4096, max_prompt_chars=150_000, temperature=0,
                        stream=False, context_window=32768)
        changed = revision_generation(parent, dict(controls, model="different", endpoint="changed"))
        self.assertEqual(changed, {**parent, **controls})
        self.assertEqual(parent["max_prompt_chars"], 60_000)
        self.assertTrue(parent["stream"])
        for key, value in (("stream", 1), ("max_prompt_chars", -1), ("temperature", float("nan")),
                           ("context_window", True), ("max_tokens", 1.5)):
            with self.subTest(field=key), self.assertRaises(ConfigError):
                revision_generation(parent, {key: value})

    def test_time_zone(self):
        """历史时间没有明确时区时，不能用于自动核实开机"""
        from backend.portal import instant
        self.assertEqual(instant("2026-01-01T08:00:00+08:00"), instant("2026-01-01T00:00:00Z"))
        with self.assertRaises(ValueError):
            instant("2026-01-01T08:00:00")


PYTHON_CASES = """import pytest
from capacity import remaining


@pytest.mark.parametrize("size,taken,free", [(5, 2, 3), (3, 3, 0), (1, 2, 0)])
def test_remaining(size, taken, free):
    assert remaining(size, taken) == free


@pytest.mark.parametrize("size,taken", [(-1, 0), (0, -1)])
def test_negative(size, taken):
    with pytest.raises(ValueError):
        remaining(size, taken)
"""


class Website(unittest.TestCase):
    """Run against a temporary desktop, never the user's installed service."""

    def test_website(self):
        """用独立 Chromium 核对扫描、切页、预览、云端模型字段和源文件"""
        import socket
        import threading
        import time
        import uvicorn
        from backend.app import app
        from playwright.sync_api import Error as BrowserError, sync_playwright

        with sync_playwright() as pw, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            site = f"http://127.0.0.1:{port}"
            server = uvicorn.Server(uvicorn.Config(
                app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False, log_level="error"))
            def serve():
                if sys.platform == "win32":
                    # Only this temporary HTTP thread uses a selector. Abrupt Chromium
                    # disconnects can leave the Windows proactor waiting in wait_closed().
                    import asyncio
                    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as loop:
                        loop.run(server.serve(sockets=[sock]))
                else:
                    server.run(sockets=[sock])

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            try:
                until = time.monotonic() + 15
                while worker.is_alive() and not server.started and time.monotonic() < until:
                    time.sleep(.05)
                self.assertTrue(server.started, "临时工作台未启动")
                try:
                    browser = pw.chromium.launch(args=[
                        "--disable-gpu", "--disable-webgl", "--disable-webgpu", "--disable-background-networking",
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                        "--proxy-server=http://127.0.0.1:1", "--proxy-bypass-list=127.0.0.1",
                    ])
                except BrowserError as exc:
                    if "executable doesn't exist" not in str(exc).lower():
                        raise
                    raise self.failureException(
                        "缺少与当前 Playwright 匹配的浏览器。请在工作台虚拟环境运行 python -m playwright install chromium"
                    ) from None
                try:
                    context = browser.new_context(service_workers="block", locale="zh-CN")
                    try:
                        self.check_page(context.new_page(), site)
                    finally:
                        context.close()
                finally:
                    browser.close()
            finally:
                server.should_exit = True
                worker.join(15)
                self.assertFalse(worker.is_alive(), "临时工作台未退出")

    def check_page(self, page, site):
        from playwright.sync_api import expect

        project = start.TEMPLATE / "examples/python"
        source = project / "src/capacity.py"
        original = source.read_bytes()
        blocked, errors = [], []
        allowed = {"/api/projects/workspace", "/api/projects/scan", "/api/v35/projects/analyze",
                   "/api/v35/projects/targets", "/api/prompt/preview"}

        def local_only(route):
            req = route.request
            path = req.url.removeprefix(site).split("?")[0]
            if req.method == "POST" and path == "/api/projects/context-depth":
                query = req.post_data_json
                if (query.get("project_dir") == str(project)
                        and query.get("focus_files") in ([], ["src/capacity.py"])
                        and not query.get("target_selection")
                        and set(query) <= {"project_dir", "focus_files", "target_selection", "model_mode", "aup_batch_mode"}):
                    return route.continue_()
            # Switching a scanned project to an AUP profile also counts the
            # selected files locally. Restrict this check to the bundled sample.
            if req.method == "POST" and path == "/api/projects/resolve-requests":
                query = req.post_data_json
                if (query.get("project_dir") == str(project)
                        and query.get("focus_files") == ["src/capacity.py"]
                        and not query.get("target_selection")
                        and set(query) <= {"project_dir", "focus_files", "target_selection", "aup_batch_mode"}):
                    return route.continue_()
            if req.url.startswith(site + "/") and (
                    req.method == "GET" or (req.method == "POST" and path in allowed)):
                return route.continue_()
            blocked.append(req.method + " " + (path if path in allowed else "未授权请求"))
            return route.abort()

        def button(name):
            return page.get_by_role("button", name=name, exact=True)

        page.set_default_timeout(30000)
        page.context.route("**/*", local_only)
        page.on("pageerror", lambda event: errors.append(event.name))
        page.goto(site + "/", wait_until="domcontentloaded")
        expect(page.locator("main.view-overview")).to_be_visible(timeout=30000)
        button("创建实验空间").click()
        page.locator("#space-name").fill("入门检查")
        button("创建并切换").click()
        page.locator("#new-project-dir").fill(str(project))
        self.assertEqual(Path(page.locator("#workspace").input_value()).name, "入门检查")
        expect(page.locator("#workspace option:checked")).to_contain_text("入门检查")
        button("扫描项目").click()
        target = page.locator('input[value="src/capacity.py"]')
        target.check()
        mode = page.locator('select:has(option[value="exploratory"])').first
        mode.select_option("exploratory")
        expect(page.locator(".step-chip").nth(2)).to_have_class(re.compile("done"))
        for destination in ("环境监测", "实践 1"):
            page.locator("nav button").filter(has_text=destination).first.click()
            if destination == "环境监测":
                expect(page.locator(".language-note")).to_contain_text("pytest", timeout=30000)
        expect(target).to_be_checked()
        expect(mode).to_have_value("exploratory")
        expect(page.get_by_test_id("depth-profile")).to_contain_text("当前最多 0 层")
        expect(page.get_by_label("上下文深度", exact=True)).to_have_value("0")
        with page.expect_response(site + "/api/prompt/preview") as response:
            button("生成提示词预览").click()
        self.assertTrue(response.value.ok)
        preview = response.value.json()
        self.assertEqual(preview["focus_files"], ["src/capacity.py"])
        self.assertEqual(preview["framework"], "Python / pytest")
        self.assertEqual(preview["prompt_sha256"], hashlib.sha256(preview["prompt"].encode()).hexdigest())
        page.locator("nav button").filter(has_text="模型管理").first.click()
        page.locator(".v4-tile").filter(has_text="AUP 云端").click()
        expect(page.locator("#cloudRepo")).to_have_count(0)
        button("新建模型").click()
        expect(page.locator("#mp-mode")).to_have_value("aup")
        repo = page.locator("#mp-model")
        save = button("保存为浏览器档案")
        repo.fill("SmolLM2-135M-Instruct")
        expect(repo).to_have_attribute("aria-invalid", "true")
        expect(page.locator("#mp-aup-id-hint")).to_contain_text("组织名")
        expect(save).to_be_disabled()
        repo.fill("Qwen/Qwen2.5-Coder-7B-Instruct")
        page.locator("#mp-aup-ref").fill("c03e6d358207e414f1eca0bb1891e29f1db0e242")
        expect(page.locator("#mp-context")).to_have_attribute("max","32768")
        meter=page.get_by_test_id("token-budget-meter")
        expect(meter).to_contain_text("30,720")
        page.locator("#mp-max-tokens").fill("16385")
        expect(save).to_be_disabled()
        page.locator("#mp-max-tokens").fill("16384")
        expect(meter).to_contain_text("50%")
        page.locator("#mp-aup-retain").uncheck()
        expect(save).to_be_enabled()
        save.click()
        expect(page.locator(".model-editor")).not_to_be_visible()
        cards=page.get_by_test_id("aup-profiles")
        expect(cards).to_contain_text("Qwen/Qwen2.5-Coder-7B-Instruct")
        expect(cards).to_contain_text("不另存副本")
        page.locator("nav button").filter(has_text="实践 1").first.click()
        expect(target).to_be_checked()
        expect(mode).to_have_value("exploratory")
        # Starting another experiment must never create a space or submit a run.
        workspace = page.locator("#workspace")
        original_space = workspace.input_value()
        model = page.get_by_label("选择已保存模型", exact=True)
        model.select_option(value=model.locator("option").filter(has_text="AUP ·").first.get_attribute("value"))
        profile = model.input_value()
        expect(page.get_by_test_id("aup-generation")).to_contain_text("16384 Token")
        requirements = page.get_by_placeholder("描述被测行为、边界与预期结果…")
        requirements.fill("检查边界值")
        new_run = page.locator(".practice-heading").get_by_role("button", name="＋ 新建实验", exact=True)
        expect(new_run).to_be_visible()
        expect(page.locator(".space-controls").first).to_contain_text("新建空间")
        page.once("dialog", lambda dialog: dialog.dismiss())
        new_run.click()
        expect(requirements).to_have_value("检查边界值")
        expect(target).to_be_checked()
        expect(mode).to_have_value("exploratory")
        page.once("dialog", lambda dialog: dialog.accept())
        new_run.press("Enter")
        expect(requirements).to_have_value("")
        expect(mode).to_have_value("spec")
        expect(target).not_to_be_checked()
        expect(workspace).to_have_value(original_space)
        expect(workspace.locator("option")).to_have_count(1)
        expect(page.locator("#new-project-dir")).to_have_value(str(project))
        expect(button("重新扫描")).to_be_visible()
        expect(model).to_have_value(profile)
        expect(page.get_by_test_id("aup-generation")).to_contain_text("16384 Token")
        expect(page.locator(".code-viewer")).to_have_count(0)
        requirements.fill("第二份草稿")
        page.locator("nav button").filter(has_text="实验与报告").first.click()
        page.once("dialog", lambda dialog: dialog.accept())
        button("＋ 新建实验").click()
        expect(requirements).to_have_value("")
        expect(page.locator("#new-project-dir")).to_have_value(str(project))
        expect(button("重新扫描")).to_be_visible()
        expect(model).to_have_value(profile)
        # A removed profile must not silently select a different AUP target on reset.
        editor = page.context.new_page()
        editor.goto(site + "/guide/")
        editor.evaluate("localStorage.removeItem('utt4.aupProfiles')")
        editor.close()
        unavailable = page.get_by_test_id("aup-profile-block")
        expect(unavailable).to_contain_text("已移除")
        page.once("dialog", lambda dialog: dialog.accept())
        new_run.click()
        expect(unavailable).to_contain_text("已移除")
        expect(page.get_by_test_id("submit-btn")).to_be_disabled()
        self.assertEqual(original, source.read_bytes())
        self.assertFalse(blocked)
        self.assertFalse(errors)


def main():
    parser = argparse.ArgumentParser(description="检查本地安装和随包项目，不调用模型或云资源。")
    parser.add_argument("--browser", action="store_true", help="加测本地网页，需已安装 Playwright Chromium")
    args = parser.parse_args()
    start.verify_files()
    start.configure(start.arguments([]))
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    with tempfile.TemporaryDirectory(prefix="utt-check-") as folder:
        start.load(Path(folder).resolve())
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Workbench)
        if args.browser:
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(Website))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
