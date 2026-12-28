"""Shared offline CLI / website entry point. Only the in-memory simulators are registered."""
from dataclasses import asdict
import json
import sys
import time

from .compute import Demand, Offer, Rejected, confirm_simulation, integer, inventory, money, name, preview, require
from .compute_fixtures import Simulator


def quote_fields(obj, scalars, containers=()):
    """Check the complete wire object before projecting any fields into an offer."""
    require(type(obj) is dict and obj.keys() == scalars.union(containers),
            "报价字段缺失或未知，无法确认费用。")
    require(all(not isinstance(obj[k], (dict, list)) for k in scalars),
            "报价字段结构异常，无法确认费用。")


class Offline:
    simulated=True
    def __init__(self, now):
        self.transport=Simulator(self.key,now)
        self.login(now)

    def bind(self,subject):
        name(subject,"模拟账号")
        require(getattr(self,"subject",subject)==subject,"身份已变更。")
        self.subject=subject

    def send(self, method, payload, now):
        require(now<self.expires,"模拟会话已过期。")
        return self.transport.send(method,payload,self.credential,now)

    def release(self, result):
        return self.transport.release(result["instance"])


class Card(Offline):
    key="per_card"
    unit="credit"
    label="AUP 字段模拟 · 按卡计时"
    fields={"gpu":"request","cards":"request","vcpu":"filter","per_card_mib":"filter","minutes":"request"}

    def login(self, now):
        self.credential=self.transport.access_key
        self.expires=self.transport.until

    def inventory(self, now):
        data=self.send("GET /catalog",{},now)
        quote_fields(data, {"ok","account","credits","at","until","version","max_minutes",
                            "minimum","startup","load","release","storage","traffic","bounded"},
                     {"rates","resources"})
        require(data["ok"] is True,"规格查询失败。")
        require(type(data["resources"]) is list and type(data["rates"]) is dict,"按卡目录结构异常。")
        gpus = set()
        for row in data["resources"]:
            quote_fields(row, {"gpu","count","cores","mib","stock","allowed"})
            gpus.add(name(row["gpu"],"GPU"))
        require(data["rates"].keys() <= gpus, "存在无法关联到规格的费率。")
        for rate in data["rates"].values():
            money(rate)
        self.bind(data["account"])
        self.raw=data
        return [Offer(r["gpu"]+"-"+str(r["count"]),r["gpu"],r["count"],r["cores"],r["mib"],
                      r["stock"],r["allowed"],data["max_minutes"]) for r in data["resources"]],data["at"],data["until"]

    def terms(self, offer, now):
        d=self.raw
        require(offer.gpu in d["rates"], "所选规格缺少费率。")
        return {"unit":"credit","rate":d["rates"][offer.gpu],"basis":"card","period":60,
                "balance":d["credits"],"expires":d["until"],**{k:d[k] for k in
                ("at","version","minimum","startup","load","release","storage","traffic","bounded")}}

    def request(self, offer, minutes):
        return {"resource_type":"gpu","gpu_selection":offer.gpu,"gpu_count":offer.cards,"runtime_minutes":minutes}

    def allocate(self, payload, now):
        data=self.send("POST /allocate",payload,now)
        require(data.get("ok") is True and not data.get("error"),"模拟申请失败。")
        r=data.get("hardware")
        actual = {"id":str(r.get("gpu"))+"-"+str(r.get("count")), "gpu":r.get("gpu"),
                  "cards":r.get("count"),"vcpu":r.get("cores"),"per_card_mib":r.get("mib"),
                  "free_mib":r.get("free_mib")} if type(r) is dict else {}
        return {"instance":name(data["machine"],"实例"),"operation":None,"owned":data["new"],
                "subject":data["account"],"actual":actual}


