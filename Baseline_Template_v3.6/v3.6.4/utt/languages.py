"""多语言与工具能力矩阵（检测 + 安装状态 + 验证状态）。

UI 与后端统一从这里获取语言、构建工具、覆盖率/变异工具名称，避免把所有变异指标都写成 PIT。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

LANGUAGE_MATRIX = (
    {
        "id": "java", "name": "Java", "suffixes": [".java"],
        "build_tools": ["Maven", "Gradle"], "test_frameworks": ["JUnit", "TestNG"],
        "coverage_tools": ["JaCoCo"], "mutation_tools": ["PIT"],
        "default_build": "Maven", "verified": "integration",
        "notes": "已在 JUnit 项目验证 Maven 测试、Surefire 计数、JaCoCo 行覆盖和 PIT 变异报告。Gradle 可使用项目自带的 Wrapper。变异测试依赖插件和测试框架配置。",
        "tools": {"java": ["java"], "mvn": ["mvn"], "gradle": ["gradle"]},
    },
    {
        "id": "python", "name": "Python", "suffixes": [".py"],
        "build_tools": ["pip / pyproject"], "test_frameworks": ["pytest", "unittest"],
        "coverage_tools": ["coverage.py"], "mutation_tools": ["mutmut"],
        "default_build": "pytest", "verified": "integration",
        "notes": "已在开源项目验证 pytest、coverage.py、mutmut 和三项实践。mutmut 需单独安装，标为可疑的结果不计入有效杀死率。",
        "tools": {"python": ["python"], "pytest": ["pytest"], "coverage": ["coverage"], "mutmut": ["mutmut"]},
    },
    {
        "id": "javascript", "name": "JavaScript / TypeScript", "suffixes": [".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"],
        "build_tools": ["npm"], "test_frameworks": ["Jest", "Vitest", "Mocha", "node:test"],
        "coverage_tools": ["istanbul / LCOV"], "mutation_tools": ["Stryker"],
        "default_build": "npm", "verified": "limited",
        "notes": "已在 Node 22 验证原生测试、Vitest、LCOV 和 StrykerJS。Vitest 的覆盖组件应匹配框架版本。项目自带 Stryker 配置时请启用 JSON 报告。",
        "tools": {"node": ["node"], "npm": ["npm"], "npx": ["npx"]},
    },
    {
        "id": "go", "name": "Go", "suffixes": [".go"],
        "build_tools": ["go modules"], "test_frameworks": ["go test"],
        "coverage_tools": ["Go cover"], "mutation_tools": ["Gremlins", "go-mutesting"],
        "default_build": "go test", "verified": "limited",
        "notes": "已验证 go test、Go 语句覆盖和 Gremlins 变异报告。变异体超时会标为部分结果。有效杀死率只计入杀死和存活的变异体。",
        "tools": {"go": ["go"], "gremlins": ["gremlins"]},
    },
    {
        "id": "rust", "name": "Rust", "suffixes": [".rs"],
        "build_tools": ["Cargo"], "test_frameworks": ["cargo test"],
        "coverage_tools": ["LCOV（外部工具）"], "mutation_tools": ["cargo-mutants"],
        "default_build": "Cargo", "verified": "limited",
        "notes": "已验证 cargo test 的单元测试、文档测试和 cargo-mutants 变异报告。覆盖率需额外配置 cargo-llvm-cov 或 tarpaulin。",
        "tools": {"cargo": ["cargo"], "cargo-mutants": ["cargo-mutants"]},
    },
    {
        "id": "csharp", "name": "C# / .NET", "suffixes": [".cs"],
        "build_tools": [".NET SDK"], "test_frameworks": ["xUnit", "NUnit", "MSTest"],
        "coverage_tools": ["Cobertura", "TRX"], "mutation_tools": ["Stryker.NET"],
        "default_build": ".NET", "verified": "limited",
        "notes": "已验证 xUnit 多项目测试、Coverlet 的行和分支覆盖、Stryker.NET 变异报告。测试项目需提供覆盖率收集器。Stryker.NET 需单独配置。",
        "tools": {"dotnet": ["dotnet"]},
    },
)

MUTATION_TOOL_BY_FRAMEWORK = {
    "Java / Maven / JUnit": "PIT",
    "JVM / Gradle": "PIT",
    "Python / pytest": "mutmut",
    "JavaScript / TypeScript": "Stryker",
    "Go": "Gremlins",
    "Rust": "cargo-mutants",
    "C# / .NET": "Stryker.NET",
}

COVERAGE_TOOL_BY_FRAMEWORK = {
    "Java / Maven / JUnit": "JaCoCo",
    "JVM / Gradle": "JaCoCo",
    "Python / pytest": "coverage.py",
    "JavaScript / TypeScript": "istanbul / LCOV",
    "Go": "Go cover",
    "Rust": "LCOV",
    "C# / .NET": "Cobertura / TRX",
}

# 已知变异报告类型（来自 report_metrics）
MUTATION_REPORT_TYPES = ("PIT", "mutmut", "Stryker", "Gremlins", "cargo-mutants", "Stryker.NET", "Go-mutesting")


# Match the default command names used by build_spec and default_quality_commands.
# Never run project wrappers, import project modules or read user projects during discovery.
_WINDOWS = sys.platform == "win32"
_NATIVE = {
    "java": ("java", "-version"),
    "mvn": ("mvn.cmd" if _WINDOWS else "mvn", "-v"),
    "gradle": ("gradle.bat" if _WINDOWS else "gradle", "--version"),
    "node": ("node", "-v"),
    "npm": ("npm.cmd" if _WINDOWS else "npm", "-v"),
    "npx": ("npx.cmd" if _WINDOWS else "npx", "--version"),
    "go": ("go", "version"),
    "gremlins": ("gremlins", "--version"),
    "cargo": ("cargo", "--version"),
    "cargo-mutants": ("cargo", "mutants", "--version"),
    "dotnet": ("dotnet", "--version"),
}
_PYTHON = ("python", "pytest", "coverage", "mutmut")
# Like the runner's {python} command, launch this interpreter without the
# desktop host's -I. No user packages are added to the desktop's sys.path.
_PYTHON_CHECK = """
import importlib.metadata as md
import importlib.util
import json, sys
out = {'python': ['ready', sys.version.split()[0]]}
for name in ('pytest', 'coverage', 'mutmut'):
    try:
        if importlib.util.find_spec(name) is None:
            out[name] = ['missing', '']
            continue
        if name == 'mutmut':
            from mutmut.__main__ import cli as entry
        elif name == 'pytest':
            from pytest import console_main as entry
        else:
            from coverage.cmdline import main as entry
        if not callable(entry):
            raise ImportError()
        try:
            version = md.version(name)
        except md.PackageNotFoundError:
            version = ''
        out[name] = ['ready', version]
    except (Exception, SystemExit):
        out[name] = ['broken', '']
