"""日線 50 均線、1 倍 —— 每天日 K 收盤後判斷一次

規則（與 backtest/daily_trend.py 的 topn_sma 一致，驗證見 reports/daily-trend-*.md）：
    最新一根「已收盤」日 K 的收盤價 > 過去 50 根日收盤均線 → 持有多單
    mode: long（只做多）→ 否則空手
    mode: ls（多空都做）→ 收盤 < 均線持有空單；穿越均線當天先平倉再反手
        （2026-11-07 驗證：多空版年化 +4.3%、回撤 74.5%，差於只做多；使用者決定採用）
標的：top_volume: N → 每次判斷前取「過去 30 天成交額前 N 名」（上市滿 90 天），每幣 capital_usdt / N；
    持有中但掉出名單的幣不強制賣，跌破均線才賣（驗證見 reports/daily-trend-top10-*.md）

與舊的 5m 抄底機器人（src.main）完全獨立：兩者不可同時跑（同一帳戶、同一標的會互相干擾）。
狀態不存本機：每次都以交易所實際持倉為準，關機重開、IP 斷線都不會亂掉。

    python -m src.daily_trend_bot --dry-run --once   # 只印出今天的判斷，不下單
    python -m src.daily_trend_bot --once             # 判斷並下單一次（可交給工作排程器每天跑）
    python -m src.daily_trend_bot                    # 常駐：啟動先跑一次，之後每天 run_at_utc 跑

錯過檢查時間（電腦沒開）不會出錯：每次啟動都會立刻補判斷一次，只是下單晚一點。
"""

import argparse
import asyncio
import csv
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.utils.logger import setup_logger

logger = setup_logger("daily_trend")

DEFAULTS = {
    "symbols": ["BTCUSDT", "ETHUSDT"],
    "sma_days": 50,
    "capital_usdt": 200.0,      # 投入本策略的總金額，等分給各標的
    "leverage": 1,
    "margin_type": "ISOLATED",
    "run_at_utc": "00:05",      # 日 K 於 UTC 00:00 收盤
    "top_volume": 0,            # > 0 → 每次判斷前改用「過去 30 天成交額前 N 名」取代 symbols
    "min_listed_days": 90,      # 名單只收上市滿 90 天的幣（與回測一致）
    "mode": "long",             # long：只做多；ls：多空都做（跌破均線做空，站回均線回補）
    "exclude_hyped": False,     # True → 過去 30 天漲超過 100% 或跌超過 60% 的幣不列入成交量名單
    "always_symbols": [],       # 固定加入的標的（不看成交量排名），例如美股合約 NVDAUSDT
    "symbol_capital": {},       # 個別標的的單筆保證金（U），覆蓋 capital_usdt / N；名目 = 保證金 × 槓桿
    "symbol_leverage": {},      # 個別標的的槓桿，覆蓋 leverage；例：{BTCUSDT: 2}
    "take_profit_short_pct": 0,  # 空單收盤獲利達此 % 就停利（0＝不停利）；多單不設停利
    "stop_loss_pct": 0,          # 多空單收盤虧損達此 % 就停損（0＝不停損）
    "lock_after_take_profit": True,   # 停利後是否等收盤回到均線另一側才再進場；False＝條件成立就立刻重新進場
    "also_own_leverages": [],   # 這些槓桿的倉也視為本策略的（改槓桿前開的舊倉）；只管理到平倉，不會用它開新倉
}
LOG_CSV = Path("logs/daily_trend.csv")
STATE_JSON = Path("logs/daily_trend_state.json")     # 停利／停損後的等待名單（唯一存在本機的狀態）


# ── 純函式（可單元測試）─────────────────────────────────────────────────────

def closed_closes(klines: list[list], now_ms: int) -> list[float]:
    """只保留已收盤的日 K（幣安最後一根是今天尚未收盤的）"""
    return [float(k[4]) for k in klines if int(k[6]) < now_ms]


def should_hold(closes: list[float], sma_days: int) -> bool | None:
    """最新收盤 > 均線 → True；否則 False；資料不足 → None（不動作）"""
    if len(closes) < sma_days:
        return None
    sma = sum(closes[-sma_days:]) / sma_days
    return closes[-1] > sma


