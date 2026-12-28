"""Dedicated workspace website. Only a fixed, in-process model can be addressed."""
import hashlib
import base64
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import hmac
import json
import re
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from utt import api_protocol, call_evidence, model_lab


def require(condition):
    if not condition:
        raise ValueError("rejected")


def sha(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


class Demo:
    simulated = True
    model = "example/simulator"
    revision = None
    device = "simulation"
    dtype = None
    manifest = None

    def generate(self, prompt, limit, started):
        started()
        return "demo", 1, 1, "stop"


class PrivateChannel:
    """One user-provided, in-memory secret and a fresh per-session channel."""
    def __init__(self, password, deadline):
        require(password.isascii() and password.isprintable() and len(password) >= 16)
        self.password = sha(password)
        self.deadline = deadline
        self.lock = threading.RLock()
        self.session = secrets.token_hex(16)
        self.channel = AESGCM(hashlib.pbkdf2_hmac("sha256", password.encode(),
                              self.session.encode(), 600000, 32))
        self.used = set()

    def active(self):
        return time.monotonic() < self.deadline

    def exchange(self, op, packet):
        require(type(packet) is dict and set(packet)=={"id","iv","body"}
                and packet["id"] == self.session and self.active())
        iv=bytes.fromhex(packet["iv"])
        require(len(iv)==12)
        raw=self.channel.decrypt(iv,base64.b64decode(packet["body"],validate=True),op.encode())
        with self.lock:
            require(iv not in self.used and len(self.used)<1024)
            self.used.add(iv)
        body=self.operation(op,json.loads(raw.decode(),object_pairs_hook=unique))
        reply_iv=secrets.token_bytes(12)
        sealed=self.channel.encrypt(reply_iv,json.dumps(body,allow_nan=False).encode(),
                                    (op+":reply:"+iv.hex()).encode())
        return dict(iv=reply_iv.hex(),body=base64.b64encode(sealed).decode())


class Session(PrivateChannel):
    """One service, one launch, one generation, including all clients and threads."""
    def __init__(self, model, password, deadline):
        super().__init__(password, deadline)
        self.model = model
        self.key = secrets.token_hex(32)
        self.ticket = None
        self.receipt = dict(id=self.session, state="idle", success=False,
                            simulated=model.simulated, revision=model.revision,
                            manifest_sha256=model.manifest, model_sha256=sha(model.model),
                            device=model.device, dtype=model.dtype, billing_confirmed=False,
                            settled_credits=None, created=time.time(), retries=0,
                            counts=dict(non_generation=0, transport=0, sent=0, peer=0,
                                        accepted=0, generation=0))
        self.counts = self.receipt["counts"]

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.receipt, allow_nan=False))

    def operation(self, op, data):
        require(type(data) is dict)
        with self.lock:
            if op == "status" and not data:
                return dict(record=self.snapshot(), model=self.model.model,
                            seconds=max(0, int(self.deadline-time.monotonic())))
            require(self.active() and data.get("id") == self.session)
            if op == "preview":
                require(set(data) == {"id","prompt","limit"} and self.receipt["state"] in ("idle","ready"))
                prompt, limit = data["prompt"], data["limit"]
                require(type(prompt) is str and 0 < len(prompt) <= 512 and prompt.strip()
                        and type(limit) is int and 1 <= limit <= 64 and sha(prompt) != self.password)
                self.prompt, self.limit = prompt, limit
                self.ticket = secrets.token_hex(32)
                self.ticket_end = min(time.monotonic()+90, self.deadline)
                self.receipt.update(state="ready", prompt_sha256=sha(prompt), max_tokens=limit,
                                    temperature=0, stream=False, endpoint_sha256=sha(self.endpoint))
                ttl_ms = max(0, int((self.ticket_end - time.monotonic()) * 1000))
                return dict(ticket=self.ticket, ticket_ttl_ms=ttl_ms, record=self.snapshot())
            require(op == "send" and set(data) == {"id","ticket","confirmed"} and data["confirmed"] is True
                    and self.receipt["state"] == "ready" and time.monotonic() < self.ticket_end
                    and isinstance(data["ticket"],str) and hmac.compare_digest(self.ticket,data["ticket"]))
            self.ticket = None
            self.receipt.update(state="claimed",claimed=time.time())
        return self.execute()

    def enter(self, request):
        with self.lock:
            require(self.active() and self.receipt["state"] == "claimed" and not self.counts["transport"])
            require(request.get_method()=="POST" and request.full_url == self.endpoint and
                    request.get_header("Authorization") == "Bearer "+self.key)
            require(json.loads(request.data,object_pairs_hook=unique) == dict(
                model=self.model.model, messages=[dict(role="user", content=self.prompt)],
                max_tokens=self.limit, temperature=0, stream=False))
            self.receipt.update(state="entered",request_sha256=sha(request.data))
            self.counts.update(transport=1, sent=None, peer=None)

    def written(self):
        with self.lock:
            self.counts.update(sent=1)
            self.receipt.update(state="written")

    def received(self, code):
        with self.lock:
            self.counts.update(peer=1)
            self.receipt.update(state="responded",http_status=code)

    def receive(self, raw):
        with self.lock:
            require(self.active() and self.receipt["state"] in ("entered","written")
                    and not self.counts["accepted"] and sha(raw)==self.receipt["request_sha256"])
            self.counts.update(accepted=1)
            self.receipt.update(received_sha256=sha(raw))

        def started():
            with self.lock:
                require(self.active() and not self.counts["generation"] and
                        self.receipt["state"] in ("entered","written"))
                self.counts.update(generation=1)

        answer,n,k,reason = self.model.generate(self.prompt,self.limit,started)
        require(self.counts["generation"]==1 and type(n) is int and type(k) is int
                and n>0 and 0<k<=self.limit and reason in ("stop","length"))
        with self.lock:
            self.receipt.update(model_output_sha256=sha(answer.strip()), finish_reason=reason,
                                measured_tokens=dict(prompt_tokens=n,completion_tokens=k,total_tokens=n+k))
        return dict(model=self.model.model,choices=[dict(index=0,finish_reason=reason,
                    message=dict(role="assistant",content=answer))],usage=self.receipt["measured_tokens"])

    def execute(self):
        def project(record):
            if self.model.simulated:
                record = dict(record,simulation_source="fixture")
            safe = call_evidence.project(record)
            with self.lock:
                if (safe and self.counts["peer"] == 1 and all(
                        safe.get(k)==self.receipt[k] for k in ("request_sha256","model_sha256",
                                                              "endpoint_sha256","prompt_sha256"))):
                    self.receipt.update(result=safe)
        try:
            with api_protocol.observe_single(self):
                result=model_lab.call_model(prompt=self.prompt,endpoint=self.endpoint,model=self.model.model,
                    api_key=self.key,api_auth="bearer",temperature=0,max_tokens=self.limit,stream=False,
                    max_retries=0,retry_ambiguous=False,max_reply_bytes=65536,
                    timeout=max(1,min(60,int(self.deadline-time.monotonic()))),on_final_error=project)
            project(result["record"])
            answer=result["text"].strip()
            with self.lock:
                safe=self.receipt["result"]
                require(self.active() and answer and answer != self.prompt.strip()
                        and sha(answer)==self.receipt["model_output_sha256"] and self.receipt["finish_reason"]=="stop"
                        and all(self.counts[k]==1 for k in ("transport","sent","peer","accepted","generation"))
                        and not safe["evidence_conflict"] and safe["tokens"]==self.receipt["measured_tokens"]
                        and safe["response_model_sha256"]==self.receipt["model_sha256"])
                self.receipt.update(state="ok",success=True,answer_sha256=sha(answer),finished=time.time())
            return dict(record=self.snapshot(),answer=answer)
        except Exception:
            with self.lock:
                self.receipt.update(state="invalid" if self.counts["peer"] else "uncertain",
                                    finished=time.time(),success=False)
                if self.receipt.get("result"):
                    safe=self.receipt["result"]
                    safe.update(status="error",charge_uncertain=True,cost=dict(safe["cost"],partial=True))
            return dict(record=self.snapshot())
        finally:
            self.prompt=None


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def reply(self,status,body,kind="application/json"):
        if isinstance(body,dict):
            body=json.dumps(body,allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        require(not self.headers.get_all("Transfer-Encoding") and self.headers.get_content_type()=="application/json")
        values=self.headers.get_all("Content-Length",[])
        require(len(values)==1 and values[0].isdecimal() and 0<int(values[0])<=8192)
        b=self.rfile.read(int(values[0]))
        require(len(b)==int(values[0]))
        return b


class ModelHandler(Handler):
    def do_POST(self):
        s=self.server.session
        try:
            require(self.path=="/v1/chat/completions" and not self.headers.get("Origin")
                    and hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+s.key))
            body=s.receive(self.read_body())
        except Exception:
            return self.reply(403,{})
        self.reply(200,body)


