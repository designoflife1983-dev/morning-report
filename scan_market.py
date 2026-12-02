# -*- coding: utf-8 -*-
"""
全銘柄スキャン：「次のトレンド候補」を毎朝さがす
--------------------------------------------------
1. 米国の全上場株（ナスダック公式の銘柄リスト）を取得
2. 株価5ドル以上・1日の売買代金500万ドル以上でふるい
3. 「トレンドが生まれかけている」シグナルで点数化
4. 上位を時価総額3億ドル以上でしぼり、scan_result.json に保存
5. 見つけた日と株価を scan_history.json に記録し、その後の成績を追う

  python scan_market.py          … 本番
  python scan_market.py --demo   … 架空データで動作確認（ネット不要）
※ 教育目的の機械集計です。売買をすすめるものではありません。
"""
import os, sys, json, time, argparse, datetime as dt, urllib.request
import numpy as np
import pandas as pd

MIN_PRICE = 5.0            # 株価の下限（ドル）
MIN_DOLLAR_VOL = 5_000_000  # 1日の売買代金の下限（20日平均、ドル）
MIN_MCAP = 300_000_000     # 時価総額の下限（ドル）
TOP_N = 25                 # レポートに載せる候補数
CHUNK = 150                # 一度に取得する銘柄数

BASE = os.path.dirname(os.path.abspath(__file__))
RESULT_FILE = os.path.join(BASE, "scan_result.json")
HIST_FILE = os.path.join(BASE, "scan_history.json")

THEMES = {  # テーマETF → 日本語名
    "SMH": "半導体", "IGV": "ソフトウェア", "AIQ": "AI（人工知能）", "QTUM": "量子コンピュータ",
    "DTCR": "データセンター", "GRID": "電力網・送電", "NLR": "原子力", "URA": "ウラン",
    "REMX": "レアアース・戦略金属", "UFO": "宇宙", "ITA": "防衛・航空宇宙", "CIBR": "サイバーセキュリティ",
    "BOTZ": "ロボット", "TAN": "太陽光", "LIT": "リチウム・電池", "COPX": "銅",
    "GDX": "金鉱株", "SIL": "銀鉱株", "XBI": "バイオ", "IHI": "医療機器",
    "PAVE": "インフラ・建設", "XLU": "電力・公益", "KRE": "地方銀行", "XHB": "住宅建設",
    "JETS": "航空", "WGMI": "ビットコインマイナー", "IBIT": "ビットコイン", "FDN": "インターネット",
    "XOP": "石油・ガス開発", "ARKK": "イノベーション（ARK）",
}

SIGNALS = [  # key, 点数, 表示名, 説明
    ("template", 3, "上昇トレンドの型", "株価＞50日線＞150日線＞200日線で、200日線も上向き。1年の安値から30%以上上、高値から25%以内"),
    ("new_high", 3, "出来高を伴う52週高値", "この1年の最高値を更新し、出来高が50日平均の1.5倍以上"),
    ("base_break", 3, "横ばいからの上抜け", "3ヶ月ほど狭い範囲（上下35%以内）で横ばいだった株が、その上限を出来高を伴って突破"),
    ("golden", 2, "ゴールデンクロス", "直近5日以内に50日線が200日線を上抜けた"),
    ("vol_surge", 2, "出来高の急増", "直近5日の出来高が50日平均の2倍以上で、株価も上昇"),
    ("rs90", 2, "相場全体よりとても強い（上位10%）", "3・6・12ヶ月の上がり方を全銘柄と比べた順位が上位10%"),
    ("rs80", 1, "相場全体より強い（上位20%）", "同じく上位20%"),
]
SIG = {k: (p, l) for k, p, l, _ in SIGNALS}


