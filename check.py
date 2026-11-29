#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
定投补仓信号检查（14:25 / 14:50 决策时点口径）

规则（与飞飞手写纪律一致）：
  基准 = 最近 252 个完整收盘里的最高收盘价（52 周滚动高）
  当前值：
    · A股（中证A500）—— 交易时段内取「当时最新价」，也就是 14:25 / 14:50 的盘中价，
      盘中价未收盘、会变，这是飞飞明确要求的：做决定时点看当时的数。
      收盘后跑则取当日收盘价。
    · 纳斯达克100 —— 美股在北京时间 14:25 时尚未开盘，能拿到的最新值就是
      「今日凌晨那次收盘」，即隔夜收盘价，本身已是最新，不存在替代方案。
  回撤 = (基准 - 当前值) / 基准
  只补「当日首次跌破且尚未消化」的档位；反弹站上该档则该档复活；回撤归零全档复位
  每只标的月度封顶；额度按自然月自动重置
输出：Markdown 摘要 + 可选推送（Server酱 / PushPlus / Bark / Telegram）
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)
TODAY = NOW.strftime("%Y-%m-%d")
def _find_state():
    """state.json 可能和脚本同目录（仓库根目录），也可能在脚本上一级（scripts/ 布局）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, os.path.dirname(here)):
        p = os.path.join(d, "state.json")
        if os.path.exists(p):
            return p
    return os.path.join(here, "state.json")


STATE_PATH = _find_state()
ROOT = os.path.dirname(STATE_PATH)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

TARGETS = [
    {
        "key": "a500", "label": "中证A500", "fund": "022459", "cap": 400,
        "levels": [(6, 100), (12, 100), (20, 200), (30, 200), (40, 200)],
        # 东财在 GitHub Actions 里基本取不到数（被限流/不可达），只留新浪源，避免每次多一条噪音告警
        "prefer": "sina", "em": None, "sina": ("cn", "sh000510"),
        "tx": ("cn", "sh000510"),   # 腾讯日线备份源（新浪挂了也能取数）
        # 交易时段内用实时价（14:25 / 14:50 的当时价），不用昨天收盘价
        "live": "sh000510",
    },
    {
        # 注意：东财 secid=100.NDX 返回的其实是「纳斯达克综合指数(IXIC)」的数值
        # （2026-11-20 收 22617.73，与新浪 .IXIC 完全一致），不是纳斯达克100。
        # 纳斯达克100 用新浪 .NDX：2026-11-20 收 25028.98，同期 QQQ 608.45，
        # NDX/QQQ≈41.1，与真实指数关系吻合。故本标的只用新浪源。
        "key": "ndx", "label": "纳斯达克100", "fund": "019172", "cap": 40,
        "levels": [(25, 10), (30, 10), (35, 10), (40, 10)],
        "prefer": "sina", "em": None, "sina": ("us", ".NDX"),
        "tx": ("us", "usNDX"),      # 腾讯日线备份源
    },
]
LOOKBACK = 252
REBOUND = 1.0      # 反弹超过该档 1.00 个百分点 → 该档复活
NEWHIGH = 0.20     # 回撤回落到 0.20% 以内 → 视为创新高，全档复位

# 纳指双轨定投（取代 019172 旧手动档位）
# 单轨=南方016452 每日10；回撤≥15% 开双轨（再加摩根019172 每日10，走子弹）；
# 回撤≤10% 关双轨；10%–15% 为滞回带，维持原状态。
# _price 由 52 周高算出；开关由飞飞本人在支付宝操作，脚本只算状态并推送提醒。
DUAL = {
    "key": "ndx", "label": "摩根纳斯达克100", "fund": "019172",
    "openDD": 15, "closeDD": 10, "daily": 10, "source": "补仓子弹（余额宝）",
}

# 五只定投基金（路线A：取净值显示在页面，供止盈参考）
FUNDS = [
    ("022459", "易方达中证A500"),
    ("017641", "摩根标普500"),
    ("016452", "南方纳指100"),
    ("002849", "金信智能中国2025"),
    ("012733", "易方达人工智能"),
    ("019172", "摩根纳斯达克100"),  # 双轨用
]


def http_get(url, referer=None, timeout=25, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": referer or "https://finance.sina.com.cn",
                "Accept": "*/*",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + 2 * i)
    raise RuntimeError("fetch failed: %s (%s)" % (url, last))


def closes_em(secid):
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           "secid=%s&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0"
           "&beg=%s&end=20500101" % (secid, (NOW - timedelta(days=760)).strftime("%Y%m%d")))
    d = json.loads(http_get(url, "https://quote.eastmoney.com/"))
    rows = d["data"]["klines"]
    out = []
    for s in rows:
        p = s.split(",")
        out.append((p[0], float(p[1])))
    return out


def closes_sina(kind, code):
    if kind == "cn":
        url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=520" % code)
        raw = http_get(url)
        rows = json.loads(raw)
        return [(r["day"], float(r["close"])) for r in rows]
    url = ("https://stock.finance.sina.com.cn/usstock/api/jsonp.php/x/"
           "US_MinKService.getDailyK?symbol=%s&___qn=3" % urllib.parse.quote(code))
    raw = http_get(url)
    m = re.search(r"\((\[.*\])\)\s*$", raw, re.S)
    if not m:
        m = re.search(r"\((\[.*\])\)", raw, re.S)
    rows = json.loads(m.group(1))
    return [(r["d"], float(r["c"])) for r in rows]


def closes_tencent(kind, code):
    """腾讯日线（收盘价）：新浪挂了时的备份源。
    A股用 fqkline，美股用 usfqkline；返回 [(日期, 收盘价)]。
    K 线数组第 3 项（索引 2）是收盘价。"""
    api = "fqkline" if kind == "cn" else "usfqkline"
    url = ("https://web.ifzq.gtimg.cn/appstock/app/%s/get?param=%s,day,,,320,qfq"
           % (api, code))
    d = json.loads(http_get(url, "https://gu.qq.com"))
    node = (d.get("data") or {}).get(code) or {}
    arr = node.get("day") or node.get("qfqday") or []
    return [(r[0], float(r[2])) for r in arr if len(r) >= 3]


def get_fund_nav(code):
    """从东财 pingzhongdata 获取基金单位净值（dwjz/gsz）。
    返回 {dwjz, gsz, jzrq, gztime} 或 None。
    """
    url = "http://fund.eastmoney.com/pingzhongdata/%s.js" % code
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Referer": "http://fund.eastmoney.com/", "Accept": "*/*",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("utf-8", "ignore")
        # Data_netWorthTrend = [{"x": ts, "y": nav, "equity": ...}, ...]
        m = re.search(r'var Data_netWorthTrend\s*=\s*(\[.*?\])\s*;', raw, re.S)
        if not m:
            return None
        arr = json.loads(m.group(1))
        if not arr:
            return None
        last = arr[-1]
        return {"dwjz": last.get("y"), "gsz": last.get("gsz"), "jzrq": last.get("x")}
    except Exception:  # noqa: BLE001
        return None


def drop_today(rows):
    """14:30 检查时当天这根 K 线还没收盘，必须丢掉（历史序列只用完整收盘）"""
    return [r for r in rows if r[0] != TODAY]


def quote_tencent(code):
    """A股实时行情（腾讯，GBK）。

    腾讯接口无 Referer 限制、GitHub 海外 IP 也能取到，是首选源。
    返回 {price, date, time, name} 或 None。
    """
    url = "https://qt.gtimg.cn/q=%s" % code
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Referer": "https://gu.qq.com", "Accept": "*/*",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("gbk", "ignore")
        body = raw.split('"')[1] if '"' in raw else ""
        f = body.split("~")
        if len(f) < 31 or not f[3]:
            return None
        price = float(f[3])
        stamp = f[30]                       # 20261127161421
        if len(stamp) < 14:
            return None
        date = "%s-%s-%s" % (stamp[:4], stamp[4:6], stamp[6:8])
        tm = "%s:%s:%s" % (stamp[8:10], stamp[10:12], stamp[12:14])
        return {"name": f[1], "price": price, "date": date, "time": tm}
    except Exception:  # noqa: BLE001
        return None


def quote_cn(code):
    """A股实时行情（新浪，GBK 编码）。新浪要求 Referer=sina，海外/无 Referer 会 403，
    仅作腾讯取不到时的备用。返回 {price, date, time, name} 或 None。"""
    url = "https://hq.sinajs.cn/list=%s" % code
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Referer": "https://finance.sina.com.cn",
            "Accept": "*/*",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("gbk", "ignore")
        body = raw.split('"')[1]
        f = body.split(",")
        if len(f) < 32 or not f[3]:
            return None
        return {"name": f[0], "price": float(f[3]), "date": f[30], "time": f[31]}
    except Exception:  # noqa: BLE001
        return None


def is_trading_a(price_date, price_time):
    """这笔行情是不是「今天、盘中」（9:30-11:30 / 13:00-15:00）"""
    if price_date != TODAY:
        return False
    try:
        m = int(price_time[:2]) * 60 + int(price_time[3:5])
    except ValueError:
        return False
    return (9 * 60 + 30) <= m <= 11 * 60 + 30 or 13 * 60 <= m <= 15 * 60


def today_closed():
    """今天的 A 股收盘是不是已经出来了（周末或 15:00 之后）"""
    return NOW.weekday() >= 5 or (NOW.hour * 60 + NOW.minute) >= 15 * 60


def stats(rows, live=None, drop_now=None):
    """
    live = (price, date, kind, hhmm) —— 交易时段用当时最新价替换「当前值」。
    52 周高永远只用完整收盘序列计算（盘中价不进历史窗口）。
    """
    if drop_now is None:
        drop_now = not today_closed()
    rows = sorted(rows)
    if drop_now:
        rows = drop_today(rows)
    win = rows[-LOOKBACK:]
    hi_date, hi = max(win, key=lambda x: x[1])
    cur_date, cur = rows[-1]
    kind, hhmm = "close", ""
    if live:
        cur, cur_date, kind, hhmm = live
    dd = (hi - cur) / hi * 100.0
    return {
        "n": len(win), "high": hi, "high_date": hi_date,
        "cur": cur, "cur_date": cur_date, "dd": dd,
        "quote": kind, "quote_time": hhmm,
    }


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(st):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def write_data_json(state):
    """给工作台页面（GitHub Pages 同仓库）看的只读数据：收盘、52 周高、回撤、下一档、本月额度。"""
    snap = state.get("snapshot", {})
    sts = state.get("targets", {})
    out = {"generated": NOW.strftime("%Y-%m-%d %H:%M UTC"),
           "lastRun": state.get("lastRun", ""),
           "navs": state.get("navs", {}),
           "targets": {}}
    for t in TARGETS:
        key = t["key"]
        s = snap.get(key)
        st = sts.get(key, {})
        if not s:
            continue
        nxt, nxt_price, drop = None, None, None
        for lv, amt in t["levels"]:
            if lv not in (st.get("consumed") or []):
                nxt = lv
                nxt_price = round(s["high"] * (1 - lv / 100.0), 2)
                drop = round((s["close"] - nxt_price) / s["close"] * 100.0, 2)
                break
        out["targets"][key] = {
            "label": t["label"], "fund": t["fund"],
            "asOf": s["asOf"], "close": s["close"],
            "high": round(s["high"], 2), "highDate": s.get("highDate", ""),
            "dd": round(s["dd"], 2),
            "quote": s.get("quote", "close"), "quoteTime": s.get("quoteTime", ""),
            "live": bool(s.get("live")),
            "next": nxt, "nextPrice": nxt_price, "dropToNext": drop,
            "used": st.get("used", 0), "cap": t["cap"],
            "consumed": st.get("consumed") or [],
        }
        if s["asOf"] > out.get("asOf", ""):
            out["asOf"] = s["asOf"]
    path = os.path.join(ROOT, "data.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except OSError as e:
        print("WARN: 写 data.json 失败: %s" % e)
        return None
    return path


def ensure(state, key):
    st = state.setdefault("targets", {}).setdefault(
        key, {"consumed": [], "used_month": "", "used": 0})
    st.setdefault("consumed", [])
    st.setdefault("used_month", "")
    st.setdefault("used", 0)
    return st


def dual_eval(cur_dd, prev_state):
    """滞回状态机：回撤≥openDD 开双轨；≤closeDD 关双轨；中间维持原状态。"""
    if cur_dd is None:
        return {"state": prev_state, "changed": False, "cur": None,
                "should": "", "openDD": DUAL["openDD"], "closeDD": DUAL["closeDD"]}
    if cur_dd >= DUAL["openDD"]:
        target, should = "double", "开双轨"
    elif cur_dd <= DUAL["closeDD"]:
        target, should = "single", "关双轨"
    else:
        target, should = prev_state, "维持%s" % ("双轨" if prev_state == "double" else "单轨")
    return {"state": target, "changed": target != prev_state, "cur": round(cur_dd, 2),
            "should": should, "openDD": DUAL["openDD"], "closeDD": DUAL["closeDD"]}


def main():
    state = load_state()
    alerts, lines, warns, blocked = [], [], [], []
    dual_cur_dd = None   # 纳指当前回撤，供循环外推进双轨状态

    navs = state.setdefault("navs", {})
    for t in TARGETS:
        key = t["key"]
        is_dual = (key == DUAL["key"])  # 纳指已改双轨定投，退出旧手动档位逻辑
        st = ensure(state, key)
        if st["used_month"] != TODAY[:7]:
            st["used_month"] = TODAY[:7]
            st["used"] = 0

        order = []
        for n in (t.get("prefer"), "sina", "tx", "em"):
            if t.get(n) and n not in order:
                order.append(n)

        # 交易时段：用「现在这一刻」的价格判断，而不是昨天收盘
        # 腾讯优先（海外 IP 可达），新浪备用（需 sina Referer，海外常 403）
        live = None
        if t.get("live"):
            q = quote_tencent(t["live"]) or quote_cn(t["live"])
            print("[quote] %s: %s" % (t["label"], "取数失败" if not q else
                                      "%.2f @ %s %s" % (q["price"], q["date"], q["time"])))
            if q and q["date"] == TODAY:
                if is_trading_a(q["date"], q["time"]):
                    live = (q["price"], q["date"], "intraday", q["time"][:5])
                else:
                    live = (q["price"], q["date"], "close", "")
            elif q and not q["date"]:
                warns.append("%s: 实时行情返回空" % t["label"])

        got = {}
        for name in order:
            try:
                if name == "em":
                    rows = closes_em(t["em"])
                elif name == "tx":
                    rows = closes_tencent(*t["tx"])
                else:
                    rows = closes_sina(*t["sina"])
                got[name] = stats(rows, live)
            except Exception as e:  # noqa: BLE001
                warns.append("%s: %s 源取数失败（%s）" % (t["label"], name, str(e)[:60]))

        if not got:
            lines.append("| %s | 取数失败 | - | - | - |" % t["label"])
            continue

        pref = t.get("prefer") if t.get("prefer") in got else sorted(got)[0]
        s = got[pref]
        dd = s["dd"]
        conflict = False
        # 多源交叉核对：任一备份源与主源回撤相差过大就不发信号，请人工核对
        for name, other in got.items():
            if name == pref:
                continue
            if abs(other["dd"] - dd) > 0.5:
                conflict = True
                warns.append("%s 多源回撤相差 %.2f 个百分点（%s %.2f%% vs %s %.2f%%），本次不发信号，请人工核对"
                             % (t["label"], abs(other["dd"] - dd), pref, dd, name, other["dd"]))

        # 快照先写（双轨/manual 都要），后面状态推进不影响它
        state.setdefault("snapshot", {})[key] = {
            "asOf": s["cur_date"], "close": round(s["cur"], 2),
            "high": round(s["high"], 2), "highDate": s["high_date"],
            "dd": round(dd, 2), "src": pref,
            "quote": s["quote"], "quoteTime": s["quote_time"],
            "live": bool(live),
        }

        # 纳指已改双轨定投：退出手动档位，只记录回撤供状态机推进
        if is_dual:
            dual_cur_dd = dd
            de = dual_eval(dd, (state.get("dual") or {}).get("state", "single"))
            lines.append("| %s | %.2f%% | 双轨定投：%s（%s） | - | 开≥%d%% / 关≤%d%% |"
                         % (t["label"], dd, "双轨" if de["state"] == "double" else "单轨",
                            de["should"], DUAL["openDD"], DUAL["closeDD"]))
            continue

        # 创新高 → 全档复位
        if dd <= NEWHIGH and st["consumed"]:
            st["consumed"] = []
            lines.append("| %s | %.2f%% | 创新高，全档已复位 | - | - |" % (t["label"], dd))
            continue

        # 反弹站上浅档 → 该档复活
        for lv in [x for x in t["levels"] if x[0] in st["consumed"]]:
            if dd < lv[0] - REBOUND:
                st["consumed"].remove(lv[0])

        nxt = None
        for lv, amt in t["levels"]:
            if dd >= lv and lv not in st["consumed"]:
                nxt = (lv, amt)
                break

        intraday = s["quote"] == "intraday"
        if nxt and not conflict:
            lv, amt = nxt
            room = max(0, t["cap"] - st["used"])
            if room <= 0:
                # 跌破档位但本月额度已满：明确记下来，推送/页面都提示要等月初
                blocked.append({"label": t["label"], "fund": t["fund"], "level": lv,
                                "dd": dd, "used": st["used"], "cap": t["cap"],
                                "intraday": intraday, "quoteTime": s["quote_time"]})
                lines.append("| %s | %.2f%% | 已跌破 %d%% 档，但本月 %d/%d 已满 | - | 需等下月初 |"
                             % (t["label"], dd, lv, st["used"], t["cap"]))
            else:
                real = min(amt, room)
                month_used_before = st["used"]
                st["consumed"].append(lv)
                st["used"] += real
                alerts.append({
                    "label": t["label"], "fund": t["fund"], "level": lv,
                    "amount": real, "dd": dd, "room": room - real,
                    "roomBefore": room, "cap": t["cap"], "monthUsed": month_used_before,
                    "intraday": intraday, "quoteTime": s["quote_time"],
                })
                lines.append("| %s | %.2f%% | **触发 %d%% 档** | %d 元 | 本月剩 %d/%d |"
                             % (t["label"], dd, lv, real, t["cap"] - st["used"], t["cap"]))
        else:
            gap_txt = "-"
            for lv, _ in t["levels"]:
                if lv not in st["consumed"]:
                    lv_price = s["high"] * (1 - lv / 100.0)
                    gap_txt = ("%d%% 档还差 %.0f 点（再跌 %.2f%%）"
                               % (lv, s["cur"] - lv_price,
                                  (s["cur"] - lv_price) / s["cur"] * 100.0))
                    break
            lines.append("| %s | %.2f%% | 无信号 | - | %s |" % (t["label"], dd, gap_txt))

    # 推进双轨状态机（循环外，已有纳指回撤）
    dual_info = None
    if dual_cur_dd is not None:
        dprev = state.get("dual") or {"state": "single", "since": ""}
        dual_info = dual_eval(dual_cur_dd, dprev.get("state", "single"))
        if dual_info["changed"]:
            dual_info["since"] = TODAY
        else:
            dual_info["since"] = dprev.get("since", "")
        state["dual"] = {"state": dual_info["state"], "since": dual_info["since"],
                         "dd": dual_info["cur"], "changed": dual_info["changed"]}

    # 取五只定投基金的单位净值（路线A：显示在页面，供止盈参考）
    for code, name in FUNDS:
        nav = get_fund_nav(code)
        if nav:
            navs[code] = dict(nav, name=name)
            print("[nav] %s(%s): 净值 %s @ %s" % (name, code, nav.get("dwjz"), nav.get("jzrq")))
        else:
            print("[nav] %s(%s): 取净值失败" % (name, code))

    state["lastRun"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
    if alerts:
        state["lastSignalDate"] = TODAY   # 当天推过补仓信号，14:50 日报就不再重复推
    save_state(state)
    write_data_json(state)

    head = "### 补仓信号检查 · %s %s\n\n" % (TODAY, NOW.strftime("%H:%M"))
    snaps = state.get("snapshot") or {}
    intra = [t["label"] for t in TARGETS
             if (snaps.get(t["key"]) or {}).get("quote") == "intraday"]
    if intra:
        head += ("> %s 用的是**盘中实时价**（%s，未收盘、会变）；其余为隔夜收盘价。\n\n"
                 % ("、".join(intra), NOW.strftime("%H:%M")))
    if alerts:
        head += "**今日有加仓信号：" + "；".join(
            "%s 跌破 %d%% 档，可补 %d 元" % (a["label"], a["level"], a["amount"]) for a in alerts
        ) + "**\n\n"
        head += "> 15:00 前下单按今日净值。补完记得在 `state.json` 里已自动记账，不用再改。\n\n"
        if any(a["intraday"] for a in alerts):
            head += ("> 注意：这是**盘中未收盘价**触发的。若尾盘拉回档位上方，本次补仓会占掉这一档，"
                     "下次真跌破时该档已消化、不能补。想规避就等 14:50 那次确认。\n\n")
    else:
        head += "**今日无加仓信号** —— 按纪律：不动手。\n\n"
    if blocked:
        head += "**已跌破但本月额度已满（需等下月初）：**\n\n"
        for b in blocked:
            head += "- %s 跌破 %d%% 档（回撤 %.2f%%），本月 %d/%d 已满，不补。\n" % (
                b["label"], b["level"], b["dd"], b["used"], b["cap"])
        head += "\n"
    if dual_info and dual_info["changed"]:
        head += ("**纳指双轨状态切换：%s** —— 回撤 %.2f%%，%s。请去支付宝%s（%s 每日 %d 元，走%s）；"
                 "处理完在工作台点确认。\n\n"
                 % ("双轨" if dual_info["state"] == "double" else "单轨",
                    dual_info["cur"], dual_info["should"],
                    "开启" if dual_info["state"] == "double" else "暂停",
                    DUAL["fund"], DUAL["daily"], DUAL["source"]))

    table = "| 标的 | 当前回撤 | 状态 | 该补 | 备注 |\n|---|---|---|---|---|\n" + "\n".join(lines) + "\n"
    foot = "\n以上为个人纪律执行提醒与信息整理，不构成投资建议，市场有风险，投资需谨慎。\n"
    if warns:
        foot = "\n**提醒**\n" + "\n".join("- " + w for w in warns) + "\n" + foot

    report = head + table + foot
    print(report)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(report)

    # 推送：有信号 / 有"跌破但额度满" / 强制 ALWAYS_NOTIFY / 每天固定日报(DAILY_BRIEF=1)
    # DAILY_BRIEF 由 workflow 在 14:50 那次 cron 传入；14:25 那次不传，只在有信号时推。
    # 若当天已推过补仓信号，日报跳过，避免"日报无信号"和补仓信号自相矛盾。
    daily = os.environ.get("DAILY_BRIEF") == "1" and state.get("lastSignalDate") != TODAY
    dual_changed = bool(dual_info and dual_info["changed"])
    should_push = (bool(alerts) or bool(blocked) or dual_changed or daily
                   or os.environ.get("ALWAYS_NOTIFY") == "1")
    if should_push:
        push(push_title(alerts, blocked, daily, dual_info),
             push_body(alerts, state, warns, blocked, daily, dual_info))
    return 0


def push_title(alerts, blocked=None, daily=False, dual_info=None):
    blocked = blocked or []
    if alerts:
        t = "需要补仓：" + "、".join("%s %d元" % (a["label"], a["amount"]) for a in alerts)
        return t[:32]
    if blocked:
        return ("跌破但额度已满：" + "、".join(b["label"] for b in blocked))[:32]
    if dual_info and dual_info["changed"]:
        return ("纳指改%s：去支付宝%s摩根" % (
            "双轨" if dual_info["state"] == "double" else "单轨",
            "开" if dual_info["state"] == "double" else "停"))[:32]
    if daily:
        return "定投日报 %s：今日无信号" % NOW.strftime("%m-%d")
    return "定投检查 %s：今日无信号" % NOW.strftime("%m-%d")


def push_body(alerts, state, warns, blocked=None, daily=False, dual_info=None):
    """手机上看的一段话，不搬表格。"""
    blocked = blocked or []
    out = []
    if alerts:
        out.append("## 今天要补")
        out.append("")
        for a in alerts:
            when = "（%s 盘中，未收盘）" % a["quoteTime"] if a.get("intraday") else ""
            out.append("**%s（%s）　%d 元**%s" % (a["label"], a["fund"], a["amount"], when))
            out.append("")
            out.append("回撤 %.2f%%，跌破 %d%% 档" % (a["dd"], a["level"]))
            out.append("")
            out.append("本月已用 %d / %d 元，本档补完还剩 %d 元额度" % (
                a.get("monthUsed", 0), a.get("cap", 0), a["room"]))
            if a.get("intraday"):
                out.append("")
                out.append("> ⚠ 这是**盘中价**触发。若尾盘拉回档位上方，这次补仓会占掉该档，"
                           "下次真跌破就不能补；想更稳可等 14:50 那次确认再决定。")
        out.append("")
        out.append("> 15:00 前下单按今日净值。已经自动记账，不用再改文件。")
    elif blocked:
        out.append("## 已跌破档位，但本月额度已满")
        out.append("")
        for b in blocked:
            out.append("- **%s** 回撤 %.2f%%，跌破 %d%% 档，但本月已用满 %d / %d 元 —— "
                       "按纪律不补，等下月初额度重置。" % (
                           b["label"], b["dd"], b["level"], b["used"], b["cap"]))
    else:
        out.append("## 今天没有信号" if not daily else "## 定投日报 · 今日无信号")
        out.append("")
        out.append("按纪律：不动手，明天再看。")

    if dual_info and dual_info["changed"]:
        out.append("")
        out.append("## 纳指双轨：请去支付宝处理")
        out.append("")
        out.append("回撤 %.2f%%，%s → **%s**。%s %s（每日 %d 元，走%s）。处理完在工作台点确认。"
                   % (dual_info["cur"], dual_info["should"],
                      "双轨" if dual_info["state"] == "double" else "单轨",
                      "开启" if dual_info["state"] == "double" else "暂停",
                      DUAL["fund"], DUAL["daily"], DUAL["source"]))

    out.append("")
    out.append("---")
    out.append("")
    out.append("**两个标的当前状态**")
    out.append("")
    for t in TARGETS:
        snap = (state.get("snapshot") or {}).get(t["key"])
        if not snap:
            out.append("- %s（%s）：今天没取到数" % (t["label"], t["fund"]))
            continue
        tail = ""
        if t["key"] == DUAL["key"]:
            dstate = (state.get("dual") or {}).get("state", "single")
            hi = snap["high"]
            open_price = hi * (1 - DUAL["openDD"] / 100.0)
            close_price = hi * (1 - DUAL["closeDD"] / 100.0)
            tail = ("双轨定投：当前%s；开轨线 %.0f（还需跌 %.2f%%），关轨线 %.0f（还需涨 %.2f%%）"
                    % ("双轨" if dstate == "double" else "单轨",
                       open_price, (snap["close"] - open_price) / snap["close"] * 100.0,
                       close_price, (close_price - snap["close"]) / snap["close"] * 100.0))
        else:
            consumed = (state.get("targets", {}).get(t["key"]) or {}).get("consumed", [])
            nxt = next((lv for lv, _ in t["levels"] if lv not in consumed), None)
            if nxt:
                lv_price = snap["high"] * (1 - nxt / 100.0)
                gap_pts = snap["close"] - lv_price
                drop = gap_pts / snap["close"] * 100.0
                tail = ("下一档 %d%% 在 %.0f 点，还差 %.0f 点（再跌 %.2f%%）"
                        % (nxt, lv_price, gap_pts, drop))
            else:
                tail = "档位已全部消化"
        out.append("- **%s**（%s）：回撤 **%.2f%%**%s，%s"
                   % (t["label"], t["fund"], snap["dd"],
                      ("（%s 盘中，未收盘）" % snap.get("quoteTime", ""))
                      if snap.get("quote") == "intraday" else "", tail))

    # 额度行：手动补仓标的才列月度额度；双轨标的单列说明
    tstate = state.get("targets") or {}
    cap_txt = []
    for t in TARGETS:
        if t["key"] == DUAL["key"]:
            continue
        st = tstate.get(t["key"]) or {}
        cap_txt.append("%s %d/%d" % (t["label"], st.get("used", 0), t["cap"]))
    if cap_txt:
        out.append("")
        out.append("**本月手动补仓额度**：" + " · ".join(cap_txt))

    if warns:
        out.append("")
        out.append("**提醒**")
        for w in warns:
            out.append("- " + w)

    out.append("")
    out.append("以上为个人纪律执行提醒与信息整理，不构成投资建议，市场有风险，投资需谨慎。")
    return "\n".join(out)


def push(title, body):
    """推送：只认环境变量里配置了哪一个。Server酱 支持 Markdown，直接发原文。"""
    title = title.replace("\n", " ")
    md = body.strip()
    plain = re.sub(r"[*#>]|^\s*---\s*$", "", md, flags=re.M).strip()
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    plain = re.sub(r"[ \t]+\n", "\n", plain)

    sct = os.environ.get("SCT_KEY")
    if sct:
        try:
            key = sct if sct.startswith("sctp") else sct
            url = "https://sctapi.ftqq.com/%s.send" % key
            data = urllib.parse.urlencode({"title": title[:32], "desp": md}).encode()
            print("push(serverchan):", urllib.request.urlopen(
                urllib.request.Request(url, data=data, headers={"User-Agent": UA}), timeout=20
            ).read()[:120])
        except Exception as e:  # noqa: BLE001
            print("push(serverchan) failed:", e)

    pplus = os.environ.get("PUSHPLUS_TOKEN")
    if pplus:
        try:
            data = urllib.parse.urlencode({
                "token": pplus, "title": title[:32], "content": plain,
                "template": "txt",
            }).encode()
            print("push(pushplus):", urllib.request.urlopen(
                urllib.request.Request("https://www.pushplus.plus/send", data=data,
                                       headers={"User-Agent": UA}), timeout=20
            ).read()[:120])
        except Exception as e:  # noqa: BLE001
            print("push(pushplus) failed:", e)

    bark = os.environ.get("BARK_URL")
    if bark:
        try:
            url = bark.rstrip("/") + "/" + urllib.parse.quote(title[:60]) + "/" + \
                  urllib.parse.quote(plain[:1500])
            print("push(bark):", urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20
            ).read()[:120])
        except Exception as e:  # noqa: BLE001
            print("push(bark) failed:", e)

    tg_token, tg_chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT")
    if tg_token and tg_chat:
        try:
            data = urllib.parse.urlencode({
                "chat_id": tg_chat, "text": title + "\n\n" + plain[:3500],
            }).encode()
            print("push(telegram):", urllib.request.urlopen(
                urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % tg_token,
                                       data=data, headers={"User-Agent": UA}), timeout=20
            ).read()[:120])
        except Exception as e:  # noqa: BLE001
            print("push(telegram) failed:", e)


if __name__ == "__main__":
    sys.exit(main())
