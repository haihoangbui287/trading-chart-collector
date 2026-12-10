"""Google Apps Script Web App webhook client (alternative to Service Account JSON)."""

from __future__ import annotations

import logging
import os
import time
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
        max_attempts: int = 3,
        retry_delay_sec: float = 5.0,
    ) -> None:
        self.webhook_url = (webhook_url or os.getenv("APPS_SCRIPT_WEBHOOK_URL", "")).strip()
        self.secret = (secret or os.getenv("APPS_SCRIPT_SECRET", "")).strip()
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.retry_delay_sec = retry_delay_sec
        if not self.webhook_url:
            raise ValueError("Missing APPS_SCRIPT_WEBHOOK_URL")
        if not self.secret:
            raise ValueError("Missing APPS_SCRIPT_SECRET")

    @classmethod
    def is_configured(cls) -> bool:
        return bool(
            os.getenv("APPS_SCRIPT_WEBHOOK_URL", "").strip()
            and os.getenv("APPS_SCRIPT_SECRET", "").strip()
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        payload = {"secret": self.secret, **body}
        last_err: Exception | None = None

        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = requests.post(self.webhook_url, json=payload, timeout=self.timeout, allow_redirects=True)
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "")
                if "html" in content_type.lower() and not resp.text.lstrip().startswith("{"):
                    raise RuntimeError(
                        "Apps Script returned HTML instead of JSON. Check Web App deployment setting "
                        "'Who has access' is set to 'Anyone'."
                    )
                data = resp.json()
                if data.get("ok"):
                    return data

                err_msg = str(data.get("error", data))
                if "Lock timeout" in err_msg and attempt < self.max_attempts:
                    wait = self.retry_delay_sec * attempt
                    logger.warning("Apps Script lock busy (attempt %d/%d); retrying in %.0fs", attempt, self.max_attempts, wait)
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"Apps Script webhook error: {err_msg}")
            except requests.RequestException as exc:
                last_err = exc
                if attempt < self.max_attempts:
                    wait = self.retry_delay_sec * attempt
                    logger.warning("Apps Script HTTP error (%s); retrying in %.0fs", exc, wait)
                    time.sleep(wait)
                    continue
                raise

        raise RuntimeError(f"Apps Script webhook failed after {self.max_attempts} attempts: {last_err}")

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

    def sync_bot_state(
        self,
        orders: list[dict[str, Any]],
        performance: dict[str, Any],
        settings: dict[str, Any],
        execution_events: list[dict[str, Any]],
        updated_at_local: str,
        force_empty: bool = False,
    ) -> dict[str, Any]:
        """Push Bot order journal, 5-strategy leaderboard, settings, and events to Google Sheets."""
        return self._post(
            {
                "action": "sync_bot_state",
                "orders": orders,
                "performance": performance,
                "settings": settings,
                "execution_events": execution_events,
                "updated_at_local": updated_at_local,
                "force_empty": force_empty,
            }
        )

    def load_bot_state(self) -> dict[str, Any]:
        """Load persisted Bot orders, settings, and recent events from Google Sheets."""
        return self._post({"action": "load_bot_state"})
