# -*- coding: utf-8 -*-
"""由刷新后的报表页自动生成净流入走势图（etf-flow-broad.html / etf-flow.html）

用法: python build_flow.py [broad|index]     # 默认 broad

数据来源：
  broad  → 全市场宽基指数基金统计.html 的 DATA_D / IDX_Q / YPT（2021-11-01 起）
           + _flow_hist_broad.json（2018-01-02~2021-10-29 自算历史段）
  index  → 国家队ETF每日净买入卖出报表.html 的 DATA_D / IDX_Q / YPT（2021-08-12 起，全量）
  上证指数 → _idx_hist.json 缓存 + 每次增量补抓腾讯日K，抓取失败时用缓存兜底
"""
import io, json, os, re, ssl, sys, urllib.request

D = os.path.dirname(os.path.abspath(__file__))
SRC = (sys.argv[1] if len(sys.argv) > 1 else "broad").strip().lower()

CFG = {
    "broad": {"page": "全市场宽基指数基金统计.html", "out": "etf-flow-broad.html",
              "title": "8类宽基ETF净流入", "btn": "2018年起（全部）", "back": "broad.html",
              "ax": (25000, -5000, 5000)},
    "index": {"page": "国家队ETF每日净买入卖出报表.html", "out": "etf-flow.html",
              "title": "股票型ETF净流入", "btn": "全部（2021-08起）", "back": "./",
              "ax": (25000, -6000, 6000)},
}
if SRC not in CFG:
    print("参数只能是 broad 或 index")
    raise SystemExit(2)
cfg = CFG[SRC]


def grab(src, name):
    """从页面 JS 中取顶层数组字面量（平衡括号 + 字符串感知）"""
    m = re.search(r"\b" + re.escape(name) + r"\s*=\s*\[", src)
    if not m:
        return None
    i = m.end() - 1
    depth, j, instr = 0, i, None
    while j < len(src):
        c = src[j]
        if instr:
            if c == "\\":
                j += 2
                continue
            if c == instr:
                instr = None
        elif c in "\"'":
            instr = c
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return json.loads(src[i:j + 1])


def load_page(path):
    if not os.path.exists(path):
        print("缺少报表页(跳过走势图):", path)
        raise SystemExit(0)
    src = io.open(path, encoding="utf-8", errors="replace").read()
    pd_, q, ypt = grab(src, "DATA_D"), grab(src, "IDX_Q"), grab(src, "YPT")
    if not pd_ or not q or not ypt:
        print("报表页缺少 DATA_D/IDX_Q/YPT(跳过走势图):", path)
        raise SystemExit(0)
    ymap = ({x["d"]: x["v"] for x in ypt} if isinstance(ypt[0], dict)
            else dict(zip(pd_, ypt)))
    return pd_, q[0], ymap


def load_index_hist():
    """上证指数：缓存 + 增量补抓（失败不中断）"""
    p = os.path.join(D, "_idx_hist.json")
    hist = {}
    if os.path.exists(p):
        hist = json.load(io.open(p, encoding="utf-8"))
    import datetime
    today = datetime.date.today()
    beg = (today - datetime.timedelta(days=40)).strftime("%Y-%m-%d")
    url = ("https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
           "?param=sh000001,day,%s,%s,60" % (beg, today.strftime("%Y-%m-%d")))
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = json.loads(urllib.request.urlopen(url, timeout=30, context=ctx)
                         .read().decode("utf-8"))
        rows = raw["data"]["sh000001"]["day"]
        for r in rows:
            hist[r[0]] = float(r[2])
        json.dump(hist, io.open(p, "w", encoding="utf-8"), ensure_ascii=False,
                  separators=(",", ":"))
        print("上证指数已更新至", rows[-1][0], rows[-1][2], flush=True)
    except Exception as e:
        print("上证指数补抓失败(沿用缓存):", str(e)[:80], flush=True)
    return hist


pd_, q0, YPT = load_page(os.path.join(D, cfg["page"]))

if SRC == "index":
    DATES = pd_
    FLOW = [None] + [round(q0[i], 1) for i in range(1, len(pd_))]
    CUM, _acc = [], 0.0
    for i in range(len(DATES)):
        _acc += FLOW[i] or 0
        CUM.append(round(_acc, 1))
    HOLD = [YPT.get(d) for d in DATES]
else:
    H = json.load(io.open(os.path.join(D, "_flow_hist_broad.json"), encoding="utf-8"))
    _n = len(H["d"])
    DATES = H["d"] + pd_
    FLOW = H["f"] + [round(q0[i], 1) for i in range(len(pd_))]
    CUM, _acc = list(H["c"]), H["c"][-1]
    for i in range(len(pd_)):
        _acc = round(_acc + q0[i], 1)
        CUM.append(_acc)
    MV = H["mv"]
    _join = pd_[0]
    _delta = MV[_join.replace("-", "")] - YPT[_join]
    HOLD = []
    for d in H["d"]:
        v = MV.get(d.replace("-", ""))
        HOLD.append(None if v is None else round(v - _delta, 1))
    HOLD += [YPT.get(d) for d in pd_]

N = len(DATES)
IX = {d: i for i, d in enumerate(DATES)}


