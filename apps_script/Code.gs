/**
 * Google Apps Script Web App receiver + 1-minute Live Price Ticker
 * for 24/7 Market Chart Collector.
 *
 * 1) Paste into Google Sheet -> Extensions -> Apps Script -> Code.gs
 * 2) Deploy -> New deployment -> Web app (Execute as: Me, Who has access: Anyone)
 * 3) (Optional for 1-minute live price ticking inside Sheet):
 *    Select `setupLivePriceTrigger` in the function dropdown and click Run once.
 */

const TAB_COLORS = {
  summary: "#1A73E8",
  short_tf: "#008CBF",
  indicators: "#219687",
  candles: "#F5A623",
  macro: "#7A40C7",
  bot_orders: "#0F9D58",
  bot_stats: "#F4B400",
};

const BOT_ORDERS_TAB = "Bot So Lenh";
const BOT_STATS_TAB = "Bot Hieu Suat 5 PP";

const HEADER_ROW_MAP = {
  summary: 5,
  short_tf: 5,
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
  let lock = null;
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

    lock = LockService.getScriptLock();
    lock.waitLock(25000);

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    if (payload.action === "read_journal") {
      return handleReadJournal_(ss, payload.journal_sheet_name || "Nhat ky Lenh");
    }
    if (payload.action === "update_tabs") {
      return handleUpdateTabs_(ss, payload);
    }
    if (payload.action === "sync_bot_state") {
      return handleSyncBotState_(ss, payload);
    }
    if (payload.action === "load_bot_state") {
      return handleLoadBotState_(ss);
    }
    return jsonOut_({ ok: false, error: "Unknown action: " + payload.action });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.stack ? err.stack : err) });
  } finally {
    if (lock) {
      try {
        lock.releaseLock();
      } catch (_) {}
    }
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

    const maxCols = rows.length > 0 ? Math.max(...rows.map((r) => r.length)) : 20;
    if (sheet.getMaxColumns() < maxCols) {
      sheet.insertColumnsAfter(sheet.getMaxColumns(), maxCols - sheet.getMaxColumns());
    }

    const key = tabKeys[tabName] || "";
    if ((createdNow || initFormat) && key) {
      if (TAB_COLORS[key]) {
        sheet.setTabColor(TAB_COLORS[key]);
      }
      const headerRow = HEADER_ROW_MAP[key] || 1;
      const colCount = maxCols;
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
      const normalized = rows.map((r) => {
        if (r.length === maxCols) return r;
        const copy = r.slice();
        while (copy.length < maxCols) copy.push("");
        return copy;
      });
      sheet.getRange(1, 1, normalized.length, maxCols).setValues(normalized);
      if (key === "summary") {
        for (let r = 0; r < normalized.length; r++) {
          if (String(normalized[r][0] || "").trim() === "Dòng" && r + 1 < normalized.length) {
            let orderEnd = r + 1;
            while (orderEnd < normalized.length) {
              const firstVal = String(normalized[orderEnd][0] || "").trim();
              if (!firstVal || firstVal.indexOf("3.") === 0 || firstVal.indexOf("4.") === 0) break;
              orderEnd++;
            }
            const orderRowsCount = orderEnd - (r + 1);
            if (orderRowsCount > 0 && maxCols >= 18) {
              sheet.getRange(r + 2, 15, orderRowsCount, 4).setNumberFormat("0.00");
            }
            break;
          }
        }
      }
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

// =========================================================================
// BOT ORDERS + 5-STRATEGY LEADERBOARD SYNC & RESTORE (Render Persistence)
// =========================================================================

function styleHeaderRow_(sheet, rowIdx, colCount, bgColor) {
  const rng = sheet.getRange(rowIdx, 1, 1, colCount);
  rng
    .setBackground(bgColor || "#1C293D")
    .setFontColor("#FFFFFF")
    .setFontWeight("bold")
    .setHorizontalAlignment("center")
    .setVerticalAlignment("middle")
    .setWrap(true);
}

function toCellNum_(v) {
  if (v === null || v === undefined || v === "") return "";
  const n = Number(v);
  return isNaN(n) ? "" : n;
}

function handleSyncBotState_(ss, payload) {
  const orders = Array.isArray(payload.orders) ? payload.orders : [];
  const perf = payload.performance || {};
  const settings = payload.settings || {};
  const events = Array.isArray(payload.execution_events) ? payload.execution_events : [];
  const tz = ss.getSpreadsheetTimeZone() || "Asia/Bangkok";
  const syncedAt = String(
    payload.updated_at_local || Utilities.formatDate(new Date(), tz, "yyyy-MM-dd HH:mm:ss")
  );
  const forceEmpty = Boolean(payload.force_empty);

  // 1) Tab "Bot So Lenh"
  let orderSheet = ss.getSheetByName(BOT_ORDERS_TAB);
  let createdOrders = false;
  if (!orderSheet) {
    orderSheet = ss.insertSheet(BOT_ORDERS_TAB);
    createdOrders = true;
  }

  // Guard: never wipe existing historical orders if a fresh container pushes 0 orders by mistake.
  if (orders.length === 0 && !forceEmpty && orderSheet.getLastRow() >= 4) {
    const existingIds = orderSheet.getRange(4, 1, orderSheet.getLastRow() - 3, 1).getValues();
    let existingCount = 0;
    for (let i = 0; i < existingIds.length; i++) {
      const n = Number(existingIds[i][0]);
      if (!isNaN(n) && n > 0) existingCount++;
    }
    if (existingCount > 0) {
      return jsonOut_({
        ok: true,
        skipped_empty_overwrite: true,
        existing_orders: existingCount,
        synced_at: syncedAt,
      });
    }
  }

  const orderHeaders = [
    "ID",
    "Thời gian",
    "Mã",
    "Khung",
    "Chiều",
    "Chiến lược",
    "Trạng thái",
    "Entry",
    "SL",
    "TP1",
    "TP2",
    "Vốn ($)",
    "Giá chốt",
    "PnL ($)",
    "TP1 Hit",
    "Partial PnL ($)",
    "Tự động",
    "Ghi chú",
    "SheetRow",
  ];
  const oCols = orderHeaders.length;
  if (orderSheet.getMaxColumns() < oCols) {
    orderSheet.insertColumnsAfter(orderSheet.getMaxColumns(), oCols - orderSheet.getMaxColumns());
  }

  let openCount = 0;
  let closedCount = 0;
  for (let i = 0; i < orders.length; i++) {
    const st = String(orders[i].status || "");
    if (st === "Đang mở" || st === "Chờ khớp") openCount++;
    else if (st === "Chốt lời" || st === "Cắt lỗ" || st === "Đóng tay") closedCount++;
  }

  const orderRows = [];
  const row1 = new Array(oCols).fill("");
  row1[0] = "SỔ LỆNH BOT TỰ ĐỘNG (ĐỒNG BỘ 2 CHIỀU RENDER ⇄ GOOGLE SHEET)";
  row1[11] = "Cập nhật: " + syncedAt + " GMT+7";
  orderRows.push(row1);

  const row2 = new Array(oCols).fill("");
  row2[0] =
    "Tổng lệnh: " +
    orders.length +
    " | Đang mở/Chờ: " +
    openCount +
    " | Đã đóng: " +
    closedCount +
    " | Win Rate: " +
    Number(perf.win_rate_pct || 0).toFixed(1) +
    "% | Tổng PnL: $" +
    Number(perf.net_pnl_usd || 0).toFixed(2);
  orderRows.push(row2);
  orderRows.push(orderHeaders);

  for (let i = 0; i < orders.length; i++) {
    const o = orders[i];
    orderRows.push([
      toCellNum_(o.id),
      String(o.order_time || ""),
      String(o.symbol || ""),
      String(o.timeframe || ""),
      String(o.direction || ""),
      String(o.strategy || "MANUAL"),
      String(o.status || ""),
      toCellNum_(o.entry),
      toCellNum_(o.sl),
      toCellNum_(o.tp1),
      toCellNum_(o.tp2),
      toCellNum_(o.capital_usd),
      toCellNum_(o.exit_price),
      toCellNum_(o.pnl_usd),
      Number(o.tp1_hit ? 1 : 0),
      toCellNum_(o.realized_partial_pnl || 0),
      Number(o.is_auto ? 1 : 0),
      String(o.note || ""),
      toCellNum_(o.sheet_row_num),
    ]);
  }

  orderSheet.clearContents();
  orderSheet.getRange(1, 1, orderRows.length, oCols).setValues(orderRows);
  orderSheet.setTabColor(TAB_COLORS.bot_orders);
  orderSheet.setFrozenRows(3);
  if (createdOrders) {
    orderSheet.getRange(1, 1, 1, oCols).setFontWeight("bold").setBackground("#E8F5E9");
    orderSheet.getRange(2, 1, 1, oCols).setFontStyle("italic").setBackground("#F8FAF9");
  }
  styleHeaderRow_(orderSheet, 3, oCols, "#1C293D");
  if (orders.length > 0) {
    orderSheet.getRange(4, 2, orders.length, 1).setNumberFormat("@");
    orderSheet.getRange(4, 8, orders.length, 7).setNumberFormat("#,##0.##");
    orderSheet.getRange(4, 16, orders.length, 1).setNumberFormat("#,##0.00");
  }

  // 2) Tab "Bot Hieu Suat 5 PP"
  let statsSheet = ss.getSheetByName(BOT_STATS_TAB);
  if (!statsSheet) {
    statsSheet = ss.insertSheet(BOT_STATS_TAB);
  }

  const statsRows = [];
  const sCols = 13;
  const padRow = function (arr) {
    const out = arr.slice();
    while (out.length < sCols) out.push("");
    return out;
  };

  statsRows.push(
    padRow([
      "BẢNG THỐNG KÊ & XẾP HẠNG HIỆU SUẤT 5 PHƯƠNG THỨC GIAO DỊCH",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "Cập nhật: " + syncedAt + " GMT+7",
    ])
  );
  statsRows.push(
    padRow([
      "Tổng lệnh đóng",
      "Thắng",
      "Thua",
      "Đang mở",
      "Win Rate (%)",
      "Tổng PnL ($)",
      "Profit Factor",
      "Expectancy ($)",
      "Cách thức tốt nhất",
    ])
  );
  statsRows.push(
    padRow([
      toCellNum_(perf.closed_orders || 0),
      toCellNum_(perf.wins || 0),
      toCellNum_(perf.losses || 0),
      toCellNum_(perf.open_orders || 0),
      toCellNum_(perf.win_rate_pct || 0),
      toCellNum_(perf.net_pnl_usd || 0),
      toCellNum_(perf.profit_factor || 0),
      toCellNum_(perf.expectancy_usd || 0),
      String(perf.best_strategy || "Đang thu thập"),
    ])
  );
  statsRows.push(padRow([]));

  const stratHeaderRowIdx = statsRows.length + 1;
  statsRows.push(
    padRow([
      "Mã CL",
      "Phương thức",
      "Tổng lệnh",
      "Đang mở",
      "Chờ khớp",
      "Đã đóng",
      "Thắng",
      "Thua",
      "Win Rate (%)",
      "Profit Factor",
      "Expectancy ($)",
      "PnL ròng ($)",
      "Ghi chú",
    ])
  );

  const byStrategy = Array.isArray(perf.by_strategy) ? perf.by_strategy : [];
  for (let i = 0; i < byStrategy.length; i++) {
    const r = byStrategy[i];
    const isBest = perf.best_strategy && r.strategy === perf.best_strategy;
    statsRows.push(
      padRow([
        String(r.strategy || ""),
        String(r.label || ""),
        toCellNum_(r.total_orders || 0),
        toCellNum_(r.open_orders || 0),
        toCellNum_(r.pending_orders || 0),
        toCellNum_(r.closed_orders || 0),
        toCellNum_(r.wins || 0),
        toCellNum_(r.losses || 0),
        toCellNum_(r.win_rate_pct || 0),
        toCellNum_(r.profit_factor || 0),
        toCellNum_(r.expectancy_usd || 0),
        toCellNum_(r.net_pnl_usd || 0),
        isBest ? "TOP 1" : "",
      ])
    );
  }

  statsRows.push(padRow([]));
  const tfHeaderRowIdx = statsRows.length + 1;
  statsRows.push(
    padRow([
      "Khung TG",
      "Phân bổ theo Khung thời gian (Ghi chú)",
      "Tổng lệnh",
      "Đang mở",
      "Chờ khớp",
      "Đã đóng",
      "Thắng",
      "Thua",
      "Win Rate (%)",
      "Profit Factor",
      "Expectancy ($)",
      "PnL ròng ($)",
    ])
  );
  const byTimeframe = Array.isArray(perf.by_timeframe) ? perf.by_timeframe : [];
  for (let i = 0; i < byTimeframe.length; i++) {
    const tr = byTimeframe[i];
    statsRows.push(
      padRow([
        String(tr.timeframe_group || ""),
        String(tr.label || ""),
        toCellNum_(tr.total_orders || 0),
        toCellNum_(tr.open_orders || 0),
        toCellNum_(tr.pending_orders || 0),
        toCellNum_(tr.closed_orders || 0),
        toCellNum_(tr.wins || 0),
        toCellNum_(tr.losses || 0),
        toCellNum_(tr.win_rate_pct || 0),
        toCellNum_(tr.profit_factor || 0),
        toCellNum_(tr.expectancy_usd || 0),
        toCellNum_(tr.net_pnl_usd || 0),
      ])
    );
  }

  statsRows.push(padRow([]));
  const symHeaderRowIdx = statsRows.length + 1;
  statsRows.push(padRow(["HIỆU SUẤT THEO MÃ", "Đã đóng", "Thắng", "Thua", "Win Rate (%)", "PnL ròng ($)"]));
  const byAsset = Array.isArray(perf.by_asset) ? perf.by_asset : [];
  for (let i = 0; i < byAsset.length; i++) {
    const r = byAsset[i];
    statsRows.push(
      padRow([
        String(r.symbol || ""),
        toCellNum_(r.closed_orders || 0),
        toCellNum_(r.wins || 0),
        toCellNum_(r.losses || 0),
        toCellNum_(r.win_rate_pct || 0),
        toCellNum_(r.net_pnl_usd || 0),
      ])
    );
  }

  statsRows.push(padRow([]));
  const evHeaderRowIdx = statsRows.length + 1;
  statsRows.push(
    padRow(["EXECUTION_EVENTS", "Thời gian", "Order ID", "Mã", "Loại", "Giá", "PnL ($)", "Chi tiết"])
  );
  for (let i = 0; i < events.length; i++) {
    const ev = events[i];
    statsRows.push(
      padRow([
        toCellNum_(ev.id),
        String(ev.event_time || ""),
        toCellNum_(ev.order_id),
        String(ev.symbol || ""),
        String(ev.event_type || ""),
        toCellNum_(ev.price),
        toCellNum_(ev.pnl_usd),
        String(ev.detail || ""),
      ])
    );
  }

  statsRows.push(padRow([]));
  const setHeaderRowIdx = statsRows.length + 1;
  statsRows.push(padRow(["BOT_SETTINGS", "Value"]));
  const settingKeys = Object.keys(settings);
  for (let i = 0; i < settingKeys.length; i++) {
    const k = settingKeys[i];
    const rawVal = settings[k];
    const strVal = typeof rawVal === "boolean" ? (rawVal ? "1" : "0") : String(rawVal === null || rawVal === undefined ? "" : rawVal);
    statsRows.push(padRow([k, strVal]));
  }

  if (statsSheet.getMaxColumns() < sCols) {
    statsSheet.insertColumnsAfter(statsSheet.getMaxColumns(), sCols - statsSheet.getMaxColumns());
  }
  statsSheet.clearContents();
  statsSheet.getRange(1, 1, statsRows.length, sCols).setValues(statsRows);
  statsSheet.setTabColor(TAB_COLORS.bot_stats);
  statsSheet.setFrozenRows(stratHeaderRowIdx);
  statsSheet.getRange(1, 1, 1, sCols).setFontWeight("bold").setBackground("#FFF8E1");
  styleHeaderRow_(statsSheet, 2, 9, "#37474F");
  styleHeaderRow_(statsSheet, stratHeaderRowIdx, sCols, "#1C293D");
  styleHeaderRow_(statsSheet, tfHeaderRowIdx, 12, "#263238");
  styleHeaderRow_(statsSheet, symHeaderRowIdx, 6, "#263238");
  styleHeaderRow_(statsSheet, evHeaderRowIdx, 8, "#263238");
  styleHeaderRow_(statsSheet, setHeaderRowIdx, 2, "#263238");

  SpreadsheetApp.flush();
  return jsonOut_({
    ok: true,
    synced_orders: orders.length,
    synced_events: events.length,
    updated_tabs: [BOT_ORDERS_TAB, BOT_STATS_TAB],
    synced_at: syncedAt,
  });
}

function handleLoadBotState_(ss) {
  const tz = ss.getSpreadsheetTimeZone() || "Asia/Bangkok";
  const orders = [];
  const orderSheet = ss.getSheetByName(BOT_ORDERS_TAB);
  if (orderSheet && orderSheet.getLastRow() >= 4) {
    const lastRow = orderSheet.getLastRow();
    const numCols = Math.min(19, orderSheet.getLastColumn());
    const raw = orderSheet.getRange(4, 1, lastRow - 3, numCols).getValues();
    for (let i = 0; i < raw.length; i++) {
      const r = raw[i];
      const sym = String(r[2] || "").trim().toUpperCase();
      const entry = parseNum_(r[7]);
      const sl = parseNum_(r[8]);
      if (!sym || isNaN(entry) || entry <= 0 || isNaN(sl) || sl <= 0) continue;
      const ot = r[1] instanceof Date ? Utilities.formatDate(r[1], tz, "yyyy-MM-dd HH:mm") : String(r[1] || "").trim();
      const optNum = function (v) {
        const n = parseNum_(v);
        return isNaN(n) ? null : n;
      };
      orders.push({
        id: optNum(r[0]),
        order_time: ot,
        symbol: sym,
        timeframe: String(r[3] || "4H").trim(),
        direction: String(r[4] || "Long").trim(),
        strategy: String(r[5] || "MANUAL").trim(),
        status: String(r[6] || "Đang mở").trim(),
        entry: entry,
        sl: sl,
        tp1: optNum(r[9]),
        tp2: optNum(r[10]),
        capital_usd: optNum(r[11]),
        exit_price: optNum(r[12]),
        pnl_usd: optNum(r[13]),
        tp1_hit: Number(r[14]) ? 1 : 0,
        realized_partial_pnl: optNum(r[15]) || 0.0,
        is_auto: Number(r[16]) ? 1 : 0,
        note: String(r[17] || "").trim(),
        sheet_row_num: optNum(r[18]),
      });
    }
  }

  const settings = {};
  const executionEvents = [];
  const statsSheet = ss.getSheetByName(BOT_STATS_TAB);
  if (statsSheet && statsSheet.getLastRow() >= 1) {
    const rawStats = statsSheet.getRange(1, 1, statsSheet.getLastRow(), Math.min(8, statsSheet.getLastColumn())).getValues();
    let mode = "";
    for (let i = 0; i < rawStats.length; i++) {
      const r = rawStats[i];
      const c0 = String(r[0] || "").trim();
      if (c0 === "EXECUTION_EVENTS") {
        mode = "events";
        continue;
      }
      if (c0 === "BOT_SETTINGS") {
        mode = "settings";
        continue;
      }
      if (!c0) {
        mode = "";
        continue;
      }
      if (mode === "events") {
        const evTime = r[1] instanceof Date ? Utilities.formatDate(r[1], tz, "yyyy-MM-dd HH:mm:ss") : String(r[1] || "").trim();
        const price = parseNum_(r[5]);
        const pnl = parseNum_(r[6]);
        executionEvents.push({
          id: isNaN(parseNum_(r[0])) ? null : Number(r[0]),
          event_time: evTime,
          order_id: isNaN(parseNum_(r[2])) ? 0 : Number(r[2]),
          symbol: String(r[3] || "").trim(),
          event_type: String(r[4] || "").trim(),
          price: isNaN(price) ? 0.0 : price,
          pnl_usd: isNaN(pnl) ? null : pnl,
          detail: String(r[7] || "").trim(),
        });
      } else if (mode === "settings") {
        settings[c0] = String(r[1] === null || r[1] === undefined ? "" : r[1]).trim();
      }
    }
  }

  return jsonOut_({
    ok: true,
    orders: orders,
    settings: settings,
    execution_events: executionEvents,
  });
}

// =========================================================================
// 1-MINUTE LIVE PRICE TICKER (runs directly inside Google Sheets 24/7)
// =========================================================================

function setupLivePriceTrigger() {
  removeLivePriceTrigger();
  ScriptApp.newTrigger("refreshLivePrices").timeBased().everyMinutes(1).create();
  refreshLivePrices();
}

function removeLivePriceTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "refreshLivePrices") {
      ScriptApp.deleteTrigger(triggers[i]);
    }
  }
}

