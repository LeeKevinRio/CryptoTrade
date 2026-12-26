"""日線長期順勢 —— 一年只交易十幾次、抓數個月的大行情（與先前 1h 級別的順勢不同假設）

事先定好的流程（跑之前寫死，不看結果再改）：
    規則 12 組（只用收盤價，第 t 天收盤決定、第 t+1 天起生效）：
      donchian  收盤創 N 日新高做多（ls 模式：創 N 日新低做空）；收盤跌破 N/2 日低點出場
                N ∈ {20, 55, 100} × 模式 {long 只做多, ls 多空}
      sma       收盤 > N 日均線持多；ls 模式下 < 均線持空、long 模式下空手
                N ∈ {50, 100, 200} × 模式 {long, ls}
    成本：倉位變動扣 0.04%（單邊 taker）；持倉期間多單付、空單收資金費（官方歷史費率）
    開發：BTC、ETH 等權組合 → 依上線關卡選組（過關項數多者，平手比 t 值）
    確認：8 個 2019~2020 就上市的老牌幣（開發時不碰），只驗被選中的那一組（n_trials=1）
    評估單位：組合月報酬（樣本門檻 60 個月；期間穩定看「年」）；並與買進持有比較

    python -m backtest.daily_trend --out reports/daily-trend.md
"""

import argparse
import itertools
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.validation import Criteria, Trade, gate, leverage_table

FEE = 0.04 / 100
DEV = ["BTCUSDT", "ETHUSDT"]
HOLDOUT = ["BNBUSDT", "XRPUSDT", "ADAUSDT", "LTCUSDT", "LINKUSDT", "DOGEUSDT", "BCHUSDT", "ETCUSDT"]
RULES = ([{"kind": "donchian", "n": n, "mode": m} for n, m in itertools.product((20, 55, 100), ("long", "ls"))]
         + [{"kind": "sma", "n": n, "mode": m} for n, m in itertools.product((50, 100, 200), ("long", "ls"))])
MONTHLY_CRITERIA = Criteria(min_trades=60)


def rule_name(r: dict) -> str:
    return f"{r['kind']}{r['n']}_{r['mode']}"


