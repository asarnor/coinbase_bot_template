#!/usr/bin/env python3
"""Unit tests for position_sync (stale-order cleanup, safe exits, reconciliation, backoff).

Run with:  python -m unittest test_position_sync    (no network, no extra dependencies)
"""
import unittest

from position_sync import (
    BOT_CLIENT_ORDER_PREFIX,
    EXIT_AMBIGUOUS,
    EXIT_FAILED,
    EXIT_NOTHING_TO_SELL,
    EXIT_PARTIAL,
    EXIT_SOLD,
    ExitBackoff,
    balance_amounts,
    cancel_open_orders,
    coinbase_exchange_options,
    is_bot_order,
    place_exit_order,
    reconcile_action,
)


class ExchangeError(Exception):
    """Stand-in for ccxt.ExchangeError: Coinbase definitely rejected the request."""


class InsufficientFunds(ExchangeError):
    pass


class RequestTimeout(Exception):
    """Stand-in for ccxt.RequestTimeout (a NetworkError): the result is unknown."""


class FakeExchange:
    """Tiny Coinbase-like spot exchange: resting sell orders put the base coin on hold."""

    def __init__(self, base="ETH", total=1.0, price=2000.0, min_amount=0.0001, limit_fills=False,
                 external_hold=0.0):
        self.base = base
        self.total = total
        # Coins Coinbase holds for reasons the bot cannot cancel (staking, transfers, locks).
        self.external_hold = external_hold
        self.price = price
        self.limit_fills = limit_fills
        self.orders = {}
        self.next_id = 1
        self.market_sells = []
        self.cancelled = []
        self.markets = {f"{base}/USD": {"limits": {"amount": {"min": min_amount}}}}

    # --- helpers -------------------------------------------------------------
    def _held(self):
        orders = sum(o["amount"] for o in self.orders.values() if o["status"] == "open" and o["side"] == "sell")
        return orders + self.external_hold

    def add_resting_sell(self, amount, price, manual=False):
        """A resting sell. Bot orders get a "ccxt-" client id prefix, as ccxt sets it; manual
        ones get any client id without that prefix, which is all production code relies on."""
        order_id = f"{'manual' if manual else 'old'}-{self.next_id}"
        client_id = f"{order_id}-uuid" if manual else f"ccxt-{order_id}-uuid"
        self.next_id += 1
        self.orders[order_id] = {"id": order_id, "clientOrderId": client_id, "side": "sell",
                                 "amount": amount, "price": price, "status": "open"}
        return order_id

    # --- ccxt surface ----------------------------------------------------------
    def fetch_balance(self):
        free = self.total - self._held()
        return {self.base: {"free": free, "used": self._held(), "total": self.total}}

    def fetch_open_orders(self, symbol):
        return [dict(o) for o in self.orders.values() if o["status"] == "open"]

    def cancel_order(self, order_id, symbol):
        self.orders[order_id]["status"] = "canceled"
        self.cancelled.append(order_id)

    def amount_to_precision(self, symbol, amount):
        return f"{amount:.8f}"

    def fetch_ticker(self, symbol):
        return {"last": self.price}

    def create_limit_sell_order(self, symbol, amount, price):
        if amount > self.total - self._held() + 1e-12:
            raise InsufficientFunds("INSUFFICIENT_FUND")
        order_id = f"new-{self.next_id}"
        self.next_id += 1
        status = "closed" if self.limit_fills else "open"
        self.orders[order_id] = {"id": order_id, "clientOrderId": f"ccxt-{order_id}", "side": "sell",
                                 "amount": amount, "price": price, "status": status}
        if self.limit_fills:
            self.total -= amount
        return {"id": order_id}

    def fetch_order(self, order_id, symbol):
        return dict(self.orders[order_id])

    def create_market_sell_order(self, symbol, amount):
        if amount > self.total - self._held() + 1e-12:
            raise InsufficientFunds("INSUFFICIENT_FUND")
        self.total -= amount
        self.market_sells.append(amount)
        return {"id": f"mkt-{len(self.market_sells)}"}


def no_sleep(_seconds):
    return None


