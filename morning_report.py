# -*- coding: utf-8 -*-
"""
米国株モーニングレポート（きっしー版）
----------------------------------------
毎朝これを実行すると、監視銘柄を決めたルールでチェックし、
1枚のHTMLレポート（reports/morning_YYYY-MM-DD.html）を作ってブラウザで開きます。

  python morning_report.py          … 本番（Yahoo Financeのデータを取得）
  python morning_report.py --demo   … 架空データで表示だけ確認（ネット不要）

※ 教育目的の機械集計です。売買をすすめるものではありません。
"""
import sys, os, json, math, base64, io, datetime as dt, webbrowser, argparse, html, warnings
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

warnings.filterwarnings("ignore")

# =====================================================================
# 1. 設定（ここを書きかえれば自分用にカスタマイズできます）
# =====================================================================
STOCKS = [  # 個別株（標準リスト。自分のリストは Secrets の WATCHLIST に入れると、ほかの人には見えません）
    "NVDA", "AMD", "AVGO", "TSM", "MU", "QCOM", "INTC", "ORCL",
    "MSFT", "AAPL", "AMZN", "GOOGL", "META", "TSLA",
    "V", "MA", "JPM", "LLY", "UNH", "COST", "WMT", "PG", "KO", "XOM",
]
ETFS = [  # ETF
    "SPY", "QQQ", "IWM", "DIA", "SMH", "VTI", "VYM", "XLP", "XLE", "XLK",
    "XLF", "XLV", "XLU", "XLI", "GLD", "TLT", "JEPI", "SOXX", "ARKK",
    "EEM", "EWJ", "IBIT", "URA",
]
MARKET_INDICATORS = {  # 市場の温度計
    "^IXIC": "ナスダック総合", "^GSPC": "S&P500",
    "^VIX": "VIX（恐怖指数）", "^TNX": "米10年債利回り", "DX-Y.NYB": "ドル指数",
    "JPY=X": "ドル円", "CL=F": "原油（WTI）", "GC=F": "金", "BTC-USD": "ビットコイン",
}
HEADLINE_ETFS = ["SPY", "QQQ", "IWM", "SMH"]

# GitHubの「Secrets」に WATCHLIST（例: NVDA,AMD,TSLA）を入れると、上の個別株リストの代わりに使われます
if os.environ.get("WATCHLIST", "").strip():
    STOCKS = [t.strip().upper() for t in os.environ["WATCHLIST"].replace("、", ",").split(",") if t.strip()]

# GitHubの「Secrets」に HOLDINGS（例: MP,TSM,VRT）を入れると「保有銘柄チェック」欄に表示されます
HOLDINGS = [t.strip().upper() for t in os.environ.get("HOLDINGS", "").replace("、", ",").split(",") if t.strip()]
for _h in HOLDINGS:
    if _h not in STOCKS:
        STOCKS.append(_h)

# マクロ予定（自分で追加OK：「YYYY-MM-DD 内容」）
MACRO_EVENTS = [
    "2026-12-09 FOMC政策金利発表（日本時間 12/10 早朝）",
    # 雇用統計・CPI（米国の発表日。発表は日本時間 22:30、3/14〜の夏時間は 21:30）
    "2027-01-08 雇用統計（日本時間 22:30）",
    "2027-01-13 CPI（消費者物価指数・日本時間 22:30）",
    "2027-02-05 雇用統計（日本時間 22:30）",
    "2027-02-11 CPI（消費者物価指数・日本時間 22:30）",
    "2027-03-05 雇用統計（日本時間 22:30）",
    "2027-03-10 CPI（消費者物価指数・日本時間 22:30）",
    "2027-04-02 雇用統計（日本時間 21:30）",
    "2027-04-13 CPI（消費者物価指数・日本時間 21:30）",
    "2027-01-27 FOMC政策金利発表",
    "2027-03-17 FOMC政策金利発表",
    "2027-04-28 FOMC政策金利発表",
    "2027-06-09 FOMC政策金利発表",
    "2027-07-28 FOMC政策金利発表",
    "2027-09-15 FOMC政策金利発表",
    "2027-10-27 FOMC（戦略討議のみ・政策決定なし）",
    "2027-11-17 FOMC政策金利発表",
]

TOP_N = 10          # Top何銘柄を並べるか
DETAIL_N = 5        # チャートつき詳細を何銘柄出すか
EARNINGS_WARN_DAYS = 7

# 今日の信号の基準（短期リストと同じ考え方。前日の終値ベース）
SIG_NQ_RED = -0.015     # ナスダックがこれ以下なら 🔴
SIG_NQ_GREEN = -0.01    # ナスダックがこれより上なら 🟢 の条件を満たす
SIG_VIX_GREEN = 20      # VIXがこれ未満なら 🟢 の条件を満たす
SIG_VIX_RED = 25        # VIXがこれ以上なら 🔴

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE_DIR, "reports")
HIST_FILE = os.path.join(BASE_DIR, "options_history.json")

# =====================================================================
# 2. スコアのルール（全公開）
# =====================================================================
SCORE_RULES = [
    ("uptrend",      +2, "上昇トレンド", "終値が200日線より上、かつ50日線が200日線より上"),
    ("pullback",     +3, "押し目候補", "上昇トレンド中に20日線か50日線まで下がってきた（RSI 35〜55）"),
    ("tl_break",     +3, "トレンドライン上抜け", "高値を結んだ下向きの線を、終値で上に抜けた"),
    ("breakout",     +2, "直近3ヶ月の高値ブレイク", "終値が過去3ヶ月の最高値を上回った"),
    ("reversal",     +2, "反転パターン", "ダブルボトムのネックラインを終値で上抜けた"),
    ("macd_gc",      +2, "MACDゴールデンクロス", "直近3日以内にMACDがシグナルを上抜けた"),
    ("ma200_touch",  +1, "200日線タッチ監視", "200日線の近く（±1.5%）まで来ている"),
    ("rsi_ok",       +1, "RSIが過熱でも売られ過ぎでもない", "RSI 40〜70"),
    ("opt_call",     +2, "オプション出来高がコール寄り", "コール出来高がプットの1.5倍以上"),
    ("cmf_in",       +1, "資金の流入", "CMF（20日）が+0.05以上＝出来高を伴って買われている"),
    ("eps_up",       +1, "予想PERが実績PERより低い（増益予想）", "来期の利益が増える見込み"),
    ("opt_put",      -2, "オプション出来高がプット寄り", "プット出来高がコールの1.5倍以上"),
    ("cmf_out",      -1, "資金の流出", "CMF（20日）が-0.05以下"),
    ("overheat",     -2, "RSI過熱", "RSIが75以上"),
    ("earnings",     -1, f"決算が{EARNINGS_WARN_DAYS}日以内", "決算をまたぐと大きく動くことがある"),
]
RULE_MAP = {k: (p, label) for k, p, label, _ in SCORE_RULES}


# =====================================================================
# 3. データ取得
# =====================================================================
def fetch_prices(tickers):
    import yfinance as yf
    print(f"[1/4] 株価を取得中…（{len(tickers)}銘柄）")
    raw = yf.download(tickers, period="2y", interval="1d", group_by="ticker",
                      auto_adjust=True, progress=False, threads=True)
    out = {}
    for t in tickers:
        try:
            df = raw[t].dropna(how="all")
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if len(df) > 60:
                out[t] = df
        except Exception:
            pass
    return out


def _fetch_one_extra(t, is_stock):
    import yfinance as yf
    info = {"pe": None, "fpe": None, "earn": None, "iv": None, "cv": 0, "pv": 0,
            "oi": 0, "news": [], "name": t}
    tk = yf.Ticker(t)
    try:
        inf = tk.info or {}
        info["pe"] = inf.get("trailingPE")
        info["fpe"] = inf.get("forwardPE")
        info["name"] = inf.get("shortName") or t
    except Exception:
        pass
    if is_stock:
        try:
            cal = tk.calendar
            ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
            if ed:
                d = ed[0] if isinstance(ed, (list, tuple)) else ed
                info["earn"] = pd.Timestamp(d).date()
        except Exception:
            pass
    try:  # オプション（近い満期3本を合計）
        exps = list(tk.options or [])
        today = dt.date.today()
        exps = [e for e in exps if (dt.date.fromisoformat(e) - today).days >= 0][:3]
        ivs = []
        for i, e in enumerate(exps):
            ch = tk.option_chain(e)
            c, p = ch.calls, ch.puts
            info["cv"] += float(np.nansum(c["volume"]))
            info["pv"] += float(np.nansum(p["volume"]))
            info["oi"] += float(np.nansum(c["openInterest"])) + float(np.nansum(p["openInterest"]))
            if (dt.date.fromisoformat(e) - today).days >= 7 and not ivs:
                fi = tk.fast_info
                spot = float(getattr(fi, "last_price", None) or fi["lastPrice"])
                for side in (c, p):
                    s = side.iloc[(side["strike"] - spot).abs().argsort()[:2]]
                    ivs += [v for v in s["impliedVolatility"] if v and v > 0.01]
        if ivs:
            info["iv"] = float(np.mean(ivs))
    except Exception:
        pass
    try:
        for n in (tk.news or [])[:3]:
            c = n.get("content", n)
            title = c.get("title")
            url = (c.get("canonicalUrl") or {}).get("url") if isinstance(c.get("canonicalUrl"), dict) else n.get("link")
            pub = (c.get("provider") or {}).get("displayName") if isinstance(c.get("provider"), dict) else n.get("publisher")
            if title:
                info["news"].append({"title": title, "url": url or "", "pub": pub or ""})
    except Exception:
        pass
    return t, info