HOLD_ACTION = {"LONG": "hold", "SHORT": "hold_short", "FLAT": "flat"}
STRATEGY_NAME = {"long": "sma50_long", "ls": "sma50_ls"}


def allowed_sides(mode: str) -> set[str]:
    return {"LONG", "SHORT"} if mode == "ls" else {"LONG"}


def desired_side(closes: list[float], sma_days: int, mode: str = "long") -> str | None:
    """最新收盤 > 均線 → LONG；多空模式下 < 均線 → SHORT；其餘 FLAT；資料不足 → None（不動作）"""
    if len(closes) < sma_days:
        return None
    sma = sum(closes[-sma_days:]) / sma_days
    if closes[-1] > sma:
        return "LONG"
    if mode == "ls" and closes[-1] < sma:
        return "SHORT"
    return "FLAT"


def exit_rule(side: str, entry: float, close: float, cfg: dict) -> tuple[str, float] | None:
    """停利／停損（與回測 topn_sma 的 tp／sl 一致，都看最新已收盤日 K）。
    回傳 ("tp" 或 "sl", 損益 %)；不出場回傳 None"""
    if not entry or side not in ("LONG", "SHORT"):
        return None
    pct = (close / entry - 1) * (1 if side == "LONG" else -1) * 100
    tp, sl = float(cfg.get("take_profit_short_pct") or 0), float(cfg.get("stop_loss_pct") or 0)
    eps = 1e-9                                        # 浮點誤差：剛好 20% 要算達標
    if side == "SHORT" and tp > 0 and pct >= tp - eps:
        return "tp", pct
    if sl > 0 and pct <= -sl + eps:
        return "sl", pct
    return None


EXIT_ACTION = {("tp", "SHORT"): "tp_cover", ("sl", "SHORT"): "sl_cover", ("sl", "LONG"): "sl_sell"}


def lock_side(v: str | None) -> str | None:
    """等待名單的值："SHORT"／"LONG"＝停利後等待；"SHORT@sl"／"LONG@sl"＝停損後等待。回傳方向"""
    return v.split("@")[0] if v else None


def load_locks(path: Path = STATE_JSON, drop_tp: bool = False) -> dict[str, str]:
    """{標的: 方向（停損另加 "@sl"）}：該方向停利／停損後，等收盤回到均線另一側才允許再進場。
    drop_tp：停利不再等待（lock_after_take_profit: false）時，丟掉停利留下的等待，只保留停損的"""
    try:
        import json
        locks = {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).get("locks", {}).items()
                 if isinstance(v, str) and lock_side(v) in ("LONG", "SHORT")}
        return {k: v for k, v in locks.items() if v.endswith("@sl")} if drop_tp else locks
    except (OSError, ValueError):
        return {}


def save_locks(locks: dict[str, str], path: Path = STATE_JSON):
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"locks": locks}, ensure_ascii=False, indent=1), encoding="utf-8")


def floor_qty(qty: float, step: float) -> float:
    if step <= 0:
        return qty
    n = math.floor(qty / step + 1e-9)
    decimals = max(0, -int(math.floor(math.log10(step))))
    return round(n * step, decimals)


def fit_qty(budget: float, price: float, step: float, max_over: float = 1.25) -> float:
    """買進數量：往下取與往上取步進單位，選名目最接近預算者（往上最多超出預算 25%）。
    只會無條件捨去時，一次只能買整顆的幣（步進 1）常只用到預算的 75~80%"""
    lo = floor_qty(budget / price, step)
    hi = floor_qty(lo + step, step) if step > 0 else lo
    if hi * price <= budget * max_over and abs(hi * price - budget) < abs(lo * price - budget):
        return hi
    return lo


def symbol_filters(info: dict) -> tuple[float, float]:
    """(數量步進, 最小名目 USDT)"""
    step, min_notional = 0.001, 5.0
    for f in info.get("filters", []):
        if f.get("filterType") == "LOT_SIZE":
            step = float(f["stepSize"])
        elif f.get("filterType") == "MIN_NOTIONAL":
            min_notional = float(f.get("notional", f.get("minNotional", min_notional)))
    return step, min_notional