def _snap(d, back=False):
    """把非交易日(周末/节假日)吸附到最近的交易日, 避免虚线框等标注整段丢失"""
    if d in IX:
        return d
    cand = [x for x in DATES if (x <= d if back else x >= d)]
    if not cand:
        return DATES[0] if back else DATES[-1]
    return cand[-1] if back else cand[0]


IDXH = load_index_hist()
IDX = [IDXH.get(d) for d in DATES]
print("%s: %d 天 %s ~ %s, 累计末值 %s, 持仓末值 %s, 指数缺失 %d 日" % (
    SRC, N, DATES[0], DATES[-1], CUM[-1], HOLD[-1],
    sum(1 for v in IDX if v is None)), flush=True)

W, H_ = 886, 492
XA, XB, YT, YB = 40, 834, 44, 446
DX0 = (XB - XA) / N
LV0, LV1, LSTEP = cfg["ax"]
RV0, RV1 = -1500, 1500
_il = [v for v in IDX if v]
ILO, IHI = (min(_il), max(_il)) if _il else (0, 1)
IY0, IY1 = 390, 82
BASE = YB - (0 - RV0) * (YB - YT) / (RV1 - RV0)


def xat(d):
    i = IX.get(d)
    if i is None:
        j = 0
        while j < N and DATES[j] < d:
            j += 1
        i = min(j, N - 1)
    return XA + (i + 0.5) * DX0


def yL(v):
    return YT + (LV0 - v) * (YB - YT) / (LV0 - LV1)


def yR(v):
    return YT + (RV1 - v) * (YB - YT) / (RV1 - RV0)


def yI(v):
    return IY0 - (v - ILO) * (IY0 - IY1) / (IHI - ILO)


LBL_RAW = [("2018-01-02", 6, 22, "start"),
           ("2022-04-25", -18, 26, "end"),
           ("2024-02-08", -30, 24, "end"),
           ("2024-10-08", 2, -24, "start"),
           ("2026-07-06", -12, -10, "end"),
           ("2026-12-02", -14, -26, "end")]
LBL = [{"d": d, "o": o, "dy": dy, "a": a} for d, o, dy, a in LBL_RAW]

# 持仓金额曲线上的醒目数值标记(峰/谷): 日期, x偏移, y偏移, 对齐
HOLD_MARKS = [("2026-01-12", 8, 22, "start"),
              ("2026-07-03", 8, -14, "start")]
HM = [{"d": _snap(d), "o": o, "dy": dy, "a": a} for d, o, dy, a in HOLD_MARKS]


def fmtv(v):
    """持仓金额标签: 整数不带小数, 否则保留 1 位, 均加千分位"""
    return "{:,}".format(int(round(v))) if abs(v - round(v)) < 0.05 else "{:,.1f}".format(v)


RED_RAW = []
GRN_RAW = []
RECTS = [{"d0": "2023-10-23", "d1": "2024-09-23", "y0": 104, "y1": 268},
         {"d0": "2026-07-19", "d1": "2026-11-26", "y0": 150, "y1": 362}]
for _r in RECTS:
    _r["d0"] = _snap(_r["d0"])
    _r["d1"] = _snap(_r["d1"], True)


def mk(raw):
    out = []
    for it in raw:
        if len(it) == 5:
            txt, d, tx, ty, anc = it
            off = 0 if tx is None else round(tx - xat(d), 1)
        else:
            txt, tx, ty, anc = it
            d = DATES[-1]
            off = round(tx - xat(d), 1)
        out.append({"t": txt, "d": d, "o": off, "y": ty, "a": anc})
    return out


RED, GRN = mk(RED_RAW), mk(GRN_RAW)

# ---------- 图下方标注说明（末条自动跟随最新交易日并自动取整） ----------
if SRC == "index":
    NOTE_ITEMS = [("24年924之前累计净买入约1.13万亿元", "2021-08-12", "2024-09-23", "cum"),
                  ("2023-10-23汇金公告买入ETF起，至2024-02-05，净买入约2790亿元", "2023-10-23", "2024-02-05", "sum"),
                  ("2023-10-23汇金公告买入ETF起，至924行情前（2024-09-23），净买入约7960亿元", "2023-10-23", "2024-09-23", "sum"),
                  ("25年4月关税战净买入约1990亿元", "2025-03-31", "2025-04-30", "sum"),
                  ("26年1月下旬撤退约9160亿元", "2026-01-12", "2026-01-28", "sum"),
                  ("26年3-7月继续撤退约7140亿元", "2026-03-02", "2026-07-06", "sum"),
                  ("2026-07-19国新500亿+诚通近百亿首次覆盖科技ETF，至2026-11-26，净买入约7670亿元", "2026-07-19", "2026-11-26", "sum"),
                  ("同上口径延续至最新交易日，净买入约{}亿元", "2026-07-19", None, "sum")]