def fetch_extras(stocks, etfs):
    print("[2/4] 決算日・PER・オプション・ニュースを取得中…（少し時間がかかります）")
    jobs = [(t, True) for t in stocks] + [(t, False) for t in etfs]
    out = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for t, info in ex.map(lambda a: _fetch_one_extra(*a), jobs):
            out[t] = info
    return out


# ---- デモ用の架空データ ----------------------------------------------
def demo_data():
    rng = np.random.default_rng(7)
    stocks = [f"DEMO{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"][:24]
    etfs = ["ETF1", "ETF2", "ETF3", "ETF4", "ETF5", "ETF6"]
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=500)
    prices = {}
    for i, t in enumerate(stocks + etfs + list(MARKET_INDICATORS)):
        drift = rng.normal(0.0006, 0.0008)
        vol = rng.uniform(0.01, 0.03)
        r = rng.normal(drift, vol, len(idx))
        # いくつかに「下落→反発」の形を入れる
        if i % 4 == 0:
            r[-60:-15] -= 0.004
            r[-15:] += 0.006
        close = 100 * np.exp(np.cumsum(r)) * rng.uniform(0.5, 5)
        high = close * (1 + np.abs(rng.normal(0, vol / 2, len(idx))))
        low = close * (1 - np.abs(rng.normal(0, vol / 2, len(idx))))
        opn = np.r_[close[0], close[:-1]]
        volm = rng.integers(1_000_000, 9_000_000, len(idx)).astype(float)
        prices[t] = pd.DataFrame({"Open": opn, "High": high, "Low": low, "Close": close, "Volume": volm}, index=idx)
    prices["DEMOX"] = prices["DEMOX"].iloc[-115:]
    extras = {}
    today = dt.date.today()
    for t in stocks + etfs:
        cv, pv = float(rng.integers(1000, 50000)), float(rng.integers(1000, 50000))
        extras[t] = {"pe": float(rng.uniform(15, 60)), "fpe": float(rng.uniform(12, 55)),
                     "earn": today + dt.timedelta(days=int(rng.integers(1, 40))) if t in stocks else None,
                     "iv": float(rng.uniform(0.2, 1.1)), "cv": cv, "pv": pv, "oi": float(rng.integers(1e4, 1e6)),
                     "news": [], "name": f"{t}（架空）"}
    return stocks, etfs, prices, extras


# =====================================================================
# 4. 指標とシグナル
# =====================================================================
def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def pivots(arr, w=5, mode="high"):
    idx = []
    for i in range(w, len(arr) - w):
        win = arr[i - w:i + w + 1]
        if (mode == "high" and arr[i] == win.max()) or (mode == "low" and arr[i] == win.min()):
            idx.append(i)
    return idx


def find_trendline(df, look=130):
    """高値を結んだ下降トレンドライン。返り値: (i1, i2, 傾き, 切片, 全長の線) or None"""
    d = df.iloc[-look:]
    h, c = d["High"].values, d["Close"].values
    ph = [i for i in pivots(h, 5, "high") if i < len(d) - 3]
    if len(ph) < 2:
        return None
    i1 = max(ph, key=lambda i: h[i])
    best = None
    for i2 in [i for i in ph if i > i1 + 10 and h[i] < h[i1]]:
        slope = (h[i2] - h[i1]) / (i2 - i1)
        line = h[i1] + slope * (np.arange(len(d)) - i1)
        if np.all(c[i1:i2 + 1] <= line[i1:i2 + 1] * 1.005):
            best = (i1, i2, slope, line)
    if not best:
        return None
    i1, i2, slope, line = best
    return {"i1": i1, "i2": i2, "line": pd.Series(line, index=d.index),
            "h1": h[i1], "h2": h[i2]}


def double_bottom(df, look=90):
    d = df.iloc[-look:]
    lo, hi, c = d["Low"].values, d["High"].values, d["Close"].values
    pl = [i for i in pivots(lo, 5, "low") if i < len(d) - 3]
    if len(pl) < 2:
        return None
    a, b = pl[-2], pl[-1]
    if b - a < 10 or abs(lo[b] - lo[a]) / lo[a] > 0.03:
        return None
    neck = hi[a:b + 1].max()
    if c[-1] > neck >= c[-2]:
        return {"neck": neck}
    return None


def analyze(t, df, ex, is_etf):
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]
    ma = {n: c.rolling(n).mean() for n in (5, 20, 50, 60, 200)}
    r = rsi(c)
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    sig = macd.ewm(span=9, adjust=False).mean()
    hv20 = np.log(c).diff().rolling(20).std() * math.sqrt(252)
    mfm = ((c - l) - (h - c)) / (h - l).replace(0, np.nan)
    cmf = (mfm * v).rolling(20).sum() / v.rolling(20).sum()

    last = float(c.iloc[-1]); prev = float(c.iloc[-2])
    m200, m50, m20 = float(ma[200].iloc[-1]), float(ma[50].iloc[-1]), float(ma[20].iloc[-1])
    has200 = not np.isnan(m200)
    rsi_v = float(r.iloc[-1])
    hi52 = float(h.iloc[-252:].max())
    hi3m_prev = float(h.iloc[-64:-1].max()); lo3m = float(l.iloc[-63:].min()); hi3m = float(h.iloc[-63:].max())
    lo3m_prev = float(l.iloc[-64:-1].min())
    vol_ratio = float(v.iloc[-1] / v.iloc[-21:-1].mean())

    f = {}
    f["uptrend"] = last > m200 and m50 > m200
    f["pullback"] = f["uptrend"] and (float(l.iloc[-1]) <= m20 * 1.01 or float(l.iloc[-1]) <= m50 * 1.01) \
        and last >= m50 * 0.98 and 35 <= rsi_v <= 55
    tl = find_trendline(df)
    f["tl_break"] = bool(tl) and last > tl["line"].iloc[-1] and prev <= tl["line"].iloc[-2]
    f["breakout"] = last > hi3m_prev
    db = double_bottom(df)
    f["reversal"] = db is not None
    gc_day = None
    for k in range(0, 3):
        i = -1 - k
        if macd.iloc[i] > sig.iloc[i] and macd.iloc[i - 1] <= sig.iloc[i - 1]:
            gc_day = k
            break
    f["macd_gc"] = gc_day is not None
    f["ma200_touch"] = has200 and (abs(float(l.iloc[-1]) - m200) / m200 <= 0.015 or abs(last - m200) / m200 <= 0.015)
    f["rsi_ok"] = 40 <= rsi_v <= 70
    f["overheat"] = rsi_v >= 75
    cv, pv = ex.get("cv", 0) or 0, ex.get("pv", 0) or 0
    f["opt_call"] = cv + pv > 500 and cv >= 1.5 * max(pv, 1)
    f["opt_put"] = cv + pv > 500 and pv >= 1.5 * max(cv, 1)
    cmf_v = float(cmf.iloc[-1]) if not np.isnan(cmf.iloc[-1]) else 0.0
    f["cmf_in"] = cmf_v >= 0.05
    f["cmf_out"] = cmf_v <= -0.05
    pe, fpe = ex.get("pe"), ex.get("fpe")
    f["eps_up"] = bool(pe and fpe and 0 < fpe < pe)
    earn = ex.get("earn")
    days_to_earn = (earn - dt.date.today()).days if earn else None
    f["earnings"] = days_to_earn is not None and 0 <= days_to_earn <= EARNINGS_WARN_DAYS

    score = sum(RULE_MAP[k][0] for k, on in f.items() if on and k in RULE_MAP)
    iv = ex.get("iv")
    hv = float(hv20.iloc[-1])
    return {
        "t": t, "name": ex.get("name", t), "etf": is_etf, "close": last,
        "chg1": last / prev - 1, "chg5": last / float(c.iloc[-6]) - 1, "chg21": last / float(c.iloc[-22]) - 1,
        "flags": f, "score": score, "rsi": rsi_v, "gap52": last / hi52 - 1, "gap200": (last / m200 - 1) if has200 else None,
        "has200": has200, "days": len(df), "lo3m_prev": lo3m_prev,
        "cross200_dn": has200 and prev > float(ma[200].iloc[-2]) and last < m200,
        "hi3m": hi3m, "lo3m": lo3m, "pe": pe, "fpe": fpe, "earn": earn, "dte": days_to_earn,
        "iv": iv, "hv": hv, "ivhv": (iv / hv) if iv and hv else None,
        "cv": cv, "pv": pv, "optvol": cv + pv, "vol_ratio": vol_ratio, "cmf": cmf_v,
        "macd_pos": ("ゼロ以上（加速型）" if macd.iloc[-1] > 0 else "ゼロ以下（反転型）"),
        "gc_day": gc_day, "tl": tl, "db": db, "news": ex.get("news", []),
        "_series": {"c": c, "ma": ma, "macd": macd, "sig": sig},
    }


# =====================================================================
# 5. チャート
# =====================================================================
def setup_font():
    want = ["Hiragino Sans", "Hiragino Kaku Gothic ProN", "Yu Gothic", "Meiryo", "BIZ UDGothic",
            "Noto Sans CJK JP", "Noto Sans JP", "IPAexGothic", "IPAGothic", "TakaoGothic"]
    have = {f.name for f in font_manager.fontManager.ttflist}
    for w in want:
        if w in have:
            plt.rcParams["font.family"] = w
            return
    plt.rcParams["font.family"] = "DejaVu Sans"