def positions(close: pd.Series, rule: dict) -> np.ndarray:
    """第 t 天收盤後的持倉（+1 / 0 / -1），只用 ≤ t 的收盤價"""
    c = close.to_numpy(float)
    n = rule["n"]
    pos = np.zeros(len(c))
    if rule["kind"] == "sma":
        sma = close.rolling(n, min_periods=n).mean().to_numpy(float)
        valid = np.isfinite(sma)
        pos[valid & (c > sma)] = 1
        if rule["mode"] == "ls":
            pos[valid & (c < sma)] = -1
        return pos
    hi = close.rolling(n, min_periods=n).max().shift(1).to_numpy(float)
    lo = close.rolling(n, min_periods=n).min().shift(1).to_numpy(float)
    m = max(2, n // 2)
    ex_lo = close.rolling(m, min_periods=m).min().shift(1).to_numpy(float)
    ex_hi = close.rolling(m, min_periods=m).max().shift(1).to_numpy(float)
    cur = 0
    for t in range(len(c)):
        if not np.isfinite(c[t]):
            cur = 0
        elif cur == 1 and np.isfinite(ex_lo[t]) and c[t] < ex_lo[t]:
            cur = 0
        elif cur == -1 and np.isfinite(ex_hi[t]) and c[t] > ex_hi[t]:
            cur = 0
        if cur == 0 and np.isfinite(hi[t]) and c[t] > hi[t]:
            cur = 1
        elif cur == 0 and rule["mode"] == "ls" and np.isfinite(lo[t]) and c[t] < lo[t]:
            cur = -1
        pos[t] = cur
    return pos


def daily_returns(close: pd.Series, funding: pd.Series, rule: dict) -> pd.Series:
    """策略日報酬：昨天收盤的持倉 × 今天漲跌 − 換倉手續費 − 持倉資金費"""
    pos = positions(close, rule)
    prev = np.concatenate([[0.0], pos[:-1]])
    ret = close.pct_change().fillna(0.0).to_numpy(float)
    fund = funding.reindex(close.index).fillna(0.0).to_numpy(float)
    turn = np.abs(pos - prev)
    r = prev * ret - turn * FEE - prev * fund
    return pd.Series(r, index=close.index)


@dataclass
class Result:
    monthly: pd.Series           # 組合月報酬（小數）
    contrib: dict                # 各幣累計貢獻（%）
    daily: pd.Series             # 組合日報酬


def portfolio(closes: pd.DataFrame, funding: pd.DataFrame, rule: dict | None) -> Result:
    """等權組合；rule=None → 買進持有（同樣扣持倉資金費，對照組）"""
    cols, rets = [], []
    for s in closes.columns:
        c = closes[s].dropna()
        if len(c) < 30:
            continue
        f = funding[s] if s in funding else pd.Series(0.0, index=c.index)
        if rule is None:
            r = c.pct_change().fillna(0.0) - f.reindex(c.index).fillna(0.0)
        else:
            r = daily_returns(c, f, rule)
        cols.append(s)
        rets.append(r)
    panel = pd.concat(rets, axis=1, keys=cols).sort_index()
    daily = panel.mean(axis=1, skipna=True).fillna(0.0)        # 當天有資料的幣等權
    monthly = (1 + daily).groupby(daily.index.to_period("M")).prod() - 1
    w = panel.notna().div(panel.notna().sum(axis=1), axis=0)
    contrib = (panel.fillna(0.0) * w).sum() * 100
    return Result(monthly, {k: float(v) for k, v in contrib.items()}, daily)


def _stats(res: Result) -> str:
    m = res.monthly.to_numpy()
    eq = np.cumprod(1 + res.daily.to_numpy())
    dd = 1 - eq / np.maximum.accumulate(eq)
    years = len(res.daily) / 365
    cagr = eq[-1] ** (1 / years) - 1 if years > 0 and eq[-1] > 0 else -1
    sharpe = m.mean() / m.std(ddof=1) * np.sqrt(12) if m.std(ddof=1) > 0 else 0
    return (f"{len(m)} 個月 | 月勝率 {np.mean(m > 0)*100:.0f}% | 年化 {cagr*100:+.1f}% | "
            f"最大回撤 {dd.max()*100:.1f}% | 夏普 {sharpe:.2f} | 累計 {(eq[-1]-1)*100:+.0f}%")


def _trades(res: Result) -> list[Trade]:
    return [Trade("PORT", str(p.year), float(r) * 100) for p, r in res.monthly.items()]


def report(closes: pd.DataFrame, funding: pd.DataFrame) -> str:
    dev_c, dev_f = closes[[s for s in DEV if s in closes]], funding
    ho = [s for s in HOLDOUT if s in closes]
    L = ["# 日線長期順勢驗證", "",
         "事先定好的規則：只看開發組（BTC、ETH）選規則（過關項數多者，平手比 t 值）；"
         "確認組只驗被選中者。評估單位＝組合月報酬；期間穩定看年。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}", "",
         "## 開發組（BTC、ETH）", "```",
         f"  買進持有        {_stats(portfolio(dev_c, dev_f, None))}"]
    scored = []
    for r in RULES:
        res = portfolio(dev_c, dev_f, r)
        g = gate(_trades(res), len(RULES), MONTHLY_CRITERIA, symbol_contrib=res.contrib)
        passes = sum(ok for _, ok, _ in g.checks)
        scored.append((passes, g.stats.get("t", 0.0), rule_name(r), r))
        L.append(f"  {rule_name(r):<15} {_stats(res)} | 過關 {passes}/7 | t {g.stats.get('t', 0):+.2f}")
    L.append("```")
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best = scored[0]
    L += ["", f"→ 開發組選出：**{best[2]}**（過關 {best[0]}/7，t {best[1]:+.2f}）", ""]

    ho_c = closes[ho]
    bh, pick = portfolio(ho_c, funding, None), portfolio(ho_c, funding, best[3])
    g = gate(_trades(pick), 1, MONTHLY_CRITERIA, symbol_contrib=pick.contrib)
    L += [f"## 確認組（開發時沒用過）：{' '.join(ho)}", "```",
          f"  買進持有        {_stats(bh)}",
          f"  {best[2]:<15} {_stats(pick)}", "", g.render(), "```", "",
          "### 槓桿蒙地卡羅（確認組月報酬，24 個月，起始 500 U，全額倉位）", "```",
          leverage_table(list(pick.monthly.to_numpy() * 100), 100, leverages=(1, 2, 3), n_trades=24),
          "```"]
    return "\n".join(L)


CHOSEN = {"kind": "sma", "n": 50, "mode": "long"}     # 2026-10-21 開發組選出、確認組 t=1.83 未過
NEIGHBORS = [30, 40, 45, 50, 55, 60, 70]


def robustness_report(closes_2020: pd.DataFrame, funding_2020: pd.DataFrame,
                      spot_2017: pd.DataFrame) -> str:
    """不再選參數，只檢查已選中的 sma50_long 是否穩健：
    ① 時間留出：2017-08 ~ 2019-12 現貨（開發時完全沒用過，含 2018 年 -80% 熊市），規則不改
    ② 參數敏感度：均線 30~70 天，若只有 50 天才好 → 巧合"""
    L = ["# 日線 50 均線策略：穩健度檢查", "",
         "不重新選參數；檢查 2026-10-21 選出的 sma50_long（只做多、1 倍）。", ""]
    zero = pd.DataFrame(0.0, index=spot_2017.index, columns=spot_2017.columns)
    bh, pick = portfolio(spot_2017, zero, None), portfolio(spot_2017, zero, CHOSEN)
    g = gate(_trades(pick), 1, Criteria(min_trades=24), symbol_contrib=pick.contrib)
    L += ["## ① 時間留出：2017-08 ~ 2019-12（現貨，開發時沒用過）",
          f"標的：{' '.join(spot_2017.columns)}（各幣上市日不同，當天有資料者等權）", "```",
          f"  買進持有        {_stats(bh)}",
          f"  sma50_long      {_stats(pick)}", "",
          "  逐年（組合報酬）"]
    for y in sorted({d.year for d in pick.daily.index}):
        sel = pick.daily.index.year == y
        a = (1 + pick.daily[sel]).prod() - 1
        b = (1 + bh.daily[bh.daily.index.year == y]).prod() - 1
        L.append(f"    {y}  策略 {a*100:+7.1f}%   買進持有 {b*100:+7.1f}%")
    L += ["", g.render(), "```", ""]

    L += ["## ② 參數敏感度：均線天數 30~70（2020~2026 合約，全部 10 個幣）", "```"]
    bh20 = portfolio(closes_2020, funding_2020, None)
    L.append(f"  買進持有        {_stats(bh20)}")
    for n in NEIGHBORS:
        r = portfolio(closes_2020, funding_2020, {"kind": "sma", "n": n, "mode": "long"})
        L.append(f"  {f'sma{n}_long':<15} {_stats(r)}")
    L.append("```")
    return "\n".join(L)


TOPN_CRITERIA = Criteria(min_trades=36)


def topn_universe(closes: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                  window: int = 30, min_age: int = 90,
                  max_rise: float | None = None, max_drop: float | None = None) -> pd.DataFrame:
    """第 t 天的成交量前 N 名（point-in-time）：上市滿 min_age 天者中，過去 window 天平均成交額排名。
    max_rise／max_drop：過去 30 天漲幅超過 max_rise 或跌幅超過 |max_drop| 的幣當天不列入（與實盤 exclude_hyped 一致）"""
    age = closes.notna().cumsum()
    ok = age >= min_age
    if max_rise is not None or max_drop is not None:
        chg = closes / closes.shift(30) - 1
        if max_rise is not None:
            ok &= ~(chg > max_rise)
        if max_drop is not None:
            ok &= ~(chg < max_drop)
    avg = qvol.rolling(window, min_periods=window).mean().where(ok)
    return avg.rank(axis=1, ascending=False, method="first") <= top_n


@dataclass
class TopNResult(Result):
    entries_per_week: float
    avg_held: float
    max_held: int
    long_pct: float = 0.0             # 多單合計貢獻（%）
    short_pct: float = 0.0            # 空單合計貢獻（%）
    short_trades: int = 0
    short_up50: int = 0               # 空單期間收盤曾比進場價高 50% 以上的次數
    short_up90: int = 0               # 高 90% 以上（1 倍逐倉空單約在此被強平；只看收盤，盤中更早）
    tp_exits: int = 0                 # 停利出場次數
    sl_exits: int = 0                 # 停損出場次數
    liquidations: int = 0             # 逐倉強平次數（lev > 1）
    adds: int = 0                     # 加碼次數


def topn_sma(closes: pd.DataFrame, funding: pd.DataFrame, uni: pd.DataFrame,
             top_n: int, sma_days: int = 50, mode: str = "long",
             tp: float | None = None, tp_sides: str = "short",
             sl: float | None = None, lev: float = 1.0, tp_lock: bool = True,
             tp_cooldown: int | None = None, tp_reentry_drop: float | None = None,
             add_at: float | None = None, add_sides: str = "short") -> TopNResult:
    """與實盤一致：每幣固定 1/top_n 資金；收盤站上均線且當天在前 N 名 → 買進；
    已持有者不論是否掉出前 N 名，收盤跌破均線才賣（掉出名單不強制賣）。
    mode="ls"：另外在收盤跌破均線且當天在前 N 名時做空，收盤站回均線才回補（同日可多翻空）。
    tp：收盤獲利達 tp（例 0.2＝20%）就停利出場；停利後同方向不再進場，要等收盤回到均線另一側
        （空單：站回均線；多單：跌破均線）之後才重新允許。tp_sides："short" 只對空單、"both" 多空都停利
    sl：收盤虧損達 sl 就停損出場（多空都適用），之後同樣要等收盤回到均線另一側才允許同方向再進場
    lev：槓桿（每幣名目 = lev / top_n）；lev > 1 時，收盤逆向達 0.9 / lev 視為逐倉強平出場
    tp_lock=False：停利後不等待，當天條件仍成立就以收盤價重新進場（多付一次平倉＋開倉手續費，
        停損／再次停利改從新的進場價起算）
    tp_cooldown：空單停利後滿這麼多天，就提前解除等待（仍須在均線下、在名單內才會再空）
    tp_reentry_drop：空單停利後，收盤比停利當天收盤再低這個比例（例 0.1＝10%）就提前解除等待
        兩者都只作用於「停利」留下的等待；停損的等待不變
    add_at：持倉收盤獲利達此比例（例 0.1＝10%）時加碼一次，加同樣金額（部位變 2 倍），每張單最多一次；
        進場價改為兩次的數量加權平均（等金額加碼＝調和平均），停利／停損／強平都從平均價起算。
        add_sides："short" 只有空單加碼、"both" 多空都加碼"""
    c = closes.to_numpy(float)
    sma = closes.rolling(sma_days, min_periods=sma_days).mean().to_numpy(float)
    u = uni.reindex_like(closes).fillna(False).to_numpy(bool)
    T, N = c.shape
    held = np.zeros((T, N))
    cur = np.zeros(N)
    entries = 0
    entry_px = np.full(N, np.nan)
    worst = np.zeros(N)
    shorts = up50 = up90 = tp_exits = sl_exits = liqs = 0
    lock_short, lock_long = np.zeros(N, bool), np.zeros(N, bool)
    extra_turn = np.zeros((T, N))                                           # 停利後同日重新進場的額外換手
    size, adds = np.ones(N), 0                                              # 部位倍數（加碼後為 2）
    tp_wait = np.zeros(N, bool)                                             # 目前的空單等待是停利留下的
    tp_day, tp_px = np.zeros(N), np.full(N, np.nan)
    for t in range(T):
        fin = np.isfinite(c[t])
        ok = fin & np.isfinite(sma[t])
        above = ok & (c[t] > sma[t])
        below = ok & (c[t] < sma[t])
        if mode == "ls":
            sh = (cur == -1) & fin
            worst[sh] = np.maximum(worst[sh], c[t][sh] / entry_px[sh])
        exit_long = (cur == 1) & (~fin | (ok & ~above))                     # 跌破均線（或下市）→ 賣
        exit_short = (cur == -1) & (~fin | (ok & ~below))                   # 站回均線（或下市）→ 回補
        lock_short &= below                                                 # 收盤回到均線上（或等於）→ 解除
        lock_long &= above
        if tp_cooldown or tp_reentry_drop:
            early = np.zeros(N, bool)
            if tp_cooldown:
                early |= tp_wait & (t - tp_day >= tp_cooldown)
            if tp_reentry_drop:
                with np.errstate(invalid="ignore"):
                    early |= tp_wait & fin & (c[t] <= tp_px * (1 - tp_reentry_drop))
            lock_short &= ~early
            tp_wait &= lock_short
        if tp:
            with np.errstate(invalid="ignore"):
                tp_s = (cur == -1) & below & (c[t] <= entry_px * (1 - tp))
                tp_l = ((cur == 1) & above & (c[t] >= entry_px * (1 + tp))
                        if tp_sides == "both" else np.zeros(N, bool))
            tp_exits += int(tp_s.sum()) + int(tp_l.sum())
            if tp_lock:
                lock_short |= tp_s
                lock_long |= tp_l
                tp_wait |= tp_s
                tp_day = np.where(tp_s, t, tp_day)
                tp_px = np.where(tp_s, c[t], tp_px)
            exit_short |= tp_s
            exit_long |= tp_l
        if sl or lev > 1:
            with np.errstate(invalid="ignore"):
                adv_s = np.where(cur == -1, c[t] / entry_px - 1, 0.0)       # 空單逆向幅度
                adv_l = np.where(cur == 1, 1 - c[t] / entry_px, 0.0)        # 多單逆向幅度
            adv_s, adv_l = np.nan_to_num(adv_s), np.nan_to_num(adv_l)
            liq_s = (adv_s >= 0.9 / lev) if lev > 1 else np.zeros(N, bool)
            liq_l = (adv_l >= 0.9 / lev) if lev > 1 else np.zeros(N, bool)
            sl_s = (adv_s >= sl) if sl else np.zeros(N, bool)
            sl_l = (adv_l >= sl) if sl else np.zeros(N, bool)
            liqs += int((liq_s & ~sl_s).sum()) + int((liq_l & ~sl_l).sum())
            sl_exits += int(sl_s.sum()) + int(sl_l.sum())
            lock_short |= (sl_s | liq_s) & below
            lock_long |= (sl_l | liq_l) & above
            tp_wait &= ~(sl_s | liq_s)
            exit_short |= sl_s | liq_s
            exit_long |= sl_l | liq_l
        for j in np.where(exit_short)[0]:
            up50 += worst[j] >= 1.5
            up90 += worst[j] >= 1.9
        cur = np.where(exit_long | exit_short, 0.0, cur)
        buy = (cur == 0) & above & u[t] & ~lock_long
        sell = (cur == 0) & below & u[t] & ~lock_short if mode == "ls" else np.zeros(N, bool)
        entries += int(buy.sum()) + int(sell.sum())
        shorts += int(sell.sum())
        entry_px = np.where(buy | sell, c[t], entry_px)
        worst = np.where(sell, 1.0, worst)
        if add_at:
            with np.errstate(invalid="ignore", divide="ignore"):
                gain = np.where(cur == -1, 1 - c[t] / entry_px, np.where(cur == 1, c[t] / entry_px - 1, 0.0))
                can = (size == 1) & fin & (np.nan_to_num(gain) >= add_at)
                can &= (cur == -1) | ((cur == 1) if add_sides == "both" else False)
                entry_px = np.where(can, 2 / (1 / entry_px + 1 / c[t]), entry_px)
            size = np.where(can, 2.0, size)
            adds += int(can.sum())
        size = np.where(buy | sell | (cur == 0), 1.0, size)                   # 新倉／空手：倍數歸 1
        cur = np.where(buy, 1.0, np.where(sell, -1.0, cur))
        if tp and not tp_lock:
            extra_turn[t] = 2.0 * ((tp_s & sell) | (tp_l & buy))
        held[t] = cur * size
    for j in np.where(cur == -1)[0]:                                          # 期末仍持有的空單
        up50 += worst[j] >= 1.5
        up90 += worst[j] >= 1.9
    prev = np.vstack([np.zeros(N), held[:-1]])
    ret = np.nan_to_num(closes.pct_change().to_numpy(float), nan=0.0, posinf=0.0, neginf=0.0)
    fund = np.nan_to_num(funding.reindex_like(closes).to_numpy(float), nan=0.0)
    w = lev / top_n
    per = w * (prev * ret - (np.abs(held - prev) + extra_turn) * FEE - prev * fund)
    daily = pd.Series(per.sum(axis=1), index=closes.index)
    monthly = (1 + daily).groupby(daily.index.to_period("M")).prod() - 1
    contrib = {s: float(v) * 100 for s, v in zip(closes.columns, per.sum(axis=0))}
    weeks = max(1.0, T / 7)
    side = np.where(prev != 0, prev, held)                                    # 換倉手續費算給新方向
    exposure = np.abs(held).sum(axis=1)
    return TopNResult(monthly, contrib, daily, entries / weeks, float(exposure.mean()), int(exposure.max()),
                      float(per[side > 0].sum() * 100), float(per[side < 0].sum() * 100),
                      shorts, int(up50), int(up90), tp_exits, sl_exits, liqs, adds)


def topn_buy_hold(closes: pd.DataFrame, funding: pd.DataFrame, uni: pd.DataFrame, top_n: int) -> Result:
    """對照組：每天等權持有當天的前 N 名（名單變動時換倉，扣手續費與資金費）"""
    u = uni.reindex_like(closes).fillna(False).to_numpy(float)
    prev = np.vstack([np.zeros(u.shape[1]), u[:-1]])
    ret = np.nan_to_num(closes.pct_change().to_numpy(float), nan=0.0, posinf=0.0, neginf=0.0)
    fund = np.nan_to_num(funding.reindex_like(closes).to_numpy(float), nan=0.0)
    per = (prev * ret - np.abs(u - prev) * FEE - prev * fund) / top_n
    daily = pd.Series(per.sum(axis=1), index=closes.index)
    monthly = (1 + daily).groupby(daily.index.to_period("M")).prod() - 1
    return Result(monthly, {s: float(v) * 100 for s, v in zip(closes.columns, per.sum(axis=0))}, daily)


def topn_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int) -> str:
    """不選參數：sma50_long 原封不動，只把標的從 BTC/ETH 換成每天的成交量前 N 名"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()                       # 第一天有完整排名
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    pick, bh = topn_sma(closes, funding, uni, top_n), topn_buy_hold(closes, funding, uni, top_n)
    dev = [s for s in DEV if s in closes]
    base = portfolio(closes[dev], funding, CHOSEN)
    g = gate(_trades(pick), 1, TOPN_CRITERIA, symbol_contrib=pick.contrib)
    top_contrib = sorted(pick.contrib.items(), key=lambda kv: kv[1], reverse=True)
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（point-in-time）", "",
         f"規則不變（sma50_long、只做多、1 倍）；每天只用當時過去 30 天成交額選前 {top_n} 名（上市滿 90 天），"
         f"每幣固定 1/{top_n} 資金；掉出名單的持倉照樣等跌破均線才賣（與實盤一致）。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣"
         "（當前成交量前 100 名 → 已下市的幣不在池內，結果偏樂觀）", "", "```",
         f"  前{top_n}名 買進持有   {_stats(bh)}",
         f"  前{top_n}名 sma50      {_stats(pick)}",
         f"  BTC/ETH sma50     {_stats(base)}（同期間對照）", "",
         f"  交易頻率：平均每週買進 {pick.entries_per_week:.1f} 次；平均同時持有 {pick.avg_held:.1f} 個幣，"
         f"最多 {pick.max_held} 個（每個 1/{top_n} 資金 → 最多需 {pick.max_held / top_n * 100:.0f}% 資金）", "",
         "  逐年（組合報酬）"]
    for y in sorted({d.year for d in pick.daily.index}):
        a = (1 + pick.daily[pick.daily.index.year == y]).prod() - 1
        b = (1 + bh.daily[bh.daily.index.year == y]).prod() - 1
        c = (1 + base.daily[base.daily.index.year == y]).prod() - 1
        L.append(f"    {y}  前{top_n} sma50 {a*100:+7.1f}%   前{top_n} 買進持有 {b*100:+7.1f}%   BTC/ETH sma50 {c*100:+7.1f}%")
    L += ["", "  貢獻最多／最少的幣：" + "、".join(f"{s} {v:+.0f}%" for s, v in top_contrib[:5])
          + " ｜ " + "、".join(f"{s} {v:+.0f}%" for s, v in top_contrib[-5:]), "", g.render(), "```"]
    return "\n".join(L)


def topn_ls_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int) -> str:
    """事先定好：同一份 point-in-time 名單、同成本，只比「只做多」與「多空都做」；
    多空版要上線必須：過上線關卡（n_trials=2）且年化、最大回撤、夏普都優於只做多"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    lo = topn_sma(closes, funding, uni, top_n, mode="long")
    ls = topn_sma(closes, funding, uni, top_n, mode="ls")
    bh = topn_buy_hold(closes, funding, uni, top_n)
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名：只做多 vs 多空都做", "",
         "事先定好的規則：多空版＝收盤跌破均線且當天在前 N 名 → 做空，收盤站回均線才回補（站上均線照樣做多）；"
         f"每幣 1/{top_n} 資金、1 倍，空單照實收付資金費。要改用多空版，必須過上線關卡（2 組試驗校正）"
         "且年化、最大回撤、夏普三項都優於只做多。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣"
         "（當前成交量前 100 名 → 已下市的幣不在池內：對多單偏樂觀，對空單偏不利 —— 例如 LUNA 崩盤時的空單獲利不在內）",
         "", "```",
         f"  前{top_n}名 買進持有   {_stats(bh)}",
         f"  只做多            {_stats(lo)}",
         f"  多空都做          {_stats(ls)}", "",
         f"  多空版拆解：多單合計 {ls.long_pct:+.0f}%、空單合計 {ls.short_pct:+.0f}%（單利加總）；"
         f"做空 {ls.short_trades} 次，其中收盤曾比進場價高 50% 以上 {ls.short_up50} 次、高 90% 以上 {ls.short_up90} 次"
         "（1 倍逐倉空單約在 +90~100% 被強平）",
         f"  交易頻率：只做多每週 {lo.entries_per_week:.1f} 次、多空都做每週 {ls.entries_per_week:.1f} 次", "",
         "  逐年（組合報酬）"]
    for y in sorted({d.year for d in ls.daily.index}):
        sel = ls.daily.index.year == y
        a, b = (1 + lo.daily[sel]).prod() - 1, (1 + ls.daily[sel]).prod() - 1
        L.append(f"    {y}  只做多 {a*100:+7.1f}%   多空都做 {b*100:+7.1f}%")
    L += ["", "  多空都做 —— 上線關卡", gate(_trades(ls), 2, TOPN_CRITERIA, symbol_contrib=ls.contrib).render(), "```"]
    return "\n".join(L)