class StuckOrderRegressionTests(unittest.TestCase):
    """Reproduces the Nov 2026 incident: an old GTC limit sell holds all the ETH."""

    def test_old_resting_order_no_longer_blocks_the_exit(self):
        ex = FakeExchange(total=1.03215358, price=2089.80)
        ex.add_resting_sell(1.03215358, price=2800.0)  # stale order far above market
        self.assertEqual(ex.fetch_balance()["ETH"]["free"], 0.0)

        result = place_exit_order(
            ex, "ETH/USD", "ETH", 1.02999464, "Stop-loss",
            use_limit_orders=True, limit_order_offset_pct=0.001,
            enable_trading=True, force_market=True, sleep=no_sleep,
        )

        self.assertEqual(result, EXIT_SOLD)
        self.assertIn("old-1", ex.cancelled)
        self.assertEqual(len(ex.market_sells), 1)
        self.assertAlmostEqual(ex.market_sells[0], 1.02999464, places=8)

    def test_unfilled_limit_exit_is_cancelled_then_sold_at_market(self):
        ex = FakeExchange(total=0.5, limit_fills=False)
        result = place_exit_order(
            ex, "ETH/USD", "ETH", 0.5, "Profit-taking",
            use_limit_orders=True, limit_order_offset_pct=0.001,
            enable_trading=True, sleep=no_sleep,
        )
        self.assertEqual(result, EXIT_SOLD)
        # The bot's own limit order must not be left resting on the book.
        self.assertEqual([o for o in ex.orders.values() if o["status"] == "open"], [])
        self.assertEqual(ex.market_sells, [0.5])

    def test_filled_limit_exit_does_not_also_market_sell(self):
        ex = FakeExchange(total=0.5, limit_fills=True)
        result = place_exit_order(
            ex, "ETH/USD", "ETH", 0.5, "Profit-taking",
            use_limit_orders=True, limit_order_offset_pct=0.001,
            enable_trading=True, sleep=no_sleep,
        )
        self.assertEqual(result, EXIT_SOLD)
        self.assertEqual(ex.market_sells, [])

    def test_limit_exit_that_cannot_be_cancelled_is_a_failure(self):
        ex = FakeExchange(total=0.5, limit_fills=False)

        def refuse(order_id, symbol):
            raise RuntimeError("cancel rejected")

        ex.cancel_order = refuse
        result = place_exit_order(
            ex, "ETH/USD", "ETH", 0.5, "Profit-taking",
            use_limit_orders=True, limit_order_offset_pct=0.001,
            enable_trading=True, sleep=no_sleep,
        )
        # The order is still resting and holding the ETH: not sold, not closed.
        self.assertEqual(result, EXIT_FAILED)
        self.assertEqual(ex.market_sells, [])


class PlaceExitOrderTests(unittest.TestCase):
    def test_never_sells_more_than_free_balance(self):
        ex = FakeExchange(total=0.9)
        place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(ex.market_sells, [0.9])

    def test_zero_balance_closes_without_a_sale(self):
        ex = FakeExchange(total=0.0)
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_NOTHING_TO_SELL)
        self.assertEqual(ex.market_sells, [])

    def test_dust_below_exchange_minimum_closes_without_a_sale(self):
        ex = FakeExchange(total=0.00001, min_amount=0.0001)
        result = place_exit_order(ex, "ETH/USD", "ETH", 0.5, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_NOTHING_TO_SELL)
        self.assertEqual(ex.market_sells, [])

    def test_simulated_mode_places_nothing(self):
        ex = FakeExchange(total=1.0)
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", True, 0.0, False, sleep=no_sleep)
        self.assertEqual(result, EXIT_SOLD)
        self.assertEqual(ex.market_sells, [])
        self.assertEqual(ex.orders, {})

    def test_balance_fetch_failure_returns_false(self):
        ex = FakeExchange(total=1.0)

        def boom():
            raise RuntimeError("network down")

        ex.fetch_balance = boom
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_FAILED)


