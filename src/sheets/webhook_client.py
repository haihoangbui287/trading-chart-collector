"""Google Apps Script Web App webhook client (alternative to Service Account JSON)."""

from __future__ import annotations

import logging
import os
from typing import Any

import requests

from src.config import AppConfig

logger = logging.getLogger(__name__)


class AppsScriptWebhookClient:
    """Reads journal orders and writes chart tabs via a deployed Google Apps Script Web App."""

    def __init__(
        self,
        webhook_url: str | None = None,
        secret: str | None = None,
        timeout: float = 45.0,
    ) -> None:
        self.webhook_url = (webhook_url or os.getenv("APPS_SCRIPT_WEBHOOK_URL", "")).strip()
        self.secret = (secret or os.getenv("APPS_SCRIPT_SECRET", "")).strip()
        self.timeout = timeout
        if not self.webhook_url:
            raise ValueError("Missing APPS_SCRIPT_WEBHOOK_URL")
        if not self.secret:
            raise ValueError("Missing APPS_SCRIPT_SECRET")

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        payload = {"secret": self.secret, **body}
        resp = requests.post(self.webhook_url, json=payload, timeout=self.timeout, allow_redirects=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        if "html" in content_type.lower() and not resp.text.lstrip().startswith("{"):
            raise RuntimeError(
                "Apps Script returned HTML instead of JSON. Check Web App deployment setting "
                "'Who has access' is set to 'Anyone'."
            )
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Apps Script webhook error: {data.get('error', data)}")
        return data

    def read_journal_rows(self, journal_sheet_name: str) -> list[list[Any]]:
        """Read open/pending order rows from 'Nhat ky Lenh' via Apps Script."""
        try:
            data = self._post({"action": "read_journal", "journal_sheet_name": journal_sheet_name})
            return list(data.get("values") or [])
        except Exception as exc:
            logger.warning("Could not read journal tab via webhook '%s': %s", journal_sheet_name, exc)
            return []

    def update_tabs(
        self,
        config: AppConfig,
        tab_payloads: dict[str, list[list[Any]]],
        init_format: bool = False,
        matrix_price_updates: list[dict[str, Any]] | None = None,
    ) -> None:
        """Push all 4 chart tabs to Google Sheets via Apps Script Web App."""
        tab_keys = {title: key for key, title in config.tabs.items()}
        self._post(
            {
                "action": "update_tabs",
                "init_format": init_format,
                "tabs": tab_payloads,
                "tab_keys": tab_keys,
                "matrix_price_updates": matrix_price_updates or [],
            }
        )