else:
    NOTE_ITEMS = [("24年924之前累计净买入约1.23万亿元", "2018-01-02", "2024-09-23", "cum"),
                  ("2023-10-23汇金公告买入ETF起，至2024-02-05，净买入约2960亿元", "2023-10-23", "2024-02-05", "sum"),
                  ("2023-10-23汇金公告买入ETF起，至924行情前（2024-09-23），净买入约8200亿元", "2023-10-23", "2024-09-23", "sum"),
                  ("25年4月关税战净买入约1800亿元", "2025-03-31", "2025-04-30", "sum"),
                  ("26年1月下旬撤退约9200亿元", "2026-01-12", "2026-01-28", "sum"),
                  ("26年3-7月继续撤退约7200亿元", "2026-03-02", "2026-07-06", "sum"),
                  ("2026-07-19国新500亿+诚通近百亿首次覆盖科技ETF，至2026-11-26，净买入约7900亿元", "2026-07-19", "2026-11-26", "sum"),
                  ("同上口径延续至最新交易日，净买入约{}亿元", "2026-07-19", None, "sum")]


def _i_ge(d):
    return IX[d] if d in IX else min(i for i, x in enumerate(DATES) if x >= d)


def _i_le(d):
    return IX[d] if d in IX else max(i for i, x in enumerate(DATES) if x <= d)


_rows = []
for _t, _a, _b, _kind in NOTE_ITEMS:
    _b = DATES[-1] if _b is None else _b
    _ia, _ib = _i_ge(_a), _i_le(_b)
    if _kind == "cum":
        _v = round(CUM[_ib], 1)
        _d = "%s ~ %s · 累计至该日 %s 亿元" % (DATES[_ia], DATES[_ib], "{:,.1f}".format(_v))
    else:
        _v = round(sum(x for x in FLOW[_ia:_ib + 1] if x), 1)
        _n = _ib - _ia + 1
        _d = "%s ~ %s · %d 个交易日 · %s%s 亿元" % (
            DATES[_ia], DATES[_ib], _n, "+" if _v > 0 else "", "{:,.1f}".format(_v))
    if "{}" in _t:
        _t = _t.replace("{}", str(int(round(_v / 100.0) * 100)))
    _rows.append('<li class="%s"><span class="k">%s</span><span class="v">%s</span></li>'
                 % ("u" if _v >= 0 else "d", _t, _d))
NOTES = ('<div class="notes"><div class="nh">标注说明（净申赎口径，金额为区间内累计净买入）</div><ul>'
         + "".join(_rows) + "</ul></div>")
P = {"XA": XA, "XB": XB, "YT": YT, "YB": YB, "LV0": LV0, "LV1": LV1,
     "RV0": RV0, "RV1": RV1, "ILO": ILO, "IHI": IHI, "IY0": IY0, "IY1": IY1,
     "BASE": round(BASE, 3), "N": N}