def chart_png(a, days=130):
    s = a["_series"]
    c = s["c"].iloc[-days:]
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(9, 5.2), dpi=110, sharex=True,
                                  gridspec_kw={"height_ratios": [3, 1]})
    ax.plot(c.index, c.values, color="#2f6db3", lw=1.6, label="終値")
    for n, col in ((20, "#e0912f"), (50, "#9a9a9a"), (200, "#c9a227")):
        ax.plot(c.index, s["ma"][n].iloc[-days:], color=col, lw=1, label=f"{n}日線")
    ax.axhline(a["hi3m"], color="#c0504d", ls="--", lw=.8)
    ax.text(c.index[2], a["hi3m"], f"直近3ヶ月の高値 ${a['hi3m']:.2f}", color="#c0504d", fontsize=7, va="bottom")
    ax.axhline(a["lo3m"], color="#4f9a5a", ls="--", lw=.8)
    ax.text(c.index[2], a["lo3m"], f"直近3ヶ月の安値 ${a['lo3m']:.2f}（割り込みは注意）", color="#4f9a5a", fontsize=7, va="top")
    if a["tl"]:
        full = a["tl"]["line"]
        d1, d2 = full.index[a["tl"]["i1"]], full.index[a["tl"]["i2"]]
        ln = full[full.index >= d1].reindex(c.index).dropna()
        ax.plot(ln.index, ln.values, color="#c0504d", ls=(0, (4, 3)), lw=1.2, label="下降トレンドライン（高値を結んだ線）")
        for k, (dd, hv) in enumerate(((d1, a["tl"]["h1"]), (d2, a["tl"]["h2"]))):
            if dd >= c.index[0]:
                ax.scatter([dd], [hv], color="#c0504d", s=18, zorder=5)
                ax.annotate("高値①" if k == 0 else "高値②", (dd, hv),
                            xytext=(0, 5), textcoords="offset points", fontsize=8, color="#c0504d", ha="center")
    ax.scatter([c.index[-1]], [c.values[-1]], color="#c0504d", zorder=5, s=25)
    ax.annotate(f"${c.values[-1]:.2f}", (c.index[-1], c.values[-1]), xytext=(4, 4),
                textcoords="offset points", fontsize=8, color="#2f6db3")
    ax.set_title(f"{a['t']}  ${a['close']:.2f}（{c.index[-1]:%Y/%m/%d} 終値時点）", fontsize=11, loc="left", pad=18)
    ax.legend(fontsize=7, loc="lower right", bbox_to_anchor=(1, 1.0), ncol=5, frameon=False)
    ax.grid(alpha=.25)
    m, sg = s["macd"].iloc[-days:], s["sig"].iloc[-days:]
    ax2.bar(m.index, (m - sg).values, color=np.where((m - sg).values >= 0, "#7fb77e", "#d98880"), width=1)
    ax2.plot(m.index, m.values, color="#2f6db3", lw=1, label="MACD")
    ax2.plot(sg.index, sg.values, color="#e0912f", lw=1, label="シグナル")
    ax2.axhline(0, color="#999", lw=.6)
    ax2.legend(fontsize=7, loc="upper left", ncol=2, frameon=False)
    ax2.set_title("見方：青（MACD）が橙（シグナル）を上抜け＝勢いが上向き（ゴールデンクロス）", fontsize=7, loc="left")
    ax2.grid(alpha=.25)
    for x in (ax, ax2):
        for sp in ("top", "right"):
            x.spines[sp].set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


# =====================================================================
# 6. HTML
# =====================================================================
E = html.escape


def tv(t):
    return f'<a class="tk" href="https://jp.tradingview.com/chart/?symbol={E(t)}" target="_blank">{E(t)}</a>'


def pct(x, d=1, color=True):
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "—"
    s = f"{x * 100:+.{d}f}%"
    if not color:
        return s
    return f'<span class="{"up" if x > 0 else "dn" if x < 0 else ""}">{s}</span>'


def money(x):
    return f"${x:,.2f}"


def chip(text, kind="g"):
    return f'<span class="chip {kind}">{E(text)}</span>'


HELP = {
    "pt": "毎朝ここだけ読んでもOK。<b>信号</b>は前日の終値から機械的に出したものです。<br>・🔴 見送り：ナスダック-1.5%以下、またはVIX 25以上<br>・🟢 入ってよい：ナスダックが-1%より上、VIX 20未満、今日〜明日に大きな予定なし（3つともそろう）<br>・🟡 様子見：上の🟢の条件が1つ欠ける<br>ニュースの中身（利上げのサプライズなど）は見ていないので、<b>なぜ動いたか・今日どうするかはClaudeの「短期リスト」</b>で確かめます。",
    "hold": "自分が持っている株だけの一覧です。<b>赤いサイン</b>が出ている株だけチェックすれば大丈夫。赤が出ても「この株を持っている理由」が変わっていなければ、慌てて売る必要はありません。<br>・<b>3ヶ月安値まで</b>：あと何%下がると、ここ3ヶ月でいちばん安い値段になるか。5%以内は「下の支えに近い」注意サイン。<br>・<b>IV</b>：オプションの値段から見た「これから大きく動きそう度」。高いとカバードコールでもらえるお金は増えますが、大きく動く可能性も高いと見られています。",
    "trend": "米国の全上場株（数千銘柄）から、毎朝「トレンドが生まれかけている」株を機械的に拾った一覧です。<b>動く前を当てるものではなく、「動き始めた株」を早めに見つけるための網</b>です。だましも多いので、ここからは自分の目で「なぜ動いているのか」「何が織り込まれているか」を調べて選びます。<br>・<b>テーマの熱さ</b>：テーマごとのETFの1ヶ月・3ヶ月の上がり方から、どの分野にお金が集まっているかを100点満点で表したもの。<br>・<b>強さ順位</b>：3・6・12ヶ月の上がり方を全銘柄で比べた順位（99が最強）。80以上＝上位20%。<br>・<b>NEW</b>：今日はじめて候補に入った株。<br>・<b>記録</b>：見つけた日の株価から今どうなったか。サインが本当に役立つかを、自分の目で確かめるための成績表です。",
    "top": "決めたルールで材料に点数をつけ、点数の高い順に並べたものです。<b>「上がる順番」ではありません。</b>「今日調べてみる候補」くらいの気持ちで見てください。点数のルールは下の「スコアの加点・減点ルール」を押すと全部見られます。",
    "det5": "Top10の上位の株を、チャートつきでくわしく見る欄です。<br>・<b>青い線</b>＝株価、<b>オレンジ</b>＝20日線（最近1ヶ月の平均）、<b>グレー</b>＝50日線、<b>黄色</b>＝200日線（長い目の平均）。<br>・<b>赤い点線</b>＝ここ3ヶ月の高値、<b>緑の点線</b>＝ここ3ヶ月の安値。<br>・下の小さいグラフはMACD（勢い）。青い線がオレンジの線を下から上に抜けると「勢いが上向きに変わった」サイン。",
    "mk": "相場全体の温度計です。<br>・<b>VIX</b>：「恐怖指数」。20を超えると不安が大きい、15以下は落ち着いている目安。<br>・<b>米10年債利回り</b>：上がると、ハイテク株や成長株には逆風になりやすい。<br>・<b>ドル円</b>：円安（数字が大きい）だと、日本円で見た米国株の評価額は増える。<br>・下のETF表で、どの分野（半導体・生活必需品・エネルギーなど）が強いかがわかります。",
    "det": "<b>押し目候補</b>：上り坂の途中で、いったん少し下がって休んでいる株。<br><b>3ヶ月高値ブレイク</b>：ここ3ヶ月でいちばん高い値段を超えた株（勢いがある）。<br><b>200日線タッチ</b>：長い目の平均線のすぐ近くにいる株。ここで跳ね返るか、割り込むかが分かれ道になりやすい。",
    "tl": "下がり続けていた株価の「高いところ」を結んだ線（下り坂の線）を、今日の終値で上に突き抜けた株です。「下がる流れが終わるかもしれない」サイン。ただし、だまし（すぐ戻る）もよくあります。",
    "rv": "<b>ダブルボトム</b>：株価が2回、ほぼ同じ高さまで下がって跳ね返り、アルファベットの「W」の形になったもの。真ん中の山（ネックライン）を超えると「底を打ったかも」と見られます。",
    "macd": "<b>MACD</b>は株価の「勢い」を表す指標です。<b>ゴールデンクロス</b>＝勢いが下向きから上向きに変わったサイン。<br>・<b>ゼロ以下（反転型）</b>：下がっていた株が持ち直してきた。<br>・<b>ゼロ以上（加速型）</b>：もともと元気な株が、さらに勢いづいた。",
    "iv": "オプション取引をする人向けの欄です。<br>・<b>IV</b>：オプションの値段から逆算した「これから動きそう度」（年率）。<br>・<b>HV20</b>：過去20日に実際どれくらい動いたか。<br>・<b>IV÷HV20</b>が1.4倍以上なら、「ふだんより大きく動きそう」と市場が身構えている状態。決算前によく起こります。クレジットスプレッドやカバードコールで受け取れる金額は増えますが、そのぶん値動きのリスクも高いと見られています。",
    "mv": "今日いつもと違う動きをした株です。<br>・<b>出来高</b>：その日に売り買いされた株の量。20日平均の2倍以上は「何かあった」可能性。<br>・<b>P/C比</b>：プット（下落への備え）÷コール（上昇への期待）。1より大きいと、下がることに備える人が多い。",
    "all": "監視している全部の株の一覧です。<br>・<b>RSI</b>：買われすぎ・売られすぎの温度計（0〜100）。70以上は過熱気味、30以下は売られすぎ気味。<br>・<b>CMF</b>：お金が入ってきているか（プラス）、出ていっているか（マイナス）の目安。<br>・<b>52週高値差</b>：この1年の最高値から何%下にいるか。",
    "ea": "決算発表が近い株です。決算の日は株価が大きく上下しやすいので、オプションの満期や売買のタイミングを考えるときに確認しておくと安心です。",
    "nw": "Top10の株の最新ニュースの見出しを、自動翻訳で日本語にしたものです（下の小さい灰色の文字が元の英語）。自動翻訳なので、ときどき不自然な訳になります。見出しをタップすると元の記事（英語）、青い「日本語で読む」を押すと、Googleの自動翻訳で日本語にした記事が開きます（サイトによっては翻訳できないこともあります）。",
    "mc": "相場全体が大きく動きやすい予定です。<br>・<b>FOMC</b>：アメリカの金利を決める会議。結果は日本時間の早朝4時ごろ。<br>・<b>CPI</b>：物価の上がり方。インフレが強いと利上げが心配され、ハイテク株が下がりやすい。<br>・<b>雇用統計</b>：働く人の数と失業率。景気の強さと金利の見通しを左右します。<br>この日の前後は、指数（S&P500やナスダック）も動きやすくなります。下の表は、監視している銘柄の決算予定です。",
}


