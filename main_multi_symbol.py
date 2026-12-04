#!/usr/bin/env python3
"""
Multi-Symbol Trading Bot
Trades multiple symbols with profile-based risk management.
"""
import argparse
import os
import sys
import time
from typing import Dict, List, Tuple

import ccxt
import pandas as pd
import pandas_ta_classic as ta
from dotenv import load_dotenv

from portfolio_utils import fetch_portfolio_snapshot
from position_sync import (
    EXIT_AMBIGUOUS,
    EXIT_NOTHING_TO_SELL,
    EXIT_PARTIAL,
    EXIT_SOLD,
    ExitBackoff,
    balance_amounts,
    coinbase_exchange_options,
    place_exit_order,
    reconcile_action,
)
from risk_limits import (
    compute_position_size,
    current_day_key,
    daily_utc_bounds,
    evaluate_entry_limits,
    extract_fill,
    order_failure_is_ambiguous,
    plan_reconciled_position,
    record_realized_pnl,
    record_trade,
    reset_daily_state,
    resolve_effective_leverage,
    restore_daily_state_from_events,
    restore_open_positions_from_events,
)
from trading_journal import TradingJournal


def parse_symbol_list(raw_value: str) -> List[str]:
    return [item.strip() for item in raw_value.split(",") if item.strip()]


def format_pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def format_price(value: float) -> str:
    if value >= 1000:
        return f"${value:,.2f}"
    if value >= 1:
        return f"${value:.2f}"
    return f"${value:.8f}"


def reset_position_state(position: Dict, record_exit: bool = False) -> None:
    if record_exit:
        position["last_exit_time"] = time.time()
    position["in_position"] = False
    position["trailing_stop_price"] = 0.0
    position["position_amount"] = 0.0
    position["entry_price"] = 0.0
    position["peak_price"] = 0.0
    position["trailing_profit_target"] = 0.0
    position["breakeven_set"] = False
    position["manage_exits"] = True


def halt_symbol_orders(position: Dict, journal, symbol: str, profile_name: str,
                       regime_label: str, side: str, reason: str) -> None:
    """Stop sending orders for this symbol until the bot restarts.

    Used when a create-order call failed in a way that does not prove the exchange
    rejected it: another buy or sell could double-fill. Check Coinbase, then restart.
    """
    position["orders_halted"] = True
    base_currency = symbol.split("/")[0]
    print(
        f"[{base_currency}] 🛑 {reason} order result is uncertain. Halting further "
        f"orders for {symbol} until restart; check Coinbase for the order."
    )
    journal.log_event(
        "orders_halted",
        symbol=symbol,
        profile=profile_name,
        regime=regime_label,
        side=side,
        reason=reason,
        status="halted",
        payload={"note": "create-order failed ambiguously; no further orders until restart"},
    )


