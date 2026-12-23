# -*- coding: utf-8 -*-
"""
全市场宽基指数基金(ETF) 每日净买入/净卖出 自动刷新脚本
运行方式: python refresh_national_team_etf.py
每次运行: 重新拉取沪深两市 ETF 份额与净值, 计算每日净买卖, 生成自包含HTML报表
净买入/净卖出 = (当日份额 - 前一日份额) × 当日单位净值 (正=净买入, 负=净卖出)
"""
import akshare as ak
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import json, time, os, io, sys, shutil, requests, re

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT = os.path.join(OUT_DIR, "全市场宽基指数基金统计.html")
SHARES_CACHE = os.path.join(OUT_DIR, "_broad_shares_cache.json")

def gen_cal_days(start_d, end_d):
    """start_d..end_d 之间的工作日(周一~周五), 返回 YYYYMMDD 序列"""
    out, cur = [], start_d
    while cur <= end_d:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out

def incremental_dates(cache, cal_days):
    """增量窗口: 首次构建拉满 cal_days; 有缓存但历史不足 cal_days 时从窗口起点补齐(补齐一次后即完整),
    之后每次只补拉最近12天(历史由缓存累积)"""
    hist = (cache or {}).get("shares", {})
    today = datetime.now()
    if not hist:
        return natural_dates(cal_days)
    try:
        lastc = datetime.strptime(max(hist), "%Y%m%d")
        firstc = datetime.strptime(min(hist), "%Y%m%d")
    except Exception:
        return natural_dates(cal_days)
    five_years = today - timedelta(days=cal_days)
    start = lastc + timedelta(days=1)
    if firstc > five_years:
        start = five_years
    refresh = today - timedelta(days=12)
    if start > refresh:
        start = refresh
    return gen_cal_days(start, today)

FRESH_RETRY = int(os.environ.get("FRESH_RETRY", "2"))    # 数据滞后时最多重试次数(云端晚间档可调大以等待交易所发布)
FRESH_WAIT = int(os.environ.get("FRESH_WAIT", "150"))    # 每次重试间隔秒数

def load_trade_calendar(cache):
    """A股交易日历(YYYYMMDD集合). 优先复用缓存(须覆盖到今日之后), 否则拉取新浪交易日历并写回缓存.
    失败时返回已缓存的部分或 None, 上层退化为仅按工作日过滤(不会中断报表生成)."""
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
    td = cache.get("trade_days") or {}
    days = sorted(td.get("days") or [])
    if days and days[-1] >= today:
        return set(days)
    try:
        df = ak.tool_trade_date_hist_sina()
        days = sorted({str(x)[:10].replace("-", "") for x in df["trade_date"]})
        if days:
            cache["trade_days"] = {"days": days, "end": days[-1]}
            print("交易日历已更新: %s ~ %s (共%d个交易日)" % (days[0], days[-1], len(days)), flush=True)
            return set(days)
    except Exception as e:
        print("交易日历拉取失败(退化为工作日过滤):", str(e)[:80], flush=True)
    return set(days) if days else None

def expected_latest_cut(trade_days=None):
    """最近一个已结束交易日(YYYYMMDD), 按北京时间; 周末与法定节假日自动回落到上一交易日.
    日期超出日历覆盖范围(如跨年日历尚未更新)时退化为仅按工作日判断, 避免误判."""
    d = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=1)).date()
    cal_last = max(trade_days) if trade_days else ""
    for _ in range(400):
        ds = d.strftime("%Y%m%d")
        if d.weekday() < 5 and (ds > cal_last or ds in trade_days):
            return int(ds)
        d -= timedelta(days=1)
    return int(d.strftime("%Y%m%d"))

def sync_day_of(shares, valid):
    """沪深两市都有数据的最近共同交易日; 仅单边有数据时退化为该单边最新日"""
    mkt_of = {c: m for c, _, m in TARGETS}
    sh, sz = set(), set()
    for ds in valid:
        cds = set(shares.get(ds, {}))
        if any(mkt_of.get(c) == "sh" for c in cds):
            sh.add(ds)
        if any(mkt_of.get(c) == "sz" for c in cds):
            sz.add(ds)
    inter = sorted(sh & sz)
    if inter:
        return inter[-1]
    uni = sorted(sh | sz)
    return uni[-1] if uni else None

def last_published_state():
    """读取上一份报表的 (数据日, 更新时间), 用于数据未推进时沿用旧时间戳, 使输出字节不变、工作流跳过提交"""
    cands = [REPORT]
    if os.path.exists(os.path.join(os.getcwd(), "index.html")):
        cands.append(os.path.join(os.getcwd(), "index.html"))
    for p in cands:
        if not os.path.exists(p):
            continue
        try:
            s = open(p, encoding="utf-8-sig").read()
        except Exception:
            continue
        day = re.search(r"数据日\s*<b>(\d{8})</b>", s)
        upd = re.search(r"数据抓取时间[^<]*<b>([^<]+)</b>", s)
        if day:
            return {"day": day.group(1), "updated": (upd.group(1) if upd else None)}
    return None

def load_shares_cached(window_dates, cache, trade_days=None):
    """拉取窗口数据并合并进持久化缓存, 返回 (合并后shares, 所有有数据日期, deep_start).
    trade_days 非空时: 丢弃非交易日(法定节假日/周末)份额, 防止节假日被快照兜底误填成"幽灵交易日"污染X轴."""
    hist = cache.setdefault("shares", {})
    fetched, valid_fetch, ds_start = load_shares(window_dates)
    for d, m in fetched.items():
        if m and (not trade_days or d in trade_days):
            hist.setdefault(d, {}).update(m)
    if trade_days:
        cal_last = max(trade_days)
        for d in [x for x in list(hist) if x not in trade_days and x <= cal_last]:
            del hist[d]
    # 沪市接口按日返回全市场ETF: 仅保留跟踪标的, 避免缓存随每日新增代码无限膨胀
    keep = {c for c, _, _ in TARGETS}
    for d in list(hist):
        m = {c: v for c, v in hist[d].items() if c in keep}
        if m:
            hist[d] = m
        else:
            del hist[d]
    if ds_start:
        cached_ds = cache.get("deep_start")
        if not cached_ds or str(ds_start) < str(cached_ds):
            cache["deep_start"] = ds_start
    cached_days = sorted(hist.keys())
    valid = sorted(d for d in cached_days if hist[d])
    return hist, valid, cache.get("deep_start")

# 池子口径: 8大宽基指数(沪深300/上证50/中证500/中证1000/创业板指/科创板50/中证A500/中证2000)跟踪ETF
# 仅含纯跟踪产品, 排除增强型与风格型(成长/价值/红利/低波)
TARGETS = [
    ("510300", "沪深300·300ETF", "sh"), ("510310", "沪深300·HS300ETF", "sh"),
    ("159919", "沪深300·沪深300ETF嘉实", "sz"), ("510330", "沪深300·华夏300", "sh"),
    ("515330", "沪深300·天弘300", "sh"), ("510360", "沪深300·广发300", "sh"),
    ("159673", "沪深300·沪深300ETF鹏华", "sz"), ("515390", "沪深300·HS300", "sh"),
    ("510380", "沪深300·国寿300", "sh"), ("510350", "沪深300·工银300", "sh"),
    ("159330", "沪深300·沪深300ETF东财", "sz"), ("515380", "沪深300·泰康300", "sh"),
    ("159300", "沪深300·沪深300ETF富国", "sz"), ("159925", "沪深300·沪深300ETF南方", "sz"),
    ("515660", "沪深300·沪深300E", "sh"), ("515310", "沪深300·添富300", "sh"),
    ("510390", "沪深300·平安300", "sh"), ("159393", "沪深300·沪深300ETF万家", "sz"),
    ("515130", "沪深300·HS300E", "sh"), ("510370", "沪深300·兴业300", "sh"),
    ("515360", "沪深300·方正300", "sh"), ("515350", "沪深300·民生300", "sh"),
    ("510050", "上证50·50ETF", "sh"), ("530000", "上证50·50ETF基", "sh"),
    ("510100", "上证50·SZ50ETF", "sh"), ("510800", "上证50·上证50", "sh"),
    ("530050", "上证50·SH50ETF", "sh"), ("510710", "上证50·上50ETF", "sh"),
    ("510850", "上证50·工银上50", "sh"), ("510190", "上证50·上证50基", "sh"),
    ("510680", "上证50·万家50", "sh"), ("510600", "上证50·沪50ETF", "sh"),
    ("510500", "中证500·500ETF", "sh"), ("159922", "中证500·中证500ETF嘉实", "sz"),
    ("512500", "中证500·中证500", "sh"), ("159820", "中证500·中证500ETF天弘", "sz"),
    ("510580", "中证500·ZZ500ETF", "sh"), ("510510", "中证500·广发500", "sh"),
    ("512510", "中证500·ETF500", "sh"), ("159337", "中证500·中证500ETF东财", "sz"),
    ("515190", "中证500·BOCI500", "sh"), ("159500", "中证500·中证500ETF富国", "sz"),
    ("159982", "中证500·中证500ETF鹏华", "sz"), ("510590", "中证500·平安500", "sh"),
    ("561350", "中证500·国泰500", "sh"), ("159968", "中证500·中证500ETF博时", "sz"),
    ("510560", "中证500·国寿500", "sh"), ("510530", "中证500·工银500", "sh"),
    ("510570", "中证500·兴业500", "sh"), ("159935", "中证500·中证500ETF景顺", "sz"),
    ("510550", "中证500·方正500", "sh"), ("515550", "中证500·国联500", "sh"),
    ("515530", "中证500·泰康500", "sh"), ("512100", "中证1000·1000ETF", "sh"),
    ("560010", "中证1000·1000基金", "sh"), ("159845", "中证1000·中证1000ETF华夏", "sz"),
    ("159633", "中证1000·中证1000ETF易方达", "sz"), ("159629", "中证1000·中证1000ETF富国", "sz"),
    ("560110", "中证1000·ZZ1000", "sh"), ("516300", "中证1000·中证1000", "sh"),
    ("563300", "中证2000·中证2000", "sh"), ("159531", "中证2000·中证2000ETF南方", "sz"),
    ("562660", "中证2000·ZZ2000", "sh"), ("159532", "中证2000·中证2000ETF易方达", "sz"),
    ("560220", "中证2000·2000基金", "sh"), ("563200", "中证2000·2000指数", "sh"),
    ("159536", "中证2000·中证2000ETF汇添富", "sz"), ("561370", "中证2000·2000ETF", "sh"),
    ("159535", "中证2000·中证2000ETF嘉实", "sz"), ("159533", "中证2000·中证2000ETF博时", "sz"),
    ("159915", "创业板·创业板ETF易方达", "sz"), ("159952", "创业板·创业板ETF广发", "sz"),
    ("159977", "创业板·创业板ETF天弘", "sz"), ("159971", "创业板·创业板ETF富国", "sz"),
    ("159205", "创业板·创业板ETF东财", "sz"), ("159957", "创业板·创业板ETF华夏", "sz"),
    ("159247", "创业板·创业板ETF汇添富", "sz"), ("159948", "创业板·创业板ETF南方", "sz"),
    ("159908", "创业板·创业板ETF博时", "sz"), ("159958", "创业板·创业板ETF工银", "sz"),
    ("159964", "创业板·创业板ETF平安", "sz"), ("159821", "创业板·创业板ETF中银证券", "sz"),
    ("159810", "创业板·创业板ETF浦银", "sz"), ("159956", "创业板·创业板ETF建信", "sz"),
    ("588000", "科创板50·科创50", "sh"), ("588080", "科创板50·科创板50", "sh"),
    ("588060", "科创板50·上证科创", "sh"), ("588050", "科创板50·科创ETF", "sh"),
    ("588090", "科创板50·科创板", "sh"), ("588180", "科创板50·科创50基", "sh"),
    ("588280", "科创板50·科创五零", "sh"), ("588150", "科创板50·科创龙头", "sh"),
    ("563360", "中证A500·A500基金", "sh"), ("159352", "中证A500·A500ETF南方", "sz"),
    ("159338", "中证A500·中证A500ETF国泰", "sz"), ("159361", "中证A500·A500ETF易方达", "sz"),
    ("512050", "中证A500·A500E", "sh"), ("159351", "中证A500·A500ETF嘉实", "sz"),
    ("563220", "中证A500·A500富国", "sh"), ("560610", "中证A500·A500指数", "sh"),
    ("159353", "中证A500·中证A500ETF景顺", "sz"), ("560530", "中证A500·A500ETF", "sh"),
    ("560510", "中证A500·中证A500", "sh"), ("159362", "中证A500·A500ETF工银", "sz"),
    ("159339", "中证A500·A500ETF银华", "sz"), ("563880", "中证A500·A500添富", "sh"),
    ("159360", "中证A500·A500ETF天弘", "sz"), ("159357", "中证A500·A500ETF博时", "sz"),
    ("512020", "中证A500·A500", "sh"), ("159215", "中证A500·A500ETF平安", "sz"),
    ("563500", "中证A500·A500华宝", "sh"), ("159358", "中证A500·中证A500ETF大成", "sz"),
    ("512080", "中证A500·A500中金", "sh"), ("159359", "中证A500·A500ETF华安", "sz"),
    ("159356", "中证A500·A500ETF万家", "sz"), ("563860", "中证A500·A500海富", "sh"),
    ("159380", "中证A500·A500ETF东财", "sz"), ("159379", "中证A500·A500ETF融通", "sz"),
    ("563650", "中证A500·A500中证", "sh"), ("159386", "中证A500·A500ETF永赢", "sz"),
    ("560750", "中证A500·A500申万", "sh"), ("563660", "中证A500·A500银河", "sh"),
    ("159376", "中证A500·A500ETF浦银", "sz"),
]