def avg_quote_volume(klines: list[list], now_ms: int, days: int = 30) -> float:
    """已收盤日 K 最近 days 根的平均成交額（USDT）"""
    vols = [float(k[7]) for k in klines if int(k[6]) < now_ms and len(k) > 7][-days:]
    return sum(vols) / len(vols) if vols else 0.0


def symbol_lev(cfg: dict, sym: str) -> int:
    """該標的的槓桿：symbol_leverage 有指定就用它，否則用 leverage"""
    return int((cfg.get("symbol_leverage") or {}).get(sym, cfg["leverage"]))


def own_leverages(cfg: dict, sym: str) -> set[int]:
    """本策略在該標的可能持有的槓桿：現行設定，加上 also_own_leverages（改槓桿前開的舊倉仍要管理）"""
    return {symbol_lev(cfg, sym), *(int(x) for x in cfg.get("also_own_leverages") or [])}


def own_symbols(positions: dict[str, dict], lev, mode: str = "long") -> list[str]:
    """本策略的倉＝槓桿符合設定、方向在本模式內（只做多：多單；多空：多單與空單）"""
    sides = allowed_sides(mode)
    levs_of = (lambda sym: own_leverages(lev, sym)) if isinstance(lev, dict) else (lambda sym: {lev})  # lev 可傳 cfg
    return [s for s, p in positions.items()
            if p["side"] in sides and int(p.get("leverage", min(levs_of(s)))) in levs_of(s)]



async def resolve_symbols(api, cfg: dict, positions: dict[str, dict],
                          now_ms: int) -> tuple[list[str], list[str], dict[str, list]]:
    """回傳 (今天要判斷的標的, 掉出名單但持有中的標的, 已抓到的日 K)。
    top_volume > 0：先以 24h 成交額取 3N 個候選，再用過去 30 天平均成交額排出前 N 名（與回測一致）；
    持有中但掉出名單者照樣判斷 —— 只會在跌破均線時賣出，不會加碼。"""
    n = int(cfg.get("top_volume") or 0)
    held = own_symbols(positions, cfg, cfg.get("mode", "long"))
    base = list(cfg["symbols"])
    cache: dict[str, list] = {}
    if n > 0:
        from src.data.universe import is_hyped, rank_symbols
        hyped: list[str] = []
        try:
            info = await api.client.futures_exchange_info()
            tickers = await api.client.futures_ticker()
            vols = []
            for sym in rank_symbols(info, tickers, n * 3, now_ms=now_ms,
                                    min_listed_days=int(cfg["min_listed_days"])):
                try:
                    cache[sym] = await api.get_klines(sym, "1d", limit=int(cfg["sma_days"]) + 5)
                except Exception as e:  # noqa: BLE001 — 抓不到就不列入
                    logger.warning("%s 日 K 取得失敗，不列入名單: %s", sym, e)
                    continue
                if cfg.get("exclude_hyped") and is_hyped(closed_closes(cache[sym], now_ms)[-31:]):
                    hyped.append(sym)                 # 30 天暴漲／暴跌的幣：不列入名單（已持有的照樣管理到出場）
                    continue
                vols.append((sym, avg_quote_volume(cache[sym], now_ms)))
            if hyped:
                logger.info("排除 30 天暴漲暴跌的標的：%s", " ".join(hyped))
            vols.sort(key=lambda x: x[1], reverse=True)
            base = [s for s, _ in vols[:n]]
            if not base:
                raise RuntimeError("成交量排名為空")
        except Exception as e:  # noqa: BLE001 — 排名失敗就沿用 settings 的清單，不中斷交易判斷
            logger.warning("成交量前 %d 名取得失敗，改用設定清單 %s: %s", n, cfg["symbols"], e)
            base = list(cfg["symbols"])
    # 固定加入的標的（例如美股合約）：不看成交量排名，每次都判斷；金額與其他標的相同
    base += [s for s in (cfg.get("always_symbols") or []) if s not in base]
    extra = [s for s in held if s not in base] if n > 0 else []
    return base + extra, extra, cache


async def available_usdt(api) -> float:
    """合約帳戶可用餘額；查不到就回傳無限大（交給交易所判斷）"""
    try:
        return float((await api.client.futures_account())["availableBalance"])
    except Exception:  # noqa: BLE001
        return float("inf")