function fetchFastLivePrices_() {
  const prices = {};

  // 1. Crypto live spot (Binance Vision batch -> OKX fallback)
  try {
    const url =
      "https://data-api.binance.vision/api/v3/ticker/price?symbols=" +
      encodeURIComponent('["BTCUSDT","ETHUSDT","SOLUSDT","BNBUSDT"]');
    const res = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
    if (res.getResponseCode() === 200) {
      const arr = JSON.parse(res.getContentText());
      for (let i = 0; i < arr.length; i++) {
        const sym = String(arr[i].symbol || "").replace("USDT", "");
        const p = Number(arr[i].price);
        if (sym && !isNaN(p) && p > 0) prices[sym] = p;
      }
    }
  } catch (_) {}

  if (!prices.BTC) {
    const okxMap = { BTC: "BTC-USDT", ETH: "ETH-USDT", SOL: "SOL-USDT", BNB: "BNB-USDT" };
    for (const sym of Object.keys(okxMap)) {
      try {
        const res = UrlFetchApp.fetch(
          "https://www.okx.com/api/v5/market/ticker?instId=" + okxMap[sym],
          { muteHttpExceptions: true }
        );
        if (res.getResponseCode() === 200) {
          const d = JSON.parse(res.getContentText()).data || [];
          if (d.length > 0 && d[0].last) prices[sym] = Number(d[0].last);
        }
      } catch (_) {}
    }
  }

  // 2. US Stocks via Yahoo Finance Spark (23/5 schedule: Sun 21:00 ET -> Fri 20:00 ET)
  const now = new Date();
  const nyParts = Utilities.formatDate(now, "America/New_York", "u-HH").split("-");
  const nyDay = Number(nyParts[0]); // 1=Mon .. 7=Sun
  const nyHour = Number(nyParts[1]);
  const isUs23x5Open =
    (nyDay === 7 && nyHour >= 21) ||
    (nyDay >= 1 && nyDay <= 4) ||
    (nyDay === 5 && nyHour < 20);
  if (isUs23x5Open) {
    const usSymbols = ["NVDA", "GOOGL", "AVGO", "MSFT", "ANT", "AMD", "MU", "PLTR", "TSLA", "META", "AMZN"];
    try {
      const yUrl =
        "https://query1.finance.yahoo.com/v8/finance/spark?symbols=" +
        usSymbols.join(",") +
        "&range=1d&interval=5m";
      const res = UrlFetchApp.fetch(yUrl, {
        muteHttpExceptions: true,
        headers: { "User-Agent": "Mozilla/5.0" },
      });
      if (res.getResponseCode() === 200) {
        const data = JSON.parse(res.getContentText());
        for (const sym of usSymbols) {
          const item = data[sym];
          if (!item) continue;
          const fullday = Number(item.fulldayPrice);
          if (!isNaN(fullday) && fullday > 0) {
            prices[sym] = fullday;
            continue;
          }
          if (Array.isArray(item.close)) {
            for (let j = item.close.length - 1; j >= 0; j--) {
              if (item.close[j] !== null && item.close[j] !== undefined) {
                prices[sym] = Number(item.close[j]);
                break;
              }
            }
          }
        }
      }
    } catch (_) {}
  }

  // 3. VN Stock (FPT) via DNSE (Mon-Fri in Vietnam time)
  const vnDay = Number(Utilities.formatDate(now, "Asia/Ho_Chi_Minh", "u"));
  if (vnDay >= 1 && vnDay <= 5) {
    try {
      const nowSec = Math.floor(Date.now() / 1000);
      const fromSec = nowSec - 5 * 86400;
      const fptUrl =
        "https://api.dnse.com.vn/chart-api/v2/ohlcs/stock?from=" +
        fromSec +
        "&to=" +
        nowSec +
        "&symbol=FPT&resolution=1H";
      const res = UrlFetchApp.fetch(fptUrl, { muteHttpExceptions: true });
      if (res.getResponseCode() === 200) {
        const d = JSON.parse(res.getContentText());
        if (Array.isArray(d.c) && d.c.length > 0) {
          const rawC = Number(d.c[d.c.length - 1]);
          prices.FPT = rawC < 1000 ? Math.round(rawC * 1000) : rawC;
        }
      }
    } catch (_) {}
  }

  return prices;
}