# 2026-10 救市口径新增纳入的标的(原有23只之外的全部), 在明细行内打标
NEW_TAG = ""
# 原有23只口径: 2025 年报披露的汇金系持仓宽基ETF, 在明细行内打标
BASE_TAG = ""
BASE23 = set()
NEW_TAG_CODES = set()

# 同类指数归集
CAT_MAP = {
    "510300": "沪深300",
    "510310": "沪深300",
    "159919": "沪深300",
    "510330": "沪深300",
    "515330": "沪深300",
    "510360": "沪深300",
    "159673": "沪深300",
    "515390": "沪深300",
    "510380": "沪深300",
    "510350": "沪深300",
    "159330": "沪深300",
    "515380": "沪深300",
    "159300": "沪深300",
    "159925": "沪深300",
    "515660": "沪深300",
    "515310": "沪深300",
    "510390": "沪深300",
    "159393": "沪深300",
    "515130": "沪深300",
    "510370": "沪深300",
    "515360": "沪深300",
    "515350": "沪深300",
    "510050": "上证50",
    "530000": "上证50",
    "510100": "上证50",
    "510800": "上证50",
    "530050": "上证50",
    "510710": "上证50",
    "510850": "上证50",
    "510190": "上证50",
    "510680": "上证50",
    "510600": "上证50",
    "510500": "中证500",
    "159922": "中证500",
    "512500": "中证500",
    "159820": "中证500",
    "510580": "中证500",
    "510510": "中证500",
    "512510": "中证500",
    "159337": "中证500",
    "515190": "中证500",
    "159500": "中证500",
    "159982": "中证500",
    "510590": "中证500",
    "561350": "中证500",
    "159968": "中证500",
    "510560": "中证500",
    "510530": "中证500",
    "510570": "中证500",
    "159935": "中证500",
    "510550": "中证500",
    "515550": "中证500",
    "515530": "中证500",
    "512100": "中证1000",
    "560010": "中证1000",
    "159845": "中证1000",
    "159633": "中证1000",
    "159629": "中证1000",
    "560110": "中证1000",
    "516300": "中证1000",
    "563300": "中证2000",
    "159531": "中证2000",
    "562660": "中证2000",
    "159532": "中证2000",
    "560220": "中证2000",
    "563200": "中证2000",
    "159536": "中证2000",
    "561370": "中证2000",
    "159535": "中证2000",
    "159533": "中证2000",
    "159915": "创业板指",
    "159952": "创业板指",
    "159977": "创业板指",
    "159971": "创业板指",
    "159205": "创业板指",
    "159957": "创业板指",
    "159247": "创业板指",
    "159948": "创业板指",
    "159908": "创业板指",
    "159958": "创业板指",
    "159964": "创业板指",
    "159821": "创业板指",
    "159810": "创业板指",
    "159956": "创业板指",
    "588000": "科创板50",
    "588080": "科创板50",
    "588060": "科创板50",
    "588050": "科创板50",
    "588090": "科创板50",
    "588180": "科创板50",
    "588280": "科创板50",
    "588150": "科创板50",
    "563360": "中证A500",
    "159352": "中证A500",
    "159338": "中证A500",
    "159361": "中证A500",
    "512050": "中证A500",
    "159351": "中证A500",
    "563220": "中证A500",
    "560610": "中证A500",
    "159353": "中证A500",
    "560530": "中证A500",
    "560510": "中证A500",
    "159362": "中证A500",
    "159339": "中证A500",
    "563880": "中证A500",
    "159360": "中证A500",
    "159357": "中证A500",
    "512020": "中证A500",
    "159215": "中证A500",
    "563500": "中证A500",
    "159358": "中证A500",
    "512080": "中证A500",
    "159359": "中证A500",
    "159356": "中证A500",
    "563860": "中证A500",
    "159380": "中证A500",
    "159379": "中证A500",
    "563650": "中证A500",
    "159386": "中证A500",
    "560750": "中证A500",
    "563660": "中证A500",
    "159376": "中证A500",
}

# 四张明细表的固定展示顺序(与数据无关, 只影响行序): 科创板50→创业板指→上证50→沪深300→中证500→中证A500→中证1000→中证2000
CAT_ORDER = ["科创板50", "创业板指", "上证50", "沪深300", "中证500", "中证A500", "中证1000", "中证2000"]


def cat_sort(cats):
    """按 CAT_ORDER 排类; 不在清单里的类别排在最后, 并保持原有相对顺序"""
    _i = {c: i for i, c in enumerate(CAT_ORDER)}
    return sorted(cats, key=lambda c: _i.get(c, len(CAT_ORDER)))


# 各类指数 → 行情K线源(东财secid, 腾讯code)。用于"各类指数K线 × 该类ETF净买入联动"图
CAT_INDEX = {
    "沪深300": ("1.000300", "sh000300"),
    "上证50": ("1.000016", "sh000016"),
    "中证500": ("1.000905", "sh000905"),
    "中证1000": ("1.000852", "sh000852"),
    "创业板指": ("0.399006", "sz399006"),
    "科创板50": ("1.000688", "sh000688"),
    "中证A500": ("1.000510", "sh000510"),
    "中证2000":   ("2.932000", "sh932000"),
}
CAL_DAYS = 1850  # 约5年(约1270个工作日) 覆盖完整历史, 与首页口径一致

def retry(fn, tries=3, gap=2):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:90]}"
            time.sleep(gap)
    raise RuntimeError(last)

def natural_dates(n):
    dates, d = [], datetime.now()
    while len(dates) < n:
        if d.weekday() < 5:
            dates.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return dates

KLINE_CACHE = "_broad_kline_cache.json"
_EM_DOWN = False   # 东财行情接口整体不可达时置真, 后续标的直接走备用源, 避免逐类空转重试
_TX_DOWN = False   # 腾讯备用源同样整体不可达时置真, 后续直接走K线缓存, 不再逐类重试

def _em_kline(secid, beg, end):
    """东财单次日K请求. 注意: smplmt 即单次返回条数上限, 设小了长区间会被截断(旧的 smplmt=1000 只能拿999根)."""
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
           "?fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56"
           "&ut=7eea3edcaed734bea9cbfc24409ed989&klt=101&fqt=0&secid=%s"
           "&beg=%s&end=%s&smplmt=10000&lmt=200000" % (secid, beg, end))
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

    def _get():
        j = requests.get(url, headers=headers, timeout=45).json()
        if not isinstance(j, dict):
            raise ValueError("bad resp type")
        ks = (j or {}).get("data", {}).get("klines")
        if not ks:
            raise ValueError("empty klines")
        return ks

    return retry(_get, tries=3, gap=4)

def fetch_kline(dates, secid="1.000985"):
    """直连东财拉取指数(secid, 默认中证全指000985)日K, 按 dates 对齐返回 [{d,o,h,l,c}|None].
    按年分片请求后合并, 避免单次请求条数上限导致早段被截断; 部分年份失败时其余年份仍然可用."""
    if not dates:
        return []
    global _EM_DOWN
    if _EM_DOWN:
        raise ValueError("东财K线不可达(本轮已跳过)")
    m = {}
    err = None
    fails = 0
    for y in range(int(dates[0][:4]), int(dates[-1][:4]) + 1):
        try:
            for line in _em_kline(secid, "%d0101" % y, "%d1231" % y):
                f = line.split(",")
                k = f[0].replace("-", "")
                if k.isdigit() and len(k) == 8:
                    # 顺序: 日期,开,收,高,低,...
                    m[k] = [round(float(f[1]), 3), round(float(f[3]), 3),
                            round(float(f[4]), 3), round(float(f[2]), 3)]
            fails = 0
        except Exception as e:
            err = e
            fails += 1
            print("  东财K线分片失败 %s %d年: %s" % (secid, y, str(e)[:50]), flush=True)
            # 开头连续两年都失败(多为网络不可达), 立即放弃东财, 交给备用源, 避免逐片空转重试
            if fails >= 2 and not m:
                _EM_DOWN = True
                raise ValueError("东财K线不可达: %s" % (err,))
    if not m:
        raise ValueError("empty klines: %s" % (err,))
    return [({"d": d, "o": m[k][0], "h": m[k][1], "l": m[k][2], "c": m[k][3]}
             if (k := d.replace("-", "")) in m else None) for d in dates]

