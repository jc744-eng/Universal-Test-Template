"""Desktop-only AUP portal adapter. Never submit an undocumented REST write."""
import hashlib
import json
import re
import time
from datetime import datetime
from urllib.parse import urlsplit, parse_qs, unquote
from .deploy_spec import need, unique
from . import aup_readonly as ro, model_inventory as inventory

policy = None


def configure(path):
    """Local operator's reviewed site contract. No web-supplied permissions."""
    from pathlib import Path
    global policy
    p=Path(path).absolute()
    need(p.resolve()==p and p.is_file() and p.stat().st_nlink==1 and p.stat().st_size<16384)
    data=json.loads(p.read_bytes(),object_pairs_hook=unique)
    verify(data)
    policy=data


def integer(n):
    return type(n) is int and 0<n<=10**9


REQUIRED_POLICY = {"site","resource","accelerator","rate","expires","evidence",
     "hard_total","exclusive_default","status","stop_button","account_sha256","enforced_minutes"}
OPTIONAL_POLICY = {"count_on_complete","stop_confirm_button"}
STOP_BUTTONS = {"Stop Server","Stop My Server","Stop"}


def verify(d):
    from .attended import origin
    need(type(d) is dict and REQUIRED_POLICY<=set(d)<=(REQUIRED_POLICY|OPTIONAL_POLICY))
    need(origin(d["site"])==d["site"] and d["hard_total"] is True and d["exclusive_default"] is True
         and d["enforced_minutes"] is True and integer(d["rate"]) and type(d["expires"]) is int
         and d["expires"]>time.time() and re.fullmatch("[0-9a-f]{64}",d["account_sha256"]))
    need(all(ro.valid_label(d[k]) and len(d[k])<=200 for k in ("resource","accelerator","evidence","status","stop_button")))
    need(d["status"].upper() in {"ACTIVE","RUNNING"} and d["stop_button"] in STOP_BUTTONS)
    if "count_on_complete" in d:
        need(type(d["count_on_complete"]) is bool)
    if "stop_confirm_button" in d and d["stop_confirm_button"] is not None:
        need(type(d["stop_confirm_button"]) is str and ro.valid_label(d["stop_confirm_button"])
             and d["stop_confirm_button"] in STOP_BUTTONS)


def fingerprint(name):
    need(ro.valid_label(name) and len(name)<=256)
    return hashlib.sha256(name.encode()).hexdigest()


def coverage(site,card,quote,account):
    if not policy:
        return False
    try:
        verify(policy)
        return (site==policy["site"] and account==policy["account_sha256"]
                and all(policy[k]==card[k] for k in ("resource","accelerator"))
                and policy["expires"]>time.time()+quote["minutes"]*60+120
                and quote["cost"]==quote["minutes"]*policy["rate"])
    except Exception:
        return False


def identify(page):
    # The account is visible next to Logout in the signed-in navigation.
    logout=page.get_by_role("button", name="Logout",exact=True)
    try:
        logout.wait_for(timeout=3500)
    except Exception:
        logout=page.get_by_role("link", name="Logout",exact=True)
        logout.wait_for(timeout=1500)
    parent=logout.locator("xpath=ancestor::li[1]")
    label=parent.text_content().replace("Change Password","").strip()
    need(label.count("Logout")==1,"不能确认本人账号")
    return fingerprint(label.replace("Logout","").strip())


def share(aside,site):
    code=aside.locator("code:visible")
    if code.count()>=1:
        raw=code.first.inner_text().strip()
    else:
        text=aside.inner_text()
        m=re.search(re.escape(site)+r"/hub/spawn\?[^\s\"'<>]+",text)
        need(m is not None,"未能读取官网配置共享链接")
        raw=m.group(0)
    u=urlsplit(raw)
    need(u.scheme+"://"+u.netloc==site and u.path=="/hub/spawn" and not u.fragment)
    return parse_qs(u.query,keep_blank_values=True,strict_parsing=True)


PREVIEW=object()


def quote_text(text,minutes,budget):
    def extract(pattern):
        groups=re.findall(pattern,text)
        need(len(groups)==1,"官网报价格式不明确")
        return int(groups[0])
    cost=extract(r"Est\. cost:\s*([0-9]{1,9})\s*·")
    left=extract(r"Remaining:\s*(-?[0-9]{1,9})(?=\s|\?|$)")
    balance=extract(r"Quota:\s*([0-9]{1,9})(?!\.\d)(?=\s|Share|$)")
    if budget is PREVIEW:
        need(integer(minutes) and cost>0 and balance-cost==left,"官网预估费用与余额不一致")
        return dict(minutes=minutes,cost=cost,balance=balance)
    need(integer(minutes) and integer(budget) and cost>0 and balance-cost==left and left>=0 and cost<=budget,
         "余额、预估积分或个人预算不满足要求")
    return dict(minutes=minutes,budget=budget,cost=cost,balance=balance)


