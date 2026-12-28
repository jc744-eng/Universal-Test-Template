"""Resource selection and conservative, single-operation estimates. No network or billing."""
from dataclasses import asdict, dataclass
import re


class Rejected(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Rejected(message)


def integer(value, label, minimum=0, maximum=10**9):
    require(type(value) is int and minimum <= value <= maximum, label + "无效或未知。")
    return value


def name(value, label):
    require(type(value) is str and 0 < len(value) <= 96 and value.strip() == value
            and value.isprintable(), label + "无效。")
    return value


def money(value):
    # Keep wire prices as exact decimal strings. Do not accept binary floats, NaN or exponents.
    require(type(value) is str and re.fullmatch(r"(?:0|[1-9][0-9]{0,11})(?:[.][0-9]{1,6})?", value),
            "金额须为非负十进制字符串，最多 6 位小数。")
    whole, _, fraction = value.partition(".")
    return int(whole)*1_000_000 + int(fraction.ljust(6,"0"))


def show(units):
    return str(units // 1_000_000) + "." + f"{units % 1_000_000:06d}".rstrip("0").ljust(2,"0")


@dataclass(frozen=True)
class Offer:
    id: str
    gpu: str
    cards: int
    vcpu: int | None
    per_card_mib: int | None
    available: bool | None
    authorized: bool
    max_minutes: int

    def __post_init__(self):
        name(self.id, "规格编号")
        name(self.gpu, "GPU")
        integer(self.cards, "卡数", 1)
        integer(self.max_minutes, "时限", 1)
        if self.vcpu is not None:
            integer(self.vcpu, "核数", 1)
        if self.per_card_mib is not None:
            integer(self.per_card_mib, "显存", 1)
        require(self.available is None or type(self.available) is bool, "库存标志无效。")
        require(type(self.authorized) is bool, "权限标志无效。")


@dataclass(frozen=True)
class Demand:
    gpu: str
    vcpu: int
    cards: int
    min_mib: int
    minutes: int

    @classmethod
    def read(cls, data):
        require(type(data) is dict and set(data)==set(cls.__annotations__), "筛选字段缺失或不受支持。")
        if data["gpu"] != "":
            name(data["gpu"], "GPU 型号")
        for key in ("vcpu", "cards", "min_mib", "minutes"):
            integer(data[key], key, 1)
        return cls(**data)

    def reasons(self, offer):
        failures = []
        if not offer.authorized:
            failures.append("没有使用权限")
        if offer.available is not True:
            failures.append("已售罄" if offer.available is False else "库存未知")
        if self.gpu and offer.gpu != self.gpu:
            failures.append("型号不匹配")
        if self.cards != offer.cards:
            failures.append("卡数不符")
        if offer.vcpu is None or offer.vcpu < self.vcpu:
            failures.append("vCPU 未知或不足")
        if offer.per_card_mib is None or offer.per_card_mib < self.min_mib:
            failures.append("每卡显存未知或不足")
        if self.minutes > offer.max_minutes:
            failures.append("超出时限")
        return failures


def fresh(at, expires, now):
    for t in (at, expires, now):
        integer(t, "时间", 1, 10**12)
    require(at <= now < expires and expires-at <= 300, "观测时间异常或报价已过期。")


def estimate(demand, offer, terms, budget, now):
    """All durations in seconds. Fixed fees are explicit guaranteed per-job maxima."""
    require(not demand.reasons(offer), "所选规格已不可用或与需求不符。")
    require(type(terms) is dict and set(terms) == {
        "unit","version","rate","basis","period","minimum","startup","load","release",
        "storage","traffic","balance","at","expires","bounded"}, "计费依据不完整或包含未知费用。")
    require(terms["bounded"] is True, "费用上限无法保证。")
    fresh(terms["at"], terms["expires"], now)
    name(terms["version"], "报价版本")
    name(terms["unit"], "计费单位")
    require(type(budget) is dict and set(budget)=={"id","unit","limit","expires"}
            and budget["unit"] == terms["unit"], "预算字段缺失或计费单位不一致。")
    name(budget["id"], "预算编号")
    require(integer(budget["expires"], "预算期限", 1, 10**12)>now, "预算已过期。")
    require(terms["basis"] in ("card","bundle"), "未知计费方式。")
    seconds = demand.minutes * 60 + sum(integer(terms[k],k) for k in ("startup","load","release"))
    period = integer(terms["period"],"计费周期",1)
    minimum = integer(terms["minimum"],"起计时长")
    blocks = (max(minimum,seconds)+period-1)//period
    factor = offer.cards if terms["basis"]=="card" else 1
    compute = money(terms["rate"]) * blocks * factor
    total = compute + money(terms["storage"]) + money(terms["traffic"])
    require(total <= money(terms["balance"]), "余额不足。")
    require(total <= money(budget["limit"]), "预计上限超出预算。")
    return {"seconds":seconds, "periods":blocks, "factor":factor, "compute":show(compute),
            "upper":show(total), "valid_until":min(terms["expires"],budget["expires"])}


def inventory(adapter, now):
    rows, observed, expires = adapter.inventory(now)
    fresh(observed, expires, now)
    require(len({o.id for o in rows})==len(rows), "存在重复规格编号。")
    return {o.id:o for o in rows}, expires


def preview(adapter, demand, selection, budget, now):
    rows, deadline = inventory(adapter, now)
    require(name(selection,"规格") in rows, "找不到所选规格。")
    offer = rows[selection]
    require(not demand.reasons(offer), "规格不匹配，无权使用或已售罄。")
    terms = adapter.terms(offer, now)
    require(terms.get("unit")==adapter.unit, "平台计费单位不一致。")
    cost = estimate(demand, offer, terms, budget, now)
    cost["valid_until"] = min(cost["valid_until"], deadline, adapter.expires)
    return {"simulated":True, "platform":adapter.key, "subject":adapter.subject,
            "demand":asdict(demand), "offer":asdict(offer), "budget":dict(budget),
            "terms":dict(terms), "cost":cost, "request":adapter.request(offer,demand.minutes),
            "expires":cost["valid_until"]}


def confirm_simulation(adapter, plan, now):
    """Single-use sandbox receipt only. This path never authorizes a live launch."""
    require(adapter.simulated is True and plan["simulated"] is True and now < plan["expires"],
            "模拟会话或报价过期。")
    demand = Demand.read(plan["demand"])
    current = preview(adapter,demand,plan["offer"]["id"],plan["budget"],now)
    require(current == plan, "账号、规格或计费依据已改变，请重新报价。")
    result = adapter.allocate(current["request"], now)
    expected = plan["offer"]
    require(result["owned"] is True and result["subject"]==plan["subject"], "资源归属不明，暂停处理。")
    actual = result["actual"]
    matches = all(type(actual.get(k)) is type(expected[k]) and actual.get(k)==expected[k]
                  for k in ("id","gpu","vcpu","cards","per_card_mib"))
    free = actual.get("free_mib")
    if free is not None:
        matches = matches and type(free) is int and 0 <= free <= expected["per_card_mib"]
    # No inference in S2. End only the simulated allocation proven to belong to this request.
    released = adapter.release(result)
    require(released is True, "模拟释放未确认。")
    require(matches, "模拟分配与申请不符，已停止并释放本次模拟资源。")
    return {"simulated":True, "released":True, "inference":False, "charged":False,
            "operation":result["operation"],"instance":result["instance"],"actual":actual}