def _metrics(res: Result) -> tuple[float, float, float]:
    """(年化, 最大回撤, 夏普)"""
    m = res.monthly.to_numpy()
    eq = np.cumprod(1 + res.daily.to_numpy())
    dd = (1 - eq / np.maximum.accumulate(eq)).max()
    years = len(res.daily) / 365
    cagr = eq[-1] ** (1 / years) - 1 if years > 0 and eq[-1] > 0 else -1.0
    sharpe = m.mean() / m.std(ddof=1) * np.sqrt(12) if m.std(ddof=1) > 0 else 0.0
    return float(cagr), float(dd), float(sharpe)


TP_VARIANTS = [("空單停利 20%", 0.20, "short"), ("空單停利 30%", 0.30, "short"),
               ("多空都停利 20%", 0.20, "both"), ("多空都停利 30%", 0.30, "both")]


def topn_tp_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int) -> str:
    """事先定好：多空版加「收盤獲利達 X% 就停利」4 種，與不停利比較；
    要採用必須年化、最大回撤、夏普三項都優於不停利"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    base = topn_sma(closes, funding, uni, top_n, mode="ls")
    lo = topn_sma(closes, funding, uni, top_n, mode="long")
    b_cagr, b_dd, b_sh = _metrics(base)
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：要不要加停利", "",
         "事先定好的規則：收盤獲利達 X% 就停利出場；停利後同方向不再進場，要等收盤回到均線另一側才重新允許。"
         "4 種版本（空單 20%／30%、多空都 20%／30%）與「不停利」比較；"
         "要採用必須年化、最大回撤、夏普三項都優於不停利。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```",
         f"  只做多（參考）      {_stats(lo)}",
         f"  多空不停利（現行）  {_stats(base)}"]
    scored = []
    for name, tp, sides in TP_VARIANTS:
        r = topn_sma(closes, funding, uni, top_n, mode="ls", tp=tp, tp_sides=sides)
        cagr, dd, sh = _metrics(r)
        better = (cagr > b_cagr) + (dd < b_dd) + (sh > b_sh)
        scored.append((better, sh, name, r))
        L.append(f"  {name:<14} {_stats(r)} | 停利 {r.tp_exits} 次 | 三項中 {better} 項優於不停利")
    L.append("")
    L.append("  逐年（組合報酬）")
    years = sorted({d.year for d in base.daily.index})
    for y in years:
        sel = base.daily.index.year == y
        row = f"    {y}  不停利 {((1 + base.daily[sel]).prod() - 1) * 100:+7.1f}%"
        for _, _, name, r in sorted(scored, key=lambda x: TP_VARIANTS.index(next(v for v in TP_VARIANTS if v[0] == x[2]))):
            row += f"   {name} {((1 + r.daily[sel]).prod() - 1) * 100:+7.1f}%"
        L.append(row)
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best = scored[0]
    L += ["", f"  最好的一組：{best[2]}（三項中 {best[0]} 項優於不停利）—— 上線關卡（4 組試驗校正）",
          gate(_trades(best[3]), len(TP_VARIANTS), TOPN_CRITERIA, symbol_contrib=best[3].contrib).render(), "```"]
    return "\n".join(L)


SL_VARIANTS = [("停損 10%", 0.10), ("停損 15%", 0.15), ("停損 20%", 0.20)]


def topn_sl_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                   lev: float = 2.0, tp: float = 0.20) -> str:
    """事先定好：多空、空單停利 20%（已驗證）、槓桿 2 倍下，比較不停損與停損 10／15／20%；
    停損幅度選夏普最高者；三種若都不如不停損，照實說明"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    run = lambda **kw: topn_sma(closes, funding, uni, top_n, mode="ls", **kw)   # noqa: E731
    rows = [("1 倍 不停利不停損（原本）", run()),
            (f"1 倍 空單停利 {tp:.0%}", run(tp=tp)),
            (f"1 倍 空單停利 {tp:.0%} + 停損 20%", run(tp=tp, sl=0.20)),
            (f"{lev:g} 倍 不停利不停損", run(lev=lev)),
            (f"{lev:g} 倍 空單停利 {tp:.0%}、不停損", run(tp=tp, lev=lev))]
    sl_rows = [(f"{lev:g} 倍 空單停利 {tp:.0%} + {name}", run(tp=tp, sl=v, lev=lev), v) for name, v in SL_VARIANTS]
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：{lev:g} 倍槓桿下的停損", "",
         f"事先定好的規則：空單停利 {tp:.0%}（2026-11-16 已驗證）固定不變；停損＝收盤虧損達 X% 出場（多空都適用），"
         "之後要等收盤回到均線另一側才允許同方向再進場。停損幅度選夏普最高者。"
         f"{lev:g} 倍＝每幣名目為 1 倍的 {lev:g} 倍；收盤逆向達 {0.9 / lev:.0%} 視為逐倉強平。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```"]
    for name, r in rows:
        L.append(f"  {name:<22} {_stats(r)} | 強平 {r.liquidations} 次")
    for name, r, _ in sl_rows:
        L.append(f"  {name:<22} {_stats(r)} | 停損 {r.sl_exits} 次、停利 {r.tp_exits} 次、強平 {r.liquidations} 次")
    L += ["", "  逐年（組合報酬）"]
    cols = [rows[1], rows[2], rows[4]] + [(n, r) for n, r, _ in sl_rows]
    for y in sorted({d.year for d in rows[0][1].daily.index}):
        sel = rows[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in cols))
    best = max(sl_rows, key=lambda x: _metrics(x[1])[2])
    no_sl = _metrics(rows[4][1])
    b = _metrics(best[1])
    better = (b[0] > no_sl[0]) + (b[1] < no_sl[1]) + (b[2] > no_sl[2])
    L += ["", f"  選出：{best[0]}（夏普最高）；與同槓桿不停損相比，年化／回撤／夏普三項中 {better} 項較好", "",
          f"  {best[0]} —— 上線關卡（3 組試驗校正）",
          gate(_trades(best[1]), len(SL_VARIANTS), TOPN_CRITERIA, symbol_contrib=best[1].contrib).render(), "```"]
    return "\n".join(L)