TPL = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>8类宽基ETF净流入（亿元，国家队为主要推动力量）</title>
<style>
body{margin:0;background:#fff;font-family:"Microsoft YaHei","PingFang SC",sans-serif}
.wrap{padding:12px}
svg{display:block;cursor:grab}
svg.drag{cursor:grabbing}
.gl{stroke:#D9D9D9;stroke-width:1}
.fr{stroke:#7F7F7F;stroke-width:1}
.ax{font-size:11px;fill:#262626}
.tt{font-size:15px;font-weight:bold;fill:#262626}
.bar{stroke-width:1.1}
.cum{fill:none;stroke:#4472C4;stroke-width:1.6}
.hold{fill:none;stroke:#7030A0;stroke-width:1.25;stroke-opacity:.9}
.lgx{font-size:12px;fill:#404040}
.idx{fill:none;stroke:#00B0F0;stroke-width:1.8}
.dash{fill:none;stroke:#FF0000;stroke-width:1.6;stroke-dasharray:5 4}
.lg{font-size:13px;fill:#fff;font-weight:bold}
.arw{fill:none;stroke:#00B0F0;stroke-width:1.4}
.arwh{fill:#00B0F0;stroke:none}
.ld{stroke:#A6A6A6;stroke-width:.7}
.dot{fill:#4472C4}
.lb{font-size:11px;fill:#262626;paint-order:stroke;stroke:#fff;stroke-width:3px;stroke-linejoin:round}
.cn{font-size:13px;fill:#d43d2a;font-weight:bold;paint-order:stroke;stroke:#fff;stroke-width:3.5px;stroke-linejoin:round}
.gr{font-size:13px;fill:#1f9d7b;font-weight:bold;paint-order:stroke;stroke:#fff;stroke-width:3.5px;stroke-linejoin:round}
.hint{font-size:11px;fill:#8C8C8C}
.hv{font-size:13.5px;fill:#7030A0;font-weight:bold;paint-order:stroke;stroke:#fff;stroke-width:4px;stroke-linejoin:round}
.tb{padding:6px 12px 6px;display:flex;gap:6px;align-items:center}
.tb button,.tb .lnk{font-size:12px;font-family:inherit;line-height:18px;padding:4px 12px;
 border:1px solid #D0D0D0;background:#fff;color:#333;border-radius:6px;cursor:pointer;
 display:inline-flex;align-items:center;text-decoration:none;box-sizing:border-box;height:28px}
.tb button:hover,.tb .lnk:hover{border-color:#4472C4;color:#4472C4}
.tb button.on{background:#4472C4;border-color:#4472C4;color:#fff}
.tb .lnk{margin-left:auto}
.notes{max-width:886px;margin:6px 12px 18px;font-size:12.5px;color:#404040;line-height:1.9}
.nh{font-weight:bold;color:#262626;margin-bottom:1px}
.notes ul{margin:0;padding-left:18px}
.notes .k{color:#262626}
.notes li.u .k{color:#d43d2a}
.notes li.d .k{color:#1f9d7b}
.notes .v{color:#7F7F7F;margin-left:8px}
.guide{stroke:#595959;stroke-width:1;stroke-dasharray:3 3;pointer-events:none}
.hdot{fill:#4472C4;stroke:#fff;stroke-width:1.2;pointer-events:none}
.hdot2{fill:#00B0F0;stroke:#fff;stroke-width:1.2;pointer-events:none}
.hdot3{fill:#7030A0;stroke:#fff;stroke-width:1.1;pointer-events:none}
.htag{fill:rgba(255,255,255,.94);stroke:#BFBFBF;stroke-width:.8;pointer-events:none}
.htxt{font-size:11px;fill:#262626;pointer-events:none}
#tip{position:fixed;display:none;background:rgba(38,38,38,.92);color:#fff;font-size:12px;
 padding:6px 9px;border-radius:4px;pointer-events:none;white-space:nowrap;line-height:1.5}
</style></head><body>
<div class="wrap">
<div class="tb"><button id="b250" class="on">近250天</button><button id="ball">__BTNALL__</button><a class="lnk" href="__BACK__" target="_top">← 返回数据页</a></div>
<svg id="cv" viewBox="0 0 __W__ __H__" width="__W__" height="__H__">
<text class="tt" x="443" y="24" text-anchor="middle">8类宽基ETF净流入（亿元，国家队为主要推动力量）</text>
<line class="fr" x1="__XA__" y1="__YT__" x2="__XB__" y2="__YT__"/>
<line class="fr" x1="__XA__" y1="__YB__" x2="__XB__" y2="__YB__"/>
<line class="fr" x1="__XA__" y1="__YT__" x2="__XA__" y2="__YB__"/>
<line class="fr" x1="__XB__" y1="__YT__" x2="__XB__" y2="__YB__"/>
__STATIC__
<g id="dyn">__STATIC_DYN__</g>
<g id="hov"></g>
<text class="hint" x="834" y="484" text-anchor="end">滚轮缩放 · 拖动平移 · 双击复位</text>
<rect id="hit" x="__XA__" y="__YT__" width="__PW__" height="__PH__" fill="transparent"/>
</svg>
__NOTES__
<div id="tip"></div>
</div>
<script>
var DATA=__DATA__, LBL=__LBL__, RED=__RED__, GRN=__GRN__, RECTS=__RECTS__, HM=__HM__;
var P=__P__;
var D=DATA.d, C=DATA.c, F=DATA.f, I=DATA.i, Hh=DATA.h, N=D.length;
var XA=P.XA, XB=P.XB, YT=P.YT, YB=P.YB, BASE=P.BASE;
var IX={}; for(var k=0;k<N;k++) IX[D[k]]=k;
var N250=250, i0=Math.max(0,N-N250), i1=N-1, hv=-1;
var PAD={gl:' stroke="#D9D9D9" stroke-width="1"',fr:' stroke="#7F7F7F" stroke-width="1"',
ax:' font-size="11" fill="#262626"',tt:' font-size="15" font-weight="bold" fill="#262626"',
bar:' stroke-width="1.1" fill="none"',cum:' fill="none" stroke="#4472C4" stroke-width="1.6"',
hold:' fill="none" stroke="#7030A0" stroke-width="1.25"',idx:' fill="none" stroke="#00B0F0" stroke-width="1.8"',
dash:' fill="none" stroke="#FF0000" stroke-width="1.6" stroke-dasharray="5 4"',
lgx:' font-size="12" fill="#404040"',lg:' font-size="13" fill="#FFFFFF" font-weight="bold"',
arw:' fill="none" stroke="#4472C4" stroke-width="1.4"',arwh:' fill="#4472C4"',
ld:' stroke="#A6A6A6" stroke-width=".7"',dot:' fill="#4472C4"',lb:' font-size="11" fill="#262626"',
hint:' font-size="11" fill="#8C8C8C"',cn:' font-size="13" fill="#d43d2a" font-weight="bold"',
gr:' font-size="13" fill="#1f9d7b" font-weight="bold"'};
function hard(s){return s.replace(/class="([a-z0-9]+)"/g,function(m,c){return PAD[c]?'class="'+c+'"'+PAD[c]:m;});}

function gx(i){return XA+(i-i0+0.5)*(XB-XA)/(i1-i0+1);}
function yL(v){return YT+(P.LV0-v)*(YB-YT)/(P.LV0-P.LV1);}
function yR(v){return YT+(P.RV1-v)*(YB-YT)/(P.RV1-P.RV0);}
function yI(v){return P.IY0-(v-P.ILO)*(P.IY0-P.IY1)/(P.IHI-P.ILO);}

function drawHover(){
  var o=[];
  if(hv>=0&&hv<N&&hv>=i0-0.5&&hv<=i1+0.5){
    var x=gx(hv), yc=yL(C[hv]);
    o.push('<line class="guide" x1="'+x.toFixed(1)+'" y1="'+YT+'" x2="'+x.toFixed(1)+'" y2="'+YB+'"/>');
    o.push('<circle class="hdot" cx="'+x.toFixed(1)+'" cy="'+yc.toFixed(1)+'" r="3"/>');
    if(I[hv]) o.push('<circle class="hdot2" cx="'+x.toFixed(1)+'" cy="'+yI(I[hv]).toFixed(1)+'" r="2.4"/>');
    if(Hh[hv]!=null) o.push('<circle class="hdot3" cx="'+x.toFixed(1)+'" cy="'+yL(Hh[hv]).toFixed(1)+'" r="3"/>');
    var lab=D[hv], w=lab.length*6.1+12, bx=Math.min(Math.max(x-w/2,XA+1),XB-w-1);
    o.push('<rect class="htag" x="'+bx.toFixed(1)+'" y="'+(YB-18)+'" width="'+w.toFixed(1)+'" height="15" rx="2"/>');
    o.push('<text class="htxt" x="'+(bx+w/2).toFixed(1)+'" y="'+(YB-7)+'" text-anchor="middle">'+lab+'</text>');
  }
  document.getElementById('hov').innerHTML=hard(o.join(''));
}

function render(){
  var span=i1-i0+1, W=XB-XA, o=[];
  function X(i){return gx(i);}
  var lo=Math.max(0,Math.floor(i0)), hi=Math.min(N-1,Math.ceil(i1));

  var ti=[], last='';
  for(var i=lo;i<=hi;i++){
    var d=D[i], yr=d.slice(0,4), mo=d.slice(5,7), key;
    if(span>900){ if(mo!=='01') continue; key=yr; }
    else { key=(mo==='01')?yr:d.slice(0,7); }
    if(key!==last){ ti.push(i); last=key; }
  }
  if(ti.length>9){
    var st=Math.ceil(ti.length/9), t2=[];
    for(var j=0;j<ti.length;j+=st) t2.push(ti[j]);
    ti=t2;
  }
  for(var j2=0;j2<ti.length;j2++){
    var ii=ti[j2], lab=(span>900)?D[ii]:D[ii].slice(0,7);
    o.push('<text class="ax" x="'+X(ii).toFixed(1)+'" y="466" text-anchor="middle">'+lab+'</text>');
  }

  var thr=span>1200?4:(span>300?1:0.1);
  var pr=[], pg=[];
  for(var i2=Math.max(1,lo);i2<=hi;i2++){
    var v=F[i2];
    if(v===null||v===undefined||Math.abs(v)<thr) continue;
    var yy=yR(Math.max(Math.min(v,P.RV1),P.RV0)).toFixed(1), xx=X(i2).toFixed(1);
    var seg='M'+xx+' '+BASE+'L'+xx+' '+yy;
    (v>=0?pr:pg).push(seg);
  }
  if(pg.length) o.push('<path class="bar" stroke="#1f9d7b" d="'+pg.join('')+'"/>');
  if(pr.length) o.push('<path class="bar" stroke="#d43d2a" d="'+pr.join('')+'"/>');

  var pi='', pc='', ph='', st1=true, st2=true, st3=true;
  for(var i3=lo;i3<=hi;i3++){
    if(I[i3]){ pi+=(st1?'M':'L')+X(i3).toFixed(1)+' '+yI(I[i3]).toFixed(1); st1=false; }
    if(Hh[i3]!=null){ ph+=(st3?'M':'L')+X(i3).toFixed(1)+' '+yL(Hh[i3]).toFixed(1); st3=false; }
    pc+=(st2?'M':'L')+X(i3).toFixed(1)+' '+yL(C[i3]).toFixed(1); st2=false;
  }
  o.push('<path class="idx" d="'+pi+'"/>');
  o.push('<path class="hold" d="'+ph+'"/>');
  o.push('<path class="cum" d="'+pc+'"/>');

  for(var r=0;r<RECTS.length;r++){
    var R=RECTS[r], a=IX[R.d0], b=IX[R.d1];
    if(a===undefined||b===undefined) continue;
    var x0=X(a), x1=X(b);
    if(x1<XA-40||x0>XB+40) continue;
    o.push('<rect class="dash" x="'+x0.toFixed(1)+'" y="'+R.y0+'" width="'+(x1-x0).toFixed(1)+'" height="'+(R.y1-R.y0)+'"/>');
  }

  for(var g=0;g<RED.length;g++){
    var A=RED[g], ia=IX[A.d];
    if(ia===undefined) continue;
    var xa=X(ia)+A.o;
    if(xa<XA+4||xa>XB-4) continue;
    o.push('<text class="cn" x="'+xa.toFixed(1)+'" y="'+A.y+'" text-anchor="'+A.a+'">'+A.t+'</text>');
  }
  for(var g2=0;g2<GRN.length;g2++){
    var B=GRN[g2], ib=IX[B.d];
    if(ib===undefined) continue;
    var xb=X(ib)+B.o;
    if(xb<XA+4||xb>XB-4) continue;
    o.push('<text class="gr" x="'+xb.toFixed(1)+'" y="'+B.y+'" text-anchor="'+B.a+'">'+B.t+'</text>');
  }

  for(var m=0;m<LBL.length;m++){
    var L=LBL[m], im=IX[L.d];
    if(im===undefined) continue;
    var ax=X(im)+L.o, ay=yL(C[im])+L.dy;
    if(ax<XA-60||ax>XB+60) continue;
    o.push('<line class="ld" x1="'+ax.toFixed(1)+'" y1="'+(ay-4).toFixed(1)+'" x2="'+X(im).toFixed(1)+'" y2="'+yL(C[im]).toFixed(1)+'"/>');
    o.push('<circle class="dot" cx="'+X(im).toFixed(1)+'" cy="'+yL(C[im]).toFixed(1)+'" r="1.8"/>');
    o.push('<text class="lb" x="'+ax.toFixed(1)+'" y="'+ay.toFixed(1)+'" text-anchor="'+L.a+'">'+D[im]+', '+Math.round(C[im])+'</text>');
  }

  for(var q=0;q<HM.length;q++){
    var U=HM[q], iu=IX[U.d];
    if(iu===undefined||Hh[iu]===null) continue;
    var hx=X(iu), hy=yL(Hh[iu]);
    o.push('<circle class="hdot3" cx="'+hx.toFixed(1)+'" cy="'+hy.toFixed(1)+'" r="3.4"/>');
    o.push('<text class="hv" x="'+(hx+U.o).toFixed(1)+'" y="'+(hy+U.dy).toFixed(1)+'" text-anchor="'+U.a+'">'+U.t+'</text>');
  }

  o.push('<rect x="85" y="120" width="107" height="26" fill="#00B0F0"/>');
  o.push('<text class="lg" x="138.5" y="137" text-anchor="middle">上证指数</text>');
  var it=Math.round(i0+((117-XA)/W)*span-0.5);
  if(it>=0&&it<N&&I[it]){
    var ty=yI(I[it]);
    o.push('<path class="arw" d="M117 '+ty.toFixed(1)+' C 120 '+(ty-40).toFixed(1)+', 128 '+(ty-90).toFixed(1)+', 139 156"/>');
    o.push('<path class="arwh" d="M139 152 l-6 10 l10 -3 z"/>');
  }
  document.getElementById('dyn').innerHTML=hard(o.join(''));
  drawHover();
  syncBtns();
}

function clamp(){
  var sp=i1-i0+1;
  if(sp>N) sp=N;
  if(sp<15) sp=15;
  if(i0<0) i0=0;
  if(i0+sp>N) i0=N-sp;
  i1=i0+sp-1;
}

var svg=document.getElementById('cv'), tip=document.getElementById('tip');
var drag=null;

function syncBtns(){
  var sp=i1-i0+1;
  document.getElementById('b250').className=(sp<=320)?'on':'';
  document.getElementById('ball').className=(sp>320)?'on':'';
}
function setWin(a,b){
  i0=Math.max(0,a); i1=Math.min(N-1,b); clamp(); render(); syncBtns();
}
document.getElementById('b250').onclick=function(){ setWin(N-N250, N-1); };
document.getElementById('ball').onclick=function(){ setWin(0, N-1); };

svg.addEventListener('wheel',function(e){
  e.preventDefault();
  var r=svg.getBoundingClientRect(), px=(e.clientX-r.left)*__W__/r.width;
  var f=(px-XA)/(XB-XA); if(f<0)f=0; if(f>1)f=1;
  var span=i1-i0+1, c=i0+f*span;
  var ns=span*(e.deltaY>0?1.2:1/1.2);
  if(ns>N) ns=N; if(ns<15) ns=15;
  i0=c-f*ns; i1=i0+ns-1;
  clamp(); render();
},{passive:false});

svg.addEventListener('mousedown',function(e){
  drag={x:e.clientX, i0:i0, i1:i1};
  svg.classList.add('drag'); tip.style.display='none';
  if(hv>=0){ hv=-1; drawHover(); }
});
window.addEventListener('mouseup',function(){ drag=null; svg.classList.remove('drag'); });
window.addEventListener('mousemove',function(e){
  if(!drag) return;
  var r=svg.getBoundingClientRect(), W2=(XB-XA), span=drag.i1-drag.i0+1;
  var dpx=(e.clientX-drag.x)*__W__/r.width;
  i0=drag.i0-dpx*span/W2; i1=drag.i1-dpx*span/W2;
  clamp(); render();
});
svg.addEventListener('dblclick',function(){ setWin(N-N250, N-1); });

svg.addEventListener('mousemove',function(e){
  if(drag) return;
  var r=svg.getBoundingClientRect(), x=(e.clientX-r.left)*__W__/r.width;
  var y=(e.clientY-r.top)*__H__/r.height;
  if(x<XA||x>XB||y<YT-2||y>YB+2) { tip.style.display='none'; if(hv>=0){hv=-1; drawHover();} return; }
  var span=i1-i0+1;
  var i=Math.round(i0+(x-XA)/(XB-XA)*span-0.5);
  if(i<0)i=0; if(i>=N)i=N-1;
  if(i!==hv){ hv=i; drawHover(); }
  tip.style.display='block';
  tip.style.left=(e.clientX+14)+'px'; tip.style.top=(e.clientY+14)+'px';
  tip.innerHTML=D[i]+'<br>当日净买入: '+(F[i]==null?'-':F[i])+' 亿元'+
   '<br>累计净买入: '+C[i]+' 亿元'+
   '<br>持仓金额: '+(Hh[i]==null?'-':Hh[i])+' 亿元'+
   '<br>上证指数: '+(I[i]==null?'-':I[i]);
});
svg.addEventListener('mouseleave',function(){tip.style.display='none'; if(hv>=0){hv=-1; drawHover();}});

render();
</script></body></html>"""

sg, sl, sr = [], [], []
for v in range(LV1, LV0 + 1, LSTEP):
    y = yL(v)
    sg.append('<line class="gl" x1="%g" y1="%g" x2="%g" y2="%g"/>' % (XA, y, XB, y))
    sl.append('<text class="ax" x="%g" y="%g" text-anchor="end">%d</text>' % (XA - 4, y + 3, v))
for v in range(RV0, RV1 + 1, 500):
    sr.append('<text class="ax" x="%g" y="%g">%d</text>' % (XB + 6, yR(v) + 3, v))
STATIC = "".join(sg + sl + sr)
STATIC += ('<line x1="52" y1="64" x2="74" y2="64" stroke="#4472C4" stroke-width="1.8"/>'
           '<text class="lgx" x="80" y="68">累计净买入</text>'
           '<line x1="52" y1="86" x2="74" y2="86" stroke="#7030A0" stroke-width="1.5"/>'
           '<text class="lgx" x="80" y="90">持仓金额</text>')

# ---------- 初始视图（默认最近 250 个交易日）的静态 SVG ----------
I0D = max(0, N - 250)
I1D = N - 1
SP0 = I1D - I0D + 1
DXW = (XB - XA) / SP0


def xw(i):
    return XA + (i - I0D + 0.5) * DXW


_ti, _last = [], ""
for i in range(I0D, I1D + 1):
    _d = DATES[i]
    _key = _d[:4] if _d[5:7] == "01" else _d[:7]
    if _key != _last:
        _ti.append(i)
        _last = _key
if len(_ti) > 9:
    _ti = _ti[::int(-(-len(_ti) // 9))]
d0 = []
for i in _ti:
    d0.append('<text class="ax" x="%.1f" y="466" text-anchor="middle">%s</text>'
              % (xw(i), DATES[i][:7]))
pr, pg = [], []
for i in range(I0D, I1D + 1):
    v = FLOW[i]
    if v is None or abs(v) < 0.1:
        continue
    x = xw(i)
    y = yR(max(min(v, RV1), RV0))
    (pr if v >= 0 else pg).append("M%.1f %.1fL%.1f %.1f" % (x, BASE, x, y))
if pg:
    d0.append('<path class="bar" stroke="#1f9d7b" d="%s"/>' % "".join(pg))
if pr:
    d0.append('<path class="bar" stroke="#d43d2a" d="%s"/>' % "".join(pr))
pi = "M" + " L".join("%.1f %.1f" % (xw(i), yI(IDX[i])) for i in range(I0D, I1D + 1) if IDX[i])
pc = "M" + " L".join("%.1f %.1f" % (xw(i), yL(CUM[i])) for i in range(I0D, I1D + 1))
ph = "M" + " L".join("%.1f %.1f" % (xw(i), yL(HOLD[i])) for i in range(I0D, I1D + 1)
                     if HOLD[i] is not None)
d0.append('<path class="idx" d="%s"/>' % pi)
d0.append('<path class="hold" d="%s"/>' % ph)
d0.append('<path class="cum" d="%s"/>' % pc)
for R in RECTS:
    a, b = IX.get(R["d0"]), IX.get(R["d1"])
    if a is None or b is None or b < I0D or a > I1D:
        continue
    x0, x1 = max(XA, xw(max(a, I0D))), min(XB, xw(min(b, I1D)))
    d0.append('<rect class="dash" x="%.1f" y="%d" width="%.1f" height="%d"/>'
              % (x0, R["y0"], x1 - x0, R["y1"] - R["y0"]))
for A in RED:
    d0.append('<text class="cn" x="%.1f" y="%d" text-anchor="%s">%s</text>'
              % (xat(A["d"]) + A["o"], A["y"], A["a"], A["t"]))
for B in GRN:
    d0.append('<text class="gr" x="%.1f" y="%d" text-anchor="%s">%s</text>'
              % (xat(B["d"]) + B["o"], B["y"], B["a"], B["t"]))
for L in LBL:
    i = IX.get(L["d"])
    if i is None or i < I0D or i > I1D:
        continue
    axx = xw(i)
    ay = yL(CUM[i]) + L["dy"]
    tx = axx + L["o"]
    d0.append('<line class="ld" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>'
              % (tx, ay - 4, axx, yL(CUM[i])))
    d0.append('<circle class="dot" cx="%.1f" cy="%.1f" r="1.8"/>' % (axx, yL(CUM[i])))
    d0.append('<text class="lb" x="%.1f" y="%.1f" text-anchor="%s">%s, %d</text>'
              % (tx, ay, L["a"], L["d"], round(CUM[i])))
_it = min(N - 1, int(I0D + (117 - XA) / DXW))
for _h in HM:
    _i = IX.get(_h["d"])
    if _i is None or _i < I0D or _i > I1D or HOLD[_i] is None:
        continue
    _x, _y = xw(_i), yL(HOLD[_i])
    d0.append('<circle class="hdot3" cx="%.1f" cy="%.1f" r="3.4"/>' % (_x, _y))
    d0.append('<text class="hv" x="%.1f" y="%.1f" text-anchor="%s">%s</text>'
              % (_x + _h["o"], _y + _h["dy"], _h["a"], fmtv(HOLD[_i])))
d0.append('<rect x="85" y="120" width="107" height="26" fill="#00B0F0"/>')
d0.append('<text class="lg" x="138.5" y="137" text-anchor="middle">上证指数</text>')
if IDX[_it]:
    _tail = yI(IDX[_it])
    d0.append('<path class="arw" d="M117 %.1f C 120 %.1f, 128 %.1f, 139 156"/>'
              % (_tail, _tail - 40, _tail - 90))
    d0.append('<path class="arwh" d="M139 152 l-6 10 l10 -3 z"/>')
STATIC_DYN = "".join(d0)

# ---------- 样式兜底：把 CSS class 的关键表现属性写成元素属性 ----------
_PAD = {"gl": ' stroke="#D9D9D9" stroke-width="1"', "fr": ' stroke="#7F7F7F" stroke-width="1"',
        "ax": ' font-size="11" fill="#262626"', "tt": ' font-size="15" font-weight="bold" fill="#262626"',
        "bar": ' stroke-width="1.1" fill="none"',
        "cum": ' fill="none" stroke="#4472C4" stroke-width="1.6"',
        "hold": ' fill="none" stroke="#7030A0" stroke-width="1.25"',
        "idx": ' fill="none" stroke="#00B0F0" stroke-width="1.8"',
        "dash": ' fill="none" stroke="#FF0000" stroke-width="1.6" stroke-dasharray="5 4"',
        "lgx": ' font-size="12" fill="#404040"',
        "lg": ' font-size="13" fill="#FFFFFF" font-weight="bold"',
        "arw": ' fill="none" stroke="#00B0F0" stroke-width="1.4"', "arwh": ' fill="#00B0F0"',
        "ld": ' stroke="#A6A6A6" stroke-width=".7"', "dot": ' fill="#4472C4"',
        "lb": ' font-size="11" fill="#262626"',
        "hint": ' font-size="11" fill="#8C8C8C"',
        "cn": ' font-size="13" fill="#d43d2a" font-weight="bold"',
        "gr": ' font-size="13" fill="#1f9d7b" font-weight="bold"',
        "hv": ' font-size="13.5" fill="#7030A0" font-weight="bold"'}


def harden(s):
    return re.sub(r'class="([a-z0-9]+)"',
                  lambda m: 'class="%s"%s' % (m.group(1), _PAD.get(m.group(1), "")), s)


STATIC, STATIC_DYN = harden(STATIC), harden(STATIC_DYN)

HM_OUT = []
for _h in HM:
    _i = IX.get(_h["d"])
    _v = HOLD[_i] if (_i is not None and HOLD[_i] is not None) else None
    HM_OUT.append({"d": _h["d"], "o": _h["o"], "dy": _h["dy"], "a": _h["a"],
                   "t": fmtv(_v) if _v is not None else ""})

html = (TPL.replace("__W__", str(W)).replace("__H__", str(H_))
        .replace("__XA__", str(XA)).replace("__XB__", str(XB))
        .replace("__YT__", str(YT)).replace("__YB__", str(YB))
        .replace("__PW__", str(XB - XA)).replace("__PH__", str(YB - YT))
        .replace("__STATIC__", STATIC)
        .replace("__NOTES__", NOTES)
        .replace("__STATIC_DYN__", STATIC_DYN)
        .replace("__DATA__", json.dumps({"d": DATES, "c": CUM, "f": FLOW, "i": IDX, "h": HOLD},
                                        separators=(",", ":")))
        .replace("__LBL__", json.dumps(LBL, ensure_ascii=False))
        .replace("__RED__", json.dumps(RED, ensure_ascii=False))
        .replace("__GRN__", json.dumps(GRN, ensure_ascii=False))
        .replace("__RECTS__", json.dumps(RECTS, ensure_ascii=False))
        .replace("__HM__", json.dumps(HM_OUT, ensure_ascii=False))
        .replace("__P__", json.dumps(P).replace('"', ''))
        .replace("__BTNALL__", cfg["btn"])
        .replace("__BACK__", cfg["back"]))
if SRC != "broad":
    html = html.replace("8类宽基ETF净流入", cfg["title"])
OUT = os.path.join(D, cfg["out"])
io.open(OUT, "w", encoding="utf-8").write(html)
print("走势图 ->", OUT, len(html), "N =", N, flush=True)
