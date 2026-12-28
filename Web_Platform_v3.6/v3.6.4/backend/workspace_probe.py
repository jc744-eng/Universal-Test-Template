"""One controlled workspace probe, optionally followed by one no-project prediction."""
import base64
import hashlib
import inspect
import json
import re
import secrets
import time

from integrations.aup_cloud.aup_auto.server_client import JupyterServerClient, validate_kernel_id, _WsDefault
from . import aup_readonly as ro, workspace_worker as worker
from .workspace_plan import fingerprint, require, unique


def response_json(response, status):
    require(response.status_code == status and
            response.content_type.partition(";")[0].strip().lower() == "application/json", "response")
    data = ro.decode(response.body)
    require(data.get("success", True) is True and data.get("ok", True) is True, "response")
    return data


class GuardedChannel:
    """Recheck after the WS handshake and at the final send. No recovery send."""
    def __init__(self, probe, stage, url, **kw):
        self.probe, self.stage = probe, stage
        expected = ("wss://" + probe.root.split("://", 1)[1] + "kernels/" + probe.kernel
                    + "/channels?session_id=")
        require(url.startswith(expected) and re.fullmatch("[0-9a-f]{32}", url[len(expected):]), "route")
        require(probe.channel is None, "kernel_occupied")
        self.ws = _WsDefault.connect(url, **kw)
        probe.channel = self
        self.sent = False
        self.idle = False
        self.msg = None

    def settimeout(self, seconds):
        self.ws.settimeout(seconds)

    def send(self, raw):
        require(not self.sent, "execution")
        self.sent = True
        self.msg = json.loads(raw)["header"]["msg_id"]
        self.probe.owned(channel=self)
        session = self.probe.session
        self.ws.settimeout(max(.01, min(5, session.deadline - time.monotonic())))
        self.probe.link.local()
        self.ws.send(raw)
        session.record(self.stage + "_sent", request_digest=fingerprint(self.msg))

    def recv(self):
        raw = self.ws.recv()
        require(isinstance(raw, (str, bytes)) and len(raw) <= ro.LIMIT, "response")
        event = json.loads(raw, object_pairs_hook=unique, parse_constant=ro.reject)
        if ((event.get("parent_header") or {}).get("msg_id") == self.msg
                and event.get("channel") == "iopub"
                and event.get("header", {}).get("msg_type") == "status"
                and event.get("content", {}).get("execution_state") == "idle"):
            self.idle = True
        return raw

    def close(self):
        self.ws.close()
        # The shared client may suppress close exceptions. Leave the guard latched
        # unless this exact channel closed successfully.
        require(self.probe.channel is self, "kernel_occupied")
        self.probe.channel = None


