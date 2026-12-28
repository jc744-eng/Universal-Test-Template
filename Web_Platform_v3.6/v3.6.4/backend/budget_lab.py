"""Isolated S3-A service and CLI. No routes in the real website."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import csv
import io
import json
from pathlib import Path
import secrets
import sqlite3
import sys
from threading import Thread
import time

from .offline_budget import Budget, Ledger, Quote, ORIGIN, check, code, digest, isolated


def unique(pairs):
    obj=dict(pairs)
    check(len(obj)==len(pairs))
    return obj


def load(raw):
    obj=json.loads(raw,object_pairs_hook=unique)
    check(type(obj) is dict)
    return obj


def report_files(report):
    """Serialize both downloads from one read using the original request number types."""
    def cell(value):
        if not isinstance(value,str):
            return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)
        return "'"+value if value.startswith(("=","+","@","-")) else value

    stream=io.StringIO(newline="")
    rows=report["snapshots"]
    if rows:
        writer=csv.writer(stream,quoting=csv.QUOTE_ALL)
        keys=list(rows[0])
        writer.writerow(keys)
        for row in rows:
            check(row.keys()==rows[0].keys())
            writer.writerow(cell(row[k]) for k in keys)
    return dict(source=ORIGIN,simulated=True,can_apply=False,
                report_json=json.dumps(report,indent=2,allow_nan=False),
                snapshots_csv=stream.getvalue())


class Lab:
    def __init__(self, ledger, quotes, plans=None):
        from .offline_lifecycle import Lifecycle
        self.lifecycle=Lifecycle(ledger,plans or {})
        self.ledger=ledger
        self.quotes={q.key:q for q in quotes}
        check(quotes and len(quotes)==len(self.quotes) and
              all(type(q) is Quote and q.scope==ledger.budget.scope for q in quotes))

        ledger.activate(quotes)

    def handle(self, data):
        check(type(data) is dict)
        if data=={"action":"report_files"}:
            return report_files(self.handle({"action":"report"}))
        if data=={"action":"report"}:
            report=self.ledger.report()
            local={q.fingerprint for q in self.quotes.values()}
            report["current_quotes"]=[q for q in report["quotes"]
                                      if q["active"] and q["intent"] in local]
            report["dispatchable"]=[fp for fp in self.lifecycle.plans if fp in local
                                    and any(q["intent"]==fp for q in report["current_quotes"])]
            return report
        if data.get("action") in ("dispatch","start","recover","cancel","experiment","stop","reconcile"):
            task=self.lifecycle.handle(data)
            return dict(source=ORIGIN,simulated=True,can_apply=False,task=task)
        check(set(data)=={"action","operation","quote","intent"} and data["action"]=="reserve")
        key=code(data["quote"])
        q=self.quotes.get(key)
        check(q is not None and q.fingerprint==data["intent"])
        event=self.ledger.reserve(data["operation"],q,lambda:self.quotes.get(key))
        return dict(simulated=True,source=ORIGIN,can_apply=False,event=event)


def bootstrap(config):
    """Trusted command-line startup only, using S2 offline adapters."""
    isolated()
    from .resource_preview import run
    check(set(config)=={"simulated","offers"} and config["simulated"] is True)
    offers=config["offers"]
    check(type(offers) is dict and 0<len(offers)<=128)
    # Restore the same synthetic catalogue epoch after a service process exit.
    # Never renew an expired quote by replaying the startup configuration.
    state=isolated()/("session-"+digest(config)+".json")
    restart=state.exists()
    if restart:
        check(state.resolve()==state and not state.is_symlink() and state.stat().st_nlink==1)
        saved=load(state.read_bytes())
        check(saved["source"]==ORIGIN and type(saved["epoch"]) is int)
        now=saved["epoch"]
    else:
        now=int(time.time())
    budget=None
    quotes=[]
    plans={}
    for key,request in offers.items():
        adapter,plan=run(request,now)
        check(adapter.simulated is True and plan["simulated"] is True and "cost" in plan)
        spec=plan["budget"]
        scope=Budget(plan["platform"],"local","sandbox",plan["subject"],spec["id"],
                     spec["unit"],spec["limit"],spec["expires"])
        check(budget is None or budget==scope)
        budget=scope
        quotes.append(Quote(scope.scope,key,plan["terms"]["version"],digest(plan),
                            plan["cost"]["upper"],plan["expires"],plan["terms"]["bounded"]))
        plans[quotes[-1].fingerprint]=(json.loads(json.dumps(request)),now)
    proof=digest([q.fingerprint for q in sorted(quotes,key=lambda x:x.key)])
    if restart:
        check(saved["proof"]==proof)
    lab=Lab(Ledger(budget,initialize=not restart),quotes,plans)
    if not restart:
        with state.open("x",encoding="utf8") as out:
            json.dump(dict(source=ORIGIN,epoch=now,proof=proof),out)
    return lab


def failed():
    return dict(source=ORIGIN,simulated=True,can_apply=False,error="unavailable_or_invalid")


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def send_data(self,status,data,html=False):
        raw=data if html else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type",("text/html" if html else "application/json")+"; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Security-Policy","default-src 'none'; connect-src 'self'; "
                         "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def local(self):
        return (self.headers.get_all("Host")==[self.server.authority] and
                self.headers.get("Sec-Fetch-Site","none") in ("none","same-origin") and
                self.headers.get_all("Origin") in (None,["http://"+self.server.authority]))

    def do_GET(self):
        if self.path!="/" or not self.local():
            return self.send_data(403,failed())
        page=Path(__file__).with_name("budget_lab.html").read_text("utf8")
        self.send_data(200,page.replace("__SESSION__",self.server.session).encode(),True)

    def do_POST(self):
        if (self.path!="/intent" or not self.local() or self.headers.get("Transfer-Encoding")
                or self.headers.get_all("X-Lab")!=[self.server.session]
                or self.headers.get_all("Content-Type")!=["application/json"]
                or len(self.headers.get_all("Content-Length",[]))!=1):
            return self.send_data(403,failed())
        try:
            length=int(self.headers["Content-Length"])
            check(0<length<=4096)
            raw=self.rfile.read(length)
            check(len(raw)==length)
            result=self.server.lab.handle(load(raw.decode("utf8")))
        except (TypeError,ValueError,RecursionError,KeyError):
            return self.send_data(400,failed())
        except (OSError,sqlite3.Error):
            return self.send_data(503,failed())
        self.send_data(200,result)


@contextmanager
def serve(lab):
    isolated()
    with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server:
        server.authority="127.0.0.1:"+str(server.server_port)
        server.session=secrets.token_hex(24)
        server.lab=lab
        worker=Thread(target=server.serve_forever,kwargs={"poll_interval":0.03},daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def cli(server,data):
    """Use only this process's loopback listener. No proxy, redirects or local fallback."""
    isolated()
    conn=HTTPConnection("127.0.0.1",server.server_port,timeout=5)
    try:
        conn.request("POST","/intent",json.dumps(data),
                     {"X-Lab":server.session,"Content-Type":"application/json"})
        response=conn.getresponse()
        result=load(response.read())
        check(result.get("source")==ORIGIN and result.get("simulated") is True)
        return result
    except (OSError,HTTPException,ValueError):
        return failed()
    finally:
        conn.close()


def main():
    isolated()
    lab=bootstrap(load(input()))
    with serve(lab) as server:
        print("OFFLINE SIMULATION http://"+server.authority,flush=True)
        print(json.dumps(cli(server,{"action":"report"})),flush=True)
        for line in sys.stdin:
            try:
                data=load(line)
                if set(data)=={"operation","action"}:
                    status=cli(server,{"action":"report"})
                    events=[e for e in status["events"] if e["op"]==data["operation"]]
                    check(events and events[-1]["status"] in ("held","settled"))
                    data.update(scope=status["scope"],intent=events[-1]["intent"])
                if set(data)=={"operation","quote"}:
                    q=lab.quotes[code(data["quote"])]
                    data.update(action="reserve",intent=q.fingerprint)
                print(json.dumps(cli(server,data)),flush=True)
            except (KeyError,TypeError,ValueError,RecursionError):
                print(json.dumps(failed()),flush=True)


if __name__=="__main__":
    try:
        main()
    except Exception:
        sys.exit("Offline budget lab unavailable")