def same_mode(page,site):
    need(page.url.startswith(site+"/hub/spawn") and urlsplit(page.url).path=="/hub/spawn",
         "请在专用窗口打开官网资源选择页")


def identify_context(page, site):
    """Identify the signed-in account from `page`, falling back to read-only /hub/home if spawn hides the nav."""
    try:
        return identify(page)
    except Exception:
        p = home(page.context, site)
        try:
            return identify(p)
        finally:
            p.close()


def _spawn_panel(page):
    """Locate the visible launch/quote panel on /hub/spawn (supports <aside> and responsive/custom containers)."""
    aside = page.locator("aside:visible")
    if aside.count() == 1:
        return aside
    launch_btn = page.get_by_role("button", name="Launch Server", exact=True)
    if launch_btn.count() >= 1:
        for xp in (
            "xpath=ancestor::aside[1]",
            "xpath=ancestor::*[.//input[@type='number']][1]",
            "xpath=ancestor::form[1]",
        ):
            anc = launch_btn.first.locator(xp)
            if anc.count() == 1 and anc.is_visible():
                return anc
    return page.locator("body")


def _runtime_input(panel):
    rt = panel.locator("input.sidebar-runtime-input")
    if rt.count() == 1:
        return rt
    nums = panel.locator("input[type=number]:visible")
    if nums.count() == 1:
        return nums
    return rt


def _share_matches(parsed,card):
    if not ({"resource","accelerator"}<=set(parsed)<={"resource","accelerator","gpu_count"}):
        return False
    if parsed.get("resource")!=[card["resource"]] or parsed.get("accelerator")!=[card["accelerator"]]:
        return False
    if "gpu_count" in parsed and parsed["gpu_count"]!=["1"]:
        return False
    return True


def configure_card(page,site,card,minutes,budget,*,capacity_ack=False):
    from urllib.parse import quote
    same_mode(page,site)
    selector='input[type=radio][id="'+card["resource"]+'"]'
    target_url=(f"{site}/hub/spawn?resource={quote(str(card['resource']),safe='')}"
                f"&accelerator={quote(str(card['accelerator']),safe='')}")

    def _goto_target():
        page.goto(target_url,wait_until="domcontentloaded",timeout=15000)
        try:
            page.locator("code.sidebar-share-url, aside code:visible").first.wait_for(timeout=8000)
        except Exception:
            page.wait_for_timeout(1200)

    radio=page.locator(selector)
    if radio.count()!=1 or not radio.is_visible() or not radio.is_enabled():
        # Official AUP keeps collapsed category cards hidden in DOM; read-only ?resource=&accelerator=
        # natively expands the target group and selects both resource and accelerator without launching.
        _goto_target()
        radio=page.locator(selector)
    need(radio.count()==1 and radio.is_enabled(),"请在官网展开该运行环境所在分组，再获取报价")
    if not radio.is_checked():
        clicked=False
        try:
            radio.click(timeout=1500)
            clicked=True
        except Exception:
            card_box=radio.locator("xpath=ancestor::div[contains(@class,'resource-container')][1]")
            if card_box.count()==1 and card_box.is_visible():
                try:
                    card_box.click(timeout=2000)
                    clicked=True
                except Exception:
                    pass
            if not clicked:
                lbl=page.locator('label[for="'+card["resource"]+'"]')
                if lbl.count()==1 and lbl.is_visible():
                    lbl.click(timeout=2000)
                    clicked=True
        if not clicked or not radio.is_checked():
            _goto_target()
        else:
            page.wait_for_timeout(400)
    page.get_by_role("button",name="Launch Server",exact=True).first.wait_for(timeout=6000)
    aside=_spawn_panel(page)
    try:
        aside.locator("code:visible").first.wait_for(timeout=4000)
    except Exception:
        pass
    # Exact course + displayed name + single-card description, then verify the official share link.
    if not _share_matches(share(aside,site),card):
        options=aside.locator(".sidebar-gpu-card")
        found=[]
        for i in range(options.count()):
            item=options.nth(i)
            if item.locator(".sidebar-gpu-name").inner_text().strip()==card["name"]:
                found.append(item)
        if len(found)==1:
            try:
                found[0].click(timeout=2000)
            except Exception:
                gpu_rad=found[0].locator("input.sidebar-gpu-radio")
                gpu_rad.check(force=True,timeout=2000)
            page.wait_for_timeout(300)
        else:
            _goto_target()
            page.get_by_role("button",name="Launch Server",exact=True).first.wait_for(timeout=6000)
            aside=_spawn_panel(page)
    runtime=_runtime_input(aside)
    limits=[int(runtime.get_attribute(k)) for k in ("min","max","step")]
    lo,hi,step=limits
    need(integer(minutes) and 0<lo<=minutes<=hi and step>0 and (minutes-lo)%step==0,
         f"官网要求 {lo} 至 {hi} 分钟，步长 {step} 分钟")
    runtime.fill(str(minutes))
    runtime.blur()
    page.wait_for_timeout(450)
    return read_quote(page,site,card,minutes,budget,capacity_ack=capacity_ack)


