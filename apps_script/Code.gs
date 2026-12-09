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
};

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