# ---------------------------------------------------------------------
def fetch_universe():
    """ナスダック公式の上場銘柄リスト（NASDAQ・NYSEなど全取引所）"""
    urls = ["https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt",
            "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt"]
    bad_words = ("warrant", "right", " unit", "units", "preferred", "depositary share", "notes due",
                 "debenture", "% ", "acquisition corp", "trust preferred", "subordinated")
    out = {}
    for u in urls:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        text = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
        lines = [l.split("|") for l in text.strip().splitlines()]
        head = lines[0]
        for row in lines[1:]:
            if len(row) != len(head):
                continue
            r = dict(zip(head, row))
            sym = r.get("Symbol") or r.get("ACT Symbol") or ""
            name = r.get("Security Name", "")
            if r.get("ETF") == "Y" or r.get("Test Issue") == "Y":
                continue
            low = name.lower()
            # 米国預託証券（ADR）は残す（TSMなど）。それ以外の優先株・ワラント等は外す
            if any(w in low for w in bad_words) and "american depositary" not in low:
                continue
            if not sym or any(ch in sym for ch in "$^=/ ") or len(sym) > 6:
                continue
            if sym.count(".") > 1:
                continue
            out[sym.replace(".", "-")] = name.split(" - ")[0].strip()
    return out


def download(tickers, period="1y"):
    import yfinance as yf
    data = {}
    for i in range(0, len(tickers), CHUNK):
        part = tickers[i:i + CHUNK]
        for attempt in range(2):
            try:
                raw = yf.download(part, period=period, interval="1d", group_by="ticker",
                                  auto_adjust=True, progress=False, threads=True)
                for t in part:
                    try:
                        df = raw[t][["High", "Low", "Close", "Volume"]].dropna() if len(part) > 1 else raw[["High", "Low", "Close", "Volume"]].dropna()
                        if len(df) >= 60:
                            data[t] = df
                    except Exception:
                        pass
                break
            except Exception as e:
                print(f"  取得エラー（{i}〜）：{e}／再試行")
                time.sleep(5)
        print(f"  {min(i + CHUNK, len(tickers))}/{len(tickers)} 銘柄 取得済み（有効 {len(data)}）")
        time.sleep(1)
    return data


def demo_universe():
    rng = np.random.default_rng(11)
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=260)
    data, names = {}, {}
    for i in range(400):
        t = f"Z{i:03d}"
        drift = rng.normal(0.0004, 0.0015); vol = rng.uniform(0.01, 0.04)
        r = rng.normal(drift, vol, len(idx))
        if i % 25 == 0:  # 横ばい→上抜けの形
            r[-70:-3] = rng.normal(0, 0.006, 67); r[-3:] = 0.05
        c = rng.uniform(3, 200) * np.exp(np.cumsum(r))
        v = rng.integers(2e5, 5e6, len(idx)).astype(float)
        if i % 25 == 0:
            v[-3:] *= 4
        data[t] = pd.DataFrame({"High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": v}, index=idx)
        names[t] = f"架空カンパニー{i:03d}"
    for t in THEMES:
        r = rng.normal(rng.normal(0.0005, 0.001), 0.015, len(idx))
        c = 50 * np.exp(np.cumsum(r))
        data[t] = pd.DataFrame({"High": c, "Low": c, "Close": c, "Volume": 1e6}, index=idx)
    return data, names


# ---------------------------------------------------------------------
def ret(c, n):
    return float(c.iloc[-1] / c.iloc[-1 - n] - 1) if len(c) > n else np.nan