def section(sid, title, body, note=""):
    n = f'<p class="note">{note}</p>' if note else ""
    h = HELP.get(sid)
    hb = f'<details class="help"><summary>？ この欄の見方</summary><div>{h}</div></details>' if h else ""
    return f'<section id="{sid}"><h2>{E(title)}</h2>{hb}{n}{body}</section>'


def table(headers, rows):
    th = "".join(f"<th>{h}</th>" for h in headers)
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    if not rows:
        tr = f'<tr><td colspan="{len(headers)}" class="empty">該当なし</td></tr>'
    return f'<div class="tw"><table><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>'


def tname(a):
    return tv(a["t"]) + (' <small>(ETF)</small>' if a["etf"] else "")



def meaning(lbl, m):
    """市場の数字に、ひとことの意味をつける"""
    c, d = m["close"], m["chg1"]
    if lbl in ("ナスダック総合", "S&P500"):
        if d <= -0.015: return "大きな下げ"
        if d <= -0.005: return "下げ"
        if d < 0.005: return "小動き"
        if d < 0.015: return "上げ"
        return "大きな上げ"
    if lbl.startswith("VIX"):
        if c < 15: return "落ち着いている"
        if c < 20: return "ふつう"
        if c < 25: return "やや不安"
        return "不安が大きい"
    if "10年債" in lbl:
        if d > 0.005: return "上昇：ハイテク・成長株に逆風"
        if d < -0.005: return "低下：ハイテク・成長株に追い風"
        return "ほぼ横ばい"
    if lbl == "ドル円":
        if d > 0.003: return "円安"
        if d < -0.003: return "円高"
        return "ほぼ横ばい"
    if "原油" in lbl:
        if d > 0.02: return "上昇：インフレ心配が強まりやすい"
        if d < -0.02: return "低下：インフレ心配がやわらぎやすい"
        return "ほぼ横ばい"
    return ""


def market_signal(market, macro, today):
    """前日の終値から、今日の信号（🟢🟡🔴）と理由を決める"""
    mk = dict(market)
    nq = mk.get("ナスダック総合")
    vix = mk.get("VIX（恐怖指数）")
    soon = [x for d, x in macro if 0 <= (d - today).days <= 1]
    reasons, missing = [], []
    if nq: reasons.append(f'ナスダック {pct(nq["chg1"], 1, False)}（{meaning("ナスダック総合", nq)}）')
    else: missing.append("ナスダック")
    if vix: reasons.append(f'VIX {vix["close"]:.1f}（{meaning("VIX（恐怖指数）", vix)}）')
    else: missing.append("VIX")
    if soon: reasons.append("今日〜明日に大きな予定：" + "・".join(E(x) for x in soon))

    if (nq and nq["chg1"] <= SIG_NQ_RED) or (vix and vix["close"] >= SIG_VIX_RED):
        sig = ("r", "🔴 見送り", "今日は買わないことが一番の得。どの銘柄が下げに強いかを見る日です。")
    else:
        ok = sum([bool(nq and nq["chg1"] > SIG_NQ_GREEN), bool(vix and vix["close"] < SIG_VIX_GREEN), not soon])
        if ok == 3 and not missing:
            sig = ("g", "🟢 入ってよい", "数字の上では落ち着いた地合いです。")
        elif ok >= 2:
            sig = ("y", "🟡 様子見", "条件が1つ欠けています。入るなら、条件がそろうのを待ってから。")
        else:
            sig = ("r", "🔴 見送り", "条件が2つ以上欠けています。今日は見るだけにします。")
    if missing:
        reasons.append("確認できなかった数字：" + "・".join(missing))
    return sig, reasons


def holdings_html(res):
    by = {a["t"]: a for a in res}
    hs = [by[t] for t in HOLDINGS if t in by]
    missing = [t for t in HOLDINGS if t not in by]
    if not HOLDINGS:
        return None, None
    rows, warn_names = [], []
    for a in sorted(hs, key=lambda a: -a["chg1"]):
        f = a["flags"]
        good, bad = [], []
        if f["uptrend"]: good.append("上昇トレンド")
        if f["pullback"]: good.append("押し目")
        if f["tl_break"]: good.append("TL上抜け")
        if f["breakout"]: good.append("3ヶ月高値ブレイク")
        if f["macd_gc"]: good.append("MACD GC")
        to_low = a["close"] / a["lo3m_prev"] - 1
        if a["close"] < a["lo3m_prev"]: bad.append("3ヶ月安値割れ")
        elif to_low <= 0.05: bad.append("3ヶ月安値に接近")
        if a["cross200_dn"]: bad.append("200日線を下抜け")
        if f["overheat"]: bad.append("RSI過熱")
        if f["earnings"]: bad.append(f"決算{a['dte']}日後")
        if f["opt_put"]: bad.append("プット偏り")
        if f["cmf_out"]: bad.append("資金流出")
        if bad: warn_names.append(a["t"])
        signs = "".join(chip(x, "g") for x in good) + "".join(chip(x, "r") for x in bad)
        g200 = "—（上場1年未満）" if a["gap200"] is None else pct(a["gap200"])
        earn = f'{a["earn"]:%m/%d}（{a["dte"]}日後）' if a["dte"] is not None and a["dte"] >= 0 else "—"
        rows.append([tname(a), money(a["close"]), pct(a["chg1"]), pct(a["chg21"]), g200, pct(to_low),
                     f'{a["rsi"]:.0f}', f'{a["score"]:+d}', earn, f'{a["iv"]:.0%}' if a["iv"] else "—",
                     f'<div class="chips">{signs or "—"}</div>'])
    up = sum(1 for a in hs if a["chg1"] > 0)
    summary = f"保有{len(hs)}銘柄：前日比プラス{up}・マイナス{len(hs) - up}。" + (
        f"注意サインあり：{'・'.join(warn_names)}" if warn_names else "注意サインのある銘柄はありません")
    note = '<p class="note">緑＝プラスの材料、赤＝注意サイン。表は横にスクロールできます。</p>'
    miss = f'<p class="note">データが取れなかった銘柄：{"・".join(missing)}</p>' if missing else ""
    body = note + table(["銘柄", "終値", "前日比", "1ヶ月", "200日線差", "3ヶ月安値まで", "RSI", "スコア", "決算", "IV", "サイン"], rows) + miss
    return summary, body


