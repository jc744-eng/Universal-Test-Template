"""Synthetic wire fixtures, completely separate from live connections and model records."""
from copy import deepcopy
import secrets


def sample(protocol, now):
    if protocol == "per_card":
        return {"ok":True,"account":"demo-1","credits":"500","at":now,"until":now+90,
                "version":"card-1","rates":{"A24":"0.35","A48":"0.65","A80":"1.10"},
                "resources":[
                    {"gpu":"A24","count":1,"cores":8,"mib":24576,"stock":True,"allowed":True},
                    {"gpu":"A48","count":1,"cores":16,"mib":49152,"stock":True,"allowed":True},
                    {"gpu":"A80","count":1,"cores":24,"mib":81920,"stock":False,"allowed":True}],
                "max_minutes":120,"minimum":300,"startup":30,"load":60,"release":30,
                "storage":"0.08","traffic":"0.02","bounded":True}
    if protocol != "bundle":
        raise ValueError("未知模拟协议。")
    return {"status":{"code":"READY"},"data":{"tenant":"demo-2","wallet":{"unit":"CNY","funds":"300"},
            "sampled":now,"valid":now+90,"version":"bundle-1",
            "billing":{"quantum":900,"minimum":1800,"warmup":40,"load":80,"grace":60,
                       "disk":"0.10","egress":"0.20","bounded":True},
            "packages":[
                {"sku":"small","chip":"B24","quantity":1,"vcpu":8,"gib":24,"stock":3,"grant":True,"price":"1.25"},
                {"sku":"dual","chip":"B24","quantity":2,"vcpu":16,"gib":24,"stock":2,"grant":True,"price":"2.10"},
                {"sku":"large","chip":"B48","quantity":1,"vcpu":16,"gib":48,"stock":1,"grant":True,"price":"2.90"},
                {"sku":"pending","chip":"B64","quantity":1,"vcpu":32,"gib":None,"stock":1,"grant":False,"price":"4.00"}],
            "max_seconds":14400}}


class Simulator:
    """Local transport with read-only inventory and a disposable allocation per session."""
    def __init__(self, protocol, now):
        self.protocol = protocol
        self.source = sample(protocol,now)
        self.calls = []
        self.session = None
        self.access_key = secrets.token_urlsafe(24)
        self.until = now+120
        self.created = None
        self.active = False

    def login(self, now):
        if self.protocol != "bundle" or now >= self.until:
            raise ValueError("模拟认证失败。")
        self.session = secrets.token_urlsafe(18)
        self.until = now+60
        return self.session, self.until

    def send(self, method, payload, credential, now):
        self.calls.append((method,deepcopy(payload)))
        if self.protocol == "per_card":
            if credential != self.access_key or now >= self.until:
                raise ValueError("模拟认证失败。")
            if method=="GET /catalog":
                return deepcopy(self.source)
            if method!="POST /allocate" or set(payload)!={"resource_type","gpu_selection","gpu_count","runtime_minutes"} or payload["resource_type"]!="gpu":
                raise ValueError("模拟平台拒绝参数。")
            row=next(r for r in self.source["resources"] if r["gpu"]==payload["gpu_selection"]
                     and r["count"]==payload["gpu_count"])
            if row["stock"] is not True or row["allowed"] is not True or self.created is not None:
                return {"ok":False}
            self.created="machine-"+secrets.token_hex(6)
            self.active=True
            return {"ok":True,"account":self.source["account"],"machine":self.created,
                    "hardware":deepcopy(row),"new":True}
        if not self.session or credential!=self.session or now>=self.until:
            raise ValueError("短期模拟会话已过期。")
        if method=="list":
            return deepcopy(self.source)
        data=self.source["data"]
        if method=="reserve" and set(payload)=={"package","ttl_seconds"}:
            package=next(p for p in data["packages"] if p["sku"]==payload["package"])
            if self.created is not None or not package["stock"] or package["grant"] is not True:
                return {"status":{"code":"UNAVAILABLE"}}
            self.created="node-"+secrets.token_hex(6)
            self.operation="op-"+secrets.token_hex(6)
            self.package=deepcopy(package)
            self.active=True
            return {"status":{"code":"QUEUED"},"data":{"operation":self.operation}}
        if method=="poll" and self.active and payload=={"operation":self.operation}:
            return {"status":{"code":"READY"},"data":{"node":self.created,"tenant":data["tenant"],
                    "operation":self.operation,"created_here":True,"spec":self.package}}
        raise ValueError("模拟平台拒绝参数。")

    def release(self,instance):
        if self.active and instance==self.created:
            self.calls.append(("release",{"instance":instance}))
            self.active=False
            return True
        return False