def fetch_kline_tx(dates, tx_code="sh000985"):
    """备选源(腾讯) 指数(sh000985)日K, 与 fetch_kline 同返回格式. 行: 日期,开,收,高,低,量
    同样按年分片, 避免 count 上限截断早段."""
    if not dates:
        return []
    global _TX_DOWN
    if _TX_DOWN:
        raise ValueError("腾讯K线不可达(本轮已跳过)")

    def _d8(x):
        s = str(x)
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else s

    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
    m = {}
    err = None
    fails = 0
    for y in range(int(dates[0][:4]), int(dates[-1][:4]) + 1):
        # 两个腾讯端点: fqkline(前复权) 失效时退 kline(不复权), 避免单点故障造成整段缺口
        urls = [("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                 "?param=%s,day,%d-01-01,%d-12-31,800,qfq" % (tx_code, y, y)),
                ("https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
                 "?param=%s,day,%d-01-01,%d-12-31,800" % (tx_code, y, y))]

        def _get():
            last = None
            for url in urls:
                try:
                    j = requests.get(url, headers=headers, timeout=45).json()
                except Exception as e:
                    last = e
                    continue
                if not isinstance(j, dict):
                    last = ValueError("bad resp type")
                    continue
                d = j.get("data")
                rows = None
                if isinstance(d, dict):
                    for sym in (tx_code, "qfqday", "day"):
                        v = d.get(sym)
                        if isinstance(v, dict):
                            rows = v.get("qfqday") or v.get("day") or v.get("data")
                        elif isinstance(v, list) and v:
                            rows = v
                        if rows:
                            break
                elif isinstance(d, list) and d:
                    rows = d
                if rows:
                    return rows
                last = ValueError("empty tx klines")
            raise last or ValueError("empty tx klines")

        try:
            rows = retry(_get, tries=3, gap=6)
        except Exception as e:
            err = e
            fails += 1
            print("  腾讯K线分片失败 %s %d年: %s" % (tx_code, y, str(e)[:50]), flush=True)
            # 开头连续两年失败且无任何数据(多为限流/不可达), 后续类别直接走缓存, 避免逐类空转重试
            if fails >= 2 and not m:
                _TX_DOWN = True
                raise ValueError("腾讯K线不可达: %s" % (err,))
            continue
        fails = 0
        for f in rows:
            try:
                if len(f) >= 5 and "-" in str(f[0]):
                    k = str(f[0]).replace("-", "")
                    m[k] = [round(float(f[1]), 3), round(float(f[3]), 3),
                            round(float(f[4]), 3), round(float(f[2]), 3)]
            except Exception:
                pass
    if not m:
        raise ValueError("empty tx klines: %s" % (err,))
    return [({"d": d, "o": m[k][0], "h": m[k][1], "l": m[k][2], "c": m[k][3]}
             if (k := d.replace("-", "")) in m else None) for d in dates]

def load_kline_cache():
    try:
        j = json.load(open(KLINE_CACHE, encoding="utf-8-sig"))
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}

def merge_kline(dates, arr, cmap):
    """用缓存 cmap(键=YYYYMMDD -> [开,高,低,收]) 补齐 arr 中的 None, 同时把本次有效数据回写 cmap.
    保证取数偶发失败时图表不出现整段空白."""
    out, hit = [], 0
    for d, it in zip(dates, arr or []):
        k = str(d).replace("-", "")
        if it:
            cmap[k] = [it["o"], it["h"], it["l"], it["c"]]
            out.append(it)
        elif k in cmap:
            v = cmap[k]
            out.append({"d": d, "o": v[0], "h": v[1], "l": v[2], "c": v[3]})
            hit += 1
        else:
            out.append(None)
    return out, hit

def fill_kline_gaps(dates, arr, cmap, secid, tx_code, label):
    """缺日自愈: 对合并缓存后仍缺失的日期(多为取数故障留下的新断点)重试 东财/腾讯/新浪 补齐.
    只补首个有效值之后的日期(指数上市前的空白本无数据); 已有值的日期绝不覆盖, 避免混入不同复权口径.
    每日CI运行本脚本时自动清除断点, 无需人工干预. 返回补上的天数."""
    global _EM_DOWN, _TX_DOWN
    _EM_DOWN = False      # 自愈阶段重新给两个源各一次机会(主循环可能因个别指数失败而熔断)
    _TX_DOWN = False
    have = [str(d) for d, x in zip(dates, arr) if x]
    if not have:
        return 0
    miss = [(i, str(dates[i])) for i, x in enumerate(arr) if not x]
    filled = 0

    def _apply(rest, res, src):
        nonlocal filled
        n = 0
        for (i, k), r in zip(rest, res):
            if r and not arr[i]:
                arr[i] = r
                cmap[k] = [r["o"], r["h"], r["l"], r["c"]]
                n += 1
        if n:
            filled += n
            print("  %s 缺日自愈(%s): 补%d日" % (label, src, n), flush=True)

    for fn, src, tries in ((lambda d: fetch_kline(d, secid), "东财", 3),
                           (lambda d: fetch_kline_tx(d, tx_code), "腾讯", 1)):
        for a in range(tries):
            rest = [(i, k) for i, k in miss if not arr[i]]
            if not rest:
                break
            try:
                _apply(rest, fn([dates[i] for i, _ in rest]), src)
                if all(arr[i] for i, _ in rest):
                    break
            except Exception as e:
                if a == tries - 1:
                    print("  %s 缺日自愈(%s)未成功: %s" % (label, src, str(e)[:60]), flush=True)
                else:
                    time.sleep(6)
    rest = [(i, k) for i, k in miss if not arr[i]]
    if rest:
        try:
            sdf = ak.stock_zh_index_daily(symbol=tx_code)
            smap = {}
            for _, rw in sdf.iterrows():
                kk = str(rw["date"])[:10].replace("-", "")
                smap[kk] = [round(float(rw["open"]), 3), round(float(rw["high"]), 3),
                            round(float(rw["low"]), 3), round(float(rw["close"]), 3)]
            n = 0
            for i, k in rest:
                if k in smap and not arr[i]:
                    o, h, l, c = smap[k]
                    arr[i] = {"d": dates[i], "o": o, "h": h, "l": l, "c": c}
                    cmap[k] = [o, h, l, c]
                    n += 1
            if n:
                filled += n
                print("  %s 缺日自愈(新浪): 补%d日" % (label, n), flush=True)
        except Exception as e:
            print("  %s 缺日自愈(新浪)未成功: %s" % (label, str(e)[:60]), flush=True)
    return filled

def save_kline_cache(cache, keep_dates):
    """只保留当前窗口内的 K 线, 防止缓存文件逐年膨胀."""
    if not isinstance(cache, dict):
        return
    keep = set(str(d).replace("-", "") for d in (keep_dates or []))
    if keep:
        for sec in ("kline",):
            if isinstance(cache.get(sec), dict):
                cache[sec] = {k: v for k, v in cache[sec].items() if k in keep}
        for name, sub in list((cache.get("cat") or {}).items()):
            cache["cat"][name] = {k: v for k, v in sub.items() if k in keep}
    try:
        tmp = KLINE_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, KLINE_CACHE)
    except Exception as e:
        print("K线缓存写入失败:", str(e)[:80], flush=True)

def load_shares(dates):
    """沪: fund_etf_scale_sse 逐日; 深: fund_scale_daily_szse 区间批量"""
    sh_codes = [c for c, _, mk in TARGETS if mk == "sh"]
    sz_codes = [c for c, _, mk in TARGETS if mk == "sz"]
    daily_shares = {ds: {} for ds in dates}
    valid = []
    for ds in dates:
        try:
            df = retry(lambda ds=ds: ak.fund_etf_scale_sse(date=ds))
            if df is None or len(df) == 0:
                continue
            for _, row in df.iterrows():
                try:
                    daily_shares[ds][str(row.get("基金代码")).zfill(6)] = float(row.get("基金份额"))
                except Exception:
                    pass
            valid.append(ds)
        except Exception as e:
            print(f"  沪 fail {ds}: {str(e)[:70]}", flush=True)
    valid.sort()
    deep_start = None
    if sz_codes:
        sz_days = sorted(dates)
        CH = 45
        for i in range(0, len(sz_days), CH):
            s = sz_days[i]; e = sz_days[min(i + CH - 1, len(sz_days) - 1)]
            try:
                sdf = retry(lambda s=s, e=e: ak.fund_scale_daily_szse(start_date=s, end_date=e, symbol="ETF"))
            except Exception as ex:
                print(f"  深批 fail {s}~{e}: {str(ex)[:50]}", flush=True); continue
            if sdf is None or len(sdf) == 0:
                continue
            for _, row in sdf.iterrows():
                dd = str(row.get("日期"))[:10].replace("-", "")
                try:
                    code = str(row.get("基金代码")).zfill(6); v = float(row.get("基金份额"))
                except Exception:
                    continue
                if code in sz_codes:
                    daily_shares.setdefault(dd, {})[code] = v
        sz_have = sorted(d for d, m in daily_shares.items() if any(c in m for c in sz_codes))
        if sz_have:
            valid = sorted(set(valid) | set(sz_have))
            deep_start = sz_have[0]
    return daily_shares, valid, deep_start

def fetch_em_share(code):
    """东财实时总份额(份): push2 行情接口 f84=基金总份额. 云端可达, 用于上交所份额取数失败时的沪市兜底."""
    secid = ("1." if code.startswith(("5", "6")) else "0.") + code
    url = ("https://push2.eastmoney.com/api/qt/stock/get?invt=2&fltt=2"
           "&fields=f57,f84&secid=" + secid)
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

    def _get():
        j = requests.get(url, headers=headers, timeout=20).json()
        d = j.get("data") or {}
        v = d.get("f84")
        if v is None:
            raise ValueError("no f84")
        return float(v)

    return retry(_get, tries=3, gap=2)

def load_nav():
    nav = {}
    for code, _, _ in TARGETS:
        try:
            info = retry(lambda c=code: ak.fund_open_fund_info_em(symbol=c, indicator="单位净值走势"))
            m = {}
            for _, row in info.iterrows():
                d = str(row.get("净值日期"))[:10].replace("-", "")
                try:
                    m[d] = float(row.get("单位净值"))
                except Exception:
                    pass
            nav[code] = m
        except Exception as e:
            print(f"  净值 fail {code}: {str(e)[:70]}", flush=True)
    return nav