def evaluate(df):
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]
    last = float(c.iloc[-1])
    dv = float((c * v).iloc[-20:].mean())
    if last < MIN_PRICE or dv < MIN_DOLLAR_VOL:
        return None
    ma50, ma150, ma200 = c.rolling(50).mean(), c.rolling(150).mean(), c.rolling(200).mean()
    v50 = float(v.iloc[-51:-1].mean())
    f = {}
    if len(c) >= 220 and not np.isnan(ma200.iloc[-1]):
        lo52, hi52 = float(l.iloc[-252:].min()), float(h.iloc[-252:].max())
        f["template"] = (last > ma50.iloc[-1] > ma150.iloc[-1] > ma200.iloc[-1]
                         and ma200.iloc[-1] > ma200.iloc[-21] and last >= lo52 * 1.3 and last >= hi52 * 0.75)
        f["golden"] = any(ma50.iloc[-k] > ma200.iloc[-k] and ma50.iloc[-k - 1] <= ma200.iloc[-k - 1] for k in range(1, 6))
    else:
        f["template"] = f["golden"] = False
    prev_hi = float(h.iloc[-253:-1].max()) if len(h) > 30 else np.inf
    f["new_high"] = last > prev_hi and float(v.iloc[-1]) >= 1.5 * v50
    base = h.iloc[-64:-1], l.iloc[-64:-1]
    tight = float(base[0].max()) / max(float(base[1].min()), 1e-9) <= 1.35
    f["base_break"] = tight and last > float(base[0].max()) and float(v.iloc[-3:].max()) >= 1.5 * v50
    f["vol_surge"] = float(v.iloc[-5:].mean()) >= 2 * v50 and ret(c, 5) > 0
    return {"close": last, "dv": dv, "r5": ret(c, 5), "r21": ret(c, 21), "r63": ret(c, 63),
            "r126": ret(c, 126), "r252": ret(c, 252), "gap52": last / float(h.iloc[-252:].max()) - 1,
            "vol_x": float(v.iloc[-1]) / v50 if v50 else np.nan, "flags": f}


def add_rs(rows):
    """3・6・12ヶ月の上がり方を全銘柄で順位づけ（0〜99）"""
    df = pd.DataFrame({t: {"r63": r["r63"], "r126": r["r126"], "r252": r["r252"]} for t, r in rows.items()}).T
    score = 0.4 * df["r63"].rank(pct=True) + 0.3 * df["r126"].rank(pct=True) + 0.3 * df["r252"].fillna(df["r126"]).rank(pct=True)
    rs = (score.rank(pct=True) * 99).round()
    for t, r in rows.items():
        r["rs"] = int(rs.get(t, 0)) if not np.isnan(rs.get(t, np.nan)) else 0
        r["flags"]["rs90"] = r["rs"] >= 90
        r["flags"]["rs80"] = 80 <= r["rs"] < 90
        r["score"] = sum(SIG[k][0] for k, on in r["flags"].items() if on)


def enrich(cands, demo):
    if demo:
        for c in cands:
            c.update({"mcap": 5e8 + hash(c["t"]) % 9 * 1e9, "industry": "架空の業種", "sector": "", "revg": 0.25})
        return cands
    import yfinance as yf
    out = []
    for c in cands:
        try:
            inf = yf.Ticker(c["t"]).info or {}
        except Exception:
            inf = {}
        mcap = inf.get("marketCap") or 0
        if mcap and mcap < MIN_MCAP:
            continue
        c.update({"mcap": mcap, "industry": inf.get("industry") or "", "sector": inf.get("sector") or "",
                  "revg": inf.get("revenueGrowth"), "name": inf.get("shortName") or c["name"]})
        out.append(c)
        time.sleep(0.3)
    return out


def translate_list(words):
    """業種名を日本語に（失敗したら英語のまま）"""
    import urllib.parse
    res = {}
    for w in set(x for x in words if x):
        try:
            url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=ja&dt=t&q=" + urllib.parse.quote(w))
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
            res[w] = "".join(s[0] for s in d[0] if s and s[0]).strip()
            time.sleep(0.15)
        except Exception:
            pass
    return res


