"""A private one-session, three-step Chat Completions adapter for finite input pools."""
import ast
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(value):
    return hashlib.sha256(value.encode() if isinstance(value,str) else value).hexdigest()


def save(path, data):
    with path.open("x",encoding="utf8") as f:
        json.dump(data,f,ensure_ascii=False,indent=2,allow_nan=False)


def validate(spec):
    if "personal" in spec:
        check(spec["project"] == "selected" and re.fullmatch("[a-f0-9]{64}",spec["personal"]["sha256"]), "project")
        return
    check(re.fullmatch("[A-Za-z_][A-Za-z_0-9]*",spec["function"]), "function")
    check(re.fullmatch("src/[A-Za-z_][A-Za-z_0-9]*[.]py",spec["source"]), "source")
    check(re.fullmatch("[A-Za-z0-9_-]+",spec["project"]), "directory")
    seen=set()
    for key,count in (("initial","budget"),("additional","add_budget")):
        pool=spec[key]
        check(type(spec[count]) is int and 1<=spec[count]<len(pool)<=10,"budget")
        for x,y in pool:
            check(type(x) is type(y) is int and x not in seen and max(abs(x),abs(y))<2**53,"oracle")
            seen.add(x)
    for setting in (spec["baseline"],spec["variant"]):
        check(type(setting["temperature"]) in (float,int) and 0<setting["temperature"]<=2
              and type(setting["max_tokens"]) is int and 32<=setting["max_tokens"]<=4096,"parameters")
    check(all(spec["baseline"][k]!=spec["variant"][k] for k in ("temperature","max_tokens")),"contrast")
    check(type(spec["seed"]) is int and 0<=spec["seed"]<2**31,"seed")


def render(spec, pairs):
    """Only pre-authorized integer input/oracle pairs can become executable tests."""
    if "personal" in spec:
        from .project_cases import render as personal_render
        return personal_render(spec, pairs)
    validate(spec)
    name=spec["function"]
    module=spec["source"][:-3].replace("/",".")
    code=f"from {module} import {name}\n"
    for i,(x,y) in enumerate(pairs):
        check(type(x) is type(y) is int and [x,y] in spec["initial"]+spec["additional"],"unauthorized case")
        code+=f"\n\n# origin: requirement (input {x})\ndef test_case_{i}():\n    assert {name}({x}) == {y}\n"
    ast.parse(code)
    return code


class Selector:
    simulated=False

    def __init__(self, gpu):
        self.gpu=gpu
        self.name=gpu.model

    def cases(self, text, settings, seed, begin):
        from .project_cases import generate
        return generate(self.gpu, text, settings, seed, begin)

    def pick(self, text, choices, budget, settings, seed, begin):
        g=self.gpu
        tok,torch=g.tokenizer,g.torch
        chat=tok.apply_chat_template([{"role":"user","content":text}],tokenize=False,add_generation_prompt=True)
        inputs=tok(chat,return_tensors="pt",add_special_tokens=False).to(g.dev)
        n=inputs["input_ids"].shape[1]
        check(n+settings["max_tokens"]<=g.net.config.max_position_embeddings,"context")
        allowed=[tok.encode(str(i),add_special_tokens=False) for i in range(choices)]
        check(all(len(t)==1 and tok.decode(t)==str(i) for i,t in enumerate(allowed)),"numeric vocabulary")
        labels=[t[0] for t in allowed]
        eos=tok.eos_token_id
        check(type(eos) is int and eos not in labels,"stop token")
        def grammar(batch,ids):
            used=set(ids[n:].tolist())
            return [eos] if len(used)>=budget else [label for label in labels if label not in used]
        options=dict(do_sample=True,temperature=settings["temperature"],max_new_tokens=settings["max_tokens"],
                     top_p=1.0,top_k=0,num_beams=1,num_return_sequences=1,repetition_penalty=1.0,
                     prefix_allowed_tokens_fn=grammar,return_dict_in_generate=False,eos_token_id=eos)
        torch.manual_seed(seed)
        measured = None
        if getattr(g, "memory_guard", None):
            measured = g.memory_guard(torch.cuda, g.dev, n + settings["max_tokens"])
        with torch.inference_mode():
            begin()
            y=g.net.generate(**inputs,**options)
        torch.cuda.synchronize()
        check(y.device==g.dev and y.shape[0]==1 and torch.equal(y[0,:n],inputs["input_ids"][0]),"output placement")
        new=y[0,n:].tolist()
        check(len(new)==budget+1 and new[-1]==eos,"exact output budget")
        return [labels.index(i) for i in new[:-1]],dict(input_tokens=n,output_tokens=len(new),raw_ids=new,
                memory=measured,rendered_sha256=sha(chat),raw_text=tok.decode(new[:-1]),temperature=options["temperature"],
                max_new_tokens=options["max_new_tokens"],do_sample=True,seed=seed)