def trend_html():
    """scan_market.py の結果（scan_result.json）を表示"""
    path = os.environ.get("SCAN_FILE", os.path.join(BASE_DIR, "scan_result.json"))
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception:
        return None, None
    lab = {r["key"]: (r["pt"], r["label"]) for r in d.get("rules", [])}
    f = d.get("filters", {})
    head = (f'<p class="note">米国の上場株 <b>{d.get("universe", 0):,}</b> 銘柄 → 株価{f.get("price", 5):.0f}ドル以上・売買代金でふるい '
            f'<b>{d.get("passed", 0):,}</b> 銘柄 → 動き始めのサイン <b>{d.get("pool", 0):,}</b> 銘柄 → 時価総額{f.get("mcap", 3e8)/1e8:.0f}億ドル以上の上位 '
            f'<b>{len(d.get("candidates", []))}</b> 銘柄（{E(d.get("date", ""))}）</p>')
    # テーマ
    th = d.get("themes", [])
    trows = [[i + 1, f'{E(x["name"])} <small>{tv(x["t"])}</small>', f'<div class="bar"><i style="width:{x.get("heat", 0):.0f}%"></i></div>',
              pct(x.get("r5")), pct(x.get("r21")), pct(x.get("r63")), "上" if x.get("above50") else '<span class="dn">下</span>']
             for i, x in enumerate(th)]
    theme_html = ("<h3>テーマの熱さランキング</h3>"
                  + table(["順位", "テーマ（ETF）", "熱さ", "1週間", "1ヶ月", "3ヶ月", "50日線"], trows[:12])
                  + (f'<details><summary>残りのテーマも見る（{len(trows) - 12}）</summary>{table(["順位", "テーマ（ETF）", "熱さ", "1週間", "1ヶ月", "3ヶ月", "50日線"], trows[12:])}</details>' if len(trows) > 12 else ""))
    # 候補
    crows = []
    for c in d.get("candidates", []):
        chips = "".join(chip(lab.get(k, (0, k))[1], "g") for k in c.get("signals", []))
        badge = '<span class="new">NEW</span> ' if c.get("new") else ""
        mcap = f'{c["mcap"]/1e9:,.1f}B' if c.get("mcap") else "—"
        revg = pct(c.get("revg"), 0) if c.get("revg") is not None else "—"
        crows.append([f'{badge}{tv(c["t"])}<br><small>{E((c.get("name") or "")[:28])}</small>', E(c.get("industry_ja") or "—"),
                      money(c["close"]), pct(c.get("r21")), pct(c.get("r63")), c.get("rs", 0), f'+{c.get("score", 0)}',
                      revg, mcap, f'{c.get("first", "")}<br><small>{c.get("count", 1)}回目</small>', f'<div class="chips">{chips}</div>'])
    cand_html = ("<h3>今日の候補</h3>"
                 + table(["銘柄", "業種", "終値", "1ヶ月", "3ヶ月", "強さ順位", "点数", "売上の伸び", "時価総額", "初登場", "サイン"], crows))
    # 記録
    rec = [r for r in d.get("record", []) if r.get("first") != d.get("date")]  # 今日の新顔は上の候補表に
    rrows = [[tv(r["t"]) + f'<br><small>{E((r.get("name") or "")[:24])}</small>', E(r.get("industry_ja") or "—"), E(r["first"]),
              money(r["first_close"]), money(r["close"]), f'<b>{pct(r["ret"])}</b>', f'{r.get("count", 1)}回']
             for r in rec]
    wins = [r for r in rec if r["ret"] > 0]
    stat = (f'<p class="note">これまでに記録した {len(rec)} 銘柄のうち、見つけた日より上がっているのは <b>{len(wins)}</b> 銘柄'
            f'（{len(wins)/len(rec):.0%}）。平均 {pct(float(np.mean([r["ret"] for r in rec])))}。</p>') if rec else ""
    rec_html = ("<h3>記録：見つけた日からの成績</h3>" + stat
                + (table(["銘柄", "業種", "初登場", "そのときの株価", "今の株価", "その後", "登場回数"], rrows[:20])
                   + (f'<details><summary>もっと見る（{len(rrows) - 20}）</summary>{table(["銘柄", "業種", "初登場", "そのときの株価", "今の株価", "その後", "登場回数"], rrows[20:])}</details>' if len(rrows) > 20 else "")
                   if rrows else '<p class="note">記録は今日から始まります。明日以降、見つけた日からの成績がここにたまっていきます。</p>'))
    rules = "".join(f'<li><b>+{r["pt"]} {E(r["label"])}</b>：{E(r["desc"])}</li>' for r in d.get("rules", []))
    rules_html = f'<details><summary>サインの意味と点数（全公開）</summary><ul class="rl">{rules}</ul></details>'
    new = [c["t"] for c in d.get("candidates", []) if c.get("new")]
    top_th = "・".join(x["name"] for x in th[:3])
    summary = (f'全{d.get("universe", 0):,}銘柄から{len(d.get("candidates", []))}銘柄。'
               + (f'新顔：{"・".join(new[:6])}{"ほか" if len(new) > 6 else ""}。' if new else "新顔なし。")
               + (f'熱いテーマ：{top_th}' if top_th else ""))
    demo = '<p class="warn">※架空データによるテスト表示です</p>' if d.get("demo") else ""
    return summary, demo + head + rules_html + theme_html + cand_html + rec_html