class Probe:
    def __init__(self, link):
        self.link = link
        self.session = link.session
        self.root = self.session.plan["site"] + self.session.path + "api/"
        self.directory = "utt_" + secrets.token_hex(16)
        self.file = self.directory + "/challenge.bin"
        self.kernel = None
        self.channel = None

    def request(self, method, path, **kwargs):
        # A finite allowlist, even for future code paths and cleanup.
        require((method, path) in {
            ("GET", "contents/" + self.directory), ("PUT", "contents/" + self.directory),
            ("GET", "contents/" + self.file), ("PUT", "contents/" + self.file),
            ("GET", "kernels"), ("POST", "kernels")}
            or self.kernel and method in ("GET", "DELETE") and path == "kernels/" + self.kernel, "route")
        if method == "DELETE":
            # owned() verifies the Hub before its GET. Make the final remote
            # observation before DELETE the kernel itself, not another Hub read.
            self.owned()
            self.link.local()
        else:
            self.link.verify()
        response = self.link.client.request(method, self.root + path, **kwargs)
        self.link.local()
        return response

    def files(self):
        nonce = secrets.token_bytes(32)
        encoded = base64.b64encode(nonce).decode()
        for path, kind, fields in ((self.directory, "directory", {}),
                                  (self.file, "file", dict(format="base64", content=encoded))):
            url = "contents/" + path
            probe = self.request("GET", url, params={"content": "0"})
            require(probe.status_code == 404, "collision")
            created = response_json(self.request("PUT", url, json_body=dict(type=kind, **fields)), 201)
            require(created.get("type") == kind and created.get("path") == path, "response")
        read = response_json(self.request("GET", url, params={"content": "1", "format": "base64"}), 200)
        require(read.get("path") == self.file and read.get("format") == "base64"
                and read.get("type") == "file" and base64.b64decode(
                    read["content"].replace("\n", ""), validate=True) == nonce, "readback")
        self.session.record("file_verified", directory=self.directory)
        return hashlib.sha256(nonce).hexdigest()

    def start(self):
        r = self.request("GET", "kernels")
        require(r.status_code == 200 and r.content_type.split(";")[0].strip() == "application/json"
                and len(r.body) <= ro.LIMIT, "response")
        old = json.loads(r.body.decode(), object_pairs_hook=unique, parse_constant=ro.reject)
        require(type(old) is list and all(type(k) is dict and type(k.get("id")) is str for k in old),
                "kernel")
        created = response_json(self.request("POST", "kernels", json_body={"path": self.directory}), 201)
        kid = validate_kernel_id(created["id"])
        require(kid not in {k["id"] for k in old} and re.fullmatch("[a-zA-Z0-9_-]{1,128}", kid)
                and type(created.get("connections")) is int and created["connections"] == 0, "kernel")
        self.kernel = kid
        self.name = created["name"]
        self.owned()
        self.session.record("kernel_created", kernel_digest=fingerprint(kid))

    def owned(self, *, channel=None):
        require(self.kernel and self.channel is channel, "kernel_occupied")
        state = response_json(self.request("GET", "kernels/" + self.kernel), 200)
        require(state.get("id") == self.kernel and state.get("name") == self.name, "kernel")
        # Only the just-opened socket may account for a connection. The matching
        # idle frame for our request is not evidence of current exclusivity.
        require(self.channel is channel and state.get("execution_state") == "idle"
                and type(state.get("connections")) is int
                and state["connections"] == (1 if channel is not None else 0), "kernel_occupied")

    def execute(self, stage, code, data):
        nonce = secrets.token_hex(24)
        wire = base64.b64encode(json.dumps(data, allow_nan=False).encode()).decode()
        program = ("import base64,json\n_utt_data=json.loads(base64.b64decode('" + wire + "'))\n"
                   + code + "\nprint('" + nonce + "'+json.dumps(_utt_result,allow_nan=False))")
        chunks = []

        def receive(name, text):
            if name == "stdout":
                require(type(text) is str and sum(map(len, chunks)) + len(text) < 4096, "response")
                chunks.append(text)

        channels = []

        def connect(url, **kw):
            require(not channels, "execution")
            channels.append(GuardedChannel(self, stage, url, **kw))
            return channels[0]

        server = JupyterServerClient(self.link.cfg, self.session.plan["owner"], self.link.client,
                                     guard=self.owned, ws_connect=connect)
        # Both REST and WebSocket use the already verified, canonical Hub return value.
        server._base_path = self.session.path.rstrip("/")
        self.session.record(stage + "_intent")
        result = server.execute_code(self.kernel, program, timeout=self.session.deadline - time.monotonic(),
                                     hard_deadline=self.session.plan["cutoff"], on_stream=receive,
                                     cancel_check=self.session.cancelled)
        self.owned()
        output = "".join(chunks).strip()
        require(result.ok and not result.error_messages and result.request_sent is True
                and channels and channels[0].idle and channels[0].msg == result.msg_id
                and output.startswith(nonce), "execution")
        payload = ro.decode(output[len(nonce):].encode())
        self.session.record(stage + "_returned", request_digest=fingerprint(result.msg_id))
        return payload

    def probe(self):
        expected = self.files()
        self.start()
        result = self.execute("challenge", """import pathlib, hashlib
_utt_root = pathlib.Path.cwd()
_utt_result = dict(folder=_utt_root.name, digest=hashlib.sha256((_utt_root/'challenge.bin').read_bytes()).hexdigest())""", {})
        require(result == dict(folder=self.directory, digest=expected), "readback")
        self.session.record("probe_verified")

    def model(self):
        model = self.session.plan["model"]
        data = dict(directory=self.directory, model=model, cutoff=self.session.plan["cutoff"])
        env = self.execute("prepare", inspect.getsource(worker.prepare) + "\n_utt_result=prepare(_utt_data)", data)
        require(env.get("source") == model["source"] and type(env.get("verified")) is int and
                env["verified"] == len(model["files"]) and all(
                    type(env.get(k)) is str and 0 < len(env[k]) <= 160
                    for k in ("hardware", "torch", "transformers")), "manifest")
        self.session.record("model_verified", source=model["source"], verified=env["verified"],
                            manifest_digest=fingerprint(model), environment_digest=fingerprint(env))
        loaded = self.execute("load", inspect.getsource(worker.load)
                              + "\n_utt_loaded=load(_utt_data)\n_utt_result={'loaded':True}", data)
        require(loaded.get("loaded") is True, "load")
        self.session.record("loaded")
        data["challenge"] = secrets.token_hex(12)
        outcome = self.execute("predict", inspect.getsource(worker.infer)
                               + "\n_utt_result=infer(_utt_data,_utt_loaded)", data)
        require(outcome.get("input_digest") == hashlib.sha256(data["challenge"].encode()).hexdigest()
                and type(outcome.get("output_token")) is int and 0 <= outcome["output_token"] < 2**31, "prediction")
        self.session.record("prediction_verified", output_token=outcome["output_token"],
                            input_digest=outcome["input_digest"])

    def finish(self):
        # No cleanup after failure, replacement, lost reply or expiry. No server control.
        result = self.request("DELETE", "kernels/" + self.kernel)
        require(result.status_code == 204, "kernel")
        self.session.record("kernel_closed")