class Bundle(Offline):
    key="bundle"
    unit="CNY"
    label="固定套餐模拟 · 分时段计费"
    fields={"gpu":"filter","cards":"filter","vcpu":"filter","per_card_mib":"filter","minutes":"request"}

    def login(self, now):
        self.credential,self.expires=self.transport.login(now)

    def call(self,method,payload,now,status="READY"):
        response=self.send(method,payload,now)
        if method == "list":
            quote_fields(response, set(), {"status","data"})
            quote_fields(response["status"], {"code"})
        require(response["status"]["code"]==status and not response.get("error"),"套餐服务业务状态异常。")
        return response["data"]

    @staticmethod
    def spec(row):
        memory=row["gib"]
        return {"id":row["sku"],"gpu":row["chip"],"cards":row["quantity"],"vcpu":row["vcpu"],
                "per_card_mib":None if memory is None else integer(memory,"GiB",1)*1024}

    def inventory(self, now):
        data=self.call("list",{},now)
        quote_fields(data, {"tenant","sampled","valid","version","max_seconds"},
                     {"wallet","billing","packages"})
        quote_fields(data["wallet"], {"unit","funds"})
        quote_fields(data["billing"], {"quantum","minimum","warmup","load","grace","disk","egress","bounded"})
        require(type(data["packages"]) is list, "套餐目录结构异常。")
        for package in data["packages"]:
            quote_fields(package, {"sku","chip","quantity","vcpu","gib","stock","grant","price"})
        self.bind(data["tenant"])
        self.raw=data
        rows=[]
        for row in data["packages"]:
            stock=row["stock"]
            rows.append(Offer(**self.spec(row),available=None if stock is None else integer(stock,"库存")>0,
                              authorized=row["grant"],max_minutes=integer(data["max_seconds"],"时限",60)//60))
        return rows,data["sampled"],data["valid"]

    def terms(self, offer, now):
        d=self.raw
        b=d["billing"]
        package=next(p for p in d["packages"] if p["sku"]==offer.id)
        return {"unit":d["wallet"]["unit"],"version":d["version"],"balance":d["wallet"]["funds"],
                "rate":package["price"],"basis":"bundle","period":b["quantum"],"minimum":b["minimum"],
                "startup":b["warmup"],"load":b["load"],"release":b["grace"],"storage":b["disk"],
                "traffic":b["egress"],"bounded":b["bounded"],"at":d["sampled"],"expires":d["valid"]}

    def request(self, offer, minutes):
        return {"package":offer.id,"ttl_seconds":minutes*60}

    def allocate(self, payload, now):
        job=self.call("reserve",payload,now,"QUEUED")
        operation=name(job["operation"],"操作编号")
        data=self.call("poll",{"operation":operation},now)
        require(data["operation"]==operation and operation!=data["node"],"操作与实例关联异常。")
        try:
            actual=self.spec(data["spec"])
        except (KeyError,TypeError,Rejected):
            actual={}
        return {"operation":operation,"instance":name(data["node"],"实例"),"owned":data["created_here"],
                "subject":data["tenant"],"actual":{**actual,"free_mib":data.get("free_mib")}}


ADAPTERS={a.key:a for a in (Card,Bundle)}


def platforms():
    return {k:{"label":a.label,"unit":a.unit,"fields":{**a.fields,"free_mib":"display",
                **dict.fromkeys(("ram","system_disk","data_disk","region","billing_mode"),"unknown")}}
            for k,a in ADAPTERS.items()}


def run(data,now=None):
    now=int(time.time()) if now is None else now
    require(type(data) is dict,"仅接受 JSON 对象。")
    fields={"platform","demand"}
    listing=set(data)==fields
    require(listing or set(data)==fields|{"selection","budget"},"请求字段无效。")
    key=name(data["platform"],"模拟协议")
    require(key in ADAPTERS,"仅支持明确列出的离线模拟协议。")
    demand=Demand.read(data["demand"])
    adapter=ADAPTERS[key](now)
    if listing:
        rows,deadline=inventory(adapter,now)
        return adapter,{"simulated":True,"platform":key,"subject":adapter.subject,
                        "expires":min(deadline,adapter.expires),
                        "offers":[{**asdict(o),"reasons":demand.reasons(o)} for o in rows.values()]}
    budget=data["budget"]
    require(type(budget) is dict and set(budget)=={"id","limit","unit","expires"},"预算无效。")
    return adapter,preview(adapter,demand,data["selection"],budget,now)


def unique(pairs):
    obj=dict(pairs)
    require(len(obj)==len(pairs),"重复字段。")
    return obj


def main(argv):
    try:
        require(len(argv) in (1,2) and (len(argv)==1 or argv[1]=="--simulate"),"请输入 JSON，可选 --simulate。")
        data=json.loads(argv[0],object_pairs_hook=unique)
        adapter,plan=run(data)
        result={"preview":plan}
        if len(argv)==2:
            require("request" in plan,"模拟分配前请明确选择规格。")
            result["receipt"]=confirm_simulation(adapter,plan,int(time.time()))
        print(json.dumps(result,ensure_ascii=True))
        return 0
    except (KeyError,TypeError,ValueError,StopIteration,OverflowError,RecursionError) as exc:
        print(json.dumps({"error":str(exc) if isinstance(exc,Rejected) else "请求或模拟响应无效。"}))
        return 2


if __name__=="__main__":
    sys.exit(main(sys.argv[1:]))
