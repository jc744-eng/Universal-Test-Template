"""Compare real command-line executions to the browser's captured HTTP requests."""
import hashlib
import json
import os
import subprocess
import sys
from conftest import TEMPLATE


def compare_cli(peer, tmp, out, project, source, fn, queue, rows, key, saved, mutant, branch):
    runs = tmp/"cli-runs"
    token_var = "SYNTHETIC_MATRIX_TOKEN"
    base = None
    for stage in (1,2,3):
        if stage == 1:
            cfg = {k:saved[k] for k in ("model_mode", "model", "local_protocol", "api_auth", "stream",
                   "max_tokens", "temperature", "api_policy", "context_window", "max_prompt_chars") if saved.get(k) is not None}
            cfg.update(project=str(project), requirements=f"Verify {fn} on integer inputs including the boundary.",
                       local_endpoint=saved["endpoint"], api_key_env=token_var, model_retries=0,
                       defect_limit=saved.get("defect_limit", 20),
                       options=dict(runs_dir=str(runs), focus_files=[source], mutation_command=[["{python}", "tests/probe.py"]],
                                    requirements_mode=saved.get("requirements_mode", "spec")))
        elif stage == 2:
            cfg = dict(task="practice2", source_experiment=str(base))
        else:
            cfg = dict(task="practice3", baseline_run=str(base), strict_single_variable=False,
                       temperature=0.7, max_tokens=3000)
        file = tmp/f"p{stage}.json"
        file.write_text(json.dumps(cfg), encoding="utf8")
        queue(stage)
        before = set(runs.rglob("model_calls.json"))
        proc = subprocess.run([sys.executable, "-B", "run_experiment.py", str(file)], cwd=TEMPLATE,
                              env={**os.environ, token_var:key}, capture_output=True, timeout=100)
        assert key.encode() not in proc.stdout+proc.stderr
        assert proc.returncode == 0, (proc.stdout+proc.stderr).decode("utf8","replace")[-1200:]
        path, = set(runs.rglob("model_calls.json"))-before
        if stage == 1:
            base = path.parent
        assert key.encode() not in path.read_bytes()
        record, = json.loads(path.read_bytes())["calls"]
        assert len(peer.requests) == 3+stage
        web, cli = peer.requests[stage-1], peer.requests[-1]
        assert web["path"] == cli["path"]
        auth = lambda r: {k.lower():v for k,v in r["headers"].items() if k.lower() in ("authorization","x-api-key","api-key")}
        assert auth(web) == auth(cli)
        params = lambda r: {k:v for k,v in r["body"].items() if k!="messages"}
        assert params(web) == params(cli)
        prompt = cli["body"]["messages"][-1]["content"]
        assert source in prompt and (stage != 2 or (mutant in prompt and branch in prompt))
        assert record["status"] == "ok" and record["wire"]["request_sha256"] == peer.body_digests[-1]
        assert record["api_evidence"]["cost"]["estimate"] == "0.000045"
        # Different executions generate different tool diagnostics (paths, timings).
        # Compare the entire prompt apart from those arrays, retaining both raw hashes.
        def comparable(request):
            messages = request["body"]["messages"]
            if stage != 2:
                return messages
            assert len(messages) == 1 and messages[0]["role"] == "user"
            prefix, suffix = messages[0]["content"].split("\n\n执行证据\n", 1)
            payload, context = suffix.split("\n\n原始需求和源码上下文\n", 1)
            feedback = json.loads(payload)
            assert feedback["coverage_gaps"] and feedback["mutation_gaps"]
            for step in feedback["stages"].values():
                assert step["exit_code"] == 0
                step.pop("diagnostics", None)
            return prefix, feedback, context
        assert comparable(web) == comparable(cli)
        rows[stage-1].update(verified_content=True, cli_sha256=peer.body_digests[-1], cli_status=record["status"],
            cli_parameters=params(cli), auth_header=list(auth(cli)), path=cli["path"],
            same_messages=web["body"]["messages"]==cli["body"]["messages"],
            cli_prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
            web_prompt_sha256=hashlib.sha256(web["body"]["messages"][-1]["content"].encode()).hexdigest())