function parseNum_(v) {
  if (typeof v === "number") return v;
  if (v === null || v === undefined || v === "") return NaN;
  let s = String(v).trim().replace(/[$đ\s]/g, "");
  if (!s) return NaN;
  if (s.indexOf(",") >= 0 && s.indexOf(".") >= 0) {
    s = s.lastIndexOf(",") > s.lastIndexOf(".") ? s.replace(/\./g, "").replace(",", ".") : s.replace(/,/g, "");
  } else if (s.indexOf(",") >= 0) {
    const parts = s.split(",");
    s = parts.length === 2 && parts[1].length <= 2 ? s.replace(",", ".") : s.replace(/,/g, "");
  }
  return Number(s);
}

function refreshLivePrices() {
  // Fetch external APIs BEFORE acquiring lock so slow network responses never block doPost().
  const prices = fetchFastLivePrices_();
  if (Object.keys(prices).length === 0) return;

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return;
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = ss.getSheetByName("Tom tat Gemini");
    if (!sheet) return;

    const tz = ss.getSpreadsheetTimeZone() || "Asia/Bangkok";
    const nowStr = Utilities.formatDate(new Date(), tz, "yyyy-MM-dd HH:mm:ss");
    const lastRow = sheet.getLastRow();
    if (lastRow < 6) return;

    const values = sheet.getRange(1, 1, lastRow, 26).getValues();
    let section2HeaderIdx = -1;

    for (let r = 5; r < values.length; r++) {
      const colA = String(values[r][0] || "").trim();
      if (colA === "Dòng") {
        section2HeaderIdx = r;
        break;
      }
      if (prices[colA] !== undefined) {
        sheet.getRange(r + 1, 3).setValue(Number(prices[colA].toFixed(colA === "FPT" ? 0 : 2)));
      }
    }

    if (section2HeaderIdx >= 0) {
      for (let r = section2HeaderIdx + 1; r < values.length; r++) {
        const row = values[r];
        const firstCol = String(row[0] || "").trim();
        if (firstCol.indexOf("3.") === 0 || firstCol.indexOf("4.") === 0) break;
        const sym = String(row[2] || "").trim().toUpperCase();
        const status = String(row[5] || "").trim();
        if (!sym || (status !== "Đang mở" && status !== "Chờ khớp")) continue;
        sheet.getRange(r + 1, 15, 1, 4).setNumberFormat("0.00");
        const live = prices[sym];
        if (live === undefined) continue;

        const dir = String(row[4] || "").toLowerCase();
        const isShort = dir.indexOf("short") >= 0;
        const entry = parseNum_(row[6]);
        const sl = parseNum_(row[7]);
        const tp1 = parseNum_(row[8]);
        const tp2 = parseNum_(row[9]);
        const cap = parseNum_(row[10]);

        sheet.getRange(r + 1, 12).setValue(Number(live.toFixed(2)));
        if (!isNaN(entry) && entry > 0) {
          const distEntry = ((live - entry) / entry) * 100.0;
          sheet.getRange(r + 1, 15).setValue(Number(distEntry.toFixed(2)));
          const slDist = !isNaN(sl) ? Math.abs(sl - entry) : NaN;
          if (status === "Đang mở") {
            const move = isShort ? entry - live : live - entry;
            if (!isNaN(cap)) sheet.getRange(r + 1, 13).setValue(Number((cap * (move / entry)).toFixed(2)));
            if (!isNaN(slDist) && slDist > 0) sheet.getRange(r + 1, 14).setValue(Number((move / slDist).toFixed(2)));
            const dSl = !isNaN(sl) ? (isShort ? ((sl - live) / live) * 100 : ((live - sl) / live) * 100) : NaN;
            const dTp1 = !isNaN(tp1) ? (isShort ? ((live - tp1) / live) * 100 : ((tp1 - live) / live) * 100) : NaN;
            const dTp2 = !isNaN(tp2) ? (isShort ? ((live - tp2) / live) * 100 : ((tp2 - live) / live) * 100) : NaN;
            if (!isNaN(dSl)) sheet.getRange(r + 1, 16).setValue(Number(dSl.toFixed(2)));
            if (!isNaN(dTp1)) sheet.getRange(r + 1, 17).setValue(Number(dTp1.toFixed(2)));
            if (!isNaN(dTp2)) sheet.getRange(r + 1, 18).setValue(Number(dTp2.toFixed(2)));

            let alert = "Theo dõi bình thường";
            if (!isNaN(dSl) && dSl <= 0) alert = "CẢNH BÁO: Giá đã chạm/vượt SL!";
            else if (!isNaN(dSl) && dSl <= 1.5) alert = "Cảnh báo: Chỉ cách SL " + dSl.toFixed(2) + "%";
            else if (!isNaN(dTp1) && dTp1 <= 0) alert = "TÍN HIỆU: Đã chạm vùng TP1 (Chốt 50% + BE)";
            else if (!isNaN(dTp2) && dTp2 <= 0) alert = "TÍN HIỆU: Đã chạm vùng TP2!";
            sheet.getRange(r + 1, 19).setValue(alert);
          } else {
            const hit = (isShort && live >= entry) || (!isShort && live <= entry);
            sheet
              .getRange(r + 1, 19)
              .setValue(hit ? "CHÚ Ý: Giá đã chạm vùng Entry chờ khớp!" : "Cách Entry " + Math.abs(distEntry).toFixed(2) + "%");
          }
        }
      }
    }

    const prevR1 = String(values[0][17] || "");
    const chartMatch = prevR1.match(/(?:Cập nhật|Đồ thị):\s*([0-9\-:\s]+GMT\+7)/);
    const shortNow = Utilities.formatDate(new Date(), tz, "HH:mm:ss");
    const chartSuffix = chartMatch ? " | Đồ thị: " + chartMatch[1].trim() : "";
    sheet.getRange(1, 18).setValue("Giá Live: " + shortNow + chartSuffix);

    const shortSheet = ss.getSheetByName("Khung ngan 15p-30p-1H");
    if (shortSheet && shortSheet.getLastRow() >= 6) {
      const sLast = shortSheet.getLastRow();
      const sVals = shortSheet.getRange(1, 1, sLast, 18).getValues();
      for (let r = 5; r < sVals.length; r++) {
        const sym = String(sVals[r][0] || "").trim();
        if (prices[sym] !== undefined) {
          shortSheet.getRange(r + 1, 3).setValue(Number(prices[sym].toFixed(sym === "FPT" ? 0 : 2)));
        }
      }
      const prevShortR1 = String(sVals[0][17] || "");
      const sMatch = prevShortR1.match(/(?:Cập nhật|Đồ thị):\s*([0-9\-:\s]+GMT\+7)/);
      const sSuffix = sMatch ? " | Đồ thị: " + sMatch[1].trim() : "";
      shortSheet.getRange(1, 18).setValue("Giá Live: " + shortNow + sSuffix);
    }

    SpreadsheetApp.flush();
  } finally {
    try {
      lock.releaseLock();
    } catch (_) {}
  }
}

