/**
 * Google Apps Script Web App receiver for 24/7 Market Chart Collector.
 * Paste this file into: Google Sheet -> Extensions -> Apps Script -> Code.gs
 * Then set Script Property WEBHOOK_SECRET (or replace the fallback string below)
 * and Deploy -> New deployment -> Web app (Execute as: Me, Who has access: Anyone).
 */

const TAB_COLORS = {
  summary: "#1A73E8",
  indicators: "#219687",
  candles: "#F5A623",
  macro: "#7A40C7",
};

const HEADER_ROW_MAP = {
  summary: 5,
  indicators: 1,
  candles: 1,
  macro: 4,
};

const PLACEHOLDER_PREFIX = "REPLACE_WITH_";

function getWebhookSecret_() {
  const prop = PropertiesService.getScriptProperties().getProperty("WEBHOOK_SECRET");
  if (prop && prop.trim() !== "") {
    return prop.trim();
  }
  return "REPLACE_WITH_YOUR_APPS_SCRIPT_SECRET";
}

function jsonOut_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return jsonOut_({ ok: true, service: "trading-chart-collector-webhook" });
}

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonOut_({ ok: false, error: "Empty request body" });
    }
    const payload = JSON.parse(e.postData.contents);
    const expectedSecret = getWebhookSecret_();
    if (!expectedSecret || expectedSecret.indexOf(PLACEHOLDER_PREFIX) === 0) {
      return jsonOut_({ ok: false, error: "WEBHOOK_SECRET is not configured in Apps Script" });
    }
    if (payload.secret !== expectedSecret) {
      return jsonOut_({ ok: false, error: "Unauthorized: invalid secret" });
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    if (payload.action === "read_journal") {
      return handleReadJournal_(ss, payload.journal_sheet_name || "Nhat ky Lenh");
    }
    if (payload.action === "update_tabs") {
      return handleUpdateTabs_(ss, payload);
    }
    return jsonOut_({ ok: false, error: "Unknown action: " + payload.action });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.stack ? err.stack : err) });
  }
}

function handleReadJournal_(ss, sheetName) {
  const sheet = ss.getSheetByName(sheetName);
  if (!sheet) {
    return jsonOut_({ ok: true, values: [] });
  }
  const tz = ss.getSpreadsheetTimeZone() || "Asia/Bangkok";
  const raw = sheet.getRange("A6:R100").getValues();
  let lastNonEmpty = -1;
  for (let i = raw.length - 1; i >= 0; i--) {
    if (raw[i].some((cell) => cell !== "" && cell !== null)) {
      lastNonEmpty = i;
      break;
    }
  }
  const rows = [];
  for (let i = 0; i <= lastNonEmpty; i++) {
    rows.push(
      raw[i].map((cell) => {
        if (cell instanceof Date) {
          return Utilities.formatDate(cell, tz, "yyyy-MM-dd HH:mm");
        }
        return cell;
      })
    );
  }
  return jsonOut_({ ok: true, values: rows });
}

function handleUpdateTabs_(ss, payload) {
  const tabs = payload.tabs || {};
  const tabKeys = payload.tab_keys || {};
  const initFormat = Boolean(payload.init_format);
  const updated = [];

  for (const tabName of Object.keys(tabs)) {
    const rows = tabs[tabName] || [];
    let sheet = ss.getSheetByName(tabName);
    let createdNow = false;
    if (!sheet) {
      sheet = ss.insertSheet(tabName);
      createdNow = true;
    }

    const key = tabKeys[tabName] || "";
    if ((createdNow || initFormat) && key) {
      if (TAB_COLORS[key]) {
        sheet.setTabColor(TAB_COLORS[key]);
      }
      const headerRow = HEADER_ROW_MAP[key] || 1;
      const colCount = rows.length > 0 ? Math.max(...rows.map((r) => r.length)) : 20;
      if (colCount > 0) {
        sheet.setFrozenRows(headerRow);
        const headerRange = sheet.getRange(headerRow, 1, 1, colCount);
        headerRange
          .setBackground("#1C293D")
          .setFontColor("#FFFFFF")
          .setFontWeight("bold")
          .setHorizontalAlignment("center")
          .setVerticalAlignment("middle")
          .setWrap(true);
      }
    }

    sheet.clearContents();
    if (rows.length > 0) {
      const maxCols = Math.max(...rows.map((r) => r.length));
      const normalized = rows.map((r) => {
        if (r.length === maxCols) return r;
        const copy = r.slice();
        while (copy.length < maxCols) copy.push("");
        return copy;
      });
      sheet.getRange(1, 1, normalized.length, maxCols).setValues(normalized);
    }
    updated.push(tabName);
  }

  const priceUpdates = payload.matrix_price_updates || [];
  for (let i = 0; i < priceUpdates.length; i++) {
    const upd = priceUpdates[i];
    const targetSheet = ss.getSheetByName(upd.sheet);
    if (targetSheet && upd.cell && upd.value !== undefined) {
      targetSheet.getRange(upd.cell).setValue(upd.value);
    }
  }

  SpreadsheetApp.flush();
  return jsonOut_({ ok: true, updated_tabs: updated });
}
