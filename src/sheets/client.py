"""Google Sheets API v4 client for reading journal orders and updating chart tabs."""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any

from google.oauth2 import service_account
from googleapiclient.discovery import build

from src.config import AppConfig

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

TAB_COLORS = {
    "summary": {"red": 0.10, "green": 0.45, "blue": 0.85},
    "short_tf": {"red": 0.00, "green": 0.55, "blue": 0.75},
    "indicators": {"red": 0.13, "green": 0.59, "blue": 0.53},
    "candles": {"red": 0.96, "green": 0.65, "blue": 0.14},
    "macro": {"red": 0.48, "green": 0.25, "blue": 0.78},
}


def _col_letter(col_num: int) -> str:
    """Convert 1-based column index to Excel/Sheets column letters (e.g. 56 -> BD)."""
    out = ""
    n = col_num
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out or "A"


def load_service_account_credentials() -> service_account.Credentials:
    """Load Google Service Account credentials from env JSON, base64 JSON, or file path."""
    raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        if not raw_json.startswith("{"):
            raw_json = base64.b64decode(raw_json).decode("utf-8")
        info = json.loads(raw_json)
        return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)

    file_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json").strip()
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(
            "Missing Google Service Account credentials. Set GOOGLE_SERVICE_ACCOUNT_JSON "
            "or place service_account.json at project root."
        )
    return service_account.Credentials.from_service_account_file(str(path), scopes=SCOPES)


def _format_tab_request(sheet_id: int, header_row_idx: int, col_count: int) -> list[dict[str, Any]]:
    """Build Sheets API formatting requests for a newly initialized tab."""
    return [
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"frozenRowCount": header_row_idx + 1},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": header_row_idx,
                    "endRowIndex": header_row_idx + 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": col_count,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.11, "green": 0.16, "blue": 0.24},
                        "textFormat": {
                            "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                            "bold": True,
                            "fontSize": 10,
                        },
                        "horizontalAlignment": "CENTER",
                        "verticalAlignment": "MIDDLE",
                        "wrapStrategy": "WRAP",
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,verticalAlignment,wrapStrategy)",
            }
        },
    ]