def read_quote(page,site,card,minutes,budget,*,capacity_ack=False):
    same_mode(page,site)
    aside=_spawn_panel(page)
    gpu_cnt=aside.locator("#gpu-count")
    runtime=_runtime_input(aside)
    need(page.locator('input[type=radio][id="'+card["resource"]+'"]:checked').count()==1
         and _share_matches(share(aside,site),card)
         and (gpu_cnt.count()==0 or gpu_cnt.input_value()=="1")
         and runtime.input_value()==str(minutes),
         "官网的资源、卡数或时长与选择不一致")
    selected=aside.locator(".sidebar-gpu-card.selected:has(input.sidebar-gpu-radio:checked)")
    if selected.count()!=1:
        selected=aside.locator(".sidebar-gpu-card:has(input.sidebar-gpu-radio:checked)")
    if selected.count()==1:
        gpu=selected.locator(".sidebar-gpu-name").inner_text().strip()
        size=inventory.capacity({"description":selected.locator(".sidebar-gpu-desc").inner_text().strip()})
        need(size and size[0]==card["capacity"] and ro.valid_label(gpu) and len(gpu)<=120,"显卡容量变化")
        need(gpu==card["name"] or card["name"]==card["accelerator"],"官网显卡名称与目录不一致，已阻止申请")
    else:
        panel_text=aside.inner_text()
        need(card["name"] in panel_text,"官网未显示所选显卡名称，已阻止申请")
        gpu=card["name"]
    result=quote_text(aside.inner_text(),minutes,budget)
    button=aside.get_by_role("button",name="Launch Server",exact=True)
    full=page.get_by_text(re.compile(r"cluster at capacity|all gpu nodes.*busy|no available gpu",re.I))
    busy=any(x.is_visible() for x in full.all())
    changed=gpu!=card["name"]
    enabled=button.count()==1 and button.is_visible() and button.is_enabled()
    # A site-wide notice can coexist with a usable account-specific launch button.
    # Automated launches never acknowledge notices. The portal still decides admission.
    if changed:
        result["block_reason"]="gpu_changed"
    elif not enabled:
        result["block_reason"]="capacity" if busy else "disabled"
    elif busy:
        if budget is PREVIEW or capacity_ack is True:
            result["advisory_only"]=True
        else:
            result["block_reason"]="capacity"
    return dict(result,gpu=gpu,blocked="block_reason" in result)


def _session_datetime(value):
    need(type(value) is str and 19<=len(value)<=48,"会话时间不明确")
    try:
        return datetime.fromisoformat(value.replace("Z","+00:00"))
    except (OverflowError,ValueError,OSError):
        need(False,"会话时间不可核实")


def instant(value):
    d=_session_datetime(value)
    need(d.tzinfo is not None,"站点缺少会话时区，无法核实开机时间")
    try:
        return d.timestamp()
    except (OverflowError,ValueError,OSError):
        need(False,"会话时间不可核实")


def row_id(row):
    vals=[]
    for key in ("session_id","id"):
        if key in row and row[key] is not None:
            val=row[key]
            need(type(val) in (int,str) and not isinstance(val,bool),"会话标识异常")
            text=str(val)
            need(0<len(text)<=128 and ro.valid_label(text),"会话标识无效")
            vals.append(text)
    if len(vals)==2:
        need(vals[0]==vals[1],"会话标识冲突")
    return vals[0] if vals else None