def fetch_data(exchange, symbol: str, timeframe: str, limit: int = 100) -> pd.DataFrame:
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        return pd.DataFrame(
            bars,
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
    except Exception as exc:
        print(f"Data Error for {symbol}: {exc}")
        return pd.DataFrame()


def analyze_market(df: pd.DataFrame) -> pd.Series:
    working = df.copy()
    working["ema_20"] = ta.ema(working["close"], length=20)
    working["rsi"] = ta.rsi(working["close"], length=14)
    working["atr"] = ta.atr(working["high"], working["low"], working["close"], length=14)
    working["ema_slope"] = working["ema_20"].diff(5)
    working["volume_ma"] = working["volume"].rolling(20).mean()
    working["volume_ratio"] = working["volume"] / working["volume_ma"]
    # Use the last CLOSED candle (-2) rather than the still-forming candle (-1)
    # so signals do not repaint / flip within the current bar.
    return working.iloc[-2] if len(working) >= 2 else working.iloc[-1]


def select_evaluation_price(
    df: pd.DataFrame, signal_row: pd.Series, in_position: bool
) -> float:
    """Use stable closed-candle prices for entries and the latest price for exits."""
    row = df.iloc[-1] if in_position else signal_row
    return float(row["close"])


def analyze_regime(df: pd.DataFrame) -> pd.Series:
    working = df.copy()
    working["ema_50"] = ta.ema(working["close"], length=50)
    working["rsi"] = ta.rsi(working["close"], length=14)
    working["ema_slope"] = working["ema_50"].diff(5)
    return working.iloc[-2] if len(working) >= 2 else working.iloc[-1]


def env_float(name: str, default: str, fallback_name: str = None) -> float:
    raw_value = os.getenv(name)
    if raw_value is None and fallback_name:
        raw_value = os.getenv(fallback_name)
    if raw_value is None:
        raw_value = default
    return float(str(raw_value).strip())


def build_profile_settings() -> Dict[str, Dict]:
    return {
        "core": {
            "label": "core",
            "risk_weight": float(os.getenv("TRADING_CORE_RISK_WEIGHT", "1.00")),
            "profit_target_pct": env_float("TRADING_CORE_PROFIT_TARGET_PCT", "0.030", "TRADING_PROFIT_TARGET_PCT"),
            "spike_reversal_pct": env_float("TRADING_CORE_SPIKE_REVERSAL_PCT", "0.018", "TRADING_SPIKE_REVERSAL_PCT"),
            "min_spike_profit_pct": env_float("TRADING_CORE_MIN_SPIKE_PROFIT", "0.015", "TRADING_MIN_SPIKE_PROFIT"),
            "atr_multiplier": env_float("TRADING_CORE_ATR_MULTIPLIER", "1.60", "TRADING_ATR_MULTIPLIER"),
            "rsi_entry_threshold": env_float("TRADING_CORE_RSI_ENTRY", "54", "TRADING_RSI_ENTRY"),
            "min_trend_strength": env_float("TRADING_CORE_MIN_TREND_STRENGTH", "0.008", "TRADING_MIN_TREND_STRENGTH"),
            "min_volume_ratio": float(os.getenv("TRADING_CORE_MIN_VOLUME_RATIO", "0.95")),
            "breakeven_trigger_pct": float(os.getenv("TRADING_CORE_BREAKEVEN_TRIGGER", "0.012")),
            "breakeven_lock_pct": float(os.getenv("TRADING_CORE_BREAKEVEN_LOCK", "0.003")),
            "trail_capture_ratio": float(os.getenv("TRADING_CORE_TRAIL_CAPTURE_RATIO", "0.55")),
            "high_volatility_atr_pct": float(os.getenv("TRADING_CORE_HIGH_VOL_ATR_PCT", "0.030")),
            "high_volatility_profit_target_scale": float(os.getenv("TRADING_CORE_HIGH_VOL_TARGET_SCALE", "0.90")),
            "high_volatility_spike_scale": float(os.getenv("TRADING_CORE_HIGH_VOL_SPIKE_SCALE", "0.90")),
            "high_volatility_atr_scale": float(os.getenv("TRADING_CORE_HIGH_VOL_ATR_SCALE", "1.10")),
            "profit_locks": [
                (0.015, 0.005),
                (0.030, 0.012),
                (0.050, 0.025),
            ],
            "allowed_regimes": {"risk_on", "mixed"},
        },
        "tactical": {
            "label": "tactical",
            "risk_weight": float(os.getenv("TRADING_TACTICAL_RISK_WEIGHT", "0.90")),
            "profit_target_pct": env_float("TRADING_TACTICAL_PROFIT_TARGET_PCT", "0.025", "TRADING_PROFIT_TARGET_PCT"),
            "spike_reversal_pct": env_float("TRADING_TACTICAL_SPIKE_REVERSAL_PCT", "0.014", "TRADING_SPIKE_REVERSAL_PCT"),
            "min_spike_profit_pct": env_float("TRADING_TACTICAL_MIN_SPIKE_PROFIT", "0.012", "TRADING_MIN_SPIKE_PROFIT"),
            "atr_multiplier": env_float("TRADING_TACTICAL_ATR_MULTIPLIER", "1.80", "TRADING_ATR_MULTIPLIER"),
            "rsi_entry_threshold": env_float("TRADING_TACTICAL_RSI_ENTRY", "56", "TRADING_RSI_ENTRY"),
            "min_trend_strength": env_float("TRADING_TACTICAL_MIN_TREND_STRENGTH", "0.010", "TRADING_MIN_TREND_STRENGTH"),
            "min_volume_ratio": float(os.getenv("TRADING_TACTICAL_MIN_VOLUME_RATIO", "1.00")),
            "breakeven_trigger_pct": float(os.getenv("TRADING_TACTICAL_BREAKEVEN_TRIGGER", "0.010")),
            "breakeven_lock_pct": float(os.getenv("TRADING_TACTICAL_BREAKEVEN_LOCK", "0.004")),
            "trail_capture_ratio": float(os.getenv("TRADING_TACTICAL_TRAIL_CAPTURE_RATIO", "0.65")),
            "high_volatility_atr_pct": float(os.getenv("TRADING_TACTICAL_HIGH_VOL_ATR_PCT", "0.025")),
            "high_volatility_profit_target_scale": float(os.getenv("TRADING_TACTICAL_HIGH_VOL_TARGET_SCALE", "0.90")),
            "high_volatility_spike_scale": float(os.getenv("TRADING_TACTICAL_HIGH_VOL_SPIKE_SCALE", "0.85")),
            "high_volatility_atr_scale": float(os.getenv("TRADING_TACTICAL_HIGH_VOL_ATR_SCALE", "1.10")),
            "profit_locks": [
                (0.010, 0.005),
                (0.020, 0.010),
                (0.035, 0.020),
            ],
            "allowed_regimes": {"risk_on", "mixed"},
        },
        "speculative": {
            "label": "speculative",
            "risk_weight": float(os.getenv("TRADING_SPECULATIVE_RISK_WEIGHT", "1.20")),
            "profit_target_pct": env_float("TRADING_SPECULATIVE_PROFIT_TARGET_PCT", "0.020", "TRADING_PROFIT_TARGET_PCT"),
            "spike_reversal_pct": env_float("TRADING_SPECULATIVE_SPIKE_REVERSAL_PCT", "0.010", "TRADING_SPIKE_REVERSAL_PCT"),
            "min_spike_profit_pct": env_float("TRADING_SPECULATIVE_MIN_SPIKE_PROFIT", "0.010", "TRADING_MIN_SPIKE_PROFIT"),
            "atr_multiplier": env_float("TRADING_SPECULATIVE_ATR_MULTIPLIER", "2.00", "TRADING_ATR_MULTIPLIER"),
            "rsi_entry_threshold": env_float("TRADING_SPECULATIVE_RSI_ENTRY", "60", "TRADING_RSI_ENTRY"),
            "min_trend_strength": env_float("TRADING_SPECULATIVE_MIN_TREND_STRENGTH", "0.015", "TRADING_MIN_TREND_STRENGTH"),
            "min_volume_ratio": float(os.getenv("TRADING_SPECULATIVE_MIN_VOLUME_RATIO", "1.10")),
            "breakeven_trigger_pct": float(os.getenv("TRADING_SPECULATIVE_BREAKEVEN_TRIGGER", "0.008")),
            "breakeven_lock_pct": float(os.getenv("TRADING_SPECULATIVE_BREAKEVEN_LOCK", "0.004")),
            "trail_capture_ratio": float(os.getenv("TRADING_SPECULATIVE_TRAIL_CAPTURE_RATIO", "0.75")),
            "high_volatility_atr_pct": float(os.getenv("TRADING_SPECULATIVE_HIGH_VOL_ATR_PCT", "0.020")),
            "high_volatility_profit_target_scale": float(os.getenv("TRADING_SPECULATIVE_HIGH_VOL_TARGET_SCALE", "0.85")),
            "high_volatility_spike_scale": float(os.getenv("TRADING_SPECULATIVE_HIGH_VOL_SPIKE_SCALE", "0.80")),
            "high_volatility_atr_scale": float(os.getenv("TRADING_SPECULATIVE_HIGH_VOL_ATR_SCALE", "1.15")),
            "profit_locks": [
                (0.008, 0.004),
                (0.015, 0.008),
                (0.025, 0.015),
            ],
            "allowed_regimes": {"risk_on"},
        },
    }


def resolve_symbol_profile(
    symbol: str,
    core_symbols: set,
    tactical_symbols: set,
    speculative_symbols: set,
) -> str:
    if symbol in core_symbols:
        return "core"
    if symbol in tactical_symbols:
        return "tactical"
    if symbol in speculative_symbols:
        return "speculative"
    if symbol in {"ETH/USD", "BTC/USD"}:
        return "core"
    return "tactical"


def place_entry_order(
    exchange,
    symbol: str,
    base_currency: str,
    amount: float,
    cost: float,
    use_limit_orders: bool,
    limit_order_offset_pct: float,
    enable_trading: bool,
) -> Tuple[bool, float, float, bool]:
    """Return (executed, filled amount, average price, ambiguous).

    `ambiguous` means a create-order call failed in a way that does not prove Coinbase
    rejected it (timeout, dropped connection, 5xx); the caller must not send another
    order for this symbol, because the first one may have filled.
    """
    if use_limit_orders:
        limit_price = exchange.fetch_ticker(symbol)["last"] * (1 - limit_order_offset_pct)
        print(
            f"[{base_currency}] 🚀 ENTER LONG (LIMIT): Buying {amount:.6f} {base_currency} "
            f"at ${limit_price:.2f} (Cost: ${cost:.2f})"
        )
        if not enable_trading:
            print(f"[{base_currency}]    (Simulated - use --execute to enable real trading)")
            return True, amount, limit_price, False

        try:
            order = exchange.create_limit_buy_order(symbol, amount, limit_price)
            print(f"[{base_currency}] ✅ Limit order placed: {order.get('id', 'N/A')}")
            time.sleep(5)
            order_status = exchange.fetch_order(order.get("id"), symbol)
            if order_status.get("status") == "closed":
                print(f"[{base_currency}] ✅ Limit order filled")
                filled, average = extract_fill(order_status, amount, limit_price)
                return True, filled, average, False
            # Do not leave the buy resting: it locks USD and can fill later without the
            # bot knowing, leaving an untracked position. Cancel, then keep any partial fill.
            cancelled = False
            try:
                exchange.cancel_order(order.get("id"), symbol)
                cancelled = True
            except Exception as cancel_exc:
                print(f"[{base_currency}] ⚠️  Could not cancel unfilled limit buy: {cancel_exc}")
            try:
                order_status = exchange.fetch_order(order.get("id"), symbol)
            except Exception:
                pass
            partial = float(order_status.get("filled") or 0.0)
            if partial > 0:
                average = float(order_status.get("average") or limit_price)
                print(f"[{base_currency}] ✅ Limit buy partially filled ({partial}); tracking the filled amount")
                return True, partial, average, False
            if cancelled:
                print(f"[{base_currency}] 🧹 Limit buy did not fill; cancelled. Will re-evaluate next cycle")
            else:
                print(f"[{base_currency}] ⏳ Limit buy still open (cancel failed). Will re-evaluate next cycle")
            return False, 0.0, 0.0, False
        except Exception as exc:
            print(f"[{base_currency}] ❌ Limit entry failed: {exc}")
            if order_failure_is_ambiguous(exc):
                # The limit buy may exist (or have filled); a market buy now could double it.
                print(f"[{base_currency}] 🛑 Not sending a market buy after an uncertain limit entry.")
                return False, 0.0, 0.0, True
            try:
                order = exchange.create_market_buy_order(symbol, cost)
                print(f"[{base_currency}] ✅ Fallback market order executed: {order.get('id', 'N/A')}")
                filled, average = extract_fill(order, amount, limit_price)
                return True, filled, average, False
            except Exception as fallback_exc:
                print(f"[{base_currency}] ❌ Market entry also failed: {fallback_exc}")
                return False, 0.0, 0.0, order_failure_is_ambiguous(fallback_exc)

    print(f"[{base_currency}] 🚀 ENTER LONG: Buying {amount:.6f} {base_currency} (Cost: ${cost:.2f})")
    if not enable_trading:
        print(f"[{base_currency}]    (Simulated - use --execute to enable real trading)")
        return True, amount, 0.0, False

    try:
        order = exchange.create_market_buy_order(symbol, cost)
        print(f"[{base_currency}] ✅ Order executed: {order.get('id', 'N/A')}")
        filled, average = extract_fill(order, amount, 0.0)
        return True, filled, average, False
    except Exception as exc:
        print(f"[{base_currency}] ❌ Order failed: {exc}")
        return False, 0.0, 0.0, order_failure_is_ambiguous(exc)


def get_regime_state(exchange, benchmark_symbols: List[str], regime_timeframe: str) -> Tuple[str, Dict[str, Dict]]:
    snapshots = {}
    bullish = 0
    bearish = 0

    for benchmark_symbol in benchmark_symbols:
        df = fetch_data(exchange, benchmark_symbol, regime_timeframe, limit=120)
        if df.empty or len(df) < 55:
            continue

        row = analyze_regime(df)
        price = row["close"]
        ema_50 = row["ema_50"]
        rsi = row["rsi"]
        ema_slope = row["ema_slope"]

        is_bullish = price > ema_50 and rsi >= 52 and ema_slope > 0
        is_bearish = price < ema_50 and rsi <= 48 and ema_slope < 0

        snapshots[benchmark_symbol] = {
            "price": price,
            "ema_50": ema_50,
            "rsi": rsi,
            "is_bullish": is_bullish,
            "is_bearish": is_bearish,
        }

        if is_bullish:
            bullish += 1
        elif is_bearish:
            bearish += 1

    if not snapshots:
        return "mixed", snapshots
    if bullish == len(snapshots):
        return "risk_on", snapshots
    if bearish == len(snapshots):
        return "risk_off", snapshots
    return "mixed", snapshots


def get_position_size(exchange, symbol: str, current_price: float, symbol_risk_slice: float, leverage: int) -> Tuple[float, float]:
    try:
        balance = exchange.fetch_balance()
        free_usd = balance.get("USD", {}).get("free", 0) or 0
        if free_usd <= 0:
            free_usd = balance.get("USDC", {}).get("free", 0) or 0
        return compute_position_size(free_usd, current_price, symbol_risk_slice, leverage)
    except Exception as exc:
        print(f"Balance Error for {symbol}: {exc}")
        return 0, 0


def load_start_equity_from_journal(journal, day: str) -> float:
    start_iso, end_iso = daily_utc_bounds(day)
    # Bound to the same UTC day so a later day's snapshot is never used as this day's baseline.
    snapshot = journal.get_first_snapshot_after(start_iso, end_iso)
    if not snapshot:
        return 0.0

    try:
        return float(snapshot.get("total_estimated_usd") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def initialize_daily_state(exchange, journal, day: str) -> Dict:
    start_iso, end_iso = daily_utc_bounds(day)
    start_equity = load_start_equity_from_journal(journal, day)

    if start_equity > 0:
        print(f"🛡️ Restored start-of-day equity from journal: {format_price(start_equity)}")
    else:
        try:
            snapshot = fetch_portfolio_snapshot(exchange)
            start_equity = snapshot["total_estimated_usd"]
            journal.log_portfolio_snapshot(
                total_estimated_usd=snapshot["total_estimated_usd"],
                free_usd=snapshot["free_usd"],
                invested_usd=snapshot["invested_usd"],
                positions=snapshot["positions"],
            )
        except Exception as exc:
            journal.log_event(
                "warning",
                reason="initial_snapshot_failed",
                status="warning",
                payload={"message": str(exc)},
            )

    events = journal.get_events_between(start_iso, end_iso)
    return restore_daily_state_from_events(day, events, start_equity)


def roll_daily_state_if_needed(state: Dict, exchange, journal) -> None:
    today = current_day_key()
    if today == state["day"]:
        return

    journal.log_event(
        "daily_reset",
        status="reset",
        payload={
            "previous_day": state["day"],
            "trades": state["trades"],
            "realized_pnl_usd": state["realized_pnl_usd"],
            "symbol_trades": state["symbol_trades"],
            "symbol_realized_pnl_usd": state["symbol_realized_pnl_usd"],
            "halted_symbols": [s for s, v in state["symbol_halted"].items() if v],
        },
    )
    reset_daily_state(state, today, 0.0)
    restored_state = initialize_daily_state(exchange, journal, today)
    state.clear()
    state.update(restored_state)


def reconcile_open_positions(
    exchange,
    symbols: List[str],
    positions: Dict,
    symbol_profiles: Dict,
    profile_settings: Dict,
    timeframe: str,
    min_value_usd: float,
    journal,
) -> None:
    """Rebuild in-memory position state from existing exchange balances on startup.

    Without this, a restart forgets open positions, so their stops go unmanaged and
    the bot may re-buy coins already held.

    Full-wallet mark-price ATR stops are unsafe: they treat long-term BTC/ETH bags
    as bot inventory and can sell them on the next small dip. Only journaled bot
    fills that are still open are restored; other holdings are left alone.
    """
    try:
        balance = exchange.fetch_balance()
    except Exception as exc:
        print(f"⚠️  Could not fetch balance for reconciliation: {exc}")
        return

    journal_positions: Dict[str, Dict] = {}
    try:
        journal_positions = restore_open_positions_from_events(
            journal.get_trade_lifecycle_events()
        )
    except Exception as exc:
        print(f"⚠️  Could not restore journaled positions: {exc}")

    for symbol in symbols:
        base_currency = symbol.split("/")[0]
        info = balance.get(base_currency, {})
        if not isinstance(info, dict):
            continue
        held_amount = info.get("total", 0) or info.get("free", 0) or 0
        if held_amount <= 0:
            continue

        df = fetch_data(exchange, symbol, timeframe)
        if df.empty or len(df) < 30:
            continue

        row = analyze_market(df)
        price = select_evaluation_price(df, row, in_position=True)
        atr = row["atr"]
        usd_value = held_amount * price
        profile_name = symbol_profiles[symbol]
        profile = profile_settings[profile_name]
        planned = plan_reconciled_position(
            held_amount,
            usd_value,
            min_value_usd,
            price,
            atr,
            profile["atr_multiplier"],
            profile["profit_target_pct"],
            journal_positions.get(symbol),
        )
        if planned is None:
            continue

        if planned["manage_exits"]:
            positions[symbol].update(planned)
            print(
                f"[{base_currency}] ♻️  Restored journaled position: "
                f"{planned['position_amount']:.6f} @ {format_price(planned['entry_price'])} "
                f"(held {held_amount:.6f}, ${usd_value:.2f})"
            )
        else:
            # Holdings the bot did not buy are left out of its positions entirely: no
            # stops, no targets, and they do not count toward max_open. The bot may still
            # buy this coin; it then manages (and sells) only its own fill.
            print(
                f"[{base_currency}] ♻️  Existing {held_amount:.6f} {base_currency} "
                f"(${usd_value:.2f}) has no journaled bot entry. Leaving it alone "
                "(no stops or targets)."
            )
        journal.log_event(
            "position_reconciled",
            symbol=symbol,
            profile=profile_name,
            status="restored" if planned["manage_exits"] else "hold_only",
            price=planned["entry_price"] or price,
            amount=planned["position_amount"],
            cost_usd=usd_value,
            payload={
                "manage_exits": planned["manage_exits"],
                "held_amount": held_amount,
                "note": (
                    "restored from journaled fill"
                    if planned["manage_exits"]
                    else "unknown-origin holding; not managed by the bot"
                ),
            },
        )


def sync_tracked_positions(
    exchange,
    symbols: List[str],
    positions: Dict,
    min_value_usd: float,
    journal,
) -> None:
    """Periodically correct tracked positions against real balances.

    Clears positions that were sold or moved outside the bot, and resizes ones whose
    held amount drifted. It never adopts untracked coins mid-run (startup reconciliation
    handles that when TRADING_RECONCILE_ON_START is on), so manual holdings are not
    suddenly put under the bot's stops.
    """
    try:
        balance = exchange.fetch_balance()
    except Exception as exc:
        print(f"⚠️  Position sync skipped (balance fetch failed): {exc}")
        return

    for symbol in symbols:
        pos = positions[symbol]
        if not pos["in_position"]:
            continue
        base_currency = symbol.split("/")[0]
        _, held_total = balance_amounts(balance, base_currency)
        try:
            price = float(exchange.fetch_ticker(symbol)["last"])
        except Exception:
            price = pos["entry_price"]

        action = reconcile_action(True, pos["position_amount"], held_total, price, min_value_usd)
        if action == "none":
            continue

        print(
            f"[{base_currency}] ♻️  Position sync: {action} "
            f"(tracked={pos['position_amount']:.8f}, held={held_total:.8f})"
        )
        journal.log_event(
            "position_synced",
            symbol=symbol,
            status=action,
            price=price,
            amount=held_total,
            payload={"tracked_amount": pos["position_amount"], "held_total": held_total},
        )
        if action == "clear":
            reset_position_state(pos, record_exit=True)
        elif action == "resize":
            pos["position_amount"] = held_total


load_dotenv()

parser = argparse.ArgumentParser(description="Multi-Symbol Coinbase Trading Bot")
parser.add_argument("--test", action="store_true", help="Run in test mode")
parser.add_argument("--sandbox", action="store_true", help="Use sandbox environment")
parser.add_argument("--execute", action="store_true", help="Enable actual trade execution")
args = parser.parse_args()

use_sandbox = args.sandbox or args.test
enable_trading = args.execute

if use_sandbox and os.path.exists(".env.sandbox"):
    load_dotenv(".env.sandbox", override=True)
elif not use_sandbox and os.path.exists(".env.production"):
    load_dotenv(".env.production", override=True)

symbols = parse_symbol_list(
    os.getenv("TRADING_SYMBOLS", "ETH/USD,BTC/USD,LINK/USD,SHIB/USD,ALGO/USD,FET/USD")
)
timeframe = os.getenv("TRADING_TIMEFRAME", "5m")
leverage = int(os.getenv("TRADING_LEVERAGE", "5"))
risk_pct = float(os.getenv("TRADING_RISK_PCT", "0.20"))
check_interval = int(os.getenv("TRADING_CHECK_INTERVAL", "60"))
cooldown_minutes = int(os.getenv("TRADING_COOLDOWN_MINUTES", "5"))
min_order_size = float(os.getenv("TRADING_MIN_ORDER_SIZE", "1.00"))
benchmark_symbols = parse_symbol_list(os.getenv("TRADING_REGIME_SYMBOLS", "BTC/USD,ETH/USD"))
regime_timeframe = os.getenv("TRADING_REGIME_TIMEFRAME", "1h")

use_limit_orders = os.getenv("TRADING_USE_LIMIT_ORDERS", "false").lower() == "true"
limit_order_offset_pct = float(os.getenv("TRADING_LIMIT_ORDER_OFFSET", "0.001"))
log_signal_checks = os.getenv("TRADING_LOG_SIGNAL_CHECKS", "true").lower() == "true"
snapshot_interval_minutes = int(os.getenv("TRADING_PORTFOLIO_SNAPSHOT_MINUTES", "30"))

# Risk guardrails (set any to 0 to disable that specific limit).
# Trade counts and the loss limit are tracked PER COIN.
max_open_positions = int(os.getenv("TRADING_MAX_OPEN_POSITIONS", "3"))
max_trades_per_day = int(os.getenv("TRADING_MAX_TRADES_PER_DAY", "0"))
max_trades_per_symbol_per_day = int(os.getenv("TRADING_MAX_TRADES_PER_SYMBOL_PER_DAY", "6"))
daily_loss_limit_pct = float(os.getenv("TRADING_DAILY_LOSS_LIMIT_PCT", "0.05"))
# Re-entries on a coin must present a signal at least as strong as its previous entry.
require_stronger_reentry = os.getenv("TRADING_REQUIRE_STRONGER_REENTRY", "true").lower() == "true"
min_setup_improvement = float(os.getenv("TRADING_MIN_SETUP_IMPROVEMENT", "0.0"))
reconcile_on_start = os.getenv("TRADING_RECONCILE_ON_START", "true").lower() == "true"
reconcile_min_value_usd = float(
    os.getenv("TRADING_RECONCILE_MIN_USD", os.getenv("MIN_POSITION_VALUE_USD", "5.00"))
)
# How often tracked positions are checked against real balances (0 disables).
position_sync_minutes = float(os.getenv("TRADING_POSITION_SYNC_MINUTES", "10"))
exit_backoff = ExitBackoff(
    free_retries=int(os.getenv("TRADING_EXIT_FREE_RETRIES", "2")),
    base_seconds=float(os.getenv("TRADING_EXIT_BACKOFF_SECONDS", "120")),
    max_seconds=float(os.getenv("TRADING_EXIT_BACKOFF_MAX_SECONDS", "1800")),
)

core_symbols = set(parse_symbol_list(os.getenv("TRADING_CORE_SYMBOLS", "ETH/USD,BTC/USD")))
tactical_symbols = set(parse_symbol_list(os.getenv("TRADING_TACTICAL_SYMBOLS", "LINK/USD,SHIB/USD")))
speculative_symbols = set(parse_symbol_list(os.getenv("TRADING_SPECULATIVE_SYMBOLS", "ALGO/USD,FET/USD")))
profile_settings = build_profile_settings()

symbol_profiles = {
    symbol: resolve_symbol_profile(symbol, core_symbols, tactical_symbols, speculative_symbols)
    for symbol in symbols
}
symbol_weights = {
    symbol: profile_settings[symbol_profiles[symbol]]["risk_weight"]
    for symbol in symbols
}
total_risk_weight = sum(symbol_weights.values()) or float(len(symbols) or 1)

api_key = os.getenv("COINBASE_API_KEY", "YOUR_API_KEY")
api_secret = os.getenv("COINBASE_API_SECRET", "YOUR_SECRET_KEY")
api_passphrase = os.getenv("COINBASE_API_PASSPHRASE", "")
journal = TradingJournal.from_env()

if api_secret and "\\n" in api_secret:
    api_secret = api_secret.replace("\\n", "\n")

if args.test:
    print("🧪 TEST MODE ENABLED")
    print("=" * 60)

try:
    # Coinbase Advanced Trade is exposed as `ccxt.coinbase` in current ccxt versions.
    # Older aliases (e.g. `coinbaseadvanced`) may not exist, so resolve defensively
    # with getattr instead of attribute access that would raise AttributeError.
    if use_sandbox:
        preferred_exchange_ids = ["coinbaseexchange", "coinbase", "coinbaseadvanced"]
    else:
        preferred_exchange_ids = ["coinbase", "coinbaseadvanced", "coinbaseexchange"]

    ExchangeClass = None
    exchange_id = None
    for candidate_id in preferred_exchange_ids:
        ExchangeClass = getattr(ccxt, candidate_id, None)
        if ExchangeClass is not None:
            exchange_id = candidate_id
            break
    if ExchangeClass is None:
        raise AttributeError(
            "No Coinbase exchange class found in ccxt. Update ccxt: pip install -U ccxt"
        )

    exchange_config = {
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "sandbox": use_sandbox,
        # Includes fetchBalance=v3 so holds are not reported as free (see position_sync).
        "options": coinbase_exchange_options(),
    }

    if use_sandbox:
        exchange_config["password"] = api_passphrase if api_passphrase else ""
    elif api_passphrase:
        exchange_config["password"] = api_passphrase

    exchange = ExchangeClass(exchange_config)
    print(f"🔌 Connecting to {'SANDBOX' if use_sandbox else 'PRODUCTION'} via ccxt.{exchange_id}...")
    exchange.load_markets()
    print("✅ Connected to Coinbase Advanced Trade successfully.")
    print(f"📊 Trading symbols: {', '.join(symbols)}")

    if args.test:
        print(f"📊 Loaded {len(exchange.markets)} markets")
        for symbol in symbols:
            if symbol in exchange.markets:
                print(f"✅ Symbol {symbol} is available")
            else:
                print(f"⚠️  Symbol {symbol} not found")
except Exception as exc:
    journal.log_event(
        "runtime_error",
        reason="exchange_connection",
        status="failed",
        payload={"message": str(exc)},
    )
    print(f"❌ Connection Error: {exc}")
    sys.exit()

leverage_setup_succeeded = True
try:
    for symbol in symbols:
        exchange.set_leverage(leverage, symbol)
    print(f"⚡ Leverage set to {leverage}x for all symbols.")
except Exception as exc:
    leverage_setup_succeeded = False
    journal.log_event(
        "warning",
        reason="set_leverage_not_supported",
        status="warning",
        payload={"message": str(exc)},
    )
    print(f"⚠️  Could not set leverage automatically: {exc}")

effective_leverage = resolve_effective_leverage(leverage, leverage_setup_succeeded)

if leverage > 1:
    print(
        f"⚠️  TRADING_LEVERAGE={leverage}. Coinbase Advanced Trade spot has no leverage; "
        "set TRADING_LEVERAGE=1 unless you are certain your account supports margin."
    )
    if effective_leverage == 1:
        print("🛡️ Leverage setup failed; sizing new entries with 1x spot buying power.")

positions = {}
for symbol in symbols:
    positions[symbol] = {
        "in_position": False,
        "trailing_stop_price": 0.0,
        "position_amount": 0.0,
        "entry_price": 0.0,
        "breakeven_set": False,
        "peak_price": 0.0,
        "trailing_profit_target": 0.0,
        "last_exit_time": 0,
        "orders_halted": False,
        "manage_exits": True,
    }

if reconcile_on_start:
    print("♻️  Reconciling existing exchange positions...")
    reconcile_open_positions(
        exchange,
        symbols,
        positions,
        symbol_profiles,
        profile_settings,
        timeframe,
        reconcile_min_value_usd,
        journal,
    )

print(f"🛡️ Active. Risking {risk_pct * 100:.1f}% total across {len(symbols)} symbols.")
print(f"🧭 Market regime guardrails use {', '.join(benchmark_symbols)} on {regime_timeframe} candles.")
print(
    "🗃️ Journal backend: "
    f"{journal.describe_backend()}"
    + ("" if journal.is_persistent() else " (non-persistent unless you add DATABASE_URL)")
)
if use_limit_orders:
    print("💵 Order Type: LIMIT ORDERS with market fallback")
else:
    print("💵 Order Type: MARKET ORDERS")
for symbol in symbols:
    profile_name = symbol_profiles[symbol]
    profile = profile_settings[profile_name]
    risk_slice = risk_pct * symbol_weights[symbol] / total_risk_weight
    print(
        f"   {symbol:<10} profile={profile_name:<11} "
        f"risk={format_pct(risk_slice)} target={format_pct(profile['profit_target_pct'])} "
        f"spike={format_pct(profile['spike_reversal_pct'])}"
    )
print(f"⏸️  Cooldown Period: {cooldown_minutes} minutes after exit")
print(f"⏱️  Check Interval: {check_interval} seconds")
print(
    "🚧 Daily guardrails (per coin): "
    f"max_open={max_open_positions or 'off'} "
    f"max_trades/coin={max_trades_per_symbol_per_day or 'off'} "
    f"max_trades/day_total={max_trades_per_day or 'off'} "
    f"loss_limit/coin={format_pct(daily_loss_limit_pct) if daily_loss_limit_pct > 0 else 'off'} "
    f"stronger_reentry={'on' if require_stronger_reentry else 'off'}"
)
if enable_trading:
    print("⚠️  TRADING ENABLED - Real orders will be executed!")
else:
    print("ℹ️  Trading disabled - orders are simulated (use --execute to enable)")

journal.log_event(
    "bot_started",
    status="running",
    payload={
        "symbols": symbols,
        "timeframe": timeframe,
        "regime_symbols": benchmark_symbols,
        "risk_pct": risk_pct,
        "leverage": leverage,
        "effective_leverage": effective_leverage,
        "enable_trading": enable_trading,
        "journal_backend": journal.describe_backend(),
    },
)

daily_state = initialize_daily_state(exchange, journal, current_day_key())
if daily_loss_limit_pct > 0 and daily_state.get("start_equity_usd", 0) <= 0:
    journal.log_event(
        "warning",
        reason="daily_loss_equity_unavailable",
        status="warning",
        payload={
            "message": "Daily loss limit is enabled but no start-of-day equity baseline is available; new entries will be blocked.",
            "loss_limit_pct": daily_loss_limit_pct,
        },
    )
    print(
        "🛑 Daily loss guardrail has no start-of-day equity baseline; "
        "blocking new entries until a portfolio snapshot is available."
    )

last_regime_label = None
last_snapshot_time = time.time()
last_position_sync_time = time.time()

while True:
    roll_daily_state_if_needed(daily_state, exchange, journal)
    if position_sync_minutes > 0 and (time.time() - last_position_sync_time) >= position_sync_minutes * 60:
        sync_tracked_positions(exchange, symbols, positions, reconcile_min_value_usd, journal)
        last_position_sync_time = time.time()
    regime_label, regime_snapshots = get_regime_state(exchange, benchmark_symbols, regime_timeframe)
    if regime_label != last_regime_label:
        print(f"🌡️ Market Regime: {regime_label.upper()}")
        for benchmark_symbol, snapshot in regime_snapshots.items():
            print(
                f"   {benchmark_symbol}: price={format_price(snapshot['price'])} "
                f"EMA50={format_price(snapshot['ema_50'])} RSI={snapshot['rsi']:.2f}"
            )
        journal.log_event(
            "regime_changed",
            regime=regime_label,
            status="updated",
            payload={"snapshots": regime_snapshots},
        )
        last_regime_label = regime_label

    for symbol in symbols:
        try:
            df = fetch_data(exchange, symbol, timeframe)
            if df.empty or len(df) < 30:
                continue

            row = analyze_market(df)
            pos = positions[symbol]
            price = select_evaluation_price(df, row, pos["in_position"])
            ema_20 = row["ema_20"]
            atr = row["atr"]
            rsi = row["rsi"]
            ema_slope = row.get("ema_slope", 0)
            volume_ratio = row.get("volume_ratio", 1.0)

            base_currency = symbol.split("/")[0]
            profile_name = symbol_profiles[symbol]
            profile = profile_settings[profile_name]

            trend_strength = abs(price - ema_20) / ema_20 if ema_20 > 0 else 0
            atr_pct = atr / price if price > 0 else 0

            dynamic_profit_target = profile["profit_target_pct"]
            dynamic_spike_reversal = profile["spike_reversal_pct"]
            dynamic_min_spike_profit = profile["min_spike_profit_pct"]
            dynamic_atr_multiplier = profile["atr_multiplier"]

            if atr_pct >= profile["high_volatility_atr_pct"]:
                dynamic_profit_target *= profile["high_volatility_profit_target_scale"]
                dynamic_spike_reversal *= profile["high_volatility_spike_scale"]
                dynamic_atr_multiplier *= profile["high_volatility_atr_scale"]

            position_label = (
                "HALTED" if pos.get("orders_halted") else ("YES" if pos["in_position"] else "NO")
            )
            print(
                f"[{base_currency}] Price: {format_price(price)} | RSI: {rsi:.2f} | "
                f"Stop: {format_price(pos['trailing_stop_price'])} | "
                f"Position: {position_label} | "
                f"Profile: {profile_name}"
            )
            if pos.get("orders_halted"):
                continue

            if not pos["in_position"]:
                current_time = time.time()
                time_since_exit = (
                current_time - pos["last_exit_time"]
                    if pos["last_exit_time"] > 0
                    else cooldown_minutes * 60 + 1
                )

                price_above_ema = price > ema_20
                rsi_strong = rsi > profile["rsi_entry_threshold"]
                trend_strong_enough = trend_strength >= profile["min_trend_strength"]
                ema_trending_up = ema_slope > 0
                volume_adequate = volume_ratio >= profile["min_volume_ratio"]
                cooldown_active = time_since_exit < cooldown_minutes * 60
                regime_allowed = regime_label in profile["allowed_regimes"]
                blocked_reasons = []

                open_positions_count = sum(
                    1 for state in positions.values() if state["in_position"]
                )

                current_signal = {
                    "rsi": rsi,
                    "trend_strength": trend_strength,
                    "volume_ratio": volume_ratio,
                }
                limit_reasons = evaluate_entry_limits(
                    daily_state,
                    symbol,
                    open_positions_count,
                    max_open_positions,
                    max_trades_per_day,
                    max_trades_per_symbol_per_day,
                    daily_loss_limit_pct,
                    require_stronger_setup=require_stronger_reentry,
                    current_signal=current_signal,
                    min_setup_improvement=min_setup_improvement,
                )
                # Latch the per-coin halt the first time a coin breaches its loss budget.
                if "daily_loss_limit" in limit_reasons and not daily_state["symbol_halted"].get(symbol):
                    daily_state["symbol_halted"][symbol] = True
                    print(
                        f"[{base_currency}] 🛑 Per-coin daily loss limit reached "
                        f"(realized {format_price(daily_state['symbol_realized_pnl_usd'].get(symbol, 0.0))}). "
                        "Pausing new entries for this coin until tomorrow."
                    )
                    journal.log_event(
                        "daily_loss_limit_triggered",
                        symbol=symbol,
                        profile=profile_name,
                        status="halted",
                        payload={
                            "symbol_realized_pnl_usd": daily_state["symbol_realized_pnl_usd"].get(symbol, 0.0),
                            "start_equity_usd": daily_state["start_equity_usd"],
                            "loss_limit_pct": daily_loss_limit_pct,
                        },
                    )
                blocked_reasons.extend(limit_reasons)
                if cooldown_active:
                    blocked_reasons.append("cooldown_active")
                if not regime_allowed:
                    blocked_reasons.append("regime_blocked")
                if not price_above_ema:
                    blocked_reasons.append("price_below_ema")
                if not rsi_strong:
                    blocked_reasons.append("rsi_below_threshold")
                if not trend_strong_enough:
                    blocked_reasons.append("trend_too_weak")
                if not ema_trending_up:
                    blocked_reasons.append("ema_not_rising")
                if not volume_adequate:
                    blocked_reasons.append("volume_below_average")

                if log_signal_checks:
                    journal.log_event(
                        "signal_evaluation",
                        symbol=symbol,
                        profile=profile_name,
                        regime=regime_label,
                        status="entry_ready" if not blocked_reasons else "blocked",
                        price=price,
                        payload={
                            "entry_ready": not blocked_reasons,
                            "blocked_reasons": blocked_reasons,
                            "rsi": rsi,
                            "ema_20": ema_20,
                            "atr": atr,
                            "atr_pct": atr_pct,
                            "trend_strength": trend_strength,
                            "ema_slope": ema_slope,
                            "volume_ratio": volume_ratio,
                            "cooldown_seconds_remaining": max(cooldown_minutes * 60 - time_since_exit, 0),
                        },
                    )

                if blocked_reasons:
                    continue

                if price_above_ema and rsi_strong and trend_strong_enough and ema_trending_up and volume_adequate:
                    risk_slice = risk_pct * symbol_weights[symbol] / total_risk_weight
                    amount, cost = get_position_size(
                        exchange, symbol, price, risk_slice, effective_leverage
                    )

                    if cost < min_order_size:
                        journal.log_event(
                            "entry_skipped",
                            symbol=symbol,
                            profile=profile_name,
                            regime=regime_label,
                            reason="order_below_minimum",
                            status="skipped",
                            price=price,
                            amount=amount,
                            cost_usd=cost,
                        )
                        print(
                            f"[{base_currency}] ⚠️  Order too small: "
                            f"${cost:.2f} < ${min_order_size:.2f} minimum. Skipping."
                        )
                        continue

                    if amount <= 0:
                        journal.log_event(
                            "entry_skipped",
                            symbol=symbol,
                            profile=profile_name,
                            regime=regime_label,
                            reason="no_position_size",
                            status="skipped",
                            price=price,
                        )
                        continue

                    entry_executed, filled_amount, fill_price, entry_ambiguous = place_entry_order(
                        exchange,
                        symbol,
                        base_currency,
                        amount,
                        cost,
                        use_limit_orders,
                        limit_order_offset_pct,
                        enable_trading,
                    )

                    if entry_ambiguous:
                        halt_symbol_orders(
                            pos, journal, symbol, profile_name, regime_label, "buy", "entry"
                        )
                        continue

                    if entry_executed:
                        effective_price = fill_price if fill_price and fill_price > 0 else price
                        effective_amount = filled_amount if filled_amount and filled_amount > 0 else amount
                        pos["trailing_stop_price"] = effective_price - (atr * dynamic_atr_multiplier)
                        pos["position_amount"] = effective_amount
                        pos["entry_price"] = effective_price
                        pos["peak_price"] = effective_price
                        pos["trailing_profit_target"] = effective_price * (1 + dynamic_profit_target)
                        pos["in_position"] = True
                        pos["breakeven_set"] = False
                        pos["manage_exits"] = True
                        record_trade(daily_state, symbol, signal=current_signal)
                        journal.log_event(
                            "entry_executed",
                            symbol=symbol,
                            profile=profile_name,
                            regime=regime_label,
                            side="buy",
                            status="executed" if enable_trading else "simulated",
                            price=effective_price,
                            amount=effective_amount,
                            cost_usd=cost,
                            payload={
                                "rsi": rsi,
                                "atr_pct": atr_pct,
                                "trend_strength": trend_strength,
                                "volume_ratio": volume_ratio,
                                "profit_target_pct": dynamic_profit_target,
                                "spike_reversal_pct": dynamic_spike_reversal,
                            },
                        )
                    else:
                        journal.log_event(
                            "entry_unfilled_or_failed",
                            symbol=symbol,
                            profile=profile_name,
                            regime=regime_label,
                            side="buy",
                            status="pending_or_failed",
                            price=price,
                            amount=amount,
                            cost_usd=cost,
                        )

            else:
                if not pos.get("manage_exits", True):
                    continue

                entry_price = pos["entry_price"]
                profit_pct = (price - entry_price) / entry_price if entry_price > 0 else 0

                if price > pos["peak_price"]:
                    pos["peak_price"] = price
                    new_target = entry_price * (1 + dynamic_profit_target) + (
                        (price - entry_price) * profile["trail_capture_ratio"]
                    )
                    if new_target > pos["trailing_profit_target"]:
                        pos["trailing_profit_target"] = new_target

                peak_profit_pct = (
                    (pos["peak_price"] - entry_price) / entry_price if entry_price > 0 else 0
                )
                drop_from_peak_pct = (
                    (pos["peak_price"] - price) / pos["peak_price"] if pos["peak_price"] > 0 else 0
                )
                profit_target_price = entry_price * (1 + dynamic_profit_target)

                # Ratchet the protective stop before deciding whether to exit.
                potential_stop = price - (atr * dynamic_atr_multiplier)
                if potential_stop > pos["trailing_stop_price"]:
                    pos["trailing_stop_price"] = potential_stop

                if (
                    not pos["breakeven_set"]
                    and profit_pct >= profile["breakeven_trigger_pct"]
                ):
                    protected_price = entry_price * (1 + profile["breakeven_lock_pct"])
                    pos["trailing_stop_price"] = max(pos["trailing_stop_price"], protected_price)
                    pos["breakeven_set"] = True
                    print(
                        f"[{base_currency}] 🔒 Stop moved above breakeven at "
                        f"{format_price(pos['trailing_stop_price'])}"
                    )

                for trigger_pct, locked_pct in profile["profit_locks"]:
                    if profit_pct >= trigger_pct:
                        locked_price = entry_price * (1 + locked_pct)
                        if pos["trailing_stop_price"] < locked_price:
                            pos["trailing_stop_price"] = locked_price
                            print(
                                f"[{base_currency}] 🔒 Profit locked: {locked_pct * 100:.1f}% "
                                f"at {format_price(pos['trailing_stop_price'])}"
                            )

                stop_hit = price <= pos["trailing_stop_price"]

                # Pick ONE exit reason per cycle (previously up to four sell attempts
                # fired back to back in the same cycle when several conditions were true).
                exit_reason = None
                exit_label = None
                exit_payload = {}
                if (
                    peak_profit_pct >= dynamic_min_spike_profit
                    and drop_from_peak_pct >= dynamic_spike_reversal
                ):
                    exit_reason, exit_label = "spike_reversal", "Spike reversal"
                    exit_payload = {
                        "peak_profit_pct": peak_profit_pct,
                        "drop_from_peak_pct": drop_from_peak_pct,
                    }
                    print(
                        f"[{base_currency}] 📉 SPIKE REVERSAL DETECTED: "
                        f"Price dropped {drop_from_peak_pct * 100:.2f}% from peak "
                        f"{format_price(pos['peak_price'])} "
                        f"(P/L now {profit_pct * 100:.2f}%, peak {peak_profit_pct * 100:.2f}%)"
                    )
                elif price >= profit_target_price:
                    exit_reason, exit_label = "profit_target", "Profit-taking"
                    exit_payload = {"target_price": profit_target_price}
                    print(
                        f"[{base_currency}] 💰 PROFIT TARGET REACHED: "
                        f"{profit_pct * 100:.2f}% profit at {format_price(price)}"
                    )
                elif pos["trailing_profit_target"] > 0 and price >= pos["trailing_profit_target"]:
                    exit_reason, exit_label = "trailing_profit", "Trailing profit"
                    exit_payload = {"trailing_profit_target": pos["trailing_profit_target"]}
                    print(
                        f"[{base_currency}] 💰 TRAILING PROFIT TARGET REACHED: "
                        f"{profit_pct * 100:.2f}% profit at {format_price(price)}"
                    )
                elif stop_hit:
                    exit_reason, exit_label = "stop_loss", "Stop-loss"
                    exit_payload = {"stop_price": pos["trailing_stop_price"]}
                    print(
                        f"[{base_currency}] 🚨 STOP LOSS TRIGGERED at {format_price(price)} "
                        f"(Entry: {format_price(entry_price)}, P/L: {profit_pct * 100:.2f}%)"
                    )

                if exit_reason is None:
                    continue

                if not exit_backoff.should_attempt(symbol):
                    print(
                        f"[{base_currency}] ⏸️  {exit_label} exit paused after "
                        f"{exit_backoff.failures(symbol)} failed attempts; retrying in "
                        f"{exit_backoff.seconds_until_retry(symbol):.0f}s"
                    )
                    continue

                exit_report = {}
                exit_result = place_exit_order(
                    exchange,
                    symbol,
                    base_currency,
                    pos["position_amount"],
                    exit_label,
                    use_limit_orders,
                    limit_order_offset_pct,
                    enable_trading,
                    # A breached stop always exits at market, whatever the trigger.
                    force_market=stop_hit,
                    report=exit_report,
                )
                if exit_result == EXIT_AMBIGUOUS:
                    halt_symbol_orders(
                        pos, journal, symbol, profile_name, regime_label, "sell", exit_reason
                    )
                    continue
                if exit_result == EXIT_NOTHING_TO_SELL:
                    # The coins were sold or moved outside the bot (or only dust is left).
                    # Close the tracked position, but no sale happened here, so record no P&L.
                    exit_backoff.record_success(symbol)
                    journal.log_event(
                        "position_closed_without_sale",
                        symbol=symbol,
                        profile=profile_name,
                        regime=regime_label,
                        reason=exit_reason,
                        status="closed",
                        price=price,
                        amount=pos["position_amount"],
                        payload={"note": "no sellable balance; no realized P&L recorded"},
                    )
                    reset_position_state(pos, record_exit=True)
                elif exit_result == EXIT_SOLD:
                    exit_backoff.record_success(symbol)
                    estimated_pnl = (price - entry_price) * pos["position_amount"]
                    exit_payload["estimated_pnl_usd"] = estimated_pnl
                    journal.log_event(
                        "exit_executed",
                        symbol=symbol,
                        profile=profile_name,
                        regime=regime_label,
                        side="sell",
                        reason=exit_reason,
                        status="executed" if enable_trading else "simulated",
                        price=price,
                        amount=pos["position_amount"],
                        cost_usd=price * pos["position_amount"],
                        profit_pct=profit_pct,
                        payload=exit_payload,
                    )
                    record_realized_pnl(daily_state, symbol, estimated_pnl)
                    reset_position_state(pos, record_exit=True)
                elif exit_result == EXIT_PARTIAL:
                    # Only part was sold; the rest is on hold (e.g. under a manual order).
                    # Book P&L for what was sold, keep tracking the remainder, and back off
                    # before retrying it.
                    sold_amount = min(float(exit_report.get("sold_amount") or 0.0), pos["position_amount"])
                    remaining_amount = pos["position_amount"] - sold_amount
                    estimated_pnl = (price - entry_price) * sold_amount
                    delay = exit_backoff.record_failure(symbol)
                    exit_payload["estimated_pnl_usd"] = estimated_pnl
                    exit_payload["remaining_amount"] = remaining_amount
                    exit_payload["retry_in_seconds"] = delay
                    journal.log_event(
                        "exit_partial",
                        symbol=symbol,
                        profile=profile_name,
                        regime=regime_label,
                        side="sell",
                        reason=exit_reason,
                        status="executed",
                        price=price,
                        amount=sold_amount,
                        cost_usd=price * sold_amount,
                        profit_pct=profit_pct,
                        payload=exit_payload,
                    )
                    record_realized_pnl(daily_state, symbol, estimated_pnl)
                    pos["position_amount"] = remaining_amount
                else:
                    delay = exit_backoff.record_failure(symbol)
                    journal.log_event(
                        "exit_unfilled_or_failed",
                        symbol=symbol,
                        profile=profile_name,
                        regime=regime_label,
                        side="sell",
                        reason=exit_reason,
                        status="failed",
                        price=price,
                        amount=pos["position_amount"],
                        profit_pct=profit_pct,
                        payload={
                            "consecutive_failures": exit_backoff.failures(symbol),
                            "retry_in_seconds": delay,
                        },
                    )

        except Exception as exc:
            journal.log_event(
                "runtime_error",
                symbol=symbol,
                profile=symbol_profiles.get(symbol),
                regime=last_regime_label,
                reason="symbol_loop_exception",
                status="error",
                payload={"message": str(exc)},
            )
            print(f"[{symbol}] Error: {exc}")
            continue

    if snapshot_interval_minutes > 0 and (time.time() - last_snapshot_time) >= snapshot_interval_minutes * 60:
        try:
            snapshot = fetch_portfolio_snapshot(exchange)
            journal.log_portfolio_snapshot(
                total_estimated_usd=snapshot["total_estimated_usd"],
                free_usd=snapshot["free_usd"],
                invested_usd=snapshot["invested_usd"],
                positions=snapshot["positions"],
            )
            last_snapshot_time = time.time()
        except Exception as exc:
            journal.log_event(
                "warning",
                reason="portfolio_snapshot_failed",
                status="warning",
                payload={"message": str(exc)},
            )

    time.sleep(check_interval)
