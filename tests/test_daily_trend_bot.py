"""日線 50 均線機器人：只用已收盤日 K、判斷正確、只動自己的倉、只看模式不下單"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from src import daily_trend_bot as bot

NOW = 1_800_000_000_000
DAY = 86_400_000


def _klines(closes, last_open=False):
    """最後一根是否為今天尚未收盤的 K 線"""
    rows = []
    n = len(closes)
    for i, c in enumerate(closes):
        close_time = NOW - (n - i) * DAY + DAY - 1
        if last_open and i == n - 1:
            close_time = NOW + DAY
        rows.append([0, c, c, c, str(c), 0, close_time])
    return rows


CFG = {**bot.DEFAULTS, "sma_days": 5, "capital_usdt": 200.0}
INFO = {"filters": [{"filterType": "LOT_SIZE", "stepSize": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"}]}


def _api(closes, positions=(), last_open=True, price=100.0):
    api = MagicMock()
    api.get_klines = AsyncMock(return_value=_klines(closes, last_open))
    api.get_open_positions = AsyncMock(return_value=list(positions))
    api.get_ticker_price = AsyncMock(return_value=price)
    api.get_symbol_info = AsyncMock(return_value=INFO)
    api.set_margin_type = AsyncMock()
    api.set_leverage = AsyncMock()
    api.futures_market_order = AsyncMock()
    return api


class TestPure(unittest.TestCase):
    def test_drops_unclosed_candle(self):
        self.assertEqual(bot.closed_closes(_klines([1, 2, 3], last_open=True), NOW), [1.0, 2.0])
        self.assertEqual(bot.closed_closes(_klines([1, 2, 3], last_open=False), NOW), [1.0, 2.0, 3.0])

    def test_should_hold(self):
        self.assertTrue(bot.should_hold([10, 10, 10, 10, 11], 5))
        self.assertFalse(bot.should_hold([10, 10, 10, 10, 9], 5))
        self.assertFalse(bot.should_hold([10] * 5, 5))           # 等於均線不算站上
        self.assertIsNone(bot.should_hold([10] * 4, 5))

    def test_floor_qty(self):
        self.assertEqual(bot.floor_qty(1.23456, 0.001), 1.234)
        self.assertEqual(bot.floor_qty(0.0049, 0.001), 0.004)
        self.assertEqual(bot.floor_qty(17.9, 1.0), 17.0)

    def test_seconds_until(self):
        from datetime import datetime, timezone
        now = datetime(2026, 10, 22, 23, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(bot.seconds_until("00:05", now), 65 * 60)


class TestCycle(unittest.TestCase):
    def run_(self, api, dry=False):
        return asyncio.run(bot.run_cycle(api, {**CFG, "symbols": ["BTCUSDT"]}, dry_run=dry, now_ms=NOW))

    def test_buys_when_above_and_flat(self):
        # 已收盤 5 根：10,10,10,10,12 → 站上均線；今天未收盤那根（1）必須被忽略
        api = _api([10, 10, 10, 10, 12, 1])
        rec = self.run_(api)[0]
        self.assertEqual(rec["action"], "buy")
        self.assertEqual(rec["qty"], 2.0)                       # 200U × 1x ÷ 100
        api.set_leverage.assert_awaited_with("BTCUSDT", 1)
        api.futures_market_order.assert_awaited_with("BTCUSDT", "BUY", 2.0)

    def test_sells_when_below_and_long(self):
        api = _api([10, 10, 10, 10, 8, 50], [{"symbol": "BTCUSDT", "side": "LONG", "quantity": 2.0, "leverage": 1}])
        self.assertEqual(self.run_(api)[0]["action"], "sell")
        api.futures_market_order.assert_awaited_with("BTCUSDT", "SELL", 2.0, reduce_only=True)

    def test_holds_and_stays_flat(self):
        api = _api([10, 10, 10, 10, 12, 1], [{"symbol": "BTCUSDT", "side": "LONG", "quantity": 2.0, "leverage": 1}])
        self.assertEqual(self.run_(api)[0]["action"], "hold")
        api2 = _api([10, 10, 10, 10, 8, 50])
        self.assertEqual(self.run_(api2)[0]["action"], "flat")
        api.futures_market_order.assert_not_awaited()
        api2.futures_market_order.assert_not_awaited()

    def test_never_touches_foreign_positions(self):
        """舊機器人留下的 10 倍多單／空單：不買、不賣、只提醒"""
        for pos in ({"symbol": "BTCUSDT", "side": "LONG", "quantity": 0.1, "leverage": 10},
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.1, "leverage": 1}):
            api = _api([10, 10, 10, 10, 8, 50], [pos])
            rec = self.run_(api)[0]
            self.assertEqual(rec["action"], "skip")
            api.futures_market_order.assert_not_awaited()

    def test_dry_run_places_no_orders(self):
        api = _api([10, 10, 10, 10, 12, 1])
        self.assertEqual(self.run_(api, dry=True)[0]["action"], "buy")
        api.futures_market_order.assert_not_awaited()
        api.set_leverage.assert_not_awaited()

    def test_below_min_notional_skips(self):
        api = _api([10, 10, 10, 10, 12, 1], price=1e9)
        self.assertEqual(self.run_(api)[0]["action"], "skip")
        api.futures_market_order.assert_not_awaited()

    def test_not_enough_history_does_nothing(self):
        api = _api([10, 12, 1])
        self.assertEqual(self.run_(api)[0]["action"], "skip")

    def test_one_symbol_error_does_not_stop_others(self):
        api = _api([10, 10, 10, 10, 12, 1])
        api.get_klines = AsyncMock(side_effect=[RuntimeError("boom"), _klines([10, 10, 10, 10, 12, 1], True)])
        out = asyncio.run(bot.run_cycle(api, {**CFG, "symbols": ["AUSDT", "BUSDT"]}, now_ms=NOW))
        self.assertEqual([r["action"] for r in out], ["error", "buy"])
        self.assertEqual(out[1]["qty"], 1.0)                    # 200U 等分給兩個標的

    def test_matches_backtest_rule(self):
        """與回測 backtest/daily_trend.positions(sma) 的判斷一致"""
        import numpy as np
        import pandas as pd
        from backtest import daily_trend as dt
        rng = np.random.default_rng(3)
        closes = list(100 * np.cumprod(1 + rng.normal(0, 0.03, 120)))
        s = pd.Series(closes, index=pd.date_range("2026-01-01", periods=120, freq="D", tz="UTC"))
        pos = dt.positions(s, {"kind": "sma", "n": 50, "mode": "long"})
        for t in range(50, 120):
            self.assertEqual(bool(bot.should_hold(closes[:t + 1], 50)), pos[t] == 1)


if __name__ == "__main__":
    unittest.main()


class TestTopNBacktest(unittest.TestCase):
    def test_pit_universe_and_hold_outside(self):
        import numpy as np
        import pandas as pd
        from backtest import daily_trend as d
        idx = pd.date_range("2024-01-01", periods=200, freq="D", tz="UTC")
        up = pd.Series(np.linspace(10, 30, 200), index=idx)
        closes = pd.DataFrame({"AUSDT": up, "BUSDT": up, "CUSDT": up})
        qvol = pd.DataFrame({"AUSDT": 3.0, "BUSDT": 2.0, "CUSDT": 1.0}, index=idx)
        qvol.loc[idx[150]:, "AUSDT"] = 0.5                         # A 第 150 天後掉出前 2 名
        uni = d.topn_universe(closes, qvol, top_n=2, min_age=90)
        self.assertFalse(uni.iloc[80].any())                        # 上市未滿 90 天：不在名單
        self.assertTrue(uni.iloc[100][["AUSDT", "BUSDT"]].all())
        self.assertFalse(uni.iloc[100]["CUSDT"])
        res = d.topn_sma(closes, closes * 0, uni, top_n=2)
        self.assertEqual(res.max_held, 3)                           # A 掉出名單仍持有、C 遞補買進
        self.assertGreater(res.daily.sum(), 0)


def _kl_vol(closes, qvol):
    rows = _klines(closes, last_open=True)
    return [r + [str(qvol)] for r in rows]


class TestTopVolume(unittest.TestCase):
    """top_volume: N → 每次判斷前以過去 30 天成交額選前 N 名；掉出名單的持倉只賣不買"""

    def _api(self, series, positions=(), avail=1e9, fail_rank=False):
        info = {"symbols": [{"symbol": s, "contractType": "PERPETUAL", "quoteAsset": "USDT",
                             "status": "TRADING", "onboardDate": 0} for s in series]}
        api = _api(closes=(10,) * 10, positions=positions)
        api.client.futures_exchange_info = AsyncMock(side_effect=RuntimeError("down") if fail_rank else None,
                                                     return_value=info)
        api.client.futures_ticker = AsyncMock(return_value=[{"symbol": s, "quoteVolume": "1"} for s in series])
        api.client.futures_account = AsyncMock(return_value={"availableBalance": str(avail)})
        api.get_klines = AsyncMock(side_effect=lambda sym, *_a, **_k: _kl_vol(*series[sym]))
        return api

    UP, DOWN = (10, 10, 10, 10, 12, 1), (10, 10, 10, 10, 8, 1)

    def test_ranks_by_30d_volume_and_buys_top(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9), "CUSDT": (self.UP, 1)}
        cfg = {**CFG, "top_volume": 2, "capital_usdt": 200.0}
        api = self._api(series)
        rows = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW))
        self.assertEqual([r["symbol"] for r in rows], ["BUSDT", "AUSDT"])
        self.assertTrue(all(r["action"] == "buy" for r in rows))
        self.assertAlmostEqual(rows[0]["qty"], 1.0)                 # 200U / 2 名 / 價格 100

    def test_held_outside_top_is_sold_not_bought(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9), "CUSDT": (self.DOWN, 1)}
        pos = [{"symbol": "CUSDT", "side": "LONG", "quantity": 3, "entry_price": 9, "leverage": 1},
               {"symbol": "SOLUSDT", "side": "LONG", "quantity": 3, "entry_price": 9, "leverage": 10}]
        api = self._api(series, positions=pos)
        rows = {r["symbol"]: r for r in asyncio.run(bot.run_cycle(api, {**CFG, "top_volume": 2}, now_ms=NOW))}
        self.assertEqual(rows["CUSDT"]["action"], "sell")           # 掉出名單、跌破均線 → 賣
        self.assertNotIn("SOLUSDT", rows)                           # 舊機器人的 10 倍單不碰

    def test_held_outside_top_keeps_holding_above_sma(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9), "CUSDT": (self.UP, 1)}
        pos = [{"symbol": "CUSDT", "side": "LONG", "quantity": 3, "entry_price": 9, "leverage": 1}]
        api = self._api(series, positions=pos)
        rows = {r["symbol"]: r for r in asyncio.run(bot.run_cycle(api, {**CFG, "top_volume": 2}, now_ms=NOW))}
        self.assertEqual(rows["CUSDT"]["action"], "hold")
        self.assertIn("掉出", rows["CUSDT"]["note"])

    def test_insufficient_balance_skips(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9)}
        api = self._api(series, avail=150)
        rows = asyncio.run(bot.run_cycle(api, {**CFG, "top_volume": 2, "capital_usdt": 200.0}, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["buy", "skip"])   # 第二個只剩 50U
        self.assertIn("可用餘額", rows[1]["note"])
        api.futures_market_order.assert_awaited_once()

    def test_rank_failure_falls_back_to_symbols(self):
        api = self._api({"AUSDT": (self.UP, 5)}, fail_rank=True)
        api.get_klines = AsyncMock(return_value=_kl_vol(self.UP, 1))
        rows = asyncio.run(bot.run_cycle(api, {**CFG, "top_volume": 2, "symbols": ["BTCUSDT"]}, now_ms=NOW))
        self.assertEqual([r["symbol"] for r in rows], ["BTCUSDT"])

    def test_avg_quote_volume_ignores_unclosed(self):
        rows = _kl_vol((1, 1, 1), 10)
        rows[-1][7] = "1000000"                                     # 今天未收盤的不算
        self.assertEqual(bot.avg_quote_volume(rows, NOW), 10.0)


class TestConnectRetry(unittest.TestCase):
    """2026-10-28：使用者電腦 DNS 卡住，api.connect() 一直沒回應 → 要逾時重試，不能卡死或直接停"""

    def _api(self, outcomes):
        api = MagicMock()
        api.client = None
        calls = iter(outcomes)

        async def connect():
            api.client = MagicMock(close_connection=AsyncMock())
            what = next(calls)
            if what == "hang":
                await asyncio.sleep(10)
            elif what == "fail":
                raise OSError("dns")
        api.connect = connect
        return api

    def test_hang_then_success(self):
        api = self._api(["hang", "fail", "ok"])
        asyncio.run(bot.connect_with_retry(api, timeout=0.05, wait=0))
        self.assertIsNotNone(api.client)

    def test_once_gives_up(self):
        api = self._api(["hang"])
        with self.assertRaises(SystemExit) as cm:
            asyncio.run(bot.connect_with_retry(api, attempts=1, timeout=0.05, wait=0))
        self.assertIn("逾時", str(cm.exception))
        self.assertIsNone(api.client)                              # 卡住的連線有關掉


class TestFitQty(unittest.TestCase):
    """2026-10-29：預算 20U 實際只下 15~16U —— 整顆步進的幣被無條件捨去"""

    def test_rounds_to_nearest_within_cap(self):
        self.assertEqual(bot.fit_qty(20, 5.3, 1), 4)            # 3 顆 15.9U → 4 顆 21.2U 較接近
        self.assertEqual(bot.fit_qty(20, 4.636, 1), 4)          # 18.5U vs 23.2U → 4 顆
        self.assertEqual(bot.fit_qty(20, 0.4747, 1), 42)        # 19.94U
        self.assertEqual(bot.fit_qty(20, 0.12345, 0.001), 162.009)

    def test_never_over_cap(self):
        self.assertEqual(bot.fit_qty(20, 9, 1), 2)              # 3 顆 27U 超過 25U 上限 → 2 顆 18U
        self.assertEqual(bot.fit_qty(20, 30, 1), 0)             # 一顆就超過上限 → 0（之後會因低於最小下單被跳過）


class TestTopNLongShort(unittest.TestCase):
    def test_short_below_sma_and_cover_on_reclaim(self):
        import numpy as np
        import pandas as pd
        from backtest import daily_trend as d
        idx = pd.date_range("2024-01-01", periods=200, freq="D", tz="UTC")
        down = pd.Series(np.linspace(30, 10, 200), index=idx)
        closes = pd.DataFrame({"AUSDT": down})
        qvol = pd.DataFrame({"AUSDT": 1.0}, index=idx)
        uni = d.topn_universe(closes, qvol, top_n=1, min_age=90)
        lo = d.topn_sma(closes, closes * 0, uni, top_n=1, mode="long")
        ls = d.topn_sma(closes, closes * 0, uni, top_n=1, mode="ls")
        self.assertAlmostEqual(lo.daily.sum(), 0.0)                 # 一路跌：只做多完全空手
        self.assertGreater(ls.daily.sum(), 0)                       # 多空版做空賺錢
        self.assertEqual(ls.short_trades, 1)
        self.assertLess(ls.long_pct, 1e-9)
        self.assertGreater(ls.short_pct, 0)
        # 先跌、某天一根暴漲到進場價 1.5 倍以上 → 當天收盤站回均線回補，記錄為被軋 50% 以上
        squeeze = pd.Series(np.r_[np.linspace(30, 10, 150), np.full(50, 40.0)], index=idx)
        sq = d.topn_sma(pd.DataFrame({"AUSDT": squeeze}), closes * 0, uni, top_n=1, mode="ls")
        self.assertGreaterEqual(sq.short_up50, 1)


class TestLongShortMode(unittest.TestCase):
    """mode: ls —— 站上均線做多、跌破均線做空；穿越當天先平倉再反手"""

    LS = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "capital_usdt": 100.0}
    UP, DOWN = (10, 10, 10, 10, 12, 1), (10, 10, 10, 10, 8, 1)

    def _orders(self, api):
        return [(c.args[1], c.args[2], c.kwargs.get("reduce_only", False))
                for c in api.futures_market_order.await_args_list]

    def test_short_when_below(self):
        api = _api(closes=self.DOWN)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["short"])
        self.assertEqual(self._orders(api), [("SELL", 1.0, False)])
        api.set_leverage.assert_awaited_with("BTCUSDT", 1)

    def test_long_mode_never_shorts(self):
        api = _api(closes=self.DOWN)
        rows = asyncio.run(bot.run_cycle(api, {**self.LS, "mode": "long"}, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["flat"])
        api.futures_market_order.assert_not_awaited()

    def test_flip_long_to_short(self):
        pos = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": 0.7, "entry_price": 90, "leverage": 1}]
        api = _api(closes=self.DOWN, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["sell", "short"])
        self.assertEqual(self._orders(api), [("SELL", 0.7, True), ("SELL", 1.0, False)])   # 先平多、再開空

    def test_flip_short_to_long(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.7, "entry_price": 90, "leverage": 1}]
        api = _api(closes=self.UP, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["cover", "buy"])
        self.assertEqual(self._orders(api), [("BUY", 0.7, True), ("BUY", 1.0, False)])

    def test_hold_short(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.7, "entry_price": 90, "leverage": 1}]
        api = _api(closes=self.DOWN, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["hold_short"])
        api.futures_market_order.assert_not_awaited()

    def test_paused_covers_but_no_new_long(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.7, "entry_price": 90, "leverage": 1}]
        api = _api(closes=self.UP, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW, allow_buy=False))
        self.assertEqual([r["action"] for r in rows], ["cover", "skip"])
        self.assertIn("暫停", rows[1]["note"])
        self.assertEqual(self._orders(api), [("BUY", 0.7, True)])

    def test_foreign_10x_short_untouched(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 3, "entry_price": 90, "leverage": 10}]
        api = _api(closes=self.UP, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW))
        self.assertEqual(rows[0]["action"], "skip")
        api.futures_market_order.assert_not_awaited()

    def test_dry_run_flip_places_nothing(self):
        pos = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": 0.7, "entry_price": 90, "leverage": 1}]
        api = _api(closes=self.DOWN, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW, dry_run=True))
        self.assertEqual([r["action"] for r in rows], ["sell", "short"])
        api.futures_market_order.assert_not_awaited()

    def test_extra_short_outside_top_covers_without_flip(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9), "CUSDT": (self.UP, 1)}
        pos = [{"symbol": "CUSDT", "side": "SHORT", "quantity": 3, "entry_price": 9, "leverage": 1}]
        api = TestTopVolume()._api(series, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, {**CFG, "mode": "ls", "top_volume": 2}, now_ms=NOW))
        c_rows = [r for r in rows if r["symbol"] == "CUSDT"]
        self.assertEqual([r["action"] for r in c_rows], ["cover", "skip"])          # 掉出名單：只平倉不反手
        self.assertIn(("BUY", 3, True), self._orders(api))

    def test_tracker_records_short(self):
        tracker = MagicMock()
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 1.0, "entry_price": 120, "leverage": 1}]
        api = _api(closes=self.UP, positions=pos, price=100.0)
        asyncio.run(bot.run_cycle(api, self.LS, now_ms=NOW, tracker=tracker))
        close_kw = tracker.record_close.call_args.kwargs
        self.assertAlmostEqual(close_kw["pnl"], 20.0)                                 # 空 120 → 補 100 賺 20
        self.assertIn("站回", close_kw["reason"])
        opened = tracker.record_open.call_args.args[0]
        self.assertEqual((opened["side"], opened["strategy"]), ("LONG", "sma50_ls"))

    def test_desired_side(self):
        self.assertEqual(bot.desired_side([10, 10, 10, 10, 12], 5, "ls"), "LONG")
        self.assertEqual(bot.desired_side([10, 10, 10, 10, 8], 5, "ls"), "SHORT")
        self.assertEqual(bot.desired_side([10] * 5, 5, "ls"), "FLAT")                  # 剛好等於均線：空手
        self.assertEqual(bot.desired_side([10, 10, 10, 10, 8], 5, "long"), "FLAT")
        self.assertIsNone(bot.desired_side([10] * 4, 5, "ls"))


class TestSymbolCapital(unittest.TestCase):
    """2026-11-14：每幣 25U 買不起 BTC（最小 0.001 顆、最小名目 100U）→ 個別標的可指定單筆金額"""

    BTC_INFO = {"filters": [{"filterType": "LOT_SIZE", "stepSize": "0.001"},
                            {"filterType": "MIN_NOTIONAL", "notional": "100"}]}
    CFG25 = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "top_volume": 0, "capital_usdt": 25.0}

    def _api(self, avail):
        api = _api(closes=(10, 10, 10, 10, 8, 1), price=77000.0)
        api.get_symbol_info = AsyncMock(return_value=self.BTC_INFO)
        api.client.futures_account = AsyncMock(return_value={"availableBalance": str(avail)})
        return api

    def test_default_budget_skips_btc(self):
        rec = asyncio.run(bot.run_cycle(self._api(1000), self.CFG25, now_ms=NOW))[0]
        self.assertEqual(rec["action"], "skip")
        self.assertIn("低於最小下單", rec["note"])

    def test_override_opens_btc(self):
        api = self._api(1000)
        cfg = {**self.CFG25, "symbol_capital": {"BTCUSDT": 200}}
        rec = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW))[0]
        self.assertEqual((rec["action"], rec["qty"]), ("short", 0.003))      # 231U，最接近 200U
        api.futures_market_order.assert_awaited_once_with("BTCUSDT", "SELL", 0.003)

    def test_btc_2x_fits_small_balance(self):
        """可用 77.91U：1 倍開不了 0.002 顆（約 131U），BTC 單獨 2 倍只要約 65U 保證金"""
        api = _api(closes=(10, 10, 10, 10, 8, 1), price=65300.0)
        api.get_symbol_info = AsyncMock(return_value=self.BTC_INFO)
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "77.91"})
        cfg = {**self.CFG25, "symbol_capital": {"BTCUSDT": 65}, "symbol_leverage": {"BTCUSDT": 2}}
        rec = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW))[0]
        self.assertEqual((rec["action"], rec["qty"]), ("short", 0.002))
        api.set_leverage.assert_awaited_with("BTCUSDT", 2)
        api.futures_market_order.assert_awaited_once_with("BTCUSDT", "SELL", 0.002)

    def test_btc_2x_position_is_own_and_others_stay_1x(self):
        cfg = {**CFG, "mode": "ls", "symbols": ["BTCUSDT", "ETHUSDT"],
               "symbol_capital": {"BTCUSDT": 65}, "symbol_leverage": {"BTCUSDT": 2}}
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.002, "entry_price": 65300, "leverage": 2},
               {"symbol": "ETHUSDT", "side": "SHORT", "quantity": 0.011, "entry_price": 2200, "leverage": 2}]
        api = _api(closes=(10, 10, 10, 10, 12, 1), positions=pos)         # 收盤站回均線
        rows = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW, allow_buy=False))
        acts = {(r["symbol"], r["action"]) for r in rows}
        self.assertIn(("BTCUSDT", "cover"), acts)                         # 2 倍的 BTC 空單是本策略的 → 照規則回補
        eth = next(r for r in rows if r["symbol"] == "ETHUSDT")
        self.assertEqual(eth["action"], "skip")                           # ETH 設定是 1 倍，2 倍單不是本策略的
        self.assertEqual(bot.own_symbols({p["symbol"]: p for p in pos}, cfg, "ls"), ["BTCUSDT"])

    def test_override_needs_balance(self):
        cfg = {**self.CFG25, "symbol_capital": {"BTCUSDT": 200}}
        rec = asyncio.run(bot.run_cycle(self._api(60), cfg, now_ms=NOW))[0]
        self.assertEqual(rec["action"], "skip")
        self.assertIn("可用餘額", rec["note"])


class TestTopNTakeProfit(unittest.TestCase):
    def _run(self, series, **kw):
        import pandas as pd
        from backtest import daily_trend as d
        idx = pd.date_range("2024-01-01", periods=len(series), freq="D", tz="UTC")
        closes = pd.DataFrame({"AUSDT": pd.Series(series, index=idx)})
        qvol = pd.DataFrame({"AUSDT": 1.0}, index=idx)
        uni = d.topn_universe(closes, qvol, top_n=1, min_age=90)
        return d.topn_sma(closes, closes * 0, uni, top_n=1, mode="ls", **kw)

    def test_short_tp_exits_once_and_stays_out(self):
        import numpy as np
        down = list(np.linspace(30, 10, 200))                       # 一路跌：空單獲利會超過 20%
        base, tp = self._run(down), self._run(down, tp=0.2)
        self.assertEqual(base.tp_exits, 0)
        self.assertEqual(tp.tp_exits, 1)
        self.assertEqual(tp.short_trades, 1)                        # 停利後沒站回均線 → 不再開空
        self.assertGreater(base.daily.sum(), tp.daily.sum())        # 一路跌時停利賺得比較少

    def test_short_tp_reenters_after_reclaim(self):
        import numpy as np
        s = list(np.linspace(30, 20, 120)) + [40.0] * 10 + list(np.linspace(40, 20, 120))
        tp = self._run(s, tp=0.2)
        self.assertGreaterEqual(tp.short_trades, 2)                 # 站回均線後再跌破 → 允許重新開空

    def test_long_tp_only_with_both(self):
        import numpy as np
        up = list(np.linspace(10, 30, 200))
        self.assertEqual(self._run(up, tp=0.2, tp_sides="short").tp_exits, 0)
        self.assertEqual(self._run(up, tp=0.2, tp_sides="both").tp_exits, 1)


class TestLeverageChange(unittest.TestCase):
    """2026-11-16：1 倍 → 2 倍。改之前開的 1 倍倉要繼續管理；新倉用 2 倍；舊機器人的 10 倍單照樣不碰"""

    CFG2 = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "capital_usdt": 100.0,
            "leverage": 2, "also_own_leverages": [1]}
    UP, DOWN = (10, 10, 10, 10, 12, 1), (10, 10, 10, 10, 8, 1)

    def _pos(self, lev, side="SHORT"):
        return [{"symbol": "BTCUSDT", "side": side, "quantity": 0.7, "entry_price": 90, "leverage": lev}]

    def test_old_1x_short_still_managed(self):
        api = _api(closes=self.DOWN, positions=self._pos(1))
        rows = asyncio.run(bot.run_cycle(api, self.CFG2, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["hold_short"])      # 不加碼、不重開
        api.futures_market_order.assert_not_awaited()

    def test_old_1x_short_covers_then_reopens_at_2x(self):
        api = _api(closes=self.UP, positions=self._pos(1))
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "1000"})
        rows = asyncio.run(bot.run_cycle(api, self.CFG2, now_ms=NOW))
        self.assertEqual([r["action"] for r in rows], ["cover", "buy"])
        self.assertEqual(rows[1]["qty"], 2.0)                               # 保證金 100U × 2 倍 ÷ 價格 100
        api.set_leverage.assert_awaited_with("BTCUSDT", 2)

    def test_margin_check_uses_leverage(self):
        api = _api(closes=self.DOWN)
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "101"})
        rows = asyncio.run(bot.run_cycle(api, self.CFG2, now_ms=NOW))
        self.assertEqual((rows[0]["action"], rows[0]["qty"]), ("short", 2.0))   # 名目 200U 只佔 100U 保證金

    def test_10x_still_foreign(self):
        api = _api(closes=self.UP, positions=self._pos(10))
        rows = asyncio.run(bot.run_cycle(api, self.CFG2, now_ms=NOW))
        self.assertEqual(rows[0]["action"], "skip")
        api.futures_market_order.assert_not_awaited()

    def test_without_also_own_1x_would_be_foreign(self):
        api = _api(closes=self.UP, positions=self._pos(1))
        rows = asyncio.run(bot.run_cycle(api, {**self.CFG2, "also_own_leverages": []}, now_ms=NOW))
        self.assertEqual(rows[0]["action"], "skip")


class TestTopNStopLoss(unittest.TestCase):
    _run = TestTopNTakeProfit._run

    def test_short_sl_exits_and_waits_for_reclaim(self):
        import numpy as np
        # 第 90 天進名單時已遠低於均線（空在 10）→ 反彈到 11.5（+15%，仍在均線下）→ 停損；之後不再開空
        s = [30.0] * 60 + list(np.linspace(30, 10, 20)) + [10.0] * 15 + [11.5] * 10
        base, sl = self._run(s), self._run(s, sl=0.10)
        self.assertEqual(base.sl_exits, 0)
        self.assertEqual((sl.sl_exits, sl.short_trades), (1, 1))

    def test_leverage_scales_returns_and_liquidates(self):
        import numpy as np
        down = list(np.linspace(30, 10, 200))
        r1, r2 = self._run(down), self._run(down, lev=2.0)
        self.assertAlmostEqual(r2.daily.sum(), 2 * r1.daily.sum(), places=6)
        self.assertEqual(r1.liquidations, 0)
        squeeze = list(np.linspace(30, 20, 150)) + [19.0, 36.0] + [19.0] * 20   # 一天暴漲，比進場價高 45% 以上
        self.assertGreaterEqual(self._run(squeeze, lev=2.0).liquidations, 1)
        self.assertEqual(self._run(squeeze).liquidations, 0)                     # 1 倍不模擬強平


class TestTakeProfitStopLoss(unittest.TestCase):
    """2026-11-16：空單收盤獲利達 20% 停利、多空單收盤虧損達門檻停損；出場後等收盤回到均線另一側才再進場"""

    C = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "capital_usdt": 100.0,
         "take_profit_short_pct": 20, "stop_loss_pct": 15}
    DOWN, UP = (10, 10, 10, 10, 8, 1), (10, 10, 10, 10, 12, 1)       # 最新已收盤 8（均線下）／12（均線上）

    def _short(self, entry):
        return [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.7, "entry_price": entry, "leverage": 1}]

    def test_exit_rule(self):
        self.assertEqual(bot.exit_rule("SHORT", 10, 8, self.C)[0], "tp")           # 空單 +20%
        self.assertIsNone(bot.exit_rule("SHORT", 10, 8.1, self.C))                  # +19% 還不到
        self.assertEqual(bot.exit_rule("SHORT", 10, 11.5, self.C)[0], "sl")         # 空單 -15%
        self.assertEqual(bot.exit_rule("LONG", 10, 8.5, self.C)[0], "sl")           # 多單 -15%
        self.assertIsNone(bot.exit_rule("LONG", 10, 20, self.C))                    # 多單不設停利
        self.assertIsNone(bot.exit_rule("SHORT", 10, 1, {**self.C, "take_profit_short_pct": 0}))
        self.assertIsNone(bot.exit_rule("SHORT", 0, 8, self.C))

    def test_short_take_profit_then_waits(self):
        locks = {}
        api = _api(closes=self.DOWN, positions=self._short(10))                    # 空在 10，收盤 8 → +20%
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual([r["action"] for r in rows], ["tp_cover"])
        api.futures_market_order.assert_awaited_once_with("BTCUSDT", "BUY", 0.7, reduce_only=True)
        self.assertEqual(locks, {"BTCUSDT": "SHORT"})
        api2 = _api(closes=self.DOWN)                                               # 隔天仍在均線下、已空手
        rows2 = asyncio.run(bot.run_cycle(api2, self.C, now_ms=NOW, locks=locks))
        self.assertEqual([r["action"] for r in rows2], ["wait"])                    # 不馬上再空
        api2.futures_market_order.assert_not_awaited()

    def test_lock_released_after_reclaim_then_shorts_again(self):
        locks = {"BTCUSDT": "SHORT"}
        api = _api(closes=self.UP)                                                  # 收盤站回均線 → 解除，並照規則做多
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual(rows[0]["action"], "buy")
        self.assertEqual(locks, {})
        api2 = _api(closes=self.DOWN)
        self.assertEqual(asyncio.run(bot.run_cycle(api2, self.C, now_ms=NOW, locks=locks))[0]["action"], "short")

    def test_short_stop_loss(self):
        locks = {}
        api = _api(closes=self.DOWN, positions=self._short(6.9))                    # 空在 6.9，收盤 8 → -15.9%
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual(rows[0]["action"], "sl_cover")
        self.assertIn("停損", rows[0]["note"])
        self.assertEqual(locks, {"BTCUSDT": "SHORT@sl"})

    def test_long_stop_loss(self):
        pos = [{"symbol": "BTCUSDT", "side": "LONG", "quantity": 0.7, "entry_price": 15, "leverage": 1}]
        locks = {}
        api = _api(closes=self.UP, positions=pos)                                   # 多在 15，收盤 12 → -20%
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual(rows[0]["action"], "sl_sell")
        api.futures_market_order.assert_awaited_once_with("BTCUSDT", "SELL", 0.7, reduce_only=True)
        self.assertEqual(locks, {"BTCUSDT": "LONG@sl"})

    def test_no_exit_within_thresholds(self):
        api = _api(closes=self.DOWN, positions=self._short(9))                      # +11%：繼續抱
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks={}))
        self.assertEqual(rows[0]["action"], "hold_short")
        api.futures_market_order.assert_not_awaited()

    def test_paused_still_takes_profit(self):
        api = _api(closes=self.DOWN, positions=self._short(10))
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, allow_buy=False, locks={}))
        self.assertEqual(rows[0]["action"], "tp_cover")

    def test_dry_run_changes_nothing(self):
        locks = {}
        api = _api(closes=self.DOWN, positions=self._short(10))
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, dry_run=True, locks=locks))
        self.assertEqual(rows[0]["action"], "tp_cover")
        api.futures_market_order.assert_not_awaited()
        self.assertEqual(locks, {})

    def test_foreign_position_never_exits(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 3, "entry_price": 10, "leverage": 10}]
        api = _api(closes=self.DOWN, positions=pos)
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks={}))
        self.assertEqual(rows[0]["action"], "skip")
        api.futures_market_order.assert_not_awaited()

    def test_tracker_and_state_file(self):
        import tempfile
        from pathlib import Path
        tracker = MagicMock()
        api = _api(closes=self.DOWN, positions=self._short(10), price=8.0)
        asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, tracker=tracker, locks={}))
        kw = tracker.record_close.call_args.kwargs
        self.assertAlmostEqual(kw["pnl"], 1.4)                                      # (10 - 8) × 0.7
        self.assertEqual(kw["reason"], "停利 20%")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "state.json"
            self.assertEqual(bot.load_locks(f), {})                                 # 沒有檔案 → 空
            bot.save_locks({"ZECUSDT": "SHORT"}, f)
            self.assertEqual(bot.load_locks(f), {"ZECUSDT": "SHORT"})
            f.write_text("壞掉的內容", encoding="utf-8")
            self.assertEqual(bot.load_locks(f), {})

    def test_stale_lock_outside_list_is_released(self):
        locks = {"OLDUSDT": "SHORT"}
        api = _api(closes=self.UP)                                                  # OLD 也用同一份 K 線：已站回均線
        asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertNotIn("OLDUSDT", locks)


class TestReenterAfterTakeProfit(unittest.TestCase):
    """2026-11-21：停利後不等待 —— 條件仍成立就立刻用現價重新進場；停損後照樣等待"""

    C = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "capital_usdt": 100.0,
         "take_profit_short_pct": 20, "stop_loss_pct": 20, "lock_after_take_profit": False}
    DOWN = (10, 10, 10, 10, 8, 1)

    def _short(self, entry, lev=1):
        return [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.7, "entry_price": entry, "leverage": lev}]

    def test_tp_then_reshort_same_cycle(self):
        locks = {}
        api = _api(closes=self.DOWN, positions=self._short(10))
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "1000"})
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual([r["action"] for r in rows], ["tp_cover", "short"])
        self.assertIn("立刻重新進場", rows[0]["note"])
        orders = [(c.args[1], c.args[2], c.kwargs.get("reduce_only", False))
                  for c in api.futures_market_order.await_args_list]
        self.assertEqual(orders, [("BUY", 0.7, True), ("SELL", 1.0, False)])       # 先回補、再用現價開新空單
        self.assertEqual(locks, {})

    def test_reentry_uses_new_leverage(self):
        cfg = {**self.C, "leverage": 2, "also_own_leverages": [1]}
        api = _api(closes=self.DOWN, positions=self._short(10, lev=1))
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "1000"})
        rows = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW, locks={}))
        self.assertEqual((rows[1]["action"], rows[1]["qty"]), ("short", 2.0))       # 舊 1 倍單停利後以 2 倍重開
        api.set_leverage.assert_awaited_with("BTCUSDT", 2)

    def test_stop_loss_still_waits(self):
        locks = {}
        api = _api(closes=self.DOWN, positions=self._short(6.5))                    # -23%
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks=locks))
        self.assertEqual([r["action"] for r in rows], ["sl_cover"])
        self.assertEqual(locks, {"BTCUSDT": "SHORT@sl"})
        api2 = _api(closes=self.DOWN)                                               # 停損後仍在均線下 → 等待
        self.assertEqual(asyncio.run(bot.run_cycle(api2, self.C, now_ms=NOW, locks=locks))[0]["action"], "wait")

    def test_paused_tp_does_not_reopen(self):
        api = _api(closes=self.DOWN, positions=self._short(10))
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, allow_buy=False, locks={}))
        self.assertEqual([r["action"] for r in rows], ["tp_cover", "skip"])

    def test_dry_run_places_nothing(self):
        api = _api(closes=self.DOWN, positions=self._short(10))
        rows = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, dry_run=True, locks={}))
        self.assertEqual([r["action"] for r in rows], ["tp_cover", "short"])
        api.futures_market_order.assert_not_awaited()

    def test_tp_locks_dropped_sl_locks_kept(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "state.json"
            bot.save_locks({"ETHUSDT": "SHORT", "SOLUSDT": "SHORT@sl"}, f)          # 停利留下的、停損留下的
            self.assertEqual(bot.load_locks(f), {"ETHUSDT": "SHORT", "SOLUSDT": "SHORT@sl"})
            self.assertEqual(bot.load_locks(f, drop_tp=True), {"SOLUSDT": "SHORT@sl"})
        self.assertEqual(bot.lock_side("SHORT@sl"), "SHORT")
        self.assertIsNone(bot.lock_side(None))


class TestTopNReentry(unittest.TestCase):
    _run = TestTopNTakeProfit._run

    def test_no_lock_stays_short_and_pays_fees(self):
        import numpy as np
        down = list(np.linspace(30, 10, 200))
        base = self._run(down)
        lock = self._run(down, tp=0.2)
        free = self._run(down, tp=0.2, tp_lock=False)
        self.assertGreater(free.tp_exits, lock.tp_exits)            # 重新進場後還能再停利
        self.assertGreater(free.daily.sum(), lock.daily.sum())      # 一路跌：不等待賺得比等待多
        self.assertLess(free.daily.sum(), base.daily.sum())         # 但比完全不停利多付手續費
        self.assertAlmostEqual(base.daily.sum() - free.daily.sum(), free.tp_exits * 2 * 0.0004, places=6)


class TestTopNMidReentry(unittest.TestCase):
    _run = TestTopNTakeProfit._run

    def test_cooldown_and_further_drop_release_tp_wait(self):
        import numpy as np
        down = list(np.linspace(30, 10, 200))                        # 一路跌、從不站回均線
        lock = self._run(down, tp=0.2)
        cool = self._run(down, tp=0.2, tp_cooldown=5)
        drop = self._run(down, tp=0.2, tp_reentry_drop=0.10)
        self.assertEqual(lock.short_trades, 1)                       # 現行：停利後整段都不再空
        self.assertGreater(cool.short_trades, 1)                     # 等 5 天後重新開空
        self.assertGreater(drop.short_trades, 1)                     # 再跌 10% 後重新開空
        self.assertGreater(cool.daily.sum(), lock.daily.sum())

    def test_sl_wait_not_released_by_cooldown(self):
        s = [30.0] * 60 + list(__import__("numpy").linspace(30, 10, 20)) + [10.0] * 15 + [12.5] * 30
        a = self._run(s, tp=0.2, sl=0.10)
        b = self._run(s, tp=0.2, sl=0.10, tp_cooldown=5, tp_reentry_drop=0.10)
        self.assertEqual((a.sl_exits, a.short_trades), (b.sl_exits, b.short_trades))   # 停損的等待不受影響


class TestTopNPyramid(unittest.TestCase):
    _run = TestTopNTakeProfit._run

    def test_short_add_once_and_average_entry(self):
        import numpy as np
        down = list(np.linspace(30, 10, 200))
        base = self._run(down)
        add = self._run(down, add_at=0.10)
        self.assertEqual((base.adds, add.adds), (0, 1))              # 每張單最多加一次
        self.assertEqual(add.max_held, 2)                            # 部位變 2 倍
        self.assertGreater(add.daily.sum(), base.daily.sum())        # 一路跌：加碼賺更多
        self.assertLess(add.daily.sum(), 2 * base.daily.sum())       # 但加碼前那段只有 1 倍

    def test_long_add_only_with_both(self):
        import numpy as np
        up = list(np.linspace(10, 30, 200))
        self.assertEqual(self._run(up, add_at=0.10).adds, 0)
        self.assertEqual(self._run(up, add_at=0.10, add_sides="both").adds, 1)

    def test_add_then_bounce_loses_more(self):
        # 空在 10 → 跌到 8.9 加碼（平均價約 9.42）→ 反彈回 10.5：不加碼小虧，加碼後虧更多
        s = [30.0] * 60 + [20.0] * 20 + [10.0] * 12 + [8.9] * 3 + [10.5] * 6
        self.assertLess(self._run(s, add_at=0.10).daily.sum(), self._run(s).daily.sum())


class TestAlwaysSymbols(unittest.TestCase):
    """2026-12-17：成交量前 N 名之外，固定加入指定標的（美股合約）"""

    UP, DOWN = (10, 10, 10, 10, 12, 1), (10, 10, 10, 10, 8, 1)

    def test_added_on_top_of_top_volume(self):
        series = {"AUSDT": (self.UP, 5), "BUSDT": (self.UP, 9), "NVDAUSDT": (self.DOWN, 0)}
        api = TestTopVolume()._api({"AUSDT": series["AUSDT"], "BUSDT": series["BUSDT"]})
        api.get_klines = AsyncMock(side_effect=lambda sym, *_a, **_k: _kl_vol(*series[sym]))
        cfg = {**CFG, "mode": "ls", "top_volume": 2, "always_symbols": ["NVDAUSDT", "BUSDT"]}
        rows = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW))
        self.assertEqual([r["symbol"] for r in rows], ["BUSDT", "AUSDT", "NVDAUSDT"])   # 不重複、排在名單後
        self.assertEqual(rows[2]["action"], "short")                                    # 照同一套規則

    def test_unknown_symbol_is_skipped_with_hint(self):
        class Invalid(Exception):
            code = -1121
        api = _api(closes=self.UP)
        api.get_klines = AsyncMock(side_effect=Invalid("Invalid symbol."))
        cfg = {**CFG, "symbols": [], "always_symbols": ["SPCXUSDT"]}
        rec = asyncio.run(bot.run_cycle(api, cfg, now_ms=NOW))[0]
        self.assertEqual(rec["action"], "skip")
        self.assertIn("沒有這個代號", rec["note"])
        api.futures_market_order.assert_not_awaited()

    def test_too_new_listing_is_skipped(self):
        api = _api(closes=(10, 12, 1))                                # 只有 2 根已收盤日 K
        rec = asyncio.run(bot.run_cycle(api, {**CFG, "symbols": [], "always_symbols": ["NVDAUSDT"]}, now_ms=NOW))[0]
        self.assertEqual(rec["action"], "skip")
        self.assertIn("日 K 不足", rec["note"])

    def test_find_symbols(self):
        from scripts.find_symbols import match_symbols
        info = {"symbols": [
            {"symbol": "NVDAUSDT", "contractType": "TRADIFI_PERPETUAL", "quoteAsset": "USDT", "status": "TRADING",
             "underlyingType": "EQUITY", "onboardDate": NOW - 20 * DAY,
             "filters": [{"filterType": "MIN_NOTIONAL", "notional": "5"}]},
            {"symbol": "BTCUSDT", "contractType": "PERPETUAL", "quoteAsset": "USDT", "status": "TRADING",
             "underlyingType": "COIN", "onboardDate": 0, "filters": []},
            {"symbol": "TSLAUSDT_260327", "contractType": "CURRENT_QUARTER", "quoteAsset": "USDT"},
            {"symbol": "TSLAUSDC", "contractType": "PERPETUAL", "quoteAsset": "USDC", "underlyingType": "EQUITY"}]}
        # 2026-12-17：美股合約的類型不是 PERPETUAL，原本被濾掉 → 有關鍵字時任何類型都要列出
        got = match_symbols(info, ["nvda", "tsla"], NOW)
        self.assertEqual([r["symbol"] for r in got], ["NVDAUSDT", "TSLAUSDC", "TSLAUSDT_260327"])
        self.assertEqual(got[0]["ctype"], "TRADIFI_PERPETUAL")
        rows = match_symbols(info, [], NOW)                           # 沒有關鍵字 → 非一般加密貨幣的 USDT 永續
        self.assertEqual([(r["symbol"], r["days"], r["min_notional"]) for r in rows], [("NVDAUSDT", 20, 5.0)])


class TestFiveX(unittest.TestCase):
    """2026-12-20：新的單一律 5 倍、停損 10%；之前的 1 倍、2 倍舊倉繼續管理"""

    C = {**CFG, "mode": "ls", "symbols": ["BTCUSDT"], "capital_usdt": 25.0, "leverage": 5,
         "also_own_leverages": [1, 2], "take_profit_short_pct": 20, "stop_loss_pct": 10}
    DOWN, UP = (10, 10, 10, 10, 8, 1), (10, 10, 10, 10, 12, 1)

    def test_new_order_is_5x_and_btc_fits_default_budget(self):
        api = _api(closes=self.DOWN, price=60500.0)
        api.get_symbol_info = AsyncMock(return_value={"filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.001"}, {"filterType": "MIN_NOTIONAL", "notional": "50"}]})
        api.client.futures_account = AsyncMock(return_value={"availableBalance": "30"})
        rec = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW))[0]
        self.assertEqual((rec["action"], rec["qty"]), ("short", 0.002))      # 25U × 5 倍 → 0.002 顆（約 121U）
        api.set_leverage.assert_awaited_with("BTCUSDT", 5)

    def test_old_2x_and_1x_positions_still_managed(self):
        for lev in (1, 2):
            pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.002, "entry_price": 9, "leverage": lev}]
            api = _api(closes=self.DOWN, positions=pos)                       # 空在 9，收盤 8：+11%，續抱
            rec = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW))[0]
            self.assertEqual(rec["action"], "hold_short")

    def test_stop_loss_10pct(self):
        pos = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": 0.002, "entry_price": 7.2, "leverage": 5}]
        api = _api(closes=self.DOWN, positions=pos)                           # 空在 7.2，收盤 8：-11.1%
        rec = asyncio.run(bot.run_cycle(api, self.C, now_ms=NOW, locks={}))[0]
        self.assertEqual(rec["action"], "sl_cover")

    def test_ruin_marks_account_wipeout(self):
        import pandas as pd
        from backtest import daily_trend as d
        idx = pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC")
        res = d.Result(pd.Series(dtype=float), {}, pd.Series([0.1, -1.2, 0.5, 0.5], index=idx))
        out, when = d._with_ruin(res)
        self.assertEqual(when, idx[1])
        self.assertEqual(list(out.daily), [0.1, -1.0, 0.0, 0.0])
        self.assertIsNone(d._with_ruin(d.Result(pd.Series(dtype=float), {}, pd.Series([0.1, -0.5], index=idx[:2])))[1])


class TestExcludeHyped(unittest.TestCase):
    """2026-12-26：BTW 暴漲中被 5 倍做空 → 成交量名單排除 30 天暴漲暴跌的幣"""

    FLAT = [10.0] * 40

    def _api(self, series, positions=()):
        api = TestTopVolume()._api({k: ((10,) * 6, 1) for k in series}, positions=positions)
        api.get_klines = AsyncMock(side_effect=lambda sym, *_a, **_k: _kl_vol(series[sym][0], series[sym][1]))
        return api

    def test_pumped_and_crashed_coins_are_left_out(self):
        pump = [10.0] * 9 + [10.0 + i for i in range(31)]               # 30 天 +200%
        crash = [10.0] * 9 + [10.0 - 0.25 * i for i in range(31)]       # 30 天 -75%
        down = self.FLAT[:-2] + [9.0, 9.0]                              # 一般的幣，收盤在均線下
        series = {"PUMPUSDT": (pump + [1], 99), "CRASHUSDT": (crash + [1], 98),
                  "AUSDT": (down + [1], 5), "BUSDT": (down + [1], 4)}
        cfg = {**CFG, "sma_days": 5, "mode": "ls", "top_volume": 2, "exclude_hyped": True}
        rows = asyncio.run(bot.run_cycle(self._api(series), cfg, now_ms=NOW))
        self.assertEqual([r["symbol"] for r in rows], ["AUSDT", "BUSDT"])           # 妖幣不進名單，由下一名遞補
        off = asyncio.run(bot.run_cycle(self._api(series), {**cfg, "exclude_hyped": False}, now_ms=NOW))
        self.assertEqual([r["symbol"] for r in off], ["PUMPUSDT", "CRASHUSDT"])

    def test_held_hyped_coin_still_managed_but_not_reopened(self):
        crash = [10.0] * 9 + [10.0 - 0.25 * i for i in range(31)]
        down = self.FLAT[:-2] + [9.0, 9.0]
        series = {"CRASHUSDT": (crash + [1], 98), "AUSDT": (down + [1], 5)}
        pos = [{"symbol": "CRASHUSDT", "side": "SHORT", "quantity": 3, "entry_price": 2.6, "leverage": 1}]
        cfg = {**CFG, "sma_days": 5, "mode": "ls", "top_volume": 1, "exclude_hyped": True}
        rows = {r["symbol"]: r for r in asyncio.run(bot.run_cycle(self._api(series, pos), cfg, now_ms=NOW))}
        self.assertEqual(rows["CRASHUSDT"]["action"], "hold_short")                 # 已持有：照樣管理
        self.assertIn("掉出", rows["CRASHUSDT"]["note"])

    def test_backtest_universe_filter(self):
        import numpy as np
        import pandas as pd
        from backtest import daily_trend as d
        idx = pd.date_range("2024-01-01", periods=200, freq="D", tz="UTC")
        steady = pd.Series(10.0, index=idx)
        pump = pd.Series(np.r_[np.full(150, 10.0), np.linspace(10, 80, 50)], index=idx)   # 最後 30 天 +115%
        closes = pd.DataFrame({"PUMPUSDT": pump, "AUSDT": steady})
        qvol = pd.DataFrame({"PUMPUSDT": 9.0, "AUSDT": 1.0}, index=idx)
        base = d.topn_universe(closes, qvol, top_n=1)
        filt = d.topn_universe(closes, qvol, top_n=1, max_rise=1.0, max_drop=-0.6)
        self.assertTrue(base["PUMPUSDT"].iloc[-1])
        self.assertFalse(filt["PUMPUSDT"].iloc[-1])                                 # 暴漲中：被排除
        self.assertTrue(filt["AUSDT"].iloc[-1])                                     # 下一名遞補
        self.assertTrue(filt["PUMPUSDT"].iloc[120])                                 # 還沒暴漲時照常在名單內