class HoldsAndBalanceSourceTests(unittest.TestCase):
    """Nov 10 2026 follow-up: ETH on hold outside the bot's own orders."""

    def test_exchange_options_read_balances_from_v3(self):
        options = coinbase_exchange_options()
        self.assertEqual(options["fetchBalance"], "v3PrivateGetBrokerageAccounts")
        self.assertFalse(options["createMarketBuyOrderRequiresPrice"])
        options["fetchBalance"] = "changed"  # callers get a copy, not the shared dict
        self.assertEqual(coinbase_exchange_options()["fetchBalance"], "v3PrivateGetBrokerageAccounts")

    def test_coins_fully_on_hold_keep_the_position_and_fail(self):
        ex = FakeExchange(total=1.03215357, external_hold=1.03215357)
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.03215357, "Stop-loss", False, 0.0, True,
                                  force_market=True, sleep=no_sleep)
        # Not closed without a sale (the coins are still there) and no doomed order sent.
        self.assertEqual(result, EXIT_FAILED)
        self.assertEqual(ex.market_sells, [])

    def test_partial_hold_sells_only_the_free_part_and_reports_partial(self):
        ex = FakeExchange(total=1.0, external_hold=0.4)
        report = {}
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True,
                                  sleep=no_sleep, report=report)
        # The held 0.4 was not sold, so this must not read as a full exit.
        self.assertEqual(result, EXIT_PARTIAL)
        self.assertEqual(len(ex.market_sells), 1)
        self.assertAlmostEqual(ex.market_sells[0], 0.6, places=8)
        self.assertAlmostEqual(report["sold_amount"], 0.6, places=8)

    def test_hold_found_after_cancelling_limit_exit_keeps_position(self):
        ex = FakeExchange(total=0.5, limit_fills=False)

        def cancel_then_lock(order_id, symbol):
            FakeExchange.cancel_order(ex, order_id, symbol)
            ex.external_hold = 0.5  # e.g. the coins were moved into staking meanwhile

        ex.cancel_order = cancel_then_lock
        result = place_exit_order(ex, "ETH/USD", "ETH", 0.5, "Profit-taking",
                                  use_limit_orders=True, limit_order_offset_pct=0.001,
                                  enable_trading=True, sleep=no_sleep)
        self.assertEqual(result, EXIT_FAILED)
        self.assertEqual(ex.market_sells, [])

    def test_v2_style_balance_that_overstates_free_still_fails_safely(self):
        """If balances ever come from v2 again (free == total), the rejection is a failure, not a close."""
        ex = FakeExchange(total=1.0, external_hold=1.0)
        ex.fetch_balance = lambda: {"ETH": {"free": 1.0, "used": 0.0, "total": 1.0}}
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_FAILED)
        self.assertEqual(ex.market_sells, [])


class AmbiguousExitTests(unittest.TestCase):
    def test_market_sell_timeout_is_ambiguous(self):
        ex = FakeExchange(total=1.0)

        def timeout(symbol, amount):
            raise RequestTimeout("read timed out")

        ex.create_market_sell_order = timeout
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_AMBIGUOUS)

    def test_limit_create_timeout_does_not_fall_back_to_market(self):
        ex = FakeExchange(total=1.0)

        def timeout(symbol, amount, price):
            raise RequestTimeout("read timed out")

        ex.create_limit_sell_order = timeout
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Profit-taking", True, 0.001, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_AMBIGUOUS)
        self.assertEqual(ex.market_sells, [])

    def test_limit_exit_without_an_order_id_is_ambiguous(self):
        ex = FakeExchange(total=1.0)
        ex.create_limit_sell_order = lambda symbol, amount, price: {}
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Profit-taking", True, 0.001, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_AMBIGUOUS)
        self.assertEqual(ex.market_sells, [])

    def test_ticker_failure_before_any_order_is_not_ambiguous(self):
        ex = FakeExchange(total=1.0)

        def no_ticker(symbol):
            raise RequestTimeout("ticker timed out")

        ex.fetch_ticker = no_ticker
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Profit-taking", True, 0.001, True, sleep=no_sleep)
        # No limit order was sent, so the market fallback is safe.
        self.assertEqual(result, EXIT_SOLD)
        self.assertEqual(ex.market_sells, [1.0])

    def test_definite_rejection_is_a_plain_failure(self):
        ex = FakeExchange(total=1.0)

        def rejected(symbol, amount):
            raise InsufficientFunds("INSUFFICIENT_FUND")

        ex.create_market_sell_order = rejected
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True, sleep=no_sleep)
        self.assertEqual(result, EXIT_FAILED)


