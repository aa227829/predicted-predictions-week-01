"""Unit tests for bot.py (strategy v0.6). Stdlib only: python3 -m unittest discover -s tests -v

No network, no real API key, no real orders: every order path runs in
dry-run mode against simulated fills. Run from repo/.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot


def fresh_cfg(**over):
    cfg = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text())
    cfg.update(over)
    return cfg


def fresh_state():
    return bot.default_state()


class TestSignals(unittest.TestCase):
    def test_ma_crossover_positive(self):
        # flat 0.50 for 72 readings, then rising: fast > slow
        prices = [0.50] * 72 + [0.51] * 12
        d = bot.signal_d(prices, 12, 72)
        self.assertIsNotNone(d)
        self.assertGreater(d, 0.008)

    def test_ma_crossover_negative(self):
        prices = [0.50] * 72 + [0.49] * 12
        d = bot.signal_d(prices, 12, 72)
        self.assertLess(d, -0.008)

    def test_history_too_short_returns_none(self):
        self.assertIsNone(bot.signal_d([0.50] * 71, 12, 72))
        self.assertIsNone(bot.signal_d([0.50] * 11, 12, 72))

    def test_threshold_boundary(self):
        # d exactly at +0.8% must NOT trigger (strict >)
        prices = [0.50] * 72 + [0.504] * 12  # fast 0.504, slow ~0.5007 -> d ~0.66%
        d = bot.signal_d(prices, 12, 72)
        self.assertLess(abs(d), 0.008)

    def test_confirm_needs_two_consecutive(self):
        self.assertEqual(bot.confirm_count([0.009, 0.009], 0.008, 1), 2)
        self.assertEqual(bot.confirm_count([0.009, 0.001], 0.008, 1), 0)
        self.assertEqual(bot.confirm_count([0.009, None, 0.009], 0.008, 1), 1)
        self.assertEqual(bot.confirm_count([-0.009, -0.010], 0.008, -1), 2)

    def test_price_band_filter(self):
        cfg = fresh_cfg()
        self.assertEqual(bot.price_band_action(0.50, cfg), "ok")
        self.assertEqual(bot.price_band_action(0.15, cfg), "ok")
        self.assertEqual(bot.price_band_action(0.85, cfg), "ok")
        self.assertEqual(bot.price_band_action(0.09, cfg), "no_add")
        self.assertEqual(bot.price_band_action(0.91, cfg), "no_add")

    def test_extreme_price_halve(self):
        cfg = fresh_cfg()
        self.assertEqual(bot.price_band_action(0.04, cfg), "halve")
        self.assertEqual(bot.price_band_action(0.96, cfg), "halve")
        self.assertEqual(bot.price_band_action(0.05, cfg), "halve")
        self.assertEqual(bot.price_band_action(0.95, cfg), "halve")


class TestFreezeAndCircuit(unittest.TestCase):
    def test_freeze_fields(self):
        self.assertEqual(bot.is_frozen({"close_only": False, "status": "active", "tradable": True, "resolution_status": "open"})[0], False)
        self.assertEqual(bot.is_frozen({"close_only": True, "status": "active", "tradable": True, "resolution_status": "open"})[0], True)
        self.assertEqual(bot.is_frozen({"close_only": False, "status": "closed", "tradable": True, "resolution_status": "open"})[0], True)
        self.assertEqual(bot.is_frozen({"close_only": False, "status": "active", "tradable": False, "resolution_status": "open"})[0], True)
        self.assertEqual(bot.is_frozen({"close_only": False, "status": "active", "tradable": True, "resolution_status": "proposed"})[0], True)

    def test_circuit_minus_1_halts_new(self):
        cfg, st = fresh_cfg(), fresh_state()
        self.assertEqual(bot.check_circuit_breakers(st, cfg, -0.010, bot.utcnow()), "halt_new")
        self.assertIsNotNone(st["halted_until"])

    def test_circuit_minus_2_flattens(self):
        cfg, st = fresh_cfg(), fresh_state()
        self.assertEqual(bot.check_circuit_breakers(st, cfg, -0.021, bot.utcnow()), "flatten")

    def test_circuit_small_loss_ok(self):
        cfg, st = fresh_cfg(), fresh_state()
        self.assertEqual(bot.check_circuit_breakers(st, cfg, -0.005, bot.utcnow()), "ok")

    def test_consecutive_losses_pause(self):
        cfg, st = fresh_cfg(), fresh_state()
        st["consecutive_losses"] = 3
        self.assertEqual(bot.check_circuit_breakers(st, cfg, 0.0, bot.utcnow()), "halt_new")

    def test_wind_down_three_branches(self):
        cfg, st = fresh_cfg(), fresh_state()
        st["wind_down_done"] = {"half": True, "final": False, "satellite": True}
        now = bot.parse_ts("2027-01-02T19:00:00Z")
        self.assertEqual(bot.wind_down_action(st, cfg, {}, now, 0.005), "flat")       # profit -> flat
        self.assertEqual(bot.wind_down_action(st, cfg, {}, now, -0.005), "half_or_flat")  # small loss -> half
        self.assertEqual(bot.wind_down_action(st, cfg, {}, now, -0.015), "flat")      # big loss -> flat
        self.assertEqual(bot.wind_down_action(st, cfg, {}, bot.parse_ts("2027-01-01T12:00:00Z"), 0.0), "none")

    def test_contract_symbol_matches_kit_rule(self):
        sym = bot.contract_symbol("us-strike-on-cuba-by-december-31", "YES", "tok123")
        self.assertTrue(sym.endswith("_YES.POLYMARKET"))
        self.assertLessEqual(len(sym), 64)
        long_sym = bot.contract_symbol("x" * 100, "NO", "tok123")
        self.assertLessEqual(len(long_sym), 64)
        self.assertTrue(long_sym.endswith("_NO.POLYMARKET"))


class TestTagsAndState(unittest.TestCase):
    def test_tag_format_and_monotonic(self):
        st = fresh_state()
        t1 = bot.next_tag(st, "abcdef01")
        t2 = bot.next_tag(st, "abcdef01")
        self.assertRegex(t1, r"^mf1\.abcdef01\.\d+$")
        n1, n2 = int(t1.rsplit(".", 1)[1]), int(t2.rsplit(".", 1)[1])
        self.assertEqual(n2, n1 + 1)

    def test_tag_no_reuse_after_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            store = bot.StateStore(path)
            bot.next_tag(store.data, "abcdef01")
            bot.next_tag(store.data, "abcdef01")
            used = store.data["tag_seq"]
            store.save()
            store2 = bot.StateStore(path)
            t = bot.next_tag(store2.data, "abcdef01")
            self.assertGreater(int(t.rsplit(".", 1)[1]), used)

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            store = bot.StateStore(path)
            store.data["fills_count"] = 7
            store.data["prices"]["X_YES.POLYMARKET"] = [[123.0, 0.5], [124.0, 0.51]]
            store.save()
            store2 = bot.StateStore(path)
            self.assertEqual(store2.data["fills_count"], 7)
            self.assertEqual(len(store2.data["prices"]["X_YES.POLYMARKET"]), 2)

    def test_lock_blocks_overlap(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            with bot.CycleLock(path) as first:
                self.assertTrue(first.acquired)
                with bot.CycleLock(path) as second:
                    self.assertFalse(second.acquired)

    def test_lock_stale_recovered(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            lock = path.with_suffix(".lock")
            lock.write_text("999999")
            old = time.time() - 700
            os.utime(lock, (old, old))
            with bot.CycleLock(path) as fresh:
                self.assertTrue(fresh.acquired)


class TestDryRunFlow(unittest.TestCase):
    def _seeded(self, readings=71):
        cfg = fresh_cfg()
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        st["picked"] = {"date": bot.utcnow().strftime("%Y-%m-%d"), "core": [sym], "satellite": []}
        st["picked_meta"][sym] = {"expiry": "2027-07-01T00:00:00Z", "theme": "cuba",
                                  "volume24h": 60000, "spread": 0.005, "token": "dry", "pool": "core"}
        # Rising series so the REAL d exceeds +0.8%: 60 flat at 0.48,
        # then 12 readings climbing to ~0.52 (fast ~0.51 vs slow ~0.485).
        flat = [0.48] * 60
        climb = [0.48 + 0.0033 * i for i in range(1, 13)]
        series = (flat + climb)[:readings] if readings < 72 else flat + climb
        st["prices"][sym] = [[time.time() - (len(series) - i) * 300, p]
                             for i, p in enumerate(series)]
        st["d_hist"] = {sym: [0.009, 0.009]}
        return cfg, st, sym

    def test_dry_run_cycle_opens_position(self):
        cfg, st, sym = self._seeded()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        out = bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertIn(sym, st["positions"])
        self.assertGreater(st["fills_count"], 0)
        self.assertTrue(all(bot.TAG_RE.match(r["tag"]) for r in st["orders_today"]))
        self.assertEqual(out["orders"], 1)

    def test_dry_run_never_posts(self):
        cfg, st, sym = self._seeded()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(client.simulated_orders, st["orders_today"])
        # no HTTP was attempted: simulated orders carry no receipt
        self.assertTrue(all(r["status"] == "simulated" for r in st["orders_today"]))

    def test_frozen_symbol_gets_no_new_position(self):
        cfg, st, sym = self._seeded()
        st["_dry_frozen"] = [sym]
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])
        # frozen readings must not enter the MA series (seeded 71 rows)
        self.assertEqual(len(st["prices"][sym]), 71)

    def test_history_too_short_no_trade(self):
        cfg, st, sym = self._seeded(readings=10)
        st["d_hist"] = {sym: [0.009, 0.009]}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])

    def test_check_config_ok_and_bad(self):
        repo = Path(__file__).resolve().parent.parent
        self.assertEqual(bot.check_config(fresh_cfg(), repo), [])
        bad = fresh_cfg(signal_threshold=0.9, fast_window=72, slow_window=12)
        self.assertGreater(len(bot.check_config(bad, repo)), 0)

    def test_probe_prints_only(self):
        cfg, st, sym = self._seeded()
        rc = bot.run_probe(cfg, st, "abcdef01")
        self.assertEqual(rc, 0)
        self.assertEqual(st["fills_count"], 0)  # probe places nothing

    def test_fallback_blocks_new_opens_after_3(self):
        cfg, st, sym = self._seeded()
        st["fallback_readings"] = {sym: 4}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])

    def test_topup_checkpoint_rotates_strongest_leg(self):
        import datetime as _dt
        from unittest import mock
        cfg, st, sym = self._seeded()
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "cuba", "batch": 2}
        st["fills_count"] = 3
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 30, 13, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["topup_done"], 1)
        self.assertEqual(st["fills_count"], 5)  # sell-half + buy-back = +2
        kinds = [o["kind"] for o in st["orders_today"]]
        self.assertIn("topup-sell-checkpoint1", kinds)
        self.assertIn("open-batch1", kinds)

    def test_winddown_flat_closes_all_on_profit(self):
        import datetime as _dt
        from unittest import mock
        cfg, st, sym = self._seeded()
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "cuba", "batch": 2}
        st["wind_down_done"] = {"half": True, "final": False, "satellite": True}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2027, 1, 2, 19, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])  # cum pnl 0 -> flat branch
        self.assertTrue(st["wind_down_done"]["final"])


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------- v0.3 additions
def _rising_series():
    flat = [0.48] * 60
    climb = [0.48 + 0.0033 * i for i in range(1, 13)]
    return flat + climb


def _seed_legs(st, legs):
    """legs: [(symbol, expiry)] -- rising series + confirmed d for each."""
    syms = [s for s, _ in legs]
    st["picked"] = {"date": bot.utcnow().strftime("%Y-%m-%d"), "core": syms, "satellite": []}
    st["d_hist"] = {}
    for sym, expiry in legs:
        st["picked_meta"][sym] = {"expiry": expiry, "theme": "other", "volume24h": 60000,
                                  "spread": 0.005, "token": "dry", "pool": "core"}
        series = _rising_series()
        st["prices"][sym] = [[time.time() - (len(series) - i) * 300, p]
                             for i, p in enumerate(series)]
        st["d_hist"][sym] = [0.009, 0.009]
    return syms


class TestPriceSourceV03(unittest.TestCase):
    def test_price_buy_is_bid_sell_is_ask(self):
        # v0.4 correction, real recorded values (2026-12-27 12:10 CST,
        # urllib, 12/12 calls 200): side=BUY returns the BID, side=SELL
        # returns the ASK. YES token BUY 0.001 / SELL 0.002.
        from unittest import mock
        seen = []

        def fake_get(url, timeout=15):
            seen.append(url)
            if "side=BUY" in url:
                return {"price": "0.001"}
            if "side=SELL" in url:
                return {"price": "0.002"}
            raise AssertionError(f"unexpected url {url}")

        with mock.patch.object(bot, "http_get_json", side_effect=fake_get):
            out = bot.fetch_price_mid("https://clob.polymarket.com", "tok123")
        self.assertIsNotNone(out)
        mid, bid, ask, _ts = out
        self.assertAlmostEqual(mid, 0.0015)
        self.assertAlmostEqual(bid, 0.001)  # BUY side = best bid
        self.assertAlmostEqual(ask, 0.002)  # SELL side = best ask
        self.assertGreater(ask, bid)
        self.assertTrue(any("token_id=tok123" in u for u in seen))
        self.assertTrue(all("tokenID=" not in u for u in seen))  # tokenID= -> 400 for every token
        self.assertEqual(len(seen), 2)

    def test_price_no_token_real_recorded_values(self):
        # NO token, same session: BUY 0.998 / SELL 0.999 -> mid 0.9985.
        from unittest import mock

        def fake_get(url, timeout=15):
            return {"price": "0.998"} if "side=BUY" in url else {"price": "0.999"}

        with mock.patch.object(bot, "http_get_json", side_effect=fake_get):
            out = bot.fetch_price_mid("https://clob.polymarket.com", "tok456")
        self.assertIsNotNone(out)
        mid, bid, ask, _ts = out
        self.assertAlmostEqual(mid, 0.9985)
        self.assertAlmostEqual(bid, 0.998)
        self.assertAlmostEqual(ask, 0.999)

    def test_old_inverted_mapping_would_reject_valid_quotes(self):
        # Regression lock: under the v0.3 inverted mapping (ask=BUY,
        # bid=SELL) both real recorded quote pairs look crossed
        # (ask < bid) and the ask<bid guard rejects them -- every valid
        # quote was dropped, so live mode could never trade. The
        # corrected mapping must accept both pairs.
        from unittest import mock
        for buy, sell in (("0.001", "0.002"), ("0.998", "0.999")):
            ask_old, bid_old = float(buy), float(sell)
            self.assertLess(ask_old, bid_old)  # old mapping: crossed

            def fake_get(url, timeout=15, _b=buy, _s=sell):
                return {"price": _b} if "side=BUY" in url else {"price": _s}

            with mock.patch.object(bot, "http_get_json", side_effect=fake_get):
                self.assertIsNotNone(
                    bot.fetch_price_mid("https://clob.polymarket.com", "tok"),
                    f"valid quote BUY {buy} / SELL {sell} must not be rejected")

    def test_price_failure_returns_none(self):
        from unittest import mock
        import urllib.error
        with mock.patch.object(bot, "http_get_json",
                               side_effect=urllib.error.URLError("down")):
            self.assertIsNone(bot.fetch_price_mid("https://clob.polymarket.com", "tok"))
        with mock.patch.object(bot, "http_get_json", return_value={"nope": 1}):
            self.assertIsNone(bot.fetch_price_mid("https://clob.polymarket.com", "tok"))

        def crossed(url, timeout=15):
            # Genuinely crossed under the corrected mapping: BUY (bid)
            # 0.190 > SELL (ask) 0.180, so bid > ask -> None.
            return {"price": "0.190"} if "side=BUY" in url else {"price": "0.180"}

        with mock.patch.object(bot, "http_get_json", side_effect=crossed):
            self.assertIsNone(bot.fetch_price_mid("https://clob.polymarket.com", "tok"))

    def test_fetch_prices_uses_price_endpoint(self):
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        st["picked_meta"][sym]["token"] = "tok123"

        def fake_get(url, timeout=15):
            # Corrected direction: BUY 0.180 = bid, SELL 0.190 = ask.
            return {"price": "0.180"} if "side=BUY" in url else {"price": "0.190"}

        with mock.patch.object(bot, "http_get_json", side_effect=fake_get):
            mids, spreads, quote_ts = bot._fetch_prices(cfg, st, [sym], False, {})
        self.assertAlmostEqual(mids[sym], 0.185)
        self.assertAlmostEqual(spreads[sym], 0.01)
        self.assertIn(sym, quote_ts)

    def test_quote_skew(self):
        self.assertFalse(bot.quote_skew_exceeded({}))
        self.assertFalse(bot.quote_skew_exceeded({"a": 1000.0}))
        self.assertFalse(bot.quote_skew_exceeded({"a": 1000.0, "b": 1060.0}))  # exactly 60s: ok
        self.assertTrue(bot.quote_skew_exceeded({"a": 1000.0, "b": 1061.0}))


class TestSignalVoidV03(unittest.TestCase):
    def _skewed_fetch(self):
        real_fetch = bot._fetch_prices

        def skewed(cfg, state, symbols, dry_run, summary):
            mids, spreads, qts = real_fetch(cfg, state, symbols, dry_run, summary)
            base = time.time()
            qts = {s: base + (120.0 if i else 0.0) for i, s in enumerate(qts)}
            state["quote_ts"] = dict(qts)
            return mids, spreads, qts

        return skewed

    def test_skewed_quotes_void_signal_no_open(self):
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z"),
                        ("DEMO_SATOSHI_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        with mock.patch.object(bot, "_fetch_prices", side_effect=self._skewed_fetch()):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["positions"], {})
        self.assertEqual(st["fills_count"], 0)

    def test_unskewed_quotes_open_both_legs(self):
        cfg, st = fresh_cfg(), fresh_state()
        _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z"),
                        ("DEMO_SATOSHI_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(len(st["positions"]), 2)
        self.assertEqual(st["fills_count"], 2)

    def test_skewed_quotes_still_allow_price_stop(self):
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        syms = _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z"),
                               ("DEMO_SATOSHI_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
        sym = syms[0]
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.60, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "other", "batch": 2}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        with mock.patch.object(bot, "_fetch_prices", side_effect=self._skewed_fetch()):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])  # -8% stop still executed
        self.assertGreater(st["fills_count"], 0)


class TestHalveFallbackV03(unittest.TestCase):
    def _halve_setup(self):
        cfg = fresh_cfg()
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        st["prices"][sym] = [[time.time() - 300, 0.50], [time.time(), 0.50]]
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "other", "batch": 2}
        pos = dict(st["positions"][sym])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        return cfg, st, sym, pos, client

    def test_limit_fail_market_retry_then_pending(self):
        from unittest import mock
        cfg, st, sym, pos, client = self._halve_setup()
        summary = {"actions": [], "orders": 0, "skipped": []}
        results = [{"filled_qty": 0}, {"filled_qty": 0}]
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return results.pop(0)

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            # 1st call: limit halve does not fill -> pending, no circuit set
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 1)
            self.assertEqual(calls, [("extreme-price-halve", "limit")])
            self.assertIn(sym, st["halve_pending"])
            self.assertFalse(st["halve_pending"][sym]["market_tried"])
            self.assertIsNone(st.get("halted_until"))
            # 2nd call, still inside 2 cycles: no new order
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 0)
            self.assertEqual(len(calls), 1)
            # 3rd call, 601s later: market retry, also fails -> pending-clearance
            st["halve_pending"][sym]["limit_ts"] = time.time() - 601
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 1)
            self.assertEqual(calls[-1], ("extreme-price-halve-market-retry", "market"))
            self.assertIn(sym, st["pending_clearance"])
            self.assertIsNone(st.get("halted_until"))  # halve failure never halts the book
            # 4th call: market already tried -> no infinite retry loop
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 0)
            self.assertEqual(len(calls), 2)
            # late fill (position shrank) clears the pending flags
            pos["qty"] = 1500.0
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 0)
            self.assertEqual(st["halve_pending"], {})
            self.assertEqual(st["pending_clearance"], [])

    def test_pending_halve_accepted_at_winddown_decide(self):
        import datetime as _dt
        from unittest import mock
        cfg, st, sym, pos, client = self._halve_setup()
        st["halve_pending"][sym] = {"first_ts": time.time() - 3600, "limit_ts": time.time() - 3600,
                                    "market_tried": True, "kind": "extreme-price-halve",
                                    "qty_before": 3000.0}
        st["pending_clearance"] = [sym]
        fake_now = _dt.datetime(2027, 1, 2, 18, 30, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            with mock.patch.object(bot, "place_order", return_value={"filled_qty": 0}):
                bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["halve_pending"], {})
        self.assertEqual(st["pending_clearance"], [])


class TestHalveMarketSlippageCapV05(unittest.TestCase):
    """Section 5.1 (v0.5): the market retry of a failed halve has a
    slippage cap -- it must not fire blind into a thin book."""

    def _pending_halve(self, ref_mid=0.50, mid_now=0.50, spread=None):
        cfg, st, sym, pos, client = TestHalveFallbackV03()._halve_setup()
        st["halve_pending"][sym] = {"first_ts": time.time() - 3600,
                                    "limit_ts": time.time() - 601,
                                    "market_tried": False, "kind": "extreme-price-halve",
                                    "qty_before": 3000.0, "ref_mid": ref_mid}
        st["prices"][sym] = [[time.time() - 300, ref_mid], [time.time(), mid_now]]
        if spread is not None:
            st["last_spreads"][sym] = spread
        return cfg, st, sym, pos, client

    def test_market_retry_skipped_when_mid_moved_beyond_cap(self):
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.50, mid_now=0.46)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 0)
        self.assertEqual(calls, [])  # no market order fired
        self.assertIn(sym, st["halve_pending"])
        self.assertFalse(st["halve_pending"][sym]["market_tried"])  # may retry if price recovers
        self.assertTrue(st["halve_pending"][sym]["market_deferred"])
        self.assertIsNone(st.get("halted_until"))  # skipping never halts the book

    def test_market_retry_skipped_when_spread_too_wide(self):
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.50, mid_now=0.50,
                                                        spread=0.05)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 0)
        self.assertEqual(calls, [])
        self.assertFalse(st["halve_pending"][sym]["market_tried"])
        self.assertTrue(st["halve_pending"][sym]["market_deferred"])

    def test_market_retry_allowed_within_cap(self):
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.50, mid_now=0.49,
                                                        spread=0.005)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 1500.0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 1)
        self.assertEqual(calls, [("extreme-price-halve-market-retry", "market")])
        self.assertEqual(st["halve_pending"], {})

    def test_market_retry_fires_after_price_recovers(self):
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.50, mid_now=0.46)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 1500.0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
            self.assertEqual(n, 0)
            self.assertEqual(calls, [])
            # price recovers to -1% vs ref (inside the 3% cap): retry fires
            st["prices"][sym].append([time.time(), 0.495])
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 1)
        self.assertEqual(calls, [("extreme-price-halve-market-retry", "market")])
        self.assertEqual(st["halve_pending"], {})

    def test_extreme_price_floor_lets_retry_fire(self):
        # v0.6 (乌萨奇): at ref_mid 0.05 the old relative-only cap was
        # 0.0015 points (1.5 ticks) and the retry was skipped almost
        # always. The 0.005-point floor lets a 0.002-point adverse move
        # (4% of ref, still just noise at this price) fire the retry:
        # cap = max(3% x 0.05, 0.005) = 0.005 points, 0.002 < 0.005.
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.05, mid_now=0.048)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 1500.0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 1)
        self.assertEqual(calls, [("extreme-price-halve-market-retry", "market")])
        self.assertEqual(st["halve_pending"], {})

    def test_extreme_price_above_floor_still_skips(self):
        # Same extreme price, but the adverse move (0.006 points, 12% of
        # ref) clears the 0.005-point floor: the retry stays skipped and
        # may be retried later if the price recovers.
        from unittest import mock
        cfg, st, sym, pos, client = self._pending_halve(ref_mid=0.05, mid_now=0.044)
        summary = {"actions": [], "orders": 0, "skipped": []}
        calls = []

        def fake_place(*args, **kwargs):
            calls.append((kwargs.get("kind"), kwargs.get("order_type", "limit")))
            return {"filled_qty": 1500.0}

        with mock.patch.object(bot, "place_order", side_effect=fake_place):
            n = bot._attempt_halve(cfg, st, client, "abcdef01", sym, pos, 100000.0,
                                   "extreme-price-halve", True, summary)
        self.assertEqual(n, 0)
        self.assertEqual(calls, [])
        self.assertFalse(st["halve_pending"][sym]["market_tried"])
        self.assertTrue(st["halve_pending"][sym]["market_deferred"])
        self.assertIsNone(st.get("halted_until"))  # skipping never halts the book


class TestQuoteSpanLoggingV05(unittest.TestCase):
    """Section 4.1 (v0.5): the quote timestamp span is logged every cycle
    and MA readings are marked non-synchronous."""

    def _mild_skew_fetch(self, span_sec=10.0):
        real_fetch = bot._fetch_prices

        def mild(cfg, state, symbols, dry_run, summary):
            mids, spreads, qts = real_fetch(cfg, state, symbols, dry_run, summary)
            base = time.time()
            qts = {s: base + (span_sec if i else 0.0) for i, s in enumerate(qts)}
            state["quote_ts"] = dict(qts)
            return mids, spreads, qts

        return mild

    def test_ten_second_span_logged_signal_not_void(self):
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z"),
                        ("DEMO_SATOSHI_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        with mock.patch.object(bot, "_fetch_prices", side_effect=self._mild_skew_fetch(10.0)):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertAlmostEqual(st["last_quote_span_sec"], 10.0, places=0)
        self.assertEqual(len(st["positions"]), 2)  # span < 60s: signal not void


class TestBookOrderingV06(unittest.TestCase):
    """Section 4.1 (v0.6): /book bids ascend, asks descend -- best bid is
    max(bids), best ask is min(asks). Taking [0] returns garbage
    0.001/0.999. Regression lock: if the exchange ever changes the
    ordering, this test fails first instead of the bot silently trading
    on garbage quotes. Payload shape mirrors the real 2026-12-27 14:41
    CST Cuba YES book."""

    def _cuba_yes_book(self):
        # bids ascending (worst first), asks descending (worst first).
        return {"bids": [{"price": "0.001", "size": "100"},
                         {"price": "0.050", "size": "200"},
                         {"price": "0.153", "size": "86"}],
                "asks": [{"price": "0.999", "size": "50"},
                         {"price": "0.300", "size": "120"},
                         {"price": "0.154", "size": "1207"}]}

    def test_best_is_max_bid_min_ask_not_first(self):
        from unittest import mock
        book = self._cuba_yes_book()
        seen = []

        def fake_get(url, timeout=15):
            seen.append(url)
            return book

        with mock.patch.object(bot, "http_get_json", side_effect=fake_get):
            out = bot.fetch_book_mid("https://clob.polymarket.com", "tok123")
        self.assertIsNotNone(out)
        mid, bid, ask, _ts = out
        self.assertAlmostEqual(bid, 0.153)   # max(bids), NOT bids[0] = 0.001
        self.assertAlmostEqual(ask, 0.154)   # min(asks), NOT asks[0] = 0.999
        self.assertAlmostEqual(mid, 0.1535)
        self.assertTrue(any("token_id=tok123" in u for u in seen))
        self.assertTrue(all("tokenID=" not in u for u in seen))  # tokenID= -> 400

    def test_first_element_is_garbage(self):
        # Documents the trap itself: [0] on each side is the worst price.
        book = self._cuba_yes_book()
        self.assertEqual(float(book["bids"][0]["price"]), 0.001)
        self.assertEqual(float(book["asks"][0]["price"]), 0.999)
        self.assertLess(float(book["bids"][0]["price"]),
                        float(book["bids"][-1]["price"]))   # bids ascend
        self.assertGreater(float(book["asks"][0]["price"]),
                           float(book["asks"][-1]["price"]))  # asks descend

    def test_empty_or_crossed_book_returns_none(self):
        from unittest import mock
        for payload in ({"bids": [], "asks": [{"price": "0.154", "size": "1"}]},
                        {"bids": [{"price": "0.200", "size": "1"}],
                         "asks": [{"price": "0.190", "size": "1"}]},  # crossed
                        {"nope": 1}):
            with mock.patch.object(bot, "http_get_json", return_value=payload):
                self.assertIsNone(
                    bot.fetch_book_mid("https://clob.polymarket.com", "tok"),
                    f"payload {payload} must not produce a quote")

    def test_failure_returns_none(self):
        from unittest import mock
        import urllib.error
        with mock.patch.object(bot, "http_get_json",
                               side_effect=urllib.error.URLError("down")):
            self.assertIsNone(bot.fetch_book_mid("https://clob.polymarket.com", "tok"))


class TestWindDownSettlementV03(unittest.TestCase):
    def test_keep_leg_must_settle_after_cutoff(self):
        import datetime as _dt
        from unittest import mock
        cfg = fresh_cfg()
        st = fresh_state()
        sym_keep = "DEMO_KEEP_YES.POLYMARKET"
        sym_flat = "DEMO_SOON_YES.POLYMARKET"
        st["picked"] = {"date": "2027-01-02", "core": [sym_keep, sym_flat], "satellite": []}
        st["wind_down_done"] = {"half": True, "final": False, "satellite": True}
        st["day_start_date"] = "2027-01-02"
        st["day_start_equity"] = 100000.0
        st["d_hist"] = {sym_keep: [0.0], sym_flat: [0.0]}
        for sym, expiry in ((sym_keep, "2027-07-01T00:00:00Z"),
                            (sym_flat, "2027-01-02T12:00:00Z")):
            st["picked_meta"][sym] = {"expiry": expiry, "theme": "other", "volume24h": 60000,
                                      "spread": 0.005, "token": "dry", "pool": "core"}
            st["prices"][sym] = [[time.time() - (72 - i) * 300, 0.50] for i in range(72)]
            st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                    "side": "long", "theme": "other", "batch": 2}
        positions = {s: dict(v) for s, v in st["positions"].items()}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2027, 1, 2, 19, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            with mock.patch.object(bot, "equity_and_positions", return_value=(99500.0, positions)):
                bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        # small loss (-0.5%): leg settling after the cutoff is kept at half...
        self.assertIn(sym_keep, st["positions"])
        self.assertAlmostEqual(st["positions"][sym_keep]["qty"], 1500.0)
        # ...leg settling BEFORE the cutoff is flattened even in this branch
        self.assertNotIn(sym_flat, st["positions"])


class TestEntryGatesV03(unittest.TestCase):
    def test_no_new_open_after_last_entry_cutoff(self):
        import datetime as _dt
        from unittest import mock
        fake_now = _dt.datetime(2027, 1, 1, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            cfg, st = fresh_cfg(), fresh_state()
            _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
            client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["positions"], {})

    def test_no_new_open_within_48h_of_expiry(self):
        import datetime as _dt
        from unittest import mock
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            cfg, st = fresh_cfg(), fresh_state()
            _seed_legs(st, [("DEMO_SOON_YES.POLYMARKET", "2026-12-29T00:00:00Z"),  # 36h: banned
                            ("DEMO_FAR_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
            client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn("DEMO_SOON_YES.POLYMARKET", st["positions"])
        self.assertIn("DEMO_FAR_YES.POLYMARKET", st["positions"])


class TestTopupV03(unittest.TestCase):
    def test_topup_skipped_with_no_positions(self):
        import datetime as _dt
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        st["picked"] = {"date": "2026-12-30", "core": [sym], "satellite": []}
        st["picked_meta"][sym] = {"expiry": "2027-07-01T00:00:00Z", "theme": "cuba",
                                  "volume24h": 60000, "spread": 0.005, "token": "dry", "pool": "core"}
        st["prices"][sym] = [[time.time() - (10 - i) * 300, 0.50] for i in range(10)]
        st["d_hist"] = {sym: [0.0, 0.0]}
        st["fills_count"] = 3
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 30, 13, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 3)  # nothing rotated, nothing opened
        self.assertEqual(st["topup_done"], 0)

    def test_probe_fills_count_in_same_counter(self):
        cfg, st = fresh_cfg(), fresh_state()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.place_order(client, st, "abcdef01", symbol="DEMO_CUBA_YES.POLYMARKET",
                        side="buy", qty=10.0, limit_price=0.50, kind="probe", dry_run=True)
        self.assertEqual(st["fills_count"], 1)
        self.assertEqual(st["orders_today"][0]["kind"], "probe")

    def test_combined_fills_count_blocks_topup(self):
        import datetime as _dt
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        st["picked_meta"][sym]["theme"] = "cuba"
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "cuba", "batch": 2}
        st["fills_count"] = 20  # e.g. 12 probe + 8 strategy fills, one counter
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 30, 13, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["topup_done"], 0)
        self.assertEqual(st["fills_count"], 20)


class TestCircuitOncePerDayV03(unittest.TestCase):
    def test_minus1_halves_once_per_utc_day(self):
        import datetime as _dt
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        st["picked_meta"][sym]["theme"] = "cuba"
        st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "cuba", "batch": 2}
        st["day_start_date"] = "2026-12-27"
        st["day_start_equity"] = 100000.0
        positions = {sym: dict(st["positions"][sym])}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            with mock.patch.object(bot, "equity_and_positions", return_value=(98500.0, positions)):
                bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
                first_fills = st["fills_count"]
                first_qty = st["positions"][sym]["qty"]
                bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(first_fills, 1)
        self.assertAlmostEqual(first_qty, 1500.0)
        self.assertEqual(st["circuit_halved_date"], "2026-12-27")
        self.assertEqual(st["fills_count"], 1)  # second cycle did not halve again
        self.assertAlmostEqual(st["positions"][sym]["qty"], 1500.0)


class TestHaltScopeV03(unittest.TestCase):
    def _halted_setup(self, halted_until):
        cfg, st = fresh_cfg(), fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        st["picked_meta"][sym]["theme"] = "cuba"
        st["halted_until"] = halted_until
        st["halt_reason"] = "basis halt"
        return cfg, st, sym

    def test_halt_blocks_new_opens(self):
        import datetime as _dt
        from unittest import mock
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            cfg, st, sym = self._halted_setup("2026-12-27T14:00:00Z")
            client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["positions"], {})

    def test_halt_does_not_block_price_stop_close(self):
        import datetime as _dt
        from unittest import mock
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            cfg, st, sym = self._halted_setup("2026-12-27T14:00:00Z")
            st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.60, "entry_ts": time.time() - 3600,
                                    "side": "long", "theme": "cuba", "batch": 2}
            client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym, st["positions"])
        self.assertGreater(st["fills_count"], 0)

    def test_halt_blocks_topup_rebuy(self):
        import datetime as _dt
        from unittest import mock
        fake_now = _dt.datetime(2026, 12, 30, 13, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            cfg, st, sym = self._halted_setup("2026-12-30T15:00:00Z")
            st["positions"][sym] = {"qty": 3000.0, "entry_mid": 0.50, "entry_ts": time.time() - 3600,
                                    "side": "long", "theme": "cuba", "batch": 2}
            st["fills_count"] = 3
            client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["topup_done"], 0)
        self.assertEqual(st["fills_count"], 3)


class TestTagEpochV03(unittest.TestCase):
    def test_tag_counter_starts_at_epoch_seconds(self):
        st = fresh_state()
        tag = bot.next_tag(st, "abcdef01")
        n = int(tag.rsplit(".", 1)[1])
        self.assertGreater(n, 1_700_000_000)  # epoch seconds, not 1..N: normal, not a bug
        self.assertLess(abs(n - int(time.time())), 5)


class _FakeHTTPResponse:
    """Minimal urlopen stand-in: returns a canned JSON body."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestBasisWiringV04(unittest.TestCase):
    def _violating_fill(self, st, ref_mid=0.50, limit=0.53, spread=0.005):
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        return bot.place_order(client, st, "abcdef01", symbol="DEMO_CUBA_YES.POLYMARKET",
                               side="buy", qty=100.0, limit_price=limit,
                               kind="open-batch1", dry_run=True,
                               ref_mid=ref_mid, spread=spread)

    def test_record_basis_violation_then_reset(self):
        st = fresh_state()
        basis = bot.record_basis(st, symbol="S", ref_mid=0.50, spread=0.005,
                                 fill_price=0.53)
        self.assertAlmostEqual(basis, 0.03)
        self.assertEqual(st["basis_violations"], 1)
        self.assertEqual(len(st["basis_log"]), 1)
        self.assertAlmostEqual(st["basis_log"][0]["basis"], 0.03)
        # one in-threshold fill resets the CONSECUTIVE counter
        bot.record_basis(st, symbol="S", ref_mid=0.50, spread=0.005, fill_price=0.505)
        self.assertEqual(st["basis_violations"], 0)
        self.assertEqual(len(st["basis_log"]), 2)
        self.assertIsNone(st.get("halted_until"))

    def test_record_basis_threshold_scales_with_spread(self):
        # spread 0.04 -> limit max(0.02, 0.04*0.75)=0.03, not 0.02:
        # a 0.025 basis is noise on a wide book, a 0.035 basis is not.
        st = fresh_state()
        bot.record_basis(st, symbol="S", ref_mid=0.50, spread=0.04, fill_price=0.525)
        self.assertEqual(st["basis_violations"], 0)
        bot.record_basis(st, symbol="S", ref_mid=0.50, spread=0.04, fill_price=0.535)
        self.assertEqual(st["basis_violations"], 1)

    def test_two_consecutive_violations_halt_immediately(self):
        st = fresh_state()
        self._violating_fill(st)
        self.assertEqual(st["basis_violations"], 1)
        self.assertIsNone(st.get("halted_until"))
        self._violating_fill(st)
        # halt fires the moment the 2nd consecutive violation lands --
        # not at cycle end (a later in-threshold fill must not clear it)
        self.assertEqual(st["basis_violations"], 0)  # reset after tripping
        self.assertEqual(st["halt_reason"], "basis halt")
        self.assertIsNotNone(st.get("halted_until"))
        self.assertEqual(len(st["basis_log"]), 2)
        self.assertEqual(st["fills_count"], 2)

    def test_halt_blocks_new_opens_but_not_price_stop_close(self):
        import datetime as _dt
        from unittest import mock
        cfg, st = fresh_cfg(), fresh_state()
        sym_a, sym_b = _seed_legs(st, [("DEMO_CUBA_YES.POLYMARKET", "2027-07-01T00:00:00Z"),
                                       ("DEMO_SATOSHI_YES.POLYMARKET", "2027-07-01T00:00:00Z")])
        # two violating fills through the real order path -> basis halt
        self._violating_fill(st)
        self._violating_fill(st)
        self.assertEqual(st["halt_reason"], "basis halt")
        # leg A held, entry far above current mid: price stop must fire
        st["positions"][sym_a] = {"qty": 3000.0, "entry_mid": 0.60,
                                  "entry_ts": time.time() - 3600,
                                  "side": "long", "theme": "other", "batch": 2}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertNotIn(sym_a, st["positions"])   # price-stop close ran
        self.assertNotIn(sym_b, st["positions"])   # ...but no new open
        self.assertEqual(st["fills_count"], 3)     # 2 probe fills + 1 close

    def test_one_violation_then_normal_fill_resets(self):
        st = fresh_state()
        self._violating_fill(st)
        self.assertEqual(st["basis_violations"], 1)
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.place_order(client, st, "abcdef01", symbol="DEMO_CUBA_YES.POLYMARKET",
                        side="buy", qty=100.0, limit_price=0.505,
                        kind="open-batch1", dry_run=True, ref_mid=0.50, spread=0.005)
        self.assertEqual(st["basis_violations"], 0)
        self.assertIsNone(st.get("halted_until"))

    def test_dry_run_market_order_sim_fill_is_ref_mid(self):
        st = fresh_state()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.place_order(client, st, "abcdef01", symbol="DEMO_CUBA_YES.POLYMARKET",
                        side="sell", qty=100.0, limit_price=0.495,
                        kind="extreme-price-halve-market-retry", dry_run=True,
                        ref_mid=0.50, spread=0.005, order_type="market")
        self.assertEqual(len(st["basis_log"]), 1)
        self.assertAlmostEqual(st["basis_log"][0]["fill_price"], 0.50)
        self.assertAlmostEqual(st["basis_log"][0]["basis"], 0.0)
        self.assertEqual(st["basis_violations"], 0)

    def test_live_fill_without_fill_price_records_no_basis(self):
        from unittest import mock
        st = fresh_state()
        client = bot.PredictedClient("https://api.predicted.gg", "test-key", False)
        payload = {"order": {"id": "o1", "status": "accepted", "filled_qty": 10},
                   "receipt": {}}
        with mock.patch.object(bot, "urlopen", return_value=_FakeHTTPResponse(payload)):
            res = bot.place_order(client, st, "abcdef01",
                                  symbol="DEMO_CUBA_YES.POLYMARKET", side="buy",
                                  qty=10.0, limit_price=0.505, kind="open-batch1",
                                  dry_run=False, ref_mid=0.50, spread=0.005)
        self.assertEqual(res["filled_qty"], 10)
        self.assertEqual(st["fills_count"], 1)
        self.assertEqual(st["basis_log"], [])       # no fill price -> no basis, never invented
        self.assertEqual(st["basis_violations"], 0)

    def test_live_fill_with_avg_fill_price_records_basis(self):
        from unittest import mock
        st = fresh_state()
        client = bot.PredictedClient("https://api.predicted.gg", "test-key", False)
        payload = {"order": {"id": "o2", "status": "accepted", "filled_qty": 5,
                             "avg_fill_price": "0.53"},
                   "receipt": {}}
        with mock.patch.object(bot, "urlopen", return_value=_FakeHTTPResponse(payload)):
            res = bot.place_order(client, st, "abcdef01",
                                  symbol="DEMO_CUBA_YES.POLYMARKET", side="buy",
                                  qty=10.0, limit_price=0.505, kind="open-batch1",
                                  dry_run=False, ref_mid=0.50, spread=0.005)
        self.assertEqual(res["filled_qty"], 5)
        self.assertEqual(len(st["basis_log"]), 1)
        self.assertAlmostEqual(st["basis_log"][0]["basis"], 0.03)
        self.assertTrue(st["basis_log"][0]["partial"])  # 5 of 10 filled
        self.assertEqual(st["basis_violations"], 1)


