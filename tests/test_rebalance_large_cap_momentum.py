import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.common.alpaca_accounts import get_account_config
from src.paper.rebalance_large_cap_momentum import (
    Target,
    add_cash_sweep_order,
    execute_rebalance,
    plan_orders,
    wait_for_orders,
)


class RebalanceTests(unittest.TestCase):
    def test_sell_proceeds_are_reused_and_cash_is_swept(self):
        positions = [
            SimpleNamespace(symbol="OLD", market_value="156", qty="1"),
            SimpleNamespace(symbol="KEEP1", market_value="157", qty="1"),
            SimpleNamespace(symbol="KEEP2", market_value="157", qty="1"),
            SimpleNamespace(symbol="KEEP3", market_value="157", qty="1"),
        ]
        targets = [
            Target("NEW1", 0.2, 0.5),
            Target("NEW2", 0.2, 0.4),
            Target("KEEP1", 0.2, 0.3),
            Target("KEEP2", 0.2, 0.2),
            Target("KEEP3", 0.2, 0.1),
        ]
        env = {"LIVE_SWEEP_CASH_TO_TOP": "true", "LIVE_MIN_CASH_RESERVE": "0"}

        orders = plan_orders(
            targets,
            positions,
            deployable_equity=800,
            min_notional=5,
            cash=172,
            rebalance_threshold=0.05,
            capital_cap=800,
            account="live",
            env=env,
        )
        orders = add_cash_sweep_order(orders, targets, positions, 172, 5, env, "live")

        self.assertEqual({order.symbol for order in orders if order.side == "buy"}, {"NEW1", "NEW2"})
        self.assertAlmostEqual(
            172 + sum(order.notional for order in orders if order.side == "sell")
            - sum(order.notional for order in orders if order.side == "buy"),
            0,
        )

    def test_wait_requires_filled_status(self):
        client = SimpleNamespace(
            get_order_by_id=lambda _order_id: SimpleNamespace(status=SimpleNamespace(value="filled"))
        )
        wait_for_orders(client, {"order-1"}, timeout_seconds=0.1)

    def test_execute_sells_before_replanning_buys(self):
        client = SimpleNamespace()
        client.cash = 172.0
        client.values = {"OLD": 156.0, "KEEP1": 157.0, "KEEP2": 157.0, "KEEP3": 158.0}
        client.get_account = lambda: SimpleNamespace(equity=str(client.cash + sum(client.values.values())), cash=str(client.cash))
        client.get_all_positions = lambda: [
            SimpleNamespace(symbol=symbol, market_value=str(value), qty="1")
            for symbol, value in client.values.items()
        ]
        client.get_orders = lambda: []
        client.get_order_by_id = lambda _order_id: SimpleNamespace(status=SimpleNamespace(value="filled"))
        targets = [
            Target("NEW1", 0.2, 0.5),
            Target("NEW2", 0.2, 0.4),
            Target("KEEP1", 0.2, 0.3),
            Target("KEEP2", 0.2, 0.2),
            Target("KEEP3", 0.2, 0.1),
        ]
        env = {
            "LIVE_SWEEP_CASH_TO_TOP": "true",
            "LIVE_MIN_CASH_RESERVE": "0",
            "LIVE_CAPITAL_CAP": "800",
            "LIVE_INITIAL_SEED": "800",
            "LIVE_MAX_ORDER_NOTIONAL": "800",
            "LIVE_MAX_TOTAL_NOTIONAL": "1600",
        }
        args = SimpleNamespace(
            account="live",
            cash_buffer=0.0,
            min_notional=5.0,
            membership_only=False,
            rebalance_threshold=0.05,
        )
        planned = plan_orders(
            targets,
            client.get_all_positions(),
            800,
            5,
            client.cash,
            rebalance_threshold=0.05,
            capital_cap=800,
            account="live",
            env=env,
        )
        phases = []

        def fill(_client, orders):
            phases.append([order.side for order in orders])
            for order in orders:
                if order.side == "sell":
                    client.cash += order.notional
                    client.values.pop(order.symbol, None)
                else:
                    client.cash -= order.notional
                    client.values[order.symbol] = client.values.get(order.symbol, 0.0) + order.notional
            return {f"order-{len(phases)}"}

        with patch("src.paper.rebalance_large_cap_momentum.submit_orders", side_effect=fill):
            execute_rebalance(client, targets, planned, env, get_account_config("live"), args)

        self.assertEqual(phases[0], ["sell"])
        self.assertTrue(all(side == "buy" for side in phases[1]))
        self.assertAlmostEqual(client.cash, 0.0)


if __name__ == "__main__":
    unittest.main()