class Website(Handler):
    def do_GET(self):
        if self.path==self.server.identity:
            return self.reply(200,dict(id=self.server.session.session))
        asset=self.server.assets.get(self.path)
        if not asset:
            return self.reply(404,{})
        self.reply(200,*asset)

    def do_POST(self):
        server=self.server
        s=server.session
        try:
            require(self.headers.get_all("Origin")==[server.origin] and
                    self.headers.get_all("Host") in ([server.host],[server.local_host]))
            require(not self.headers.get_all("X-Workspace-Access"))
            op=server.ops[self.path]
            body=s.exchange(op,json.loads(self.read_body().decode(),object_pairs_hook=unique))
        except Exception:
            return self.reply(403,{})
        self.reply(200,body)


class LocalServer(ThreadingHTTPServer):
    def handle_error(self,*args):
        pass  # Never echo a prompt, URL or header on an interrupted connection.


@contextmanager
def serve(session, assets, port=0, origin="", prefix="/", strip=False):
    require(re.fullmatch(r"/(?:[A-Za-z0-9_~-]+/)*",prefix))
    require(not origin or re.fullmatch(r"https://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?",origin))
    with LocalServer(("127.0.0.1",0),ModelHandler) as peer, LocalServer(("127.0.0.1",port),Website) as site:
        peer.session=site.session=session
        session.endpoint=f"http://127.0.0.1:{peer.server_port}/v1/chat/completions"
        site.local_host=f"127.0.0.1:{site.server_port}"
        site.origin=origin or "http://"+site.local_host
        site.host=urlsplit(site.origin).netloc
        path="/" if strip else prefix
        site.assets={path+name:v for name,v in assets.items()}
        html,kind=site.assets[path+"workspace.html"]
        site.assets[path+"workspace.html"]=(html.replace(b'data-workspace="attached"',
             b'data-workspace="attached" data-session="'+session.session.encode()+b'"'),kind)
        site.assets[path]=site.assets[path+"workspace.html"]
        site.identity=path+"api/workspace/identity"
        site.ops={path+"api/workspace/"+op:op for op in ("preview","status","send")}
        workers=[]
        try:
            for srv in (peer,site):
                thread=threading.Thread(target=srv.serve_forever,args=(0.1,),daemon=True)
                thread.start()
                workers.append((srv,thread))
            yield site.origin+prefix
        finally:
            for srv,thread in reversed(workers):
                srv.shutdown()
                thread.join()