class Steps:
    def __init__(self, model, spec, root, deadline):
        validate(spec)
        self.model,self.spec,self.root,self.deadline=model,spec,root,deadline
        self.lock=threading.Lock()
        self.key=secrets.token_hex(32)
        self.next=1
        self.ready=None
        self.post_count=self.generated=0
        self.base=None

    def arm(self,step):
        with self.lock:
            check(step==self.next and self.ready is None and step in (1,2,3),"step used")
            check(time.monotonic()<self.deadline,"expired")
            self.ready=step

    def receive(self,raw):
        with self.lock:
            self.post_count+=1
            step=self.ready
            self.ready=None
            check(step and self.post_count==step and time.monotonic()<self.deadline,"not armed")
        spec=self.spec
        body=json.loads(raw)
        settings=spec["variant"] if step==3 else spec["baseline"]
        messages=body["messages"]
        check(len(messages)==1 and messages[0]["role"]=="user" and body["model"]==self.model.name
              and body.get("stream") is False and body["max_tokens"]==settings["max_tokens"]
              and body["temperature"]==settings["temperature"] and set(body)=={
                  "model","messages","temperature","max_tokens","stream"},"wire settings")
        prompt=messages[0]["content"]
        check(type(prompt) is str and 0<len(prompt)<=60000,"prompt")
        if step==3:
            check(prompt==self.base_prompt,"P3 changed prompt")
        if step==2:
            check(prompt!=self.base_prompt and self.base is not None,"no revision")
        if "personal" in spec:
            from .project_cases import task
            text=task(prompt,spec,step)
        else:
            pool=spec["additional" if step==2 else "initial"]
            budget=spec["add_budget" if step==2 else "budget"]
            envelope=("\n\nTest design adapter: the file format above is rendered by a deterministic compiler. "
                      "Select input IDs only. Pick "+str(budget)+" distinct IDs that maximize branch and mutation coverage. "
                      "Reply with consecutive digits only, no separators. ID to input: "+
                      json.dumps(dict(enumerate(x for x,_ in pool))))
            text=prompt+envelope
        save(self.root/f"p{step}-input.json",dict(step=step,request=body,request_sha256=sha(raw),
             prompt_sha256=sha(prompt),model_input=text,model_input_sha256=sha(text)))
        def start():
            with self.lock:
                check(self.generated==step-1 and time.monotonic()<self.deadline,"duplicate")
                self.generated+=1
        if "personal" in spec:
            from .project_cases import decode
            raw_cases,meta=self.model.cases(text,settings,spec["seed"],start)
            save(self.root/f"p{step}-generation.json",dict(raw=raw_cases,metadata=meta))
            pairs=decode(raw_cases,spec)
            picked=list(range(len(pairs)))
            check(self.generated == step, "generation count")
        else:
            picked,meta=self.model.pick(text,len(pool),budget,settings,spec["seed"],start)
            check(len(picked)==budget and all(type(x) is int and 0<=x<len(pool) for x in picked)
                  and len(set(picked))==budget and self.generated==step,"invalid selection")
            pairs=([*self.base] if step==2 else [])+[pool[x] for x in picked]
        if step==1:
            self.base,self.base_prompt=pairs,prompt
        code=render(spec,pairs)
        answer=json.dumps({"files":[{"path":"tests/test_generated.py","content":code}]})
        n,k=meta["input_tokens"],meta["output_tokens"]
        usage=dict(prompt_tokens=n,completion_tokens=k,total_tokens=n+k)
        response=json.dumps(dict(model=self.model.name,choices=[dict(index=0,finish_reason="stop",
                           message=dict(role="assistant",content=answer))],usage=usage)).encode()
        save(self.root/f"p{step}-output.json",dict(step=step,simulated=self.model.simulated,picked=picked,
            pairs=pairs,model_output=meta,code=code,code_sha256=sha(code),response_sha256=sha(response),
            reply_sha256=sha(answer),usage=usage))
        print("GEN",step,picked,n,k,sha(raw),flush=True)
        return response

    def complete(self,step):
        with self.lock:
            check(self.generated==self.post_count==self.next==step and self.ready is None,"count mismatch")
            self.next+=1


class Receiver(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_POST(self):
        s=self.server.steps
        try:
            self.connection.settimeout(10)
            check(self.path=="/v1/chat/completions" and "Origin" not in self.headers and
                  hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+s.key),"denied")
            size=int(self.headers.get("Content-Length","0"))
            check(0<size<=300000 and not self.headers.get("Transfer-Encoding"),"body")
            raw=self.rfile.read(size)
            check(len(raw)==size,"length")
            data=s.receive(raw)
        except Exception as exc:
            print("REJECT",type(exc).__name__,str(exc)[:75] if type(exc)==ValueError else "",flush=True)
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)