// =========================================================================
// RELIABLE 15-MIN GITHUB ACTIONS DISPATCHER (bypasses GitHub cron delays)
// Set Script Property GITHUB_PAT (Fine-grained token: Actions Write on repo)
// then run setup15MinGitHubTrigger() once.
// =========================================================================

function setup15MinGitHubTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "triggerGitHubCharts") {
      ScriptApp.deleteTrigger(triggers[i]);
    }
  }
  ScriptApp.newTrigger("triggerGitHubCharts").timeBased().everyMinutes(15).create();
  triggerGitHubCharts();
}

function triggerGitHubCharts() {
  const props = PropertiesService.getScriptProperties();
  const pat = (props.getProperty("GITHUB_PAT") || "").trim();
  const repo = (props.getProperty("GITHUB_REPO") || "haihoangbui287/trading-chart-collector").trim();
  if (!pat) {
    Logger.log("GITHUB_PAT is not set in Script Properties; skipping GitHub dispatch.");
    return;
  }
  const url =
    "https://api.github.com/repos/" +
    repo +
    "/actions/workflows/update_market_charts.yml/dispatches";
  const res = UrlFetchApp.fetch(url, {
    method: "post",
    contentType: "application/json",
    muteHttpExceptions: true,
    headers: {
      Authorization: "Bearer " + pat,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    payload: JSON.stringify({ ref: "main" }),
  });
  Logger.log("GitHub dispatch HTTP " + res.getResponseCode() + ": " + res.getContentText());
}