class ManualOrderRegressionTests(unittest.TestCase):
    """Dec 3 2026: the bot's BTC stop-loss cancelled the owner's manual $50,000 stop."""

    def test_bot_exit_leaves_manual_stop_and_its_coins_alone(self):
        bot_btc, manual_btc = 0.00077628, 0.00471788
        ex = FakeExchange(base="BTC", total=bot_btc + manual_btc, price=54198.84, min_amount=0.00000001)
        manual_stop = ex.add_resting_sell(manual_btc, price=50000.0, manual=True)

        result = place_exit_order(
            ex, "BTC/USD", "BTC", bot_btc, "Stop-loss",
            use_limit_orders=True, limit_order_offset_pct=0.001,
            enable_trading=True, force_market=True, sleep=no_sleep,
        )

        self.assertEqual(result, EXIT_SOLD)
        self.assertNotIn(manual_stop, ex.cancelled)
        self.assertEqual(ex.orders[manual_stop]["status"], "open")
        self.assertEqual(len(ex.market_sells), 1)
        self.assertAlmostEqual(ex.market_sells[0], bot_btc, places=8)
        self.assertAlmostEqual(ex.total, manual_btc, places=8)

    def test_manual_order_covering_some_bot_coins_gives_a_partial_exit(self):
        # The owner's stop covers 0.004 BTC, more than their own 0.003: 0.001 of it is the bot's.
        ex = FakeExchange(base="BTC", total=0.005, price=54198.84, min_amount=0.00000001)
        manual = ex.add_resting_sell(0.004, price=50000.0, manual=True)
        report = {}
        result = place_exit_order(ex, "BTC/USD", "BTC", 0.002, "Stop-loss", True, 0.001, True,
                                  force_market=True, sleep=no_sleep, report=report)
        self.assertEqual(result, EXIT_PARTIAL)
        self.assertAlmostEqual(report["sold_amount"], 0.001, places=8)
        self.assertEqual(ex.orders[manual]["status"], "open")

    def test_fee_rounding_shortfall_is_still_a_full_exit(self):
        # Tracked slightly more than the balance (fees), nothing on hold: a normal exit.
        ex = FakeExchange(total=0.998)
        report = {}
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True,
                                  sleep=no_sleep, report=report)
        self.assertEqual(result, EXIT_SOLD)
        self.assertAlmostEqual(report["sold_amount"], 0.998, places=8)

    def test_partial_limit_fill_with_held_remainder_is_partial(self):
        ex = FakeExchange(total=1.0, limit_fills=False)

        def fill_half_then_lock(order_id, symbol):
            FakeExchange.cancel_order(ex, order_id, symbol)
            ex.orders[order_id]["filled"] = 0.5
            ex.total -= 0.5
            ex.external_hold = 0.5  # the rest got locked meanwhile

        ex.cancel_order = fill_half_then_lock
        report = {}
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Profit-taking", True, 0.001, True,
                                  sleep=no_sleep, report=report)
        self.assertEqual(result, EXIT_PARTIAL)
        self.assertAlmostEqual(report["sold_amount"], 0.5, places=8)
        self.assertEqual(ex.market_sells, [])

    def test_full_exit_reports_the_sold_amount(self):
        ex = FakeExchange(total=0.5, limit_fills=True)
        report = {}
        result = place_exit_order(ex, "ETH/USD", "ETH", 0.5, "Profit-taking", True, 0.001, True,
                                  sleep=no_sleep, report=report)
        self.assertEqual(result, EXIT_SOLD)
        self.assertAlmostEqual(report["sold_amount"], 0.5, places=8)

    def test_manual_order_holding_the_bots_coins_is_not_cancelled(self):
        ex = FakeExchange(total=1.0)
        manual = ex.add_resting_sell(1.0, price=2800.0, manual=True)
        result = place_exit_order(ex, "ETH/USD", "ETH", 1.0, "Stop-loss", False, 0.0, True,
                                  force_market=True, sleep=no_sleep)
        # The coins stay on hold: report it and retry, never cancel the owner's order.
        self.assertEqual(result, EXIT_FAILED)
        self.assertEqual(ex.orders[manual]["status"], "open")
        self.assertEqual(ex.market_sells, [])


class IsBotOrderTests(unittest.TestCase):
    def test_ccxt_prefixed_client_id_is_the_bots(self):
        self.assertTrue(is_bot_order({"clientOrderId": "ccxt-4d760580-6fca-4094-a70b-ebcca8626288"}))

    def test_plain_uuid_from_app_is_manual(self):
        self.assertFalse(is_bot_order({"clientOrderId": "9bd0ebe5-d0cc-460e-a6d1-d1e3f465fd4b"}))

    def test_falls_back_to_raw_client_order_id(self):
        self.assertTrue(is_bot_order({"info": {"client_order_id": "ccxt-abc"}}))

    def test_missing_client_id_is_treated_as_manual(self):
        self.assertFalse(is_bot_order({"id": "x"}))
        self.assertFalse(is_bot_order({"clientOrderId": None, "info": None}))

    def test_exchange_options_pin_the_prefix(self):
        self.assertEqual(coinbase_exchange_options()["brokerId"] + "-", BOT_CLIENT_ORDER_PREFIX)


