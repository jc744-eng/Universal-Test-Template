"""Private AUP workspace entry. All operations stay in this Linux user's workspace."""
from pathlib import Path
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
WEB = ROOT/"Web_Platform_v3.6/v3.6.4"
TEMPLATE = ROOT/"Baseline_Template_v3.6/v3.6.4"


def execute(job):
    from backend.deploy_spec import need
    settings = job.choice
    args = [sys.executable, "-I", "-B", "-u", str(ROOT/"three.py"), "--manifest", "chosen.json",
            "--sha256", job.digest, "--device", job.current["device"], "--dtype", settings["dtype"],
            "--seconds", str(settings["seconds"]), "--grant", job.grant,
            "--approve-one-load-three-generations", "--fetch"]
    end = time.monotonic() + settings["seconds"]
    need(end < job.deadline and not job.cancel.is_set(), "授权或剩余时长不足")
    job.update(state="downloading")
    with subprocess.Popen(args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True) as proc:
        def monitor():
            for line in proc.stdout:
                words = line.split()
                if words[:2] == ["UTT1", "file"]:
                    job.update(file=words[2])
                if words[:2] == ["UTT1", "verified"]:
                    job.update(state="loading", file="")
                if words[:2] == ["UTT1", "loaded"]:
                    job.update(state="practicing", generated=0)
                if words[:1] == ["GEN"]:
                    job.update(generated=int(words[1]))
                if words[:1] in (["UTT1"], ["GEN"], ["VERIFIED"]):
                    print(line.strip(), flush=True)
        reader = threading.Thread(target=monitor, daemon=True)
        reader.start()
        try:
            while proc.poll() is None:
                if job.cancel.wait(0.15) or time.monotonic() >= end:
                    break
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            reader.join(3)
        need(proc.returncode == 0 and not job.cancel.is_set(), "实验中断或未完成，请停机核账，不要重发")
    return json.loads((ROOT/"lesson-result/record.json").read_bytes())


def main():
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode and not sys.flags.optimize and
            sys.platform == "linux" and os.geteuid() != 0):
        raise SystemExit("Private Linux GPU workspace required")
    os.umask(0o077)
    os.environ.update(HF_HOME=str(ROOT/"hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    sys.path[:0] = [str(WEB), str(TEMPLATE)]
    from backend.deploy_job import Job, bridge, FINAL
    from backend.deploy_spec import need, validate_choice
    setup = json.loads(sys.stdin.readline())
    choice = validate_choice(setup["choice"])
    end = setup["deadline"]
    need(time.monotonic() + choice["seconds"] < end <= time.monotonic() + 86400)
    job = Job(setup.pop("password") or secrets.token_hex(32), end, ROOT, execute, exported_choice=choice)
    job.grant = setup["grant"]
    project = ROOT/"project.json"
    if project.is_file():
        from backend.own_project import inspect_project
        job.project_hash = inspect_project(json.loads(project.read_bytes()))["sha256"]
        need(job.project_hash == setup.get("project_sha256"))
    else:
        need(not setup.get("project_sha256"))
    def stop(*_):
        job.cancel.set()
        if job.thread:
            job.thread.join(5)
        raise SystemExit(2)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(max(1, int(end-time.monotonic())))
    if setup["origin"]:
        with bridge(job, setup["origin"]) as port:
            print("PORT", port, flush=True)
            while job.active() and job.snapshot()["state"] not in FINAL:
                time.sleep(.2)
            # Give the browser time to read the final receipt. GPU worker has exited.
            print("RESULT", json.dumps(job.snapshot(), ensure_ascii=False), flush=True)
            job.delivered.wait(6)
    else:
        job.operation("preview", dict(choice=choice, allow_metadata=True))
        job.thread.join()
        preview = job.snapshot()
        if preview["state"] != "ready":
            print("RESULT", json.dumps(preview, ensure_ascii=False), flush=True)
            return 1
        print("PREVIEW", json.dumps({k:v for k,v in preview.items() if k != "ticket"}), flush=True)
        if sys.stdin.readline().strip() != "RUN3":
            return 1
        job.operation("run", dict(ticket=preview["ticket"], confirmed=True))
        job.thread.join()
        print("RESULT", json.dumps(job.snapshot(), ensure_ascii=False), flush=True)
    return 0 if job.snapshot()["state"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
