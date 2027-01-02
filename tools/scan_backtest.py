"""全市場訊號回測：月營收創 12 個月新高、大盤急跌後止穩、個股深度回檔，單獨與組合使用時的後續報酬。

用法（在 repo 根目錄）：
  python tools/scan_backtest.py --mock                       # 模擬資料，不連網
  FINMIND_TOKEN=xxx python tools/scan_backtest.py --sample 50  # 隨機 50 檔試跑，並抽查官方股價格式
  FINMIND_TOKEN=xxx python tools/scan_backtest.py --full       # 全市場；可中斷，重跑會從快取續抓

資料來源
  - 試跑：股價與月營收都用 FinMind（一檔一次請求），另外各抓一天證交所／櫃買中心股價和 FinMind 比對。
  - 全市場：股價用證交所 MI_INDEX 與櫃買中心 otc（一次請求 = 一個市場一天），月營收用 FinMind。

避免偷看未來
  - N 月營收一律到 N+1 月 11 日才視為已知（法定期限是 10 日）。
  - 第 t 日收盤後判斷，第 t+1 日開盤價買進；開盤就漲停鎖死（開=高=低且漲逾 9%）視為買不到，不計入。
  - 假設是從 2025-07 之後的飆股歸納出來的，所以「驗證期」只用 2025-06-30 以前的訊號，這欄才有參考價值。

限制
  - 股價未還原除權息；持有或回看期間有單日 ±10.5% 以上跳動（減資、分割、新上市）的樣本會剔除。
  - 試跑的股票清單來自現存公司，有倖存者偏差；全市場模式用每日行情，包含後來下市的股票。
"""
import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import fetch  # noqa: E402

CACHE = ROOT / "data" / "scan_cache"
OUT = ROOT / "site_scan"
TWSE = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc"
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
COLS = ["open", "high", "low", "close", "volume"]   # volume 單位：股
SPLIT = "2025-06-30"   # 驗證期／探索期分界
COST = 0.585           # 來回成本 %：手續費 0.1425×2 ＋ 證交稅 0.3

# 事先定好的參數；不要看了結果再回頭調
MKT_DROP, MKT_LOOKBACK = -10.0, 10   # 近 10 日內，大盤曾比 60 日高點低 10% 以上
STOCK_DROP = -20.0                   # 個股比 120 日高點低 20% 以上
MIN_VALUE = 1e7                      # 20 日均成交金額至少 1,000 萬元
JUMP = 0.105
STEP = 5                             # 每 5 個交易日取樣一次


class OutOfTime(Exception):
    """時間預算用完；已抓的都在快取裡。"""


# ---------- 官方股價 ----------
def _num(v) -> float:
    s = re.sub(r"[,\s]", "", str(v))
    try:
        return float(s)
    except ValueError:
        return np.nan   # '--'、'除權息' 等


def parse_official(j: dict) -> pd.DataFrame:
    """從證交所／櫃買中心的 JSON 找出有代號、開高低收、成交股數的那張表。找不到就丟例外，不猜欄位位置。"""
    want = {"id": ("證券代號", "代號"), "open": ("開盤價", "開盤"), "high": ("最高價", "最高"),
            "low": ("最低價", "最低"), "close": ("收盤價", "收盤"), "volume": ("成交股數",)}
    for t in j.get("tables") or []:
        fields = [re.sub(r"<[^>]+>|\s", "", str(f)) for f in t.get("fields") or []]
        pos = {}
        for k, names in want.items():
            hit = [i for i, f in enumerate(fields) if re.sub(r"\(.*?\)", "", f) in names]
            if hit:
                pos[k] = hit[0]
        if len(pos) < len(want):
            continue
        df = pd.DataFrame([{k: row[i] for k, i in pos.items()} for row in t.get("data") or []], columns=list(want))
        df["id"] = df["id"].astype(str).str.strip()
        df = df[df["id"].str.fullmatch(r"[1-9]\d{3}")].copy()   # 普通股；排除 ETF、權證、特別股
        for c in COLS:
            df[c] = df[c].map(_num)
        return df.reset_index(drop=True)
    raise ValueError(f"找不到股價表（stat={j.get('stat')!r}，tables={len(j.get('tables') or [])}）")