def clear_detail(ctx):
    if ctx is not None:
        try:
            ctx._utt_last_stats=None
        except Exception:
            pass


def _store_detail(ctx,info):
    if ctx is not None:
        try:
            ctx._utt_last_stats=info
        except Exception:
            pass


def last_detail(ctx):
    return getattr(ctx,"_utt_last_stats",None) if ctx is not None else None


def _usage_response(page,site):
    """Only the Usage view's own response, bound to this exact page and signed-in user."""
    owner=identify(page)
    with page.expect_response(
            lambda r: r.url.startswith(site + "/hub/api/stats/me")
            and urlsplit(r.url).path == "/hub/api/stats/me"
            and r.request.method == "GET",
            timeout=5000) as info:
        page.get_by_role("button",name="Usage",exact=True).click()
    resp=info.value
    need(resp.status==200 and resp.frame==page.main_frame and page.url==site+"/hub/home")
    raw=ro.decode(resp.body())
    need(fingerprint(raw["username"])==owner and type(raw["total_sessions"]) is int
         and 0<=raw["total_sessions"]<2**53 and type(raw["recent_sessions"]) is list
         and raw.get("ok",True) is True and raw.get("success",True) is True)
    return owner,raw["total_sessions"],raw["recent_sessions"]


def _history_rows(total,rows,*,require_ended=False):
    """Display site clock values as such. Never infer an offset for session ownership."""
    recent=[]
    active=0
    for row in rows:
        need(type(row) is dict,"会话信息格式异常")
        start=_session_datetime(row.get("start_time"))
        finish=row.get("end_time")
        end=None if finish is None else _session_datetime(finish)
        status=row.get("status")
        need(isinstance(status,str),"会话状态不明确")
        status=status.upper()
        if end is None:
            need(not require_ended and status in {"ACTIVE","RUNNING"},"存在未核实的会话，请先在官网核实停机")
            active+=1
        else:
            need(status in {"COMPLETED","STOPPED","CANCELLED","FAILED"}
                 and (start.tzinfo is None)==(end.tzinfo is None) and start<=end,
                 "会话状态与结束时间不符")
        gpu=row.get("accelerator_type")
        label=gpu if isinstance(gpu,str) and ro.valid_label(gpu) and re.fullmatch(r"[\w .+:/()\-]{1,100}",gpu) else ""
        def display(d):
            if d is None: return None
            return d.isoformat(sep=" ",timespec="seconds") if d.tzinfo is None else d.timestamp()
        recent.append(dict(start=display(start),end=display(end),gpu=label,status=status))
    need(len(rows)<=total+active and (rows or not total),"用量记录缺失，无法确认会话状态")
    # Avoid ranking times on different clocks. Preserve the site's order if mixed.
    if len({type(row["start"]) for row in recent})==1:
        recent.sort(key=lambda row:row["start"],reverse=True)
    return recent[:20]


def usage_history(page,site,owner,*,require_ended=False):
    observed,total,rows=_usage_response(page,site)
    need(observed==owner==identify(page) and page.url==site+"/hub/home",
         "账号或页面已变化，请重新连接 AUP")
    return dict(count=total,recent=_history_rows(total,rows,require_ended=require_ended))


def inspect_stats(page,site,expected=None):
    """Strict UTC-comparable records only, for automatic ownership and stop checks."""
    owner,total,rows=_usage_response(page,site)
    active,complete,seen,seen_ids=[],[],set(),set()
    for row in rows:
        need(type(row) is dict,"会话信息格式异常")
        start,end,gpu,state=(row.get(k) for k in ("start_time","end_time","accelerator_type","status"))
        sid=row_id(row)
        when=instant(start)
        need(when not in seen and when<=time.time()+2,"会话时间重复或异常")
        seen.add(when)
        if sid is not None:
            need(sid not in seen_ids,"会话标识重复")
            seen_ids.add(sid)
        if end is None:
            need(state in ("ACTIVE","RUNNING","active","running") and ro.valid_label(gpu),"会话未结束或状态不明")
            active.append((start,gpu,state,sid))
        else:
            need(state in ("COMPLETED","STOPPED","CANCELLED","FAILED")
                 and when<=instant(end)<=time.time()+2,"会话状态与结束时间不符")
            complete.append((start,gpu,sid))
    # Support both sites that increment total_sessions on start and sites that increment on completion.
    need(len(complete)<=total and len(rows)<=total+len(active) and (rows or not total),
         "用量记录缺失，无法确认会话状态")
    if expected is not None:
        if len(expected)==2:
            matches=[item for item in complete if (item[0],item[1])==expected]
        else:
            matches=[item for item in complete if item==expected]
        need(len(matches)==1,"本场用量未确认结束")
    starts=frozenset(s for s,_,_ in complete)|frozenset(s for s,_,_,_ in active)
    info=dict(owner=owner,count=total,active=active,complete=complete,starts=starts)
    return info


