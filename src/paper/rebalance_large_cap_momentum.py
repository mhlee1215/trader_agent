import argparse
import time
from datetime import date, timedelta
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from pandas.errors import EmptyDataError

from src.common.alpaca_accounts import (
    get_account_config,
    kill_switch_enabled,
    make_trading_client,
    max_order_notional,
    max_total_notional,
)
from src.common.env import account_env_sources, load_account_env
from src.common.paths import DATA_DIR


DEFAULT_UNIVERSE = Path("configs/broad_universe_symbols.txt")
EXCLUDED_SYMBOLS = {"QLD", "TQQQ"}


@dataclass(frozen=True)
class Target:
    symbol: str
    weight: float
    score: float


@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: str
    notional: float
    current_value: float
    target_value: float
    qty: float | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plan or submit Alpaca paper/live rebalance for large-cap momentum.")
    parser.add_argument("--account", choices=["paper", "live"], default="paper")
    parser.add_argument("--universe", default=DEFAULT_UNIVERSE, type=Path)
    parser.add_argument("--lookback", default=63, type=int)
    parser.add_argument("--top-n", default=5, type=int)
    parser.add_argument("--rebalance-frequency", choices=["D", "M", "Q"], default="D")
    parser.add_argument("--refresh-data", action="store_true", help="Fetch latest daily bars before calculating targets.")
    parser.add_argument("--use-cache", action="store_true", help="Use cached daily bars only; do not refresh data.")
    parser.add_argument("--cash-buffer", default=0.0, type=float)
    parser.add_argument("--min-notional", default=5.0, type=float)
    parser.add_argument("--cash-sweep-only", action="store_true", help="Only use leftover cash to buy the top live target.")
    parser.add_argument("--membership-only", action="store_true", help="Trade only symbols entering or leaving the target set.")
    parser.add_argument("--rebalance-threshold", default=0.0, type=float, help="Only rebalance kept symbols if weight drift exceeds this fraction.")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional account-specific env file. Defaults to .env.paper or .env.live when present.",
    )
    parser.add_argument("--execute", action="store_true", help="Submit orders. Blocked by account-specific kill switch.")
    parser.add_argument(
        "--auto-live-rebalance",
        action="store_true",
        help="Allow scheduled live execution when LIVE_AUTO_REBALANCE=true. Use only for approved automation.",
    )
    parser.add_argument(
        "--confirm-live-submit",
        default="",
        help="Required exact value 'I_APPROVE_LIVE_ORDER' before manual live order submission.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    try:
        env = load_account_env(args.account, args.env_file)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    config = get_account_config(args.account)
    assert_account_env(env, args.account)

    try:
        import alpaca.trading.client  # noqa: F401
    except ImportError as exc:
        raise SystemExit("Install dependencies first: .venv/bin/python -m pip install -r requirements.txt") from exc

    try:
        client = make_trading_client(env, config)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    stock_symbols = load_stock_symbols(args.universe)
    if args.refresh_data and not args.use_cache:
        refresh_data(stock_symbols, args.account)
    close = load_close_matrix(stock_symbols)
    rebalance_date = latest_rebalance_date(close.index, args.rebalance_frequency)
    targets = latest_top_momentum_targets(close, rebalance_date, args.lookback, args.top_n)

    print(f"strategy=Quarterly Large-Cap Top-{args.top_n} Momentum {args.lookback}D")
    print(f"data_end={close.index.max().date().isoformat()}")
    print(f"rebalance_date={rebalance_date.date().isoformat()}")
    print("targets:")
    for target in targets:
        print(f"  {target.symbol}: weight={target.weight:.2%} momentum={target.score:.2%}")

    try:
        account = client.get_account()
        clock = client.get_clock()
        open_orders = client.get_orders()
        positions = client.get_all_positions()
    except Exception as exc:
        raise SystemExit(f"Failed to read {args.account} Alpaca account. Refusing to rebalance: {exc}") from exc
    equity = float(account.equity)
    capital_cap = live_capital_cap(env, args.account, equity)
    deployable_equity = capital_cap * (1.0 - args.cash_buffer)

    print(f"account={args.account}")
    print(f"env_sources={', '.join(account_env_sources(args.account, args.env_file)) or 'none'}")
    print(f"account_status={account.status}")
    print(f"trading_blocked={account.trading_blocked}")
    print(f"account_blocked={account.account_blocked}")
    print(f"market_is_open={clock.is_open}")
    print(f"open_orders={len(open_orders)}")
    print(f"equity={equity:.2f}")
    print(f"capital_cap={capital_cap:.2f}")
    print(f"deployable_equity={deployable_equity:.2f}")

    planned_orders = [] if args.cash_sweep_only else plan_orders(
        targets,
        positions,
        deployable_equity,
        args.min_notional,
        cash=float(account.cash),
        membership_only=args.membership_only,
        rebalance_threshold=args.rebalance_threshold,
        capital_cap=capital_cap,
        account=args.account,
        env=env,
    )
    planned_orders = add_cash_sweep_order(
        planned_orders,
        targets,
        positions,
        cash=float(account.cash),
        min_notional=args.min_notional,
        env=env,
        account=args.account,
    )
    enforce_safety_limits(planned_orders, env, config, equity)
    enforce_no_duplicate_orders(planned_orders, open_orders, args.account)
    if not planned_orders:
        print("planned_orders=none")
        return

    print("planned_orders:")
    for order in planned_orders:
        print(
            f"  {order.side.upper()} {order.symbol} ${order.notional:.2f} "
            f"current=${order.current_value:.2f} target=${order.target_value:.2f}"
        )

    if not args.execute:
        print(f"DRY RUN: no orders submitted. Pass --execute to submit {args.account} orders.")
        return

    if kill_switch_enabled(env, config):
        raise SystemExit(f"{config.kill_switch_name}=true. Refusing to submit {args.account} orders.")

    if args.account == "live" and not live_submission_allowed(env, args):
        raise SystemExit(
            "Live submission requires manual --confirm-live-submit I_APPROVE_LIVE_ORDER "
            "or scheduled --auto-live-rebalance with LIVE_AUTO_REBALANCE=true."
        )

    if args.account == "live" and (account.trading_blocked or account.account_blocked):
        raise SystemExit("Live account is blocked. Refusing to submit orders.")

    if not clock.is_open:
        raise SystemExit(f"Market is not open. Refusing to submit {args.account} orders.")

    execute_rebalance(client, targets, planned_orders, env, config, args)


def load_stock_symbols(path: Path) -> list[str]:
    symbols = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    return [symbol for symbol in symbols if symbol not in EXCLUDED_SYMBOLS]


def load_close_matrix(symbols: list[str]) -> pd.DataFrame:
    frames = {}
    for symbol in symbols:
        path = DATA_DIR / f"{symbol}_daily.csv"
        if not path.exists():
            continue
        try:
            frame = pd.read_csv(path, parse_dates=["timestamp"])
        except EmptyDataError:
            continue
        frames[symbol] = frame.sort_values("timestamp").set_index("timestamp")["close"].astype(float)

    if not frames:
        raise SystemExit("No stock data found. Fetch Alpaca bars first.")

    return pd.DataFrame(frames).dropna().sort_index()


def latest_rebalance_date(index: pd.Index, frequency: str) -> pd.Timestamp:
    plain_index = index.tz_convert(None) if getattr(index, "tz", None) is not None else index
    if frequency == "D":
        return pd.Timestamp(index[-1])
    periods = plain_index.to_period("Q" if frequency == "Q" else "M")
    first_dates = pd.Series(index, index=index).groupby(periods).first()
    return pd.Timestamp(first_dates.iloc[-1])


def refresh_data(symbols: list[str], account: str) -> None:
    from src.data.fetch_alpaca import main as fetch_main
    import sys

    old_argv = sys.argv
    start = (date.today() - timedelta(days=160)).isoformat()
    try:
        sys.argv = [
            "fetch_alpaca",
            "--account",
            account,
            "--symbols",
            *symbols,
            "--start",
            start,
        ]
        fetch_main()
    finally:
        sys.argv = old_argv


def latest_top_momentum_targets(close: pd.DataFrame, rebalance_date: pd.Timestamp, lookback: int, top_n: int) -> list[Target]:
    momentum = close.pct_change(lookback)
    if rebalance_date not in momentum.index:
        rebalance_date = momentum.index[momentum.index.get_indexer([rebalance_date], method="pad")[0]]
    scores = momentum.loc[rebalance_date].dropna().sort_values(ascending=False)
    selected = [(symbol, score) for symbol, score in scores.items() if score > 0][:top_n]
    if not selected:
        return [Target("SHY", 1.0, 0.0)]
    weight = 1.0 / len(selected)
    return [Target(symbol, weight, float(score)) for symbol, score in selected]


def assert_account_env(env: dict[str, str], account: str) -> None:
    if account == "paper":
        mode = env.get("TRADING_MODE", "paper")
        if mode not in ["paper", "dual"]:
            raise SystemExit("Paper account requires TRADING_MODE=paper or TRADING_MODE=dual.")
    else:
        mode = env.get("TRADING_MODE", "")
        if mode not in ["live", "dual"]:
            raise SystemExit("Live account requires TRADING_MODE=live or TRADING_MODE=dual.")


def live_capital_cap(env: dict[str, str], account: str, equity: float) -> float:
    if account != "live":
        return equity

    initial_seed = float(env.get("LIVE_INITIAL_SEED", "100"))
    seed_plus_profit = initial_seed + max(0.0, equity - initial_seed)
    explicit_cap = float(env.get("LIVE_CAPITAL_CAP", seed_plus_profit))
    return min(equity, seed_plus_profit, explicit_cap)


def live_submission_allowed(env: dict[str, str], args: argparse.Namespace) -> bool:
    if args.confirm_live_submit == "I_APPROVE_LIVE_ORDER":
        return True

    auto_enabled = env.get("LIVE_AUTO_REBALANCE", "false").lower() == "true"
    return args.auto_live_rebalance and auto_enabled


def plan_orders(
    targets,
    positions,
    deployable_equity: float,
    min_notional: float,
    cash: float,
    membership_only: bool = False,
    rebalance_threshold: float = 0.0,
    capital_cap: float | None = None,
    account: str = "paper",
    env: dict[str, str] | None = None,
) -> list[PlannedOrder]:
    env = env or {}
    current_values = {position.symbol: float(position.market_value) for position in positions}
    current_qty = {position.symbol: float(position.qty) for position in positions}
    target_values = {target.symbol: deployable_equity * target.weight for target in targets}
    symbols = sorted(set(current_values) | set(target_values))
    target_symbols = set(target_values)
    current_symbols = {symbol for symbol, value in current_values.items() if value >= min_notional}
    kept_symbols = target_symbols & current_symbols

    planned: list[PlannedOrder] = []
    sell_orders: list[PlannedOrder] = []
    buy_orders: list[PlannedOrder] = []
    for symbol in symbols:
        if membership_only and symbol in kept_symbols:
            continue
        current_value = current_values.get(symbol, 0.0)
        target_value = target_values.get(symbol, 0.0)
        difference = target_value - current_value
        if abs(difference) < min_notional:
            continue
        if rebalance_threshold and symbol in kept_symbols:
            denominator = capital_cap or deployable_equity
            if abs(difference) / denominator < rebalance_threshold:
                continue
        side = "buy" if difference > 0 else "sell"
        notional = abs(difference)
        qty = None
        if side == "sell":
            notional = min(notional, current_value)
            if current_value:
                qty = current_qty.get(symbol, 0.0) * (notional / current_value)
        order = PlannedOrder(
            symbol=symbol,
            side=side,
            notional=notional,
            current_value=current_value,
            target_value=target_value,
            qty=qty,
        )
        if side == "sell":
            sell_orders.append(order)
        else:
            buy_orders.append(order)

    buy_orders = cap_buy_orders_to_cash(
        buy_orders,
        cash=cash + sum(order.notional for order in sell_orders),
        reserve=float(env.get("LIVE_MIN_CASH_RESERVE", "0")) if account == "live" else 0.0,
        min_notional=min_notional,
    )
    planned = sell_orders + buy_orders
    return sorted(planned, key=lambda order: 0 if order.side == "sell" else 1)


def cap_buy_orders_to_cash(
    buy_orders: list[PlannedOrder],
    cash: float,
    reserve: float,
    min_notional: float,
) -> list[PlannedOrder]:
    available_cash = max(0.0, cash - reserve)
    if available_cash < min_notional or not buy_orders:
        return []

    total_requested = sum(order.notional for order in buy_orders)
    if total_requested <= available_cash:
        return buy_orders

    capped_orders: list[PlannedOrder] = []
    remaining_cash = available_cash
    for order in sorted(buy_orders, key=lambda item: item.notional, reverse=True):
        if remaining_cash < min_notional:
            break
        scaled_notional = min(order.notional, remaining_cash)
        if scaled_notional < min_notional:
            continue
        capped_orders.append(
            PlannedOrder(
                symbol=order.symbol,
                side=order.side,
                notional=scaled_notional,
                current_value=order.current_value,
                target_value=order.target_value,
                qty=order.qty,
            )
        )
        remaining_cash -= scaled_notional

    return capped_orders


def add_cash_sweep_order(
    planned_orders: list[PlannedOrder],
    targets: list[Target],
    positions,
    cash: float,
    min_notional: float,
    env: dict[str, str],
    account: str,
) -> list[PlannedOrder]:
    sweep_enabled = (
        env.get("LIVE_SWEEP_CASH_TO_TOP", "false").lower() == "true"
        if account == "live"
        else env.get("PAPER_SWEEP_CASH_TO_TOP", "true").lower() == "true"
    )
    if not sweep_enabled:
        return planned_orders
    if not targets:
        return planned_orders

    reserve = float(env.get("LIVE_MIN_CASH_RESERVE", "0")) if account == "live" else 0.0
    projected_cash = cash
    for order in planned_orders:
        projected_cash += order.notional if order.side == "sell" else -order.notional
    notional = projected_cash - reserve
    if notional < min_notional:
        return planned_orders

    top_symbol = targets[0].symbol
    if any(order.symbol == top_symbol and order.side == "sell" for order in planned_orders):
        return planned_orders
    current_values = {position.symbol: float(position.market_value) for position in positions}
    planned = []
    swept = False
    for order in planned_orders:
        if order.symbol == top_symbol and order.side == "buy":
            planned.append(
                PlannedOrder(
                    symbol=order.symbol,
                    side=order.side,
                    notional=order.notional + notional,
                    current_value=order.current_value,
                    target_value=order.target_value + notional,
                    qty=order.qty,
                )
            )
            swept = True
        else:
            planned.append(order)
    if swept:
        return planned

    return planned_orders + [
        PlannedOrder(
            symbol=top_symbol,
            side="buy",
            notional=notional,
            current_value=current_values.get(top_symbol, 0.0),
            target_value=current_values.get(top_symbol, 0.0) + notional,
        )
    ]


def enforce_safety_limits(planned_orders: list[PlannedOrder], env: dict[str, str], config, equity: float) -> None:
    max_single = max_order_notional(env, config)
    max_total = effective_max_total_notional(env, config, equity)
    total = sum(order.notional for order in planned_orders)

    if total > max_total:
        raise SystemExit(
            f"Planned total ${total:.2f} exceeds {config.max_total_notional_name}=${max_total:.2f}."
        )

    for order in planned_orders:
        if order.notional > max_single:
            raise SystemExit(
                f"{order.symbol} order ${order.notional:.2f} exceeds "
                f"{config.max_order_notional_name}=${max_single:.2f}."
            )


def effective_max_total_notional(env: dict[str, str], config, equity: float) -> float:
    max_total = max_total_notional(env, config)
    if config.name != "live":
        return max_total

    initial_seed = float(env.get("LIVE_INITIAL_SEED", "100"))
    profit = max(0.0, equity - initial_seed)
    return max_total + profit


def enforce_no_duplicate_orders(planned_orders: list[PlannedOrder], open_orders, account: str) -> None:
    open_symbols = {order.symbol for order in open_orders}
    duplicate_symbols = sorted({order.symbol for order in planned_orders} & open_symbols)
    if duplicate_symbols:
        raise SystemExit(
            f"{account} account already has open orders for {', '.join(duplicate_symbols)}. "
            "Refusing to create duplicate orders."
        )


def execute_rebalance(client, targets, planned_orders, env, config, args) -> None:
    sell_orders = [order for order in planned_orders if order.side == "sell"]
    if sell_orders:
        wait_for_orders(client, submit_orders(client, sell_orders))

    try:
        account = client.get_account()
        positions = client.get_all_positions()
        open_orders = client.get_orders()
    except Exception as exc:
        raise SystemExit(f"Failed to refresh {args.account} account after sells: {exc}") from exc
    if open_orders:
        raise SystemExit("Orders remain open after sells. Refusing to submit buys.")

    target_symbols = {target.symbol for target in targets}
    unsold_symbols = sorted(
        position.symbol
        for position in positions
        if position.symbol not in target_symbols and float(position.market_value) >= args.min_notional
    )
    if unsold_symbols:
        raise SystemExit(f"Sell phase incomplete for {', '.join(unsold_symbols)}. Refusing to submit buys.")

    equity = float(account.equity)
    capital_cap = live_capital_cap(env, args.account, equity)
    buy_orders = plan_orders(
        targets,
        positions,
        capital_cap * (1.0 - args.cash_buffer),
        args.min_notional,
        cash=float(account.cash),
        membership_only=args.membership_only,
        rebalance_threshold=args.rebalance_threshold,
        capital_cap=capital_cap,
        account=args.account,
        env=env,
    )
    buy_orders = [order for order in buy_orders if order.side == "buy"]
    buy_orders = add_cash_sweep_order(
        buy_orders,
        targets,
        positions,
        cash=float(account.cash),
        min_notional=args.min_notional,
        env=env,
        account=args.account,
    )
    enforce_safety_limits(buy_orders, env, config, equity)
    enforce_no_duplicate_orders(buy_orders, open_orders, args.account)
    if buy_orders:
        wait_for_orders(client, submit_orders(client, buy_orders))

    verify_rebalance(client, targets, env, args.account, args.min_notional)


def wait_for_orders(client, order_ids: set[str], timeout_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    pending = set(order_ids)
    while pending and time.monotonic() < deadline:
        for order_id in list(pending):
            order = client.get_order_by_id(order_id)
            status = getattr(order.status, "value", str(order.status)).lower()
            if status == "filled":
                pending.remove(order_id)
            elif status in {"canceled", "expired", "rejected", "suspended"}:
                raise SystemExit(f"Order {order_id} ended with status={status}. Refusing to continue.")
        if not pending:
            return
        time.sleep(1)
    raise SystemExit("Submitted orders did not finish within 30 seconds. Refusing to continue.")


def verify_rebalance(client, targets, env: dict[str, str], account_name: str, min_notional: float) -> None:
    account = client.get_account()
    open_orders = client.get_orders()
    positions = client.get_all_positions()
    if open_orders:
        raise SystemExit("Rebalance incomplete: orders are still open.")

    target_symbols = {target.symbol for target in targets}
    held_symbols = {position.symbol for position in positions if float(position.market_value) >= min_notional}
    missing = sorted(target_symbols - held_symbols)
    extra = sorted(held_symbols - target_symbols)
    if missing or extra:
        raise SystemExit(f"Rebalance incomplete: missing={missing or 'none'} extra={extra or 'none'}.")

    if account_name == "live":
        equity = float(account.equity)
        capital_cap = live_capital_cap(env, account_name, equity)
        reserve = float(env.get("LIVE_MIN_CASH_RESERVE", "0"))
        expected_unmanaged_cash = max(0.0, equity - capital_cap)
        if float(account.cash) > expected_unmanaged_cash + reserve + 0.10:
            raise SystemExit(f"Rebalance incomplete: ${float(account.cash):.2f} cash remains.")

    print(
        f"rebalance_verified=true cash={float(account.cash):.2f} "
        f"positions={len(held_symbols)} open_orders=0"
    )


def submit_orders(client, planned_orders: list[PlannedOrder]) -> set[str]:
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import MarketOrderRequest

    order_ids = set()
    for order in planned_orders:
        kwargs = {"qty": round(order.qty, 9)} if order.side == "sell" and order.qty is not None else {"notional": round(order.notional, 2)}
        request = MarketOrderRequest(
            symbol=order.symbol,
            side=OrderSide.BUY if order.side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            **kwargs,
        )
        result = client.submit_order(request)
        order_ids.add(str(result.id))
        print(f"submitted {order.side} {order.symbol} ${order.notional:.2f}: {result.id}")
    return order_ids


if __name__ == "__main__":
    main()