class GoogleSheetsClient:
    """Wrapper around Google Sheets v4 API."""

    def __init__(self, spreadsheet_id: str, credentials: service_account.Credentials | None = None) -> None:
        self.spreadsheet_id = spreadsheet_id
        creds = credentials or load_service_account_credentials()
        self.service = build("sheets", "v4", credentials=creds, cache_discovery=False)

    def get_existing_sheets(self) -> dict[str, dict[str, int]]:
        meta = (
            self.service.spreadsheets()
            .get(
                spreadsheetId=self.spreadsheet_id,
                fields="sheets.properties(sheetId,title,gridProperties(columnCount,rowCount))",
            )
            .execute()
        )
        out: dict[str, dict[str, int]] = {}
        for s in meta.get("sheets", []):
            p = s["properties"]
            gp = p.get("gridProperties") or {}
            out[p["title"]] = {
                "sheetId": int(p["sheetId"]),
                "columnCount": int(gp.get("columnCount", 26)),
                "rowCount": int(gp.get("rowCount", 1000)),
            }
        return out

    def ensure_tabs(self, config: AppConfig, force_format: bool = False) -> dict[str, int]:
        """Create missing output tabs, ensure sufficient grid size, and style headers."""
        existing_meta = self.get_existing_sheets()
        existing = {title: info["sheetId"] for title, info in existing_meta.items()}
        requests_add: list[dict[str, Any]] = []
        created_keys: list[str] = []

        for key, title in config.tabs.items():
            if title not in existing:
                created_keys.append(key)
                requests_add.append(
                    {
                        "addSheet": {
                            "properties": {
                                "title": title,
                                "tabColor": TAB_COLORS.get(key, {"red": 0.2, "green": 0.4, "blue": 0.7}),
                                "gridProperties": {"rowCount": 1200, "columnCount": 60},
                            }
                        }
                    }
                )
            elif existing_meta[title]["columnCount"] < 60 and key in {"indicators", "short_tf"}:
                needed_cols = 60 if key == "indicators" else 36
                if existing_meta[title]["columnCount"] < needed_cols:
                    requests_add.append(
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": existing[title],
                                    "gridProperties": {
                                        "columnCount": needed_cols,
                                        "rowCount": max(300, existing_meta[title]["rowCount"]),
                                    },
                                },
                                "fields": "gridProperties(columnCount,rowCount)",
                            }
                        }
                    )

        if requests_add:
            resp = (
                self.service.spreadsheets()
                .batchUpdate(spreadsheetId=self.spreadsheet_id, body={"requests": requests_add})
                .execute()
            )
            for reply in resp.get("replies", []):
                props = (reply.get("addSheet") or {}).get("properties") or {}
                if props.get("title") and props.get("sheetId") is not None:
                    existing[props["title"]] = int(props["sheetId"])

        target_keys = list(config.tabs.keys()) if force_format else created_keys
        if target_keys:
            fmt_requests: list[dict[str, Any]] = []
            header_rows = {"summary": 4, "short_tf": 4, "indicators": 0, "candles": 0, "macro": 3}
            col_counts = {"summary": 26, "short_tf": 33, "indicators": 56, "candles": 17, "macro": 12}
            for key in target_keys:
                sid = existing.get(config.tabs[key])
                if sid is not None:
                    fmt_requests.extend(_format_tab_request(sid, header_rows[key], col_counts[key]))
            if fmt_requests:
                self.service.spreadsheets().batchUpdate(
                    spreadsheetId=self.spreadsheet_id, body={"requests": fmt_requests}
                ).execute()
        return existing

    def read_journal_rows(self, journal_sheet_name: str) -> list[list[Any]]:
        """Read open/pending order rows from 'Nhat ky Lenh' without altering anything."""
        try:
            res = (
                self.service.spreadsheets()
                .values()
                .get(
                    spreadsheetId=self.spreadsheet_id,
                    range=f"'{journal_sheet_name}'!A6:R100",
                    valueRenderOption="UNFORMATTED_VALUE",
                )
                .execute()
            )
            return res.get("values", [])
        except Exception as exc:
            logger.warning("Could not read journal tab '%s': %s", journal_sheet_name, exc)
            return []

    def update_tabs(
        self,
        tab_payloads: dict[str, list[list[Any]]],
        matrix_price_updates: list[tuple[str, float]] | None = None,
    ) -> None:
        """Clear and rewrite the 4 dedicated chart-data tabs cleanly using RAW typing."""
        clear_ranges = [f"'{tab_name}'!A1:Z1000" for tab_name in tab_payloads]
        # Note: clear exact written bounds for wider tabs like 'Du lieu Do thi'
        clear_ranges = []
        for tab_name, rows in tab_payloads.items():
            max_cols = max((len(r) for r in rows), default=26)
            end_col = _col_letter(max(max_cols, 20))
            end_row = max(len(rows) + 50, 200)
            clear_ranges.append(f"'{tab_name}'!A1:{end_col}{end_row}")
        self.service.spreadsheets().values().batchClear(
            spreadsheetId=self.spreadsheet_id,
            body={"ranges": clear_ranges},
        ).execute()

        data = [
            {
                "range": f"'{tab_name}'!A1",
                "majorDimension": "ROWS",
                "values": rows,
            }
            for tab_name, rows in tab_payloads.items()
        ]
        if matrix_price_updates:
            for cell_range, price in matrix_price_updates:
                data.append(
                    {
                        "range": cell_range,
                        "majorDimension": "ROWS",
                        "values": [[price]],
                    }
                )

        self.service.spreadsheets().values().batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={"valueInputOption": "RAW", "data": data},
        ).execute()