def build_html(res, market, ref_date, demo, hist_ratio):
    allr = sorted(res, key=lambda a: -a["score"])
    stocks = [a for a in res if not a["etf"]]
    by = {a["t"]: a for a in res}
    today = dt.date.today()

    def names(lst):
        return "・".join(a["t"] for a in lst) or "なし"

    up_pct = sum(a["flags"]["uptrend"] for a in res) / max(len(res), 1)
    hl = [t for t in HEADLINE_ETFS if t in by] or [a["t"] for a in res if a["etf"]][:4]
    etf_line = "・".join(f'{t} {pct(by[t]["chg1"], 1, False)}' for t in hl)
    pb = [a for a in res if a["flags"]["pullback"]]
    bo = [a for a in res if a["flags"]["breakout"]]
    t2 = [a for a in res if a["flags"]["ma200_touch"]]
    tlb = [a for a in res if a["flags"]["tl_break"]]
    rev = [a for a in res if a["flags"]["reversal"]]
    gc = sorted([a for a in res if a["flags"]["macd_gc"]], key=lambda a: a["gc_day"])
    over = [a for a in pb if a["flags"]["macd_gc"]]
    putw = sorted([a for a in res if a["flags"]["opt_put"]], key=lambda a: -a["pv"] / max(a["cv"], 1))
    callw = sorted([a for a in res if a["flags"]["opt_call"]], key=lambda a: -a["cv"] / max(a["pv"], 1))
    ivs = sorted([a for a in stocks if a["iv"]], key=lambda a: -a["iv"])
    earn = sorted([a for a in stocks if a["dte"] is not None and 0 <= a["dte"] <= 14], key=lambda a: a["dte"])
    macro = []
    for line in MACRO_EVENTS:
        try:
            d = dt.date.fromisoformat(line[:10])
            if 0 <= (d - today).days <= 30:
                macro.append((d, line[11:]))
        except ValueError:
            pass

    def kv(lst, side):
        return "・".join(f'{a["t"]}（P{int(a["pv"]/1000)}k/C{int(a["cv"]/1000)}k）' if side == "p"
                        else f'{a["t"]}（C{int(a["cv"]/1000)}k/P{int(a["pv"]/1000)}k）' for a in lst[:4])

    h_sum, h_body = holdings_html(res)
    tr_sum, tr_body = trend_html()

    # ---- 今日の信号と3行ポイント ----
    (skind, slabel, smsg), sreasons = market_signal(market, macro, today)
    sig_html = (f'<div class="sig {skind}"><div class="sl">今日の信号：{slabel}</div><p>{smsg}</p>'
                f'<ul>{"".join(f"<li>{r}</li>" for r in sreasons)}</ul></div>')
    week_macro = [(d, x) for d, x in macro if 0 <= (d - today).days <= 7]
    hold_set = set(HOLDINGS)
    week_earn = [a for a in earn if a["dte"] <= 7]
    plan = ([f"{d:%m/%d} {E(x)}" for d, x in week_macro]
            + [f'{a["earn"]:%m/%d} {a["t"]}の決算' + ("（保有）" if a["t"] in hold_set else "") for a in week_earn[:6]])
    pts = [("地合い", f"監視銘柄の{up_pct:.0%}が上昇トレンド。主要ETFは {etf_line}"),
           ("保有", h_sum or "保有銘柄は未設定です（Secrets の HOLDINGS）"),
           ("今週の予定", "・".join(plan) if plan else "7日以内に大きな予定はありません")]
    points = "".join(f'<li><span class="tag">{k}</span>{v}</li>' for k, v in pts)
    points_html = (sig_html + f'<ul class="pts">{points}</ul>'
                   + '<p class="note">このレポートは「数字の事実」を集めたものです。<b>なぜ動いたか・今日どうするかは、Claudeの「短期リスト」</b>で確かめます。'
                   '信号は前日の終値だけで出しているので、ニュースによる急な変化は入っていません。機械集計による事実の記録であり、売買の推奨ではありません。</p>')

    # Top10
    rules_rows = [[f"<b>{'+' if p > 0 else ''}{p}</b>", E(l), E(d)] for _, p, l, d in SCORE_RULES]
    rules = f'<details><summary>スコアの加点・減点ルール（全公開）</summary>{table(["点", "条件", "中身"], rules_rows)}</details>'

    def mats(a):
        return "・".join(RULE_MAP[k][1] for k, on in a["flags"].items() if on and k in RULE_MAP)
    top_rows = [[i + 1, tname(a), money(a["close"]), f'<b class="{"up" if a["score"] > 0 else "dn"}">{a["score"]:+d}</b>',
                 f'<span class="mat">{E(mats(a))}</span>'] for i, a in enumerate(allr[:TOP_N])]
    top_html = ('<p class="note">監視中の全銘柄を、下の公開ルールで毎朝同じように加点・減点し、合計点の高い順に並べたものです。'
                '「今すぐ買うべき銘柄」の順位ではなく、<b>「注目材料が多くそろっている銘柄」</b>の順位です。材料が多い＝上がるという意味ではありません。</p>'
                + rules + table(["順位", "銘柄", "終値", "スコア", "該当した主な材料"], top_rows))

    # 詳細
    det = []
    for i, a in enumerate(allr[:DETAIL_N]):
        chips = "".join(chip(f'{"+" if RULE_MAP[k][0] > 0 else ""}{RULE_MAP[k][0]} {RULE_MAP[k][1]}',
                             "g" if RULE_MAP[k][0] > 0 else "r")
                        for k, on in a["flags"].items() if on and k in RULE_MAP)
        pe = f'実績PER {a["pe"]:.0f}倍' if a["pe"] else "実績PER —"
        stats = f'52週高値との差 {pct(a["gap52"])} ／ 200日線との差 {pct(a["gap200"])} ／ RSI {a["rsi"]:.0f} ／ {pe}'
        pos = [RULE_MAP[k][1] for k, on in a["flags"].items() if on and RULE_MAP.get(k, (0,))[0] > 0]
        neg = [RULE_MAP[k][1] for k, on in a["flags"].items() if on and RULE_MAP.get(k, (0,))[0] < 0]
        summ = "まとめ：" + ("・".join(pos[:4]) or "目立った加点材料なし") + "。" + (f"注意点は{'・'.join(neg)}。" if neg else "")
        ew = (f'<p class="warn">決算 {a["earn"]:%Y/%m/%d}（{a["dte"]}日後）— 決算をまたぐと大きく動くことがあります</p>'
              if a["dte"] is not None and 0 <= a["dte"] <= 14 else "")
        news = "".join(news_li(n) for n in a["news"])
        news = f'<ul class="news">{news}</ul>' if news else ""
        det.append(f'<div class="card"><h3>{i + 1}位 {tv(a["t"])} {money(a["close"])} <span class="sc">スコア{a["score"]:+d}</span> <small>{E(a["name"])}</small></h3>'
                   f'<div class="chips">{chips}</div><p class="stats">{stats}</p><p class="sum">{E(summ)}</p>{ew}'
                   f'<img src="data:image/png;base64,{chart_png(a)}" alt="{E(a["t"])} chart">{news}</div>')
    detail_html = "".join(det)

    # 市場
    etf_rows = [[tname(a), money(a["close"]), pct(a["chg1"]), pct(a["chg5"]), pct(a["chg21"]),
                 ("—" if a["gap200"] is None else "上" if a["gap200"] > 0 else '<span class="dn">下</span>'), f'{a["rsi"]:.0f}']
                for a in sorted([a for a in res if a["etf"]], key=lambda a: -a["chg1"])]
    mk_rows = [[E(lbl), f'{m["close"]:,.2f}', pct(m["chg1"]), f'<span class="mat">{E(meaning(lbl, m))}</span>', pct(m["chg5"])] for lbl, m in market]
    market_html = ("<h3>市場の温度計</h3>" + table(["指標", "値", "前日比", "意味", "5日"], mk_rows)
                   + "<h3>ETF（前日比の大きい順）</h3>" + table(["ETF", "終値", "前日比", "5日", "1ヶ月", "200日線", "RSI"], etf_rows))

    # 検出
    def mini(lst, extra=None):
        rows = []
        for a in lst:
            r = [tname(a), money(a["close"]), pct(a["chg1"]), pct(a["gap52"]), f'{a["rsi"]:.0f}']
            if extra: r.append(extra(a))
            rows.append(r)
        return rows
    hd = ["銘柄", "終値", "前日比", "52週高値差", "RSI"]
    detect_html = ("<h3>押し目候補</h3>" + table(hd, mini(pb))
                   + "<h3>直近3ヶ月の高値ブレイク</h3>" + table(hd, mini(bo))
                   + "<h3>200日線タッチ監視</h3>" + table(hd + ["200日線差"], mini(t2, lambda a: pct(a["gap200"]))))
    tl_html = ('<p class="note">直近半年の高値を自動で結んだ下向きの線を、前日は下・当日は上で終えた銘柄です。</p>'
               + table(hd + ["線の始点→終点"], mini(tlb, lambda a: f'${a["tl"]["h1"]:.2f} → ${a["tl"]["h2"]:.2f}')))
    rev_html = ('<p class="note">2つの安値がほぼ同じ高さ（差3%以内）で並び、その間の高値（ネックライン）を終値で上抜けた銘柄です。</p>'
                + table(hd + ["ネックライン"], mini(rev, lambda a: money(a["db"]["neck"]))))
    gc_rows = [[tname(a), money(a["close"]), "当日" if a["gc_day"] == 0 else f'{a["gc_day"]}日前',
                f'<span class="{"up" if "以上" in a["macd_pos"] else "dn"}">{a["macd_pos"]}</span>', pct(a["gap52"]),
                "上昇" if a["flags"]["uptrend"] else "—"] for a in gc]
    gc_html = table(["銘柄", "終値", "クロス", "位置", "52週高値差", "トレンド"], gc_rows)

    iv_rows = [[tv(a["t"]), money(a["close"]), f'{a["iv"]:.0%}', f'{a["hv"]:.0%}',
                f'<b class="{"dn" if a["ivhv"] and a["ivhv"] >= 1.4 else ""}">{a["ivhv"]:.2f}倍</b>' if a["ivhv"] else "—",
                (f'決算接近（{a["earn"]:%m/%d}）' if a["dte"] is not None and 0 <= a["dte"] <= 30
                 else "イベント警戒の可能性" if a["ivhv"] and a["ivhv"] >= 1.4 else "—")] for a in ivs[:10]]
    iv_html = ('<p class="note">IV（インプライド・ボラティリティ）＝オプション価格から逆算した「市場が織り込む今後の変動率」。HV20＝過去20日の実際の変動率。IV÷HV20が大きい銘柄は、決算・イベントを控えて大きな値動きが警戒されている状態です。</p>'
               + table(["銘柄", "終値", "IV（年率）", "HV20（実績）", "IV÷HV20", "背景の目安"], iv_rows))

    mv = sorted([a for a in res if abs(a["chg1"]) >= 0.04 or a["vol_ratio"] >= 2], key=lambda a: -abs(a["chg1"]))
    mv_rows = [[tname(a), money(a["close"]), pct(a["chg1"]), f'{a["vol_ratio"]:.1f}倍',
                f'{hist_ratio[a["t"]]:.1f}倍' if a["t"] in hist_ratio else "—",
                f'{a["pv"] / max(a["cv"], 1):.2f}' if a["optvol"] else "—"] for a in mv]
    mv_html = ('<p class="note">前日比±4%以上、または出来高が20日平均の2倍以上の銘柄。オプション出来高倍率は、このツールが毎朝記録した過去の平均との比較です（使い始めは「—」）。</p>'
               + table(["銘柄", "終値", "前日比", "出来高（20日平均比）", "オプション出来高（平均比）", "P/C比"], mv_rows))

    all_rows = [[tname(a), money(a["close"]), pct(a["chg1"]), pct(a["chg21"]), f'{a["score"]:+d}', f'{a["rsi"]:.0f}',
                 pct(a["gap52"]), pct(a["gap200"]), f'{a["cmf"]:+.2f}', f'{a["iv"]:.0%}' if a["iv"] else "—"]
                for a in sorted(res, key=lambda a: a["t"])]
    all_html = table(["銘柄", "終値", "前日比", "1ヶ月", "スコア", "RSI", "52週高値差", "200日線差", "CMF", "IV"], all_rows)

    ea_rows = [[tv(a["t"]), f'{a["earn"]:%Y/%m/%d}', f'{a["dte"]}日後', money(a["close"]),
                f'{a["iv"]:.0%}' if a["iv"] else "—"] for a in earn]
    earn_html = '<p class="note">14日以内に決算予定の銘柄（日付は予定で、変わることがあります）。</p>' + table(["銘柄", "決算予定", "あと", "終値", "IV"], ea_rows)

    nw = "".join(news_li(n, f'<b>{tv(a["t"])}</b> ') for a in allr[:TOP_N] for n in a["news"][:2])
    news_html = f'<ul class="news">{nw}</ul>' if nw else '<p class="note">ニュースは取得できませんでした（デモでは表示されません）。</p>'

    mc_rows = [[f"{d:%Y/%m/%d}", f"{(d - today).days}日後", E(x)] for d, x in macro]
    macro_html = ('<p class="note">今後30日のマクロ予定（スクリプト上部の MACRO_EVENTS に自分で追加できます）。</p>'
                  + table(["日付", "あと", "内容"], mc_rows) + "<h3>決算予定（14日以内）</h3>" + earn_html)

    # 道具箱：テクニカル分析の欄はまとめて折りたたむ
    tools = ((section("trend", "次のトレンド候補（全銘柄スキャン）", tr_body) if tr_body else "")
             + section("top", "サマリー：注目スクリーニング Top10", top_html)
             + section("det5", f"上位{DETAIL_N}銘柄の多角チェック", detail_html, "上位の銘柄は、チャートと判定の根拠つきで。")
             + section("det", "検出（押し目・ブレイク・200日線）", detect_html)
             + section("tl", "トレンドラインを上抜けた銘柄", tl_html)
             + section("rv", "反転パターン（ダブルボトム）", rev_html)
             + section("macd", "MACDのゴールデンクロス一覧（直近3日）", gc_html)
             + section("iv", "オプション市場が警戒する銘柄（IV上位）", iv_html)
             + section("mv", "異動情報", mv_html)
             + section("all", "全銘柄", all_html)
             + section("nw", "ニュース（Top10銘柄）", news_html))
    tool_sum = f"押し目{len(pb)}／ブレイク{len(bo)}／TL上抜け{len(tlb)}／反転{len(rev)}／MACD GC{len(gc)}"
    toolbox = (f'<details class="box" id="box"><summary>🧰 道具箱（テクニカル分析・全銘柄スキャン）<small>{tool_sum}</small></summary>'
               '<p class="note">銘柄をくわしく調べたい日だけ開きます。毎朝の判断には使わなくて大丈夫です。</p>'
               f'{tools}</details>')

    nav = ([("pt", "信号"), ("mk", "市場")] + ([("hold", "保有")] if h_body else [])
           + [("mc", "予定"), ("box", "道具箱"), ("yg", "用語")])
    navh = "".join(f'<a href="#{i}">{l}</a>' for i, l in nav)
    demo_banner = ('<div class="demo">これは<b>架空データ</b>による表示サンプルです。銘柄名・数値はすべて実在しません。</div>' if demo else "")
    n_st, n_etf = len(stocks), len(res) - len(stocks)
    body = (
        section("pt", "今日の信号とポイント", points_html)
        + section("mk", "市場の温度", market_html)
        + (section("hold", "保有銘柄チェック", h_body) if h_body else "")
        + section("mc", "これからの予定（経済指標・決算）", macro_html)
        + toolbox
        + section("yg", "用語集（やさしい説明）", GLOSSARY_HTML)
    )
    return f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>米国株モーニングレポート {today:%Y-%m-%d}</title><style>{CSS}</style></head><body>