class CancelOpenOrdersTests(unittest.TestCase):
    def test_cancels_only_requested_side(self):
        ex = FakeExchange(total=1.0)
        ex.add_resting_sell(0.2, 2500.0)
        ex.orders["buy-1"] = {"id": "buy-1", "clientOrderId": "ccxt-buy-1", "side": "buy",
                              "amount": 0.1, "price": 1500.0, "status": "open"}
        self.assertEqual(cancel_open_orders(ex, "ETH/USD", side="sell"), 1)
        self.assertEqual(ex.orders["buy-1"]["status"], "open")

    def test_manual_orders_are_skipped_by_default(self):
        ex = FakeExchange(total=1.0)
        bot = ex.add_resting_sell(0.2, 2500.0)
        manual = ex.add_resting_sell(0.3, 2600.0, manual=True)
        self.assertEqual(cancel_open_orders(ex, "ETH/USD"), 1)
        self.assertEqual(ex.cancelled, [bot])
        self.assertEqual(ex.orders[manual]["status"], "open")

    def test_manual_orders_cancelled_only_when_explicitly_asked(self):
        ex = FakeExchange(total=1.0)
        ex.add_resting_sell(0.3, 2600.0, manual=True)
        self.assertEqual(cancel_open_orders(ex, "ETH/USD", only_bot_orders=False), 1)

    def test_skips_orders_for_other_symbols(self):
        ex = FakeExchange(total=1.0)
        ex.orders["btc-1"] = {"id": "btc-1", "clientOrderId": "ccxt-btc-1", "symbol": "BTC/USD", "side": "sell",
                              "amount": 0.01, "price": 90000.0, "status": "open"}
        self.assertEqual(cancel_open_orders(ex, "ETH/USD"), 0)
        self.assertEqual(ex.orders["btc-1"]["status"], "open")

    def test_listing_failure_is_non_fatal(self):
        ex = FakeExchange()

        def boom(_symbol):
            raise RuntimeError("nope")

        ex.fetch_open_orders = boom
        self.assertEqual(cancel_open_orders(ex, "ETH/USD"), 0)


class BalanceAmountsTests(unittest.TestCase):
    def test_missing_currency_is_zero(self):
        self.assertEqual(balance_amounts({}, "ETH"), (0.0, 0.0))

    def test_total_never_below_free(self):
        self.assertEqual(balance_amounts({"ETH": {"free": 1.0, "total": None}}, "ETH"), (1.0, 1.0))


class ReconcileActionTests(unittest.TestCase):
    def test_tracked_position_sold_elsewhere_is_cleared(self):
        self.assertEqual(reconcile_action(True, 1.0, 0.0, 2000.0, 5.0), "clear")

    def test_tracked_position_down_to_dust_is_cleared(self):
        self.assertEqual(reconcile_action(True, 1.0, 0.001, 2000.0, 5.0), "clear")

    def test_small_fee_difference_is_ignored(self):
        self.assertEqual(reconcile_action(True, 1.02999464, 1.03215358, 2089.8, 5.0), "none")

    def test_large_difference_is_resized(self):
        self.assertEqual(reconcile_action(True, 1.0, 0.5, 2000.0, 5.0), "resize")

    def test_extra_coins_in_account_never_grow_the_position(self):
        # 0.05 ETH bought by the bot on top of a 1.0 ETH long-term holding.
        self.assertEqual(reconcile_action(True, 0.05, 1.05, 2000.0, 5.0), "none")

    def test_untracked_holding_is_left_alone_by_default(self):
        self.assertEqual(reconcile_action(False, 0.0, 66.65, 10.25, 5.0), "none")

    def test_untracked_holding_adopted_when_enabled(self):
        self.assertEqual(reconcile_action(False, 0.0, 66.65, 10.25, 5.0, adopt_untracked=True), "adopt")


class ExitBackoffTests(unittest.TestCase):
    def test_first_failures_retry_next_cycle_then_back_off(self):
        backoff = ExitBackoff(free_retries=2, base_seconds=120, max_seconds=1800)
        self.assertEqual(backoff.record_failure("ETH/USD", now=0), 0.0)
        self.assertEqual(backoff.record_failure("ETH/USD", now=0), 0.0)
        self.assertEqual(backoff.record_failure("ETH/USD", now=0), 120.0)
        self.assertFalse(backoff.should_attempt("ETH/USD", now=60))
        self.assertTrue(backoff.should_attempt("ETH/USD", now=120))
        self.assertEqual(backoff.record_failure("ETH/USD", now=120), 240.0)

    def test_delay_is_capped(self):
        backoff = ExitBackoff(free_retries=0, base_seconds=120, max_seconds=1800)
        for _ in range(10):
            delay = backoff.record_failure("ETH/USD", now=0)
        self.assertEqual(delay, 1800)

    def test_success_resets(self):
        backoff = ExitBackoff(free_retries=0)
        backoff.record_failure("ETH/USD", now=0)
        backoff.record_success("ETH/USD")
        self.assertTrue(backoff.should_attempt("ETH/USD", now=0))
        self.assertEqual(backoff.failures("ETH/USD"), 0)


if __name__ == "__main__":
    unittest.main()
