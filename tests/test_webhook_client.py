import unittest
from unittest.mock import MagicMock, patch

from src.config import load_config
from src.sheets.webhook_client import AppsScriptWebhookClient


class TestAppsScriptWebhookClient(unittest.TestCase):
    def test_requires_url_and_secret(self) -> None:
        with self.assertRaises(ValueError):
            AppsScriptWebhookClient(webhook_url="", secret="abc")
        with self.assertRaises(ValueError):
            AppsScriptWebhookClient(webhook_url="https://script.google.com/exec", secret="")

    @patch("src.sheets.webhook_client.requests.post")
    def test_read_journal_and_update_tabs_payload(self, mock_post: MagicMock) -> None:
        resp_read = MagicMock()
        resp_read.headers = {"Content-Type": "application/json"}
        resp_read.text = '{"ok": true}'
        resp_read.json.return_value = {"ok": True, "values": [["2026-12-05 08:55", "SOL"]]}

        resp_write = MagicMock()
        resp_write.headers = {"Content-Type": "application/json"}
        resp_write.text = '{"ok": true}'
        resp_write.json.return_value = {"ok": True, "updated_tabs": ["Tom tat Gemini"]}

        mock_post.side_effect = [resp_read, resp_write]
        client = AppsScriptWebhookClient(
            webhook_url="https://script.google.com/macros/s/test/exec",
            secret="super-secret",
        )
        rows = client.read_journal_rows("Nhat ky Lenh")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "SOL")

        cfg = load_config()
        client.update_tabs(cfg, {"Tom tat Gemini": [["header"], [1, 2]]}, init_format=True)
        sent_body = mock_post.call_args_list[1].kwargs["json"]
        self.assertEqual(sent_body["secret"], "super-secret")
        self.assertEqual(sent_body["action"], "update_tabs")
        self.assertTrue(sent_body["init_format"])
        self.assertEqual(sent_body["tab_keys"]["Tom tat Gemini"], "summary")

    @patch("src.sheets.webhook_client.requests.post")
    def test_raises_clear_error_on_html_login_redirect(self, mock_post: MagicMock) -> None:
        resp = MagicMock()
        resp.headers = {"Content-Type": "text/html; charset=utf-8"}
        resp.text = "<!DOCTYPE html><html>Sign in</html>"
        mock_post.return_value = resp

        client = AppsScriptWebhookClient(
            webhook_url="https://script.google.com/macros/s/test/exec",
            secret="super-secret",
        )
        with self.assertRaises(RuntimeError) as ctx:
            client._post({"action": "update_tabs"})
        self.assertIn("Anyone", str(ctx.exception))

    @patch("src.sheets.webhook_client.time.sleep")
    @patch("src.sheets.webhook_client.requests.post")
    def test_retries_on_apps_script_lock_timeout(self, mock_post: MagicMock, _mock_sleep: MagicMock) -> None:
        resp_lock = MagicMock()
        resp_lock.headers = {"Content-Type": "application/json"}
        resp_lock.text = '{"ok": false}'
        resp_lock.json.return_value = {"ok": False, "error": "Exception: Lock timeout: another process was holding the lock."}

        resp_ok = MagicMock()
        resp_ok.headers = {"Content-Type": "application/json"}
        resp_ok.text = '{"ok": true}'
        resp_ok.json.return_value = {"ok": True, "updated_tabs": ["Tom tat Gemini"]}

        mock_post.side_effect = [resp_lock, resp_ok]
        client = AppsScriptWebhookClient(
            webhook_url="https://script.google.com/macros/s/test/exec",
            secret="super-secret",
            retry_delay_sec=0.01,
        )
        res = client._post({"action": "update_tabs"})
        self.assertTrue(res["ok"])
        self.assertEqual(mock_post.call_count, 2)

    @patch("src.sheets.webhook_client.requests.post")
    def test_sync_and_load_bot_state_payloads(self, mock_post: MagicMock) -> None:
        resp_sync = MagicMock()
        resp_sync.headers = {"Content-Type": "application/json"}
        resp_sync.text = '{"ok": true}'
        resp_sync.json.return_value = {"ok": True, "synced_orders": 1, "updated_tabs": ["Bot So Lenh", "Bot Hieu Suat 5 PP"]}

        resp_load = MagicMock()
        resp_load.headers = {"Content-Type": "application/json"}
        resp_load.text = '{"ok": true}'
        resp_load.json.return_value = {
            "ok": True,
            "orders": [{"id": 1, "symbol": "BTC", "entry": 50000.0, "sl": 48000.0, "strategy": "SFP"}],
            "settings": {"auto_five_strategies": "1"},
            "execution_events": [],
        }

        mock_post.side_effect = [resp_sync, resp_load]
        client = AppsScriptWebhookClient(
            webhook_url="https://script.google.com/macros/s/test/exec",
            secret="super-secret",
        )
        res_sync = client.sync_bot_state(
            orders=[{"id": 1, "symbol": "BTC", "entry": 50000.0, "sl": 48000.0, "strategy": "SFP"}],
            performance={"closed_orders": 0, "by_strategy": []},
            settings={"auto_five_strategies": True},
            execution_events=[],
            updated_at_local="2026-12-10 09:20:00",
        )
        self.assertTrue(res_sync["ok"])
        sent_sync = mock_post.call_args_list[0].kwargs["json"]
        self.assertEqual(sent_sync["action"], "sync_bot_state")
        self.assertEqual(sent_sync["orders"][0]["strategy"], "SFP")

        res_load = client.load_bot_state()
        self.assertTrue(res_load["ok"])
        self.assertEqual(res_load["orders"][0]["symbol"], "BTC")
        sent_load = mock_post.call_args_list[1].kwargs["json"]
        self.assertEqual(sent_load["action"], "load_bot_state")


if __name__ == "__main__":
    unittest.main()