print('UTT_TOOLS=' + json.dumps(out, ensure_ascii=True))
"""
_CACHE_LOCK = threading.Lock()
_CACHE = None
_CACHE_TTL = 30


def _probe_env():
    from .sanitize import clean_subprocess_env
    env = clean_subprocess_env()
    # Version probes are local only, including when a tool manages SDKs.
    env.update(PIP_NO_INDEX="1", NPM_CONFIG_OFFLINE="true", CARGO_NET_OFFLINE="true",
               GOPROXY="off", GOTELEMETRY="off", GOTOOLCHAIN="local",
               DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1",
               RUSTUP_AUTO_INSTALL="0", PYTHONDONTWRITEBYTECODE="1")
    return env


def _execute(argv, directory, env):
    return subprocess.run(argv, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=15)


def _python_tools(directory, env):
    try:
        # mutmut loads its configuration on CLI import, even for --version.
        (directory / "src").mkdir()
        (directory / "setup.cfg").write_text("[mutmut]\nsource_paths = src\n", encoding="ascii")
        result = _execute([sys.executable, "-c", _PYTHON_CHECK], directory, env)
        if result.returncode == 0:
            line = next(x for x in reversed(result.stdout.splitlines()) if x.startswith("UTT_TOOLS="))
            data = json.loads(line[len("UTT_TOOLS="):])
            return {k: (data[k][0], str(data[k][1])[:100]) for k in _PYTHON}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration, IndexError):
        pass
    return {k: ("unknown", "") for k in _PYTHON}


def _native_tool(name, directory, env):
    command, *args = _NATIVE[name]
    executable = shutil.which(command, path=env.get("PATH", os.defpath))
    if not executable:
        return "missing", ""
    if name in ("java", "gradle", "mvn"):
        options = env.get("JAVA_TOOL_OPTIONS", "").strip()
        if "-Duser.language=" not in options:
            env = dict(env, JAVA_TOOL_OPTIONS=(options+" -Duser.language=en -Duser.country=US").strip())
    if name == "dotnet":
        env = dict(env, DOTNET_CLI_UI_LANGUAGE=env.get("DOTNET_CLI_UI_LANGUAGE","en"))
    try:
        result = _execute([executable, *args], directory, env)
    except (PermissionError, subprocess.TimeoutExpired):
        return "unknown", ""
    except (OSError, subprocess.SubprocessError):
        return "broken", ""
    if result.returncode:
        if name == "cargo-mutants" and "no such command" in result.stderr.lower():
            return "missing", ""
        return "broken", ""
    lines = (result.stdout + "\n" + result.stderr).splitlines()
    # Do not publish JVM injected options, filesystem paths or arbitrary diagnostics.
    pattern = r"(?<!\d)\d+(?:\.\d+)+(?:[-+][a-zA-Z0-9_.-]+)?"
    for line in lines:
        if "options" in line.lower() or "picked up" in line.lower():
            continue
        if name == "gremlins" and "version dev" in line.lower():
            return "ready", "dev"
        match = re.search(pattern, line)
        if match:
            return "ready", match.group()[:80]
    return "ready", ""


def _collect_tools(env):
    with tempfile.TemporaryDirectory(prefix="utt-tools-") as scratch:
        base = Path(scratch)
        py_dir = base / "python"
        py_dir.mkdir()
        with ThreadPoolExecutor(max_workers=5) as pool:
            python = pool.submit(_python_tools, py_dir, env)
            native = {name: pool.submit(_native_tool, name, base, env) for name in _NATIVE}
            found = python.result()
            found.update({name: task.result() for name, task in native.items()})
    return {"available": {k: state == "ready" for k, (state, _) in found.items()},
            "versions": {k: v for k, (state, v) in found.items() if state == "ready" and v},
            "status": {k: state for k, (state, _) in found.items()}}


def command_available(command):
    """Use identical version checks for known built-in quality commands."""
    for name, args in _NATIVE.items():
        if tuple(command) == args or (name == "npx" and tuple(command) == args[:1]):
            return tool_snapshot()["available"][name]
    return None


def tool_snapshot(*, refresh=False):
    """Single atomic snapshot shared by health, project scanning and preflight."""
    global _CACHE
    env = _probe_env()
    identity = (sys.executable, hash(tuple(sorted(env.items()))))
    started = time.monotonic()
    with _CACHE_LOCK:
        if (_CACHE is None or _CACHE[0] != identity or
                started - _CACHE[1] >= _CACHE_TTL or (refresh and _CACHE[1] < started)):
            data = _collect_tools(env)
            _CACHE = identity, time.monotonic(), data
        return {key: dict(values) for key, values in _CACHE[2].items()}


def tool_availability() -> dict:
    return tool_snapshot()["available"]


def tool_versions(available: dict | None = None) -> dict:
    versions = tool_snapshot()["versions"]
    return {k: v for k, v in versions.items() if available is None or available.get(k)}


def _read_text(path: Path, limit: int = 500_000) -> str:
    try:
        if not _regular_source(path):
            return ""
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            return stream.read(limit)
    except (OSError, ValueError):
        return ""


def _regular_source(path):
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 1024
    except OSError:
        return False


def _directory(path):
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 1024
    except OSError:
        return False


def _source_paths(project, skip_parts, suffixes):
    """Visit tests as well as sources, pruning generated trees before descent."""
    for root, dirs, files in os.walk(project, followlinks=False):
        folder = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in skip_parts and _directory(folder / d))
        for name in sorted(files):
            path = folder / name
            if path.suffix.lower() in suffixes and _regular_source(path):
                yield path


def _dependencies(text):
    try:
        package = json.loads(text)
    except (ValueError, RecursionError):
        return set()
    if not isinstance(package, dict):
        return set()
    return {key for field in ("dependencies", "devDependencies")
            if isinstance(package.get(field), dict) for key in package[field]}


def _mutation_setup(lang, installed, project, framework, packages):
    """Runtime availability, package declarations and working plugins are separate signals."""
    if lang == "java":
        if "Gradle" in framework:
            return None, "需自行配置 Gradle 变异任务"
        return None, "PIT 插件待执行时核验"
    if lang == "javascript":
        if "@stryker-mutator/core" not in packages:
            return None, "未声明 Stryker 依赖"
        return None, "已声明 Stryker，待核验" if installed.get("npx") else "已声明 Stryker，缺少 npx"
    if lang == "csharp":
        if shutil.which("dotnet-stryker"):
            return None, "找到 Stryker.NET 入口，待核验"
        for location in (project, project / ".config"):
            if _directory(location) and '"dotnet-stryker"' in _read_text(location / "dotnet-tools.json"):
                return None, "已声明 Stryker.NET，待核验"
        return None, "未确认 Stryker.NET"
    for key, label in (("python", "mutmut"), ("go", "Gremlins"), ("rust", "cargo-mutants")):
        if lang == key and installed.get(label.lower()):
            return label, label
    return None, "未检测到工具"


def detect_project_languages(project_dir, *, framework: str = "", inventory: dict | None = None) -> dict:
    """扫描项目语言、构建工具、测试框架及本地工具能力。只读、不执行项目脚本。"""
    project = Path(project_dir)
    counts: dict[str, int] = {}
    subtype_counts = {"javascript": 0, "typescript": 0}
    skip_parts = {
        ".git", "node_modules", "target", "build", "dist", "bin", "obj", "__pycache__", ".venv", "venv",
        "coverage", "htmlcov", ".nyc_output", ".pitest", "mutants", "TestResults",
        ".tox", ".nox", ".gradle", ".pytest_cache", ".mypy_cache", ".next", ".nuxt",
    }
    suffix_to_id = {suffix: item["id"] for item in LANGUAGE_MATRIX for suffix in item["suffixes"]}
    node_test_evidence = False
    if project.is_dir():
        for path in _source_paths(project, skip_parts, suffix_to_id):
            suffix = path.suffix.lower()
            if path.name.casefold().endswith(".d.ts"):
                # Published JS packages often ship typings alongside JS, not
                # TypeScript implementation files requiring a TS test runner.
                continue
            lang = suffix_to_id.get(suffix)
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
            if suffix in {".ts", ".tsx"}:
                subtype_counts["typescript"] += 1
            elif suffix in {".js", ".jsx", ".mjs", ".cjs"}:
                subtype_counts["javascript"] += 1
            if not node_test_evidence and suffix in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
                text = _read_text(path, limit=40_000)
                if re.search(r"""(?:from\s+['"]node:test['"]|require\(\s*['"]node:test['"]\s*\))""", text):
                    node_test_evidence = True
    detected_languages = sorted(counts.items(), key=lambda item: -item[1])

    markers = {
        "Maven": project.joinpath("pom.xml").is_file(),
        "Gradle": project.joinpath("build.gradle").is_file() or project.joinpath("build.gradle.kts").is_file(),
        "pytest": (project.joinpath("pytest.ini").is_file() or project.joinpath("pyproject.toml").is_file()
                   or project.joinpath("setup.cfg").is_file() or project.joinpath("requirements.txt").is_file()) and counts.get("python", 0) > 0,
        "npm": project.joinpath("package.json").is_file(),
        "Go modules": project.joinpath("go.mod").is_file(),
        "Cargo": project.joinpath("Cargo.toml").is_file(),
        ".NET SDK": framework == "C# / .NET" or any(any(project.glob(pat)) for pat in ("*.csproj", "*.sln", "*.slnx")),
    }
    package_json = _read_text(project / "package.json")
    js_packages = _dependencies(package_json)
    js_frameworks = []
    if markers["npm"]:
        lowered = package_json.lower()
        for name, label in (("jest", "Jest"), ("vitest", "Vitest"), ("mocha", "Mocha"), ("stryker", "Stryker")):
            if f'"{name}' in lowered or f"/{name}" in lowered:
                js_frameworks.append(label)
        if "node --test" in lowered or "node:test" in lowered or node_test_evidence:
            js_frameworks.append("Node.js test runner")
    build_tools = [name for name, hit in markers.items() if hit]
    snapshot = tool_snapshot()
    installed = snapshot["available"]
    capabilities = []
    missing_tools: list[str] = []
    pending_tools: list[str] = []
    wrappers = {"mvn": "mvnw.cmd" if _WINDOWS else "mvnw",
                "gradle": "gradlew.bat" if _WINDOWS else "gradlew"}
    for lang in LANGUAGE_MATRIX:
        count = counts.get(lang["id"], 0)
        relevant = bool(count) or (framework and _framework_matches_language(framework, lang["id"]))
        if not relevant:
            continue
        tool_status = {}
        project_wrappers = {}
        for tool in lang["tools"]:
            if tool in wrappers:
                if (tool == "gradle" and "Maven" in framework) or (tool == "mvn" and "Gradle" in framework):
                    continue
                wrapper = project / wrappers[tool]
                if wrapper.is_file():
                    # Record the exact launcher chosen by build_spec, never execute a wrapper during scan.
                    project_wrappers[tool] = wrapper.name
                    continue
            ok = bool(installed.get(tool))
            tool_status[tool] = ok
            if not ok:
                target = missing_tools if snapshot["status"][tool] == "missing" else pending_tools
                target.append(tool)
        local_mutation, mutation_setup = _mutation_setup(lang["id"], installed, project, framework, js_packages)
        capabilities.append({
            "id": lang["id"], "name": lang["name"], "files": count,
            "build_tools": lang["build_tools"], "test_frameworks": lang["test_frameworks"],
            "coverage_tools": lang["coverage_tools"], "mutation_tools": lang["mutation_tools"],
            "test_frameworks_detected": js_frameworks if lang["id"] == "javascript" else lang["test_frameworks"],
            "subtypes": dict(subtype_counts) if lang["id"] == "javascript" else {},
            "tools": tool_status, "project_wrappers": project_wrappers,
            "missing_tools": [k for k in tool_status if k in missing_tools],
            "unverified_tools": [k for k in tool_status if k in pending_tools],
            "local_mutation_tool": local_mutation,
            "mutation_setup": mutation_setup,
            "verified": lang["verified"], "notes": lang["notes"],
        })
    primary = detected_languages[0][0] if detected_languages else ""
    primary_label = next((row["name"] for row in LANGUAGE_MATRIX if row["id"] == primary), "")
    if primary == "javascript":
        if not subtype_counts["javascript"]:
            primary_label = "TypeScript"
        elif not subtype_counts["typescript"]:
            primary_label = "JavaScript"
    return {
        "project": str(project),
        "primary_language": primary,
        "primary_label": primary_label,
        "language_counts": dict(detected_languages),
        "languages": [{"id": lang_id, "count": count,
                       "name": next(item["name"] for item in LANGUAGE_MATRIX if item["id"] == lang_id)}
                      for lang_id, count in detected_languages],
        "build_tools": build_tools,
        "framework": framework,
        "subtypes": subtype_counts,
        "capabilities": capabilities,
        "missing_tools": sorted(set(missing_tools)),
        "unverified_tools": sorted(set(pending_tools)),
        "tools_installed": installed,
        "tool_versions": snapshot["versions"],
        "tool_status": snapshot["status"],
        "mutation_tool_hint": MUTATION_TOOL_BY_FRAMEWORK.get(framework, ""),
        "coverage_tool_hint": COVERAGE_TOOL_BY_FRAMEWORK.get(framework, ""),
    }


def _framework_matches_language(framework: str, lang_id: str) -> bool:
    text = str(framework or "").lower()
    mapping = {
        "java": ("java", "maven", "gradle", "jvm"),
        "python": ("python", "pytest"),
        "javascript": ("javascript", "typescript", "jest", "vitest", "npm"),
        "go": ("go",),
        "rust": ("rust", "cargo"),
        "csharp": ("c#", ".net", "dotnet", "csharp"),
    }
    # Match whole framework names. JavaScript is not Java and Cargo is not Go.
    return any(re.search(r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])", text)
               for token in mapping.get(lang_id, ()))


def capability_matrix(installed=None):
    """完整能力矩阵（用于 /api/env 与文档）。"""
    if installed is None:
        installed = tool_availability()
    rows = []
    for lang in LANGUAGE_MATRIX:
        rows.append({
            "id": lang["id"], "name": lang["name"], "build_tools": lang["build_tools"],
            "test_frameworks": lang["test_frameworks"], "coverage_tools": lang["coverage_tools"],
            "mutation_tools": lang["mutation_tools"], "verified": lang["verified"], "notes": lang["notes"],
        })
    return {"languages": rows, "tools_installed": installed, "mutation_tool_by_framework": MUTATION_TOOL_BY_FRAMEWORK}
