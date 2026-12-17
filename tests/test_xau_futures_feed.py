import unittest
from unittest.mock import MagicMock, patch

from src.collectors import crypto
from src.config import load_config
from src.web.state import fetch_fast_live_prices


def _fut_klines():
    # open_ms, o, h, l, c, vol, close_ms
    return [[1700000000000 + i * 900000, "3680", "3685", "3678", "3682.5", "10", 1700000000000 + i * 900000 + 899999] for i in range(3)]


class TestXauFuturesFeed(unittest.TestCase):
    def setUp(self):
        cfg = load_config()
        self.cfg = cfg
        self.xau = next(a for a in cfg.assets if a.symbol == "XAU")

    def test_klines_use_futures_endpoint_primary(self):
        urls = []

        def fake_get_json(session, url, params=None, **kw):
            urls.append((url, params))
            return _fut_klines()

        with patch.object(crypto, "get_json", fake_get_json):
            s = crypto.fetch_crypto_timeframe(MagicMock(), self.xau, "15M")
        self.assertEqual(urls[0][0], "https://fapi.binance.com/fapi/v1/klines")
        self.assertEqual(urls[0][1]["symbol"], "XAUUSDT")
        self.assertEqual(s.source, "Binance Futures")
        self.assertAlmostEqual(s.latest_quote_price, 3682.5)

    def test_klines_fallback_is_labelled_and_never_spot(self):
        urls = []

        def fake_get_json(session, url, params=None, **kw):
            urls.append(url)
            if "binance" in url:
                raise RuntimeError("blocked")
            return {
                "code": "0",
                "data": [["1700000000000", "3600", "3610", "3590", "3605", "1", "0", "0", "1"]],
            }

        with patch.object(crypto, "get_json", fake_get_json):
            s = crypto.fetch_crypto_timeframe(MagicMock(), self.xau, "1H")
        self.assertIn("FALLBACK", s.source)
        self.assertIn("not Binance XAUUSDT", s.source)
        self.assertFalse(any("://api.binance.com" in u or "binance.vision" in u or "api/v3" in u for u in urls))

    def test_fast_price_uses_futures_ticker(self):
        calls = []

        def fake_get(url, params=None, timeout=None):
            calls.append((url, params))
            r = MagicMock()
            r.status_code = 200
            if "fapi" in url:
                r.json.return_value = {"symbol": "XAUUSDT", "price": "3684.44"}
            else:
                r.json.return_value = []
            return r

        sess = MagicMock()
        sess.get.side_effect = fake_get
        prices = fetch_fast_live_prices(sess, self.cfg)
        self.assertEqual(prices["XAU"], 3684.44)
        self.assertTrue(any(u == "https://fapi.binance.com/fapi/v1/ticker/price" and p == {"symbol": "XAUUSDT"} for u, p in calls))
        self.assertFalse(any("XAUT" in str(p) for _, p in calls))


if __name__ == "__main__":
    unittest.main()