SH_BACKFILL_FROM = "20251231"   # 沪市新增标的的历史回补起点(含当日, 保证 2025-12-31 基线与近一年口径可用)
SH_BACKFILL_WORKERS = 8         # 沪市接口按日单取, 并发回补提速(仅新标的一次性回补时启用)
COVER_MIN = 0                  # 标的在缓存中的交易日覆盖数低于该值, 视为"新增标的"需回补历史

def backfill_new_codes(cache, trade_days=None):
    """新纳入标的的历史份额一次性回补(仅写入新增标的自身份额, 不膨胀缓存).
    深市: fund_scale_daily_szse 45天区间批量, 回补全部缓存区间; 沪市: fund_etf_scale_sse 按日并发, 回补 SH_BACKFILL_FROM 之后.
    完成后写入 cache['hist_done'], 后续运行不再重复回补."""
    hist = cache.setdefault("shares", {})
    done = cache.setdefault("hist_done", {})
    cover = {}
    for m in hist.values():
        for c in m:
            cover[c] = cover.get(c, 0) + 1
    gap = [c for c, _, _ in TARGETS if not done.get(c) and cover.get(c, 0) < COVER_MIN]
    if not gap:
        return 0
    days = [d for d in sorted(hist) if (not trade_days or d in trade_days)]
    if not days:
        return 0
    mkt = {c: mk for c, _, mk in TARGETS}
    sh_gap = [c for c in gap if mkt.get(c) == "sh"]
    sz_gap = [c for c in gap if mkt.get(c) == "sz"]
    filled = 0

    def _take(df, keep):
        n = 0
        if df is None or len(df) == 0:
            return 0
        dcol = "日期" if "日期" in df.columns else "统计日期"
        for _, row in df.iterrows():
            try:
                code = str(row.get("基金代码")).zfill(6)
                v = float(row.get("基金份额"))
            except Exception:
                continue
            dd = str(row.get(dcol))[:10].replace("-", "")
            if code in keep and len(dd) == 8 and dd.isdigit() and (not trade_days or dd in trade_days):
                hist.setdefault(dd, {})[code] = v
                n += 1
        return n

    if sh_gap:
        sh_days = [d for d in days if d >= SH_BACKFILL_FROM]
        keep = set(sh_gap)
        print("沪市新增标的历史回补: %s 自 %s 起共%d日" %
              (",".join(sh_gap), sh_days[0] if sh_days else "-", len(sh_days)), flush=True)

        def _one(ds):
            try:
                return _take(ak.fund_etf_scale_sse(date=ds), keep)
            except Exception:
                return 0

        with ThreadPoolExecutor(max_workers=SH_BACKFILL_WORKERS) as ex:
            futs = [ex.submit(_one, ds) for ds in sh_days]
            for i, fu in enumerate(futs, 1):
                filled += fu.result()
                if i % 50 == 0 or i == len(futs):
                    print("  沪市回补进度 %d/%d" % (i, len(futs)), flush=True)
        for c in sh_gap:
            n = sum(1 for m in hist.values() if c in m)
            print("  沪市回补完成 %s: 累计%d个交易日" % (c, n), flush=True)
            if n >= 5:
                done[c] = "1"

    if sz_gap:
        keep = set(sz_gap)
        CH = 45
        print("深市新增标的历史回补: %s 共%d个交易日区间" % (",".join(sz_gap), len(days)), flush=True)
        for i in range(0, len(days), CH):
            s = days[i]; e = days[min(i + CH - 1, len(days) - 1)]
            try:
                sdf = retry(lambda s=s, e=e: ak.fund_scale_daily_szse(
                    start_date=s, end_date=e, symbol="ETF"), tries=2, gap=3)
            except Exception as ex:
                print("  深市回补 fail %s~%s: %s" % (s, e, str(ex)[:50]), flush=True)
                continue
            filled += _take(sdf, keep)
        for c in sz_gap:
            n = sum(1 for m in hist.values() if c in m)
            print("  深市回补完成 %s: 累计%d个交易日" % (c, n), flush=True)
            if n >= 5:
                done[c] = "1"

    cache["hist_done"] = done
    return filled