def official_day(mkt: str, day: str) -> pd.DataFrame:
    if mkt == "twse":
        p = {"date": day.replace("-", ""), "type": "ALLBUT0999", "response": "json"}
        r = requests.get(TWSE, params=p, headers=UA, timeout=40)
    else:
        p = {"date": day.replace("-", "/"), "type": "EW", "response": "json"}
        r = requests.get(TPEX, params=p, headers=UA, timeout=40)
    r.raise_for_status()
    j = r.json()
    got = re.sub(r"\D", "", str(j.get("date") or ""))
    if got and got not in (day.replace("-", ""), str(int(day[:4]) - 1911) + day[5:7] + day[8:]):
        raise ValueError(f"要 {day}，回傳的是 {j.get('date')}")   # 避免把別天的資料存成這天
    df = parse_official(j)
    if df.empty:
        raise ValueError("股價表是空的")
    return df


def load_official(days: list[str], deadline: float, delay: float) -> dict[str, pd.DataFrame]:
    d = CACHE / "price"
    d.mkdir(parents=True, exist_ok=True)
    fails = 0
    for k, day in enumerate(days):
        for mkt in ("twse", "tpex"):
            f = d / f"{day}_{mkt}.csv.gz"
            while not f.exists():
                if time.time() > deadline:
                    raise OutOfTime(f"股價抓到 {day}（{k}/{len(days)} 天）")
                try:
                    _save(official_day(mkt, day), f)
                    fails = 0
                except (requests.RequestException, ValueError) as e:
                    fails += 1
                    print(f"[warn] {mkt} {day}: {e}", flush=True)
                    if fails >= 5:
                        raise RuntimeError("官方股價連續失敗 5 次，可能被擋或格式改了；先停止，不硬抓") from e
                    time.sleep(60 * fails)
                time.sleep(delay)
        if k % 100 == 0:
            print(f"股價 {k}/{len(days)} 天", flush=True)
    parts = [pd.read_csv(d / f"{day}_{m}.csv.gz", dtype={"id": str}).assign(date=day) for day in days for m in ("twse", "tpex")]
    return _wide(pd.concat(parts), days)


def _save(df: pd.DataFrame, f: Path) -> None:
    """先寫暫存檔再改名，中斷時不會留下半個檔案。"""
    tmp = f.with_name("tmp_" + f.name)
    df.to_csv(tmp, index=False)
    tmp.replace(f)


def _wide(df: pd.DataFrame, days: list[str]) -> dict[str, pd.DataFrame]:
    df = df.drop_duplicates(["date", "id"])
    return {c: df.pivot(index="date", columns="id", values=c).reindex(days).astype(float) for c in COLS}


# ---------- FinMind ----------
def finmind(dataset: str, sid: str, start: str, asof: str, token: str | None, deadline: float, delay: float) -> pd.DataFrame:
    """asof 放進快取檔名，避免日後重跑時誤用舊資料。"""
    f = CACHE / dataset / f"{sid or 'ALL'}_{start}_{asof}.csv.gz"
    f.parent.mkdir(parents=True, exist_ok=True)
    while not f.exists():
        if time.time() > deadline:
            raise OutOfTime(f"FinMind {dataset} 抓到 {sid}")
        try:
            df = fetch._get(dataset, sid, start, token)
            _save(df if len(df.columns) else pd.DataFrame(columns=["date"]), f)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code not in (402, 429, 500, 502, 503, 504):
                raise
            print(f"[wait] FinMind {code}，2 分鐘後再試", flush=True)   # 402 = 額度用完
            time.sleep(120)
            continue
        except (requests.ConnectionError, requests.Timeout) as e:
            print(f"[wait] {type(e).__name__}，1 分鐘後再試", flush=True)
            time.sleep(60)
            continue
        time.sleep(delay)
    return pd.read_csv(f, dtype={"stock_id": str})


def load_finmind_prices(ids: list[str], days: list[str], start: str, token, deadline, delay) -> dict[str, pd.DataFrame]:
    parts = []
    for s in ids:
        df = finmind("TaiwanStockPrice", s, start, days[-1], token, deadline, delay)
        if "close" in df and len(df):
            df = df.rename(columns={"max": "high", "min": "low", "Trading_Volume": "volume", "stock_id": "id"})
            parts.append(df.loc[df["close"] > 0, ["date", "id", *COLS]])
    return _wide(pd.concat(parts), days)