def stats(page,site,expected=None):
    info=inspect_stats(page,site,expected)
    return info["owner"],info["count"],[(s,g,st) for s,g,st,_ in info["active"]]


def home(ctx,site):
    p=ctx.new_page()
    # Home can issue its own partial resource queries. It is never the selection tab.
    p._utt_quota_only=True
    try:
        p.goto(site+"/hub/home",wait_until="domcontentloaded",timeout=8000)
        need(p.url==site+"/hub/home")
        return p
    except Exception:
        p.close()
        raise


def stopped(ctx,site,expected=None):
    clear_detail(ctx)
    p=home(ctx,site)
    try:
        p.get_by_text("Stopped",exact=True).wait_for(timeout=4500)
        for label in STOP_BUTTONS:
            loc=p.get_by_role("button",name=label,exact=True)
            if hasattr(loc,"all"):
                need(not any(item.is_visible() for item in loc.all()),"官网仍显示停止按钮，不能确认已停机")
        info=inspect_stats(p,site,expected)
        need(not info["active"],"已有未确认结束的会话，不允许开机")
        _store_detail(ctx,info)
        return info["owner"],info["count"]
    finally:
        p.close()


def bind_session(record,owner,before,accelerator,since,status,*,count_on_complete=False,
                 prior_starts=None,expected_start=None,expected_id=None):
    user,count,active=record
    expected_count=before if count_on_complete else before+1
    need(owner==user and count==expected_count and len(active)==1,"无法确认本次唯一实例")
    entry=active[0]
    if len(entry)==3:
        start,gpu,state=entry
        sid=None
    else:
        start,gpu,state,sid=entry
    need(state==status and gpu==accelerator and type(start) is str,"本场显卡或实例状态未确认")
    when=instant(start)
    need(since-2<=when<=time.time()+2,"开机时间与本场不符")
    if prior_starts:
        prior_instants={instant(s) for s in prior_starts}
        need(start not in prior_starts and when not in prior_instants,"检测到既有会话，禁止误认或停机")
    if expected_start is not None:
        need(start==expected_start,"实例已变化，禁止操作")
        need(sid==expected_id,"实例标识已变化，禁止操作")
    elif expected_id is not None:
        need(sid==expected_id,"实例标识已变化，禁止操作")
    return start,sid


def binding(record,owner,before,accelerator,since,status,**kwargs):
    return bind_session(record,owner,before,accelerator,since,status,**kwargs)[0]


def locate_stop_button(page,label):
    btn=page.get_by_role("button",name=label,exact=True)
    btn.wait_for(timeout=4000)
    need(btn.count()==1 and btn.is_visible() and btn.is_enabled(),"无法唯一定位停机按钮")
    return btn


def locate_confirm_button(page,stop_button,confirm_button,pre_existing):
    dialogs=page.locator("[role=dialog]:visible, [role=alertdialog]:visible, dialog[open], .modal:visible, .confirm-modal:visible")
    deadline=time.monotonic()+4.5
    while time.monotonic()<deadline:
        if dialogs.count()>0:
            scoped=dialogs.get_by_role("button",name=confirm_button,exact=True)
            if scoped.count()==1 and scoped.first.is_visible() and scoped.first.is_enabled():
                return scoped.first
            if scoped.count()>1:
                need(False,"停机确认框出现多个同名按钮，已停止操作")
        elif confirm_button!=stop_button and not pre_existing:
            plain=page.get_by_role("button",name=confirm_button,exact=True)
            if plain.count()==1 and plain.first.is_visible() and plain.first.is_enabled():
                return plain.first
            if plain.count()>1:
                need(False,"页面出现多个同名停机确认按钮，已停止操作")
        page.wait_for_timeout(120)
    need(False,"未出现明确的停机二次确认按钮，请立即在官网手动核实并停机")


def match_lab(page,site,owner):
    from .attended import lab_url
    need(lab_url(page.url,site) and urlsplit(page.url).path.split("/")[3]=="lab" and fingerprint(unquote(urlsplit(page.url).path.split("/")[2]))==owner,
         "工作区账号或入口不同")