def main():
    print("拉取数据中 ...", flush=True)
    cache = {}
    if os.path.exists(SHARES_CACHE):
        try:
            with open(SHARES_CACHE, encoding="utf-8-sig") as f:
                cache = json.load(f)
        except Exception as e:
            print("缓存损坏, 将全量重建:", e, flush=True)
            cache = {}
    window = incremental_dates(cache, CAL_DAYS)
    print("本次拉取日期窗口: %s ~ %s (共%d个工作日)" %
          (window[0] if window else "-", window[-1] if window else "-", len(window)), flush=True)
    trade_days = load_trade_calendar(cache)
    shares, valid, deep_start = load_shares_cached(window, cache, trade_days)
    # 新增纳入标的(如 2026.10救市口径)无历史缓存: 一次性回补其历史份额, 保证近一月/近一年与 2025-12-31 基线可用
    if backfill_new_codes(cache, trade_days):
        shares = cache.get("shares", {})
        valid = sorted(d for d, m in shares.items() if m)
    # 数据新鲜度自检: 若展示日落后于最近已结束交易日(通常因数据源晚发布/单边失败), 等待后重试抓取
    exp = expected_latest_cut(trade_days)
    for _attempt in range(FRESH_RETRY):
        cur = sync_day_of(shares, valid)
        stale = cur is not None and int(cur) < exp
        print("数据新鲜度: 最新同步日=%s 期望=%s %s" %
              (cur, exp, "正常" if not stale else "滞后, 稍后重试"), flush=True)
        if not stale or not window:
            break
        time.sleep(FRESH_WAIT)
        shares, valid, deep_start = load_shares_cached(window, cache, trade_days)
    # 沪市最新交易日兜底: 云端/个别环境访问上交所受限(fund_etf_scale_sse 常失败), 若最近已结束交易日缺沪份额,
    # 用东财实时总份额(f84)补入, 保证沪深同步日能推进到最近交易日; 历史缺口待上交所接口恢复后由增量拉取回补。
    # 仅当 exp 确为交易日时才兜底, 避免节假日(如国庆/中秋)被误填成"幽灵交易日"在K线图上留空。
    _sh_live = [c for c, _, _m in TARGETS if _m == "sh"]
    _exp_s = str(exp)
    _exp_is_trade = (not trade_days) or (_exp_s in trade_days)
    if _sh_live and _exp_is_trade and not any(shares.get(_exp_s, {}).get(c) for c in _sh_live):
        _filled = 0; _stale = 0
        # 找沪市最近一个有官方份额的日期, 用于识别东财快照是否只是"昨日值"(陈旧快照)
        _prev_sh = {}
        for _d in reversed(valid):
            if _d >= _exp_s:
                continue
            _m = shares.get(_d, {})
            if any(c in _m for c in _sh_live):
                _prev_sh = _m
                break
        for _c in _sh_live:
            try:
                _p = fetch_em_share(_c)
            except Exception:
                _p = None
            if not _p:
                continue
            _q = _prev_sh.get(_c)
            if _q and abs(_p - _q) <= max(1.0, _q * 1e-9):
                _stale += 1   # 与上一交易日份额相同 => 快照未滚动, 注入会伪造沪深同步日, 跳过
                continue
            shares.setdefault(_exp_s, {})[_c] = _p
            _filled += 1
        if _filled:
            valid = sorted(set(valid) | {_exp_s})
            print(f"沪市东财快照兜底: 补入 {_exp_s} 沪市 {_filled} 只份额(陈旧跳过 {_stale})", flush=True)
        elif _stale:
            print(f"沪市东财快照仍为上一交易日值(跳过{_stale}只), {_exp_s} 沪市暂缺, 数据日按两市同步日回退", flush=True)
    with open(SHARES_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    if not valid:
        print("未取到任何交易日份额数据"); return 1
    nav = load_nav()

    daily = []
    for code, name, mkt in TARGETS:
        prev = None; lnav = None; prev_nav = None
        for ds in valid:
            v = shares.get(ds, {}).get(code)
            if v is None:
                continue
            nn = nav.get(code, {}).get(ds)
            if nn is not None:
                prev_nav = lnav   # 上一有净值日的净值
                lnav = nn
            net = (v - prev) * lnav if (prev is not None and lnav is not None) else None
            # 份额合并(折算)判定: 份额等比骤变 与 净值反向等比联动(乘积≈1) => 非实际申赎, 净买卖置0
            if prev is not None and v != prev and net is not None and prev_nav and lnav:
                rs = v / prev          # 份额变化比(合并折半<1 / 拆分加倍>1)
                rn = lnav / prev_nav   # 净值反向比(合并后>1 / 拆分后<1)
                if (abs(rs - 1.0) > 0.30 and (rs - 1.0) * (rn - 1.0) < 0
                        and 0.6 < rs * rn < 1.6):
                    net = 0.0
            daily.append({"d": ds, "c": code, "n": name, "m": mkt, "s": v,
                          "w": lnav, "f": net})
            prev = v
        # 缺失份额时补全当日0? 不处理, 汇总时按实际值

    # 建立 日期->每条, 日期->合计
    by_date = {}
    items_by = {}
    for it in daily:
        items_by.setdefault(it["d"], {})[it["c"]] = it
    dates_sorted = sorted({it["d"] for it in daily})
    date_total = {}
    cat_total = {}   # 类别 → {日期: 该类别下所有ETF当日净买入合计}
    for ds in dates_sorted:
        s = sum(x["f"] for x in items_by[ds].values() if x["f"] is not None)
        date_total[ds] = s
        per_cat = {}
        for c, it in items_by[ds].items():
            if it["f"] is None:
                continue
            cat = CAT_MAP.get(c, "其他")
            per_cat[cat] = per_cat.get(cat, 0) + it["f"]
        cat_total[ds] = per_cat

    # 沪深ETF申购数据公布时间不一致: 只有当沪、深两市都更新到同一交易日时, 才把该日作为最新展示日;
    # 若两市最新公布日不同步, 则回退到两市都有数据的最近共同交易日(通常为前一天)。
    mkt_of = {c: m for c, _, m in TARGETS}
    sh_have, sz_have = set(), set()
    for ds in dates_sorted:
        codes = set(items_by.get(ds, {}) or {})
        if any(mkt_of.get(c) == "sh" for c in codes):
            sh_have.add(ds)
        if any(mkt_of.get(c) == "sz" for c in codes):
            sz_have.add(ds)
    sync_days = sorted(sh_have & sz_have)
    cut = sync_days[-1] if sync_days else dates_sorted[-1]
    if cut < dates_sorted[-1]:
        print("沪深最新公布日不同步, 展示回退到两市同步日:", cut,
              "(两市最新: 沪=%s 深=%s)" % (sh_have and sorted(sh_have)[-1], sz_have and sorted(sz_have)[-1]), flush=True)
    dates_sorted = [d for d in dates_sorted if d <= cut]
    today = cut
    week_days = dates_sorted[-5:]
    month_days = dates_sorted[-21:]

    def cum(days):
        dc = {x["c"]: 0.0 for x in daily}
        for ds in days:
            for c, it in items_by.get(ds, {}).items():
                if it["f"] is not None:
                    dc[c] += it["f"]
        return dc
    w_sum = cum(week_days); m_sum = cum(month_days)

    lpub = last_published_state()
    # 抓取时间统一用北京时间(GitHub Actions 运行在 UTC, 直接 now() 会少 8 小时, 容易被误读成盘中时间)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    if lpub and lpub.get("day") == today:
        stamp = lpub.get("updated") or stamp
    # 各类指数K线: 逐类尝试东财secid, 失败退腾讯; 仍缺的用历史K线缓存补齐(保证不出现整段空白)
    _kcache = load_kline_cache()
    _kcat = _kcache.setdefault("cat", {})
    cat_kline = {}
    for _cat, (_e_sec, _tx) in CAT_INDEX.items():
        try:
            cat_kline[_cat] = fetch_kline(dates_sorted, _e_sec)
        except Exception as _e:
            try:
                cat_kline[_cat] = fetch_kline_tx(dates_sorted, _tx)
            except Exception as _e2:
                print(f"指数K线失败 {_cat}: {_e2}", flush=True)
                cat_kline[_cat] = [None] * len(dates_sorted)
        cat_kline[_cat], _hit = merge_kline(dates_sorted, cat_kline[_cat],
                                            _kcat.setdefault(_cat, {}))
        if _hit:
            print(f"  {_cat} K线缓存补齐 {_hit} 日", flush=True)
        fill_kline_gaps(dates_sorted, cat_kline[_cat], _kcat[_cat], _e_sec, _tx, _cat)
    payload = {
        "updated": stamp,
        "data_asof": today,
        "deep_start": deep_start,
        "dates": [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in dates_sorted],
        "date_total": {k: round(v / 1e8, 3) for k, v in date_total.items()},
        "cat_total": {str(k): {cc: round(vv / 1e8, 3) for cc, vv in v.items()} for k, v in cat_total.items()},
        "cat_kline": cat_kline,
        "etfs": [],
    }
    try:
        payload["kline"] = fetch_kline(dates_sorted)
        print("中证全指K线已更新", flush=True)
    except Exception as e:
        print("东财K线失败, 尝试腾讯源:", e)
        try:
            payload["kline"] = fetch_kline_tx(dates_sorted)
            print("腾讯K线已更新", flush=True)
        except Exception as e2:
            print("K线拉取失败(报表其余部分不受影响):", e2)
            payload["kline"] = [None] * len(dates_sorted)
    payload["kline"], _hit = merge_kline(dates_sorted, payload["kline"],
                                        _kcache.setdefault("kline", {}))
    fill_kline_gaps(dates_sorted, payload["kline"], _kcache["kline"],
                    "1.000985", "sh000985", "中证全指")
    _ok = sum(1 for x in payload["kline"] if x)
    print("中证全指K线: 有效 %d/%d 日%s" % (_ok, len(dates_sorted),
          (", 缓存补齐%d日" % _hit) if _hit else ""), flush=True)
    save_kline_cache(_kcache, dates_sorted)
    dsh_all, s5, n5 = {}, {}, {}
    for code, _, _ in TARGETS:
        # 2025-12-31 份额/净值 基准备锚，用于"每日倍量"：单只按份额、同类/全表按金额
        _prev = None; _dd = {}
        for _ds in dates_sorted:
            _it = items_by.get(_ds, {}).get(code)
            if _it:
                _k = f"{_ds[:4]}-{_ds[4:6]}-{_ds[6:]}"
                if _prev is not None:
                    _dd[_k] = round((_it["s"] - _prev) / 1e8, 4)
                _prev = _it["s"]
        dsh_all[code] = _dd
        s5[code] = (shares.get("20251231", {}).get(code) or 0) / 1e8
        _nn = None
        for _ds in sorted(nav.get(code, {})):
            if str(_ds) <= "20251231":
                _nn = nav[code][_ds]
        n5[code] = _nn or 0

    for code, name, mkt in TARGETS:
        payload["etfs"].append({
            "c": code, "n": name, "m": "沪" if mkt == "sh" else "深",
            "cat": CAT_MAP.get(code, "其他"),
            "today": (items_by.get(today, {}).get(code, {}).get("f") or 0) / 1e8,
            "week": round(w_sum.get(code, 0) / 1e8, 3),
            "month": round(m_sum.get(code, 0) / 1e8, 3),
            "last_share": (lambda c=code: (items_by.get(today, {}).get(c, {}).get("s") or 0) / 1e8)(),
            "last_nav": (items_by.get(today, {}).get(code, {}).get("w") or 0),
            "s2025": s5.get(code, 0),
            "n2025": n5.get(code, 0),
            "dsh": dsh_all.get(code, {}),
            "series": {f"{ds[:4]}-{ds[4:6]}-{ds[6:]}": round((items_by.get(ds, {}).get(code, {}).get("f") or 0) / 1e8, 3)
                       for ds in dates_sorted},
        })
    # 每日总持仓市值(全市场口径, 亿元): 每只 份额×净值, 缺日用前一交易日前值填充
    per_day = {}
    for it in daily:
        per_day.setdefault(it["c"], {})[it["d"]] = (it["s"], it["w"])
    last_seen = {}
    mv_total = {}
    for ds in dates_sorted:
        tot = 0.0
        for c, _, _ in TARGETS:
            pd = per_day.get(c, {})
            if ds in pd:
                last_seen[c] = pd[ds]
            s, w = last_seen.get(c, (None, None))
            if s is not None and w is not None:
                tot += s * w
        mv_total[ds] = round(tot / 1e8, 1)
    payload["mv_total"] = mv_total
    return payload

def escape_html(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def render_html(p):
    def fnum(v, sign=False):
        if v is None:
            return "—"
        s = f"{v:+,.2f}" if sign else f"{v:,.2f}"
        return s
    def cls(v):
        return "pos" if v >= 0 else "neg"
    def ftag(code):
        if code in NEW_TAG_CODES:
            return f'<span class="tag">{NEW_TAG}</span>'
        if code in BASE23:
            return f'<span class="tag tagb">{BASE_TAG}</span>'
        return ''
    dates = p["dates"]
    dt = {}
    for k, v in p["date_total"].items():
        kk = str(k)
        if len(kk) == 8:
            kk = f"{kk[:4]}-{kk[4:6]}-{kk[6:]}"
        dt[kk] = v
    # 近21交易日用于柱状图
    chart = dates[-21:]
    chart_total = [dt.get(d, 0) for d in chart]
    maxabs = max([abs(x) for x in chart_total] + [1])
    # 近一年滚动累计 (曲线), 起点对齐到深市有数据的日期
    deep_start = p.get("deep_start")
    if deep_start and len(str(deep_start)) == 8:
        ds = str(deep_start)
        deep_start = f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"
    bidx_sz = dates.index(deep_start) if deep_start in dates else 0
    bidx = bidx_sz  # 用尽深市可用历史, 曲线取最长
    y_dates = dates[bidx:]
    _mv_src = p.get("mv_total", {})
    _mvm = {}
    for _k, _v in _mv_src.items():
        _kk = str(_k)
        if len(_kk) == 8:
            _kk = f"{_kk[:4]}-{_kk[4:6]}-{_kk[6:]}"
        _mvm[_kk] = _v
    y_mv = [_mvm.get(d, 0) for d in y_dates]
    # 近一周 / 近一月 / 近半年 / 近一年 / 今年以来
    week_days = dates[-5:]
    month_days = dates[-21:]
    halfyear_days = dates[-120:]
    oneyear_days = dates[-242:]
    cur_year = str(datetime.now().year)
    ytd_days = [d for d in dates if str(d)[:4] == cur_year]
    week_tot = sum(dt.get(d, 0) for d in week_days)
    month_tot = sum(dt.get(d, 0) for d in month_days)
    halfyear_tot = sum(dt.get(d, 0) for d in halfyear_days)
    oneyear_tot = sum(dt.get(d, 0) for d in oneyear_days)
    ytd_tot = sum(dt.get(d, 0) for d in ytd_days)
    today_tot = dt.get(dates[-1], 0)

    # --- 各类指数K线联动数据 (下拉切换) ---
    _dates_fmt = dates
    _cat_dt = {}   # 转键: YYYYMMDD -> YYYY-MM-DD, 供每类每日净买入取值
    for _ck, _cv in (p.get("cat_total") or {}).items():
        _ckk = str(_ck)
        if len(_ckk) == 8:
            _ckk = f"{_ckk[:4]}-{_ckk[4:6]}-{_ckk[6:]}"
        _cat_dt[_ckk] = _cv
    _tot_dt = {}   # 中证全指: 全市场每日净买入合计(键转YYYY-MM-DD)
    for _tk, _tv in (p.get("date_total") or {}).items():
        _tkk = str(_tk)
        if len(_tkk) == 8:
            _tkk = f"{_tkk[:4]}-{_tkk[4:6]}-{_tkk[6:]}"
        _tot_dt[_tkk] = _tv
    # 每类: 该类当日ETF净买入合计(k键=YYYY-MM-DD, 含缺失天填0); 中证全指在首项
    def _cat_series(cat):
        return [round((_cat_dt.get(d, {}) or {}).get(cat, 0), 3) for d in _dates_fmt]
    i_kl_names = ["中证全指"] + list(CAT_INDEX.keys())
    _zzkl = p.get("kline") or [None] * len(dates)
    i_kl_series = [_zzkl] + [p.get("cat_kline", {}).get(cat) or [None] * len(dates) for cat in i_kl_names[1:]]
    _tot_series = [round(_tot_dt.get(d, 0), 3) for d in _dates_fmt]
    i_qd_series = [_tot_series] + [_cat_series(cat) for cat in i_kl_names[1:]]
    INAMES = json.dumps(i_kl_names, ensure_ascii=False)
    ISERIES = json.dumps(i_kl_series, ensure_ascii=False)
    ISERIES_Q = json.dumps(i_qd_series, ensure_ascii=False)
    D_ARR = json.dumps(dates, ensure_ascii=False)
    KLN_JS = ("<script>\n"
      "var IDX_NAMES=" + INAMES + ";\n"
      "var IDX_K=" + ISERIES + ";\n"
      "var IDX_Q=" + ISERIES_Q + ";\n"
      "var DATA_D=" + D_ARR + ";\n"
      "(function(){\n"
      "function go(){\n"
      " var box=document.getElementById('klnBox');\n"
      " var sel=document.getElementById('klnCat');\n"
      " if(!window.echarts){var t=document.getElementById('klnTip');if(t)t.textContent='图表库未加载(需联网)';return;}\n"
      " var chart=echarts.init(box),cur=120,ci=0;\n"
      " function opt(n,ci2){\n"
      "  var K=IDX_K[ci2],Q=IDX_Q[ci2];\n"
      "  var s=(n>0)?Math.max(0,DATA_D.length-n):0,tail=(s>0)?{startValue:s,endValue:DATA_D.length-1} : null;\n"
      "  var ds=DATA_D.slice(s),ks=K.slice(s),qs=Q.slice(s);\n"
      "  return {axisPointer:{link:[{xAxisIndex:[0,1]}],lineStyle:{color:'#98a2b8'}},\n"
      "   grid:[{left:50,right:56,top:16,height:300,gridIndex:0},{left:50,right:56,bottom:28,height:120,gridIndex:1}],\n"
      "   xAxis:[{type:'category',data:ds,gridIndex:0,boundaryGap:true,axisLine:{lineStyle:{color:'#c9cfdd'}},axisLabel:{color:'#7a8194',fontSize:10},axisTick:{show:false}},\n"
      "          {type:'category',data:ds,gridIndex:1,axisLine:{lineStyle:{color:'#c9cfdd'}},axisLabel:{show:false},axisTick:{show:false}}],\n"
      "   yAxis:[{scale:true,gridIndex:0,position:'right',splitLine:{lineStyle:{color:'#eef1f6'}},axisLabel:{color:'#7a8194',fontSize:10}},\n"
      "          {scale:true,gridIndex:1,position:'right',splitLine:{show:false},axisLabel:{color:'#7a8194',fontSize:10,formatter:function(v){return v.toFixed(0);}}}],\n"
      "   dataZoom:[{type:'inside',xAxisIndex:[0,1],zoomOnMouseWheel:true,moveOnMouseMove:true,moveOnMouseWheel:true,throttle:50},\n"
      "             {type:'slider',xAxisIndex:[0,1],height:18,bottom:0,startValue:0,endValue:ds.length-1,brushSelect:false,textStyle:{fontSize:9,color:'#7a8194'},borderColor:'#dfe4ef',fillerColor:'rgba(99,126,188,0.12)',handleStyle:{color:'#b7c2da'},dataBackground:{lineStyle:{color:'#c9d2e4'},areaStyle:{color:'rgba(99,126,188,0.06)'}}}],\n"
      "   series:[\n"
      "    {name:'指数K线',type:'candlestick',data:ks.map(function(x){return x?[x.o,x.c,x.l,x.h]:[null,null,null,null];}),\n"
      "     itemStyle:{color:'#d43d2a',color0:'#1f9d7b',borderColor:'#d43d2a',borderColor0:'#1f9d7b'}},\n"
      "    {name:'该类ETF净买卖',type:'bar',xAxisIndex:1,yAxisIndex:1,data:qs,\n"
      "     itemStyle:{color:function(p){return p.value>=0?'#d43d2a':'#1f9d7b';}}}\n"
      "   ],\n"
      "   tooltip:{trigger:'axis',axisPointer:{type:'cross'},position:[8,338],confine:true,backgroundColor:'#2a2f3a',borderWidth:0,textStyle:{color:'#fff',fontSize:12},extraCssText:'white-space:nowrap;max-width:880px;padding:6px 10px;box-shadow:0 2px 8px rgba(0,0,0,.15);',\n"
      "    formatter:function(ps){var i=ps[0].dataIndex,g=i+s,d=DATA_D[g],k=K[g]||{},q=Q[g];\n"
      "     var s1='';\n"
      "     if(k.o!=null){s1=' &nbsp;开'+k.o+' 高'+k.h+' 低'+k.l+' 收'+k.c;}\n"
      "     var col=q>=0?'#f0705c':'#46c7a6';\n"
      "     var lab=(ci2===0)?'当日净买卖':'该类ETF净买卖';\n"
      "     return '<b>'+d+'</b>'+s1+' &nbsp;'+lab+' <b style=\"color:'+col+'\">'+(q>=0?'+':'')+q.toFixed(2)+' 亿</b>';}}\n"
      "  };\n"
      " }\n"
      " chart.setOption(opt(cur,ci));\n"
      " function upd(){chart.setOption(opt(cur,ci),true);}\n"
      " sel.addEventListener('change',function(){ci=sel.selectedIndex;chart.setOption(opt(cur,ci));});\n"
      " var btns=document.querySelectorAll('.rng');\n"
      " Array.prototype.forEach.call(btns,function(b){b.addEventListener('click',function(){\n"
      "   var _n2=parseInt(b.getAttribute('data-n'),10);cur=(_n2===0)?0:(isNaN(_n2)?120:_n2);\n"
      "   Array.prototype.forEach.call(btns,function(x){x.classList.toggle('sel',x===b);});\n"
      "   chart.setOption(opt(cur,ci));\n"
      " });});\n"
      "window.addEventListener('resize',function(){chart.resize();});\n"
      "}\n"
      "if(document.readyState==='loading'){document.addEventListener('DOMContentLoaded',go);}else{go();}\n"
      "})();\n"
      "</script>")

    _cat_opts = "".join('<option%s>%s</option>' % (' selected' if i == 0 else '', _n) for i, _n in enumerate(i_kl_names))

    # 内联 ECharts，避免境外 CDN 在本机加载失败导致图表空白
    _EC_PATH = r"C:\Users\wxk11\.trae-cn\memory\echarts.min.js"
    if os.path.exists(_EC_PATH) and os.path.getsize(_EC_PATH) > 100000:
        _ec = io.open(_EC_PATH, encoding="utf-8").read().replace("</script>", "<\\/script>")
        ECHARTS_HTML = "<script>" + _ec + "</script>"
    else:
        ECHARTS_HTML = ('<script src="https://registry.npmmirror.com/echarts/5.5.0/files/dist/echarts.min.js"></script>')

    etfs = sorted(p["etfs"], key=lambda e: e["month"])

    # 同类(指数)品种归集
    agg = {}
    for e in etfs:
        agg.setdefault(e.get("cat", "其他"), []).append(e)
    cat_rows_html = ""
    cat_share_tot = cat_today_tot = cat_week_tot = cat_month_tot = cat_mv_tot = 0.0
    cat_s25_tot = cat_mv25_tot = 0.0
    for cat in cat_sort(agg):
        es = agg[cat]
        td = sum(x["today"] for x in es); wk = sum(x["week"] for x in es)
        mo = sum(x["month"] for x in es); sh = sum(x["last_share"] for x in es)
        mv = sum(x["last_share"] * x["last_nav"] for x in es)
        s25 = sum(x.get("s2025", 0) for x in es)
        mv25 = sum(x.get("s2025", 0) * x.get("n2025", 0) for x in es)
        cat_today_tot += td; cat_week_tot += wk; cat_month_tot += mo; cat_share_tot += sh; cat_mv_tot += mv
        cat_s25_tot += s25; cat_mv25_tot += mv25
        w = min(abs(mo) / 200 * 100, 100)
        cat_rows_html += f"""<tr>
          <td><b>{escape_html(cat)}</b><span class="code">{len(es)}只</span></td>
          <td class="r {cls(td)}">{fnum(td, True)}</td>
          <td class="r {cls(wk)}">{fnum(wk, True)}</td>
          <td class="r {cls(mo)}">{fnum(mo, True)}</td>
          <td class="r">{s25:,.1f}</td>
          <td class="r">{mv25:,.1f}</td>
          <td class="r">{sh:,.1f}</td>
          <td class="r">{mv:,.1f}</td>
          <td class="tbar"><div class="tbf"><i class="{cls(mo)}" style="width:{w:.0f}%"></i></div></td></tr>"""
    cat_tot_row = f"""<tr class="ctot"><td><b>全部（{len(agg)}类{len(etfs)}只）</b></td>
      <td class="r {cls(cat_today_tot)}">{fnum(cat_today_tot, True)}</td>
      <td class="r {cls(cat_week_tot)}">{fnum(cat_week_tot, True)}</td>
      <td class="r {cls(cat_month_tot)}">{fnum(cat_month_tot, True)}</td>
      <td class="r">{cat_s25_tot:,.1f}</td>
      <td class="r">{cat_mv25_tot:,.1f}</td>
      <td class="r">{cat_share_tot:,.1f}</td>
      <td class="r">{cat_mv_tot:,.1f}</td><td></td></tr>"""

    # 每日明细矩阵 (最近 HOT 个交易日)
    HOT = 10
    hot_dates = dates[-HOT:]
    hot_html = ""
    mcol_headers = "".join(f"<th>{d[5:]}</th>" for d in hot_dates)
    # 单元格: 上行=净买卖金额(亿元,单位'亿'), 下行=倍量(单位'倍'); v=净买卖(亿), m=倍量
    def _dm_cell(v, m=None):
        if v is None:
            return '<td class="r" style="color:var(--mut)">—</td>'
        if abs(v) < 0.001:
            top, c = "0", ""
        else:
            top, c = fnum(v, True) + "亿", cls(v)
        if m is None:
            return f'<td class="r {c}">{top}</td>'
        return f'<td class="r {c}">{top}<div class="mult {cls(m)}">{m:+.2f}倍</div></td>'
    # 同一指数的 ETF 放在一起展示: 类别按固定顺序(CAT_ORDER), 类内按单只近{HOT}日合计降序, 类前插入分组行
    _hot_sum = lambda e: sum(e["series"].get(d) or 0 for d in hot_dates)
    _groups = {}
    for e in etfs:
        _groups.setdefault(e.get("cat", "其他"), []).append(e)
    for _cat in cat_sort(_groups):
        hot_html += ('<tr class="ghead"><td colspan="%d">%s · %d只</td></tr>'
                     % (len(hot_dates) + 1, escape_html(_cat), len(_groups[_cat])))
        for e in sorted(_groups[_cat], key=_hot_sum, reverse=True):
            ser = e["series"]
            bz = e.get("s2025", 0) * 0.001 if e.get("s2025", 0) > 0 else None
            dsh = e.get("dsh", {})
            cells = ""
            for d in hot_dates:
                v = ser.get(d)
                m = (dsh.get(d) / bz) if (bz and dsh.get(d) is not None) else None
                cells += _dm_cell(v, m)
            hot_html += f"<tr><td><span class='mkt'>{e['m']}</span>{escape_html(e['n'])}{ftag(e['c'])}</td>{cells}</tr>"

    # 同类指数归集 · 每日净买卖明细矩阵 (最近 HOT 个交易日)
    cat_daily = {}
    for e in etfs:
        cat = e.get("cat", "其他")
        cd = cat_daily.setdefault(cat, {})
        for d in hot_dates:
            v = e["series"].get(d)
            if v is not None:
                cd[d] = cd.get(d, 0) + v
    cat_order = cat_sort(cat_daily)
    cat_mv = {}
    for e in etfs:
        g = e.get("cat", "其他")
        cat_mv[g] = cat_mv.get(g, 0) + e.get("s2025", 0) * e.get("n2025", 0)
    cat_daily_html = ""
    for cat in cat_order:
        cbz = cat_mv.get(cat, 0) * 0.001 if cat_mv.get(cat, 0) > 0 else None
        cells = ""
        for d in hot_dates:
            v = cat_daily[cat].get(d)
            m = (v / cbz) if (cbz and v is not None) else None
            cells += _dm_cell(v, m)
        cat_daily_html += f'<tr><td><b>{escape_html(cat)}</b><span class="code">{len(agg.get(cat, []))}只</span></td>{cells}</tr>'
    _all_mv = sum(e.get("s2025", 0) * e.get("n2025", 0) for e in etfs)
    _all_bz = _all_mv * 0.001 if _all_mv > 0 else None
    tot_cells = ""
    for d in hot_dates:
        v = dt.get(d, 0)
        m = (v / _all_bz) if _all_bz and v is not None else None
        tot_cells += _dm_cell(v, m)
    cat_daily_tot = f'<tr class="ctot"><td><b>全部（{len(cat_daily)}类{len(etfs)}只）</b></td>{tot_cells}</tr>'

    # 表格行: 同一指数的 ETF 放在一起, 类别按固定顺序(CAT_ORDER), 类内按近一月降序, 类前插入分组行
    rows = ""
    _sum_groups = {}
    for e in etfs:
        _sum_groups.setdefault(e.get("cat", "其他"), []).append(e)
    _sum_rows = ""
    for _cat in cat_sort(_sum_groups):
        _sum_rows += ('<tr class="ghead"><td colspan="6">%s · %d只</td></tr>'
                      % (escape_html(_cat), len(_sum_groups[_cat])))
        for e in sorted(_sum_groups[_cat], key=lambda x: x["month"], reverse=True):
            _sum_rows += f"""<tr>
          <td><span class="mkt">{e['m']}</span>{escape_html(e['n'])}{ftag(e['c'])}<span class="code">{e['c']}</span></td>
          <td class="r">{e['last_share']:,.1f}</td>
          <td class="r {cls(e['today'])}">{fnum(e['today'], True)}</td>
          <td class="r {cls(e['week'])}">{fnum(e['week'], True)}</td>
          <td class="r {cls(e['month'])}">{fnum(e['month'], True)}</td>
          <td class="tbar"><div class="tbf"><i class="{cls(e['month'])}" style="width:{min(abs(e['month'])/50*100,100):.0f}%"></i></div></td>
        </tr>"""
    rows = _sum_rows

    # 柱状图
    bars = ""
    for i, d in enumerate(chart):
        v = chart_total[i]
        h = abs(v) / maxabs * 100
        bars += f"""<div class="col" title="{d} {fnum(v,True)}亿">
          <div class="bwrap"><div class="bar {cls(v)}" style="height:{max(h,1.5):.1f}%"></div></div>
          <div class="dt">{d[5:]}</div></div>"""

    # 累计持仓金额折线(SVG)
    W, H = 860, 120; pad = 12
    mn, mx = min(y_mv), max(y_mv)
    if mn == mx: mn -= 1; mx += 1
    npts = len(y_mv)
    pts = []
    for i, v in enumerate(y_mv):
        x = pad + i * (W - 2 * pad) / (npts - 1)
        y = H - pad - (v - mn) / (mx - mn) * (H - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    poly = " ".join(pts)
    last_pts = pts[-1]; last_v = y_mv[-1]
    ypt_json = json.dumps([{"d": y_dates[i], "v": round(y_mv[i], 1)} for i in range(len(y_dates))], ensure_ascii=False)
    JS_CODE = ("<script>\n"
      "const YPT=" + ypt_json + ";\n"
      "const C0=" + str(pad) + ",C1=" + str(W - pad) + ",CH=" + str(H) +
      ",CMN=" + f"{mn:.0f}" + ",CMX=" + f"{mx:.0f}" + ",WW=" + str(W) + ";\n"
      "const CVD=document.getElementById('cumSvg'),TIP=document.getElementById('cumTip'),G=document.getElementById('cumGuide');\n"
      "const N=YPT.length;\n"
      "function xAt(i){return C0+i*(C1-C0)/(N-1);}\n"
      "function FMT(v){return v.toFixed(1)+'亿';}\n"
      "CVD.addEventListener('mousemove',function(e){"
      "var r=CVD.getBoundingClientRect();"
      "var sx=(e.clientX-r.left)/r.width*WW;"
      "var i=Math.round((sx-C0)/(C1-C0)*(N-1));"
      "if(i<0)i=0;if(i>N-1)i=N-1;"
      "var p=YPT[i],gx=xAt(i);"
      "G.setAttribute('x1',gx);G.setAttribute('x2',gx);"
      "TIP.style.color='var(--accent)';"
      "TIP.textContent='日期 '+p.d+'  持仓金额 '+FMT(p.v);"
      "});"
      "CVD.addEventListener('mouseleave',function(){G.setAttribute('x1',-10);G.setAttribute('x2',-10);});"
      "\n</script>")

    def fmt_dt(d):
        return f"{d[0:4]}-{d[5:7]}-{d[8:10]}"

    html = f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>全市场宽基指数基金 · 每日净买入卖出统计</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#1a1d24;--mut:#7a8194;--line:#e6e8ee;
  --pos:#d43d2a;--posbg:#fdecea;--neg:#1f9d7b;--negbg:#e6f6f0;--accent:#2f54eb;}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  background:var(--bg);color:var(--ink);line-height:1.55;}}
.wrap{{max-width:980px;margin:0 auto;padding:20px 16px 60px;}}
.top{{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:10px;margin-bottom:18px;}}
h1{{font-size:22px;margin:0;font-weight:700}}
.sub{{color:var(--mut);font-size:12px;margin-top:6px;display:flex;gap:14px;flex-wrap:wrap}}
.sub b{{font-weight:600;color:var(--accent)}}
.kpis{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));grid-auto-rows:1fr;gap:12px;margin-bottom:22px}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;justify-content:center}}
.kpi .lb{{font-size:12px;color:var(--mut)}}
.kpi .vl{{font-size:22px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums}}
.kpi .tg{{font-size:12px;margin-top:2px}}
.pos{{color:var(--pos)}} .neg{{color:var(--neg)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:22px}}
.card h2{{font-size:15px;margin:0 0 14px;font-weight:600}}
.bars{{display:flex;align-items:flex-end;gap:4px;height:190px;}}
.col{{flex:1;display:flex;flex-direction:column;align-items:center;gap:4px;height:100%;}}
.bwrap{{flex:1;display:flex;align-items:flex-end;width:100%}}
.bar{{width:100%;border-radius:3px;min-height:2px}}
.bar.pos{{background:linear-gradient(180deg,#e8836f,var(--pos))}}
.bar.neg{{background:linear-gradient(180deg,#54c2a6,var(--neg))}}
.dt{{font-size:10px;color:var(--mut);transform:rotate(-40deg);transform-origin:top right}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{font-size:12px;color:var(--mut);font-weight:500;text-align:right;padding:6px 8px;border-bottom:2px solid var(--line);white-space:nowrap}}
th:first-child{{text-align:left}}
td{{padding:7px 8px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}}
td.r{{text-align:right;white-space:nowrap}}
tr.ctot td{{border-top:2px solid var(--ink);font-weight:600;background:#fafbfc}}
tr.ghead td{{background:#eef2fa;color:#2b3a67;font-weight:700;font-size:11px;padding:5px 8px;border-top:1px solid var(--line)}}
td.zero{{color:var(--mut);font-size:11px;opacity:.65}}
.mult{{display:block;font-size:10px;opacity:.72;margin-top:1px;font-family:var(--font-mono,"SFMono-Regular",Consolas,monospace)}}
table.matrix td{{font:11px var(--font-mono,"SFMono-Regular",Consolas,monospace)}}
table.matrix th{{font-size:10px}}
.mkt{{display:inline-block;font-size:10px;color:var(--mut);border:1px solid var(--line);border-radius:4px;padding:0 4px;margin-right:6px}}
.code{{color:var(--mut);font-size:11px;margin-left:6px}}
.tag{{display:inline-block;font-size:10px;line-height:15px;color:#b45309;background:#fff7ed;
  border:1px solid #fed7aa;border-radius:4px;padding:0 5px;margin-left:6px;vertical-align:1px;font-weight:500;white-space:nowrap}}
.tagb{{color:#1d4ed8;background:#eff6ff;border-color:#bfdbfe}}
.tbar{{width:90px}}.tbf{{background:#f0f1f4;border-radius:3px;height:10px;overflow:hidden}}
.tbf i{{display:block;height:100%;border-radius:3px}}
.tbf i.pos{{background:var(--pos)}}.tbf i.neg{{background:var(--neg)}}

.note{{color:var(--mut);font-size:12px;margin-top:18px;line-height:1.7}}
.svgwrap{{margin-top:16px}}
.chartbox{{position:relative}}
.cumtip{{display:block;text-align:center;margin:2px auto 4px;min-height:18px;
  border:none;box-shadow:none;background:transparent;color:var(--mut);
  font:12px "SFMono-Regular",Consolas,monospace;pointer-events:none;white-space:nowrap}}
svg text{{fill:var(--mut);font-size:10px}}
.foot{{color:var(--mut);font-size:11px;text-align:center;margin-top:30px}}
.klnctl{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}}
.klnctl .kp{{font-size:12px;color:var(--mut)}}
.rng{{border:1px solid var(--line);background:#fff;border-radius:8px;padding:5px 12px;font-size:12px;cursor:pointer;color:var(--ink)}}
.rng:hover{{border-color:var(--accent)}}
.rng.sel{{background:var(--accent);color:#fff;border-color:var(--accent)}}
.kpt{{font-size:12px;color:var(--mut);margin-left:auto;font-family:SFMono-Regular,Consolas,monospace}}
.ktip{{font-size:12px;color:var(--mut);text-align:center;margin-top:8px;min-height:16px;font-family:SFMono-Regular,Consolas,monospace}}
</style>
  {ECHARTS_HTML}
  </head><body><div class="wrap">
  <div class="top">
    <div>
      <h1>全部宽基ETF · 每日净买入 / 净卖出</h1>
      <div class="sub"><span>数据日 <b>{escape_html(p['data_asof'])}</b></span>
        <span>数据抓取时间（北京时间） <b>{escape_html(p['updated'])}</b></span>
        <span>标的口径：8大宽基指数跟踪ETF 共 <b>{len(etfs)}</b> 只 · 全市场净申赎</span>
        <button onclick="location.reload()" title="点击重新加载，并按沪深两市同步日期展示最新数据"
           style="cursor:pointer;margin-left:6px;padding:4px 12px;border:1px solid var(--line,#ccc);border-radius:6px;background:var(--card,#fff);color:var(--txt,#111);font-size:12px">🔄 刷新数据</button>
        <a href="etf-flow-broad.html" title="8类宽基ETF 累计净买入 / 持仓金额 / 每日净申赎走势图"
           style="cursor:pointer;margin-left:6px;padding:4px 12px;border:1px solid var(--line,#ccc);border-radius:6px;background:var(--card,#fff);color:var(--txt,#111);font-size:12px;text-decoration:none;display:inline-block">📈 净流入走势图</a></div>
      <div style="color:var(--mut);font-size:12px;margin-top:6px">本表为全市场宽基指数ETF（{len(etfs)}只，覆盖科创板50、创业板指、上证50、沪深300、中证500、中证A500、中证1000、中证2000 八大宽基）的每日净申赎估算；仅含纯跟踪该指数的产品，排除增强型与风格型（成长/价值/红利/低波）。</div>
    </div>
  </div>
  <div class="kpis">
    <div class="kpi"><div class="lb">最新交易日 {fmt_dt(dates[-1])} 合计</div>
      <div class="vl {cls(today_tot)}">{fnum(today_tot, True)}</div>
      <div class="tg {cls(today_tot)}">{ "净买入" if today_tot>=0 else "净卖出" } 亿元</div></div>
    <div class="kpi"><div class="lb">近一周累计 (5个交易日)</div>
      <div class="vl {cls(week_tot)}">{fnum(week_tot, True)}</div>
      <div class="tg {cls(week_tot)}">{ "净买入" if week_tot>=0 else "净卖出" } 亿元</div></div>
    <div class="kpi"><div class="lb">近一月累计 (21个交易日)</div>
      <div class="vl {cls(month_tot)}">{fnum(month_tot, True)}</div>
      <div class="tg {cls(month_tot)}">{ "净买入" if month_tot>=0 else "净卖出" } 亿元</div></div>
    <div class="kpi"><div class="lb">近半年累计 (约120个交易日)</div>
      <div class="vl {cls(halfyear_tot)}">{fnum(halfyear_tot, True)}</div>
      <div class="tg {cls(halfyear_tot)}">{ "净买入" if halfyear_tot>=0 else "净卖出" } 亿元</div></div>
    <div class="kpi"><div class="lb">近一年累计 (约242个交易日)</div>
      <div class="vl {cls(oneyear_tot)}">{fnum(oneyear_tot, True)}</div>
      <div class="tg {cls(oneyear_tot)}">{ "净买入" if oneyear_tot>=0 else "净卖出" } 亿元</div></div>
    <div class="kpi"><div class="lb">今年以来累计 ({cur_year}年{len(ytd_days)}个交易日)</div>
      <div class="vl {cls(ytd_tot)}">{fnum(ytd_tot, True)}</div>
      <div class="tg {cls(ytd_tot)}">{ "净买入" if ytd_tot>=0 else "净卖出" } 亿元</div></div>
  </div>
  <div class="card"><h2>累计净买入 / 持仓金额 / 每日净申赎走势（8类宽基ETF · 可缩放平移）</h2>
    <div style="overflow-x:auto">
      <iframe src="etf-flow-broad.html" title="8类宽基ETF净流入走势图" loading="lazy"
        style="width:886px;height:860px;border:0;display:block;margin:0 auto"></iframe>
    </div>
  </div>
  <div class="card"><h2>同类指数品种 · 每日净买卖明细（金额 / 倍量金额 · 最近{HOT}个交易日，亿元 · 可横向滚动）</h2>
    <div style="overflow-x:auto"><table class="matrix">
      <thead><tr><th>指数类别</th>{mcol_headers}</tr></thead>
      <tbody>{cat_daily_html}{cat_daily_tot}</tbody>
    </table></div>
    <div style="color:var(--mut);font-size:11px;margin-top:8px">将跟踪同一指数的多只 ETF 归集加总，观察该指数方向每日整体净买卖。
      每格上行=净买卖金额(亿元)，下行=倍量金额（＝当日净买入金额 ÷ 该类 2025-12-31 市值×0.1%，单位倍）。
      「0」表示该类当日份额较前日无净变化。正值=净买入(红)，负值=净卖出(绿)。</div>
  </div>
  <div class="card"><h2>全部品种 · 每日净买卖合计（近21个交易日，亿元）</h2>
    <div class="bars">{bars}</div>
    <div class="svgwrap"><div class="chartbox">
      <h2 style="font-size:14px">累计持仓金额 · 最长 {len(y_dates)}个交易日（亿元）</h2>
      <div id="cumTip" class="cumtip"></div>
      <svg id="cumSvg" viewBox="0 0 {W} {H}" width="100%" height="{H}" preserveAspectRatio="none">
        <line id="cumGuide" x1="-10" y1="{pad}" x2="-10" y2="{H-pad}" stroke="#c0c6d4" stroke-width="1" stroke-dasharray="3 3"/>
        <polyline points="{poly}" fill="none" stroke="#2f54eb" stroke-width="1.5"/>
        <circle cx="{last_pts.split(',')[0]}" cy="{last_pts.split(',')[1]}" r="3.5" fill="#2f54eb"/>
        <text x="{pad}" y="{pad-4}">{mn:.0f}</text>
        <text x="{W-pad}" y="{pad-4}" text-anchor="end">{mx:.0f}亿</text>
        <text x="{W-pad}" y="{H-6}" text-anchor="end">{last_v:,.0f}亿</text>
      </svg>
    </div></div>
    {JS_CODE}
  </div>
  <div class="card"><h2>指数K线 × 每日净买入联动（上K线 下当日净买卖）</h2>
    <div class="klnctl"><span class="kp">指数</span>
      <select id="klnCat" style="font-size:12px;padding:2px 6px;border:1px solid var(--line);border-radius:4px;background:var(--bg);color:var(--fg)">{_cat_opts}</select>
      <span class="kp" style="margin-left:10px">显示范围</span>
      <button class="rng" data-n="60">60日</button>
      <button class="rng sel" data-n="120">120日</button>
      <button class="rng" data-n="250">250日</button>
      <button class="rng" data-n="0">全部</button>
      <span class="kpt" id="klnDate"></span></div>
    <div id="klnBox" style="height:520px;width:100%"></div>
    <div id="klnTip" class="ktip">默认显示中证全指K线与全部宽基ETF每日净买入联动；下拉可切换至{len(CAT_INDEX)}类细分指数（沪深300、创业板指等）K线 × 该类ETF净买入合计。上方为指数日K线，下方为当日净买入金额（亿元）；红=净买入、绿=净卖出。</div>
  </div>
  <div class="card"><h2>分品种汇总 · 近一周 / 近一月净买入卖出（亿元）</h2>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>品种</th><th>最新份额(亿)</th><th>今日</th><th>近一周</th><th>近一月</th><th style="width:90px">近一月强度</th></tr></thead>
      <tbody>{rows}</tbody>
    </table></div>
    <div style="color:var(--mut);font-size:11px;margin-top:8px">池内 {len(etfs)} 只均为 8 大宽基指数跟踪 ETF，净申赎口径为「份额变化 × 净值」；不含增强型、风格型（成长/价值/红利/低波）以及国证2000、创业板50、科创100 等其它指数产品。</div>
  </div>
  <div class="card"><h2>同类指数品种归集汇总（亿元）</h2>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>指数类别</th><th>今日</th><th>近一周</th><th>近一月</th><th>2025-12-31份额(亿)</th><th>2025-12-31市值(亿)</th><th>最新份额(亿)</th><th>持仓市值(亿)</th><th style="width:90px">近一月强度</th></tr></thead>
      <tbody>{cat_rows_html}{cat_tot_row}</tbody>
    </table></div>
    <div style="color:var(--mut);font-size:11px;margin-top:8px">将跟踪同一指数的多只 ETF 归集加总，观察该指数方向上的整体净买卖。</div>
  </div>
  <div class="card"><h2>每日净买卖明细 · 金额 / 倍量份额（最近{HOT}个交易日，亿元 · 可横向滚动）</h2>
    <div style="overflow-x:auto"><table class="matrix">
      <thead><tr><th>品种</th>{mcol_headers}</tr></thead>
      <tbody>{hot_html}</tbody>
    </table></div>
    <div style="color:var(--mut);font-size:11px;margin-top:8px">每格上行=净买卖金额(亿元)，下行=倍量份额（＝当日净申购(赎回)份额 ÷ 该 ETF 自身 2025-12-31 份额×0.1%，单位倍）。
      「0」表示该日基金份额较上一交易日无变化（申购与赎回相抵），属正常现象，非数据缺失。正值=净买入(红)，负值=净卖出(绿)。</div>
  </div>
  <div class="note"><b>口径说明：</b>净买入 / 净卖出 =（当日基金份额 − 前一日基金份额）× 当日单位净值，正值=净买入(净申购)，负值=净卖出(净赎回)。
  份额源：上交所 〈AKShare fund_etf_scale_sse(逐日)〉、深交所 〈fund_scale_daily_szse(区间批量)〉；净值源：天天基金 〈fund_open_fund_info_em〉。
  份额为日终口径，当日净买卖反映当日申购赎回结果。数据仅为展示来源，不构成投资建议。</div>
  <div class="foot">Generated by TRAE · 每日运行脚本自动刷新</div>
  {KLN_JS}
</div></body></html>"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(html)
    print("报表已生成:", REPORT)

if __name__ == "__main__":
    p = main()
    if not p:
        sys.exit(1)
    with open(os.path.join(OUT_DIR, "_etf_data.json"), "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False)
    render_html(p)
    # ASCII 文件名副本, 供外部脚本(如 Windows 计划任务)在 ANSI 编码下安全引用
    shutil.copyfile(REPORT, os.path.join(OUT_DIR, "report_latest.html"))
    # 报表写完后自动重建走势图(etf-flow-broad.html); 失败只告警, 不影响报表
    try:
        import subprocess
        subprocess.run([sys.executable, os.path.join(OUT_DIR, "build_flow.py"), "broad"],
                       check=True, timeout=300)
    except Exception as e:
        print("走势图生成失败(不影响报表):", str(e)[:120], flush=True)
    print("数据更新完成, 最新数据日:", p["data_asof"], "共", len(p["dates"]), "个交易日")