def topn_reentry_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                        tp: float = 0.20, sl: float = 0.20) -> str:
    """停利後要不要等待：現行（等收盤回到均線另一側）vs 不等待（當天條件成立就重新進場）"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    run = lambda **kw: topn_sma(closes, funding, uni, top_n, mode="ls", **kw)   # noqa: E731
    rows = []
    for lev in (1.0, 2.0):
        rows += [(f"{lev:g} 倍 停利後等待（現行）", run(tp=tp, sl=sl, lev=lev)),
                 (f"{lev:g} 倍 停利後立刻重新進場", run(tp=tp, sl=sl, lev=lev, tp_lock=False)),
                 (f"{lev:g} 倍 不停利、只停損", run(sl=sl, lev=lev))]
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：停利後要不要等待", "",
         f"空單停利 {tp:.0%}、停損 {sl:.0%} 不變。現行：停利後等收盤回到均線另一側才允許再空。"
         "不等待：停利當天仍在均線下且在名單內，就以收盤價重新開空（多付一次手續費；"
         "停損與下次停利改從新進場價起算）。停損後兩者都照樣等待。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```"]
    for name, r in rows:
        L.append(f"  {name:<20} {_stats(r)} | 停利 {r.tp_exits} 次、停損 {r.sl_exits} 次、強平 {r.liquidations} 次")
    L += ["", "  逐年（組合報酬）"]
    for y in sorted({d.year for d in rows[0][1].daily.index}):
        sel = rows[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in rows[3:5] + rows[0:2]))
    L.append("```")
    return "\n".join(L)


MID_VARIANTS = [("停利後等 5 天", {"tp_cooldown": 5}), ("停利後等 10 天", {"tp_cooldown": 10}),
                ("再跌 10% 才進場", {"tp_reentry_drop": 0.10})]


def topn_mid_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                    tp: float = 0.20, sl: float = 0.20) -> str:
    """事先定好：停利後的三種折衷（等 5 天、等 10 天、再跌 10% 才進場）vs 現行（等收盤站回均線）；
    要採用必須在 1 倍與 2 倍下，年化、最大回撤、夏普三項都優於現行"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    run = lambda **kw: topn_sma(closes, funding, uni, top_n, mode="ls", tp=tp, sl=sl, **kw)   # noqa: E731
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：停利後多久能再進場", "",
         f"空單停利 {tp:.0%}、停損 {sl:.0%} 不變。現行：停利後等收盤站回均線才允許再空。"
         "折衷：滿足條件就提前解除等待（仍須收盤在均線下、在名單內才會再空）；停損後的等待不變。"
         "要採用必須在 1 倍與 2 倍下，年化、最大回撤、夏普三項都優於現行。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```"]
    wins = {name: 0 for name, _ in MID_VARIANTS}
    yearly = {}
    for lev in (1.0, 2.0):
        base = run(lev=lev)
        b = _metrics(base)
        L.append(f"  {lev:g} 倍 現行（等站回均線）   {_stats(base)} | 停利 {base.tp_exits} 次、停損 {base.sl_exits} 次")
        L.append(f"  {lev:g} 倍 立刻重新進場       {_stats(run(lev=lev, tp_lock=False))}")
        yearly[f"{lev:g} 倍 現行"] = base
        for name, kw in MID_VARIANTS:
            r = run(lev=lev, **kw)
            m = _metrics(r)
            better = (m[0] > b[0]) + (m[1] < b[1]) + (m[2] > b[2])
            wins[name] += better == 3
            yearly[f"{lev:g} 倍 {name}"] = r
            L.append(f"  {lev:g} 倍 {name:<12} {_stats(r)} | 停利 {r.tp_exits} 次、停損 {r.sl_exits} 次 | "
                     f"三項中 {better} 項優於現行")
        L.append("")
    L.append("  逐年（組合報酬，2 倍）")
    cols = [(k, v) for k, v in yearly.items() if k.startswith("2 倍")]
    for y in sorted({d.year for d in cols[0][1].daily.index}):
        sel = cols[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n[4:]} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in cols))
    passed = [n for n, k in wins.items() if k == 2]
    L += ["", "  結論：" + ("、".join(passed) + " 在兩種槓桿下三項都優於現行" if passed
                          else "沒有任何折衷版本在兩種槓桿下三項都優於現行 → 維持現行"), "```"]
    return "\n".join(L)