def load_revenue(ids: list[str], start: str, asof: str, token, deadline, delay) -> pd.DataFrame:
    """回傳 index=年*12+月、columns=代號 的月營收。"""
    out = {}
    for k, s in enumerate(ids):
        df = finmind("TaiwanStockMonthRevenue", s, start, asof, token, deadline, delay)
        if "revenue" in df and len(df):
            ym = df["revenue_year"].astype(int) * 12 + df["revenue_month"].astype(int)
            out[s] = pd.Series(df["revenue"].astype(float).values, index=ym).groupby(level=0).last()
        if k % 200 == 0:
            print(f"月營收 {k}/{len(ids)} 檔", flush=True)
    r = pd.DataFrame(out)
    return r.reindex(range(int(r.index.min()), int(r.index.max()) + 1))


# ---------- 訊號 ----------
def known_month(day: str) -> int:
    """day 當天已確定公布的最新營收月份。"""
    y, m, d = map(int, day.split("-"))
    return y * 12 + m - (1 if d >= 11 else 2)


def signals(px: dict[str, pd.DataFrame], rev: pd.DataFrame, mkt: pd.Series) -> dict[str, pd.DataFrame]:
    c = px["close"]
    hi = rev == rev.rolling(12, min_periods=12).max()
    hi = hi & (rev > 0)
    a = hi.reindex([known_month(d) for d in c.index]).reindex(columns=c.columns)
    a.index = c.index
    a = a.eq(True)
    mkt = mkt.reindex(c.index)
    dd = (mkt / mkt.rolling(60).max() - 1) * 100
    b = (dd.rolling(MKT_LOOKBACK).min() <= MKT_DROP) & (mkt > mkt.rolling(5).mean())
    b = pd.DataFrame(np.repeat(b.values[:, None], c.shape[1], axis=1), index=c.index, columns=c.columns)
    s = (c / c.rolling(120, min_periods=100).max() - 1) * 100 <= STOCK_DROP
    every = pd.DataFrame(True, index=c.index, columns=c.columns)
    return {"全部股票（基準）": every, "營收創高": a, "大盤急跌止穩": b, "個股回檔": s,
            "營收＋大盤": a & b, "營收＋個股回檔": a & s, "大盤＋個股回檔": b & s, "三項同時": a & b & s}