# ── 一次判斷 ─────────────────────────────────────────────────────────────────

async def run_cycle(api, cfg: dict, dry_run: bool = False, now_ms: int | None = None,
                    allow_buy: bool = True, tracker=None, locks: dict[str, str] | None = None) -> list[dict]:
    """對每個標的判斷並（必要時）下單；回傳決策紀錄（反手時同一標的兩筆：先平倉、再開新倉）。
    allow_buy=False（儀表板按了暫停）→ 不開新倉，但該平的照平（含停利／停損）。
    tracker：有給就把開倉／平倉寫進資料庫（儀表板的交易紀錄與績效）。
    locks：停利／停損後的等待名單，會就地更新（只看模式不會改到呼叫端的那一份）。"""
    locks = {} if locks is None else (dict(locks) if dry_run else locks)
    now_ms = now_ms or int(time.time() * 1000)
    mode = cfg.get("mode", "long")
    sides = allowed_sides(mode)
    positions = {p["symbol"]: p for p in await api.get_open_positions()}
    symbols, extra, cache = await resolve_symbols(api, cfg, positions, now_ms)
    slots = int(cfg.get("top_volume") or 0) or len(cfg["symbols"]) or 1
    per_symbol = float(cfg["capital_usdt"]) / slots
    avail = None
    out = []

    def emit(rec):
        rec["dry_run"] = dry_run
        logger.info("%s %s close=%s sma=%s %s", rec["symbol"], rec["action"], rec.get("close"),
                    rec.get("sma"), rec.get("note", ""))
        out.append(rec)

    async def open_new(sym, base, want, lev):
        """開倉：站上均線做多／（多空模式）跌破均線做空；不能開就回傳說明原因的紀錄"""
        nonlocal avail
        rec = {**base}
        if lock_side(locks.get(sym)) == want:
            rec["action"] = "wait"
            rec["note"] = ("停利／停損後等待中：收盤"
                           f"{'站回' if want == 'SHORT' else '跌破'}均線後才會再進場")
        elif sym in extra:
            rec["action"] = "skip"
            rec["note"] = f"已掉出成交量前 {cfg['top_volume']} 名：平倉後不再開新倉"
        elif not allow_buy:
            rec["action"] = "skip"
            rec["note"] = "已暫停（儀表板），不開新倉"
        else:
            price = await api.get_ticker_price(sym)
            step, min_notional = symbol_filters(await api.get_symbol_info(sym))
            budget = float((cfg.get("symbol_capital") or {}).get(sym, per_symbol))
            qty = fit_qty(budget * lev, price, step)
            if avail is None:
                avail = await available_usdt(api)
            if qty * price < min_notional:
                rec["action"] = "skip"
                rec["note"] = f"金額 {budget:.2f}U 低於最小下單 {min_notional}U"
            elif qty * price / lev > avail:
                rec["action"] = "skip"
                rec["note"] = f"可用餘額 {avail:.2f}U 不足 {qty * price / lev:.2f}U"
            else:
                rec.update(action="buy" if want == "LONG" else "short", qty=qty, price=price)
                avail -= qty * price / lev
                if not dry_run:
                    await api.set_margin_type(sym, cfg["margin_type"])
                    await api.set_leverage(sym, lev)
                    await api.futures_market_order(sym, "BUY" if want == "LONG" else "SELL", qty)
                    if tracker is not None:
                        tracker.record_open({"bot_id": "futures", "mode": "futures", "symbol": sym,
                                             "side": want, "entry_price": price, "quantity": qty,
                                             "strategy": STRATEGY_NAME[mode]})
        return rec

    for sym in symbols:
        base = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "symbol": sym}
        rec = dict(base)
        lev = symbol_lev(cfg, sym)
        try:
            kl = cache.get(sym) or await api.get_klines(sym, "1d", limit=cfg["sma_days"] + 5)
            closes = closed_closes(kl, now_ms)
            want = desired_side(closes, cfg["sma_days"], mode)
            sma = sum(closes[-cfg["sma_days"]:]) / cfg["sma_days"] if want is not None else None
            base.update(close=closes[-1] if closes else None, sma=round(sma, 6) if sma else None)
            rec.update(base)
            pos = positions.get(sym)
            cur = pos["side"] if pos else "FLAT"
            if want is not None and lock_side(locks.get(sym)) not in (None, want):
                del locks[sym]                            # 收盤已回到均線另一側 → 解除等待
            hit = (exit_rule(cur, float(pos.get("entry_price") or 0), closes[-1], cfg)
                   if pos and want == cur and cur in sides
                   and int(pos.get("leverage", lev)) in own_leverages(cfg, sym) else None)

            if want is None:
                rec["action"] = "skip"
                rec["note"] = f"日 K 不足 {cfg['sma_days']} 根"
            elif pos and (pos["side"] not in sides
                          or int(pos.get("leverage", lev)) not in own_leverages(cfg, sym)):
                # 不是本策略開的倉（例如舊機器人留下的 10 倍單）→ 不碰，避免誤平別人的倉
                rec["action"] = "skip"
                rec["note"] = f"已有非本策略的倉位（{pos['side']} {pos.get('leverage')}x），請先手動處理"
            elif hit:
                # ── 停利／停損 ──
                # 停損：同方向先不再進場，等收盤回到均線另一側。
                # 停利：lock_after_take_profit 為 False 時不等待，條件仍成立就立刻用現價重新進場
                kind, pct = hit
                label = "停利" if kind == "tp" else "停損"
                limit = cfg["take_profit_short_pct"] if kind == "tp" else cfg["stop_loss_pct"]
                reopen = kind == "tp" and not cfg.get("lock_after_take_profit", True)
                after = ("條件仍成立，立刻重新進場" if reopen
                         else f"收盤{'站回' if cur == 'SHORT' else '跌破'}均線後才會再進場")
                rec.update(action=EXIT_ACTION[(kind, cur)], qty=pos["quantity"],
                           note=f"{label}：收盤損益 {pct:+.1f}%（門檻 {float(limit):g}%）；{after}")
                if not dry_run:
                    await api.futures_market_order(sym, "SELL" if cur == "LONG" else "BUY",
                                                   pos["quantity"], reduce_only=True)
                    if tracker is not None:
                        price = await api.get_ticker_price(sym)
                        entry = float(pos["entry_price"])
                        sign = 1 if cur == "LONG" else -1
                        tracker.record_close(
                            trade_id=None, symbol=sym, exit_price=price,
                            pnl=round(sign * (price - entry) * pos["quantity"], 4),
                            pnl_pct=round(sign * (price / entry - 1) * 100, 2),
                            bot_id="futures", reason=f"{label} {float(limit):g}%")
                avail = None
                if reopen:
                    emit(rec)
                    rec = await open_new(sym, base, want, lev)
                else:
                    locks[sym] = cur if kind == "tp" else f"{cur}@sl"
            elif cur == want:
                rec["action"] = HOLD_ACTION[want]
                if sym in extra and want != "FLAT":
                    rec["note"] = f"已掉出成交量前 {cfg['top_volume']} 名：持有到收盤穿越均線才平倉"
            else:
                if cur != "FLAT":
                    # ── 平倉：多單收盤跌破均線／空單收盤站回均線 ──
                    close_rec = {**base, "action": "sell" if cur == "LONG" else "cover", "qty": pos["quantity"]}
                    if not dry_run:
                        await api.futures_market_order(sym, "SELL" if cur == "LONG" else "BUY",
                                                       pos["quantity"], reduce_only=True)
                        if tracker is not None:
                            price = await api.get_ticker_price(sym)
                            entry = float(pos["entry_price"])
                            sign = 1 if cur == "LONG" else -1
                            tracker.record_close(
                                trade_id=None, symbol=sym, exit_price=price,
                                pnl=round(sign * (price - entry) * pos["quantity"], 4),
                                pnl_pct=round(sign * (price / entry - 1) * 100, 2) if entry else 0.0,
                                bot_id="futures",
                                reason=f"收盤{'跌破' if cur == 'LONG' else '站回'} {cfg['sma_days']} 日均線")
                    avail = None                          # 平倉釋出保證金 → 開新倉前重查餘額
                    emit(close_rec)
                    rec = None
                if want != "FLAT":
                    rec = await open_new(sym, base, want, lev)
        except Exception as e:  # noqa: BLE001 — 單一標的失敗不影響其他標的
            if getattr(e, "code", None) == -1121:      # Invalid symbol：設定裡的代號在幣安合約不存在
                rec = {**base, "action": "skip",
                       "note": "幣安 U 本位合約沒有這個代號（用 python -m scripts.find_symbols 查正確名稱）"}
            else:
                rec = {**base, "action": "error", "note": str(e)}
                logger.error("%s 判斷／下單失敗: %s", sym, e)
        if rec is not None:
            emit(rec)
    # 等待名單裡今天沒判斷到的幣（掉出名單）：只更新是否解除等待，不交易
    for sym in [k for k in locks if k not in symbols]:
        try:
            kl = await api.get_klines(sym, "1d", limit=cfg["sma_days"] + 5)
            want = desired_side(closed_closes(kl, now_ms), cfg["sma_days"], mode)
            if want is not None and want != lock_side(locks[sym]):
                del locks[sym]
        except Exception as e:  # noqa: BLE001 — 查不到就留到下次
            logger.warning("%s 等待名單更新失敗: %s", sym, e)
    return out