ADD_VARIANTS = [("空單 +10% 加碼", {"add_at": 0.10, "add_sides": "short"}),
                ("多空 +10% 都加碼", {"add_at": 0.10, "add_sides": "both"})]


def topn_add_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                    tp: float = 0.20, sl: float = 0.20) -> str:
    """事先定好：獲利達 10% 加碼一次（部位變 2 倍）vs 不加碼；
    要採用必須在 1 倍與 2 倍下，年化、最大回撤、夏普三項都優於不加碼"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    run = lambda **kw: topn_sma(closes, funding, uni, top_n, mode="ls", tp=tp, sl=sl, **kw)   # noqa: E731
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：獲利後加碼", "",
         f"空單停利 {tp:.0%}、停損 {sl:.0%}、停利後等待，都不變。加碼：持倉收盤獲利達 10% 時加同樣金額一次"
         "（部位變 2 倍，每張單最多一次），停利／停損改從平均進場價起算。"
         "要採用必須在 1 倍與 2 倍下，年化、最大回撤、夏普三項都優於不加碼。"
         "回測假設加碼時一定有足夠保證金。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```"]
    wins = {name: 0 for name, _ in ADD_VARIANTS}
    cols = []
    for lev in (1.0, 2.0):
        base = run(lev=lev)
        b = _metrics(base)
        need = lambda r: r.max_held / top_n * 100                                # noqa: E731 — 保證金佔投入金額 %
        L.append(f"  {lev:g} 倍 不加碼（現行）     {_stats(base)} | 停損 {base.sl_exits} 次、強平 {base.liquidations} 次"
                 f" | 最多需保證金 {need(base):.0f}%")
        if lev == 2.0:
            cols.append(("不加碼", base))
        for name, kw in ADD_VARIANTS:
            r = run(lev=lev, **kw)
            m = _metrics(r)
            better = (m[0] > b[0]) + (m[1] < b[1]) + (m[2] > b[2])
            wins[name] += better == 3
            if lev == 2.0:
                cols.append((name, r))
            L.append(f"  {lev:g} 倍 {name:<12} {_stats(r)} | 加碼 {r.adds} 次、停損 {r.sl_exits} 次、"
                     f"強平 {r.liquidations} 次 | 最多需保證金 {need(r):.0f}% | 三項中 {better} 項優於不加碼")
        L.append("")
    L.append("  逐年（組合報酬，2 倍）")
    for y in sorted({d.year for d in cols[0][1].daily.index}):
        sel = cols[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in cols))
    passed = [n for n, k in wins.items() if k == 2]
    L += ["", "  結論：" + ("、".join(passed) + " 在兩種槓桿下三項都優於不加碼" if passed
                          else "沒有任何加碼版本在兩種槓桿下三項都優於不加碼 → 維持不加碼"), "```"]
    return "\n".join(L)


def _with_ruin(res: Result):
    """槓桿下組合單日虧損可能超過 100%：那天起視為帳戶歸零（之後報酬為 0）。回傳 (結果, 歸零日期或 None)"""
    d = res.daily.copy()
    bad = d[d <= -1]
    if bad.empty:
        return res, None
    when = bad.index[0]
    d[d.index > when] = 0.0
    d[when] = -1.0
    monthly = (1 + d).groupby(d.index.to_period("M")).prod() - 1
    return Result(monthly, res.contrib, d), when


LEV_VARIANTS = [("2 倍 停損 20%（原設定）", 2.0, 0.20), ("2 倍 停損 10%", 2.0, 0.10), ("3 倍 停損 10%", 3.0, 0.10),
                ("5 倍 停損 10%（新設定）", 5.0, 0.10), ("5 倍 停損 20%", 5.0, 0.20)]


def topn_lev_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                    tp: float = 0.20) -> str:
    """槓桿 2／3／5 倍的結果（不選參數，只呈現）。強平以收盤逆向達 0.9／槓桿 近似，盤中觸及不計 → 偏樂觀"""
    uni = topn_universe(closes, qvol, top_n)
    start = uni.any(axis=1).idxmax()
    closes, funding, uni = closes.loc[start:], funding.loc[start:], uni.loc[start:]
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：槓桿 2／3／5 倍", "",
         f"空單停利 {tp:.0%}、停利後等待，不變。強平以「收盤逆向達 0.9／槓桿」近似（5 倍＝18%），"
         "盤中先觸及強平價的情況沒有計入，實際只會更差。組合單日虧損達 100% 視為帳戶歸零。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣", "", "```"]
    cols = []
    for name, lev, sl in LEV_VARIANTS:
        raw = topn_sma(closes, funding, uni, top_n, mode="ls", tp=tp, sl=sl, lev=lev)
        r, ruin = _with_ruin(raw)
        cols.append((name, r))
        L.append(f"  {name:<18} {_stats(r)} | 停損 {raw.sl_exits} 次、強平 {raw.liquidations} 次"
                 + (f" | ⚠ {ruin:%Y-%m-%d} 帳戶歸零" if ruin is not None else ""))
    L += ["", "  逐年（組合報酬）"]
    for y in sorted({d.year for d in cols[0][1].daily.index}):
        sel = cols[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n.split('（')[0]} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in cols))
    L.append("```")
    return "\n".join(L)


def topn_hype_report(closes: pd.DataFrame, funding: pd.DataFrame, qvol: pd.DataFrame, top_n: int,
                     tp: float = 0.20, sl: float = 0.20) -> str:
    """事先定好：名單排除 30 天漲超過 100% 或跌超過 60% 的幣 vs 不排除；
    2 倍下年化、最大回撤、夏普三項中至少兩項不比現行差就啟用（動機是實盤 BTW 的教訓，屬於風控）"""
    base_u = topn_universe(closes, qvol, top_n)
    filt_u = topn_universe(closes, qvol, top_n, max_rise=1.0, max_drop=-0.6)
    start = base_u.any(axis=1).idxmax()
    closes, funding = closes.loc[start:], funding.loc[start:]
    base_u, filt_u = base_u.loc[start:], filt_u.loc[start:]
    swapped = int((base_u & ~filt_u).to_numpy().sum())
    L = [f"# 日線 50 均線 × 成交量前 {top_n} 名（多空）：排除暴漲暴跌的幣", "",
         f"空單停利 {tp:.0%}、停損 {sl:.0%}、停利後等待，不變。排除：過去 30 天漲幅超過 100% 或跌幅超過 60% 的幣"
         "當天不列入名單（由下一名遞補）；已持有的照樣管理到出場。"
         "啟用條件：2 倍下年化、最大回撤、夏普三項中至少兩項不比現行差。", "",
         f"資料：{closes.index[0]:%Y-%m-%d} ~ {closes.index[-1]:%Y-%m-%d}；候選池 {closes.shape[1]} 個幣；"
         f"原本在前 {top_n} 名、被排除的「幣 × 天」共 {swapped} 次", "", "```"]
    verdict = ""
    cols = []
    for lev in (1.0, 2.0):
        b = topn_sma(closes, funding, base_u, top_n, mode="ls", tp=tp, sl=sl, lev=lev)
        f = topn_sma(closes, funding, filt_u, top_n, mode="ls", tp=tp, sl=sl, lev=lev)
        mb, mf = _metrics(b), _metrics(f)
        not_worse = (mf[0] >= mb[0]) + (mf[1] <= mb[1]) + (mf[2] >= mb[2])
        L.append(f"  {lev:g} 倍 不排除（現行）   {_stats(b)} | 停損 {b.sl_exits} 次、強平 {b.liquidations} 次")
        L.append(f"  {lev:g} 倍 排除暴漲暴跌     {_stats(f)} | 停損 {f.sl_exits} 次、強平 {f.liquidations} 次"
                 f" | 三項中 {not_worse} 項不比現行差")
        L.append("")
        if lev == 2.0:
            verdict = "啟用" if not_worse >= 2 else "不啟用"
            cols = [("不排除", b), ("排除", f)]
    L.append("  逐年（組合報酬，2 倍）")
    for y in sorted({d.year for d in cols[0][1].daily.index}):
        sel = cols[0][1].daily.index.year == y
        L.append(f"    {y}  " + "   ".join(f"{n} {((1 + r.daily[sel]).prod() - 1) * 100:+.1f}%" for n, r in cols))
    L += ["", f"  結論：{verdict}", "```"]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="日線長期順勢驗證")
    ap.add_argument("--months", type=int, default=86)
    ap.add_argument("--out", default=None)
    ap.add_argument("--robust", action="store_true", help="穩健度檢查（時間留出 + 參數敏感度），不選參數")
    ap.add_argument("--top-symbols", default=None,
                    help="逗號分隔的候選池 → 驗證「每天成交量前 N 名」版本（不選參數）")
    ap.add_argument("--top-n", type=int, default=10)
    ap.add_argument("--ls", action="store_true", help="與 --top-symbols 併用：比較只做多 vs 多空都做")
    ap.add_argument("--tp", action="store_true", help="與 --top-symbols 併用：多空版要不要加停利")
    ap.add_argument("--sl", action="store_true", help="與 --top-symbols 併用：2 倍槓桿 + 空單停利下的停損幅度")
    ap.add_argument("--reentry", action="store_true", help="與 --top-symbols 併用：停利後要不要等待")
    ap.add_argument("--mid", action="store_true", help="與 --top-symbols 併用：停利後多久能再進場（折衷版本）")
    ap.add_argument("--add", action="store_true", help="與 --top-symbols 併用：獲利後加碼")
    ap.add_argument("--lev", action="store_true", help="與 --top-symbols 併用：槓桿 2／3／5 倍")
    ap.add_argument("--hype", action="store_true", help="與 --top-symbols 併用：排除暴漲暴跌的幣")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    from backtest.vision_data import daily_panel, spot_daily_closes
    if args.top_symbols:
        syms = sorted({x.strip().upper() for x in args.top_symbols.split(",") if x.strip()} | set(DEV))
        closes, funding, qvol = daily_panel(syms, args.months)
        closes = closes.dropna(axis=1, how="all")
        md = (topn_hype_report if args.hype else topn_lev_report if args.lev else topn_add_report if args.add else topn_mid_report if args.mid else topn_reentry_report if args.reentry else topn_sl_report if args.sl else topn_tp_report if args.tp
              else topn_ls_report if args.ls else topn_report)(
            closes, funding.reindex(columns=closes.columns), qvol.reindex(columns=closes.columns), args.top_n)
        print(md)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(md, encoding="utf-8")
        return
    closes, funding, _ = daily_panel(DEV + HOLDOUT, args.months)
    if args.robust:
        spot = spot_daily_closes(DEV + HOLDOUT, (2017, 8), (2019, 12))
        md = robustness_report(closes, funding, spot)
    else:
        md = report(closes, funding)
    print(md)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(md, encoding="utf-8")


if __name__ == "__main__":
    main()