def eligible(px: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """只看 t 日以前的資料：流動性夠、上市滿約半年、回看期間沒有異常跳動。"""
    c = px["close"]
    val = (c * px["volume"]).rolling(20, min_periods=15).mean()
    jump = c.ffill().pct_change(fill_method=None).abs() > JUMP
    return c.notna() & (val >= MIN_VALUE) & (c.notna().rolling(120).sum() >= 100) & (jump.rolling(120).sum() == 0)


def outcomes(px: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    c, o = px["close"], px["open"]
    cf = c.ffill()           # 停牌／下市後以最後成交價計
    entry = o.shift(-1)
    locked = (o == px["high"]) & (o == px["low"]) & (o / cf.shift() > 1.09)
    entry = entry.mask(locked.shift(-1, fill_value=False))
    jump = (cf.pct_change(fill_method=None).abs() > JUMP).astype(float)
    res = {}
    for n in (20, 60):
        bad = jump.rolling(n).sum().shift(-n) > 0
        res[f"r{n}"] = ((cf.shift(-n) / entry - 1) * 100).mask(bad)
    mx, mn = cf.rolling(60).max().shift(-60), cf.rolling(60).min().shift(-60)
    ok = res["r60"].notna()
    res["double"] = (mx / entry >= 2).astype(float).where(ok)
    res["dd60"] = ((mn / entry - 1) * 100).where(ok)
    return res


def evaluate(px, rev, mkt, start: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    sig, ok, res = signals(px, rev, mkt), eligible(px), outcomes(px)
    days = [d for d in px["close"].index if d >= start][::STEP]
    base = {k: v.loc[days].where(ok.loc[days]) for k, v in res.items()}
    long = pd.DataFrame({k: v.stack(future_stack=True) for k, v in base.items()})
    long.index.names = ["date", "id"]
    for n in (20, 60):
        long[f"x{n}"] = long[f"r{n}"] - long.groupby(level="date")[f"r{n}"].transform("mean")
    for g, s in sig.items():
        long[g] = s.loc[days].stack(future_stack=True).reindex(long.index).astype(bool)
    long = long[long["r20"].notna()].reset_index()
    rows = []
    for period, part in (("驗證期", long[long["date"] <= SPLIT]), ("探索期", long[long["date"] > SPLIT])):
        for g in sig:
            rows.append({"期間": period, "條件": g, **_stats(part[part[g]])})
    return pd.DataFrame(rows), long


def _stats(e: pd.DataFrame) -> dict:
    f = e[e["r60"].notna()]
    lo, hi = _ci(f)
    return {"樣本": len(f), "股票數": f["id"].nunique(), "月份數": f["date"].str[:7].nunique(),
            "20日超額%": e["x20"].mean(), "60日超額%": f["x60"].mean(), "95%下限": lo, "95%上限": hi,
            "60日淨報酬%": f["r60"].mean() - COST, "60日中位數%": f["r60"].median() - COST,
            "贏基準%": (f["x60"] > 0).mean() * 100 if len(f) else np.nan,
            "60日翻倍%": f["double"].mean() * 100, "途中最大跌幅%": f["dd60"].median()}


def _ci(f: pd.DataFrame, n: int = 2000) -> tuple[float, float]:
    """以月份為單位重抽樣：同月的股票會一起漲跌，不能當成獨立樣本。月份太少就不給區間。"""
    g = f.groupby(f["date"].str[:7])["x60"].agg(["sum", "count"]).values
    if len(g) < 6:
        return np.nan, np.nan
    pick = np.random.default_rng(0).integers(0, len(g), (n, len(g)))
    s = g[pick].sum(axis=1)
    return tuple(np.percentile(s[:, 0] / s[:, 1], [2.5, 97.5]))


# ---------- 抽查與模擬 ----------
def probe(px: dict[str, pd.DataFrame], delay: float) -> list[str]:
    """抓一天官方股價，和 FinMind 收盤價比對。全市場模式能不能跑，看這裡。"""
    day = px["close"].dropna(how="all").index[-5]
    ref, out = px["close"].loc[day].dropna(), []
    for mkt in ("twse", "tpex"):
        try:
            df = official_day(mkt, day).set_index("id")["close"]
            both = ref.index.intersection(df.index)
            bad = [s for s in both if not abs(df[s] - ref[s]) < 0.011]
            state = "✅" if len(both) and not bad else "❌"
            out.append(f"{state} {mkt} {day}：{len(df)} 檔，比對 {len(both)} 檔，不符 {len(bad)} 檔 {bad[:5] or ''}")
        except Exception as e:
            out.append(f"❌ {mkt} {day}：{type(e).__name__} {e}")
        time.sleep(delay)
    return out


def mock_data(n_ids: int = 60, effect: float = 0.0):
    rng = np.random.default_rng(7)
    days = pd.bdate_range("2022-01-03", "2026-12-31").strftime("%Y-%m-%d").tolist()
    ids = [str(1101 + i) for i in range(n_ids)]
    yms = range(2021 * 12 + 1, 2026 * 12 + 12)
    rev = pd.DataFrame(np.exp(rng.normal(0.01, 0.15, (len(yms), n_ids)).cumsum(0)) * 1e8, index=yms, columns=ids)
    hi = (rev == rev.rolling(12, min_periods=12).max()).reindex([known_month(d) for d in days]).values
    m = rng.normal(0.0004, 0.012, len(days))
    ret = np.clip(m[:, None] + rng.normal(0, 0.02, (len(days), n_ids)) + effect * np.roll(hi, 1, axis=0), -0.099, 0.099)
    c = pd.DataFrame(50 * np.cumprod(1 + ret, 0), index=days, columns=ids)
    o = c.shift().fillna(50) * (1 + rng.normal(0, 0.003, c.shape))
    px = {"open": o, "close": c, "high": np.maximum(o, c) * 1.003, "low": np.minimum(o, c) * 0.997,
          "volume": pd.DataFrame(1e6, index=days, columns=ids)}
    return px, rev, pd.Series(20000 * np.cumprod(1 + m), index=days)


def report(table: pd.DataFrame, head: list[str]) -> None:
    OUT.mkdir(exist_ok=True)
    table.round(2).to_csv(OUT / "summary.csv", index=False, encoding="utf-8-sig")
    t = table.copy()
    for c in t.columns[5:]:
        t[c] = t[c].map(lambda v: "—" if pd.isna(v) else f"{v:.1f}")
    md = ["## 全市場訊號回測", *[f"- {h}" for h in head], ""]
    for p, g in t.groupby("期間", sort=False):
        g = g.drop(columns="期間")
        md += [f"### {p}（{'≤' if p == '驗證期' else '>'} {SPLIT}）", "", "|" + "|".join(g.columns) + "|",
               "|" + "---|" * len(g.columns), *["|" + "|".join(map(str, r)) + "|" for r in g.values], ""]
    md += ["- 超額 = 減去同一天所有合格股票的平均報酬；95% 區間跨過 0 代表還分不出是不是運氣。",
           "- 先看驗證期。探索期是找出這些條件的資料，好看是應該的。月份數少於 6 不給區間。",
           "- 「大盤急跌止穩」單獨用時超額必為 0：同一天所有股票都符合，請改看 60 日淨報酬。",
           "- 這是歷史統計，不構成投資建議。"]
    text = "\n".join(md)
    (OUT / "summary.md").write_text(text, encoding="utf-8")
    print(text)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--mock", action="store_true")
    g.add_argument("--sample", type=int, metavar="N")
    g.add_argument("--full", action="store_true")
    ap.add_argument("--start", default="2022-01-01", help="第一個訊號日；會自動多抓一年暖身資料")
    ap.add_argument("--end", default=None, help="預設：昨天")
    ap.add_argument("--max-minutes", type=float, default=320)
    ap.add_argument("--finmind-delay", type=float, default=None, help="預設：試跑 1 秒，全市場 8 秒（留額度給晨報）")
    args = ap.parse_args()

    if args.mock:
        px, rev, mkt = mock_data()
        table, _ = evaluate(px, rev, mkt, "2022-07-01")
        report(table, ["模擬資料，數字沒有意義"])
        return 0

    dt.date.fromisoformat(args.start)
    deadline = time.time() + args.max_minutes * 60
    token = os.getenv("FINMIND_TOKEN") or None
    end = args.end or (dt.date.today() - dt.timedelta(days=1)).isoformat()
    warm = f"{int(args.start[:4]) - 1}-{args.start[5:]}"
    rev_start = f"{int(args.start[:4]) - 2}-01-01"
    delay = args.finmind_delay if args.finmind_delay is not None else (8.0 if args.full else 1.0)
    try:
        # 不用 market.fetch_taiex：它失敗時改抓 Yahoo 近 3 個月，長度不夠回測
        tx = finmind("TaiwanStockPrice", "TAIEX", warm, end, token, deadline, delay)
    except OutOfTime as e:
        print(f"[error] 抓不到加權指數：{e}")
        return 1
    mkt = pd.Series(tx["close"].astype(float).values, index=tx["date"].astype(str))
    mkt = mkt[(mkt.index >= warm) & (mkt.index <= end) & (mkt > 0)]
    if mkt.empty or mkt.index[0] > f"{warm[:7]}-28":
        print(f"[error] 加權指數資料不完整（從 {mkt.index[0] if len(mkt) else '無'} 開始）；請稍後重跑")
        return 1
    days = mkt.index.tolist()
    head = [f"訊號期間 {args.start} ～ {end}"]
    try:
        if args.full:
            px = load_official(days, deadline, 3.5)
            # 只抓曾經達到流動性門檻的股票，省 FinMind 額度
            ids = px["close"].columns[eligible(px).any()].tolist()
            px = {k: v[ids] for k, v in px.items()}
            head.append(f"全市場 {len(ids)} 檔（曾達流動性門檻，含已下市）")
        else:
            info = finmind("TaiwanStockInfo", "", "2000-01-01", end[:7], token, deadline, delay)
            info = info[info["type"].isin(["twse", "tpex"]) & info["stock_id"].str.fullmatch(r"[1-9]\d{3}")]
            pool = sorted(info["stock_id"].unique())
            ids = sorted(np.random.default_rng(1).choice(pool, min(args.sample, len(pool)), replace=False))
            px = load_finmind_prices(ids, days, warm, token, deadline, delay)
            ids = px["close"].columns.tolist()
            head.append(f"試跑：隨機 {len(ids)} 檔，只用來確認流程，結論不可靠")
            head += ["官方股價抽查 " + s for s in probe(px, 3.5)]
        rev = load_revenue(ids, rev_start, end[:7], token, deadline, delay)
    except OutOfTime as e:
        msg = f"時間到，{e}；已存快取，請用同樣設定再跑一次續抓"
        print(msg)
        if os.getenv("GITHUB_STEP_SUMMARY"):
            Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(f"⏳ {msg}\n", encoding="utf-8")
        return 0
    table, _ = evaluate(px, rev, mkt, args.start)
    report(table, head)
    return 0


if __name__ == "__main__":
    sys.exit(main())
