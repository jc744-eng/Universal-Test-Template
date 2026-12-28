"""Web v3.2 后端测试夹具：临时 DATA_DIR + 本地 mock 模型服务，绝不访问外部 API。"""
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
TEMPLATE = WORKSPACE.parent / "Baseline_Template_v3.6" / "v3.6.4"
FIXTURES = TEMPLATE / "tests" / "fixtures"

# Collection imports backend.config and jobs before any fixture can run.
# Reject unguarded invocations before creating or reading any application paths.
import pytest

if (getattr(sys, "_utt_offline_guard_installed", False) is not True or
        getattr(sys, "_utt_offline_ready", False) is not True):
    raise pytest.UsageError(
        "Offline test isolation required. Run the paired template scripts/run_isolated.py "
        "--cwd web -- python -B -m pytest tests/<file>.py"
    )
_sandbox = Path(os.environ.get("UTT_OFFLINE_ROOT", ""))
if (_sandbox.parent != TEMPLATE / "_work" or _sandbox.resolve() != _sandbox
        or TEMPLATE.resolve() != TEMPLATE or not (TEMPLATE / "project_runner.py").is_file()):
    raise pytest.UsageError("Unexpected test workspace or template path.")
_DATA_ROOT = Path(tempfile.mkdtemp(dir=_sandbox / "t", prefix="web-"))
os.environ.update(UTT_DATA_DIR=str(_DATA_ROOT / "data"), UTT_RUNS_DIR=str(_DATA_ROOT / "runs"),
                  UTT_TEMPLATE_DIR=str(TEMPLATE), UTT_SERVER_MODE="0", UTT_AUP_MODE="disabled",
                  UTT_MODEL_PRESETS=str(TEMPLATE / "model_presets.json"))
sys.path[:0] = [str(ROOT), str(TEMPLATE)]


class MockModelServer:
    def __init__(self):
        self.requests = []
        self.body_digests = []
        self.queue = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                outer.body_digests.append(hashlib.sha256(raw).hexdigest())
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                spec = outer.queue.pop(0) if outer.queue else {"status": 200, "stream": False, "content": "{}"}
                if spec.get("delay"):
                    time.sleep(float(spec["delay"]))
                status = int(spec.get("status", 200))
                if spec.get("stream") and status == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    content = spec.get("content", "{}")
                    for chunk in spec.get("chunks") or [content]:
                        item = {"model": spec.get("model", "mock-response-model"),
                                "choices": [{"delta": {"content": chunk}, "finish_reason": None}]}
                        self.wfile.write(("data: " + json.dumps(item, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        self.wfile.flush()
                    final = {"model": spec.get("model", "mock-response-model"),
                             "choices": [{"delta": {}, "finish_reason": spec.get("finish_reason", "stop")}],
                             "usage": spec.get("usage", {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13})}
                    self.wfile.write(("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                payload = json.dumps(spec.get("json_body", {
                    "model": spec.get("model", "mock-response-model"),
                    "choices": [{"message": {"content": spec.get("content", "{}")},
                                 "finish_reason": spec.get("finish_reason", "stop")}],
                    "usage": spec.get("usage", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}),
                }), ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", spec.get("content_type", "application/json"))
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1/chat/completions"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def push(self, *specs):
        self.queue.extend(specs)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def tmp_path(tmp_path_factory):
    # Keep project paths short on Windows. The generated directory remains unique
    # per test, nested under the isolated pytest base set by the offline launcher.
    return tmp_path_factory.mktemp("c")


@pytest.fixture(autouse=True)
def _isolate_backend_data_dir(tmp_path, monkeypatch):
    """v3.5.5：每个测试独立 DATA_DIR，避免 AUP 运行记录/账号级 GPU 启动安全守卫等持久化状态跨测试污染。"""
    from backend import config as backend_config
    data = tmp_path / "_utt_isolated_data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backend_config, "DATA_DIR", data)
    monkeypatch.setenv("UTT_DATA_DIR", str(data))
    yield


@pytest.fixture()
def mock_model():
    server = MockModelServer()
    yield server
    server.close()


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient
    from backend.app import app
    return TestClient(app)


@pytest.fixture()
def project_copy(tmp_path):
    import shutil
    target = tmp_path / "py_tiny"
    shutil.copytree(FIXTURES / "py_tiny", target)
    return target


def wait_job(client, job_id, timeout=90):
    import time as _time
    deadline = _time.time() + timeout
    last = None
    while _time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        resp.raise_for_status()
        last = resp.json()
        if last.get("status") in {"succeeded", "failed", "cancelled", "interrupted", "timed_out", "needs_attention"}:
            return last
        _time.sleep(0.25)
    raise AssertionError(f"job {job_id} did not finish: {last}")


def managed_runs(tmp_path, monkeypatch, name="runs"):
    """Use a disposable registered workspace just as the production UI does."""
    from backend import app as web, config, runner_bridge
    root = tmp_path / "stores"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(config, "DEFAULT_RUNS_DIR", root)
    monkeypatch.setattr(runner_bridge, "DEFAULT_RUNS_DIR", root)
    monkeypatch.setattr(web.app.state, "personal_desktop", True, raising=False)
    return Path(config.create_workspace(name)["workspace"]["path"])


def pytest_sessionfinish(session, exitstatus):
    """Fail the run if a preloaded module bypassed the version-specific import paths."""
    for name, expected in (("project_runner", TEMPLATE), ("run_experiment", TEMPLATE),
                           ("utt", TEMPLATE / "utt"), ("backend", ROOT / "backend")):
        module = sys.modules.get(name)
        if module is not None and Path(module.__file__).resolve().parent != expected:
            session.exitstatus = pytest.ExitCode.INTERNAL_ERROR
            print(f"Unexpected module location for {name}")