def append_log(rows: list[dict], path: Path = LOG_CSV):
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["ts", "symbol", "action", "close", "sma", "qty", "price", "dry_run", "note"]
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def seconds_until(hhmm: str, now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    h, m = (int(x) for x in hhmm.split(":"))
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


async def amain(args):
    from src.data.binance_client import BinanceAPI
    from src.utils.config import load_config

    config = load_config()
    cfg = {**DEFAULTS, **(config.get("daily_trend") or {})}
    b = config["binance"]
    if not b["testnet"] and not b.get("live_ack") and not args.dry_run:
        raise SystemExit("真金模式需設定 LIVE_TRADING_ACK=I_UNDERSTAND（或先用 --dry-run）")
    mode = "測試網" if b["testnet"] else "真金"
    universe = f"成交量前 {cfg['top_volume']} 名（每次判斷前更新）" if int(cfg["top_volume"] or 0) > 0 else cfg["symbols"]
    side_txt = "多空都做" if cfg.get("mode") == "ls" else "只做多"
    side_txt += f"，空單停利 {float(cfg['take_profit_short_pct']):g}%" if cfg.get("take_profit_short_pct") else ""
    side_txt += "（停利後立刻重新進場）" if cfg.get("take_profit_short_pct") and not cfg.get("lock_after_take_profit", True) else ""
    side_txt += f"，停損 {float(cfg['stop_loss_pct']):g}%" if cfg.get("stop_loss_pct") else ""
    logger.info("日線均線機器人（%s%s）：%s，%s，均線 %d 天，投入 %.0fU，%dx",
                mode, "・只看不下單" if args.dry_run else "", universe, side_txt,
                cfg["sma_days"], float(cfg["capital_usdt"]), int(cfg["leverage"]))

    api = BinanceAPI(api_key=b["api_key"], api_secret=b["api_secret"], testnet=b["testnet"])
    await connect_with_retry(api, attempts=1 if args.once else None)
    server = None
    try:
        from src import daily_trend_dashboard as dash
        from src.execution.order_tracker import OrderTracker
        from src.utils.models import init_db
        db_url = config.get("database", {}).get("url", "sqlite:///cryptotrade.db").replace("+aiosqlite", "")
        tracker = OrderTracker(init_db(db_url))
        ref = dash.attach(api, cfg, tracker, b["testnet"])
        wcfg = config.get("web", {})
        if not args.once and wcfg.get("enabled", True):
            # 沿用原本的儀表板（src/web/app.py + static/），不另做頁面
            from src.web.app import create_app
            server = await _start_web(create_app(tracker=tracker), wcfg)
        last: dict[str, dict] = {}
        locks = load_locks(drop_tp=not cfg.get("lock_after_take_profit", True))
        while True:
            paused = dash.state.bots[dash.BOT_ID].paused
            try:
                rows = await asyncio.wait_for(
                    run_cycle(api, cfg, dry_run=args.dry_run, allow_buy=not paused,
                              tracker=None if args.dry_run else tracker, locks=locks), CYCLE_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001 — 網路斷線等：5 分鐘後重試，不要等到明天
                if args.once:
                    raise
                logger.error("這次判斷失敗（%s），%d 分鐘後重試", e or type(e).__name__, RETRY_CYCLE_S // 60)
                dash.state.engine_status["error"] = f"判斷失敗，{RETRY_CYCLE_S // 60} 分鐘後重試：{e}"
                await asyncio.sleep(RETRY_CYCLE_S)
                continue
            dash.state.engine_status["error"] = None
            if not args.dry_run:
                save_locks(locks)
            append_log(rows)
            active = [r["symbol"] for r in rows] or list(cfg["symbols"])
            dash.state.symbols = active
            last.clear()
            last.update({r["symbol"]: r for r in rows})
            if args.once:
                return
            wait = seconds_until(cfg["run_at_utc"])
            next_run = datetime.now(timezone.utc) + timedelta(seconds=wait)
            dash.state.engine_status["next_run"] = next_run.isoformat()
            logger.info("下次判斷：%.1f 小時後（UTC %s）", wait / 3600, cfg["run_at_utc"])
            # 等待期間每 60 秒更新儀表板（餘額、持倉、現價）；日 K 圖每 15 分鐘更新
            tick = 0
            while datetime.now(timezone.utc) < next_run:
                try:
                    await asyncio.wait_for(dash.sync(api, {**cfg, "symbols": active}, ref, last,
                                                     refresh_candles=(tick % 15 == 0)), 50)
                except Exception as e:  # noqa: BLE001 — 儀表板更新失敗（含網路卡住逾時）不影響交易判斷
                    logger.warning("儀表板更新失敗: %s", e or type(e).__name__)
                tick += 1
                remaining = (next_run - datetime.now(timezone.utc)).total_seconds()
                await asyncio.sleep(max(1.0, min(60.0, remaining)))
    finally:
        if server is not None:
            server.should_exit = True
        await api.disconnect()


CONNECT_TIMEOUT_S = 30
RETRY_CONNECT_S = 60
CYCLE_TIMEOUT_S = 600
RETRY_CYCLE_S = 300


async def connect_with_retry(api, attempts: int | None = None, timeout: float = CONNECT_TIMEOUT_S,
                             wait: float = RETRY_CONNECT_S):
    """連幣安：逾時（例如 DNS 卡住）或失敗就等一下再試；attempts=None 表示一直試到成功"""
    n = 0
    while True:
        n += 1
        try:
            await asyncio.wait_for(api.connect(), timeout)
            return
        except Exception as e:  # noqa: BLE001 — asyncio.TimeoutError 也在這裡
            if api.client is not None:                   # 逾時被取消時 connect() 來不及自己關
                try:
                    await api.client.close_connection()
                except Exception:  # noqa: BLE001
                    pass
                api.client = None
            reason = "逾時（網路或 DNS 沒有回應）" if isinstance(e, asyncio.TimeoutError) else str(e)
            if attempts is not None and n >= attempts:
                raise SystemExit(f"連不上幣安：{reason}")
            logger.warning("連不上幣安：%s —— %d 秒後重試（第 %d 次）", reason, int(wait), n)
            await asyncio.sleep(wait)


async def _start_web(app, wcfg: dict):
    """在同一個事件迴圈裡跑儀表板；port 被占用（例如舊機器人還開著）就只記警告、不影響交易"""
    import socket

    import uvicorn
    host, port = wcfg.get("host", "127.0.0.1"), int(wcfg.get("port", 8899))
    # 先試綁定：uvicorn 綁定失敗會 sys.exit，會連帶把交易程式關掉
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError:
            logger.warning("儀表板未啟動：port %d 已被占用（舊機器人是否還開著？）—— 交易判斷照常進行", port)
            return None
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.5)
    if task.done():
        logger.warning("儀表板啟動失敗（port %d 可能被占用，舊機器人是否還開著？）", port)
        return None
    logger.info("📊 儀表板：http://%s:%d/", host, port)
    return server


def main():
    ap = argparse.ArgumentParser(description="日線 50 均線只做多機器人")
    ap.add_argument("--once", action="store_true", help="只跑一次就結束")
    ap.add_argument("--dry-run", action="store_true", help="只印判斷，不下單")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
