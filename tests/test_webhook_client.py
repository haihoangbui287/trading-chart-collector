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


if __name__ == "__main__":
    unittest.main()
