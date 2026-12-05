import unittest

from src.sheets.formatter import evaluate_active_orders


class TestSheetsFormatter(unittest.TestCase):
    def test_evaluate_active_orders_handles_open_and_pending(self) -> None:
        journal_rows = [
            [
                46361.29,
                "BTC",
                "4H",
                -9.0,
                "Short / Limit Retest",
                46800.0,
                49100.0,
                40800.0,
                2035.0,
                "",
                "",
                "",
                "Chờ khớp",
                43800.0,
            ],
            [
                46361.37,
                "SOL",
                "4H",
                -9.5,
                "Short / Stop-Limit",
                "$55,40",
                "$58,20",
                "$48,00",
                "$1.980,00",
                "",
                "",
                "",
                "Đang mở",
                "$51,80",
            ],
            [
                46350.0,
                "BTC",
                "4H",
                -5.0,
                "Short",
                61380.0,
                62500.0,
                58800.0,
                5000.0,
                "",
                58800.0,
                210.0,
                "Chốt lời",
            ],
        ]
        live_prices = {"BTC": 44880.0, "SOL": 57.5}
        orders = evaluate_active_orders(journal_rows, live_prices)
        self.assertEqual(len(orders), 2)

        btc_pending = orders[0]
        self.assertEqual(btc_pending.symbol, "BTC")
        self.assertEqual(btc_pending.status, "Chờ khớp")
        self.assertIn("Cách Entry", btc_pending.alert)

        sol_open = orders[1]
        self.assertEqual(sol_open.symbol, "SOL")
        self.assertEqual(sol_open.status, "Đang mở")
        self.assertLess(sol_open.unrealized_pnl_usd, 0.0)
        self.assertIn("Chỉ cách SL", sol_open.alert)


if __name__ == "__main__":
    unittest.main()
