"""查幣安 U 本位合約有哪些代號（唯讀）—— 加入 always_symbols 前先確認名稱與上市天數

    python -m scripts.find_symbols nvda tsla spcx     # 代號包含這些字的合約
    python -m scripts.find_symbols                    # 列出所有非加密貨幣的合約（美股、指數、商品等）
"""

import asyncio
import sys
import time

DAY_MS = 86_400_000


def match_symbols(info: dict, keywords: list[str], now_ms: int) -> list[dict]:
    """有關鍵字 → 代號包含任一關鍵字者；沒有 → 所有標的類型不是加密貨幣的永續合約"""
    kws = [k.upper() for k in keywords]
    out = []
    for s in info.get("symbols", []):
        if s.get("contractType") != "PERPETUAL" or s.get("quoteAsset") != "USDT":
            continue
        kind = s.get("underlyingType", "COIN")
        if kws and not any(k in s["symbol"] for k in kws):
            continue
        if not kws and kind == "COIN":
            continue
        min_notional = next((float(f.get("notional", 0)) for f in s.get("filters", [])
                             if f.get("filterType") == "MIN_NOTIONAL"), 0.0)
        out.append({"symbol": s["symbol"], "status": s.get("status"), "kind": kind,
                    "days": int((now_ms - int(s.get("onboardDate", now_ms))) / DAY_MS),
                    "min_notional": min_notional})
    return sorted(out, key=lambda r: r["symbol"])


async def amain(keywords: list[str]):
    from src.data.binance_client import BinanceAPI
    from src.utils.config import load_config

    config = load_config()
    b = config["binance"]
    sma_days = int((config.get("daily_trend") or {}).get("sma_days", 50))
    api = BinanceAPI(api_key=b["api_key"], api_secret=b["api_secret"], testnet=b["testnet"])
    await api.connect()
    try:
        rows = match_symbols(await api.client.futures_exchange_info(), keywords, int(time.time() * 1000))
    finally:
        await api.disconnect()
    if not rows:
        print("找不到符合的合約：" + (" ".join(keywords) or "（沒有非加密貨幣的合約）"))
        return
    print(f"{'代號':<16}{'狀態':<10}{'類型':<12}{'上市天數':>8}  {'最小下單':>8}  備註")
    for r in rows:
        note = "" if r["status"] == "TRADING" else "目前不可交易"
        if r["days"] < sma_days:
            note = (note + "；" if note else "") + f"上市未滿 {sma_days} 天，機器人會先跳過"
        print(f"{r['symbol']:<18}{r['status']:<12}{r['kind']:<14}{r['days']:>8}  {r['min_notional']:>8g}U  {note}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    asyncio.run(amain(sys.argv[1:]))


if __name__ == "__main__":
    main()