# ---------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    today = dt.date.today().isoformat()
    t0 = time.time()

    if args.demo:
        data, names = demo_universe()
    else:
        print("[scan 1/4] 全銘柄リストを取得中…")
        names = fetch_universe()
        print(f"  上場銘柄 {len(names)} 件")
        print("[scan 2/4] 株価を取得中…（10分ほどかかります）")
        data = download(sorted(names) + list(THEMES))

    print("[scan 3/4] シグナルを計算中…")
    rows = {}
    for t, df in data.items():
        if t in THEMES:
            continue
        try:
            r = evaluate(df)
        except Exception:
            r = None
        if r:
            r["t"], r["name"] = t, names.get(t, t)
            rows[t] = r
    add_rs(rows)

    # テーマの熱さ
    themes = []
    for t, jp in THEMES.items():
        if t in data:
            c = data[t]["Close"]
            ma50 = c.rolling(50).mean()
            themes.append({"t": t, "name": jp, "r5": ret(c, 5), "r21": ret(c, 21), "r63": ret(c, 63),
                           "above50": bool(c.iloc[-1] > ma50.iloc[-1])})
    if themes:
        tdf = pd.DataFrame(themes)
        tdf["heat"] = (0.5 * tdf["r21"].rank(pct=True) + 0.5 * tdf["r63"].rank(pct=True)) * 100
        themes = tdf.sort_values("heat", ascending=False).to_dict("records")

    # 候補：何かしら「動き始め」のシグナルがあり、相場より強いもの
    pool = [r for r in rows.values()
            if r["rs"] >= 70 and any(r["flags"][k] for k in ("template", "new_high", "base_break", "golden", "vol_surge"))]
    pool.sort(key=lambda r: (-r["score"], -r["rs"]))
    print(f"[scan 4/4] 候補 {len(pool)} 件 → 上位をしぼり込み中…")
    cands = enrich(pool[:TOP_N * 2], args.demo)[:TOP_N]
    jp = {} if args.demo else translate_list([c.get("industry") for c in cands])
    for c in cands:
        c["industry_ja"] = jp.get(c.get("industry"), c.get("industry", ""))
        c["signals"] = [k for k, on in c["flags"].items() if on]

    # 記録（初めて見つかった日と株価、その後の成績）
    try:
        hist = json.load(open(HIST_FILE, encoding="utf-8"))
    except Exception:
        hist = {}
    for c in cands:
        h = hist.get(c["t"])
        if not h:
            hist[c["t"]] = {"first": today, "first_close": c["close"], "name": c["name"],
                            "industry_ja": c["industry_ja"], "count": 1, "last": today}
            c["new"] = True
        else:
            if h.get("last") != today:
                h["count"] = h.get("count", 1) + 1
            h["last"] = today
            c["new"] = False
        c["first"] = hist[c["t"]]["first"]
        c["count"] = hist[c["t"]]["count"]
    record = []
    for t, h in hist.items():
        now = rows.get(t, {}).get("close") or (float(data[t]["Close"].iloc[-1]) if t in data else None)
        if now:
            record.append({"t": t, "name": h.get("name", t), "industry_ja": h.get("industry_ja", ""),
                           "first": h["first"], "first_close": h["first_close"], "close": now,
                           "ret": now / h["first_close"] - 1, "count": h.get("count", 1), "last": h.get("last")})
    record.sort(key=lambda r: r["first"], reverse=True)
    json.dump(hist, open(HIST_FILE, "w", encoding="utf-8"), ensure_ascii=False)

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, (np.floating, float)):
            return None if np.isnan(o) else float(o)
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, np.bool_):
            return bool(o)
        return o

    result = {"date": today, "demo": args.demo, "universe": len(names), "fetched": len(data),
              "passed": len(rows), "pool": len(pool), "seconds": round(time.time() - t0),
              "rules": [{"key": k, "pt": p, "label": l, "desc": d} for k, p, l, d in SIGNALS],
              "filters": {"price": MIN_PRICE, "dollar_vol": MIN_DOLLAR_VOL, "mcap": MIN_MCAP},
              "themes": themes, "candidates": cands, "record": record[:80]}
    json.dump(clean(result), open(RESULT_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"完成：上場{len(names)} → ふるい通過{len(rows)} → 候補{len(pool)} → 掲載{len(cands)}（{result['seconds']}秒）")


if __name__ == "__main__":
    main()