<header><h1>米国株モーニングレポート</h1>
<p>中長期トレンド・スクリーニング（{today:%Y-%m-%d}）｜大型株{n_st}銘柄＋ETF{n_etf}本 ／ 前営業日終値（{ref_date:%Y-%m-%d}）ベース ／ データ: {"架空データ（デモ）" if demo else "Yahoo Finance（yfinance）"}</p>
<p>作成：{dt.datetime.now():%Y-%m-%d %H:%M}（日本時間）</p>
<p><span class="hb">本レポートは教育目的の情報提供であり、投資助言ではありません</span><span class="hb">構成：信号 → 市場 → 保有 → 予定 → 道具箱</span></p></header>
<nav>{navh}</nav>{demo_banner}<main>{body}</main>
<footer>機械集計による事実の記録であり、銘柄の売買をすすめるものではありません。データの遅延・誤りがありえます。最終判断はご自身で。</footer>
</body></html>"""


GLOSSARY_HTML = '<dl class="gl"><dt>終値（おわりね）</dt><dd>その日の取引が終わったときの株価。</dd><dt>移動平均線（20日線・50日線・200日線）</dt><dd>過去○日の株価の平均をつないだ線。200日線は「長い目で見た平均」で、この上にあれば元気な状態とみなすことが多い。</dd><dt>上昇トレンド</dt><dd>株価がゆるやかに上り坂にいる状態。このレポートでは「株価も50日線も200日線より上」のこと。</dd><dt>押し目（おしめ）</dt><dd>上り坂の途中で、いったん少し下がって休んでいるところ。</dd><dt>ブレイク</dt><dd>これまで超えられなかった高値を超えること。勢いがあるサイン。</dd><dt>トレンドライン</dt><dd>高いところ同士（または安いところ同士）を結んだ線。下り坂の線を上に抜けると、流れが変わるかもしれない。</dd><dt>ダブルボトム</dt><dd>2回同じくらいの安値をつけて「W」の形になること。底を打ったサインと見られる。</dd><dt>MACD（マックディー）</dt><dd>株価の勢いを表す指標。ゴールデンクロス＝勢いが上向きに変わった、デッドクロス＝下向きに変わった。</dd><dt>RSI</dt><dd>買われすぎ・売られすぎの温度計（0〜100）。70以上は過熱、30以下は売られすぎの目安。</dd><dt>出来高（できだか）</dt><dd>その日に売り買いされた株の量。急に増えると、何か材料が出た可能性。</dd><dt>CMF（資金の流れ）</dt><dd>出来高と値動きから「お金が入っているか・出ているか」を計算した目安。プラスなら流入、マイナスなら流出。</dd><dt>52週高値</dt><dd>この1年でいちばん高かった株価。</dd><dt>PER（ピーイーアール）</dt><dd>株価が1年分の利益の何倍か。高いほど「将来への期待が大きい」。予想PERが実績PERより低いと、来期は利益が増える見込み。</dd><dt>オプション</dt><dd>「決めた値段で買う（コール）／売る（プット）権利」の取引。</dd><dt>コール／プット</dt><dd>コール＝上がることへの期待、プット＝下がることへの備え。どちらの出来高が多いかで、市場の気持ちがわかる。</dd><dt>P/C比（プット・コール比）</dt><dd>プットの出来高÷コールの出来高。1より大きいと、下がることに備える人が多い。</dd><dt>IV（インプライド・ボラティリティ）</dt><dd>オプションの値段から見た「これからどれくらい動きそうか」（年率）。高いほどオプションの値段も高い。</dd><dt>HV20（ヒストリカル・ボラティリティ）</dt><dd>過去20日に実際どれくらい動いたか（年率）。IVと比べて、市場が身構えているかを見る。</dd><dt>ETF</dt><dd>たくさんの株をまとめて1つにした商品。SPY＝S&P500、QQQ＝ナスダック100、SMH＝半導体など。</dd><dt>VIX（恐怖指数）</dt><dd>S&P500のオプションから計算する「市場の不安度」。20超えは不安が大きい目安。</dd><dt>FOMC</dt><dd>アメリカの中央銀行（FRB）が金利を決める会議。相場全体が動きやすい。</dd><dt>スコア</dt><dd>このレポート独自の「材料の数」の点数。上がる確率ではない。</dd></dl>'


CSS = """
:root{--b:#3a78b5;--bd:#2c5f93;--bg:#f4f6fa;--line:#dfe5ee;--up:#2e8b57;--dn:#c0392b}
*{box-sizing:border-box}body{margin:0;font-family:"Hiragino Sans","Yu Gothic","Meiryo","Noto Sans JP",sans-serif;background:var(--bg);color:#1f2a37;font-size:14px;line-height:1.6}
header{background:linear-gradient(135deg,var(--bd),var(--b));color:#fff;padding:22px 20px 16px;border-radius:0 0 14px 14px}
header h1{margin:0 0 6px;font-size:22px}header p{margin:4px 0;font-size:12px;opacity:.95}
.hb{display:inline-block;background:rgba(255,255,255,.18);border-radius:20px;padding:2px 10px;margin:4px 6px 0 0;font-size:11px}
nav{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid var(--line);padding:8px 10px;white-space:nowrap;overflow-x:auto}
nav a{display:inline-block;border:1px solid var(--line);border-radius:20px;padding:3px 12px;margin-right:6px;color:var(--bd);text-decoration:none;font-size:12px;font-weight:600}
nav a:hover{background:#eaf2fb}
main{max-width:1100px;margin:0 auto;padding:12px}
section{background:#fff;border-radius:12px;padding:16px 18px;margin:14px 0;box-shadow:0 1px 3px rgba(0,0,0,.05);scroll-margin-top:52px}
h2{margin:0 0 10px;font-size:17px;color:var(--bd);border-left:4px solid var(--b);padding-left:8px}
h3{font-size:15px;margin:16px 0 6px}
.note{font-size:12px;color:#5b6675;margin:4px 0 10px}
.pts{list-style:none;padding:0;margin:0}.pts li{background:#f2f6fb;border-radius:8px;padding:7px 10px;margin:6px 0}
.tag{display:inline-block;background:var(--b);color:#fff;border-radius:5px;font-size:11px;padding:1px 7px;margin-right:8px;font-weight:700}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th{background:var(--b);color:#fff;text-align:left;padding:6px 8px;white-space:nowrap}td{padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
tbody tr:nth-child(even){background:#f8fafd}td.empty{color:#8a94a3;text-align:center}
.mat{color:#4a5563;font-size:12px;white-space:normal}
a.tk{color:#1f2a37;font-weight:700;text-decoration:underline dotted}
.up{color:var(--up)}.dn{color:var(--dn)}
details{margin:6px 0 10px}summary{cursor:pointer;color:var(--bd);font-weight:600;background:#eef4fb;border-radius:6px;padding:6px 10px}
.card{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:12px 0}
.card h3{margin:0 0 8px}.sc{color:var(--bd)}.card img{width:100%;border:1px solid var(--line);border-radius:6px;margin-top:8px}
.chips{display:flex;flex-wrap:wrap;gap:5px}.chip{font-size:11px;border-radius:12px;padding:2px 8px;font-weight:600}
.chip.g{background:#e6f4ea;color:#2e7d4f}.chip.r{background:#fdecea;color:#b03a2e}
.stats{font-size:12px;color:#4a5563;margin:8px 0}.sum{background:#eaf2fb;color:var(--bd);border-radius:8px;padding:8px 10px;font-weight:600;font-size:13px}
.warn{color:#b03a2e;font-size:12px;font-weight:600}
.news{padding-left:18px}.news li{margin:8px 0}.news small{color:#8a94a3}.news a.jp{display:inline-block;font-size:11px;font-weight:700;color:#fff;background:#3a78b5;border-radius:10px;padding:1px 8px;margin-left:4px;text-decoration:none}.news .orig{display:block;font-size:11px;color:#9aa3af;line-height:1.4}
.demo{max-width:1100px;margin:12px auto 0;background:#fff4d6;border:1px solid #f0c14b;border-radius:10px;padding:10px 14px;font-size:13px}
.help{margin:-4px 0 10px}.help summary{display:inline-block;cursor:pointer;font-size:12px;font-weight:700;color:#2c5f93;background:#eef4fb;border:1px solid #cfe0f3;border-radius:14px;padding:3px 12px;list-style:none}
.help summary::-webkit-details-marker{display:none}.help[open] summary{background:#3a78b5;color:#fff}
.help div{margin-top:8px;background:#fffbea;border:1px solid #f3e2a6;border-radius:8px;padding:10px 12px;font-size:13px;line-height:1.75}
.gl dt{font-weight:700;color:#2c5f93;margin-top:10px}.gl dd{margin:2px 0 0 0;font-size:13px;color:#374151}
.bar{width:90px;height:8px;background:#e5eaf1;border-radius:4px;overflow:hidden}.bar i{display:block;height:100%;background:linear-gradient(90deg,#f0c14b,#e0612f)}
.new{display:inline-block;background:#e0612f;color:#fff;font-size:10px;font-weight:700;border-radius:6px;padding:0 5px;vertical-align:middle}
.rl{padding-left:18px;font-size:13px}.rl li{margin:4px 0}
.sig{border-radius:12px;padding:12px 14px;margin:0 0 12px;border:2px solid}
.sig .sl{font-size:20px;font-weight:800}.sig p{margin:4px 0;font-weight:600}.sig ul{margin:6px 0 0;padding-left:18px;font-size:13px}
.sig.g{background:#e8f6ee;border-color:#2e8b57}.sig.y{background:#fff7dc;border-color:#e0a800}.sig.r{background:#fdecea;border-color:#c0392b}
details.box{margin:14px 0}details.box>summary{font-size:16px;padding:12px 14px;border-radius:12px;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.05)}
details.box>summary small{display:block;font-weight:400;color:#5b6675;font-size:12px;margin-top:2px}
footer{text-align:center;font-size:11px;color:#7a8594;padding:20px}
"""



# =====================================================================
# 6.5 パスワード保護（REPORT_PASSWORD があるときだけ）
# =====================================================================
def lock_html(plain, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=250000).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, plain.encode("utf-8"), None)
    b = lambda x: base64.b64encode(x).decode()
    return LOCK_TEMPLATE.replace("__SALT__", b(salt)).replace("__IV__", b(iv)).replace("__CT__", b(ct))


LOCK_TEMPLATE = """<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>モーニングレポート</title><style>
body{margin:0;font-family:"Hiragino Sans","Yu Gothic","Meiryo",sans-serif;background:#f4f6fa;display:flex;min-height:100vh;align-items:center;justify-content:center}
.box{background:#fff;border-radius:14px;box-shadow:0 2px 10px rgba(0,0,0,.08);padding:28px 24px;width:88%;max-width:360px;text-align:center}
h1{font-size:18px;color:#2c5f93;margin:0 0 6px}p{font-size:13px;color:#5b6675;margin:0 0 16px}
input[type=password]{width:100%;box-sizing:border-box;font-size:16px;padding:12px;border:1px solid #cfd8e3;border-radius:8px}
button{margin-top:12px;width:100%;font-size:16px;padding:12px;border:0;border-radius:8px;background:#3a78b5;color:#fff;font-weight:700}
label{display:block;font-size:12px;color:#5b6675;margin-top:10px}#err{color:#c0392b;font-size:13px;min-height:18px;margin-top:8px}
</style></head><body><form class="box" id="f"><h1>米国株モーニングレポート</h1><p>パスワードを入れてください</p>
<input type="password" id="pw" autocomplete="current-password" autofocus>
<label><input type="checkbox" id="rem" checked> このブラウザで覚える</label>
<button type="submit">ひらく</button><div id="err"></div></form>
<script>
const S="__SALT__",I="__IV__",C="__CT__";
const d=s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0));
async function open_(pw,save){
  try{
    const k0=await crypto.subtle.importKey("raw",new TextEncoder().encode(pw),"PBKDF2",false,["deriveKey"]);
    const k=await crypto.subtle.deriveKey({name:"PBKDF2",salt:d(S),iterations:250000,hash:"SHA-256"},k0,{name:"AES-GCM",length:256},false,["decrypt"]);
    const p=await crypto.subtle.decrypt({name:"AES-GCM",iv:d(I)},k,d(C));
    if(save){try{localStorage.setItem("mr_pw",pw)}catch(e){}}
    const h=new TextDecoder().decode(p);document.open();document.write(h);document.close();return true;
  }catch(e){return false}
}
document.getElementById("f").addEventListener("submit",async e=>{e.preventDefault();
  document.getElementById("err").textContent="ひらいています…";
  const ok=await open_(document.getElementById("pw").value,document.getElementById("rem").checked);
  if(!ok)document.getElementById("err").textContent="パスワードがちがいます";});
(async()=>{let s=null;try{s=localStorage.getItem("mr_pw")}catch(e){}
  if(s&&!(await open_(s,false))){try{localStorage.removeItem("mr_pw")}catch(e){}}})();
</script></body></html>"""

# =====================================================================
# 6.6 ニュース見出しの日本語訳（無料の自動翻訳。失敗したら英語のまま）
# =====================================================================
def _gtx_translate(text, timeout=8):
    """Googleの公開翻訳エンドポイントで英語→日本語（標準機能だけで動く）"""
    import urllib.request, urllib.parse
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ja&dt=t&q="
           + urllib.parse.quote(text))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return _parse_gtx(data)


def _mymemory_translate(text, timeout=8):
    """予備の無料翻訳（MyMemory）"""
    import urllib.request, urllib.parse
    url = "https://api.mymemory.translated.net/get?langpair=en|ja&q=" + urllib.parse.quote(text[:450])
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = (data.get("responseData") or {}).get("translatedText") or ""
    if "MYMEMORY WARNING" in out.upper():
        raise RuntimeError("MyMemoryの1日の上限")
    return html.unescape(out).strip()


def _parse_gtx(data):
    return "".join(seg[0] for seg in (data[0] or []) if seg and seg[0]).strip()


def translate_news(res):
    import time
    items = [n for a in res for n in a.get("news", []) if n.get("title")]
    if not items:
        print("  翻訳するニュースがありません")
        return
    cache, ok, err = {}, 0, ""
    start = time.time()
    for n in items:
        if time.time() - start > 90:  # 時間がかかりすぎたら残りは英語のまま
            break
        t = n["title"]
        if t in cache:
            n["ja"] = cache[t]
            continue
        ja = None
        for fn in (_gtx_translate, _mymemory_translate):
            try:
                ja = fn(t)
                if ja and ja != t.strip():
                    break
                ja = None
            except Exception as e:
                err = f"{fn.__name__}: {e}"
        if ja:
            cache[t] = n["ja"] = ja
            ok += 1
        time.sleep(0.2)
    print(f"  ニュース見出し {len(items)}件中 {ok}件を日本語に訳しました" + (f"（エラー例: {err}）" if err and ok < len(items) else ""))


def news_li(n, prefix=""):
    ja = n.get("ja")
    main = E(ja or n["title"])
    orig = f'<span class="orig">{E(n["title"])}</span>' if ja else ""
    from urllib.parse import quote
    jp = (f' <a class="jp" href="https://translate.google.com/translate?sl=auto&amp;tl=ja&amp;u={quote(n["url"], safe="")}" '
          f'target="_blank">日本語で読む</a>') if n.get("url") else ""
    return (f'<li>{prefix}<a href="{E(n["url"])}" target="_blank">{main}</a> '
            f'<small>{E(n["pub"])}</small>{jp}{orig}</li>')


# =====================================================================
# 7. メイン
# =====================================================================
def update_hist(res, demo):
    if demo:
        return {}
    try:
        hist = json.load(open(HIST_FILE, encoding="utf-8"))
    except Exception:
        hist = {}
    today = dt.date.today().isoformat()
    ratios = {}
    for a in res:
        past = [d[a["t"]] for k, d in sorted(hist.items()) if k != today and a["t"] in d][-20:]
        if len(past) >= 3 and np.mean(past) > 0 and a["optvol"] > 0:
            ratios[a["t"]] = a["optvol"] / np.mean(past)
    hist[today] = {a["t"]: a["optvol"] for a in res if a["optvol"]}
    hist = dict(sorted(hist.items())[-60:])
    json.dump(hist, open(HIST_FILE, "w", encoding="utf-8"))
    return ratios


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="架空データで表示を確認")
    ap.add_argument("--no-open", action="store_true", help="ブラウザで開かない")
    ap.add_argument("--out", help="出力先のHTMLファイル（指定しないと reports/ に保存）")
    args = ap.parse_args()
    setup_font()

    if args.demo:
        stocks, etfs, prices, extras = demo_data()
        HOLDINGS[:] = stocks[:5] + ["DEMOX"]
    else:
        stocks, etfs = STOCKS, ETFS
        prices = fetch_prices(stocks + etfs + list(MARKET_INDICATORS))
        extras = fetch_extras([t for t in stocks if t in prices], [t for t in etfs if t in prices])
        if not prices:
            print("データが取得できませんでした。ネット接続を確認してください。")
            sys.exit(1)

    print("[3/4] シグナルを計算中…")
    res = []
    for t in stocks + etfs:
        if t in prices and len(prices[t]) >= 70:
            try:
                res.append(analyze(t, prices[t], extras.get(t, {}), t in etfs))
            except Exception as e:
                print(f"  {t}: スキップ（{e}）")
    market = []
    for sym, lbl in MARKET_INDICATORS.items():
        if sym in prices:
            c = prices[sym]["Close"]
            market.append((lbl, {"close": float(c.iloc[-1]), "chg1": float(c.iloc[-1] / c.iloc[-2] - 1),
                                 "chg5": float(c.iloc[-1] / c.iloc[-6] - 1)}))
    ref = max(prices[a["t"]].index[-1] for a in res).date()
    hist_ratio = update_hist(res, args.demo)

    if not args.demo:
        print("[3.5/4] ニュースを日本語に翻訳中…")
        translate_news(res)
    print("[4/4] レポートを作成中…")
    if args.out:
        path = os.path.abspath(args.out)
    else:
        name = f"morning_{'demo' if args.demo else dt.date.today().isoformat()}.html"
        path = os.path.join(OUT_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    page = build_html(res, market, ref, args.demo, hist_ratio)
    pw = os.environ.get("REPORT_PASSWORD", "")
    if pw:
        page = lock_html(page, pw)
        print("パスワード保護をかけました")
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"完成：{path}")
    if not args.no_open:
        webbrowser.open("file://" + path)


if __name__ == "__main__":
    main()