# ------------------------------------------------------- v1.0 batching
class TestBatchingV10(unittest.TestCase):
    """Strategy v1.0 (sec 5.2/5.3/6.3): each leg builds in 5 equal entry
    batches and closes in 5 equal exit batches; every batch is its own
    tagged order (mf1.<commit8>.<n>, n strictly increasing); a failed
    order consumes its tag and is never recycled; a circuit flatten
    skips exit batching and sells the whole leg in one order."""

    def _v10_cfg(self, **over):
        cfg = fresh_cfg(entry_batches=5, leg_entry_batch_frac=0.006,
                        exit_batches=5, exit_batch_gap_min_sec=0,
                        batch_gap_min_sec=0)
        cfg.update(over)
        return cfg

    def _tags(self, st):
        return [r["tag"] for r in st["orders_today"]]

    def _assert_tags_strictly_increasing(self, st, commit8="abcdef01"):
        tags = self._tags(st)
        self.assertEqual(len(tags), len(set(tags)))  # no duplicates
        for t in tags:
            self.assertRegex(t, rf"^mf1\.{commit8}\.\d+$")
        ns = [int(t.rsplit(".", 1)[1]) for t in tags]
        self.assertEqual(ns, sorted(ns))
        for a, b in zip(ns, ns[1:]):
            self.assertGreater(b, a)  # strictly increasing, no reuse

    def test_entry_builds_in_five_batches(self):
        cfg = self._v10_cfg()
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        for _ in range(5):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 5)
        kinds = [o["kind"] for o in st["orders_today"]]
        self.assertEqual(kinds, ["open-batch1", "open-batch2", "open-batch3",
                                 "open-batch4", "open-batch5"])
        # Each batch is 0.6% of equity: qty ~ 600/mid (~1150 at mid 0.52).
        qtys = [float(o["qty"]) for o in st["orders_today"]]
        for q in qtys:
            self.assertGreater(q, 1000)
            self.assertLess(q, 1300)
        # Total leg size is unchanged: 5 x 0.6% = 3% of equity.
        # orders_today stores qty rounded to 2dp; the mirror keeps full
        # precision, so compare loosely.
        self.assertAlmostEqual(sum(qtys),
                               st["positions"][sym]["qty"], places=1)
        self.assertEqual(st["entry_progress"][sym]["batches_done"], 5)
        self._assert_tags_strictly_increasing(st)
        # A 6th cycle adds nothing: the leg is fully built.
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 5)

    def test_entry_gap_blocks_second_batch_until_elapsed(self):
        cfg = self._v10_cfg(batch_gap_min_sec=1800)
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        _seed_legs(st, [(sym, "2027-07-01T00:00:00Z")])
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 1)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 1)  # gap not elapsed: no batch 2
        # 1801 s after the last batch, the next batch fires.
        past = time.time() - 1801
        st["entry_progress"][sym]["last_batch_ts"] = past
        st["positions"][sym]["entry_ts"] = past
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 2)
        self.assertEqual(st["orders_today"][-1]["kind"], "open-batch2")

    def test_unknown_venue_leg_gets_no_entry_batches(self):
        # A venue leg the bot did not open (no mirror, no entry_progress)
        # counts as fully built: grandfathered legs (§5.5) get no adds.
        cfg = self._v10_cfg()
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        pos = {"qty": 1000.0, "entry_mid": None, "entry_ts": None,
               "side": "long", "theme": "cuba"}
        self.assertEqual(bot._entry_batches_done(st, sym, pos, cfg), 5)
        self.assertEqual(bot.entry_batch_frac(cfg), 0.006)

    def _falling_leg(self):
        cfg = self._v10_cfg()
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        st["picked"] = {"date": bot.utcnow().strftime("%Y-%m-%d"),
                        "core": [sym], "satellite": []}
        st["picked_meta"][sym] = {"expiry": "2027-07-01T00:00:00Z",
                                  "theme": "other", "volume24h": 60000,
                                  "spread": 0.005, "token": "dry",
                                  "pool": "core"}
        now = time.time()
        rows = ([[now - (72 - i) * 300.0, 0.65] for i in range(60)]
                + [[now - (12 - i) * 300.0, 0.637] for i in range(12)])
        st["prices"][sym] = rows
        st["d_hist"] = {sym: [-0.02, -0.02]}
        st["positions"][sym] = {"qty": 1000.0, "entry_mid": 0.65,
                                "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "other", "batch": 2}
        return cfg, st, sym

    def test_exit_closes_in_five_batches(self):
        cfg, st, sym = self._falling_leg()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        for _ in range(5):
            bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 5)
        kinds = [o["kind"] for o in st["orders_today"]]
        self.assertEqual(kinds, ["signal-reversal-exit-batch1",
                                 "signal-reversal-exit-batch2",
                                 "signal-reversal-exit-batch3",
                                 "signal-reversal-exit-batch4",
                                 "signal-reversal-exit-batch5"])
        # Equal splits of the 1000-share leg: 200 per batch.
        self.assertEqual([float(o["qty"]) for o in st["orders_today"]],
                         [200.0] * 5)
        self.assertNotIn(sym, st["positions"])
        self.assertEqual(st.get("exit_progress", {}), {})
        self._assert_tags_strictly_increasing(st)

    def test_exit_is_locked_in_when_signal_recovers(self):
        # After batch 1 the signal flips positive: the remaining 4
        # batches still go out (sec 5.3 lock-in), they are not aborted.
        cfg, st, sym = self._falling_leg()
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 1)
        self.assertAlmostEqual(st["positions"][sym]["qty"], 800.0)
        # Rewrite the tail of the price series as a rising climb, so the
        # next computed d is positive (~+0.026).
        now = time.time()
        st["prices"][sym] = (st["prices"][sym][:60]
                             + [[now - (12 - i) * 300.0, 0.64 + 0.005 * i]
                                for i in range(12)])
        bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        self.assertEqual(st["fills_count"], 2)  # batch 2 fired anyway
        self.assertAlmostEqual(st["positions"][sym]["qty"], 600.0)
        self.assertEqual(st["orders_today"][-1]["kind"],
                         "signal-reversal-exit-batch2")
        self.assertEqual(len([o for o in st["orders_today"]
                              if o["side"] == "buy"]), 0)  # no re-open

    def test_exit_batch_gap_blocks_next_batch(self):
        import io
        cfg = self._v10_cfg(exit_batch_gap_min_sec=1800)
        st = fresh_state()
        sym = "DEMO_CUBA_YES.POLYMARKET"
        st["prices"][sym] = [[time.time(), 0.65]]
        st["positions"][sym] = {"qty": 1000.0, "entry_mid": 0.65,
                                "entry_ts": time.time() - 3600,
                                "side": "long", "theme": "other", "batch": 2}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        summary = {"actions": [], "orders": 0, "skipped": []}
        placed, finished = bot._close_leg_batched(
            cfg, st, client, "abcdef01", sym, dict(st["positions"][sym]),
            100000.0, "signal-reversal", True, summary)
        self.assertEqual((placed, finished), (1, False))
        # Immediate retry: gap not elapsed, no order, no progress consumed.
        placed, finished = bot._close_leg_batched(
            cfg, st, client, "abcdef01", sym, dict(st["positions"][sym]),
            100000.0, "signal-reversal", True, summary)
        self.assertEqual((placed, finished), (0, False))
        self.assertEqual(st["fills_count"], 1)
        # After the gap, batches 2-5 run to completion.
        for i in range(4):
            st["exit_progress"][sym]["last_batch_ts"] = time.time() - 1801
            placed, finished = bot._close_leg_batched(
                cfg, st, client, "abcdef01", sym, dict(st["positions"][sym]),
                100000.0, "signal-reversal", True, summary)
            self.assertEqual(placed, 1)
            self.assertEqual(finished, i == 3)
        self.assertNotIn(sym, st["positions"])
        self.assertEqual(st["fills_count"], 5)

    def test_rejected_order_consumes_tag_no_reuse(self):
        import io
        import urllib.error
        from unittest import mock
        st = fresh_state()
        live_client = bot.PredictedClient("https://api.predicted.gg",
                                          "test-key", False)
        err = urllib.error.HTTPError("https://api.predicted.gg/v1/orders",
                                     400, "bad order", {},
                                     io.BytesIO(b'{"error":"bad"}'))
        with mock.patch.object(bot, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError):
                bot.place_order(live_client, st, "abcdef01",
                                symbol="DEMO_CUBA_YES.POLYMARKET",
                                side="buy", qty=10.0, limit_price=0.505,
                                kind="open-batch1", dry_run=False,
                                ref_mid=0.50, spread=0.005)
        rejected_n = int(st["orders_today"][0]["tag"].rsplit(".", 1)[1])
        self.assertTrue(st["orders_today"][0]["status"].startswith("rejected"))
        self.assertEqual(st["fills_count"], 0)  # rejected: no fill counted
        # The retry is a NEW tag (n+1), never the rejected one.
        dry_client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        bot.place_order(dry_client, st, "abcdef01",
                        symbol="DEMO_CUBA_YES.POLYMARKET",
                        side="buy", qty=10.0, limit_price=0.505,
                        kind="open-batch1", dry_run=True,
                        ref_mid=0.50, spread=0.005)
        retry_n = int(st["orders_today"][1]["tag"].rsplit(".", 1)[1])
        self.assertEqual(retry_n, rejected_n + 1)
        self._assert_tags_strictly_increasing(st)

    def test_circuit_flatten_skips_exit_batching(self):
        import datetime as _dt
        from unittest import mock
        cfg, st, sym = self._falling_leg()
        st["exit_progress"][sym] = {"batches_done": 2, "total_batches": 5,
                                    "last_batch_ts": time.time(),
                                    "started_ts": time.time() - 3600,
                                    "kind": "signal-reversal"}
        st["day_start_date"] = bot.utcnow().strftime("%Y-%m-%d")
        st["day_start_equity"] = 100000.0
        positions = {sym: dict(st["positions"][sym])}
        client = bot.PredictedClient("https://api.predicted.gg", "dry", True)
        fake_now = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.timezone.utc)
        with mock.patch.object(bot, "utcnow", return_value=fake_now):
            with mock.patch.object(bot, "equity_and_positions",
                                   return_value=(97900.0, positions)):
                bot.run_cycle(cfg, st, client, "abcdef01", dry_run=True)
        # One full close (kind "circuit", whole 1000 shares), not a batch.
        self.assertEqual(st["fills_count"], 1)
        self.assertEqual([o["kind"] for o in st["orders_today"]], ["circuit"])
        self.assertAlmostEqual(float(st["orders_today"][0]["qty"]), 1000.0)
        self.assertNotIn(sym, st["positions"])
        self.assertEqual(st.get("exit_progress", {}), {})  # superseded

    def test_check_config_accepts_v10_rejects_inconsistent_batches(self):
        repo = Path(__file__).resolve().parent.parent
        self.assertEqual(bot.check_config(self._v10_cfg(), repo), [])
        bad = self._v10_cfg(leg_entry_batch_frac=0.007)  # 5 x 0.007 != 0.03
        problems = bot.check_config(bad, repo)
        self.assertTrue(any("leg_entry_batch_frac" in p for p in problems),
                        problems)
        bad2 = self._v10_cfg(exit_batches=11)
        self.assertTrue(bot.check_config(bad2, repo))
        # Legacy config (no batching keys) still validates as before.
        self.assertEqual(bot.check_config(fresh_cfg(), repo), [])
